# -*- coding: utf-8 -*-
"""
产品包：本地导出 zip，到服务器导入还原（旅游线路另有一套，见 tour_products.py）

zip 结构：products.json + images/<文件>
- 内容含成本价、利润和代理名称，只供内部使用
- 判断是不是同一个产品：邮轮看船、晚数和路线；签证看国家和签证名称；其他看产品名称
- 签证的身份、资料、国家在各系统的 id 不同，包里存名称，导入时换回本系统的 id
- 包里没有的图片、票种、签证资料等，保留本系统原有的，不清空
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
    ProductsPrice, ProductsRule, ProductsTicketExt, ProductsTicketVariant, ProductsVisaExt, ProductsCarExt,
    ProductsHotelExt, ProductsInsuranceExt,
)
from App_new.business.products.services.cruise_quote_service import _route_key, _saved_routes

PACKAGE_FORMAT = 'joyesc-products'
CRUISE_ONLY_FORMAT = 'joyesc-cruise-products'  # 最早只支持邮轮时的格式，仍可导入
PACKAGE_VERSION = 1
IMAGE_FOLDER = 'uploads/image_library'
IMAGE_TYPES = {'.jpg', '.jpeg', '.png', '.gif', '.webp'}
MAX_UNPACKED = 80 * 1024 * 1024  # 解压后总大小上限，防止异常压缩包占满内存

# 不随包走的字段：各服务器自己的 id、统计、时间，以及需要单独处理的
_SKIP_PRODUCT = {'id', 'product_code', 'product_category', 'product_status', 'supplier_id', 'parent_id', 'ext_table_id',
                 'cover_image', 'gallery_images', 'view_count', 'sale_count', 'favorite_count',
                 'created_at', 'updated_at', 'created_by', 'updated_by'}
_SKIP_EXT = {'id', 'product_id', 'visa_type_id', 'country_id', 'created_at', 'updated_at'}
_SKIP_CHILD = {'id', 'product_id', 'sold_count', 'created_at', 'updated_at'}
_SKIP_VISA_TYPE = {'id', 'country_id', 'is_active', 'created_at', 'updated_at'}
_SKIP_SAILING = {'id', 'product_id'}
_SKIP_FARE = {'id', 'sailing_id'}


# 各分类的扩展表（机票没有）
EXT_MODELS = {
    ProductCategory.CRUISE: ProductsCruiseExt, ProductCategory.VISA: ProductsVisaExt,
    ProductCategory.TICKET: ProductsTicketExt, ProductCategory.CAR: ProductsCarExt,
    ProductCategory.HOTEL: ProductsHotelExt, ProductCategory.INSURANCE: ProductsInsuranceExt,
}
# 各分类共用的明细表：包里的键 -> (模型, 判断同一条用的字段；None 表示整份替换)
# 票种要按名称原地更新：会员购物车引用了票种 id
CHILD_MODELS = {
    'variants': (ProductsTicketVariant, 'variant_name'),
    'prices': (ProductsPrice, None),
    'rules': (ProductsRule, None),
}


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


def _ext(product):
    model = EXT_MODELS.get(product.product_category)
    return model.query.filter_by(product_id=product.id).first() if model else None


def _children(model, product):
    return model.query.filter_by(product_id=product.id).order_by(model.id).all()


# ---------- 签证：办理信息存在签证模块的表里 ----------

def _visa_type(product):
    from App_new.business.visa.models.Visamodels import VisaTypes
    ext = _ext(product)
    return db.session.get(VisaTypes, ext.visa_type_id) if ext and ext.visa_type_id else None


def _country_dict(country):
    return {'code': country.country_code, 'cn': country.country_name_CN, 'en': country.country_name_EN} if country else None


def _dump_visa(visa):
    from App_new.business.visa.models.Visamodels import VisaDocuments, VisaDocumentsList, visa_document_documents as links
    identity = lambda i: {'zh': i.identity_zh, 'en': i.identity_en} if i else None
    documents = []
    for doc in VisaDocuments.query.filter_by(visa_type_id=visa.id).order_by(VisaDocuments.id):
        rows = db.session.query(VisaDocumentsList, links.c.responsible_party, links.c.display_order).join(
            links, links.c.document_id == VisaDocumentsList.id
        ).filter(links.c.visa_document_id == doc.id).order_by(links.c.display_order, VisaDocumentsList.id).all()
        documents.append({
            'identity': identity(doc.singapore_identity), 'additional_info': doc.additional_info,
            'applicant_additional_info': doc.applicant_additional_info,
            'items': [{'name': d.name, 'name_en': d.name_en, 'description': d.description, 'category': d.category,
                       'party': party, 'order': order} for d, party, order in rows],
        })
    return {
        'type': _dump(visa, _SKIP_VISA_TYPE), 'country': _country_dict(visa.country),
        'identities': [identity(i) for i in visa.identities],
        'links': [{'name': k.name, 'link': k.link, 'country': _country_dict(k.country)} for k in visa.links],
        'documents': documents,
    }


def _find_visa_type(data):
    """按国家和名称找签证类型：可能有签证类型、但还没有对应的产品"""
    from App_new.business.visa.models.Visamodels import VisaCountries, VisaTypes
    return VisaTypes.query.join(VisaCountries).filter(
        VisaTypes.visa_type == data['type'].get('visa_type'),
        VisaCountries.country_code == (data['country'] or {}).get('code')).first()


class _VisaLoader:
    """把包里的签证资料写回签证模块；本系统没有的国家、身份、资料名称会新增并提醒"""

    def __init__(self, warnings):
        self.warnings = warnings

    def _get(self, model, field, value, label, **new):
        row = model.query.filter(getattr(model, field) == value).first()
        if row is None:
            row = model(**{field: value}, **new)
            db.session.add(row)
            db.session.flush()
            self.warnings.append(f'本系统原来没有{label}「{value}」，已新增')
        return row

    def country(self, data):
        from App_new.business.visa.models.Visamodels import VisaCountries
        row = VisaCountries.query.filter_by(country_code=data['code']).first()
        return row or self._get(VisaCountries, 'country_name_CN', data['cn'], '国家',
                                country_name_EN=data['en'], country_code=data['code'])

    def identity(self, data):
        from App_new.business.visa.models.Visamodels import VisaSingaporeIdentity
        return self._get(VisaSingaporeIdentity, 'identity_zh', data['zh'], '身份', identity_en=data['en'])

    def load(self, data, visa):
        """visa 为 None 时新建（未激活），返回签证类型"""
        from App_new.business.visa.models.Visamodels import (
            VisaDocuments, VisaDocumentsList, VisaLinks, VisaTypes, visa_document_documents,
        )
        country = self.country(data['country'])
        is_new = visa is None
        if is_new:
            visa = VisaTypes(is_active=False)
        _load(visa, data['type'], _SKIP_VISA_TYPE)
        visa.country_id = country.id
        if is_new:
            db.session.add(visa)
        db.session.flush()

        if data.get('identities'):
            visa.identities = [self.identity(i) for i in data['identities']]
        if data.get('links'):
            visa.links = [VisaLinks(name=k['name'], link=k['link'],
                                    visa_countries_id=self.country(k['country']).id if k.get('country') else None)
                          for k in data['links']]
        if data.get('documents'):
            for old in VisaDocuments.query.filter_by(visa_type_id=visa.id).all():
                db.session.delete(old)
            db.session.flush()
            for d in data['documents']:
                doc = VisaDocuments(
                    visa_type_id=visa.id, singapore_identity_id=self.identity(d['identity']).id if d.get('identity') else None,
                    additional_info=d.get('additional_info'), applicant_additional_info=d.get('applicant_additional_info'))
                db.session.add(doc)
                db.session.flush()
                for i in d.get('items') or []:
                    item = self._get(VisaDocumentsList, 'name', i['name'], '资料', name_en=i.get('name_en'),
                                     description=i.get('description'), category=i.get('category'))
                    db.session.execute(visa_document_documents.insert().values(
                        visa_document_id=doc.id, document_id=item.id,
                        responsible_party=i.get('party'), display_order=i.get('order')))
        db.session.flush()
        return visa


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
            ext = _ext(product)
            visa = _visa_type(product) if product.product_category == ProductCategory.VISA else None
            items.append({
                'category': product.product_category,
                'product_code': product.product_code, 'product_status': product.product_status,
                'supplier_name': product.supplier.company_name if product.supplier else None,
                'product': _dump(product, _SKIP_PRODUCT),
                'ext': _dump(ext, _SKIP_EXT) if ext else None,
                'visa': _dump_visa(visa) if visa else None,
                **{key: [_dump(row, _SKIP_CHILD) for row in _children(model, product)]
                   for key, (model, _) in CHILD_MODELS.items()},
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
        if {'product.json', 'bundle.json'} & set(zf.namelist()):
            raise PackageError('这是旅游线路的产品包，请到「旅游线路」分类导入')
        if sum(i.file_size for i in zf.infolist()) > MAX_UNPACKED:
            raise PackageError('产品包解压后过大，请分批导出')
        manifest = json.loads(zf.read('products.json').decode('utf-8'))
    except (zipfile.BadZipFile, KeyError, ValueError) as e:
        raise PackageError('不是有效的产品包，请选择从产品中心「导出」得到的 zip 文件') from e
    if not isinstance(manifest, dict) or manifest.get('format') not in (PACKAGE_FORMAT, CRUISE_ONLY_FORMAT):
        raise PackageError('不是本系统导出的产品包')
    if manifest.get('version', 0) > PACKAGE_VERSION:
        raise PackageError('产品包来自更新的版本，请先更新本系统')
    if not manifest.get('products'):
        raise PackageError('产品包里没有产品')
    for item in manifest['products']:
        item.setdefault('category', ProductCategory.CRUISE)
        if item['category'] not in dict(ProductCategory.CHOICES) or item['category'] == ProductCategory.TOUR:
            raise PackageError('产品包里有不支持的产品分类')
    return zf, manifest


def _identity(ship, nights, routes):
    """船 + 晚数 + 路线；信息不全（手动录入的邮轮）时返回 None，改用编号加名称匹配"""
    keys = tuple(sorted(filter(None, (_route_key(r) for r in routes))))
    return ((ship or '').strip().casefold(), nights, keys) if ship and keys else None


def _item_identity(item):
    ext = item.get('ext') or {}
    return _identity(ext.get('ship_name_en'), ext.get('cruise_nights'), json.loads(ext.get('itinerary') or '[]'))


def _name_key(name):
    return ' '.join((name or '').split()).casefold()


def _match_by_name(category, items):
    """用车、酒店、门票等按产品名称对应；签证按国家和签证名称"""
    existing = ProductsUnified.query.filter_by(product_category=category).order_by(ProductsUnified.id).all()
    by_key = {}
    for p in existing:
        key = _name_key(p.product_name)
        if category == ProductCategory.VISA:
            visa = _visa_type(p)
            if visa:
                key = (visa.country.country_code if visa.country else None, _name_key(visa.visa_type))
        by_key.setdefault(key, p)

    pairs, warnings, codes = [], [], {p.product_code: p for p in existing}
    for item in items:
        name = item['product'].get('product_name')
        visa = item.get('visa')
        key = ((visa['country'] or {}).get('code'), _name_key(visa['type'].get('visa_type'))) if visa else _name_key(name)
        product = by_key.pop(key, None)
        same_code = codes.get(item.get('product_code'))
        if product is None and same_code:
            warnings.append(f'「{name}」和本系统的「{same_code.product_name}」编号相同但名称不同，会按新产品导入；'
                            f'如果只是改过名称，请先把本系统的名称改成一样再导入')
        pairs.append((item, product))
    return pairs, warnings


def match_products(manifest):
    """[(包内产品, 本系统对应的产品或 None)]，以及提醒"""
    pairs, warnings = [], []
    for category in dict.fromkeys(i['category'] for i in manifest['products']):
        items = [i for i in manifest['products'] if i['category'] == category]
        found = _match_cruises(items) if category == ProductCategory.CRUISE else _match_by_name(category, items)
        pairs += found[0]
        warnings += found[1]
    return pairs, warnings


def _match_cruises(items):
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
    for item in items:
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


def _load_children(product, item):
    """票种、价格、规则；包里没有的那一类保留原有的"""
    for key, (model, identity) in CHILD_MODELS.items():
        rows = item.get(key)
        if not rows:
            continue
        old = _children(model, product)
        reusable = {getattr(o, identity): o for o in old} if identity else {}
        kept = set()
        for data in rows:
            row = reusable.pop(data.get(identity), None) if identity else None
            if row is None:
                row = model(product_id=product.id)
                _load(row, data, _SKIP_CHILD)
                db.session.add(row)
            else:
                _load(row, data, _SKIP_CHILD)
                kept.add(row.id)
        for o in old:
            if o.id not in kept:
                db.session.delete(o)


def _load_cruise(product, item):
    # 先删旧航期并 flush，避免和 (产品, 日期) 唯一约束冲突
    product.cruise_sailings.clear()
    db.session.flush()
    for s in item.get('sailings') or []:
        sailing = _load(ProductsCruiseSailing(), s, _SKIP_SAILING)
        sailing.fares = [_load(ProductsCruiseFare(), f, _SKIP_FARE) for f in s.get('fares') or []]
        product.cruise_sailings.append(sailing)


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
        visa_loader = _VisaLoader(warnings)
        for item, product in pairs:
            is_new, category = product is None, item['category']
            if is_new:
                code = (item.get('product_code') or '').strip()
                if not code or ProductsUnified.query.filter_by(product_code=code).first():
                    code = ProductsUnified.generate_product_code(category)
                product = ProductsUnified(product_code=code, product_category=category,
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

            model = EXT_MODELS.get(category)
            ext = _ext(product)
            if model and ext is None:
                ext = model(product_id=product.id)
            if ext is not None:
                _load(ext, item.get('ext') or {}, _SKIP_EXT)
                db.session.add(ext)
                db.session.flush()
                product.ext_table_id = ext.id

            if category == ProductCategory.CRUISE:
                _load_cruise(product, item)
            elif item.get('visa'):
                visa = visa_loader.load(item['visa'], _visa_type(product) or _find_visa_type(item['visa']))
                ext.visa_type_id, ext.country_id, product.ext_table_id = visa.id, visa.country_id, visa.id
                # 网站按签证类型的激活状态显示，两边保持一致
                if sync_status:
                    visa.is_active = product.product_status == 'active'
                elif is_new and visa.is_active:
                    product.product_status = 'active'
            _load_children(product, item)
            db.session.flush()
            counts['created' if is_new else 'updated'] += 1
        db.session.commit()
    except Exception:
        db.session.rollback()
        for path in written:
            if os.path.exists(path):
                os.remove(path)
        raise
    return {**counts, 'warnings': list(dict.fromkeys(warnings))}
