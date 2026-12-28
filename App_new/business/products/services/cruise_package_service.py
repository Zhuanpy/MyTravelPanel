# -*- coding: utf-8 -*-
"""
邮轮产品包：本地导出 zip，到服务器导入还原

zip 结构：products.json + images/<文件>
- 内容含成本价、利润和代理名称，只供内部使用
- 同船、同晚数、同路线视为同一个产品，导入时更新；否则新建
- 图片按原文件名还原到图片库，内容相同的不重复保存，重复导入结果一致
"""

import hashlib
import io
import json
import os
import zipfile
from datetime import date, datetime, time
from decimal import Decimal

from flask import current_app
from PIL import Image
from werkzeug.utils import secure_filename

from App_new.exts import db
from App_new.business.products.models import (
    ProductsUnified, ProductCategory, ProductsCruiseExt, ProductsCruiseSailing, ProductsCruiseFare,
)
from App_new.business.products.services.cruise_quote_service import _route_key, _saved_routes

PACKAGE_FORMAT = 'joyesc-cruise-products'
PACKAGE_VERSION = 1
IMAGE_FOLDER = 'uploads/image_library'
IMAGE_TYPES = {'.jpg', '.jpeg', '.png', '.gif', '.webp'}
MAX_UNPACKED = 80 * 1024 * 1024  # 解压后总大小上限，防止异常压缩包占满内存

# 不随包走的字段：各服务器自己的 id、统计、时间，以及需要单独处理的
_SKIP_PRODUCT = {'id', 'product_code', 'product_category', 'product_status', 'supplier_id', 'parent_id', 'ext_table_id',
                 'cover_image', 'gallery_images', 'view_count', 'sale_count', 'favorite_count',
                 'created_at', 'updated_at', 'created_by', 'updated_by'}
_SKIP_EXT = {'id', 'product_id', 'created_at', 'updated_at'}
_SKIP_SAILING = {'id', 'product_id'}
_SKIP_FARE = {'id', 'sailing_id'}


class PackageError(Exception):
    """产品包无法导入，消息直接显示给用户"""


# ---------- 字段读写 ----------

def _dump(row, skip):
    data = {}
    for column in row.__table__.columns:
        if column.name not in skip:
            value = getattr(row, column.name)
            if isinstance(value, Decimal):
                value = str(value)
            elif isinstance(value, (date, datetime, time)):
                value = value.isoformat()
            data[column.name] = value
    return data


def _load(row, data, skip):
    """把包里的值写回；包里没有的字段不动，本系统没有的字段忽略"""
    for column in row.__table__.columns:
        if column.name in skip or column.name not in data:
            continue
        value = data[column.name]
        kind = column.type.python_type
        if value is not None and kind in (date, datetime, time):
            value = kind.fromisoformat(value)
        elif value is not None and kind is Decimal:
            value = Decimal(value)
        setattr(row, column.name, value)
    return row


def _gallery(product):
    try:
        return [p for p in json.loads(product.gallery_images or '[]') if isinstance(p, str) and p]
    except ValueError:
        return []


# ---------- 导出 ----------

def export_package(products):
    """返回 (zip 的 BytesIO, 本机已丢失的图片路径列表)"""
    from App_new.business.tour.models.Packagemodels import ImageLibrary
    images, missing, output = {}, [], io.BytesIO()
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as zf:

        def pack(path):
            """图片放进包里，返回包内文件名；本机没有这个文件时返回 None"""
            if not path:
                return None
            if path not in images:
                full = os.path.join(current_app.static_folder, path)
                if not os.path.isfile(full):
                    if path not in missing:
                        missing.append(path)
                    return None
                name = f'{len(images) + 1:02d}_{os.path.basename(path)}'
                zf.write(full, 'images/' + name)
                record = ImageLibrary.query.filter_by(image_path=path).first()
                images[path] = {'file': name, 'name': os.path.basename(path),
                                'title': record.title if record else None, 'tags': record.tags if record else None,
                                'category': record.category if record else None}
            return images[path]['file']

        items = []
        for product in products:
            gallery = _gallery(product)
            packed = [pack(p) for p in gallery]
            cover = pack(product.cover_image)
            items.append({
                'product_code': product.product_code, 'product_status': product.product_status,
                'supplier_name': product.supplier.company_name if product.supplier else None,
                'product': _dump(product, _SKIP_PRODUCT),
                'ext': _dump(product.cruise_ext, _SKIP_EXT) if product.cruise_ext else None,
                'sailings': [{**_dump(s, _SKIP_SAILING), 'fares': [_dump(f, _SKIP_FARE) for f in s.fares]}
                             for s in product.cruise_sailings],
                'cover': cover, 'gallery': [p for p in packed if p],
                'gallery_lost': None in packed,  # 有照片在导出的电脑上已丢失
            })
        zf.writestr('products.json', json.dumps({
            'format': PACKAGE_FORMAT, 'version': PACKAGE_VERSION, 'exported_at': datetime.now().isoformat(timespec='seconds'),
            'products': items, 'images': list(images.values()),
        }, ensure_ascii=False))
    output.seek(0)
    return output, missing


# ---------- 导入 ----------

def read_package(content):
    """校验并读取产品包，返回 (zip, 清单)"""
    try:
        zf = zipfile.ZipFile(io.BytesIO(content))
        if sum(i.file_size for i in zf.infolist()) > MAX_UNPACKED:
            raise PackageError('产品包解压后过大，请分批导出')
        manifest = json.loads(zf.read('products.json').decode('utf-8'))
    except (zipfile.BadZipFile, KeyError, ValueError) as e:
        raise PackageError('不是有效的邮轮产品包，请选择从产品中心「导出」得到的 zip 文件') from e
    if not isinstance(manifest, dict) or manifest.get('format') != PACKAGE_FORMAT:
        raise PackageError('不是邮轮产品包')
    if manifest.get('version', 0) > PACKAGE_VERSION:
        raise PackageError('产品包来自更新的版本，请先更新本系统')
    if not manifest.get('products'):
        raise PackageError('产品包里没有产品')
    return zf, manifest


def _identity(ship, nights, routes):
    """船 + 晚数 + 路线；信息不全（手动录入的邮轮）时返回 None，改用编号加名称匹配"""
    keys = tuple(sorted(filter(None, (_route_key(r) for r in routes))))
    return ((ship or '').strip().casefold(), nights, keys) if ship and keys else None


def _item_identity(item):
    ext = item.get('ext') or {}
    return _identity(ext.get('ship_name_en'), ext.get('cruise_nights'), json.loads(ext.get('itinerary') or '[]'))


def match_products(manifest):
    """[(包内产品, 本系统对应的产品或 None)]，以及提醒"""
    existing = ProductsUnified.query.filter_by(product_category=ProductCategory.CRUISE).order_by(ProductsUnified.id).all()
    by_identity, by_code, unsplit = {}, {}, []
    for p in existing:
        ext = p.cruise_ext
        routes = _saved_routes(p) if ext else []
        key = _identity(ext.ship_name_en, ext.cruise_nights, routes) if ext else None
        if key:
            by_identity.setdefault(key, p)
        else:
            by_code[(p.product_code, p.product_name)] = p
        if len(routes) > 1:
            unsplit.append((ext.ship_name_en, p))

    pairs, used = [], set()
    for item in manifest['products']:
        key = _item_identity(item)
        product = by_identity.get(key) if key else by_code.get((item.get('product_code'), item['product'].get('product_name')))
        if product is not None and product.id in used:
            product = None
        if product is not None:
            used.add(product.id)
        pairs.append((item, product))

    ships = {(i.get('ext') or {}).get('ship_name_en') for i, p in pairs if p is None}
    warnings = [f'本系统的 {p.product_code}「{p.product_name}」还没有按路线拆分，直接导入会和它重复。'
                f'建议先打开它点「按路线拆分」，再导入' for ship, p in unsplit if ship in ships and p.id not in used]
    return pairs, warnings


def _restore_images(zf, manifest, written, username):
    """图片写入图片库，返回 {包内文件名: 静态相对路径}"""
    from App_new.business.tour.models.Packagemodels import ImageLibrary
    folder = os.path.join(current_app.static_folder, IMAGE_FOLDER)
    os.makedirs(os.path.join(folder, 'thumbnails'), exist_ok=True)
    restored = {}
    for info in manifest.get('images') or []:
        content = zf.read('images/' + info['file'])
        stem, ext = os.path.splitext(secure_filename(info.get('name') or ''))
        ext = ext.lower()
        if ext not in IMAGE_TYPES:
            raise PackageError(f"不支持的图片格式：{info.get('name')}")
        try:
            Image.open(io.BytesIO(content)).verify()
            image = Image.open(io.BytesIO(content))
            width, height = image.size
            thumb = image.convert('RGB')
        except Exception as e:
            raise PackageError(f"图片已损坏：{info.get('name')}") from e

        # 同名但内容不同时，用内容摘要另起名；同一张图每次导入得到同一个文件名
        name = f'{stem or "image"}{ext}'
        digest = hashlib.sha256(content).hexdigest()
        full = os.path.join(folder, name)
        if os.path.exists(full):
            with open(full, 'rb') as f:
                if hashlib.sha256(f.read()).hexdigest() != digest:
                    name = f'{stem or "image"}_{digest[:10]}{ext}'
                    full = os.path.join(folder, name)
        if not os.path.exists(full):
            written.append(full)
            with open(full, 'wb') as f:
                f.write(content)
        thumb_path = os.path.join(folder, 'thumbnails', 'thumb_' + name)
        if not os.path.exists(thumb_path):
            written.append(thumb_path)
            thumb.thumbnail((300, 300))
            thumb.save(thumb_path, 'JPEG', quality=80)

        path = f'{IMAGE_FOLDER}/{name}'
        record = ImageLibrary.query.filter_by(image_path=path).first()
        if record is None:
            record = ImageLibrary(image_path=path, category=info.get('category') or 'other', tags=info.get('tags'),
                                  file_size=len(content), width=width, height=height, is_active=True, created_by=username)
            db.session.add(record)
        if info.get('title'):
            record.title = info['title']  # 打印页的照片说明取自这里
        restored[info['file']] = path
    return restored


def import_package(zf, manifest, username, sync_status=False):
    """
    导入产品包并提交，返回 {'created', 'updated', 'warnings'}

    已有产品的上下架状态不变，新建的为草稿；sync_status=True 时都按包里的状态。
    任何一步失败都整体回滚，并删除本次写入的图片。
    """
    from App_new.business.projects.models.project import CustomerCompany
    written, counts = [], {'created': 0, 'updated': 0}
    try:
        pairs, warnings = match_products(manifest)
        images = _restore_images(zf, manifest, written, username)
        for item, product in pairs:
            is_new = product is None
            if is_new:
                code = (item.get('product_code') or '').strip()
                if not code or ProductsUnified.query.filter_by(product_code=code).first():
                    code = ProductsUnified.generate_product_code(ProductCategory.CRUISE)
                product = ProductsUnified(product_code=code, product_category=ProductCategory.CRUISE,
                                          product_status='draft', created_by=username)
            _load(product, item['product'], _SKIP_PRODUCT)
            product.updated_by = username
            if sync_status and item.get('product_status') in ('draft', 'active', 'inactive'):
                product.product_status = item['product_status']
            if item.get('supplier_name'):
                supplier = CustomerCompany.query.filter_by(company_name=item['supplier_name']).first()
                if supplier:
                    product.supplier_id = supplier.id
                else:
                    warnings.append(f"供应商「{item['supplier_name']}」在本系统不存在，没有关联")
            # 包里没有图片、或照片不全时，保留本系统原有的，不清空
            if item.get('cover') in images:
                product.cover_image = images[item['cover']]
            gallery = [images[n] for n in item.get('gallery') or [] if n in images]
            if gallery and not (item.get('gallery_lost') and product.gallery_images):
                product.gallery_images = json.dumps(gallery)
            if is_new:
                db.session.add(product)
            db.session.flush()

            if item.get('ext'):
                if product.cruise_ext is None:
                    product.cruise_ext = ProductsCruiseExt()
                _load(product.cruise_ext, item['ext'], _SKIP_EXT)
            # 先删旧航期并 flush，避免和 (产品, 日期) 唯一约束冲突
            product.cruise_sailings.clear()
            db.session.flush()
            for s in item.get('sailings') or []:
                sailing = _load(ProductsCruiseSailing(), s, _SKIP_SAILING)
                sailing.fares = [_load(ProductsCruiseFare(), f, _SKIP_FARE) for f in s.get('fares') or []]
                product.cruise_sailings.append(sailing)
            db.session.flush()
            if product.cruise_ext:
                product.ext_table_id = product.cruise_ext.id
            counts['created' if is_new else 'updated'] += 1
        db.session.commit()
    except Exception:
        db.session.rollback()
        for path in written:
            if os.path.exists(path):
                os.remove(path)
        raise
    return {**counts, 'warnings': list(dict.fromkeys(warnings))}
