# -*- coding: utf-8 -*-
"""REF 变更记录

EO 已付款后 REF 进入「仅改行程」模式：钱相关字段锁死，只允许改航段与票务信息
（航班变动后要给客户重出行程单）。每次保存在这里留一条记录，
写明谁、什么时候、把什么从什么改成什么，便于事后追溯。
"""

import json
from datetime import datetime

from App_new.exts import db


class ProjectRefChangeLog(db.Model):
    __tablename__ = 'project_ref_change_logs'

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    ref_id = db.Column(db.Integer, db.ForeignKey('project_refs.id', ondelete='CASCADE'),
                       nullable=False, index=True, comment='REF ID')
    header_id = db.Column(db.Integer, nullable=True, comment='项目ID(冗余，便于按项目查)')
    change_type = db.Column(db.String(30), nullable=False, default='itinerary',
                            comment='变更类型：itinerary=仅改行程')
    summary = db.Column(db.Text, nullable=True, comment='变更摘要(逐行：字段 旧值 → 新值)')
    before_data = db.Column(db.Text, nullable=True, comment='变更前快照(JSON)')
    after_data = db.Column(db.Text, nullable=True, comment='变更后快照(JSON)')
    operator_id = db.Column(db.Integer, db.ForeignKey('auth_users.id', ondelete='SET NULL'),
                            nullable=True, comment='操作人ID')
    operator_name = db.Column(db.String(100), nullable=True, comment='操作人姓名(缓存)')
    created_at = db.Column(db.DateTime, default=datetime.now, nullable=False, comment='变更时间')

    @property
    def summary_lines(self):
        return [line for line in (self.summary or '').split('\n') if line.strip()]

    def to_dict(self):
        return {
            'id': self.id,
            'ref_id': self.ref_id,
            'change_type': self.change_type,
            'summary': self.summary_lines,
            'before': json.loads(self.before_data) if self.before_data else None,
            'after': json.loads(self.after_data) if self.after_data else None,
            'operator_name': self.operator_name,
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S') if self.created_at else None,
        }
