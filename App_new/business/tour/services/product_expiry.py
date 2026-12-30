# -*- coding: utf-8 -*-
"""
旅游产品过期自动下架（定时任务和员工产品列表页共用）
"""

from datetime import date

from sqlalchemy import or_

from App_new.exts import db
from App_new.business.tour.models.Packagemodels import Product
from App_new.business.products.models.products_unified import ProductsUnified, ProductCategory


def delist_expired_products(today=None):
    """把已过期仍在上架的产品改为下架，并同步统一产品表，返回本次下架的产品名列表

    有效期当天仍算有效；草稿不处理。续期会重新上架，不受影响。
    """
    today = today or date.today()
    try:
        expired = Product.query.filter(
            or_(
                Product.product_status == 'active',
                Product.product_status.is_(None),
                Product.product_status == ''
            ),
            Product.valid_until < today,
        ).all()
        names = [p.product_name for p in expired]
        for p in expired:
            p.product_status = 'inactive'
        db.session.flush()

        # 统一产品表只改状态；连同以前下架时漏同步的一起补上
        expired_ids = [r[0] for r in db.session.query(Product.id).filter(
            Product.product_status == 'inactive', Product.valid_until < today)]
        if expired_ids:
            ProductsUnified.query.filter(
                ProductsUnified.product_category == ProductCategory.TOUR,
                ProductsUnified.ext_table_id.in_(expired_ids),
                ProductsUnified.product_status == 'active',
            ).update({'product_status': 'inactive'}, synchronize_session=False)
        db.session.commit()
        return names
    except Exception:
        db.session.rollback()
        raise
