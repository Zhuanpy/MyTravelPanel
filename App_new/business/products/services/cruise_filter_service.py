# -*- coding: utf-8 -*-
"""
邮轮筛选：邮轮公司 / 路线 / 出发日期

后台产品中心和网站前台共用。路线和日期必须由同一个航期满足，
否则会筛出"有这条路线、但那几天不开"的产品。
"""

import json
import re
from datetime import date


def route_label(name):
    """「3晚普吉岛游轮」->「普吉岛」：去掉晚数和"游轮"，不同晚数的同一路线归为一类"""
    text = (name or '').strip()
    text = re.sub(r'^\d+\s*(?:晚|-?\s*Nights?)\s*', '', text, flags=re.I)
    return re.sub(r'\s*(?:游轮|邮轮|Cruise)$', '', text, flags=re.I).strip()


def _parse_date(value):
    try:
        return date.fromisoformat((value or '').strip())
    except ValueError:
        return None


def parse_filters(args):
    """从查询参数取筛选条件；无效日期忽略，起止写反时自动对调"""
    start, end = _parse_date(args.get('date_from')), _parse_date(args.get('date_to'))
    if start and end and start > end:
        start, end = end, start
    return {'company': args.get('company', '').strip(), 'route': args.get('route', '').strip(),
            'date_from': start, 'date_to': end}


def to_query(filters):
    """还原成查询参数（翻页、跳转详情时带上），空条件不带"""
    return {k: v.isoformat() if isinstance(v, date) else v for k, v in filters.items() if v}


def _company(product):
    ext = product.cruise_ext
    return (ext.cruise_company or ext.cruise_brand or '').strip() if ext else ''


def _sailings(product):
    """[(出发日期, 路线, 航线符号)]；手动录入的邮轮没有航期表，用扩展表里的单个日期和航线"""
    ext = product.cruise_ext
    if ext is None:
        return []
    if product.cruise_sailings:
        labels = {r['symbol']: route_label(r.get('name_cn') or r.get('name_en'))
                  for r in json.loads(ext.itinerary or '[]')}
        return [(s.sailing_date, labels.get(s.route_symbol, ''), s.route_symbol) for s in product.cruise_sailings]
    if ext.departure_date or ext.route_name:
        return [(ext.departure_date, route_label(ext.route_name), '')]
    return []


def match_sailings(product, filters, since=None):
    """
    符合条件的航期；产品不符合时返回 None

    since：只算这天及以后出发的航期。没有选路线和日期时，没有航期的产品也保留（返回空列表）。
    """
    if filters['company'] and _company(product) != filters['company']:
        return None
    start, end = filters['date_from'], filters['date_to']
    found = [s for s in _sailings(product)
             if (not filters['route'] or s[1] == filters['route'])
             and (s[0] is None or since is None or s[0] >= since)
             and (not start or (s[0] and s[0] >= start))
             and (not end or (s[0] and s[0] <= end))]
    if not found and (filters['route'] or start or end):
        return None
    return found


def filter_options(products, since=None):
    """下拉框选项：只列出这些产品实际有的邮轮公司和路线"""
    routes = {s[1] for p in products for s in _sailings(p) if since is None or s[0] is None or s[0] >= since}
    return {'companies': sorted({_company(p) for p in products} - {''}), 'routes': sorted(routes - {''})}


def summarize(sailings):
    """航期数量和最近的出发日期"""
    dates = sorted(s[0] for s in sailings if s[0])
    return {'count': len(dates), 'next_date': dates[0] if dates else None}
