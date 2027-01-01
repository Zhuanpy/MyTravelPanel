# -*- coding: utf-8 -*-
"""OCBC 银行手续费：录入、按流水自动入账（6600）、和银行流水对比

识别用关键字管理里的「银行费用」类关键字，只认扣款；返现、利息是转入，走其他收入。
以前财年的不自动入账。这里的函数都不 commit，由调用方提交。
"""

from datetime import timedelta
from decimal import Decimal

from App_new.exts import db
from App_new.finance.models.bank_keywords import BankStatementKeyword
from App_new.finance.models.bank_transaction_match import BankTransactionMatch
from App_new.finance.models.chart_of_account import ChartOfAccount
from App_new.finance.models.journal_entry import JournalEntry, JournalEntryLine
from App_new.finance.models.operating_expense import OperatingExpense
from App_new.finance.models.statement import BankStatement, BankTransaction
from App_new.finance.services.expense_matching import matched_amount
from App_new.finance.services import expense_posting
from App_new.finance.services.expense_posting import confirm_paid, current_fiscal_year_start
from App_new.finance.services.other_income import DuplicateIncome, ensure_open, parse_common

MATCH_TYPE = 'operating_expense'
CHARGE_ACCOUNT = '6600'
BANK_ACCOUNT = '1002'
# 总账的 1002 是公司的 OCBC 账户，UOB 是个人户，不在范围内
BANK_NAME = 'OCBC'
# 转账附言、刷卡商户名里也可能出现手续费字样；外币兑换费已经按 EO 记成本
NOT_CHARGE = ('PAYNOW', 'PURCHASE', 'CONVERSION FEE')
# 手工录过的费用，日期和流水允许差几天
DATE_TOLERANCE = timedelta(days=7)


def charge_query():
    """全部手续费流水，不管有没有入账"""
    keywords = [k.keyword for k in BankStatementKeyword.query.filter_by(
        bank_name=BANK_NAME, keyword_type='bank_charge', is_active=True) if (k.keyword or '').strip()]
    text = BankTransaction.description
    return BankTransaction.query.join(BankStatement).filter(
        BankStatement.bank_name == BANK_NAME,
        BankTransaction.transaction_type == 'debit',
        BankTransaction.amount > 0,
        db.or_(db.false(), *[text.icontains(k, autoescape=True) for k in keywords]),
        *[~text.icontains(word) for word in NOT_CHARGE]
    ).order_by(BankTransaction.transaction_date, BankTransaction.id)


def pending_query():
    """本财年还没匹配任何记录的手续费流水"""
    return charge_query().filter(
        BankTransaction.transaction_date >= current_fiscal_year_start(),
        db.or_(BankTransaction.reconciliation_status != 'matched',
               BankTransaction.reconciliation_status.is_(None)),
        BankTransaction.matched_receipt_id.is_(None),
        db.or_(BankTransaction.eo_id.is_(None), BankTransaction.eo_id == 0),
        ~db.session.query(BankTransactionMatch.id).filter(
            BankTransactionMatch.transaction_id == BankTransaction.id).exists())


def _accounts():
    account, bank = (ChartOfAccount.get_by_code(c) for c in (CHARGE_ACCOUNT, BANK_ACCOUNT))
    if not account or not bank:
        raise ValueError(f'找不到科目 {CHARGE_ACCOUNT} 或 {BANK_ACCOUNT}')
    return account, bank


def _date_range(transaction):
    day = transaction.transaction_date
    return day - DATE_TOLERANCE, day + DATE_TOLERANCE


def _existing_expense(transaction, account):
    """已经录过、还没关联流水的同额手续费费用单，取日期最近的"""
    candidates = [e for e in OperatingExpense.query.filter(
        OperatingExpense.expense_account_id == account.id,
        OperatingExpense.status == 'paid',
        OperatingExpense.amount == transaction.amount,
        OperatingExpense.cash_date.between(*_date_range(transaction))) if not matched_amount(e.id)]
    return min(candidates, key=lambda e: (abs(e.cash_date - transaction.transaction_date), e.id), default=None)


def _has_manual_entry(transaction, account):
    """手工分录记过同额手续费的，不能再记一次"""
    return db.session.query(JournalEntry.id).join(JournalEntryLine).filter(
        JournalEntry.source_type == 'manual', JournalEntry.status == 'posted',
        JournalEntry.entry_date.between(*_date_range(transaction)),
        JournalEntryLine.account_id == account.id,
        JournalEntryLine.debit == transaction.amount).first() is not None


def _create_expense(day, amount, description, remarks, account, bank, user):
    expense = OperatingExpense(
        expense_number=OperatingExpense.generate_expense_number(),
        expense_date=day, expense_account_id=account.id,
        amount=amount, currency='SGD', payment_method='bank_transfer',
        bank_account_id=bank.id, payee_name=BANK_NAME,
        description=description, remarks=remarks, status='draft', created_by=user)
    db.session.add(expense)
    db.session.flush()
    confirm_paid(expense, user)
    return expense


def record_all(user):
    """把待入账的手续费流水全部记账并关联

    已有费用单的只关联；手工分录记过的跳过，由人核对。
    """
    result = {'created': 0, 'linked': 0, 'total': Decimal('0'), 'skipped': []}
    account, bank = _accounts()
    for transaction in pending_query().with_for_update().all():
        expense = _existing_expense(transaction, account)
        if expense:
            result['linked'] += 1
        elif _has_manual_entry(transaction, account):
            result['skipped'].append(f'{transaction.transaction_date} {transaction.amount:.2f}')
            continue
        else:
            expense = _create_expense(
                transaction.transaction_date, transaction.amount,
                f'{BANK_NAME} Bank Charges {transaction.transaction_date:%b %Y}', '按银行流水自动生成',
                account, bank, user)
            result['created'] += 1
            result['total'] += transaction.amount
        db.session.add(BankTransactionMatch(
            transaction_id=transaction.id, match_type=MATCH_TYPE, match_id=expense.id,
            allocated_amount=transaction.amount, created_by=user))
        transaction.reconciliation_status = 'matched'
        transaction.accounting_ref = expense.expense_number
        db.session.flush()
    return result


# ---------- 手工录入 ----------

def _ensure_unique(account, day, amount, exclude_id=None):
    same = OperatingExpense.query.filter(
        OperatingExpense.expense_account_id == account.id, OperatingExpense.status == 'paid',
        OperatingExpense.expense_date == day, OperatingExpense.amount == amount,
        OperatingExpense.id != (exclude_id or 0)).first()
    if same:
        raise DuplicateIncome(f'{day} 已经有一笔 {amount:.2f}（{same.expense_number}）')


def create(rows, user, allow_duplicate=False):
    """一次录入多笔，任何一笔有问题就全部不保存"""
    if not rows:
        raise ValueError('请至少填写一笔手续费')
    account, bank = _accounts()
    created = []
    for raw in rows:
        day, amount, description = parse_common(raw, 'expense_date', '扣款日期')
        if not allow_duplicate:
            _ensure_unique(account, day, amount)
        created.append(_create_expense(day, amount, description, None, account, bank, user))
    return created


def _get_editable(expense_id):
    account, _ = _accounts()
    expense = OperatingExpense.query.filter_by(
        id=expense_id, expense_account_id=account.id).with_for_update().first()
    if not expense or expense.status != 'paid':
        raise ValueError('这笔手续费不存在或已作废，请刷新页面')
    ensure_open(expense.expense_date)
    return account, expense


def update(expense_id, raw, user, allow_duplicate=False):
    """修改：冲销原分录后重记"""
    account, expense = _get_editable(expense_id)
    day, amount, description = parse_common(raw, 'expense_date', '扣款日期')
    if (day, amount, description) == (expense.expense_date, expense.amount, expense.description):
        return expense
    if (day, amount) != (expense.expense_date, expense.amount):
        if matched_amount(expense.id):
            raise ValueError(f'{expense.expense_number} 已关联银行流水，要改日期或金额，请先在银行流水页解除匹配')
        if not allow_duplicate:
            _ensure_unique(account, day, amount, exclude_id=expense.id)
    expense_posting.repost_paid(expense, user, '修改手续费', expense_date=day, amount=amount, description=description)
    return expense


def cancel(expense_id, user):
    _, expense = _get_editable(expense_id)
    expense_posting.cancel(expense, user, '手续费作废')
    return expense


# ---------- 和银行流水对比 ----------

def compare(start, end):
    """期间内的银行手续费流水、费用单和总账 6600，放在一起对比

    rows          流水和费用单逐笔对应，缺一边的那边为 None
    other_entries 不是费用单生成的 6600 分录（如年底汇总补记）
    """
    account, _ = _accounts()
    links = {}      # 流水ID -> 费用单
    for transaction_id, expense in db.session.query(BankTransactionMatch.transaction_id, OperatingExpense).join(
            OperatingExpense, OperatingExpense.id == BankTransactionMatch.match_id).filter(
            BankTransactionMatch.match_type == MATCH_TYPE, OperatingExpense.expense_account_id == account.id):
        links[transaction_id] = expense

    day = BankTransaction.transaction_date
    transactions = {t.id: t for t in charge_query().filter(day.between(start, end))
                    # 已经匹配到 EO 等其他记录的，不是 6600 的手续费
                    if t.id in links or t.reconciliation_status != 'matched'}
    transactions.update({t.id: t for t in BankTransaction.query.filter(
        BankTransaction.id.in_(list(links) or [-1]), day.between(start, end))})
    expenses = {e.id: e for e in OperatingExpense.query.filter(
        OperatingExpense.expense_account_id == account.id, OperatingExpense.expense_date.between(start, end))}

    rows, shown = [], set()
    for t in transactions.values():
        expense = links.get(t.id)
        rows.append({'date': t.transaction_date, 'transaction': t, 'expense': expense})
        if expense:
            shown.add(expense.id)
    # 流水在期间外的，也把流水带出来
    outside = {e.id: tid for tid, e in links.items() if e.id in expenses and e.id not in shown}
    for e in expenses.values():
        if e.id not in shown:
            tid = outside.get(e.id)
            rows.append({'date': e.expense_date, 'expense': e,
                         'transaction': db.session.get(BankTransaction, tid) if tid else None})
    rows.sort(key=lambda r: r['date'], reverse=True)

    lines = db.session.query(JournalEntry, JournalEntryLine.debit - JournalEntryLine.credit).join(
        JournalEntryLine, JournalEntryLine.entry_id == JournalEntry.id).filter(
        JournalEntryLine.account_id == account.id, JournalEntry.status.in_(('posted', 'reversed')),
        JournalEntry.entry_date.between(start, end)).order_by(JournalEntry.entry_date, JournalEntry.id).all()
    bank_total = sum((t.amount for t in transactions.values()), Decimal('0'))
    ledger_total = sum((amount for _, amount in lines), Decimal('0'))
    return {'rows': rows, 'bank_total': bank_total, 'ledger_total': ledger_total,
            'difference': bank_total - ledger_total, 'account_id': account.id,
            'other_entries': [(e, amount) for e, amount in lines if e.source_type != 'operating_expense']}
