# -*- coding: utf-8 -*-
"""
首页「精选旅游产品」选品

产品常常是同一家供应商一次性批量导入的，按上传时间取前几个会全是同一个地方、
同一家公司。这里改为分散挑选：手动标了精选的优先，其余在国家、供应商、城市之间
轮流取，条件相同的按日期随机，每天自动换一批。
"""

import random
from collections import Counter
from datetime import date

from sqlalchemy import or_

from App_new.exts import db
from App_new.business.tour.models.Packagemodels import Product, ProductCity


def pick_diverse(rows, limit, seed):
    """从候选里分散挑选，返回选中的行（顺序即展示顺序）

    rows 需有 id / is_featured / country / city / supplier_id / cover_image 属性。
    seed 相同则结果相同，保证多个 worker、同一天内刷新看到的一致。
    """
    pool = sorted(rows, key=lambda r: r.id)
    random.Random(seed).shuffle(pool)

    countries, suppliers, cities = Counter(), Counter(), Counter()
    picked = []

    def cost(row):
        # 已选过的国家/供应商扣分最重，其次是城市；没封面图的稍微靠后
        repeat = (countries[row.country] * 2
                  + suppliers[row.supplier_id] * 2
                  + cities[row.city])
        return (not row.is_featured, repeat + (0 if row.cover_image else 1))

    while pool and len(picked) < limit:
        best = min(pool, key=cost)  # 同分取靠前的，即打乱后的随机顺序
        pool.remove(best)
        picked.append(best)
        countries[best.country] += 1
        suppliers[best.supplier_id] += 1
        cities[best.city] += 1

    return picked


def get_featured_products(limit=6, today=None):
    """首页精选产品：上架中且未过期，按 pick_diverse 分散挑选"""
    today = today or date.today()
    # 先只取挑选用的几列，避免把所有产品的长文本都读出来
    rows = db.session.query(
        Product.id,
        Product.is_featured,
        Product.supplier_id,
        Product.cover_image,
        ProductCity.country_name.label('country'),
        db.func.coalesce(Product.city_name, Product.destination_city).label('city'),
    ).outerjoin(ProductCity, Product.city_id == ProductCity.id).filter(
        or_(
            Product.product_status == 'active',
            Product.product_status.is_(None),
            Product.product_status == ''
        ),
        or_(Product.valid_until.is_(None), Product.valid_until >= today),
    ).all()

    ids = [r.id for r in pick_diverse(rows, limit, seed=today.toordinal())]
    if not ids:
        return []
    products = {p.id: p for p in Product.query.filter(Product.id.in_(ids)).all()}
    return [products[i] for i in ids if i in products]
