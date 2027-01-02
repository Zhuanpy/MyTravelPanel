# -*- coding: utf-8 -*-
"""信件 PDF：抬头与发票打印页（invoice_detail.html 的 .print-invoice）保持一致

页面预览 letter_generator.html 用同一套尺寸，改这里的字号/间距时两边一起改。
"""
import os
from io import BytesIO
from itertools import groupby
from xml.sax.saxutils import escape

from reportlab.lib.colors import HexColor
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Flowable, Image, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table

NAVY = HexColor('#1F3A5F')
TEXT = HexColor('#333333')
GREY = HexColor('#777777')
BRAND_COLORS = ('#EE9420', '#5C9D33', '#1573B5')  # 取自 logo 配色

MARGIN_X = 20 * mm
CONTENT_WIDTH = A4[0] - 2 * MARGIN_X
PLAIN = [('LEFTPADDING', (0, 0), (-1, -1), 0), ('RIGHTPADDING', (0, 0), (-1, -1), 0),
         ('TOPPADDING', (0, 0), (-1, -1), 0), ('BOTTOMPADDING', (0, 0), (-1, -1), 0)]


class BrandRule(Flowable):
    """橙/绿/蓝三色分隔线"""

    def wrap(self, avail_width, avail_height):
        self.width = avail_width
        return avail_width, 2.25

    def draw(self):
        part = self.width / len(BRAND_COLORS)
        for i, color in enumerate(BRAND_COLORS):
            self.canv.setFillColor(HexColor(color))
            self.canv.rect(i * part, 0, part, 2.25, stroke=0, fill=1)


def _register_cn_fonts(static_folder):
    for name, filename in (('MSYH', 'msyh.ttc'), ('MSYH-Bold', 'msyhbd.ttc')):
        path = os.path.join(static_folder, 'fonts', filename)
        if name not in pdfmetrics.getRegisteredFontNames() and os.path.exists(path):
            pdfmetrics.registerFont(TTFont(name, path, subfontIndex=0))


def _needs_cn_font(char):
    """Helvetica 只有西文字符，其余（中文等）要换字体，否则印成方块"""
    try:
        char.encode('cp1252')
        return False
    except UnicodeEncodeError:
        return True


def _paragraph(text, style):
    """纯文本转段落：转义 & < >，非西文字符换中文字体"""
    text = text.strip()
    cn_font = 'MSYH-Bold' if style.fontName.endswith('Bold') else 'MSYH'
    has_font = cn_font in pdfmetrics.getRegisteredFontNames()
    parts = []
    for is_cn, chars in groupby(text, _needs_cn_font):
        part = escape(''.join(chars))
        parts.append(f'<font name="{cn_font}">{part}</font>' if is_cn and has_font else part)
    # 中文句子没有空格，要按字换行，否则会超出页面
    if sum(map(_needs_cn_font, text)) > len(text) / 2:
        style = ParagraphStyle(style.name + 'CN', parent=style, wordWrap='CJK')
    return Paragraph(''.join(parts), style)


def _first_image(static_folder, *candidates, **size):
    """返回第一个能用的图片；只给 height 时按比例算宽度"""
    for relative_path in filter(None, candidates):
        path = os.path.join(static_folder, relative_path)
        if os.path.exists(path):
            width, height = ImageReader(path).getSize()
            return Image(path, width=size['height'] * width / height, height=size['height'])
    return ''


def _header(company, static_folder):
    base = ParagraphStyle('HeaderInfo', fontName='Helvetica', fontSize=8.25, leading=12.8,
                          alignment=TA_RIGHT, textColor=TEXT)
    name = ParagraphStyle('HeaderName', parent=base, fontName='Helvetica-Bold', fontSize=10.5,
                          leading=15, textColor=NAVY)
    lines = [_paragraph(company['name'], name)]
    for label, key in (('TA License No.: ', 'ta_license'), ('Email: ', 'email'), ('Website: ', 'website')):
        if company[key]:
            lines.append(_paragraph(label + company[key], base))
    logo = _first_image(static_folder, 'JE/logo_invoice.png', company['logo_path'], 'JE/LOGO.jpg', height=48)
    return Table([[logo, lines]], colWidths=[CONTENT_WIDTH * 0.45, CONTENT_WIDTH * 0.55],
                 style=PLAIN + [('VALIGN', (0, 0), (-1, -1), 'MIDDLE')])


def company_letterhead(company):
    """公司信息整理成抬头要用的字段；company 为 None 时用默认值"""
    def get(field):
        return (getattr(company, field, None) or '').strip()

    return {
        'name': get('company_name') or 'JOYFUL ESCAPES PTE. LTD',
        'ta_license': get('ta_license'),
        'email': get('email'),
        'website': get('website').replace('https://', '').replace('http://', '').strip('/'),
        'address': ' '.join(get('address').split()),
        'logo_path': get('logo_path'),
        'stamp_path': get('stamp_path'),
    }


def build_letter_pdf(letter, company, static_folder):
    """letter: 表单字段字典（date 为已格式化的日期）；company: company_letterhead() 的结果"""
    _register_cn_fonts(static_folder)
    normal = ParagraphStyle('LetterBody', fontName='Helvetica', fontSize=10.5, leading=15.5, textColor=TEXT)
    bold = ParagraphStyle('LetterBold', parent=normal, fontName='Helvetica-Bold')

    story = [_header(company, static_folder), Spacer(1, 7.5), BrandRule(), Spacer(1, 24)]
    story += [_paragraph(letter['date'], normal), Spacer(1, 14)]

    if letter['recipient_name']:
        story.append(_paragraph(letter['recipient_name'], bold))
    for key in ('recipient_title', 'recipient_company', 'recipient_address'):
        if letter[key]:
            story.append(_paragraph(letter[key], normal))
    story.append(Spacer(1, 14))

    if letter['subject']:
        story += [_paragraph(f"Subject: {letter['subject']}", ParagraphStyle('Subject', parent=bold, textColor=NAVY)),
                  Spacer(1, 12)]

    for line in letter['body'].strip().splitlines():
        story.append(_paragraph(line, normal) if line.strip() else Spacer(1, 9))

    # 签名：留出手写签名的位置，电子章紧挨签名；整块不跨页
    signature = [_paragraph(letter['sender_name'], bold)] if letter['sender_name'] else []
    phone = letter['sender_phone']
    for line in (letter['sender_title'], letter['sender_dept'], f'Contact: {phone}' if phone else '', company['name']):
        if line:
            signature.append(_paragraph(line, normal))
    stamp = _first_image(static_folder, company['stamp_path'], 'JE/company digital stamp.png', height=76)
    sign_table = Table([[signature, stamp]], colWidths=[210, 90], hAlign='LEFT',
                       style=PLAIN + [('VALIGN', (0, 0), (-1, -1), 'BOTTOM')])
    story.append(KeepTogether([Spacer(1, 22), _paragraph('Yours faithfully,', normal), Spacer(1, 30), sign_table]))

    def draw_footer(canvas, doc):
        if not company['address']:
            return
        canvas.saveState()
        canvas.setFont('Helvetica', 8)
        canvas.setFillColor(GREY)
        canvas.drawCentredString(A4[0] / 2, 11 * mm, company['address'])
        canvas.restoreState()

    buffer = BytesIO()
    # SimpleDocTemplate 的页框自带 6pt 内边距，扣掉才是真正的页边距
    SimpleDocTemplate(buffer, pagesize=A4, leftMargin=MARGIN_X - 6, rightMargin=MARGIN_X - 6,
                      topMargin=13 * mm - 6, bottomMargin=20 * mm - 6,
                      title=letter['subject'] or 'Letter', author=company['name']
                      ).build(story, onFirstPage=draw_footer, onLaterPages=draw_footer)
    buffer.seek(0)
    return buffer
