# -*- coding: utf-8 -*-
"""
邮轮报价入库与读取

报价字典（quote）的结构由 cruise_pdf_parser.parse_cruise_pdf 定义，
预览页和产品详情页共用同一个模板片段，所以从数据库读出来也还原成同样的结构。
"""

import json
from datetime import date, timedelta

from App_new.exts import db
from App_new.business.products.models import (
    ProductsUnified, ProductCategory, ProductsCruiseExt, ProductsCruiseSailing, ProductsCruiseFare,
)


def _num(value):
    return float(value) if value is not None else None


def _parse_iso(value):
    return date.fromisoformat(value) if value else None


def room_total(fare, sailing, pax):
    """整间房总价 = 船费 + 每人(港务费 + 燃油费 + 小费)，全部按满 2 岁计算；缺任一项返回 None"""
    if pax == 1:
        prices = [fare['single']]
    else:
        prices = [fare['first'], fare['second']] + [fare['extra']] * (pax - 2)
    charges = [sailing['port'], sailing['fuel'], fare['gratuity']]
    if None in prices or None in charges:
        return None
    return round(sum(prices) + pax * sum(charges), 2)


def add_markup(price, markup):
    """成本价加利润得到售价；没设利润或该项没有报价时返回 None"""
    if price is None or not markup:
        return None
    if markup['type'] == 'percent':
        return round(price * (1 + markup['value'] / 100), 2)
    return round(price + markup['value'], 2)


def sell_fare(fare, markup):
    """舱价的售价版本：只有船费加利润，小费等杂费按原价代收"""
    return {**fare, **{k: add_markup(fare[k], markup) for k in ('first', 'second', 'extra', 'single')}}


def get_markup(ext):
    if ext is None or not ext.markup_type or ext.markup_value is None:
        return None
    return {'type': ext.markup_type, 'value': float(ext.markup_value)}


def refresh_prices(product, quote):
    """按报价和利润重算产品的起步成本价、起步售价；没设利润时不动人工填写的售价"""
    lowest = lowest_price(quote)
    product.cost_price = lowest
    markup = get_markup(product.cruise_ext)
    if markup:
        product.base_price = add_markup(lowest, markup)


def set_markup(product, markup_type, value):
    """设置利润并重算售价（不 commit）；value 为 None 表示取消利润，同时清空自动算出的售价"""
    ext = product.cruise_ext
    ext.markup_type = markup_type if value is not None else None
    ext.markup_value = value
    if value is None:
        product.base_price = None
    refresh_prices(product, load_quote(product))


def build_view(quote):
    """整理成模板用的结构：每个促销方案一张表，另列只有日期没有价格的航期"""
    today = date.today().isoformat()
    markup = quote.get('markup')
    routes = {r['symbol']: r for r in quote['routes']}
    tables = []
    for promo in quote['promotions']:
        rows = []
        for sailing in quote['sailings']:
            fares = {f['cabin']: f for f in sailing['fares'] if f['promo'] == promo['name']}
            if not fares:
                continue
            cells = []
            for cabin in promo['cabins']:
                fare = fares.get(cabin['code'])
                closed = fare is None or fare['first'] is None
                sell = None if closed or not markup else sell_fare(fare, markup)
                pax_range = range(1, cabin['max_pax'] + 1)
                cells.append({
                    'fare': None if closed else fare,
                    'sell': sell,
                    'totals': {} if closed else {n: room_total(fare, sailing, n) for n in pax_range},
                    'sell_totals': {n: room_total(sell, sailing, n) for n in pax_range} if sell else {},
                })
            rows.append({'sailing': sailing, 'route': routes.get(sailing['symbol']), 'cells': cells,
                         'departed': sailing['date'] < today})
        tables.append({'promo': promo, 'rows': rows,
                       'expired': bool(promo['valid_until'] and promo['valid_until'] < today)})
    unpriced = [{'sailing': s, 'route': routes.get(s['symbol'])}
                for s in quote['sailings'] if not s['fares']]
    return {**quote, 'tables': tables, 'unpriced': unpriced}


def lowest_price(quote):
    """未过期方案、未出发航期里最低的第 1 人报价"""
    today = date.today().isoformat()
    valid = {p['name'] for p in quote['promotions'] if not p['valid_until'] or p['valid_until'] >= today}
    prices = [f['first'] for s in quote['sailings'] if s['date'] >= today
              for f in s['fares'] if f['promo'] in valid and f['first'] is not None]
    return min(prices, default=None)


def find_matching_product(quote):
    """同一艘船、同样晚数的产品视为同一个，更新报价而不是重复新建"""
    if not quote['ship_en'] or not quote['nights']:
        return None
    return ProductsUnified.query.join(
        ProductsCruiseExt, ProductsCruiseExt.product_id == ProductsUnified.id
    ).filter(
        ProductsCruiseExt.ship_name_en == quote['ship_en'],
        ProductsCruiseExt.cruise_nights == quote['nights'],
    ).order_by(ProductsUnified.id.desc()).first()


def save_quote(quote, product=None, username=None):
    """
    报价入库（不 commit，由调用方管理事务）

    更新已有产品时，航期、舱价、行程和费用说明以新报价单为准整体替换；
    产品名称、利润设置、描述、封面、上下架状态保留人工维护的内容，售价按利润重算。
    """
    if product is None:
        product = ProductsUnified(
            product_code=ProductsUnified.generate_product_code(ProductCategory.CRUISE),
            product_name=quote['product_name'],
            product_name_en=quote['product_name_en'] or None,
            product_category=ProductCategory.CRUISE,
            product_status='draft',
            departure_city='新加坡',
            currency='SGD',
            created_by=username,
        )
        db.session.add(product)
        db.session.flush()
    else:
        product.updated_by = username

    product.country = quote['country'] or product.country
    product.destination = quote['destination'][:200]
    product.includes = quote['includes']
    product.excludes = quote['excludes']
    product.important_notes = quote['important_notes']
    ends = [p['valid_until'] for p in quote['promotions']]
    product.valid_until = _parse_iso(max(ends)) if ends and all(ends) else None

    ext = product.cruise_ext
    if ext is None:
        ext = ProductsCruiseExt()
        product.cruise_ext = ext
    ext.cruise_company = quote['company']
    ext.ship_name = quote['ship_cn']
    ext.ship_name_en = quote['ship_en']
    ext.departure_port_en = ext.arrival_port_en = quote['port']
    ext.cruise_nights = quote['nights']
    ext.cruise_days = quote['nights'] + 1 if quote['nights'] else None
    ext.itinerary = json.dumps(quote['routes'], ensure_ascii=False)
    ext.promotions = json.dumps(quote['promotions'], ensure_ascii=False)
    ext.quote_agent = quote['agent']
    ext.quote_updated_on = _parse_iso(quote['updated_on'])
    ext.quote_source_file = quote['source_file'][:255]

    # 先删旧航期并 flush，避免和 (产品, 日期) 唯一约束冲突
    product.cruise_sailings.clear()
    db.session.flush()
    for s in quote['sailings']:
        product.cruise_sailings.append(ProductsCruiseSailing(
            sailing_date=_parse_iso(s['date']), route_symbol=s['symbol'], tag=s['tag'], note=s['note'],
            port_charge=s['port'], fuel_surcharge=s['fuel'],
            fares=[ProductsCruiseFare(
                promo_name=f['promo'], cabin_code=f['cabin'], price_first=f['first'], price_second=f['second'],
                price_extra=f['extra'], price_single=f['single'], gratuity=f['gratuity'],
            ) for f in s['fares']],
        ))
    db.session.flush()
    product.ext_table_id = ext.id
    refresh_prices(product, quote)
    return product


def quote_from_product(product):
    """产品详情页用的模板结构；没有报价时返回 None"""
    quote = load_quote(product)
    return build_view(quote) if quote else None


def load_quote(product):
    """从数据库还原报价字典；非邮轮或手动录入（没有报价）的产品返回 None"""
    if product.product_category != ProductCategory.CRUISE:
        return None
    ext = product.cruise_ext
    if ext is None or not ext.promotions:
        return None
    return {
        'markup': get_markup(ext),
        'source_file': ext.quote_source_file, 'agent': ext.quote_agent,
        'updated_on': ext.quote_updated_on.isoformat() if ext.quote_updated_on else None,
        'ship_en': ext.ship_name_en, 'ship_cn': ext.ship_name, 'company': ext.cruise_company,
        'port': ext.departure_port_en, 'nights': ext.cruise_nights,
        'promotions': json.loads(ext.promotions),
        'routes': json.loads(ext.itinerary or '[]'),
        'sailings': [{
            'date': s.sailing_date.isoformat(), 'symbol': s.route_symbol, 'tag': s.tag, 'note': s.note,
            'port': _num(s.port_charge), 'fuel': _num(s.fuel_surcharge),
            'fares': [{
                'promo': f.promo_name, 'cabin': f.cabin_code, 'first': _num(f.price_first),
                'second': _num(f.price_second), 'extra': _num(f.price_extra),
                'single': _num(f.price_single), 'gratuity': _num(f.gratuity),
            } for f in s.fares],
        } for s in product.cruise_sailings],
    }


# 报价单里只对代理或价目表有意义的条款，不印给客户
_INTERNAL_NOTES = ('Note: Rate', 'plus ', 'The applicable sailing date', 'The above rates', 'Prices are listed',
                   'Infant rate', 'Port charges,', 'Single occupancy')


def _price_column(cabin, cell, sailing, pax):
    """一间房的售价明细（报价单表格的一列）"""
    sell, total = cell['sell'], cell['sell_totals'][pax]
    guests = [sell['single']] if pax == 1 else [sell['first'], sell['second']] + [sell['extra']] * (pax - 2)
    port = pax * sailing['port']
    booking = round(sum(guests) + port, 2)
    return {'cabin': cabin, 'pax': pax, 'guests': guests, 'port': port, 'booking': booking,
            'fuel': pax * sailing['fuel'], 'gratuity': pax * sell['gratuity'],
            'onboard': round(total - booking, 2), 'total': total}


def build_print(product, route='', sailing_date='', promo_name='', cabins=(), paxes=(2,), room_cabins=(),
                show_price=True):
    """
    客户行程报价单的数据（只含售价，不含成本）

    paxes 是每间房的人数。只有一间房时，每列是一种舱型（cabins 限定范围），方便客户比较；
    多间房时，每列是一间房（room_cabins 为各间舱型），另有合计。

    选项之间互相约束：日期必须属于所选航线，促销必须未过期且含该日期；
    传入的选项无效时自动落到第一个可用项。没有未出发的航期时返回 None。
    """
    view = quote_from_product(product)
    if view is None:
        return None
    today = date.today().isoformat()
    upcoming = [s for s in view['sailings'] if s['date'] >= today]
    in_route = [s for s in upcoming if not route or s['symbol'] == route]
    if not in_route:
        return None
    sailing = next((s for s in in_route if s['date'] == sailing_date), None) \
        or next((s for s in in_route if s['fares']), in_route[0])

    # 该日期可用的促销方案（未过期）及对应的价格行
    options = [(t['promo'], row) for t in view['tables'] if not t['expired']
               for row in t['rows'] if row['sailing'] is sailing]
    promo, row = next((o for o in options if o[0]['name'] == promo_name), options[0] if options else (None, None))

    # 每间房按人数可选的舱型
    cells = list(zip(promo['cabins'], row['cells'])) if row and view['markup'] else []
    choices = [[(cabin, cell) for cabin, cell in cells if cell['sell_totals'].get(pax) is not None] for pax in paxes]

    prices, rooms, notices = [], [], []
    if len(paxes) == 1:
        # 所选舱型在新条件下都不可用时，回到全部舱型
        picked = [c for c in choices[0] if c[0]['code'] in cabins] or choices[0]
        prices = [_price_column(cabin, cell, sailing, paxes[0]) for cabin, cell in picked]
        rooms = [{'pax': paxes[0], 'cabin': '', 'choices': [c for c, _ in choices[0]]}]
    else:
        names_cn = {c['code']: c['name_cn'] or c['name_en'] for c, _ in cells}
        for i, (pax, options_) in enumerate(zip(paxes, choices)):
            wanted = room_cabins[i] if i < len(room_cabins) else ''
            chosen = next((c for c in options_ if c[0]['code'] == wanted), options_[0] if options_ else None)
            if chosen:
                prices.append(_price_column(*chosen, sailing, pax))
                if wanted and chosen[0]['code'] != wanted:
                    notices.append(f"房间 {i + 1}：{names_cn.get(wanted, wanted)}已关闭或住不下 {pax} 人，"
                                   f"已改为{names_cn[chosen[0]['code']]}")
            rooms.append({'pax': pax, 'cabin': chosen[0]['code'] if chosen else '', 'choices': [c for c, _ in options_]})

    full = next((i for i, c in enumerate(choices) if not c), None)
    if not row:
        problem = '这个航期没有有效价格（未报价或促销已过期），只能打印行程'
    elif not view['markup']:
        problem = '还没有设置利润，只能打印行程。请先在产品详情页保存利润'
    elif full is not None:
        # 有一间算不出来就整张不出价，避免合计漏算
        problem = f'这个航期没有可住 {paxes[full]} 人的舱型（房间 {full + 1}），价格不会打印'
        prices = []
    else:
        problem = ''
    grand = None
    if len(paxes) > 1 and prices:
        grand = {k: round(sum(p[k] for p in prices), 2)
                 for k in ('port', 'booking', 'fuel', 'gratuity', 'onboard', 'total')}
        grand['guests'] = [round(sum(p['guests'][i] for p in prices if i < p['pax']), 2) for i in range(max(paxes))]

    start = _parse_iso(sailing['date'])
    current = next((r for r in view['routes'] if r['symbol'] == sailing['symbol']), None)
    names = {r['symbol']: r['name_cn'] or r['name_en'] for r in view['routes']}
    return {
        'quote': view, 'sailing': sailing, 'start': start, 'route': current,
        'days': [{**d, 'date': start + timedelta(days=d['day'] - 1)} for d in current['days']] if current else [],
        'sailing_options': [{'date': s['date'], 'label': names.get(s['symbol'], ''), 'priced': bool(s['fares'])}
                            for s in in_route],
        'selected_route': route, 'promos': [o[0] for o in options], 'promo': promo,
        'promo_until': _parse_iso(promo['valid_until']) if promo else None,
        'rooms': rooms, 'prices': prices if show_price else [], 'grand': grand, 'notices': notices,
        'total_pax': sum(paxes), 'max_pax': max(paxes), 'show_price': show_price, 'problem': problem,
        'notes': [n for n in (product.important_notes or '').splitlines()
                  if n.strip() and not n.startswith(_INTERNAL_NOTES)],
    }


def public_price(product):
    """
    前台显示的起价：按当天仍有效的促销和航期实时计算，促销截止后不会残留旧价

    手动录入（没有报价单）的邮轮用人工填写的售价；有报价单但没设利润或已无有效价格时返回 None。
    """
    quote = load_quote(product)
    if quote is None:
        return _num(product.base_price)
    return add_markup(lowest_price(quote), quote['markup'])


def build_public(product):
    """
    网站前台邮轮详情页的数据：只取售价，成本、利润和代理信息不进模板

    只含未过期促销里未出发的航期；没设利润时没有价格（页面显示价格详询）。
    """
    view = quote_from_product(product)
    if view is None:
        return None
    today = date.today().isoformat()
    tables = []
    for t in view['tables']:
        rows = [{
            'date': _parse_iso(r['sailing']['date']), 'symbol': r['sailing']['symbol'],
            'note': r['sailing']['note'], 'route': r['route'],
            'cells': [{'first': c['sell']['first'], 'second': c['sell']['second'], 'extra': c['sell']['extra'],
                       'total2': c['sell_totals'].get(2)} if c['sell'] else None for c in r['cells']],
        } for r in t['rows'] if not r['departed']]
        if view['markup'] and not t['expired'] and rows:
            tables.append({'name': t['promo']['name'], 'note': t['promo']['note'],
                           'until': _parse_iso(t['promo']['valid_until']),
                           'cabins': t['promo']['cabins'], 'rows': rows})
    upcoming = [s for s in view['sailings'] if s['date'] >= today]
    symbols = {s['symbol'] for s in upcoming}
    return {
        'ship': ' '.join(x for x in (view['ship_cn'], view['ship_en']) if x), 'company': view['company'],
        'port': view['port'], 'nights': view['nights'], 'tables': tables,
        'routes': [r for r in view['routes'] if r['symbol'] in symbols],
        'sailing_count': len(upcoming),
        'next_date': _parse_iso(upcoming[0]['date']) if upcoming else None,
        'notes': [n for n in (product.important_notes or '').splitlines()
                  if n.strip() and not n.startswith(_INTERNAL_NOTES)],
    }
