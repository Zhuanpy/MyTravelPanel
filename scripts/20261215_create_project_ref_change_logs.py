# -*- coding: utf-8 -*-
"""新建 project_ref_change_logs 表（REF 变更记录）

EO 已付款的机票 REF 可走「仅改行程」模式修改航段/票务信息，
每次保存记一条：操作人、时间、变更摘要、前后快照。

运行方式: python scripts/20261215_create_project_ref_change_logs.py

幂等，可重复执行。
"""

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import inspect, text
from App_new import create_app
from App_new.exts import db

app = create_app()

TABLE = 'project_ref_change_logs'
DDL = f"""
CREATE TABLE {TABLE} (
    id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    ref_id INT NOT NULL COMMENT 'REF ID',
    header_id INT NULL COMMENT '项目ID(冗余，便于按项目查)',
    change_type VARCHAR(30) NOT NULL DEFAULT 'itinerary' COMMENT '变更类型：itinerary=仅改行程',
    summary TEXT NULL COMMENT '变更摘要(逐行：字段 旧值 → 新值)',
    before_data TEXT NULL COMMENT '变更前快照(JSON)',
    after_data TEXT NULL COMMENT '变更后快照(JSON)',
    operator_id INT NULL COMMENT '操作人ID',
    operator_name VARCHAR(100) NULL COMMENT '操作人姓名(缓存)',
    created_at DATETIME NOT NULL COMMENT '变更时间',
    INDEX ix_project_ref_change_logs_ref_id (ref_id),
    CONSTRAINT fk_ref_change_logs_ref FOREIGN KEY (ref_id) REFERENCES project_refs(id) ON DELETE CASCADE,
    CONSTRAINT fk_ref_change_logs_operator FOREIGN KEY (operator_id) REFERENCES auth_users(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='REF变更记录'
"""


def main():
    with app.app_context():
        with db.engine.begin() as conn:
            if inspect(conn).has_table(TABLE):
                print(f'[已存在] 表 {TABLE}')
                return
            conn.execute(text(DDL))
            print(f'[新建] 表 {TABLE}')


if __name__ == '__main__':
    main()
