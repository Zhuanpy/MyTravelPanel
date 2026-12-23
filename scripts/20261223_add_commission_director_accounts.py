# -*- coding: utf-8 -*-
"""新增会计科目：7000 利润提成、7100 董事费用

都挂在 6000 Operating Expenses 下（二级科目），损益表归入「费用」。
代码已存在时跳过，不覆盖人工录入的内容。

运行方式: python scripts/20261223_add_commission_director_accounts.py

幂等，可重复执行。
"""

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from App_new import create_app
from App_new.exts import db
from App_new.finance.models.chart_of_account import ChartOfAccount

app = create_app()

ACCOUNTS = [
    ('7000', 'Profit Commission', '利润提成', '按项目利润计提给员工的提成'),
    ('7100', "Directors' Fees", '董事费用', '支付给董事的酬金'),
]


def main():
    with app.app_context():
        try:
            parent = ChartOfAccount.query.filter_by(code='6000').first()
            if not parent:
                raise RuntimeError('找不到上级科目 6000，请先初始化科目表')

            for code, name, name_cn, description in ACCOUNTS:
                existing = ChartOfAccount.query.filter_by(code=code).first()
                if existing:
                    print(f'[跳过] {code} 已存在: {existing.name} {existing.name_cn or ""}')
                    continue
                db.session.add(ChartOfAccount(
                    code=code,
                    name=name,
                    name_cn=name_cn,
                    account_type='expense',
                    balance_direction='debit',
                    parent_id=parent.id,
                    level=2,
                    is_system=False,
                    description=description,
                ))
                print(f'[新增] {code} {name} {name_cn}')
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise


if __name__ == '__main__':
    main()
