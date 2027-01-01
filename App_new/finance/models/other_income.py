# -*- coding: utf-8 -*-
"""其他收入模型 - 和客户订单无关的收入（银行返现、利息、供应商佣金等）"""

from datetime import datetime

from App_new.exts import db


class OtherIncome(db.Model):
    """一笔其他收入，保存时即记账"""
    __tablename__ = 'other_incomes'

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    income_number = db.Column(db.String(30), unique=True, nullable=False, comment='收入单编号')
    income_date = db.Column(db.Date, nullable=False, index=True, comment='到账日期')
    income_account_id = db.Column(db.Integer, db.ForeignKey('project_chart_of_accounts.id'), nullable=False,
                                  comment='收入科目ID')
    bank_account_id = db.Column(db.Integer, db.ForeignKey('project_chart_of_accounts.id'), nullable=False,
                                comment='到账账户科目ID')
    amount = db.Column(db.Numeric(12, 2), nullable=False, comment='金额(SGD)')
    description = db.Column(db.String(200), nullable=False, comment='描述')
    payer_name = db.Column(db.String(100), nullable=True, comment='付款方')
    status = db.Column(db.String(20), nullable=False, default='posted', comment='posted已入账/cancelled已作废')
    journal_entry_id = db.Column(db.Integer, db.ForeignKey('project_journal_entries.id'), nullable=True,
                                 comment='当前有效的日记账分录ID')
    created_by = db.Column(db.String(50), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_by = db.Column(db.String(50), nullable=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    income_account = db.relationship('ChartOfAccount', foreign_keys=[income_account_id], lazy='joined')
    bank_account = db.relationship('ChartOfAccount', foreign_keys=[bank_account_id], lazy='joined')
    journal_entry = db.relationship('JournalEntry', foreign_keys=[journal_entry_id], lazy='joined')

    @property
    def status_display(self):
        return 'Posted 已入账' if self.status == 'posted' else 'Cancelled 已作废'

    @staticmethod
    def generate_number():
        """编号格式：OI-YYYYMMDD-XXXX"""
        prefix = f"OI-{datetime.now():%Y%m%d}-"
        last = db.session.query(db.func.max(OtherIncome.income_number)).filter(
            OtherIncome.income_number.like(f'{prefix}%')).scalar()
        return f"{prefix}{int(last.split('-')[-1]) + 1 if last else 1:04d}"
