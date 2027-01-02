# -*- coding: utf-8 -*-
"""公司信件 - 信件生成器保存的历史信件"""

from datetime import datetime

from App_new.exts import db


class CompanyLetter(db.Model):
    """一封信件；PDF 不存文件，每次按内容重新生成"""
    __tablename__ = 'company_letters'

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    letter_date = db.Column(db.Date, nullable=False, comment='信件日期')
    recipient_name = db.Column(db.String(200), nullable=False, comment='收件人')
    recipient_title = db.Column(db.String(200), nullable=True, comment='收件人职位/部门')
    recipient_company = db.Column(db.String(200), nullable=True, comment='收件单位')
    recipient_address = db.Column(db.String(300), nullable=True, comment='收件地址')
    subject = db.Column(db.String(300), nullable=False, comment='主题')
    body = db.Column(db.Text, nullable=False, comment='正文')
    sender_name = db.Column(db.String(100), nullable=False, comment='签名人')
    sender_title = db.Column(db.String(100), nullable=True, comment='签名人职位')
    sender_dept = db.Column(db.String(100), nullable=True, comment='签名人部门')
    sender_phone = db.Column(db.String(50), nullable=True, comment='联系电话')
    created_by = db.Column(db.Integer, db.ForeignKey('auth_users.id'), nullable=True, index=True, comment='创建人')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, index=True)

    creator = db.relationship('AuthUser', foreign_keys=[created_by])

    # 页面表单字段：名称 -> (中文名, 是否必填)
    TEXT_FIELDS = {
        'recipient_name': ('收件人', True), 'recipient_title': ('收件人职位', False),
        'recipient_company': ('收件单位', False), 'recipient_address': ('收件地址', False),
        'subject': ('主题', True), 'body': ('正文', True),
        'sender_name': ('签名人', True), 'sender_title': ('签名人职位', False),
        'sender_dept': ('签名人部门', False), 'sender_phone': ('联系电话', False),
    }
    SENDER_FIELDS = ('sender_name', 'sender_title', 'sender_dept', 'sender_phone')

    @property
    def creator_name(self):
        if not self.creator:
            return ''
        profile = self.creator.profile
        has_name = profile and (profile.first_name or profile.last_name)
        return profile.get_full_name() if has_name else self.creator.username

    def to_dict(self):
        data = {name: getattr(self, name) or '' for name in self.TEXT_FIELDS}
        data.update(id=self.id, letter_date=self.letter_date.isoformat())
        return data

    def to_list_item(self):
        return {
            'id': self.id, 'subject': self.subject, 'letter_date': self.letter_date.isoformat(),
            'recipient': self.recipient_company or self.recipient_name, 'creator': self.creator_name,
        }
