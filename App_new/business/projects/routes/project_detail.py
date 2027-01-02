# -*- coding: utf-8 -*-
"""
项目详情路由
包含项目详情显示、REF记录、财务统计等功能
"""

from flask import Blueprint, render_template, request, flash, redirect, url_for, jsonify
from flask_login import login_required, current_user
from ..services.project_service import ProjectService
from ..services.project_stats import ProjectStatsService
from App_new.utils.decorators import staff_only
from App_new.utils.permissions import can_access_project

from App_new.business.projects.models.ref import ProjectRef
from App_new.business.projects.services.ref_extra_info import enrich_ref_extra_data
from App_new.exts import db, csrf
from datetime import datetime
import traceback

# 创建蓝图
bp = Blueprint('detail', __name__)

@bp.route('/test')
def test_detail():
    """测试路由 - 验证基本功能"""
    return "项目详情路由工作正常！"

@bp.route('/<int:project_id>')
@login_required
@staff_only
def project_detail(project_id):
    """项目详情页面"""
    try:
        from App_new.business.projects.models.project import ProjectHeader
        from App_new.business.projects.models.project import CustomerCompany

        # 使用project_id查询ProjectHeader
        header = ProjectHeader.query.get_or_404(project_id)

        # 员工等级权限检查
        if not can_access_project(header, current_user):
            flash('您没有权限访问此项目', 'error')
            return redirect(url_for('business_projects.list.list_projects'))
        
        # 手动加载相关的REF数据
        refs = ProjectRef.query.filter_by(header_id=project_id).all()
        header.refs = refs

        # 获取上一个和下一个项目（优化查询）
        prev_header = ProjectHeader.query.filter(
            ProjectHeader.id < project_id
        ).order_by(ProjectHeader.id.desc()).limit(1).first()

        next_header = ProjectHeader.query.filter(
            ProjectHeader.id > project_id
        ).order_by(ProjectHeader.id.asc()).limit(1).first()

        # 获取公司信息（通过backref自动关联）
        company = header.company

        # 获取活跃的公司列表供选择（按客户归属过滤：1级员工只看自己归属 + 公共客户）
        companies_query = CustomerCompany.query.filter_by(status='active')
        _role = current_user.role.name if (current_user.is_authenticated and current_user.role) else None
        if _role == 'staff':
            _lvl = (current_user.profile.staff_level if current_user.profile else 1) or 1
            if _lvl < 2:
                companies_query = companies_query.filter(
                    db.or_(
                        CustomerCompany.staff_id.is_(None),
                        CustomerCompany.staff_id == current_user.id
                    )
                )
        companies = companies_query.order_by(CustomerCompany.company_name).all()

        # 获取项目的 leader 成员名称
        from App_new.business.projects.models.project_member import ProjectMember
        leader_member = ProjectMember.query.filter_by(
            header_id=project_id,
            is_leader=True
        ).first()
        if not leader_member:
            # 没有指定 leader，取第一个成员
            leader_member = ProjectMember.query.filter_by(header_id=project_id).first()

        leader_member_name = ''
        if leader_member:
            leader_member_name = leader_member.member_name
            if leader_member.title:
                leader_member_name = f"{leader_member.title} {leader_member.member_name}"

        # 获取供应商预付余额（用于在REF列表中显示）
        from App_new.business.projects.models.supplier_prepayment import SupplierPrepayment, PrepaymentUsage
        from App_new.business.projects.models.eo import ProjectEO
        from sqlalchemy import func
        supplier_balances = {}

        # 查询所有有余额的供应商预付记录
        # 注意：用 balance_amount > 0 过滤，不依赖 status，
        # 防止历史脏数据（status='consumed' 但余额恢复后 > 0）导致漏算
        prepayment_balances = db.session.query(
            SupplierPrepayment.supplier_id,
            func.sum(SupplierPrepayment.balance_amount).label('total_balance'),
            SupplierPrepayment.currency
        ).filter(
            SupplierPrepayment.balance_amount > 0,
            SupplierPrepayment.status != 'cancelled',
            SupplierPrepayment.status != 'draft'
        ).group_by(
            SupplierPrepayment.supplier_id,
            SupplierPrepayment.currency
        ).all()

        for supplier_id, total_balance, currency in prepayment_balances:
            if supplier_id:
                supplier_balances[supplier_id] = {
                    'balance': float(total_balance),
                    'currency': currency,
                    'pending_eo': 0,
                    'expected_balance': float(total_balance)
                }

        # 获取已经从预付款扣减过的EO ID列表（confirmed和pending都算，因为pending也已扣了balance_amount）
        used_eo_subquery = db.session.query(PrepaymentUsage.eo_id).filter(
            PrepaymentUsage.eo_id.isnot(None),
            PrepaymentUsage.status.in_(['confirmed', 'pending'])
        ).distinct().scalar_subquery()

        # 查询每个供应商的待付款EO总额（排除已从预付款扣减的）
        pending_eo_amounts = db.session.query(
            ProjectRef.supplier_id,
            func.sum(ProjectRef.cost_price).label('pending_total')
        ).join(
            ProjectEO, ProjectEO.ref_id == ProjectRef.id
        ).filter(
            ProjectRef.supplier_id.isnot(None),
            ProjectEO.status == 'confirmed',  # 待付款状态
            ~ProjectEO.id.in_(used_eo_subquery)  # 排除已扣减的
        ).group_by(
            ProjectRef.supplier_id
        ).all()

        # 更新预计余额
        for supplier_id, pending_total in pending_eo_amounts:
            if supplier_id in supplier_balances:
                pending_amount = float(pending_total) if pending_total else 0
                supplier_balances[supplier_id]['pending_eo'] = pending_amount
                supplier_balances[supplier_id]['expected_balance'] = supplier_balances[supplier_id]['balance'] - pending_amount

        # 结算状态分三档：已结算 / 可结算 / 未完成。
        # 原来只有「已结算 / 未结算」，看不出「条件已满足、等着结」和「还差东西」的区别。
        settle_blockers = [] if header.is_settled else header.settle_blockers
        can_settle = (not header.is_settled) and not settle_blockers

        # 客户预收余额：已收进来、还没被发票抵扣掉的部分。
        # 它是负债不是收入，项目页要能一眼看到，否则容易被当成"已经赚到的钱"。
        from App_new.business.projects.services.advance_offset import (
            get_advance_balance, available_advances)
        advance_balance = get_advance_balance(header.id)
        advance_receipts = available_advances(header.id)

        # REF明细列表上方的「收款」按钮直接在本页弹出新增项目收款，不用先进收款管理页。
        # 已结算项目不能再动钱，不准备弹窗。
        receipt_modal_ctx = {}
        if not header.is_settled:
            from App_new.business.projects.routes.project_receipt import build_receipt_modal_context
            receipt_modal_ctx = build_receipt_modal_context(header)

        return render_template('business/projects/project_detail.html',
                               **receipt_modal_ctx,
                               receipt_return_to='detail',
                               advance_balance=advance_balance,
                               advance_receipts=advance_receipts,
                               header=header,
                               company=company,
                               companies=companies,
                               prev_header=prev_header,
                               next_header=next_header,
                               leader_member_name=leader_member_name,
                               supplier_balances=supplier_balances,
                               can_settle=can_settle,
                               settle_blockers=settle_blockers)
                               
    except Exception as e:
        error_msg = str(e)
        print(f"ERROR: 加载项目详情失败")
        print(f"ERROR: 错误类型: {type(e).__name__}")
        print(f"ERROR: 错误信息: {error_msg}")
        import traceback
        error_trace = traceback.format_exc()
        print(f"ERROR: 完整堆栈:\n{error_trace}")
        
        # 记录到日志文件
        import logging
        logger = logging.getLogger(__name__)
        logger.error(f"项目详情页面加载失败 [project_id={project_id}]: {error_msg}")
        logger.error(f"完整堆栈: {error_trace}")
        
        flash(f'加载项目详情失败：{error_msg}', 'error')
        return redirect(url_for('business_projects.list.list_projects'))

@bp.route('/goto')
@login_required
@staff_only
def goto_project():
    """根据 HID 号码跳转到对应项目详情页面

    支持输入完整 HID（如 H1016）或纯数字（如 1016），
    优先精确匹配，其次模糊匹配。
    """
    from App_new.business.projects.models.project import ProjectHeader

    import re
    import unicodedata

    raw = (request.args.get('hid') or '').strip()
    if not raw:
        flash('请输入 HID 号码', 'warning')
        return redirect(url_for('business_projects.list.list_projects'))

    # 规范化：全角转半角（中文输入法会打出「１２０５」「Ｈ」），
    # 去掉空格/横杠等符号，统一大写
    hid = re.sub(r'[^0-9A-Za-z]', '', unicodedata.normalize('NFKC', raw)).upper()
    if not hid:
        flash(f'未找到 HID 为 "{raw}" 的项目', 'warning')
        return redirect(url_for('business_projects.list.list_projects'))

    # 1) HID 统一是「H + 数字」：带不带 H 都按 H + 数字精确匹配
    digits = hid[1:] if hid.startswith('H') else hid
    header = None
    if digits.isdigit():
        header = ProjectHeader.query.filter_by(hid=f'H{digits}').first()

    # 2) 其它格式按原样精确匹配
    if not header:
        header = ProjectHeader.query.filter_by(hid=hid).first()

    # 3) 模糊匹配（取最新一个）—— 只给非编号格式的输入用。
    #    输入的是编号（100 / H100）却精确匹配不到，说明这个 HID 不存在，
    #    不能按包含去猜，否则 100 会跳到 H1100，比报「未找到」更误导
    if not header and not digits.isdigit():
        header = ProjectHeader.query.filter(
            ProjectHeader.hid.ilike(f'%{hid}%')
        ).order_by(ProjectHeader.id.desc()).first()

    if not header:
        flash(f'未找到 HID 为 "{raw}" 的项目', 'warning')
        return redirect(url_for('business_projects.list.list_projects'))

    # 权限检查
    if not can_access_project(header, current_user):
        flash('您没有权限访问此项目', 'error')
        return redirect(url_for('business_projects.list.list_projects'))

    return redirect(url_for('business_projects.detail.project_detail', project_id=header.id))

@bp.route('/<int:project_id>/refs')
@login_required
@staff_only
def project_refs(project_id):
    """项目REF记录列表"""
    try:
        project_service = ProjectService()
        
        # 获取项目信息
        project = project_service.get_project_by_id(project_id)
        if not project:
            return jsonify({'success': False, 'error': '项目不存在'}), 404
        
        # 获取REF记录
        refs = project_service.get_project_refs(project_id)
        
        return jsonify({
            'success': True,
            'data': [ref.to_dict() for ref in refs]
        })
        
    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@bp.route('/<int:project_id>/stats')
@login_required
@staff_only
def project_stats(project_id):
    """项目统计信息"""
    try:
        stats_service = ProjectStatsService()
        
        # 获取项目统计
        stats = stats_service.get_project_stats(project_id)
        
        return jsonify({
            'success': True,
            'data': stats
        })
        
    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


@bp.route('/header/<int:header_id>/reminder', methods=['POST', 'PUT'])
@login_required
@staff_only
def manage_reminder(header_id):
    """添加或更新项目提醒"""
    try:
        from App_new.business.projects.models.project import ProjectHeader
        
        # 获取项目
        header = ProjectHeader.query.get_or_404(header_id)
        
        # 获取请求数据
        data = request.get_json()
        reminder_event = data.get('reminder_event', '').strip()
        reminder_date_str = data.get('reminder_date', '')
        
        # 验证数据
        if not reminder_event:
            return jsonify({
                'success': False,
                'message': '提醒事件不能为空'
            }), 400
        
        if not reminder_date_str:
            return jsonify({
                'success': False,
                'message': '提醒日期不能为空'
            }), 400
        
        # 解析日期（兼容 datetime-local 和 date 两种格式）
        try:
            if 'T' in reminder_date_str:
                reminder_date = datetime.strptime(reminder_date_str, '%Y-%m-%dT%H:%M')
            else:
                reminder_date = datetime.strptime(reminder_date_str, '%Y-%m-%d')
        except ValueError:
            return jsonify({
                'success': False,
                'message': '提醒日期格式不正确'
            }), 400
        
        # 检查日期不能早于今天
        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        if reminder_date < today:
            return jsonify({
                'success': False,
                'message': '提醒日期不能早于今天'
            }), 400
        
        # 更新提醒信息
        header.reminder_event = reminder_event
        header.reminder_date = reminder_date
        header.reminder_sent = False  # 重置发送状态
        
        db.session.commit()
        
        # 注意：header.reminder_event/date 单字段仅保留用于邮件提醒（email_reminder.py 直接读取）
        # 不再向 Todo 表生成"项目提醒: HID"型旧式 todo —— 多提醒已迁移到 ProjectReminder/新版 Todo
        # （source_type='project_reminder'）系统，由 /projects/reminder/<header>/create 路由维护
        
        action = '添加' if request.method == 'POST' else '更新'
        return jsonify({
            'success': True,
            'message': f'提醒{action}成功'
        })
        
    except Exception as e:
        db.session.rollback()
        print(f"DEBUG: Error managing reminder: {str(e)}")
        return jsonify({
            'success': False,
            'message': f'操作失败：{str(e)}'
        }), 500


@bp.route('/header/<int:header_id>/reminder', methods=['DELETE'])
@login_required
@staff_only
def delete_reminder(header_id):
    """删除项目提醒"""
    try:
        from App_new.business.projects.models.project import ProjectHeader
        
        # 获取项目
        header = ProjectHeader.query.get_or_404(header_id)
        
        # 清除提醒信息
        header.reminder_event = None
        header.reminder_date = None
        header.reminder_sent = False
        
        db.session.commit()
        
        return jsonify({
            'success': True,
            'message': '提醒删除成功'
        })
        
    except Exception as e:
        db.session.rollback()
        print(f"DEBUG: Error deleting reminder: {str(e)}")
        return jsonify({
            'success': False,
            'message': f'删除失败：{str(e)}'
        }), 500

@bp.route('/<int:project_id>/receipts')
@login_required
@staff_only
def project_receipts(project_id):
    """项目收款记录列表"""
    try:
        project_service = ProjectService()
        
        # 获取项目信息
        project = project_service.get_project_by_id(project_id)
        if not project:
            return jsonify({'success': False, 'error': '项目不存在'}), 404
        
        # 获取收款记录
        receipts = project_service.get_project_receipts(project_id)
        
        return jsonify({
            'success': True,
            'data': [receipt.to_dict() for receipt in receipts]
        })
        
    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@bp.route('/<int:project_id>/payments')
@login_required
@staff_only
def project_payments(project_id):
    """项目付款记录列表"""
    try:
        project_service = ProjectService()
        
        # 获取项目信息
        project = project_service.get_project_by_id(project_id)
        if not project:
            return jsonify({'success': False, 'error': '项目不存在'}), 404
        
        # 获取付款记录
        payments = project_service.get_project_payments(project_id)
        
        return jsonify({
            'success': True,
            'data': [payment.to_dict() for payment in payments]
        })
        
    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@bp.route('/<int:project_id>/documents')
@login_required
@staff_only
def project_documents(project_id):
    """项目文档列表"""
    try:
        project_service = ProjectService()
        
        # 获取项目信息
        project = project_service.get_project_by_id(project_id)
        if not project:
            return jsonify({'success': False, 'error': '项目不存在'}), 404
        
        # 获取文档记录
        documents = project_service.get_project_documents(project_id)
        
        return jsonify({
            'success': True,
            'data': [doc.to_dict() for doc in documents]
        })
        
    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


# ==================== 打印REF价格单 ====================

@bp.route('/<int:project_id>/print-statement')
@login_required
@staff_only
def print_statement(project_id):
    """打印REF价格单（Price Statement）"""
    try:
        from App_new.business.projects.models.project import ProjectHeader
        from App_new.business.projects.models.project_member import ProjectMember
        import json

        header = ProjectHeader.query.get_or_404(project_id)

        # 权限检查
        if not can_access_project(header, current_user):
            flash('您没有权限访问此项目', 'error')
            return redirect(url_for('business_projects.list.list_projects'))

        # 加载REF数据
        all_refs = ProjectRef.query.filter_by(header_id=project_id).all()

        # ?refs=1,2,3 只打印选中的REF；不带参数（或一个都没匹配上）就打印全部
        selected_ids = {int(x) for x in request.args.get('refs', '').split(',') if x.strip().isdigit()}
        refs = [r for r in all_refs if r.id in selected_ids] or all_refs
        selected_ids = {r.id for r in refs}

        # 为每个REF构建extra_data（复用invoice的逻辑）
        def build_ref_extra_data(ref):
            extra_data = {}
            if ref.extra_info:
                try:
                    extra_data = json.loads(ref.extra_info)
                except (json.JSONDecodeError, TypeError):
                    extra_data = {}

            # 机票类型：从flight_passengers表获取乘客信息
            if hasattr(ref, 'flight_passengers') and ref.flight_passengers:
                pax_names = [p.name for p in ref.flight_passengers if p.name]
                extra_data['pax_names_display'] = ', '.join(pax_names)
                if hasattr(ref, 'flight_segments') and ref.flight_segments:
                    seg = ref.flight_segments[0]
                    if seg.departure_time:
                        extra_data['departure_date'] = seg.departure_time.strftime('%Y-%m-%d')
            elif not extra_data.get('pax_names_display'):
                # 非机票类型：从项目成员表获取
                pax_names_ids = extra_data.get('pax_names', [])
                if pax_names_ids:
                    members = ProjectMember.query.filter(ProjectMember.id.in_(pax_names_ids)).all()
                    pax_names_list = [f"{m.title} {m.member_name}" if m.title else m.member_name for m in members]
                    extra_data['pax_names_display'] = ', '.join(pax_names_list)
                else:
                    extra_data['pax_names_display'] = extra_data.get('pax_name', '')

            # 统一各业务类型的日期键名，并补算酒店晚数，供发票/对账单模板使用
            enrich_ref_extra_data(extra_data)

            return extra_data

        for ref in refs:
            ref.extra_data = build_ref_extra_data(ref)

        # 获取项目leader
        leader_member = ProjectMember.query.filter_by(
            header_id=project_id, is_leader=True
        ).first()
        if not leader_member:
            leader_member = ProjectMember.query.filter_by(header_id=project_id).first()

        leader_name = ''
        if leader_member:
            leader_name = leader_member.member_name
            if leader_member.title:
                leader_name = f"{leader_member.title} {leader_member.member_name}"

        # 客户公司信息
        customer_company_display = None
        customer_company_address = None
        if header.company:
            company_name = header.company.company_name
            if header.company.is_individual:
                customer_company_display = header.contact if header.contact else leader_name
            else:
                customer_company_display = company_name
                customer_company_address = header.company.address

        # 计算总金额
        total_amount = sum(float(ref.selling_price or 0) for ref in refs)

        return render_template('business/projects/ref_statement_print.html',
                               header=header,
                               refs=refs,
                               all_refs=all_refs,
                               selected_ids=selected_ids,
                               leader_name=leader_name,
                               customer_company_display=customer_company_display,
                               customer_company_address=customer_company_address,
                               project_contact=header.contact,
                               total_amount=total_amount,
                               consultant=current_user.username if current_user.is_authenticated else '-',
                               print_date=datetime.now())

    except Exception as e:
        import traceback
        traceback.print_exc()
        flash(f'生成价格单失败：{str(e)}', 'error')
        return redirect(url_for('business_projects.detail.project_detail', project_id=project_id))


# ==================== 导出REF Excel ====================

@bp.route('/<int:project_id>/export-refs')
@login_required
@staff_only
def export_refs(project_id):
    """导出项目REF明细为Excel"""
    try:
        from App_new.business.projects.models.project import ProjectHeader
        from io import BytesIO
        from flask import send_file
        import openpyxl
        from openpyxl.styles import Font, Alignment, PatternFill, Border, Side

        header = ProjectHeader.query.get_or_404(project_id)

        # 权限检查
        if not can_access_project(header, current_user):
            flash('您没有权限导出此项目', 'error')
            return redirect(url_for('business_projects.list.list_projects'))

        # 加载REF数据
        refs = ProjectRef.query.filter_by(header_id=project_id).all()

        # 创建Excel工作簿
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "REF List"

        # 样式定义
        header_font = Font(bold=True, color="FFFFFF", size=11)
        header_fill = PatternFill(start_color="343A40", end_color="343A40", fill_type="solid")
        header_align = Alignment(horizontal="center", vertical="center", wrap_text=True)
        thin_border = Border(
            left=Side(style='thin'),
            right=Side(style='thin'),
            top=Side(style='thin'),
            bottom=Side(style='thin')
        )
        total_font = Font(bold=True, size=11)
        total_fill = PatternFill(start_color="E2E8F0", end_color="E2E8F0", fill_type="solid")

        # 项目信息行
        ws.merge_cells('A1:K1')
        title_cell = ws.cell(row=1, column=1, value=f"Project: {header.hid} - {header.desc or ''}")
        title_cell.font = Font(bold=True, size=14)
        title_cell.alignment = Alignment(vertical="center")
        ws.row_dimensions[1].height = 28

        ws.merge_cells('A2:K2')
        info_cell = ws.cell(row=2, column=1, value=f"Company: {header.company.company_name if header.company else '-'}    Currency: {header.currency or 'SGD'}    Contact: {header.contact or '-'}")
        info_cell.font = Font(size=10, color="666666")
        ws.row_dimensions[2].height = 20

        # 表头（第3行）
        headers_list = ['REF No', 'Type', 'Description', 'Invoice No', 'EO No',
                        'Selling Price', 'Cost Price', 'Profit', 'Unpaid Amount',
                        'Supplier', 'Currency']
        for col, h in enumerate(headers_list, 1):
            cell = ws.cell(row=3, column=col, value=h)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = header_align
            cell.border = thin_border

        # 数据行
        total_selling = 0
        total_cost = 0
        total_profit = 0
        total_unpaid = 0

        for row_idx, ref in enumerate(refs, 4):
            selling = float(ref.selling_price or 0)
            cost = float(ref.cost_price or 0)
            profit = float(ref.ref_profit) if hasattr(ref, 'ref_profit') else selling - cost
            unpaid = float(ref.unpaid_amount) if hasattr(ref, 'unpaid_amount') else selling

            total_selling += selling
            total_cost += cost
            total_profit += profit
            total_unpaid += unpaid

            # Invoice编号
            invoice_str = ''
            if hasattr(ref, 'get_invoices') and callable(ref.get_invoices):
                invoices = ref.get_invoices()
                if invoices:
                    invoice_str = ', '.join(inv.invoice_number for inv in invoices)

            # EO编号
            eo_str = ''
            if ref.eos and hasattr(ref.eos, 'eo_number') and ref.eos.status != 'void':
                eo_str = ref.eos.eo_number

            row_data = [
                ref.ref_number,
                ref.ref_type.name if ref.ref_type else '',
                ref.description or ref.detailed_description or '',
                invoice_str,
                eo_str,
                selling,
                cost,
                profit,
                unpaid,
                ref.supplier.company_name if ref.supplier else '',
                ref.currency or header.currency or 'SGD'
            ]

            for col, val in enumerate(row_data, 1):
                cell = ws.cell(row=row_idx, column=col, value=val)
                cell.border = thin_border
                # 数字列右对齐并格式化
                if col in (6, 7, 8, 9):
                    cell.alignment = Alignment(horizontal="right")
                    cell.number_format = '#,##0.00'

        # 总计行
        total_row = 4 + len(refs)
        ws.cell(row=total_row, column=5, value='TOTAL').font = total_font
        ws.cell(row=total_row, column=5).fill = total_fill
        ws.cell(row=total_row, column=5).alignment = Alignment(horizontal="center")
        ws.cell(row=total_row, column=5).border = thin_border

        for col, val in [(6, total_selling), (7, total_cost), (8, total_profit), (9, total_unpaid)]:
            cell = ws.cell(row=total_row, column=col, value=val)
            cell.font = total_font
            cell.fill = total_fill
            cell.alignment = Alignment(horizontal="right")
            cell.number_format = '#,##0.00'
            cell.border = thin_border

        # 空单元格也加样式
        for col in [1, 2, 3, 4, 10, 11]:
            cell = ws.cell(row=total_row, column=col)
            cell.fill = total_fill
            cell.border = thin_border

        # 调整列宽
        column_widths = [15, 10, 30, 15, 15, 14, 14, 14, 14, 25, 8]
        for col, width in enumerate(column_widths, 1):
            ws.column_dimensions[openpyxl.utils.get_column_letter(col)].width = width

        # 保存到内存
        output = BytesIO()
        wb.save(output)
        output.seek(0)

        hid = header.hid or f'P{project_id}'
        filename = f"{hid}_REF_List_{datetime.now().strftime('%Y%m%d')}.xlsx"

        return send_file(
            output,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name=filename
        )

    except Exception as e:
        import traceback
        traceback.print_exc()
        flash(f'导出失败：{str(e)}', 'error')
        return redirect(url_for('business_projects.detail.project_detail', project_id=project_id))


# ==================== 邮件功能 ====================

@bp.route('/<int:project_id>/email/templates')
@login_required
@staff_only
def get_email_templates(project_id):
    """获取可用的邮件模板列表"""
    try:
        from App_new.business.projects.models.project import EmailTemplate
        from App_new.utils.email_vars import template_to_dict
        templates = EmailTemplate.query.filter_by(is_active=True).order_by(EmailTemplate.category, EmailTemplate.name).all()
        return jsonify({
            'success': True,
            'templates': [template_to_dict(t) for t in templates]
        })
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


@bp.route('/<int:project_id>/email/contacts')
@login_required
@staff_only
def get_email_contacts(project_id):
    """获取项目关联公司的联系人列表"""
    try:
        from App_new.business.projects.models.project import ProjectHeader, CompanyContact
        
        header = ProjectHeader.query.get_or_404(project_id)
        contacts = []
        
        # 如果有关联公司，获取公司联系人
        if header.company_id:
            company_contacts = CompanyContact.query.filter_by(company_id=header.company_id).all()
            for c in company_contacts:
                if c.email:  # 只返回有邮箱的联系人
                    contacts.append({
                        'id': c.id,
                        'name': c.name,
                        'email': c.email,
                        'position': c.position,
                        'is_primary': c.is_primary
                    })
        
        # 添加项目头部的联系人信息（如果有邮箱且不重复）
        if header.contact:
            if header.company and header.company.contact_email:
                existing_emails = {c['email'].lower() for c in contacts}
                if header.company.contact_email.lower() not in existing_emails:
                    contacts.insert(0, {
                        'id': 0,
                        'name': header.contact,
                        'email': header.company.contact_email,
                        'position': '项目联系人',
                        'is_primary': True
                    })
        
        return jsonify({
            'success': True,
            'contacts': contacts,
            'company_name': header.company.company_name if header.company else None
        })
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


def _replace_email_vars(text, header, invoice=None):
    """邮件主题/正文变量兜底替换。

    前端已经替换过的不影响（替换后已不含占位符）。
    针对前端漏替换、用户手动改主题、或不同入口发邮件的场景做服务端兜底，
    保证最终发出的邮件不会出现 `{invoice_number}` 等字面量。
    """
    if not text:
        return text

    from App_new.business.projects.models.project_member import ProjectMember

    # 通用变量
    hid = header.hid if header else ''
    contact = (header.contact if header else '') or ''

    # 公司显示名
    company_display = ''
    leader_name = ''
    if header:
        leader = ProjectMember.query.filter_by(header_id=header.id, is_leader=True).first()
        if not leader:
            leader = ProjectMember.query.filter_by(header_id=header.id).first()
        if leader:
            leader_name = f"{leader.title} {leader.member_name}" if leader.title else leader.member_name

        if header.company:
            cname = header.company.company_name or ''
            if header.company.is_individual:
                company_display = contact or leader_name
            else:
                company_display = cname
        else:
            company_display = leader_name

    # REF 描述：有 invoice 时取本发票关联的 refs，否则取项目下所有 refs
    if invoice:
        ref_objs = invoice.related_refs
    else:
        ref_objs = list(header.refs) if header and header.refs else []
    ref_description = ", ".join(r.description for r in ref_objs if getattr(r, 'description', None))

    # 发票变量
    invoice_number = invoice.invoice_number if invoice else ''
    currency = (invoice.currency if invoice else '') or ''
    amount = f"{invoice.amount:.2f}" if invoice and invoice.amount is not None else ''
    invoice_amount = f"{currency} {amount}".strip() if (currency or amount) else ''

    replacements = {
        '{hid}': hid,
        '{contact}': contact,
        '{company}': company_display,
        '{leader_name}': leader_name,
        '{ref_description}': ref_description,
        '{invoice_number}': invoice_number,
        '{invoice_amount}': invoice_amount,
        '{currency}': currency,
        '{amount}': amount,
    }

    for k, v in replacements.items():
        text = text.replace(k, v or '')

    from App_new.utils.email_vars import replace_common_vars
    return replace_common_vars(text)


@bp.route('/<int:project_id>/email/send', methods=['POST'])
@login_required
@staff_only
def send_project_email(project_id):
    """发送项目邮件"""
    try:
        from flask import current_app
        from flask_mail import Message
        from App_new.business.projects.models.project import ProjectHeader, ProjectEmail, EmailTemplate
        from App_new.business.projects.models.invoice import ProjectInvoice
        from werkzeug.utils import secure_filename
        import json
        import os
        import tempfile

        header = ProjectHeader.query.get_or_404(project_id)

        # 处理FormData（支持文件上传）
        if request.content_type and 'multipart/form-data' in request.content_type:
            recipients = json.loads(request.form.get('recipients', '[]'))
            cc = json.loads(request.form.get('cc', '[]'))
            subject = request.form.get('subject', '')
            body = request.form.get('body', '')
            template_id = request.form.get('template_id')
            invoice_id = request.form.get('invoice_id')
            attachment_count = int(request.form.get('attachment_count', 0))
        else:
            # 兼容JSON格式
            data = request.get_json()
            recipients = data.get('recipients', [])
            cc = data.get('cc', [])
            subject = data.get('subject', '')
            body = data.get('body', '')
            template_id = data.get('template_id')
            invoice_id = data.get('invoice_id')
            attachment_count = 0

        # 验证必填字段
        if not recipients:
            return jsonify({'success': False, 'message': '请选择收件人'}), 400
        if not subject:
            return jsonify({'success': False, 'message': '请输入邮件主题'}), 400
        if not body:
            return jsonify({'success': False, 'message': '请输入邮件内容'}), 400

        # 服务端变量兜底替换（防止前端漏替换或用户手动改导致 {invoice_number} 等占位符泄漏到收件人）
        invoice = None
        if invoice_id:
            try:
                invoice = ProjectInvoice.query.get(int(invoice_id))
                # 安全检查：发票必须属于当前项目
                if invoice and invoice.header_id != project_id:
                    invoice = None
            except (ValueError, TypeError):
                invoice = None
        # 项目详情页发邮件没传 invoice_id，则取该项目最新一张非取消发票兜底
        if invoice is None:
            invoice = (ProjectInvoice.query
                       .filter_by(header_id=project_id)
                       .filter(ProjectInvoice.status != 'cancelled')
                       .order_by(ProjectInvoice.id.desc())
                       .first())
        subject = _replace_email_vars(subject, header, invoice)
        body = _replace_email_vars(body, header, invoice)
        
        # 处理附件
        attachments_info = []
        temp_files = []  # 保存临时文件路径，发送后删除
        
        if attachment_count > 0:
            upload_folder = os.path.join(current_app.config['PRIVATE_UPLOADS_PATH'], 'email_attachments')
            os.makedirs(upload_folder, exist_ok=True)
            
            for i in range(attachment_count):
                file_key = f'attachment_{i}'
                if file_key in request.files:
                    file = request.files[file_key]
                    if file and file.filename:
                        # 保存临时文件
                        filename = secure_filename(file.filename)
                        timestamp = datetime.utcnow().strftime('%Y%m%d_%H%M%S_')
                        unique_filename = timestamp + filename
                        file_path = os.path.join(upload_folder, unique_filename)
                        file.save(file_path)
                        temp_files.append(file_path)
                        
                        # 获取文件MIME类型
                        import mimetypes
                        mime_type, _ = mimetypes.guess_type(filename)
                        if not mime_type:
                            mime_type = 'application/octet-stream'
                        
                        attachments_info.append({
                            'name': filename,
                            'path': file_path,
                            'type': mime_type
                        })
        
        # 创建邮件记录（status=draft 表示已入队待发送，由后台线程发送完成后更新为 sent/failed）
        email_record = ProjectEmail(
            header_id=project_id,
            template_id=int(template_id) if template_id else None,
            subject=subject,
            body=body,
            recipients=json.dumps(recipients),
            cc=json.dumps(cc),
            attachments=json.dumps(attachments_info),
            status='draft',
            created_by=current_user.username if current_user.is_authenticated else 'system'
        )
        db.session.add(email_record)

        # 提前 commit 拿到 record id，让后台线程能凭 id 更新状态
        try:
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            import logging
            logging.getLogger(__name__).error(f"邮件记录入库失败: {e}", exc_info=True)
            return jsonify({'success': False, 'message': f'邮件记录入库失败: {e}'}), 500

        email_record_id = email_record.id

        # 同步检查邮件配置（让用户立刻看到配置错误，而不是发到一半才失败）
        import logging
        logger = logging.getLogger(__name__)
        mail_server = current_app.config.get('MAIL_SERVER')
        mail_username = current_app.config.get('MAIL_USERNAME')
        mail_password = current_app.config.get('MAIL_PASSWORD')
        sender_email = current_app.config.get('MAIL_DEFAULT_SENDER') or mail_username

        config_error = None
        if not mail_server:
            config_error = '邮件服务器(MAIL_SERVER)未配置'
        elif not mail_username:
            config_error = '邮件用户名(MAIL_USERNAME)未配置'
        elif not mail_password:
            config_error = '邮件密码(MAIL_PASSWORD)未配置'

        if config_error:
            email_record.status = 'failed'
            email_record.error_message = config_error
            db.session.commit()
            from App_new.utils.async_email import cleanup_temp_files
            cleanup_temp_files(temp_files)
            return jsonify({'success': False, 'message': f'邮件发送失败：{config_error}'}), 500

        # 处理邮件正文：纯文本转 HTML，已包含标签则补充换行
        has_html_tags = '<' in body and '>' in body and any(
            tag in body.lower() for tag in ['<br', '<p', '<div', '<span', '<h']
        )
        if not has_html_tags:
            import html
            escaped_body = html.escape(body)
            html_body = escaped_body.replace('\n', '<br>')
            html_body = f'<div style="font-family: Arial, sans-serif; line-height: 1.6; color: #333;">{html_body}</div>'
        else:
            html_body = body.replace('\n', '<br>')

        msg = Message(
            subject=subject,
            sender=sender_email,
            recipients=recipients,
            cc=cc if cc else None,
            html=html_body,
        )

        # 附件需要在主线程读出来塞进 msg，因为附件文件可能在异步任务跑之前被清理
        for att_info in attachments_info:
            with open(att_info['path'], 'rb') as f:
                msg.attach(att_info['name'], att_info['type'], f.read())

        # 异步发送：立刻返回，后台线程负责发送 + 状态更新 + 临时文件清理
        from App_new.utils.async_email import send_email_async, cleanup_temp_files

        app_obj = current_app._get_current_object()

        def _on_done(success, error):
            # 在 send_email_async 提供的 app_context 内执行
            from App_new.business.projects.models.project import ProjectEmail as _PE
            try:
                rec = _PE.query.get(email_record_id)
                if rec is not None:
                    if success:
                        rec.status = 'sent'
                        rec.sent_at = datetime.utcnow()
                    else:
                        rec.status = 'failed'
                        rec.error_message = (str(error) if error else 'unknown error')[:500]
                    db.session.commit()
            except Exception as cb_e:
                db.session.rollback()
                logger.error(f"更新邮件状态失败: {cb_e}", exc_info=True)
            finally:
                cleanup_temp_files(temp_files)

        logger.info(f"邮件已加入异步发送队列 - 主题: {subject}, 收件人: {recipients}, 抄送: {cc}")
        send_email_async(app_obj, msg, on_done=_on_done)

        return jsonify({
            'success': True,
            'message': (
                f'邮件已加入发送队列，将稍后发送至 {len(recipients)} 位收件人'
                + (f'，包含 {len(attachments_info)} 个附件' if attachments_info else '')
                + '。可在邮件历史中查看发送结果。'
            ),
            'email_id': email_record_id,
        })
        
    except Exception as e:
        db.session.rollback()
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500


@bp.route('/<int:project_id>/email/history')
@login_required
@staff_only
def get_email_history(project_id):
    """获取项目邮件发送历史"""
    try:
        from App_new.business.projects.models.project import ProjectEmail
        
        emails = ProjectEmail.query.filter_by(header_id=project_id).order_by(ProjectEmail.created_at.desc()).all()
        return jsonify({
            'success': True,
            'emails': [e.to_dict() for e in emails]
        })
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


# ==================== 邮件模板管理 ====================

@bp.route('/email/templates')
@login_required
@staff_only
def email_templates_list():
    """邮件模板列表页面"""
    from App_new.business.projects.models.project import EmailTemplate
    
    templates = EmailTemplate.query.order_by(EmailTemplate.category, EmailTemplate.name).all()
    categories = db.session.query(EmailTemplate.category).distinct().filter(EmailTemplate.category.isnot(None)).all()
    categories = [c[0] for c in categories]
    
    return render_template('business/projects/email_templates/list.html', 
                         templates=templates, 
                         categories=categories)


@bp.route('/email/templates/create', methods=['GET', 'POST'])
@login_required
@staff_only
def create_email_template():
    """创建邮件模板"""
    from App_new.business.projects.models.project import EmailTemplate
    
    if request.method == 'POST':
        try:
            template = EmailTemplate(
                name=request.form.get('name'),
                subject=request.form.get('subject'),
                body=request.form.get('body'),
                category=request.form.get('category'),
                is_active=request.form.get('is_active') == '1',
                created_by=current_user.username if current_user.is_authenticated else 'system'
            )
            db.session.add(template)
            db.session.commit()
            flash('模板创建成功！', 'success')
            return redirect(url_for('business_projects.detail.email_templates_list'))
        except Exception as e:
            db.session.rollback()
            flash(f'创建失败：{str(e)}', 'error')
    
    categories = ['flight', 'hotel', 'visa', 'invoice', 'prepayment', 'general']
    return render_template('business/projects/email_templates/form.html', 
                         template=None, 
                         categories=categories)


@bp.route('/email/templates/<int:template_id>/edit', methods=['GET', 'POST'])
@login_required
@staff_only
def edit_email_template(template_id):
    """编辑邮件模板"""
    from App_new.business.projects.models.project import EmailTemplate
    
    template = EmailTemplate.query.get_or_404(template_id)
    
    if request.method == 'POST':
        try:
            template.name = request.form.get('name')
            template.subject = request.form.get('subject')
            template.body = request.form.get('body')
            template.category = request.form.get('category')
            template.is_active = request.form.get('is_active') == '1'
            db.session.commit()
            pass
            return redirect(url_for('business_projects.detail.email_templates_list'))
        except Exception as e:
            db.session.rollback()
            flash(f'更新失败：{str(e)}', 'error')
    
    categories = ['flight', 'hotel', 'visa', 'invoice', 'prepayment', 'general']
    return render_template('business/projects/email_templates/form.html', 
                         template=template, 
                         categories=categories)


@bp.route('/email/templates/<int:template_id>/delete', methods=['POST'])
@login_required
@staff_only
def delete_email_template(template_id):
    """删除邮件模板"""
    from App_new.business.projects.models.project import EmailTemplate

    template = EmailTemplate.query.get_or_404(template_id)
    try:
        db.session.delete(template)
        db.session.commit()
        flash('模板删除成功！', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'删除失败：{str(e)}', 'error')

    return redirect(url_for('business_projects.detail.email_templates_list'))


@bp.route('/email/templates/<int:template_id>/copy', methods=['POST'])
@login_required
@staff_only
def copy_email_template(template_id):
    """复制邮件模板"""
    from App_new.business.projects.models.project import EmailTemplate

    template = EmailTemplate.query.get_or_404(template_id)
    try:
        new_template = EmailTemplate(
            name=template.name + ' (副本)',
            subject=template.subject,
            body=template.body,
            category=template.category,
            is_active=template.is_active,
            created_by=current_user.username if current_user.is_authenticated else 'system'
        )
        db.session.add(new_template)
        db.session.commit()
        pass
    except Exception as e:
        db.session.rollback()
        flash(f'复制失败：{str(e)}', 'error')

    return redirect(url_for('business_projects.detail.email_templates_list'))


# ==================== 复制项目功能 ====================

@bp.route('/<int:project_id>/copy', methods=['POST'])
@login_required
@staff_only
@csrf.exempt
def copy_project(project_id):
    """复制项目 - 复制项目主表、REF记录、人员信息、机票航段和乘客"""
    try:
        from App_new.business.projects.models.project import ProjectHeader
        from App_new.business.projects.models.project_member import ProjectMember
        from App_new.business.flight.models.flight import ProjectFlightSegment, ProjectFlightPassenger

        # 获取原项目
        original = ProjectHeader.query.get_or_404(project_id)

        # with_refs=false：只复制项目头 + 人员，不带模板 REF/航段/乘客。
        # 自动化下单用这个，省掉「先复制出模板REF、建完新单再回头删」的脏数据窗口。
        payload = request.get_json(silent=True) or {}
        with_refs = payload.get('with_refs', True)
        if isinstance(with_refs, str):
            with_refs = with_refs.strip().lower() not in ('false', '0', 'no', '')

        # 项目头覆盖：模板项目多半属于别的客户，复制后必须改成本单的客户。
        # 支持在复制时一次改掉，省去「复制完再调编辑接口改头」这一步。
        _OVERRIDABLE = ('company_id', 'contact', 'desc', 'currency', 'leader_name', 'dept')
        overrides = {k: payload[k] for k in _OVERRIDABLE if k in payload}

        # 换客户公司时先校验存在，避免建出挂着无效 company_id 的项目
        if 'company_id' in overrides and overrides['company_id']:
            from App_new.business.projects.models.project import CustomerCompany
            if not CustomerCompany.query.get(overrides['company_id']):
                return jsonify({
                    'success': False,
                    'message': f"company_id={overrides['company_id']} 不存在，"
                               f"请先用 /api/hermes/companies/search 查到正确的 id"
                }), 400

        # 生成新的HID
        new_hid = ProjectHeader.generate_hid()

        # 复制项目主表（日期使用当前时间）
        from datetime import datetime
        now = datetime.utcnow()  # 使用UTC时间，与模型默认值保持一致

        new_header = ProjectHeader(
            hid=new_hid,
            desc=original.desc,
            company_id=original.company_id,
            limit=original.limit,
            contact=original.contact,
            dept=original.dept,
            staff_id=original.staff_id,
            currency=original.currency,
            leader_name=original.leader_name,
            type=original.type,
            status='active',  # 新项目默认为进行中
            remarks=f'复制自 {original.hid}',
            # 利润分配相关
            order_type=original.order_type,
            operator_ids=original.operator_ids,
            operator_names=original.operator_names,
            salesperson_ids=original.salesperson_ids,
            salesperson_names=original.salesperson_names,
            # 显式设置日期为当前时间
            created_at=now,
            updated_at=now,
        )
        # 应用项目头覆盖（在 flush 前，直接落到新项目上）
        for field, value in overrides.items():
            setattr(new_header, field, value)

        db.session.add(new_header)
        db.session.flush()  # 获取新项目ID

        # 复制REF记录及关联的机票数据
        ref_count = 0
        segment_count = 0
        passenger_count = 0
        ref_id_map = []  # [{old_id, new_id}]，方便调用方清理复制来的旧REF

        for ref in (original.refs if with_refs else []):
            new_ref = ProjectRef(
                header_id=new_header.id,
                ref_number=ProjectRef.generate_ref_number(),
                description=ref.description,
                detailed_description=ref.detailed_description,
                ref_type_id=ref.ref_type_id,
                supplier_id=ref.supplier_id,
                selling_price=ref.selling_price,
                cost_price=ref.cost_price,
                currency=ref.currency,
                remarks=ref.remarks,
                extra_info=ref.extra_info,
                status='confirmed',
                payment_status='unpaid',
                # 显式设置日期为当前时间
                created_at=now,
                updated_at=now,
            )
            db.session.add(new_ref)
            db.session.flush()  # 获取新REF ID
            ref_count += 1
            ref_id_map.append({'old_id': ref.id, 'new_id': new_ref.id})

            # 复制机票航段
            segments = ProjectFlightSegment.query.filter_by(ref_id=ref.id).all()
            for seg in segments:
                new_segment = ProjectFlightSegment(
                    ref_id=new_ref.id,
                    flight_number=seg.flight_number,
                    departure_airport=seg.departure_airport,
                    arrival_airport=seg.arrival_airport,
                    departure_time=seg.departure_time,
                    arrival_time=seg.arrival_time,
                    cabin_class=seg.cabin_class,
                    cabin_code=seg.cabin_code,
                    status=seg.status,
                    # 显式设置日期为当前时间
                    created_at=now,
                    updated_at=now,
                )
                db.session.add(new_segment)
                segment_count += 1

            # 复制机票乘客
            passengers = ProjectFlightPassenger.query.filter_by(ref_id=ref.id).all()
            for pax in passengers:
                new_passenger = ProjectFlightPassenger(
                    ref_id=new_ref.id,
                    name=pax.name,
                    passenger_type=pax.passenger_type,
                    selling_price=pax.selling_price,
                    cost_price=pax.cost_price,
                    ticket_number=None,  # 不复制票号
                    pnr=None,  # 不复制PNR
                    # 显式设置日期为当前时间
                    created_at=now,
                    updated_at=now,
                )
                db.session.add(new_passenger)
                passenger_count += 1

        # 复制项目人员
        member_count = 0
        for member in original.members:
            new_member = ProjectMember(
                header_id=new_header.id,
                title=member.title,
                member_name=member.member_name,
                member_name_en=member.member_name_en,
                member_role=member.member_role,
                member_phone=member.member_phone,
                member_email=member.member_email,
                id_type=member.id_type,
                id_number=member.id_number,
                is_leader=member.is_leader,
                remarks=member.remarks,
                # 显式设置日期为当前时间
                created_at=now,
                updated_at=now,
            )
            db.session.add(new_member)
            member_count += 1

        db.session.commit()

        msg = f'项目复制成功！新项目编号: {new_hid}，包含 {ref_count} 个REF，{member_count} 个人员'
        if segment_count > 0:
            msg += f'，{segment_count} 个航段，{passenger_count} 个乘客'
        if not with_refs:
            msg += '（with_refs=false，未复制REF）'
        if overrides:
            msg += f"（已覆盖项目头: {', '.join(overrides.keys())}）"

        return jsonify({
            'success': True,
            'message': msg,
            'new_project_id': new_header.id,
            'new_hid': new_hid,
            'with_refs': bool(with_refs),
            # 回显最终的项目头归属，供调用方直接断言，不必再 GET 一次
            'company_id': new_header.company_id,
            'company_name': new_header.company.company_name if new_header.company else None,
            'contact': new_header.contact,
            'applied_overrides': list(overrides.keys()),
            'ref_id_map': ref_id_map,                        # [{old_id, new_id}]
            'new_ref_ids': [m['new_id'] for m in ref_id_map]  # 复制来的新REF ID（可按需删除）
        })

    except Exception as e:
        db.session.rollback()
        import traceback
        traceback.print_exc()
        return jsonify({
            'success': False,
            'message': f'复制失败：{str(e)}'
        }), 500