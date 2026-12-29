# -*- coding: utf-8 -*-
"""客户 / 供应商 Excel 导出、导入（两个列表页共用，role 为 customer 或 supplier）

用途：本地整理好公司资料，导出后到线上导入（反过来也可以）。两边的数据库 id 不同，
所以文件里不放 id，按公司名称（不分大小写）匹配：有就更新，没有就新建。
空单元格表示"不改"，不会清空已有资料。
"""

import io
from datetime import datetime
from decimal import Decimal, InvalidOperation

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from App_new.business.projects.models.project import CompanyContact, CustomerCompany
from App_new.exts import db
from App_new.shared.forms.company_forms import CustomerCompanyForm
from App_new.shared.models.business_types import BusinessType
from App_new.utils.staff_names import get_staff_options, get_user_name_map

ROLE_LABELS = {'customer': '客户', 'supplier': '供应商'}  # 也是公司那张表的名字
SHEET_CONTACT = '联系人'

# (表头, 字段, 列宽)；类型、员工、行业、规模、状态存的是名称，导入时再换成 id / 代码
_NAME = [('公司名称', 'company_name', 38), ('简称', 'alias', 12), ('公司代码', 'company_code', 16)]
_PLACE = [('国家', 'country', 14), ('城市', 'city', 14), ('地区', 'region', 14)]
_CONTACT = [('联系人', 'contact_person', 16), ('联系电话', 'contact_phone', 20), ('邮箱', 'contact_email', 26),
            ('地址', 'address', 36), ('币种', 'currency', 8), ('集团/关联', 'group_name', 14)]
_LAST = [('状态', 'status', 8), ('备注', 'remarks', 36)]
COMPANY_COLUMNS = {
    'supplier': _NAME + [('供应商类型', 'supplier_type', 12)] + _PLACE + _CONTACT + [('维护同事', 'maintainer', 14)] + _LAST,
    'customer': _NAME + _CONTACT + [('行业', 'industry', 12), ('规模', 'company_size', 12), ('信用额度', 'credit_limit', 12)]
                + _PLACE + [('所属员工', 'staff', 14)] + _LAST,
}
CONTACT_COLUMNS = [
    ('公司名称', 'company_name', 38), ('姓名', 'name', 18), ('职位', 'position', 16), ('电话', 'phone', 20),
    ('邮箱', 'email', 26), ('微信', 'wechat', 18), ('主要联系人', 'is_primary', 12), ('备注', 'remarks', 30),
]
COMPANY_LABELS = {field: label for columns in COMPANY_COLUMNS.values() for label, field, _ in columns}
CONTACT_LABELS = {field: label for label, field, _ in CONTACT_COLUMNS}

STATUS_LABELS = {'active': '活跃', 'inactive': '停用', 'suspended': '暂停'}
# 数据库存代码、表格里写中文的字段；行业和规模的选项以编辑页表单为准
CHOICES = {
    'status': STATUS_LABELS,
    'industry': {k: v for k, v in CustomerCompanyForm.industry.kwargs['choices'] if k},
    'company_size': {k: v for k, v in CustomerCompanyForm.company_size.kwargs['choices'] if k},
}
# 员工字段：表格里的列 → 数据库字段
STAFF_FIELDS = {'maintainer': 'maintainer_id', 'staff': 'staff_id'}


class CompanyExcelError(Exception):
    """文件不能用，提示给用户"""


def _choice_code(field, text):
    """中文名或代码都认，认不出返回 None"""
    if field == 'status' and text == '非活跃':
        return 'inactive'
    return next((code for code, label in CHOICES[field].items() if text.lower() == code or text == label), None)


def _key(name):
    return ' '.join(str(name or '').split()).casefold()


def _write_sheet(sheet, columns, rows):
    sheet.append([label for label, _, _ in columns])
    for cell in sheet[1]:
        cell.font = Font(bold=True)
        cell.fill = PatternFill('solid', fgColor='FEF3C7')
    for number, row in enumerate(rows, 2):
        for index, (_, field, _) in enumerate(columns, 1):
            value = _text(row.get(field))
            if value:
                cell = sheet.cell(number, index, value)
                cell.data_type = 's'  # 一律按文字存：电话不丢前导 0，"=" 开头的内容也不会被当成公式
                cell.number_format = '@'
    for index, (_, _, width) in enumerate(columns, 1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    sheet.freeze_panes = 'B2'


def build_workbook(companies, role):
    """导出为 Excel；companies 为空时就是一份空白模板"""
    users = get_user_name_map()
    company_rows, contact_rows = [], []
    for c in companies:
        row = {field: getattr(c, field, None) for _, field, _ in COMPANY_COLUMNS[role]}
        row.update({field: users.get(getattr(c, column)) for field, column in STAFF_FIELDS.items()})
        row.update({field: labels.get(row.get(field), row.get(field)) for field, labels in CHOICES.items()})
        row['supplier_type'] = c.supplier_type_display
        company_rows.append(row)
        for contact in c.contacts.order_by(CompanyContact.id):
            item = {field: getattr(contact, field) for field in CONTACT_LABELS if field != 'company_name'}
            item.update(company_name=c.company_name, is_primary='是' if contact.is_primary else '')
            contact_rows.append(item)

    book = Workbook()
    _write_sheet(book.active, COMPANY_COLUMNS[role], company_rows)
    book.active.title = ROLE_LABELS[role]
    _write_sheet(book.create_sheet(SHEET_CONTACT), CONTACT_COLUMNS, contact_rows)
    notes = book.create_sheet('填写说明')
    notes.column_dimensions['A'].width = 100
    lines = [
        '公司名称必填，按名称匹配（不分大小写）：系统里已有的会更新，没有的会新建。改名请在系统里改。',
        '单元格留空表示不改，不会清空系统里已有的内容。',
        '状态可填：' + '、'.join(STATUS_LABELS.values()) + '；新建时留空为活跃。',
        f'一家公司有多个联系人时，在「联系人」表里一人一行，公司名称要和「{ROLE_LABELS[role]}」表一致。',
    ]
    if role == 'supplier':
        lines += ['供应商类型可填：' + '、'.join(t.name for t in _supplier_types()),
                  '维护同事填系统里的员工姓名；对不上的会提示，并跳过这一项。']
    else:
        lines += ['行业可填：' + '、'.join(CHOICES['industry'].values()),
                  '规模可填：' + '、'.join(CHOICES['company_size'].values()),
                  '所属员工填系统里的员工姓名：填了就只有这位员工和 2 级员工/管理员能看到；新建时留空，所有员工都能看到。']
    for number, line in enumerate(lines, 1):
        notes.append([f'{number}. {line}'])
    output = io.BytesIO()
    book.save(output)
    output.seek(0)
    return output


def _supplier_types():
    return BusinessType.query.filter_by(is_active=True).order_by(BusinessType.sort_order).all()


def _text(value):
    if value is None:
        return ''
    if isinstance(value, float) and value.is_integer():
        value = int(value)  # Excel 把电话存成数字时，去掉尾巴的 .0
    if isinstance(value, datetime):
        return value.strftime('%Y-%m-%d')
    return str(value).replace('\r\n', '\n').strip()


def _read_sheet(sheet, columns):
    """按表头取列（顺序可以变，多余的列忽略），返回 [(行号, {字段: 文字})]"""
    fields = {label: field for label, field, _ in columns}
    rows = sheet.iter_rows(values_only=True)
    header = [fields.get(_text(h).rstrip('*').strip()) for h in next(rows, ())]
    if 'company_name' not in header:
        raise CompanyExcelError(f'「{sheet.title}」表的第一行没有「公司名称」这一列，请用导出的文件或模板填写')
    result = []
    for number, values in enumerate(rows, 2):
        row = {field: _text(v) for field, v in zip(header, values) if field}
        if any(row.values()):
            result.append((number, row))
    return result


def _too_long(model, field, value):
    length = getattr(model.__table__.c[field].type, 'length', None)
    return f'超过 {length} 个字符' if length and len(value) > length else None


def _plan_contacts(company, rows, item):
    """比对联系人（同公司内按姓名匹配），返回 [(已有联系人或 None, 要写入的字段)]"""
    existing = {_key(c.name): c for c in company.contacts} if company else {}
    plans, seen = [], set()
    for number, row in rows:
        name = row.get('name', '')
        if not name:
            item['warnings'].append(f'「联系人」第 {number} 行没有姓名，跳过')
            continue
        if _key(name) in seen:
            item['warnings'].append(f'联系人 {name} 重复，只用第一行')
            continue
        seen.add(_key(name))
        contact, values = existing.get(_key(name)), {}
        for field in CONTACT_LABELS:
            value = row.get(field, '')
            if field in ('company_name', 'is_primary') or not value or (contact and field == 'name'):
                continue
            problem = _too_long(CompanyContact, field, value)
            if problem:
                item['errors'].append(f'联系人 {name} 的{CONTACT_LABELS[field]}{problem}')
            elif not contact or _text(getattr(contact, field)) != value:
                values[field] = value
        if row.get('is_primary') in ('是', 'Y', 'y', '1', 'TRUE', 'True') and not (contact and contact.is_primary):
            values['is_primary'] = True
        if values:
            plans.append((contact, values))
            item['changes'].append(f"{'更新' if contact else '新增'}联系人 {name}")
    return plans


def plan_import(data, role, can_access):
    """读文件并和数据库比对，不写入。返回 (每家公司的处理计划, 整体提示)"""
    try:
        book = load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    except Exception:
        raise CompanyExcelError('打不开这个文件，请选择 .xlsx 格式的 Excel')
    label = ROLE_LABELS[role]
    for other in ROLE_LABELS.values():
        if other != label and other in book.sheetnames:
            raise CompanyExcelError(f'这是{other}的文件，请到{other}列表页导入')
    # 只有一张表、表名不同的也认
    if label not in book.sheetnames and len(book.sheetnames) > 1:
        raise CompanyExcelError(f'文件里没有「{label}」这张表，请用导出的文件或模板填写')
    rows = _read_sheet(book[label] if label in book.sheetnames else book.worksheets[0], COMPANY_COLUMNS[role])
    if not rows:
        raise CompanyExcelError(f'文件里没有{label}')
    contacts = {}
    if SHEET_CONTACT in book.sheetnames:
        for number, row in _read_sheet(book[SHEET_CONTACT], CONTACT_COLUMNS):
            contacts.setdefault(_key(row.get('company_name')), []).append((number, row))

    companies = {_key(c.company_name): c for c in CustomerCompany.query.all()}
    types = {_key(t.name): t for t in _supplier_types()}
    staff = {}
    for s in get_staff_options():
        staff.setdefault(_key(s['name']), []).append(s['id'])
    users = get_user_name_map()

    items, seen = [], {}
    for number, row in rows:
        name = ' '.join(row.get('company_name', '').split())
        key = _key(name)
        company = companies.get(key) if key else None
        item = {'row': number, 'name': name or '（空）', 'changes': [], 'warnings': [], 'errors': [],
                'company': company, 'values': {}, 'contacts': []}
        items.append(item)
        if not name:
            item['errors'].append('公司名称不能为空')
            continue
        if key in seen:
            item['errors'].append(f'和第 {seen[key]} 行重复')
            continue
        seen[key] = number
        incoming = contacts.pop(key, [])
        if company and not can_access(company):
            item['errors'].append('这家公司归属其他员工，无权修改')
            continue

        # 先换算成数据库里的值，再逐项比对
        special = {'company_name', 'supplier_type', 'credit_limit', *STAFF_FIELDS, *CHOICES}
        values = {f: v for f, v in row.items() if v and f not in special}
        if 'group_name' in values:
            values['group_name'] = values['group_name'].upper()  # 和编辑页一致
        if 'currency' in values:
            values['currency'] = values['currency'].upper()
        shown = dict(values)
        if row.get('supplier_type'):
            matched = types.get(_key(row['supplier_type']))
            if matched:
                values['supplier_type_id'], shown['supplier_type_id'] = matched.id, matched.name
            else:
                item['warnings'].append(f"没有「{row['supplier_type']}」这种供应商类型，跳过这一项")
        for field, column in STAFF_FIELDS.items():
            if not row.get(field):
                continue
            matched = staff.get(_key(row[field]), [])
            if len(matched) == 1:
                values[column], shown[column] = matched[0], row[field]
            else:
                text = f"{COMPANY_LABELS[field]}「{row[field]}」{'有重名' if matched else '在系统里找不到'}，跳过这一项"
                if field == 'staff' and not company:
                    text += '；导入后所有员工都能看到这个客户'
                item['warnings'].append(text)
        for field, labels in CHOICES.items():
            if not row.get(field):
                continue
            code = _choice_code(field, row[field])
            if code:
                values[field], shown[field] = code, labels[code]
            else:
                item['warnings'].append(f"{COMPANY_LABELS[field]}「{row[field]}」不认识，跳过这一项")
        if row.get('credit_limit'):
            try:
                amount = Decimal(row['credit_limit'].replace(',', ''))
                if not (amount.is_finite() and 0 <= amount < 10 ** 13):
                    raise InvalidOperation
                values['credit_limit'] = shown['credit_limit'] = amount.quantize(Decimal('0.01'))
            except InvalidOperation:
                item['warnings'].append(f"信用额度「{row['credit_limit']}」不是有效金额，跳过这一项")
        for field, value in {**values, 'company_name': name}.items():
            problem = _too_long(CustomerCompany, field, value) if isinstance(value, str) and field not in CHOICES else None
            if problem:
                item['errors'].append(f'{COMPANY_LABELS[field]}{problem}')

        if company:
            flag = f'is_{role}'
            if not getattr(company, flag):
                values[flag] = True
                item['changes'].append(f'系统里已有这家公司，但不是{label}，将同时标为{label}')
            # 公司表的联系人跟着联系人列表走，有列表时不单独改
            if company.contacts.count() or incoming:
                values.pop('contact_person', None)
            old_shown = {'supplier_type_id': company.supplier_type_display}
            old_shown.update({column: users.get(getattr(company, column)) for column in STAFF_FIELDS.values()})
            old_shown.update({f: names.get(getattr(company, f), getattr(company, f)) for f, names in CHOICES.items()})
            labels = {**COMPANY_LABELS, 'supplier_type_id': '供应商类型',
                      **{column: COMPANY_LABELS[f] for f, column in STAFF_FIELDS.items()}}
            for field, value in list(values.items()):
                old = getattr(company, field)
                if field == flag:
                    continue
                # 只差首尾空格、换行符写法，或同一选项存成了中文的，不算改动
                if (_text(old) if isinstance(value, str) else old) == value or (
                        field in CHOICES and old_shown[field] == shown[field]):
                    del values[field]
                else:
                    item['changes'].append(f"{labels[field]}：{old_shown.get(field, old) or '空'} → {shown[field]}")
        item['values'] = values
        item['contacts'] = _plan_contacts(company, incoming, item)

    warnings = []
    if contacts:
        names = [rows[0][1].get('company_name') or '（空）' for rows in contacts.values()]
        more = f' 等 {len(names)} 家公司' if len(names) > 3 else ''
        warnings.append(f"「联系人」表里的 {'、'.join(names[:3])}{more}不在「{label}」表里，已跳过这些联系人")
    for item in items:
        item['action'] = ('error' if item['errors'] else 'create' if not item['company']
                          else 'update' if item['changes'] else 'same')
    return items, warnings


def apply_import(items, role, username):
    """写入选中的公司（不提交），返回处理过的公司"""
    done = []
    for item in items:
        company = item['company']
        if not company:
            company = CustomerCompany(company_name=item['name'].upper(), is_customer=role == 'customer',
                                      is_supplier=role == 'supplier',
                                      status='active', currency='SGD', created_by=username)
            db.session.add(company)
        for field, value in item['values'].items():
            setattr(company, field, value)
        db.session.flush()
        for contact, values in item['contacts']:
            if values.get('is_primary'):
                CompanyContact.query.filter_by(company_id=company.id, is_primary=True).update({'is_primary': False})
            if contact:
                for field, value in values.items():
                    setattr(contact, field, value)
            else:
                db.session.add(CompanyContact(company_id=company.id, **values))
            db.session.flush()
        done.append(company)
    return done
