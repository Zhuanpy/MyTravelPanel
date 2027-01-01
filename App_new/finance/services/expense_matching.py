# -*- coding: utf-8 -*-
"""运营费用 ↔ 银行流水匹配

一张费用单可以分几次付，对应多笔流水；一笔流水也可以对应多张费用单。
能匹配的上限是「实际已付金额」，没付的部分不会有银行流水。
"""

from decimal import Decimal

from App_new.exts import db
from App_new.finance.models.bank_transaction_match import BankTransactionMatch
from App_new.finance.models.journal_entry import JournalEntry
from App_new.finance.models.operating_expense import OperatingExpense
from App_new.finance.services.expense_posting import PAY_PREFIX


def _payment_filter():
    return db.and_(
        JournalEntry.source_type == 'operating_expense',
        JournalEntry.source_number.like(f'{PAY_PREFIX}%'),
        JournalEntry.status == 'posted')


def matched_amount(expense_id, exclude_transaction_id=None):
    """已经匹配到银行流水的金额"""
    query = db.session.query(db.func.coalesce(db.func.sum(BankTransactionMatch.allocated_amount), 0)).filter(
        BankTransactionMatch.match_type == 'operating_expense',
        BankTransactionMatch.match_id == expense_id)
    if exclude_transaction_id:
        query = query.filter(BankTransactionMatch.transaction_id != exclude_transaction_id)
    return Decimal(str(query.scalar() or 0))


def paid_expenses(start_date=None, end_date=None):
    """付款日期在范围内、走银行转账的费用单

    给每张挂上 matched（已匹配金额）、remaining（未匹配金额）、
    payment_list（[(日期, 金额)]，自动匹配按单次付款比对）
    """
    bounds = lambda col: ([col >= start_date] if start_date else []) + ([col <= end_date] if end_date else [])
    query = OperatingExpense.query.filter(
        db.or_(OperatingExpense.status == 'paid',
               db.and_(OperatingExpense.status == 'confirmed', OperatingExpense.paid_amount > 0)),
        OperatingExpense.payment_method == 'bank_transfer')
    if start_date or end_date:
        # 分几次付的，任何一次落在范围内都算
        query = query.filter(db.or_(
            db.and_(*bounds(OperatingExpense.cash_date)),
            db.session.query(JournalEntry.id).filter(
                _payment_filter(), JournalEntry.source_id == OperatingExpense.id,
                *bounds(JournalEntry.entry_date)).exists()))
    expenses = query.order_by(OperatingExpense.cash_date.desc(), OperatingExpense.id.desc()).all()

    ids = [e.id for e in expenses] or [-1]
    matched = dict(db.session.query(
        BankTransactionMatch.match_id, db.func.sum(BankTransactionMatch.allocated_amount)
    ).filter(BankTransactionMatch.match_type == 'operating_expense',
             BankTransactionMatch.match_id.in_(ids)).group_by(BankTransactionMatch.match_id).all())
    payments = {}
    for source_id, paid_on, amount in db.session.query(
            JournalEntry.source_id, JournalEntry.entry_date, JournalEntry.total_amount
    ).filter(_payment_filter(), JournalEntry.source_id.in_(ids)):
        payments.setdefault(source_id, []).append((paid_on, amount))

    for e in expenses:
        e.matched = Decimal(str(matched.get(e.id) or 0))
        e.remaining = max(e.paid_total - e.matched, Decimal('0'))
        # 草稿直接付款的没有单独的付款分录
        e.payment_list = payments.get(e.id) or [(e.cash_date, e.paid_total)]
    return expenses


def check_allocation(expense, transaction_id, amount):
    """匹配前校验：不能超过已付且未匹配的金额"""
    left = expense.paid_total - matched_amount(expense.id, exclude_transaction_id=transaction_id)
    if left <= 0:
        raise ValueError(f'{expense.expense_number} 已付的金额都匹配过了'
                         if expense.paid_total else f'{expense.expense_number} 还没有付款，不能匹配')
    if amount > left + Decimal('0.01'):
        raise ValueError(f'{expense.expense_number} 只剩 {left:.2f} 可匹配')
    return left
