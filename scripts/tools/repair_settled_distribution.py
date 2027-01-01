# -*- coding: utf-8 -*-
"""补算已结算项目缺失的订单类型和利润分配

旧版结算直接读存量字段，没点过「计算利润分配」的项目会带着空类型和 0 分成入账。
这里只补缺失的，已经有分成的一律不改，只列出来供人工判断：

  会修   分成全为 0/空，但项目有盈亏；或订单类型为空
  只列   已有分成，但和按当前金额算的不一致（可能是结算后改过价）
  跳过   结算单已标记「公司已结算」，或已生成提成费用单（钱或账已经定了）

修完后按项目重新汇总受影响结算单的合计。

运行方式（默认只预览，加 --apply 才写库）:
    python scripts/tools/repair_settled_distribution.py
    python scripts/tools/repair_settled_distribution.py --apply
"""

import argparse
import os
import sys
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from App_new import create_app
from App_new.exts import db


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--apply', action='store_true', help='写入数据库，不加只预览')
    args = parser.parse_args()

    app = create_app()
    with app.app_context():
        from App_new.business.projects.models.project import ProjectHeader
        from App_new.finance.models.settlement_batch import SettlementBatch
        from App_new.finance.services.commission_expense import get_batch_expenses
        from App_new.finance.utils.profit_distribution import estimate_profit_distributions

        batches = {b.id: b for b in SettlementBatch.query.filter_by(status='confirmed')}
        projects = ProjectHeader.query.filter(
            ProjectHeader.is_settled == True,
            ProjectHeader.settlement_batch_id.in_(list(batches) or [-1])
        ).order_by(ProjectHeader.settlement_batch_id, ProjectHeader.id).all()
        expected = estimate_profit_distributions([p.id for p in projects])

        fix, differ, locked = {}, [], set()
        for p in projects:
            e = expected.get(p.id)
            if e is None:
                continue
            stored = [Decimal(str(v or 0)) for v in (p.operator_profit, p.sales_profit, p.company_profit)]
            target = [e['operator'], e['sales'], e['company']]
            missing = (not any(stored) and any(target)) or not p.order_type
            if missing and (not any(stored) or stored == target):
                fix.setdefault(p.settlement_batch_id, []).append((p, e))
            elif stored != target:
                differ.append((p, sum(stored[:2]), sum(target[:2])))

        for batch_id in list(fix):
            batch = batches[batch_id]
            if batch.is_paid_out or get_batch_expenses(batch_id):
                locked.add(batch.batch_number)
                del fix[batch_id]

        count, added = 0, Decimal('0')
        for batch_id, items in fix.items():
            batch = batches[batch_id]
            before = batch.total_operator_profit + batch.total_sales_profit
            for p, e in items:
                p.order_type = e['order_type']
                p.operator_profit, p.sales_profit, p.company_profit = e['operator'], e['sales'], e['company']
            count += len(items)
            members = [p for p in projects if p.settlement_batch_id == batch_id]
            batch.total_operator_profit = sum(Decimal(str(p.operator_profit or 0)) for p in members)
            batch.total_sales_profit = sum(Decimal(str(p.sales_profit or 0)) for p in members)
            batch.total_company_profit = sum(Decimal(str(p.company_profit or 0)) for p in members)
            after = batch.total_operator_profit + batch.total_sales_profit
            added += after - before
            gap = batch.total_profit - after - batch.total_company_profit
            print(f'{batch.batch_number} (id {batch_id}): 修 {len(items)}/{len(members)} 个项目，'
                  f'员工提成 {before} -> {after}，公司 {batch.total_company_profit}，'
                  f'结算单利润 {batch.total_profit}，差 {gap}')

        print(f'共 {len(fix)} 张结算单、{count} 个项目，员工提成增加 {added}')
        if locked:
            print('跳过（已付款或已有费用单）：' + '、'.join(sorted(locked)))
        for p, old, new in differ:
            print(f'只列不改：{p.hid}（{batches[p.settlement_batch_id].batch_number}）'
                  f'员工提成 存 {old}，按当前金额 {new}')

        if args.apply:
            db.session.commit()
            print('[OK] 已写入')
        else:
            db.session.rollback()
            print('[预览] 未写入，确认后加 --apply')


if __name__ == '__main__':
    main()
