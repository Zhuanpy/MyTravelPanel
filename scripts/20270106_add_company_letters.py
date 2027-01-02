# -*- coding: utf-8 -*-
"""新增信件表 company_letters（信件生成器的历史信件）

运行方式: python scripts/20270106_add_company_letters.py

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
        from App_new.shared.models.company_letter import CompanyLetter
        try:
            CompanyLetter.__table__.create(db.engine, checkfirst=True)
            print('[OK] 表 company_letters 已就绪')
            return 0
        except Exception as e:
            print(f'[失败] {e}')
            return 1


if __name__ == '__main__':
    sys.exit(main())
