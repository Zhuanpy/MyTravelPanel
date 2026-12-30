# -*- coding: utf-8 -*-
"""城市「民丹岛」合并到「Bintan」（与 Bali、Batam 一致用英文名，中文放显示名）

涉及 package_products、products_unified、travel_products_city；
不改产品名称、描述、目的地等文字内容。

运行方式: python scripts/20261230_merge_bintan_city.py

幂等，可重复执行。
"""

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import text
from App_new import create_app
from App_new.exts import db

app = create_app()

OLD, NEW = '民丹岛', 'Bintan'


def main():
    with app.app_context():
        with db.engine.begin() as conn:  # 整体一个事务，出错自动回滚
            def city_id(name):
                return conn.execute(text(
                    'SELECT id FROM travel_products_city WHERE city_name = :n'), {'n': name}).scalar()

            old_id, new_id = city_id(OLD), city_id(NEW)
            if old_id and new_id:
                n = conn.execute(text(
                    'UPDATE package_products SET city_id = :new_id, city_name = :new '
                    'WHERE city_id = :old_id OR city_name = :old'),
                    {'new_id': new_id, 'new': NEW, 'old_id': old_id, 'old': OLD}).rowcount
                conn.execute(text('DELETE FROM travel_products_city WHERE id = :i'), {'i': old_id})
                print(f'[合并] 产品 {n} 个，删除重复城市 id={old_id}')
            elif old_id:
                # 只有中文名那条：直接改名，产品的 city_name 由外键级联更新
                conn.execute(text(
                    'UPDATE travel_products_city SET city_name = :new, display_name = :old WHERE id = :i'),
                    {'new': NEW, 'old': OLD, 'i': old_id})
                print(f'[改名] 城市 id={old_id}')
            else:
                print('[已处理] 没有重复城市')

            # 保证显示名是中文，搜索和录入时输入「民丹岛」才能对应到 Bintan
            conn.execute(text(
                "UPDATE travel_products_city SET display_name = :old "
                "WHERE city_name = :new AND (display_name IS NULL OR display_name IN ('', :new))"),
                {'new': NEW, 'old': OLD})

            n = conn.execute(text(
                "UPDATE products_unified SET city = :new WHERE city = :old AND product_category = 'tour'"),
                {'new': NEW, 'old': OLD}).rowcount
            print(f'[统一产品表] 更新 {n} 个')


if __name__ == '__main__':
    main()
