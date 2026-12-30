# -*- coding: utf-8 -*-
"""
公开页「旅游配套」筛选下拉选项（电脑版、手机版共用）

只列出有上架中且未过期产品的国家/城市，避免选了之后没有结果。
"""

from datetime import date

from sqlalchemy import or_

from App_new.exts import db
from App_new.business.tour.models.Packagemodels import Product, ProductCity


def get_package_filter_options(country='', city='', today=None):
    """返回 (国家列表, 城市列表)；选了国家时只返回该国家的城市

    城市取 Product.city_name，与列表页的城市筛选条件用同一个字段。
    当前已选中的值即使没有产品也保留，否则下拉框会显示成未选择，与实际筛选不符。
    """
    today = today or date.today()
    rows = db.session.query(
        ProductCity.country_name, Product.city_name
    ).select_from(Product).outerjoin(
        ProductCity, Product.city_id == ProductCity.id
    ).filter(
        or_(
            Product.product_status == 'active',
            Product.product_status.is_(None),
            Product.product_status == ''
        ),
        or_(Product.valid_until.is_(None), Product.valid_until >= today),
    ).distinct().all()

    countries = {r[0] for r in rows if r[0]}
    cities = {r[1] for r in rows if r[1] and (not country or r[0] == country)}
    if country:
        countries.add(country)
    if city:
        cities.add(city)
    return sorted(countries), sorted(cities)
