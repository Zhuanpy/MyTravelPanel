# -*- coding: utf-8 -*-
"""银行流水匹配类型增加 other_income（其他收入）

运行方式: python scripts/20270104_add_other_income_match_type.py

幂等，可重复执行。
"""

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from App_new import create_app
from App_new.exts import db


def main():
    app = create_app()
    with app.app_context():
        try:
            column_type = db.session.execute(db.text(
                "SELECT COLUMN_TYPE FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = 'bank_transaction_matches' AND COLUMN_NAME = 'match_type'")).scalar()
            if isinstance(column_type, bytes):
                column_type = column_type.decode()
            if "'other_income'" in column_type:
                print('[跳过] match_type 已包含 other_income')
                return 0
            # 在现有枚举值后面追加，不改动已有的值
            new_type = column_type[:-1] + ",'other_income')"
            db.session.execute(db.text(
                f'ALTER TABLE bank_transaction_matches MODIFY COLUMN match_type {new_type} NOT NULL'))
            db.session.commit()
            print('[OK] match_type 已增加 other_income')
            return 0
        except Exception as e:
            db.session.rollback()
            print(f'[失败] {e}')
            return 1


if __name__ == '__main__':
    sys.exit(main())
