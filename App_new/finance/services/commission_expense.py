# -*- coding: utf-8 -*-
"""结算单提成 → 运营费用单

创建结算单        每个员工生成一张「待支付」费用单
标记公司已结算    费用单变「已付款」，可以只付其中几个员工
撤回标记          变回「待支付」
撤销结算单        费用单取消并冲销

上线前的旧结算单没有费用单，标记时可选择补生成。记账细节见 expense_posting。
这里的函数都不 commit，由调用方和结算单状态放在同一个事务里提交。
"""

from decimal import Decimal

from App_new.exts import db
from App_new.finance.models.chart_of_account import ChartOfAccount
from App_new.finance.models.operating_expense import OperatingExpense
from App_new.finance.services import expense_posting

# 可选的费用科目：员工提成 / 董事费用
COMMISSION_ACCOUNTS = {'7000': 'Profit Commission', '7100': "Directors' Fees"}


def _get_account(code):
    if code not in COMMISSION_ACCOUNTS:
        raise ValueError(f'不支持的提成科目: {code}')
    account = ChartOfAccount.get_by_code(code)
    if not account:
        raise ValueError(f'找不到科目 {code}，请先在科目表添加')
    return account


def get_batch_expenses(batch_id):
    """结算单生成的、仍有效的费用单"""
    return OperatingExpense.query.filter(
        OperatingExpense.settlement_batch_id == batch_id,
        OperatingExpense.status != 'cancelled'
    ).order_by(OperatingExpense.id).all()


def _describe(code, payee, batch_number):
    return f'{COMMISSION_ACCOUNTS[code]} - {payee} - {batch_number}'


def create_batch_expenses(batch, person_rows, expense_date, user, accounts=None):
    """按员工生成待支付费用单，返回 (费用单列表, 跳过的员工姓名)

    accounts: {用户ID字符串: 科目代码}，没传的用 7000。
    合计为 0 或负数的员工没有应付的钱，跳过。
    """
    if get_batch_expenses(batch.id):
        raise ValueError('该结算单已有运营费用单，不能重复生成')

    accounts = accounts or {}
    created, skipped = [], []
    for row in person_rows:
        amount = Decimal(str(row['total_profit'])).quantize(Decimal('0.01'))
        if amount <= 0:
            skipped.append(row['name'])
            continue
        code = accounts.get(str(row['user_id'])) or '7000'
        expense = OperatingExpense(
            expense_number=OperatingExpense.generate_expense_number(),
            expense_date=expense_date,
            expense_account_id=_get_account(code).id,
            amount=amount,
            currency='SGD',
            payment_method='bank_transfer',
            payment_reference=batch.batch_number,
            payee_name=row['name'],
            description=_describe(code, row['name'], batch.batch_number),
            remarks=f"操作员 {row['operator_profit']:.2f} / 销售 {row['sales_profit']:.2f}，由结算单自动生成",
            status='draft',
            settlement_batch_id=batch.id,
            created_by=user
        )
        db.session.add(expense)
        db.session.flush()
        expense_posting.confirm_unpaid(expense, user)
        created.append(expense)
    return created, skipped


def match_person_expenses(person_rows, expenses):
    """给每个员工行挂上对应的费用单（row['expense']，没有则为 None）

    先按姓名对；员工后来改过名的对不上，再按金额对。
    """
    rest = list(expenses)
    for row in person_rows:
        row['expense'] = next((e for e in rest if e.payee_name == row['name']), None)
        if row['expense']:
            rest.remove(row['expense'])
    for row in person_rows:
        if row['expense'] is None and row['total_profit'] > 0:
            amount = Decimal(str(row['total_profit'])).quantize(Decimal('0.01'))
            row['expense'] = next((e for e in rest if e.amount == amount), None)
            if row['expense']:
                rest.remove(row['expense'])


def create_for_payout(batch, person_rows, paid_date, user, accounts=None):
    """旧结算单没有费用单：标记付款前给全部员工补生成（待支付）"""
    if paid_date < expense_posting.current_fiscal_year_start():
        raise ValueError('付款日期在以前财年，不能自动记账。'
                         '以前发过的提成请选择只做标记，不生成费用单')
    created, skipped = create_batch_expenses(batch, person_rows, paid_date, user, accounts)
    if not created:
        raise ValueError('这张结算单没有可发放的提成（员工合计为 0），请先核对利润分配；'
                         '也可以选择只做标记，不生成费用单')
    return created, skipped


def pay_expenses(expenses, paid_date, user, amount=None):
    """付掉指定的待支付费用单，返回本次付款合计

    amount 只付一部分，只能用于单张；不传就付清。
    """
    if amount is not None and len(expenses) != 1:
        raise ValueError('一次只能给一个员工付部分金额')
    total = Decimal('0')
    for expense in expenses:
        if expense.status != 'confirmed':
            raise ValueError(f'{expense.payee_name} 已经标记过已结算，请刷新页面')
        this_time = expense.unpaid_amount if amount is None else amount
        expense_posting.pay(expense, paid_date, user, this_time)
        total += this_time
    return total


def change_payment_date(expenses, paid_date, user):
    """修改付款日期：冲销原付款，按新日期重付。返回改动张数"""
    changed = [e for e in expenses if e.paid_date != paid_date]
    for expense in changed:
        if len(expense_posting.get_payments(expense)) > 1:
            raise ValueError(f'{expense.payee_name} 是分几次付的，不能统一改日期，请撤回后重新登记')
        paid = expense.paid_total
        expense_posting.undo_pay(expense, user, '付款日期修改')
        expense_posting.pay(expense, paid_date, user, paid)
    return len(changed)


def undo_payment(expenses, user):
    """撤回发放标记，费用单变回待支付"""
    for expense in expenses:
        expense_posting.undo_pay(expense, user, '撤回公司结算标记')


def cancel_batch_expenses(batch_id, user):
    """撤销结算单，费用单全部取消并冲销。返回张数"""
    expenses = get_batch_expenses(batch_id)
    for expense in expenses:
        expense_posting.cancel(expense, user, '撤销结算单')
    return len(expenses)


def change_batch_expense_account(batch, expense_id, code, user):
    """付款前修改某个员工的费用科目"""
    expense = OperatingExpense.query.filter_by(
        id=expense_id, settlement_batch_id=batch.id).first()
    if not expense:
        raise ValueError('费用单不属于这张结算单')
    # 描述会带进新分录，先改描述再重记
    account = _get_account(code)
    expense.description = _describe(code, expense.payee_name, batch.batch_number)
    expense_posting.change_account(expense, account, user)
    return expense
