# -*- coding: utf-8 -*-
"""
项目管理REF路由模块
包含各种REF类型的创建、编辑、详情等功能
"""

from flask import Blueprint, render_template, request, redirect, url_for, jsonify, flash
from flask_login import login_required, current_user
from App_new.business.projects.models.project import ProjectHeader
from App_new.business.projects.models.ref import ProjectRef
from App_new.business.flight.models.flight import (
    ProjectFlightPassenger, ProjectFlightSegment, ProjectFlightPassengerSegment
)
from App_new.business.flight.models.models import AirportData
from App_new.exts import csrf, db
from App_new.business.projects.models.project import CustomerCompany
from App_new.business.projects.models.frequent_traveler import FrequentTraveler
from App_new.business.projects.models.ref_change_log import ProjectRefChangeLog
from App_new.business.visa.models.Visamodels import VisaCountries, VisaProject
from App_new.shared.models.business_types import BusinessType
from App_new.business.projects.forms.ref_forms import ProjectRefForm
from App_new.utils.decorators import staff_only, admin_only
from App_new.utils.permissions import can_access_project
from datetime import datetime
import traceback
import json
import re

project_ref = Blueprint('project_ref', __name__)


# 保留原 extra_info 结构不动（历史教训：VisaProject.visa_type 是具体签证产品名 eg '韩国单次签证'，
# REF.extra_info.visa_type 是粗粒度 enum eg 'TOURIST'，语义不同，不能合并）
_VISA_SHARED_EXTRA_KEYS = ()


def _normalize_country_for_display(raw_value, countries):
    """把 extra_info['country'] 的各种历史格式统一成 country_name_EN.upper()

    历史上 country 字段混用：
    - 英文 enum（'CHINA' / 'AUSTRALIA' / 'KOREA'）— 早期写死下拉值
    - 中文名（'中国' / '台湾' / '澳洲'）— 更早期或另一批数据
    - 短别名（'UK' / 'USA'）— 与 VisaCountries.country_name_EN 不一致
    - 'OTHER' — 兜底

    返回统一后的 uppercase EN 名（匹配模板 dropdown 的 value），便于回显选中。
    """
    if not raw_value:
        return ''
    v = str(raw_value).strip()
    legacy_aliases = {'UK': 'UNITED KINGDOM', 'USA': 'UNITED STATES'}
    if v in legacy_aliases:
        return legacy_aliases[v]
    cn_to_en_upper = {c.country_name_CN: c.country_name_EN.upper() for c in countries}
    if v in cn_to_en_upper:
        return cn_to_en_upper[v]
    # 已是 EN upper 或未知（如 'OTHER'）
    return v.upper() if v.isascii() else v


def _build_pax_names_display(pax_name_ids):
    """根据 ProjectMember ID 列表生成显示串，失败返回空串"""
    if not pax_name_ids:
        return ''
    try:
        from App_new.business.projects.models.project_member import ProjectMember
        pax_ids = [int(pid) for pid in pax_name_ids if pid]
        if not pax_ids:
            return ''
        members = ProjectMember.query.filter(ProjectMember.id.in_(pax_ids)).all()
        return ', '.join(
            f"{m.title} {m.member_name}" if m.title else m.member_name
            for m in members
        )
    except Exception:
        return ''


def _sync_visa_project_for_ref(ref):
    """同步签证 REF 关联的 VisaProject 的结构关联字段

    历史教训：这里**绝不能新建 VisaProject**。
    实际业务流程是「先在签证管理模块建签证项目 → 再建做账 HID/REF」，
    早期版本在保存签证 REF 时自动 create 一条 VisaProject，会在签证项目列表里
    生成重复的 `REF-xxx` 幽灵项目。REF 的业务字段全部保存在 extra_info 里
    （_VISA_SHARED_EXTRA_KEYS 为空，不再剔除任何键），不依赖 VisaProject 存在。

    规则：
    - 没有关联的 VisaProject → 什么都不做（由签证管理模块负责创建并关联）。
    - 已有关联 → 只同步 header_id，不覆盖任何业务字段
      （VisaProject.visa_type 是"韩国单次签证"这类具体产品名，与 REF 的粗粒度
       enum 'TOURIST' 语义不同；applicant_name / estimated_date 同理，
       由签证管理模块独立维护）。
    """
    visa_project = VisaProject.query.filter_by(ref_id=ref.id).first()
    if visa_project is not None and visa_project.header_id != ref.header_id:
        visa_project.header_id = ref.header_id
    return visa_project


def get_city_name_en(iata_code):
    """从机场IATA代码获取城市英文名"""
    if not iata_code:
        return iata_code

    iata_code = iata_code.upper().strip()
    airport = AirportData.query.filter_by(airport_IATA=iata_code).first()

    # 优先使用 city_name_en，回退到机场代码
    if airport and airport.city_name_en:
        return airport.city_name_en
    return iata_code

@project_ref.route('/general/create/<int:header_id>', methods=['GET', 'POST'])
@login_required
@staff_only
def create_ref(header_id):
    """创建REF"""
    try:
        header = ProjectHeader.query.get_or_404(header_id)
        
        # 员工等级权限检查
        if not can_access_project(header, current_user):
            flash('您没有权限访问此项目', 'error')
            return redirect(url_for('business_projects.list.list_projects'))
        
        # 检查是否有人员名单
        if header.members.count() == 0:
            flash('请先在人员名单中添加人员后再创建REF', 'warning')
            return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))
        
        form = ProjectRefForm()
        form.header_id.data = header_id
        
        if form.validate_on_submit():
            try:
                # 在应用上下文中生成REF编号
                ref_number = ProjectRef.generate_ref_number("")
                
                # 自动设置REF类型为"其他"（按code或name查找）
                other_business_type = BusinessType.query.filter_by(code='other').first()
                if not other_business_type:
                    other_business_type = BusinessType.query.filter_by(name='其他').first()
                if not other_business_type:
                    other_business_type = BusinessType(name='其他', code='other', name_en='Other', description='其他服务')
                    db.session.add(other_business_type)
                    db.session.flush()

                # 处理描述字段，如果 detailed_description 为空，使用 description
                description = form.description.data or '其他服务'
                detailed_description = form.detailed_description.data or description
                
                ref = ProjectRef(
                    header_id=header.id,
                    ref_number=ref_number,
                    description=description,
                    ref_type_id=other_business_type.id,  # 强制使用"其他"类型
                    detailed_description=detailed_description,
                    supplier_id=form.supplier_id.data if form.supplier_id.data and form.supplier_id.data != 0 else None,
                    selling_price=form.selling_price.data,
                    cost_price=form.cost_price.data,
                    currency='SGD',  # 强制使用新加坡元
                    remarks=form.remarks.data,
                    status='confirmed',  # 强制使用"处理中"
                    payment_status='unpaid'  # 强制使用"未支付"
                )
                db.session.add(ref)
                db.session.flush()  # 获取ref.id
                
                # 处理出行人信息
                if form.passenger_names.data:
                    from App_new.business.flight.models.flight import ProjectFlightPassenger
                    passenger_names = [name.strip() for name in form.passenger_names.data.split(',') if name.strip()]
                    for passenger_name in passenger_names:
                        passenger = ProjectFlightPassenger(
                            ref_id=ref.id,
                            name=passenger_name,
                            passenger_type='adult'  # 默认为成人
                        )
                        db.session.add(passenger)
                
                db.session.commit()
                return redirect(url_for('business_projects.detail.project_detail', project_id=header.id))
            except Exception as e:
                db.session.rollback()
                flash(f'创建失败：{str(e)}', 'error')
        elif form.errors:
            for field, errors in form.errors.items():
                for error in errors:
                    flash(f'{getattr(form, field).label.text}: {error}', 'error')
        
        # 预填充REF编号
        ref_number = ProjectRef.generate_ref_number("")
        form.ref_number.data = ref_number
        
        # 获取业务类型和供应商数据
        business_types = BusinessType.query.all()
        suppliers = CustomerCompany.query.filter(CustomerCompany.is_supplier == True).all()
        
        # 设置默认REF类型为"其他"（按code查找）
        other_business_type = BusinessType.query.filter_by(code='other').first()
        if other_business_type:
            form.ref_type_id.data = other_business_type.id
        
        return render_template('business/projects/project_ref/create_ref.html',
                           form=form, 
                           header=header, 
                           ref_number=ref_number,
                           business_types=business_types,
                           suppliers=suppliers,
                           is_create=True)
    except Exception as e:
        flash(f'页面加载失败：{str(e)}', 'error')
        return redirect(url_for('business_projects.list.list_projects'))


@project_ref.route('/general/detail/<int:ref_id>', methods=['GET'])
def ref_detail(ref_id):
    """REF详情页面 - 根据业务类型路由到不同详情页"""
    ref = ProjectRef.query.get_or_404(ref_id)

    # 根据业务类型ID路由到不同的详情页面
    # 获取业务类型名称
    business_type = BusinessType.query.get(ref.ref_type_id)
    ref_type_name = business_type.name if business_type else None

    if ref_type_name == '机票':
        return redirect(url_for('business_projects.project_ref.flight_ref_detail', ref_id=ref.id))
    elif ref_type_name == '酒店':
        return redirect(url_for('business_projects.project_ref.hotel_ref_detail', ref_id=ref.id))
    elif ref_type_name == '签证':
        return redirect(url_for('business_projects.project_ref.visa_ref_detail', ref_id=ref.id))
    elif ref_type_name == '旅游':
        return redirect(url_for('business_projects.project_ref.tour_ref_detail', ref_id=ref.id))
    elif ref_type_name == '保险':
        return redirect(url_for('business_projects.project_ref.insurance_ref_detail', ref_id=ref.id))
    elif ref_type_name == '交通':
        return redirect(url_for('business_projects.project_ref.transport_ref_detail', ref_id=ref.id))
    else:
        # 其他类型或未分类的REF使用通用详情页面
        return render_template(
            'business/projects/project_ref/ref_detail.html',
            ref=ref,
            ref_type_name=ref_type_name
        )


@project_ref.route('/flight/create/<int:header_id>', methods=['GET'])
@login_required
@staff_only
def create_flight_ref(header_id):
    """创建机票REF页面"""
    header = ProjectHeader.query.get_or_404(header_id)

    # 员工等级权限检查
    if not can_access_project(header, current_user):
        flash('您没有权限访问此项目', 'error')
        return redirect(url_for('business_projects.list.list_projects'))

    # 检查是否有人员名单
    if header.members.count() == 0:
        flash('请先在人员名单中添加人员后再创建REF', 'warning')
        return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))

    # 获取供应商数据
    suppliers = CustomerCompany.query.filter(CustomerCompany.is_supplier == True).all()
    # 动态获取供应商类型（从 BusinessType 表）
    supplier_types = [bt.code for bt in BusinessType.query.filter_by(is_active=True).order_by(BusinessType.sort_order).all()]

    return render_template('business/projects/project_ref/create_flight_ref.html',
                        header_id=header_id,
                        suppliers=suppliers,
                        supplier_types=supplier_types)


class FlightRefError(Exception):
    """机票REF落库时的已知业务校验错误（EO已付款 / 缺业务类型等）"""
    pass


# 重复建单判定窗口：同项目内同描述同售价的 REF，多久之内算重复
# 实测 agent 重跑流程的间隔在 40~95 秒，取 10 分钟留足余量；
# 正常业务里"同项目同航线同价"的两个 REF 在 10 分钟内出现的概率极低，
# 真需要（例如两位客人分开建单）可传 force=true 绕过。
_DUPLICATE_REF_WINDOW_MINUTES = 10


class DuplicateFlightRefError(FlightRefError):
    """疑似重复建单：同项目短时间内已有同描述同售价的 REF

    继承 FlightRefError，让表单入口的既有 except 分支直接把提示 flash 出来；
    JSON API 单独捕获它，返回已存在的 REF（success=true + duplicate=true），
    这样 agent 重跑时拿到的是「上次那一单」，而不是一个报错。
    """

    def __init__(self, existing_ref_id, ref_number, description):
        # 只存普通值：抛出前会 rollback，ORM 对象此时已过期，不能带着走
        self.existing_ref_id = existing_ref_id
        self.ref_number = ref_number
        super().__init__(
            '疑似重复建单：%s（%s）在 %s 分钟内已创建，本次未重复生成。'
            '确需再建一单请传 force=true'
            % (ref_number, description, _DUPLICATE_REF_WINDOW_MINUTES)
        )


def _as_bool_force(value):
    """force 标记：表单传字符串、JSON 传布尔，统一成 bool"""
    if isinstance(value, bool):
        return value
    return str(value or '').strip().lower() in ('1', 'true', 'yes', 'on')


def _find_duplicate_flight_ref(ref, header_id):
    """在同项目里找出与 ref 疑似重复的既有 REF，没有则返回 None

    判据：同 header + 同 description（航段自动生成，同航班必然相同）+ 同 selling_price
         + 未作废 + 创建时间在窗口内。description 为空不判重（判不了）。
    """
    from datetime import timedelta

    if not ref.description or ref.description == '机票订单':
        return None

    since = datetime.utcnow() - timedelta(minutes=_DUPLICATE_REF_WINDOW_MINUTES)
    query = ProjectRef.query.filter(
        ProjectRef.header_id == header_id,
        ProjectRef.id != ref.id,
        ProjectRef.description == ref.description,
        ProjectRef.status != 'cancelled',
        ProjectRef.created_at >= since,
    )
    if ref.selling_price is None:
        query = query.filter(ProjectRef.selling_price.is_(None))
    else:
        query = query.filter(ProjectRef.selling_price == ref.selling_price)

    return query.order_by(ProjectRef.id).first()


_SEG_FIELD_LABELS = [
    ('flight_number', '航班号'),
    ('departure_airport', '出发机场'),
    ('arrival_airport', '到达机场'),
    ('departure_time', '起飞时间'),
    ('arrival_time', '到达时间'),
    ('departure_terminal', '出发航站楼'),
    ('arrival_terminal', '到达航站楼'),
    ('cabin_code', '舱位'),
    ('airline_name', '航司'),
]
_PAX_FIELD_LABELS = [('pnr', 'PNR'), ('ticket_number', '票号'), ('baggage', '行李'), ('passport_number', '护照')]
_CELL_FIELD_LABELS = [('pnr', 'PNR'), ('ticket_number', '票号'), ('seat', '座位'), ('baggage', '行李')]


def _itinerary_snapshot(ref):
    """REF 行程相关信息快照（航段 + 乘客票务），用于仅改行程的前后对比与留档"""
    segments = ProjectFlightSegment.query.filter_by(ref_id=ref.id).order_by(ProjectFlightSegment.id).all()
    passengers = ProjectFlightPassenger.query.filter_by(ref_id=ref.id).order_by(ProjectFlightPassenger.id).all()
    seg_index = {seg.id: idx for idx, seg in enumerate(segments)}

    def _fmt_dt(dt):
        return dt.strftime('%Y-%m-%d %H:%M') if dt else ''

    seg_rows = [{
        'flight_number': seg.flight_number or '',
        'departure_airport': seg.departure_airport or '',
        'arrival_airport': seg.arrival_airport or '',
        'departure_time': _fmt_dt(seg.departure_time),
        'arrival_time': _fmt_dt(seg.arrival_time),
        'departure_terminal': seg.departure_terminal or '',
        'arrival_terminal': seg.arrival_terminal or '',
        'cabin_code': seg.cabin_code or '',
        'airline_name': seg.airline_name or '',
    } for seg in segments]

    pax_rows = []
    for pax in passengers:
        cells = [{} for _ in segments]
        for cell in ProjectFlightPassengerSegment.query.filter_by(passenger_id=pax.id).all():
            idx = seg_index.get(cell.segment_id)
            if idx is not None:
                cells[idx] = {k: (getattr(cell, k) or '') for k, _ in _CELL_FIELD_LABELS}
        row = {'name': pax.name or ''}
        row.update({k: (getattr(pax, k) or '') for k, _ in _PAX_FIELD_LABELS})
        row['cells'] = cells
        pax_rows.append(row)

    return {'segments': seg_rows, 'passengers': pax_rows}


def _itinerary_diff(before, after):
    """两份快照逐项对比，返回人看得懂的变更行：「航段1 起飞时间: A → B」"""
    lines = []

    def _show(v):
        return v if v else '(空)'

    def _seg_label(seg):
        return '%s %s-%s %s' % (seg.get('flight_number', ''), seg.get('departure_airport', ''),
                                seg.get('arrival_airport', ''), seg.get('departure_time', ''))

    old_segs, new_segs = before.get('segments', []), after.get('segments', [])
    for idx in range(max(len(old_segs), len(new_segs))):
        if idx >= len(new_segs):
            lines.append('删除航段%d: %s' % (idx + 1, _seg_label(old_segs[idx])))
        elif idx >= len(old_segs):
            lines.append('新增航段%d: %s' % (idx + 1, _seg_label(new_segs[idx])))
        else:
            for key, label in _SEG_FIELD_LABELS:
                old_v, new_v = old_segs[idx].get(key, ''), new_segs[idx].get(key, '')
                if old_v != new_v:
                    lines.append('航段%d %s: %s → %s' % (idx + 1, label, _show(old_v), _show(new_v)))

    old_pax, new_pax = before.get('passengers', []), after.get('passengers', [])
    for p_old, p_new in zip(old_pax, new_pax):
        name = p_new.get('name') or p_old.get('name') or '?'
        for key, label in _PAX_FIELD_LABELS:
            if p_old.get(key, '') != p_new.get(key, ''):
                lines.append('乘客 %s %s: %s → %s' % (name, label, _show(p_old.get(key)), _show(p_new.get(key))))
        old_cells, new_cells = p_old.get('cells', []), p_new.get('cells', [])
        # 只比两边都存在的航段；增删航段已在上面整段记录
        for idx in range(min(len(old_cells), len(new_cells))):
            for key, label in _CELL_FIELD_LABELS:
                old_v, new_v = old_cells[idx].get(key, ''), new_cells[idx].get(key, '')
                if old_v != new_v:
                    lines.append('乘客 %s 航段%d %s: %s → %s' % (name, idx + 1, label, _show(old_v), _show(new_v)))
        for idx in range(len(old_cells), len(new_cells)):
            filled = ['%s %s' % (label, new_cells[idx][key]) for key, label in _CELL_FIELD_LABELS
                      if new_cells[idx].get(key)]
            if filled:
                lines.append('乘客 %s 航段%d(新): %s' % (name, idx + 1, ', '.join(filled)))
    return lines


def _operator_display_name(user):
    """操作人显示名：profile 全名 → username"""
    try:
        profile = getattr(user, 'profile', None)
        if profile and hasattr(profile, 'get_full_name'):
            full = (profile.get_full_name() or '').strip()
            if full:
                return full
    except Exception:
        pass
    return getattr(user, 'username', None) or ''


def _persist_flight_ref(src, itinerary_only=False):
    """把机票REF数据（乘客+航段+描述+extra_info）落库，成功后 commit。

    itinerary_only=True：「仅改行程」模式，供 EO 已付款的 REF 在航班变动后重出行程单。
    只改航段与票务信息（PNR/票号/座位/行李/护照），乘客名单、价格、供应商、备注一律不动，
    预付账款不调整；保存时写一条 ProjectRefChangeLog。

    src 需支持 .get(key[, default]) / .getlist(key)，因此 request.form（表单提交）
    与 werkzeug MultiDict（JSON API）均可直接传入，两条入口复用同一套解析/落库逻辑。

    返回 (ref, header_id, prepayment_msg)。已知校验失败抛 FlightRefError；
    其他异常向上抛出，均已 rollback。不在此函数内 flash / redirect。
    """
    try:
        header_id = src.get('header_id')
        ref_id = src.get('ref_id')

        if itinerary_only and not ref_id:
            raise FlightRefError('仅改行程模式只能用于已有的REF')

        itinerary_before = None
        # 如果是编辑现有REF
        if ref_id:
            ref = ProjectRef.query.get_or_404(ref_id)

            if itinerary_only:
                # 仅改行程：先拍变更前快照，钱相关字段一个都不碰
                itinerary_before = _itinerary_snapshot(ref)
            elif ref.has_paid_eo():
                # 检查是否有已付款的EO
                raise FlightRefError('此REF的EO已付款，不能编辑（如航班变动，请用「仅改行程」保存）')

            # 记录旧的成本价格（用于调整预付账款）
            old_cost = ref.cost_price

            if not itinerary_only:
                # 更新REF基本信息
                ref.description = '机票订单'
                ref.detailed_description = '机票订单'
                ref.supplier_id = src.get('supplier_id') if src.get('supplier_id') and src.get(
                    'supplier_id') != '0' else None
                ref.remarks = src.get('remarks')
            # 状态和支付状态字段已从表单中移除，保持现有值不变
        else:
            # 创建新的REF
            header = ProjectHeader.query.get_or_404(header_id)
            ref_number = ProjectRef.generate_ref_number("")

            # 获取机票业务类型ID（按code查找，确保唯一性）
            flight_business_type = BusinessType.query.filter_by(code='airline').first()
            if not flight_business_type:
                raise FlightRefError('未找到机票业务类型（airline），请先创建')

            # 生成基于航段信息的名称
            ref = ProjectRef(
                header_id=header.id,
                ref_number=ref_number,
                description='机票订单',
                ref_type_id=flight_business_type.id,
                detailed_description='机票订单',
                supplier_id=src.get('supplier_id') if src.get('supplier_id') and src.get(
                    'supplier_id') != '0' else None,
                remarks=src.get('remarks'),
                status='confirmed',  # 默认设置为"处理中"
                payment_status='unpaid'  # 默认设置为"未付款"
            )
            db.session.add(ref)
            db.session.flush()  # 获取ref.id

        # 保存乘客信息
        passenger_names = src.getlist('passenger_name[]')
        passenger_types = src.getlist('passenger_type[]')
        selling_prices = src.getlist('selling_price[]')
        cost_prices = src.getlist('cost_price[]')
        # 票号/PNR/行李按乘客（来自「行程单补充」票务表，字段名 pax_*）
        ticket_numbers = src.getlist('pax_ticket_number[]')
        pnrs = src.getlist('pax_pnr[]')
        pax_baggages = src.getlist('pax_baggage[]')
        passport_numbers = src.getlist('passport_number[]')

        # 乘客×航段 明细格子：字段名 cell_{乘客序号}_{航段序号}_{pnr|ticket_number|seat|baggage}
        # 显式二维命名，不依赖数组下标隐式对齐（老的 pax_seat_N[] 列见下方兼容读取）
        cell_fields = ('pnr', 'ticket_number', 'seat', 'baggage')
        cells_input = {}  # (乘客序号, 航段序号) -> {字段: 值}
        for key in src.keys():
            if not key.startswith('cell_'):
                continue
            parts = key.split('_', 3)  # cell / i / j / field
            if len(parts) != 4 or parts[3] not in cell_fields:
                continue
            try:
                pi, si = int(parts[1]), int(parts[2])
            except ValueError:
                continue
            value = (src.get(key) or '').strip()
            if value:
                cells_input.setdefault((pi, si), {})[parts[3]] = value

        # 兼容老入口（quick-create 等）仍在用的座位列 pax_seat_0[], pax_seat_1[]...
        # 每列一个航段，元素按乘客顺序；新表单已不再提交这些字段
        _s = 0
        while f'pax_seat_{_s}[]' in src:
            for pi, seat_val in enumerate(src.getlist(f'pax_seat_{_s}[]')):
                seat_val = (seat_val or '').strip()
                if seat_val:
                    cells_input.setdefault((pi, _s), {}).setdefault('seat', seat_val)
            _s += 1

        new_passengers = {}  # 表单里的乘客序号 -> 乘客对象（用于后面挂格子）
        if itinerary_only:
            # 乘客名单与价格锁定：按 id 顺序与表单序号对齐（编辑页 ref.flight_passengers 同序），
            # 只更新乘客级票务默认值与护照；格子全部按表单重建
            existing_pax = ProjectFlightPassenger.query.filter_by(ref_id=ref.id).order_by(
                ProjectFlightPassenger.id).all()
            submitted = [n for n in passenger_names if (n or '').strip()]
            if len(submitted) != len(existing_pax):
                raise FlightRefError('仅改行程模式不能增删乘客（提交 %d 人，现有 %d 人）'
                                     % (len(submitted), len(existing_pax)))
            ProjectFlightPassengerSegment.query.filter_by(ref_id=ref.id).delete()

            def _col(values, idx):
                return ((values[idx] if idx < len(values) else '') or '').strip() or None

            for i, pax in enumerate(existing_pax):
                pax.ticket_number = _col(ticket_numbers, i)
                pax.pnr = _col(pnrs, i)
                pax.baggage = _col(pax_baggages, i)
                passport = _col(passport_numbers, i)
                if passport:  # 护照只补/改，不因表单漏传而清空
                    pax.passport_number = passport
                new_passengers[i] = pax
        else:
            # 删除现有乘客（连带其 乘客×航段 格子，格子有外键必须先删）
            ProjectFlightPassengerSegment.query.filter_by(ref_id=ref.id).delete()
            ProjectFlightPassenger.query.filter_by(ref_id=ref.id).delete()

            # 安全处理乘客信息 - 确保所有字段长度一致
            max_passenger_len = max(len(passenger_names), len(passenger_types), len(selling_prices),
                                    len(cost_prices), len(ticket_numbers), len(pnrs), len(passport_numbers))

            # 扩展较短的列
            passenger_types.extend(['adult'] * (max_passenger_len - len(passenger_types)))
            selling_prices.extend([''] * (max_passenger_len - len(selling_prices)))
            cost_prices.extend([''] * (max_passenger_len - len(cost_prices)))
            ticket_numbers.extend([''] * (max_passenger_len - len(ticket_numbers)))
            pnrs.extend([''] * (max_passenger_len - len(pnrs)))
            passport_numbers.extend([''] * (max_passenger_len - len(passport_numbers)))

            # 添加新乘客并计算总价
            total_selling_price = 0
            total_cost_price = 0

            for i in range(len(passenger_names)):
                if passenger_names[i]:  # 确保乘客姓名不为空
                    # 解析价格
                    selling_price = float(selling_prices[i]) if i < len(selling_prices) and selling_prices[i] else 0
                    cost_price = float(cost_prices[i]) if i < len(cost_prices) and cost_prices[i] else 0

                    # 累加总价
                    total_selling_price += selling_price
                    total_cost_price += cost_price

                    # 护照号：表单没填时，若是常用旅客则从常用旅客库带出（护照在库中为准，前端只读）
                    passport_number = passport_numbers[i].strip() if i < len(passport_numbers) and passport_numbers[i] else ''
                    if not passport_number:
                        traveler = FrequentTraveler.match_by_name(passenger_names[i])
                        if traveler and traveler.passport_number:
                            passport_number = traveler.passport_number.strip()

                    passenger = ProjectFlightPassenger(
                        ref_id=ref.id,
                        name=passenger_names[i],
                        passenger_type=passenger_types[i] if i < len(passenger_types) else 'adult',
                        selling_price=selling_price if selling_price > 0 else None,
                        cost_price=cost_price if cost_price > 0 else None,
                        ticket_number=ticket_numbers[i] if i < len(ticket_numbers) and ticket_numbers[i] else None,
                        pnr=pnrs[i] if i < len(pnrs) and pnrs[i] else None,
                        baggage=pax_baggages[i] if i < len(pax_baggages) and pax_baggages[i] else None,
                        passport_number=passport_number or None
                    )
                    db.session.add(passenger)
                    new_passengers[i] = passenger

            # 更新REF级别的总价
            ref.selling_price = total_selling_price if total_selling_price > 0 else None
            ref.cost_price = total_cost_price if total_cost_price > 0 else None

        # 保存航段信息
        flight_numbers = src.getlist('flight_number[]')
        cabin_codes = src.getlist('cabin_code[]')
        cabin_classes = src.getlist('cabin_class[]')
        departure_airports = src.getlist('departure_airport[]')
        arrival_airports = src.getlist('arrival_airport[]')
        departure_dates = src.getlist('departure_date[]')
        departure_times = src.getlist('departure_time[]')
        arrival_dates = src.getlist('arrival_date[]')
        arrival_times = src.getlist('arrival_time[]')
        airline_names = src.getlist('airline_name[]')
        baggages = src.getlist('baggage[]')
        departure_terminals = src.getlist('departure_terminal[]')
        arrival_terminals = src.getlist('arrival_terminal[]')
        # 注：PNR/票号/座位/行李不再写到航段上（航段级=全体乘客共用，口径已废弃），
        # 一律落到 乘客×航段 格子里。老入口传来的航段级值在下面统一展开成格子。
        segment_ticket_numbers = src.getlist('segment_ticket_number[]')
        segment_pnrs = src.getlist('segment_pnr[]')
        seats = src.getlist('seat[]')

        def _seg_level(col, j):
            return (col[j] or '').strip() if j < len(col) else ''

        for j in range(max(len(segment_ticket_numbers), len(segment_pnrs), len(seats), len(baggages))):
            legacy = {
                'ticket_number': _seg_level(segment_ticket_numbers, j),
                'pnr': _seg_level(segment_pnrs, j),
                'seat': _seg_level(seats, j),
                'baggage': _seg_level(baggages, j),
            }
            legacy = {k: v for k, v in legacy.items() if v}
            if not legacy:
                continue
            # 航段级值 = 该航段上所有乘客共用，展开给每个乘客；已有的格子值优先
            for pi in range(len(passenger_names)):
                cell = cells_input.setdefault((pi, j), {})
                for k, v in legacy.items():
                    cell.setdefault(k, v)

        # 生成 description：首末日期 + 机场代码航线
        def generate_flight_description(departure_airports, arrival_airports, departure_dates):
            """
            生成简洁描述：12AUG-15AUG SIN-HKG-SIN
            multi-city 用 -- 分隔：11JUL-01AUG SIN-TAO--NKG-SIN
            """
            if not departure_airports or not arrival_airports or not departure_dates:
                return '机票订单'

            valid_segments = []
            valid_dates = []

            for dep, arr, date in zip(departure_airports, arrival_airports, departure_dates):
                if dep and arr and date:
                    valid_segments.append((dep.strip().upper(), arr.strip().upper()))
                    valid_dates.append(date)

            if not valid_segments or not valid_dates:
                return '机票订单'

            # 格式化首末日期
            try:
                first_date = datetime.strptime(valid_dates[0], '%Y-%m-%d').strftime('%d%b').upper()
                last_date = datetime.strptime(valid_dates[-1], '%Y-%m-%d').strftime('%d%b').upper()
                date_str = f"{first_date}-{last_date}" if first_date != last_date else first_date
            except ValueError:
                date_str = valid_dates[0]

            # 构建航线路径（支持 multi-city）
            # 连续航段用 - 连接，不连续（出发地≠上段到达地）用 -- 分隔
            segments_groups = []
            current_group = [valid_segments[0][0]]

            for i, (dep, arr) in enumerate(valid_segments):
                if dep != current_group[-1]:
                    # 出发地与上段到达地不同，开始新组
                    segments_groups.append('-'.join(current_group))
                    current_group = [dep]
                current_group.append(arr)

            segments_groups.append('-'.join(current_group))
            route_str = '--'.join(segments_groups)

            return f"{date_str} {route_str}"

        # 生成 detailed_description：分行格式
        def generate_flight_detailed_description(flight_nums, dep_airports, arr_airports, dep_dates,
                                                  cabin_codes_list, dep_times, arr_times):
            """
            生成详细描述（航空公司 Itin 格式）：
            TR 156 02/04/2026 SINGAPORE-SHENYANG  Y  HK  02:50 09:40
            TR 157 17/04/2026 SHENYANG-SINGAPORE  Y  HK  10:55 17:45
            """
            lines = []

            for i, (flight_num, dep, arr, dep_date) in enumerate(zip(flight_nums, dep_airports, arr_airports, dep_dates)):
                if not dep or not arr:
                    continue

                # 格式化日期为 DD/MM/YYYY
                try:
                    formatted_date = datetime.strptime(dep_date, '%Y-%m-%d').strftime('%d/%m/%Y')
                except (ValueError, TypeError):
                    formatted_date = dep_date or ''

                # 获取城市英文名并转大写
                dep_city = get_city_name_en(dep).upper()
                arr_city = get_city_name_en(arr).upper()

                # 格式化航班号：在航空公司代码和数字之间添加空格
                flight_num = (flight_num or '').upper().strip()
                # 分离航空公司代码和航班数字（假设前2-3位是航空公司代码）
                match = re.match(r'^([A-Z]{2,3})(\d+)$', flight_num)
                if match:
                    flight_num = f"{match.group(1)} {match.group(2)}"

                # 获取舱位代码
                cabin = cabin_codes_list[i].upper() if i < len(cabin_codes_list) and cabin_codes_list[i] else 'Y'

                # 获取出发和到达时间
                dep_time_str = dep_times[i] if i < len(dep_times) and dep_times[i] else ''
                arr_time_str = arr_times[i] if i < len(arr_times) and arr_times[i] else ''

                # 构建行内容
                # 状态 HK = Holds Confirmed（已确认）
                status = 'HK'
                route = f"{dep_city}-{arr_city}"

                # 格式化：航班号 日期 航线 舱位 状态 出发时间 到达时间
                line_content = f"{flight_num} {formatted_date} {route}  {cabin}  {status}  {dep_time_str} {arr_time_str}"
                lines.append(line_content)

            return '\n'.join(lines) if lines else '机票订单'

        # 检查是否有有效的航段数据提交（至少有一个航段有出发日期）
        has_valid_segment_data = any(
            departure_dates[i] for i in range(len(departure_dates)) if i < len(departure_dates)
        )

        new_segments = {}  # 表单里的航段序号 -> 新建的航段对象（用于后面挂格子）

        if itinerary_only and not has_valid_segment_data:
            raise FlightRefError('仅改行程模式至少要保留一个有出发日期的航段')

        # 只有当有有效航段数据时才更新航段，否则保留原有航段
        if has_valid_segment_data:
            # 生成并更新描述
            ref.description = generate_flight_description(departure_airports, arrival_airports, departure_dates)
            ref.detailed_description = generate_flight_detailed_description(
                flight_numbers, departure_airports, arrival_airports, departure_dates,
                cabin_codes, departure_times, arrival_times
            )

            # 删除现有航段
            ProjectFlightSegment.query.filter_by(ref_id=ref.id).delete()

            # 安全处理航段信息 - 确保所有字段长度一致
            max_segment_len = max(len(flight_numbers), len(cabin_codes), len(departure_airports),
                                  len(arrival_airports), len(departure_dates), len(departure_times),
                                  len(arrival_dates), len(arrival_times))

            # 扩展较短的列
            cabin_codes.extend([''] * (max_segment_len - len(cabin_codes)))
            departure_airports.extend([''] * (max_segment_len - len(departure_airports)))
            arrival_airports.extend([''] * (max_segment_len - len(arrival_airports)))
            departure_dates.extend([''] * (max_segment_len - len(departure_dates)))
            departure_times.extend([''] * (max_segment_len - len(departure_times)))
            arrival_dates.extend([''] * (max_segment_len - len(arrival_dates)))
            arrival_times.extend([''] * (max_segment_len - len(arrival_times)))

            # 添加新航段
            for i in range(len(flight_numbers)):
                # 跳过没有出发日期的航段
                if not departure_dates[i]:
                    continue
                try:
                    dep_date = departure_dates[i]
                    dep_time = departure_times[i] if i < len(departure_times) and departure_times[i] else '00:00'
                    arr_date = arrival_dates[i] if i < len(arrival_dates) and arrival_dates[i] else dep_date
                    arr_time = arrival_times[i] if i < len(arrival_times) and arrival_times[i] else '00:00'

                    # 合并日期和时间
                    dep_datetime = datetime.strptime(f"{dep_date} {dep_time}", '%Y-%m-%d %H:%M')
                    arr_datetime = datetime.strptime(f"{arr_date} {arr_time}", '%Y-%m-%d %H:%M')

                    cabin_code_val = cabin_codes[i] if i < len(cabin_codes) and cabin_codes[i] else 'Y'
                    segment = ProjectFlightSegment(
                        ref_id=ref.id,
                        flight_number=flight_numbers[i] if i < len(flight_numbers) and flight_numbers[i] else '',
                        departure_airport=departure_airports[i] if i < len(departure_airports) else '',
                        arrival_airport=arrival_airports[i] if i < len(arrival_airports) else '',
                        departure_time=dep_datetime,
                        arrival_time=arr_datetime,
                        cabin_class=(cabin_classes[i] if i < len(cabin_classes) and cabin_classes[i] else cabin_code_val),
                        cabin_code=cabin_code_val,
                        airline_name=(airline_names[i] if i < len(airline_names) and airline_names[i] else None),
                        departure_terminal=(departure_terminals[i] if i < len(departure_terminals) and departure_terminals[i] else None),
                        arrival_terminal=(arrival_terminals[i] if i < len(arrival_terminals) and arrival_terminals[i] else None),
                        status='pending'
                    )
                    db.session.add(segment)
                    new_segments[i] = segment
                except (ValueError, IndexError) as e:
                    # 记录错误但继续处理其他航段
                    continue

        # 重建 乘客×航段 格子（乘客/航段都是先删后建，id 要 flush 之后才有）
        if cells_input:
            db.session.flush()
            if not has_valid_segment_data:
                # 没提交航段数据 -> 沿用库里原有航段，按 id 升序对齐表单里的航段序号
                existing = ProjectFlightSegment.query.filter_by(ref_id=ref.id).order_by(
                    ProjectFlightSegment.id).all()
                new_segments = dict(enumerate(existing))

            for (pi, si), values in sorted(cells_input.items()):
                passenger = new_passengers.get(pi)
                segment = new_segments.get(si)
                if not passenger or not segment:
                    continue  # 乘客姓名为空或航段无效 -> 该格子没有落脚点，丢弃
                cell = ProjectFlightPassengerSegment(
                    ref_id=ref.id,
                    passenger_id=passenger.id,
                    segment_id=segment.id,
                    **values
                )
                if not cell.is_empty():
                    db.session.add(cell)

        # 统计各类型乘客数量
        adult_qty = 0
        child_qty = 0
        infant_qty = 0
        for i, name in enumerate(passenger_names):
            if name:
                pax_type = passenger_types[i] if i < len(passenger_types) else 'adult'
                if pax_type == 'adult':
                    adult_qty += 1
                elif pax_type == 'child':
                    child_qty += 1
                elif pax_type == 'infant':
                    infant_qty += 1

        # 同步到extra_info，便于发票统一打印
        if itinerary_only:
            # 乘客/人数不变，只同步跟航段走的两项
            try:
                extra_info = json.loads(ref.extra_info) if ref.extra_info else {}
            except (ValueError, TypeError):
                extra_info = {}
            extra_info['departure_date'] = departure_dates[0] if departure_dates and departure_dates[0] else ''
            extra_info['flight_route'] = ref.description
        else:
            extra_info = {
                'pax_names_display': ', '.join([name for name in passenger_names if name]),  # 乘客姓名列表
                'departure_date': departure_dates[0] if departure_dates and departure_dates[0] else '',  # 第一个航段的出发日期
                'leader_name': src.get('leader_name', passenger_names[0] if passenger_names else ''),
                'flight_route': ref.description,  # 航线描述
                'total_passengers': len([name for name in passenger_names if name]),
                'adult_qty': adult_qty,
                'child_qty': child_qty,
                'infant_qty': infant_qty
            }
        ref.extra_info = json.dumps(extra_info)

        # 新建时查重（描述和售价此时才算出来）：命中就整单回滚，把已存在的 REF 抛给调用方。
        # agent 重跑流程、页面连点两次都会撞到这里；不做拦截就会一单变两单，
        # 各自再生成发票，最后删掉多余 REF 时发票被落下变成孤儿（2026-07 已发生 9 次）。
        if not ref_id and not _as_bool_force(src.get('force')):
            duplicate = _find_duplicate_flight_ref(ref, header_id)
            if duplicate:
                # 先把要用的字段取出来，rollback 之后 ORM 对象会过期
                dup_id, dup_number, dup_desc = (
                    duplicate.id, duplicate.ref_number, duplicate.description)
                db.session.rollback()
                raise DuplicateFlightRefError(dup_id, dup_number, dup_desc)

        # 如果是编辑，调整预付账款（如果cost_price变化）；仅改行程不动钱，跳过
        prepayment_msg = ''
        if ref_id and not itinerary_only:
            prepayment_msg = ref.adjust_prepayment_for_cost_change(old_cost)

        if itinerary_only:
            # 变更后快照（新航段/格子要 flush 后才查得到），有差异才记一条
            db.session.flush()
            itinerary_after = _itinerary_snapshot(ref)
            summary_lines = _itinerary_diff(itinerary_before, itinerary_after)
            if summary_lines:
                db.session.add(ProjectRefChangeLog(
                    ref_id=ref.id,
                    header_id=ref.header_id,
                    change_type='itinerary',
                    summary='\n'.join(summary_lines),
                    before_data=json.dumps(itinerary_before, ensure_ascii=False),
                    after_data=json.dumps(itinerary_after, ensure_ascii=False),
                    operator_id=getattr(current_user, 'id', None),
                    operator_name=_operator_display_name(current_user),
                ))
                prepayment_msg = '已记录 %d 项行程变更' % len(summary_lines)
            else:
                prepayment_msg = '行程无变化'

        db.session.commit()
        return ref, header_id, prepayment_msg

    except FlightRefError:
        db.session.rollback()
        raise
    except Exception as e:
        db.session.rollback()
        print(f"机票REF保存失败: {str(e)}")
        print(f"错误详情: {traceback.format_exc()}")
        raise


@project_ref.route('/flight/submit', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def submit_flight_ref():
    """提交机票REF数据（表单入口，成功后重定向回项目详情）"""
    header_id = request.form.get('header_id')
    try:
        ref, header_id, prepayment_msg = _persist_flight_ref(request.form)
        if prepayment_msg:
            flash(f'机票REF保存成功！{prepayment_msg}', 'success')
        return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))
    except DuplicateFlightRefError as e:
        # 没建成，但也不是错误：提示已有那一单（必须排在 FlightRefError 前面）
        flash(str(e), 'warning')
        return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))
    except FlightRefError as e:
        flash(str(e), 'error')
        return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))
    except Exception as e:
        flash(f'保存失败：{str(e)}', 'error')
        return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))


@project_ref.route('/flight/itinerary/submit', methods=['POST'])
@login_required
@staff_only
def submit_flight_itinerary():
    """仅改行程：EO 已付款后航班变动，只改航段与票务信息（不动钱），并记录变更"""
    ref = ProjectRef.query.get_or_404(request.form.get('ref_id', type=int) or 0)
    header = ProjectHeader.query.get_or_404(ref.header_id)
    if not can_access_project(header, current_user):
        flash('您没有权限修改此REF', 'error')
        return redirect(url_for('business_projects.detail.project_detail', project_id=header.id))

    edit_url = url_for('business_projects.project_ref.edit_flight_ref', ref_id=ref.id)
    try:
        _ref, _header_id, msg = _persist_flight_ref(request.form, itinerary_only=True)
        flash('行程已保存：%s' % msg, 'success')
    except FlightRefError as e:
        flash(str(e), 'error')
    except Exception as e:
        flash('保存失败：%s' % str(e), 'error')
    # 回到编辑页：方便直接点「打印行程单」，也能看到刚记下的变更
    return redirect(edit_url)


def _idempotent_replay_result(ref):
    """幂等命中：把首次创建的结果原样重建出来返回。

    带 idempotent_replay=true，让调用方能区分「这次真的建了」和「上次就建好了」。
    """
    from App_new.business.projects.models.invoice import ProjectInvoice
    import json

    result = {
        'success': True,
        'idempotent_replay': True,
        'message': '该 idempotency_key 已创建过 REF，返回首次结果，未重复建单',
        'project_id': ref.header_id,
        'ref_id': ref.id,
        'ref_number': ref.ref_number,
        'description': ref.description,
        'selling_price': float(ref.selling_price) if ref.selling_price else None,
        'cost_price': float(ref.cost_price) if ref.cost_price else None,
    }

    header = ProjectHeader.query.get(ref.header_id)
    if header:
        result['hid'] = header.hid

    eo = ref.eos  # uselist=False
    if eo:
        result['eo_id'] = eo.id
        result['eo_number'] = eo.eo_number

    # 发票的 ref_ids 是 JSON 文本，找出覆盖了本 REF 的那张
    for inv in ProjectInvoice.query.filter_by(header_id=ref.header_id).all():
        try:
            if ref.id in [int(r) for r in (json.loads(inv.ref_ids) if inv.ref_ids else [])]:
                result['invoice_id'] = inv.id
                result['invoice_number'] = inv.invoice_number
                break
        except (ValueError, TypeError):
            continue

    return result


@project_ref.route('/flight/quick-create/<int:header_id>', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def quick_create_flight_ref(header_id):
    """一键创建机票REF（纯JSON API，供自动化/agent串联下单流程使用）

    与表单端 /flight/submit 复用同一套落库逻辑（_persist_flight_ref），
    仅创建REF本身并返回 ref_id/ref_number；EO 与发票请分别调用
    /projects/eo/quick_create/<ref_id> 与 /projects/invoice/header/<hid>/quick-create。

    请求体（JSON）示例：
    {
      "supplier_id": 256,
      "remarks": "ZHOU YONGFA 机票订单",
      "leader_name": "ZHOU YONGFA",           // 可选，缺省取首位乘客
      "passengers": [
        {"name": "ZHOU YONGFA", "type": "adult",
         "selling_price": 255, "cost_price": 224.20,
         // 乘客级默认值：所有航段共用，除非下面的 segments 单独覆盖
         "ticket_number": "...", "pnr": "...", "baggage": "...",
         "passport_number": "...",
         // 可选，分航段覆盖，顺序与外层 segments 数组一一对应
         "segments": [
           {"seat": "53K"},
           {"seat": "12A", "pnr": "XYZ789", "ticket_number": "...", "baggage": "30KG"}
         ]}
      ],
      "segments": [
        {"flight_number": "HU448", "cabin_code": "Y", "cabin_class": "Economy",
         "departure_airport": "SIN", "arrival_airport": "HAK",
         "departure_date": "2026-07-03", "departure_time": "04:40",
         "arrival_date": "2026-07-03", "arrival_time": "08:25",
         "airline_name": "...",
         "departure_terminal": "...", "arrival_terminal": "...",
         // 以下四项为兼容老调用：会展开成「该航段上每个乘客」的格子
         "baggage": "...", "ticket_number": "...", "pnr": "...", "seat": "..."}
      ]
    }

    返回：{"success": true, "ref_id": 4311, "ref_number": "R2562",
           "description": "03JUL SIN-HAK-KHN", ...}
    """
    # 校验项目存在与访问权限（与创建页 GET 一致）
    header = ProjectHeader.query.get_or_404(header_id)
    if not can_access_project(header, current_user):
        return jsonify({'success': False, 'error': '无权访问此项目'}), 403

    data = request.get_json(silent=True) or {}
    passengers = data.get('passengers') or []
    segments = data.get('segments') or []
    if not passengers:
        return jsonify({'success': False, 'error': 'passengers 不能为空'}), 400
    if not segments:
        return jsonify({'success': False, 'error': 'segments 不能为空'}), 400

    # 幂等：同一 idempotency_key 已建过就原样返回首次结果，防止 agent 重试/超时重发建出重复订单
    idem_key = (data.get('idempotency_key') or '').strip()[:64] or None
    if idem_key:
        existed = ProjectRef.query.filter_by(idempotency_key=idem_key).first()
        if existed:
            return jsonify(_idempotent_replay_result(existed))

    # 把干净的嵌套JSON转成与表单一致的 MultiDict（键名带 []），从而复用 _persist_flight_ref
    from werkzeug.datastructures import MultiDict

    def _s(v):
        """None -> ''，其余转字符串（对齐表单的字符串语义）"""
        return '' if v is None else str(v)

    src = MultiDict()
    src.add('header_id', str(header_id))
    # 不设置 ref_id -> 走"新建"分支
    # force=true 时跳过「同项目短时间内同描述同售价」的重复建单拦截
    if _as_bool_force(data.get('force')):
        src.add('force', 'true')
    supplier_id = data.get('supplier_id')
    if supplier_id not in (None, '', 0, '0'):
        src.add('supplier_id', str(supplier_id))
    if data.get('remarks'):
        src.add('remarks', _s(data.get('remarks')))
    if data.get('leader_name'):
        src.add('leader_name', _s(data.get('leader_name')))

    # 乘客列（与表单 passenger_name[] 等对齐）
    for pi, p in enumerate(passengers):
        src.add('passenger_name[]', _s(p.get('name')))
        src.add('passenger_type[]', _s(p.get('type') or 'adult'))
        src.add('selling_price[]', _s(p.get('selling_price')))
        src.add('cost_price[]', _s(p.get('cost_price')))
        src.add('pax_ticket_number[]', _s(p.get('ticket_number')))
        src.add('pax_pnr[]', _s(p.get('pnr')))
        src.add('pax_baggage[]', _s(p.get('baggage')))
        src.add('passport_number[]', _s(p.get('passport_number')))

        # 该乘客的分航段覆盖值（可选），顺序与 segments 数组一一对应
        for si, cell in enumerate(p.get('segments') or []):
            for field in ('pnr', 'ticket_number', 'seat', 'baggage'):
                if (cell or {}).get(field):
                    src.add(f'cell_{pi}_{si}_{field}', _s(cell.get(field)))

    # 航段列（与表单 flight_number[] 等对齐）
    for s in segments:
        src.add('flight_number[]', _s(s.get('flight_number')))
        src.add('cabin_code[]', _s(s.get('cabin_code') or 'Y'))
        src.add('cabin_class[]', _s(s.get('cabin_class')))
        src.add('departure_airport[]', _s(s.get('departure_airport')))
        src.add('arrival_airport[]', _s(s.get('arrival_airport')))
        src.add('departure_date[]', _s(s.get('departure_date')))
        src.add('departure_time[]', _s(s.get('departure_time')))
        src.add('arrival_date[]', _s(s.get('arrival_date')))
        src.add('arrival_time[]', _s(s.get('arrival_time')))
        src.add('airline_name[]', _s(s.get('airline_name')))
        src.add('baggage[]', _s(s.get('baggage')))
        src.add('departure_terminal[]', _s(s.get('departure_terminal')))
        src.add('arrival_terminal[]', _s(s.get('arrival_terminal')))
        src.add('segment_ticket_number[]', _s(s.get('ticket_number')))
        src.add('segment_pnr[]', _s(s.get('pnr')))
        src.add('seat[]', _s(s.get('seat')))

    try:
        ref, _hid, prepayment_msg = _persist_flight_ref(src)
    except DuplicateFlightRefError as e:
        # 疑似重复建单 -> 当成「上次那一单」原样返回，agent 重跑不会多建
        # （必须排在 FlightRefError 前面捕获，它是 FlightRefError 的子类）
        existing = ProjectRef.query.get(e.existing_ref_id)
        if not existing:
            return jsonify({'success': False, 'error': str(e)}), 400
        result = _idempotent_replay_result(existing)
        result['idempotent_replay'] = False  # 不是幂等键命中，是内容判重
        result['duplicate'] = True
        result['message'] = str(e)
        return jsonify(result)
    except FlightRefError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({'success': False, 'error': f'创建失败：{str(e)}'}), 500

    # 落幂等键。并发下同 key 可能已被另一个请求抢先写入（唯一索引冲突），
    # 此时删掉本次多建的 REF，返回先到者的结果，保证「同 key 只有一个 REF」。
    if idem_key:
        from sqlalchemy.exc import IntegrityError
        try:
            ref.idempotency_key = idem_key
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            winner = ProjectRef.query.filter_by(idempotency_key=idem_key).first()
            if winner and winner.id != ref.id:
                try:
                    db.session.delete(ref)
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                return jsonify(_idempotent_replay_result(winner))

    result = {
        'success': True,
        'project_id': header.id,
        'hid': header.hid,
        'ref_id': ref.id,
        'ref_number': ref.ref_number,
        'description': ref.description,
        'selling_price': float(ref.selling_price) if ref.selling_price else None,
        'cost_price': float(ref.cost_price) if ref.cost_price else None,
        'prepayment_msg': prepayment_msg or None,
    }

    # 可选：自动生成EO（REF 已提交；EO 失败不回滚 REF，只在响应里报告）
    if data.get('auto_eo'):
        from App_new.business.projects.routes.project_eo import _create_or_reactivate_eo, EOExistsError
        try:
            eo, _reactivated = _create_or_reactivate_eo(ref)
            db.session.commit()
            result['eo_id'] = eo.id
            result['eo_number'] = eo.eo_number
        except EOExistsError as e:
            db.session.rollback()
            result['eo_error'] = str(e)
        except Exception as e:
            db.session.rollback()
            result['eo_error'] = f'EO生成失败：{str(e)}'

    # 可选：自动生成发票（金额取 REF.selling_price，复用发票核心逻辑）
    if data.get('auto_invoice'):
        from App_new.business.projects.routes.project_invoice import _build_invoice_for_refs
        try:
            refs_data = [{
                'ref_id': ref.id,
                'total': float(ref.selling_price) if ref.selling_price else 0,
                'gross': float(ref.selling_price) if ref.selling_price else 0,
                'discount': 0, 'tax': 0, 'show_on_invoice': True,
            }]
            invoice = _build_invoice_for_refs(header, refs_data, {})
            db.session.commit()
            result['invoice_id'] = invoice.id
            result['invoice_number'] = invoice.invoice_number
        except Exception as e:
            db.session.rollback()
            result['invoice_error'] = f'发票生成失败：{str(e)}'

    return jsonify(result)


# 酒店REF相关函数
def _clean_remarks(value):
    """备注归一化：空串和历史遗留的字符串 "None" 一律当空。

    早期模板用 `{{ ref.remarks if ref else '' }}`，remarks 为 None 时会渲染出
    字面量 "None" 填进 textarea，再保存就把 "None" 存回了库。
    """
    text = (value or '').strip()
    return None if text in ('', 'None', 'none') else text


def _member_passport_map(members):
    """住客护照号：成员自身没填时按姓名回退常用旅客库，用于预填输入框。

    返回 (passports, from_ft)：passports 是 {member_id: 护照号}，
    from_ft 是护照号来自常用旅客库（成员本身未存）的 member_id 集合。
    """
    passports = {}
    from_ft = set()
    for m in members:
        number = (m.id_number or '').strip()
        if not number:
            traveler = FrequentTraveler.match_by_name(m.member_name)
            if traveler and traveler.passport_number:
                number = traveler.passport_number.strip()
                from_ft.add(m.id)
        passports[m.id] = number
    return passports, from_ft


def _save_member_passports(header_id):
    """把住客表里填的护照号写回 ProjectMember.id_number（表单字段 guest_passport_<member_id>）。

    护照是项目人员级数据（酒店 REF 只在 extra_info 里存成员 id），
    所以统一落到成员记录上，机票/签证等其它 REF 也能共用。不 commit，由调用方提交。
    """
    from App_new.business.projects.models.project_member import ProjectMember

    if not header_id:
        return
    prefix = 'guest_passport_'
    submitted = {}
    for key, value in request.form.items():
        if not key.startswith(prefix):
            continue
        try:
            submitted[int(key[len(prefix):])] = (value or '').strip()
        except (TypeError, ValueError):
            continue
    if not submitted:
        return

    members = ProjectMember.query.filter(
        ProjectMember.header_id == header_id,
        ProjectMember.id.in_(list(submitted.keys()))
    ).all()
    for m in members:
        new_value = submitted.get(m.id, '')
        if (m.id_number or '').strip() != new_value:
            m.id_number = new_value or None
            # 只填了号码没选证件类型时，默认按护照处理
            if new_value and not m.id_type:
                m.id_type = 'passport'


@project_ref.route('/hotel/create/<int:header_id>', methods=['GET'])
@login_required
@staff_only
def create_hotel_ref(header_id):
    """创建酒店REF页面"""
    try:
        from flask import current_app
        if not current_app:
            flash('应用上下文错误，请刷新页面重新操作', 'error')
            return redirect(url_for('business_projects.list.list_projects'))

        header = ProjectHeader.query.get_or_404(header_id)

        # 员工等级权限检查
        if not can_access_project(header, current_user):
            flash('您没有权限访问此项目', 'error')
            return redirect(url_for('business_projects.list.list_projects'))

        # 检查是否有人员名单
        if header.members.count() == 0:
            flash('请先在人员名单中添加人员后再创建REF', 'warning')
            return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))

        suppliers = CustomerCompany.query.filter(CustomerCompany.is_supplier == True).all()
        supplier_types = [bt.code for bt in BusinessType.query.filter_by(is_active=True).order_by(BusinessType.sort_order).all()]
        
        # 获取项目人员列表
        from App_new.business.projects.models.project_member import ProjectMember
        members = ProjectMember.query.filter_by(header_id=header_id).order_by(ProjectMember.id).all()
        member_passports, passport_from_ft = _member_passport_map(members)

        return render_template('business/projects/project_ref/create_hotel_ref.html',
                        header_id=header_id,
                        header=header,
                        suppliers=suppliers,
                        supplier_types=supplier_types,
                        members=members,
                        member_passports=member_passports,
                        passport_from_ft=passport_from_ft,
                        has_invoice=False)
    except Exception as e:
        import traceback
        print(f"酒店REF创建页面加载失败: {str(e)}")
        print(f"错误详情: {traceback.format_exc()}")
        flash(f'页面加载失败：{str(e)}', 'error')
        return redirect(url_for('business_projects.list.list_projects'))


@project_ref.route('/hotel/submit', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def submit_hotel_ref():
    """提交酒店REF数据"""
    try:
        # 确保在应用上下文中运行
        from flask import current_app
        if not current_app:
            flash('应用上下文错误，请刷新页面重试', 'error')
            return redirect(url_for('business_projects.list.list_projects'))

        header_id = request.form.get('header_id')
        ref_id = request.form.get('ref_id')

        # 检查是否有前端发送的完整extra_info JSON（新版per-room-per-night定价模式）
        extra_info_json = request.form.get('extra_info')
        if extra_info_json:
            try:
                extra_info = json.loads(extra_info_json)
            except json.JSONDecodeError:
                extra_info = {}
        else:
            # 回退到旧版：从单独字段构建extra_info
            pax_names = request.form.getlist('pax_names')
            pax_names = [int(x) for x in pax_names if x]
            leader_id = request.form.get('leader_id')
            leader_id = int(leader_id) if leader_id else None

            extra_info = {
                'hotel_name': request.form.get('hotel_name', ''),
                'hotel_address': request.form.get('hotel_address', ''),
                'checkin_date': request.form.get('checkin_date', ''),
                'checkout_date': request.form.get('checkout_date', ''),
                'room_type': request.form.get('room_type', ''),
                'pax_names': pax_names,
                'leader_id': leader_id,
                'pax_name': request.form.get('pax_name', ''),
                'departure_date': request.form.get('checkin_date', ''),
                'remarks': request.form.get('remarks', ''),
            }
        
        # 获取总售价和总成本（从隐藏字段或计算得出）
        selling_price = float(request.form.get('selling_price', 0)) if request.form.get('selling_price') else None
        cost_price = float(request.form.get('cost_price', 0)) if request.form.get('cost_price') else None
        
        # 如果是编辑现有REF
        if ref_id:
            ref = ProjectRef.query.get_or_404(ref_id)
            # 更新REF基本信息
            ref.description = request.form.get('description', '酒店订单')
            ref.detailed_description = request.form.get('detailed_description', '酒店订单')
            ref.supplier_id = request.form.get('supplier_id') if request.form.get('supplier_id') and request.form.get(
                'supplier_id') != '0' else None
            ref.remarks = _clean_remarks(request.form.get('remarks'))
            ref.status = request.form.get('status', 'confirmed')
            ref.payment_status = request.form.get('payment_status', 'unpaid')
            ref.selling_price = selling_price
            ref.cost_price = cost_price
            ref.extra_info = json.dumps(extra_info)
        else:
            # 创建新的REF
            header = ProjectHeader.query.get_or_404(header_id)

            try:
                ref_number = ProjectRef.generate_ref_number("")
            except Exception as e:
                print(f"生成REF编号失败: {e}")
                # 如果生成失败，使用默认编号
                ref_number = "R01"

            # 获取酒店业务类型ID（按code查找，确保唯一性）
            hotel_business_type = BusinessType.query.filter_by(code='hotel').first()
            if not hotel_business_type:
                flash('未找到酒店业务类型，请先创建', 'error')
                return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))

            ref = ProjectRef(
                header_id=header.id,
                ref_number=ref_number,
                description=request.form.get('description', '酒店订单'),
                ref_type_id=hotel_business_type.id,
                detailed_description=request.form.get('detailed_description', '酒店订单'),
                supplier_id=request.form.get('supplier_id') if request.form.get('supplier_id') and request.form.get(
                    'supplier_id') != '0' else None,
                remarks=_clean_remarks(request.form.get('remarks')),
                status=request.form.get('status', 'confirmed'),
                payment_status=request.form.get('payment_status', 'unpaid'),
                selling_price=selling_price,
                cost_price=cost_price,
                extra_info=json.dumps(extra_info)
            )
            db.session.add(ref)
            db.session.flush()  # 获取ref.id

        # 住客表里填的护照号写回项目人员
        _save_member_passports(ref.header_id)

        db.session.commit()
        return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))

    except Exception as e:
        import traceback
        print(f"酒店REF提交失败: {str(e)}")
        print(f"错误详情: {traceback.format_exc()}")
        db.session.rollback()
        flash(f'保存失败：{str(e)}', 'error')
        return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))


@project_ref.route('/hotel/edit/<int:ref_id>', methods=['GET', 'POST'])
@csrf.exempt
def edit_hotel_ref(ref_id):
    """编辑酒店REF"""
    ref = ProjectRef.query.get_or_404(ref_id)
    
    # 确保这是酒店类型的REF
    business_type = BusinessType.query.get(ref.ref_type_id)
    if not business_type or business_type.name != '酒店':
        flash('只能编辑酒店类型的REF', 'error')
        return redirect(url_for('business_projects.detail.project_detail', project_id=ref.header_id))
    
    if request.method == 'POST':
        try:
            # 检查是否有前端发送的完整extra_info JSON（新版per-room-per-night定价模式）
            extra_info_json = request.form.get('extra_info')
            if extra_info_json:
                try:
                    extra_info = json.loads(extra_info_json)
                except json.JSONDecodeError:
                    extra_info = {}
            else:
                # 回退到旧版：从单独字段构建extra_info
                pax_names = request.form.getlist('pax_names')
                pax_names = [int(x) for x in pax_names if x]
                leader_id = request.form.get('leader_id')
                leader_id = int(leader_id) if leader_id else None

                extra_info = {
                    'hotel_name': request.form.get('hotel_name', ''),
                    'checkin_date': request.form.get('checkin_date', ''),
                    'checkout_date': request.form.get('checkout_date', ''),
                    'room_type': request.form.get('room_type', ''),
                    'pax_names': pax_names,
                    'leader_id': leader_id,
                    'pax_name': request.form.get('pax_name', ''),
                    'departure_date': request.form.get('checkin_date', ''),
                    'remarks': request.form.get('remarks', ''),
                }
            
            # 获取总售价和总成本（从隐藏字段或计算得出）
            selling_price = float(request.form.get('selling_price', 0)) if request.form.get('selling_price') else None
            cost_price = float(request.form.get('cost_price', 0)) if request.form.get('cost_price') else None
            
            # 更新REF数据
            ref.description = request.form.get('description', '酒店订单')
            ref.detailed_description = request.form.get('detailed_description', '酒店订单')
            ref.supplier_id = request.form.get('supplier_id') if request.form.get('supplier_id') and request.form.get('supplier_id') != '0' else None
            ref.remarks = _clean_remarks(request.form.get('remarks'))
            ref.status = request.form.get('status', 'confirmed')
            ref.payment_status = request.form.get('payment_status', 'unpaid')
            ref.selling_price = selling_price
            ref.cost_price = cost_price
            ref.extra_info = json.dumps(extra_info)

            # 住客表里填的护照号写回项目人员
            _save_member_passports(ref.header_id)

            db.session.commit()
            return redirect(url_for('business_projects.detail.project_detail', project_id=ref.header_id))

        except Exception as e:
            db.session.rollback()
            flash(f'更新失败：{str(e)}', 'error')
            return redirect(url_for('business_projects.detail.project_detail', project_id=ref.header_id))
    
    # GET请求 - 显示编辑页面
    suppliers = CustomerCompany.query.filter(CustomerCompany.is_supplier == True).all()
    supplier_types = [bt.code for bt in BusinessType.query.filter_by(is_active=True).order_by(BusinessType.sort_order).all()]
    
    # 获取项目人员列表
    from App_new.business.projects.models.project_member import ProjectMember
    members = ProjectMember.query.filter_by(header_id=ref.header_id).order_by(ProjectMember.id).all()
    member_passports, passport_from_ft = _member_passport_map(members)

    # 解析extra_info
    extra_info = None
    if ref.extra_info:
        try:
            extra_info = json.loads(ref.extra_info)
        except (json.JSONDecodeError, TypeError):
            extra_info = None
    
    # 检查是否有有效的发票（使用 get_invoices 方法，更可靠）
    has_invoice = len(ref.get_invoices()) > 0

    # 检查关联的EO是否已付款（排除已取消的）
    eo_paid = False
    if ref.eos and ref.eos.status not in ['void', 'cancelled']:
        if ref.eos.pay_amount or ref.eos.is_paid:
            eo_paid = True

    header = ProjectHeader.query.get(ref.header_id)

    return render_template('business/projects/project_ref/create_hotel_ref.html',
                         header_id=ref.header_id,
                         header=header,
                         ref_id=ref.id,
                         ref=ref,
                         suppliers=suppliers,
                         supplier_types=supplier_types,
                         members=members,
                         member_passports=member_passports,
                         passport_from_ft=passport_from_ft,
                         remarks_text=_clean_remarks(ref.remarks),
                         extra_info=extra_info,
                         is_create=False,
                         has_invoice=has_invoice,
                         eo_paid=eo_paid)


@project_ref.route('/hotel/voucher/<int:ref_id>', methods=['GET'])
@login_required
@staff_only
def print_hotel_voucher(ref_id):
    """打印酒店订房凭证（Hotel Voucher）"""
    from App_new.business.projects.models.project_member import ProjectMember

    ref = ProjectRef.query.get_or_404(ref_id)
    header = ProjectHeader.query.get(ref.header_id) if ref.header_id else None

    # 酒店信息全部存在 extra_info JSON 里（见 create_hotel_ref.html buildExtraInfo）
    info = {}
    if ref.extra_info:
        try:
            info = json.loads(ref.extra_info) or {}
        except (json.JSONDecodeError, TypeError):
            info = {}

    # 住客：extra_info.pax_names 存的是 ProjectMember.id 列表
    pax_ids = []
    for raw in (info.get('pax_names') or []):
        try:
            pax_ids.append(int(raw))
        except (TypeError, ValueError):
            continue

    guests = []
    if pax_ids:
        rows = ProjectMember.query.filter(ProjectMember.id.in_(pax_ids)).all()
        # 按 extra_info 里的顺序排列，主住客排最前
        by_id = {m.id: m for m in rows}
        guests = [by_id[i] for i in pax_ids if i in by_id]

    leader_id = None
    try:
        leader_id = int(info.get('leader_id')) if info.get('leader_id') else None
    except (TypeError, ValueError):
        leader_id = None
    if leader_id:
        guests.sort(key=lambda m: 0 if m.id == leader_id else 1)

    # 护照号：成员没填时按姓名回退到常用旅客库（不落库，仅用于打印展示）
    guest_passports = {}
    for m in guests:
        number = (m.id_number or '').strip()
        if not number:
            traveler = FrequentTraveler.match_by_name(m.member_name)
            if traveler and traveler.passport_number:
                number = traveler.passport_number.strip()
        guest_passports[m.id] = number

    # 入住/退房日期转成 date 对象，方便模板格式化
    def _to_date(value):
        if not value:
            return None
        try:
            return datetime.strptime(str(value)[:10], '%Y-%m-%d').date()
        except (TypeError, ValueError):
            return None

    checkin = _to_date(info.get('checkin_date'))
    checkout = _to_date(info.get('checkout_date'))

    nights = info.get('nights') or 0
    if not nights and checkin and checkout:
        nights = max((checkout - checkin).days, 0)

    # 住客类型：ProjectMember 没有 member_type 字段，按出生日期相对入住日推算；
    # 没填生日时按成人处理（酒店计房的默认口径）
    guest_types = {}
    for m in guests:
        label = 'Adult / 成人'
        if m.date_of_birth and checkin:
            years = checkin.year - m.date_of_birth.year - (
                (checkin.month, checkin.day) < (m.date_of_birth.month, m.date_of_birth.day)
            )
            if years < 2:
                label = 'Infant / 婴儿'
            elif years < 12:
                label = 'Child / 儿童'
        guest_types[m.id] = label

    meal_plans = {
        'RO': 'Room Only / 不含餐',
        'BB': 'Breakfast Included / 含早餐',
        'HB': 'Half Board / 半餐',
        'FB': 'Full Board / 全餐',
        'AI': 'All Inclusive / 全包',
    }

    return render_template('business/projects/project_ref/print_hotel_voucher.html',
                           ref=ref,
                           header=header,
                           remarks=_clean_remarks(ref.remarks),
                           info=info,
                           guests=guests,
                           guest_passports=guest_passports,
                           guest_types=guest_types,
                           leader_id=leader_id,
                           checkin=checkin,
                           checkout=checkout,
                           nights=nights,
                           meal_plan_text=meal_plans.get(info.get('meal_plan') or '', ''))


# 签证REF相关函数
@project_ref.route('/visa/create/<int:header_id>', methods=['GET'])
@login_required
@staff_only
def create_visa_ref(header_id):
    """创建签证REF页面"""
    try:
        # 确保在应用上下文中运行
        from flask import current_app
        if not current_app:
            flash('应用上下文错误，请刷新页面重新操作', 'error')
            return redirect(url_for('business_projects.list.list_projects'))

        header = ProjectHeader.query.get_or_404(header_id)

        # 员工等级权限检查
        if not can_access_project(header, current_user):
            flash('您没有权限访问此项目', 'error')
            return redirect(url_for('business_projects.list.list_projects'))

        # 检查是否有人员名单
        if header.members.count() == 0:
            flash('请先在人员名单中添加人员后再创建REF', 'warning')
            return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))
    
            # 获取供应商数据（按名称排序）
        from sqlalchemy import func
        suppliers = CustomerCompany.query.filter(CustomerCompany.is_supplier == True).order_by(func.lower(CustomerCompany.company_name)).all()
        supplier_types = [bt.code for bt in BusinessType.query.filter_by(is_active=True).order_by(BusinessType.sort_order).all()]

        countries = VisaCountries.query.order_by(VisaCountries.country_name_CN).all()

        # 加载 VisaTypes 按归一化国家 key 分组（供前端切国家时动态填充签证类型）
        # 每项必须是 {value, display}：模板 JS 读 o.value / o.display，
        # 只塞字符串的话切国家后下拉全变 undefined（与 edit_visa_ref 保持一致）
        from App_new.business.visa.models.Visamodels import VisaTypes
        all_types = VisaTypes.query.join(VisaCountries).order_by(
            VisaCountries.country_name_CN, VisaTypes.visa_type
        ).all()
        visa_types_by_country = {}
        for vt in all_types:
            key = (vt.country.country_name_EN or '').upper()
            visa_types_by_country.setdefault(key, []).append({
                'value': vt.visa_type,
                'display': vt.visa_type_en or vt.visa_type,
            })

        # 获取项目人员列表
        from App_new.business.projects.models.project_member import ProjectMember
        members = ProjectMember.query.filter_by(header_id=header_id).order_by(ProjectMember.id).all()

        return render_template('business/projects/project_ref/create_visa_ref.html',
                             header_id=header_id,
                             header=header,
                             suppliers=suppliers,
                             supplier_types=supplier_types,
                             countries=countries,
                             visa_types=[],
                             visa_types_by_country=visa_types_by_country,
                             members=members,
                             extra_info=None,
                             visa_info=None,
                             is_create=True,
                             has_invoice=False)
    except Exception as e:
        import traceback
        print(f"签证REF创建页面加载失败: {str(e)}")
        print(f"错误详情: {traceback.format_exc()}")
        flash(f'页面加载失败：{str(e)}', 'error')
        return redirect(url_for('business_projects.list.list_projects'))

@project_ref.route('/visa/submit', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def submit_visa_ref():
    """提交签证REF数据"""
    try:
        header_id = request.form.get('header_id')
        ref_id = request.form.get('ref_id')

        # 检查是否有前端发送的完整extra_info JSON
        extra_info_json = request.form.get('extra_info')
        if extra_info_json:
            try:
                extra_info = json.loads(extra_info_json)
            except json.JSONDecodeError:
                extra_info = {}
        else:
            # 回退到旧版：从单独字段构建extra_info
            pax_names = request.form.getlist('pax_names')
            pax_names = [int(x) for x in pax_names if x]
            leader_id = request.form.get('leader_id')
            leader_id = int(leader_id) if leader_id else None

            extra_info = {
                'visa_name': request.form.get('visa_name', ''),
                'country': request.form.get('country', ''),
                'visa_type': request.form.get('visa_type', ''),
                'pax_names': pax_names,
                'leader_id': leader_id,
                'departure_date': request.form.get('departure_date', ''),
                'adult_qty': int(request.form.get('adult_qty', 0) or 0),
                'adult_selling': float(request.form.get('adult_selling', 0) or 0),
                'adult_cost': float(request.form.get('adult_cost', 0) or 0),
                'child_qty': int(request.form.get('child_qty', 0) or 0),
                'child_selling': float(request.form.get('child_selling', 0) or 0),
                'child_cost': float(request.form.get('child_cost', 0) or 0),
                'infant_qty': int(request.form.get('infant_qty', 0) or 0),
                'infant_selling': float(request.form.get('infant_selling', 0) or 0),
                'infant_cost': float(request.form.get('infant_cost', 0) or 0),
            }

        # 基于 extra_info 生成英文 description（确保格式正确）
        country = (extra_info.get('country') or '').strip()
        visa_type = (extra_info.get('visa_type') or '').strip()
        departure_date = extra_info.get('departure_date', '')

        if country and visa_type:
            description_generated = f"{country} {visa_type} VISA"
        elif country:
            description_generated = f"{country} VISA"
        elif visa_type:
            description_generated = f"{visa_type} VISA"
        else:
            description_generated = 'VISA APPLICATION'

        # 如果有出发日期，添加到 description
        if departure_date:
            description_generated += f" | {departure_date}"

        # 使用前端传的值，如果为空则使用生成的
        description = request.form.get('description') or description_generated
        detailed_description = request.form.get('detailed_description') or description

        # 计算申请人显示串并写回 extra_info（维持原行为），同时用作新建 VisaProject 时的初值
        applicant_display = _build_pax_names_display(extra_info.get('pax_names', []))
        if applicant_display:
            extra_info['pax_names_display'] = applicant_display

        # 获取总售价和总成本
        selling_price = float(request.form.get('selling_price', 0)) if request.form.get('selling_price') else 0
        cost_price = float(request.form.get('cost_price', 0)) if request.form.get('cost_price') else 0

        # 历史教训：_VISA_SHARED_EXTRA_KEYS 现为空，extra_info 保留全部键不再剔除。
        extra_info_for_ref = {k: v for k, v in extra_info.items() if k not in _VISA_SHARED_EXTRA_KEYS}

        # 如果是编辑现有REF
        if ref_id:
            ref = ProjectRef.query.get_or_404(ref_id)
            ref.description = description
            ref.detailed_description = detailed_description
            ref.supplier_id = request.form.get('supplier_id') if request.form.get('supplier_id') and request.form.get('supplier_id') != '0' else None
            ref.remarks = request.form.get('remarks')
            ref.status = request.form.get('status', 'confirmed')
            ref.selling_price = selling_price
            ref.cost_price = cost_price
            ref.extra_info = json.dumps(extra_info_for_ref, ensure_ascii=False)
        else:
            # 创建新的REF
            header = ProjectHeader.query.get_or_404(header_id)
            ref_number = ProjectRef.generate_ref_number("")

            # 获取签证业务类型ID
            visa_business_type = BusinessType.query.filter_by(code='visa').first()
            if not visa_business_type:
                flash('Visa business type not found', 'error')
                return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))

            ref = ProjectRef(
                header_id=header.id,
                ref_number=ref_number,
                description=description,
                ref_type_id=visa_business_type.id,
                detailed_description=detailed_description,
                supplier_id=request.form.get('supplier_id') if request.form.get('supplier_id') and request.form.get('supplier_id') != '0' else None,
                remarks=request.form.get('remarks'),
                status=request.form.get('status', 'confirmed'),
                payment_status='unpaid',
                selling_price=selling_price,
                cost_price=cost_price,
                extra_info=json.dumps(extra_info_for_ref, ensure_ascii=False)
            )
            db.session.add(ref)

        # flush 以保证新 REF 拿到 id，供 VisaProject.ref_id 引用
        db.session.flush()

        # 同步已关联的签证项目（不会新建；签证项目由签证管理模块创建）
        _sync_visa_project_for_ref(ref)

        db.session.commit()
        return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))
            
    except Exception as e:
        db.session.rollback()
        flash(f'保存失败：{str(e)}', 'error')
        return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))

# 旅游团REF相关函数
@project_ref.route('/tour/create/<int:header_id>', methods=['GET', 'POST'])
@csrf.exempt
@login_required
@staff_only
def create_tour_ref(header_id):
    """创建旅游团REF页面"""
    try:
        header = ProjectHeader.query.get_or_404(header_id)

        # 员工等级权限检查
        if not can_access_project(header, current_user):
            flash('您没有权限访问此项目', 'error')
            return redirect(url_for('business_projects.list.list_projects'))

        # 检查是否有人员名单
        if header.members.count() == 0:
            flash('请先在人员名单中添加人员后再创建REF', 'warning')
            return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))

        if request.method == 'POST':
            # 处理POST请求 - 创建旅游团REF
            try:
                import json
                ref_number = ProjectRef.generate_ref_number("")

                # 获取旅游团业务类型ID（优先按code查询，避免名称差异导致ID不一致）
                tour_business_type = BusinessType.query.filter_by(code='tour').first()
                if not tour_business_type:
                    flash('未找到旅游团业务类型，请先创建', 'error')
                    return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))

                # 获取团名作为描述
                tour_name = request.form.get('tour_name', '旅游团订购')
                
                # 构建 extra_info 数据
                extra_info = {
                    'tour_name': tour_name,
                    'departure_date': request.form.get('departure_date', ''),
                    'end_date': request.form.get('end_date', ''),
                    'itinerary': request.form.get('itinerary', ''),
                    'pax_names': request.form.getlist('pax_names'),
                    'leader_id': request.form.get('leader_id', ''),
                    # Pricing 信息
                    'adult_qty': int(request.form.get('adult_qty', 0) or 0),
                    'adult_selling': float(request.form.get('adult_selling', 0) or 0),
                    'adult_cost': float(request.form.get('adult_cost', 0) or 0),
                    'child_qty': int(request.form.get('child_qty', 0) or 0),
                    'child_selling': float(request.form.get('child_selling', 0) or 0),
                    'child_cost': float(request.form.get('child_cost', 0) or 0),
                    'infant_qty': int(request.form.get('infant_qty', 0) or 0),
                    'infant_selling': float(request.form.get('infant_selling', 0) or 0),
                    'infant_cost': float(request.form.get('infant_cost', 0) or 0),
                    # 单房差
                    'single_room_qty': int(request.form.get('single_room_qty', 0) or 0),
                    'single_room_selling': float(request.form.get('single_room_selling', 0) or 0),
                    'single_room_cost': float(request.form.get('single_room_cost', 0) or 0),
                }
                
                # 生成 pax_names_display
                from App_new.business.projects.models.project_member import ProjectMember
                pax_ids = [int(pid) for pid in extra_info['pax_names'] if pid]
                if pax_ids:
                    members = ProjectMember.query.filter(ProjectMember.id.in_(pax_ids)).all()
                    pax_names_list = [f"{m.title} {m.member_name}" if m.title else m.member_name for m in members]
                    extra_info['pax_names_display'] = ', '.join(pax_names_list)

                ref = ProjectRef(
                    header_id=header.id,
                    ref_number=ref_number,
                    description=tour_name,
                    ref_type_id=tour_business_type.id,
                    detailed_description=request.form.get('itinerary', tour_name),
                    supplier_id=(
                        request.form.get('supplier_id')
                        if request.form.get('supplier_id') and request.form.get('supplier_id') != '0'
                        else None
                    ),
                    remarks=request.form.get('remarks'),
                    status=request.form.get('status', 'confirmed'),
                    payment_status='unpaid',
                    selling_price=float(request.form.get('selling_price', 0)) if request.form.get('selling_price') else 0,
                    cost_price=float(request.form.get('cost_price', 0)) if request.form.get('cost_price') else 0,
                    extra_info=json.dumps(extra_info, ensure_ascii=False)
                )
                db.session.add(ref)
                db.session.commit()

                return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))

            except Exception as e:
                db.session.rollback()
                import traceback
                traceback.print_exc()
                flash(f'创建失败：{str(e)}', 'error')
                return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))

        # GET请求 - 显示创建页面
        from sqlalchemy import func
        suppliers = CustomerCompany.query.filter(CustomerCompany.is_supplier == True).order_by(func.lower(CustomerCompany.company_name)).all()
        supplier_types = [bt.code for bt in BusinessType.query.filter_by(is_active=True).order_by(BusinessType.sort_order).all()]

        # 获取项目成员
        from App_new.business.projects.models.project_member import ProjectMember
        members = ProjectMember.query.filter_by(header_id=header_id).all()

        return render_template('business/projects/project_ref/create_tour_ref.html',
                             header_id=header_id,
                             header=header,
                             suppliers=suppliers,
                             supplier_types=supplier_types,
                             members=members,
                             extra_info=None,
                             is_create=True,
                             has_invoice=False)
    except Exception as e:
        flash(f'页面加载失败：{str(e)}', 'error')
        return redirect(url_for('business_projects.list.list_projects'))


@project_ref.route('/tour/submit', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def submit_tour_ref():
    """提交旅游团REF数据"""
    try:
        import json
        header_id = request.form.get('header_id')
        ref_id = request.form.get('ref_id')

        # 检查是否有前端发送的完整extra_info JSON
        extra_info_json = request.form.get('extra_info')
        if extra_info_json:
            try:
                extra_info = json.loads(extra_info_json)
            except json.JSONDecodeError:
                extra_info = {}
        else:
            # 回退到旧版：从单独字段构建extra_info
            tour_name = request.form.get('tour_name', 'Tour Booking')
            extra_info = {
                'tour_name': tour_name,
                'departure_date': request.form.get('departure_date', ''),
                'end_date': request.form.get('end_date', ''),
                'itinerary': request.form.get('itinerary', ''),
                'pax_names': request.form.getlist('pax_names'),
                'leader_id': request.form.get('leader_id', ''),
                'adult_qty': int(request.form.get('adult_qty', 0) or 0),
                'adult_selling': float(request.form.get('adult_selling', 0) or 0),
                'adult_cost': float(request.form.get('adult_cost', 0) or 0),
                'child_qty': int(request.form.get('child_qty', 0) or 0),
                'child_selling': float(request.form.get('child_selling', 0) or 0),
                'child_cost': float(request.form.get('child_cost', 0) or 0),
                'infant_qty': int(request.form.get('infant_qty', 0) or 0),
                'infant_selling': float(request.form.get('infant_selling', 0) or 0),
                'infant_cost': float(request.form.get('infant_cost', 0) or 0),
                # 单房差
                'single_room_qty': int(request.form.get('single_room_qty', 0) or 0),
                'single_room_selling': float(request.form.get('single_room_selling', 0) or 0),
                'single_room_cost': float(request.form.get('single_room_cost', 0) or 0),
            }

        # 获取描述字段（前端自动生成）
        description = request.form.get('description', extra_info.get('tour_name', 'Tour Booking'))
        detailed_description = request.form.get('detailed_description', description)

        # 生成 pax_names_display
        from App_new.business.projects.models.project_member import ProjectMember
        pax_ids = [int(pid) for pid in extra_info.get('pax_names', []) if pid]
        if pax_ids:
            members = ProjectMember.query.filter(ProjectMember.id.in_(pax_ids)).all()
            pax_names_list = [f"{m.title} {m.member_name}" if m.title else m.member_name for m in members]
            extra_info['pax_names_display'] = ', '.join(pax_names_list)

        # 获取总售价和总成本
        selling_price = float(request.form.get('selling_price', 0)) if request.form.get('selling_price') else 0
        cost_price = float(request.form.get('cost_price', 0)) if request.form.get('cost_price') else 0

        # 如果是编辑现有REF
        if ref_id:
            ref = ProjectRef.query.get_or_404(ref_id)
            ref.description = description
            ref.detailed_description = detailed_description
            ref.supplier_id = (
                request.form.get('supplier_id')
                if request.form.get('supplier_id') and request.form.get('supplier_id') != '0'
                else None
            )
            ref.remarks = request.form.get('remarks')
            ref.status = request.form.get('status', 'confirmed')
            ref.selling_price = selling_price
            ref.cost_price = cost_price
            ref.extra_info = json.dumps(extra_info, ensure_ascii=False)
        else:
            # 创建新的REF
            header = ProjectHeader.query.get_or_404(header_id)
            ref_number = ProjectRef.generate_ref_number("")

            # 获取旅游团业务类型ID（按code查找，确保唯一性）
            tour_business_type = BusinessType.query.filter_by(code='tour').first()
            if not tour_business_type:
                flash('Tour business type not found', 'error')
                return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))

            ref = ProjectRef(
                header_id=header.id,
                ref_number=ref_number,
                ref_type_id=tour_business_type.id,
                description=description,
                detailed_description=detailed_description,
                supplier_id=(
                    request.form.get('supplier_id')
                    if request.form.get('supplier_id') and request.form.get('supplier_id') != '0'
                    else None
                ),
                remarks=request.form.get('remarks'),
                status=request.form.get('status', 'confirmed'),
                payment_status='unpaid',
                selling_price=selling_price,
                cost_price=cost_price,
                extra_info=json.dumps(extra_info, ensure_ascii=False)
            )
            db.session.add(ref)

        db.session.commit()
        return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))

    except Exception as e:
        db.session.rollback()
        flash(f'保存失败：{str(e)}', 'error')
        return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))


# 保险REF相关函数
@project_ref.route('/insurance/create/<int:header_id>', methods=['GET'])
@login_required
@staff_only
def create_insurance_ref(header_id):
    """创建保险REF页面"""
    try:
        header = ProjectHeader.query.get_or_404(header_id)

        # 员工等级权限检查
        if not can_access_project(header, current_user):
            flash('您没有权限访问此项目', 'error')
            return redirect(url_for('business_projects.list.list_projects'))

        # 检查是否有人员名单
        if header.members.count() == 0:
            flash('请先在人员名单中添加人员后再创建REF', 'warning')
            return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))

        # 获取供应商数据
        suppliers = CustomerCompany.query.filter(CustomerCompany.is_supplier == True).all()
        supplier_types = [bt.code for bt in BusinessType.query.filter_by(is_active=True).order_by(BusinessType.sort_order).all()]

        # 获取项目成员
        from App_new.business.projects.models.project_member import ProjectMember
        members = ProjectMember.query.filter_by(header_id=header_id).order_by(ProjectMember.id).all()

        return render_template('business/projects/project_ref/create_insurance_ref.html',
                             header_id=header_id,
                             suppliers=suppliers,
                             supplier_types=supplier_types,
                             members=members,
                             extra_info=None,
                             is_create=True,
                             has_invoice=False,
                             # 新建时开始日期默认当天（编辑页不传，避免给旧数据凭空补上今天）
                             today=datetime.now().strftime('%Y-%m-%d'))
    except Exception as e:
        flash(f'页面加载失败：{str(e)}', 'error')
        return redirect(url_for('business_projects.list.list_projects'))

@project_ref.route('/insurance/submit', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def submit_insurance_ref():
    """提交保险REF数据"""
    try:
        header_id = request.form.get('header_id')
        ref_id = request.form.get('ref_id')

        # 检查是否有前端发送的完整extra_info JSON
        extra_info_json = request.form.get('extra_info')
        if extra_info_json:
            try:
                extra_info = json.loads(extra_info_json)
            except json.JSONDecodeError:
                extra_info = {}
        else:
            # 回退到旧版：从单独字段构建extra_info
            extra_info = {
                'insurance_type': request.form.get('insurance_type', ''),
                'policy_number': request.form.get('policy_number', ''),
                'start_date': request.form.get('start_date', ''),
                'end_date': request.form.get('end_date', ''),
                'days': int(request.form.get('days', 0) or 0),
                'pax_names': request.form.getlist('pax_names'),
                'leader_id': request.form.get('leader_id', ''),
                'adult_qty': int(request.form.get('adult_qty', 0) or 0),
                'adult_selling': float(request.form.get('adult_selling', 0) or 0),
                'adult_cost': float(request.form.get('adult_cost', 0) or 0),
                'child_qty': int(request.form.get('child_qty', 0) or 0),
                'child_selling': float(request.form.get('child_selling', 0) or 0),
                'child_cost': float(request.form.get('child_cost', 0) or 0),
                'infant_qty': int(request.form.get('infant_qty', 0) or 0),
                'infant_selling': float(request.form.get('infant_selling', 0) or 0),
                'infant_cost': float(request.form.get('infant_cost', 0) or 0),
            }

        # 如果是编辑现有REF
        if ref_id:
            ref = ProjectRef.query.get_or_404(ref_id)
            # 更新REF基本信息
            description = request.form.get('description')
            if not description:
                description = ref.description or 'Insurance'
            ref.description = description
            ref.detailed_description = request.form.get('detailed_description', description)
            ref.supplier_id = request.form.get('supplier_id') if request.form.get('supplier_id') and request.form.get('supplier_id') != '0' else None
            ref.remarks = request.form.get('remarks')
            ref.status = request.form.get('status', 'confirmed')
            ref.payment_status = request.form.get('payment_status', 'unpaid')
            ref.selling_price = float(request.form.get('selling_price', 0)) if request.form.get('selling_price') else None
            ref.cost_price = float(request.form.get('cost_price', 0)) if request.form.get('cost_price') else None
            ref.extra_info = json.dumps(extra_info)
        else:
            # 创建新的REF
            header = ProjectHeader.query.get_or_404(header_id)
            ref_number = ProjectRef.generate_ref_number("")

            # 获取保险业务类型ID（按code查找，确保唯一性）
            insurance_business_type = BusinessType.query.filter_by(code='insurance').first()
            if not insurance_business_type:
                flash('未找到保险业务类型，请先创建', 'error')
                return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))

            description = request.form.get('description')
            if not description:
                description = 'Insurance'
            detailed_description = request.form.get('detailed_description', description)

            ref = ProjectRef(
                header_id=header.id,
                ref_number=ref_number,
                description=description,
                ref_type_id=insurance_business_type.id,
                detailed_description=detailed_description,
                supplier_id=request.form.get('supplier_id') if request.form.get('supplier_id') and request.form.get('supplier_id') != '0' else None,
                remarks=request.form.get('remarks'),
                status=request.form.get('status', 'confirmed'),
                payment_status=request.form.get('payment_status', 'unpaid'),
                selling_price=float(request.form.get('selling_price', 0)) if request.form.get('selling_price') else None,
                cost_price=float(request.form.get('cost_price', 0)) if request.form.get('cost_price') else None,
                extra_info=json.dumps(extra_info)
            )
            db.session.add(ref)

        db.session.commit()
        return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))
            
    except Exception as e:
        db.session.rollback()
        flash(f'保存失败：{str(e)}', 'error')
        return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))

# 交通REF相关函数
@project_ref.route('/transport/create/<int:header_id>', methods=['GET'])
@login_required
@staff_only
def create_transport_ref(header_id):
    """创建交通REF页面"""
    try:
        header = ProjectHeader.query.get_or_404(header_id)

        # 员工等级权限检查
        if not can_access_project(header, current_user):
            flash('您没有权限访问此项目', 'error')
            return redirect(url_for('business_projects.list.list_projects'))

        # 检查是否有人员名单
        if header.members.count() == 0:
            flash('请先在人员名单中添加人员后再创建REF', 'warning')
            return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))

        # 获取供应商数据（按名称排序）
        from sqlalchemy import func
        suppliers = CustomerCompany.query.filter(CustomerCompany.is_supplier == True).order_by(func.lower(CustomerCompany.company_name)).all()
        supplier_types = [bt.code for bt in BusinessType.query.filter_by(is_active=True).order_by(BusinessType.sort_order).all()]

        # 获取项目人员列表
        from App_new.business.projects.models.project_member import ProjectMember
        members = ProjectMember.query.filter_by(header_id=header_id).order_by(ProjectMember.id).all()

        return render_template('business/projects/project_ref/create_transport_ref.html',
                             header_id=header_id,
                             header=header,
                             suppliers=suppliers,
                             supplier_types=supplier_types,
                             members=members,
                             extra_info=None,
                             is_create=True,
                             has_invoice=False)
    except Exception as e:
        import traceback
        print(f"交通REF创建页面加载失败: {str(e)}")
        print(f"错误详情: {traceback.format_exc()}")
        flash(f'页面加载失败：{str(e)}', 'error')
        return redirect(url_for('business_projects.list.list_projects'))


@project_ref.route('/transport/submit', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def submit_transport_ref():
    """提交交通REF数据"""
    try:
        header_id = request.form.get('header_id')
        ref_id = request.form.get('ref_id')

        # 检查是否有前端发送的完整extra_info JSON
        extra_info_json = request.form.get('extra_info')
        if extra_info_json:
            try:
                extra_info = json.loads(extra_info_json)
            except json.JSONDecodeError:
                extra_info = {}
        else:
            # 回退到旧版：从单独字段构建extra_info
            pax_names = request.form.getlist('pax_names')
            pax_names = [int(x) for x in pax_names if x]
            leader_id = request.form.get('leader_id')
            leader_id = int(leader_id) if leader_id else None

            extra_info = {
                'transport_type': request.form.get('transport_type', ''),
                'start_point': request.form.get('start_point', ''),
                'end_point': request.form.get('end_point', ''),
                'departure_date': request.form.get('departure_date', ''),
                'departure_time': request.form.get('departure_time', ''),
                'confirmation_number': request.form.get('confirmation_number', ''),
                'pax_names': pax_names,
                'leader_id': leader_id,
                'adult_qty': int(request.form.get('adult_qty', 0) or 0),
                'adult_selling': float(request.form.get('adult_selling', 0) or 0),
                'adult_cost': float(request.form.get('adult_cost', 0) or 0),
                'child_qty': int(request.form.get('child_qty', 0) or 0),
                'child_selling': float(request.form.get('child_selling', 0) or 0),
                'child_cost': float(request.form.get('child_cost', 0) or 0),
                'infant_qty': int(request.form.get('infant_qty', 0) or 0),
                'infant_selling': float(request.form.get('infant_selling', 0) or 0),
                'infant_cost': float(request.form.get('infant_cost', 0) or 0),
            }

        # 获取description和detailed_description from frontend
        description = request.form.get('description', '').strip()
        detailed_description = request.form.get('detailed_description', '').strip()

        if not description:
            description = 'Transport'

        # 如果是编辑现有REF
        if ref_id:
            ref = ProjectRef.query.get_or_404(ref_id)
            ref.description = description
            ref.detailed_description = detailed_description or description
            ref.supplier_id = request.form.get('supplier_id') if request.form.get('supplier_id') and request.form.get('supplier_id') != '0' else None
            ref.remarks = request.form.get('remarks')
            ref.status = request.form.get('status', 'confirmed')
            ref.selling_price = float(request.form.get('selling_price', 0)) if request.form.get('selling_price') else 0
            ref.cost_price = float(request.form.get('cost_price', 0)) if request.form.get('cost_price') else 0
            ref.extra_info = json.dumps(extra_info, ensure_ascii=False)
        else:
            # 创建新的REF
            header = ProjectHeader.query.get_or_404(header_id)
            ref_number = ProjectRef.generate_ref_number("")

            # 获取交通业务类型ID（按code查找，确保唯一性）
            transport_business_type = BusinessType.query.filter_by(code='transport').first()
            if not transport_business_type:
                transport_business_type = BusinessType.query.filter_by(code='transfer').first()
            if not transport_business_type:
                transport_business_type = BusinessType(
                    code='transport',
                    name='交通',
                    description='交通服务',
                    sort_order=6,
                    is_active=True
                )
                db.session.add(transport_business_type)
                db.session.flush()

            ref = ProjectRef(
                header_id=header.id,
                ref_number=ref_number,
                description=description,
                ref_type_id=transport_business_type.id,
                detailed_description=detailed_description or description,
                supplier_id=request.form.get('supplier_id') if request.form.get('supplier_id') and request.form.get('supplier_id') != '0' else None,
                remarks=request.form.get('remarks'),
                status=request.form.get('status', 'confirmed'),
                payment_status='unpaid',
                selling_price=float(request.form.get('selling_price', 0)) if request.form.get('selling_price') else 0,
                cost_price=float(request.form.get('cost_price', 0)) if request.form.get('cost_price') else 0,
                extra_info=json.dumps(extra_info, ensure_ascii=False)
            )
            db.session.add(ref)

        db.session.commit()
        return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))

    except Exception as e:
        db.session.rollback()
        flash(f'保存失败：{str(e)}', 'error')
        return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))


@project_ref.route('/transport/edit/<int:ref_id>', methods=['GET', 'POST'])
@csrf.exempt
def edit_transport_ref(ref_id):
    """编辑交通REF"""
    ref = ProjectRef.query.get_or_404(ref_id)

    # 确保这是交通类型的REF
    business_type = BusinessType.query.get(ref.ref_type_id)
    if not business_type or (business_type.code not in ['transport', 'transfer'] and business_type.name != '交通'):
        flash('只能编辑交通类型的REF', 'error')
        return redirect(url_for('business_projects.detail.project_detail', project_id=ref.header_id))

    if request.method == 'POST':
        try:
            # 检查是否有前端发送的完整extra_info JSON
            extra_info_json = request.form.get('extra_info')
            if extra_info_json:
                try:
                    extra_info = json.loads(extra_info_json)
                except json.JSONDecodeError:
                    extra_info = {}
            else:
                # 回退到旧版：从单独字段构建extra_info
                pax_names = request.form.getlist('pax_names')
                pax_names = [int(x) for x in pax_names if x]
                leader_id = request.form.get('leader_id')
                leader_id = int(leader_id) if leader_id else None

                extra_info = {
                    'transport_type': request.form.get('transport_type', ''),
                    'start_point': request.form.get('start_point', ''),
                    'end_point': request.form.get('end_point', ''),
                    'departure_date': request.form.get('departure_date', ''),
                    'departure_time': request.form.get('departure_time', ''),
                    'confirmation_number': request.form.get('confirmation_number', ''),
                    'pax_names': pax_names,
                    'leader_id': leader_id,
                    'adult_qty': int(request.form.get('adult_qty', 0) or 0),
                    'adult_selling': float(request.form.get('adult_selling', 0) or 0),
                    'adult_cost': float(request.form.get('adult_cost', 0) or 0),
                    'child_qty': int(request.form.get('child_qty', 0) or 0),
                    'child_selling': float(request.form.get('child_selling', 0) or 0),
                    'child_cost': float(request.form.get('child_cost', 0) or 0),
                    'infant_qty': int(request.form.get('infant_qty', 0) or 0),
                    'infant_selling': float(request.form.get('infant_selling', 0) or 0),
                    'infant_cost': float(request.form.get('infant_cost', 0) or 0),
                }

            # 获取description和detailed_description from frontend
            description = request.form.get('description', '').strip()
            detailed_description = request.form.get('detailed_description', '').strip()

            if not description:
                description = ref.description or 'Transport'

            ref.description = description
            ref.detailed_description = detailed_description or description
            ref.supplier_id = request.form.get('supplier_id') if request.form.get('supplier_id') and request.form.get('supplier_id') != '0' else None
            ref.selling_price = float(request.form.get('selling_price', 0)) if request.form.get('selling_price') else 0
            ref.cost_price = float(request.form.get('cost_price', 0)) if request.form.get('cost_price') else 0
            ref.status = request.form.get('status') or 'confirmed'
            ref.remarks = request.form.get('remarks', '')
            ref.extra_info = json.dumps(extra_info, ensure_ascii=False)

            db.session.commit()
            return redirect(url_for('business_projects.detail.project_detail', project_id=ref.header_id))

        except Exception as e:
            db.session.rollback()
            flash(f'更新失败：{str(e)}', 'error')
            return redirect(url_for('business_projects.detail.project_detail', project_id=ref.header_id))

    # 获取供应商数据（按名称排序）
    from sqlalchemy import func
    suppliers = CustomerCompany.query.filter(CustomerCompany.is_supplier == True).order_by(func.lower(CustomerCompany.company_name)).all()
    supplier_types = [bt.code for bt in BusinessType.query.filter_by(is_active=True).order_by(BusinessType.sort_order).all()]

    # 解析交通专属信息
    extra_info = {}
    if ref and ref.extra_info:
        try:
            extra_info = json.loads(ref.extra_info)
        except json.JSONDecodeError:
            extra_info = {}

    # 获取项目人员列表
    from App_new.business.projects.models.project_member import ProjectMember
    members = ProjectMember.query.filter_by(header_id=ref.header_id).order_by(ProjectMember.id).all()

    # 获取项目头信息
    header = ProjectHeader.query.get(ref.header_id)

    # 检查是否有有效的发票（使用 get_invoices 方法，更可靠）
    has_invoice = len(ref.get_invoices()) > 0

    # 检查关联的EO是否已付款（排除已取消的）
    eo_paid = False
    if ref.eos and ref.eos.status not in ['void', 'cancelled']:
        if ref.eos.pay_amount or ref.eos.is_paid:
            eo_paid = True

    return render_template('business/projects/project_ref/create_transport_ref.html',
                         ref=ref,
                         header=header,
                         header_id=ref.header_id,
                         suppliers=suppliers,
                         supplier_types=supplier_types,
                         extra_info=extra_info,
                         members=members,
                         is_create=False,
                         has_invoice=has_invoice,
                         eo_paid=eo_paid)


@project_ref.route('/flight/edit/<int:ref_id>', methods=['GET'])
def edit_flight_ref(ref_id):
    """编辑机票REF页面"""
    from sqlalchemy.orm import joinedload

    # 直接查询REF，不需要预加载
    ref = ProjectRef.query.get_or_404(ref_id)

    # 检查是否有有效的发票（使用 get_invoices 方法，更可靠）
    has_invoice = len(ref.get_invoices()) > 0

    # 检查关联的EO是否已付款（排除已取消的）
    eo_paid = False
    if ref.eos and ref.eos.status not in ['void', 'cancelled']:
        if ref.eos.pay_amount or ref.eos.is_paid:
            eo_paid = True

    # 获取供应商数据
    suppliers = CustomerCompany.query.filter(CustomerCompany.is_supplier == True).all()
    # 动态获取供应商类型（从 BusinessType 表）
    supplier_types = [bt.code for bt in BusinessType.query.filter_by(is_active=True).order_by(BusinessType.sort_order).all()]

    # 行程变更记录（仅改行程模式留下的），新的在前
    change_logs = ProjectRefChangeLog.query.filter_by(ref_id=ref.id).order_by(
        ProjectRefChangeLog.created_at.desc(), ProjectRefChangeLog.id.desc()).all()

    # 当没有乘客数据但REF有价格时，创建回退乘客
    fallback_passenger = None
    if not ref.flight_passengers and ref.selling_price:
        # 从extra_info获取客户名
        client_name = ''
        if ref.extra_info:
            try:
                extra = json.loads(ref.extra_info)
                client_name = extra.get('client_name', '')
                # 移除称谓后缀
                for suffix in [' MR', ' MS', ' MRS', ' MISS']:
                    if client_name.endswith(suffix):
                        client_name = client_name[:-len(suffix)]
                        break
            except (json.JSONDecodeError, TypeError):
                pass
        fallback_passenger = {
            'name': client_name,
            'selling_price': float(ref.selling_price) if ref.selling_price else 0,
            'cost_price': float(ref.cost_price) if ref.cost_price else 0
        }

    return render_template('business/projects/project_ref/create_flight_ref.html',
                          header_id=ref.header_id,
                          ref_id=ref.id,
                         ref=ref,
                          suppliers=suppliers,
                          supplier_types=supplier_types,
                          has_invoice=has_invoice,
                          eo_paid=eo_paid,
                          itinerary_only=eo_paid,
                          change_logs=change_logs,
                          fallback_passenger=fallback_passenger)


# 允许通过 API 局部更新的航段字段白名单（不含日期/机场等关键字段，避免破坏航段结构）
# 注意：PNR / 票号 / 座位 / 行李不在此白名单——它们是「乘客×航段」级的，
# 请用 /flight/passenger/<id>/update 写（航段级的同名旧字段已废弃，写了也不显示）。
_SEGMENT_PATCHABLE_FIELDS = {
    'departure_terminal': 50,
    'arrival_terminal': 50,
    'airline_name': 50,
    'cabin_class': 20,
}


@project_ref.route('/flight/<int:ref_id>/segments', methods=['GET'])
@login_required
@staff_only
def list_flight_segments(ref_id):
    """返回某 REF 下所有航段（含 id、路线、现有航站楼等）

    供 AI agent / 自动化先取到 segment_id 与当前值，再调用
    /flight/segment/<id>/update 做局部更新。
    """
    ref = ProjectRef.query.get_or_404(ref_id)
    header = ProjectHeader.query.get_or_404(ref.header_id)
    if not can_access_project(header, current_user):
        return jsonify({'success': False, 'error': '您没有权限访问此REF'}), 403

    segments = ProjectFlightSegment.query.filter_by(ref_id=ref.id) \
        .order_by(ProjectFlightSegment.departure_time).all()

    return jsonify({
        'success': True,
        'ref_id': ref.id,
        'count': len(segments),
        'segments': [s.to_dict() for s in segments],
    })


@project_ref.route('/flight/segment/<int:segment_id>/update', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def update_flight_segment_field(segment_id):
    """局部更新单个航段的非关键字段（航站楼、航司、舱位等级）

    设计目的：供 AI agent / 浏览器自动化精确修改某个航段字段，
    避免走整张机票表单的「删除全部航段再重建」流程（任一航段日期/机场缺失会丢段）。

    请求体 JSON: {"departure_terminal": "T3", "arrival_terminal": "T2", ...}
    只更新传入且在白名单内的字段（departure_terminal/arrival_terminal/airline_name/cabin_class）；超长按字段上限截断。
    返回更新后的航段 to_dict()。

    注意：座位 / 票号 / PNR / 行李 不在这里——它们是「乘客×航段」级的，
    请改用 POST /flight/passenger/<passenger_id>/update
    传 {"segment_id": <本航段id>, "seat": "58A"}（航段级同名旧字段已废弃，写了也不显示）。
    """
    segment = ProjectFlightSegment.query.get_or_404(segment_id)

    # 权限检查：通过航段 → REF → header 校验
    ref = ProjectRef.query.get_or_404(segment.ref_id)
    header = ProjectHeader.query.get_or_404(ref.header_id)
    if not can_access_project(header, current_user):
        return jsonify({'success': False, 'error': '您没有权限修改此航段'}), 403

    # 已付款的 EO 不允许编辑（与表单提交逻辑保持一致）
    if ref.has_paid_eo():
        return jsonify({'success': False, 'error': '此REF的EO已付款，不能编辑'}), 403

    data = request.get_json(silent=True) or {}

    updated = {}
    for field, max_len in _SEGMENT_PATCHABLE_FIELDS.items():
        if field not in data:
            continue
        raw = data[field]
        # 允许显式置空（None 或空串 → NULL）
        if raw is None or str(raw).strip() == '':
            value = None
        else:
            value = str(raw).strip()[:max_len]
        setattr(segment, field, value)
        updated[field] = value

    if not updated:
        # 常见误用：把座位/票号/PNR/行李（乘客×航段级）发到航段接口。明确指路，别只甩白名单。
        misrouted = [f for f in ('seat', 'ticket_number', 'pnr', 'baggage') if f in data]
        if misrouted:
            return jsonify({
                'success': False,
                'error': '%s 是「乘客×航段」级字段，不能走航段接口；请改用 '
                         'POST /flight/passenger/<passenger_id>/update，传 '
                         '{"segment_id": %s, "%s": "..."}（或 segments 数组批量）。'
                         % ('/'.join(misrouted), segment_id, misrouted[0]),
                'segment_id': segment_id,
                'ref_id': ref.id,
                'hint_endpoint': '/projects/ref/flight/passenger/<passenger_id>/update',
            }), 400
        return jsonify({'success': False, 'error': '没有可更新的字段（白名单：%s）'
                        % ', '.join(_SEGMENT_PATCHABLE_FIELDS.keys())}), 400

    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': '保存失败: %s' % str(e)}), 500

    return jsonify({'success': True, 'updated': updated, 'segment': segment.to_dict()})


# 允许通过 API 局部更新的乘客字段白名单
# 注意：不含 selling_price/cost_price——价格会影响 REF 级别合计(ref.selling_price/cost_price)，
# 单独改会与合计脱钩，价格仍须走完整机票表单。
_PASSENGER_PATCHABLE_FIELDS = {
    'ticket_number': 50,
    'pnr': 10,
    'baggage': 50,
    'passport_number': 20,
}

# 「乘客×航段」格子上可更新的字段（留空 = 继承乘客级默认值）
_CELL_PATCHABLE_FIELDS = {
    'pnr': 10,
    'ticket_number': 50,
    'seat': 10,
    'baggage': 50,
}


class _TicketingError(Exception):
    """票务写入的入参错误，带 HTTP 状态码（供 jsonify 直接返回）"""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


def _apply_passenger_defaults(passenger, data):
    """写乘客级默认值（白名单内的字段），返回 {字段: 新值}

    传 None 或空串 = 显式置空。
    """
    updated = {}
    for field, max_len in _PASSENGER_PATCHABLE_FIELDS.items():
        if field not in data:
            continue
        raw = data[field]
        value = None if raw is None or str(raw).strip() == '' else str(raw).strip()[:max_len]
        setattr(passenger, field, value)
        updated[field] = value
    return updated


def _apply_cell_patches(passenger, ref_id, seg_ids, patches):
    """写「乘客×航段」格子，返回本次动过的格子列表

    元素是 ProjectFlightPassengerSegment 对象（commit 后才有 id，调用方负责序列化），
    或 {'segment_id': X, 'cleared': True}（四个字段被清空、整行已删除）。
    """
    if not isinstance(patches, list):
        raise _TicketingError('segments 必须是数组')

    touched_cells = []
    for patch in patches:
        if not isinstance(patch, dict):
            raise _TicketingError('segments 的元素必须是对象')
        try:
            segment_id = int(patch.get('segment_id'))
        except (TypeError, ValueError):
            raise _TicketingError('segments 的元素缺少 segment_id')
        if segment_id not in seg_ids:
            raise _TicketingError('segment_id %s 不属于该乘客所在的 REF' % segment_id)

        cell = passenger.cell_for(segment_id)
        if cell is None:
            cell = ProjectFlightPassengerSegment(
                ref_id=ref_id, passenger_id=passenger.id, segment_id=segment_id)
            passenger.segment_cells.append(cell)

        touched = False
        for field, max_len in _CELL_PATCHABLE_FIELDS.items():
            if field not in patch:
                continue
            raw = patch[field]
            value = None if raw is None or str(raw).strip() == '' else str(raw).strip()[:max_len]
            setattr(cell, field, value)
            touched = True

        if not touched:
            continue
        # 四个字段全被清空 -> 这个格子没有任何覆盖值了，直接删掉，别留空行
        if cell.is_empty():
            passenger.segment_cells.remove(cell)
            touched_cells.append({'segment_id': segment_id, 'cleared': True})
        else:
            touched_cells.append(cell)
    return touched_cells


def _serialize_cells(cells):
    """commit 之后再序列化（新建的格子那时才有 id）"""
    return [c if isinstance(c, dict) else c.to_dict() for c in cells]


def _ref_segment_ids(ref_id):
    """该 REF 下所有航段 id 的集合"""
    return {
        sid for (sid,) in ProjectFlightSegment.query
        .filter_by(ref_id=ref_id)
        .with_entities(ProjectFlightSegment.id).all()
    }


@project_ref.route('/flight/<int:ref_id>/passengers', methods=['GET'])
@login_required
@staff_only
def list_flight_passengers(ref_id):
    """返回某 REF 下所有乘客（含 id、姓名、票号/PNR/行李/护照等）

    供 AI agent / 自动化先取到 passenger_id 与当前值，再调用
    /flight/passenger/<id>/update 做局部更新。
    """
    ref = ProjectRef.query.get_or_404(ref_id)
    header = ProjectHeader.query.get_or_404(ref.header_id)
    if not can_access_project(header, current_user):
        return jsonify({'success': False, 'error': '您没有权限访问此REF'}), 403

    passengers = ProjectFlightPassenger.query.filter_by(ref_id=ref.id) \
        .order_by(ProjectFlightPassenger.id).all()

    return jsonify({
        'success': True,
        'ref_id': ref.id,
        'count': len(passengers),
        'passengers': [p.to_dict() for p in passengers],
    })


@project_ref.route('/flight/passenger/<int:passenger_id>/update', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def update_flight_passenger_field(passenger_id):
    """局部更新单个乘客的非关键字段（票号、PNR、行李额、护照号）

    设计目的：与航段更新接口对称，供 AI agent / 浏览器自动化精确修改乘客字段，
    避免走整张机票表单的「删除全部乘客再重建」流程（任一乘客姓名缺失会丢人）。

    请求体 JSON: {"ticket_number": "999-...", "pnr": "ABC123", ...}
    只更新传入且在白名单内的字段；超长按字段上限截断；价格字段不在白名单内。
    这里写的是「乘客级默认值」——该乘客所有航段共用，除非下面的格子单独覆盖。

    分航段的 PNR / 票号 / 座位 / 行李（乘客×航段 格子）走同一个接口：
      - 批量: {"segments": [{"segment_id": 123, "seat": "53K"},
                            {"segment_id": 124, "seat": "12A", "pnr": "XYZ789"}]}
      - 单个: {"segment_id": 123, "seat": "53K"}
    格子字段传 null 或空串 = 清空覆盖值，回落到乘客级默认值。
    注意：这四个字段不能走 /flight/segment/<id>/update（那是航段级、全体乘客共用的
    废弃字段，写了也不显示）。
    返回更新后的乘客 to_dict()（含 segments 格子）。
    """
    passenger = ProjectFlightPassenger.query.get_or_404(passenger_id)

    # 权限检查：通过乘客 → REF → header 校验
    ref = ProjectRef.query.get_or_404(passenger.ref_id)
    header = ProjectHeader.query.get_or_404(ref.header_id)
    if not can_access_project(header, current_user):
        return jsonify({'success': False, 'error': '您没有权限修改此乘客'}), 403

    # 已付款的 EO 不允许编辑（与表单提交逻辑保持一致）
    if ref.has_paid_eo():
        return jsonify({'success': False, 'error': '此REF的EO已付款，不能编辑'}), 403

    data = request.get_json(silent=True) or {}

    updated = _apply_passenger_defaults(passenger, data)

    # 分航段的 PNR/票号/座位/行李（乘客×航段 格子），支持两种写法：
    #   1) 批量: {"segments": [{"segment_id": 123, "seat": "53K", "pnr": "XYZ789"}, ...]}
    #   2) 单个: {"segment_id": 123, "seat": "53K"}
    cell_patches = data.get('segments')
    if cell_patches is None and 'segment_id' in data:
        cell_patches = [data]
    if cell_patches is not None:
        try:
            touched = _apply_cell_patches(passenger, ref.id, _ref_segment_ids(ref.id), cell_patches)
        except _TicketingError as e:
            db.session.rollback()
            return jsonify({'success': False, 'error': e.message}), e.status
        if touched:
            updated['segments'] = touched

    if not updated:
        return jsonify({'success': False,
                        'error': '没有可更新的字段（乘客级白名单：%s；分航段用 segments 或 segment_id + %s）'
                                 % (', '.join(_PASSENGER_PATCHABLE_FIELDS.keys()),
                                    '/'.join(_CELL_PATCHABLE_FIELDS.keys()))}), 400

    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': '保存失败: %s' % str(e)}), 500

    if 'segments' in updated:
        updated['segments'] = _serialize_cells(updated['segments'])

    return jsonify({'success': True, 'updated': updated, 'passenger': passenger.to_dict()})


@project_ref.route('/flight/<int:ref_id>/ticketing', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def update_flight_ticketing(ref_id):
    """一次性灌入整个 REF 的「乘客×航段」票务矩阵（PNR / 票号 / 座位 / 行李）

    供 Hermes 等自动化补行程单：拿到 REF 后一个请求写完所有乘客的所有航段，
    不用按乘客循环调 /flight/passenger/<id>/update。

    乘客可用 passenger_id 指定，也可用 name 按姓名匹配（大小写与首尾空格不敏感；
    同名多人时报错，请改用 passenger_id）。航段一律用 segment_id，先 GET
    /flight/<ref_id>/segments 拿。

    请求体 JSON：
    {
      "replace": false,          // 可选，true = 先清空这些乘客的所有旧格子再写（整份覆盖）
      "passengers": [
        {
          "name": "HONG YING",              // 或 "passenger_id": 1375
          "pnr": "ABC123",                  // 乘客级默认值，该乘客所有航段共用
          "ticket_number": "784-1234567890",
          "baggage": "23KG",
          "passport_number": "E12345678",
          "segments": [                     // 分航段覆盖；字段留空则继承上面的默认值
            {"segment_id": 1664, "seat": "12A"},
            {"segment_id": 1665, "seat": "3C", "pnr": "ZZZ999", "baggage": "30KG"}
          ]
        }
      ]
    }

    返回 {"success": true, "ref_id": ..., "passengers": [更新后的乘客 to_dict()]}。
    任一乘客出错则整批回滚，不会写一半。
    """
    ref = ProjectRef.query.get_or_404(ref_id)
    header = ProjectHeader.query.get_or_404(ref.header_id)
    if not can_access_project(header, current_user):
        return jsonify({'success': False, 'error': '您没有权限修改此REF'}), 403

    if ref.has_paid_eo():
        return jsonify({'success': False, 'error': '此REF的EO已付款，不能编辑'}), 403

    data = request.get_json(silent=True) or {}
    items = data.get('passengers')
    if not isinstance(items, list) or not items:
        return jsonify({'success': False, 'error': 'passengers 不能为空'}), 400

    all_passengers = ProjectFlightPassenger.query.filter_by(ref_id=ref.id).all()
    seg_ids = _ref_segment_ids(ref.id)
    replace = bool(data.get('replace'))

    def _match(item):
        """按 passenger_id 或 name 找到该 REF 下的乘客"""
        pid = item.get('passenger_id')
        if pid not in (None, ''):
            for p in all_passengers:
                if p.id == int(pid):
                    return p
            raise _TicketingError('passenger_id %s 不属于该 REF' % pid)

        name = (item.get('name') or '').strip().lower()
        if not name:
            raise _TicketingError('每个乘客必须给出 passenger_id 或 name')
        hits = [p for p in all_passengers if (p.name or '').strip().lower() == name]
        if not hits:
            raise _TicketingError('该 REF 下没有叫「%s」的乘客' % item.get('name'))
        if len(hits) > 1:
            raise _TicketingError('该 REF 下有多位乘客叫「%s」，请改用 passenger_id' % item.get('name'))
        return hits[0]

    touched_passengers = []
    try:
        for item in items:
            if not isinstance(item, dict):
                raise _TicketingError('passengers 的元素必须是对象')
            passenger = _match(item)

            if replace:
                # 整份覆盖：先清掉该乘客所有旧格子，避免上一次写的值残留。
                # 必须立刻 flush 把 DELETE 发出去——否则同一个 (passenger_id, segment_id)
                # 的新格子会先 INSERT，撞上唯一约束。
                passenger.segment_cells.clear()
                db.session.flush()

            _apply_passenger_defaults(passenger, item)
            _apply_cell_patches(passenger, ref.id, seg_ids, item.get('segments') or [])
            touched_passengers.append(passenger)
    except (_TicketingError, ValueError) as e:
        db.session.rollback()
        status = getattr(e, 'status', 400)
        return jsonify({'success': False, 'error': str(e)}), status

    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': '保存失败: %s' % str(e)}), 500

    return jsonify({
        'success': True,
        'ref_id': ref.id,
        'passengers': [p.to_dict() for p in touched_passengers],
    })


@project_ref.route('/flight/detail/<int:ref_id>', methods=['GET'])
def flight_ref_detail(ref_id):
    """机票REF详情页面"""
    ref = ProjectRef.query.get_or_404(ref_id)
    
    # 获取同一个header下的上一个和下一个REF
    prev_ref = ProjectRef.query.filter(
        ProjectRef.header_id == ref.header_id,
        ProjectRef.id < ref_id
    ).order_by(ProjectRef.id.desc()).first()
    
    next_ref = ProjectRef.query.filter(
        ProjectRef.header_id == ref.header_id,
        ProjectRef.id > ref_id
    ).order_by(ProjectRef.id.asc()).first()
    
    return render_template('business/projects/project_ref/flight_ref_detail.html', 
                         ref=ref, 
                         prev_ref=prev_ref, 
                         next_ref=next_ref)

@project_ref.route('/hotel/detail/<int:ref_id>', methods=['GET'])
def hotel_ref_detail(ref_id):
    """酒店REF详情页面"""
    ref = ProjectRef.query.get_or_404(ref_id)
    
    # 获取业务类型名称
    business_type = BusinessType.query.get(ref.ref_type_id)
    ref_type_name = business_type.name if business_type else None
    
    # 获取供应商名称
    supplier = CustomerCompany.query.get(ref.supplier_id) if ref.supplier_id else None
    supplier_name = supplier.company_name if supplier else None
    
    return render_template('business/projects/project_ref/hotel_ref_detail.html', 
                         ref=ref, 
                         ref_type_name=ref_type_name,
                         supplier_name=supplier_name)

@project_ref.route('/visa/detail/<int:ref_id>', methods=['GET'])
def visa_ref_detail(ref_id):
    """签证REF详情页面"""
    ref = ProjectRef.query.get_or_404(ref_id)

    # 解析签证专属信息（extra_info 中已不再存 country/visa_type/visa_name/pax_names_display）
    visa_info = {}
    if ref.extra_info:
        try:
            visa_info = json.loads(ref.extra_info)
        except json.JSONDecodeError:
            visa_info = {}

    # 合并关联 VisaProject 的共享字段（兼容未迁移的旧数据：setdefault 不会覆盖）
    visa_project = VisaProject.query.filter_by(ref_id=ref.id).first()
    if visa_project:
        visa_info.setdefault('country', visa_project.country or '')
        visa_info.setdefault('visa_type', visa_project.visa_type or '')
        visa_info.setdefault('pax_names_display', visa_project.applicant_name or '')

    # 归一化 country 字段（历史混合格式 -> country_name_EN.upper()）
    countries = VisaCountries.query.order_by(VisaCountries.country_name_CN).all()
    visa_info['country'] = _normalize_country_for_display(visa_info.get('country'), countries)

    # 获取业务类型名称
    business_type = BusinessType.query.get(ref.ref_type_id)
    ref_type_name = business_type.name if business_type else None

    # 获取供应商名称
    supplier = CustomerCompany.query.get(ref.supplier_id) if ref.supplier_id else None
    supplier_name = supplier.company_name if supplier else None

    return render_template('business/projects/project_ref/visa_ref_detail.html',
                         ref=ref,
                         visa_info=visa_info,
                         countries=countries,
                         ref_type_name=ref_type_name,
                         supplier_name=supplier_name)

@project_ref.route('/visa/edit/<int:ref_id>', methods=['GET', 'POST'])
@csrf.exempt
def edit_visa_ref(ref_id):
    """编辑签证REF"""
    ref = ProjectRef.query.get_or_404(ref_id)
    
    # 确保这是签证类型的REF
    business_type = BusinessType.query.get(ref.ref_type_id)
    if not business_type or business_type.name != '签证':
        flash('只能编辑签证类型的REF', 'error')
        return redirect(url_for('business_projects.detail.project_detail', project_id=ref.header_id))
    
    if request.method == 'POST':
        try:
            # 检查是否有前端发送的完整extra_info JSON
            extra_info_json = request.form.get('extra_info')
            if extra_info_json:
                try:
                    extra_info = json.loads(extra_info_json)
                except json.JSONDecodeError:
                    extra_info = {}
            else:
                # 回退到旧版：从单独字段构建extra_info
                pax_names = request.form.getlist('pax_names')
                pax_names = [int(x) for x in pax_names if x]
                leader_id = request.form.get('leader_id')
                leader_id = int(leader_id) if leader_id else None

                extra_info = {
                    'visa_name': request.form.get('visa_name', ''),
                    'country': request.form.get('country', ''),
                    'visa_type': request.form.get('visa_type', ''),
                    'pax_names': pax_names,
                    'leader_id': leader_id,
                    'departure_date': request.form.get('departure_date', ''),
                    'adult_qty': int(request.form.get('adult_qty', 0) or 0),
                    'adult_selling': float(request.form.get('adult_selling', 0) or 0),
                    'adult_cost': float(request.form.get('adult_cost', 0) or 0),
                    'child_qty': int(request.form.get('child_qty', 0) or 0),
                    'child_selling': float(request.form.get('child_selling', 0) or 0),
                    'child_cost': float(request.form.get('child_cost', 0) or 0),
                    'infant_qty': int(request.form.get('infant_qty', 0) or 0),
                    'infant_selling': float(request.form.get('infant_selling', 0) or 0),
                    'infant_cost': float(request.form.get('infant_cost', 0) or 0),
                }

            # 获取描述字段（前端自动生成）
            description = request.form.get('description') or 'Visa Application'
            detailed_description = request.form.get('detailed_description', description)

            # 申请人显示串写回 extra_info（REF 自己持有全部业务字段）
            applicant_display = _build_pax_names_display(extra_info.get('pax_names', []))
            if applicant_display:
                extra_info['pax_names_display'] = applicant_display

            # extra_info 保留全部键（历史教训：不再剔除任何键）
            extra_info_for_ref = {k: v for k, v in extra_info.items() if k not in _VISA_SHARED_EXTRA_KEYS}

            # 更新REF数据
            ref.description = description
            ref.detailed_description = detailed_description
            ref.supplier_id = request.form.get('supplier_id') if request.form.get('supplier_id') and request.form.get('supplier_id') != '0' else None
            ref.selling_price = float(request.form.get('selling_price', 0)) if request.form.get('selling_price') else 0
            ref.cost_price = float(request.form.get('cost_price', 0)) if request.form.get('cost_price') else 0
            ref.status = request.form.get('status') or 'confirmed'
            ref.remarks = request.form.get('remarks', '')
            ref.extra_info = json.dumps(extra_info_for_ref, ensure_ascii=False)

            # 同步已关联的签证项目（不会新建；签证项目由签证管理模块创建）
            _sync_visa_project_for_ref(ref)

            # 提交数据库更改
            db.session.commit()
            return redirect(url_for('business_projects.detail.project_detail', project_id=ref.header_id))
            
        except Exception as e:
            db.session.rollback()
            flash(f'更新失败：{str(e)}', 'error')
            return redirect(url_for('business_projects.detail.project_detail', project_id=ref.header_id))
    
    # 获取供应商数据（按名称排序）
    from sqlalchemy import func
    suppliers = CustomerCompany.query.filter(CustomerCompany.is_supplier == True).order_by(func.lower(CustomerCompany.company_name)).all()
    supplier_types = [bt.code for bt in BusinessType.query.filter_by(is_active=True).order_by(BusinessType.sort_order).all()]

    # 获取所有国家数据
    countries = VisaCountries.query.order_by(VisaCountries.country_name_CN).all()

    # 解析签证专属信息（extra_info 中已不再存 country/visa_type/visa_name/pax_names_display）
    visa_info = {}
    if ref and ref.extra_info:
        try:
            visa_info = json.loads(ref.extra_info)
        except json.JSONDecodeError:
            visa_info = {}

    # 从关联的 VisaProject 读取共享字段（国家、签证类型、申请人显示串）
    visa_project = VisaProject.query.filter_by(ref_id=ref.id).first()
    if visa_project:
        # 写入 visa_info 字典供模板回填，不覆盖已有（兼容未迁移的旧数据）
        visa_info.setdefault('country', visa_project.country or '')
        visa_info.setdefault('visa_type', visa_project.visa_type or '')
        visa_info.setdefault('pax_names_display', visa_project.applicant_name or '')
        # 出发日期缺失时回填预估日期
        if not (visa_info.get('departure_date') or '').strip() and visa_project.estimated_date:
            visa_info['departure_date'] = visa_project.estimated_date.isoformat()

    # 国家缺失时，按签证类型反查对应国家（自动创建的签证REF常缺国家）
    if not (visa_info.get('country') or '').strip() and (visa_info.get('visa_type') or '').strip():
        from App_new.business.visa.models.Visamodels import VisaTypes as _VisaTypes
        vt_rec = _VisaTypes.query.filter_by(visa_type=visa_info.get('visa_type').strip()).first()
        if vt_rec and vt_rec.country and vt_rec.country.country_name_EN:
            visa_info['country'] = vt_rec.country.country_name_EN

    # 归一化 country 字段（历史混合格式 -> country_name_EN.upper()，与下拉 value 对齐）
    visa_info['country'] = _normalize_country_for_display(visa_info.get('country'), countries)

    # 获取项目人员列表
    from App_new.business.projects.models.project_member import ProjectMember
    members = ProjectMember.query.filter_by(header_id=ref.header_id).order_by(ProjectMember.id).all()

    # 获取项目头信息
    header = ProjectHeader.query.get(ref.header_id)

    # 检查是否有有效的发票（使用 get_invoices 方法，更可靠）
    has_invoice = len(ref.get_invoices()) > 0

    # 检查关联的EO是否已付款（排除已取消的）
    eo_paid = False
    if ref.eos and ref.eos.status not in ['void', 'cancelled']:
        if ref.eos.pay_amount or ref.eos.is_paid:
            eo_paid = True

    # 加载 VisaTypes 并按"归一化国家 key"分组（供前端切国家时动态刷新）
    # 每项是 {value, display}：value 是中文（存储用），display 优先英文
    from App_new.business.visa.models.Visamodels import VisaTypes
    all_types = VisaTypes.query.join(VisaCountries).order_by(
        VisaCountries.country_name_CN, VisaTypes.visa_type
    ).all()
    visa_types_by_country = {}
    for vt in all_types:
        key = (vt.country.country_name_EN or '').upper()
        visa_types_by_country.setdefault(key, []).append({
            'value': vt.visa_type,
            'display': vt.visa_type_en or vt.visa_type,
        })

    # 当前已选国家对应的 visa_types（用于初始渲染）
    current_country_key = (visa_info.get('country') or '').upper()
    visa_types = visa_types_by_country.get(current_country_key, [])

    return render_template('business/projects/project_ref/create_visa_ref.html',
                         ref=ref,
                         header=header,
                         header_id=ref.header_id,
                         suppliers=suppliers,
                         supplier_types=supplier_types,
                         countries=countries,
                         visa_info=visa_info,
                         extra_info=visa_info,
                         visa_types=visa_types,
                         visa_types_by_country=visa_types_by_country,
                         members=members,
                         is_create=False,
                         has_invoice=has_invoice,
                         eo_paid=eo_paid)

@project_ref.route('/tour/detail/<int:ref_id>', methods=['GET'])
def tour_ref_detail(ref_id):
    """旅游团REF详情页面"""
    ref = ProjectRef.query.get_or_404(ref_id)
    
    # 获取业务类型名称
    business_type = BusinessType.query.get(ref.ref_type_id)
    ref_type_name = business_type.name if business_type else None
    
    # 获取供应商名称
    supplier = CustomerCompany.query.get(ref.supplier_id) if ref.supplier_id else None
    supplier_name = supplier.company_name if supplier else None
    
    return render_template('business/projects/project_ref/tour_ref_detail.html', 
                         ref=ref, 
                         ref_type_name=ref_type_name,
                         supplier_name=supplier_name)

@project_ref.route('/insurance/detail/<int:ref_id>', methods=['GET'])
def insurance_ref_detail(ref_id):
    """保险REF详情页面"""
    ref = ProjectRef.query.get_or_404(ref_id)
    
    # 获取业务类型名称
    business_type = BusinessType.query.get(ref.ref_type_id)
    ref_type_name = business_type.name if business_type else None
    
    # 获取供应商名称
    supplier = CustomerCompany.query.get(ref.supplier_id) if ref.supplier_id else None
    supplier_name = supplier.company_name if supplier else None
    
    return render_template('business/projects/project_ref/insurance_ref_detail.html', 
                         ref=ref, 
                         ref_type_name=ref_type_name,
                         supplier_name=supplier_name)

@project_ref.route('/transport/detail/<int:ref_id>', methods=['GET'])
def transport_ref_detail(ref_id):
    """交通REF详情页面"""
    ref = ProjectRef.query.get_or_404(ref_id)
        
    # 获取业务类型名称
    business_type = BusinessType.query.get(ref.ref_type_id)
    ref_type_name = business_type.name if business_type else None
    
    # 获取供应商名称
    supplier = CustomerCompany.query.get(ref.supplier_id) if ref.supplier_id else None
    supplier_name = supplier.company_name if supplier else None
    
    return render_template('business/projects/project_ref/transport_ref_detail.html', 
                         ref=ref,
                         ref_type_name=ref_type_name,
                         supplier_name=supplier_name)


# 景点/活动REF相关函数
@project_ref.route('/attraction/create/<int:header_id>', methods=['GET'])
@login_required
@staff_only
def create_attraction_ref(header_id):
    """创建景点/活动REF页面"""
    try:
        header = ProjectHeader.query.get_or_404(header_id)

        # 员工等级权限检查
        if not can_access_project(header, current_user):
            flash('您没有权限访问此项目', 'error')
            return redirect(url_for('business_projects.list.list_projects'))

        # 检查是否有人员名单
        if header.members.count() == 0:
            flash('请先在人员名单中添加人员后再创建REF', 'warning')
            return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))

        # 获取供应商数据
        suppliers = CustomerCompany.query.filter(CustomerCompany.is_supplier == True).all()
        supplier_types = [bt.code for bt in BusinessType.query.filter_by(is_active=True).order_by(BusinessType.sort_order).all()]

        # 获取项目人员列表
        from App_new.business.projects.models.project_member import ProjectMember
        members = ProjectMember.query.filter_by(header_id=header_id).order_by(ProjectMember.id).all()

        return render_template('business/projects/project_ref/create_attraction_ref.html',
                             header_id=header_id,
                             header=header,
                             suppliers=suppliers,
                             supplier_types=supplier_types,
                             members=members,
                             extra_info=None,
                             is_create=True,
                             has_invoice=False,
                             # 新建时游览日期默认当天（编辑页不传，避免给旧数据凭空补上今天）
                             today=datetime.now().strftime('%Y-%m-%d'))
    except Exception as e:
        flash(f'页面加载失败：{str(e)}', 'error')
        return redirect(url_for('business_projects.list.list_projects'))


@project_ref.route('/attraction/submit', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def submit_attraction_ref():
    """提交景点/活动REF数据"""
    try:
        header_id = request.form.get('header_id')
        ref_id = request.form.get('ref_id')

        # 检查是否有前端发送的完整extra_info JSON
        extra_info_json = request.form.get('extra_info')
        if extra_info_json:
            try:
                extra_info = json.loads(extra_info_json)
            except json.JSONDecodeError:
                extra_info = {}
        else:
            # 回退到旧版：从单独字段构建extra_info
            pax_names = request.form.getlist('pax_names')
            pax_names = [int(x) for x in pax_names if x]
            leader_id = request.form.get('leader_id')
            leader_id = int(leader_id) if leader_id else None

            extra_info = {
                'attraction_type': request.form.get('attraction_type', ''),
                'attraction_name': request.form.get('attraction_name', ''),
                'location': request.form.get('location', ''),
                'visit_date': request.form.get('visit_date', ''),
                'time_slot': request.form.get('time_slot', ''),
                'ticket_type': request.form.get('ticket_type', ''),
                'confirmation_number': request.form.get('confirmation_number', ''),
                'pax_names': pax_names,
                'leader_id': leader_id,
                'adult_qty': int(request.form.get('adult_qty', 0) or 0),
                'adult_selling': float(request.form.get('adult_selling', 0) or 0),
                'adult_cost': float(request.form.get('adult_cost', 0) or 0),
                'child_qty': int(request.form.get('child_qty', 0) or 0),
                'child_selling': float(request.form.get('child_selling', 0) or 0),
                'child_cost': float(request.form.get('child_cost', 0) or 0),
                'infant_qty': int(request.form.get('infant_qty', 0) or 0),
                'infant_selling': float(request.form.get('infant_selling', 0) or 0),
                'infant_cost': float(request.form.get('infant_cost', 0) or 0),
            }

        # 获取description和detailed_description from frontend
        description = request.form.get('description', '').strip()
        detailed_description = request.form.get('detailed_description', '').strip()

        if not description:
            description = 'Attraction'

        # 如果是编辑现有REF
        if ref_id:
            ref = ProjectRef.query.get_or_404(ref_id)
            ref.description = description
            ref.detailed_description = detailed_description or description
            ref.supplier_id = request.form.get('supplier_id') if request.form.get('supplier_id') and request.form.get('supplier_id') != '0' else None
            ref.remarks = request.form.get('remarks')
            ref.status = request.form.get('status', 'confirmed')
            ref.selling_price = float(request.form.get('selling_price', 0)) if request.form.get('selling_price') else 0
            ref.cost_price = float(request.form.get('cost_price', 0)) if request.form.get('cost_price') else 0
            ref.extra_info = json.dumps(extra_info, ensure_ascii=False)
        else:
            # 创建新的REF
            header = ProjectHeader.query.get_or_404(header_id)
            ref_number = ProjectRef.generate_ref_number("")

            # 获取景点业务类型ID（按code查找，确保唯一性）
            attraction_business_type = BusinessType.query.filter_by(code='attraction').first()
            if not attraction_business_type:
                # 自动创建景点业务类型
                attraction_business_type = BusinessType(
                    code='attraction',
                    name='景点/活动',
                    description='景点门票和活动服务',
                    sort_order=7,
                    is_active=True
                )
                db.session.add(attraction_business_type)
                db.session.flush()

            ref = ProjectRef(
                header_id=header.id,
                ref_number=ref_number,
                description=description,
                ref_type_id=attraction_business_type.id,
                detailed_description=detailed_description or description,
                supplier_id=request.form.get('supplier_id') if request.form.get('supplier_id') and request.form.get('supplier_id') != '0' else None,
                remarks=request.form.get('remarks'),
                status=request.form.get('status', 'confirmed'),
                payment_status='unpaid',
                selling_price=float(request.form.get('selling_price', 0)) if request.form.get('selling_price') else 0,
                cost_price=float(request.form.get('cost_price', 0)) if request.form.get('cost_price') else 0,
                extra_info=json.dumps(extra_info, ensure_ascii=False)
            )
            db.session.add(ref)

        db.session.commit()
        return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))

    except Exception as e:
        db.session.rollback()
        flash(f'保存失败：{str(e)}', 'error')
        return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))


@project_ref.route('/attraction/edit/<int:ref_id>', methods=['GET', 'POST'])
@csrf.exempt
def edit_attraction_ref(ref_id):
    """编辑景点/活动REF"""
    ref = ProjectRef.query.get_or_404(ref_id)

    # 确保这是景点类型的REF
    business_type = BusinessType.query.get(ref.ref_type_id)
    if not business_type or (business_type.code != 'attraction' and business_type.name != '景点/活动'):
        flash('只能编辑景点/活动类型的REF', 'error')
        return redirect(url_for('business_projects.detail.project_detail', project_id=ref.header_id))

    if request.method == 'POST':
        try:
            # 检查是否有前端发送的完整extra_info JSON
            extra_info_json = request.form.get('extra_info')
            if extra_info_json:
                try:
                    extra_info = json.loads(extra_info_json)
                except json.JSONDecodeError:
                    extra_info = {}
            else:
                # 回退到旧版：从单独字段构建extra_info
                pax_names = request.form.getlist('pax_names')
                pax_names = [int(x) for x in pax_names if x]
                leader_id = request.form.get('leader_id')
                leader_id = int(leader_id) if leader_id else None

                extra_info = {
                    'attraction_type': request.form.get('attraction_type', ''),
                    'attraction_name': request.form.get('attraction_name', ''),
                    'location': request.form.get('location', ''),
                    'visit_date': request.form.get('visit_date', ''),
                    'time_slot': request.form.get('time_slot', ''),
                    'ticket_type': request.form.get('ticket_type', ''),
                    'confirmation_number': request.form.get('confirmation_number', ''),
                    'pax_names': pax_names,
                    'leader_id': leader_id,
                    'adult_qty': int(request.form.get('adult_qty', 0) or 0),
                    'adult_selling': float(request.form.get('adult_selling', 0) or 0),
                    'adult_cost': float(request.form.get('adult_cost', 0) or 0),
                    'child_qty': int(request.form.get('child_qty', 0) or 0),
                    'child_selling': float(request.form.get('child_selling', 0) or 0),
                    'child_cost': float(request.form.get('child_cost', 0) or 0),
                    'infant_qty': int(request.form.get('infant_qty', 0) or 0),
                    'infant_selling': float(request.form.get('infant_selling', 0) or 0),
                    'infant_cost': float(request.form.get('infant_cost', 0) or 0),
                }

            # 获取description和detailed_description from frontend
            description = request.form.get('description', '').strip()
            detailed_description = request.form.get('detailed_description', '').strip()

            if not description:
                description = ref.description or 'Attraction'

            ref.description = description
            ref.detailed_description = detailed_description or description
            ref.supplier_id = request.form.get('supplier_id') if request.form.get('supplier_id') and request.form.get('supplier_id') != '0' else None
            ref.selling_price = float(request.form.get('selling_price', 0)) if request.form.get('selling_price') else 0
            ref.cost_price = float(request.form.get('cost_price', 0)) if request.form.get('cost_price') else 0
            ref.status = request.form.get('status') or 'confirmed'
            ref.remarks = request.form.get('remarks', '')
            ref.extra_info = json.dumps(extra_info, ensure_ascii=False)

            db.session.commit()
            return redirect(url_for('business_projects.detail.project_detail', project_id=ref.header_id))

        except Exception as e:
            db.session.rollback()
            flash(f'更新失败：{str(e)}', 'error')
            return redirect(url_for('business_projects.detail.project_detail', project_id=ref.header_id))

    # 获取供应商数据
    suppliers = CustomerCompany.query.filter(CustomerCompany.is_supplier == True).all()
    supplier_types = [bt.code for bt in BusinessType.query.filter_by(is_active=True).order_by(BusinessType.sort_order).all()]

    # 解析景点专属信息
    extra_info = {}
    if ref and ref.extra_info:
        try:
            extra_info = json.loads(ref.extra_info)
        except json.JSONDecodeError:
            extra_info = {}

    # 获取项目人员列表
    from App_new.business.projects.models.project_member import ProjectMember
    members = ProjectMember.query.filter_by(header_id=ref.header_id).order_by(ProjectMember.id).all()

    # 获取项目头信息
    header = ProjectHeader.query.get(ref.header_id)

    # 检查是否有有效的发票（使用 get_invoices 方法，更可靠）
    has_invoice = len(ref.get_invoices()) > 0

    # 检查 EO 是否已付款（排除已取消的）
    eo_paid = False
    if ref.eos and ref.eos.status not in ['void', 'cancelled']:
        if ref.eos.pay_amount or ref.eos.is_paid:
            eo_paid = True

    return render_template('business/projects/project_ref/create_attraction_ref.html',
                         ref=ref,
                         header=header,
                         header_id=ref.header_id,
                         suppliers=suppliers,
                         supplier_types=supplier_types,
                         extra_info=extra_info,
                         members=members,
                         is_create=False,
                         has_invoice=has_invoice,
                         eo_paid=eo_paid)


@project_ref.route('/attraction/detail/<int:ref_id>', methods=['GET'])
def attraction_ref_detail(ref_id):
    """查看景点/活动REF详情"""
    ref = ProjectRef.query.get_or_404(ref_id)

    # 解析extra_info
    extra_info = {}
    if ref.extra_info:
        try:
            extra_info = json.loads(ref.extra_info)
        except json.JSONDecodeError:
            extra_info = {}

    # 获取供应商名称
    supplier_name = ''
    if ref.supplier_id:
        supplier = CustomerCompany.query.get(ref.supplier_id)
        if supplier:
            supplier_name = supplier.company_name

    return render_template('business/projects/project_ref/ref_detail.html',
                         ref=ref,
                         extra_info=extra_info,
                         supplier_name=supplier_name)


@project_ref.route('/generate_ref_number', methods=['GET'])
def generate_ref_number():
    """生成新的REF编号"""
    try:
        ref_number = ProjectRef.generate_ref_number("")
        return jsonify({'ref_number': ref_number})
    except Exception as e:
        error_details = traceback.format_exc()
        return jsonify({
            'error': str(e),
            'details': error_details
        }), 400

def _invoices_referencing_ref(ref):
    """返回引用该 REF 的、未作废的发票列表

    两条关联路径都要查，历史数据两种都有：
    - invoice_items.ref_id（真外键，但是 ON DELETE SET NULL，删 REF 时会被悄悄置空）
    - project_invoices.ref_ids（JSON 数组，元素可能是 int 也可能是字符串）
    """
    from App_new.business.projects.models.invoice import ProjectInvoice, InvoiceItem

    found = {}

    for inv in (ProjectInvoice.query
                .join(InvoiceItem, InvoiceItem.invoice_id == ProjectInvoice.id)
                .filter(InvoiceItem.ref_id == ref.id,
                        ProjectInvoice.status != 'cancelled').all()):
        found[inv.id] = inv

    for inv in (ProjectInvoice.query
                .filter(ProjectInvoice.header_id == ref.header_id,
                        ProjectInvoice.status != 'cancelled').all()):
        if inv.id in found or not inv.ref_ids:
            continue
        try:
            ref_id_list = json.loads(inv.ref_ids)
        except (json.JSONDecodeError, TypeError):
            continue
        if ref.id in ref_id_list or str(ref.id) in ref_id_list:
            found[inv.id] = inv

    return list(found.values())


@project_ref.route('/delete/<int:ref_id>', methods=['POST', 'GET'])
@login_required
@staff_only
@csrf.exempt
def delete_ref(ref_id):
    """删除REF

    页面表单调用 -> 重定向回项目详情；
    纯API调用（JSON 或 ?format=json）-> 返回 JSON，便于自动化删除复制来的旧REF。
    """
    from sqlalchemy.exc import IntegrityError
    from flask import current_app
    from App_new.shared.audit_log import audit

    ref = ProjectRef.query.get_or_404(ref_id)
    header_id = ref.header_id
    ref_number = ref.ref_number
    wants_json = request.is_json or request.args.get('format') == 'json'

    def _back(ok, error=None):
        if wants_json:
            if ok:
                return jsonify({'success': True, 'ref_id': ref_id,
                                'ref_number': ref_number, 'header_id': header_id})
            return jsonify({'success': False, 'error': error}), 400
        if not ok:
            flash(error, 'error')
        return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))

    # 有未作废的发票指向这个 REF 就不许删。
    # invoice_items.ref_id 是 ON DELETE SET NULL，数据库不会拦，发票会变成挂不到 REF 的
    # 孤儿：详情页看不见它，SOA 和总账里却照算应收（2026-07 已因此产生 9 张孤儿发票）。
    # 与项目删除的 get_delete_blockers 保持同一套策略：先作废发票，再删 REF。
    blocking_invoices = _invoices_referencing_ref(ref)
    if blocking_invoices:
        numbers = '、'.join(inv.invoice_number for inv in blocking_invoices)
        return _back(False, f'REF {ref_number} 已开发票（{numbers}），无法删除。'
                            f'请先作废这些发票，或改用编辑修改 REF 内容')

    # 删除前留快照，事后可查「删掉的到底是什么」
    snapshot = {
        'id': ref.id, 'ref_number': ref_number, 'header_id': header_id,
        'description': ref.description, 'selling_price': str(ref.selling_price),
        'cost_price': str(ref.cost_price), 'status': ref.status,
        'supplier_id': ref.supplier_id, 'created_at': ref.created_at,
    }

    try:
        # 机票子表未配置 ORM 级联，必须按「格子 → 乘客/航段」顺序先手动清理，
        # 否则 DELETE project_refs 会被外键挡住（1451）。EO / ref_order_items 走 ORM 级联删除。
        ProjectFlightPassengerSegment.query.filter_by(ref_id=ref.id).delete()
        ProjectFlightPassenger.query.filter_by(ref_id=ref.id).delete()
        ProjectFlightSegment.query.filter_by(ref_id=ref.id).delete()
        db.session.delete(ref)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        current_app.logger.warning('删除REF %s(%s) 失败：存在关联数据',
                                   ref_id, ref_number, exc_info=True)
        return _back(False, f'REF {ref_number} 存在关联数据（如已付款EO、收款、预付款或银行流水），'
                            f'无法删除，请先处理这些记录')
    except Exception as e:
        db.session.rollback()
        current_app.logger.error('删除REF %s 异常', ref_id, exc_info=True)
        return _back(False, f'删除失败：{str(e)}')

    # 删除成功 -> 落审计（logs/audit.log），记录谁在什么时候删了什么
    audit('delete_ref', snapshot=snapshot, ref_id=ref_id,
          ref_number=ref_number, header_id=header_id)

    return _back(True)


@project_ref.route('/copy/<int:ref_id>', methods=['POST'])
@login_required
@staff_only
@csrf.exempt
def copy_ref(ref_id):
    """复制REF - 复制REF及其关联的机票航段和乘客"""
    try:
        # 获取原REF
        original = ProjectRef.query.get_or_404(ref_id)
        header = original.header

        # 检查项目是否已结算
        if header.is_settled:
            return jsonify({
                'success': False,
                'message': '项目已结算，无法复制REF'
            }), 400

        # 生成新的REF编号
        new_ref_number = ProjectRef.generate_ref_number()

        # 复制REF基本信息
        new_ref = ProjectRef(
            header_id=original.header_id,
            ref_number=new_ref_number,
            description=original.description,
            detailed_description=original.detailed_description,
            ref_type_id=original.ref_type_id,
            supplier_id=original.supplier_id,
            selling_price=original.selling_price,
            cost_price=original.cost_price,
            currency=original.currency,
            remarks=original.remarks,
            extra_info=original.extra_info,
            status='confirmed',
            payment_status='unpaid',
        )
        db.session.add(new_ref)
        db.session.flush()  # 获取新REF ID

        # 复制机票航段
        segment_count = 0
        segments = ProjectFlightSegment.query.filter_by(ref_id=original.id).all()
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
            )
            db.session.add(new_segment)
            segment_count += 1

        # 复制机票乘客
        passenger_count = 0
        passengers = ProjectFlightPassenger.query.filter_by(ref_id=original.id).all()
        for pax in passengers:
            new_passenger = ProjectFlightPassenger(
                ref_id=new_ref.id,
                name=pax.name,
                passenger_type=pax.passenger_type,
                selling_price=pax.selling_price,
                cost_price=pax.cost_price,
                ticket_number=None,  # 不复制票号
                pnr=None,  # 不复制PNR
            )
            db.session.add(new_passenger)
            passenger_count += 1

        db.session.commit()

        # 构建成功消息
        msg = f'REF复制成功！新REF编号: {new_ref_number}'
        if segment_count > 0:
            msg += f'，包含 {segment_count} 个航段'
        if passenger_count > 0:
            msg += f'，{passenger_count} 个乘客'

        return jsonify({
            'success': True,
            'message': msg,
            'new_ref_id': new_ref.id,
            'new_ref_number': new_ref_number
        })

    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({
            'success': False,
            'message': f'复制失败：{str(e)}'
        }), 500


@project_ref.route('/copy_from/<int:target_header_id>', methods=['POST'])
@login_required
@staff_only
@csrf.exempt
def copy_ref_from_other(target_header_id):
    """跨项目复制REF - 按REF编号从其他订单复制到当前项目

    复制内容与同项目内 copy_ref 一致：
    - REF 基本字段（描述、类型、供应商、价格、币种、备注、extra_info）
    - 机票航段（如有）
    - 机票乘客（如有，不复制票号/PNR）
    不复制：EO、收款、发票、附件等
    """
    try:
        # 1. 校验目标项目存在且未结算
        target_header = ProjectHeader.query.get_or_404(target_header_id)
        if target_header.is_settled:
            return jsonify({
                'success': False,
                'message': '当前项目已结算，无法添加REF'
            }), 400

        # 2. 取参数
        data = request.get_json() or {}
        source_ref_number = (data.get('ref_number') or '').strip()
        if not source_ref_number:
            return jsonify({
                'success': False,
                'message': '请输入要复制的REF编号'
            }), 400

        # 3. 按编号查找源 REF（ref_number 全局唯一）
        original = ProjectRef.query.filter_by(ref_number=source_ref_number).first()
        if not original:
            return jsonify({
                'success': False,
                'message': f'未找到REF编号：{source_ref_number}'
            }), 404

        # 4. 生成新 REF 编号，绑定到目标项目
        new_ref_number = ProjectRef.generate_ref_number()
        new_ref = ProjectRef(
            header_id=target_header_id,
            ref_number=new_ref_number,
            description=original.description,
            detailed_description=original.detailed_description,
            ref_type_id=original.ref_type_id,
            supplier_id=original.supplier_id,
            selling_price=original.selling_price,
            cost_price=original.cost_price,
            currency=original.currency,
            remarks=original.remarks,
            extra_info=original.extra_info,
            status='confirmed',
            payment_status='unpaid',
        )
        db.session.add(new_ref)
        db.session.flush()  # 获取新REF ID

        # 5. 复制机票航段
        segment_count = 0
        segments = ProjectFlightSegment.query.filter_by(ref_id=original.id).all()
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
            )
            db.session.add(new_segment)
            segment_count += 1

        # 6. 复制机票乘客（不复制票号/PNR）
        passenger_count = 0
        passengers = ProjectFlightPassenger.query.filter_by(ref_id=original.id).all()
        for pax in passengers:
            new_passenger = ProjectFlightPassenger(
                ref_id=new_ref.id,
                name=pax.name,
                passenger_type=pax.passenger_type,
                selling_price=pax.selling_price,
                cost_price=pax.cost_price,
                ticket_number=None,
                pnr=None,
            )
            db.session.add(new_passenger)
            passenger_count += 1

        db.session.commit()

        # 7. 构建成功消息
        source_hid = original.header.hid if original.header else ''
        msg = f'已从 {source_hid} / {source_ref_number} 复制，新REF编号：{new_ref_number}'
        if segment_count > 0:
            msg += f'，含 {segment_count} 个航段'
        if passenger_count > 0:
            msg += f'，{passenger_count} 个乘客'

        return jsonify({
            'success': True,
            'message': msg,
            'new_ref_id': new_ref.id,
            'new_ref_number': new_ref_number
        })

    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({
            'success': False,
            'message': f'复制失败：{str(e)}'
        }), 500


@project_ref.route('/update_status', methods=['POST'])
@csrf.exempt
def update_ref_status():
    """更新REF状态"""
    try:
        data = request.get_json()
        ref_id = data.get('ref_id')
        status = data.get('status')

        if not ref_id or not status:
            return jsonify({
                'success': False,
                'message': '缺少必要参数'
            }), 400

        ref = ProjectRef.query.get_or_404(ref_id)
        ref.status = status
        db.session.commit()

        return jsonify({
            'success': True,
            'message': '状态更新成功'
        })

    except Exception as e:
        db.session.rollback()
        return jsonify({
            'success': False,
            'message': f'更新失败：{str(e)}'
        }), 500

@project_ref.route('/other/create/<int:header_id>', methods=['GET', 'POST'])
@csrf.exempt
@login_required
@staff_only
def create_other_ref(header_id):
    """创建其他类型REF页面"""
    try:
        header = ProjectHeader.query.get_or_404(header_id)

        # 员工等级权限检查
        if not can_access_project(header, current_user):
            flash('您没有权限访问此项目', 'error')
            return redirect(url_for('business_projects.list.list_projects'))

        # 检查是否有人员名单
        if header.members.count() == 0:
            flash('请先在人员名单中添加人员后再创建REF', 'warning')
            return redirect(url_for('business_projects.detail.project_detail', project_id=header_id))

        if request.method == 'POST':
            try:
                # 检查是否有前端发送的完整extra_info JSON
                extra_info_json = request.form.get('extra_info')
                if extra_info_json:
                    try:
                        extra_info = json.loads(extra_info_json)
                    except json.JSONDecodeError:
                        extra_info = {}
                else:
                    # 回退到旧版：从单独字段构建extra_info
                    pax_names = request.form.getlist('pax_names')
                    pax_names = [int(x) for x in pax_names if x]
                    leader_id = request.form.get('leader_id')
                    leader_id = int(leader_id) if leader_id else None

                    extra_info = {
                        'service_date': request.form.get('service_date', ''),
                        'pax_names': pax_names,
                        'leader_id': leader_id,
                        'adult_qty': int(request.form.get('adult_qty', 1) or 1),
                        'adult_selling': float(request.form.get('adult_selling', 0) or 0),
                        'adult_cost': float(request.form.get('adult_cost', 0) or 0),
                        'child_qty': int(request.form.get('child_qty', 0) or 0),
                        'child_selling': float(request.form.get('child_selling', 0) or 0),
                        'child_cost': float(request.form.get('child_cost', 0) or 0),
                        'infant_qty': int(request.form.get('infant_qty', 0) or 0),
                        'infant_selling': float(request.form.get('infant_selling', 0) or 0),
                        'infant_cost': float(request.form.get('infant_cost', 0) or 0),
                    }

                # 获取表单数据
                description = request.form.get('description') or 'Other Service'
                detailed_description = request.form.get('detailed_description_hidden') or request.form.get('detailed_description') or description

                # 自动设置REF类型为"其他"（按code或name查找）
                other_business_type = BusinessType.query.filter_by(code='other').first()
                if not other_business_type:
                    other_business_type = BusinessType.query.filter_by(name='其他').first()
                if not other_business_type:
                    other_business_type = BusinessType(name='其他', code='other', name_en='Other', description='其他服务')
                    db.session.add(other_business_type)
                    db.session.flush()

                # 生成REF编号
                ref_number = ProjectRef.generate_ref_number("")

                # 创建REF
                ref = ProjectRef(
                    header_id=header.id,
                    ref_number=ref_number,
                    description=description,
                    ref_type_id=other_business_type.id,
                    detailed_description=detailed_description,
                    supplier_id=request.form.get('supplier_id') if request.form.get('supplier_id') and request.form.get('supplier_id') != '0' else None,
                    selling_price=float(request.form.get('selling_price', 0)) if request.form.get('selling_price') else None,
                    cost_price=float(request.form.get('cost_price', 0)) if request.form.get('cost_price') else None,
                    currency='SGD',
                    remarks=request.form.get('remarks', ''),
                    status=request.form.get('status', 'confirmed'),
                    payment_status='unpaid',
                    extra_info=json.dumps(extra_info)
                )
                db.session.add(ref)
                db.session.commit()

                return redirect(url_for('business_projects.detail.project_detail', project_id=header.id))

            except Exception as e:
                db.session.rollback()
                flash(f'创建失败：{str(e)}', 'error')
                return redirect(url_for('business_projects.detail.project_detail', project_id=header.id))

        # GET请求 - 显示创建页面
        suppliers = CustomerCompany.query.filter(CustomerCompany.is_supplier == True).all()
        supplier_types = [bt.code for bt in BusinessType.query.filter_by(is_active=True).order_by(BusinessType.sort_order).all()]

        # 获取项目人员列表
        from App_new.business.projects.models.project_member import ProjectMember
        members = ProjectMember.query.filter_by(header_id=header_id).order_by(ProjectMember.id).all()

        return render_template(
            'business/projects/project_ref/create_other_ref.html',
            ref=None,
            suppliers=suppliers,
            supplier_types=supplier_types,
            header=header,
            header_id=header_id,
            is_create=True,
            extra_info=None,
            members=members,
            has_invoice=False,
            # 新建时服务日期默认当天（编辑页不传，避免给旧数据凭空补上今天）
            today=datetime.now().strftime('%Y-%m-%d')
        )
    except Exception as e:
        flash(f'页面加载失败：{str(e)}', 'error')
        return redirect(url_for('business_projects.list.list_projects'))


@project_ref.route('/other/edit/<int:ref_id>', methods=['GET', 'POST'])
@csrf.exempt
def edit_other_ref(ref_id):
    """编辑其他类型REF"""
    ref = ProjectRef.query.get_or_404(ref_id)

    # 通用REF编辑表单 - 接受没有专用编辑器的类型
    business_type = BusinessType.query.get(ref.ref_type_id)
    # 有专用编辑器的类型应使用对应的编辑路由
    specialized_types = ['机票', '酒店', '签证', '保险', '旅游团', '交通', '景点/活动']
    if business_type and business_type.name in specialized_types:
        flash(f'请使用{business_type.name}专用编辑页面', 'warning')
        return redirect(url_for('business_projects.detail.project_detail', project_id=ref.header_id))

    if request.method == 'POST':
        try:
            # 检查是否有前端发送的完整extra_info JSON
            extra_info_json = request.form.get('extra_info')
            if extra_info_json:
                try:
                    extra_info = json.loads(extra_info_json)
                except json.JSONDecodeError:
                    extra_info = {}
            else:
                # 回退到旧版：从单独字段构建extra_info
                pax_names = request.form.getlist('pax_names')
                pax_names = [int(x) for x in pax_names if x]
                leader_id = request.form.get('leader_id')
                leader_id = int(leader_id) if leader_id else None

                extra_info = {
                    'service_date': request.form.get('service_date', ''),
                    'pax_names': pax_names,
                    'leader_id': leader_id,
                    'adult_qty': int(request.form.get('adult_qty', 1) or 1),
                    'adult_selling': float(request.form.get('adult_selling', 0) or 0),
                    'adult_cost': float(request.form.get('adult_cost', 0) or 0),
                    'child_qty': int(request.form.get('child_qty', 0) or 0),
                    'child_selling': float(request.form.get('child_selling', 0) or 0),
                    'child_cost': float(request.form.get('child_cost', 0) or 0),
                    'infant_qty': int(request.form.get('infant_qty', 0) or 0),
                    'infant_selling': float(request.form.get('infant_selling', 0) or 0),
                    'infant_cost': float(request.form.get('infant_cost', 0) or 0),
                }

            # 更新REF数据
            description = request.form.get('description') or ref.description or 'Other Service'
            detailed_description = request.form.get('detailed_description_hidden') or request.form.get('detailed_description') or description
            ref.description = description
            ref.detailed_description = detailed_description
            ref.supplier_id = request.form.get('supplier_id') if request.form.get('supplier_id') and request.form.get('supplier_id') != '0' else None
            ref.selling_price = float(request.form.get('selling_price', 0)) if request.form.get('selling_price') else None
            ref.cost_price = float(request.form.get('cost_price', 0)) if request.form.get('cost_price') else None
            ref.status = request.form.get('status') or ref.status or 'confirmed'
            ref.remarks = request.form.get('remarks', '')
            ref.extra_info = json.dumps(extra_info)

            db.session.commit()
            return redirect(url_for('business_projects.detail.project_detail', project_id=ref.header_id))

        except Exception as e:
            db.session.rollback()
            flash(f'更新失败：{str(e)}', 'error')
            return redirect(url_for('business_projects.detail.project_detail', project_id=ref.header_id))

    # 获取供应商数据与项目头信息
    suppliers = CustomerCompany.query.filter(CustomerCompany.is_supplier == True).all()
    supplier_types = [bt.code for bt in BusinessType.query.filter_by(is_active=True).order_by(BusinessType.sort_order).all()]
    header = ProjectHeader.query.get(ref.header_id)

    # 获取项目人员列表
    from App_new.business.projects.models.project_member import ProjectMember
    members = ProjectMember.query.filter_by(header_id=ref.header_id).order_by(ProjectMember.id).all()

    # 解析extra_info
    extra_info = None
    if ref.extra_info:
        try:
            extra_info = json.loads(ref.extra_info)
        except (json.JSONDecodeError, TypeError):
            extra_info = None

    # 检查是否有有效的发票（使用 get_invoices 方法，更可靠）
    has_invoice = len(ref.get_invoices()) > 0

    # 检查 EO 是否已付款
    eo_paid = False
    if ref.eos and ref.eos.status != 'void':
        if ref.eos.pay_amount or ref.eos.is_paid:
            eo_paid = True

    return render_template(
        'business/projects/project_ref/create_other_ref.html',
        ref=ref,
        suppliers=suppliers,
        supplier_types=supplier_types,
        header=header,
        header_id=ref.header_id,
        is_create=False,
        extra_info=extra_info,
        members=members,
        has_invoice=has_invoice,
        eo_paid=eo_paid
    )

@project_ref.route('/insurance/edit/<int:ref_id>', methods=['GET', 'POST'])
@csrf.exempt
def edit_insurance_ref(ref_id):
    """编辑保险REF"""
    from App_new.business.projects.models.project_member import ProjectMember
    from App_new.business.projects.models.invoice import InvoiceItem

    ref = ProjectRef.query.get_or_404(ref_id)

    # 确保这是保险类型的REF
    business_type = BusinessType.query.get(ref.ref_type_id)
    if not business_type or business_type.name != '保险':
        flash('只能编辑保险类型的REF', 'error')
        return redirect(url_for('business_projects.detail.project_detail', project_id=ref.header_id))

    if request.method == 'POST':
        try:
            # 检查是否有前端发送的完整extra_info JSON
            extra_info_json = request.form.get('extra_info')
            if extra_info_json:
                try:
                    extra_info = json.loads(extra_info_json)
                except json.JSONDecodeError:
                    extra_info = {}
            else:
                # 回退到旧版：从单独字段构建extra_info
                extra_info = {
                    'insurance_type': request.form.get('insurance_type', ''),
                    'policy_number': request.form.get('policy_number', ''),
                    'start_date': request.form.get('start_date', ''),
                    'end_date': request.form.get('end_date', ''),
                    'days': int(request.form.get('days', 0) or 0),
                    'pax_names': request.form.getlist('pax_names'),
                    'leader_id': request.form.get('leader_id', ''),
                    'adult_qty': int(request.form.get('adult_qty', 0) or 0),
                    'adult_selling': float(request.form.get('adult_selling', 0) or 0),
                    'adult_cost': float(request.form.get('adult_cost', 0) or 0),
                    'child_qty': int(request.form.get('child_qty', 0) or 0),
                    'child_selling': float(request.form.get('child_selling', 0) or 0),
                    'child_cost': float(request.form.get('child_cost', 0) or 0),
                    'infant_qty': int(request.form.get('infant_qty', 0) or 0),
                    'infant_selling': float(request.form.get('infant_selling', 0) or 0),
                    'infant_cost': float(request.form.get('infant_cost', 0) or 0),
                }

            # 更新REF数据
            description = request.form.get('description')
            if not description:
                description = ref.description or 'Insurance'
            ref.description = description
            ref.detailed_description = request.form.get('detailed_description', description)
            ref.supplier_id = request.form.get('supplier_id') if request.form.get('supplier_id') and request.form.get('supplier_id') != '0' else None
            ref.selling_price = float(request.form.get('selling_price', 0)) if request.form.get('selling_price') else None
            ref.cost_price = float(request.form.get('cost_price', 0)) if request.form.get('cost_price') else None
            ref.remarks = request.form.get('remarks', '')
            ref.status = request.form.get('status', 'confirmed')
            ref.extra_info = json.dumps(extra_info)

            # 提交数据库更改
            db.session.commit()
            return redirect(url_for('business_projects.detail.project_detail', project_id=ref.header_id))

        except Exception as e:
            db.session.rollback()
            flash(f'更新失败：{str(e)}', 'error')
            return redirect(url_for('business_projects.detail.project_detail', project_id=ref.header_id))

    # 获取供应商数据
    suppliers = CustomerCompany.query.filter(CustomerCompany.is_supplier == True).all()
    supplier_types = [bt.code for bt in BusinessType.query.filter_by(is_active=True).order_by(BusinessType.sort_order).all()]

    # 获取项目成员
    members = ProjectMember.query.filter_by(header_id=ref.header_id).order_by(ProjectMember.id).all()

    # 检查是否有有效的发票（使用 get_invoices 方法，更可靠）
    has_invoice = len(ref.get_invoices()) > 0

    # 检查 EO 是否已付款
    eo_paid = False
    if ref.eos and ref.eos.status != 'void':
        if ref.eos.pay_amount or ref.eos.is_paid:
            eo_paid = True

    # 解析保险专属信息
    extra_info = {}
    if ref and ref.extra_info:
        try:
            extra_info = json.loads(ref.extra_info)
        except json.JSONDecodeError:
            extra_info = {}

    return render_template('business/projects/project_ref/create_insurance_ref.html',
                         ref=ref,
                         header_id=ref.header_id,
                         suppliers=suppliers,
                         supplier_types=supplier_types,
                         extra_info=extra_info,
                         members=members,
                         has_invoice=has_invoice,
                         eo_paid=eo_paid,
                         is_create=False)

@project_ref.route('/tour/edit/<int:ref_id>', methods=['GET', 'POST'])
@csrf.exempt
def edit_tour_ref(ref_id):
    """编辑旅游团REF"""
    ref = ProjectRef.query.get_or_404(ref_id)
    
    # 确保这是旅游团类型的REF
    business_type = BusinessType.query.get(ref.ref_type_id)
    if not business_type or business_type.name != '旅游团':
        flash('只能编辑旅游团类型的REF', 'error')
        return redirect(url_for('business_projects.detail.project_detail', project_id=ref.header_id))
    
    if request.method == 'POST':
        try:
            import json

            # 检查是否有前端发送的完整extra_info JSON
            extra_info_json = request.form.get('extra_info')
            if extra_info_json:
                try:
                    extra_info = json.loads(extra_info_json)
                except json.JSONDecodeError:
                    extra_info = {}
            else:
                # 回退到旧版：从单独字段构建extra_info
                tour_name = request.form.get('tour_name', 'Tour Booking')
                extra_info = {
                    'tour_name': tour_name,
                    'departure_date': request.form.get('departure_date', ''),
                    'end_date': request.form.get('end_date', ''),
                    'itinerary': request.form.get('itinerary', ''),
                    'pax_names': request.form.getlist('pax_names'),
                    'leader_id': request.form.get('leader_id', ''),
                    'adult_qty': int(request.form.get('adult_qty', 0) or 0),
                    'adult_selling': float(request.form.get('adult_selling', 0) or 0),
                    'adult_cost': float(request.form.get('adult_cost', 0) or 0),
                    'child_qty': int(request.form.get('child_qty', 0) or 0),
                    'child_selling': float(request.form.get('child_selling', 0) or 0),
                    'child_cost': float(request.form.get('child_cost', 0) or 0),
                    'infant_qty': int(request.form.get('infant_qty', 0) or 0),
                    'infant_selling': float(request.form.get('infant_selling', 0) or 0),
                    'infant_cost': float(request.form.get('infant_cost', 0) or 0),
                    # 单房差
                    'single_room_qty': int(request.form.get('single_room_qty', 0) or 0),
                    'single_room_selling': float(request.form.get('single_room_selling', 0) or 0),
                    'single_room_cost': float(request.form.get('single_room_cost', 0) or 0),
                }

            # 获取描述字段（前端自动生成）
            description = request.form.get('description', extra_info.get('tour_name', 'Tour Booking'))
            detailed_description = request.form.get('detailed_description', description)

            # 生成 pax_names_display
            from App_new.business.projects.models.project_member import ProjectMember
            pax_ids = [int(pid) for pid in extra_info.get('pax_names', []) if pid]
            if pax_ids:
                members = ProjectMember.query.filter(ProjectMember.id.in_(pax_ids)).all()
                pax_names_list = [f"{m.title} {m.member_name}" if m.title else m.member_name for m in members]
                extra_info['pax_names_display'] = ', '.join(pax_names_list)

            # 更新REF数据
            ref.description = description
            ref.detailed_description = detailed_description
            ref.supplier_id = request.form.get('supplier_id') if request.form.get('supplier_id') and request.form.get('supplier_id') != '0' else None
            ref.selling_price = float(request.form.get('selling_price', 0)) if request.form.get('selling_price') else 0
            ref.cost_price = float(request.form.get('cost_price', 0)) if request.form.get('cost_price') else 0
            ref.status = request.form.get('status') or 'confirmed'
            ref.remarks = request.form.get('remarks', '')
            ref.extra_info = json.dumps(extra_info, ensure_ascii=False)

            # 提交数据库更改
            db.session.commit()
            return redirect(url_for('business_projects.detail.project_detail', project_id=ref.header_id))
            
        except Exception as e:
            db.session.rollback()
            flash(f'更新失败：{str(e)}', 'error')
            return redirect(url_for('business_projects.detail.project_detail', project_id=ref.header_id))
    
    # 获取供应商数据
    from sqlalchemy import func
    header = ProjectHeader.query.get(ref.header_id)
    suppliers = CustomerCompany.query.filter(CustomerCompany.is_supplier == True).order_by(func.lower(CustomerCompany.company_name)).all()
    supplier_types = [bt.code for bt in BusinessType.query.filter_by(is_active=True).order_by(BusinessType.sort_order).all()]

    # 获取项目成员
    from App_new.business.projects.models.project_member import ProjectMember
    members = ProjectMember.query.filter_by(header_id=ref.header_id).all()

    # 解析 extra_info
    extra_info = None
    if ref.extra_info:
        try:
            import json
            extra_info = json.loads(ref.extra_info)
        except:
            pass

    # 检查是否有有效的发票（使用 get_invoices 方法，更可靠）
    has_invoice = len(ref.get_invoices()) > 0

    # 检查 EO 是否已付款（排除已取消的）
    eo_paid = False
    if ref.eos and ref.eos.status not in ['void', 'cancelled']:
        if ref.eos.pay_amount or ref.eos.is_paid:
            eo_paid = True

    return render_template('business/projects/project_ref/create_tour_ref.html',
                         header=header,
                         header_id=ref.header_id,
                         ref=ref,
                         suppliers=suppliers,
                         supplier_types=supplier_types,
                         members=members,
                         extra_info=extra_info,
                         is_create=False,
                         has_invoice=has_invoice,
                         eo_paid=eo_paid)

@project_ref.route('/api/get_visa_types/<int:country_id>', methods=['GET'])
def get_visa_types_by_country(country_id):
    """根据国家ID获取签证类型"""
    try:
        from App_new.business.visa.models.Visamodels import VisaTypes
        
        # 查询指定国家的签证类型
        visa_types = VisaTypes.query.filter_by(country_id=country_id).all()
        
        # 转换为前端需要的格式
        visa_types_list = [
            {
                'visa_type': vt.visa_type,
                'country_id': vt.country_id
            }
            for vt in visa_types
        ]
        
        return jsonify({
            'success': True,
            'visa_types': visa_types_list
        })
    except Exception as e:
        print(f"获取签证类型时发生错误: {str(e)}")
        return jsonify({
            'success': False,
            'message': str(e)
        }), 500

@project_ref.route('/list', methods=['GET'])
def ref_list():
    """REF列表页面 - 支持筛选、搜索和分页"""
    try:
        from sqlalchemy import and_, or_, desc, asc
        from datetime import datetime, timedelta
        
        # 获取筛选参数
        page = request.args.get('page', 1, type=int)
        per_page = request.args.get('per_page', 25, type=int)
        business_type = request.args.get('business_type', '')
        status = request.args.get('status', '')
        supplier_id = request.args.get('supplier', None, type=int)
        leader_name = request.args.get('leader_name', '')
        date_range = request.args.get('date_range', '')
        min_price = request.args.get('min_price', None, type=float)
        max_price = request.args.get('max_price', None, type=float)
        keyword = request.args.get('keyword', '')
        sort_by = request.args.get('sort_by', 'created_at')
        sort_order = request.args.get('sort_order', 'desc')
        has_eo = request.args.get('has_eo', '')
        
        # 构建查询
        query = db.session.query(
            ProjectRef,
            BusinessType.name.label('business_type_name'),
            CustomerCompany.company_name.label('supplier_name'),
            ProjectHeader.desc.label('project_name')
        ).join(
            BusinessType, ProjectRef.ref_type_id == BusinessType.id, isouter=True
        ).join(
            CustomerCompany, ProjectRef.supplier_id == CustomerCompany.id, isouter=True
        ).join(
            ProjectHeader, ProjectRef.header_id == ProjectHeader.id, isouter=True
        )
        
        # 应用筛选条件
        filters = []
        
        if business_type:
            filters.append(BusinessType.name == business_type)
        
        if status:
            filters.append(ProjectRef.status == status)
        
        if supplier_id:
            filters.append(ProjectRef.supplier_id == supplier_id)
        
        if leader_name:
            filters.append(ProjectHeader.leader_name.ilike(f'%{leader_name}%'))
        
        if date_range:
            today = datetime.now().date()
            if date_range == 'today':
                start_date = today
                end_date = today + timedelta(days=1)
            elif date_range == 'week':
                start_date = today - timedelta(days=today.weekday())
                end_date = start_date + timedelta(days=7)
            elif date_range == 'month':
                start_date = today.replace(day=1)
                if today.month == 12:
                    end_date = today.replace(year=today.year + 1, month=1, day=1)
                else:
                    end_date = today.replace(month=today.month + 1, day=1)
            elif date_range == 'quarter':
                quarter = (today.month - 1) // 3
                start_date = today.replace(month=quarter * 3 + 1, day=1)
                if quarter == 3:
                    end_date = today.replace(year=today.year + 1, month=1, day=1)
                else:
                    end_date = today.replace(month=quarter * 3 + 4, day=1)
            elif date_range == 'year':
                start_date = today.replace(month=1, day=1)
                end_date = today.replace(year=today.year + 1, month=1, day=1)
            
            filters.append(and_(
                ProjectRef.created_at >= start_date,
                ProjectRef.created_at < end_date
            ))
        
        if min_price is not None and min_price > 0:
            filters.append(ProjectRef.selling_price >= float(min_price))
        
        if max_price is not None and max_price > 0:
            filters.append(ProjectRef.selling_price <= float(max_price))
        
        if keyword:
            keyword_filter = or_(
                ProjectRef.description.ilike(f'%{keyword}%'),
                ProjectRef.detailed_description.ilike(f'%{keyword}%'),
                ProjectRef.ref_number.ilike(f'%{keyword}%'),
                ProjectHeader.leader_name.ilike(f'%{keyword}%'),
                ProjectHeader.desc.ilike(f'%{keyword}%')
            )
            filters.append(keyword_filter)

        # EO筛选条件
        if has_eo:
            from App_new.business.projects.models.eo import ProjectEO
            # 构建子查询：查找有EO的REF ID
            eo_subq = db.session.query(ProjectEO.ref_id).subquery()
            if has_eo == 'yes':
                # 有EO的REF
                filters.append(ProjectRef.id.in_(db.session.query(ProjectEO.ref_id)))
            elif has_eo == 'no':
                # 没有EO的REF
                filters.append(~ProjectRef.id.in_(db.session.query(ProjectEO.ref_id)))

        # 应用筛选条件
        if filters:
            query = query.filter(and_(*filters))
        
        # 排序
        if sort_by == 'created_at':
            order_column = ProjectRef.created_at
        elif sort_by == 'name':
            order_column = ProjectRef.description
        elif sort_by == 'selling_price':
            order_column = ProjectRef.selling_price
        elif sort_by == 'status':
            order_column = ProjectRef.status
        else:
            order_column = ProjectRef.created_at
        
        if sort_order == 'asc':
            query = query.order_by(asc(order_column))
        else:
            query = query.order_by(desc(order_column))
        
        # 分页 - 使用新版本Flask-SQLAlchemy的方法
        try:
            # 尝试使用新版本的分页方法
            pagination = query.paginate(
                page=page, 
                per_page=per_page, 
                error_out=False
            )
            print(f"使用新版本分页方法成功")
        except AttributeError as e:
            print(f"新版本分页方法失败: {e}")
            # 如果新版本方法不存在，使用旧版本
            try:
                pagination = query.paginate(
                    page=page, 
                    per_page=per_page, 
                    error_out=False
                )
                print(f"使用旧版本分页方法成功")
            except Exception as e2:
                print(f"旧版本分页方法也失败: {e2}")
                # 如果都失败了，手动创建分页对象
                total = query.count()
                pages = (total + per_page - 1) // per_page
                offset = (page - 1) * per_page
                items = query.offset(offset).limit(per_page).all()
                
                class ManualPagination:
                    def __init__(self, items, page, per_page, total, pages):
                        self.items = items
                        self.page = page
                        self.per_page = per_page
                        self.total = total
                        self.pages = pages
                        self.has_prev = page > 1
                        self.has_next = page < pages
                        self.prev_num = page - 1 if page > 1 else None
                        self.next_num = page + 1 if page < pages else None
                    
                    def iter_pages(self, left_edge=2, left_current=2, right_current=5, right_edge=2):
                        last = 0
                        for num in range(1, self.pages + 1):
                            if num <= left_edge or \
                               (num > self.page - left_current - 1 and \
                                num < self.page + right_current) or \
                               num > self.pages - right_edge:
                                if last + 1 != num:
                                    yield None
                                yield num
                                last = num
                
                pagination = ManualPagination(items, page, per_page, total, pages)
                print(f"使用手动分页对象成功")
        
        # 确保分页对象有必要的属性
        if not hasattr(pagination, 'has_prev'):
            # 手动添加分页属性（兼容旧版本）
            pagination.has_prev = pagination.page > 1
            pagination.has_next = pagination.page < pagination.pages
            pagination.prev_num = pagination.page - 1 if pagination.page > 1 else None
            pagination.next_num = pagination.page + 1 if pagination.page < pagination.pages else None
        
        # 确保分页对象有iter_pages方法
        if not hasattr(pagination, 'iter_pages'):
            def iter_pages(left_edge=2, left_current=2, right_current=5, right_edge=2):
                """生成分页页码"""
                last = 0
                for num in range(1, pagination.pages + 1):
                    if num <= left_edge or \
                       (num > pagination.page - left_current - 1 and \
                        num < pagination.page + right_current) or \
                       num > pagination.pages - right_edge:
                        if last + 1 != num:
                            yield None
                        yield num
                        last = num
            pagination.iter_pages = iter_pages
        
        # 处理REF数据，添加显示属性
        refs = []
        for ref, business_type_name, supplier_name, project_name in pagination.items:
            # 获取关联的EO信息
            eo_info = None
            if ref.eos:
                eo = ref.eos
                eo_info = {
                    'id': eo.id,
                    'eo_number': eo.eo_number,
                    'status': eo.status
                }

            ref_dict = {
                'id': ref.id,
                'ref_number': str(ref.ref_number) if ref.ref_number else '',
                'description': str(ref.description) if ref.description else '',
                'detailed_description': str(ref.detailed_description) if ref.detailed_description else '',
                'business_type_name': str(business_type_name) if business_type_name else '未知',
                'business_type_color': get_business_type_color(business_type_name),
                'header_id': ref.header_id,
                'project_name': str(project_name) if project_name else f'项目{ref.header_id}',
                'supplier_name': str(supplier_name) if supplier_name else '',
                'leader_name': str(ref.header.leader_name) if ref.header and ref.header.leader_name else '',
                'status': str(ref.status) if ref.status else 'confirmed',
                'status_display': get_status_display(ref.status),
                'status_color': get_status_color(ref.status),
                'selling_price': float(ref.selling_price) if ref.selling_price is not None else 0,
                'cost_price': float(ref.cost_price) if ref.cost_price is not None else 0,
                'created_at': ref.created_at,
                'eo': eo_info
            }
            refs.append(ref_dict)
        
        # 获取筛选选项数据
        business_types = BusinessType.query.order_by(BusinessType.name).all()
        suppliers = CustomerCompany.query.filter(CustomerCompany.is_supplier == True).order_by(CustomerCompany.company_name).all()
        
        # 计算筛选结果数量
        filtered_count = pagination.total if any([business_type, status, supplier_id, leader_name, date_range, min_price, max_price, keyword]) else None
        
        # 添加调试信息
        print(f"分页调试信息:")
        print(f"  当前页: {pagination.page}")
        print(f"  总页数: {pagination.pages}")
        print(f"  每页数量: {pagination.per_page}")
        print(f"  总记录数: {pagination.total}")
        print(f"  是否有上一页: {pagination.has_prev}")
        print(f"  是否有下一页: {pagination.has_next}")
        print(f"  上一页页码: {pagination.prev_num}")
        print(f"  下一页页码: {pagination.next_num}")
        
        return render_template('business/projects/project_ref/ref_list.html',
                             refs=refs,
                             pagination=pagination,
                             business_types=business_types,
                             suppliers=suppliers,
                             filtered_count=filtered_count,
                             current_filters={
                                 'business_type': business_type,
                                 'status': status,
                                 'supplier': supplier_id,
                                 'leader_name': leader_name,
                                 'date_range': date_range,
                                 'min_price': min_price,
                                 'max_price': max_price,
                                 'keyword': keyword,
                                 'sort_by': sort_by,
                                 'sort_order': sort_order
                             })
                             
    except Exception as e:
        import traceback
        print(f"REF列表加载失败: {str(e)}")
        print(f"错误详情: {traceback.format_exc()}")
        flash(f'REF列表加载失败：{str(e)}', 'error')
        return redirect(url_for('business_projects.list.list_projects'))

def get_status_display(status):
    """获取状态的中文显示名称"""
    if not status or not isinstance(status, str):
        return '未知'
    
    status_map = {
        'draft': '草稿',
        'processing': '进行中',
        'completed': '已完成',
        'cancelled': '已取消'
    }
    return status_map.get(status, status)

def get_status_color(status):
    """获取状态对应的Bootstrap颜色类"""
    if not status or not isinstance(status, str):
        return 'secondary'
    
    color_map = {
        'draft': 'secondary',
        'processing': 'info',
        'completed': 'success',
        'cancelled': 'danger'
    }
    return color_map.get(status, 'secondary')

def get_business_type_color(business_type_name):
    """获取业务类型对应的Bootstrap颜色类"""
    if not business_type_name or not isinstance(business_type_name, str):
        return 'secondary'
    
    color_map = {
        '机票': 'primary',
        '酒店': 'success',
        '签证': 'warning',
        '旅游团': 'info',
        '保险': 'danger',
        '交通': 'secondary',
        '其他': 'dark'
    }
    return color_map.get(business_type_name, 'secondary')


@project_ref.route('/general/edit/<int:ref_id>', methods=['GET', 'POST'])
@csrf.exempt
def edit_ref(ref_id):
    """编辑通用REF - 根据业务类型路由到不同编辑页面"""
    ref = ProjectRef.query.get_or_404(ref_id)
    
    # 根据业务类型ID路由到不同的编辑页面
    # 获取业务类型名称
    business_type = BusinessType.query.get(ref.ref_type_id)
    ref_type_name = business_type.name if business_type else None
    
    # 根据业务类型路由到对应的编辑页面
    if ref_type_name == '机票':
        return redirect(url_for('business_projects.project_ref.edit_flight_ref', ref_id=ref.id))
    elif ref_type_name == '酒店':
        return redirect(url_for('business_projects.project_ref.edit_hotel_ref', ref_id=ref.id))
    elif ref_type_name == '签证':
        return redirect(url_for('business_projects.project_ref.edit_visa_ref', ref_id=ref.id))
    elif ref_type_name == '旅游':
        return redirect(url_for('business_projects.project_ref.edit_tour_ref', ref_id=ref.id))
    elif ref_type_name == '保险':
        return redirect(url_for('business_projects.project_ref.edit_insurance_ref', ref_id=ref.id))
    elif ref_type_name == '交通' or (business_type and business_type.code in ('transport', 'transfer')):
        return redirect(url_for('business_projects.project_ref.edit_transport_ref', ref_id=ref.id))
    elif ref_type_name == '其他' or ref_type_name == 'Miscellanous':
        return redirect(url_for('business_projects.project_ref.edit_other_ref', ref_id=ref.id))
    
    # 如果没有匹配的类型，继续使用通用编辑页面（向后兼容）
    if request.method == 'POST':
        try:
            # 检查是否有已付款的EO
            if ref.has_paid_eo():
                flash('此REF的EO已付款，不能编辑', 'error')
                return redirect(url_for('business_projects.detail.project_detail', project_id=ref.header_id))

            # 记录旧的成本价格（用于调整预付账款）
            old_cost = ref.cost_price

            # 调试：打印所有表单数据
            print(f"DEBUG: All form data: {dict(request.form)}")

            # 更新REF数据
            ref.description = request.form.get('description', 'REF服务')
            ref.detailed_description = ref.description  # 详细描述自动同步描述内容
            supplier_id = request.form.get('supplier_id')
            print(f"DEBUG: supplier_id from form: {supplier_id}, type: {type(supplier_id)}")
            ref.supplier_id = int(supplier_id) if supplier_id and supplier_id != '0' else None
            print(f"DEBUG: ref.supplier_id after update: {ref.supplier_id}")
            ref.selling_price = float(request.form.get('selling_price', 0)) if request.form.get('selling_price') else None
            ref.cost_price = float(request.form.get('cost_price', 0)) if request.form.get('cost_price') else None

            # 处理日期字段，空字符串转换为None

            ref.status = request.form.get('status') or 'confirmed'
            ref.remarks = request.form.get('remarks', '')

            # 处理出行人信息
            passenger_names = request.form.get('passenger_names', '')
            if passenger_names:
                from App_new.business.flight.models.flight import ProjectFlightPassenger
                # 删除现有乘客
                ProjectFlightPassenger.query.filter_by(ref_id=ref.id).delete()
                # 添加新乘客
                passenger_list = [name.strip() for name in passenger_names.split(',') if name.strip()]
                for passenger_name in passenger_list:
                    passenger = ProjectFlightPassenger(
                        ref_id=ref.id,
                        name=passenger_name,
                        passenger_type='adult'  # 默认为成人
                    )
                    db.session.add(passenger)

            # 调整预付账款（如果cost_price变化）
            prepayment_msg = ref.adjust_prepayment_for_cost_change(old_cost)

            # 提交数据库更改
            db.session.commit()

            if prepayment_msg:
                flash(f'REF更新成功！{prepayment_msg}', 'success')
            return redirect(url_for('business_projects.detail.project_detail', project_id=ref.header_id))
            
        except Exception as e:
            db.session.rollback()
            flash(f'更新失败：{str(e)}', 'error')
            return redirect(url_for('business_projects.detail.project_detail', project_id=ref.header_id))
    
    # 获取供应商数据和项目头部信息
    suppliers = CustomerCompany.query.filter(CustomerCompany.is_supplier == True).all()
    header = ProjectHeader.query.get(ref.header_id)
    
    # 创建表单对象用于编辑模式
    from App_new.business.projects.forms.ref_forms import ProjectRefForm
    form = ProjectRefForm()
    
    # 预填充表单数据
    form.ref_number.data = ref.ref_number
    form.description.data = ref.description
    form.detailed_description.data = ref.detailed_description
    form.ref_type_id.data = ref.ref_type_id
    form.supplier_id.data = ref.supplier_id
    form.selling_price.data = ref.selling_price
    form.cost_price.data = ref.cost_price
    form.currency.data = ref.currency
    form.status.data = ref.status
    form.payment_status.data = ref.payment_status
    form.remarks.data = ref.remarks
    
    # 预填充出行人姓名
    from App_new.business.flight.models.flight import ProjectFlightPassenger
    passengers = ProjectFlightPassenger.query.filter_by(ref_id=ref.id).all()
    if passengers:
        passenger_names = [p.name for p in passengers]
        form.passenger_names.data = ', '.join(passenger_names)

    # 检查是否有有效的发票（使用 get_invoices 方法，更可靠）
    has_invoice = len(ref.get_invoices()) > 0

    # 检查 EO 是否已付款（排除已取消的）
    eo_paid = False
    if ref.eos and ref.eos.status not in ['void', 'cancelled']:
        if ref.eos.pay_amount or ref.eos.is_paid:
            eo_paid = True

    return render_template('business/projects/project_ref/create_ref.html',
                         ref=ref,
                         header=header,
                         suppliers=suppliers,
                         form=form,
                         is_create=False,
                         has_invoice=has_invoice,
                         eo_paid=eo_paid)
