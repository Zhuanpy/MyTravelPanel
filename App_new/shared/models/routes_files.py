from flask import Blueprint, render_template, request, redirect, url_for, jsonify, flash, send_file
from App_new.utils.VisaForm import MyPdfFile
from App_new.utils.WordToPdf import WordToPDFConverter
import os
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import SimpleDocTemplate, Paragraph
from io import BytesIO
import datetime

# 创建蓝图
files_process = Blueprint('files_process', __name__)


def is_ajax():
    return request.headers.get('X-Requested-With') == 'XMLHttpRequest'


@files_process.route('/file_processing')
def file_processing():
    return render_template('shared/utils/pdf.html')


@files_process.route('/pdf_to_pdf', methods=['POST'])
def merge_pdf_to_pdf():
    try:
        path = request.form.get('pdfFolderPath')
        if not path:
            if is_ajax():
                return jsonify({'success': False, 'message': '请提供PDF文件夹路径'}), 400
            flash('请提供PDF文件夹路径')
            return redirect(url_for('files_process.file_processing'))
            
        if not os.path.exists(path) or not os.path.isdir(path):
            if is_ajax():
                return jsonify({'success': False, 'message': '提供的文件夹路径无效或不存在'}), 400
            flash('提供的文件夹路径无效或不存在')
            return redirect(url_for('files_process.file_processing'))
            
        f = MyPdfFile(path)
        f.merge_pdf2pdf()
        
        if is_ajax():
            return jsonify({'success': True, 'message': 'PDF合并成功'})
        flash('PDF合并成功')
        return redirect(url_for('files_process.file_processing'))
    except Exception as e:
        if is_ajax():
            return jsonify({'success': False, 'message': f'处理失败：{str(e)}'}), 500
        flash(f'处理失败：{str(e)}')
        return redirect(url_for('files_process.file_processing'))


@files_process.route('/images_to_pdf', methods=['POST'])
def merge_images_to_pdf():
    try:
        path = request.form.get('imageFolderPath')
        if not path:
            if is_ajax():
                return jsonify({'success': False, 'message': '请提供图片文件夹路径'}), 400
            flash('请提供图片文件夹路径')
            return redirect(url_for('files_process.file_processing'))
            
        if not os.path.exists(path) or not os.path.isdir(path):
            if is_ajax():
                return jsonify({'success': False, 'message': '提供的文件夹路径无效或不存在'}), 400
            flash('提供的文件夹路径无效或不存在')
            return redirect(url_for('files_process.file_processing'))
            
        f = MyPdfFile(path)
        f.merge_images2pdf()
        
        if is_ajax():
            return jsonify({'success': True, 'message': '图片合并为PDF成功'})
        flash('图片合并为PDF成功')
        return redirect(url_for('files_process.file_processing'))
    except Exception as e:
        if is_ajax():
            return jsonify({'success': False, 'message': f'处理失败：{str(e)}'}), 500
        flash(f'处理失败：{str(e)}')
        return redirect(url_for('files_process.file_processing'))


@files_process.route('/word_to_pdf', methods=['POST'])
def word_to_pdf():
    folder_path = request.form.get('worldFolderPath')
    # 检查是否接收到路径
    if not folder_path:
        if is_ajax():
            return jsonify({'success': False, 'message': '请提供Word文件夹路径'}), 400
        flash('请提供Word文件夹路径')
        return redirect(url_for('files_process.file_processing'))

    # 检查路径是否有效
    if not os.path.exists(folder_path) or not os.path.isdir(folder_path):
        if is_ajax():
            return jsonify({'success': False, 'message': '提供的文件夹路径无效或不存在'}), 400
        flash('提供的文件夹路径无效或不存在')
        return redirect(url_for('files_process.file_processing'))

    try:
        # 初始化 WordToPDFConverter
        converter = WordToPDFConverter(folder_path)

        # 启动文件处理
        converter.process_files()

        # 返回成功信息
        if is_ajax():
            return jsonify({'success': True, 'message': 'Word转PDF成功'})
        flash('Word转PDF成功')
        return redirect(url_for('files_process.file_processing'))

    except FileNotFoundError as fnf_error:
        if is_ajax():
            return jsonify({'success': False, 'message': f'浏览器驱动未找到或路径错误: {fnf_error}'}), 500
        flash(f'浏览器驱动未找到或路径错误: {fnf_error}')
        return redirect(url_for('files_process.file_processing'))

    except RuntimeError as runtime_error:
        if is_ajax():
            return jsonify({'success': False, 'message': f'文件处理时发生错误: {runtime_error}'}), 500
        flash(f'文件处理时发生错误: {runtime_error}')
        return redirect(url_for('files_process.file_processing'))

    except Exception as e:
        if is_ajax():
            return jsonify({'success': False, 'message': f'未知错误: {e}'}), 500
        flash(f'未知错误: {e}')
        return redirect(url_for('files_process.file_processing'))

@files_process.route('/test_letter')
def test_letter():
    """信件生成器测试页面"""
    return render_template('shared/company_manager/test_letter.html')


@files_process.route('/letter_demo')
def letter_demo():
    """信件生成器演示页面"""
    return render_template('shared/company_manager/letter_demo.html')


@files_process.route('/test_simple_pdf')
def test_simple_pdf():
    """测试简单的PDF生成功能"""
    try:
        # 创建PDF
        buffer = BytesIO()
        doc = SimpleDocTemplate(buffer, pagesize=A4)
        story = []
        
        # 获取样式
        styles = getSampleStyleSheet()
        normal_style = styles['Normal']
        
        # 添加简单内容
        story.append(Paragraph("JOYFUL ESCAPE", normal_style))
        story.append(Paragraph("Travel & Tourism Services", normal_style))
        story.append(Paragraph("Test PDF Generation", normal_style))
        story.append(Paragraph("This is a test PDF to verify the generation works correctly.", normal_style))
        
        # 生成PDF
        doc.build(story)
        buffer.seek(0)
        
        return send_file(
            buffer,
            as_attachment=True,
            download_name='test_letter.pdf',
            mimetype='application/pdf'
        )
        
    except Exception as e:
        print(f"测试PDF生成错误: {e}")
        return jsonify({'error': str(e)}), 500
