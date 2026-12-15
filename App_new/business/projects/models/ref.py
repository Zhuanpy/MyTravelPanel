# -*- coding: utf-8 -*-
"""REF相关模型 - 项目REF订单和订单项"""

from App_new.exts import db
from sqlalchemy import event
from datetime import datetime


class ProjectRef(db.Model):
    
    """项目REF表"""
    __tablename__ = 'project_refs'

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    header_id = db.Column(db.Integer, db.ForeignKey('project_headers.id'), nullable=False, comment='HID主表ID')
    ref_number = db.Column(db.String(30), unique=True, nullable=False, comment='REF编号')
    description = db.Column(db.String(100), nullable=True, comment='描述')
    detailed_description = db.Column(db.Text, nullable=False, comment='详细描述')
    
    ref_type_id = db.Column(db.Integer, db.ForeignKey('business_types.id'), nullable=False, comment='REF类型ID')
    

    # 供应商/公司信息
    supplier_id = db.Column(db.Integer, db.ForeignKey('customer_companies.id'), nullable=True, comment='供应商公司ID')

    # 价格信息
    selling_price = db.Column(db.Numeric(10, 2), nullable=True, comment='销售价格')
    cost_price = db.Column(db.Numeric(10, 2), nullable=True, comment='成本价格')
    currency = db.Column(db.String(3), default='SGD', nullable=False, comment='货币类型')

    # 备注和附加信息
    remarks = db.Column(db.Text, nullable=True, comment='备注')
    attachments = db.Column(db.Text, nullable=True, comment='附件列表(JSON)')
    extra_info = db.Column(db.Text, nullable=True, comment='各业务类型专属字段(JSON)')

    # 状态信息
    status = db.Column(db.Enum('confirmed', 'completed', 'cancelled'),
                       default='confirmed', nullable=False, comment='状态')
    payment_status = db.Column(db.Enum('unpaid', 'partial', 'paid', 'refunded'),
                               default='unpaid', nullable=False, comment='支付状态')

    # 幂等键：agent/脚本重试或超时重发时防止重复建单。
    # 由调用方生成、同一笔订单固定不变（如 hermes-<来源消息ID>）；命中已存在的键则原样
    # 返回首次创建的 REF，不再新建。人工表单创建时为空。
    idempotency_key = db.Column(db.String(64), nullable=True, unique=True,
                                comment='幂等键(agent重试防重复建单)')

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # 关联关系 - 一个REF只能有一个EO
    eos = db.relationship('ProjectEO', back_populates='ref', cascade='all, delete-orphan', uselist=False)
    ref_type = db.relationship('BusinessType', backref='refs')
    supplier = db.relationship('CustomerCompany', backref='refs', foreign_keys=[supplier_id])
    items = db.relationship('RefOrderItem', backref='ref', cascade='all, delete-orphan')

    @property
    def supplier_name(self):
        """获取供应商名称"""
        if self.supplier:
            return self.supplier.company_name
        return None

    # 机票子表的 ORM 级联关系（仅供删除级联使用，业务代码请继续用下面的
    # flight_passengers / flight_segments 属性，它们是即时查询、不受会话缓存影响）。
    # 没有这几条关系时，删除 REF（含走 ProjectHeader.refs 级联删项目）会被外键挡住报 1451。
    # 删除顺序由 SQLAlchemy 按依赖关系决定：格子(4级) → 乘客/航段(3级) → REF。
    flight_passenger_cells = db.relationship(
        'ProjectFlightPassengerSegment', backref='ref',
        cascade='all, delete-orphan', lazy='select')
    flight_passenger_rows = db.relationship(
        'ProjectFlightPassenger', backref='ref',
        cascade='all, delete-orphan', lazy='select')
    flight_segment_rows = db.relationship(
        'ProjectFlightSegment', backref='ref',
        cascade='all, delete-orphan', lazy='select')

    def __repr__(self):
        return f'<ProjectRef {self.ref_number}>'

    def to_dict(self):
        """转换为字典格式"""
        return {
            'id': self.id,
            'header_id': self.header_id,
            'ref_number': self.ref_number,
            'description': self.description,
            'ref_type_id': self.ref_type_id,
            'detailed_description': self.detailed_description,
            'supplier_id': self.supplier_id,
            'selling_price': float(self.selling_price) if self.selling_price else None,
            'cost_price': float(self.cost_price) if self.cost_price else None,
            'currency': self.currency,
            'remarks': self.remarks,
            'status': self.status,
            'payment_status': self.payment_status,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None
        }

    @property
    def total_amount(self):
        """计算订单总金额"""
        return sum(item.total_price for item in self.items) if self.items else 0

    @property
    def total_cost(self):
        """计算订单总成本"""
        return sum(item.unit_price * item.quantity for item in self.items) if self.items else 0

    @property
    def profit(self):
        """计算利润"""
        return self.total_amount - self.total_cost

    @property
    def profit_margin(self):
        """计算利润率"""
        if self.total_amount == 0:
            return 0
        return (self.profit / self.total_amount) * 100

    @property
    def ref_profit(self):
        """计算REF利润（售价-成本）"""
        selling_price = float(self.selling_price) if self.selling_price is not None else 0
        cost_price = float(self.cost_price) if self.cost_price is not None else 0
        return selling_price - cost_price

    @property
    def ref_profit_margin(self):
        """计算REF利润率"""
        selling_price = float(self.selling_price) if self.selling_price is not None else 0
        if selling_price > 0:
            return (self.ref_profit / selling_price) * 100
        elif selling_price == 0 and self.cost_price and self.cost_price > 0:
            # 当售价为0但有成本时，返回负无穷大表示亏损
            return float('-inf')
        return 0

    @property
    def is_invoiced(self):
        """是否已开票（存在关联本REF的未作废发票）

        未开票的REF不产生应收款，不计入未收款统计。

        兼容旧数据：只有当项目下**所有**未作废发票都没记 REF 明细时，才无从判断归属、
        保守视为全部已开票。只要有一张发票记了明细，就说明该项目走的是新流程，
        以明细为准 —— 否则一张遗留的空明细发票会把同项目里真正未开票的REF一起连坐。
        """
        from .invoice import ProjectInvoice  # 避免循环导入
        import json

        invoices = ProjectInvoice.query.filter(
            ProjectInvoice.header_id == self.header_id,
            ProjectInvoice.status != 'cancelled'
        ).all()

        if not invoices:
            return False

        matched_any_detail = False
        for inv in invoices:
            if not inv.ref_ids:
                continue
            try:
                ref_id_list = json.loads(inv.ref_ids)
            except (json.JSONDecodeError, TypeError):
                continue
            if not ref_id_list:
                continue
            matched_any_detail = True
            if self.id in ref_id_list or str(self.id) in ref_id_list:
                return True

        # 全项目都没有可用的REF明细 → 旧数据，保守视为已开票
        return not matched_any_detail

    @property
    def unpaid_amount(self):
        """计算REF未付款金额（未开票的REF不产生应收，返回0）"""
        if not self.selling_price:
            return 0

        # 未生成发票 = 尚未形成应收款，不计入未收款
        if not self.is_invoiced:
            return 0

        # 使用辅助方法计算已确认的收款总额（包括项目级别收款记录的分配）
        from .receipt import ProjectReceipt  # 避免循环导入
        total_received = ProjectReceipt.get_ref_total_received(self.id, self.header_id)
        unpaid = float(self.selling_price) - total_received
        return max(0, unpaid)  # 确保不会返回负数

    @classmethod
    def get_refs_invoiced_bulk(cls, header_ids):
        """批量版 is_invoiced：返回 {ref_id: 是否已开票}

        判定规则与单条版 is_invoiced 完全一致，只是把「每个REF都重查一遍项目发票」
        压成按项目查一次。
        """
        from .invoice import ProjectInvoice  # 避免循环导入
        import json

        if not header_ids:
            return {}
        header_ids = list({int(h) for h in header_ids})

        refs = cls.query.filter(cls.header_id.in_(header_ids)).all()
        result = {r.id: False for r in refs}
        if not refs:
            return result

        invoices = ProjectInvoice.query.filter(
            ProjectInvoice.header_id.in_(header_ids),
            ProjectInvoice.status != 'cancelled'
        ).all()

        # 每个项目：收集发票明细里出现过的REF ID，以及是否有任何一张发票记了明细
        invoiced_ref_ids = {}   # header_id -> set(ref_id)
        matched_any_detail = {}  # header_id -> bool
        has_invoice = {}         # header_id -> bool
        for inv in invoices:
            has_invoice[inv.header_id] = True
            matched_any_detail.setdefault(inv.header_id, False)
            if not inv.ref_ids:
                continue
            try:
                ref_id_list = json.loads(inv.ref_ids) if isinstance(inv.ref_ids, str) else inv.ref_ids
            except (json.JSONDecodeError, TypeError):
                continue
            if not ref_id_list:
                continue
            matched_any_detail[inv.header_id] = True
            bucket = invoiced_ref_ids.setdefault(inv.header_id, set())
            for rid in ref_id_list:
                bucket.add(rid)
                bucket.add(str(rid))

        for ref in refs:
            if not has_invoice.get(ref.header_id):
                result[ref.id] = False  # 项目一张未作废发票都没有
                continue
            bucket = invoiced_ref_ids.get(ref.header_id, set())
            if ref.id in bucket or str(ref.id) in bucket:
                result[ref.id] = True
            else:
                # 全项目都没有可用的REF明细 → 旧数据，保守视为已开票
                result[ref.id] = not matched_any_detail.get(ref.header_id, False)

        return result

    @classmethod
    def get_headers_fully_invoiced(cls, header_ids):
        """返回 {header_id: 该项目所有 REF 是否都已开票}

        结算条件必须用它，不能去数 invoice_items：发票关联 REF 有两套机制——
          A. project_invoices.ref_ids（JSON，546/546 张发票都有）
          B. invoice_items.ref_id（明细行外键，只有 334/546 张有）
        未收款计算走 A，结算条件却在数 B，同一张发票两边判定相反，导致 187 个
        业务上已完成的项目永远结算不了（如 H10：发票 ref_ids=[103] 指向 R10，
        但没有明细行）。这里统一走 A，与 is_invoiced 同源。

        另注：ref_ids 里的 ID 存法不统一，既有数字 [451] 也有字符串 ["454"]，
        get_refs_invoiced_bulk 两种都认。
        """
        if not header_ids:
            return {}
        header_ids = list({int(h) for h in header_ids})

        refs = cls.query.with_entities(cls.id, cls.header_id).filter(
            cls.header_id.in_(header_ids)).all()
        invoiced = cls.get_refs_invoiced_bulk(header_ids)

        result = {}
        for ref_id, hid in refs:
            ok = bool(invoiced.get(ref_id))
            result[hid] = result.get(hid, True) and ok
        # 没有 REF 的项目不算"全部已开票"（结算另有"必须有 REF"的条件）
        for hid in header_ids:
            result.setdefault(hid, False)
        return result

    @classmethod
    def get_refs_unpaid_bulk(cls, header_ids):
        """批量版 unpaid_amount：返回 {ref_id: 未付款金额}

        口径与单条版 unpaid_amount 一致（未开票的REF不产生应收，返回0），
        但整批只打几条SQL，供移动端列表页/详情页使用。
        """
        from .receipt import ProjectReceipt  # 避免循环导入

        if not header_ids:
            return {}

        refs = cls.query.filter(cls.header_id.in_(list({int(h) for h in header_ids}))).all()
        if not refs:
            return {}

        invoiced_map = cls.get_refs_invoiced_bulk(header_ids)
        received_map = ProjectReceipt.get_refs_total_received_bulk(header_ids)

        unpaid = {}
        for ref in refs:
            selling = float(ref.selling_price or 0)
            if not selling or not invoiced_map.get(ref.id):
                unpaid[ref.id] = 0.0
                continue
            unpaid[ref.id] = max(0.0, selling - received_map.get(ref.id, 0.0))
        return unpaid

    # 机票相关计算属性
    @property
    def total_flight_selling_price(self):
        """计算机票总售价"""
        from ...flight.models.flight import ProjectFlightPassenger  # 避免循环导入
        passengers = ProjectFlightPassenger.query.filter_by(ref_id=self.id).all()
        return sum(p.selling_price or 0 for p in passengers)

    @property
    def total_flight_cost_price(self):
        """计算机票总成本"""
        from ...flight.models.flight import ProjectFlightPassenger  # 避免循环导入
        passengers = ProjectFlightPassenger.query.filter_by(ref_id=self.id).all()
        return sum(p.cost_price or 0 for p in passengers)

    @property
    def flight_profit(self):
        """计算机票利润"""
        return self.total_flight_selling_price - self.total_flight_cost_price

    @property
    def flight_passengers(self):
        """获取机票乘客信息（按 id 排序：编辑页表单序号与「仅改行程」保存按此顺序对齐）"""
        from ...flight.models.flight import ProjectFlightPassenger  # 避免循环导入
        return ProjectFlightPassenger.query.filter_by(ref_id=self.id).order_by(ProjectFlightPassenger.id).all()

    @property
    def flight_segments(self):
        """获取机票航段信息"""
        from ...flight.models.flight import ProjectFlightSegment  # 避免循环导入
        return ProjectFlightSegment.query.filter_by(ref_id=self.id).order_by(ProjectFlightSegment.id).all()

    @property
    def has_received_payment(self):
        """检查REF是否有收款记录（包括直接关联和项目级别分配）"""
        from .receipt import ProjectReceipt  # 避免循环导入
        total_received = ProjectReceipt.get_ref_total_received(self.id, self.header_id)
        return total_received > 0

    @property
    def can_delete(self):
        """检查REF是否可以删除（没有有效EO且没有收款）"""
        # 如果没有EO，或者EO已作废，且没有收款记录，则可以删除
        has_valid_eo = self.eos and self.eos.status != 'void'
        return not has_valid_eo and not self.has_received_payment

    def get_invoices(self):
        """获取与此REF关联的发票列表"""
        from .invoice import ProjectInvoice
        import json
        
        # 查询所有包含此REF ID的发票
        invoices = ProjectInvoice.query.filter(
            ProjectInvoice.header_id == self.header_id,
            ProjectInvoice.status != 'cancelled'
        ).all()
        
        result = []
        for inv in invoices:
            if inv.ref_ids:
                try:
                    ref_id_list = json.loads(inv.ref_ids)
                    if self.id in ref_id_list or str(self.id) in ref_id_list:
                        result.append(inv)
                except (json.JSONDecodeError, TypeError):
                    pass
        return result

    def has_paid_eo(self):
        """检查是否有已付款的EO"""
        if self.eos and self.eos.is_paid:
            return True
        return False

    def adjust_prepayment_for_cost_change(self, old_cost):
        """当cost_price变化时调整预付账款使用记录

        Args:
            old_cost: 变更前的成本价格

        Returns:
            str: 调整信息消息，如果没有调整则返回空字符串
        """
        from decimal import Decimal
        from .supplier_prepayment import SupplierPrepayment, PrepaymentUsage
        from App_new.exts import db

        # 如果没有EO，无需调整
        if not self.eos:
            return ''

        # 如果EO已付款或已作废，不能调整
        # 注意：EO 无 'paid' 状态（枚举只有 confirmed/void），付款看 is_paid。
        # 已付款的EO已有 confirmed 使用记录，若在此再自动扣减会重复扣（余额账实差的根因）。
        if self.eos.is_paid or self.eos.status == 'void':
            return ''

        # 如果没有供应商或成本，无需调整
        if not self.supplier_id or not self.cost_price:
            return ''

        # 查找pending的预付使用记录
        pending_usage = PrepaymentUsage.query.filter_by(
            eo_id=self.eos.id,
            status='pending'
        ).first()

        old_cost_decimal = Decimal(str(old_cost)) if old_cost else Decimal('0')
        new_cost_decimal = Decimal(str(self.cost_price)) if self.cost_price else Decimal('0')

        # 如果没有pending使用记录，且新成本 > 0，则创建新记录
        if not pending_usage:
            # 防重复扣：若该EO已有 confirmed 使用记录（已实际扣款），不再自动扣减
            confirmed_usage = PrepaymentUsage.query.filter_by(
                eo_id=self.eos.id,
                status='confirmed'
            ).first()
            if confirmed_usage:
                return ''
            if new_cost_decimal > 0:
                # 查找该供应商的可用预付账款
                # 用 balance_amount > 0 过滤，不依赖 status
                prepayment = SupplierPrepayment.query.filter(
                    SupplierPrepayment.supplier_id == self.supplier_id,
                    SupplierPrepayment.balance_amount > 0,
                    SupplierPrepayment.status != 'cancelled',
                    SupplierPrepayment.status != 'draft'
                ).order_by(SupplierPrepayment.created_at.asc()).first()

                if prepayment and prepayment.balance_amount >= new_cost_decimal:
                    # 创建预付使用记录
                    usage = PrepaymentUsage(
                        prepayment_id=prepayment.id,
                        eo_id=self.eos.id,
                        ref_id=self.id,
                        amount=new_cost_decimal,
                        usage_date=db.func.current_date(),
                        status='pending',
                        description=f'REF编辑自动扣减 - {self.eos.eo_number}'
                    )
                    db.session.add(usage)

                    # 扣减预付余额
                    prepayment.balance_amount -= new_cost_decimal
                    prepayment.update_status()

                    return f'已自动扣减预付账款 {new_cost_decimal}'
            return ''

        # 有pending记录，计算差额
        cost_diff = new_cost_decimal - old_cost_decimal

        if cost_diff == 0:
            return ''

        # 获取关联的预付账款
        prepayment = SupplierPrepayment.query.get(pending_usage.prepayment_id)
        if not prepayment:
            return ''

        # 如果成本增加，检查余额是否足够
        if cost_diff > 0 and cost_diff > prepayment.balance_amount:
            # 余额不足，仅扣减到余额为0
            actual_increase = prepayment.balance_amount
            pending_usage.amount += actual_increase
            prepayment.balance_amount = Decimal('0')
            prepayment.update_status()
            return f'预付账款余额不足，已调整 {actual_increase}（成本增加 {cost_diff}）'

        # 正常调整
        pending_usage.amount = new_cost_decimal
        prepayment.balance_amount -= cost_diff  # 如果是减少，则cost_diff为负，相当于增加余额
        prepayment.update_status()

        if cost_diff > 0:
            return f'预付账款已增加扣减 {cost_diff}'
        else:
            return f'预付账款已退还 {abs(cost_diff)}'

    @classmethod
    def generate_ref_number(cls, project_hid=None):
        """生成REF编号，保证唯一性"""
        try:
            # 查找当前最大的REF编号数字部分
            from sqlalchemy import func
            max_num = db.session.query(
                func.max(
                    func.cast(func.substring(cls.ref_number, 2), db.Integer)
                )
            ).filter(
                cls.ref_number.regexp_match('^R[0-9]+$')
            ).scalar()

            next_num = (max_num or 0) + 1
        except Exception as e:
            # 查询失败时，用 Python 遍历取最大值
            print(f"Warning: REF编号查询失败，使用备用方案: {e}")
            try:
                all_refs = cls.query.with_entities(cls.ref_number).filter(
                    cls.ref_number.like('R%')
                ).all()
                max_num = 0
                for (rn,) in all_refs:
                    try:
                        num = int(rn[1:])
                        if num > max_num:
                            max_num = num
                    except (ValueError, IndexError):
                        continue
                next_num = max_num + 1
            except Exception:
                # 最后兜底：用当前时间戳避免冲突
                import time
                next_num = int(time.time()) % 100000

        ref_number = f'R{str(next_num).zfill(2)}'

        # 唯一性检查：如果生成的编号已存在，逐步递增
        while cls.query.filter_by(ref_number=ref_number).first() is not None:
            next_num += 1
            ref_number = f'R{str(next_num).zfill(2)}'

        return ref_number


class RefOrderItem(db.Model):
    """REF订单项目表"""
    __tablename__ = 'ref_order_items'

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    ref_id = db.Column(db.Integer, db.ForeignKey('project_refs.id'), nullable=False)
    item_name = db.Column(db.String(200), nullable=False, comment='项目名称')
    quantity = db.Column(db.Integer, nullable=False, default=1, comment='数量')
    unit_price = db.Column(db.Numeric(10, 2), nullable=False, comment='单价')
    total_price = db.Column(db.Numeric(10, 2), nullable=False, comment='总价')
    remarks = db.Column(db.Text, nullable=True, comment='备注')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def __repr__(self):
        return f'<RefOrderItem {self.item_name}>'

    @property
    def calculate_total(self):
        """计算总价"""
        return float(self.unit_price * self.quantity)


# ---- SQLAlchemy 事件监听：REF变更时自动更新项目type字段 ----
# 注意：after_insert/after_update/after_delete 在 flush 期间触发，
# 必须用 connection.execute() 直接执行 SQL，不能走 ORM（否则修改会丢失）

def _update_header_via_sql(connection, header_id):
    """通过原生SQL更新项目type和desc字段（flush安全）

    类型规则：
    - 所有REF类型相同 → 使用该类型code
    - 包含tour → 'tour'
    - 混合类型 → 'package'

    描述规则：
    - 收集所有活跃REF的description，用 " / " 拼接
    """
    from sqlalchemy import text

    # 查询该项目所有未取消REF的业务类型code和描述
    rows = connection.execute(
        text("SELECT r.description, bt.code FROM project_refs r "
             "LEFT JOIN business_types bt ON r.ref_type_id = bt.id "
             "WHERE r.header_id = :hid AND r.status != 'cancelled' "
             "ORDER BY r.id"),
        {"hid": header_id}
    ).fetchall()

    if not rows:
        return

    # 更新类型
    type_codes = {row[1] for row in rows if row[1]}
    new_type = None
    if type_codes:
        if len(type_codes) == 1:
            new_type = type_codes.pop()
        elif 'tour' in type_codes:
            new_type = 'tour'
        else:
            new_type = 'package'

    # 更新描述
    ref_descs = [row[0] for row in rows if row[0]]
    new_desc = ' / '.join(ref_descs) if ref_descs else None

    # 构建UPDATE
    updates = []
    params = {"id": header_id}
    if new_type is not None:
        updates.append("type = :type")
        params["type"] = new_type
    if new_desc is not None:
        updates.append("`desc` = :desc")
        params["desc"] = new_desc

    if updates:
        connection.execute(
            text(f"UPDATE project_headers SET {', '.join(updates)} WHERE id = :id"),
            params
        )


def _on_ref_change(mapper, connection, target):
    """REF创建/修改后，更新所属项目的type和desc"""
    _update_header_via_sql(connection, target.header_id)


def _on_ref_delete(mapper, connection, target):
    """REF删除后，更新所属项目的type和desc"""
    _update_header_via_sql(connection, target.header_id)


event.listen(ProjectRef, 'after_insert', _on_ref_change)
event.listen(ProjectRef, 'after_update', _on_ref_change)
event.listen(ProjectRef, 'after_delete', _on_ref_delete)
