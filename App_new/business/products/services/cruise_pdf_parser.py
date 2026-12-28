# -*- coding: utf-8 -*-
"""
邮轮代理报价单 PDF 解析

输入代理公司发来的报价 PDF（文字版，非扫描件），输出可直接预览/入库的字典。
只做规则解析，不猜数字：读不准或前后矛盾的地方写进 warnings，由人工在预览页确认。
"""

import re
from datetime import datetime

import fitz

SYMBOL = r'##|#|~|\^'
DATE = r'\d{1,2}/\d{1,2}/\d{2}'
WEEKDAYS = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun']
NUMBER_WORDS = {'two': 2, 'three': 3, 'four': 4, 'five': 5}
SHIP_NAMES_CN = {'Genting Dream': '云顶梦号'}
COUNTRIES_CN = {
    'Malaysia': '马来西亚', 'Thailand': '泰国', 'Indonesia': '印度尼西亚', 'Vietnam': '越南',
    'Singapore': '新加坡', 'Philippines': '菲律宾', 'Japan': '日本', 'Taiwan': '台湾', 'Hong Kong': '香港',
}
SECTIONS = [
    ('Includes', 'includes'),
    ('Excludes', 'excludes'),
    ('Conditions:', 'conditions'),
    ('Itinerary:', 'itinerary'),
    ('Important Information:', 'important'),
    ('Information:', 'other'),
    ('Remark:', 'remark'),
]


class CruiseParseError(ValueError):
    """报价单无法解析（不是文字版，或版式不符）"""


def _to_date(value):
    return datetime.strptime(value, '%d/%m/%y').date()


def _clean(value):
    return re.sub(r'\s+', ' ', value or '').strip()


def _page_lines(doc):
    """取全文行，去掉每页重复出现的页眉页脚"""
    pages = [[_clean(line) for line in page.get_text().split('\n')] for page in doc]
    repeated = set()
    if len(pages) > 1:
        repeated = set.intersection(*(set(p) for p in pages)) - {'', '•'}
    lines = [line for page in pages for line in page if line and line not in repeated]
    return lines, sorted(repeated)


def _split_sections(lines):
    sections = {key: [] for _, key in SECTIONS}
    current = None
    for line in lines:
        key = next((k for marker, k in SECTIONS if line.startswith(marker)), None)
        if key:
            current = key
        elif current:
            sections[current].append(line)
    return sections


def _bullets(lines):
    """把「• 换行 正文」还原成一条一条，二级项用 - 开头"""
    items, start_new = [], False
    for line in lines:
        if line == '•':
            start_new = True
        elif re.match(r'o\s', line):
            items.append('- ' + line[1:].strip())
            start_new = False
        elif start_new or not items:
            items.append(line)
            start_new = False
        else:
            items[-1] += ' ' + line
    return items


def _parse_rule(value):
    """乘客价格规则：50% of the above fares (Low) / 10"""
    percent = re.match(r'(\d+(?:\.\d+)?)%', value)
    tag = re.search(r'\((\w+)\)\s*$', value)
    if percent:
        return {'percent': float(percent.group(1)), 'tag': tag.group(1) if tag else None}
    fixed = re.match(r'\$?(\d+(?:\.\d+)?)$', value)
    if fixed:
        return {'fixed': float(fixed.group(1)), 'tag': None}
    return None


def _apply_rule(rules, tags, base):
    """带标签的规则（如 Low）优先于通用规则"""
    rule = next((r for r in rules if r['tag'] and r['tag'] in tags), None) \
        or next((r for r in rules if not r['tag']), None)
    if rule is None or base is None:
        return None
    if 'fixed' in rule:
        return rule['fixed']
    return round(base * rule['percent'] / 100, 2)


def _parse_fare_tables(doc, warnings):
    """解析所有带 Promo code 的价格表"""
    promos = []
    for page in doc:
        for table in page.find_tables().tables:
            promo, pending = None, None
            for raw in table.extract():
                cells = [_clean(c) for c in raw if _clean(c)]
                if not cells:
                    continue
                first, joined = cells[0], ' '.join(cells)

                title = re.match(r'Promo code:\s*(.+)', first)
                if title:
                    promo = {'name': title.group(1), 'note': '', 'cabins': [], 'rows': [],
                             'first_only': False, 'second': [], 'extra': []}
                    promos.append(promo)
                    pending = None
                    continue
                if promo is None:
                    continue

                headers = [re.match(r'(.+?)\s*\(([A-Z]{2,4})\*?\)$', c) for c in cells]
                headers = [h for h in headers if h]
                if len(headers) >= 2 and not promo['cabins']:
                    promo['cabins'] = [{'code': h.group(2), 'name_en': h.group(1), 'name_cn': ''} for h in headers]
                    continue
                if promo['cabins'] and not promo['rows']:
                    names = [c for c in cells if '舱' in c]
                    if len(names) == len(promo['cabins']):
                        for cabin, name in zip(promo['cabins'], names):
                            cabin['name_cn'] = name
                        continue
                    if all(c == '1st Pax' for c in cells):
                        promo['first_only'] = True
                        continue

                row = re.match(rf'({DATE})\s*({SYMBOL})?\s*((?:\(\w+\)\s*)*)(.*)$', joined)
                if row:
                    values = row.group(4).split()
                    if len(values) != len(promo['cabins']) or \
                            not all(re.fullmatch(r'\d+(\.\d+)?|closed', v, re.I) for v in values):
                        warnings.append(f"「{promo['name']}」{row.group(1)} 这一行读不完整，已跳过：{joined}")
                        continue
                    promo['rows'].append({
                        'date': _to_date(row.group(1)), 'symbol': row.group(2) or '',
                        'tags': re.findall(r'\((\w+)\)', row.group(3)),
                        'values': [None if v.lower() == 'closed' else float(v) for v in values],
                    })
                    continue

                # 第 2 人 / 第 3、4 人规则：标题和数值分在相邻两行
                if first == '2nd Pax':
                    pending = 'second'
                elif first.startswith('3rd'):
                    pending = 'extra'
                elif pending and _parse_rule(first):
                    promo[pending].append(_parse_rule(first))
                    pending = None
                elif first.startswith('*'):
                    promo['note'] = first.lstrip('*')
    return promos


def _parse_routes(lines, warnings):
    """解析 Itinerary 段：航线、出发日期、每日行程、脚注"""
    routes, route, reading_dates = [], None, False
    for line in lines:
        head = re.match(rf'(\d+)-Night (.+?) Cruise\s*({SYMBOL})$', line)
        if head:
            route = {'symbol': head.group(3), 'nights': int(head.group(1)), 'name_en': line[:head.start(3)].strip(),
                     'name_cn': '', 'dates': [], 'days': [], 'notes': []}
            routes.append(route)
            reading_dates = False
            continue
        if route is None:
            continue
        if line.startswith('NOTE:'):
            route = None
            continue
        day = re.match(r'Day (\d+) \((\w+)\)\s*(.*)$', line)
        if day:
            reading_dates = False
            route['days'].append({'day': int(day.group(1)), 'weekday': day.group(2),
                                  'title': day.group(3), 'items': []})
        elif line.startswith('Sailing on') or reading_dates:
            reading_dates = True
            for value, mark in re.findall(rf'({DATE})\s*([*^])?', line):
                route['dates'].append({'date': _to_date(value), 'mark': mark})
        elif re.match(r'[*^]\S', line):
            route['notes'].append({'mark': line[0], 'text': line[1:].strip()})
        elif line != '•' and route['days']:
            route['days'][-1]['items'].append(line.rstrip('.'))

    for route in routes:
        if not route['days'] or not route['dates']:
            warnings.append(f"航线「{route['name_en']}」的行程或日期没有读到")
    return routes


def _parse_surcharges(text):
    ports = [{'price': float(p), 'side': side, 'date': _to_date(d)} for p, side, d in
             re.findall(rf'SGD (\d+(?:\.\d+)?) \(on/(before|after) ({DATE})\)', text)]
    flat = None if ports else re.search(r'Port charges[^.•]*?SGD (\d+(?:\.\d+)?)', text)
    fuel = re.search(r'Fuel Surcharges?[^•]*?SGD (\d+(?:\.\d+)?)', text)
    gratuity = [(re.sub(r'\s', '', names).lower(), float(price)) for price, names in
                re.findall(r'SGD (\d+(?:\.\d+)?) for (.+?) Staterooms', text)]

    def port_for(day):
        for p in ports:
            if (p['side'] == 'before' and day <= p['date']) or (p['side'] == 'after' and day >= p['date']):
                return p['price']
        return float(flat.group(1)) if flat else None

    def gratuity_for(cabin):
        # Oceanview / Ocean View 写法不一，去空格比较；Balcony Dlx 按 Balcony 收
        name = re.sub(r'\s', '', cabin['name_en']).lower()
        return next((price for names, price in gratuity
                     if any(name.startswith(n) for n in names.split('and'))), None)

    return port_for, (float(fuel.group(1)) if fuel else None), gratuity_for


def countries_of(routes):
    """行程停靠的国家（中文，去重保序）"""
    countries = []
    for route in routes:
        for item in route['days']:
            name = COUNTRIES_CN.get(item['title'].rsplit(',', 1)[-1].strip())
            if name and name not in countries:
                countries.append(name)
    return countries


def parse_cruise_pdf(content, filename=''):
    """解析报价单，返回 JSON 可序列化的字典"""
    try:
        doc = fitz.open(stream=content, filetype='pdf')
    except Exception as e:
        raise CruiseParseError('文件打不开，请确认是有效的 PDF') from e

    with doc:
        if doc.needs_pass:
            raise CruiseParseError('PDF 有密码保护，请先解除密码')
        warnings = []
        lines, repeated = _page_lines(doc)
        if not lines:
            raise CruiseParseError('PDF 里没有文字（可能是扫描件或图片），无法解析')
        promos = _parse_fare_tables(doc, warnings)

    promos = [p for p in promos if p['rows']]
    if not promos:
        raise CruiseParseError('没有找到价格表（需要含 “Promo code” 和航行日期的表格），请用手动录入')

    for i, promo in enumerate(promos):
        if promo['name'] in [p['name'] for p in promos[:i]]:
            promo['name'] += f' ({i + 1})'

    text = '\n'.join(lines)
    sections = _split_sections(lines)
    routes = _parse_routes(sections['itinerary'], warnings)

    # 中文航线名在首页标题行：「3 晚槟城 – 马六甲游轮 ~ // ...」
    for part in re.split(r'//|\n', text):
        cn = re.match(rf'\s*(\d+\s*晚.+?游轮)\s*({SYMBOL})\s*$', part)
        for route in routes:
            if cn and route['symbol'] == cn.group(2):
                route['name_cn'] = re.sub(r'(\d+)\s*晚\s*', r'\1晚', cn.group(1))

    # 促销有效期在表格外面，按出现顺序对应
    validity = re.findall(rf'Promotion is valid until ({DATE})', text)
    if len(validity) != len(promos):
        warnings.append(f'找到 {len(promos)} 个促销方案、{len(validity)} 个有效期，对不上，有效期已留空')
        validity = []

    # 核对行数：原文里的「日期+符号」行数应等于读到的价格行数
    fare_text = text.split('\nIncludes')[0]
    raw_rows = len(re.findall(rf'^{DATE}\s*(?:{SYMBOL})', fare_text, re.M))
    parsed_rows = sum(len(p['rows']) for p in promos)
    if raw_rows != parsed_rows:
        warnings.append(f'原文有 {raw_rows} 行航期价格，只读到 {parsed_rows} 行，请对照 PDF 检查')

    port_for, fuel, gratuity_for = _parse_surcharges(' '.join(_bullets(sections['excludes'])))
    single = re.search(r'Single occupancy will be charged at (\d+)%', text)
    max_pax = {code: NUMBER_WORDS.get(n.lower()) or int(n) for code, n in
               re.findall(r'maximum occupancy for [^(]*\((\w+)\) cabins is (\d+|two|three|four|five) guests', text, re.I)}

    # ---------- 航期：价格表 + 行程日期合并 ----------
    listed = {}
    for route in routes:
        for item in route['dates']:
            listed.setdefault(item['date'], []).append((route, item['mark']))

    sailings = {}
    for promo in promos:
        for cabin in promo['cabins']:
            cabin['max_pax'] = max_pax.get(cabin['code'], 4)
        if promo['first_only'] and not promo['second']:
            warnings.append(f"「{promo['name']}」没有读到第 2 人的价格规则")
        if not promo['extra']:
            warnings.append(f"「{promo['name']}」没有读到第 3、4 人的价格规则")
        for row in promo['rows']:
            sailing = sailings.setdefault(row['date'], {'symbol': row['symbol'], 'tags': [], 'fares': []})
            if sailing['symbol'] != row['symbol']:
                warnings.append(f"{row['date']} 在不同价格表里的航线符号不一致"
                                f"（{sailing['symbol']} / {row['symbol']}），已用 {sailing['symbol']}")
            sailing['tags'] += [t for t in row['tags'] if t not in sailing['tags']]
            for cabin, price in zip(promo['cabins'], row['values']):
                sailing['fares'].append({
                    'promo': promo['name'], 'cabin': cabin['code'], 'first': price,
                    'second': _apply_rule(promo['second'], row['tags'], price) if promo['first_only'] else price,
                    'extra': _apply_rule(promo['extra'], row['tags'], price),
                    'single': round(price * int(single.group(1)) / 100, 2) if single and price is not None else None,
                    'gratuity': gratuity_for(cabin),
                })

    names = {r['symbol']: r['name_cn'] or r['name_en'] for r in routes}
    for day, matches in sorted(listed.items()):
        symbols = [r['symbol'] for r, _ in matches]
        if day not in sailings:
            sailings[day] = {'symbol': symbols[0], 'tags': [], 'fares': []}
        chosen = sailings[day]['symbol']
        if len(symbols) > 1:
            warnings.append(f"{day} 同时列在两条航线下（{'、'.join(names[s] for s in symbols)}），"
                            f"已按{'价格表' if sailings[day]['fares'] else '先列出的'}取"
                            f"「{names.get(chosen, chosen)}」，请向代理确认")

    result = []
    for day, sailing in sorted(sailings.items()):
        route = next((r for r in routes if r['symbol'] == sailing['symbol']), None)
        label = names.get(sailing['symbol'], sailing['symbol'] or '未知航线')
        note = ''
        if route is None:
            warnings.append(f'{day} 的航线符号「{sailing["symbol"]}」没有对应行程')
        else:
            mark = next((m for r, m in listed.get(day, []) if r is route), None)
            if mark is None:
                warnings.append(f'{day} 有价格，但「{label}」的行程日期里没有这一天')
            elif mark:
                note = next((n['text'] for n in route['notes'] if n['mark'] == mark), '')
            if route['days'] and not route['days'][0]['weekday'].lower().startswith(WEEKDAYS[day.weekday()]):
                warnings.append(f"{day} 是{'周' + '一二三四五六日'[day.weekday()]}，"
                                f"与「{label}」写的出发日 {route['days'][0]['weekday']} 不符，日期可能有误")
        port = port_for(day)
        if port is None and sailing['fares']:
            warnings.append(f'{day} 没有对应的港务费')
        result.append({'date': day.isoformat(), 'symbol': sailing['symbol'], 'tag': ', '.join(sailing['tags']),
                       'note': note, 'port': port, 'fuel': fuel, 'fares': sailing['fares']})

    if fuel is None:
        warnings.append('没有读到燃油费')
    if any(f['gratuity'] is None for s in result for f in s['fares']):
        warnings.append('有舱型没有读到小费')

    # ---------- 基本信息 ----------
    berth = re.search(r'NOTE: (.+?) will berth at (.+?)(?: for all sailings)?\.?$', text, re.M)
    ship = berth.group(1) if berth else ''
    if not ship:
        warnings.append('没有读到船名，请手动填写')
    company = re.search(r'stipulated by (.+?) apply', text)
    updated = re.search(rf'Rates were updated on: ({DATE})', text)
    nights = routes[0]['nights'] if routes else None
    if len({r['nights'] for r in routes}) > 1:
        warnings.append('报价单里有不同晚数的航线，晚数按第一条航线填写')
    ship_cn = SHIP_NAMES_CN.get(ship, '')
    countries = countries_of(routes)

    extra_notes = [m for m in re.findall(r'^(?:Note: .+|plus .+ card members)$', text, re.M)]
    return {
        'source_file': filename,
        'agent': re.sub(r'\s*\(.*?\)$', '', repeated and next(
            (r for r in repeated if re.search(r'PTE\.? LTD', r, re.I)), '') or ''),
        'updated_on': _to_date(updated.group(1)).isoformat() if updated else None,
        'ship_en': ship,
        'ship_cn': ship_cn,
        'company': company.group(1) if company else '',
        'port': berth.group(2) if berth else '',
        'nights': nights,
        'product_name': f"{ship_cn or ship} {nights or ''}晚邮轮 新加坡往返".strip(),
        'product_name_en': f'{ship} {nights}-Night Cruise from Singapore' if ship and nights else '',
        'country': '/'.join(countries),
        'destination': ' / '.join(re.sub(r'^\d+晚|游轮$', '', r['name_cn'] or r['name_en']) for r in routes),
        'includes': '\n'.join(_bullets(sections['includes'])),
        'excludes': '\n'.join(_bullets(sections['excludes'])),
        'important_notes': '\n'.join(extra_notes + _bullets(sections['conditions'])
                                     + _bullets(sections['important']) + _bullets(sections['remark'])),
        'promotions': [{'name': p['name'], 'note': p['note'], 'cabins': p['cabins'],
                        'valid_until': _to_date(validity[i]).isoformat() if validity else None}
                       for i, p in enumerate(promos)],
        'routes': [{**{k: r[k] for k in ('symbol', 'name_en', 'name_cn', 'days')},
                    'notes': [n['text'] for n in r['notes']]} for r in routes],
        'sailings': result,
        'warnings': warnings,
    }
