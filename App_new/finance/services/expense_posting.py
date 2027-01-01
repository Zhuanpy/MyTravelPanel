# -*- coding: utf-8 -*-
"""运营费用单的状态流转与记账

草稿   draft      不记账
待支付 confirmed  借 费用科目 / 贷 2300 其他应付款   （费用日期）
已付款 paid       借 2300 / 贷 银行                 （付款日期，可分几次，付清才变已付款）
                  草稿直接付款的合并成一笔：借 费用科目 / 贷 银行
已取消 cancelled  冲销全部有效分录

付款分录的 source_number 带 PAY- 前缀，与计提分录区分开，撤回付款时只冲它。
这里的函数都不 commit，由调用方提交。
"""

from datetime import date, datetime
from decimal import Decimal

from App_new.exts import db
from App_new.finance.models.bank_transaction_match import BankTransactionMatch
from App_new.finance.models.chart_of_account import ChartOfAccount
from App_new.finance.models.journal_entry import JournalEntry, JournalEntryLine

PAY_PREFIX = 'PAY-'


def current_fiscal_year_start():
    from App_new.finance.routes.ledger_routes import fiscal_year_start
    return fiscal_year_start(date.today())


def _active_entries(expense):
    """费用单仍有效的原始分录（不含冲销分录）"""
    entries = JournalEntry.query.filter(
        JournalEntry.source_type == 'operating_expense',
        JournalEntry.source_id == expense.id,
        JournalEntry.status == 'posted'
    ).order_by(JournalEntry.id).all()
    return [e for e in entries if not (e.source_number or '').startswith('REV-')]


def _reverse(entry, user, reason):
    """冲销日期用原日期，两笔在同一期间抵消；原日期在以前财年的记今天，不动已结账年度"""
    entry_date = entry.entry_date
    if entry_date < current_fiscal_year_start():
        entry_date = date.today()
    reversal = entry.reverse(user=user, entry_date=entry_date)
    reversal.remarks = f'{reversal.remarks}｜{reason}'
    db.session.flush()


def _ensure_not_matched(expense):
    if BankTransactionMatch.query.filter_by(
            match_type='operating_expense', match_id=expense.id).first():
        raise ValueError(f'费用单 {expense.expense_number} 已和银行流水匹配，请先取消匹配')


def _post(expense, user):
    """按费用单当前状态生成费用分录"""
    entry = JournalEntry.create_from_operating_expense(expense, user=user)
    if entry is None:
        raise ValueError(f'费用单 {expense.expense_number} 生成分录失败，请检查金额和科目')
    db.session.add(entry)
    # 先 flush 才拿得到主键
    db.session.flush()
    expense.journal_entry_id = entry.id


def confirm_unpaid(expense, user):
    """草稿 → 待支付"""
    if expense.status != 'draft':
        raise ValueError('只能确认草稿状态的费用单')
    expense.status = 'confirmed'
    _post(expense, user)


def confirm_paid(expense, user):
    """草稿 → 已付款（当场付清）"""
    if expense.status != 'draft':
        raise ValueError('只能确认草稿状态的费用单')
    expense.status = 'paid'
    expense.paid_date = expense.expense_date
    _post(expense, user)


def repost_paid(expense, user, reason, **fields):
    """已付款的费用单改内容：冲销原分录，按新内容重记"""
    if expense.status != 'paid' or get_payments(expense):
        raise ValueError(f'费用单 {expense.expense_number} 分开付款，请到运营费用页面处理')
    for entry in _active_entries(expense):
        _reverse(entry, user, reason)
    for key, value in fields.items():
        setattr(expense, key, value)
    expense.paid_date = expense.expense_date
    _post(expense, user)


def get_payments(expense):
    """仍有效的付款分录，一次付款一条"""
    return [e for e in _active_entries(expense) if (e.source_number or '').startswith(PAY_PREFIX)]


def pay(expense, paid_date, user, amount=None):
    """付款。amount 不传就付清剩余；付一部分时仍是待支付，付清才变已付款"""
    if expense.status != 'confirmed':
        raise ValueError('只能对待支付的费用单付款')
    if paid_date > date.today():
        raise ValueError('付款日期不能晚于今天')
    if paid_date < current_fiscal_year_start():
        raise ValueError('付款日期在以前财年，不能自动记账')

    remaining = expense.unpaid_amount
    amount = remaining if amount is None else amount
    if not 0 < amount <= remaining:
        raise ValueError(f'付款金额要大于 0，且不能超过未付的 {remaining:.2f}')

    payable = ChartOfAccount.get_by_code('2300')
    bank_id = expense.bank_account_id
    if not bank_id:
        bank = ChartOfAccount.get_by_code('1002')
        bank_id = bank.id if bank else None
    if not payable or not bank_id:
        raise ValueError('找不到科目 2300 或付款银行科目')

    entry = JournalEntry(
        entry_number=JournalEntry._generate_entry_number(),
        entry_date=paid_date,
        source_type='operating_expense',
        source_id=expense.id,
        source_number=_next_payment_number(expense),
        description=f'Payment - {expense.description}',
        currency=expense.currency or 'SGD',
        total_amount=amount,
        status='posted',
        posted_at=datetime.utcnow(),
        posted_by=user,
        created_by=user
    )
    entry.lines.append(JournalEntryLine(
        line_no=1, account_id=payable.id, debit=amount, credit=Decimal('0'),
        memo=expense.description))
    entry.lines.append(JournalEntryLine(
        line_no=2, account_id=bank_id, debit=Decimal('0'), credit=amount,
        memo=f'Payment for {expense.description}'))
    db.session.add(entry)
    db.session.flush()
    expense.paid_date = max(paid_date, expense.paid_date) if expense.paid_amount else paid_date
    expense.paid_amount = (expense.paid_amount or Decimal('0')) + amount
    if expense.paid_amount == expense.amount:
        expense.status = 'paid'


def _next_payment_number(expense):
    """第一次 PAY-单号，之后 PAY-单号-2、-3……"""
    count = JournalEntry.query.filter(
        JournalEntry.source_type == 'operating_expense',
        JournalEntry.source_id == expense.id,
        JournalEntry.source_number.like(f'{PAY_PREFIX}%')
    ).count()
    return f'{PAY_PREFIX}{expense.expense_number}' + (f'-{count + 1}' if count else '')


def undo_pay(expense, user, reason):
    """撤回全部付款 → 待支付，只冲付款分录"""
    _ensure_not_matched(expense)
    payments = get_payments(expense)
    if expense.status not in ('confirmed', 'paid') or not payments:
        raise ValueError(f'费用单 {expense.expense_number} 没有可撤回的付款')
    for entry in payments:
        _reverse(entry, user, reason)
    expense.status = 'confirmed'
    expense.paid_date = None
    expense.paid_amount = None


def change_account(expense, account, user):
    """待支付的费用单换科目：冲销原计提，按新科目重记"""
    if expense.status != 'confirmed':
        raise ValueError('只有待支付的费用单可以改科目')
    if expense.paid_amount:
        raise ValueError('已经付了一部分，请先撤回付款再改科目')
    if expense.expense_account_id == account.id:
        return
    if expense.expense_date < current_fiscal_year_start():
        raise ValueError('费用日期在以前财年，不能再改科目')
    for entry in _active_entries(expense):
        _reverse(entry, user, '修改费用科目')
    expense.expense_account_id = account.id
    _post(expense, user)


def cancel(expense, user, reason):
    """取消费用单，冲销全部有效分录（付款和计提）"""
    _ensure_not_matched(expense)
    if expense.status == 'confirmed' and expense.paid_amount:
        raise ValueError(f'费用单 {expense.expense_number} 已经付了一部分，请先撤回付款')
    for entry in _active_entries(expense):
        _reverse(entry, user, reason)
    expense.status = 'cancelled'
    expense.paid_date = None
    expense.paid_amount = None
