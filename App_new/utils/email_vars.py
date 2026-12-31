# -*- coding: utf-8 -*-
"""
邮件模板通用变量（所有发送页面共用，由服务端替换）
"""

from datetime import datetime, timedelta

_MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July',
           'August', 'September', 'October', 'November', 'December']


def get_soa_month(today=None):
    """SOA 对账月份，如 December 2026。

    16 号及以后取当月，15 号及以前取上个月，月底或次月初发送都对应同一个月。
    默认按新加坡时间（UTC+8）取今天，不受服务器时区影响。
    """
    today = today or (datetime.utcnow() + timedelta(hours=8))
    year, month = today.year, today.month
    if today.day <= 15:
        year, month = (year - 1, 12) if month == 1 else (year, month - 1)
    return f'{_MONTHS[month - 1]} {year}'


def replace_common_vars(text):
    """替换与页面无关的通用变量"""
    if not text:
        return text
    return text.replace('{soa_month}', get_soa_month())


def template_to_dict(template):
    """模板转字典供发送弹窗使用，通用变量已替换"""
    data = template.to_dict()
    data['subject'] = replace_common_vars(data['subject'])
    data['body'] = replace_common_vars(data['body'])
    return data
