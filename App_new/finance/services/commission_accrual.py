# -*- coding: utf-8 -*-
"""年底提成计提

财年最后一天还欠员工的提成，要算进当年的费用和应付款：

  年末   借 7000/7100 提成费用   贷 2300 其他应付款
  次日   反向冲回

冲回后，新财年照常按结算单生成费用单、付款。最终金额和计提额的差额自动落在
新财年，不用改旧账，也不会重复计费用。

金额规则：
- 提成按整个项目的总利润算，不按单张发票拆；已结算的用结算时存下的数，没结算的按当前金额估算
- 收入跨两个财年的项目，按总账里各年实际入账的收入比例分
- 年末前已经付掉、或当年已经有费用单的不计提
"""

from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import case, func

from App_new.exts import db
from App_new.finance.models.chart_of_account import ChartOfAccount
from App_new.finance.models.commission_accrual import CommissionAccrual, CommissionAccrualLine
from App_new.finance.models.journal_entry import JournalEntry, JournalEntryLine
from App_new.finance.models.operating_expense import OperatingExpense
from App_new.finance.models.settlement_batch import SettlementBatch
from App_new.finance.services.commission_expense import COMMISSION_ACCOUNTS

CENT = Decimal('0.01')


def last_fiscal_year():
    """刚结束的财年 (第一天, 最后一天)。更早的年度已经审计，不允许计提"""
    from App_new.finance.services.expense_posting import current_fiscal_year_start
    start = current_fiscal_year_start()
    return start.replace(year=start.year - 1), start - timedelta(days=1)


def get_active_accrual(year_end):
    return CommissionAccrual.query.filter_by(year_end=year_end, status='posted').first()


def _revenue_by_year(start, end):
    """每个项目的收入: {header_id: {'before', 'within', 'after', 'reversed_after'}}

    以总账为准；总账里完全没有收入分录的项目，才按有效发票的日期和金额算。
    发票金额为 0 的项目也可能有亏损，结算时会从提成里扣，所以发票日在本财年的也要留下（zero_invoice）。
    """
    from App_new.business.projects.models.invoice import ProjectInvoice

    def buckets(day, amount):
        return [func.coalesce(func.sum(case((cond, amount), else_=0)), 0) for cond in (
            day < start, db.and_(day >= start, day <= end), day > end, db.and_(day > end, amount < 0))]

    header = func.coalesce(ProjectInvoice.header_id, JournalEntry.header_id)
    net = JournalEntryLine.credit - JournalEntryLine.debit
    ledger = db.session.query(header, *buckets(JournalEntry.entry_date, net)).select_from(JournalEntryLine).join(
        JournalEntry, JournalEntry.id == JournalEntryLine.entry_id
    ).join(ChartOfAccount, ChartOfAccount.id == JournalEntryLine.account_id).outerjoin(
        ProjectInvoice, ProjectInvoice.id == JournalEntry.source_id
    ).filter(
        JournalEntry.source_type == 'invoice', JournalEntry.status != 'draft',
        ChartOfAccount.account_type == 'income'
    ).group_by(header).all()
    invoices = db.session.query(
        ProjectInvoice.header_id, *buckets(ProjectInvoice.invoice_date, ProjectInvoice.amount)
    ).filter(ProjectInvoice.status != 'cancelled').group_by(ProjectInvoice.header_id).all()

    result = {}
    for rows in (invoices, ledger):   # 总账的后写，覆盖发票口径
        for row in rows:
            if row[0]:
                result[row[0]] = dict(zip(('before', 'within', 'after', 'reversed_after'),
                                          (Decimal(str(v)) for v in row[1:])))
    for (header_id,) in db.session.query(ProjectInvoice.header_id).filter(
            ProjectInvoice.status != 'cancelled', ProjectInvoice.invoice_date.between(start, end)).distinct():
        r = result[header_id]
        r['zero_invoice'] = not (r['before'] or r['within'] or r['after'])
    return result


def _ids(raw):
    return [int(x) for x in (raw or '').split(',') if x.strip().isdigit()]


def build_preview(start, end):
    """列出应计提的项目

    返回 {'rows', 'paid_count', 'paid_amount', 'older_count', 'older_amount', 'unbooked_batches'}
    older_*: 收入全在更早财年、到年末仍未付的提成，不属于本财年，只提示不计提
    row: header_id, hid, company, order_type, basis, share, staff[{user_id,name,amount}], amount, notes
    """
    from App_new.business.projects.models.project import ProjectHeader
    from App_new.finance.routes.statement_routes import _build_staff_name_map, _get_staff_list
    from App_new.finance.utils.profit_distribution import estimate_profit_distributions

    revenue = _revenue_by_year(start, end)
    header_ids = [hid for hid, r in revenue.items() if r['within'] > 0 or r['before'] > 0 or r.get('zero_invoice')]
    projects = ProjectHeader.query.options(db.joinedload(ProjectHeader.company)).filter(
        ProjectHeader.id.in_(header_ids or [-1])).order_by(ProjectHeader.id).all()

    batch_ids = {p.settlement_batch_id for p in projects if p.settlement_batch_id}
    batches = {b.id: b for b in SettlementBatch.query.filter(SettlementBatch.id.in_(batch_ids or [-1]))}
    expense_dates = {}   # 结算单 -> 最早的费用日期
    for batch_id, first in db.session.query(
            OperatingExpense.settlement_batch_id, func.min(OperatingExpense.expense_date)).filter(
            OperatingExpense.settlement_batch_id.in_(batch_ids or [-1]),
            OperatingExpense.status.in_(('confirmed', 'paid'))).group_by(OperatingExpense.settlement_batch_id):
        expense_dates[batch_id] = first

    estimates = estimate_profit_distributions([p.id for p in projects if not p.is_settled])
    names = _build_staff_name_map(_get_staff_list())

    rows, unbooked = [], {}
    paid_count, paid_amount = 0, Decimal('0')
    older_count, older_amount = 0, Decimal('0')
    for p in projects:
        r = revenue[p.id]
        is_older = r['within'] <= 0 and not r.get('zero_invoice')
        batch = batches.get(p.settlement_batch_id) if p.is_settled else None
        if p.is_settled:
            order_type = p.order_type
            operator, sales = (Decimal(str(v or 0)) for v in (p.operator_profit, p.sales_profit))
            basis = '已结算'
        else:
            e = estimates.get(p.id)
            if not e:
                continue
            order_type, operator, sales, basis = e['order_type'], e['operator'], e['sales'], '估算'

        if batch:
            paid_in_year = batch.is_paid_out and batch.payout_date and batch.payout_date.date() <= end
            expensed = expense_dates.get(batch.id)
            if (expensed and expensed <= end) or (paid_in_year and not expensed):
                if not is_older:
                    paid_count += 1
                    paid_amount += operator + sales
                continue
            if batch.is_paid_out and not expensed:
                unbooked[batch.id] = batch

        if is_older:
            # 年内作废到负数的也归在这里，本财年没有收入就不计提
            if operator + sales and r['before'] + r['within'] + r['after'] > 0:
                older_count += 1
                older_amount += operator + sales
            continue

        total = r['before'] + r['within'] + r['after']
        if r.get('zero_invoice'):
            share = Decimal('1')
        elif total <= 0:
            continue   # 年后全部冲掉了，没有收入
        else:
            share = min(r['within'] / total, Decimal('1'))

        staff = {}
        for ids, profit in ((_ids(p.operator_ids), operator), (_ids(p.salesperson_ids), sales)):
            for uid in ids:
                staff[uid] = staff.get(uid, Decimal('0')) + profit * share / len(ids)
        notes = []
        if p.is_settled and not order_type:
            notes.append('已结算但没有订单类型，提成可能漏算，请先补算')
        if (operator and not _ids(p.operator_ids)) or (sales and not _ids(p.salesperson_ids)):
            notes.append('没有指定员工，这部分不计提')
        if share < 1:
            notes.append(f'收入跨财年，计提 {share * 100:.1f}%')
        if r['reversed_after'] < 0:
            notes.append('年后有发票作废或重开，请确认是否归本财年')
        staff_rows = [{'user_id': uid, 'name': names.get(uid, f'ID:{uid}'), 'amount': amount.quantize(CENT)}
                      for uid, amount in staff.items()]
        amount = sum((s['amount'] for s in staff_rows), Decimal('0'))
        if not amount and not notes:
            continue
        rows.append({
            'header_id': p.id, 'hid': p.hid, 'company': p.company.company_name if p.company else '-',
            'order_type': order_type or '-', 'basis': basis, 'batch': batch,
            'share': share, 'staff': staff_rows, 'amount': amount, 'notes': notes,
        })

    return {'rows': rows, 'paid_count': paid_count, 'paid_amount': paid_amount,
            'older_count': older_count, 'older_amount': older_amount,
            'unbooked_batches': sorted(unbooked.values(), key=lambda b: b.batch_number)}


def summarize_staff(rows):
    """按员工合计；合计不大于 0 的没有应付，不计提"""
    people = {}
    for row in rows:
        for s in row['staff']:
            person = people.setdefault(s['user_id'], {**s, 'amount': Decimal('0'), 'projects': 0})
            person['amount'] += s['amount']
            person['projects'] += 1
    return sorted((p for p in people.values() if p['amount'] > 0), key=lambda p: -p['amount'])


def _entry(entry_date, number, description, lines, user):
    total = sum((debit for _, debit, _, _ in lines), Decimal('0'))
    entry = JournalEntry(
        entry_number=JournalEntry._generate_entry_number(), entry_date=entry_date,
        source_type='manual', source_number=number, description=description, currency='SGD',
        total_amount=total, status='posted', posted_at=datetime.utcnow(), posted_by=user, created_by=user)
    for no, (account_id, debit, credit, memo) in enumerate(lines, start=1):
        entry.lines.append(JournalEntryLine(line_no=no, account_id=account_id, debit=debit, credit=credit, memo=memo))
    db.session.add(entry)
    db.session.flush()
    return entry


def post_accrual(excluded, accounts, expected_total, user):
    """记账（不 commit）

    excluded        不计提的项目 ID
    accounts        {用户ID字符串: 7000 / 7100}
    expected_total  页面上看到的合计；和现在重算的不一致就拒绝，避免记成没看过的数
    """
    start, end = last_fiscal_year()
    payable = ChartOfAccount.query.filter_by(code='2300', is_active=True).with_for_update().first()
    if not payable:
        raise ValueError('找不到科目 2300 其他应付款')
    # 上面锁住了科目行，两个人同时点也只会记一次
    if get_active_accrual(end):
        raise ValueError('这个财年已经计提过，要重做请先撤回')

    excluded = set(excluded)
    rows = [r for r in build_preview(start, end)['rows'] if r['header_id'] not in excluded]
    people = summarize_staff(rows)
    total = sum((p['amount'] for p in people), Decimal('0'))
    if total <= 0:
        raise ValueError('没有需要计提的提成')
    if total != expected_total:
        raise ValueError(f'金额已变成 {total:.2f}，和页面上的 {expected_total:.2f} 不一致，请刷新后重新核对')

    chosen = {}
    for person in people:
        code = accounts.get(str(person['user_id'])) or '7000'
        account = ChartOfAccount.get_by_code(code) if code in COMMISSION_ACCOUNTS else None
        if not account:
            raise ValueError(f'提成科目 {code} 不可用')
        chosen[person['user_id']] = (code, account)

    zero = Decimal('0')
    number = f'COMM-ACCRUAL-FY{end.year}'
    title = f'Commission accrual FY{end.year}'
    debit = [(chosen[p['user_id']][1].id, p['amount'], zero, f"{title} - {p['name']}") for p in people]
    entry = _entry(end, number, title, debit + [(payable.id, zero, total, title)], user)
    reversal = _entry(
        end + timedelta(days=1), f'{number}-R', f'Reversal: {title}',
        [(payable.id, total, zero, f'Reversal: {title}')]
        + [(account_id, zero, amount, f'Reversal: {memo}') for account_id, amount, _, memo in debit], user)

    accrual = CommissionAccrual(
        year_end=end, total_amount=total, status='posted', entry_id=entry.id,
        reversal_entry_id=reversal.id, created_by=user)
    for r in rows:
        for s in r['staff']:
            if s['user_id'] in chosen:
                accrual.lines.append(CommissionAccrualLine(
                    header_id=r['header_id'], hid=r['hid'], order_type=r['order_type'], basis=r['basis'],
                    year_share=r['share'], user_id=s['user_id'], staff_name=s['name'],
                    account_code=chosen[s['user_id']][0], amount=s['amount']))
    db.session.add(accrual)
    db.session.flush()
    return accrual


def cancel_accrual(accrual_id, user):
    """撤回计提（不 commit）：两笔分录各按原日期冲销，两个财年都归零"""
    accrual = CommissionAccrual.query.filter_by(id=accrual_id).with_for_update().first()
    if not accrual or accrual.status != 'posted':
        raise ValueError('计提记录不存在或已撤回')
    if accrual.year_end != last_fiscal_year()[1]:
        raise ValueError('这个财年已经结束超过一年，不能再撤回')
    for entry in (accrual.entry, accrual.reversal_entry):
        entry.reverse(user=user, entry_date=entry.entry_date)
        db.session.flush()
    accrual.status = 'cancelled'
    accrual.cancelled_by = user
    accrual.cancelled_at = datetime.utcnow()
    return accrual
