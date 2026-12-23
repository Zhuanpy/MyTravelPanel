# -*- coding: utf-8 -*-
"""列表页导出 Excel 的通用工具"""

from io import BytesIO

from flask import send_file
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

XLSX_MIMETYPE = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'


def _write_row(ws, row_no, values):
    """写入一行；文本一律按字符串存，避免「=」开头的内容被当成公式执行"""
    for col_no, value in enumerate(values, start=1):
        cell = ws.cell(row=row_no, column=col_no)
        if isinstance(value, str):
            cell.value = ILLEGAL_CHARACTERS_RE.sub('', value)
            cell.data_type = 's'
        else:
            cell.value = value


def send_table_as_excel(filename, sheet_title, columns, rows, total_rows=()):
    """把表格数据生成 xlsx 并作为附件返回

    columns: [(表头, 列宽, 数字格式或 None), ...]
    rows / total_rows: 与 columns 等长的值列表；合计行加粗，不纳入自动筛选范围
    """
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_title

    _write_row(ws, 1, [c[0] for c in columns])
    for cell in ws[1]:
        cell.fill = PatternFill('solid', fgColor='2E7D32')
        cell.font = Font(color='FFFFFF', bold=True)
        cell.alignment = Alignment(horizontal='center', vertical='center')

    row_no = 1
    for values in rows:
        row_no += 1
        _write_row(ws, row_no, values)
    ws.auto_filter.ref = f'A1:{get_column_letter(len(columns))}{row_no}'

    for values in total_rows:
        row_no += 1
        _write_row(ws, row_no, values)
        for cell in ws[row_no]:
            cell.fill = PatternFill('solid', fgColor='E8F5E9')
            cell.font = Font(bold=True)

    for col_no, (_, width, number_format) in enumerate(columns, start=1):
        ws.column_dimensions[get_column_letter(col_no)].width = width
        if number_format:
            for r in range(2, row_no + 1):
                ws.cell(row=r, column=col_no).number_format = number_format
    ws.freeze_panes = 'A2'

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, mimetype=XLSX_MIMETYPE, as_attachment=True, download_name=filename)
