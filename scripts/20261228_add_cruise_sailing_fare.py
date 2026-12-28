# -*- coding: utf-8 -*-
"""邮轮产品：新建航期表、舱价表，扩展表增加报价单字段

- products_cruise_sailing  航期（产品 × 出发日期）
- products_cruise_fare     舱价（航期 × 促销方案 × 舱型）
- products_cruise_ext      增加 promotions / quote_agent / quote_updated_on / quote_source_file
                           / markup_type / markup_value

运行方式: python scripts/20261228_add_cruise_sailing_fare.py

幂等，可重复执行。
"""

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import inspect, text
from App_new import create_app
from App_new.exts import db
from App_new.business.products.models import ProductsCruiseSailing, ProductsCruiseFare

app = create_app()

EXT_TABLE = 'products_cruise_ext'
EXT_COLUMNS = {
    'promotions': "TEXT NULL COMMENT '促销方案JSON：[{name, valid_until, note, cabins}]'",
    'quote_agent': "VARCHAR(200) NULL COMMENT '报价代理公司'",
    'quote_updated_on': "DATE NULL COMMENT '报价单更新日期'",
    'quote_source_file': "VARCHAR(255) NULL COMMENT '来源PDF文件名'",
    'markup_type': "VARCHAR(10) NULL COMMENT '利润方式：fixed=每人加固定金额 percent=按船费百分比'",
    'markup_value': "DECIMAL(10,2) NULL COMMENT '利润数值（金额或百分比）'",
}


def main():
    with app.app_context():
        with db.engine.begin() as conn:
            existing = {c['name'] for c in inspect(conn).get_columns(EXT_TABLE)}
            for name, ddl in EXT_COLUMNS.items():
                if name in existing:
                    print(f'[已存在] {EXT_TABLE}.{name}')
                    continue
                conn.execute(text(f'ALTER TABLE {EXT_TABLE} ADD COLUMN {name} {ddl}'))
                print(f'[新增] {EXT_TABLE}.{name}')

            # create_app 里的 create_all 可能已经建好，checkfirst 保证可重复执行
            for model in (ProductsCruiseSailing, ProductsCruiseFare):
                model.__table__.create(conn, checkfirst=True)
                print(f'[就绪] 表 {model.__tablename__}')


if __name__ == '__main__':
    main()
