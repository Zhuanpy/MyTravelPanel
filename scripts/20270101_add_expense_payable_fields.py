# -*- coding: utf-8 -*-
"""operating_expenses 表新增两列，支持「待支付」状态和提成发放联动

- settlement_batch_id  费用单由哪张结算单生成
- paid_date            实际付款日期（待支付的为空；历史已付款的也为空，按费用日期算）

不改动已有费用单的数据。

运行方式: python scripts/20270101_add_expense_payable_fields.py

幂等，可重复执行。
"""

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import inspect, text

from App_new import create_app
from App_new.exts import db

TABLE = 'operating_expenses'

COLUMNS = {
    'settlement_batch_id': (
        "ADD COLUMN settlement_batch_id INT NULL COMMENT '来源结算单ID', "
        "ADD INDEX idx_oe_settlement_batch (settlement_batch_id), "
        "ADD CONSTRAINT fk_oe_settlement_batch FOREIGN KEY (settlement_batch_id) "
        "REFERENCES settlement_batches (id)"),
    'paid_date': "ADD COLUMN paid_date DATE NULL COMMENT '实际付款日期'",
}


def main():
    app = create_app()
    with app.app_context():
        existing = [c['name'] for c in inspect(db.engine).get_columns(TABLE)]
        for column, ddl in COLUMNS.items():
            if column in existing:
                print(f'[跳过] {TABLE}.{column} 已存在')
                continue
            try:
                db.session.execute(text(f'ALTER TABLE {TABLE} {ddl}'))
                db.session.commit()
                print(f'[OK] 已新增 {TABLE}.{column}')
            except Exception as e:
                db.session.rollback()
                print(f'[失败] {column}: {e}')
                return 1
        return 0


if __name__ == '__main__':
    sys.exit(main())
