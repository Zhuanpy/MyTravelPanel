# -*- coding: utf-8 -*-
"""其他收入 ↔ 银行流水，一对一且金额必须相等

关联只是对账标记，不影响账。这里的函数都不 commit，由调用方提交。
"""

from datetime import datetime, timedelta
from decimal import Decimal

from App_new.exts import db
from App_new.finance.models.bank_transaction_match import BankTransactionMatch
from App_new.finance.models.chart_of_account import ChartOfAccount
from App_new.finance.models.journal_entry import JournalEntry, JournalEntryLine
from App_new.finance.models.other_income import OtherIncome
from App_new.finance.models.statement import BankStatement, BankTransaction
from App_new.finance.services import other_income as income_service
from App_new.finance.services.expense_posting import current_fiscal_year_start

MATCH_TYPE = 'other_income'
# 其他收入按新币记在 1002，招行是人民币户，不在范围内
SGD_BANKS = ('OCBC', 'UOB')
BANK_CODE = '1002'
# 手工关联时，登记日期和流水日期允许差几天
DATE_TOLERANCE = timedelta(days=7)
INCOME_CODE = '4900'
# 上传 OCBC 账单时自动入账的银行收入；转账附言里也可能出现这些字，所以排除转账
BANK_INCOME_TEXT = ('CASH REBATE', 'CARD CVP', 'INTEREST EARNED')
NOT_BANK_INCOME = ('PAYNOW', 'TRANSFER')


def linked_transactions(income_ids):
    """{收入ID: 银行流水}"""
    return dict(db.session.query(BankTransactionMatch.match_id, BankTransaction).join(
        BankTransaction, BankTransaction.id == BankTransactionMatch.transaction_id
    ).filter(BankTransactionMatch.match_type == MATCH_TYPE,
             BankTransactionMatch.match_id.in_(list(income_ids) or [-1])).all())


def _free_transactions():
    """还没匹配任何记录的新币转入流水"""
    return BankTransaction.query.join(BankStatement).filter(
        BankStatement.bank_name.in_(SGD_BANKS),
        BankTransaction.transaction_type == 'credit',
        BankTransaction.reconciliation_status != 'matched',
        BankTransaction.matched_receipt_id.is_(None),
        db.or_(BankTransaction.eo_id.is_(None), BankTransaction.eo_id == 0),
        ~db.session.query(BankTransactionMatch.id).filter(
            BankTransactionMatch.transaction_id == BankTransaction.id).exists())


def _free_incomes():
    """走银行、已入账、还没关联流水的其他收入"""
    return OtherIncome.query.join(
        ChartOfAccount, ChartOfAccount.id == OtherIncome.bank_account_id
    ).filter(
        ChartOfAccount.code == BANK_CODE, OtherIncome.status == 'posted',
        ~db.session.query(BankTransactionMatch.id).filter(
            BankTransactionMatch.match_type == MATCH_TYPE,
            BankTransactionMatch.match_id == OtherIncome.id).exists())


def _get_free_transaction(transaction_id):
    transaction = BankTransaction.query.filter_by(id=transaction_id).with_for_update().first()
    if not transaction or not _free_transactions().filter(BankTransaction.id == transaction.id).first():
        raise ValueError('这笔流水不能关联其他收入：只支持 OCBC/UOB 还没匹配的转入')
    return transaction


def suggest(transaction_id):
    """给一笔流水找最接近的其他收入；找不到时给出新建用的默认描述"""
    transaction = _get_free_transaction(transaction_id)
    day = transaction.transaction_date
    incomes = _free_incomes().filter(
        OtherIncome.amount == transaction.amount,
        OtherIncome.income_date.between(day - DATE_TOLERANCE, day + DATE_TOLERANCE)).all()
    income = min(incomes, key=lambda i: (abs(i.income_date - day), i.id), default=None)
    return transaction, income, day >= current_fiscal_year_start()


def _is_from_bank(transaction):
    text = (transaction.description or '').upper()
    return any(word in text for word in ('REBATE', 'CVP', 'INTEREST'))


def default_description(transaction):
    text = ' '.join((transaction.description or '').split())
    if 'REBATE' in text.upper() or 'CVP' in text.upper():
        return f'{transaction.statement.bank_name} Card Cash Rebate {transaction.transaction_date:%b %Y}'
    if 'INTEREST EARNED' in text.upper():
        return f'{transaction.statement.bank_name} Interest Earned {transaction.transaction_date:%b %Y}'
    return (text or transaction.counterparty_name or '')[:200]


def link(transaction, income, user):
    if transaction.amount != income.amount:
        raise ValueError(f'金额不一致：流水 {transaction.amount:.2f}，{income.income_number} 是 {income.amount:.2f}')
    db.session.add(BankTransactionMatch(
        transaction_id=transaction.id, match_type=MATCH_TYPE, match_id=income.id,
        allocated_amount=income.amount, created_by=user))
    transaction.reconciliation_status = 'matched'
    transaction.accounting_ref = income.income_number
    transaction.updated_at = datetime.utcnow()
    db.session.flush()


def link_existing(transaction_id, user, income_id=None, income_number=None):
    transaction = _get_free_transaction(transaction_id)
    key = {'id': income_id} if income_id else {'income_number': income_number}
    income = OtherIncome.query.filter_by(**key).with_for_update().first()
    if not income or not _free_incomes().filter(OtherIncome.id == income.id).first():
        raise ValueError('这笔其他收入不存在、已作废、已关联，或不是银行到账')
    link(transaction, income, user)
    return income


def create_from_transaction(transaction_id, description, user, allow_duplicate=False):
    """按流水的日期和金额新增一笔其他收入并关联"""
    transaction = _get_free_transaction(transaction_id)
    payer = transaction.statement.bank_name if _is_from_bank(transaction) else transaction.counterparty_name
    accounts = {a.code: a.id for a in income_service.account_options(('4900', BANK_CODE))}
    income = income_service.create([{
        'income_date': transaction.transaction_date, 'amount': transaction.amount,
        'description': description, 'payer_name': payer,
        'income_account_id': accounts.get('4900'), 'bank_account_id': accounts.get(BANK_CODE),
    }], user, allow_duplicate)[0]
    link(transaction, income, user)
    return income


def pending_bank_income_query():
    """本财年 OCBC 还没匹配的返现和利息"""
    text = BankTransaction.description
    return _free_transactions().filter(
        BankStatement.bank_name == 'OCBC', BankTransaction.amount > 0,
        BankTransaction.transaction_date >= current_fiscal_year_start(),
        db.or_(*[text.icontains(word) for word in BANK_INCOME_TEXT]),
        *[~text.icontains(word) for word in NOT_BANK_INCOME]
    ).order_by(BankTransaction.transaction_date, BankTransaction.id)


def _has_manual_entry(transaction):
    """手工分录记过同额收入的；其他收入单自己的分录编号是 OI- 开头，不算"""
    day = transaction.transaction_date
    return db.session.query(JournalEntry.id).join(JournalEntryLine).join(
        ChartOfAccount, ChartOfAccount.id == JournalEntryLine.account_id
    ).filter(
        JournalEntry.source_type == 'manual', JournalEntry.status == 'posted',
        ~db.func.coalesce(JournalEntry.source_number, '').like('%OI-%'),
        JournalEntry.entry_date.between(day - DATE_TOLERANCE, day + DATE_TOLERANCE),
        ChartOfAccount.code == INCOME_CODE, JournalEntryLine.credit == transaction.amount).first() is not None


def record_bank_income(user):
    """返现和利息全部记入其他收入并关联；录过的只关联，可能重复的跳过"""
    result = {'created': 0, 'linked': 0, 'total': Decimal('0'), 'skipped': []}
    for transaction_id in [t.id for t in pending_bank_income_query()]:
        transaction, income, _ = suggest(transaction_id)
        if income:
            link(transaction, income, user)
            result['linked'] += 1
            continue
        try:
            if _has_manual_entry(transaction):
                raise income_service.DuplicateIncome
            create_from_transaction(transaction.id, default_description(transaction), user)
        except income_service.DuplicateIncome:
            result['skipped'].append(f'{transaction.transaction_date} {transaction.amount:.2f}')
            continue
        result['created'] += 1
        result['total'] += transaction.amount
    return result


def link_all(user):
    """把未关联的收入按「同一天、同金额」关联；有多笔可能或找不到的跳过

    返回 (关联笔数, [跳过的收入单号])
    """
    linked, skipped = 0, []
    incomes = _free_incomes().order_by(OtherIncome.income_date, OtherIncome.id).all()
    keys = [(i.income_date, i.amount) for i in incomes]
    for income in incomes:
        found = _free_transactions().filter(
            BankTransaction.transaction_date == income.income_date,
            BankTransaction.amount == income.amount).all()
        if len(found) != 1 or keys.count((income.income_date, income.amount)) != 1:
            skipped.append(income.income_number)
            continue
        link(found[0], income, user)
        linked += 1
    return linked, skipped
