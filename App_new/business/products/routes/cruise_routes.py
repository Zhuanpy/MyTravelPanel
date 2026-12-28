# -*- coding: utf-8 -*-
"""
邮轮产品路由：上传代理报价 PDF -> 预览核对 -> 确认入库
"""

import os
from decimal import Decimal, InvalidOperation

from flask import current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from itsdangerous import BadData, URLSafeTimedSerializer

from App_new.exts import db
from App_new.business.products.models import ProductsUnified, ProductCategory
from App_new.business.products.services.cruise_i18n import DEFAULT_LANGUAGE, LANGUAGES, date_cn, translate, untranslated
from App_new.business.products.services.cruise_pdf_parser import CruiseParseError, parse_cruise_pdf
from App_new.business.products.services.cruise_quote_service import (
    build_print, build_view, find_matching_product, load_quote, save_quote, set_markup,
)
from App_new.utils.decorators import staff_only
from .products_routes import products_bp

# 预览结果签名后放在表单里带回，不落临时文件；超过 2 小时需重新上传
PREVIEW_MAX_AGE = 2 * 3600
MAX_PRINT_ROOMS = 6  # 报价单每间房一列，再多 A4 放不下
EDITABLE_FIELDS = ('product_name', 'product_name_en', 'ship_cn', 'ship_en', 'country')


def _serializer():
    return URLSafeTimedSerializer(current_app.config['SECRET_KEY'], salt='cruise-quote-preview')


def _get_cruise_product(product_id):
    return ProductsUnified.query.filter_by(
        id=product_id, product_category=ProductCategory.CRUISE).first_or_404()


@products_bp.route('/cruise/import', methods=['GET', 'POST'])
@login_required
@staff_only
def cruise_import():
    """上传报价 PDF 并预览；带 product_id 时默认更新该产品"""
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
    return render_template(
        'business/products/cruise/preview.html',
        quote=build_view(quote),
        payload=_serializer().dumps(quote),
        warnings=warnings,
        target=target or find_matching_product(quote),
    )


@products_bp.route('/cruise/import/confirm', methods=['POST'])
@login_required
@staff_only
def cruise_import_confirm():
    """确认入库：新建（草稿）或更新已有产品的报价"""
    try:
        quote = _serializer().loads(request.form.get('payload', ''), max_age=PREVIEW_MAX_AGE)
    except BadData:
        flash('预览已过期，请重新上传 PDF', 'error')
        return redirect(url_for('products.cruise_import'))

    for field in EDITABLE_FIELDS:
        quote[field] = request.form.get(field, '').strip()
    if not quote['product_name']:
        flash('产品名称不能为空，请重新上传', 'error')
        return redirect(url_for('products.cruise_import'))

    product_id = request.form.get('target_id', type=int)
    product = _get_cruise_product(product_id) if product_id else None
    try:
        product = save_quote(quote, product, current_user.username)
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('邮轮报价入库失败')
        flash('入库失败，数据未改动，请查看错误日志', 'error')
        return redirect(url_for('products.cruise_import', product_id=product_id))

    flash('报价已更新' if product_id else '邮轮产品已创建，当前为草稿，核对后再上架', 'success')
    return redirect(url_for('products.detail', product_id=product.id))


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
                           lang=lang, languages=LANGUAGES, missing=missing,
                           translate=translate, date_cn=date_cn, **data)
