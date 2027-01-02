# -*- coding: utf-8 -*-
"""旅游项目附件、邮件附件搬出公开的 static 目录

static 下的文件由 nginx 直接发出，不检查登录，知道网址就能打开。
搬到 private_uploads/ 后只能通过下载接口（要员工登录）读取。数据库里的相对路径不变。

运行方式: python scripts/20270105_move_attachments_out_of_static.py

幂等，可重复执行。只搬文件；目标位置有内容不同的同名文件时保留原文件并报失败。
"""

import filecmp
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MOVES = [('project_attachments', 'project_attachments'),
         ('uploads/email_attachments', 'email_attachments')]


def move_tree(source, target):
    """返回 (搬走的文件数, 冲突的文件)"""
    moved, conflicts = 0, []
    for path in sorted(p for p in source.rglob('*') if p.is_file()):
        new_path = target / path.relative_to(source)
        if new_path.exists():
            if not filecmp.cmp(path, new_path, shallow=False):
                conflicts.append(path)
                continue
            path.unlink()       # 内容完全相同的副本
        else:
            new_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(path), str(new_path))
        moved += 1
    return moved, conflicts


def main(root=ROOT):
    failed = False
    for source, target in MOVES:
        moved, conflicts = move_tree(root / 'App_new' / 'static' / source, root / 'private_uploads' / target)
        print(f'[OK] {source}: 搬走 {moved} 个文件')
        for path in conflicts:
            failed = True
            print(f'[失败] 目标已有内容不同的同名文件，未搬: {path}')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
