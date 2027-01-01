# -*- coding: utf-8 -*-
"""
项目管理Invoice路由模块
包含发票/账单的创建、编辑、查看、删除等功能
"""

from flask import Blueprint, render_template, request, redirect, url_for, jsonify, flash
from flask_login import login_required, current_user
from App_new.business.projects.models.project import ProjectHeader
from App_new.business.projects.models.ref import ProjectRef
from App_new.business.projects.models.invoice import ProjectInvoice, InvoiceItem
from App_new.business.projects.services.ref_extra_info import enrich_ref_extra_data
from App_new.exts import csrf, db
from App_new.business.projects.forms.invoice_forms import ProjectInvoiceForm, InvoicePaymentForm
from App_new.utils.decorators import staff_only, admin_only
from App_new.finance.models.journal_entry import JournalEntry
from datetime import datetime
import json
import traceback
import logging

logger = logging.getLogger(__name__)

project_invoice = Blueprint('project_invoice', __name__)


@project_invoice.route('/header/<int:header_id>/create', methods=['GET', 'POST'])
@login_required
@staff_only
def create_invoice(header_id):
    """创建发票"""
    header = ProjectHeader.query.get_or_404(header_id)
    form = ProjectInvoiceForm()
    
    # 动态生成REF选择选项
    ref_choices = []
    for ref in header.refs:
        if ref.selling_price and float(ref.selling_price) > 0:
            ref_choices.append((ref.id, f"{ref.ref_number} - {ref.description or ref.detailed_description or '服务'} ({ref.currency or 'SGD'} {float(ref.selling_price):.2f})"))
    
    form.selected_refs.choices = ref_choices if ref_choices else [(0, "暂无可选REF")]
    
    # 预填充发票编号
    invoice_number = ProjectInvoice.generate_invoice_number()
    
    # 预填充客户信息（从项目header获取）
    if request.method == 'GET':
        # 优先使用项目成员中的 leader 名称
        customer_name = header.leader_member_name
        # 如果没有成员 leader，检查 leader_name 是否为真实客户名（非员工名）
        if not customer_name and header.leader_name and header.leader_name != header.staff_name:
            customer_name = header.leader_name
        form.customer_name.data = customer_name
        if header.company:
            form.customer_company.data = header.company.company_name
    
    if form.validate_on_submit():
        try:
            # 获取选中的REF
            selected_ref_ids = form.selected_refs.data
            if selected_ref_ids and (len(selected_ref_ids) == 1 and selected_ref_ids[0] == 0):
                selected_ref_ids = []

            # 如果没有选择REF，默认关联项目所有REF
            if not selected_ref_ids:
                selected_ref_ids = [ref.id for ref in header.refs if ref.selling_price]

            # 如果是手动选择REF，计算总金额
            if selected_ref_ids:
                total_amount = 0
                for ref_id in selected_ref_ids:
                    ref = ProjectRef.query.get(ref_id)
                    if ref and ref.selling_price:
                        total_amount += float(ref.selling_price)
                # 如果表单没有填写金额，使用计算的总金额
                if not form.amount.data:
                    form.amount.data = total_amount
            
            # 创建发票（直接为 confirmed 状态）
            invoice = ProjectInvoice(
                invoice_number=invoice_number,
                header_id=header.id,
                invoice_date=form.invoice_date.data,
                due_date=form.due_date.data,
                amount=form.amount.data,
                currency=form.currency.data,
                invoice_type=form.invoice_type.data,
                customer_name=form.customer_name.data,
                customer_company=form.customer_company.data,
                customer_email=form.customer_email.data,
                customer_phone=form.customer_phone.data,
                customer_address=form.customer_address.data,
                ref_ids=json.dumps(selected_ref_ids) if selected_ref_ids else None,
                remarks=form.remarks.data,
                terms=form.terms.data,
                status='confirmed',
                payment_status='unpaid',
                created_by=current_user.username if current_user else None
            )

            db.session.add(invoice)
            db.session.flush()

            # 金额为0的发票自动标记为已付款
            invoice.update_payment_status()

            # 如果选择了REF，创建发票明细项
            if selected_ref_ids:
                for ref_id in selected_ref_ids:
                    ref = ProjectRef.query.get(ref_id)
                    if ref:
                        item = InvoiceItem(
                            invoice_id=invoice.id,
                            ref_id=ref.id,
                            description=ref.description or ref.detailed_description or '服务',
                            quantity=1,
                            unit_price=ref.selling_price or 0,
                            total_price=ref.selling_price or 0
                        )
                        db.session.add(item)

            # 自动生成日记账分录
            try:
                journal_entry = JournalEntry.create_from_invoice(invoice, user=current_user.username)
                if journal_entry and journal_entry.lines:
                    db.session.add(journal_entry)
                    db.session.flush()
                    journal_entry.post(user=current_user.username)
            except Exception as je:
                logger.warning(f"发票 {invoice.invoice_number} 生成日记账失败: {str(je)}")

            # 该项目若有客户预收款，自动抵扣本张发票（借预收账款/贷应收账款）
            # 用 SAVEPOINT 隔离：抵扣出问题只回滚这一段，不连累已经建好的发票
            offset_amount = 0
            try:
                from App_new.business.projects.services.advance_offset import offset_invoice
                with db.session.begin_nested():
                    offset_amount, _ = offset_invoice(invoice, user=current_user.username)
            except Exception as ao_err:
                offset_amount = 0
                logger.warning(f"发票 {invoice.invoice_number} 预收抵扣失败: {str(ao_err)}")

            db.session.commit()
            if offset_amount:
                flash(f'发票创建成功，已从预收款抵扣 {offset_amount:,.2f}', 'success')
            else:
                flash('发票创建成功', 'success')
            return redirect(url_for('business_projects.project_invoice.header_invoices', header_id=header.id))
            
        except Exception as e:
            db.session.rollback()
            flash(f'创建失败：{str(e)}', 'error')
    
    # 计算项目总金额（用于参考）
    total_selling = sum(float(ref.selling_price or 0) for ref in header.refs)
    
    return render_template('business/projects/project_invoice/create_invoice.html',
                          form=form,
                          header=header,
                          invoice_number=invoice_number,
                          total_selling=total_selling)


@project_invoice.route('/header/<int:header_id>/invoices')
@login_required
@staff_only
def header_invoices(header_id):
    """查看项目的发票列表"""
    header = ProjectHeader.query.get_or_404(header_id)
    
    # 获取所有发票
    invoices = ProjectInvoice.query.filter_by(header_id=header_id).order_by(ProjectInvoice.created_at.desc()).all()
    
    # 计算统计数据
    total_invoiced = ProjectInvoice.get_header_total_invoiced(header_id)
    total_paid = ProjectInvoice.get_header_total_paid(header_id)
    total_unpaid = total_invoiced - total_paid
    
    # 计算项目总售价（从REF）
    total_selling = sum(float(ref.selling_price or 0) for ref in header.refs)
    
    return render_template('business/projects/project_invoice/header_invoices.html',
                         header=header,
                         invoices=invoices,
                         total_invoiced=total_invoiced,
                         total_paid=total_paid,
                         total_unpaid=total_unpaid,
                         total_selling=total_selling)


@project_invoice.route('/goto')
@login_required
@staff_only
def goto_invoice():
    """按发票编号跳转到发票详情（详情页的"输入发票号"切换框用）"""
    invoice_number = (request.args.get('no') or '').strip()
    if invoice_number:
        invoice = ProjectInvoice.query.filter_by(invoice_number=invoice_number).first()
        if invoice:
            return redirect(url_for('business_projects.project_invoice.invoice_detail', invoice_id=invoice.id))
        flash(f'未找到发票 {invoice_number}', 'warning')
    return redirect(request.referrer or url_for('business_projects.project_invoice.invoice_list'))


@project_invoice.route('/<int:invoice_id>')
@login_required
@staff_only
def invoice_detail(invoice_id):
    """发票详情"""
    import json
    from App_new.business.projects.models.project_member import ProjectMember
    
    invoice = ProjectInvoice.query.get_or_404(invoice_id)
    
    # 获取关联的REF信息
    related_refs = invoice.related_refs
    
    def build_ref_extra_data(ref):
        """为REF构建extra_data，机票类型始终从源表获取乘客信息"""
        extra_data = {}
        if ref.extra_info:
            try:
                extra_data = json.loads(ref.extra_info)
            except (json.JSONDecodeError, TypeError):
                extra_data = {}

        # 机票类型：始终从flight_passengers表获取最新乘客信息
        if hasattr(ref, 'flight_passengers') and ref.flight_passengers:
            pax_names = [p.name for p in ref.flight_passengers if p.name]
            extra_data['pax_names_display'] = ', '.join(pax_names)
            if hasattr(ref, 'flight_segments') and ref.flight_segments:
                seg = ref.flight_segments[0]
                if seg.departure_time:
                    extra_data['departure_date'] = seg.departure_time.strftime('%Y-%m-%d')
        elif not extra_data.get('pax_names_display'):
            # 非机票类型：从项目成员表获取乘客信息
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

    # 为每个REF构建extra_data
    for ref in related_refs:
        ref.extra_data = build_ref_extra_data(ref)

    # 获取发票明细
    items = InvoiceItem.query.filter_by(invoice_id=invoice_id).all()

    # 为每个item的ref也构建extra_data
    for item in items:
        if item.ref:
            item.ref.extra_data = build_ref_extra_data(item.ref)
        else:
            item.ref_extra_data = {}
    
    # 获取项目header的最新公司信息
    header = invoice.header
    customer_company_display = None
    customer_company_address = None
    customer_company_phone = None
    project_leader_name = None  # 项目的 leader/主要客户名称

    # 先获取项目的 leader 成员
    if header:
        leader_member = ProjectMember.query.filter_by(
            header_id=header.id,
            is_leader=True
        ).first()
        if not leader_member:
            leader_member = ProjectMember.query.filter_by(header_id=header.id).first()

        if leader_member:
            project_leader_name = leader_member.member_name
            if leader_member.title:
                project_leader_name = f"{leader_member.title} {leader_member.member_name}"

    if header and header.company:
        company_name = header.company.company_name
        # 检查是否是个人客户（公司名为"个人"、"CASH"、"CASH SALES" 等占位名）
        if header.company.is_individual:
            # 个人客户：公司显示为项目联系人（付款人），客户名称显示为 leader（实际客户）
            # 公司字段显示联系人（通常是付款/联系人）
            customer_company_display = header.contact if header.contact else project_leader_name
        else:
            customer_company_display = company_name
            # 地址和电话只对真正的公司显示，个人客户不印
            customer_company_address = header.company.address
            customer_company_phone = header.company.contact_phone
    elif header:
        # 没有公司，使用 leader 姓名作为公司显示
        customer_company_display = project_leader_name

    # 付款方式英文映射（发票面向客户，使用英文）
    payment_method_en = {
        'cash': 'Cash', 'bank_transfer': 'Bank Transfer',
        'credit_card': 'Credit Card', 'cheque': 'Cheque',
        'wechat': 'WeChat', 'other': 'Other'
    }

    # 解析付款记录 - 从多个来源获取
    payments = []
    
    # 来源1: invoice.extra_info['payments']（通过发票付款功能记录的）
    if invoice.extra_info:
        try:
            extra_info = json.loads(invoice.extra_info)
            payments = extra_info.get('payments', [])
        except (json.JSONDecodeError, TypeError):
            pass
    
    # 来源2: ReceiptInvoiceAllocation表中直接分配给此发票的收款记录
    from App_new.business.projects.models.receipt import ProjectReceipt, ReceiptInvoiceAllocation

    allocations = ReceiptInvoiceAllocation.query.filter_by(invoice_id=invoice_id).all()
    for alloc in allocations:
        receipt = ProjectReceipt.query.get(alloc.receipt_id)
        if receipt and receipt.status == 'confirmed':
            # 检查是否已经在payments中（避免重复）
            receipt_exists = any(
                p.get('receipt_id') == receipt.id for p in payments
            )
            if not receipt_exists:
                payments.append({
                    'receipt_id': receipt.id,
                    'date': receipt.payment_date.strftime('%d/%m/%Y') if receipt.payment_date else '',
                    'ref_number': receipt.receipt_number,
                    'method': payment_method_en.get(receipt.payment_method, receipt.payment_method),
                    'amount': float(alloc.allocated_amount),
                    'remarks': receipt.remarks
                })

    # 来源3: ProjectReceipt表中关联到发票对应ref的收款记录
    
    # 获取发票关联的ref IDs
    invoice_ref_ids = []
    if invoice.ref_ids:
        try:
            invoice_ref_ids = json.loads(invoice.ref_ids)
            # 确保是整数列表
            invoice_ref_ids = [int(rid) for rid in invoice_ref_ids if rid]
        except (json.JSONDecodeError, TypeError, ValueError):
            pass
    
    # 如果发票没有关联ref，则使用整个header的receipt（向后兼容）
    if invoice_ref_ids:
        # 只获取与发票关联的ref的receipt
        # 1. 直接关联到这些ref的receipt（REF级别收款）
        ref_receipts = ProjectReceipt.query.filter(
            ProjectReceipt.ref_id.in_(invoice_ref_ids),
            ProjectReceipt.status == 'confirmed'
        ).order_by(ProjectReceipt.payment_date).all()
        
        for receipt in ref_receipts:
            # 检查是否已经在payments中（避免重复）
            receipt_exists = any(
                p.get('receipt_id') == receipt.id or 
                (p.get('date') == receipt.payment_date.strftime('%Y-%m-%d') and 
                 abs(float(p.get('amount', 0)) - float(receipt.amount)) < 0.01)
                for p in payments
            )
            if not receipt_exists:
                payments.append({
                    'receipt_id': receipt.id,
                    'date': receipt.payment_date.strftime('%d/%m/%Y') if receipt.payment_date else '',
                    'ref_number': receipt.receipt_number,
                    'method': payment_method_en.get(receipt.payment_method, receipt.payment_method),
                    'amount': float(receipt.amount),
                    'remarks': receipt.remarks
                })
        
        # 2. 项目级别收款记录中分配给这些ref的金额
        project_receipts = ProjectReceipt.query.filter(
            ProjectReceipt.header_id == invoice.header_id,
            ProjectReceipt.ref_id.is_(None),  # 项目级别收款
            ProjectReceipt.status == 'confirmed'
        ).order_by(ProjectReceipt.payment_date).all()
        
        for project_receipt in project_receipts:
            if project_receipt.extra_info:
                try:
                    distribution_info = json.loads(project_receipt.extra_info)
                    if 'distribution' in distribution_info:
                        # 计算分配给发票关联ref的金额总和
                        allocated_amount = 0
                        for dist in distribution_info['distribution']:
                            if dist.get('ref_id') in invoice_ref_ids:
                                allocated_amount += float(dist.get('amount', 0))
                        
                        if allocated_amount > 0:
                            # 检查是否已经在payments中（避免重复）
                            receipt_exists = any(
                                p.get('receipt_id') == project_receipt.id
                                for p in payments
                            )
                            if not receipt_exists:
                                payments.append({
                                    'receipt_id': project_receipt.id,
                                    'date': project_receipt.payment_date.strftime('%d/%m/%Y') if project_receipt.payment_date else '',
                                    'ref_number': project_receipt.receipt_number,
                                    'method': payment_method_en.get(project_receipt.payment_method, project_receipt.payment_method),
                                    'amount': allocated_amount,  # 只计算分配给这些ref的金额
                                    'remarks': project_receipt.remarks
                                })
                except (json.JSONDecodeError, KeyError, TypeError):
                    pass
    else:
        # 如果没有关联ref，使用整个header的receipt（向后兼容）
        project_receipts = ProjectReceipt.query.filter_by(
            header_id=invoice.header_id, 
            status='confirmed'
        ).order_by(ProjectReceipt.payment_date).all()
        
        for receipt in project_receipts:
            # 检查是否已经在payments中（避免重复）
            receipt_exists = any(
                p.get('receipt_id') == receipt.id or 
                (p.get('date') == receipt.payment_date.strftime('%Y-%m-%d') and 
                 abs(float(p.get('amount', 0)) - float(receipt.amount)) < 0.01)
                for p in payments
            )
            if not receipt_exists:
                payments.append({
                    'receipt_id': receipt.id,
                    'date': receipt.payment_date.strftime('%d/%m/%Y') if receipt.payment_date else '',
                    'ref_number': receipt.receipt_number,
                    'method': payment_method_en.get(receipt.payment_method, receipt.payment_method),
                    'amount': float(receipt.amount),
                    'remarks': receipt.remarks
                })
    
    # 计算实际已付总额和余额
    # Receipt总额 = 关联ref的receipt总和
    total_paid = sum(float(p.get('amount', 0)) for p in payments)
    
    # Balance = 发票金额 - Receipt总额
    # 发票金额是实际开票金额，receipt是实际收款
    balance = float(invoice.amount or 0) - total_paid
    
    # 获取项目联系人/客户名称
    # 优先显示项目联系人，其次是 leader
    project_contact = (header.contact if header else None) or project_leader_name

    # 上一个 / 下一个发票导航
    # 与发票列表默认排序保持一致：invoice_date desc, id desc（仅 confirmed）
    # "上一个" = 列表中位于当前条目上方（更新的那条），"下一个" = 更老的那条
    from sqlalchemy import or_, and_
    prev_invoice = None
    next_invoice = None
    if invoice.invoice_date is not None:
        prev_invoice = ProjectInvoice.query.filter(
            ProjectInvoice.status == 'confirmed',
            or_(
                ProjectInvoice.invoice_date > invoice.invoice_date,
                and_(ProjectInvoice.invoice_date == invoice.invoice_date,
                     ProjectInvoice.id > invoice.id)
            )
        ).order_by(ProjectInvoice.invoice_date.asc(), ProjectInvoice.id.asc()).first()

        next_invoice = ProjectInvoice.query.filter(
            ProjectInvoice.status == 'confirmed',
            or_(
                ProjectInvoice.invoice_date < invoice.invoice_date,
                and_(ProjectInvoice.invoice_date == invoice.invoice_date,
                     ProjectInvoice.id < invoice.id)
            )
        ).order_by(ProjectInvoice.invoice_date.desc(), ProjectInvoice.id.desc()).first()

    return render_template('business/projects/project_invoice/invoice_detail.html',
                         invoice=invoice,
                         related_refs=related_refs,
                         items=items,
                         customer_company_display=customer_company_display,
                         customer_company_address=customer_company_address,
                         customer_company_phone=customer_company_phone,
                         project_contact=project_contact,
                         project_leader_name=project_leader_name,
                         payments=payments,
                         balance=balance,
                         prev_invoice=prev_invoice,
                         next_invoice=next_invoice)


@project_invoice.route('/<int:invoice_id>/edit', methods=['GET', 'POST'])
@login_required
@staff_only
@csrf.exempt
def edit_invoice(invoice_id):
    """编辑发票"""
    invoice = ProjectInvoice.query.get_or_404(invoice_id)
    header = ProjectHeader.query.get_or_404(invoice.header_id)
    form = ProjectInvoiceForm(obj=invoice)
    
    # 动态生成REF选择选项
    ref_choices = []
    for ref in header.refs:
        if ref.selling_price and float(ref.selling_price) > 0:
            ref_choices.append((ref.id, f"{ref.ref_number} - {ref.description or ref.detailed_description or '服务'} ({ref.currency or 'SGD'} {float(ref.selling_price):.2f})"))
    
    form.selected_refs.choices = ref_choices if ref_choices else [(0, "暂无可选REF")]
    
    # 预填充选中的REF
    if request.method == 'GET' and invoice.ref_ids:
        try:
            form.selected_refs.data = json.loads(invoice.ref_ids)
        except (json.JSONDecodeError, TypeError):
            pass
    
    if form.validate_on_submit():
        try:
            # 先记下旧金额和旧日期，用于判断要不要重做分录
            old_invoice_amount = float(invoice.amount or 0)
            old_invoice_date = invoice.invoice_date

            # 更新发票信息
            invoice.invoice_date = form.invoice_date.data
            invoice.due_date = form.due_date.data
            invoice.amount = form.amount.data
            invoice.currency = form.currency.data
            invoice.invoice_type = form.invoice_type.data
            invoice.customer_name = form.customer_name.data
            invoice.customer_company = form.customer_company.data
            invoice.customer_email = form.customer_email.data
            invoice.customer_phone = form.customer_phone.data
            invoice.customer_address = form.customer_address.data
            invoice.remarks = form.remarks.data
            invoice.terms = form.terms.data

            # 金额或日期变了就重做分录（冲销旧的 + 按新数字建新的）。
            # 不同步的话账上还是老金额——线上因此有 4,744.41 的差额。
            if (float(form.amount.data or 0) != old_invoice_amount
                    or form.invoice_date.data != old_invoice_date):
                from App_new.finance.services.journal_sync import resync_invoice_entry
                resync_invoice_entry(
                    invoice,
                    user=current_user.username if current_user else None,
                    reason=f'发票 {invoice.invoice_number} 金额/日期修改，重做分录')

            # 更新关联REF
            selected_ref_ids = form.selected_refs.data
            if selected_ref_ids and (len(selected_ref_ids) == 1 and selected_ref_ids[0] == 0):
                selected_ref_ids = []
            # 如果没有选择REF，默认关联项目所有REF
            if not selected_ref_ids:
                selected_ref_ids = [ref.id for ref in header.refs if ref.selling_price]
            invoice.ref_ids = json.dumps(selected_ref_ids) if selected_ref_ids else None
            
            # 删除旧的发票明细，重新创建
            InvoiceItem.query.filter_by(invoice_id=invoice.id).delete()
            
            if selected_ref_ids:
                for ref_id in selected_ref_ids:
                    ref = ProjectRef.query.get(ref_id)
                    if ref:
                        item = InvoiceItem(
                            invoice_id=invoice.id,
                            ref_id=ref.id,
                            description=ref.description or ref.detailed_description or '服务',
                            quantity=1,
                            unit_price=ref.selling_price or 0,
                            total_price=ref.selling_price or 0
                        )
                        db.session.add(item)
            
            db.session.commit()
            flash('发票更新成功', 'success')
            return redirect(url_for('business_projects.project_invoice.invoice_detail', invoice_id=invoice.id))
            
        except Exception as e:
            db.session.rollback()
            flash(f'更新失败：{str(e)}', 'error')
    
    return render_template('business/projects/project_invoice/edit_invoice.html',
                         form=form,
                         invoice=invoice,
                         header=header)


@project_invoice.route('/<int:invoice_id>/delete', methods=['POST'])
@login_required
@staff_only
@csrf.exempt
def delete_invoice(invoice_id):
    """删除发票"""
    invoice = ProjectInvoice.query.get_or_404(invoice_id)
    header_id = invoice.header_id
    
    try:
        # 删除前必须先冲销分录，否则分录会变成找不到来源单据的孤儿——
        # 线上有 78 条这样的孤儿分录，连追溯都做不到。
        from App_new.finance.services.journal_sync import reverse_entries_for
        reversed_count, _ = reverse_entries_for(
            'invoice', invoice.id,
            user=current_user.username if current_user else None,
            reason=f'发票 {invoice.invoice_number} 删除')

        # 删除发票明细
        InvoiceItem.query.filter_by(invoice_id=invoice_id).delete()

        # 删除发票
        db.session.delete(invoice)
        db.session.commit()
        flash('发票删除成功' + (f'，已冲销 {reversed_count} 条日记账分录' if reversed_count else ''), 'success')
        
    except Exception as e:
        db.session.rollback()
        flash(f'删除失败：{str(e)}', 'error')
    
    return redirect(url_for('business_projects.project_invoice.header_invoices', header_id=header_id))


@project_invoice.route('/<int:invoice_id>/sync-ref-prices', methods=['POST'])
@login_required
@staff_only
@csrf.exempt
def sync_ref_prices(invoice_id):
    """同步REF价格和描述到发票"""
    try:
        invoice = ProjectInvoice.query.get_or_404(invoice_id)

        # 获取关联的REF
        ref_ids = []
        if invoice.ref_ids:
            try:
                ref_ids = json.loads(invoice.ref_ids)
            except (json.JSONDecodeError, TypeError):
                pass

        if not ref_ids:
            return jsonify({'success': False, 'message': '发票没有关联的REF'})

        # 计算新的总金额
        new_total = 0
        updated_items = []

        for ref_id in ref_ids:
            ref = ProjectRef.query.get(ref_id)
            if ref and ref.selling_price:
                new_total += float(ref.selling_price)
                updated_items.append({
                    'ref_number': ref.ref_number,
                    'old_price': 0,  # 将在下面更新
                    'new_price': float(ref.selling_price)
                })

        old_amount = float(invoice.amount or 0)

        # 更新发票金额
        invoice.amount = new_total

        # 金额变了同步重做分录，否则账上还是旧金额
        if float(new_total or 0) != old_amount:
            from App_new.finance.services.journal_sync import resync_invoice_entry
            resync_invoice_entry(
                invoice,
                user=current_user.username if current_user else None,
                reason=f'发票 {invoice.invoice_number} 同步REF价格，金额 {old_amount:.2f} -> {float(new_total or 0):.2f}')

        # 更新发票明细项（价格和描述）
        items = InvoiceItem.query.filter_by(invoice_id=invoice_id).all()
        for item in items:
            if item.ref_id:
                ref = ProjectRef.query.get(item.ref_id)
                if ref:
                    # 记录旧价格
                    for ui in updated_items:
                        if ui['ref_number'] == ref.ref_number:
                            ui['old_price'] = float(item.total_price or 0)
                    # 更新价格
                    item.unit_price = ref.selling_price or 0
                    item.total_price = ref.selling_price or 0
                    # 同步描述信息
                    item.description = ref.description or ref.detailed_description or '服务'

        db.session.commit()

        return jsonify({
            'success': True,
            'message': f'同步成功！金额从 {old_amount:.2f} 更新为 {new_total:.2f}，描述信息已更新',
            'old_amount': old_amount,
            'new_amount': new_total,
            'updated_items': updated_items
        })

    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'同步失败：{str(e)}'})


def _build_invoice_for_refs(header, refs_data, meta=None):
    """创建发票 + 明细 + 日记账（仅 flush，不 commit，由调用方提交）。返回 invoice。

    refs_data: [{ref_id, total, gross, discount, tax, show_on_invoice}]
    meta: {invoice_date('YYYY-MM-DD' 字符串), order_no, tr_no, purpose}
    发票生成逻辑单一来源，供以下三处复用：
    - quick_create_invoice（模态框，显式传金额）
    - quick_create_project_invoice（按 selling_price 自动生成，纯API）
    - quick_create_flight_ref 的 auto_invoice
    """
    from decimal import Decimal, InvalidOperation

    def _to_dec(v):
        """统一转 Decimal，避免 float 与 Decimal 混算导致日记账过账报错。"""
        try:
            return Decimal(str(v if v not in (None, '') else 0))
        except (InvalidOperation, ValueError, TypeError):
            return Decimal('0')

    meta = meta or {}
    user = current_user.username if current_user else None

    # 计算总金额（Decimal，保证与日记账借贷方同类型）
    total_amount = sum((_to_dec(ref.get('total', 0)) for ref in refs_data), Decimal('0'))

    # 生成发票编号
    invoice_number = ProjectInvoice.generate_invoice_number()

    # 解析发票日期
    invoice_date_str = meta.get('invoice_date')
    if invoice_date_str:
        invoice_date = datetime.strptime(invoice_date_str, '%Y-%m-%d').date()
    else:
        from datetime import date
        invoice_date = date.today()

    # 获取客户名称：优先项目成员 leader，其次真实客户名（非员工名），最后联系人
    customer_name = header.leader_member_name
    if not customer_name and header.leader_name and header.leader_name != header.staff_name:
        customer_name = header.leader_name
    if not customer_name:
        customer_name = header.contact

    # 创建发票（直接为 confirmed 状态）
    invoice = ProjectInvoice(
        invoice_number=invoice_number,
        header_id=header.id,
        invoice_date=invoice_date,
        amount=total_amount,
        currency=header.currency or 'SGD',
        invoice_type='full',
        customer_name=customer_name,
        customer_company=header.company.company_name if header.company else None,
        ref_ids=json.dumps([ref.get('ref_id') for ref in refs_data]),
        remarks=', '.join(filter(None, [
            f"Order: {meta.get('order_no')}" if meta.get('order_no') else None,
            f"TR: {meta.get('tr_no')}" if meta.get('tr_no') else None,
            f"Purpose: {meta.get('purpose')}" if meta.get('purpose') else None
        ])),
        status='confirmed',
        payment_status='unpaid',
        created_by=user
    )
    db.session.add(invoice)
    db.session.flush()

    # 金额为0的发票自动标记为已付款
    invoice.update_payment_status()

    # 创建发票明细
    for ref_data in refs_data:
        ref_id = ref_data.get('ref_id')
        if ref_id:
            ref = ProjectRef.query.get(ref_id)
            if ref and ref_data.get('show_on_invoice', True):
                item = InvoiceItem(
                    invoice_id=invoice.id,
                    ref_id=ref.id,
                    description=ref.description or ref.detailed_description or '服务',
                    quantity=1,
                    unit_price=_to_dec(ref_data.get('total', 0)),
                    total_price=_to_dec(ref_data.get('total', 0)),
                    remarks=f"Gross: {ref_data.get('gross', 0)}, Disc: {ref_data.get('discount', 0)}, Tax: {ref_data.get('tax', 0)}"
                )
                db.session.add(item)

    # 自动生成日记账分录
    try:
        journal_entry = JournalEntry.create_from_invoice(invoice, user=user)
        if journal_entry and journal_entry.lines:
            db.session.add(journal_entry)
            db.session.flush()
            # create_from_invoice 已置为 posted，仅当仍是草稿才过账（避免重复过账报错）
            if journal_entry.status == 'draft':
                journal_entry.post(user=user)
    except Exception as je:
        logger.warning(f"发票 {invoice.invoice_number} 生成日记账失败: {str(je)}")

    return invoice


def _refs_without_invoice(header):
    """返回该项目下尚未生成（非cancelled）发票的 REF 列表。"""
    invoiced_ref_ids = set()
    existing = ProjectInvoice.query.filter(
        ProjectInvoice.header_id == header.id,
        ProjectInvoice.status != 'cancelled'
    ).all()
    for inv in existing:
        try:
            invoiced_ref_ids.update(json.loads(inv.ref_ids or '[]'))
        except (json.JSONDecodeError, TypeError):
            pass
    return [ref for ref in header.refs if ref.id not in invoiced_ref_ids]


@project_invoice.route('/header/<int:header_id>/quick-create', methods=['POST'])
@login_required
@staff_only
@csrf.exempt
def quick_create_invoice(header_id):
    """快速生成发票 - 从模态框提交（显式传每个REF金额）"""
    try:
        data = request.get_json()
        header = ProjectHeader.query.get_or_404(header_id)

        # 获取选中的REF
        refs_data = data.get('refs', [])
        if not refs_data:
            return jsonify({'success': False, 'message': '请至少选择一个REF'})

        # 防重复提交：检查10秒内是否已经为相同REF创建了发票
        from datetime import timedelta
        ref_ids_to_check = sorted([ref.get('ref_id') for ref in refs_data])

        recent_invoice = ProjectInvoice.query.filter(
            ProjectInvoice.header_id == header_id,
            ProjectInvoice.status != 'cancelled',
            ProjectInvoice.created_at >= datetime.utcnow() - timedelta(seconds=10)
        ).first()

        if recent_invoice:
            # 检查REF是否相同
            try:
                existing_ref_ids = sorted(json.loads(recent_invoice.ref_ids or '[]'))
                if existing_ref_ids == ref_ids_to_check:
                    return jsonify({
                        'success': False,
                        'message': f'发票 {recent_invoice.invoice_number} 刚刚已创建，请勿重复提交'
                    })
            except (json.JSONDecodeError, TypeError):
                pass

        invoice = _build_invoice_for_refs(header, refs_data, {
            'invoice_date': data.get('invoice_date'),
            'order_no': data.get('order_no'),
            'tr_no': data.get('tr_no'),
            'purpose': data.get('purpose'),
        })
        db.session.commit()

        return jsonify({
            'success': True,
            'message': '发票生成成功',
            'invoice_id': invoice.id,
            'invoice_number': invoice.invoice_number
        })

    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@project_invoice.route('/quick_create/<int:project_id>', methods=['POST'])
@login_required
@staff_only
@csrf.exempt
def quick_create_project_invoice(project_id):
    """一键生成发票 - 纯JSON API（金额自动取 REF.selling_price）

    请求体（JSON，均可选）：
    {
      "ref_id": 4311,          // 只给某个REF生成；不传则给所有"尚未生成发票"的REF一次性生成
      "invoice_date": "2026-07-03",
      "order_no": "...", "tr_no": "...", "purpose": "..."
    }
    返回：{"success": true, "invoice_id": 12221, "invoice_number": "INV..."}
    """
    try:
        header = ProjectHeader.query.get_or_404(project_id)

        # 员工等级权限检查
        from App_new.utils.permissions import can_access_project
        if not can_access_project(header, current_user):
            return jsonify({'success': False, 'message': '您没有权限访问此项目'}), 403

        data = request.get_json(silent=True) or {}
        ref_id = data.get('ref_id')

        # 确定要开票的 REF：指定 ref_id 用它，否则取所有尚未开票的 REF
        if ref_id:
            ref = ProjectRef.query.filter_by(id=ref_id, header_id=header.id).first()
            if not ref:
                return jsonify({'success': False, 'message': f'REF {ref_id} 不存在或不属于此项目'}), 404
            # 已开过票则拒绝，避免重复
            if ref not in _refs_without_invoice(header):
                return jsonify({'success': False, 'message': f'REF {ref.ref_number} 已生成过发票'}), 400
            target_refs = [ref]
        else:
            target_refs = _refs_without_invoice(header)

        if not target_refs:
            return jsonify({'success': False, 'message': '没有需要生成发票的REF'}), 400

        # 金额自动取 selling_price（total=gross=selling_price，无折扣/税）
        refs_data = [{
            'ref_id': r.id,
            'total': float(r.selling_price) if r.selling_price else 0,
            'gross': float(r.selling_price) if r.selling_price else 0,
            'discount': 0,
            'tax': 0,
            'show_on_invoice': True,
        } for r in target_refs]

        invoice = _build_invoice_for_refs(header, refs_data, {
            'invoice_date': data.get('invoice_date'),
            'order_no': data.get('order_no'),
            'tr_no': data.get('tr_no'),
            'purpose': data.get('purpose'),
        })
        db.session.commit()

        return jsonify({
            'success': True,
            'message': f'发票 {invoice.invoice_number} 生成成功（{len(target_refs)} 个REF）',
            'invoice_id': invoice.id,
            'invoice_number': invoice.invoice_number,
            'ref_ids': [r.id for r in target_refs]
        })

    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({'success': False, 'message': f'生成失败：{str(e)}'}), 500


@project_invoice.route('/void', methods=['POST'])
@login_required
@staff_only
@csrf.exempt
def void_invoice():
    """取消/作废发票"""
    try:
        data = request.get_json()
        header_id = data.get('header_id')
        invoice_number = data.get('invoice_number')
        
        if not invoice_number:
            return jsonify({'success': False, 'message': '请输入发票号'})
        
        # 查找发票
        invoice = ProjectInvoice.query.filter_by(
            invoice_number=invoice_number.strip()
        ).first()
        
        if not invoice:
            return jsonify({'success': False, 'message': f'未找到发票号 {invoice_number}'})
        
        # 检查发票是否属于当前项目（如果指定了header_id）
        if header_id and invoice.header_id != int(header_id):
            return jsonify({'success': False, 'message': '该发票不属于当前项目'})
        
        # 检查发票状态
        if invoice.status == 'cancelled':
            return jsonify({'success': False, 'message': '该发票已经被取消'})

        if invoice.status == 'paid':
            return jsonify({'success': False, 'message': '已付款的发票不能取消，请先处理退款'})

        # 检查是否有收款分配
        if invoice.receipt_allocations and len(invoice.receipt_allocations) > 0:
            return jsonify({'success': False, 'message': '该发票已分配收款，请先取消收款分配后再作废'})

        # 冲销对应的日记账分录
        journal_reversed = False
        from App_new.finance.models.journal_entry import JournalEntry
        journal_entry = JournalEntry.query.filter(
            JournalEntry.source_type == 'invoice',
            JournalEntry.source_id == invoice.id,
            JournalEntry.status == 'posted'
        ).first()

        if journal_entry:
            try:
                from flask_login import current_user
                reversal = journal_entry.reverse(user=current_user.username if current_user else None)
                if reversal:
                    db.session.add(reversal)
                    journal_reversed = True
            except Exception as je_err:
                import logging
                logging.getLogger(__name__).warning(f"冲销发票日记账失败: {str(je_err)}")

        # 更新状态为已取消
        invoice.status = 'cancelled'
        db.session.commit()

        message = f'发票 {invoice_number} 已取消'
        if journal_reversed:
            message += '，日记账已冲销'

        return jsonify({
            'success': True,
            'message': message
        })
        
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@project_invoice.route('/find_by_number', methods=['POST'])
@login_required
@staff_only
@csrf.exempt
def find_invoice_by_number():
    """通过发票号查找发票"""
    try:
        data = request.get_json()
        invoice_number = data.get('invoice_number')
        
        if not invoice_number:
            return jsonify({'success': False, 'message': '请输入发票号'})
        
        # 查找发票
        invoice = ProjectInvoice.query.filter_by(
            invoice_number=invoice_number.strip()
        ).first()
        
        if not invoice:
            return jsonify({'success': False, 'message': f'未找到发票号 {invoice_number}'})
        
        return jsonify({
            'success': True,
            'invoice_id': invoice.id,
            'invoice_number': invoice.invoice_number
        })
        
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})


@project_invoice.route('/<int:invoice_id>/send', methods=['POST'])
@login_required
@staff_only
@csrf.exempt
def send_invoice(invoice_id):
    """确认发票并自动生成日记账"""
    invoice = ProjectInvoice.query.get_or_404(invoice_id)

    try:
        # 发票已默认为 confirmed 状态，此处确保状态正确
        invoice.status = 'confirmed'

        # 自动创建日记账分录（借：应收账款，贷：销售收入）
        journal_entry = None
        try:
            from App_new.finance.models.journal_entry import JournalEntry
            journal_entry = JournalEntry.create_from_invoice(
                invoice,
                user=current_user.username if current_user else None
            )
            if journal_entry and journal_entry.lines:
                db.session.add(journal_entry)
                # 自动过账
                journal_entry.post(user=current_user.username if current_user else None)
        except Exception as je_error:
            # 日记账创建失败不影响发票发送
            import logging
            logging.getLogger(__name__).warning(f"创建发票日记账失败: {str(je_error)}")

        db.session.commit()

        message = '发票已标记为已发送'
        if journal_entry:
            message += f'，已生成日记账 {journal_entry.entry_number}'

        return jsonify({
            'success': True,
            'message': message
        })

    except Exception as e:
        db.session.rollback()
        return jsonify({
            'success': False,
            'message': f'操作失败：{str(e)}'
        }), 500


@project_invoice.route('/<int:invoice_id>/record_payment', methods=['GET', 'POST'])
@login_required
@staff_only
@csrf.exempt
def record_payment(invoice_id):
    """记录发票付款"""
    invoice = ProjectInvoice.query.get_or_404(invoice_id)
    form = InvoicePaymentForm()
    
    if form.validate_on_submit():
        try:
            from App_new.business.projects.models.receipt import (
                ProjectReceipt, ReceiptInvoiceAllocation
            )

            payment_amount = float(form.payment_amount.data)

            # 验证付款金额不能超过未付金额
            if payment_amount > invoice.unpaid_amount:
                flash(f'付款金额不能超过未付金额：{invoice.currency} {invoice.unpaid_amount:.2f}', 'error')
                return render_template('business/projects/project_invoice/record_payment.html',
                                     form=form,
                                     invoice=invoice)

            # 走正规收款单路径：建 ProjectReceipt + 分配行，paid_amount 由分配表回写。
            #
            # 原来这里是 `invoice.paid_amount += payment_amount` 再把明细塞进
            # extra_info['payments']，既不建收款单也不建分配行，两个后果：
            #   1. 总账里没有对应分录 —— 这笔钱在财务上不存在
            #   2. paid_amount 的权威来源是分配表（update_invoice_paid_amount 用
            #      SUM(分配) 直接覆盖它），下次任何操作触发重算，这笔付款静默蒸发
            # 线上已因此污染 4 张发票（10184/10185 缓存被累成票面 2 倍，
            # 10290/10671 分配表为 0 但 paid_amount 有值）。
            receipt_number = ProjectReceipt.generate_receipt_number()
            receipt = ProjectReceipt(
                receipt_number=receipt_number,
                header_id=invoice.header_id,
                ref_id=None,
                invoice_id=None,  # 废弃字段，发票关联一律走分配表
                amount=payment_amount,
                currency=invoice.currency or 'SGD',
                receipt_type='payment',  # 先开票后收钱，贷应收账款
                payment_method=form.payment_method.data,
                payment_date=form.payment_date.data,
                payer_name=invoice.customer_name,
                payer_company=invoice.customer_company,
                transaction_id=form.transaction_id.data,
                remarks=form.remarks.data or f'发票 {invoice.invoice_number} 收款',
                status='confirmed',
                created_by=current_user.username if current_user else None
            )
            db.session.add(receipt)
            db.session.flush()

            db.session.add(ReceiptInvoiceAllocation(
                receipt_id=receipt.id,
                invoice_id=invoice.id,
                allocated_amount=payment_amount
            ))
            db.session.flush()

            # 日记账（借：银行存款 / 贷：应收账款）。用 SAVEPOINT 隔离，
            # 分录失败只回滚这一小段，不会让整笔收款在最后 commit 时炸掉。
            try:
                with db.session.begin_nested():
                    journal_entry = JournalEntry.create_from_receipt(
                        receipt,
                        user=current_user.username if current_user else None
                    )
                    if journal_entry and journal_entry.lines:
                        db.session.add(journal_entry)
                        # create_from_receipt 已置为 posted，只有还是草稿时才需过账
                        if journal_entry.status == 'draft':
                            journal_entry.post(
                                user=current_user.username if current_user else None
                            )
            except Exception as je_error:
                logger.exception(
                    '创建发票收款日记账失败 %s 发票 %s: %s',
                    receipt_number, invoice.invoice_number, je_error
                )

            # paid_amount / payment_status 一律由分配表回写，不再手动累加
            ProjectReceipt.update_invoice_paid_amount(invoice.id)

            # 同步各 REF 的付款状态，与收款单入口保持同一套逻辑；
            # 不做的话这条路径建的收款不会反映到 REF 上
            header = invoice.header
            if header:
                for ref in header.refs:
                    if ref.selling_price:
                        total_received = ProjectReceipt.get_ref_total_received(ref.id, header.id)
                        if total_received >= float(ref.selling_price):
                            ref.payment_status = 'paid'
                        elif total_received > 0:
                            ref.payment_status = 'partial'
                        else:
                            ref.payment_status = 'unpaid'

            db.session.commit()
            flash(f'付款记录成功，已生成收款单 {receipt_number}', 'success')
            return redirect(url_for('business_projects.project_invoice.invoice_detail', invoice_id=invoice.id))

        except Exception as e:
            db.session.rollback()
            logger.exception('记录发票付款失败 invoice_id=%s: %s', invoice_id, e)
            flash(f'记录失败：{str(e)}', 'error')
    
    return render_template('business/projects/project_invoice/record_payment.html',
                         form=form,
                         invoice=invoice)


@project_invoice.route('/<int:invoice_id>/cancel', methods=['POST'])
@login_required
@staff_only
@csrf.exempt
def cancel_invoice(invoice_id):
    """取消发票"""
    invoice = ProjectInvoice.query.get_or_404(invoice_id)

    try:
        # 作废必须同时冲销分录。这条路径原来没做，线上因此积累了 188 张
        # 已作废发票的分录还挂在账上，虚增收入 3.2 万。
        from App_new.finance.services.journal_sync import reverse_entries_for
        reversed_count, _ = reverse_entries_for(
            'invoice', invoice.id,
            user=current_user.username if current_user else None,
            reason=f'发票 {invoice.invoice_number} 作废')

        invoice.status = 'cancelled'
        db.session.commit()

        message = '发票已取消'
        if reversed_count:
            message += f'，已冲销 {reversed_count} 条日记账分录'
        return jsonify({
            'success': True,
            'message': message
        })
        
    except Exception as e:
        db.session.rollback()
        return jsonify({
            'success': False,
            'message': f'操作失败：{str(e)}'
        }), 500


def _build_invoice_list_query():
    """按请求参数构建发票列表查询（已筛选、已排序、未分页），列表页与导出共用

    返回 (query, current_filters)
    """
    from sqlalchemy import and_, or_, desc, asc
    from datetime import timedelta, date
    from App_new.business.projects.models.project import CustomerCompany

    status = request.args.get('status', 'confirmed').strip()
    payment_status = request.args.get('payment_status', '').strip()
    invoice_type = request.args.get('invoice_type', '').strip()
    currency = request.args.get('currency', '').strip()
    company_id = request.args.get('company_id', None, type=int)
    group = request.args.get('group', '').strip()  # 集团/关联标签
    contact = request.args.get('contact', '').strip()  # 项目联系人
    date_range = request.args.get('date_range', '').strip()
    start_date = request.args.get('start_date', '').strip()
    end_date = request.args.get('end_date', '').strip()
    month = request.args.get('month', '').strip()  # YYYY-MM，起止日期都为空时生效
    min_amount = request.args.get('min_amount', None, type=float)
    max_amount = request.args.get('max_amount', None, type=float)
    keyword = request.args.get('keyword', '').strip()
    tag = request.args.get('tag', '').strip()
    sort_by = request.args.get('sort_by', 'invoice_date').strip()
    sort_order = request.args.get('sort_order', 'desc').strip()

    # 构建查询
    query = db.session.query(
        ProjectInvoice,
        ProjectHeader.hid.label('project_hid'),
        ProjectHeader.desc.label('project_name'),
        CustomerCompany.company_name.label('company_name')
    ).join(
        ProjectHeader, ProjectInvoice.header_id == ProjectHeader.id, isouter=True
    ).join(
        CustomerCompany, ProjectHeader.company_id == CustomerCompany.id, isouter=True
    )

    filters = []

    if status:
        filters.append(ProjectInvoice.status == status)

    # 公司筛选
    if company_id:
        filters.append(ProjectHeader.company_id == company_id)
    # 集团筛选（按项目所属公司的集团标签）
    if group:
        filters.append(CustomerCompany.group_name == group)
    # 联系人筛选：用模糊匹配，和项目列表保持一致
    # （contact 是自由文本，同一个人常有大小写/空格/后缀差异，精确匹配会漏单）
    if contact:
        filters.append(ProjectHeader.contact.ilike(f'%{contact}%'))
    if payment_status:
        if payment_status == 'outstanding':
            # 未结清 = 未付款 + 部分付款，一次筛出所有还欠钱的发票
            filters.append(ProjectInvoice.payment_status.in_(['unpaid', 'partial_paid']))
            filters.append(ProjectInvoice.amount > 0)
        else:
            filters.append(ProjectInvoice.payment_status == payment_status)
            # 兜底：unpaid 时排除零额壳子发票（amount=0 不应该出现在"待收款"清单里，
            # 即便历史 payment_status 没被同步到 paid，列表也保持干净）
            if payment_status == 'unpaid':
                filters.append(ProjectInvoice.amount > 0)
    if invoice_type:
        filters.append(ProjectInvoice.invoice_type == invoice_type)
    if currency:
        filters.append(ProjectInvoice.currency == currency)

    # 日期筛选（优先级：start_date/end_date > month > date_range）
    if start_date:
        try:
            sd = datetime.strptime(start_date, '%Y-%m-%d').date()
            filters.append(ProjectInvoice.invoice_date >= sd)
        except ValueError:
            pass
    if end_date:
        try:
            ed = datetime.strptime(end_date, '%Y-%m-%d').date()
            filters.append(ProjectInvoice.invoice_date <= ed)
        except ValueError:
            pass

    # 月份筛选：仅当起止日期都未填时生效
    if (not start_date and not end_date) and month:
        try:
            year_str, month_str = month.split('-')
            yr, mo = int(year_str), int(month_str)
            m_start = date(yr, mo, 1)
            m_end = date(yr + 1, 1, 1) - timedelta(days=1) if mo == 12 \
                    else date(yr, mo + 1, 1) - timedelta(days=1)
            filters.append(and_(ProjectInvoice.invoice_date >= m_start,
                                ProjectInvoice.invoice_date <= m_end))
        except (ValueError, TypeError):
            pass

    if (not start_date and not end_date and not month) and date_range:
        today = date.today()
        if date_range == 'today':
            filters.append(ProjectInvoice.invoice_date == today)
        elif date_range == 'week':
            start = today - timedelta(days=today.weekday())
            end = start + timedelta(days=6)
            filters.append(and_(ProjectInvoice.invoice_date >= start, ProjectInvoice.invoice_date <= end))
        elif date_range == 'month':
            start = today.replace(day=1)
            if today.month == 12:
                end = today.replace(year=today.year + 1, month=1, day=1) - timedelta(days=1)
            else:
                end = today.replace(month=today.month + 1, day=1) - timedelta(days=1)
            filters.append(and_(ProjectInvoice.invoice_date >= start, ProjectInvoice.invoice_date <= end))
        elif date_range == 'year':
            start = today.replace(month=1, day=1)
            end = today.replace(month=12, day=31)
            filters.append(and_(ProjectInvoice.invoice_date >= start, ProjectInvoice.invoice_date <= end))

    if min_amount is not None and min_amount > 0:
        filters.append(ProjectInvoice.amount >= float(min_amount))
    if max_amount is not None and max_amount > 0:
        filters.append(ProjectInvoice.amount <= float(max_amount))

    if keyword:
        kw = f"%{keyword}%"
        # 同时匹配项目当前归属公司名，避免发票快照 customer_company 过期导致漏搜
        filters.append(or_(
            ProjectInvoice.invoice_number.ilike(kw),
            ProjectInvoice.customer_name.ilike(kw),
            ProjectInvoice.customer_company.ilike(kw),
            ProjectInvoice.remarks.ilike(kw),
            ProjectHeader.hid.ilike(kw),
            ProjectHeader.desc.ilike(kw),
            CustomerCompany.company_name.ilike(kw)
        ))

    # 标签筛选
    if tag:
        filters.append(ProjectInvoice.tags.like(f'%"{tag}"%'))

    if filters:
        query = query.filter(and_(*filters))

    # 排序
    if sort_by == 'invoice_date':
        order_col = ProjectInvoice.invoice_date
    elif sort_by == 'amount':
        order_col = ProjectInvoice.amount
    elif sort_by == 'due_date':
        order_col = ProjectInvoice.due_date
    elif sort_by == 'created_at':
        order_col = ProjectInvoice.created_at
    else:
        order_col = ProjectInvoice.invoice_date

    query = query.order_by(asc(order_col) if sort_order == 'asc' else desc(order_col))

    current_filters = {
        'status': status,
        'payment_status': payment_status,
        'invoice_type': invoice_type,
        'currency': currency,
        'company_id': company_id,
        'group': group,
        'contact': contact,
        'date_range': date_range,
        'start_date': start_date,
        'end_date': end_date,
        'month': month,
        'min_amount': min_amount,
        'max_amount': max_amount,
        'keyword': keyword,
        'tag': tag,
        'sort_by': sort_by,
        'sort_order': sort_order,
    }
    return query, current_filters


@project_invoice.route('/export', methods=['GET'])
@login_required
@staff_only
def export_invoices():
    """导出发票列表 Excel - 与列表页筛选、排序一致，包含所有页"""
    from App_new.utils.excel_export import send_table_as_excel

    try:
        query, _ = _build_invoice_list_query()

        rows = []
        totals = {}  # 币种 -> [金额, 已付, 余额]
        for inv, project_hid, project_name, company_name in query.all():
            amount = float(inv.amount or 0)
            paid = float(inv.paid_amount or 0)
            balance = round(amount - paid, 2)
            rows.append([
                inv.invoice_number,
                project_hid or '',
                project_name or '',
                company_name or inv.customer_company or '',
                inv.customer_name or '',
                inv.invoice_date,
                inv.due_date,
                inv.currency,
                amount,
                paid,
                balance,
                inv.payment_status_display,
                inv.status_display,
                ', '.join(str(t) for t in inv.tags_list),
                inv.remarks or '',
            ])
            total = totals.setdefault(inv.currency, [0, 0, 0])
            for idx, value in enumerate((amount, paid, balance)):
                total[idx] += value

        # 不同币种不能相加，按币种各出一行合计
        total_rows = [
            ['Total 合计', '', '', '', '', None, None, cur, *(round(v, 2) for v in total), '', '', '', '']
            for cur, total in sorted(totals.items())
        ]
        money = '#,##0.00'
        columns = [
            ('发票号 Invoice No', 18, None),
            ('项目 Project', 16, None),
            ('项目名称 Project Name', 32, None),
            ('客户公司 Company', 32, None),
            ('乘客 Customer', 26, None),
            ('日期 Date', 13, 'yyyy-mm-dd'),
            ('到期日 Due Date', 16, 'yyyy-mm-dd'),
            ('币种 Currency', 14, None),
            ('金额 Amount', 15, money),
            ('已付 Paid', 15, money),
            ('余额 Balance', 15, money),
            ('付款状态 Payment', 18, None),
            ('发票状态 Status', 16, None),
            ('标签 Tags', 20, None),
            ('备注 Remarks', 40, None),
        ]
        return send_table_as_excel(
            f'Invoices_{datetime.now():%Y%m%d_%H%M%S}.xlsx', 'Invoices', columns, rows, total_rows)
    except Exception as e:
        db.session.rollback()
        logger.exception('发票列表导出失败')
        flash(f'发票导出失败：{str(e)}', 'error')
        return redirect(url_for('business_projects.project_invoice.invoice_list'))


@project_invoice.route('/list', methods=['GET'])
@login_required
@staff_only
def invoice_list():
    """发票列表 - 支持筛选、搜索和分页"""
    try:
        from sqlalchemy import func
        from App_new.business.projects.models.project import CustomerCompany

        page = request.args.get('page', 1, type=int)
        per_page = request.args.get('per_page', 25, type=int)
        query, current_filters = _build_invoice_list_query()
        group = current_filters['group']
        
        # 分页
        pagination = query.paginate(page=page, per_page=per_page, error_out=False)
        
        # 组织数据
        items = []
        for inv, project_hid, project_name, comp_name in pagination.items:
            items.append({
                'id': inv.id,
                'invoice_number': inv.invoice_number,
                'project_hid': project_hid,
                'project_name': project_name,
                'company_name': comp_name,
                'header_id': inv.header_id,
                'invoice_date': inv.invoice_date,
                'due_date': inv.due_date,
                'amount': float(inv.amount) if inv.amount else 0,
                'paid_amount': float(inv.paid_amount) if inv.paid_amount else 0,
                'unpaid_amount': inv.unpaid_amount,
                'currency': inv.currency,
                'invoice_type': inv.invoice_type,
                'invoice_type_display': inv.invoice_type_display,
                'customer_name': inv.customer_name,
                'customer_company': inv.customer_company,
                'status': inv.status,
                'status_display': inv.status_display,
                'payment_status': inv.payment_status,
                'payment_status_display': inv.payment_status_display,
                'tags': inv.tags_list,
                'is_overdue': inv.is_overdue,
                'created_at': inv.created_at
            })
        
        # 状态选项（发票状态）
        statuses = [
            ('', 'All'),
            ('confirmed', 'Confirmed'),
            ('cancelled', 'Cancelled')
        ]

        # 付款状态选项
        payment_statuses = [
            ('', 'All'),
            ('outstanding', 'Unpaid + Partial'),
            ('unpaid', 'Unpaid'),
            ('partial_paid', 'Partial Paid'),
            ('paid', 'Paid')
        ]
        
        # 发票类型选项
        invoice_types = [
            ('', '全部'),
            ('full', '全额发票'),
            ('partial', '分期发票'),
            ('deposit', '定金发票'),
            ('final', '尾款发票')
        ]

        # 计算汇总数据：基于整个筛选集（所有页），不仅当前页
        # 按币种分组，供表格底部合计行使用（不同币种不能相加）
        currency_totals = [{
            'currency': row.currency,
            'count': row.invoice_count,
            'amount': float(row.total_gross or 0),
            'paid': float(row.total_paid or 0),
            'balance': float((row.total_gross or 0) - (row.total_paid or 0)),
        } for row in query.with_entities(
            ProjectInvoice.currency.label('currency'),
            func.count(ProjectInvoice.id).label('invoice_count'),
            func.sum(ProjectInvoice.amount).label('total_gross'),
            func.sum(ProjectInvoice.paid_amount).label('total_paid')
        ).order_by(None).group_by(ProjectInvoice.currency).order_by(ProjectInvoice.currency).all()]
        total_gross_all = sum(t['amount'] for t in currency_totals)
        total_paid_all = sum(t['paid'] for t in currency_totals)
        summary = {
            'total_gross': total_gross_all,
            'total_tax': 0,
            'total_discount': 0,
            'grand_total': total_gross_all,
            'total_cost': 0,
            'total_cost_tax': 0,
            'grand_total_cost': 0,
            'total_profit': 0,
            'avg_margin': 0,
            'total_paid': total_paid_all,
            'total_balance': total_gross_all - total_paid_all
        }

        # 客户下拉：只列真开过发票的项目所属公司。
        # 发票只对客户开，供应商不该出现在这里；再按「有发票」过滤，
        # 选任何一项都不会筛出空结果，也自然排除了从没业务往来的无效公司。
        invoiced_company_ids = [r[0] for r in db.session.query(ProjectHeader.company_id).join(
            ProjectInvoice, ProjectInvoice.header_id == ProjectHeader.id
        ).filter(ProjectHeader.company_id.isnot(None)).distinct().all()]

        if invoiced_company_ids:
            company_q = CustomerCompany.query.filter(CustomerCompany.id.in_(invoiced_company_ids))
            # 集团下拉：同样只取有发票的客户的集团标签
            groups = [r[0] for r in db.session.query(CustomerCompany.group_name).filter(
                CustomerCompany.id.in_(invoiced_company_ids),
                CustomerCompany.group_name.isnot(None),
                CustomerCompany.group_name != ''
            ).distinct().order_by(CustomerCompany.group_name).all()]
        else:
            company_q = CustomerCompany.query.filter(db.false())
            groups = []

        # 选了集团时，公司下拉收窄到该集团，方便二级筛选
        if group:
            company_q = company_q.filter(CustomerCompany.group_name == group)
        companies = company_q.order_by(func.lower(CustomerCompany.company_name)).all()

        # 获取联系人列表：contact 是手工录入，去掉首尾空格后按不区分大小写去重，
        # 排序时忽略开头的符号和多余空格（筛选是模糊匹配，去空格不影响结果）
        contact_rows = db.session.query(ProjectHeader.contact).filter(
            ProjectHeader.contact.isnot(None),
            ProjectHeader.contact != ''
        ).distinct().all()
        contact_map = {}
        for (name,) in contact_rows:
            name = name.strip()
            if name:
                contact_map.setdefault(name.casefold(), name)
        contacts = sorted(contact_map.values(),
                          key=lambda n: ' '.join(n.casefold().split()).lstrip('@-_. '))

        # 获取所有已使用的标签
        all_tags_rows = db.session.query(ProjectInvoice.tags).filter(
            ProjectInvoice.tags.isnot(None),
            ProjectInvoice.tags != '',
            ProjectInvoice.tags != '[]'
        ).all()
        tag_set = set()
        for row in all_tags_rows:
            try:
                tag_list = json.loads(row[0])
                if isinstance(tag_list, list):
                    tag_set.update(tag_list)
            except (json.JSONDecodeError, TypeError):
                pass
        all_tags = sorted(tag_set)

        from App_new.finance.routes.ledger_routes import period_presets_context
        return render_template('business/projects/project_invoice/invoice_list.html',
                             **period_presets_context(),
                             invoices=items,
                             pagination=pagination,
                             statuses=statuses,
                             payment_statuses=payment_statuses,
                             invoice_types=invoice_types,
                             companies=companies,
                             groups=groups,
                             contacts=contacts,
                             all_tags=all_tags,
                             summary=summary,
                             currency_totals=currency_totals,
                             current_filters={**current_filters, 'per_page': per_page})
                             
    except Exception as e:
        db.session.rollback()
        flash(f'发票列表加载失败：{str(e)}', 'error')
        return redirect(url_for('business_projects.list.list_projects'))


@project_invoice.route('/list/all_ids', methods=['GET'])
@login_required
@staff_only
def invoice_list_all_ids():
    """返回当前筛选条件下所有未付款发票的ID（跨页全选使用）

    复用 invoice_list 的筛选参数，但不分页，强制排除已付款发票。
    返回精简字段：id、amount、unpaid、currency，供前端同步 sessionStorage。
    """
    try:
        from sqlalchemy import and_, or_
        from datetime import timedelta, date
        from App_new.business.projects.models.project import CustomerCompany

        # 获取筛选参数（与 invoice_list 保持一致）
        status = request.args.get('status', 'confirmed').strip()
        payment_status = request.args.get('payment_status', '').strip()
        invoice_type = request.args.get('invoice_type', '').strip()
        currency = request.args.get('currency', '').strip()
        company_id = request.args.get('company_id', None, type=int)
        group = request.args.get('group', '').strip()
        contact = request.args.get('contact', '').strip()
        date_range = request.args.get('date_range', '').strip()
        start_date = request.args.get('start_date', '').strip()
        end_date = request.args.get('end_date', '').strip()
        month = request.args.get('month', '').strip()
        min_amount = request.args.get('min_amount', None, type=float)
        max_amount = request.args.get('max_amount', None, type=float)
        keyword = request.args.get('keyword', '').strip()
        tag = request.args.get('tag', '').strip()

        query = db.session.query(ProjectInvoice).join(
            ProjectHeader, ProjectInvoice.header_id == ProjectHeader.id, isouter=True
        ).join(
            CustomerCompany, ProjectHeader.company_id == CustomerCompany.id, isouter=True
        )

        filters = []
        # 跨页全选仅选可收款的发票（未付或部分付款）
        filters.append(ProjectInvoice.payment_status != 'paid')

        if status:
            filters.append(ProjectInvoice.status == status)
        if company_id:
            filters.append(ProjectHeader.company_id == company_id)
        if group:
            filters.append(CustomerCompany.group_name == group)
        if contact:
            filters.append(ProjectHeader.contact.ilike(f'%{contact}%'))
        if payment_status:
            # outstanding 是组合值（未付 + 部分付），跨页全选要跟列表口径一致
            if payment_status == 'outstanding':
                filters.append(ProjectInvoice.payment_status.in_(['unpaid', 'partial_paid']))
                filters.append(ProjectInvoice.amount > 0)
            else:
                filters.append(ProjectInvoice.payment_status == payment_status)
        if invoice_type:
            filters.append(ProjectInvoice.invoice_type == invoice_type)
        if currency:
            filters.append(ProjectInvoice.currency == currency)

        if start_date:
            try:
                sd = datetime.strptime(start_date, '%Y-%m-%d').date()
                filters.append(ProjectInvoice.invoice_date >= sd)
            except ValueError:
                pass
        if end_date:
            try:
                ed = datetime.strptime(end_date, '%Y-%m-%d').date()
                filters.append(ProjectInvoice.invoice_date <= ed)
            except ValueError:
                pass

        # 月份筛选：仅当起止日期都未填时生效
        if (not start_date and not end_date) and month:
            try:
                year_str, month_str = month.split('-')
                yr, mo = int(year_str), int(month_str)
                m_start = date(yr, mo, 1)
                m_end = date(yr + 1, 1, 1) - timedelta(days=1) if mo == 12 \
                        else date(yr, mo + 1, 1) - timedelta(days=1)
                filters.append(and_(ProjectInvoice.invoice_date >= m_start,
                                    ProjectInvoice.invoice_date <= m_end))
            except (ValueError, TypeError):
                pass

        if (not start_date and not end_date and not month) and date_range:
            today = date.today()
            if date_range == 'today':
                filters.append(ProjectInvoice.invoice_date == today)
            elif date_range == 'week':
                start = today - timedelta(days=today.weekday())
                end = start + timedelta(days=6)
                filters.append(and_(ProjectInvoice.invoice_date >= start, ProjectInvoice.invoice_date <= end))
            elif date_range == 'month':
                start = today.replace(day=1)
                if today.month == 12:
                    end = today.replace(year=today.year + 1, month=1, day=1) - timedelta(days=1)
                else:
                    end = today.replace(month=today.month + 1, day=1) - timedelta(days=1)
                filters.append(and_(ProjectInvoice.invoice_date >= start, ProjectInvoice.invoice_date <= end))
            elif date_range == 'year':
                start = today.replace(month=1, day=1)
                end = today.replace(month=12, day=31)
                filters.append(and_(ProjectInvoice.invoice_date >= start, ProjectInvoice.invoice_date <= end))

        if min_amount is not None and min_amount > 0:
            filters.append(ProjectInvoice.amount >= float(min_amount))
        if max_amount is not None and max_amount > 0:
            filters.append(ProjectInvoice.amount <= float(max_amount))

        if keyword:
            kw = f"%{keyword}%"
            # 同时匹配项目当前归属公司名，避免发票快照 customer_company 过期导致漏搜
            filters.append(or_(
                ProjectInvoice.invoice_number.ilike(kw),
                ProjectInvoice.customer_name.ilike(kw),
                ProjectInvoice.customer_company.ilike(kw),
                ProjectInvoice.remarks.ilike(kw),
                ProjectHeader.hid.ilike(kw),
                ProjectHeader.desc.ilike(kw),
                CustomerCompany.company_name.ilike(kw)
            ))

        if tag:
            filters.append(ProjectInvoice.tags.like(f'%"{tag}"%'))

        if filters:
            query = query.filter(and_(*filters))

        invoices = query.all()
        items = [{
            'id': inv.id,
            'amount': float(inv.amount) if inv.amount else 0,
            'unpaid': float(inv.unpaid_amount) if inv.unpaid_amount else 0,
            'currency': inv.currency or 'SGD'
        } for inv in invoices]

        return jsonify({
            'success': True,
            'total': len(items),
            'items': items
        })
    except Exception as e:
        logger.exception('invoice_list_all_ids failed')
        return jsonify({'success': False, 'message': str(e)}), 500


@project_invoice.route('/<int:invoice_id>/tags', methods=['POST'])
@login_required
@staff_only
@csrf.exempt
def update_tags(invoice_id):
    """更新发票标签"""
    try:
        invoice = ProjectInvoice.query.get_or_404(invoice_id)
        data = request.get_json()
        tags = data.get('tags', [])
        # 过滤空值，去重
        tags = list(set(t.strip() for t in tags if t and t.strip()))
        invoice.tags = json.dumps(tags) if tags else None
        db.session.commit()
        return jsonify({'success': True, 'tags': tags})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@project_invoice.route('/api/header/<int:header_id>/summary')
@login_required
@staff_only
def get_invoice_summary(header_id):
    """获取项目发票汇总信息 - API接口"""
    header = ProjectHeader.query.get_or_404(header_id)
    
    total_invoiced = ProjectInvoice.get_header_total_invoiced(header_id)
    total_paid = ProjectInvoice.get_header_total_paid(header_id)
    total_unpaid = total_invoiced - total_paid
    total_selling = sum(float(ref.selling_price or 0) for ref in header.refs)
    
    # 获取各状态发票数量
    from sqlalchemy import func
    status_counts = db.session.query(
        ProjectInvoice.status,
        func.count(ProjectInvoice.id)
    ).filter(
        ProjectInvoice.header_id == header_id
    ).group_by(ProjectInvoice.status).all()
    
    return jsonify({
        'success': True,
        'header_id': header_id,
        'total_selling': total_selling,
        'total_invoiced': total_invoiced,
        'total_paid': total_paid,
        'total_unpaid': total_unpaid,
        'invoice_coverage': (total_invoiced / total_selling * 100) if total_selling > 0 else 0,
        'status_counts': {status: count for status, count in status_counts}
    })

