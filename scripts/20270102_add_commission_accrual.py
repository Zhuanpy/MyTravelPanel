# -*- coding: utf-8 -*-
"""年底提成计提 + 费用单分次付款

- 新表 commission_accruals / commission_accrual_lines
- operating_expenses.paid_amount  分次付款已付金额（历史数据为空，不改动）

运行方式: python scripts/20270102_add_commission_accrual.py

幂等，可重复执行。
"""

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import inspect, text

from App_new import create_app
from App_new.exts import db


def main():
    app = create_app()
    with app.app_context():
        from App_new.finance.models.commission_accrual import CommissionAccrual, CommissionAccrualLine
        try:
            for model in (CommissionAccrual, CommissionAccrualLine):
                model.__table__.create(db.engine, checkfirst=True)
                print(f'[OK] 表 {model.__tablename__} 已就绪')

            columns = [c['name'] for c in inspect(db.engine).get_columns('operating_expenses')]
            if 'paid_amount' in columns:
                print('[跳过] operating_expenses.paid_amount 已存在')
            else:
                db.session.execute(text(
                    "ALTER TABLE operating_expenses ADD COLUMN paid_amount DECIMAL(12,2) NULL "
                    "COMMENT '分次付款已付金额'"))
                db.session.commit()
                print('[OK] 已新增 operating_expenses.paid_amount')
            return 0
        except Exception as e:
            db.session.rollback()
            print(f'[失败] {e}')
            return 1


if __name__ == '__main__':
    sys.exit(main())
