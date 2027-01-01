# -*- coding: utf-8 -*-
"""OCBC 流水里银行自己产生的款项自动入账：手续费记费用，返现和利息记其他收入

上传账单后和页面按钮共用。这里的函数都不 commit，由调用方提交。
"""

from App_new.finance.services import bank_charge, other_income_matching


def pending():
    """待入账的流水 [(类型, 流水)]，按日期排"""
    items = [('手续费', t) for t in bank_charge.pending_query()]
    items += [('返现/利息', t) for t in other_income_matching.pending_bank_income_query()]
    return sorted(items, key=lambda i: (i[1].transaction_date, i[1].id))


def record_all(user):
    """全部入账并关联，返回给用户看的说明；没有可处理的返回空字符串"""
    lines = []
    for label, record in (('手续费', bank_charge.record_all),
                          ('返现/利息', other_income_matching.record_bank_income)):
        text = summary(record(user))
        if text:
            lines.append(f'{label}：{text}')
    return '\n'.join(lines)


def summary(result):
    parts = []
    if result['created']:
        parts.append(f"新入账 {result['created']} 笔，合计 {result['total']:.2f}")
    if result['linked']:
        parts.append(f"关联已有记录 {result['linked']} 笔")
    if result['skipped']:
        parts.append('可能已经记过、没有重复入账：' + '，'.join(result['skipped']))
    return '；'.join(parts)
