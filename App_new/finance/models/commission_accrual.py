# -*- coding: utf-8 -*-
"""年底提成计提 - 记账时把每个项目、每个员工的金额存下来，供审计核对"""

from datetime import datetime

from App_new.exts import db


class CommissionAccrual(db.Model):
    """一次年底计提：年末计提一笔、次日冲回一笔"""
    __tablename__ = 'commission_accruals'

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    year_end = db.Column(db.Date, nullable=False, index=True, comment='财年最后一天')
    total_amount = db.Column(db.Numeric(12, 2), nullable=False, comment='计提合计')
    status = db.Column(db.String(20), nullable=False, default='posted', comment='posted已记账/cancelled已撤回')
    entry_id = db.Column(db.Integer, db.ForeignKey('project_journal_entries.id'), nullable=True, comment='计提分录')
    reversal_entry_id = db.Column(db.Integer, db.ForeignKey('project_journal_entries.id'), nullable=True,
                                  comment='次日冲回分录')
    created_by = db.Column(db.String(50), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    cancelled_by = db.Column(db.String(50), nullable=True)
    cancelled_at = db.Column(db.DateTime, nullable=True)

    entry = db.relationship('JournalEntry', foreign_keys=[entry_id])
    reversal_entry = db.relationship('JournalEntry', foreign_keys=[reversal_entry_id])
    lines = db.relationship('CommissionAccrualLine', backref='accrual', lazy='select',
                            cascade='all, delete-orphan', order_by='CommissionAccrualLine.id')


class CommissionAccrualLine(db.Model):
    """计提明细：一个项目一个员工一行"""
    __tablename__ = 'commission_accrual_lines'

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    accrual_id = db.Column(db.Integer, db.ForeignKey('commission_accruals.id'), nullable=False, index=True)
    # 项目、员工都不设外键：以后被删除时计提记录仍要保留
    header_id = db.Column(db.Integer, nullable=False, comment='项目ID')
    hid = db.Column(db.String(50), nullable=True, comment='项目编号')
    order_type = db.Column(db.String(20), nullable=True, comment='订单类型')
    basis = db.Column(db.String(50), nullable=True, comment='金额依据')
    year_share = db.Column(db.Numeric(7, 4), nullable=False, default=1, comment='收入归属本财年的比例')
    user_id = db.Column(db.Integer, nullable=False, comment='员工ID')
    staff_name = db.Column(db.String(100), nullable=True, comment='员工姓名')
    account_code = db.Column(db.String(20), nullable=False, comment='费用科目')
    amount = db.Column(db.Numeric(12, 2), nullable=False, comment='计提金额')
