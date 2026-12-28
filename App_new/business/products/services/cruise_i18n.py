# -*- coding: utf-8 -*-
"""
邮轮报价单的中文对照

报价 PDF 只有英文行程和条款，这里用固定词库翻译常见句子。
翻不出来的返回 None，由页面保留英文并提醒人工处理，不做猜测性翻译。
"""

import re

LANGUAGES = [('both', '中英对照'), ('zh', '中文'), ('en', '英文')]
DEFAULT_LANGUAGE = 'both'
WEEKDAYS = '一二三四五六日'
NUMBERS = {'two': '2', 'three': '3', 'four': '4', 'five': '5'}

# 地点、船公司、码头、促销名称等专有名词
NAMES = {
    'Penang': '槟城', 'Kuala Lumpur': '吉隆坡', 'Port Klang': '巴生港', 'Melaka': '马六甲', 'Phuket': '普吉岛',
    'Redang': '热浪岛', 'Langkawi': '兰卡威', 'Singapore': '新加坡', 'Malaysia': '马来西亚', 'Thailand': '泰国',
    'Indonesia': '印度尼西亚', 'Vietnam': '越南',
    'StarDream Cruises': '星梦邮轮',
    'Marina Bay Cruise Centre': '滨海湾邮轮中心',
    'Swettenham Pier Cruise Terminal': '瑞天咸邮轮码头',
    'Port Klang Cruise Terminal': '巴生港邮轮码头',
    'ICQS Termina': 'ICQS 码头', 'ICQS Terminal': 'ICQS 码头',  # 前者是报价单原文的拼写
    'Deep Sea Port': '深水港',
    '12.12 Christmas Sale': '12.12 圣诞促销',
    '50% off 2nd Pax': '第二位乘客半价',
    'Saver Fares, Std Price': '特惠价/标准价',
}

# 整句，键为小写、去掉首尾符号的英文
SENTENCES = {
    'embarkation day': '登船日',
    'disembarkation day': '离船日',
    'high seas': '海上巡游',
    'ship will be docked at patong bay instead of deep-sea port in phuket': '本航次在普吉岛停靠芭东湾，不停靠深水港。',
    'ship returns to singapore on fri at 9am': '本航次于周五 09:00 返回新加坡。',
    'ship arrives penang on wed at 11 am and departs 8 pm': '本航次于周三 11:00 抵达槟城，20:00 开船。',
    'two nights’ onboard accommodation': '船上两晚住宿',
    'three nights’ onboard accommodation': '船上三晚住宿',
    'four nights’ onboard accommodation': '船上四晚住宿',
    'daily breakfast, lunch & dinner (sit-down dining or international buffet options)':
        '每日早、午、晚餐（桌边服务餐厅或国际自助餐）',
    'snacks and supper': '点心和夜宵',
    'access to most facilities and entertainment on board': '船上大部分设施和娱乐节目',
    'booking is subject to cabin availability and capacity control': '订位以实际舱位供应为准。',
    'each stateroom must have at least one passenger who is aged 18+': '每间客舱至少须有一位年满 18 岁的乘客。',
    'infants: 6 months–<2 years; must be at least 6 months on sailing date':
        '婴儿指 6 个月至未满 2 岁；开船当天须满 6 个月。',
    'infants and children must be included in the passenger headcount': '婴儿和儿童须计入乘客人数。',
    'pregnant guests must declare; those over 23 weeks cannot board': '孕妇须申报；怀孕超过 23 周不得登船。',
    'promotion is only applicable to singapore citizens and any foreigners holding a valid pass in singapore only':
        '此优惠仅适用于新加坡公民及持有新加坡有效准证的外国人。',
}


def _time(match):
    hour, minute, half = int(match.group(1)), match.group(2) or '00', match.group(3).lower()
    hour = hour % 12 + (12 if half == 'pm' else 0)
    return f'{hour:02d}:{minute}'


def _place(text):
    """「Penang, Malaysia」逐段翻译，任何一段不认识就整体放弃"""
    parts = [NAMES.get(p.strip()) for p in text.split(',')]
    return '，'.join(parts) if all(parts) else None


def translate(text):
    """英文 -> 中文；已含中文的原样返回，词库里没有的返回 None"""
    text = (text or '').strip()
    if re.search(r'[\u4e00-\u9fff]', text):
        return text
    if text in NAMES:
        return NAMES[text]
    core = re.sub(r"'", '’', text.lstrip('* ').rstrip('. '))
    if core.lower() in SENTENCES:
        return SENTENCES[core.lower()]

    timed = re.match(r'(\d{1,2})(?::(\d{2}))?\s*([ap]m):\s*(.+)$', core, re.I)
    if timed:
        action = timed.group(4)
        at = re.match(r'Arrive at (.+)$', action, re.I)
        if at:
            place = _place(at.group(1))
            done = f'抵达{place}' if place else None
        else:
            done = {'departure': '开船', 'depart': '开船', 'arrive': '抵达',
                    'return': '返回新加坡'}.get(action.lower())
        return f'{_time(timed)} {done}' if done else None

    terms = re.match(r'All other terms and conditions stipulated by (.+) apply$', core)
    if terms:
        return f'其他条款以{NAMES.get(terms.group(1), " " + terms.group(1) + " ")}的规定为准。'
    capacity = re.match(r'The maximum occupancy for (.+?) \((\w+)\) cabins is (\w+) guests$', core)
    if capacity:
        cabin = {'Interior': '内部', 'Ocean View': '海景', 'Balcony': '阳台'}.get(capacity.group(1))
        count = NUMBERS.get(capacity.group(3).lower(), capacity.group(3))
        return f'{cabin}客舱（{capacity.group(2)}）最多入住 {count} 人。' if cabin and count.isdigit() else None
    return _place(core)


def date_cn(day):
    return f'{day.year}年{day.month}月{day.day}日（周{WEEKDAYS[day.weekday()]}）'


def untranslated(texts):
    """没有中文对照的句子，去重保序"""
    return list(dict.fromkeys(t for t in texts if t and translate(t) is None))
