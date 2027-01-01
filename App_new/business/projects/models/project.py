# -*- coding: utf-8 -*-
"""项目核心模型 - 客户和项目主表相关"""

from App_new.exts import db
from datetime import datetime
from sqlalchemy import event


class CustomerCompany(db.Model):
    """公司模型 - 统一管理客户和供应商"""
    __tablename__ = 'customer_companies'

    id = db.Column(db.Integer, primary_key=True)
    company_name = db.Column(db.String(100), nullable=False, unique=True, comment='公司名称')
    company_code = db.Column(db.String(50), nullable=True, comment='公司代码')
    alias = db.Column(db.String(50), nullable=True, comment='简称/别名（供搜索，如 QJEC；与 company_code 的 UEN 分开，不覆盖）')
    contact_person = db.Column(db.String(50), nullable=True, comment='联系人')
    contact_phone = db.Column(db.String(20), nullable=True, comment='联系电话')
    contact_email = db.Column(db.String(100), nullable=True, comment='联系邮箱')
    address = db.Column(db.Text, nullable=True, comment='公司地址')
    industry = db.Column(db.String(50), nullable=True, comment='行业')
    company_size = db.Column(db.String(20), nullable=True, comment='公司规模')
    credit_limit = db.Column(db.Numeric(15, 2), nullable=True, comment='信用额度')
    currency = db.Column(db.String(10), default='SGD', comment='币种')
    status = db.Column(db.Enum('active', 'inactive', 'suspended'), default='active', comment='状态')
    remarks = db.Column(db.Text, nullable=True, comment='备注')
    click_count = db.Column(db.Integer, default=0, comment='点击次数')
    last_clicked_at = db.Column(db.DateTime, nullable=True, comment='最后点击时间')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    created_by = db.Column(db.String(50), nullable=True, comment='创建人')
    legal_person = db.Column(db.String(100))

    # 所属员工（归属）：设置后仅该员工本人 + 2级员工/管理员 可见、可编辑、可访问；为空则所有员工共享
    staff_id = db.Column(db.Integer, db.ForeignKey('auth_users.id'), nullable=True, comment='所属员工ID')
    staff = db.relationship('AuthUser', foreign_keys=[staff_id])

    # 负责维护同事：产品到期后由谁联系该旅行社更新。只表示分工，不影响可见范围
    maintainer_id = db.Column(db.Integer, db.ForeignKey('auth_users.id'), nullable=True, comment='负责维护同事ID（产品到期联系更新）')
    maintainer = db.relationship('AuthUser', foreign_keys=[maintainer_id])

    # 集团/关联标签（用于标识同一集团下的多个公司，如 BAONENG, ALIBABA 等）
    group_name = db.Column(db.String(100), nullable=True, comment='集团/关联标签')

    # ========== 公司角色标识 ==========
    is_customer = db.Column(db.Boolean, default=True, nullable=False, comment='是否为客户')
    is_supplier = db.Column(db.Boolean, default=False, nullable=False, comment='是否为供应商')

    # ========== 供应商专属字段 ==========
    supplier_type_id = db.Column(db.Integer, db.ForeignKey('business_types.id'), nullable=True, comment='供应商类型ID')
    country = db.Column(db.String(50), nullable=True, comment='国家')
    city = db.Column(db.String(50), nullable=True, comment='城市')
    region = db.Column(db.String(50), nullable=True, comment='地区')

    # 关联项目
    projects = db.relationship('ProjectHeader', backref='company', lazy='dynamic')
    # 供应商类型关联
    supplier_type = db.relationship('BusinessType', foreign_keys=[supplier_type_id])

    # 个人客户的占位公司名（小写）：不是真公司，对客单据应显示联系人姓名
    INDIVIDUAL_NAMES = ('个人', 'cash', '现金', 'cash sales')

    def __repr__(self):
        return f'<CustomerCompany {self.company_name}>'

    @property
    def is_individual(self):
        """是否为个人客户的占位公司（个人 / CASH / CASH SALES 等）"""
        return self.is_individual_name(self.company_name)

    @classmethod
    def is_individual_name(cls, name):
        """公司名是否为个人客户的占位名（不区分大小写）"""
        return (name or '').strip().lower() in cls.INDIVIDUAL_NAMES
    
    def increment_click_count(self):
        """增加点击次数"""
        self.click_count = (self.click_count or 0) + 1
        self.last_clicked_at = datetime.utcnow()
        self.updated_at = datetime.utcnow()

    @property
    def supplier_type_display(self):
        """获取供应商类型的显示名称"""
        if self.supplier_type:
            return self.supplier_type.name
        return None

    @property
    def staff_display_name(self):
        """所属员工显示名（无则返回 None）"""
        if not self.staff:
            return None
        prof = getattr(self.staff, 'profile', None)
        if prof and hasattr(prof, 'get_full_name'):
            name = prof.get_full_name()
            if name:
                return name
        return self.staff.username

    @property
    def role_display(self):
        """获取公司角色显示"""
        roles = []
        if self.is_customer:
            roles.append('客户')
        if self.is_supplier:
            roles.append('供应商')
        return ' / '.join(roles) if roles else '未设置'

    @property
    def name(self):
        """向后兼容：返回公司名称（原 Supplier.name）"""
        return self.company_name

    @property
    def name_en(self):
        """向后兼容：返回公司名称（英文）"""
        return self.company_name

    @property
    def phone(self):
        """向后兼容：返回联系电话（原 Supplier.phone）"""
        return self.contact_phone

    @property
    def email(self):
        """向后兼容：返回联系邮箱（原 Supplier.email）"""
        return self.contact_email

    @property
    def notes(self):
        """向后兼容：返回备注（原 Supplier.notes）"""
        return self.remarks

    @property
    def supplier_type_code(self):
        """获取供应商类型代码"""
        if self.supplier_type:
            return self.supplier_type.code
        return None

    def to_dict(self):
        """转换为字典格式"""
        return {
            'id': self.id,
            'company_name': self.company_name,
            'company_code': self.company_code,
            'alias': self.alias,
            'contact_person': self.contact_person,
            'contact_phone': self.contact_phone,
            'contact_email': self.contact_email,
            'address': self.address,
            'industry': self.industry,
            'company_size': self.company_size,
            'credit_limit': float(self.credit_limit) if self.credit_limit else None,
            'currency': self.currency,
            'status': self.status,
            'remarks': self.remarks,
            'click_count': self.click_count,
            'last_clicked_at': self.last_clicked_at.isoformat() if self.last_clicked_at else None,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None,
            'created_by': self.created_by,
            'group_name': self.group_name,
            # 新增字段
            'is_customer': self.is_customer,
            'is_supplier': self.is_supplier,
            'supplier_type_id': self.supplier_type_id,
            'supplier_type_display': self.supplier_type_display,
            'country': self.country,
            'city': self.city,
            'region': self.region,
            'role_display': self.role_display
        }


class CompanyContact(db.Model):
    """公司联系人模型"""
    __tablename__ = 'company_contacts'

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey('customer_companies.id', ondelete='CASCADE'), nullable=False, comment='公司ID')
    name = db.Column(db.String(100), nullable=False, comment='联系人姓名')
    position = db.Column(db.String(100), nullable=True, comment='职位')
    phone = db.Column(db.String(50), nullable=True, comment='电话')
    email = db.Column(db.String(100), nullable=True, comment='邮箱')
    wechat = db.Column(db.String(50), nullable=True, comment='微信')
    is_primary = db.Column(db.Boolean, default=False, comment='是否主要联系人')
    remarks = db.Column(db.Text, nullable=True, comment='备注')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # 关联关系
    company = db.relationship('CustomerCompany', backref=db.backref('contacts', lazy='dynamic', cascade='all, delete-orphan'))

    def __repr__(self):
        return f'<CompanyContact {self.name}>'

    def to_dict(self):
        """转换为字典格式"""
        return {
            'id': self.id,
            'company_id': self.company_id,
            'name': self.name,
            'position': self.position,
            'phone': self.phone,
            'email': self.email,
            'wechat': self.wechat,
            'is_primary': self.is_primary,
            'remarks': self.remarks,
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M') if self.created_at else None,
            'updated_at': self.updated_at.strftime('%Y-%m-%d %H:%M') if self.updated_at else None
        }


class CompanyFile(db.Model):
    """公司文件/附件模型"""
    __tablename__ = 'company_files'

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    company_id = db.Column(db.Integer, db.ForeignKey('customer_companies.id', ondelete='CASCADE'), nullable=False, comment='公司ID')
    filename = db.Column(db.String(255), nullable=False, comment='原始文件名')
    stored_filename = db.Column(db.String(255), nullable=False, comment='存储文件名')
    file_path = db.Column(db.String(500), nullable=False, comment='文件存储路径')
    file_size = db.Column(db.Integer, nullable=True, comment='文件大小（字节）')
    file_type = db.Column(db.String(100), nullable=True, comment='文件类型/MIME类型')
    description = db.Column(db.String(500), nullable=True, comment='文件描述')
    uploaded_by = db.Column(db.String(100), nullable=True, comment='上传人')
    created_at = db.Column(db.DateTime, default=datetime.utcnow, comment='上传时间')

    # 关联关系
    company = db.relationship('CustomerCompany', backref=db.backref('files', lazy='dynamic', cascade='all, delete-orphan'))

    def __repr__(self):
        return f'<CompanyFile {self.filename}>'

    @property
    def file_size_display(self):
        """格式化显示文件大小"""
        if not self.file_size:
            return '未知'
        if self.file_size < 1024:
            return f'{self.file_size} B'
        elif self.file_size < 1024 * 1024:
            return f'{self.file_size / 1024:.1f} KB'
        else:
            return f'{self.file_size / (1024 * 1024):.1f} MB'

    @property
    def file_extension(self):
        """获取文件扩展名"""
        import os
        _, ext = os.path.splitext(self.filename)
        return ext.lower() if ext else ''

    @property
    def icon_class(self):
        """根据文件类型返回图标类名"""
        ext = self.file_extension
        if ext in ['.pdf']:
            return 'fa-file-pdf'
        elif ext in ['.doc', '.docx']:
            return 'fa-file-word'
        elif ext in ['.xls', '.xlsx']:
            return 'fa-file-excel'
        elif ext in ['.ppt', '.pptx']:
            return 'fa-file-powerpoint'
        elif ext in ['.jpg', '.jpeg', '.png', '.gif', '.webp']:
            return 'fa-file-image'
        elif ext in ['.zip', '.rar', '.7z']:
            return 'fa-file-archive'
        else:
            return 'fa-file'

    def to_dict(self):
        """转换为字典格式"""
        return {
            'id': self.id,
            'company_id': self.company_id,
            'filename': self.filename,
            'stored_filename': self.stored_filename,
            'file_size': self.file_size,
            'file_size_display': self.file_size_display,
            'file_type': self.file_type,
            'file_extension': self.file_extension,
            'icon_class': self.icon_class,
            'description': self.description,
            'uploaded_by': self.uploaded_by,
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M') if self.created_at else None
        }


class ProjectFile(db.Model):
    """项目文件/附件模型"""
    __tablename__ = 'project_files'

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    header_id = db.Column(db.Integer, db.ForeignKey('project_headers.id', ondelete='CASCADE'), nullable=False, comment='项目ID')
    filename = db.Column(db.String(255), nullable=False, comment='原始文件名')
    stored_filename = db.Column(db.String(255), nullable=False, comment='存储文件名')
    file_path = db.Column(db.String(500), nullable=False, comment='文件存储路径')
    file_size = db.Column(db.Integer, nullable=True, comment='文件大小（字节）')
    file_type = db.Column(db.String(100), nullable=True, comment='文件类型/MIME类型')
    description = db.Column(db.String(500), nullable=True, comment='文件描述')
    uploaded_by = db.Column(db.String(100), nullable=True, comment='上传人')
    created_at = db.Column(db.DateTime, default=datetime.utcnow, comment='上传时间')

    # 关联关系
    header = db.relationship('ProjectHeader', backref=db.backref('files', lazy='dynamic', cascade='all, delete-orphan'))

    def __repr__(self):
        return f'<ProjectFile {self.filename}>'

    @property
    def file_size_display(self):
        """格式化显示文件大小"""
        if not self.file_size:
            return '未知'
        if self.file_size < 1024:
            return f'{self.file_size} B'
        elif self.file_size < 1024 * 1024:
            return f'{self.file_size / 1024:.1f} KB'
        else:
            return f'{self.file_size / (1024 * 1024):.1f} MB'

    @property
    def file_extension(self):
        """获取文件扩展名"""
        import os
        _, ext = os.path.splitext(self.filename)
        return ext.lower() if ext else ''

    @property
    def icon_class(self):
        """根据文件类型返回图标类名"""
        ext = self.file_extension
        if ext in ['.pdf']:
            return 'fa-file-pdf'
        elif ext in ['.doc', '.docx']:
            return 'fa-file-word'
        elif ext in ['.xls', '.xlsx']:
            return 'fa-file-excel'
        elif ext in ['.ppt', '.pptx']:
            return 'fa-file-powerpoint'
        elif ext in ['.jpg', '.jpeg', '.png', '.gif', '.webp']:
            return 'fa-file-image'
        elif ext in ['.zip', '.rar', '.7z']:
            return 'fa-file-archive'
        else:
            return 'fa-file'

    def to_dict(self):
        """转换为字典格式"""
        return {
            'id': self.id,
            'header_id': self.header_id,
            'filename': self.filename,
            'stored_filename': self.stored_filename,
            'file_size': self.file_size,
            'file_size_display': self.file_size_display,
            'file_type': self.file_type,
            'file_extension': self.file_extension,
            'icon_class': self.icon_class,
            'description': self.description,
            'uploaded_by': self.uploaded_by,
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M') if self.created_at else None
        }


class ProjectReminder(db.Model):
    """项目提醒模型 - 支持多条提醒"""
    __tablename__ = 'project_reminders'

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    header_id = db.Column(db.Integer, db.ForeignKey('project_headers.id', ondelete='CASCADE'), nullable=False, comment='项目ID')
    reminder_event = db.Column(db.String(200), nullable=False, comment='提醒事件描述')
    reminder_date = db.Column(db.Date, nullable=False, comment='提醒日期')
    is_completed = db.Column(db.Boolean, default=False, comment='是否已完成')
    reminder_sent = db.Column(db.Boolean, default=False, comment='是否已发送提醒')
    created_by = db.Column(db.String(100), nullable=True, comment='创建人')
    created_at = db.Column(db.DateTime, default=datetime.utcnow, comment='创建时间')

    # 关联关系
    header = db.relationship('ProjectHeader', backref=db.backref('reminders', lazy='dynamic', cascade='all, delete-orphan'))

    def __repr__(self):
        return f'<ProjectReminder {self.id} - {self.reminder_event}>'

    def to_dict(self):
        """转换为字典格式"""
        return {
            'id': self.id,
            'header_id': self.header_id,
            'reminder_event': self.reminder_event,
            'reminder_date': self.reminder_date.strftime('%Y-%m-%d') if self.reminder_date else None,
            'reminder_date_display': self.reminder_date.strftime('%m-%d') if self.reminder_date else None,
            'is_completed': self.is_completed,
            'reminder_sent': self.reminder_sent,
            'created_by': self.created_by,
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M') if self.created_at else None
        }


class Customer(db.Model):
    """客户模型"""
    __tablename__ = 'customers'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False, comment='客户名称')
    phone = db.Column(db.String(20), nullable=True, comment='电话')
    email = db.Column(db.String(100), nullable=True, comment='邮箱')
    id_number = db.Column(db.String(30), nullable=True, comment='证件号码')
    id_type = db.Column(db.String(20), nullable=True, comment='证件类型')
    address = db.Column(db.Text, nullable=True, comment='地址')
    company = db.Column(db.String(100), nullable=True, comment='公司名称')
    contact_person = db.Column(db.String(50), nullable=True, comment='联系人')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # 关系 - 如果需要与项目主表关联，可以添加以下关系
    # headers = db.relationship('ProjectHeader', backref='customer')

    def __repr__(self):
        return f'<Customer {self.name}>'

    def to_dict(self):
        """转换为字典格式"""
        return {
            'id': self.id,
            'name': self.name,
            'phone': self.phone,
            'email': self.email,
            'id_number': self.id_number,
            'id_type': self.id_type,
            'address': self.address,
            'company': self.company,
            'contact_person': self.contact_person
        }


class ProjectHeader(db.Model):
    """
    项目主表（HID头表）
    """
    __tablename__ = 'project_headers'

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    hid = db.Column(db.String(20), unique=True, nullable=False, comment='项目编号（如H20240702001）')
    desc = db.Column(db.Text, comment='项目描述')
    company_id = db.Column(db.Integer, db.ForeignKey('customer_companies.id'), comment='客户公司ID')
    limit = db.Column(db.String(50), comment='额度限制')
    contact = db.Column(db.String(50), comment='联系人')
    dept = db.Column(db.String(50), comment='部门')
    staff_id = db.Column(db.Integer, db.ForeignKey('auth_users.id', ondelete='SET NULL'), nullable=True, comment='经办人ID')
    staff_name = db.Column(db.String(50), comment='经办人姓名(缓存)')
    currency = db.Column(db.String(10), comment='币种')
    leader_name = db.Column(db.String(100), nullable=True)
    type = db.Column(db.String(50), comment='类型')
    status = db.Column(
        db.Enum('draft', 'active', 'completed', 'cancelled'),
        default='active',
        nullable=False,
        comment='状态'
    )
    created_at = db.Column(db.DateTime, default=datetime.utcnow, comment='创建时间')
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, comment='最后更新时间')
    last_updated_by = db.Column(db.String(50), comment='最后操作人')
    remarks = db.Column(db.Text, comment='备注')
    # 提醒相关字段
    reminder_event = db.Column(db.String(200), comment='提醒事件描述')
    reminder_date = db.Column(db.DateTime, comment='提醒日期')
    reminder_sent = db.Column(db.Boolean, default=False, comment='是否已发送提醒邮件')

    # 结算相关字段
    is_settled = db.Column(db.Boolean, default=False, nullable=False, comment='是否已结算')
    settled_at = db.Column(db.DateTime, nullable=True, comment='结算时间')
    settled_by = db.Column(db.String(50), nullable=True, comment='结算人')
    settlement_batch_id = db.Column(db.Integer, db.ForeignKey('settlement_batches.id'), nullable=True, comment='结算单ID')

    # 利润分配字段
    order_type = db.Column(db.String(20), nullable=True, comment='订单类型(小单/中单/大单等)')
    operator_profit = db.Column(db.Numeric(12, 2), nullable=True, comment='操作员利润')
    sales_profit = db.Column(db.Numeric(12, 2), nullable=True, comment='业务员利润')
    company_profit = db.Column(db.Numeric(12, 2), nullable=True, comment='公司利润')

    # 关联主单：退款/调整单指回它调整的原始订单。
    # 分成规则是按**总利润**分档的，不是按增量分档：10 块单独成单落到小单档(40/30/30)，
    # 并进 2000 的大单则是(20/40/40)，同一笔钱分成差一倍。结算时若本单挂了主单，
    # 就用主单的利润决定档位，金额仍按本单利润分。
    related_header_id = db.Column(db.Integer, db.ForeignKey('project_headers.id'), nullable=True,
                                  comment='关联主单ID(退款/调整单指回原订单)')

    # 操作员和业务员字段（利润分配关联人员，支持多选，逗号分隔）
    operator_ids = db.Column(db.String(200), nullable=True, comment='操作员ID列表(逗号分隔)')
    operator_names = db.Column(db.String(500), nullable=True, comment='操作员姓名列表(逗号分隔)')
    salesperson_ids = db.Column(db.String(200), nullable=True, comment='业务员ID列表(逗号分隔)')
    salesperson_names = db.Column(db.String(500), nullable=True, comment='业务员姓名列表(逗号分隔)')

    # 关联REF明细
    refs = db.relationship('ProjectRef', backref='header', cascade='all, delete-orphan')
    
    # 关联项目人员
    members = db.relationship('ProjectMember', backref='project', cascade='all, delete-orphan', lazy='dynamic')
    
    # 注意：CustomerCompany模型中已经定义了 backref='company'，这里不需要重复定义

    # 经办人关联
    staff = db.relationship('AuthUser', foreign_keys=[staff_id])

    # 关联主单（自关联）：related.adjustments 可拿到该主单下的所有调整单
    related_header = db.relationship('ProjectHeader', remote_side=[id],
                                     foreign_keys=[related_header_id],
                                     backref='adjustments')

    @property
    def staff_display_name(self):
        """获取经办人显示名称 - 优先从关联获取，回退到缓存字段"""
        if self.staff:
            profile = self.staff.profile
            if profile:
                name = profile.get_full_name()
                if name and name != '未设置姓名':
                    return name
            return self.staff.username
        return self.staff_name or '-'

    @property
    def display_desc(self):
        """
        获取显示用的项目描述
        如果 desc 是 "-" 或空，则使用第一个 REF 的 description
        """
        if not self.desc or self.desc.strip() in ['-', '']:
            # 获取第一个 REF 的 description
            if self.refs:
                first_ref = self.refs[0] if isinstance(self.refs, list) else self.refs.first()
                if first_ref and first_ref.description:
                    return first_ref.description
            return self.desc or '-'
        return self.desc

    @property
    def leader_member_name(self):
        """
        从项目人员名单中获取 leader 的名字
        优先返回 is_leader=True 的成员名字
        """
        leader = self.members.filter_by(is_leader=True).first()
        if leader:
            return leader.member_name
        return None

    def __repr__(self):
        return f'<ProjectHeader {self.hid} - {self.desc}>'

    def to_dict(self):
        """转换为字典格式"""
        return {
            'id': self.id,
            'hid': self.hid,
            'desc': self.desc,
            'company_id': self.company_id,
            'limit': self.limit,
            'contact': self.contact,
            'dept': self.dept,
            'staff_id': self.staff_id,
            'staff_name': self.staff_display_name,
            'currency': self.currency,
            'leader_name': self.leader_name,
            'type': self.type,
            'source': self.source,
            'country': self.country,
            'status': self.status,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None,
            'last_updated_by': self.last_updated_by,
            'remarks': self.remarks,
            'is_settled': self.is_settled,
            'settled_at': self.settled_at.isoformat() if self.settled_at else None,
            'settled_by': self.settled_by,
            'order_type': self.order_type,
            'operator_profit': float(self.operator_profit) if self.operator_profit else None,
            'sales_profit': float(self.sales_profit) if self.sales_profit else None,
            'company_profit': float(self.company_profit) if self.company_profit else None,
            'related_header_id': self.related_header_id,
            'operator_ids': self.operator_ids,
            'operator_names': self.operator_names,
            'salesperson_ids': self.salesperson_ids,
            'salesperson_names': self.salesperson_names
        }

    @classmethod
    def generate_hid(cls):
        """生成项目编号（HID）"""
        # 格式: H + 数字序号, 例如: H1, H2, H3...

        try:
            # 查找最后一个HID编号 - 使用更简单的方法
            last_headers = cls.query.filter(
                cls.hid.like('H%')
            ).all()
            
            if last_headers:
                # 提取所有数字部分并找到最大值
                max_number = 0
                for header in last_headers:
                    try:
                        if header.hid and header.hid.startswith('H'):
                            number_part = header.hid[1:]  # 去掉'H'前缀
                            if number_part.isdigit():
                                number = int(number_part)
                                if number > max_number:
                                    max_number = number
                    except (ValueError, AttributeError, IndexError):
                        continue
                
                new_number = max_number + 1
            else:
                new_number = 1
            
            return f'H{new_number}'
            
        except Exception as e:
            print(f"DEBUG: generate_hid 方法出错: {e}")
            # 如果出错，返回默认值
            return "H1"

    @property
    def total_selling_amount(self):
        """总销售金额"""
        total = 0
        for ref in self.refs:
            if ref.selling_price:
                total += float(ref.selling_price)
        return total

    @property
    def total_cost_amount(self):
        """总成本金额"""
        total = 0
        for ref in self.refs:
            if ref.cost_price:
                total += float(ref.cost_price)
        return total

    @property
    def total_profit(self):
        """总利润"""
        return self.total_selling_amount - self.total_cost_amount

    @property
    def total_invoiced_selling_amount(self):
        """已开票的销售金额（只有开了发票的REF才形成应收款）"""
        total = 0
        for ref in self.refs:
            if ref.selling_price and ref.is_invoiced:
                total += float(ref.selling_price)
        return total

    @property
    def uninvoiced_selling_amount(self):
        """未开票的销售金额（不计入应收款）"""
        return self.total_selling_amount - self.total_invoiced_selling_amount

    @property
    def total_paid_amount(self):
        """总已付款金额"""
        from .receipt import ProjectReceipt  # 避免循环导入
        total = 0
        for ref in self.refs:
            if ref.selling_price:
                # 使用辅助方法计算该REF的实际已收款总额
                ref_received = ProjectReceipt.get_ref_total_received(ref.id, self.id)
                total += ref_received
        return total

    @property
    def total_unpaid_amount(self):
        """总未付款金额（仅统计已开票的REF，未开票不产生应收）"""
        return sum(ref.unpaid_amount for ref in self.refs)

    @property
    def payment_status_summary(self):
        """付款状态汇总"""
        paid_count = sum(1 for ref in self.refs if ref.payment_status == 'paid')
        partial_count = sum(1 for ref in self.refs if ref.payment_status == 'partial')
        unpaid_count = sum(1 for ref in self.refs if ref.payment_status == 'unpaid')
        total_count = len(self.refs)

        return {
            'paid': paid_count,
            'partial': partial_count,
            'unpaid': unpaid_count,
            'total': total_count
        }

    def update_type_from_refs(self):
        """根据项目REF的业务类型自动更新项目type字段

        规则：
        - 所有REF类型相同 → 使用该类型的code
        - 任何REF包含tour类型 → 使用 'tour'
        - 其它混合类型 → 使用 'package'
        """
        from .ref import ProjectRef
        from App_new.shared.models.business_types import BusinessType

        # 获取所有未取消的REF的业务类型code
        refs = ProjectRef.query.filter(
            ProjectRef.header_id == self.id,
            ProjectRef.status != 'cancelled'
        ).all()

        if not refs:
            return

        type_codes = set()
        for ref in refs:
            bt = BusinessType.query.get(ref.ref_type_id)
            if bt:
                type_codes.add(bt.code)

        if not type_codes:
            return

        # 所有REF类型相同
        if len(type_codes) == 1:
            self.type = type_codes.pop()
        # 包含tour类型
        elif 'tour' in type_codes:
            self.type = 'tour'
        # 混合类型
        else:
            self.type = 'package'

    # 退款调整类型的 REF 不要求开发票：它记的是「供应商退回额(sell) / 退客户额(cost)」，
    # 不产生对客户的应收，开不出发票。没有这条豁免，退款调整单永远结算不了。
    REFUND_REF_TYPE_CODE = 'refund'

    @property
    def settle_blockers(self):
        """列出阻止本项目结算的具体原因，空列表表示可以结算

        口径与真正执行结算的 settle_project 保持一致——那里才是闸门。
        原先各处 can_settle 只返回 True/False，卡住时页面不说是哪一步没做完，
        建了退款调整单却忘了开 EO/收款就会静默卡死。
        """
        from .ref import ProjectRef
        from .eo import ProjectEO
        from .invoice import InvoiceItem
        from .receipt import ProjectReceipt
        from App_new.shared.models.business_types import BusinessType
        from App_new.exts import db

        if self.is_settled:
            return ['项目已结算']

        refs = ProjectRef.query.filter_by(header_id=self.id).all()
        if not refs:
            return ['项目没有 REF 记录']

        blockers = []

        # 1. 发票：退款调整类型豁免
        refund_type_ids = {
            t.id for t in BusinessType.query.filter_by(code=self.REFUND_REF_TYPE_CODE).all()
        }
        need_invoice = [r for r in refs if r.ref_type_id not in refund_type_ids]
        if need_invoice:
            # 走 ProjectInvoice.ref_ids（与 is_invoiced 同源），不要数 invoice_items：
            # 只有 334/546 张发票有明细行，但 546 张都有 ref_ids，
            # 数明细行会把业务上已完成的项目永远卡住
            invoiced = ProjectRef.get_refs_invoiced_bulk([self.id])
            missing = [r for r in need_invoice if not invoiced.get(r.id)]
            if missing:
                names = ', '.join(r.ref_number for r in missing[:5])
                more = '...' if len(missing) > 5 else ''
                blockers.append(f'有 {len(missing)} 个 REF 未开发票：{names}{more}')

        # 2. EO：每条 REF 都要有 EO，且都已付款
        eos = ProjectEO.query.filter(ProjectEO.ref_id.in_([r.id for r in refs])).all()
        eo_by_ref = {eo.ref_id: eo for eo in eos}
        no_eo = [r for r in refs if r.id not in eo_by_ref]
        if no_eo:
            names = ', '.join(r.ref_number for r in no_eo[:5])
            more = '...' if len(no_eo) > 5 else ''
            blockers.append(f'有 {len(no_eo)} 个 REF 未生成 EO：{names}{more}')

        # 以 is_paid 为准，不看 pay_amount：库里有 24 个 EO 是 is_paid=1 但金额 0/NULL
        # （零金额 EO 是合法的），按金额判会把它们误判成未付款
        unpaid_eos = [eo for eo in eos if not eo.is_paid]
        if unpaid_eos:
            names = ', '.join(eo.eo_number for eo in unpaid_eos[:5])
            more = '...' if len(unpaid_eos) > 5 else ''
            blockers.append(f'有 {len(unpaid_eos)} 个 EO 未付款：{names}{more}')

        # 3. 未收款：以「未作废发票的未收合计」为准，不用「REF售价合计 − 已收」。
        # 后者是两套账：收款只能分配到发票，能收的上限就是发票未收合计
        # （见 ProjectReceipt.get_project_unpaid_amount 的说明）。
        # REF 售价是内部数字，可能与实际开给客户的发票不一致——例如 H260 的
        # REF 售价 0 但开了 80 的发票且已收齐，按旧算法会被判成「收款超出售价 80」，
        # 明明客户已付清却永远结算不了。
        unpaid = ProjectReceipt.get_project_unpaid_amount(self.id)
        if unpaid > 0.01:
            blockers.append(f'还有 S${unpaid:.2f} 未收款（按未作废发票的未收合计）')

        return blockers

    @property
    def can_settle(self):
        """判断项目是否可结算

        可结算条件：
        - 项目尚未结算 (is_settled = False)
        - 项目有 REF 记录
        - 所有 REF 都已生成 EO
        - 所有 EO 都已完成付款 (is_paid = True)
        - 所有 REF 的 payment_status 都是 'paid'（收款已完成）
        """
        if self.is_settled:
            return False  # 已结算的项目不再显示为可结算

        refs = list(self.refs)
        if not refs:
            return False  # 没有 REF 的项目不可结算

        for ref in refs:
            # 检查是否生成了 EO
            if not ref.eos:
                return False  # 有 REF 未生成 EO
            # 检查 EO 是否已付款
            if not ref.eos.is_paid:
                return False  # 有 EO 未完成付款
            # 检查 REF 收款状态
            if ref.payment_status != 'paid':
                return False  # 有 REF 未收齐款项

        return True


class EmailTemplate(db.Model):
    """邮件模板模型"""
    __tablename__ = 'email_templates'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False, comment='模板名称')
    subject = db.Column(db.String(255), nullable=False, comment='邮件主题')
    body = db.Column(db.Text, nullable=False, comment='邮件正文（支持HTML和变量替换）')
    category = db.Column(db.String(50), nullable=True, comment='分类：flight/hotel/visa/invoice等')
    is_active = db.Column(db.Boolean, default=True, comment='是否启用')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    created_by = db.Column(db.String(50), nullable=True, comment='创建人')

    def __repr__(self):
        return f'<EmailTemplate {self.name}>'

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'subject': self.subject,
            'body': self.body,
            'category': self.category,
            'is_active': self.is_active,
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M') if self.created_at else None
        }


class ProjectEmail(db.Model):
    """项目邮件发送记录"""
    __tablename__ = 'project_emails'

    id = db.Column(db.Integer, primary_key=True)
    header_id = db.Column(db.Integer, db.ForeignKey('project_headers.id', ondelete='CASCADE'), nullable=False, comment='项目ID')
    template_id = db.Column(db.Integer, db.ForeignKey('email_templates.id', ondelete='SET NULL'), nullable=True, comment='使用的模板ID')
    subject = db.Column(db.String(255), nullable=False, comment='邮件主题')
    body = db.Column(db.Text, nullable=False, comment='邮件正文')
    recipients = db.Column(db.Text, nullable=False, comment='收件人（JSON格式）')
    cc = db.Column(db.Text, nullable=True, comment='抄送人（JSON格式）')
    attachments = db.Column(db.Text, nullable=True, comment='附件列表（JSON格式）')
    status = db.Column(db.Enum('draft', 'sent', 'failed'), default='draft', comment='状态')
    sent_at = db.Column(db.DateTime, nullable=True, comment='发送时间')
    error_message = db.Column(db.Text, nullable=True, comment='错误信息')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    created_by = db.Column(db.String(50), nullable=True, comment='发送人')

    # 关联关系
    header = db.relationship('ProjectHeader', backref=db.backref('emails', lazy='dynamic'))
    template = db.relationship('EmailTemplate', backref=db.backref('emails', lazy='dynamic'))

    def __repr__(self):
        return f'<ProjectEmail {self.id} - {self.subject}>'

    def to_dict(self):
        import json
        return {
            'id': self.id,
            'header_id': self.header_id,
            'template_id': self.template_id,
            'subject': self.subject,
            'body': self.body,
            'recipients': json.loads(self.recipients) if self.recipients else [],
            'cc': json.loads(self.cc) if self.cc else [],
            'attachments': json.loads(self.attachments) if self.attachments else [],
            'status': self.status,
            'sent_at': self.sent_at.strftime('%Y-%m-%d %H:%M') if self.sent_at else None,
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M') if self.created_at else None,
            'created_by': self.created_by
        }


# staff_id 变更时自动同步 staff_name 缓存字段
@event.listens_for(ProjectHeader.staff_id, 'set')
def _sync_staff_name(target, value, oldvalue, initiator):
    """当 staff_id 被设置时，自动从员工表同步 staff_name"""
    if value is not None and value != oldvalue:
        try:
            from App_new.auth.models.auth import AuthUser
            user = db.session.get(AuthUser, value)
            if user:
                if user.profile:
                    name = user.profile.get_full_name()
                    if name and name != '未设置姓名':
                        target.staff_name = name
                        return
                target.staff_name = user.username
        except Exception:
            pass
    elif value is None:
        target.staff_name = None


# 操作员、业务员必填：没填的提成结算时分不到任何人
_STAFF_ROLES = (('operator', '操作员'), ('salesperson', '业务员'))


@event.listens_for(ProjectHeader, 'before_insert')
def _require_staff_on_insert(mapper, connection, target):
    """新建订单时保证操作员、业务员都有，所有建单入口共用

    没填就用经办人；只有姓名、对不上账号的不猜，直接报错，避免提成算给别人。
    """
    for role, label in _STAFF_ROLES:
        if (getattr(target, f'{role}_ids') or '').strip():
            continue
        name = (getattr(target, f'{role}_names') or '').strip()
        if name and name != (target.staff_name or '').strip():
            raise ValueError(f'{label}「{name}」找不到对应的员工账号，请先选择{label}')
        if not target.staff_id:
            raise ValueError(f'{label}必填，不能创建订单')
        setattr(target, f'{role}_ids', str(target.staff_id))
        setattr(target, f'{role}_names', target.staff_name)


@event.listens_for(ProjectHeader, 'before_update')
def _keep_staff_on_update(mapper, connection, target):
    """已填的操作员、业务员不能清空；历史空数据不受影响，仍可改其它字段"""
    for role, label in _STAFF_ROLES:
        history = db.inspect(target).attrs[f'{role}_ids'].history
        if history.has_changes() and not (getattr(target, f'{role}_ids') or '').strip():
            raise ValueError(f'{label}必填，不能清空')
