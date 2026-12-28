# -*- coding: utf-8 -*-
"""
产品包路由：产品中心各分类的一键导出、导入
"""

from datetime import datetime

from flask import current_app, flash, jsonify, redirect, request, send_file, url_for
from flask_login import current_user, login_required

from App_new.exts import db
from App_new.business.products.models import ProductsUnified, ProductCategory
from App_new.business.products.services.product_package_service import (
    PackageError, export_package, import_package, match_products, read_package,
)
from App_new.utils.decorators import staff_only
from .products_routes import filtered_products, products_bp


@products_bp.route('/package/export')
@login_required
@staff_only
def package_export():
    """导出产品包（zip）：带 ids 时导出勾选的，否则导出当前筛选出来的全部"""
    category = request.args.get('category', '')
    if category not in dict(ProductCategory.CHOICES):
        flash('请先选择产品分类，再导出', 'error')
        return redirect(url_for('products.index'))
    ids = request.args.getlist('ids', type=int)
    if ids:
        query = ProductsUnified.query.filter(ProductsUnified.id.in_(ids)).order_by(ProductsUnified.id)
    else:
        query, *_ = filtered_products()
    products = query.filter(ProductsUnified.product_category == category).all()
    if not products:
        flash('没有可导出的产品', 'error')
        return redirect(url_for('products.index', category=category))

    if category == ProductCategory.TOUR:
        # 旅游线路的行程、价格方案在旅游模块，沿用那边的批量包
        from App_new.business.tour.models.Packagemodels import Product
        from App_new.business.tour.routes.tour_products import send_product_bundle
        by_id = {t.id: t for t in Product.query.filter(Product.id.in_([p.ext_table_id for p in products]))}
        return send_product_bundle([by_id[p.ext_table_id] for p in products if p.ext_table_id in by_id])

    package, missing = export_package(products)
    if missing:
        current_app.logger.warning('产品导出时缺少图片：%s', '、'.join(missing))
    return send_file(package, mimetype='application/zip', as_attachment=True,
                     download_name=f"{category}_products_{len(products)}_{datetime.now().strftime('%Y%m%d_%H%M')}.zip")


def _content_summary(item):
    """清单里显示的内容数量"""
    if item['category'] == ProductCategory.CRUISE:
        return f"{len(item.get('sailings') or [])} 个航期"
    if item.get('visa'):
        return f"{len(item['visa'].get('identities') or [])} 种身份，{len(item['visa'].get('documents') or [])} 份资料清单"
    if item.get('variants'):
        return f"{len(item['variants'])} 个票种"
    return '-'


@products_bp.route('/package/import', methods=['POST'])
@login_required
@staff_only
def package_import():
    """导入产品包（旅游线路除外）；不带 confirm 时只返回清单，不写入"""
    file = request.files.get('file')
    if not file:
        return jsonify(success=False, message='请选择产品包（.zip）'), 400
    try:
        zf, manifest = read_package(file.read())
        labels = dict(ProductCategory.CHOICES)
        for category in {i['category'] for i in manifest['products']} - {request.form.get('category')}:
            raise PackageError(f'这是「{labels[category]}」的产品包，请到「{labels[category]}」分类导入')
        if request.form.get('confirm') != '1':
            pairs, warnings = match_products(manifest)
            return jsonify(success=True, warnings=warnings, exported_at=manifest.get('exported_at'), products=[{
                'name': item['product'].get('product_name'), 'content': _content_summary(item),
                'images': len(set(item.get('gallery') or []) | ({item['cover']} if item.get('cover') else set())),
                'images_lost': bool(item.get('gallery_lost')),
                'target': product.product_code if product else None,
                'target_name': product.product_name if product else None,
            } for item, product in pairs])
        result = import_package(zf, manifest, current_user.username, sync_status=request.form.get('sync_status') == '1')
    except PackageError as e:
        return jsonify(success=False, message=str(e)), 400
    except Exception:
        db.session.rollback()
        current_app.logger.exception('产品包导入失败')
        return jsonify(success=False, message='导入失败，数据未改动，请查看错误日志'), 500
    return jsonify(success=True, **result)
