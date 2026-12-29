# -*- coding: utf-8 -*-
"""公司表增加「负责维护同事」字段 customer_companies.maintainer_id

用于旅行社（供应商）的产品到期后，知道该由哪位同事去联系更新。
与 staff_id（所属员工，会限制可见范围）无关，仅表示分工。

运行方式: python scripts/20261229_add_company_maintainer.py

幂等，可重复执行。
"""

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import inspect, text
from App_new import create_app
from App_new.exts import db

app = create_app()

TABLE = 'customer_companies'
COLUMN = 'maintainer_id'
FK_NAME = 'fk_customer_companies_maintainer'


def main():
    with app.app_context():
        with db.engine.begin() as conn:
            inspector = inspect(conn)
            if COLUMN in {c['name'] for c in inspector.get_columns(TABLE)}:
                print(f'[已存在] {TABLE}.{COLUMN}')
            else:
                conn.execute(text(
                    f"ALTER TABLE {TABLE} ADD COLUMN {COLUMN} INT NULL COMMENT '负责维护同事ID（产品到期联系更新）'"))
                print(f'[新增] {TABLE}.{COLUMN}')

            has_fk = any(COLUMN in fk['constrained_columns'] for fk in inspect(conn).get_foreign_keys(TABLE))
            if has_fk:
                print('[已存在] 外键')
            else:
                conn.execute(text(
                    f'ALTER TABLE {TABLE} ADD CONSTRAINT {FK_NAME} FOREIGN KEY ({COLUMN}) REFERENCES auth_users (id)'))
                print(f'[新增] 外键 {FK_NAME}')


if __name__ == '__main__':
    main()
