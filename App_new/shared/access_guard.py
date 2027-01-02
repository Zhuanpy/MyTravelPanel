# -*- coding: utf-8 -*-
"""全站访问限制：默认只有登录的员工/管理员能访问，客户用的页面在这里列出来

以前靠每个路由自己加 @login_required，漏加的很多（常旅客护照资料、收据都能匿名打开）。
现在反过来：没有列在下面的蓝图，一律要员工登录。新加的后台页面自动受保护；
新加给客户看的页面，才需要登记到这里。

路由自己的 @staff_only、@admin_only、员工等级限制照常生效，这里只是最外面一层。
"""

from flask import flash, jsonify, redirect, request, url_for
from flask_login import current_user

from App_new.auth.token_auth import wants_json_response
from App_new.exts import login_manager

INTERNAL_ROLES = ('staff', 'admin')

# 面向访客和会员的蓝图；需要会员登录的路由由它们自己检查
OPEN_BLUEPRINTS = {
    'public', 'guest', 'shared', 'mobile',
    'auth_profile', 'admin_auth',
    'member', 'orders', 'cart',
    'hermes_api',       # 自检接口，自己返回 token 状态
}

# 内部蓝图里唯一给外人看的：电子名片
OPEN_ENDPOINTS = {'staff.business_card'}

# 开放蓝图里的内部页面。手机版员工页面原来只查是否登录，会员能自己注册，也就能看到项目和发票
INTERNAL_ENDPOINTS = {
    'shared.legacy_home', 'shared.open_package_folder', 'shared.open_package_project_folder',
    'shared.open_bill_project_folder', 'shared.add_visa_information', 'shared.resource_file',
} | {f'mobile.{name}' for name in (
    'index', 'staff_dashboard', 'projects', 'project_detail', 'edit_project', 'create_project',
    'project_receipts', 'create_receipt', 'project_invoices', 'invoice_detail', 'invoice_pdf',
    'todos', 'todo_detail', 'complete_todo', 'create_todo', 'search', 'scan', 'notifications', 'profile',
    'flight_tools', 'flight_conversion', 'booking_code', 'flight_order_create', 'accounts')}
INTERNAL_PREFIXES = ('guest.debug.',)


def is_open(endpoint):
    """这个 endpoint 是否不需要员工身份"""
    if '.' not in endpoint or endpoint in OPEN_ENDPOINTS:      # 静态文件、favicon、根路径
        return True
    if endpoint in INTERNAL_ENDPOINTS or endpoint.startswith(INTERNAL_PREFIXES):
        return False
    return endpoint.split('.')[0] in OPEN_BLUEPRINTS


def init_access_guard(app):
    @app.before_request
    def _require_internal_user():
        if request.endpoint is None or is_open(request.endpoint):
            return None
        if not current_user.is_authenticated:
            return login_manager.unauthorized()
        if current_user.role and current_user.role.name in INTERNAL_ROLES:
            return None
        if wants_json_response(request):
            return jsonify({'success': False, 'error': 'forbidden_role', 'message': '仅限员工使用'}), 403
        flash('您没有权限访问此页面', 'error')
        return redirect(url_for('public.index'))
