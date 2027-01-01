# -*- coding: utf-8 -*-
"""OCBC 银行手续费：按流水自动生成费用单（6600）并关联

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
from App_new.finance.services.expense_posting import confirm_paid, current_fiscal_year_start

MATCH_TYPE = 'operating_expense'
CHARGE_ACCOUNT = '6600'
BANK_ACCOUNT = '1002'
# 总账的 1002 是公司的 OCBC 账户，UOB 是个人户，不在范围内
BANK_NAME = 'OCBC'
# 转账附言、刷卡商户名里也可能出现手续费字样；外币兑换费已经按 EO 记成本
NOT_CHARGE = ('PAYNOW', 'PURCHASE', 'CONVERSION FEE')
# 手工录过的费用，日期和流水允许差几天
DATE_TOLERANCE = timedelta(days=7)


def pending_query():
    """本财年还没匹配任何记录的手续费流水"""
    keywords = [k.keyword for k in BankStatementKeyword.query.filter_by(
        bank_name=BANK_NAME, keyword_type='bank_charge', is_active=True) if (k.keyword or '').strip()]
    text = BankTransaction.description
    return BankTransaction.query.join(BankStatement).filter(
        BankStatement.bank_name == BANK_NAME,
        BankTransaction.transaction_type == 'debit',
        BankTransaction.amount > 0,
        BankTransaction.transaction_date >= current_fiscal_year_start(),
        db.or_(db.false(), *[text.icontains(k, autoescape=True) for k in keywords]),
        *[~text.icontains(word) for word in NOT_CHARGE],
        db.or_(BankTransaction.reconciliation_status != 'matched',
               BankTransaction.reconciliation_status.is_(None)),
        BankTransaction.matched_receipt_id.is_(None),
        db.or_(BankTransaction.eo_id.is_(None), BankTransaction.eo_id == 0),
        ~db.session.query(BankTransactionMatch.id).filter(
            BankTransactionMatch.transaction_id == BankTransaction.id).exists()
    ).order_by(BankTransaction.transaction_date, BankTransaction.id)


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


def _create_expense(transaction, account, bank, user):
    expense = OperatingExpense(
        expense_number=OperatingExpense.generate_expense_number(),
        expense_date=transaction.transaction_date, expense_account_id=account.id,
        amount=transaction.amount, currency='SGD', payment_method='bank_transfer',
        bank_account_id=bank.id, payee_name=BANK_NAME,
        description=f'{BANK_NAME} Bank Charges {transaction.transaction_date:%b %Y}',
        remarks='按银行流水自动生成', status='draft', created_by=user)
    db.session.add(expense)
    db.session.flush()
    confirm_paid(expense, user)
    return expense


def record_all(user):
    """把待入账的手续费流水全部记账并关联

    已有费用单的只关联；手工分录记过的跳过，由人核对。
    """
    result = {'created': 0, 'linked': 0, 'total': Decimal('0'), 'skipped': []}
    account, bank = (ChartOfAccount.get_by_code(c) for c in (CHARGE_ACCOUNT, BANK_ACCOUNT))
    if not account or not bank:
        raise ValueError(f'找不到科目 {CHARGE_ACCOUNT} 或 {BANK_ACCOUNT}')
    for transaction in pending_query().with_for_update().all():
        expense = _existing_expense(transaction, account)
        if expense:
            result['linked'] += 1
        elif _has_manual_entry(transaction, account):
            result['skipped'].append(f'{transaction.transaction_date} {transaction.amount:.2f}')
            continue
        else:
            expense = _create_expense(transaction, account, bank, user)
            result['created'] += 1
            result['total'] += transaction.amount
        db.session.add(BankTransactionMatch(
            transaction_id=transaction.id, match_type=MATCH_TYPE, match_id=expense.id,
            allocated_amount=transaction.amount, created_by=user))
        transaction.reconciliation_status = 'matched'
        transaction.accounting_ref = expense.expense_number
        db.session.flush()
    return result


def summary(result):
    """给用户看的处理结果，没有手续费时返回空字符串"""
    parts = []
    if result['created']:
        parts.append(f"新入账 {result['created']} 笔，合计 {result['total']:.2f}")
    if result['linked']:
        parts.append(f"关联已有费用单 {result['linked']} 笔")
    if result['skipped']:
        parts.append('手工分录已记过、没有重复入账：' + '，'.join(result['skipped']))
    return '；'.join(parts)
