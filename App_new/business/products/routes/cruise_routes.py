# -*- coding: utf-8 -*-
"""
邮轮产品路由：上传代理报价 PDF -> 预览核对 -> 确认入库
"""

import os
from datetime import datetime
from decimal import Decimal, InvalidOperation

from flask import current_app, flash, jsonify, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required
from itsdangerous import BadData, URLSafeTimedSerializer

from App_new.exts import db
from App_new.business.products.models import ProductsUnified, ProductCategory
from App_new.business.products.services.cruise_i18n import DEFAULT_LANGUAGE, LANGUAGES, date_cn, translate, untranslated
from App_new.business.products.services.cruise_package_service import (
    PackageError, export_package, import_package, match_products, read_package,
)
from App_new.business.products.services.cruise_pdf_parser import CruiseParseError, parse_cruise_pdf
from App_new.business.products.services.cruise_quote_service import (
    build_print, build_view, gallery_photos, load_quote, plan_import, save_by_route, set_markup, split_product,
)
from App_new.utils.decorators import staff_only
from .products_routes import filtered_products, products_bp

# 预览结果签名后放在表单里带回，不落临时文件；超过 2 小时需重新上传
PREVIEW_MAX_AGE = 2 * 3600
MAX_PRINT_ROOMS = 6  # 报价单每间房一列，再多 A4 放不下
EDITABLE_FIELDS = ('ship_cn', 'ship_en')


def _serializer():
    return URLSafeTimedSerializer(current_app.config['SECRET_KEY'], salt='cruise-quote-preview')


def _get_cruise_product(product_id):
    return ProductsUnified.query.filter_by(
        id=product_id, product_category=ProductCategory.CRUISE).first_or_404()


@products_bp.route('/cruise/import', methods=['GET', 'POST'])
@login_required
@staff_only
def cruise_import():
    """上传报价 PDF 并预览；按路线分别对应产品，带 product_id 时只用于核对是不是同一艘船"""
    product_id = request.values.get('product_id', type=int)
    target = _get_cruise_product(product_id) if product_id else None

    if request.method == 'GET':
        return render_template('business/products/cruise/import.html', target=target)

    file = request.files.get('pdf_file')
    if not file or not file.filename.lower().endswith('.pdf'):
        flash('请选择 PDF 文件', 'error')
        return redirect(url_for('products.cruise_import', product_id=product_id))
    try:
        quote = parse_cruise_pdf(file.read(), os.path.basename(file.filename))
    except CruiseParseError as e:
        flash(str(e), 'error')
        return redirect(url_for('products.cruise_import', product_id=product_id))

    warnings = quote.pop('warnings')
    if target and target.cruise_ext and target.cruise_ext.ship_name_en and (
            target.cruise_ext.ship_name_en, target.cruise_ext.cruise_nights) != (quote['ship_en'], quote['nights']):
        warnings.insert(0, f"这份报价是 {quote['ship_en']} {quote['nights']} 晚，"
                           f"和要更新的产品「{target.product_name}」不是同一艘船或晚数不同")
    plan = plan_import(quote)
    if plan['orphans']:
        warnings.insert(0, f"{len(plan['orphans'])} 个航期没有对应路线，不会保存：{'、'.join(plan['orphans'])}")
    if plan['missing']:
        warnings.append('这些已有产品的路线不在新报价里，价格不会更新，请检查是否要下架：'
                        + '、'.join(p.product_name for p in plan['missing']))
    return render_template(
        'business/products/cruise/preview.html',
        quote=build_view(quote),
        payload=_serializer().dumps(quote),
        warnings=warnings,
        plan=plan,
    )


@products_bp.route('/cruise/import/confirm', methods=['POST'])
@login_required
@staff_only
def cruise_import_confirm():
    """确认入库：每条路线一个产品，已有的更新报价，没有的新建"""
    try:
        quote = _serializer().loads(request.form.get('payload', ''), max_age=PREVIEW_MAX_AGE)
    except BadData:
        flash('预览已过期，请重新上传 PDF', 'error')
        return redirect(url_for('products.cruise_import'))

    for field in EDITABLE_FIELDS:
        quote[field] = request.form.get(field, '').strip()
    if not (quote['ship_cn'] or quote['ship_en']):
        flash('船名不能为空，请重新上传', 'error')
        return redirect(url_for('products.cruise_import'))

    try:
        saved = save_by_route(quote, current_user.username)
        drafts = sum(p.product_status == 'draft' for p in saved)
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('邮轮报价入库失败')
        flash('入库失败，数据未改动，请查看错误日志', 'error')
        return redirect(url_for('products.cruise_import'))

    flash(f'已保存 {len(saved)} 条路线' + (f'，其中 {drafts} 个是草稿，核对后再上架' if drafts else ''), 'success')
    return redirect(url_for('products.index', category=ProductCategory.CRUISE))


@products_bp.route('/cruise/<int:product_id>/split', methods=['POST'])
@login_required
@staff_only
def cruise_split(product_id):
    """把含多条路线的旧产品拆成每条路线一个产品"""
    product = _get_cruise_product(product_id)
    try:
        saved = split_product(product, current_user.username)
        db.session.commit()
    except ValueError as e:
        db.session.rollback()
        flash(str(e), 'error')
        return redirect(url_for('products.detail', product_id=product_id))
    except Exception:
        db.session.rollback()
        current_app.logger.exception('邮轮产品拆分失败')
        flash('拆分失败，数据未改动，请查看错误日志', 'error')
        return redirect(url_for('products.detail', product_id=product_id))
    flash(f'已按路线拆分为 {len(saved)} 个产品', 'success')
    return redirect(url_for('products.index', category=ProductCategory.CRUISE))


@products_bp.route('/cruise/export')
@login_required
@staff_only
def cruise_export():
    """导出邮轮产品包（zip）：带 ids 时导出勾选的，否则导出当前筛选出来的全部"""
    ids = request.args.getlist('ids', type=int)
    if ids:
        query = ProductsUnified.query.filter(ProductsUnified.id.in_(ids)).order_by(ProductsUnified.id)
    else:
        query, _ = filtered_products()
    products = query.filter(ProductsUnified.product_category == ProductCategory.CRUISE).all()
    if not products:
        flash('没有可导出的邮轮产品', 'error')
        return redirect(url_for('products.index', category=ProductCategory.CRUISE))

    package, missing = export_package(products)
    if missing:
        current_app.logger.warning('邮轮产品导出时缺少图片：%s', '、'.join(missing))
    return send_file(package, mimetype='application/zip', as_attachment=True,
                     download_name=f"cruise_products_{datetime.now().strftime('%Y%m%d_%H%M')}.zip")


@products_bp.route('/cruise/import-package', methods=['POST'])
@login_required
@staff_only
def cruise_import_package():
    """导入产品包；不带 confirm 时只返回清单，不写入"""
    file = request.files.get('file')
    if not file:
        return jsonify(success=False, message='请选择产品包（.zip）'), 400
    try:
        zf, manifest = read_package(file.read())
        if request.form.get('confirm') != '1':
            pairs, warnings = match_products(manifest)
            return jsonify(success=True, warnings=warnings, exported_at=manifest.get('exported_at'), products=[{
                'name': item['product'].get('product_name'), 'sailings': len(item.get('sailings') or []),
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
        current_app.logger.exception('邮轮产品包导入失败')
        return jsonify(success=False, message='导入失败，数据未改动，请查看错误日志'), 500
    return jsonify(success=True, **result)


@products_bp.route('/cruise/<int:product_id>/markup', methods=['POST'])
@login_required
@staff_only
def cruise_markup(product_id):
    """设置利润；数值留空表示取消"""
    product = _get_cruise_product(product_id)
    detail_url = url_for('products.detail', product_id=product_id)
    if load_quote(product) is None:
        flash('这个产品还没有导入报价，不能设置利润', 'error')
        return redirect(detail_url)

    markup_type = request.form.get('markup_type')
    raw = request.form.get('markup_value', '').strip()
    try:
        value = Decimal(raw).quantize(Decimal('0.01')) if raw else None
    except InvalidOperation:
        value = Decimal(-1)
    if markup_type not in ('fixed', 'percent') or (
            value is not None and (value.is_nan() or not 0 <= value <= 10000)):
        flash('利润请填 0 到 10000 之间的数字', 'error')
        return redirect(detail_url)

    try:
        set_markup(product, markup_type, value)
        product.updated_by = current_user.username
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('邮轮利润保存失败')
        flash('保存失败，数据未改动，请查看错误日志', 'error')
        return redirect(detail_url)
    flash('利润已取消' if value is None else '利润已保存，售价已更新', 'success')
    return redirect(detail_url)


@products_bp.route('/cruise/<int:product_id>/print')
@login_required
@staff_only
def cruise_print(product_id):
    """打印给客户的行程报价单（英文/中文/中英对照），选项都在查询参数里"""
    product = _get_cruise_product(product_id)
    args = request.args
    # 房间数变多时，新房间默认 2 人；变少时丢掉多余的
    room_count = min(max(args.get('rooms', 1, type=int), 1), MAX_PRINT_ROOMS)
    paxes = [min(max(n, 1), 4) for n in args.getlist('pax', type=int)]
    paxes = (paxes + [2] * room_count)[:room_count]
    data = build_print(
        product,
        route=args.get('route', ''),
        sailing_date=args.get('date', ''),
        promo_name=args.get('promo', ''),
        cabins=args.getlist('cabin'),
        paxes=paxes,
        room_cabins=args.getlist('room_cabin'),
        show_price=args.get('price', '1') != '0',
    )
    if data is None:
        flash('没有可打印的航期，请先导入报价', 'error')
        return redirect(url_for('products.detail', product_id=product_id))

    lang = args.get('lang', DEFAULT_LANGUAGE)
    if lang not in dict(LANGUAGES):
        lang = DEFAULT_LANGUAGE
    missing = []
    if lang != 'en':
        texts = [t for d in data['days'] for t in [d['title'], *d['items']]]
        texts += [data['sailing']['note'], *(product.includes or '').splitlines(), *data['notes']]
        if data['prices']:
            texts += [data['promo']['name'], data['promo']['note']]
        missing = untranslated(texts)
    return render_template('business/products/cruise/print.html', product=product, max_rooms=MAX_PRINT_ROOMS,
                           show_photos=args.get('photos', '1') != '0', photos=gallery_photos(product),
                           lang=lang, languages=LANGUAGES, missing=missing,
                           translate=translate, date_cn=date_cn, **data)
