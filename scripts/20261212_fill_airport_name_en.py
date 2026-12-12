# -*- coding: utf-8 -*-
"""机场英文全称补全：airport_data.airport_name_en

库里 8600 多个机场，约 6900 个的 airport_name_en 只存了城市名或三字码
（如 TNA → "JINAN"），行程单上没法显示真正的英文机场名
（Jinan Yaoqiang International Airport）。

数据来源：OurAirports 公共数据集（public domain），已按三字码整理为
scripts/data/airport_names_en.json；同一三字码有多条时取规模最大的机场。

只改"占位值"：airport_name_en 为空、等于城市英文名、等于三字码，
或是旧系统导入的全大写无空格串（ATLANTICCITYINTL）的行。
人工录过真实英文名的行不动。

运行方式: python scripts/20261212_fill_airport_name_en.py

幂等，可重复执行。
"""

import sys
import os
import json
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from App_new import create_app
from App_new.exts import db
from App_new.business.flight.models.models import AirportData

app = create_app()

DATA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'airport_names_en.json')


def _norm(value):
    return (value or '').strip().upper()


def is_placeholder(airport):
    """英文名是否只是占位：空 / 城市名 / 三字码 / 旧系统导入的全大写无空格串
    （如 ATLANTICCITYINTL、ADDISABABA）。人工录入的正常英文名有大小写和空格，不会命中"""
    raw = (airport.airport_name_en or '').strip()
    name = raw.upper()
    if not name or name in (_norm(airport.city_name_en), _norm(airport.airport_IATA)):
        return True
    return raw == name and ' ' not in raw


def main():
    with open(DATA_FILE, encoding='utf-8') as f:
        names = json.load(f)

    with app.app_context():
        try:
            updated = 0
            for airport in AirportData.query.all():
                new_name = names.get(_norm(airport.airport_IATA))
                if not new_name or not is_placeholder(airport):
                    continue
                airport.airport_name_en = new_name[:100]
                updated += 1
            db.session.commit()
            print(f'[完成] 补全机场英文名 {updated} 条')
        except Exception:
            db.session.rollback()
            raise


if __name__ == '__main__':
    main()
