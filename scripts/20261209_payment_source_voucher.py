# -*- coding: utf-8 -*-
"""供应商付款：payment_source 增加 voucher（代金券/Voucher 抵付）

批量付款页原来只有「银行 / 预付」两种来源。有些 EO 是用供应商给的 voucher
抵付的：既不走银行（没有流水可匹配），也不扣预付余额，只是一个付款方式标记。

    bank        银行付款
    prepayment  预付账款
    mixed       混合付款
    voucher     Voucher 抵付（新增）

只扩枚举，不动存量数据。

运行方式: python scripts/20261209_payment_source_voucher.py

幂等，可重复执行。
"""

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import inspect, text
from App_new import create_app
from App_new.exts import db

app = create_app()

TABLE = 'supplier_payments'
COLUMN = 'payment_source'
DDL = ("ENUM('bank','prepayment','mixed','voucher') NOT NULL DEFAULT 'bank' "
       "COMMENT '付款来源：银行/预付账款/混合/Voucher'")


def main():
    with app.app_context():
        with db.engine.begin() as conn:
            inspector = inspect(conn)
            if not inspector.has_table(TABLE):
                print(f'[跳过] 表 {TABLE} 不存在')
                return

            col_type = conn.execute(text(
                "SELECT COLUMN_TYPE FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :t AND COLUMN_NAME = :c"
            ), {'t': TABLE, 'c': COLUMN}).scalar()

            if col_type is None:
                print(f'[跳过] 列 {TABLE}.{COLUMN} 不存在')
                return

            if "'voucher'" in col_type:
                print(f'[已存在] {TABLE}.{COLUMN} 已含 voucher：{col_type}')
            else:
                conn.execute(text(f'ALTER TABLE {TABLE} MODIFY COLUMN {COLUMN} {DDL}'))
                print(f'[修改] {TABLE}.{COLUMN}：{col_type} -> 增加 voucher')

            rows = conn.execute(text(
                f'SELECT {COLUMN}, COUNT(*) FROM {TABLE} GROUP BY {COLUMN}'
            )).fetchall()
            print('[完成] 各来源数量：' + '，'.join(f'{r[0]}={r[1]}' for r in rows))


if __name__ == '__main__':
    main()
