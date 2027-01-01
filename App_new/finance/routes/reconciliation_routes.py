# -*- coding: utf-8 -*-
"""银行流水与项目收款/支出对比功能"""

from flask import Blueprint, render_template, jsonify, request
from flask_login import login_required, current_user
from App_new.exts import db, csrf
from App_new.finance.models.statement import BankStatement, BankTransaction
from App_new.finance.models.bank_transaction_match import BankTransactionMatch
from App_new.business.projects.models.receipt import ProjectReceipt, ReceiptInvoiceAllocation
from App_new.business.projects.models.invoice import ProjectInvoice
from App_new.business.projects.models.project import ProjectHeader
from App_new.business.projects.models.eo import ProjectEO
from App_new.business.projects.models.ref import ProjectRef
from App_new.business.projects.models.project import CustomerCompany
from App_new.business.projects.models.supplier_payment import SupplierPayment
from App_new.business.projects.models.supplier_prepayment import SupplierPrepayment
from App_new.finance.models.shareholder_loan import ShareholderLoan, ShareholderLoanRepayment
from App_new.utils.decorators import staff_only
from datetime import datetime, timedelta
from decimal import Decimal
from sqlalchemy import desc, func, or_, and_
import logging

logger = logging.getLogger(__name__)


def _auto_allocate_receipt_to_invoices(receipt, header_id):
    """把一笔 project-level receipt 按 FIFO 分配到该项目未付/部分付的 invoice 上。

    - 候选 invoice：status != cancelled、payment_status in (unpaid, partial_paid)
    - 排序：invoice_date asc → id asc（先进先出）
    - 创建 ReceiptInvoiceAllocation 记录 + 更新 invoice.paid_amount / payment_status
    - receipt.amount 大于总未付时，仅分配到等于"总未付"的部分（不会自动新建 invoice）
    - 不会 commit，由调用方负责事务

    Returns: dict {allocated_total, allocations: [(invoice_id, amount)], leftover}
    """
    candidates = ProjectInvoice.query.filter(
        ProjectInvoice.header_id == header_id,
        ProjectInvoice.status != 'cancelled',
        ProjectInvoice.payment_status.in_(['unpaid', 'partial_paid'])
    ).order_by(ProjectInvoice.invoice_date.asc(), ProjectInvoice.id.asc()).all()

    result = {'allocated_total': Decimal('0'), 'allocations': [], 'leftover': Decimal(str(receipt.amount or 0))}
    if not candidates:
        return result

    remaining = Decimal(str(receipt.amount or 0))
    for inv in candidates:
        if remaining <= 0:
            break
        inv_amount = Decimal(str(inv.amount or 0))
        inv_paid = Decimal(str(inv.paid_amount or 0))
        inv_unpaid = inv_amount - inv_paid
        if inv_unpaid <= 0:
            continue

        alloc = min(remaining, inv_unpaid)
        db.session.add(ReceiptInvoiceAllocation(
            receipt_id=receipt.id,
            invoice_id=inv.id,
            allocated_amount=alloc
        ))

        new_paid = inv_paid + alloc
        inv.paid_amount = new_paid
        inv.payment_status = 'paid' if new_paid >= inv_amount else 'partial_paid'

        result['allocations'].append((inv.id, alloc))
        result['allocated_total'] += alloc
        remaining -= alloc

    result['leftover'] = remaining
    return result

# 创建蓝图
reconciliation_bp = Blueprint('reconciliation', __name__, url_prefix='/reconciliation')


@reconciliation_bp.route('/bank-receipt')
@login_required
@staff_only
def bank_receipt_compare():
    """银行流水与项目收款对比主页面"""
    # 获取筛选参数
    bank_name = request.args.get('bank_name', '')
    account_name = request.args.get('account_name', '')
    start_date = request.args.get('start_date', '')
    end_date = request.args.get('end_date', '')
    status = request.args.get('status', 'all')  # all, unmatched, matched

    # 获取可用的银行和账户选项
    bank_options = db.session.query(BankStatement.bank_name).distinct().order_by(BankStatement.bank_name).all()
    bank_options = [b[0] for b in bank_options]

    # 获取账户选项（根据选择的银行筛选）
    account_query = db.session.query(BankStatement.account_name).filter(
        BankStatement.account_name.isnot(None),
        BankStatement.account_name != '上传文件'
    )
    if bank_name:
        account_query = account_query.filter(BankStatement.bank_name == bank_name)
    account_options = account_query.distinct().order_by(BankStatement.account_name).all()
    account_options = [a[0] for a in account_options]

    # 设置默认日期范围（最近30天）
    if not start_date:
        start_date = (datetime.now() - timedelta(days=30)).strftime('%Y-%m-%d')
    if not end_date:
        end_date = datetime.now().strftime('%Y-%m-%d')

    filters = {
        'bank_name': bank_name,
        'account_name': account_name,
        'start_date': start_date,
        'end_date': end_date,
        'status': status
    }

    return render_template('finance/reconciliation/bank_receipt_compare.html',
                         filters=filters,
                         bank_options=bank_options,
                         account_options=account_options)


@reconciliation_bp.route('/api/compare-data')
@login_required
@staff_only
def get_compare_data():
    """获取对比数据API"""
    try:
        bank_name = request.args.get('bank_name', '')
        account_name = request.args.get('account_name', '')
        start_date_str = request.args.get('start_date', '')
        end_date_str = request.args.get('end_date', '')
        status = request.args.get('status', 'all')
        hide_reconciled = request.args.get('hide_reconciled', 'true') == 'true'

        # 解析日期
        start_date = None
        end_date = None
        if start_date_str:
            start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
        if end_date_str:
            end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()

        # 查询银行转入记录（只查Credit类型）
        tx_query = BankTransaction.query.join(BankStatement).filter(
            BankTransaction.transaction_type == 'credit'
        )

        if bank_name:
            tx_query = tx_query.filter(BankStatement.bank_name == bank_name)
        if account_name:
            tx_query = tx_query.filter(BankStatement.account_name == account_name)
        if start_date:
            tx_query = tx_query.filter(BankTransaction.transaction_date >= start_date)
        if end_date:
            tx_query = tx_query.filter(BankTransaction.transaction_date <= end_date)

        # 隐藏已核对的记录
        if hide_reconciled:
            tx_query = tx_query.filter(
                or_(
                    BankTransaction.is_reconciled == False,
                    BankTransaction.is_reconciled == 0,
                    BankTransaction.is_reconciled.is_(None)
                )
            )

        # 同时排除已确认的个人消费记录
        tx_query = tx_query.filter(
            ~and_(
                BankTransaction.owner_label.in_(['个人消费', '个人商用', 'personal']),
                BankTransaction.is_confirmed == True
            )
        )

        # 根据状态筛选
        if status == 'all':
            # 默认排除已匹配的记录（已匹配的不需要再处理）
            tx_query = tx_query.filter(
                or_(
                    BankTransaction.reconciliation_status != 'matched',
                    BankTransaction.reconciliation_status.is_(None)
                )
            )
        elif status == 'unmatched':
            tx_query = tx_query.filter(
                or_(
                    BankTransaction.reconciliation_status == 'unmatched',
                    BankTransaction.reconciliation_status.is_(None)
                ),
                or_(
                    BankTransaction.owner_label.is_(None),
                    BankTransaction.owner_label == '',
                    ~BankTransaction.owner_label.in_(['个人消费', '个人商用', 'personal'])
                )
            )
        elif status == 'matched':
            tx_query = tx_query.filter(BankTransaction.reconciliation_status == 'matched')
        elif status == 'reconciled':
            # 只显示已核对的记录
            tx_query = BankTransaction.query.join(BankStatement).filter(
                BankTransaction.transaction_type == 'credit',
                BankTransaction.is_reconciled == True
            )
            if bank_name:
                tx_query = tx_query.filter(BankStatement.bank_name == bank_name)
            if account_name:
                tx_query = tx_query.filter(BankStatement.account_name == account_name)
            if start_date:
                tx_query = tx_query.filter(BankTransaction.transaction_date >= start_date)
            if end_date:
                tx_query = tx_query.filter(BankTransaction.transaction_date <= end_date)

        tx_query = tx_query.order_by(desc(BankTransaction.transaction_date))
        transactions = tx_query.limit(200).all()

        # 查询项目收款记录
        receipt_query = ProjectReceipt.query.filter(
            ProjectReceipt.status.in_(['pending', 'confirmed'])
        )

        if start_date:
            receipt_query = receipt_query.filter(ProjectReceipt.payment_date >= start_date)
        if end_date:
            receipt_query = receipt_query.filter(ProjectReceipt.payment_date <= end_date)

        # 隐藏已核对的记录
        if hide_reconciled:
            receipt_query = receipt_query.filter(
                or_(
                    ProjectReceipt.is_reconciled == False,
                    ProjectReceipt.is_reconciled.is_(None)
                )
            )

        # 根据状态筛选
        # 先获取已匹配的收款ID列表
        matched_receipt_ids = db.session.query(BankTransaction.matched_receipt_id).filter(
            BankTransaction.matched_receipt_id.isnot(None)
        ).subquery()

        if status == 'all':
            # 默认排除已匹配的收款（已匹配的不需要再处理）
            receipt_query = receipt_query.filter(~ProjectReceipt.id.in_(matched_receipt_ids))
        elif status == 'unmatched':
            # 未匹配的收款：没有关联的银行交易
            receipt_query = receipt_query.filter(~ProjectReceipt.id.in_(matched_receipt_ids))
        elif status == 'matched':
            # 已匹配的收款：有关联的银行交易
            receipt_query = receipt_query.filter(ProjectReceipt.id.in_(matched_receipt_ids))
        elif status == 'reconciled':
            # 只显示已核对的收款
            receipt_query = ProjectReceipt.query.filter(
                ProjectReceipt.status.in_(['pending', 'confirmed']),
                ProjectReceipt.is_reconciled == True
            )
            if start_date:
                receipt_query = receipt_query.filter(ProjectReceipt.payment_date >= start_date)
            if end_date:
                receipt_query = receipt_query.filter(ProjectReceipt.payment_date <= end_date)

        receipt_query = receipt_query.order_by(desc(ProjectReceipt.payment_date))
        receipts = receipt_query.limit(200).all()

        # 查询股东借款记录（用于收入匹配）
        loan_query = ShareholderLoan.query.filter(
            ShareholderLoan.status != 'cancelled'
        )
        if start_date:
            loan_query = loan_query.filter(ShareholderLoan.loan_date >= start_date)
        if end_date:
            loan_query = loan_query.filter(ShareholderLoan.loan_date <= end_date)

        # 获取已匹配的借款ID
        matched_loan_ids = db.session.query(BankTransactionMatch.match_id).filter(
            BankTransactionMatch.match_type == 'loan_borrow'
        ).subquery()

        if status in ['all', 'unmatched']:
            loan_query = loan_query.filter(~ShareholderLoan.id.in_(matched_loan_ids))
        elif status == 'matched':
            loan_query = loan_query.filter(ShareholderLoan.id.in_(matched_loan_ids))

        loan_query = loan_query.order_by(desc(ShareholderLoan.loan_date))
        loans = loan_query.limit(50).all()

        # 格式化数据
        tx_data = []
        for tx in transactions:
            tx_dict = tx.to_dict()
            tx_dict['bank_name'] = tx.statement.bank_name if tx.statement else ''
            tx_dict['account_name'] = tx.statement.account_name if tx.statement else ''
            tx_data.append(tx_dict)

        receipt_data = []
        for r in receipts:
            r_dict = r.to_dict()
            # 添加项目信息
            if r.header:
                r_dict['project_number'] = r.header.hid
                r_dict['project_name'] = r.header.desc or ''
                r_dict['header_id'] = r.header.id
            else:
                r_dict['project_number'] = ''
                r_dict['project_name'] = ''
                r_dict['header_id'] = None
            # 检查是否已匹配
            matched_tx = BankTransaction.query.filter_by(matched_receipt_id=r.id).first()
            r_dict['is_matched'] = matched_tx is not None
            r_dict['matched_tx_id'] = matched_tx.id if matched_tx else None
            r_dict['record_type'] = 'receipt'
            receipt_data.append(r_dict)

        # 格式化股东借款数据
        loan_data = []
        for loan in loans:
            matched = BankTransactionMatch.query.filter_by(
                match_type='loan_borrow', match_id=loan.id
            ).first()
            loan_data.append({
                'id': loan.id,
                'record_type': 'loan_borrow',
                'loan_number': loan.loan_number,
                'amount': float(loan.amount),
                'loan_date': loan.loan_date.isoformat() if loan.loan_date else None,
                'description': loan.description or '',
                'status': loan.status,
                'status_display': loan.status_display,
                'is_matched': matched is not None,
                'matched_tx_id': matched.transaction_id if matched else None
            })

        return jsonify({
            'success': True,
            'bank_transactions': tx_data,
            'project_receipts': receipt_data,
            'shareholder_loans': loan_data
        })

    except Exception as e:
        logger.error(f"获取对比数据失败: {str(e)}")
        return jsonify({'success': False, 'message': f'获取数据失败: {str(e)}'})


@reconciliation_bp.route('/api/auto-match')
@login_required
@staff_only
def auto_match_suggestions():
    """自动匹配建议API"""
    try:
        bank_name = request.args.get('bank_name', '')
        account_name = request.args.get('account_name', '')
        start_date_str = request.args.get('start_date', '')
        end_date_str = request.args.get('end_date', '')

        # 解析日期
        start_date = None
        end_date = None
        if start_date_str:
            start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
        if end_date_str:
            end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()

        # 查询未匹配的银行转入记录
        # 注意：不再自动排除"个人消费"标记的记录，让用户自己决定
        tx_query = BankTransaction.query.join(BankStatement).filter(
            BankTransaction.transaction_type == 'credit',
            or_(
                BankTransaction.reconciliation_status == 'unmatched',
                BankTransaction.reconciliation_status.is_(None)
            ),
            BankTransaction.matched_receipt_id.is_(None)
        )

        if bank_name:
            tx_query = tx_query.filter(BankStatement.bank_name == bank_name)
        if account_name:
            tx_query = tx_query.filter(BankStatement.account_name == account_name)
        if start_date:
            tx_query = tx_query.filter(BankTransaction.transaction_date >= start_date)
        if end_date:
            tx_query = tx_query.filter(BankTransaction.transaction_date <= end_date)

        transactions = tx_query.all()

        # 查询未匹配的项目收款记录
        matched_receipt_ids = db.session.query(BankTransaction.matched_receipt_id).filter(
            BankTransaction.matched_receipt_id.isnot(None)
        ).subquery()

        receipt_query = ProjectReceipt.query.filter(
            ProjectReceipt.status.in_(['pending', 'confirmed']),
            ~ProjectReceipt.id.in_(matched_receipt_ids)
        )

        if start_date:
            # 扩大收款记录的日期范围以便匹配
            extended_start = start_date - timedelta(days=7)
            receipt_query = receipt_query.filter(ProjectReceipt.payment_date >= extended_start)
        if end_date:
            extended_end = end_date + timedelta(days=7)
            receipt_query = receipt_query.filter(ProjectReceipt.payment_date <= extended_end)

        receipts = receipt_query.all()

        # 查询未匹配的股东借款记录
        matched_loan_ids = db.session.query(BankTransactionMatch.match_id).filter(
            BankTransactionMatch.match_type == 'loan_borrow'
        ).subquery()

        loan_query = ShareholderLoan.query.filter(
            ShareholderLoan.status.in_(['active', 'confirmed', 'partial_repaid']),
            ~ShareholderLoan.id.in_(matched_loan_ids),
            or_(ShareholderLoan.is_reconciled == False, ShareholderLoan.is_reconciled.is_(None))
        )

        if start_date:
            extended_start = start_date - timedelta(days=7)
            loan_query = loan_query.filter(ShareholderLoan.loan_date >= extended_start)
        if end_date:
            extended_end = end_date + timedelta(days=7)
            loan_query = loan_query.filter(ShareholderLoan.loan_date <= extended_end)

        loans = loan_query.all()

        # 构建收据号 -> 收据对象的索引，用于REF优先匹配
        receipt_by_number = {}
        for r in receipts:
            if r.receipt_number:
                receipt_by_number[r.receipt_number.strip()] = r

        # 构建借款号 -> 借款对象的索引
        loan_by_number = {}
        for loan in loans:
            if loan.loan_number:
                loan_by_number[loan.loan_number.strip()] = loan

        # 计算匹配建议
        suggestions = []
        for tx in transactions:
            best_match = None
            best_score = 0
            match_type = 'receipt'  # 默认匹配类型

            # 优先：通过 accounting_ref 匹配收据号或借款号
            ref = (tx.accounting_ref or '').strip()
            if ref and ref in receipt_by_number:
                best_match = receipt_by_number[ref]
                best_score = 200  # REF直接匹配，最高优先级
                match_type = 'receipt'
            elif ref and ref in loan_by_number:
                best_match = loan_by_number[ref]
                best_score = 200
                match_type = 'loan_borrow'
            else:
                # 回退：金额+日期+名称匹配
                # 先匹配收款记录
                for receipt in receipts:
                    score = calculate_match_score(tx, receipt)
                    if score > best_score and score >= 40:
                        best_score = score
                        best_match = receipt
                        match_type = 'receipt'

                # 再匹配股东借款
                for loan in loans:
                    score = calculate_loan_match_score(tx, loan)
                    if score > best_score and score >= 40:
                        best_score = score
                        best_match = loan
                        match_type = 'loan_borrow'

            if best_match:
                if match_type == 'receipt':
                    suggestions.append({
                        'transaction_id': tx.id,
                        'transaction_date': tx.transaction_date.isoformat(),
                        'transaction_amount': float(tx.amount),
                        'transaction_counterparty': tx.counterparty_name or tx.description or '',
                        'receipt_id': best_match.id,
                        'receipt_number': best_match.receipt_number,
                        'receipt_date': best_match.payment_date.isoformat() if best_match.payment_date else '',
                        'receipt_amount': float(best_match.amount),
                        'receipt_payer': best_match.payer_name or '',
                        'project_number': best_match.header.hid if best_match.header else '',
                        'match_score': best_score,
                        'match_level': get_match_level(best_score),
                        'match_type': 'receipt'
                    })
                elif match_type == 'loan_borrow':
                    suggestions.append({
                        'transaction_id': tx.id,
                        'transaction_date': tx.transaction_date.isoformat(),
                        'transaction_amount': float(tx.amount),
                        'transaction_counterparty': tx.counterparty_name or tx.description or '',
                        'receipt_id': best_match.id,  # 借款ID
                        'receipt_number': best_match.loan_number,
                        'receipt_date': best_match.loan_date.isoformat() if best_match.loan_date else '',
                        'receipt_amount': float(best_match.amount),
                        'receipt_payer': best_match.created_by or '',
                        'project_number': '',  # 借款没有项目
                        'match_score': best_score,
                        'match_level': get_match_level(best_score),
                        'match_type': 'loan_borrow'
                    })

        # 按匹配分数降序排列
        suggestions.sort(key=lambda x: x['match_score'], reverse=True)

        return jsonify({
            'success': True,
            'suggestions': suggestions,
            'total_suggestions': len(suggestions)
        })

    except Exception as e:
        logger.error(f"生成匹配建议失败: {str(e)}")
        return jsonify({'success': False, 'message': f'生成匹配建议失败: {str(e)}'})


def calculate_match_score(transaction, receipt):
    """
    计算银行交易与收款记录的匹配分数

    匹配规则：
    1. 精确匹配（100分）：金额完全相等 + 日期相同
    2. 高度匹配（80分）：金额完全相等 + 日期±3天内
    3. 可能匹配（60分）：金额完全相等 + 日期±7天内
    4. 参考匹配（40分）：对方名称包含收款项目联系人名称

    名称匹配会检查银行记录的 counterparty_name 和 description 字段
    日期匹配考虑收款日期可能在银行转账日期当天或之后
    """
    score = 0

    tx_amount = float(transaction.amount or 0)
    receipt_amount = float(receipt.amount or 0)

    # 金额匹配（允许0.01误差）
    amount_match = abs(tx_amount - receipt_amount) < 0.01

    if not amount_match:
        return 0  # 金额不匹配直接返回0分

    # 日期匹配
    tx_date = transaction.transaction_date
    receipt_date = receipt.payment_date

    if tx_date and receipt_date:
        # 收款日期通常在银行转账日期当天或之后几天
        date_diff = (receipt_date - tx_date).days

        if date_diff == 0:
            score = 100  # 精确匹配：同一天
        elif 0 <= date_diff <= 3:
            score = 90  # 高度匹配：收款在转账后1-3天内
        elif -3 <= date_diff < 0:
            score = 80  # 收款日期在转账前1-3天（可能是预录入）
        elif 0 <= date_diff <= 7:
            score = 70  # 可能匹配：收款在转账后4-7天
        elif -7 <= date_diff < -3:
            score = 60  # 收款日期在转账前4-7天
        else:
            score = 40  # 仅金额匹配
    else:
        score = 40  # 仅金额匹配

    # 名称匹配加分 - 同时检查 counterparty_name 和 description
    # 银行记录中的名字可能在 description 中，如 "PAYNOW OTHR SU XIHONG"
    counterparty = (transaction.counterparty_name or '').lower()
    description = (transaction.description or '').lower()
    bank_text = counterparty + ' ' + description  # 合并两个字段进行匹配

    payer_name = (receipt.payer_name or '').lower().strip()
    payer_company = (receipt.payer_company or '').lower().strip()

    name_matched = False
    if payer_name and len(payer_name) >= 2:
        # 检查付款人名字是否出现在银行记录中
        if payer_name in bank_text:
            name_matched = True
        else:
            # 尝试拆分名字匹配（如 "SU XIHONG" 匹配 "苏西红" 的拼音）
            name_parts = payer_name.split()
            if len(name_parts) >= 2:
                # 检查名字的各部分是否都出现在银行记录中
                if all(part in bank_text for part in name_parts if len(part) >= 2):
                    name_matched = True

    if payer_company and len(payer_company) >= 2 and payer_company in bank_text:
        name_matched = True

    if name_matched:
        score = min(100, score + 15)  # 名称匹配加15分

    return score


def calculate_loan_match_score(transaction, loan):
    """
    计算银行交易与股东借款的匹配分数

    匹配规则：
    1. 精确匹配（100分）：金额完全相等 + 日期相同
    2. 高度匹配（80分）：金额完全相等 + 日期±3天内
    3. 可能匹配（60分）：金额完全相等 + 日期±7天内
    4. 参考匹配（40分）：仅金额匹配
    """
    score = 0

    tx_amount = float(transaction.amount or 0)
    loan_amount = float(loan.amount or 0)

    # 金额匹配（允许0.01误差）
    amount_match = abs(tx_amount - loan_amount) < 0.01

    if not amount_match:
        return 0  # 金额不匹配直接返回0分

    # 日期匹配
    tx_date = transaction.transaction_date
    loan_date = loan.loan_date

    if tx_date and loan_date:
        date_diff = abs((loan_date - tx_date).days)

        if date_diff == 0:
            score = 100  # 精确匹配：同一天
        elif date_diff <= 3:
            score = 80  # 高度匹配：日期±3天内
        elif date_diff <= 7:
            score = 60  # 可能匹配：日期±7天内
        else:
            score = 40  # 仅金额匹配
    else:
        score = 40  # 仅金额匹配

    # 名称匹配加分 - 检查出借人名称是否出现在银行记录中
    counterparty = (transaction.counterparty_name or '').lower()
    description = (transaction.description or '').lower()
    bank_text = counterparty + ' ' + description

    lender_name = (loan.created_by or '').lower().strip()

    if lender_name and len(lender_name) >= 2 and lender_name in bank_text:
        score = min(100, score + 15)

    return score


def get_match_level(score):
    """根据分数获取匹配级别"""
    if score >= 200:
        return 'REF匹配'
    elif score >= 100:
        return '精确匹配'
    elif score >= 80:
        return '高度匹配'
    elif score >= 60:
        return '可能匹配'
    elif score >= 40:
        return '参考匹配'
    else:
        return '不匹配'


@reconciliation_bp.route('/api/manual-match', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def manual_match():
    """手动匹配API - 支持收据和股东借款"""
    try:
        data = request.get_json()
        transaction_id = data.get('transaction_id')
        match_type = data.get('match_type', 'receipt')
        match_id = data.get('match_id') or data.get('receipt_id')

        if not transaction_id or not match_id:
            return jsonify({'success': False, 'message': '缺少交易ID或匹配记录ID'})

        # 查找银行交易
        transaction = BankTransaction.query.get(transaction_id)
        if not transaction:
            return jsonify({'success': False, 'message': '银行交易记录不存在'})

        current_time = datetime.utcnow()
        current_user_name = current_user.username if current_user else 'system'

        if match_type == 'receipt':
            # 收据匹配（保持原有逻辑）
            receipt = ProjectReceipt.query.get(match_id)
            if not receipt:
                return jsonify({'success': False, 'message': '收款记录不存在'})

            if transaction.matched_receipt_id:
                return jsonify({'success': False, 'message': '该银行交易已匹配其他收款记录'})

            existing_match = BankTransaction.query.filter_by(matched_receipt_id=match_id).first()
            if existing_match:
                return jsonify({'success': False, 'message': '该收款记录已被其他银行交易匹配'})

            transaction.matched_receipt_id = match_id
            transaction.reconciliation_status = 'matched'
            transaction.accounting_ref = receipt.receipt_number
            transaction.is_confirmed = True
            transaction.confirmed_at = current_time
            transaction.confirmed_by = current_user_name
            transaction.updated_at = current_time

            receipt.is_reconciled = True
            receipt.reconciled_at = current_time
            receipt.reconciled_by = current_user_name

            # 同时创建BankTransactionMatch记录
            new_match = BankTransactionMatch(
                transaction_id=transaction_id,
                match_type='receipt',
                match_id=match_id,
                allocated_amount=receipt.amount,
                created_by=current_user_name
            )
            db.session.add(new_match)

            db.session.commit()
            return jsonify({
                'success': True,
                'message': '匹配成功，已自动确认银行记录和收款记录',
                'transaction_id': transaction_id,
                'match_type': 'receipt',
                'match_id': match_id,
                'match_number': receipt.receipt_number
            })

        elif match_type == 'loan_borrow':
            # 股东借款匹配
            loan = ShareholderLoan.query.get(match_id)
            if not loan:
                return jsonify({'success': False, 'message': '借款记录不存在'})

            existing = BankTransactionMatch.query.filter_by(
                match_type='loan_borrow', match_id=match_id
            ).first()
            if existing:
                return jsonify({'success': False, 'message': '该借款记录已被其他银行交易匹配'})

            # 创建匹配记录
            new_match = BankTransactionMatch(
                transaction_id=transaction_id,
                match_type='loan_borrow',
                match_id=match_id,
                allocated_amount=loan.amount,
                created_by=current_user_name
            )
            db.session.add(new_match)

            transaction.accounting_ref = loan.loan_number
            transaction.reconciliation_status = 'matched'
            transaction.is_confirmed = True
            transaction.confirmed_at = current_time
            transaction.confirmed_by = current_user_name
            transaction.updated_at = current_time

            # 标记借款已核对
            loan.is_reconciled = True
            loan.reconciled_at = current_time
            loan.reconciled_by = current_user_name

            db.session.commit()
            return jsonify({
                'success': True,
                'message': '匹配成功，已关联股东借款记录',
                'transaction_id': transaction_id,
                'match_type': 'loan_borrow',
                'match_id': match_id,
                'match_number': loan.loan_number
            })

        else:
            return jsonify({'success': False, 'message': f'不支持的匹配类型: {match_type}'})

    except Exception as e:
        db.session.rollback()
        logger.error(f"手动匹配失败: {str(e)}")
        return jsonify({'success': False, 'message': f'匹配失败: {str(e)}'})


@reconciliation_bp.route('/api/quick-match-by-ref', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def quick_match_by_ref():
    """根据REF/EO字段快速匹配收据或EO"""
    try:
        data = request.get_json()
        transaction_id = data.get('transaction_id')

        if not transaction_id:
            return jsonify({'success': False, 'message': '缺少交易ID'})

        transaction = BankTransaction.query.get(transaction_id)
        if not transaction:
            return jsonify({'success': False, 'message': '银行交易记录不存在'})

        ref = (transaction.accounting_ref or '').strip()
        if not ref:
            return jsonify({'success': False, 'message': 'REF/EO字段为空，请先填写收据号或EO号'})

        # 已经匹配过的不再重复匹配
        if transaction.matched_receipt_id or transaction.eo_id:
            return jsonify({'success': False, 'message': '该交易已有匹配记录'})

        current_time = datetime.utcnow()
        current_user_name = current_user.username if current_user else 'system'

        # 尝试匹配收据（收入类型优先匹配收据）
        receipt = ProjectReceipt.query.filter_by(receipt_number=ref).first()
        if receipt:
            # 检查收据是否已被其他交易匹配
            existing = BankTransaction.query.filter_by(matched_receipt_id=receipt.id).first()
            if existing:
                return jsonify({'success': False, 'message': f'收据 {ref} 已被其他银行交易匹配'})

            transaction.matched_receipt_id = receipt.id
            transaction.reconciliation_status = 'matched'
            transaction.updated_at = current_time

            # 更新收款记录核对状态
            receipt.is_reconciled = True
            receipt.reconciled_at = current_time
            receipt.reconciled_by = current_user_name

            db.session.commit()
            return jsonify({
                'success': True,
                'message': f'已匹配收据 {ref}',
                'match_type': 'receipt',
                'receipt_number': receipt.receipt_number
            })

        # 尝试匹配EO（支出类型优先匹配EO）
        eo = ProjectEO.query.filter_by(eo_number=ref).first()
        if eo:
            # 检查EO是否已被其他交易匹配
            existing = BankTransaction.query.filter_by(eo_id=eo.id).first()
            if existing:
                return jsonify({'success': False, 'message': f'EO {ref} 已被其他银行交易匹配'})

            transaction.eo_id = eo.id
            transaction.reconciliation_status = 'matched'
            transaction.updated_at = current_time

            db.session.commit()
            return jsonify({
                'success': True,
                'message': f'已匹配EO {ref}',
                'match_type': 'eo',
                'eo_number': eo.eo_number
            })

        # 尝试匹配付款单
        payment = SupplierPayment.query.filter_by(payment_no=ref).first()
        if payment:
            existing = BankTransactionMatch.query.filter_by(
                match_type='payment', match_id=payment.id
            ).first()
            if existing:
                return jsonify({'success': False, 'message': f'付款单 {ref} 已被其他银行交易匹配'})

            new_match = BankTransactionMatch(
                transaction_id=transaction_id,
                match_type='payment',
                match_id=payment.id,
                allocated_amount=payment.total_amount,
                created_by=current_user_name
            )
            db.session.add(new_match)

            transaction.reconciliation_status = 'matched'
            transaction.updated_at = current_time

            db.session.commit()
            return jsonify({
                'success': True,
                'message': f'已匹配付款单 {ref}',
                'match_type': 'payment',
                'payment_no': payment.payment_no
            })

        # 尝试匹配预付款单
        prepayment = SupplierPrepayment.query.filter_by(prepayment_number=ref).first()
        if prepayment:
            existing = BankTransactionMatch.query.filter_by(
                match_type='prepayment', match_id=prepayment.id
            ).first()
            if existing:
                return jsonify({'success': False, 'message': f'预付款单 {ref} 已被其他银行交易匹配'})

            new_match = BankTransactionMatch(
                transaction_id=transaction_id,
                match_type='prepayment',
                match_id=prepayment.id,
                allocated_amount=prepayment.amount,
                created_by=current_user_name
            )
            db.session.add(new_match)

            transaction.reconciliation_status = 'matched'
            transaction.updated_at = current_time

            db.session.commit()
            return jsonify({
                'success': True,
                'message': f'已匹配预付款单 {ref}',
                'match_type': 'prepayment',
                'prepayment_number': prepayment.prepayment_number
            })

        # 尝试匹配股东借款
        loan = ShareholderLoan.query.filter_by(loan_number=ref).first()
        if loan:
            existing = BankTransactionMatch.query.filter_by(
                match_type='loan_borrow', match_id=loan.id
            ).first()
            if existing:
                return jsonify({'success': False, 'message': f'借款 {ref} 已被其他银行交易匹配'})

            new_match = BankTransactionMatch(
                transaction_id=transaction_id,
                match_type='loan_borrow',
                match_id=loan.id,
                allocated_amount=loan.amount,
                created_by=current_user_name
            )
            db.session.add(new_match)

            transaction.reconciliation_status = 'matched'
            transaction.updated_at = current_time

            loan.is_reconciled = True
            loan.reconciled_at = current_time
            loan.reconciled_by = current_user_name

            db.session.commit()
            return jsonify({
                'success': True,
                'message': f'已匹配股东借款 {ref}',
                'match_type': 'loan_borrow',
                'loan_number': loan.loan_number
            })

        # 尝试匹配其他收入
        if ref.startswith('OI-'):
            from App_new.finance.services.other_income_matching import link_existing
            try:
                link_existing(transaction_id, current_user_name, income_number=ref)
            except ValueError as e:
                db.session.rollback()
                return jsonify({'success': False, 'message': str(e)})
            db.session.commit()
            return jsonify({'success': True, 'message': f'已匹配其他收入 {ref}', 'match_type': 'other_income'})

        return jsonify({'success': False, 'message': f'未找到匹配的收据、EO、付款单、预付款单、借款或其他收入: {ref}'})

    except Exception as e:
        db.session.rollback()
        logger.error(f"快速匹配失败: {str(e)}")
        return jsonify({'success': False, 'message': f'匹配失败: {str(e)}'})


@reconciliation_bp.route('/api/other-income', methods=['GET', 'POST'])
@login_required
@staff_only
def link_other_income():
    """银行流水关联其他收入

    GET  查这笔流水有没有对应的其他收入
    POST 带 income_id 关联已有的；带 description 新增一笔并关联
    """
    from App_new.finance.services import other_income_matching as matching
    from App_new.finance.services.other_income import DuplicateIncome

    try:
        if request.method == 'GET':
            tx, income, can_create = matching.suggest(request.args.get('transaction_id', type=int))
            return jsonify({
                'success': True, 'date': tx.transaction_date.isoformat(), 'amount': f'{tx.amount:,.2f}',
                'description': matching.default_description(tx), 'can_create': can_create,
                'income': income and {'id': income.id, 'number': income.income_number,
                                      'date': income.income_date.isoformat(), 'description': income.description},
            })

        data = request.get_json(silent=True) or {}
        if data.get('income_id'):
            income = matching.link_existing(data.get('transaction_id'), current_user.email, income_id=data['income_id'])
        else:
            income = matching.create_from_transaction(
                data.get('transaction_id'), data.get('description'), current_user.email,
                data.get('allow_duplicate') is True)
        db.session.commit()
        return jsonify({'success': True, 'message': f'已关联 {income.income_number}'})
    except DuplicateIncome as e:
        db.session.rollback()
        return jsonify({'success': False, 'needs_confirm': True, 'message': str(e)})
    except ValueError as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})
    except Exception as e:
        db.session.rollback()
        logger.error(f'关联其他收入失败: {e}')
        return jsonify({'success': False, 'message': f'关联失败: {e}'}), 500


@reconciliation_bp.route('/api/bank-auto-entries', methods=['GET', 'POST'])
@login_required
@staff_only
def record_bank_auto_entries():
    """OCBC 手续费、返现和利息：GET 列出待入账的，POST 全部入账并关联"""
    from App_new.finance.services import bank_auto_entry

    try:
        if request.method == 'GET':
            return jsonify({'success': True, 'items': [
                {'type': kind, 'date': t.transaction_date.isoformat(), 'amount': f'{t.amount:,.2f}'}
                for kind, t in bank_auto_entry.pending()]})
        message = bank_auto_entry.record_all(current_user.email)
        db.session.commit()
        return jsonify({'success': True, 'message': message or '没有待入账的流水'})
    except ValueError as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})
    except Exception as e:
        db.session.rollback()
        logger.error(f'银行款项入账失败: {e}')
        return jsonify({'success': False, 'message': f'入账失败: {e}'}), 500


@reconciliation_bp.route('/api/unmatch', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def unmatch():
    """取消匹配API - 支持通过transaction_id或receipt_id解除匹配"""
    try:
        data = request.get_json()
        transaction_id = data.get('transaction_id')
        receipt_id = data.get('receipt_id')

        unmatch_count = 0
        old_receipt_id = None

        if receipt_id:
            # 通过receipt_id查找所有关联的银行交易并解除匹配
            transactions = BankTransaction.query.filter_by(matched_receipt_id=receipt_id).all()
            if not transactions:
                return jsonify({'success': False, 'message': '该收据未匹配任何银行流水'})

            old_receipt_id = receipt_id
            for tx in transactions:
                tx.matched_receipt_id = None
                tx.reconciliation_status = 'unmatched'
                tx.accounting_ref = None
                tx.is_confirmed = False
                tx.confirmed_at = None
                tx.confirmed_by = None
                tx.updated_at = datetime.utcnow()
                unmatch_count += 1

            # 更新收据的核对状态
            from App_new.business.projects.models.receipt import ProjectReceipt
            receipt = ProjectReceipt.query.get(receipt_id)
            if receipt:
                receipt.is_reconciled = False
                receipt.reconciled_at = None
                receipt.reconciled_by = None

        elif transaction_id:
            # 原有逻辑：通过transaction_id解除匹配
            transaction = BankTransaction.query.get(transaction_id)
            if not transaction:
                return jsonify({'success': False, 'message': '银行交易记录不存在'})

            if not transaction.matched_receipt_id:
                return jsonify({'success': False, 'message': '该交易未匹配任何收款记录'})

            old_receipt_id = transaction.matched_receipt_id

            # 同步清除收据的核对状态
            receipt = ProjectReceipt.query.get(old_receipt_id)
            if receipt:
                receipt.is_reconciled = False
                receipt.reconciled_at = None
                receipt.reconciled_by = None

            transaction.matched_receipt_id = None
            transaction.reconciliation_status = 'unmatched'
            transaction.accounting_ref = None
            transaction.is_confirmed = False
            transaction.confirmed_at = None
            transaction.confirmed_by = None
            transaction.updated_at = datetime.utcnow()
            unmatch_count = 1
        else:
            return jsonify({'success': False, 'message': '缺少交易ID或收据ID'})

        db.session.commit()

        return jsonify({
            'success': True,
            'message': f'已解除 {unmatch_count} 条匹配记录',
            'transaction_id': transaction_id,
            'old_receipt_id': old_receipt_id,
            'unmatch_count': unmatch_count
        })

    except Exception as e:
        db.session.rollback()
        logger.error(f"取消匹配失败: {str(e)}")
        return jsonify({'success': False, 'message': f'取消匹配失败: {str(e)}'})


@reconciliation_bp.route('/api/mark-personal', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def mark_personal():
    """标记为个人转账API"""
    try:
        data = request.get_json()
        transaction_ids = data.get('transaction_ids', [])
        label = data.get('label', '个人转账')  # 可以是：个人消费、个人商用等

        if not transaction_ids:
            return jsonify({'success': False, 'message': '请选择要标记的交易记录'})

        count = 0
        for tx_id in transaction_ids:
            transaction = BankTransaction.query.get(tx_id)
            if transaction:
                transaction.owner_label = label
                transaction.owner_type = 'personal' if '消费' in label else 'personal_business'
                transaction.updated_at = datetime.utcnow()
                count += 1

        db.session.commit()

        return jsonify({
            'success': True,
            'message': f'已将 {count} 条记录标记为{label}',
            'count': count
        })

    except Exception as e:
        db.session.rollback()
        logger.error(f"标记个人转账失败: {str(e)}")
        return jsonify({'success': False, 'message': f'标记失败: {str(e)}'})


@reconciliation_bp.route('/api/create-receipt', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def create_receipt_from_transaction():
    """从银行记录创建收款API"""
    try:
        data = request.get_json()
        transaction_id = data.get('transaction_id')
        header_id = data.get('header_id')  # 项目ID

        if not transaction_id:
            return jsonify({'success': False, 'message': '缺少银行交易ID'})
        if not header_id:
            return jsonify({'success': False, 'message': '请选择关联项目'})

        # 查找银行交易
        transaction = BankTransaction.query.get(transaction_id)
        if not transaction:
            return jsonify({'success': False, 'message': '银行交易记录不存在'})

        # 检查是否已经匹配
        if transaction.matched_receipt_id:
            return jsonify({'success': False, 'message': '该银行交易已有匹配的收款记录'})

        # 查找项目
        header = ProjectHeader.query.get(header_id)
        if not header:
            return jsonify({'success': False, 'message': '项目不存在'})

        # 创建收款记录
        receipt_number = ProjectReceipt.generate_receipt_number()

        new_receipt = ProjectReceipt(
            receipt_number=receipt_number,
            header_id=header_id,
            amount=transaction.amount,
            currency='SGD',  # 默认新币
            payment_method='bank_transfer',
            payment_date=transaction.transaction_date,
            payer_name=transaction.counterparty_name or '',
            bank_name=transaction.statement.bank_name if transaction.statement else '',
            account_number=transaction.statement.account_number if transaction.statement else '',
            transaction_id=transaction.transaction_id,
            status='confirmed',  # 银行记录已确认，直接确认收款
            remarks=f'从银行流水自动创建 (交易ID: {transaction.id})',
            created_by=current_user.username if current_user else 'system'
        )

        db.session.add(new_receipt)
        db.session.flush()  # 获取新收款记录ID

        # 自动按 FIFO 分配到该项目未付/部分付的 invoice 上
        # 否则 invoice.paid_amount 永远是 0，列表里一直显示 unpaid（旧版漏点）
        alloc_result = _auto_allocate_receipt_to_invoices(new_receipt, header_id)
        alloc_msg = ''
        if alloc_result['allocations']:
            invs = ', '.join(str(iid) for iid, _ in alloc_result['allocations'])
            alloc_msg = f'，已自动分配到 invoice [{invs}]'
            if alloc_result['leftover'] > 0:
                alloc_msg += f'（剩余未分配 {alloc_result["leftover"]}）'
            logger.info(f"[create_receipt_from_transaction] receipt {new_receipt.id} "
                        f"自动分配 {alloc_result['allocated_total']} → {len(alloc_result['allocations'])} 张 invoice，"
                        f"剩余 {alloc_result['leftover']}")
        else:
            alloc_msg = '（项目无未付 invoice，未自动分配）'
            logger.warning(f"[create_receipt_from_transaction] receipt {new_receipt.id} "
                           f"项目 {header_id} 无未付 invoice，未自动分配")

        # 关联银行交易
        transaction.matched_receipt_id = new_receipt.id
        transaction.reconciliation_status = 'matched'
        # 填充收款单号到 REF/EO 字段
        transaction.accounting_ref = new_receipt.receipt_number
        # 自动确认该银行记录
        transaction.is_confirmed = True
        transaction.confirmed_at = datetime.utcnow()
        transaction.confirmed_by = current_user.username if current_user else 'system'
        transaction.updated_at = datetime.utcnow()

        db.session.commit()

        return jsonify({
            'success': True,
            'message': f'收款记录创建成功{alloc_msg}',
            'receipt_id': new_receipt.id,
            'receipt_number': new_receipt.receipt_number,
            'transaction_id': transaction_id,
            'allocations': [{'invoice_id': iid, 'amount': float(amt)}
                            for iid, amt in alloc_result['allocations']],
            'leftover': float(alloc_result['leftover'])
        })

    except Exception as e:
        db.session.rollback()
        logger.error(f"创建收款记录失败: {str(e)}")
        return jsonify({'success': False, 'message': f'创建失败: {str(e)}'})


@reconciliation_bp.route('/api/batch-match', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def batch_match():
    """批量匹配API（接受匹配建议）"""
    try:
        data = request.get_json()
        matches = data.get('matches', [])  # [{transaction_id, receipt_id}, ...]
        logger.info(f"[batch-match] 开始处理 {len(matches)} 条匹配, 请求数据: {data}")

        if not matches:
            return jsonify({'success': False, 'message': '没有选择要匹配的记录'})

        success_count = 0
        failed_items = []

        for match in matches:
            tx_id = match.get('transaction_id')
            receipt_id = match.get('receipt_id')

            transaction = BankTransaction.query.get(tx_id)
            receipt = ProjectReceipt.query.get(receipt_id)

            if not transaction:
                logger.warning(f"[batch-match] 交易 {tx_id} 不存在")
                failed_items.append({'tx_id': tx_id, 'reason': '交易不存在'})
                continue
            if not receipt:
                logger.warning(f"[batch-match] 收款 {receipt_id} 不存在")
                failed_items.append({'tx_id': tx_id, 'reason': '收款不存在'})
                continue
            if transaction.matched_receipt_id:
                logger.warning(f"[batch-match] 交易 {tx_id} 已匹配到 receipt_id={transaction.matched_receipt_id}")
                failed_items.append({'tx_id': tx_id, 'reason': f'已有匹配(receipt_id={transaction.matched_receipt_id})'})
                continue

            existing = BankTransaction.query.filter_by(matched_receipt_id=receipt_id).first()
            if existing:
                logger.warning(f"[batch-match] 收款 {receipt_id} 已被交易 {existing.id} 匹配")
                failed_items.append({'tx_id': tx_id, 'reason': f'收款已被交易 {existing.id} 匹配'})
                continue

            # 执行匹配
            current_time = datetime.utcnow()
            current_user_name = current_user.username if current_user else 'system'

            transaction.matched_receipt_id = receipt_id
            transaction.reconciliation_status = 'matched'
            transaction.accounting_ref = receipt.receipt_number
            transaction.is_confirmed = True
            transaction.confirmed_at = current_time
            transaction.confirmed_by = current_user_name
            transaction.updated_at = current_time

            receipt.is_reconciled = True
            receipt.reconciled_at = current_time
            receipt.reconciled_by = current_user_name

            success_count += 1
            logger.info(f"[batch-match] 匹配成功: tx={tx_id} -> receipt={receipt_id}({receipt.receipt_number})")

        db.session.commit()
        logger.info(f"[batch-match] 完成: 成功={success_count}, 失败={len(failed_items)}, 失败详情={failed_items}")

        return jsonify({
            'success': True,
            'message': f'成功匹配 {success_count} 条记录，已自动确认',
            'success_count': success_count,
            'failed_count': len(failed_items),
            'failed_items': failed_items
        })

    except Exception as e:
        db.session.rollback()
        import traceback
        error_detail = traceback.format_exc()
        logger.error(f"[batch-match] 批量匹配异常: {str(e)}\n{error_detail}")
        return jsonify({'success': False, 'message': f'批量匹配失败: {str(e)}'})


@reconciliation_bp.route('/api/projects')
@login_required
@staff_only
def get_projects():
    """获取项目列表（用于创建收款时选择）"""
    try:
        keyword = request.args.get('keyword', '')

        query = ProjectHeader.query.filter(
            ProjectHeader.status.in_(['active', 'draft'])
        )

        if keyword:
            query = query.filter(
                or_(
                    ProjectHeader.hid.ilike(f'%{keyword}%'),
                    ProjectHeader.desc.ilike(f'%{keyword}%')
                )
            )

        query = query.order_by(desc(ProjectHeader.created_at))
        projects = query.limit(50).all()

        project_data = [{
            'id': p.id,
            'project_number': p.hid,
            'name': p.desc or '',
            'status': p.status
        } for p in projects]

        return jsonify({
            'success': True,
            'projects': project_data
        })

    except Exception as e:
        logger.error(f"获取项目列表失败: {str(e)}")
        return jsonify({'success': False, 'message': f'获取项目列表失败: {str(e)}'})


@reconciliation_bp.route('/api/accounts')
@login_required
@staff_only
def get_accounts():
    """获取指定银行的账户列表"""
    try:
        bank_name = request.args.get('bank_name', '')

        query = db.session.query(BankStatement.account_name).filter(
            BankStatement.account_name.isnot(None),
            BankStatement.account_name != '上传文件'
        )

        if bank_name:
            query = query.filter(BankStatement.bank_name == bank_name)

        accounts = query.distinct().order_by(BankStatement.account_name).all()
        account_list = [a[0] for a in accounts]

        return jsonify({
            'success': True,
            'accounts': account_list
        })

    except Exception as e:
        logger.error(f"获取账户列表失败: {str(e)}")
        return jsonify({'success': False, 'message': f'获取账户列表失败: {str(e)}'})


@reconciliation_bp.route('/api/mark-reconciled', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def mark_reconciled():
    """标记为已核对API - 支持收款和股东借款"""
    try:
        data = request.get_json()
        transaction_ids = data.get('transaction_ids', [])
        receipt_ids = data.get('receipt_ids', [])
        loan_borrow_ids = data.get('loan_borrow_ids', [])
        is_reconciled = data.get('is_reconciled', True)

        if not transaction_ids and not receipt_ids and not loan_borrow_ids:
            return jsonify({'success': False, 'message': '请选择要标记的记录'})

        tx_count = 0
        receipt_count = 0
        loan_borrow_count = 0
        current_time = datetime.utcnow()
        current_user_name = current_user.username if current_user else 'system'

        # 标记银行交易记录
        for tx_id in transaction_ids:
            transaction = BankTransaction.query.get(tx_id)
            if transaction:
                transaction.is_reconciled = is_reconciled
                if is_reconciled:
                    transaction.reconciled_at = current_time
                    transaction.reconciled_by = current_user_name
                else:
                    transaction.reconciled_at = None
                    transaction.reconciled_by = None
                transaction.updated_at = current_time
                tx_count += 1

        # 标记收款记录
        for receipt_id in receipt_ids:
            receipt = ProjectReceipt.query.get(receipt_id)
            if receipt:
                receipt.is_reconciled = is_reconciled
                if is_reconciled:
                    receipt.reconciled_at = current_time
                    receipt.reconciled_by = current_user_name
                else:
                    receipt.reconciled_at = None
                    receipt.reconciled_by = None
                receipt.updated_at = current_time
                receipt_count += 1

        # 标记股东借款记录
        for loan_id in loan_borrow_ids:
            loan = ShareholderLoan.query.get(loan_id)
            if loan:
                loan.is_reconciled = is_reconciled
                if is_reconciled:
                    loan.reconciled_at = current_time
                    loan.reconciled_by = current_user_name
                else:
                    loan.reconciled_at = None
                    loan.reconciled_by = None
                loan_borrow_count += 1

        db.session.commit()

        action = '核对' if is_reconciled else '取消核对'
        message_parts = []
        if tx_count > 0:
            message_parts.append(f'{tx_count} 条银行记录')
        if receipt_count > 0:
            message_parts.append(f'{receipt_count} 条收款记录')
        if loan_borrow_count > 0:
            message_parts.append(f'{loan_borrow_count} 条股东借款')

        return jsonify({
            'success': True,
            'message': f'已{action} ' + '、'.join(message_parts),
            'transaction_count': tx_count,
            'receipt_count': receipt_count,
            'loan_borrow_count': loan_borrow_count
        })

    except Exception as e:
        db.session.rollback()
        logger.error(f"标记核对状态失败: {str(e)}")
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'})


# ==================== 银行支出对比功能 ====================

@reconciliation_bp.route('/bank-eo')
@login_required
@staff_only
def bank_eo_compare():
    """银行支出对比主页面"""
    # 获取筛选参数
    bank_name = request.args.get('bank_name', '')
    account_name = request.args.get('account_name', '')
    record_type = request.args.get('record_type', '')
    supplier_id = request.args.get('supplier_id', '')
    start_date = request.args.get('start_date', '')
    end_date = request.args.get('end_date', '')
    status = request.args.get('status', 'all')  # all, unmatched, matched

    # 获取可用的银行和账户选项
    bank_options = db.session.query(BankStatement.bank_name).distinct().order_by(BankStatement.bank_name).all()
    bank_options = [b[0] for b in bank_options]

    # 获取账户选项（根据选择的银行筛选）
    account_query = db.session.query(BankStatement.account_name).filter(
        BankStatement.account_name.isnot(None),
        BankStatement.account_name != '上传文件'
    )
    if bank_name:
        account_query = account_query.filter(BankStatement.bank_name == bank_name)
    account_options = account_query.distinct().order_by(BankStatement.account_name).all()
    account_options = [a[0] for a in account_options]

    # 获取供应商选项（从EO、付款、预付款中获取所有相关供应商）
    eo_ids = {r[0] for r in db.session.query(ProjectRef.supplier_id).join(
        ProjectEO, ProjectEO.ref_id == ProjectRef.id
    ).filter(ProjectRef.supplier_id.isnot(None)).distinct().all()}

    pay_ids = {r[0] for r in db.session.query(SupplierPayment.supplier_id).filter(
        SupplierPayment.status == 'confirmed',
        SupplierPayment.supplier_id.isnot(None)
    ).distinct().all()}

    prepay_ids = {r[0] for r in db.session.query(SupplierPrepayment.supplier_id).filter(
        SupplierPrepayment.status.in_(['confirmed', 'partial_used', 'consumed']),
        SupplierPrepayment.supplier_id.isnot(None)
    ).distinct().all()}

    all_ids = eo_ids | pay_ids | prepay_ids
    if all_ids:
        supplier_query = db.session.query(CustomerCompany.id, CustomerCompany.company_name).filter(
            CustomerCompany.id.in_(all_ids)
        ).order_by(CustomerCompany.company_name)
        supplier_options = supplier_query.all()
    else:
        supplier_options = []

    # 设置默认日期范围（最近30天）
    if not start_date:
        start_date = (datetime.now() - timedelta(days=30)).strftime('%Y-%m-%d')
    if not end_date:
        end_date = datetime.now().strftime('%Y-%m-%d')

    filters = {
        'bank_name': bank_name,
        'account_name': account_name,
        'record_type': record_type,
        'supplier_id': supplier_id,
        'start_date': start_date,
        'end_date': end_date,
        'status': status
    }

    return render_template('finance/reconciliation/bank_eo_compare.html',
                         filters=filters,
                         bank_options=bank_options,
                         account_options=account_options,
                         supplier_options=supplier_options)


@reconciliation_bp.route('/api/eo-compare-data')
@login_required
@staff_only
def get_eo_compare_data():
    """获取银行支出对比数据API"""
    try:
        bank_name = request.args.get('bank_name', '')
        account_name = request.args.get('account_name', '')
        supplier_id = request.args.get('supplier_id', '')
        start_date_str = request.args.get('start_date', '')
        end_date_str = request.args.get('end_date', '')
        status = request.args.get('status', 'all')
        hide_reconciled = request.args.get('hide_reconciled', 'true') == 'true'

        # 解析日期
        start_date = None
        end_date = None
        if start_date_str:
            start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
        if end_date_str:
            end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()

        # 查询银行支出记录（只查Debit类型）
        tx_query = BankTransaction.query.join(BankStatement).filter(
            BankTransaction.transaction_type == 'debit'
        )

        if bank_name:
            tx_query = tx_query.filter(BankStatement.bank_name == bank_name)
        if account_name:
            tx_query = tx_query.filter(BankStatement.account_name == account_name)
        if start_date:
            tx_query = tx_query.filter(BankTransaction.transaction_date >= start_date)
        if end_date:
            tx_query = tx_query.filter(BankTransaction.transaction_date <= end_date)

        # 隐藏已核对的记录
        if hide_reconciled:
            tx_query = tx_query.filter(
                or_(
                    BankTransaction.is_reconciled == False,
                    BankTransaction.is_reconciled.is_(None)
                )
            )

        # 获取通过BankTransactionMatch表已匹配的银行交易ID
        # 不按 match_type 过滤：任何一条匹配记录都说明该流水已有归属。
        # 早先这里写死了 ['payment','prepayment','eo','operating_expense']，漏掉 loan_repay，
        # 导致已匹配股东还款的流水仍留在「待匹配」列表里。
        matched_tx_ids_via_btm = db.session.query(BankTransactionMatch.transaction_id).subquery()

        # 根据状态筛选
        if status == 'all':
            # 排除已匹配EO的记录和已通过BankTransactionMatch匹配的记录
            tx_query = tx_query.filter(
                or_(
                    BankTransaction.eo_id.is_(None),
                    BankTransaction.eo_id == 0
                ),
                ~BankTransaction.id.in_(matched_tx_ids_via_btm)
            )
            # 排除已确认的个人消费记录
            tx_query = tx_query.filter(
                ~and_(
                    BankTransaction.owner_label.in_(['个人消费', '个人商用', 'personal']),
                    BankTransaction.is_confirmed == True
                )
            )
        elif status == 'unmatched':
            tx_query = tx_query.filter(
                or_(
                    BankTransaction.eo_id.is_(None),
                    BankTransaction.eo_id == 0
                ),
                ~BankTransaction.id.in_(matched_tx_ids_via_btm),
                # 排除个人消费标记的记录
                or_(
                    BankTransaction.owner_label.is_(None),
                    BankTransaction.owner_label == '',
                    ~BankTransaction.owner_label.in_(['个人消费', '个人商用', 'personal'])
                )
            )
        elif status == 'matched':
            tx_query = tx_query.filter(
                or_(
                    and_(BankTransaction.eo_id.isnot(None), BankTransaction.eo_id != 0),
                    BankTransaction.id.in_(matched_tx_ids_via_btm)
                )
            )
        elif status == 'reconciled':
            # 只显示已核对的记录
            tx_query = BankTransaction.query.join(BankStatement).filter(
                BankTransaction.transaction_type == 'debit',
                BankTransaction.is_reconciled == True
            )
            if bank_name:
                tx_query = tx_query.filter(BankStatement.bank_name == bank_name)
            if account_name:
                tx_query = tx_query.filter(BankStatement.account_name == account_name)
            if start_date:
                tx_query = tx_query.filter(BankTransaction.transaction_date >= start_date)
            if end_date:
                tx_query = tx_query.filter(BankTransaction.transaction_date <= end_date)

        tx_query = tx_query.order_by(desc(BankTransaction.transaction_date))
        transactions = tx_query.limit(200).all()

        # 查询EO记录（已确认的，排除已作废的和已付款的）
        eo_query = ProjectEO.query.join(ProjectRef, ProjectEO.ref_id == ProjectRef.id).filter(
            ProjectEO.status == 'confirmed',
            or_(ProjectEO.is_paid == False, ProjectEO.is_paid.is_(None))
        )

        # 按供应商筛选
        if supplier_id:
            eo_query = eo_query.filter(ProjectRef.supplier_id == int(supplier_id))

        # EO日期筛选：以EO生成日期为准，开始日期往前推7天（因为银行扣款会滞后）
        if start_date:
            eo_start_date = start_date - timedelta(days=7)
            eo_query = eo_query.filter(
                or_(
                    ProjectEO.eo_date >= eo_start_date,
                    and_(ProjectEO.eo_date.is_(None), ProjectEO.created_at >= datetime.combine(eo_start_date, datetime.min.time())),
                    # 如果日期都为空，也显示
                    and_(ProjectEO.eo_date.is_(None), ProjectEO.created_at.is_(None))
                )
            )
        if end_date:
            eo_query = eo_query.filter(
                or_(
                    ProjectEO.eo_date <= end_date,
                    and_(ProjectEO.eo_date.is_(None), ProjectEO.created_at <= datetime.combine(end_date, datetime.max.time())),
                    # 如果日期都为空，也显示
                    and_(ProjectEO.eo_date.is_(None), ProjectEO.created_at.is_(None))
                )
            )

        # 隐藏已核对的记录
        if hide_reconciled:
            eo_query = eo_query.filter(
                or_(
                    ProjectEO.is_reconciled == False,
                    ProjectEO.is_reconciled.is_(None)
                )
            )

        # 根据状态筛选
        # 先获取已匹配的EO ID列表
        matched_eo_ids = db.session.query(BankTransaction.eo_id).filter(
            BankTransaction.eo_id.isnot(None),
            BankTransaction.eo_id != 0
        ).subquery()

        if status == 'all':
            # 默认排除已匹配的EO
            eo_query = eo_query.filter(~ProjectEO.id.in_(matched_eo_ids))
        elif status == 'unmatched':
            eo_query = eo_query.filter(~ProjectEO.id.in_(matched_eo_ids))
        elif status == 'matched':
            eo_query = eo_query.filter(ProjectEO.id.in_(matched_eo_ids))
        elif status == 'reconciled':
            # 只显示已核对的EO
            eo_query = ProjectEO.query.join(ProjectRef, ProjectEO.ref_id == ProjectRef.id).filter(
                ProjectEO.status == 'confirmed',
                ProjectEO.is_reconciled == True
            )
            if supplier_id:
                eo_query = eo_query.filter(ProjectRef.supplier_id == int(supplier_id))
            if start_date:
                eo_start_date = start_date - timedelta(days=7)
                eo_query = eo_query.filter(
                    or_(
                        ProjectEO.eo_date >= eo_start_date,
                        and_(ProjectEO.eo_date.is_(None), ProjectEO.created_at >= datetime.combine(eo_start_date, datetime.min.time())),
                        and_(ProjectEO.eo_date.is_(None), ProjectEO.created_at.is_(None))
                    )
                )
            if end_date:
                eo_query = eo_query.filter(
                    or_(
                        ProjectEO.eo_date <= end_date,
                        and_(ProjectEO.eo_date.is_(None), ProjectEO.created_at <= datetime.combine(end_date, datetime.max.time())),
                        and_(ProjectEO.eo_date.is_(None), ProjectEO.created_at.is_(None))
                    )
                )

        eo_query = eo_query.order_by(desc(ProjectEO.eo_date), desc(ProjectEO.created_at))
        eos = eo_query.limit(200).all()

        # 查询付款记录（payment_source含bank的已确认记录）
        pay_query = SupplierPayment.query.filter(
            SupplierPayment.status == 'confirmed',
            SupplierPayment.payment_source.in_(['bank', 'mixed'])
        )
        if supplier_id:
            pay_query = pay_query.filter(SupplierPayment.supplier_id == int(supplier_id))
        if start_date:
            pay_query = pay_query.filter(SupplierPayment.payment_date >= start_date)
        if end_date:
            pay_query = pay_query.filter(SupplierPayment.payment_date <= end_date)
        if hide_reconciled:
            pay_query = pay_query.filter(
                or_(SupplierPayment.is_reconciled == False, SupplierPayment.is_reconciled.is_(None))
            )
        # 根据状态筛选付款记录
        matched_payment_ids = db.session.query(BankTransactionMatch.match_id).filter(
            BankTransactionMatch.match_type == 'payment'
        ).subquery()
        if status in ('all', 'unmatched'):
            pay_query = pay_query.filter(~SupplierPayment.id.in_(matched_payment_ids))
        elif status == 'matched':
            pay_query = pay_query.filter(SupplierPayment.id.in_(matched_payment_ids))
        elif status == 'reconciled':
            pay_query = SupplierPayment.query.filter(
                SupplierPayment.status == 'confirmed',
                SupplierPayment.is_reconciled == True
            )
            if supplier_id:
                pay_query = pay_query.filter(SupplierPayment.supplier_id == int(supplier_id))
            if start_date:
                pay_query = pay_query.filter(SupplierPayment.payment_date >= start_date)
            if end_date:
                pay_query = pay_query.filter(SupplierPayment.payment_date <= end_date)
        payments = pay_query.order_by(desc(SupplierPayment.payment_date)).limit(100).all()

        # 查询预付款记录（银行转账方式的已确认记录）
        prepay_query = SupplierPrepayment.query.filter(
            SupplierPrepayment.status.in_(['confirmed', 'partial_used', 'consumed']),
            SupplierPrepayment.payment_method == 'bank_transfer'
        )
        if supplier_id:
            prepay_query = prepay_query.filter(SupplierPrepayment.supplier_id == int(supplier_id))
        if start_date:
            prepay_query = prepay_query.filter(SupplierPrepayment.payment_date >= start_date)
        if end_date:
            prepay_query = prepay_query.filter(SupplierPrepayment.payment_date <= end_date)
        if hide_reconciled:
            prepay_query = prepay_query.filter(
                or_(SupplierPrepayment.is_reconciled == False, SupplierPrepayment.is_reconciled.is_(None))
            )
        # 根据状态筛选预付款记录
        matched_prepayment_ids = db.session.query(BankTransactionMatch.match_id).filter(
            BankTransactionMatch.match_type == 'prepayment'
        ).subquery()
        if status in ('all', 'unmatched'):
            prepay_query = prepay_query.filter(~SupplierPrepayment.id.in_(matched_prepayment_ids))
        elif status == 'matched':
            prepay_query = prepay_query.filter(SupplierPrepayment.id.in_(matched_prepayment_ids))
        elif status == 'reconciled':
            # 这里是重建查询，要把上面的 payment_method 条件一起带上，
            # 否则供应商退回预付余额的记录（payment_method='refund'，没有对应银行流水）
            # 会漏进对账列表
            prepay_query = SupplierPrepayment.query.filter(
                SupplierPrepayment.status.in_(['confirmed', 'partial_used', 'consumed']),
                SupplierPrepayment.payment_method == 'bank_transfer',
                SupplierPrepayment.is_reconciled == True
            )
            if supplier_id:
                prepay_query = prepay_query.filter(SupplierPrepayment.supplier_id == int(supplier_id))
            if start_date:
                prepay_query = prepay_query.filter(SupplierPrepayment.payment_date >= start_date)
            if end_date:
                prepay_query = prepay_query.filter(SupplierPrepayment.payment_date <= end_date)
        prepayments = prepay_query.order_by(desc(SupplierPrepayment.payment_date)).limit(100).all()

        # 格式化数据
        tx_data = []
        # 一次性取出所有已匹配的流水ID及其匹配类型，避免逐行查询
        btm_rows = db.session.query(
            BankTransactionMatch.transaction_id, BankTransactionMatch.match_type
        ).filter(
            BankTransactionMatch.transaction_id.in_([t.id for t in transactions])
        ).all() if transactions else []
        btm_type_by_tx = {tx_id: mtype for tx_id, mtype in btm_rows}

        for tx in transactions:
            tx_dict = tx.to_dict()
            tx_dict['bank_name'] = tx.statement.bank_name if tx.statement else ''
            tx_dict['account_name'] = tx.statement.account_name if tx.statement else ''
            # eo_id 只覆盖 EO 匹配；付款/预付款/运营费用/股东还款都记在 BankTransactionMatch
            tx_dict['is_matched'] = bool(tx.eo_id) or tx.id in btm_type_by_tx
            tx_dict['match_type'] = btm_type_by_tx.get(tx.id) or ('eo' if tx.eo_id else None)
            tx_data.append(tx_dict)

        eo_data = []
        for eo in eos:
            eo_dict = eo.to_dict()
            # 添加REF和项目信息
            if eo.ref:
                eo_dict['ref_number'] = eo.ref.ref_number if eo.ref.ref_number else ''
                eo_dict['ref_description'] = eo.ref.description or ''  # REF描述（项目描述）
                eo_dict['cost_price'] = float(eo.ref.cost_price) if eo.ref.cost_price else 0
                eo_dict['currency'] = eo.ref.currency or 'SGD'
                if eo.ref.header:
                    eo_dict['project_number'] = eo.ref.header.hid
                    eo_dict['project_name'] = eo.ref.header.desc or ''
                    eo_dict['header_id'] = eo.ref.header.id
                else:
                    eo_dict['project_number'] = ''
                    eo_dict['project_name'] = ''
                    eo_dict['header_id'] = None
                # 供应商信息
                if eo.ref.supplier:
                    eo_dict['supplier_id'] = eo.ref.supplier_id
                    eo_dict['supplier_name'] = eo.ref.supplier.company_name or ''
                else:
                    eo_dict['supplier_id'] = None
                    eo_dict['supplier_name'] = ''
            else:
                eo_dict['ref_number'] = ''
                eo_dict['ref_description'] = ''
                eo_dict['cost_price'] = 0
                eo_dict['currency'] = 'SGD'
                eo_dict['project_number'] = ''
                eo_dict['project_name'] = ''
                eo_dict['header_id'] = None
                eo_dict['supplier_name'] = ''

            # 检查是否已匹配
            matched_tx = BankTransaction.query.filter_by(eo_id=eo.id).first()
            eo_dict['is_matched'] = matched_tx is not None
            eo_dict['matched_tx_id'] = matched_tx.id if matched_tx else None
            eo_data.append(eo_dict)

        # 格式化付款数据
        payment_data = []
        for pay in payments:
            is_matched = BankTransactionMatch.query.filter_by(
                match_type='payment', match_id=pay.id
            ).first() is not None
            payment_data.append({
                'id': pay.id,
                'record_type': 'payment',
                'number': pay.payment_no,
                'date': pay.payment_date.isoformat() if pay.payment_date else '',
                'amount': float(pay.total_amount) if pay.total_amount else 0,
                'currency': pay.currency or 'SGD',
                'supplier_name': pay.supplier.company_name if pay.supplier else '',
                'supplier_id': pay.supplier_id,
                'payment_source': pay.payment_source,
                'eo_count': pay.eo_count or 0,
                'remarks': pay.remarks or '',
                'is_matched': is_matched,
                'is_reconciled': pay.is_reconciled or False,
                'status': pay.status
            })

        # 格式化预付款数据
        prepayment_data = []
        for pre in prepayments:
            is_matched = BankTransactionMatch.query.filter_by(
                match_type='prepayment', match_id=pre.id
            ).first() is not None
            prepayment_data.append({
                'id': pre.id,
                'record_type': 'prepayment',
                'number': pre.prepayment_number,
                'date': pre.payment_date.isoformat() if pre.payment_date else '',
                'amount': float(pre.amount) if pre.amount else 0,
                'currency': pre.currency or 'SGD',
                'supplier_name': pre.supplier.company_name if pre.supplier else '',
                'supplier_id': pre.supplier_id,
                'payment_method': pre.payment_method,
                'remarks': pre.remarks or '',
                'reference': pre.reference or '',
                'is_matched': is_matched,
                'is_reconciled': pre.is_reconciled or False,
                'status': pre.status
            })

        # 查询股东还款记录（用于支出匹配）
        repay_query = ShareholderLoanRepayment.query.filter(
            ShareholderLoanRepayment.status != 'cancelled'
        )
        if start_date:
            repay_query = repay_query.filter(ShareholderLoanRepayment.repayment_date >= start_date)
        if end_date:
            repay_query = repay_query.filter(ShareholderLoanRepayment.repayment_date <= end_date)
        # 与预付款保持一致：默认隐藏已核对，否则它会显示成「待匹配」，
        # 但自动匹配候选池又排除已核对记录，界面与引擎口径不一致
        if hide_reconciled:
            repay_query = repay_query.filter(
                or_(ShareholderLoanRepayment.is_reconciled == False,
                    ShareholderLoanRepayment.is_reconciled.is_(None))
            )

        # 获取已匹配的还款ID
        matched_repay_ids = db.session.query(BankTransactionMatch.match_id).filter(
            BankTransactionMatch.match_type == 'loan_repay'
        ).subquery()

        if status in ['all', 'unmatched']:
            repay_query = repay_query.filter(~ShareholderLoanRepayment.id.in_(matched_repay_ids))
        elif status == 'matched':
            repay_query = repay_query.filter(ShareholderLoanRepayment.id.in_(matched_repay_ids))
        elif status == 'reconciled':
            repay_query = ShareholderLoanRepayment.query.filter(
                ShareholderLoanRepayment.status != 'cancelled',
                ShareholderLoanRepayment.is_reconciled == True
            )
            if start_date:
                repay_query = repay_query.filter(ShareholderLoanRepayment.repayment_date >= start_date)
            if end_date:
                repay_query = repay_query.filter(ShareholderLoanRepayment.repayment_date <= end_date)

        repay_query = repay_query.order_by(desc(ShareholderLoanRepayment.repayment_date))
        repayments = repay_query.limit(50).all()

        # 格式化股东还款数据
        loan_repay_data = []
        for repay in repayments:
            is_matched = BankTransactionMatch.query.filter_by(
                match_type='loan_repay', match_id=repay.id
            ).first() is not None
            loan_repay_data.append({
                'id': repay.id,
                'record_type': 'loan_repay',
                'number': repay.repayment_number,
                'date': repay.repayment_date.isoformat() if repay.repayment_date else '',
                'amount': float(repay.total_amount) if repay.total_amount else 0,
                'currency': 'SGD',
                'supplier_name': '股东还款',
                'description': repay.description or '',
                'remarks': repay.remarks or '',
                'is_matched': is_matched,
                'is_reconciled': repay.is_reconciled or False,
                'status': repay.status
            })

        # 查询运营费用记录（银行转账方式的已付款记录，用于支出匹配；待支付的还没有银行流水）
        from App_new.finance.services.expense_matching import paid_expenses
        operating_expenses = paid_expenses(
            start_date - timedelta(days=7) if start_date else None, end_date)
        if status in ('all', 'unmatched'):
            operating_expenses = [e for e in operating_expenses if e.remaining > 0]
        elif status in ('matched', 'reconciled'):
            # 运营费用暂无独立核对状态字段，已核对等同于已匹配
            operating_expenses = [e for e in operating_expenses if e.matched > 0]
        operating_expenses = operating_expenses[:100]

        operating_expense_data = []
        for oe in operating_expenses:
            is_matched = oe.remaining == 0
            operating_expense_data.append({
                'id': oe.id,
                'record_type': 'operating_expense',
                'number': oe.expense_number,
                'date': oe.cash_date.isoformat() if oe.cash_date else '',
                # 没匹配完的只显示剩余可匹配金额
                'amount': float(oe.remaining or oe.paid_total),
                'currency': oe.currency or 'SGD',
                'supplier_name': oe.payee_name or (oe.expense_account.name if oe.expense_account else '运营费用'),
                'description': oe.description or '',
                'remarks': oe.remarks or '',
                'is_matched': is_matched,
                'is_reconciled': is_matched,
                'status': oe.status
            })

        return jsonify({
            'success': True,
            'bank_transactions': tx_data,
            'project_eos': eo_data,
            'payments': payment_data,
            'prepayments': prepayment_data,
            'loan_repayments': loan_repay_data,
            'operating_expenses': operating_expense_data
        })

    except Exception as e:
        logger.error(f"获取支出对比数据失败: {str(e)}")
        return jsonify({'success': False, 'message': f'获取数据失败: {str(e)}'})


@reconciliation_bp.route('/api/eo-auto-match')
@login_required
@staff_only
def eo_auto_match_suggestions():
    """自动匹配建议API"""
    try:
        bank_name = request.args.get('bank_name', '')
        account_name = request.args.get('account_name', '')
        record_type = request.args.get('record_type', '')  # eo, payment, prepayment, loan_repay
        supplier_id = request.args.get('supplier_id', '')
        start_date_str = request.args.get('start_date', '')
        end_date_str = request.args.get('end_date', '')

        # 解析日期
        start_date = None
        end_date = None
        if start_date_str:
            start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
        if end_date_str:
            end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()

        # 查询未匹配的银行支出记录
        # 排除已通过BankTransactionMatch表匹配的银行交易
        already_matched_tx_ids = db.session.query(BankTransactionMatch.transaction_id).subquery()

        tx_query = BankTransaction.query.join(BankStatement).filter(
            BankTransaction.transaction_type == 'debit',
            or_(
                BankTransaction.eo_id.is_(None),
                BankTransaction.eo_id == 0
            ),
            ~BankTransaction.id.in_(already_matched_tx_ids)
        )

        # 排除已核对的记录
        tx_query = tx_query.filter(
            or_(
                BankTransaction.is_reconciled == False,
                BankTransaction.is_reconciled.is_(None)
            )
        )

        # 排除已确认的个人消费记录
        tx_query = tx_query.filter(
            ~and_(
                BankTransaction.owner_label.in_(['个人消费', '个人商用', 'personal']),
                BankTransaction.is_confirmed == True
            )
        )

        if bank_name:
            tx_query = tx_query.filter(BankStatement.bank_name == bank_name)
        if account_name:
            tx_query = tx_query.filter(BankStatement.account_name == account_name)
        if start_date:
            tx_query = tx_query.filter(BankTransaction.transaction_date >= start_date)
        if end_date:
            tx_query = tx_query.filter(BankTransaction.transaction_date <= end_date)

        transactions = tx_query.all()

        # 根据支出类型决定查询哪些记录
        query_eo = record_type in ('', 'eo')
        query_payment = record_type in ('', 'payment')
        query_prepayment = record_type in ('', 'prepayment')
        query_loan_repay = record_type in ('', 'loan_repay')
        query_operating_expense = record_type in ('', 'operating_expense')

        # 查询未匹配的EO记录
        matched_eo_ids = db.session.query(BankTransaction.eo_id).filter(
            BankTransaction.eo_id.isnot(None),
            BankTransaction.eo_id != 0
        ).subquery()

        eo_query = ProjectEO.query.join(ProjectRef, ProjectEO.ref_id == ProjectRef.id).filter(
            ProjectEO.status == 'confirmed',
            ~ProjectEO.id.in_(matched_eo_ids)
        )

        # 按供应商筛选
        if supplier_id:
            eo_query = eo_query.filter(ProjectRef.supplier_id == int(supplier_id))

        # EO日期筛选：以EO生成日期为准，开始日期往前推14天（自动匹配范围更宽）
        if start_date:
            eo_start_date = start_date - timedelta(days=14)
            eo_query = eo_query.filter(
                or_(
                    ProjectEO.eo_date >= eo_start_date,
                    and_(ProjectEO.eo_date.is_(None), ProjectEO.created_at >= datetime.combine(eo_start_date, datetime.min.time())),
                    and_(ProjectEO.eo_date.is_(None), ProjectEO.created_at.is_(None))
                )
            )
        if end_date:
            eo_query = eo_query.filter(
                or_(
                    ProjectEO.eo_date <= end_date,
                    and_(ProjectEO.eo_date.is_(None), ProjectEO.created_at <= datetime.combine(end_date, datetime.max.time())),
                    and_(ProjectEO.eo_date.is_(None), ProjectEO.created_at.is_(None))
                )
            )

        eos = eo_query.all() if query_eo else []

        # 查询未匹配的付款记录
        matched_pay_ids = db.session.query(BankTransactionMatch.match_id).filter(
            BankTransactionMatch.match_type == 'payment'
        ).subquery()
        pay_query = SupplierPayment.query.filter(
            SupplierPayment.status == 'confirmed',
            SupplierPayment.payment_source.in_(['bank', 'mixed']),
            ~SupplierPayment.id.in_(matched_pay_ids),
            or_(SupplierPayment.is_reconciled == False, SupplierPayment.is_reconciled.is_(None))
        )
        if supplier_id:
            pay_query = pay_query.filter(SupplierPayment.supplier_id == int(supplier_id))
        if start_date:
            pay_query = pay_query.filter(SupplierPayment.payment_date >= start_date - timedelta(days=14))
        if end_date:
            pay_query = pay_query.filter(SupplierPayment.payment_date <= end_date)
        unmatched_payments = pay_query.all() if query_payment else []

        # 查询未匹配的预付款记录
        matched_prepay_ids = db.session.query(BankTransactionMatch.match_id).filter(
            BankTransactionMatch.match_type == 'prepayment'
        ).subquery()
        prepay_query = SupplierPrepayment.query.filter(
            SupplierPrepayment.status.in_(['confirmed', 'partial_used', 'consumed']),
            SupplierPrepayment.payment_method == 'bank_transfer',
            ~SupplierPrepayment.id.in_(matched_prepay_ids),
            or_(SupplierPrepayment.is_reconciled == False, SupplierPrepayment.is_reconciled.is_(None))
        )
        if supplier_id:
            prepay_query = prepay_query.filter(SupplierPrepayment.supplier_id == int(supplier_id))
        if start_date:
            prepay_query = prepay_query.filter(SupplierPrepayment.payment_date >= start_date - timedelta(days=14))
        if end_date:
            prepay_query = prepay_query.filter(SupplierPrepayment.payment_date <= end_date)
        unmatched_prepayments = prepay_query.all() if query_prepayment else []

        # 查询未匹配的股东还款记录
        matched_repay_ids = db.session.query(BankTransactionMatch.match_id).filter(
            BankTransactionMatch.match_type == 'loan_repay'
        ).subquery()
        repay_query = ShareholderLoanRepayment.query.filter(
            ShareholderLoanRepayment.status != 'cancelled',
            ~ShareholderLoanRepayment.id.in_(matched_repay_ids),
            or_(ShareholderLoanRepayment.is_reconciled == False, ShareholderLoanRepayment.is_reconciled.is_(None))
        )
        if start_date:
            repay_query = repay_query.filter(ShareholderLoanRepayment.repayment_date >= start_date - timedelta(days=14))
        if end_date:
            repay_query = repay_query.filter(ShareholderLoanRepayment.repayment_date <= end_date)
        unmatched_loan_repayments = repay_query.all() if query_loan_repay else []

        # 查询未匹配的运营费用记录
        unmatched_operating_expenses = []
        if query_operating_expense:
            from App_new.finance.services.expense_matching import paid_expenses
            unmatched_operating_expenses = [e for e in paid_expenses(
                start_date - timedelta(days=14) if start_date else None, end_date) if e.remaining > 0]

        # 构建编号索引，用于REF优先匹配
        eo_by_number = {}
        for e in eos:
            if e.eo_number:
                eo_by_number[e.eo_number.strip()] = e

        pay_by_number = {}
        for p in unmatched_payments:
            if p.payment_no:
                pay_by_number[p.payment_no.strip()] = p

        prepay_by_number = {}
        for p in unmatched_prepayments:
            if p.prepayment_number:
                prepay_by_number[p.prepayment_number.strip()] = p

        oe_by_number = {}
        for o in unmatched_operating_expenses:
            if o.expense_number:
                oe_by_number[o.expense_number.strip()] = o

        repay_by_number = {}
        for r in unmatched_loan_repayments:
            if r.repayment_number:
                repay_by_number[r.repayment_number.strip()] = r

        # 计算匹配建议
        suggestions = []
        import re
        for tx in transactions:
            best_match = None
            best_score = 0
            best_match_type = 'eo'

            # 收集所有可能包含编号的文本（accounting_ref + description）
            search_texts = []
            if tx.accounting_ref:
                search_texts.append(tx.accounting_ref.strip())
            if tx.description:
                search_texts.append(tx.description.strip())

            # 优先1：通过编号精确匹配预付款（用户转账时通常输入预付编号）
            for text in search_texts:
                if best_match:
                    break
                # 在文本中搜索预付编号（SP开头）
                for pn, prep in prepay_by_number.items():
                    if pn in text:
                        best_match = prep
                        best_score = 200
                        best_match_type = 'prepayment'
                        break

            # 优先2：通过编号匹配EO和付款记录
            if not best_match:
                for text in search_texts:
                    if best_match:
                        break
                    if text in eo_by_number:
                        best_match = eo_by_number[text]
                        best_score = 200
                        best_match_type = 'eo'
                    elif text in pay_by_number:
                        best_match = pay_by_number[text]
                        best_score = 200
                        best_match_type = 'payment'
                    else:
                        # 在文本中搜索付款编号（PAY-开头）
                        for pn, pay in pay_by_number.items():
                            if pn in text:
                                best_match = pay
                                best_score = 200
                                best_match_type = 'payment'
                                break
                        if not best_match:
                            # 在文本中搜索EO编号（E开头+数字）
                            for en, eo_rec in eo_by_number.items():
                                if en in text:
                                    best_match = eo_rec
                                    best_score = 200
                                    best_match_type = 'eo'
                                    break
                        if not best_match:
                            # 在文本中搜索运营费用编号（OE-开头）
                            for on, oe_rec in oe_by_number.items():
                                if on in text:
                                    best_match = oe_rec
                                    best_score = 200
                                    best_match_type = 'operating_expense'
                                    break
                        if not best_match:
                            # 在文本中搜索股东还款编号（SR开头）
                            for rn, repay_rec in repay_by_number.items():
                                if rn in text:
                                    best_match = repay_rec
                                    best_score = 200
                                    best_match_type = 'loan_repay'
                                    break

            if not best_match:
                # 回退：金额+日期匹配，优先匹配预付款
                # 先匹配预付款
                for pre in unmatched_prepayments:
                    score = calculate_prepayment_match_score(tx, pre)
                    if score > best_score and score >= 40:
                        best_score = score
                        best_match = pre
                        best_match_type = 'prepayment'

                # 再匹配付款记录
                for pay in unmatched_payments:
                    score = calculate_payment_match_score(tx, pay)
                    if score > best_score and score >= 40:
                        best_score = score
                        best_match = pay
                        best_match_type = 'payment'

                # 匹配EO
                for eo in eos:
                    score = calculate_eo_match_score(tx, eo)
                    if score > best_score and score >= 40:
                        best_score = score
                        best_match = eo
                        best_match_type = 'eo'

                # 匹配运营费用
                for oe in unmatched_operating_expenses:
                    score = calculate_operating_expense_match_score(tx, oe)
                    if score > best_score and score >= 40:
                        best_score = score
                        best_match = oe
                        best_match_type = 'operating_expense'

                # 最后匹配股东还款
                for repay in unmatched_loan_repayments:
                    score = calculate_loan_repay_match_score(tx, repay)
                    if score > best_score and score >= 40:
                        best_score = score
                        best_match = repay
                        best_match_type = 'loan_repay'

            if best_match:
                suggestion = {
                    'transaction_id': tx.id,
                    'transaction_date': tx.transaction_date.isoformat(),
                    'transaction_amount': float(tx.amount),
                    'transaction_counterparty': tx.counterparty_name or '',
                    'transaction_description': tx.description or '',
                    'transaction_accounting_ref': tx.accounting_ref or '',
                    'transaction_bank_name': tx.statement.bank_name if tx.statement else '',
                    'transaction_account_name': tx.statement.account_name if tx.statement else '',
                    'match_type': best_match_type,
                    'match_score': best_score,
                    'match_level': get_match_level(best_score)
                }

                if best_match_type == 'eo':
                    ref_number = ''
                    cost_price = 0
                    supplier_name = ''
                    project_number = ''
                    header_id = None
                    if best_match.ref:
                        ref_number = best_match.ref.ref_number or ''
                        cost_price = float(best_match.ref.cost_price) if best_match.ref.cost_price else 0
                        if best_match.ref.supplier:
                            supplier_name = best_match.ref.supplier.company_name or ''
                        if best_match.ref.header:
                            project_number = best_match.ref.header.hid or ''
                            header_id = best_match.ref.header.id
                    suggestion.update({
                        'eo_id': best_match.id,
                        'match_id': best_match.id,
                        'eo_number': best_match.eo_number,
                        'record_number': best_match.eo_number,
                        'eo_date': best_match.paid_date.isoformat() if best_match.paid_date else (best_match.eo_date.isoformat() if best_match.eo_date else ''),
                        'record_date': best_match.paid_date.isoformat() if best_match.paid_date else (best_match.eo_date.isoformat() if best_match.eo_date else ''),
                        'eo_created_at': best_match.created_at.strftime('%Y-%m-%d') if best_match.created_at else '',
                        'eo_amount': cost_price,
                        'pay_amount': float(best_match.pay_amount) if best_match.pay_amount else cost_price,
                        'record_amount': float(best_match.pay_amount) if best_match.pay_amount else cost_price,
                        'ref_number': ref_number,
                        'supplier_name': supplier_name,
                        'project_number': project_number,
                        'header_id': header_id
                    })
                elif best_match_type == 'payment':
                    suggestion.update({
                        'match_id': best_match.id,
                        'record_number': best_match.payment_no,
                        'record_date': best_match.payment_date.isoformat() if best_match.payment_date else '',
                        'record_amount': float(best_match.total_amount) if best_match.total_amount else 0,
                        'supplier_name': best_match.supplier.company_name if best_match.supplier else '',
                        'eo_count': best_match.eo_count or 0
                    })
                elif best_match_type == 'prepayment':
                    suggestion.update({
                        'match_id': best_match.id,
                        'record_number': best_match.prepayment_number,
                        'record_date': best_match.payment_date.isoformat() if best_match.payment_date else '',
                        'record_amount': float(best_match.amount) if best_match.amount else 0,
                        'supplier_name': best_match.supplier.company_name if best_match.supplier else ''
                    })
                elif best_match_type == 'operating_expense':
                    oe_date, oe_amount = _closest_expense_payment(tx, best_match)
                    suggestion.update({
                        'match_id': best_match.id,
                        'record_number': best_match.expense_number,
                        'record_date': oe_date.isoformat() if oe_date else '',
                        'record_amount': float(oe_amount),
                        'supplier_name': best_match.payee_name or (best_match.expense_account.name if best_match.expense_account else '运营费用')
                    })
                elif best_match_type == 'loan_repay':
                    suggestion.update({
                        'match_id': best_match.id,
                        'record_number': best_match.repayment_number,
                        'record_date': best_match.repayment_date.isoformat() if best_match.repayment_date else '',
                        'record_amount': float(best_match.total_amount) if best_match.total_amount else 0,
                        'supplier_name': best_match.description or '股东还款'
                    })

                suggestions.append(suggestion)

        # 按匹配分数降序排列
        suggestions.sort(key=lambda x: x['match_score'], reverse=True)

        return jsonify({
            'success': True,
            'suggestions': suggestions,
            'total_suggestions': len(suggestions)
        })

    except Exception as e:
        logger.error(f"生成EO匹配建议失败: {str(e)}")
        return jsonify({'success': False, 'message': f'生成匹配建议失败: {str(e)}'})


def calculate_eo_match_score(transaction, eo):
    """
    计算银行支出与支出记录的匹配分数

    匹配规则：
    1. 精确匹配（100分）：金额完全相等 + 日期相同
    2. 高度匹配（80分）：金额完全相等 + 日期±3天内
    3. 可能匹配（60分）：金额完全相等 + 日期±7天内
    4. 参考匹配（40分）：金额相近（±1%）或供应商名称匹配
    """
    score = 0

    tx_amount = float(transaction.amount or 0)

    # EO金额优先使用pay_amount，否则使用REF的cost_price
    eo_amount = float(eo.pay_amount) if eo.pay_amount else 0
    if eo_amount == 0 and eo.ref and eo.ref.cost_price:
        eo_amount = float(eo.ref.cost_price)

    # 金额为0的记录不参与匹配
    if eo_amount == 0 or tx_amount == 0:
        return 0

    # 金额匹配（允许0.01误差）
    amount_match = abs(tx_amount - eo_amount) < 0.01

    if not amount_match:
        # 检查金额相近（±1%）
        diff_ratio = abs(tx_amount - eo_amount) / eo_amount
        if diff_ratio > 0.01:  # 差异超过1%
            return 0
        else:
            amount_match = True  # 金额相近也算匹配

    # 日期匹配
    tx_date = transaction.transaction_date
    # EO日期优先使用 paid_date，其次 eo_date，最后 created_at
    eo_date = eo.paid_date or eo.eo_date
    if not eo_date and eo.created_at:
        eo_date = eo.created_at.date() if hasattr(eo.created_at, 'date') else eo.created_at

    if tx_date and eo_date:
        date_diff = abs((tx_date - eo_date).days)

        if date_diff == 0:
            score = 100  # 精确匹配：同一天
        elif date_diff <= 3:
            score = 90  # 高度匹配：±3天内
        elif date_diff <= 7:
            score = 70  # 可能匹配：±7天
        elif date_diff <= 14:
            score = 50  # 参考匹配：±14天
        else:
            score = 40  # 仅金额匹配
    else:
        score = 40  # 仅金额匹配

    # 供应商名称匹配加分
    counterparty = (transaction.counterparty_name or '').lower()
    description = (transaction.description or '').lower()
    bank_text = counterparty + ' ' + description

    supplier_name = ''
    if eo.ref and eo.ref.supplier:
        supplier_name = (eo.ref.supplier.name or '').lower().strip()

    if supplier_name and len(supplier_name) >= 2 and supplier_name in bank_text:
        score = min(100, score + 15)

    # EO编号匹配加分
    eo_number = (eo.eo_number or '').lower()
    if eo_number and eo_number in bank_text:
        score = min(100, score + 10)

    return score


def calculate_payment_match_score(transaction, payment):
    """计算银行支出与付款记录的匹配分数"""
    tx_amount = float(transaction.amount or 0)
    pay_amount = float(payment.total_amount or 0)

    if tx_amount == 0 or pay_amount == 0:
        return 0

    # 金额匹配（允许0.01误差）
    if abs(tx_amount - pay_amount) >= 0.01:
        diff_ratio = abs(tx_amount - pay_amount) / pay_amount
        if diff_ratio > 0.01:
            return 0

    # 日期匹配
    tx_date = transaction.transaction_date
    pay_date = payment.payment_date

    score = 40
    if tx_date and pay_date:
        date_diff = abs((tx_date - pay_date).days)
        if date_diff == 0:
            score = 100
        elif date_diff <= 3:
            score = 90
        elif date_diff <= 7:
            score = 70
        elif date_diff <= 14:
            score = 50

    # 供应商名称匹配加分
    counterparty = (transaction.counterparty_name or '').lower()
    description = (transaction.description or '').lower()
    bank_text = counterparty + ' ' + description
    supplier_name = (payment.supplier.company_name or '').lower() if payment.supplier else ''
    if supplier_name and len(supplier_name) >= 2 and supplier_name in bank_text:
        score = min(100, score + 15)

    return score


def calculate_prepayment_match_score(transaction, prepayment):
    """计算银行支出与预付款记录的匹配分数"""
    tx_amount = float(transaction.amount or 0)
    pre_amount = float(prepayment.amount or 0)

    if tx_amount == 0 or pre_amount == 0:
        return 0

    # 金额匹配（允许0.01误差）
    if abs(tx_amount - pre_amount) >= 0.01:
        diff_ratio = abs(tx_amount - pre_amount) / pre_amount
        if diff_ratio > 0.01:
            return 0

    # 日期匹配
    tx_date = transaction.transaction_date
    pre_date = prepayment.payment_date

    score = 40
    if tx_date and pre_date:
        date_diff = abs((tx_date - pre_date).days)
        if date_diff == 0:
            score = 100
        elif date_diff <= 3:
            score = 90
        elif date_diff <= 7:
            score = 70
        elif date_diff <= 14:
            score = 50

    # 供应商名称匹配加分
    counterparty = (transaction.counterparty_name or '').lower()
    description = (transaction.description or '').lower()
    bank_text = counterparty + ' ' + description
    supplier_name = (prepayment.supplier.company_name or '').lower() if prepayment.supplier else ''
    if supplier_name and len(supplier_name) >= 2 and supplier_name in bank_text:
        score = min(100, score + 15)

    return score


def _closest_expense_payment(transaction, expense):
    """费用单里和这笔流水最接近的一次付款 (日期, 金额)，先比金额再比日期"""
    tx_amount = float(transaction.amount or 0)
    tx_date = transaction.transaction_date
    return min(expense.payment_list, key=lambda p: (
        abs(float(p[1] or 0) - tx_amount),
        abs((p[0] - tx_date).days) if p[0] and tx_date else 999))


def calculate_operating_expense_match_score(transaction, expense):
    """计算银行支出与运营费用记录的匹配分数（金额+日期，收款方名称加分）"""
    tx_amount = float(transaction.amount or 0)
    oe_date, oe_amount = _closest_expense_payment(transaction, expense)
    oe_amount = float(oe_amount or 0)

    if tx_amount == 0 or oe_amount == 0:
        return 0

    # 金额匹配（允许0.01误差）
    if abs(tx_amount - oe_amount) >= 0.01:
        diff_ratio = abs(tx_amount - oe_amount) / oe_amount
        if diff_ratio > 0.01:
            return 0

    # 日期匹配
    tx_date = transaction.transaction_date

    score = 40
    if tx_date and oe_date:
        date_diff = abs((tx_date - oe_date).days)
        if date_diff == 0:
            score = 100
        elif date_diff <= 3:
            score = 90
        elif date_diff <= 7:
            score = 70
        elif date_diff <= 14:
            score = 50

    # 收款方名称匹配加分
    counterparty = (transaction.counterparty_name or '').lower()
    description = (transaction.description or '').lower()
    bank_text = counterparty + ' ' + description
    payee = (expense.payee_name or '').lower()
    if payee and len(payee) >= 2 and payee in bank_text:
        score = min(100, score + 15)

    return score


def calculate_loan_repay_match_score(transaction, repayment):
    """计算银行支出与股东还款记录的匹配分数（金额+日期）

    股东还款没有供应商/收款方字段，因此不做名称加分，
    只按金额（允许±1%）+ 日期远近打分。
    """
    tx_amount = float(transaction.amount or 0)
    repay_amount = float(repayment.total_amount or 0)

    if tx_amount == 0 or repay_amount == 0:
        return 0

    # 金额匹配（允许0.01误差，或1%以内的差异）
    if abs(tx_amount - repay_amount) >= 0.01:
        diff_ratio = abs(tx_amount - repay_amount) / repay_amount
        if diff_ratio > 0.01:
            return 0

    # 日期匹配
    tx_date = transaction.transaction_date
    repay_date = repayment.repayment_date

    score = 40
    if tx_date and repay_date:
        date_diff = abs((tx_date - repay_date).days)
        if date_diff == 0:
            score = 100
        elif date_diff <= 3:
            score = 90
        elif date_diff <= 7:
            score = 70
        elif date_diff <= 14:
            score = 50

    return score


@reconciliation_bp.route('/api/eo-manual-match', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def eo_manual_match():
    """EO手动匹配API - 支持EO/Payment/Prepayment"""
    try:
        data = request.get_json()
        transaction_id = data.get('transaction_id')
        match_type = data.get('match_type', 'eo')
        match_id = data.get('match_id') or data.get('eo_id')
        logger.info(f"[eo-manual-match] 请求: tx={transaction_id}, type={match_type}, id={match_id}")

        if not transaction_id or not match_id:
            logger.warning(f"[eo-manual-match] 参数不完整: tx={transaction_id}, id={match_id}")
            return jsonify({'success': False, 'message': '缺少交易ID或匹配记录ID'})

        # 查找银行交易
        transaction = BankTransaction.query.get(transaction_id)
        if not transaction:
            return jsonify({'success': False, 'message': '银行交易记录不存在'})

        current_user_name = current_user.username if current_user else 'system'

        if match_type == 'eo':
            # EO匹配（保持原有逻辑）
            eo = ProjectEO.query.get(match_id)
            if not eo:
                return jsonify({'success': False, 'message': 'EO记录不存在'})

            if transaction.eo_id:
                return jsonify({'success': False, 'message': '该银行交易已匹配其他EO记录'})

            existing_match = BankTransaction.query.filter_by(eo_id=match_id).first()
            if existing_match:
                return jsonify({'success': False, 'message': '该EO记录已被其他银行交易匹配'})

            transaction.eo_id = match_id
            transaction.accounting_ref = eo.eo_number
            transaction.is_confirmed = True
            transaction.confirmed_at = datetime.utcnow()
            transaction.confirmed_by = current_user_name
            transaction.updated_at = datetime.utcnow()

        elif match_type == 'payment':
            # 付款匹配
            payment = SupplierPayment.query.get(match_id)
            if not payment:
                return jsonify({'success': False, 'message': '付款记录不存在'})

            existing = BankTransactionMatch.query.filter_by(
                match_type='payment', match_id=match_id
            ).first()
            if existing:
                return jsonify({'success': False, 'message': '该付款记录已被其他银行交易匹配'})

            # 通过BankTransactionMatch表建立关联
            new_match = BankTransactionMatch(
                transaction_id=transaction_id,
                match_type='payment',
                match_id=match_id,
                allocated_amount=payment.total_amount,
                created_by=current_user_name
            )
            db.session.add(new_match)

            transaction.accounting_ref = payment.payment_no
            transaction.reconciliation_status = 'matched'
            transaction.is_confirmed = True
            transaction.confirmed_at = datetime.utcnow()
            transaction.confirmed_by = current_user_name
            transaction.updated_at = datetime.utcnow()

        elif match_type == 'prepayment':
            # 预付款匹配
            prepayment = SupplierPrepayment.query.get(match_id)
            if not prepayment:
                return jsonify({'success': False, 'message': '预付款记录不存在'})

            existing = BankTransactionMatch.query.filter_by(
                match_type='prepayment', match_id=match_id
            ).first()
            if existing:
                return jsonify({'success': False, 'message': '该预付款记录已被其他银行交易匹配'})

            new_match = BankTransactionMatch(
                transaction_id=transaction_id,
                match_type='prepayment',
                match_id=match_id,
                allocated_amount=prepayment.amount,
                created_by=current_user_name
            )
            db.session.add(new_match)

            transaction.accounting_ref = prepayment.prepayment_number
            transaction.reconciliation_status = 'matched'
            transaction.is_confirmed = True
            transaction.confirmed_at = datetime.utcnow()
            transaction.confirmed_by = current_user_name
            transaction.updated_at = datetime.utcnow()

        elif match_type == 'loan_repay':
            # 股东还款匹配
            repayment = ShareholderLoanRepayment.query.get(match_id)
            if not repayment:
                return jsonify({'success': False, 'message': '还款记录不存在'})

            existing = BankTransactionMatch.query.filter_by(
                match_type='loan_repay', match_id=match_id
            ).first()
            if existing:
                return jsonify({'success': False, 'message': '该还款记录已被其他银行交易匹配'})

            new_match = BankTransactionMatch(
                transaction_id=transaction_id,
                match_type='loan_repay',
                match_id=match_id,
                allocated_amount=repayment.total_amount,
                created_by=current_user_name
            )
            db.session.add(new_match)

            transaction.accounting_ref = repayment.repayment_number
            transaction.reconciliation_status = 'matched'
            transaction.is_confirmed = True
            transaction.confirmed_at = datetime.utcnow()
            transaction.confirmed_by = current_user_name
            transaction.updated_at = datetime.utcnow()

        elif match_type == 'operating_expense':
            # 运营费用匹配
            from App_new.finance.models.operating_expense import OperatingExpense
            expense = OperatingExpense.query.filter_by(id=match_id).with_for_update().first()
            if not expense:
                return jsonify({'success': False, 'message': '运营费用记录不存在'})

            if BankTransactionMatch.query.filter_by(transaction_id=transaction_id).first():
                return jsonify({'success': False, 'message': '该银行交易已匹配其他记录'})
            # 分几次付的费用单可以对应多笔流水，匹配到已付金额为止
            from App_new.finance.services.expense_matching import check_allocation
            try:
                left = check_allocation(expense, transaction_id, Decimal('0'))
            except ValueError as e:
                return jsonify({'success': False, 'message': str(e)})

            new_match = BankTransactionMatch(
                transaction_id=transaction_id,
                match_type='operating_expense',
                match_id=match_id,
                allocated_amount=min(left, Decimal(str(transaction.amount or 0))),
                created_by=current_user_name
            )
            db.session.add(new_match)

            transaction.accounting_ref = expense.expense_number
            transaction.reconciliation_status = 'matched'
            transaction.is_confirmed = True
            transaction.confirmed_at = datetime.utcnow()
            transaction.confirmed_by = current_user_name
            transaction.updated_at = datetime.utcnow()

        else:
            return jsonify({'success': False, 'message': f'不支持的匹配类型: {match_type}'})

        db.session.commit()
        logger.info(f"[eo-manual-match] 成功: tx={transaction_id} -> {match_type}={match_id}")

        return jsonify({
            'success': True,
            'message': '匹配成功，已自动确认银行记录',
            'transaction_id': transaction_id,
            'match_type': match_type,
            'match_id': match_id
        })

    except Exception as e:
        db.session.rollback()
        import traceback
        error_detail = traceback.format_exc()
        logger.error(f"[eo-manual-match] 异常: tx={transaction_id}, {match_type}={match_id}, error={str(e)}\n{error_detail}")
        return jsonify({'success': False, 'message': f'匹配失败: {str(e)}'})


@reconciliation_bp.route('/api/eo-unmatch', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def eo_unmatch():
    """取消匹配API - 支持EO/Payment/Prepayment解除匹配"""
    try:
        data = request.get_json()
        transaction_id = data.get('transaction_id')
        eo_id = data.get('eo_id')
        match_type = data.get('match_type', 'eo')
        match_id = data.get('match_id')

        if not transaction_id and not eo_id and not match_id:
            return jsonify({'success': False, 'message': '缺少交易ID或匹配记录ID'})

        unmatch_count = 0
        current_time = datetime.utcnow()

        if transaction_id:
            # 通过银行交易ID解除匹配
            transaction = BankTransaction.query.get(transaction_id)
            if not transaction:
                return jsonify({'success': False, 'message': '银行交易记录不存在'})

            # 解除EO直连匹配
            if transaction.eo_id:
                old_eo_id = transaction.eo_id
                eo_record = ProjectEO.query.get(old_eo_id)
                if eo_record:
                    eo_record.is_reconciled = False
                    eo_record.reconciled_at = None
                    eo_record.reconciled_by = None
                transaction.eo_id = None
                unmatch_count += 1

            # 解除BankTransactionMatch表中的匹配
            tx_matches = BankTransactionMatch.query.filter_by(transaction_id=transaction_id).all()
            for m in tx_matches:
                # 清除对应记录的核对状态
                if m.match_type == 'payment':
                    pay = SupplierPayment.query.get(m.match_id)
                    if pay:
                        pay.is_reconciled = False
                        pay.reconciled_at = None
                        pay.reconciled_by = None
                elif m.match_type == 'prepayment':
                    pre = SupplierPrepayment.query.get(m.match_id)
                    if pre:
                        pre.is_reconciled = False
                        pre.reconciled_at = None
                        pre.reconciled_by = None
                elif m.match_type == 'eo':
                    eo = ProjectEO.query.get(m.match_id)
                    if eo:
                        eo.is_reconciled = False
                        eo.reconciled_at = None
                        eo.reconciled_by = None
                db.session.delete(m)
                unmatch_count += 1

            if unmatch_count > 0:
                transaction.reconciliation_status = 'unmatched'
                transaction.accounting_ref = None
                transaction.updated_at = current_time
            else:
                return jsonify({'success': False, 'message': '该交易未匹配任何记录'})

        elif match_id and match_type in ('payment', 'prepayment'):
            # 通过付款/预付款ID解除匹配
            matches = BankTransactionMatch.query.filter_by(match_type=match_type, match_id=match_id).all()
            for match in matches:
                tx = BankTransaction.query.get(match.transaction_id)
                if tx:
                    other_matches = BankTransactionMatch.query.filter(
                        BankTransactionMatch.transaction_id == tx.id,
                        BankTransactionMatch.id != match.id
                    ).count()
                    if other_matches == 0 and not tx.eo_id:
                        tx.reconciliation_status = 'unmatched'
                        tx.accounting_ref = None
                    tx.updated_at = current_time
                db.session.delete(match)
                unmatch_count += 1

            # 清除核对状态
            if match_type == 'payment':
                pay = SupplierPayment.query.get(match_id)
                if pay:
                    pay.is_reconciled = False
                    pay.reconciled_at = None
                    pay.reconciled_by = None
            elif match_type == 'prepayment':
                pre = SupplierPrepayment.query.get(match_id)
                if pre:
                    pre.is_reconciled = False
                    pre.reconciled_at = None
                    pre.reconciled_by = None

            if unmatch_count == 0:
                return jsonify({'success': False, 'message': '该记录没有关联的银行交易'})

        elif eo_id:
            # 通过EO ID解除所有关联的银行交易匹配（保持原有逻辑）
            eo_record = ProjectEO.query.get(eo_id)
            if eo_record:
                eo_record.is_reconciled = False
                eo_record.reconciled_at = None
                eo_record.reconciled_by = None

            transactions = BankTransaction.query.filter_by(eo_id=eo_id).all()
            for tx in transactions:
                tx.eo_id = None
                tx.reconciliation_status = 'unmatched'
                tx.accounting_ref = None
                tx.updated_at = current_time
                unmatch_count += 1

            matches = BankTransactionMatch.query.filter_by(match_type='eo', match_id=eo_id).all()
            for match in matches:
                tx = BankTransaction.query.get(match.transaction_id)
                if tx:
                    other_matches = BankTransactionMatch.query.filter(
                        BankTransactionMatch.transaction_id == tx.id,
                        BankTransactionMatch.id != match.id
                    ).count()
                    if other_matches == 0:
                        tx.reconciliation_status = 'unmatched'
                    tx.updated_at = current_time
                db.session.delete(match)
                unmatch_count += 1

            if unmatch_count == 0:
                return jsonify({'success': False, 'message': '该EO没有关联的银行交易记录'})

        db.session.commit()

        return jsonify({
            'success': True,
            'message': f'已解除 {unmatch_count} 条匹配记录',
            'unmatch_count': unmatch_count
        })

    except Exception as e:
        db.session.rollback()
        logger.error(f"取消匹配失败: {str(e)}")
        return jsonify({'success': False, 'message': f'取消匹配失败: {str(e)}'})


@reconciliation_bp.route('/api/eo-batch-match', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def eo_batch_match():
    """批量匹配API - 支持EO/Payment/Prepayment"""
    try:
        data = request.get_json()
        matches = data.get('matches', [])  # [{transaction_id, match_type, match_id}, ...]
        logger.info(f"[eo-batch-match] 开始处理 {len(matches)} 条匹配, 请求数据: {data}")

        if not matches:
            return jsonify({'success': False, 'message': '没有选择要匹配的记录'})

        success_count = 0
        failed_items = []
        current_user_name = current_user.username if current_user else 'system'

        for match in matches:
            tx_id = match.get('transaction_id')
            match_type = match.get('match_type', 'eo')
            match_id = match.get('match_id') or match.get('eo_id')

            transaction = BankTransaction.query.get(tx_id)
            if not transaction:
                failed_items.append({'tx_id': tx_id, 'reason': '交易不存在'})
                continue

            if match_type == 'eo':
                eo = ProjectEO.query.get(match_id)
                if not eo:
                    logger.warning(f"[eo-batch-match] EO {match_id} 不存在")
                    failed_items.append({'tx_id': tx_id, 'reason': f'EO {match_id} 不存在'})
                    continue
                if transaction.eo_id:
                    logger.warning(f"[eo-batch-match] 交易 {tx_id} 已匹配到 eo_id={transaction.eo_id}")
                    failed_items.append({'tx_id': tx_id, 'reason': f'交易已匹配(eo_id={transaction.eo_id})'})
                    continue
                existing = BankTransaction.query.filter_by(eo_id=match_id).first()
                if existing:
                    logger.warning(f"[eo-batch-match] EO {match_id} 已被交易 {existing.id} 匹配")
                    failed_items.append({'tx_id': tx_id, 'reason': f'EO已被交易 {existing.id} 匹配'})
                    continue
                transaction.eo_id = match_id
                transaction.accounting_ref = eo.eo_number

            elif match_type == 'payment':
                payment = SupplierPayment.query.get(match_id)
                if not payment:
                    failed_items.append({'tx_id': tx_id, 'reason': '付款记录不存在'})
                    continue
                existing = BankTransactionMatch.query.filter_by(match_type='payment', match_id=match_id).first()
                if existing:
                    failed_items.append({'tx_id': tx_id, 'reason': '付款已被匹配'})
                    continue
                new_match = BankTransactionMatch(
                    transaction_id=tx_id, match_type='payment',
                    match_id=match_id, allocated_amount=payment.total_amount,
                    created_by=current_user_name
                )
                db.session.add(new_match)
                transaction.accounting_ref = payment.payment_no
                transaction.reconciliation_status = 'matched'

            elif match_type == 'prepayment':
                prepayment = SupplierPrepayment.query.get(match_id)
                if not prepayment:
                    failed_items.append({'tx_id': tx_id, 'reason': '预付款记录不存在'})
                    continue
                existing = BankTransactionMatch.query.filter_by(match_type='prepayment', match_id=match_id).first()
                if existing:
                    failed_items.append({'tx_id': tx_id, 'reason': '预付款已被匹配'})
                    continue
                new_match = BankTransactionMatch(
                    transaction_id=tx_id, match_type='prepayment',
                    match_id=match_id, allocated_amount=prepayment.amount,
                    created_by=current_user_name
                )
                db.session.add(new_match)
                transaction.accounting_ref = prepayment.prepayment_number
                transaction.reconciliation_status = 'matched'

            else:
                failed_items.append({'tx_id': tx_id, 'reason': f'不支持的类型: {match_type}'})
                continue

            transaction.is_confirmed = True
            transaction.confirmed_at = datetime.utcnow()
            transaction.confirmed_by = current_user_name
            transaction.updated_at = datetime.utcnow()
            success_count += 1
            logger.info(f"[eo-batch-match] 匹配成功: tx={tx_id} -> {match_type}={match_id}")

        db.session.commit()
        logger.info(f"[eo-batch-match] 完成: 成功={success_count}, 失败={len(failed_items)}, 失败详情={failed_items}")

        return jsonify({
            'success': True,
            'message': f'成功匹配 {success_count} 条记录，已自动确认',
            'success_count': success_count,
            'failed_count': len(failed_items),
            'failed_items': failed_items
        })

    except Exception as e:
        db.session.rollback()
        import traceback
        error_detail = traceback.format_exc()
        logger.error(f"[eo-batch-match] 批量匹配异常: {str(e)}\n{error_detail}")
        return jsonify({'success': False, 'message': f'批量匹配失败: {str(e)}'})


@reconciliation_bp.route('/api/eo-mark-reconciled', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def eo_mark_reconciled():
    """标记支出记录为已核对API - 支持EO/Payment/Prepayment/LoanRepay"""
    try:
        data = request.get_json()
        transaction_ids = data.get('transaction_ids', [])
        eo_ids = data.get('eo_ids', [])
        payment_ids = data.get('payment_ids', [])
        prepayment_ids = data.get('prepayment_ids', [])
        loan_repay_ids = data.get('loan_repay_ids', [])
        is_reconciled = data.get('is_reconciled', True)

        if not transaction_ids and not eo_ids and not payment_ids and not prepayment_ids and not loan_repay_ids:
            return jsonify({'success': False, 'message': '请选择要标记的记录'})

        tx_count = 0
        eo_count = 0
        pay_count = 0
        prepay_count = 0
        current_time = datetime.utcnow()
        current_user_name = current_user.username if current_user else 'system'

        # 标记银行交易记录
        for tx_id in transaction_ids:
            transaction = BankTransaction.query.get(tx_id)
            if transaction:
                transaction.is_reconciled = is_reconciled
                if is_reconciled:
                    transaction.reconciled_at = current_time
                    transaction.reconciled_by = current_user_name
                else:
                    transaction.reconciled_at = None
                    transaction.reconciled_by = None
                transaction.updated_at = current_time
                tx_count += 1

        # 标记EO记录
        for eo_id in eo_ids:
            eo = ProjectEO.query.get(eo_id)
            if eo:
                eo.is_reconciled = is_reconciled
                if is_reconciled:
                    eo.reconciled_at = current_time
                    eo.reconciled_by = current_user_name
                else:
                    eo.reconciled_at = None
                    eo.reconciled_by = None
                eo.updated_at = current_time
                eo_count += 1

        # 标记付款记录
        for pay_id in payment_ids:
            pay = SupplierPayment.query.get(pay_id)
            if pay:
                pay.is_reconciled = is_reconciled
                if is_reconciled:
                    pay.reconciled_at = current_time
                    pay.reconciled_by = current_user_name
                else:
                    pay.reconciled_at = None
                    pay.reconciled_by = None
                pay_count += 1

        # 标记预付款记录
        for pre_id in prepayment_ids:
            pre = SupplierPrepayment.query.get(pre_id)
            if pre:
                pre.is_reconciled = is_reconciled
                if is_reconciled:
                    pre.reconciled_at = current_time
                    pre.reconciled_by = current_user_name
                else:
                    pre.reconciled_at = None
                    pre.reconciled_by = None
                prepay_count += 1

        # 标记股东还款记录
        loan_repay_count = 0
        for repay_id in loan_repay_ids:
            repay = ShareholderLoanRepayment.query.get(repay_id)
            if repay:
                repay.is_reconciled = is_reconciled
                if is_reconciled:
                    repay.reconciled_at = current_time
                    repay.reconciled_by = current_user_name
                else:
                    repay.reconciled_at = None
                    repay.reconciled_by = None
                loan_repay_count += 1

        db.session.commit()

        action = '核对' if is_reconciled else '取消核对'
        message_parts = []
        if tx_count > 0:
            message_parts.append(f'{tx_count} 条银行记录')
        if eo_count > 0:
            message_parts.append(f'{eo_count} 条EO记录')
        if pay_count > 0:
            message_parts.append(f'{pay_count} 条付款记录')
        if prepay_count > 0:
            message_parts.append(f'{prepay_count} 条预付款记录')
        if loan_repay_count > 0:
            message_parts.append(f'{loan_repay_count} 条股东还款')

        return jsonify({
            'success': True,
            'message': f'已{action} ' + '、'.join(message_parts),
            'transaction_count': tx_count,
            'eo_count': eo_count,
            'payment_count': pay_count,
            'prepayment_count': prepay_count,
            'loan_repay_count': loan_repay_count
        })

    except Exception as e:
        db.session.rollback()
        logger.error(f"标记核对状态失败: {str(e)}")
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'})


# ==================== 多对多匹配功能 ====================

@reconciliation_bp.route('/api/multi-match', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def multi_match():
    """
    多对多匹配API
    支持：
    - 一笔银行转账 → 多个收款/EO
    - 多笔银行转账 → 一个收款/EO

    请求格式：
    {
        "matches": [
            {"transaction_id": 1, "match_type": "receipt", "match_id": 101, "amount": 295.00},
            {"transaction_id": 1, "match_type": "receipt", "match_id": 102, "amount": 315.00},
            {"transaction_id": 2, "match_type": "eo", "match_id": 201, "amount": 416.21}
        ]
    }
    """
    try:
        data = request.get_json()
        matches = data.get('matches', [])
        logger.info(f"[multi-match] 开始处理 {len(matches)} 条匹配, 请求数据: {data}")

        if not matches:
            return jsonify({'success': False, 'message': '没有提供匹配数据'})

        success_count = 0
        failed_items = []
        current_user_name = current_user.username if current_user else 'system'

        for match in matches:
            tx_id = match.get('transaction_id')
            match_type = match.get('match_type')
            match_id = match.get('match_id')
            amount = match.get('amount')

            # 验证参数
            if not all([tx_id, match_type, match_id, amount]):
                failed_items.append({'transaction_id': tx_id, 'reason': '参数不完整'})
                continue

            if match_type not in ['receipt', 'eo', 'payment', 'prepayment', 'loan_borrow', 'loan_repay', 'operating_expense']:
                failed_items.append({'transaction_id': tx_id, 'reason': '无效的匹配类型'})
                continue

            # 验证银行交易存在
            transaction = BankTransaction.query.get(tx_id)
            if not transaction:
                failed_items.append({'transaction_id': tx_id, 'reason': '银行交易不存在'})
                continue

            # 验证匹配记录存在
            if match_type == 'receipt':
                target = ProjectReceipt.query.get(match_id)
                if not target:
                    failed_items.append({'transaction_id': tx_id, 'reason': f'收款记录 {match_id} 不存在'})
                    continue
            elif match_type == 'eo':
                target = ProjectEO.query.get(match_id)
                if not target:
                    failed_items.append({'transaction_id': tx_id, 'reason': f'EO记录 {match_id} 不存在'})
                    continue
            elif match_type == 'payment':
                target = SupplierPayment.query.get(match_id)
                if not target:
                    failed_items.append({'transaction_id': tx_id, 'reason': f'付款记录 {match_id} 不存在'})
                    continue
            elif match_type == 'prepayment':
                target = SupplierPrepayment.query.get(match_id)
                if not target:
                    failed_items.append({'transaction_id': tx_id, 'reason': f'预付款记录 {match_id} 不存在'})
                    continue
            elif match_type == 'loan_borrow':
                target = ShareholderLoan.query.get(match_id)
                if not target:
                    failed_items.append({'transaction_id': tx_id, 'reason': f'借款记录 {match_id} 不存在'})
                    continue
            elif match_type == 'loan_repay':
                target = ShareholderLoanRepayment.query.get(match_id)
                if not target:
                    failed_items.append({'transaction_id': tx_id, 'reason': f'还款记录 {match_id} 不存在'})
                    continue

            elif match_type == 'operating_expense':
                from App_new.finance.models.operating_expense import OperatingExpense
                from App_new.finance.services.expense_matching import check_allocation
                # 加锁，避免两个人同时把同一张费用单匹配超额
                target = OperatingExpense.query.filter_by(id=match_id).with_for_update().first()
                if not target:
                    failed_items.append({'transaction_id': tx_id, 'reason': f'运营费用 {match_id} 不存在'})
                    continue
                try:
                    check_allocation(target, tx_id, Decimal(str(amount)))
                except ValueError as e:
                    failed_items.append({'transaction_id': tx_id, 'reason': str(e)})
                    continue

            # 检查是否已存在该匹配
            existing = BankTransactionMatch.query.filter_by(
                transaction_id=tx_id,
                match_type=match_type,
                match_id=match_id
            ).first()

            if existing:
                # 更新金额
                existing.allocated_amount = amount
                existing.updated_at = datetime.utcnow()
            else:
                # 创建新匹配
                new_match = BankTransactionMatch(
                    transaction_id=tx_id,
                    match_type=match_type,
                    match_id=match_id,
                    allocated_amount=amount,
                    created_by=current_user_name
                )
                db.session.add(new_match)

            # 更新银行交易状态
            update_transaction_status(transaction, match_type, match_id, current_user_name)

            # 同时更新收款/EO的核对状态
            current_time = datetime.utcnow()
            # 运营费用没有独立的核对状态，匹配即核对
            if match_type != 'operating_expense':
                target.is_reconciled = True
                target.reconciled_at = current_time
                target.reconciled_by = current_user_name

            success_count += 1
            logger.info(f"[multi-match] 匹配成功: tx={tx_id} -> {match_type}={match_id}, amount={amount}")

        db.session.commit()
        logger.info(f"[multi-match] 完成: 成功={success_count}, 失败={len(failed_items)}, 失败详情={failed_items}")

        return jsonify({
            'success': True,
            'message': f'成功创建 {success_count} 条匹配记录',
            'success_count': success_count,
            'failed_count': len(failed_items),
            'failed_items': failed_items
        })

    except Exception as e:
        db.session.rollback()
        import traceback
        error_detail = traceback.format_exc()
        logger.error(f"[multi-match] 匹配异常: {str(e)}\n{error_detail}")
        return jsonify({'success': False, 'message': f'匹配失败: {str(e)}'})


def update_transaction_status(transaction, match_type, match_id, username):
    """更新银行交易的匹配状态"""
    current_time = datetime.utcnow()

    # 更新确认状态
    transaction.is_confirmed = True
    transaction.confirmed_at = current_time
    transaction.confirmed_by = username
    transaction.updated_at = current_time

    # 多对多匹配时也要更新状态为已匹配
    transaction.reconciliation_status = 'matched'

    # 根据匹配类型更新对应字段（兼容旧逻辑）
    if match_type == 'receipt':
        # 如果是单一匹配，也更新旧字段
        matches = BankTransactionMatch.query.filter_by(
            transaction_id=transaction.id,
            match_type='receipt'
        ).all()
        if len(matches) == 1:
            transaction.matched_receipt_id = match_id
            receipt = ProjectReceipt.query.get(match_id)
            if receipt:
                transaction.accounting_ref = receipt.receipt_number
        else:
            # 多对多匹配：设置accounting_ref为所有收款单号
            receipt_numbers = []
            for m in matches:
                r = ProjectReceipt.query.get(m.match_id)
                if r:
                    receipt_numbers.append(r.receipt_number)
            if receipt_numbers:
                transaction.accounting_ref = ','.join(receipt_numbers)
    elif match_type == 'eo':
        # EO匹配
        matches = BankTransactionMatch.query.filter_by(
            transaction_id=transaction.id,
            match_type='eo'
        ).all()
        if len(matches) == 1:
            transaction.eo_id = match_id
            eo = ProjectEO.query.get(match_id)
            if eo:
                transaction.accounting_ref = eo.eo_number
        else:
            # 多对多匹配：设置accounting_ref为所有EO单号
            eo_numbers = []
            for m in matches:
                e = ProjectEO.query.get(m.match_id)
                if e:
                    eo_numbers.append(e.eo_number)
            if eo_numbers:
                transaction.accounting_ref = ','.join(eo_numbers)
    elif match_type == 'loan_borrow':
        # 股东借款匹配
        loan = ShareholderLoan.query.get(match_id)
        if loan:
            transaction.accounting_ref = loan.loan_number
    elif match_type == 'loan_repay':
        # 股东还款匹配
        repayment = ShareholderLoanRepayment.query.get(match_id)
        if repayment:
            transaction.accounting_ref = repayment.repayment_number
    elif match_type == 'operating_expense':
        # 一笔转账可能付了几张费用单，单号都写上
        from App_new.finance.models.operating_expense import OperatingExpense
        numbers = [n for (n,) in db.session.query(OperatingExpense.expense_number).join(
            BankTransactionMatch, BankTransactionMatch.match_id == OperatingExpense.id
        ).filter(
            BankTransactionMatch.transaction_id == transaction.id,
            BankTransactionMatch.match_type == 'operating_expense'
        ).order_by(OperatingExpense.expense_number)]
        # 字段长度有限，放不下的用「等N张」代替
        ref = ','.join(numbers)
        limit = BankTransaction.accounting_ref.type.length or 100
        transaction.accounting_ref = ref if len(ref) <= limit else f'{numbers[0]} 等{len(numbers)}张'


@reconciliation_bp.route('/api/remove-match', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def remove_match():
    """
    删除指定匹配记录

    请求格式：
    {
        "match_id": 123  // bank_transaction_matches 表的 ID
    }
    或
    {
        "transaction_id": 1,
        "match_type": "receipt",
        "target_id": 101
    }
    """
    try:
        data = request.get_json()

        # 方式1：通过 match_id 删除
        match_id = data.get('match_id')
        if match_id:
            match_record = BankTransactionMatch.query.get(match_id)
            if not match_record:
                return jsonify({'success': False, 'message': '匹配记录不存在'})

            transaction_id = match_record.transaction_id
            db.session.delete(match_record)

            # 检查是否还有其他匹配，如果没有则清除银行交易的匹配状态
            remaining = BankTransactionMatch.query.filter_by(transaction_id=transaction_id).count()
            if remaining == 0:
                transaction = BankTransaction.query.get(transaction_id)
                if transaction:
                    transaction.matched_receipt_id = None
                    transaction.eo_id = None
                    transaction.reconciliation_status = 'unmatched'
                    transaction.accounting_ref = None

            db.session.commit()
            return jsonify({'success': True, 'message': '匹配记录已删除'})

        # 方式2：通过 transaction_id + match_type + target_id 删除
        transaction_id = data.get('transaction_id')
        match_type = data.get('match_type')
        target_id = data.get('target_id')

        if not all([transaction_id, match_type, target_id]):
            return jsonify({'success': False, 'message': '参数不完整'})

        match_record = BankTransactionMatch.query.filter_by(
            transaction_id=transaction_id,
            match_type=match_type,
            match_id=target_id
        ).first()

        if not match_record:
            return jsonify({'success': False, 'message': '匹配记录不存在'})

        db.session.delete(match_record)

        # 检查是否还有其他匹配
        remaining = BankTransactionMatch.query.filter_by(transaction_id=transaction_id).count()
        if remaining == 0:
            transaction = BankTransaction.query.get(transaction_id)
            if transaction:
                transaction.matched_receipt_id = None
                transaction.eo_id = None
                transaction.reconciliation_status = 'unmatched'
                transaction.accounting_ref = None

        db.session.commit()
        return jsonify({'success': True, 'message': '匹配记录已删除'})

    except Exception as e:
        db.session.rollback()
        logger.error(f"删除匹配记录失败: {str(e)}")
        return jsonify({'success': False, 'message': f'删除失败: {str(e)}'})


@reconciliation_bp.route('/api/get-matches')
@login_required
@staff_only
def get_matches():
    """
    获取匹配记录

    参数：
    - transaction_id: 银行交易ID（可选）
    - match_type: 匹配类型 receipt/eo（可选）
    - match_id: 目标ID（可选）
    """
    try:
        transaction_id = request.args.get('transaction_id', type=int)
        match_type = request.args.get('match_type')
        match_id = request.args.get('match_id', type=int)

        query = BankTransactionMatch.query

        if transaction_id:
            query = query.filter_by(transaction_id=transaction_id)
        if match_type:
            query = query.filter_by(match_type=match_type)
        if match_id:
            query = query.filter_by(match_id=match_id)

        matches = query.order_by(BankTransactionMatch.created_at.desc()).all()

        result = []
        for m in matches:
            item = m.to_dict()

            # 获取银行交易信息
            if m.transaction:
                item['transaction_date'] = m.transaction.transaction_date.isoformat() if m.transaction.transaction_date else None
                item['transaction_amount'] = float(m.transaction.amount) if m.transaction.amount else 0
                item['counterparty'] = m.transaction.counterparty_name or m.transaction.description or ''

            # 获取目标信息
            if m.match_type == 'operating_expense':
                from App_new.finance.models.operating_expense import OperatingExpense
                expense = OperatingExpense.query.get(m.match_id)
                if expense:
                    item['target_number'] = expense.expense_number
                    item['target_amount'] = float(expense.amount)
                    item['target_date'] = expense.cash_date.isoformat()
            elif m.match_type == 'other_income':
                from App_new.finance.models.other_income import OtherIncome
                income = OtherIncome.query.get(m.match_id)
                if income:
                    item['target_number'] = income.income_number
                    item['target_amount'] = float(income.amount)
                    item['target_date'] = income.income_date.isoformat()
            elif m.match_type == 'receipt':
                receipt = ProjectReceipt.query.get(m.match_id)
                if receipt:
                    item['target_number'] = receipt.receipt_number
                    item['target_amount'] = float(receipt.amount) if receipt.amount else 0
                    item['target_date'] = receipt.payment_date.isoformat() if receipt.payment_date else None
                    item['project_number'] = receipt.header.hid if receipt.header else ''
            else:
                eo = ProjectEO.query.get(m.match_id)
                if eo:
                    item['target_number'] = eo.eo_number
                    item['target_amount'] = float(eo.ref.cost_price) if eo.ref and eo.ref.cost_price else 0
                    item['target_date'] = (eo.paid_date or eo.eo_date).isoformat() if (eo.paid_date or eo.eo_date) else None
                    item['project_number'] = eo.ref.header.hid if eo.ref and eo.ref.header else ''

            result.append(item)

        return jsonify({
            'success': True,
            'matches': result,
            'total': len(result)
        })

    except Exception as e:
        logger.error(f"获取匹配记录失败: {str(e)}")
        return jsonify({'success': False, 'message': f'获取失败: {str(e)}'})


@reconciliation_bp.route('/api/match-summary')
@login_required
@staff_only
def match_summary():
    """
    获取匹配汇总信息

    参数：
    - transaction_id: 银行交易ID
    或
    - match_type: 匹配类型
    - match_id: 目标ID
    """
    try:
        transaction_id = request.args.get('transaction_id', type=int)
        match_type = request.args.get('match_type')
        match_id = request.args.get('match_id', type=int)

        if transaction_id:
            # 获取银行交易的匹配汇总
            transaction = BankTransaction.query.get(transaction_id)
            if not transaction:
                return jsonify({'success': False, 'message': '银行交易不存在'})

            matched_amount = BankTransactionMatch.get_transaction_matched_amount(transaction_id)
            transaction_amount = float(transaction.amount) if transaction.amount else 0
            remaining = transaction_amount - matched_amount

            matches = BankTransactionMatch.query.filter_by(transaction_id=transaction_id).all()

            return jsonify({
                'success': True,
                'transaction_id': transaction_id,
                'transaction_amount': transaction_amount,
                'matched_amount': matched_amount,
                'remaining_amount': remaining,
                'is_fully_matched': abs(remaining) < 0.01,
                'match_count': len(matches)
            })

        elif match_type and match_id:
            # 获取收款/EO的匹配汇总
            if match_type == 'receipt':
                target = ProjectReceipt.query.get(match_id)
                if not target:
                    return jsonify({'success': False, 'message': '收款记录不存在'})
                target_amount = float(target.amount) if target.amount else 0
                matched_amount = BankTransactionMatch.get_receipt_matched_amount(match_id)
            else:
                target = ProjectEO.query.get(match_id)
                if not target:
                    return jsonify({'success': False, 'message': 'EO记录不存在'})
                target_amount = float(target.ref.cost_price) if target.ref and target.ref.cost_price else 0
                matched_amount = BankTransactionMatch.get_eo_matched_amount(match_id)

            remaining = target_amount - matched_amount
            matches = BankTransactionMatch.query.filter_by(match_type=match_type, match_id=match_id).all()

            return jsonify({
                'success': True,
                'match_type': match_type,
                'match_id': match_id,
                'target_amount': target_amount,
                'matched_amount': matched_amount,
                'remaining_amount': remaining,
                'is_fully_matched': abs(remaining) < 0.01,
                'match_count': len(matches)
            })

        else:
            return jsonify({'success': False, 'message': '请提供 transaction_id 或 match_type + match_id'})

    except Exception as e:
        logger.error(f"获取匹配汇总失败: {str(e)}")
        return jsonify({'success': False, 'message': f'获取失败: {str(e)}'})
