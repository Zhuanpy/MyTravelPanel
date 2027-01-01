# -*- coding: utf-8 -*-
"""新增其他收入表 other_incomes

运行方式: python scripts/20270103_add_other_income.py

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
        from App_new.finance.models.other_income import OtherIncome
        try:
            OtherIncome.__table__.create(db.engine, checkfirst=True)
            print('[OK] 表 other_incomes 已就绪')
            return 0
        except Exception as e:
            print(f'[失败] {e}')
            return 1


if __name__ == '__main__':
    sys.exit(main())
