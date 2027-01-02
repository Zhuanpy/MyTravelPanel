# -*- coding: utf-8 -*-
"""信件生成器：写信、历史信件、生成 PDF"""
import datetime

from flask import Blueprint, abort, current_app, jsonify, render_template, request, send_file
from flask_login import current_user
from werkzeug.utils import secure_filename

from App_new.business.tour.models.Packagemodels import CompanyInfo
from App_new.exts import db
from App_new.shared.models.company_letter import CompanyLetter
from App_new.utils.letter_pdf import build_letter_pdf, company_letterhead

# 员工登录由 shared/access_guard.py 统一检查
letters = Blueprint('letters', __name__)

PAGE_SIZE = 30


def _visible_letters():
    """1 级员工只能看自己的信件，2 级员工和管理员看全部"""
    query = CompanyLetter.query
    if current_user.role.name == 'staff' and ((current_user.profile and current_user.profile.staff_level) or 1) < 2:
        query = query.filter(CompanyLetter.created_by == current_user.id)
    return query


def _get_letter(letter_id):
    letter = _visible_letters().filter(CompanyLetter.id == letter_id).first()
    if letter is None:
        abort(404)
    return letter


@letters.route('/letter_generator')
def letter_generator():
    """信件生成器页面"""
    last = (CompanyLetter.query.filter_by(created_by=current_user.id)
            .order_by(CompanyLetter.updated_at.desc(), CompanyLetter.id.desc()).first())
    # 签名人信息沿用自己上一封信的，不用每次重填
    sender = {name: getattr(last, name) or '' for name in CompanyLetter.SENDER_FIELDS} if last else {}
    limits = {name: getattr(CompanyLetter, name).type.length for name in CompanyLetter.TEXT_FIELDS}
    return render_template('shared/own_company/letter_generator.html', sender=sender, limits=limits,
                           company=company_letterhead(CompanyInfo.query.first()))


@letters.route('/letters')
def list_letters():
    """历史信件列表（JSON）"""
    query = _visible_letters()
    keyword = request.args.get('q', '').strip()
    if keyword:
        columns = (CompanyLetter.subject, CompanyLetter.recipient_name, CompanyLetter.recipient_company,
                   CompanyLetter.body)
        query = query.filter(db.or_(*(column.contains(keyword, autoescape=True) for column in columns)))
    page = query.order_by(CompanyLetter.updated_at.desc(), CompanyLetter.id.desc()).paginate(
        page=request.args.get('page', 1, type=int), per_page=PAGE_SIZE, error_out=False)
    return jsonify({'success': True, 'letters': [item.to_list_item() for item in page.items],
                    'total': page.total, 'has_next': page.has_next})


@letters.route('/letters/<int:letter_id>')
def get_letter(letter_id):
    return jsonify({'success': True, 'letter': _get_letter(letter_id).to_dict()})


@letters.route('/letters/save', methods=['POST'])
def save_letter():
    """保存信件：带 id 为修改原信件，否则新建"""
    data = request.get_json(silent=True) or {}
    values = {name: str(data.get(name) or '').strip() for name in CompanyLetter.TEXT_FIELDS}
    for name, (label, required) in CompanyLetter.TEXT_FIELDS.items():
        limit = getattr(CompanyLetter, name).type.length
        if required and not values[name]:
            return jsonify({'success': False, 'message': f'请填写{label}'}), 400
        if limit and len(values[name]) > limit:
            return jsonify({'success': False, 'message': f'{label}太长，最多 {limit} 个字符'}), 400
    try:
        letter_date = datetime.date.fromisoformat(str(data.get('letter_date') or ''))
    except ValueError:
        return jsonify({'success': False, 'message': '请填写正确的日期'}), 400

    letter = _get_letter(data['id']) if data.get('id') else CompanyLetter(created_by=current_user.id)
    try:
        letter.letter_date = letter_date
        for name, value in values.items():
            setattr(letter, name, value)
        letter.updated_at = datetime.datetime.utcnow()
        db.session.add(letter)
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('保存信件失败')
        return jsonify({'success': False, 'message': '保存失败，请稍后再试'}), 500
    return jsonify({'success': True, 'id': letter.id})


@letters.route('/letters/<int:letter_id>/delete', methods=['POST'])
def delete_letter(letter_id):
    letter = _get_letter(letter_id)
    try:
        db.session.delete(letter)
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('删除信件失败')
        return jsonify({'success': False, 'message': '删除失败，请稍后再试'}), 500
    return jsonify({'success': True})


@letters.route('/letters/<int:letter_id>/pdf')
def letter_pdf(letter_id):
    """按保存的内容生成 PDF"""
    letter = _get_letter(letter_id)
    date = letter.letter_date
    content = {**letter.to_dict(), 'date': f'{date:%B} {date.day}, {date.year}'}
    buffer = build_letter_pdf(content, company_letterhead(CompanyInfo.query.first()), current_app.static_folder)
    name = secure_filename(letter.recipient_company or letter.recipient_name) or 'Letter'
    return send_file(buffer, as_attachment=True, mimetype='application/pdf',
                     download_name=f'JOYFUL_ESCAPES_{name}_{date:%Y%m%d}.pdf')
