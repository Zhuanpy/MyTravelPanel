# -*- coding: utf-8 -*-
"""其他收入的记账：借 银行/现金，贷 收入科目

修改 = 冲销原分录后重记，作废 = 冲销。都用原日期，在同一期间内抵消。
以前财年的不能新增、修改、作废，避免动到已结账的年度。
这里的函数都不 commit，由调用方提交。
"""

from datetime import date, datetime
from decimal import Decimal

from App_new.exts import db
from App_new.finance.models.bank_transaction_match import BankTransactionMatch
from App_new.finance.models.chart_of_account import ChartOfAccount
from App_new.finance.models.journal_entry import JournalEntry, JournalEntryLine
from App_new.finance.models.other_income import OtherIncome
from App_new.finance.services.expense_posting import current_fiscal_year_start

# 客户订单的收入走发票，这里只放和订单无关的科目；金额按新币记，外币户不在这里
INCOME_ACCOUNTS = ('4900', '4200')
BANK_ACCOUNTS = ('1002', '1001')


class DuplicateIncome(ValueError):
    """疑似重复，需要用户确认"""


def account_options(codes):
    found = {a.code: a for a in ChartOfAccount.query.filter(
        ChartOfAccount.code.in_(codes), ChartOfAccount.is_active == True)}
    return [found[c] for c in codes if c in found]


def parse_common(raw, date_field, date_label):
    """校验日期、金额、描述，返回 (日期, 金额, 描述)；银行手续费也用"""
    try:
        day = datetime.strptime(str(raw.get(date_field) or ''), '%Y-%m-%d').date()
    except ValueError:
        raise ValueError(f'请填写{date_label}')
    if day > date.today():
        raise ValueError(f'{day}：{date_label}不能晚于今天')
    ensure_open(day)
    try:
        amount = Decimal(str(raw.get('amount'))).quantize(Decimal('0.01'))
    except ArithmeticError:
        raise ValueError(f'{day}：金额格式不正确')
    if not amount.is_finite() or not 0 < amount < Decimal('10000000000'):
        raise ValueError(f'{day}：金额必须大于 0')
    description = str(raw.get('description') or '').strip()
    if not description:
        raise ValueError(f'{day}：请填写描述')
    return day, amount, description[:200]


def parse_row(raw):
    """校验一行输入，返回可直接写入模型的字段"""
    income_date, amount, description = parse_common(raw, 'income_date', '到账日期')
    accounts = {}
    for field, codes, label in (('income_account_id', INCOME_ACCOUNTS, '收入科目'),
                                ('bank_account_id', BANK_ACCOUNTS, '到账账户')):
        account = next((a for a in account_options(codes) if str(a.id) == str(raw.get(field))), None)
        if not account:
            raise ValueError(f'{income_date}：请选择{label}')
        accounts[field] = account.id
    return {'income_date': income_date, 'amount': amount, 'description': description,
            'payer_name': str(raw.get('payer_name') or '').strip()[:100] or None, **accounts}


def ensure_open(day):
    start = current_fiscal_year_start()
    if day < start:
        raise ValueError(f'{day} 在以前财年（{start} 之前），不能在这里改动，请先问会计师')


def _ensure_unique(fields, exclude_id=None):
    """同一天、同账户、同金额的很可能是重复录入"""
    same = OtherIncome.query.filter(
        OtherIncome.status == 'posted', OtherIncome.income_date == fields['income_date'],
        OtherIncome.bank_account_id == fields['bank_account_id'], OtherIncome.amount == fields['amount'],
        OtherIncome.id != (exclude_id or 0)).first()
    if same:
        raise DuplicateIncome(f"{fields['income_date']} 已经有一笔 {fields['amount']:.2f}（{same.income_number}）")


def _is_linked(income):
    return BankTransactionMatch.query.filter_by(match_type='other_income', match_id=income.id).first() is not None


def _post(income, user):
    entry = JournalEntry(
        entry_number=JournalEntry._generate_entry_number(), entry_date=income.income_date,
        source_type='manual', source_id=income.id, source_number=income.income_number,
        description=f'Other Income - {income.description}', currency='SGD', total_amount=income.amount,
        status='posted', posted_at=datetime.utcnow(), posted_by=user, created_by=user)
    zero = Decimal('0')
    entry.lines.append(JournalEntryLine(line_no=1, account_id=income.bank_account_id,
                                        debit=income.amount, credit=zero, memo=income.description))
    entry.lines.append(JournalEntryLine(line_no=2, account_id=income.income_account_id,
                                        debit=zero, credit=income.amount, memo=income.description))
    db.session.add(entry)
    db.session.flush()
    income.journal_entry_id = entry.id


def _reverse(income, user):
    entry = income.journal_entry
    # 分录可能已在日记账页面被手工冲销，不能再冲一次
    if entry and entry.status == 'posted':
        entry.reverse(user=user, entry_date=entry.entry_date)
        db.session.flush()


def create(rows, user, allow_duplicate=False):
    """一次新增多笔，任何一笔有问题就全部不保存"""
    if not rows:
        raise ValueError('请至少填写一笔收入')
    created = []
    for raw in rows:
        fields = parse_row(raw)
        if not allow_duplicate:
            _ensure_unique(fields)
        income = OtherIncome(income_number=OtherIncome.generate_number(), created_by=user, **fields)
        db.session.add(income)
        db.session.flush()
        _post(income, user)
        created.append(income)
    return created


def _get_posted(income_id):
    income = OtherIncome.query.filter_by(id=income_id).with_for_update().first()
    if not income or income.status != 'posted':
        raise ValueError('这笔收入不存在或已作废，请刷新页面')
    ensure_open(income.income_date)
    return income


def update(income_id, raw, user, allow_duplicate=False):
    income = _get_posted(income_id)
    fields = parse_row(raw)
    if not allow_duplicate:
        _ensure_unique(fields, exclude_id=income.id)
    changed = {k for k, v in fields.items() if getattr(income, k) != v}
    if not changed:
        return income
    if changed & {'income_date', 'amount', 'bank_account_id'} and _is_linked(income):
        raise ValueError(f'{income.income_number} 已关联银行流水，要改日期、金额或账户，请先在银行流水页解除匹配')
    # 付款方不进分录，只改它时不用重记
    repost = changed != {'payer_name'}
    if repost:
        _reverse(income, user)
    for key, value in fields.items():
        setattr(income, key, value)
    income.updated_by = user
    if repost:
        _post(income, user)
    return income


def cancel(income_id, user):
    income = _get_posted(income_id)
    if _is_linked(income):
        raise ValueError(f'{income.income_number} 已关联银行流水，请先在银行流水页解除匹配再作废')
    _reverse(income, user)
    income.status = 'cancelled'
    income.updated_by = user
    return income
