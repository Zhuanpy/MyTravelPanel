# -*- coding: utf-8 -*-
"""
总账与会计科目管理路由
提供科目表管理、日记账分录、财务报表等功能
"""

from flask import Blueprint, render_template, request, jsonify, flash, redirect, url_for
from flask_login import login_required, current_user
from App_new.exts import csrf, db
from App_new.utils.decorators import staff_only
from App_new.finance.models.chart_of_account import ChartOfAccount
from App_new.finance.models.journal_entry import JournalEntry, JournalEntryLine
from App_new.finance.models.shareholder_loan import ShareholderLoan, ShareholderLoanRepayment, ShareholderLoanRepaymentDetail
from datetime import datetime, date, timedelta
from decimal import Decimal
from sqlalchemy import func, case
from decimal import InvalidOperation
import logging
import re

logger = logging.getLogger(__name__)

# 创建蓝图
ledger_blue = Blueprint('ledger_routes', __name__)


# 报表口径：冲销分录（reversed）必须和它的冲销对手（posted）一起计入。
# 系统冲销的做法是——原分录状态改成 reversed，另建一条借贷互换的 posted 分录。
# 只统计 posted 会把原分录漏掉、只留冲销那一半，等于把这笔业务倒记了一遍。
# 实测 FY2026 因此收入少算 32 万，毛利从 +15 万变成 -17 万。
# 两者一起算，借贷相反自动抵消，净效果为 0，才是正确的会计处理。
REPORT_ENTRY_STATUSES = ('posted', 'reversed')


def fiscal_year_start(as_of):
    """返回 as_of 所在财年的起始日

    公司财年不一定是自然年（Joyful Escapes 是 9月1日起），
    Year To Date 必须按财年算，否则跨年那几个月的数字全是错的。
    """
    from flask import current_app
    month = current_app.config.get('FISCAL_YEAR_START_MONTH', 1)
    year = as_of.year if as_of.month >= month else as_of.year - 1
    return date(year, month, 1)


@ledger_blue.context_processor
def period_presets_context():
    """报表筛选的日期快捷按钮，发票列表也在用。本财年只到今天，和报表默认的 Year To Date 一致"""
    today = date.today()
    month_start = today.replace(day=1)
    last_month_end = month_start - timedelta(days=1)
    fy_start = fiscal_year_start(today)
    last_fy_end = fy_start - timedelta(days=1)
    ranges = [
        ('本月', month_start, today),
        ('上个月', last_month_end.replace(day=1), last_month_end),
        (f'本财年 FY{last_fy_end.year + 1}', fy_start, today),
        (f'上财年 FY{last_fy_end.year}', fy_start.replace(year=fy_start.year - 1), last_fy_end),
    ]
    return {'period_presets': [
        {'label': label, 'start': start.isoformat(), 'end': end.isoformat()} for label, start, end in ranges]}


# ==================== Ledger 首页 ====================

@ledger_blue.route('/')
@ledger_blue.route('/home')
@login_required
@staff_only
def ledger_home():
    """Ledger 首页/仪表板"""
    from App_new.business.projects.models.invoice import ProjectInvoice
    from App_new.business.projects.models.receipt import ProjectReceipt
    from App_new.business.projects.models.eo import ProjectEO

    # 统计数据
    stats = {
        # 会计科目
        'account_count': ChartOfAccount.query.filter_by(is_active=True).count(),
        'account_asset': ChartOfAccount.query.filter_by(is_active=True, account_type='asset').count(),
        'account_liability': ChartOfAccount.query.filter_by(is_active=True, account_type='liability').count(),
        'account_income': ChartOfAccount.query.filter_by(is_active=True, account_type='income').count(),
        'account_expense': ChartOfAccount.query.filter_by(is_active=True, account_type='expense').count(),

        # 日记账
        'journal_total': JournalEntry.query.count(),
        'journal_posted': JournalEntry.query.filter_by(status='posted').count(),
        'journal_draft': JournalEntry.query.filter_by(status='draft').count(),

        # 按来源统计
        'journal_invoice': JournalEntry.query.filter_by(source_type='invoice', status='posted').count(),
        'journal_receipt': JournalEntry.query.filter_by(source_type='receipt', status='posted').count(),
        'journal_eo': JournalEntry.query.filter_by(source_type='eo', status='posted').count(),
        'journal_manual': JournalEntry.query.filter_by(source_type='manual', status='posted').count(),

        # 业务数据（待生成日记账）- 已确认的发票都应生成日记账
        'invoice_pending': ProjectInvoice.query.filter_by(status='confirmed').count(),
        'receipt_pending': ProjectReceipt.query.filter_by(status='confirmed').count(),
        'eo_pending': ProjectEO.query.filter_by(is_paid=True).count(),
    }

    # 计算已生成日记账的数量
    stats['invoice_with_journal'] = JournalEntry.query.filter_by(source_type='invoice').count()
    stats['receipt_with_journal'] = JournalEntry.query.filter_by(source_type='receipt').count()
    stats['eo_with_journal'] = JournalEntry.query.filter_by(source_type='eo').count()

    # 最近的日记账
    recent_entries = JournalEntry.query.filter_by(status='posted').order_by(
        JournalEntry.entry_date.desc(), JournalEntry.id.desc()
    ).limit(10).all()

    # 计算总借贷
    total_debit = db.session.query(func.sum(JournalEntry.total_amount)).filter_by(status='posted').scalar() or 0

    return render_template('finance/ledger/home.html',
                           stats=stats,
                           recent_entries=recent_entries,
                           total_debit=total_debit)


# ==================== 会计科目表 ====================

@ledger_blue.route('/chart-of-accounts')
@login_required
@staff_only
def chart_of_accounts():
    """会计科目表列表"""
    account_type = request.args.get('type', '').strip()

    query = ChartOfAccount.query.filter_by(is_active=True)
    if account_type:
        query = query.filter_by(account_type=account_type)

    accounts = query.order_by(ChartOfAccount.code).all()

    # 获取科目类型统计
    type_stats = db.session.query(
        ChartOfAccount.account_type,
        func.count(ChartOfAccount.id)
    ).filter_by(is_active=True).group_by(ChartOfAccount.account_type).all()

    return render_template('finance/ledger/chart_of_accounts.html',
                           accounts=accounts,
                           type_stats=dict(type_stats),
                           current_type=account_type)


@ledger_blue.route('/chart-of-accounts/tree')
@login_required
@staff_only
def chart_of_accounts_tree():
    """获取科目表树结构（JSON）"""
    try:
        tree = ChartOfAccount.get_tree()
        return jsonify({'success': True, 'data': tree})
    except Exception as e:
        logger.error(f"获取科目树失败: {str(e)}")
        return jsonify({'success': False, 'message': str(e)})


@ledger_blue.route('/chart-of-accounts/add', methods=['GET', 'POST'])
@login_required
@staff_only
def chart_of_accounts_add():
    """添加会计科目"""
    if request.method == 'POST':
        try:
            data = request.get_json() if request.is_json else request.form

            account = ChartOfAccount(
                code=data.get('code', '').strip(),
                name=data.get('name', '').strip(),
                name_cn=data.get('name_cn', '').strip() or None,
                account_type=data.get('account_type'),
                parent_id=int(data.get('parent_id')) if data.get('parent_id') else None,
                level=int(data.get('level', 1)),
                balance_direction=data.get('balance_direction'),
                currency=data.get('currency', 'SGD'),
                description=data.get('description', '').strip() or None,
                is_system=False,
                allow_manual_entry=data.get('allow_manual_entry', '1') in ['1', 'true', 'True', 'on', True]
            )

            db.session.add(account)
            db.session.commit()

            if request.is_json:
                return jsonify({'success': True, 'message': 'Account added successfully', 'data': account.to_dict()})
            flash('Account added successfully', 'success')
            return redirect(url_for('ledger_routes.chart_of_accounts'))

        except Exception as e:
            db.session.rollback()
            logger.error(f"添加科目失败: {str(e)}")
            if request.is_json:
                return jsonify({'success': False, 'message': str(e)})
            flash(f'Failed: {str(e)}', 'error')

    # 获取可选父级科目
    parent_accounts = ChartOfAccount.query.filter_by(is_active=True).order_by(ChartOfAccount.code).all()

    return render_template('finance/ledger/account_form.html',
                           form_title="Add Account",
                           parent_accounts=parent_accounts)


@ledger_blue.route('/chart-of-accounts/edit/<int:account_id>', methods=['GET', 'POST'])
@login_required
@staff_only
def chart_of_accounts_edit(account_id):
    """编辑会计科目"""
    account = ChartOfAccount.query.get_or_404(account_id)

    if request.method == 'POST':
        try:
            data = request.get_json() if request.is_json else request.form

            # 系统预设科目只能修改部分字段
            if not account.is_system:
                account.code = data.get('code', '').strip()
                account.account_type = data.get('account_type')
                account.balance_direction = data.get('balance_direction')

            account.name = data.get('name', '').strip()
            account.name_cn = data.get('name_cn', '').strip() or None
            account.parent_id = int(data.get('parent_id')) if data.get('parent_id') else None
            account.level = int(data.get('level', 1))
            account.currency = data.get('currency', 'SGD')
            account.description = data.get('description', '').strip() or None
            account.allow_manual_entry = data.get('allow_manual_entry', '1') in ['1', 'true', 'True', 'on', True]

            db.session.commit()

            if request.is_json:
                return jsonify({'success': True, 'message': 'Account updated successfully'})
            flash('Account updated successfully', 'success')
            return redirect(url_for('ledger_routes.chart_of_accounts'))

        except Exception as e:
            db.session.rollback()
            logger.error(f"更新科目失败: {str(e)}")
            if request.is_json:
                return jsonify({'success': False, 'message': str(e)})
            flash(f'Failed: {str(e)}', 'error')

    parent_accounts = ChartOfAccount.query.filter(
        ChartOfAccount.id != account_id,
        ChartOfAccount.is_active == True
    ).order_by(ChartOfAccount.code).all()

    return render_template('finance/ledger/account_form.html',
                           form_title="Edit Account",
                           account=account,
                           parent_accounts=parent_accounts)


@ledger_blue.route('/chart-of-accounts/delete/<int:account_id>', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def chart_of_accounts_delete(account_id):
    """删除会计科目（软删除）"""
    try:
        account = ChartOfAccount.query.get_or_404(account_id)

        # 系统预设科目不能删除
        if account.is_system:
            return jsonify({'success': False, 'message': 'System accounts cannot be deleted'})

        # 检查是否有子科目
        if account.children:
            return jsonify({'success': False, 'message': 'Cannot delete account with sub-accounts'})

        # 检查是否有分录使用此科目
        if account.journal_lines.count() > 0:
            return jsonify({'success': False, 'message': 'Cannot delete account with journal entries'})

        account.is_active = False
        db.session.commit()

        return jsonify({'success': True, 'message': 'Account deleted successfully'})

    except Exception as e:
        db.session.rollback()
        logger.error(f"删除科目失败: {str(e)}")
        return jsonify({'success': False, 'message': str(e)})


@ledger_blue.route('/chart-of-accounts/init', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def chart_of_accounts_init():
    """初始化默认科目表"""
    try:
        ChartOfAccount.init_default_accounts()
        return jsonify({'success': True, 'message': 'Default accounts initialized successfully'})
    except Exception as e:
        db.session.rollback()
        logger.error(f"初始化科目表失败: {str(e)}")
        return jsonify({'success': False, 'message': str(e)})


@ledger_blue.route('/generate-from-business', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def generate_journal_from_business():
    """从现有业务数据生成日记账分录"""
    try:
        from App_new.business.projects.models.invoice import ProjectInvoice
        from App_new.business.projects.models.receipt import ProjectReceipt
        from App_new.business.projects.models.eo import ProjectEO
        from App_new.finance.models.operating_expense import OperatingExpense

        # 确保科目已初始化
        if ChartOfAccount.query.count() == 0:
            ChartOfAccount.init_default_accounts()

        invoice_created = 0
        receipt_created = 0
        eo_created = 0
        expense_created = 0
        skipped = 0
        failed = 0

        def build_and_add(factory, source, label):
            """生成一条分录并写入，成功返回 True

            每条包在 SAVEPOINT 里：某一条失败只回滚它自己，不会把整批的事务
            毒化掉。原来只 log 不 rollback，一条 flush 失败之后，后续每次操作
            都会抛 "transaction has been rolled back due to a previous exception"，
            整批就此报废。

            也不再调 entry.post()——create_from_* 已经把状态置成 posted，
            再调 post() 必然抛 "Only draft entries can be posted"。
            借贷平衡的校验在这里单独做，不能跟着丢掉。
            """
            nonlocal failed
            try:
                with db.session.begin_nested():
                    entry = factory(source, user=current_user.username)
                    if not entry or not entry.lines:
                        return None
                    if not entry.is_balanced:
                        raise ValueError('分录借贷不平衡')
                    db.session.add(entry)
                # SAVEPOINT 释放时已 flush，这里 entry.id 才有值。
                # 返回 entry 而不是 True，是为了让费用单能回写 journal_entry_id。
                return entry
            except Exception as exc:
                failed += 1
                logger.warning(f'{label} 生成日记账失败: {exc}')
                return None

        # 处理已确认的 Invoice（排除 cancelled）
        invoices = ProjectInvoice.query.filter_by(status='confirmed').all()
        for invoice in invoices:
            existing = JournalEntry.query.filter_by(source_type='invoice', source_id=invoice.id).first()
            if existing:
                skipped += 1
                continue
            if build_and_add(JournalEntry.create_from_invoice, invoice,
                             f'Invoice {invoice.invoice_number}'):
                invoice_created += 1

        # 处理已确认的 Receipt
        receipts = ProjectReceipt.query.filter_by(status='confirmed').all()
        for receipt in receipts:
            existing = JournalEntry.query.filter_by(source_type='receipt', source_id=receipt.id).first()
            if existing:
                skipped += 1
                continue
            if build_and_add(JournalEntry.create_from_receipt, receipt,
                             f'Receipt {receipt.receipt_number}'):
                receipt_created += 1

        # 处理已付款的 EO
        eos = ProjectEO.query.filter_by(is_paid=True).all()
        for eo in eos:
            existing = JournalEntry.query.filter_by(source_type='eo', source_id=eo.id).first()
            if existing:
                skipped += 1
                continue
            if build_and_add(JournalEntry.create_from_eo, eo,
                             f'EO {eo.eo_number}'):
                eo_created += 1

        # 处理已确认/已付款的营业费用
        # 费用单原本不在批量生成范围内：它用 journal_entry_id 外键关联分录，
        # 和另外三种的 source_type+source_id 是两套机制，去重逻辑对不上。
        # 这里统一按 source_type+source_id 判重（可靠），顺带把外键回填。
        expenses = OperatingExpense.query.filter(
            OperatingExpense.status.in_(['confirmed', 'paid'])
        ).all()
        for expense in expenses:
            existing = JournalEntry.query.filter_by(
                source_type='operating_expense', source_id=expense.id).first()
            if existing:
                skipped += 1
                if expense.journal_entry_id != existing.id:
                    expense.journal_entry_id = existing.id   # 补上历史遗漏的外键
                continue
            entry = build_and_add(JournalEntry.create_from_operating_expense, expense,
                                  f'Expense {expense.expense_number}')
            if entry:
                expense.journal_entry_id = entry.id
                expense_created += 1

        db.session.commit()

        total_created = (invoice_created + receipt_created + eo_created
                         + expense_created)
        message = (f'Generated {total_created} journal entries '
                   f'(Invoice: {invoice_created}, Receipt: {receipt_created}, '
                   f'EO: {eo_created}, Expense: {expense_created}, '
                   f'Skipped: {skipped}, Failed: {failed})')

        return jsonify({'success': True, 'message': message})

    except Exception as e:
        db.session.rollback()
        logger.error(f"生成日记账失败: {str(e)}")
        return jsonify({'success': False, 'message': str(e)})


@ledger_blue.route('/migrate-invoice-status', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def migrate_invoice_status():
    """迁移旧发票状态到新格式（用于数据迁移）"""
    try:
        from App_new.business.projects.models.invoice import ProjectInvoice
        from sqlalchemy import text

        # 确保科目已初始化
        if ChartOfAccount.query.count() == 0:
            ChartOfAccount.init_default_accounts()

        # 使用原生SQL处理旧状态值
        updated_count = 0
        journal_created = 0

        # 查找需要迁移的发票（旧状态值）
        # 由于ORM可能无法查询旧的枚举值，使用原生SQL
        try:
            result = db.session.execute(text(
                "SELECT id, status FROM project_invoices WHERE status IN ('draft', 'sent', 'paid', 'partial_paid', 'overdue')"
            ))
            old_invoices = result.fetchall()

            for row in old_invoices:
                invoice_id, old_status = row[0], row[1]
                # 根据旧状态设置新状态
                if old_status in ['draft', 'sent', 'overdue']:
                    new_status = 'confirmed'
                    payment_status = 'unpaid'
                elif old_status == 'partial_paid':
                    new_status = 'confirmed'
                    payment_status = 'partial_paid'
                elif old_status == 'paid':
                    new_status = 'confirmed'
                    payment_status = 'paid'
                else:
                    continue

                db.session.execute(text(
                    "UPDATE project_invoices SET status = :new_status, payment_status = :payment_status WHERE id = :id"
                ), {'new_status': new_status, 'payment_status': payment_status, 'id': invoice_id})
                updated_count += 1

            db.session.commit()
        except Exception as e:
            logger.warning(f"迁移状态时出错: {str(e)}")

        # 为已确认的发票生成日记账
        invoices = ProjectInvoice.query.filter_by(status='confirmed').all()
        for invoice in invoices:
            existing = JournalEntry.query.filter_by(source_type='invoice', source_id=invoice.id).first()
            if not existing:
                try:
                    entry = JournalEntry.create_from_invoice(invoice, user=current_user.username)
                    if entry and entry.lines:
                        db.session.add(entry)
                        db.session.flush()
                        entry.post(user=current_user.username)
                        journal_created += 1
                except Exception as je:
                    logger.warning(f"Invoice {invoice.invoice_number} 日记账生成失败: {str(je)}")

        db.session.commit()

        message = f'已迁移 {updated_count} 张发票状态，生成 {journal_created} 条日记账'
        return jsonify({'success': True, 'message': message})

    except Exception as e:
        db.session.rollback()
        logger.error(f"迁移发票状态失败: {str(e)}")
        return jsonify({'success': False, 'message': str(e)})


# ==================== 日记账分录 ====================

@ledger_blue.route('/journal-entries')
@login_required
@staff_only
def journal_entries():
    """日记账分录列表"""
    page = request.args.get('page', 1, type=int)
    per_page = 50
    source_type = request.args.get('source_type', '').strip()
    status = request.args.get('status', '').strip()
    start_date = request.args.get('start_date', '').strip()
    end_date = request.args.get('end_date', '').strip()

    query = JournalEntry.query

    if source_type:
        query = query.filter_by(source_type=source_type)
    if status:
        query = query.filter_by(status=status)
    if start_date:
        query = query.filter(JournalEntry.entry_date >= datetime.strptime(start_date, '%Y-%m-%d').date())
    if end_date:
        query = query.filter(JournalEntry.entry_date <= datetime.strptime(end_date, '%Y-%m-%d').date())

    pagination = query.order_by(JournalEntry.entry_date.desc(), JournalEntry.id.desc()).paginate(
        page=page, per_page=per_page, error_out=False)

    entries = pagination.items

    return render_template('finance/ledger/journal_entries.html',
                           entries=entries,
                           pagination=pagination,
                           current_source_type=source_type,
                           current_status=status,
                           start_date=start_date,
                           end_date=end_date)


def _entry_source_url(entry):
    """分录来源单据的地址；单据已删除或编号对不上（id 被新单据复用）时返回 None"""
    from App_new.business.projects.models.eo import ProjectEO
    from App_new.business.projects.models.invoice import ProjectInvoice
    from App_new.business.projects.models.receipt import ProjectReceipt
    from App_new.finance.models.operating_expense import OperatingExpense

    number = (entry.source_number or '').removeprefix('REV-')
    if number.startswith('COMM-ACCRUAL-'):
        return url_for('ledger_routes.commission_accrual')
    sources = {
        'invoice': (ProjectInvoice, 'invoice_number', 'business_projects.project_invoice.invoice_detail', 'invoice_id'),
        'receipt': (ProjectReceipt, 'receipt_number', 'business_projects.project_receipt.receipt_detail', 'receipt_id'),
        'eo': (ProjectEO, 'eo_number', 'business_projects.project_eo.eo_detail', 'eo_id'),
        'operating_expense': (OperatingExpense, 'expense_number', 'ledger_routes.operating_expense_detail', 'expense_id'),
    }
    if entry.source_type not in sources or not entry.source_id:
        return None
    model, number_field, endpoint, arg = sources[entry.source_type]
    document = db.session.get(model, entry.source_id)
    if document is None or getattr(document, number_field) != number:
        return None
    return url_for(endpoint, **{arg: document.id})


def _entry_reversal_links(entry):
    """返回 (冲销本分录的分录, 本分录冲销的原分录)

    reversed_entry_id 一直没存上，只能靠冲销分录备注里写的原分录编号来找。
    """
    reversal = original = None
    if entry.status == 'reversed':
        reversal = JournalEntry.query.filter(
            JournalEntry.source_number.like('REV-%'),
            JournalEntry.remarks.contains(entry.entry_number, autoescape=True)
        ).order_by(JournalEntry.id.desc()).first()
    if (entry.source_number or '').startswith('REV-'):
        match = re.search(r'JE\d+', entry.remarks or '')
        if match:
            original = JournalEntry.query.filter_by(entry_number=match.group()).first()
    return reversal, original


@ledger_blue.route('/journal-entries/<int:entry_id>')
@login_required
@staff_only
def journal_entry_detail(entry_id):
    """日记账分录详情"""
    entry = JournalEntry.query.get_or_404(entry_id)
    reversal, original = _entry_reversal_links(entry)
    # 科目点进去看分录所在财年的分类账
    fy_start = fiscal_year_start(entry.entry_date)
    fy_end = fy_start.replace(year=fy_start.year + 1) - timedelta(days=1)
    return render_template('finance/ledger/journal_entry_detail.html', entry=entry,
                           source_url=_entry_source_url(entry), reversal=reversal, original=original,
                           ledger_urls={line.account_id: _account_ledger_url(line.account_id, fy_start, fy_end)
                                        for line in entry.lines},
                           today=date.today(), today_fy=fiscal_year_start(date.today()).year + 1,
                           entry_fy=fy_start.year + 1)


@ledger_blue.route('/journal-entries/add', methods=['GET', 'POST'])
@login_required
@staff_only
def journal_entry_add():
    """添加手工分录"""
    if request.method == 'POST':
        try:
            data = request.get_json()

            entry = JournalEntry(
                entry_number=JournalEntry._generate_entry_number(),
                entry_date=datetime.strptime(data.get('entry_date'), '%Y-%m-%d').date(),
                source_type='manual',
                description=data.get('description', '').strip(),
                currency=data.get('currency', 'SGD'),
                remarks=data.get('remarks', '').strip() or None,
                created_by=current_user.username if current_user else None
            )

            # 添加分录行
            lines_data = data.get('lines', [])
            for i, line_data in enumerate(lines_data, 1):
                line = JournalEntryLine(
                    line_no=i,
                    account_id=int(line_data.get('account_id')),
                    debit=Decimal(str(line_data.get('debit', 0))) if line_data.get('debit') else Decimal('0'),
                    credit=Decimal(str(line_data.get('credit', 0))) if line_data.get('credit') else Decimal('0'),
                    memo=line_data.get('memo', '').strip() or None
                )
                entry.lines.append(line)

            # 验证借贷平衡
            if not entry.is_balanced:
                return jsonify({'success': False, 'message': 'Debit and Credit must be balanced'})

            entry.total_amount = entry.total_debit
            # 自动过账
            entry.status = 'posted'
            entry.posted_at = datetime.utcnow()
            entry.posted_by = current_user.username if current_user else None

            db.session.add(entry)
            db.session.commit()

            return jsonify({'success': True, 'message': 'Journal entry created successfully', 'entry_id': entry.id})

        except Exception as e:
            db.session.rollback()
            logger.error(f"创建分录失败: {str(e)}")
            return jsonify({'success': False, 'message': str(e)})

    # 获取科目列表
    accounts = ChartOfAccount.query.filter_by(is_active=True, allow_manual_entry=True).order_by(ChartOfAccount.code).all()

    return render_template('finance/ledger/journal_entry_form.html',
                           form_title="Add Journal Entry",
                           accounts=accounts)


@ledger_blue.route('/journal-entries/<int:entry_id>/post', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def journal_entry_post(entry_id):
    """过账分录"""
    try:
        entry = JournalEntry.query.get_or_404(entry_id)
        entry.post(user=current_user.username if current_user else None)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Journal entry posted successfully'})
    except Exception as e:
        db.session.rollback()
        logger.error(f"过账失败: {str(e)}")
        return jsonify({'success': False, 'message': str(e)})


@ledger_blue.route('/journal-entries/<int:entry_id>/reverse', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def journal_entry_reverse(entry_id):
    """冲销分录"""
    try:
        entry = JournalEntry.query.get_or_404(entry_id)
        reverse_entry = entry.reverse(user=current_user.username if current_user else None)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Journal entry reversed successfully', 'reverse_entry_id': reverse_entry.id})
    except Exception as e:
        db.session.rollback()
        logger.error(f"冲销失败: {str(e)}")
        return jsonify({'success': False, 'message': str(e)})


# ==================== 财务报表 ====================

@ledger_blue.route('/reports/ledger')
@login_required
@staff_only
def report_ledger():
    """总账报表 (Ledger Listing)"""
    account_id = request.args.get('account_id', type=int)
    start_date = request.args.get('start_date', '').strip()
    end_date = request.args.get('end_date', '').strip()

    accounts = ChartOfAccount.query.filter_by(is_active=True).order_by(ChartOfAccount.code).all()

    ledger_data = []
    if account_id:
        account = ChartOfAccount.query.get(account_id)
        if account:
            # 查询该科目的所有分录行
            query = JournalEntryLine.query.join(JournalEntry).filter(
                JournalEntryLine.account_id == account_id,
                JournalEntry.status.in_(REPORT_ENTRY_STATUSES)
            )

            if start_date:
                query = query.filter(JournalEntry.entry_date >= datetime.strptime(start_date, '%Y-%m-%d').date())
            if end_date:
                query = query.filter(JournalEntry.entry_date <= datetime.strptime(end_date, '%Y-%m-%d').date())

            lines = query.order_by(JournalEntry.entry_date, JournalEntry.id).all()

            # 计算期初余额
            opening_balance = Decimal('0')
            if start_date:
                opening_query = db.session.query(
                    func.coalesce(func.sum(JournalEntryLine.debit), 0) - func.coalesce(func.sum(JournalEntryLine.credit), 0)
                ).join(JournalEntry).filter(
                    JournalEntryLine.account_id == account_id,
                    JournalEntry.status.in_(REPORT_ENTRY_STATUSES),
                    JournalEntry.entry_date < datetime.strptime(start_date, '%Y-%m-%d').date()
                )
                result = opening_query.scalar()
                opening_balance = Decimal(str(result)) if result else Decimal('0')

            # 余额按科目自己的方向显示：收入、负债等贷方科目，贷方余额为正
            sign = -1 if account.balance_direction == 'credit' else 1
            opening_balance = opening_balance * sign + 0  # 加 0 避免显示 -0.00

            # 构建总账数据
            running_balance = opening_balance
            for line in lines:
                running_balance += sign * ((line.debit or Decimal('0')) - (line.credit or Decimal('0')))
                ledger_data.append({
                    'date': line.entry.entry_date,
                    'entry_id': line.entry.id,
                    'entry_number': line.entry.entry_number,
                    'description': line.entry.description,
                    'memo': line.memo,
                    'debit': line.debit,
                    'credit': line.credit,
                    'balance': running_balance
                })

            return render_template('finance/ledger/report_ledger.html',
                                   accounts=accounts,
                                   selected_account=account,
                                   ledger_data=ledger_data,
                                   opening_balance=opening_balance,
                                   closing_balance=running_balance,
                                   total_debit=sum((x['debit'] or Decimal('0') for x in ledger_data), Decimal('0')),
                                   total_credit=sum((x['credit'] or Decimal('0') for x in ledger_data), Decimal('0')),
                                   company_name='JOYFUL ESCAPES PTE LTD',
                                   start_date=start_date,
                                   end_date=end_date)

    return render_template('finance/ledger/report_ledger.html',
                           accounts=accounts,
                           ledger_data=[],
                           start_date=start_date,
                           end_date=end_date)


@ledger_blue.route('/reports/trial-balance')
@login_required
@staff_only
def report_trial_balance():
    """试算平衡表 (Trial Balance Listing) - 三维度：期初、本期、本年至今"""
    # 获取日期参数
    start_date = request.args.get('start_date', '').strip()
    end_date = request.args.get('end_date', '').strip()

    # 默认日期范围（本月）
    if not start_date:
        start_date = date.today().replace(day=1).isoformat()
    if not end_date:
        end_date = date.today().isoformat()

    start_dt = datetime.strptime(start_date, '%Y-%m-%d').date()
    end_dt = datetime.strptime(end_date, '%Y-%m-%d').date()
    year_start_dt = fiscal_year_start(end_dt)

    # 获取所有活跃科目
    accounts = ChartOfAccount.query.filter_by(is_active=True).order_by(ChartOfAccount.code).all()

    # 构建试算平衡表数据
    trial_balance = []

    # 汇总数据
    totals = {
        'opening_debit': Decimal('0'),
        'opening_credit': Decimal('0'),
        'current_debit': Decimal('0'),
        'current_credit': Decimal('0'),
        'ytd_debit': Decimal('0'),
        'ytd_credit': Decimal('0')
    }

    for account in accounts:
        # 1. 期初余额 (Opening Balance) - start_date 之前的所有交易
        opening_query = db.session.query(
            func.coalesce(func.sum(JournalEntryLine.debit), 0).label('debit'),
            func.coalesce(func.sum(JournalEntryLine.credit), 0).label('credit')
        ).join(JournalEntry).filter(
            JournalEntryLine.account_id == account.id,
            JournalEntry.status.in_(REPORT_ENTRY_STATUSES),
            JournalEntry.entry_date < start_dt
        ).first()

        opening_debit = Decimal(str(opening_query.debit)) if opening_query else Decimal('0')
        opening_credit = Decimal(str(opening_query.credit)) if opening_query else Decimal('0')

        # 2. 本期发生额 (Current Period) - start_date 到 end_date 之间的交易
        current_query = db.session.query(
            func.coalesce(func.sum(JournalEntryLine.debit), 0).label('debit'),
            func.coalesce(func.sum(JournalEntryLine.credit), 0).label('credit')
        ).join(JournalEntry).filter(
            JournalEntryLine.account_id == account.id,
            JournalEntry.status.in_(REPORT_ENTRY_STATUSES),
            JournalEntry.entry_date >= start_dt,
            JournalEntry.entry_date <= end_dt
        ).first()

        current_debit = Decimal(str(current_query.debit)) if current_query else Decimal('0')
        current_credit = Decimal(str(current_query.credit)) if current_query else Decimal('0')

        # 3. 本年至今 (Year To Date) - 年初到 end_date 的所有交易
        ytd_query = db.session.query(
            func.coalesce(func.sum(JournalEntryLine.debit), 0).label('debit'),
            func.coalesce(func.sum(JournalEntryLine.credit), 0).label('credit')
        ).join(JournalEntry).filter(
            JournalEntryLine.account_id == account.id,
            JournalEntry.status.in_(REPORT_ENTRY_STATUSES),
            JournalEntry.entry_date >= year_start_dt,
            JournalEntry.entry_date <= end_dt
        ).first()

        ytd_debit = Decimal(str(ytd_query.debit)) if ytd_query else Decimal('0')
        ytd_credit = Decimal(str(ytd_query.credit)) if ytd_query else Decimal('0')

        # 只显示有数据的科目
        if (opening_debit > 0 or opening_credit > 0 or
            current_debit > 0 or current_credit > 0 or
            ytd_debit > 0 or ytd_credit > 0):

            trial_balance.append({
                'code': account.code,
                'name': account.name,
                'name_cn': account.name_cn,
                'account_type': account.account_type,
                'opening_debit': opening_debit,
                'opening_credit': opening_credit,
                'current_debit': current_debit,
                'current_credit': current_credit,
                'ytd_debit': ytd_debit,
                'ytd_credit': ytd_credit
            })

            # 累计汇总
            totals['opening_debit'] += opening_debit
            totals['opening_credit'] += opening_credit
            totals['current_debit'] += current_debit
            totals['current_credit'] += current_credit
            totals['ytd_debit'] += ytd_debit
            totals['ytd_credit'] += ytd_credit

    # 公司名称
    company_name = 'JOYFUL ESCAPES PTE LTD'

    return render_template('finance/ledger/report_trial_balance.html',
                           generated_at=datetime.now(),
                           trial_balance=trial_balance,
                           totals=totals,
                           company_name=company_name,
                           start_date=start_date,
                           end_date=end_date)


def _account_ledger_url(account_id, start, end):
    """某科目在指定期间的分类账地址"""
    return url_for('ledger_routes.report_ledger', account_id=account_id,
                   start_date=start.isoformat(), end_date=end.isoformat())


def _profit_loss_detail_link(item, start, end):
    """损益表科目点进去的业务明细页，返回 (地址, 提示文字)；没有专门页面的进分类账"""
    start_date, end_date = start.isoformat(), end.isoformat()
    code = item['code']
    if code == '4100':
        return url_for('business_projects.project_invoice.invoice_list',
                       start_date=start_date, end_date=end_date), '查看发票列表'
    if code == '5100':
        return url_for('business_projects.project_eo.eo_list',
                       date_from=start_date, date_to=end_date), '查看 EO 列表'
    if code == '4900':
        return url_for('ledger_routes.other_income_list',
                       start_date=start_date, end_date=end_date), '查看其他收入'
    if code == '6600':
        return url_for('ledger_routes.bank_charge_list',
                       start_date=start_date, end_date=end_date), '查看银行手续费'
    if code == '7000':
        # 计提页只显示上个财年，看别的期间时进分类账才对得上
        from App_new.finance.services.commission_accrual import last_fiscal_year
        if (start, end) == tuple(last_fiscal_year()):
            return url_for('ledger_routes.commission_accrual'), '查看年底提成计提'
    return _account_ledger_url(item['id'], start, end), '查看分类账'


def _balance_sheet_detail_link(item, year_start, as_of):
    """资产负债表科目点进去的业务页面，返回 (地址, 提示文字)；没有专门页面的进分类账

    业务页面显示的是现在的状态，不是截止日当天的，提示里要说明。
    """
    code = item['code']
    if code == '1100':
        return url_for('business_projects.project_invoice.invoice_list', payment_status='outstanding',
                       end_date=as_of.isoformat()), '查看截止日前开票、现在仍未结清的发票'
    if code == '1201':
        return url_for('business_projects.project_prepayment.list_prepayments'), '查看预付款记录（现在的余额）'
    if code == '2400':
        return url_for('ledger_routes.shareholder_loan_list'), '查看股东借款（现在的余额）'
    return _account_ledger_url(item['id'], year_start, as_of), '查看分类账'


@ledger_blue.route('/reports/profit-loss')
@login_required
@staff_only
def report_profit_loss():
    """损益表 (Profit and Loss) - 升级版

    分类结构:
    - REVENUE (收入): income类型科目, 代码以4开头
    - COST OF SALES (销售成本): expense类型科目, 代码以5开头
    - COSTS AND EXPENSES (费用): expense类型科目, 代码以6或7开头
    - TAXATION (税务): expense类型科目, 代码以8或9开头

    计算:
    - Gross Profit = Revenue - Cost of Sales
    - Nett/Profit Loss = Gross Profit - Costs and Expenses
    - Nett/Profit Loss After Taxation = Nett/Profit Loss - Taxation
    """
    start_date = request.args.get('start_date', date.today().replace(month=1, day=1).isoformat())
    end_date = request.args.get('end_date', date.today().isoformat())

    # 计算年初日期用于 Year To Date
    try:
        start_dt = datetime.strptime(start_date, '%Y-%m-%d').date()
        end_dt = datetime.strptime(end_date, '%Y-%m-%d').date()
        year_start = fiscal_year_start(end_dt)
    except (ValueError, TypeError):
        end_dt = date.today()
        start_dt = fiscal_year_start(end_dt)
        year_start = start_dt

    # 公司名称
    company_name = 'JOYFUL ESCAPES PTE LTD'

    def get_account_amounts(account_type, code_prefix, period_start, period_end):
        """查询指定类型和代码前缀的科目金额

        Args:
            account_type: 'income' 或 'expense'
            code_prefix: 代码前缀，如 '4', '5', ('6', '7')
            period_start: 期间开始日期
            period_end: 期间结束日期
        """
        # 构建代码过滤条件
        if isinstance(code_prefix, tuple):
            code_filter = db.or_(*[ChartOfAccount.code.like(f'{p}%') for p in code_prefix])
        else:
            code_filter = ChartOfAccount.code.like(f'{code_prefix}%')

        query = db.session.query(
            ChartOfAccount.id,
            ChartOfAccount.code,
            ChartOfAccount.name,
            ChartOfAccount.name_cn,
            ChartOfAccount.parent_id,
            ChartOfAccount.level,
            func.coalesce(func.sum(JournalEntryLine.debit), 0).label('debit'),
            func.coalesce(func.sum(JournalEntryLine.credit), 0).label('credit')
        ).outerjoin(
            JournalEntryLine, JournalEntryLine.account_id == ChartOfAccount.id
        ).outerjoin(
            JournalEntry, JournalEntryLine.entry_id == JournalEntry.id
        ).filter(
            ChartOfAccount.is_active == True,
            ChartOfAccount.account_type == account_type,
            code_filter
        ).filter(
            db.or_(
                JournalEntry.id.is_(None),
                db.and_(
                    JournalEntry.status.in_(REPORT_ENTRY_STATUSES),
                    JournalEntry.entry_date >= period_start,
                    JournalEntry.entry_date <= period_end
                )
            )
        ).group_by(ChartOfAccount.id).order_by(ChartOfAccount.code)

        return query.all()

    def process_accounts(data, is_income=True):
        """处理科目数据，计算金额并组织层级结构"""
        items = []
        total = Decimal('0')

        # 创建ID到数据的映射
        id_to_data = {}
        for row in data:
            if is_income:
                amount = Decimal(str(row.credit)) - Decimal(str(row.debit))
            else:
                amount = Decimal(str(row.debit)) - Decimal(str(row.credit))

            id_to_data[row.id] = {
                'id': row.id,
                'code': row.code,
                'name': row.name,
                'name_cn': row.name_cn,
                'parent_id': row.parent_id,
                'level': row.level,
                'amount': amount,
                'is_parent': False
            }

        # 标记有子科目的父科目
        for item_id, item in id_to_data.items():
            if item['parent_id'] and item['parent_id'] in id_to_data:
                id_to_data[item['parent_id']]['is_parent'] = True

        # 按代码排序并构建结果
        sorted_items = sorted(id_to_data.values(), key=lambda x: x['code'])

        for item in sorted_items:
            # 全部相加，不能跳过父科目。
            # 上面的查询是 group_by(科目id)，每个科目的 amount 只含它自己的分录、
            # 不含子科目汇总，所以直接全加才是正确总额。
            # 原来按"父科目金额=子科目之和"跳过父科目，但实际分录都记在 4100
            # (Sales Revenue) 和 5100 (Direct Costs) 这些中间层科目上，而它们恰好
            # 有子科目 —— 于是收入和销售成本的合计双双变成 0，净利润跟着全错。
            total += item['amount']

            # 这里全部返回。显示与否要看当期和年累计两列，而这个函数一次
            # 只处理一列，判断不了 —— 交给下面的 merge_periods。
            items.append(item)

        return items, total


    def merge_periods(items_current, items_ytd):
        """合并「当期 / 年累计」两列，并丢掉两列都为 0 的科目

        4000 营业收入、5000 营业成本这类一级科目本身不记账 —— 分录都落在
        4100/5100 等二级科目上 —— 所以恒为 0，列出来只是白占一行。

        但不能只看当期就丢：所选区间的起点晚于财年起点时（比如财年 9/1 起、
        区间选 3/1~8/31），某科目可能当期为 0 而年累计有数，那一行必须留着。
        所以要两列都为 0 才丢。

        合计不受影响 —— total 在 process_accounts 里就算完了，与显示无关。
        """
        ytd_map = {item['code']: item['amount'] for item in items_ytd}
        merged = []
        for item in items_current:
            ytd = ytd_map.get(item['code'], Decimal('0'))
            if item['amount'] == 0 and ytd == 0:
                continue
            detail_url, detail_label = _profit_loss_detail_link(item, start_dt, end_dt)
            merged.append({
                'code': item['code'],
                'name': item['name'],
                'name_cn': item['name_cn'],
                'level': item['level'],
                'is_parent': item['is_parent'],
                'current_period': item['amount'],
                'year_to_date': ytd,
                'detail_url': detail_url,
                'detail_label': detail_label,
                'ledger_url': _account_ledger_url(item['id'], start_dt, end_dt),
                'ledger_ytd_url': _account_ledger_url(item['id'], year_start, end_dt),
            })
        return merged

    # ============ REVENUE (收入) - 代码以4开头 ============
    revenue_current = get_account_amounts('income', '4', start_dt, end_dt)
    revenue_ytd = get_account_amounts('income', '4', year_start, end_dt)

    revenue_items_current, total_revenue_current = process_accounts(revenue_current, is_income=True)
    revenue_items_ytd, total_revenue_ytd = process_accounts(revenue_ytd, is_income=True)

    revenue_items = merge_periods(revenue_items_current, revenue_items_ytd)

    # ============ COST OF SALES (销售成本) - 代码以5开头 ============
    cos_current = get_account_amounts('expense', '5', start_dt, end_dt)
    cos_ytd = get_account_amounts('expense', '5', year_start, end_dt)

    cos_items_current, total_cos_current = process_accounts(cos_current, is_income=False)
    cos_items_ytd, total_cos_ytd = process_accounts(cos_ytd, is_income=False)

    cos_items = merge_periods(cos_items_current, cos_items_ytd)

    # ============ COSTS AND EXPENSES (费用) - 代码以6或7开头 ============
    expenses_current = get_account_amounts('expense', ('6', '7'), start_dt, end_dt)
    expenses_ytd = get_account_amounts('expense', ('6', '7'), year_start, end_dt)

    expenses_items_current, total_expenses_current = process_accounts(expenses_current, is_income=False)
    expenses_items_ytd, total_expenses_ytd = process_accounts(expenses_ytd, is_income=False)

    expenses_items = merge_periods(expenses_items_current, expenses_items_ytd)

    # ============ TAXATION (税务) - 代码以8或9开头 ============
    tax_current = get_account_amounts('expense', ('8', '9'), start_dt, end_dt)
    tax_ytd = get_account_amounts('expense', ('8', '9'), year_start, end_dt)

    tax_items_current, total_tax_current = process_accounts(tax_current, is_income=False)
    tax_items_ytd, total_tax_ytd = process_accounts(tax_ytd, is_income=False)

    tax_items = merge_periods(tax_items_current, tax_items_ytd)

    # ============ 计算各项汇总 ============
    # 毛利润 = 收入 - 销售成本
    gross_profit_current = total_revenue_current - total_cos_current
    gross_profit_ytd = total_revenue_ytd - total_cos_ytd

    # 净利润(税前) = 毛利润 - 费用
    net_profit_current = gross_profit_current - total_expenses_current
    net_profit_ytd = gross_profit_ytd - total_expenses_ytd

    # 税后净利润 = 净利润 - 税务
    net_profit_after_tax_current = net_profit_current - total_tax_current
    net_profit_after_tax_ytd = net_profit_ytd - total_tax_ytd

    return render_template('finance/ledger/report_profit_loss.html',
                           generated_at=datetime.now(),
                           company_name=company_name,
                           # Revenue
                           revenue_items=revenue_items,
                           total_revenue_current=total_revenue_current,
                           total_revenue_ytd=total_revenue_ytd,
                           # Cost of Sales
                           cos_items=cos_items,
                           total_cos_current=total_cos_current,
                           total_cos_ytd=total_cos_ytd,
                           # Gross Profit
                           gross_profit_current=gross_profit_current,
                           gross_profit_ytd=gross_profit_ytd,
                           # Costs and Expenses
                           expenses_items=expenses_items,
                           total_expenses_current=total_expenses_current,
                           total_expenses_ytd=total_expenses_ytd,
                           # Net Profit (before tax)
                           net_profit_current=net_profit_current,
                           net_profit_ytd=net_profit_ytd,
                           # Taxation
                           tax_items=tax_items,
                           total_tax_current=total_tax_current,
                           total_tax_ytd=total_tax_ytd,
                           # Net Profit After Tax
                           net_profit_after_tax_current=net_profit_after_tax_current,
                           net_profit_after_tax_ytd=net_profit_after_tax_ytd,
                           # Dates
                           start_date=start_date,
                           end_date=end_date)


@ledger_blue.route('/reports/balance-sheet')
@login_required
@staff_only
def report_balance_sheet():
    """资产负债表 (Balance Sheet) - 升级版

    结构:
    - ASSETS 资产
      - Current Assets 流动资产 (1xxx)
      - Total Current Assets
    - Total Assets

    - LIABILITIES AND CAPITAL 负债和资本
      - Current Liabilities 流动负债 (2xxx)
      - Total Current Liabilities
    - Total Liabilities

    - Capital 资本 (3xxx + Net Income)
      - Net Income 净利润
    - Total Capital

    - Total Liabilities Capital = Total Assets
    """
    as_of_date = request.args.get('as_of_date', date.today().isoformat())

    # 公司名称
    company_name = 'JOYFUL ESCAPES PTE LTD'

    try:
        as_of_dt = datetime.strptime(as_of_date, '%Y-%m-%d').date()
        year_start = fiscal_year_start(as_of_dt)
    except (ValueError, TypeError):
        as_of_dt = date.today()
        year_start = fiscal_year_start(as_of_dt)

    def get_account_balances(account_type, period_end, period_start=None):
        """查询指定类型科目的余额

        Args:
            account_type: 'asset', 'liability', 'equity'
            period_end: 期间结束日期
            period_start: 期间开始日期 (用于计算当期变动)
        """
        query = db.session.query(
            ChartOfAccount.id,
            ChartOfAccount.code,
            ChartOfAccount.name,
            ChartOfAccount.name_cn,
            ChartOfAccount.level,
            ChartOfAccount.parent_id,
            func.coalesce(func.sum(JournalEntryLine.debit), 0).label('debit'),
            func.coalesce(func.sum(JournalEntryLine.credit), 0).label('credit')
        ).outerjoin(
            JournalEntryLine, JournalEntryLine.account_id == ChartOfAccount.id
        ).outerjoin(
            JournalEntry, JournalEntryLine.entry_id == JournalEntry.id
        ).filter(
            ChartOfAccount.is_active == True,
            ChartOfAccount.account_type == account_type
        )

        # 根据是否有开始日期决定是期末余额还是当期变动
        if period_start:
            # 当期变动: 从 period_start 到 period_end
            query = query.filter(
                db.or_(
                    JournalEntry.id.is_(None),
                    db.and_(
                        JournalEntry.status.in_(REPORT_ENTRY_STATUSES),
                        JournalEntry.entry_date >= period_start,
                        JournalEntry.entry_date <= period_end
                    )
                )
            )
        else:
            # 期末余额: 从开始到 period_end
            query = query.filter(
                db.or_(
                    JournalEntry.id.is_(None),
                    db.and_(
                        JournalEntry.status.in_(REPORT_ENTRY_STATUSES),
                        JournalEntry.entry_date <= period_end
                    )
                )
            )

        return query.group_by(ChartOfAccount.id).order_by(ChartOfAccount.code).all()

    def process_balance_accounts(data, is_debit_normal=True):
        """处理资产负债表科目数据"""
        items = []
        total = Decimal('0')

        for row in data:
            if is_debit_normal:
                balance = Decimal(str(row.debit)) - Decimal(str(row.credit))
            else:
                balance = Decimal(str(row.credit)) - Decimal(str(row.debit))

            if balance != 0:
                items.append({
                    'id': row.id,
                    'code': row.code,
                    'name': row.name,
                    'name_cn': row.name_cn,
                    'level': row.level,
                    'amount': balance
                })
                total += balance

        return items, total

    def get_net_income(period_start, period_end):
        """计算净利润 (收入 - 费用)

        period_start 传 None 表示从开业累计——资产负债表必须用累计口径：
        资产那几行是从开业到截止日的余额，权益这边只算本财年的话，
        以前年度的留存收益就漏了，报表必然不平。
        """
        income_query = db.session.query(
            func.coalesce(func.sum(JournalEntryLine.credit - JournalEntryLine.debit), 0)
        ).join(JournalEntry).join(ChartOfAccount).filter(
            JournalEntry.status.in_(REPORT_ENTRY_STATUSES),
            ChartOfAccount.account_type == 'income',
            JournalEntry.entry_date <= period_end
        )

        expense_query = db.session.query(
            func.coalesce(func.sum(JournalEntryLine.debit - JournalEntryLine.credit), 0)
        ).join(JournalEntry).join(ChartOfAccount).filter(
            JournalEntry.status.in_(REPORT_ENTRY_STATUSES),
            ChartOfAccount.account_type == 'expense',
            JournalEntry.entry_date <= period_end
        )

        if period_start is not None:
            income_query = income_query.filter(JournalEntry.entry_date >= period_start)
            expense_query = expense_query.filter(JournalEntry.entry_date >= period_start)

        total_income = Decimal(str(income_query.scalar() or 0))
        total_expense = Decimal(str(expense_query.scalar() or 0))
        return total_income - total_expense

    # ============ ASSETS 资产 ============
    # Year To Date (从年初到截止日期的累计)
    asset_data_ytd = get_account_balances('asset', as_of_dt)
    asset_items_ytd, total_assets_ytd = process_balance_accounts(asset_data_ytd, is_debit_normal=True)

    # Current Period (当期变动 - 从年初到截止日期)
    # 对于资产负债表，Current Period 通常显示的是期末余额，Year To Date 也是期末余额
    # 但根据参考图片，两列数值不同，Current Period 可能是当月/当期变动
    # 这里我们按照参考图片理解：Current Period = 从某个起始点到截止日期的余额变动
    # 暂时用 as_of_date 当月的数据作为 Current Period
    current_month_start = as_of_dt.replace(day=1)
    asset_data_current = get_account_balances('asset', as_of_dt, current_month_start)
    asset_items_current, total_assets_current = process_balance_accounts(asset_data_current, is_debit_normal=True)

    # 合并数据
    asset_items = []
    ytd_map = {item['code']: item['amount'] for item in asset_items_ytd}
    current_map = {item['code']: item['amount'] for item in asset_items_current}
    all_codes = set(ytd_map.keys()) | set(current_map.keys())
    for code in sorted(all_codes):
        ytd_item = next((i for i in asset_items_ytd if i['code'] == code), None)
        if ytd_item:
            asset_items.append({
                'id': ytd_item['id'],
                'code': code,
                'name': ytd_item['name'],
                'name_cn': ytd_item['name_cn'],
                'level': ytd_item['level'],
                'current_period': current_map.get(code, Decimal('0')),
                'year_to_date': ytd_map.get(code, Decimal('0'))
            })

    # ============ LIABILITIES 负债 ============
    liability_data_ytd = get_account_balances('liability', as_of_dt)
    liability_items_ytd, total_liabilities_ytd = process_balance_accounts(liability_data_ytd, is_debit_normal=False)

    liability_data_current = get_account_balances('liability', as_of_dt, current_month_start)
    liability_items_current, total_liabilities_current = process_balance_accounts(liability_data_current, is_debit_normal=False)

    liability_items = []
    ytd_map = {item['code']: item['amount'] for item in liability_items_ytd}
    current_map = {item['code']: item['amount'] for item in liability_items_current}
    all_codes = set(ytd_map.keys()) | set(current_map.keys())
    for code in sorted(all_codes):
        ytd_item = next((i for i in liability_items_ytd if i['code'] == code), None)
        if ytd_item:
            liability_items.append({
                'id': ytd_item['id'],
                'code': code,
                'name': ytd_item['name'],
                'name_cn': ytd_item['name_cn'],
                'level': ytd_item['level'],
                'current_period': current_map.get(code, Decimal('0')),
                'year_to_date': ytd_map.get(code, Decimal('0'))
            })

    # ============ CAPITAL/EQUITY 资本/权益 ============
    equity_data_ytd = get_account_balances('equity', as_of_dt)
    equity_items_ytd, total_equity_ytd = process_balance_accounts(equity_data_ytd, is_debit_normal=False)

    equity_data_current = get_account_balances('equity', as_of_dt, current_month_start)
    equity_items_current, total_equity_current = process_balance_accounts(equity_data_current, is_debit_normal=False)

    capital_items = []
    ytd_map = {item['code']: item['amount'] for item in equity_items_ytd}
    current_map = {item['code']: item['amount'] for item in equity_items_current}
    all_codes = set(ytd_map.keys()) | set(current_map.keys())
    for code in sorted(all_codes):
        ytd_item = next((i for i in equity_items_ytd if i['code'] == code), None)
        if ytd_item:
            capital_items.append({
                'id': ytd_item['id'],
                'code': code,
                'name': ytd_item['name'],
                'name_cn': ytd_item['name_cn'],
                'level': ytd_item['level'],
                'current_period': current_map.get(code, Decimal('0')),
                'year_to_date': ytd_map.get(code, Decimal('0'))
            })

    # ============ NET INCOME 净利润 ============
    # 当期净利润 (当月)
    net_income_current = get_net_income(current_month_start, as_of_dt)
    # 本财年净利润 (财年初到截止日期)
    net_income_ytd = get_net_income(year_start, as_of_dt)
    # 以前年度留存收益 = 开业至今累计净利 - 本财年净利
    # 资产是累计余额，权益也必须累计，否则差额正好等于以前年度的利润
    retained_earnings = get_net_income(None, as_of_dt) - net_income_ytd

    # 把"留存收益"科目(3200)的余额并进这一行，不单独列。
    # 两者名字一样、含义也是一回事（都是以前年度累积的损益），分开列会出现
    # 两行 Retained Earnings，数字对但看的人会以为报表出错。
    retained_code = '3200'
    retained_current = Decimal('0')
    for item in list(capital_items):
        if item['code'] == retained_code:
            retained_earnings += item['year_to_date']
            retained_current += item['current_period']
            # 必须同时从权益合计里扣掉。total_equity_* 是在这之前算的，
            # 已经含了 3200；只往 retained_earnings 里加而不扣，它就被算两遍，
            # 资产负债表差额正好等于 3200 的余额。
            total_equity_ytd -= item['year_to_date']
            total_equity_current -= item['current_period']
            capital_items.remove(item)

    # 将净利润加入资本总计
    total_capital_current = total_equity_current + retained_current + net_income_current
    total_capital_ytd = total_equity_ytd + retained_earnings + net_income_ytd

    # ============ 汇总计算 ============
    # Total Liabilities + Capital
    total_liab_capital_current = total_liabilities_current + total_capital_current
    total_liab_capital_ytd = total_liabilities_ytd + total_capital_ytd

    # 重新计算资产总计 (使用YTD作为期末余额)
    # 资产期末余额应该等于负债+权益期末余额
    is_balanced = abs(total_assets_ytd - total_liab_capital_ytd) < Decimal('0.01')

    # 点科目进业务页面，点金额进分类账：当期看本月净额，年累计看期末余额
    for item in asset_items + liability_items + capital_items:
        item['detail_url'], item['detail_label'] = _balance_sheet_detail_link(item, year_start, as_of_dt)
        item['ledger_url'] = _account_ledger_url(item['id'], current_month_start, as_of_dt)
        item['ledger_ytd_url'] = _account_ledger_url(item['id'], year_start, as_of_dt)

    def profit_loss_url(period_start):
        return url_for('ledger_routes.report_profit_loss',
                       start_date=period_start.isoformat(), end_date=as_of_dt.isoformat())

    retained_account = ChartOfAccount.get_by_code(retained_code)

    return render_template('finance/ledger/report_balance_sheet.html',
                           net_income_current_url=profit_loss_url(current_month_start),
                           net_income_ytd_url=profit_loss_url(year_start),
                           retained_url=_account_ledger_url(retained_account.id, year_start, as_of_dt)
                           if retained_account else None,
                           generated_at=datetime.now(),
                           company_name=company_name,
                           # Assets
                           asset_items=asset_items,
                           total_assets_current=total_assets_current,
                           total_assets_ytd=total_assets_ytd,
                           # Liabilities
                           liability_items=liability_items,
                           total_liabilities_current=total_liabilities_current,
                           total_liabilities_ytd=total_liabilities_ytd,
                           # Capital
                           capital_items=capital_items,
                           total_equity_current=total_equity_current,
                           total_equity_ytd=total_equity_ytd,
                           # Net Income
                           net_income_current=net_income_current,
                           net_income_ytd=net_income_ytd,
                           retained_earnings=retained_earnings,
                           retained_current=retained_current,
                           # Total Capital
                           total_capital_current=total_capital_current,
                           total_capital_ytd=total_capital_ytd,
                           # Total Liabilities + Capital
                           total_liab_capital_current=total_liab_capital_current,
                           total_liab_capital_ytd=total_liab_capital_ytd,
                           # Balance check
                           is_balanced=is_balanced,
                           as_of_date=as_of_date)


@ledger_blue.route('/reports/general-journal')
@login_required
@staff_only
def report_general_journal():
    """普通日记账报表 (General Journal)"""
    start_date = request.args.get('start_date', date.today().replace(day=1).isoformat())
    end_date = request.args.get('end_date', date.today().isoformat())
    source_type = request.args.get('source_type', '').strip()

    query = JournalEntry.query.filter_by(status='posted')

    if start_date:
        query = query.filter(JournalEntry.entry_date >= datetime.strptime(start_date, '%Y-%m-%d').date())
    if end_date:
        query = query.filter(JournalEntry.entry_date <= datetime.strptime(end_date, '%Y-%m-%d').date())
    if source_type:
        query = query.filter_by(source_type=source_type)

    entries = query.order_by(JournalEntry.entry_date, JournalEntry.id).all()

    # 计算总额
    total_debit = sum(entry.total_debit for entry in entries)
    total_credit = sum(entry.total_credit for entry in entries)

    return render_template('finance/ledger/report_general_journal.html',
                           entries=entries,
                           total_debit=total_debit,
                           total_credit=total_credit,
                           start_date=start_date,
                           end_date=end_date,
                           current_source_type=source_type)


@ledger_blue.route('/reports/reconciliation-check')
@login_required
@staff_only
def reconciliation_check():
    """月度对账检查 —— 账面银行变动 vs 银行流水，逐月比对

    这页存在的理由：FY2026 账面银行和实际差了 35 万，能积累一整年，
    就是因为没有任何地方逐月核对。差异当月只有几万，一年后才发现就成了大工程。

    三块内容：
    1. 期末余额对比（账面 vs 银行对账单最后一笔的 balance）
    2. 逐月净变动对比，差异超阈值标红
    3. 待处理清单（有单据没分录 / 银行流水未匹配）
    """
    from App_new.finance.models.statement import BankTransaction
    from App_new.business.projects.models.invoice import ProjectInvoice
    from App_new.business.projects.models.receipt import ProjectReceipt
    from App_new.business.projects.models.eo import ProjectEO
    from App_new.finance.models.operating_expense import OperatingExpense

    end_date = request.args.get('end_date') or date.today().isoformat()
    try:
        end_dt = datetime.strptime(end_date, '%Y-%m-%d').date()
    except (ValueError, TypeError):
        end_dt = date.today()
    start_date = request.args.get('start_date') or fiscal_year_start(end_dt).isoformat()
    try:
        start_dt = datetime.strptime(start_date, '%Y-%m-%d').date()
    except (ValueError, TypeError):
        start_dt = fiscal_year_start(end_dt)

    bank_code = request.args.get('bank_code', '1002')
    try:
        threshold = Decimal(request.args.get('threshold', '1000'))
    except (InvalidOperation, TypeError):
        threshold = Decimal('1000')

    bank_account = ChartOfAccount.get_by_code(bank_code)

    # ---------- 逐月：账面银行变动 ----------
    book_rows = {}
    if bank_account:
        month_expr = func.date_format(JournalEntry.entry_date, '%Y-%m')
        for row in db.session.query(
            month_expr.label('m'),
            func.coalesce(func.sum(JournalEntryLine.debit), 0).label('inflow'),
            func.coalesce(func.sum(JournalEntryLine.credit), 0).label('outflow')
        ).join(JournalEntry, JournalEntryLine.entry_id == JournalEntry.id).filter(
            JournalEntryLine.account_id == bank_account.id,
            JournalEntry.status.in_(REPORT_ENTRY_STATUSES),
            JournalEntry.entry_date >= start_dt,
            JournalEntry.entry_date <= end_dt
        ).group_by('m').all():
            book_rows[row.m] = (Decimal(str(row.inflow)), Decimal(str(row.outflow)))

    # ---------- 逐月：银行流水变动 ----------
    bank_rows = {}
    month_expr = func.date_format(BankTransaction.transaction_date, '%Y-%m')
    for row in db.session.query(
        month_expr.label('m'),
        func.coalesce(func.sum(
            case((BankTransaction.transaction_type == 'credit', BankTransaction.amount), else_=0)), 0).label('inflow'),
        func.coalesce(func.sum(
            case((BankTransaction.transaction_type == 'debit', BankTransaction.amount), else_=0)), 0).label('outflow')
    ).filter(
        BankTransaction.transaction_date >= start_dt,
        BankTransaction.transaction_date <= end_dt
    ).group_by('m').all():
        bank_rows[row.m] = (Decimal(str(row.inflow)), Decimal(str(row.outflow)))

    months = sorted(set(book_rows) | set(bank_rows))
    rows, total_diff = [], Decimal('0')
    for m in months:
        b_in, b_out = book_rows.get(m, (Decimal('0'), Decimal('0')))
        k_in, k_out = bank_rows.get(m, (Decimal('0'), Decimal('0')))
        book_net, bank_net = b_in - b_out, k_in - k_out
        diff = bank_net - book_net
        total_diff += diff
        rows.append({
            'month': m,
            'book_in': b_in, 'book_out': b_out, 'book_net': book_net,
            'bank_in': k_in, 'bank_out': k_out, 'bank_net': bank_net,
            'diff': diff,
            'flagged': abs(diff) > threshold,
        })

    # ---------- 期末余额对比 ----------
    book_balance = Decimal('0')
    if bank_account:
        book_balance = Decimal(str(db.session.query(
            func.coalesce(func.sum(JournalEntryLine.debit - JournalEntryLine.credit), 0)
        ).join(JournalEntry, JournalEntryLine.entry_id == JournalEntry.id).filter(
            JournalEntryLine.account_id == bank_account.id,
            JournalEntry.status.in_(REPORT_ENTRY_STATUSES),
            JournalEntry.entry_date <= end_dt
        ).scalar() or 0))

    # 银行对账单余额：取截止日之前最后一笔带 balance 的流水
    last_txn = BankTransaction.query.filter(
        BankTransaction.transaction_date <= end_dt,
        BankTransaction.balance.isnot(None)
    ).order_by(BankTransaction.transaction_date.desc(),
               BankTransaction.id.desc()).first()
    bank_balance = Decimal(str(last_txn.balance)) if last_txn else None
    balance_diff = (bank_balance - book_balance) if bank_balance is not None else None

    # ---------- 待处理清单 ----------
    def _missing(model, source_type, extra_filter=None):
        """有单据但没生成分录的数量和金额"""
        sub = db.session.query(JournalEntry.source_id).filter(
            JournalEntry.source_type == source_type)
        q = model.query.filter(~model.id.in_(sub))
        if extra_filter is not None:
            q = q.filter(extra_filter)
        return q.count()

    # 统计口径必须和 create_from_* 的跳过条件一致：金额为 0 的单据生成不出
    # 有意义的分录（借 0 / 贷 0），代码本来就跳过。这里若照算，页面会永远显示
    # 一个处理不掉的待办数字，看的人很快就会习惯性无视——监控页就废了。
    pending = {
        'invoice': _missing(ProjectInvoice, 'invoice',
                            db.and_(ProjectInvoice.status == 'confirmed',
                                    ProjectInvoice.amount > 0)),
        'receipt': _missing(ProjectReceipt, 'receipt',
                            db.and_(ProjectReceipt.status == 'confirmed',
                                    ProjectReceipt.amount > 0)),
        'eo': _missing(ProjectEO, 'eo',
                       db.and_(ProjectEO.is_paid == True,
                               ProjectEO.pay_amount > 0)),
        'expense': _missing(OperatingExpense, 'operating_expense',
                            db.and_(OperatingExpense.status.in_(['confirmed', 'paid']),
                                    OperatingExpense.amount > 0)),
    }

    unmatched = db.session.query(
        func.count(BankTransaction.id),
        func.coalesce(func.sum(BankTransaction.amount), 0)
    ).filter(
        BankTransaction.reconciliation_status == 'unmatched',
        BankTransaction.transaction_date >= start_dt,
        BankTransaction.transaction_date <= end_dt
    ).first()

    return render_template('finance/ledger/reconciliation_check.html',
                           company_name='JOYFUL ESCAPES PTE LTD',
                           start_date=start_dt.isoformat(),
                           end_date=end_dt.isoformat(),
                           bank_code=bank_code,
                           bank_account=bank_account,
                           threshold=threshold,
                           rows=rows,
                           total_diff=total_diff,
                           book_balance=book_balance,
                           bank_balance=bank_balance,
                           balance_diff=balance_diff,
                           last_txn_date=last_txn.transaction_date if last_txn else None,
                           pending=pending,
                           pending_total=sum(pending.values()),
                           unmatched_count=unmatched[0] or 0,
                           unmatched_amount=Decimal(str(unmatched[1] or 0)))


@ledger_blue.route('/reports/general-ledger-listing')
@login_required
@staff_only
def report_general_ledger_listing():
    """General Ledger Listing 总账明细表 - 按账户分组显示所有交易"""
    start_date = request.args.get('start_date', '').strip()
    end_date = request.args.get('end_date', '').strip()

    # 默认日期范围（本月）
    if not start_date:
        start_date = date.today().replace(day=1).isoformat()
    if not end_date:
        end_date = date.today().isoformat()

    start_dt = datetime.strptime(start_date, '%Y-%m-%d').date()
    end_dt = datetime.strptime(end_date, '%Y-%m-%d').date()

    # 获取所有有交易的科目
    accounts_with_transactions = db.session.query(
        ChartOfAccount.id
    ).join(
        JournalEntryLine, JournalEntryLine.account_id == ChartOfAccount.id
    ).join(
        JournalEntry, JournalEntryLine.entry_id == JournalEntry.id
    ).filter(
        ChartOfAccount.is_active == True,
        JournalEntry.status.in_(REPORT_ENTRY_STATUSES)
    ).distinct().all()

    account_ids = [a.id for a in accounts_with_transactions]

    # 构建总账数据
    ledger_data = []

    for account in ChartOfAccount.query.filter(
        ChartOfAccount.id.in_(account_ids)
    ).order_by(ChartOfAccount.code).all():
        # 计算期初余额
        opening_query = db.session.query(
            func.coalesce(func.sum(JournalEntryLine.debit), 0).label('debit'),
            func.coalesce(func.sum(JournalEntryLine.credit), 0).label('credit')
        ).join(JournalEntry).filter(
            JournalEntryLine.account_id == account.id,
            JournalEntry.status.in_(REPORT_ENTRY_STATUSES),
            JournalEntry.entry_date < start_dt
        )
        opening_result = opening_query.first()
        opening_debit = Decimal(str(opening_result.debit)) if opening_result else Decimal('0')
        opening_credit = Decimal(str(opening_result.credit)) if opening_result else Decimal('0')

        # 根据账户余额方向计算期初余额
        if account.balance_direction == 'debit':
            opening_balance = opening_debit - opening_credit
        else:
            opening_balance = opening_credit - opening_debit

        # 查询本期交易
        lines_query = JournalEntryLine.query.join(JournalEntry).filter(
            JournalEntryLine.account_id == account.id,
            JournalEntry.status.in_(REPORT_ENTRY_STATUSES),
            JournalEntry.entry_date >= start_dt,
            JournalEntry.entry_date <= end_dt
        ).order_by(JournalEntry.entry_date, JournalEntry.id)

        lines = lines_query.all()

        if not lines and opening_balance == 0:
            continue  # 跳过无交易且期初为零的科目

        # 构建交易明细
        transactions = []
        running_balance = opening_balance
        period_debit = Decimal('0')
        period_credit = Decimal('0')

        for line in lines:
            debit = line.debit or Decimal('0')
            credit = line.credit or Decimal('0')
            period_debit += debit
            period_credit += credit

            # 计算余额
            if account.balance_direction == 'debit':
                running_balance += debit - credit
            else:
                running_balance += credit - debit

            # 获取关联信息
            entry = line.entry
            subsidiary_name = ''
            description1 = ''
            description2 = line.memo or ''

            # 根据来源类型获取更多信息
            if entry.source_type == 'invoice':
                from App_new.business.projects.models.invoice import ProjectInvoice
                invoice = ProjectInvoice.query.get(entry.source_id)
                if invoice:
                    # 优先使用 header.company，否则使用 customer_company
                    if invoice.header and invoice.header.company:
                        subsidiary_name = invoice.header.company.company_name
                    elif invoice.customer_company:
                        subsidiary_name = invoice.customer_company
                description1 = f'For Invoice No - {entry.source_number}'
            elif entry.source_type == 'receipt':
                from App_new.business.projects.models.receipt import ProjectReceipt
                receipt = ProjectReceipt.query.get(entry.source_id)
                if receipt:
                    # 优先使用 header.company，否则使用 payer_company
                    if receipt.header and receipt.header.company:
                        subsidiary_name = receipt.header.company.company_name
                    elif receipt.payer_company:
                        subsidiary_name = receipt.payer_company
                description1 = f'For Receipt No - {entry.source_number}'
            elif entry.source_type == 'eo':
                from App_new.business.projects.models.eo import ProjectEO
                eo = ProjectEO.query.get(entry.source_id)
                if eo and eo.ref and eo.ref.supplier:
                    subsidiary_name = getattr(eo.ref.supplier, 'name_en', None) or eo.ref.supplier.name
                description1 = f'For EO No - {entry.source_number}'
            else:
                description1 = entry.description or ''

            transactions.append({
                'date': entry.entry_date,
                'ref': entry.source_number or entry.entry_number,
                'jrnl_no': entry.entry_number,
                'entry_id': entry.id,  # 用于链接到日记账详情页
                'subsidiary_name': subsidiary_name,
                'description1': description1,
                'description2': description2,
                'fx_rate': 1.00,  # 暂时固定为1
                'debit': debit,
                'credit': credit,
                'balance': running_balance
            })

        # 计算期末余额
        ending_balance = running_balance

        # 计算本期变动
        if account.balance_direction == 'debit':
            period_change = period_debit - period_credit
        else:
            period_change = period_credit - period_debit

        ledger_data.append({
            'account': account,
            'opening_balance': opening_balance,
            'transactions': transactions,
            'trans_count': len(transactions),
            'period_debit': period_debit,
            'period_credit': period_credit,
            'period_change': period_change,
            'ending_balance': ending_balance
        })

    # 公司名称
    company_name = 'JOYFUL ESCAPES PTE LTD'

    return render_template('finance/ledger/report_general_ledger_listing.html',
                           generated_at=datetime.now(),
                           ledger_data=ledger_data,
                           company_name=company_name,
                           start_date=start_date,
                           end_date=end_date)


@ledger_blue.route('/reports/journal-entries')
@login_required
@staff_only
def report_journal_entries():
    """Journal Entry 报表 - 简洁格式"""
    start_date = request.args.get('start_date', date.today().replace(day=1).isoformat())
    end_date = request.args.get('end_date', date.today().isoformat())
    source_type = request.args.get('source_type', '').strip()

    query = JournalEntry.query.filter_by(status='posted')

    if start_date:
        query = query.filter(JournalEntry.entry_date >= datetime.strptime(start_date, '%Y-%m-%d').date())
    if end_date:
        query = query.filter(JournalEntry.entry_date <= datetime.strptime(end_date, '%Y-%m-%d').date())
    if source_type:
        query = query.filter_by(source_type=source_type)

    entries = query.order_by(JournalEntry.entry_date.desc(), JournalEntry.id.desc()).all()

    # 计算总额
    total_debit = sum(entry.total_debit for entry in entries)
    total_credit = sum(entry.total_credit for entry in entries)

    return render_template('finance/ledger/report_journal_entries.html',
                           entries=entries,
                           total_debit=total_debit,
                           total_credit=total_credit,
                           start_date=start_date,
                           end_date=end_date,
                           current_source_type=source_type)


# ==================== 运营费用 Operating Expense ====================

def _query_operating_expenses():
    """按请求参数查询运营费用，列表页与导出共用

    返回 (expenses, status, start_date, end_date)
    """
    from App_new.finance.models.operating_expense import OperatingExpense

    status = request.args.get('status', '').strip()
    start_date = request.args.get('start_date', '').strip()
    end_date = request.args.get('end_date', '').strip()

    query = OperatingExpense.query

    if status:
        query = query.filter_by(status=status)
    if start_date:
        query = query.filter(OperatingExpense.expense_date >= datetime.strptime(start_date, '%Y-%m-%d').date())
    if end_date:
        query = query.filter(OperatingExpense.expense_date <= datetime.strptime(end_date, '%Y-%m-%d').date())

    expenses = query.order_by(OperatingExpense.expense_date.desc(), OperatingExpense.id.desc()).all()
    return expenses, status, start_date, end_date


@ledger_blue.route('/operating-expenses')
@login_required
@staff_only
def operating_expense_list():
    """运营费用列表"""
    from App_new.finance.models.operating_expense import OperatingExpense

    expenses, status, start_date, end_date = _query_operating_expenses()

    # 统计
    stats = {
        'total': OperatingExpense.query.count(),
        'draft': OperatingExpense.query.filter_by(status='draft').count(),
        'confirmed': OperatingExpense.query.filter_by(status='confirmed').count(),
        'paid': OperatingExpense.query.filter_by(status='paid').count(),
    }

    # 获取费用科目列表（用于筛选）
    expense_accounts = ChartOfAccount.query.filter_by(
        account_type='expense', is_active=True
    ).order_by(ChartOfAccount.code).all()

    return render_template('finance/ledger/operating_expense_list.html',
                           expenses=expenses,
                           stats=stats,
                           expense_accounts=expense_accounts,
                           current_status=status,
                           start_date=start_date,
                           end_date=end_date)


@ledger_blue.route('/operating-expenses/export')
@login_required
@staff_only
def operating_expense_export():
    """导出运营费用 Excel - 与列表页筛选一致"""
    from App_new.utils.excel_export import send_table_as_excel

    expenses = _query_operating_expenses()[0]

    rows = []
    totals = {}  # 币种 -> 金额（已取消的费用不计入合计）
    for e in expenses:
        rows.append([
            e.expense_number,
            e.expense_date,
            e.cash_date if e.paid_total else None,
            e.expense_account.code if e.expense_account else '',
            e.expense_account.name if e.expense_account else '',
            e.description or '',
            e.payee_name or '',
            e.currency,
            float(e.amount or 0),
            float(e.paid_total),
            e.payment_method_display,
            f'{e.bank_account.code} {e.bank_account.name}' if e.bank_account else '',
            e.payment_reference or '',
            e.status_display,
            e.remarks or '',
        ])
        if e.status != 'cancelled':
            totals[e.currency] = totals.get(e.currency, 0) + (e.amount or 0)

    # 不同币种不能相加，按币种各出一行合计
    total_rows = [
        ['Total 合计', None, None, '', '', '不含已取消 Excl. cancelled', '', cur, float(amount), None, '', '', '', '', '']
        for cur, amount in sorted(totals.items())
    ]
    columns = [
        ('费用单号 Expense No.', 24, None),
        ('日期 Date', 13, 'yyyy-mm-dd'),
        ('付款日期 Paid Date', 20, 'yyyy-mm-dd'),
        ('科目代码 Code', 16, None),
        ('科目 Account', 30, None),
        ('描述 Description', 42, None),
        ('收款方 Payee', 26, None),
        ('币种 Currency', 14, None),
        ('金额 Amount', 15, '#,##0.00'),
        ('已付 Paid', 15, '#,##0.00'),
        ('付款方式 Method', 24, None),
        ('付款账户 Bank Account', 30, None),
        ('付款参考号 Reference', 24, None),
        ('状态 Status', 18, None),
        ('备注 Remarks', 40, None),
    ]
    return send_table_as_excel(
        f'Operating_Expenses_{datetime.now():%Y%m%d_%H%M%S}.xlsx',
        'Operating Expenses', columns, rows, total_rows)


@ledger_blue.route('/operating-expenses/add', methods=['GET', 'POST'])
@login_required
@staff_only
def operating_expense_add():
    """添加运营费用"""
    from App_new.finance.models.operating_expense import OperatingExpense

    if request.method == 'POST':
        data = request.get_json()

        try:
            # 生成编号
            expense_number = OperatingExpense.generate_expense_number()

            expense = OperatingExpense(
                expense_number=expense_number,
                expense_date=datetime.strptime(data['expense_date'], '%Y-%m-%d').date(),
                expense_account_id=int(data['expense_account_id']),
                amount=Decimal(str(data['amount'])),
                currency=data.get('currency', 'SGD'),
                payment_method=data.get('payment_method', 'bank_transfer'),
                bank_account_id=int(data['bank_account_id']) if data.get('bank_account_id') else None,
                payment_reference=data.get('payment_reference', ''),
                payee_name=data.get('payee_name', ''),
                payee_account=data.get('payee_account', ''),
                description=data['description'],
                remarks=data.get('remarks', ''),
                status='draft',
                created_by=current_user.email if current_user else 'system'
            )

            db.session.add(expense)
            db.session.commit()

            return jsonify({'success': True, 'message': '费用单创建成功', 'expense_id': expense.id})

        except Exception as e:
            db.session.rollback()
            logger.error(f"创建运营费用失败: {e}")
            return jsonify({'success': False, 'message': str(e)})

    # GET 请求 - 显示表单
    # 获取运营费用科目 (6xxx/7xxx) - 不包括项目成本科目 (5xxx)
    expense_accounts = ChartOfAccount.query.filter(
        ChartOfAccount.account_type == 'expense',
        ChartOfAccount.is_active == True,
        db.or_(ChartOfAccount.code.like('6%'), ChartOfAccount.code.like('7%'))  # 与损益表「费用」口径一致
    ).order_by(ChartOfAccount.code).all()

    # 获取银行/现金科目
    bank_accounts = ChartOfAccount.query.filter(
        ChartOfAccount.account_type == 'asset',
        ChartOfAccount.is_active == True,
        ChartOfAccount.code.like('1%')  # 资产类
    ).order_by(ChartOfAccount.code).all()

    return render_template('finance/ledger/operating_expense_form.html',
                           expense=None,
                           expense_accounts=expense_accounts,
                           bank_accounts=bank_accounts,
                           form_title='Add Operating Expense 添加运营费用',
                           today=date.today().isoformat())


@ledger_blue.route('/operating-expenses/<int:expense_id>')
@login_required
@staff_only
def operating_expense_detail(expense_id):
    """运营费用详情"""
    from App_new.finance.models.operating_expense import OperatingExpense

    expense = OperatingExpense.query.get_or_404(expense_id)
    from App_new.finance.services.expense_posting import get_payments
    return render_template('finance/ledger/operating_expense_detail.html', expense=expense,
                           payments=get_payments(expense))


@ledger_blue.route('/operating-expenses/<int:expense_id>/edit', methods=['GET', 'POST'])
@login_required
@staff_only
def operating_expense_edit(expense_id):
    """编辑运营费用"""
    from App_new.finance.models.operating_expense import OperatingExpense

    expense = OperatingExpense.query.get_or_404(expense_id)

    if expense.status not in ['draft']:
        flash('只能编辑草稿状态的费用单', 'warning')
        return redirect(url_for('ledger_routes.operating_expense_detail', expense_id=expense_id))

    if request.method == 'POST':
        data = request.get_json()

        try:
            expense.expense_date = datetime.strptime(data['expense_date'], '%Y-%m-%d').date()
            expense.expense_account_id = int(data['expense_account_id'])
            expense.amount = Decimal(str(data['amount']))
            expense.currency = data.get('currency', 'SGD')
            expense.payment_method = data.get('payment_method', 'bank_transfer')
            expense.bank_account_id = int(data['bank_account_id']) if data.get('bank_account_id') else None
            expense.payment_reference = data.get('payment_reference', '')
            expense.payee_name = data.get('payee_name', '')
            expense.payee_account = data.get('payee_account', '')
            expense.description = data['description']
            expense.remarks = data.get('remarks', '')

            db.session.commit()
            return jsonify({'success': True, 'message': '费用单更新成功'})

        except Exception as e:
            db.session.rollback()
            logger.error(f"更新运营费用失败: {e}")
            return jsonify({'success': False, 'message': str(e)})

    # GET 请求 - 获取运营费用科目 (6xxx/7xxx)
    expense_accounts = ChartOfAccount.query.filter(
        ChartOfAccount.account_type == 'expense',
        ChartOfAccount.is_active == True,
        db.or_(ChartOfAccount.code.like('6%'), ChartOfAccount.code.like('7%'))  # 与损益表「费用」口径一致
    ).order_by(ChartOfAccount.code).all()

    bank_accounts = ChartOfAccount.query.filter(
        ChartOfAccount.account_type == 'asset',
        ChartOfAccount.is_active == True,
        ChartOfAccount.code.like('1%')
    ).order_by(ChartOfAccount.code).all()

    return render_template('finance/ledger/operating_expense_form.html',
                           expense=expense,
                           expense_accounts=expense_accounts,
                           bank_accounts=bank_accounts,
                           form_title='Edit Operating Expense 编辑运营费用',
                           today=date.today().isoformat())


@ledger_blue.route('/operating-expenses/<int:expense_id>/confirm', methods=['POST'])
@login_required
@staff_only
@csrf.exempt
def operating_expense_confirm(expense_id):
    """确认草稿费用单并过账

    mode=unpaid 待支付（贷其他应付款）；mode=paid 已付款（贷银行，默认，兼容旧调用）
    """
    from App_new.finance.models.operating_expense import OperatingExpense
    from App_new.finance.services import expense_posting

    expense = OperatingExpense.query.get_or_404(expense_id)
    mode = (request.get_json(silent=True) or {}).get('mode', 'paid')
    user = current_user.email if current_user else 'system'

    try:
        if mode == 'unpaid':
            expense_posting.confirm_unpaid(expense, user)
            message = '费用单已设为待支付，费用已入账'
        elif mode == 'paid':
            expense_posting.confirm_paid(expense, user)
            message = '费用单已确认付款并生成日记账分录'
        else:
            raise ValueError(f'不支持的操作: {mode}')
        db.session.commit()
        return jsonify({'success': True, 'message': message})

    except Exception as e:
        db.session.rollback()
        logger.error(f"确认运营费用失败: {e}")
        return jsonify({'success': False, 'message': str(e)})


@ledger_blue.route('/operating-expenses/<int:expense_id>/pay', methods=['POST'])
@login_required
@staff_only
@csrf.exempt
def operating_expense_pay(expense_id):
    """待支付的费用单付款：借 其他应付款 / 贷 银行；amount 可只付一部分"""
    from App_new.finance.models.operating_expense import OperatingExpense
    from App_new.finance.services import expense_posting

    # 锁住这张单，避免连点两次重复付款
    expense = OperatingExpense.query.filter_by(id=expense_id).with_for_update().first_or_404()
    if expense.settlement_batch_id:
        return jsonify({'success': False, 'message': '该费用单由结算单生成，请到结算单页面点「标记公司已结算」'})

    try:
        data = request.get_json(silent=True) or {}
        raw = data.get('paid_date') or ''
        try:
            paid_date = datetime.strptime(raw, '%Y-%m-%d').date()
        except ValueError:
            raise ValueError('付款日期格式应为 YYYY-MM-DD')
        amount = None
        if data.get('amount') not in (None, ''):
            try:
                amount = Decimal(str(data['amount'])).quantize(Decimal('0.01'))
            except ArithmeticError:
                raise ValueError('付款金额格式不正确')
        expense_posting.pay(expense, paid_date, current_user.email if current_user else 'system', amount)
        db.session.commit()
        message = ('已付清并生成日记账分录' if expense.status == 'paid'
                   else f'已记录付款，还有 {expense.unpaid_amount:.2f} 未付')
        return jsonify({'success': True, 'message': message})
    except Exception as e:
        db.session.rollback()
        logger.error(f"运营费用付款失败: {e}")
        return jsonify({'success': False, 'message': str(e)})


@ledger_blue.route('/operating-expenses/<int:expense_id>/unpay', methods=['POST'])
@login_required
@staff_only
@csrf.exempt
def operating_expense_unpay(expense_id):
    """撤回费用单的全部付款，变回待支付"""
    from App_new.finance.models.operating_expense import OperatingExpense
    from App_new.finance.services import expense_posting

    expense = OperatingExpense.query.filter_by(id=expense_id).with_for_update().first_or_404()
    if expense.settlement_batch_id:
        return jsonify({'success': False, 'message': '该费用单由结算单生成，请到结算单页面撤回'})
    try:
        expense_posting.undo_pay(expense, current_user.email if current_user else 'system', '撤回付款')
        db.session.commit()
        return jsonify({'success': True, 'message': '付款已撤回，费用单变回待支付'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@ledger_blue.route('/operating-expenses/<int:expense_id>/cancel', methods=['POST'])
@login_required
@staff_only
@csrf.exempt
def operating_expense_cancel(expense_id):
    """取消运营费用"""
    from App_new.finance.models.operating_expense import OperatingExpense

    expense = OperatingExpense.query.get_or_404(expense_id)

    if expense.status == 'cancelled':
        return jsonify({'success': False, 'message': '费用单已取消'})

    if expense.settlement_batch_id:
        return jsonify({'success': False, 'message': '该费用单由结算单的提成发放生成，请到结算单页面操作'})

    try:
        # 已过账的要同时冲销分录，只改状态会让费用和银行一直多记
        from App_new.finance.services import expense_posting
        expense_posting.cancel(expense, current_user.email if current_user else 'system', '费用单取消')
        db.session.commit()
        return jsonify({'success': True, 'message': '费用单已取消'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


# ==================== 其他收入 ====================

def _query_other_incomes():
    """列表页与导出共用：按日期筛选"""
    from App_new.finance.models.other_income import OtherIncome

    start_date = request.args.get('start_date', '').strip()
    end_date = request.args.get('end_date', '').strip()
    query = OtherIncome.query
    if start_date:
        query = query.filter(OtherIncome.income_date >= datetime.strptime(start_date, '%Y-%m-%d').date())
    if end_date:
        query = query.filter(OtherIncome.income_date <= datetime.strptime(end_date, '%Y-%m-%d').date())
    return query.order_by(OtherIncome.income_date.desc(), OtherIncome.id.desc()).all(), start_date, end_date


@ledger_blue.route('/other-income')
@login_required
@staff_only
def other_income_list():
    """其他收入：银行返现、利息、佣金等和订单无关的收入"""
    from App_new.finance.services import other_income as service
    from App_new.finance.services.other_income_matching import linked_transactions

    incomes, start_date, end_date = _query_other_incomes()
    return render_template(
        'finance/ledger/other_income.html', incomes=incomes, start_date=start_date, end_date=end_date,
        total=sum((i.amount for i in incomes if i.status == 'posted'), Decimal('0')),
        income_accounts=service.account_options(service.INCOME_ACCOUNTS),
        bank_accounts=service.account_options(service.BANK_ACCOUNTS),
        linked=linked_transactions([i.id for i in incomes]),
        open_from=service.current_fiscal_year_start(), today=date.today())


@ledger_blue.route('/other-income/export')
@login_required
@staff_only
def other_income_export():
    """导出其他收入，与列表页筛选一致"""
    from App_new.utils.excel_export import send_table_as_excel

    incomes = _query_other_incomes()[0]
    rows = [[i.income_number, i.income_date, f'{i.income_account.code} {i.income_account.name}', i.description,
             i.payer_name or '', f'{i.bank_account.code} {i.bank_account.name}', float(i.amount), i.status_display,
             i.journal_entry.entry_number if i.journal_entry else ''] for i in incomes]
    total = sum((i.amount for i in incomes if i.status == 'posted'), Decimal('0'))
    columns = [('编号 No.', 20, None), ('到账日期 Date', 15, 'yyyy-mm-dd'), ('收入科目 Account', 26, None),
               ('描述 Description', 42, None), ('付款方 Payer', 24, None), ('到账账户 Bank', 22, None),
               ('金额 Amount (SGD)', 18, '#,##0.00'), ('状态 Status', 18, None), ('分录号 Entry', 20, None)]
    return send_table_as_excel(
        f'Other_Income_{datetime.now():%Y%m%d_%H%M%S}.xlsx', 'Other Income', columns, rows,
        [['合计 Total', None, '', '不含已作废 Excl. cancelled', '', '', float(total), '', '']])


def _entry_action(action):
    """其他收入、银行手续费共用：执行新增/修改/作废并统一处理提交和报错；action 返回提示文字"""
    from App_new.finance.services.other_income import DuplicateIncome

    try:
        message = action(current_user.email if current_user else 'system')
        db.session.commit()
        return jsonify({'success': True, 'message': message})
    except DuplicateIncome as e:
        db.session.rollback()
        return jsonify({'success': False, 'needs_confirm': True, 'message': str(e)})
    except ValueError as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)}), 400
    except Exception as e:
        db.session.rollback()
        logger.error(f'其他收入/手续费保存失败: {e}')
        return jsonify({'success': False, 'message': f'保存失败: {e}'}), 500


@ledger_blue.route('/other-income/add', methods=['POST'])
@login_required
@staff_only
def other_income_add():
    """新增其他收入，可一次多笔"""
    from App_new.finance.services import other_income as service

    data = request.get_json(silent=True) or {}

    def action(user):
        created = service.create(data.get('rows') or [], user, data.get('allow_duplicate') is True)
        return f'已入账 {len(created)} 笔，共 {sum(i.amount for i in created):.2f}'
    return _entry_action(action)


@ledger_blue.route('/other-income/link-bank', methods=['POST'])
@login_required
@staff_only
def other_income_link_bank():
    """把未关联的其他收入按同日期、同金额关联到银行流水"""
    from App_new.finance.services.other_income_matching import link_all

    def action(user):
        linked, skipped = link_all(user)
        message = f'已关联 {linked} 笔'
        if skipped:
            message += f'；{len(skipped)} 笔没有找到唯一对应的流水：{"、".join(skipped[:10])}'
        return message
    return _entry_action(action)


@ledger_blue.route('/other-income/<int:income_id>/edit', methods=['POST'])
@login_required
@staff_only
def other_income_edit(income_id):
    """修改其他收入：冲销原分录后重记"""
    from App_new.finance.services import other_income as service

    data = request.get_json(silent=True) or {}

    def action(user):
        row = (data.get('rows') or [{}])[0]
        income = service.update(income_id, row, user, data.get('allow_duplicate') is True)
        return f'{income.income_number} 已更新'
    return _entry_action(action)


@ledger_blue.route('/other-income/<int:income_id>/cancel', methods=['POST'])
@login_required
@staff_only
def other_income_cancel(income_id):
    """作废其他收入并冲销分录"""
    from App_new.finance.services import other_income as service

    return _entry_action(lambda user: f'{service.cancel(income_id, user).income_number} 已作废')


# ==================== 银行手续费 ====================

def _bank_charge_period():
    """筛选日期，没填或填错用本财年到今天"""
    def parse(name, default):
        try:
            return datetime.strptime(request.args.get(name, '').strip(), '%Y-%m-%d').date()
        except ValueError:
            return default
    return parse('start_date', fiscal_year_start(date.today())), parse('end_date', date.today())


@ledger_blue.route('/bank-charges')
@login_required
@staff_only
def bank_charge_list():
    """银行手续费：录入，并和银行流水、总账 6600 对比"""
    from App_new.finance.services import bank_charge

    start, end = _bank_charge_period()
    data = bank_charge.compare(start, end)
    return render_template(
        'finance/ledger/bank_charges.html', start_date=start.isoformat(), end_date=end.isoformat(),
        ledger_url=_account_ledger_url(data['account_id'], start, end),
        pending_count=bank_charge.pending_query().count(),
        open_from=bank_charge.current_fiscal_year_start(), today=date.today(), **data)


@ledger_blue.route('/bank-charges/export')
@login_required
@staff_only
def bank_charge_export():
    """导出银行手续费对比，与页面筛选一致"""
    from App_new.finance.services import bank_charge
    from App_new.utils.excel_export import send_table_as_excel

    data = bank_charge.compare(*_bank_charge_period())
    rows = []
    for r in data['rows']:
        t, e = r['transaction'], r['expense']
        active = e is not None and e.status in ('confirmed', 'paid')
        rows.append([r['date'], e.description if e else ' '.join((t.description or '').split()),
                     float(t.amount) if t else None, float(e.amount) if active else None,
                     e.expense_number if e else '', e.status_display if e else 'Not recorded 未单独录入',
                     e.journal_entry.entry_number if e and e.journal_entry else ''])
    for entry, amount in data['other_entries']:
        rows.append([entry.entry_date, entry.description or '', None, float(amount),
                     entry.source_number or '', 'Journal 手工分录', entry.entry_number])
    columns = [('日期 Date', 15, 'yyyy-mm-dd'), ('描述 Description', 48, None), ('银行流水 Bank (SGD)', 20, '#,##0.00'),
               ('总账 Ledger (SGD)', 20, '#,##0.00'), ('单号 No.', 22, None), ('状态 Status', 26, None),
               ('分录号 Entry', 20, None)]
    return send_table_as_excel(
        f'Bank_Charges_{datetime.now():%Y%m%d_%H%M%S}.xlsx', 'Bank Charges', columns, rows,
        [['合计 Total', '', float(data['bank_total']), float(data['ledger_total']), '', '', '']])


@ledger_blue.route('/bank-charges/add', methods=['POST'])
@login_required
@staff_only
def bank_charge_add():
    """录入手续费，可一次多笔"""
    from App_new.finance.services import bank_charge

    data = request.get_json(silent=True) or {}

    def action(user):
        created = bank_charge.create(data.get('rows') or [], user, data.get('allow_duplicate') is True)
        return f'已入账 {len(created)} 笔，共 {sum(e.amount for e in created):.2f}'
    return _entry_action(action)


@ledger_blue.route('/bank-charges/from-bank', methods=['POST'])
@login_required
@staff_only
def bank_charge_from_bank():
    """把还没入账的手续费流水入账并关联，录过的只关联"""
    from App_new.finance.services import bank_auto_entry, bank_charge

    return _entry_action(
        lambda user: bank_auto_entry.summary(bank_charge.record_all(user)) or '没有待入账的手续费流水')


@ledger_blue.route('/bank-charges/<int:expense_id>/edit', methods=['POST'])
@login_required
@staff_only
def bank_charge_edit(expense_id):
    """修改手续费：冲销原分录后重记"""
    from App_new.finance.services import bank_charge

    data = request.get_json(silent=True) or {}

    def action(user):
        row = (data.get('rows') or [{}])[0]
        return f"{bank_charge.update(expense_id, row, user, data.get('allow_duplicate') is True).expense_number} 已更新"
    return _entry_action(action)


@ledger_blue.route('/bank-charges/<int:expense_id>/cancel', methods=['POST'])
@login_required
@staff_only
def bank_charge_cancel(expense_id):
    """作废手续费并冲销分录"""
    from App_new.finance.services import bank_charge

    return _entry_action(lambda user: f'{bank_charge.cancel(expense_id, user).expense_number} 已作废')


# ==================== 年底提成计提 ====================

@ledger_blue.route('/commission-accrual')
@login_required
@staff_only
def commission_accrual():
    """年底提成计提：记账前是预览，记账后显示当时存下的明细"""
    from App_new.finance.models.commission_accrual import CommissionAccrual
    from App_new.finance.services import commission_accrual as service

    start, end = service.last_fiscal_year()
    accrual = service.get_active_accrual(end)
    preview = None if accrual else service.build_preview(start, end)
    history = CommissionAccrual.query.order_by(CommissionAccrual.id.desc()).limit(20).all()
    return render_template('finance/ledger/commission_accrual.html',
                           start=start, end=end, accrual=accrual, preview=preview, history=history,
                           people=service.summarize_staff(preview['rows']) if preview else [])


@ledger_blue.route('/commission-accrual/export')
@login_required
@staff_only
def commission_accrual_export():
    """导出计提明细：传 id 导出已记账的，不传导出当前预览"""
    from App_new.finance.models.commission_accrual import CommissionAccrual
    from App_new.finance.services import commission_accrual as service
    from App_new.utils.excel_export import send_table_as_excel

    accrual_id = request.args.get('id', type=int)
    if accrual_id:
        accrual = CommissionAccrual.query.get_or_404(accrual_id)
        year, label = accrual.year_end.year, 'Posted' if accrual.status == 'posted' else 'Cancelled'
        rows = [[x.hid, x.order_type, x.basis, float(x.year_share), x.staff_name, x.account_code,
                 float(x.amount), ''] for x in accrual.lines]
    else:
        start, end = service.last_fiscal_year()
        year, label = end.year, 'Preview'
        rows = [[r['hid'], r['order_type'], r['basis'], float(r['share']), s['name'], '',
                 float(s['amount']), '；'.join(r['notes'])]
                for r in service.build_preview(start, end)['rows'] for s in r['staff']]
    columns = [
        ('项目 HID', 12, None), ('订单类型 Type', 18, None), ('依据 Basis', 12, None),
        ('本财年比例 FY Share', 20, '0.00%'), ('员工 Staff', 22, None), ('科目 Account', 14, None),
        ('计提金额 Accrual (SGD)', 22, '#,##0.00'), ('备注 Notes', 50, None),
    ]
    return send_table_as_excel(
        f'Commission_Accrual_FY{year}_{label}_{datetime.now():%Y%m%d}.xlsx', f'FY{year}', columns, rows,
        [['合计 Total', '', '', None, '', '', round(sum(r[6] for r in rows), 2), '']])


@ledger_blue.route('/commission-accrual/post', methods=['POST'])
@login_required
@staff_only
def commission_accrual_post():
    """确认计提并记账"""
    from App_new.finance.services import commission_accrual as service

    data = request.get_json(silent=True) or {}
    try:
        try:
            excluded = [int(x) for x in data.get('excluded') or []]
            expected = Decimal(str(data.get('expected_total'))).quantize(Decimal('0.01'))
        except (TypeError, ValueError, ArithmeticError):
            raise ValueError('参数不正确，请刷新页面重试')
        accrual = service.post_accrual(excluded, data.get('accounts') or {}, expected,
                                       current_user.email if current_user else 'system')
        db.session.commit()
        return jsonify({'success': True, 'message': f'已计提 {accrual.total_amount:.2f}，并在次日自动冲回'})
    except ValueError as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)}), 400
    except Exception as e:
        db.session.rollback()
        logger.error(f"提成计提失败: {e}")
        return jsonify({'success': False, 'message': f'计提失败: {e}'}), 500


@ledger_blue.route('/commission-accrual/<int:accrual_id>/cancel', methods=['POST'])
@login_required
@staff_only
def commission_accrual_cancel(accrual_id):
    """撤回计提"""
    from App_new.finance.services import commission_accrual as service

    try:
        service.cancel_accrual(accrual_id, current_user.email if current_user else 'system')
        db.session.commit()
        return jsonify({'success': True, 'message': '计提已撤回，两笔分录都已冲销'})
    except ValueError as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)}), 400
    except Exception as e:
        db.session.rollback()
        logger.error(f"撤回提成计提失败: {e}")
        return jsonify({'success': False, 'message': f'撤回失败: {e}'}), 500


# ==================== 发票付款状态同步 ====================

@ledger_blue.route('/sync-invoice-payment-status', methods=['GET', 'POST'])
@login_required
@staff_only
@csrf.exempt
def sync_invoice_payment_status():
    """
    同步发票付款状态
    GET: 预览需要更新的发票
    POST: 执行更新
    """
    import json
    from App_new.business.projects.models.invoice import ProjectInvoice
    from App_new.business.projects.models.receipt import ProjectReceipt, ReceiptInvoiceAllocation

    def get_ref_total_received(ref_id, header_id):
        """获取REF的实际已收款总额"""
        ref_receipts = ProjectReceipt.query.filter_by(ref_id=ref_id, status='confirmed').all()
        total_received = sum(float(r.amount) for r in ref_receipts)

        project_receipts = ProjectReceipt.query.filter_by(header_id=header_id, ref_id=None, status='confirmed').all()
        for project_receipt in project_receipts:
            if project_receipt.extra_info:
                try:
                    distribution_info = json.loads(project_receipt.extra_info)
                    if 'distribution' in distribution_info:
                        for dist in distribution_info['distribution']:
                            if dist.get('ref_id') == ref_id:
                                total_received += dist.get('amount', 0)
                except (json.JSONDecodeError, KeyError, TypeError):
                    pass
        return total_received

    def get_invoice_received_from_refs(invoice):
        """根据发票关联的REF计算已收款金额"""
        if not invoice.ref_ids:
            return 0
        try:
            ref_id_list = json.loads(invoice.ref_ids)
        except (json.JSONDecodeError, TypeError):
            return 0
        if not ref_id_list:
            return 0

        total_received = 0
        for ref_id in ref_id_list:
            # 确保 ref_id 是整数类型
            ref_id_int = int(ref_id) if ref_id else None
            if ref_id_int:
                ref_received = get_ref_total_received(ref_id_int, invoice.header_id)
                total_received += ref_received
        return total_received

    def get_invoice_direct_receipts(invoice_id):
        """获取直接关联到发票的收款总额"""
        result = db.session.query(func.sum(ProjectReceipt.amount)).filter(
            ProjectReceipt.invoice_id == invoice_id,
            ProjectReceipt.status == 'confirmed'
        ).scalar()
        return float(result) if result else 0

    def get_invoice_allocated_receipts(invoice_id):
        """获取通过分配表关联到发票的收款总额"""
        result = db.session.query(func.sum(ReceiptInvoiceAllocation.allocated_amount)).filter(
            ReceiptInvoiceAllocation.invoice_id == invoice_id
        ).join(
            ProjectReceipt, ReceiptInvoiceAllocation.receipt_id == ProjectReceipt.id
        ).filter(
            ProjectReceipt.status == 'confirmed'
        ).scalar()
        return float(result) if result else 0

    def calculate_invoice_paid_amount(invoice):
        """计算发票的实际已付金额"""
        direct_amount = get_invoice_direct_receipts(invoice.id)
        allocated_amount = get_invoice_allocated_receipts(invoice.id)
        ref_amount = get_invoice_received_from_refs(invoice)

        if direct_amount > 0 or allocated_amount > 0:
            return max(direct_amount, allocated_amount)
        else:
            return ref_amount

    def determine_payment_status(amount, paid_amount):
        """根据金额确定付款状态"""
        if amount <= 0:
            return 'paid'
        if paid_amount >= amount:
            return 'paid'
        elif paid_amount > 0:
            return 'partial_paid'
        else:
            return 'unpaid'

    try:
        # 获取所有未取消的发票
        invoices = ProjectInvoice.query.filter(
            ProjectInvoice.status != 'cancelled'
        ).order_by(ProjectInvoice.id).all()

        need_update = []
        for invoice in invoices:
            calculated_paid = calculate_invoice_paid_amount(invoice)
            calculated_status = determine_payment_status(
                float(invoice.amount or 0),
                calculated_paid
            )

            current_paid = float(invoice.paid_amount or 0)
            current_status = invoice.payment_status

            need_paid_update = abs(calculated_paid - current_paid) > 0.01
            need_status_update = calculated_status != current_status

            if need_paid_update or need_status_update:
                need_update.append({
                    'id': invoice.id,
                    'invoice_number': invoice.invoice_number,
                    'header_id': invoice.header_id,
                    'amount': float(invoice.amount or 0),
                    'current_paid': current_paid,
                    'calculated_paid': calculated_paid,
                    'current_status': current_status,
                    'calculated_status': calculated_status
                })

        if request.method == 'POST':
            # 执行更新
            updated_count = 0
            for item in need_update:
                invoice = ProjectInvoice.query.get(item['id'])
                if invoice:
                    invoice.paid_amount = item['calculated_paid']
                    invoice.payment_status = item['calculated_status']
                    updated_count += 1

            db.session.commit()

            return jsonify({
                'success': True,
                'message': f'成功更新 {updated_count} 张发票',
                'updated_count': updated_count
            })
        else:
            # GET: 预览模式
            # 统计信息
            status_stats = db.session.query(
                ProjectInvoice.payment_status,
                func.count(ProjectInvoice.id),
                func.sum(ProjectInvoice.amount),
                func.sum(ProjectInvoice.paid_amount)
            ).filter(
                ProjectInvoice.status != 'cancelled'
            ).group_by(ProjectInvoice.payment_status).all()

            stats = []
            for status, count, amount, paid in status_stats:
                stats.append({
                    'status': status,
                    'count': count,
                    'amount': float(amount or 0),
                    'paid': float(paid or 0)
                })

            return jsonify({
                'success': True,
                'total_invoices': len(invoices),
                'need_update_count': len(need_update),
                'need_update': need_update,
                'current_stats': stats
            })

    except Exception as e:
        db.session.rollback()
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)})


# ==================== 股东借款管理 ====================

def _post_loan_journal_entry(loan):
    """为借款生成并过账日记账分录：借 银行 / 贷 股东借款(2400)

    返回 (entry, error_message)。error_message 非空表示科目缺失。
    """
    loan_account = ChartOfAccount.query.filter_by(code='2400').first()
    bank_account = ChartOfAccount.query.get(loan.bank_account_id)
    if not loan_account:
        return None, '股东借款科目(2400)不存在'
    if not bank_account:
        return None, '银行账户不存在'

    amount = Decimal(str(loan.amount))
    entry = JournalEntry(
        entry_number=JournalEntry._generate_entry_number(),
        entry_date=loan.loan_date,
        source_type='manual',
        description=loan.description or f'股东借款 {loan.loan_number}',
        currency='SGD',
        remarks=loan.remarks or None,
        created_by=current_user.username if current_user else None
    )
    entry.lines.append(JournalEntryLine(
        line_no=1, account_id=bank_account.id,
        debit=amount, credit=Decimal('0'), memo='收到股东借款'
    ))
    entry.lines.append(JournalEntryLine(
        line_no=2, account_id=loan_account.id,
        debit=Decimal('0'), credit=amount, memo='应付股东款'
    ))
    entry.total_amount = amount
    entry.status = 'posted'
    entry.posted_at = datetime.utcnow()
    entry.posted_by = current_user.username if current_user else None
    db.session.add(entry)
    db.session.flush()
    return entry, None


def _post_repayment_journal_entry(repayment, loan_numbers):
    """为还款生成并过账日记账分录：借 股东借款(2400) / 贷 银行

    返回 (entry, error_message)。
    """
    loan_account = ChartOfAccount.query.filter_by(code='2400').first()
    bank_account = ChartOfAccount.query.get(repayment.bank_account_id)
    if not loan_account:
        return None, '股东借款科目(2400)不存在'
    if not bank_account:
        return None, '银行账户不存在'

    total_amount = Decimal(str(repayment.total_amount))
    entry = JournalEntry(
        entry_number=JournalEntry._generate_entry_number(),
        entry_date=repayment.repayment_date,
        source_type='manual',
        description=repayment.description or f'归还股东借款 {repayment.repayment_number}',
        currency='SGD',
        remarks=f'归还借款: {loan_numbers}' + (f'\n{repayment.remarks}' if repayment.remarks else ''),
        created_by=current_user.username if current_user else None
    )
    entry.lines.append(JournalEntryLine(
        line_no=1, account_id=loan_account.id,
        debit=total_amount, credit=Decimal('0'),
        memo=f'归还股东借款: {loan_numbers}'
    ))
    entry.lines.append(JournalEntryLine(
        line_no=2, account_id=bank_account.id,
        debit=Decimal('0'), credit=total_amount, memo='银行付款'
    ))
    entry.total_amount = total_amount
    entry.status = 'posted'
    entry.posted_at = datetime.utcnow()
    entry.posted_by = current_user.username if current_user else None
    db.session.add(entry)
    db.session.flush()
    return entry, None


def _apply_repayment_to_loans(repayment):
    """把还款明细扣减到各笔借款上（过账时调用）

    过账前需重新校验：草稿创建之后，可能已有别的还款先行过账占用了额度。
    返回 error_message 或 None。
    """
    for detail in repayment.details:
        loan = detail.loan
        if loan.status not in ('active', 'partial'):
            return f'借款 {loan.loan_number} 当前状态为「{loan.status_display}」，无法归还'
        if Decimal(str(detail.amount)) > Decimal(str(loan.remaining_amount)):
            return f'借款 {loan.loan_number} 的归还金额超过剩余金额（剩余 {loan.remaining_amount:.2f}）'

    for detail in repayment.details:
        loan = detail.loan
        loan.repaid_amount = Decimal(str(loan.repaid_amount or 0)) + detail.amount
        loan.update_status()
    return None


@ledger_blue.route('/shareholder-loan')
@login_required
@staff_only
def shareholder_loan_list():
    """股东借款管理页面"""
    # 获取股东借款科目
    loan_account = ChartOfAccount.query.filter_by(code='2400').first()

    if not loan_account:
        flash('股东借款科目(2400)不存在，请先添加', 'warning')
        return redirect(url_for('ledger_routes.chart_of_accounts'))

    # 查询所有借款记录
    loans = ShareholderLoan.query.filter(
        ShareholderLoan.status != 'cancelled'
    ).order_by(ShareholderLoan.loan_date.desc(), ShareholderLoan.id.desc()).all()

    # 查询所有还款记录
    repayments = ShareholderLoanRepayment.query.filter(
        ShareholderLoanRepayment.status != 'cancelled'
    ).order_by(ShareholderLoanRepayment.repayment_date.desc(), ShareholderLoanRepayment.id.desc()).all()

    # 计算当前余额（从shareholder_loans表直接计算）
    # 草稿未过账、已冲销已反向分录，两者都不计入余额
    _balance_filter = ShareholderLoan.status.notin_(['cancelled', 'draft'])

    total_borrowed = db.session.query(
        func.coalesce(func.sum(ShareholderLoan.amount), 0)
    ).filter(_balance_filter).scalar()

    total_repaid = db.session.query(
        func.coalesce(func.sum(ShareholderLoan.repaid_amount), 0)
    ).filter(_balance_filter).scalar()

    current_balance = float(total_borrowed or 0) - float(total_repaid or 0)

    # 获取待还款的借款列表（用于还款表单）
    pending_loans = ShareholderLoan.query.filter(
        ShareholderLoan.status.in_(['active', 'partial'])
    ).order_by(ShareholderLoan.loan_date).all()

    # 获取银行账户列表（用于表单）
    bank_accounts = ChartOfAccount.query.filter(
        ChartOfAccount.code.like('100%'),
        ChartOfAccount.is_active == True
    ).order_by(ChartOfAccount.code).all()

    return render_template('finance/ledger/shareholder_loan.html',
                           loan_account=loan_account,
                           loans=loans,
                           repayments=repayments,
                           pending_loans=pending_loans,
                           current_balance=current_balance,
                           bank_accounts=bank_accounts,
                           today=date.today().isoformat())


@ledger_blue.route('/shareholder-loan/borrow', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def shareholder_loan_borrow():
    """添加股东借款

    confirm=True（默认）：立即过账，状态 active
    confirm=False：仅存草稿，不生成分录，不计入余额
    """
    try:
        data = request.get_json()
        amount = Decimal(str(data.get('amount', 0)))
        loan_date = datetime.strptime(data.get('loan_date'), '%Y-%m-%d').date()
        bank_account_id = int(data.get('bank_account_id'))
        description = data.get('description', '').strip()
        remarks = data.get('remarks', '').strip()
        confirm = data.get('confirm', True)

        if amount <= 0:
            return jsonify({'success': False, 'message': '金额必须大于0'})

        # 获取科目
        loan_account = ChartOfAccount.query.filter_by(code='2400').first()
        bank_account = ChartOfAccount.query.get(bank_account_id)

        if not loan_account:
            return jsonify({'success': False, 'message': '股东借款科目(2400)不存在'})
        if not bank_account:
            return jsonify({'success': False, 'message': '银行账户不存在'})

        # 生成借款编号
        loan_number = ShareholderLoan.generate_loan_number()

        # 创建借款记录（草稿不生成分录）
        loan = ShareholderLoan(
            loan_number=loan_number,
            amount=amount,
            loan_date=loan_date,
            description=description or None,
            remarks=remarks or None,
            bank_account_id=bank_account_id,
            status='active' if confirm else 'draft',
            created_by=current_user.username if current_user else None
        )
        db.session.add(loan)
        db.session.flush()

        if confirm:
            entry, err = _post_loan_journal_entry(loan)
            if err:
                db.session.rollback()
                return jsonify({'success': False, 'message': err})
            loan.journal_entry_id = entry.id

        db.session.commit()

        action = '已确认并过账' if confirm else '已存为草稿'
        return jsonify({
            'success': True,
            'message': f'股东借款 {loan_number} {action}，金额 {amount} SGD',
            'loan_id': loan.id,
            'loan_number': loan_number
        })

    except Exception as e:
        db.session.rollback()
        logger.error(f"股东借款操作失败: {str(e)}")
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)})


@ledger_blue.route('/shareholder-loan/repay', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def shareholder_loan_repay():
    """归还股东借款

    confirm=True（默认）：立即过账，扣减借款已还金额，状态 posted
    confirm=False：仅存草稿，不生成分录，不扣减借款已还金额
    """
    try:
        data = request.get_json()
        repayment_date = datetime.strptime(data.get('repayment_date'), '%Y-%m-%d').date()
        bank_account_id = int(data.get('bank_account_id'))
        description = data.get('description', '').strip()
        remarks = data.get('remarks', '').strip()
        confirm = data.get('confirm', True)
        # allocations: [{loan_id: 1, amount: 1000}, {loan_id: 2, amount: 500}]
        allocations = data.get('allocations', [])

        if not allocations:
            return jsonify({'success': False, 'message': '请选择要归还的借款'})

        # 验证并计算总金额
        total_amount = Decimal('0')
        loan_details = []
        for alloc in allocations:
            loan_id = int(alloc.get('loan_id'))
            alloc_amount = Decimal(str(alloc.get('amount', 0)))

            if alloc_amount <= 0:
                continue

            loan = ShareholderLoan.query.get(loan_id)
            if not loan:
                return jsonify({'success': False, 'message': f'借款记录 {loan_id} 不存在'})
            if loan.status not in ['active', 'partial']:
                return jsonify({'success': False, 'message': f'借款 {loan.loan_number} 状态不正确'})
            if alloc_amount > Decimal(str(loan.remaining_amount)):
                return jsonify({'success': False, 'message': f'借款 {loan.loan_number} 归还金额超过剩余金额'})

            loan_details.append({'loan': loan, 'amount': alloc_amount})
            total_amount += alloc_amount

        if total_amount <= 0:
            return jsonify({'success': False, 'message': '还款金额必须大于0'})

        # 获取科目
        loan_account = ChartOfAccount.query.filter_by(code='2400').first()
        bank_account = ChartOfAccount.query.get(bank_account_id)

        if not loan_account:
            return jsonify({'success': False, 'message': '股东借款科目(2400)不存在'})
        if not bank_account:
            return jsonify({'success': False, 'message': '银行账户不存在'})

        # 生成还款编号
        repayment_number = ShareholderLoanRepayment.generate_repayment_number()
        loan_numbers = ', '.join([d['loan'].loan_number for d in loan_details])

        # 创建还款记录（草稿不生成分录、不扣减借款）
        repayment = ShareholderLoanRepayment(
            repayment_number=repayment_number,
            total_amount=total_amount,
            repayment_date=repayment_date,
            description=description or None,
            remarks=remarks or None,
            bank_account_id=bank_account_id,
            status='posted' if confirm else 'draft',
            created_by=current_user.username if current_user else None
        )
        db.session.add(repayment)
        db.session.flush()

        # 创建还款明细
        for detail in loan_details:
            db.session.add(ShareholderLoanRepaymentDetail(
                repayment_id=repayment.id,
                loan_id=detail['loan'].id,
                amount=detail['amount']
            ))

        if confirm:
            db.session.flush()  # 让 repayment.details 可见
            err = _apply_repayment_to_loans(repayment)
            if err:
                db.session.rollback()
                return jsonify({'success': False, 'message': err})

            entry, err = _post_repayment_journal_entry(repayment, loan_numbers)
            if err:
                db.session.rollback()
                return jsonify({'success': False, 'message': err})
            repayment.journal_entry_id = entry.id

        db.session.commit()

        action = '已确认并过账' if confirm else '已存为草稿'
        return jsonify({
            'success': True,
            'message': f'还款 {repayment_number} {action}，金额 {total_amount} SGD',
            'repayment_id': repayment.id,
            'repayment_number': repayment_number
        })

    except Exception as e:
        db.session.rollback()
        logger.error(f"归还股东借款操作失败: {str(e)}")
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)})


@ledger_blue.route('/shareholder-loan/pending-loans')
@login_required
@staff_only
def shareholder_loan_pending():
    """获取待还款的借款列表"""
    loans = ShareholderLoan.query.filter(
        ShareholderLoan.status.in_(['active', 'partial'])
    ).order_by(ShareholderLoan.loan_date).all()

    return jsonify({
        'success': True,
        'loans': [{
            'id': loan.id,
            'loan_number': loan.loan_number,
            'amount': float(loan.amount),
            'repaid_amount': float(loan.repaid_amount or 0),
            'remaining_amount': loan.remaining_amount,
            'loan_date': loan.loan_date.isoformat(),
            'description': loan.description,
            'status': loan.status,
            'status_display': loan.status_display
        } for loan in loans]
    })


@ledger_blue.route('/shareholder-loan/balance')
@login_required
@staff_only
def shareholder_loan_balance():
    """获取股东借款余额"""
    loan_account = ChartOfAccount.query.filter_by(code='2400').first()

    if not loan_account:
        return jsonify({'success': False, 'message': '股东借款科目不存在', 'balance': 0})

    # 从借款记录表计算余额（草稿未过账、已冲销已反向，均不计入）
    _balance_filter = ShareholderLoan.status.notin_(['cancelled', 'draft'])

    total_borrowed = db.session.query(
        func.coalesce(func.sum(ShareholderLoan.amount), 0)
    ).filter(_balance_filter).scalar()

    total_repaid = db.session.query(
        func.coalesce(func.sum(ShareholderLoan.repaid_amount), 0)
    ).filter(_balance_filter).scalar()

    balance = float(total_borrowed or 0) - float(total_repaid or 0)

    return jsonify({
        'success': True,
        'balance': balance,
        'total_borrowed': float(total_borrowed or 0),
        'total_repaid': float(total_repaid or 0),
        'account_code': loan_account.code,
        'account_name': loan_account.name
    })


@ledger_blue.route('/shareholder-loan/cancel-loan/<int:loan_id>', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def shareholder_loan_cancel_loan(loan_id):
    """冲销借款记录（生成反向分录，原单保留）

    仅适用于已确认（已过账）的借款；草稿请用删除接口。
    """
    try:
        loan = ShareholderLoan.query.get(loan_id)
        if not loan:
            return jsonify({'success': False, 'message': '借款记录不存在'})

        if loan.status == 'draft':
            return jsonify({'success': False, 'message': '草稿借款请直接删除，无需冲销'})

        if loan.status == 'cancelled':
            return jsonify({'success': False, 'message': '该借款已冲销'})

        if float(loan.repaid_amount or 0) > 0:
            return jsonify({'success': False, 'message': '该借款已有还款记录，无法冲销'})

        # 冲销关联的会计分录
        if loan.journal_entry_id:
            entry = JournalEntry.query.get(loan.journal_entry_id)
            if entry and entry.status == 'posted':
                # 创建冲销分录
                reverse_entry = JournalEntry(
                    entry_number=JournalEntry._generate_entry_number(),
                    entry_date=date.today(),
                    source_type='manual',
                    description=f'作废借款 {loan.loan_number}',
                    currency=entry.currency,
                    remarks=f'作废借款记录 {loan.loan_number}',
                    created_by=current_user.username if current_user else None
                )

                for i, line in enumerate(entry.lines, 1):
                    reverse_line = JournalEntryLine(
                        line_no=i,
                        account_id=line.account_id,
                        debit=line.credit,
                        credit=line.debit,
                        memo=f'作废: {line.memo or ""}'
                    )
                    reverse_entry.lines.append(reverse_line)

                reverse_entry.total_amount = entry.total_amount
                reverse_entry.status = 'posted'
                reverse_entry.posted_at = datetime.utcnow()
                reverse_entry.posted_by = current_user.username if current_user else None

                entry.status = 'reversed'
                entry.remarks = (entry.remarks or '') + f' [已作废]'
                db.session.add(reverse_entry)

        # 标记借款为已冲销
        loan.status = 'cancelled'
        db.session.commit()

        return jsonify({
            'success': True,
            'message': f'借款 {loan.loan_number} 已冲销'
        })

    except Exception as e:
        db.session.rollback()
        logger.error(f"冲销借款失败: {str(e)}")
        return jsonify({'success': False, 'message': str(e)})


@ledger_blue.route('/shareholder-loan/cancel-repayment/<int:repayment_id>', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def shareholder_loan_cancel_repayment(repayment_id):
    """冲销还款记录（生成反向分录，恢复借款已还金额，原单保留）

    仅适用于已确认（已过账）的还款；草稿请用删除接口。
    """
    try:
        repayment = ShareholderLoanRepayment.query.get(repayment_id)
        if not repayment:
            return jsonify({'success': False, 'message': '还款记录不存在'})

        if repayment.status == 'draft':
            return jsonify({'success': False, 'message': '草稿还款请直接删除，无需冲销'})

        if repayment.status == 'cancelled':
            return jsonify({'success': False, 'message': '该还款已冲销'})

        # 恢复关联借款的已还金额
        for detail in repayment.details:
            loan = detail.loan
            loan.repaid_amount = Decimal(str(loan.repaid_amount or 0)) - detail.amount
            if loan.repaid_amount < 0:
                loan.repaid_amount = Decimal('0')
            loan.update_status()

        # 冲销关联的会计分录
        if repayment.journal_entry_id:
            entry = JournalEntry.query.get(repayment.journal_entry_id)
            if entry and entry.status == 'posted':
                reverse_entry = JournalEntry(
                    entry_number=JournalEntry._generate_entry_number(),
                    entry_date=date.today(),
                    source_type='manual',
                    description=f'作废还款 {repayment.repayment_number}',
                    currency=entry.currency,
                    remarks=f'作废还款记录 {repayment.repayment_number}',
                    created_by=current_user.username if current_user else None
                )

                for i, line in enumerate(entry.lines, 1):
                    reverse_line = JournalEntryLine(
                        line_no=i,
                        account_id=line.account_id,
                        debit=line.credit,
                        credit=line.debit,
                        memo=f'作废: {line.memo or ""}'
                    )
                    reverse_entry.lines.append(reverse_line)

                reverse_entry.total_amount = entry.total_amount
                reverse_entry.status = 'posted'
                reverse_entry.posted_at = datetime.utcnow()
                reverse_entry.posted_by = current_user.username if current_user else None

                entry.status = 'reversed'
                entry.remarks = (entry.remarks or '') + f' [已作废]'
                db.session.add(reverse_entry)

        # 标记还款为已冲销
        repayment.status = 'cancelled'
        db.session.commit()

        return jsonify({
            'success': True,
            'message': f'还款 {repayment.repayment_number} 已冲销'
        })

    except Exception as e:
        db.session.rollback()
        logger.error(f"冲销还款失败: {str(e)}")
        return jsonify({'success': False, 'message': str(e)})


@ledger_blue.route('/shareholder-loan/confirm-loan/<int:loan_id>', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def shareholder_loan_confirm_loan(loan_id):
    """确认草稿借款：生成并过账分录，状态 draft -> active"""
    try:
        loan = ShareholderLoan.query.get(loan_id)
        if not loan:
            return jsonify({'success': False, 'message': '借款记录不存在'})
        if loan.status != 'draft':
            return jsonify({'success': False, 'message': f'该借款状态为「{loan.status_display}」，只有草稿可以确认'})

        entry, err = _post_loan_journal_entry(loan)
        if err:
            db.session.rollback()
            return jsonify({'success': False, 'message': err})

        loan.journal_entry_id = entry.id
        loan.status = 'active'
        db.session.commit()

        return jsonify({
            'success': True,
            'message': f'借款 {loan.loan_number} 已确认并过账'
        })

    except Exception as e:
        db.session.rollback()
        logger.error(f"确认借款失败: {str(e)}")
        return jsonify({'success': False, 'message': str(e)})


@ledger_blue.route('/shareholder-loan/confirm-repayment/<int:repayment_id>', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def shareholder_loan_confirm_repayment(repayment_id):
    """确认草稿还款：扣减借款已还金额并过账分录，状态 draft -> posted"""
    try:
        repayment = ShareholderLoanRepayment.query.get(repayment_id)
        if not repayment:
            return jsonify({'success': False, 'message': '还款记录不存在'})
        if repayment.status != 'draft':
            return jsonify({'success': False, 'message': f'该还款状态为「{repayment.status_display}」，只有草稿可以确认'})

        # 草稿创建之后额度可能已被别的还款占用，过账前重新校验
        err = _apply_repayment_to_loans(repayment)
        if err:
            db.session.rollback()
            return jsonify({'success': False, 'message': err})

        loan_numbers = ', '.join(d.loan.loan_number for d in repayment.details)
        entry, err = _post_repayment_journal_entry(repayment, loan_numbers)
        if err:
            db.session.rollback()
            return jsonify({'success': False, 'message': err})

        repayment.journal_entry_id = entry.id
        repayment.status = 'posted'
        db.session.commit()

        return jsonify({
            'success': True,
            'message': f'还款 {repayment.repayment_number} 已确认并过账'
        })

    except Exception as e:
        db.session.rollback()
        logger.error(f"确认还款失败: {str(e)}")
        return jsonify({'success': False, 'message': str(e)})


@ledger_blue.route('/shareholder-loan/delete-loan/<int:loan_id>', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def shareholder_loan_delete_loan(loan_id):
    """删除草稿借款（未过账，无账务影响，直接删除）"""
    try:
        loan = ShareholderLoan.query.get(loan_id)
        if not loan:
            return jsonify({'success': False, 'message': '借款记录不存在'})
        if loan.status != 'draft':
            return jsonify({'success': False, 'message': '只有草稿借款可以删除，已确认的请用冲销'})

        # 防御：草稿不应被还款引用（pending_loans 已排除草稿）
        if loan.repayment_details.count() > 0:
            return jsonify({'success': False, 'message': '该借款已被还款记录引用，无法删除'})

        loan_number = loan.loan_number
        db.session.delete(loan)
        db.session.commit()

        return jsonify({'success': True, 'message': f'草稿借款 {loan_number} 已删除'})

    except Exception as e:
        db.session.rollback()
        logger.error(f"删除草稿借款失败: {str(e)}")
        return jsonify({'success': False, 'message': str(e)})


@ledger_blue.route('/shareholder-loan/delete-repayment/<int:repayment_id>', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def shareholder_loan_delete_repayment(repayment_id):
    """删除草稿还款（未过账，未扣减借款，直接删除）"""
    try:
        repayment = ShareholderLoanRepayment.query.get(repayment_id)
        if not repayment:
            return jsonify({'success': False, 'message': '还款记录不存在'})
        if repayment.status != 'draft':
            return jsonify({'success': False, 'message': '只有草稿还款可以删除，已确认的请用冲销'})

        repayment_number = repayment.repayment_number
        for detail in repayment.details.all():
            db.session.delete(detail)
        db.session.delete(repayment)
        db.session.commit()

        return jsonify({'success': True, 'message': f'草稿还款 {repayment_number} 已删除'})

    except Exception as e:
        db.session.rollback()
        logger.error(f"删除草稿还款失败: {str(e)}")
        return jsonify({'success': False, 'message': str(e)})


@ledger_blue.route('/shareholder-loan/<int:loan_id>')
@login_required
@staff_only
def shareholder_loan_detail(loan_id):
    """借款详情"""
    loan = ShareholderLoan.query.get_or_404(loan_id)

    # 获取还款明细（只算已过账的；草稿还款尚未扣减借款）
    repayment_details = ShareholderLoanRepaymentDetail.query.filter_by(
        loan_id=loan_id
    ).join(ShareholderLoanRepayment).filter(
        ShareholderLoanRepayment.status == 'posted'
    ).order_by(ShareholderLoanRepayment.repayment_date).all()

    return jsonify({
        'success': True,
        'loan': {
            'id': loan.id,
            'loan_number': loan.loan_number,
            'amount': float(loan.amount),
            'loan_date': loan.loan_date.isoformat(),
            'description': loan.description,
            'remarks': loan.remarks,
            'repaid_amount': float(loan.repaid_amount or 0),
            'remaining_amount': loan.remaining_amount,
            'status': loan.status,
            'status_display': loan.status_display,
            'journal_entry_id': loan.journal_entry_id,
            'bank_account': loan.bank_account.name if loan.bank_account else None
        },
        'repayments': [{
            'repayment_number': d.repayment.repayment_number,
            'repayment_date': d.repayment.repayment_date.isoformat(),
            'amount': float(d.amount)
        } for d in repayment_details]
    })


@ledger_blue.route('/shareholder-loan/repayment/<int:repayment_id>/print')
@login_required
@staff_only
def print_repayment_pdf(repayment_id):
    """打印还款凭证（HTML 打印页，样式对齐 Payment Voucher）"""
    repayment = ShareholderLoanRepayment.query.get_or_404(repayment_id)

    # 草稿尚未过账，不出具凭证
    if repayment.status == 'draft':
        flash('草稿还款尚未确认过账，无法打印凭证', 'warning')
        return redirect(url_for('ledger_routes.shareholder_loan_list'))

    # 还款合计（用于总额与金额大写）
    total_repay = sum(float(detail.amount) for detail in repayment.details)

    return render_template('finance/ledger/repayment_voucher.html',
                           repayment=repayment,
                           total_repay=total_repay)
