# -*- coding: utf-8 -*-
"""对账与业绩结算相关路由"""

from flask import Blueprint, render_template, jsonify, request, url_for, redirect, flash, send_file, current_app
from io import BytesIO
from flask_login import login_required, current_user
from App_new.exts import csrf, db
from App_new.utils.decorators import staff_only
from App_new.utils.report_utils import get_report_headers_string
from App_new.finance.services.soa_service import SOAService
from datetime import datetime, timedelta
from decimal import Decimal
import os
import tempfile
import pandas as pd
import logging
from openpyxl.utils import get_column_letter

# 创建logger
logger = logging.getLogger(__name__)

# 创建对账/结算蓝图
statement_blue = Blueprint('statement_routes', __name__)


## 旧对账页面和CSV导入路由已删除（数据已迁移到 ProjectHeader）


@statement_blue.route('/stats')
@login_required
@staff_only
def statement_stats():
    """旧对账数据统计（已废弃）"""
    return jsonify({'success': False, 'message': '旧对账数据已迁移到项目系统'}), 410


@statement_blue.route('/statement_data')
@login_required
@staff_only
def statement_data():
    """旧对账数据查看（已废弃，重定向到业绩结算页面）"""
    return redirect(url_for('statement_routes.performance_settlement'))


# ---- 以下为已删除的旧对账数据管理路由的占位符 ----
# clear_data, recalculate_subtotals, toggle_performance,
# update_consultants, delete_header, detail
# 这些路由操作的是已删除的旧预订数据表，不再需要


_REMOVED_ROUTES_MSG = """以下旧对账数据路由已删除（数据已迁移到ProjectHeader）:
statement_stats, statement_data(仅保留重定向), clear_data,
recalculate_subtotals, toggle_performance, update_consultants,
delete_header, detail"""  # noqa: E501 - 仅文档用


# ---- 保留的路由从这里开始 ----
# 以下是不依赖旧预订数据表的路由


## 以下旧预订数据管理路由已删除（旧预订数据表已废弃）:
# clear_data, recalculate_subtotals, toggle_performance,
# update_consultants, delete_header, detail


@statement_blue.route('/processing', methods=['GET', 'POST'])
@csrf.exempt
@login_required
@staff_only
def process_all_invoices():
    """处理全部订单"""
    import logging
    logger = logging.getLogger(__name__)
    
    try:
        logger.info("开始处理全部订单计算请求")
        
        from App_new.utils.Invoice import CountHid
        from App_new.config import Config
        from pathlib import Path
        
        # 初始化CountHid类
        booking_path = Path(Config.BILLING_DATA_PATH) / "BOOKING"
        logger.info(f"账单路径: {booking_path}")
        
        if not booking_path.exists():
            error_msg = f'账单路径不存在: {booking_path}'
            logger.error(error_msg)
            return jsonify({'error': error_msg}), 404
        
        # 检查子目录
        zz_path = booking_path / "Zz"
        if not zz_path.exists():
            error_msg = f'Zz文件夹不存在: {zz_path}'
            logger.error(error_msg)
            return jsonify({'error': error_msg}), 404
        
        logger.info("创建CountHid实例")
        # 创建CountHid实例
        count_hid = CountHid(str(booking_path), name="Zz")
        
        logger.info("开始计算未结算订单")
        # 计算未结算订单
        # 返回值：(complete_month之后的总利润, 已结算利润)
        total_profit, settled_profit = count_hid.find_no_inv_booking()
        unsettled_profit = total_profit - settled_profit
        
        logger.info(f"计算完成 - 总利润: {total_profit}, 已结算: {settled_profit}, 未结算: {unsettled_profit}")
        
        # 格式化结果信息
        complete_month_str = str(count_hid._get_complete_month())
        complete_month_display = f"{complete_month_str[:4]}-{complete_month_str[4:]}" if len(complete_month_str) == 6 else complete_month_str
        
        result_info = f"""
📊 业绩结算统计报告

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
📈 {complete_month_display} 之后的利润汇总
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

💰 总业绩（{complete_month_display}之后）: ${total_profit:,.2f}
   ├─ ✅ 已结算利润: ${settled_profit:,.2f} ({settled_profit/total_profit*100:.1f}%)
   └─ ⏳ 未结算利润: ${unsettled_profit:,.2f} ({unsettled_profit/total_profit*100:.1f}%)

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
📋 说明
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

• 总业绩: {complete_month_display} 之后所有HID订单的利润总和
• 已结算: 公司已开具Invoice的订单利润
• 未结算: 尚未开具Invoice的订单利润（需要追踪）
• 已排除: disputed.txt 中标记的争议订单

💡 做账进度: 
• complete.txt 当前值: {complete_month_display}
• 表示此月份之前的订单已核对完成
• 如需查看更早月份，请修改 complete.txt 为更早日期
"""
        
        # 获取未结算订单的详细数据（可选）
        # unsettled_orders = count_hid.get_unsettled_orders()  # 如果需要详细列表，可以添加这个方法
        
        return jsonify({
            'result': result_info.strip(),
            'total_profit': total_profit,
            'settled_profit': settled_profit,
            'unsettled_profit': unsettled_profit,
            'summary': {
                'total_profit': float(total_profit),
                'settled_profit': float(settled_profit),
                'unsettled_profit': float(unsettled_profit),
                'complete_month': complete_month_display
            }
        })
        
    except FileNotFoundError as e:
        error_msg = f'路径错误: {str(e)}'
        logger.error(error_msg, exc_info=True)
        return jsonify({'error': error_msg}), 404
    except Exception as e:
        error_msg = f'处理失败: {str(e)}'
        logger.error(error_msg, exc_info=True)
        import traceback
        traceback.print_exc()
        return jsonify({'error': error_msg}), 500


@statement_blue.route('/processing_month', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def process_month_invoice():
    """处理指定月份订单"""
    import logging
    import re
    logger = logging.getLogger(__name__)
    
    try:
        logger.info("开始处理指定月份订单计算请求")
        
        from App_new.utils.Invoice import CountHid
        from App_new.config import Config
        from pathlib import Path
        
        # 获取请求中的月份参数
        data = request.get_json()
        month = data.get('month', '')  # 格式: YYYY-MM
        
        logger.info(f"请求月份: {month}")
        
        if not month:
            error_msg = '请提供月份参数'
            logger.warning(error_msg)
            return jsonify({'error': error_msg}), 400
        
        # 验证月份格式
        if not re.match(r'^\d{4}-(0[1-9]|1[0-2])$', month):
            error_msg = '月份格式错误，应为 YYYY-MM'
            logger.warning(f"{error_msg}, 实际输入: {month}")
            return jsonify({'error': error_msg}), 400
        
        # 初始化CountHid类
        booking_path = Path(Config.BILLING_DATA_PATH) / "BOOKING"
        logger.info(f"账单路径: {booking_path}")
        
        if not booking_path.exists():
            error_msg = f'账单路径不存在: {booking_path}'
            logger.error(error_msg)
            return jsonify({'error': error_msg}), 404
        
        # 检查子目录
        zz_path = booking_path / "Zz"
        if not zz_path.exists():
            error_msg = f'Zz文件夹不存在: {zz_path}'
            logger.error(error_msg)
            return jsonify({'error': error_msg}), 404
        
        logger.info("创建CountHid实例")
        # 创建CountHid实例
        count_hid = CountHid(str(booking_path), name="Zz")
        
        logger.info(f"开始计算 {month} 月份的未结算订单")
        # 计算指定月份之前的未结算订单
        total_profit, pre_profit = count_hid.find_no_inv_booking(pre_month=month)
        
        # 计算当前月份的利润
        current_month_profit = total_profit - pre_profit
        
        logger.info(f"{month} 月份计算完成 - 总利润: {total_profit}, 前期利润: {pre_profit}, 当前: {current_month_profit}")
        
        # 格式化结果
        result = f"""📊 {month} 月份订单计算完成

总利润: ${total_profit:,.2f}
{month} 之前利润: ${pre_profit:,.2f}
{month} 当前利润: ${current_month_profit:,.2f}"""
        
        return jsonify({
            'result': result,
            'month': month,
            'total_profit': total_profit,
            'pre_profit': pre_profit,
            'current_month_profit': current_month_profit
        })
        
    except FileNotFoundError as e:
        error_msg = f'路径错误: {str(e)}'
        logger.error(error_msg, exc_info=True)
        return jsonify({'error': error_msg}), 404
    except Exception as e:
        error_msg = f'处理失败: {str(e)}'
        logger.error(error_msg, exc_info=True)
        import traceback
        traceback.print_exc()
        return jsonify({'error': error_msg}), 500


@statement_blue.route('/open_statement_folder', methods=['GET', 'POST'])
@csrf.exempt
def open_statement_folder():
    """打开账单文件夹"""
    from App_new.config import Config
    from pathlib import Path
    
    folder_path = Path(Config.BILLING_DATA_PATH) / "BOOKING"
    
    # 如果文件夹不存在，则创建它
    if not folder_path.exists():
        try:
            folder_path.mkdir(parents=True, exist_ok=True)
            flash('文件夹不存在，已自动创建', 'info')
        except Exception as e:
            flash(f'创建文件夹失败：{str(e)}', 'error')
            return redirect(url_for("statement_routes.performance_settlement"))
    
    try:
        os.startfile(str(folder_path))
        flash('成功打开BOOKING文件夹', 'success')
    except Exception as e:
        flash(f'打开文件夹失败：{str(e)}', 'error')
    
    return redirect(url_for("statement_routes.performance_settlement"))


@statement_blue.route('/compare_reports', methods=['POST'])
@csrf.exempt
def compare_reports():
    """对比两个报表的利润列数据"""
    try:
        print("=== 开始处理报表对比请求 ===")
        
        # 获取上传的文件
        report_a = request.files.get('report_a')
        report_b = request.files.get('report_b')
        profit_column = request.form.get('profit_column', '').strip()
        header_setting = request.form.get('header_setting', 'default')
        custom_headers = request.form.get('custom_headers', '').strip()
        
        # 如果没有提供自定义表头，使用config中的默认表头
        if not custom_headers:
            custom_headers = get_report_headers_string('order_report')
        
        print(f"Debug: report_a filename = {report_a.filename if report_a else 'None'}")
        print(f"Debug: report_b filename = {report_b.filename if report_b else 'None'}")
        print(f"Debug: profit_column = {profit_column}")
        print(f"Debug: header_setting = {header_setting}")
        print(f"Debug: custom_headers = {custom_headers}")
        
        # 检查请求参数
        print(f"Debug: request.files keys = {list(request.files.keys())}")
        print(f"Debug: request.form keys = {list(request.form.keys())}")
        
        if not report_a or not report_b:
            return jsonify({'success': False, 'error': '请选择两个报表文件'})
        
        # 读取报表文件
        def read_report_file(file, header_setting, custom_headers=None):
            """读取Excel或CSV文件"""
            try:
                print(f"Debug: 读取文件 {file.filename}, header_setting={header_setting}")
                
                if file.filename.lower().endswith('.csv'):
                    if header_setting == 'none':
                        # 无表头，第一行是数据
                        df = pd.read_csv(file, encoding='utf-8', header=None)
                    elif header_setting == 'custom' and custom_headers:
                        # 使用自定义表头
                        headers = [h.strip() for h in custom_headers.split(',')]
                        df = pd.read_csv(file, encoding='utf-8', header=None, names=headers)
                    else:
                        # 使用默认表头（第一行作为表头）
                        df = pd.read_csv(file, encoding='utf-8')
                else:
                    # 处理Excel文件（.xlsx, .xls）
                    if header_setting == 'custom' and custom_headers:
                        # 使用自定义表头
                        headers = [h.strip() for h in custom_headers.split(',')]
                        print(f"Debug: 使用自定义表头: {headers}")
                        # 尝试不同的引擎
                        try:
                            df = pd.read_excel(file, header=None, names=headers, engine='openpyxl')
                        except:
                            try:
                                df = pd.read_excel(file, header=None, names=headers, engine='xlrd')
                            except:
                                # 最后尝试不指定引擎
                                df = pd.read_excel(file, header=None, names=headers)
                    else:
                        # 使用默认表头（第一行作为表头）
                        try:
                            df = pd.read_excel(file, engine='openpyxl')
                        except:
                            try:
                                df = pd.read_excel(file, engine='xlrd')
                            except:
                                # 最后尝试不指定引擎
                                df = pd.read_excel(file)
                return df
            except Exception as e:
                print(f"Debug: 文件读取最终失败: {str(e)}")
                raise Exception(f"读取文件失败: {str(e)}")
        
        # 读取两个报表
        print(f"Debug: 开始读取报表A...")
        df_a = read_report_file(report_a, header_setting, custom_headers)
        print(f"Debug: 报表A读取成功，列数: {len(df_a.columns)}, 行数: {len(df_a)}")
        print(f"Debug: 报表A列名: {list(df_a.columns)}")
        
        print(f"Debug: 开始读取报表B...")
        df_b = read_report_file(report_b, header_setting, custom_headers)
        print(f"Debug: 报表B读取成功，列数: {len(df_b.columns)}, 行数: {len(df_b)}")
        print(f"Debug: 报表B列名: {list(df_b.columns)}")
        
        # 检查利润列是否存在
        if profit_column not in df_a.columns:
            return jsonify({'success': False, 'error': f'报表A中未找到列: {profit_column}'})
        
        if profit_column not in df_b.columns:
            return jsonify({'success': False, 'error': f'报表B中未找到列: {profit_column}'})
        
        # 获取项目标识列（假设第一列是项目标识）
        id_column_a = df_a.columns[0]
        id_column_b = df_b.columns[0]
        
        # 创建数据字典，以项目标识为键
        data_a = {}
        data_b = {}
        
        # 处理报表A
        for _, row in df_a.iterrows():
            item_id = str(row[id_column_a]).strip()
            profit_value = row[profit_column]
            if pd.notna(profit_value):  # 排除空值
                try:
                    # 尝试转换为浮点数
                    float_value = float(profit_value)
                    data_a[item_id] = float_value
                except (ValueError, TypeError):
                    # 如果转换失败，记录警告并跳过
                    print(f"警告：报表A中项目 {item_id} 的利润值 '{profit_value}' 无法转换为数字，已跳过")
                    continue
        
        # 处理报表B
        for _, row in df_b.iterrows():
            item_id = str(row[id_column_b]).strip()
            profit_value = row[profit_column]
            if pd.notna(profit_value):  # 排除空值
                try:
                    # 尝试转换为浮点数
                    float_value = float(profit_value)
                    data_b[item_id] = float_value
                except (ValueError, TypeError):
                    # 如果转换失败，记录警告并跳过
                    print(f"警告：报表B中项目 {item_id} 的利润值 '{profit_value}' 无法转换为数字，已跳过")
                    continue
        
        # 找出不同的数据
        differences = []
        all_items = set(data_a.keys()) | set(data_b.keys())
        
        for item in all_items:
            value_a = data_a.get(item, 0)
            value_b = data_b.get(item, 0)
            
            if abs(value_a - value_b) > 0.01:  # 允许0.01的误差
                differences.append({
                    'item': item,
                    'value_a': f"{value_a:.2f}",
                    'value_b': f"{value_b:.2f}",
                    'difference': round(value_b - value_a, 2)
                })
        
        # 为两个报表添加对比列
        # 为报表A添加对比列
        df_a['数据一致性'] = '否'  # 默认设为否
        for idx, row in df_a.iterrows():
            item_id = str(row[id_column_a]).strip()
            value_a = data_a.get(item_id, 0)
            value_b = data_b.get(item_id, 0)
            if abs(value_a - value_b) <= 0.01:  # 如果差异小于等于0.01，认为相同
                df_a.at[idx, '数据一致性'] = '是'
        
        # 为报表B添加对比列
        df_b['数据一致性'] = '否'  # 默认设为否
        for idx, row in df_b.iterrows():
            item_id = str(row[id_column_b]).strip()
            value_a = data_a.get(item_id, 0)
            value_b = data_b.get(item_id, 0)
            if abs(value_a - value_b) <= 0.01:  # 如果差异小于等于0.01，认为相同
                df_b.at[idx, '数据一致性'] = '是'
        
        # 保存带有对比结果的报表到临时目录
        temp_dir = tempfile.mkdtemp()
        report_a_filename = f'报表A_对比结果_{os.path.basename(report_a.filename)}'
        report_b_filename = f'报表B_对比结果_{os.path.basename(report_b.filename)}'
        report_a_path = os.path.join(temp_dir, report_a_filename)
        report_b_path = os.path.join(temp_dir, report_b_filename)
        
        # 根据原文件格式保存
        if report_a.filename.lower().endswith('.csv'):
            df_a.to_csv(report_a_path, index=False, encoding='utf-8-sig')
        else:
            # 保存为Excel文件
            try:
                df_a.to_excel(report_a_path, index=False, engine='openpyxl')
            except:
                try:
                    df_a.to_excel(report_a_path, index=False, engine='xlwt')
                except:
                    # 最后尝试不指定引擎
                    df_a.to_excel(report_a_path, index=False)
            
        if report_b.filename.lower().endswith('.csv'):
            df_b.to_csv(report_b_path, index=False, encoding='utf-8-sig')
        else:
            # 保存为Excel文件
            try:
                df_b.to_excel(report_b_path, index=False, engine='openpyxl')
            except:
                try:
                    df_b.to_excel(report_b_path, index=False, engine='xlwt')
                except:
                    # 最后尝试不指定引擎
                    df_b.to_excel(report_b_path, index=False)
        
        # 将文件路径存储到session中供下载使用
        from flask import session
        session['report_a_path'] = report_a_path
        session['report_b_path'] = report_b_path
        session['report_a_filename'] = report_a_filename
        session['report_b_filename'] = report_b_filename
        
        # 统计信息
        summary = {
            'total_a': len(data_a),
            'total_b': len(data_b),
            'matched': len(all_items) - len(differences),
            'differences': len(differences)
        }
        
        # 添加处理信息
        processed_info = {
            'total_rows_a': len(df_a),
            'total_rows_b': len(df_b),
            'valid_profit_a': len(data_a),
            'valid_profit_b': len(data_b),
            'skipped_a': len(df_a) - len(data_a),
            'skipped_b': len(df_b) - len(data_b)
        }
        
        return jsonify({
            'success': True,
            'differences': differences,
            'summary': summary,
            'processed_info': processed_info
        })
        
    except Exception as e:
        print(f"Debug: 最终错误: {str(e)}")
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)})


def _get_staff_list():
    """获取员工列表（staff和admin角色），返回 [{'id': ..., 'name': ...}]"""
    from App_new.auth.models.auth import AuthUser, Role, UserProfile
    staff_role = Role.query.filter_by(name='staff').first()
    admin_role = Role.query.filter_by(name='admin').first()
    role_ids = []
    if staff_role:
        role_ids.append(staff_role.id)
    if admin_role:
        role_ids.append(admin_role.id)
    if not role_ids:
        return []
    staff_users = db.session.query(
        AuthUser.id,
        AuthUser.username,
        UserProfile.first_name,
        UserProfile.last_name
    ).outerjoin(
        UserProfile, AuthUser.id == UserProfile.user_id
    ).filter(
        AuthUser.role_id.in_(role_ids),
        AuthUser.is_active == True
    ).all()
    result = []
    for u in staff_users:
        if u.first_name or u.last_name:
            display_name = f"{u.first_name or ''}{u.last_name or ''}".strip()
        else:
            display_name = u.username
        result.append({'id': u.id, 'name': display_name})
    return result


def _build_staff_name_map(staff_list):
    """历史记录里的 {id: name} 映射

    不能只用 staff_list（只含在职员工）——员工离职停用后，他名下的历史项目
    就查不到名字、页面显示成 ID:23。这里以全量用户为底，staff_list 只作补充。
    """
    from App_new.utils.staff_names import get_user_name_map
    name_map = get_user_name_map()
    name_map.update({s['id']: s['name'] for s in staff_list})
    return name_map


def _missing_staff_roles(project):
    """项目没填的员工角色：operator 操作员 / salesperson 业务员（按 ID 算，只有姓名也分不到提成）"""
    return [role for role in ('operator', 'salesperson')
            if not any(x.strip().isdigit() for x in (getattr(project, f'{role}_ids') or '').split(','))]


def _missing_staff_warning(projects):
    """有提成但没填员工的项目提示；都填了返回 None"""
    from App_new.finance.utils.profit_distribution import estimate_profit_distributions

    missing = {p.id: roles for p in projects if (roles := _missing_staff_roles(p))}
    estimates = estimate_profit_distributions(missing)
    items, total = [], 0
    for p in projects:
        est = estimates.get(p.id)
        if not est:
            continue
        parts = [(name, est[key]) for role, name, key in (
            ('operator', '操作员', 'operator'), ('salesperson', '业务员', 'sales')
        ) if role in missing[p.id] and est[key]]
        if parts:
            amount = sum(v for _, v in parts)
            total += amount
            items.append(f"{p.hid}：没填{'、'.join(n for n, _ in parts)}，提成 {amount:.2f}")
    if not items:
        return None
    lines = items[:15] + ([f'……还有 {len(items) - 15} 个'] if len(items) > 15 else [])
    return (f'有 {len(items)} 个项目没填员工，共 {total:.2f} 提成不会分给任何人：\n\n'
            + '\n'.join(lines))


def _resolve_project_staff_display(projects, staff_name_map):
    """根据 operator_ids/salesperson_ids 解析每个项目的操作员/业务员显示名称"""
    result = {}
    for p in projects:
        op_ids = [int(s.strip()) for s in (p.operator_ids or '').split(',') if s.strip() and s.strip().isdigit()]
        sp_ids = [int(s.strip()) for s in (p.salesperson_ids or '').split(',') if s.strip() and s.strip().isdigit()]
        result[p.id] = {
            'operator_names': ', '.join(staff_name_map.get(uid, f'ID:{uid}') for uid in op_ids) if op_ids else (p.operator_names or '-'),
            'salesperson_names': ', '.join(staff_name_map.get(uid, f'ID:{uid}') for uid in sp_ids) if sp_ids else (p.salesperson_names or '-'),
            'missing': _missing_staff_roles(p),
        }
    return result




def _invoice_unpaid_subquery():
    """每个项目的未收款 = 未作废发票的未收合计

    结算的收款条件用它，不用「REF售价合计 − 已收」：收款只能分配到发票，
    能收的上限就是发票未收合计（见 ProjectReceipt.get_project_unpaid_amount）。
    REF 售价是内部数字，可能与实际开给客户的发票不一致——例如 H260 的 REF 售价 0
    但开了 80 的发票且已收齐，按售价口径会被判成「收款超出售价 80」而永远结不了。
    """
    from sqlalchemy import func
    from App_new.business.projects.models.invoice import ProjectInvoice

    return db.session.query(
        ProjectInvoice.header_id.label('header_id'),
        func.coalesce(func.sum(func.greatest(
            ProjectInvoice.amount - ProjectInvoice.paid_amount, 0)), 0).label('unpaid')
    ).filter(ProjectInvoice.status != 'cancelled').group_by(ProjectInvoice.header_id).subquery()


def _get_can_settle_project_ids():
    """获取所有可结算项目的 ID 集合（ref>0, ref==eo, eo==paid, ref==invoiced, balance==0）

    收款计算方式与项目列表一致，使用发票分配表正确处理跨项目收款：
    - 方式1: 项目级别收款通过发票分配表统计
    - 方式2: REF级别直接收款
    """
    from sqlalchemy import func, union_all
    from App_new.business.projects.models.ref import ProjectRef
    from App_new.business.projects.models.receipt import ProjectReceipt, ReceiptInvoiceAllocation
    from App_new.business.projects.models.eo import ProjectEO
    from App_new.business.projects.models.invoice import InvoiceItem, ProjectInvoice

    ref_count_subq = db.session.query(
        ProjectRef.header_id,
        func.count(ProjectRef.id).label('ref_count')
    ).group_by(ProjectRef.header_id).subquery()

    eo_count_subq = db.session.query(
        ProjectRef.header_id,
        func.count(ProjectEO.id).label('eo_count')
    ).join(ProjectRef, ProjectEO.ref_id == ProjectRef.id
    ).group_by(ProjectRef.header_id).subquery()

    paid_eo_subq = db.session.query(
        ProjectRef.header_id,
        func.count(ProjectEO.id).label('paid_count')
    ).join(ProjectRef, ProjectEO.ref_id == ProjectRef.id
    ).filter(ProjectEO.is_paid == True
    ).group_by(ProjectRef.header_id).subquery()

    sell_subq = db.session.query(
        ProjectRef.header_id,
        func.coalesce(func.sum(ProjectRef.selling_price), 0).label('total_sell')
    ).group_by(ProjectRef.header_id).subquery()

    unpaid_subq = _invoice_unpaid_subquery()

    # 收款计算：与项目列表保持一致，使用发票分配表
    # 方式1: 项目级别收款通过发票分配表统计（正确处理跨项目收款）
    invoice_alloc_q = db.session.query(
        ProjectInvoice.header_id.label('header_id'),
        ReceiptInvoiceAllocation.allocated_amount.label('amount')
    ).join(
        ReceiptInvoiceAllocation, ReceiptInvoiceAllocation.invoice_id == ProjectInvoice.id
    ).join(
        ProjectReceipt, ReceiptInvoiceAllocation.receipt_id == ProjectReceipt.id
    ).filter(
        ProjectReceipt.status == 'confirmed',
        ProjectReceipt.ref_id == None  # 仅项目级别收款
    )

    # 方式2: REF级别直接收款
    ref_receipt_q = db.session.query(
        ProjectReceipt.header_id.label('header_id'),
        ProjectReceipt.amount.label('amount')
    ).filter(
        ProjectReceipt.status == 'confirmed',
        ProjectReceipt.ref_id.isnot(None)
    )

    combined = union_all(invoice_alloc_q, ref_receipt_q).alias('combined_receipts')
    rcpt_subq = db.session.query(
        combined.c.header_id,
        func.coalesce(func.sum(combined.c.amount), 0).label('total_rcpt')
    ).group_by(combined.c.header_id).subquery()

    rows = db.session.query(ref_count_subq.c.header_id).outerjoin(
        eo_count_subq, ref_count_subq.c.header_id == eo_count_subq.c.header_id
    ).outerjoin(
        paid_eo_subq, ref_count_subq.c.header_id == paid_eo_subq.c.header_id
    ).outerjoin(
        sell_subq, ref_count_subq.c.header_id == sell_subq.c.header_id
    ).outerjoin(
        rcpt_subq, ref_count_subq.c.header_id == rcpt_subq.c.header_id
    ).outerjoin(
        unpaid_subq, ref_count_subq.c.header_id == unpaid_subq.c.header_id
    ).filter(
        ref_count_subq.c.ref_count > 0,
        ref_count_subq.c.ref_count == func.coalesce(eo_count_subq.c.eo_count, 0),
        func.coalesce(eo_count_subq.c.eo_count, 0) == func.coalesce(paid_eo_subq.c.paid_count, 0),
        func.coalesce(unpaid_subq.c.unpaid, 0) < 0.01   # 未收款按发票未收合计
    ).all()

    # 开票判定放在 Python 里做：它要读 project_invoices.ref_ids（JSON，且 ID 存法
    # 数字/字符串混用），SQL 相关子查询在这个只 select 子查询的上下文里引用不到
    # project_headers，硬拼也会和 settle_blockers 分叉。这里直接复用同一个方法。
    candidate_ids = [r[0] for r in rows]
    if not candidate_ids:
        return set()
    fully_invoiced = ProjectRef.get_headers_fully_invoiced(candidate_ids)
    return {pid for pid in candidate_ids if fully_invoiced.get(pid, False)}


@statement_blue.route('/performance_settlement')
@login_required
@staff_only
def performance_settlement():
    """员工业绩结算页面（基于ProjectHeader）"""
    try:
        from sqlalchemy import func
        from App_new.business.projects.models.project import ProjectHeader, CustomerCompany
        from App_new.business.projects.models.ref import ProjectRef
        from App_new.business.projects.models.invoice import ProjectInvoice

        page = request.args.get('page', 1, type=int)
        per_page = request.args.get('per_page', 50, type=int)
        search = request.args.get('search', '')

        # 筛选参数
        filter_consultant = request.args.get('filter_consultant', '')
        filter_sales_consultant = request.args.get('filter_sales_consultant', '')
        filter_is_count_performance = request.args.get('filter_is_count_performance', '')
        filter_balance = request.args.get('filter_balance', '')
        filter_can_settle = request.args.get('filter_can_settle', '')
        filter_order_type = request.args.get('filter_order_type', '')
        filter_settleable_from = request.args.get('filter_settleable_from', '')
        filter_settleable_to = request.args.get('filter_settleable_to', '')
        filter_invoice_from = request.args.get('filter_invoice_from', '')
        filter_invoice_to = request.args.get('filter_invoice_to', '')

        # 使用辅助函数构建查询
        query = build_performance_settlement_query(
            search, filter_consultant, filter_sales_consultant,
            filter_is_count_performance, filter_balance,
            filter_can_settle, filter_order_type,
            filter_settleable_from, filter_settleable_to,
            filter_invoice_from, filter_invoice_to
        )

        # 汇总统计（基于筛选条件，不分页）
        filtered_ids_query = query.with_entities(ProjectHeader.id)

        # 利润分配汇总
        # 已结算用结算时存下的数；未结算的实时估算，不读旧快照
        stored = query.filter(ProjectHeader.is_settled == True).with_entities(
            func.coalesce(func.sum(ProjectHeader.operator_profit), 0),
            func.coalesce(func.sum(ProjectHeader.sales_profit), 0),
            func.coalesce(func.sum(ProjectHeader.company_profit), 0)
        ).first()
        estimates = _estimate_unsettled(query)
        summary_operator_profit = stored[0] + sum(e['operator'] for e in estimates.values())
        summary_sales_profit = stored[1] + sum(e['sales'] for e in estimates.values())
        summary_company_profit = stored[2] + sum(e['company'] for e in estimates.values())

        # 从REF聚合金额、成本、盈亏
        ref_summary = db.session.query(
            func.coalesce(func.sum(ProjectRef.selling_price), 0),
            func.coalesce(func.sum(ProjectRef.cost_price), 0)
        ).filter(
            ProjectRef.header_id.in_(filtered_ids_query)
        ).first()
        summary_total_selling = float(ref_summary[0]) if ref_summary else 0
        summary_total_cost = float(ref_summary[1]) if ref_summary else 0
        summary_total_pl_result = summary_total_selling - summary_total_cost

        # 余额汇总（售价 - 收款，使用发票分配表正确处理跨项目收款）
        from App_new.business.projects.models.receipt import ProjectReceipt, ReceiptInvoiceAllocation
        from sqlalchemy import union_all

        # 方式1: 项目级别收款通过发票分配表统计
        summary_alloc = db.session.query(
            func.coalesce(func.sum(ReceiptInvoiceAllocation.allocated_amount), 0)
        ).join(
            ProjectInvoice, ReceiptInvoiceAllocation.invoice_id == ProjectInvoice.id
        ).join(
            ProjectReceipt, ReceiptInvoiceAllocation.receipt_id == ProjectReceipt.id
        ).filter(
            ProjectInvoice.header_id.in_(filtered_ids_query),
            ProjectReceipt.status == 'confirmed',
            ProjectReceipt.ref_id == None
        ).scalar() or 0

        # 方式2: REF级别直接收款
        summary_ref_rcpt = db.session.query(
            func.coalesce(func.sum(ProjectReceipt.amount), 0)
        ).filter(
            ProjectReceipt.header_id.in_(filtered_ids_query),
            ProjectReceipt.status == 'confirmed',
            ProjectReceipt.ref_id.isnot(None)
        ).scalar() or 0

        summary_total_received = float(summary_alloc) + float(summary_ref_rcpt)
        summary_total_balance = summary_total_selling - summary_total_received

        # 按HID数字部分排序（H309 → 309, H1000 → 1000）
        query = query.order_by(func.cast(func.substring(ProjectHeader.hid, 2), db.Integer).asc())

        pagination = query.paginate(page=page, per_page=per_page, error_out=False)
        projects = pagination.items

        # 批量获取当前页项目的财务数据（避免N+1）
        project_ids = [p.id for p in projects]
        finance_data = {}
        if project_ids:
            refs_data = db.session.query(
                ProjectRef.header_id,
                func.sum(ProjectRef.selling_price).label('total_selling'),
                func.sum(ProjectRef.cost_price).label('total_cost')
            ).filter(ProjectRef.header_id.in_(project_ids)).group_by(ProjectRef.header_id).all()

            for row in refs_data:
                selling = float(row.total_selling or 0)
                cost = float(row.total_cost or 0)
                finance_data[row.header_id] = {
                    'total_selling': selling,
                    'total_cost': cost,
                    'total_pl': selling - cost,
                    'total_balance': 0  # 下面计算
                }

            # 批量查询收款数据（与项目列表一致，使用发票分配表正确处理跨项目收款）
            from App_new.business.projects.models.receipt import ProjectReceipt, ReceiptInvoiceAllocation
            from sqlalchemy import union_all

            # 方式1: 项目级别收款通过发票分配表统计
            alloc_q = db.session.query(
                ProjectInvoice.header_id,
                func.sum(ReceiptInvoiceAllocation.allocated_amount).label('total_alloc')
            ).join(
                ReceiptInvoiceAllocation, ReceiptInvoiceAllocation.invoice_id == ProjectInvoice.id
            ).join(
                ProjectReceipt, ReceiptInvoiceAllocation.receipt_id == ProjectReceipt.id
            ).filter(
                ProjectInvoice.header_id.in_(project_ids),
                ProjectReceipt.status == 'confirmed',
                ProjectReceipt.ref_id == None
            ).group_by(ProjectInvoice.header_id).all()

            # 方式2: REF级别直接收款
            ref_rcpt_q = db.session.query(
                ProjectReceipt.header_id,
                func.sum(ProjectReceipt.amount).label('total_direct')
            ).filter(
                ProjectReceipt.header_id.in_(project_ids),
                ProjectReceipt.status == 'confirmed',
                ProjectReceipt.ref_id.isnot(None)
            ).group_by(ProjectReceipt.header_id).all()

            receipt_map = {}
            for row in alloc_q:
                receipt_map[row.header_id] = float(row.total_alloc or 0)
            for row in ref_rcpt_q:
                receipt_map[row.header_id] = receipt_map.get(row.header_id, 0) + float(row.total_direct or 0)

            for pid, data in finance_data.items():
                received = receipt_map.get(pid, 0)
                data['total_balance'] = data['total_selling'] - received

            # 批量查询「可结算日」= 最后一项结算条件达成日（推导值，不落库）
            sd = _settleable_date_subquery()
            for row in db.session.query(sd.c.header_id, sd.c.settleable_date).filter(
                    sd.c.header_id.in_(project_ids)).all():
                if row.header_id in finance_data:
                    finance_data[row.header_id]['settleable_date'] = row.settleable_date

            # 批量查询是否有发票
            invoice_data = db.session.query(
                ProjectInvoice.header_id
            ).filter(
                ProjectInvoice.header_id.in_(project_ids),
                ProjectInvoice.status != 'cancelled'
            ).distinct().all()
            invoiced_ids = {row.header_id for row in invoice_data}
            for pid in project_ids:
                if pid not in finance_data:
                    finance_data[pid] = {'total_selling': 0, 'total_cost': 0, 'total_pl': 0, 'total_balance': 0}
                finance_data[pid]['has_invoice'] = pid in invoiced_ids

            # 批量计算 can_settle 状态
            from App_new.business.projects.models.eo import ProjectEO
            from App_new.business.projects.models.invoice import InvoiceItem

            # REF总数
            ref_counts = db.session.query(
                ProjectRef.header_id,
                func.count(ProjectRef.id).label('ref_count')
            ).filter(ProjectRef.header_id.in_(project_ids)).group_by(ProjectRef.header_id).all()
            ref_count_dict = {r.header_id: r.ref_count for r in ref_counts}

            # 是否所有 REF 都已开票：走 ProjectInvoice.ref_ids（与 is_invoiced 同源）。
            # 不能数 invoice_items——只有 334/546 张发票有明细行，会误判成未开票
            fully_invoiced_dict = ProjectRef.get_headers_fully_invoiced(project_ids)

            # 未收款：未作废发票的未收合计
            unpaid_map = {}
            for row in db.session.query(
                ProjectInvoice.header_id,
                func.coalesce(func.sum(func.greatest(
                    ProjectInvoice.amount - ProjectInvoice.paid_amount, 0)), 0).label('unpaid')
            ).filter(
                ProjectInvoice.header_id.in_(project_ids),
                ProjectInvoice.status != 'cancelled'
            ).group_by(ProjectInvoice.header_id).all():
                unpaid_map[row.header_id] = float(row.unpaid or 0)

            # EO总数
            eo_counts = db.session.query(
                ProjectRef.header_id,
                func.count(ProjectEO.id).label('eo_count')
            ).join(ProjectRef, ProjectEO.ref_id == ProjectRef.id).filter(
                ProjectRef.header_id.in_(project_ids)
            ).group_by(ProjectRef.header_id).all()
            eo_count_dict = {r.header_id: r.eo_count for r in eo_counts}

            # 已付款EO数量
            eo_paid_counts = db.session.query(
                ProjectRef.header_id,
                func.count(ProjectEO.id).label('paid_eo_count')
            ).join(ProjectRef, ProjectEO.ref_id == ProjectRef.id).filter(
                ProjectRef.header_id.in_(project_ids),
                ProjectEO.is_paid == True
            ).group_by(ProjectRef.header_id).all()
            paid_eo_dict = {r.header_id: r.paid_eo_count for r in eo_paid_counts}

            for pid in project_ids:
                ref_count = ref_count_dict.get(pid, 0)
                eo_count = eo_count_dict.get(pid, 0)
                paid_eo_count = paid_eo_dict.get(pid, 0)
                can_settle = (
                    ref_count > 0
                    and ref_count == eo_count
                    and eo_count == paid_eo_count
                    and fully_invoiced_dict.get(pid, False)
                    # 未收款按发票未收合计（与 settle_blockers 同源），
                    # 不用「REF售价 − 已收」——REF售价与实际开票金额可能不一致
                    and unpaid_map.get(pid, 0.0) < 0.01
                )
                finance_data[pid]['can_settle'] = can_settle

        # 统计面板（基于筛选结果）
        total_count = query.count()
        total_profit_result = summary_total_pl_result
        # 顶部统计卡片已移除（底部汇总行已有同样的数字），
        # 这两个 count() 只为卡片服务，一并去掉省两次全表计数

        # 获取员工列表（用于筛选下拉和名称解析）
        staff_list = _get_staff_list()
        staff_name_map = _build_staff_name_map(staff_list)

        # 解析每个项目的操作员/业务员显示名称
        project_staff_display = _resolve_project_staff_display(projects, staff_name_map)

        return render_template('finance/statement/performance_settlement.html',
                             projects=projects,
                             finance_data=finance_data,
                             estimates=estimates,
                             pagination=pagination,
                             search=search,
                             filter_consultant=filter_consultant,
                             filter_sales_consultant=filter_sales_consultant,
                             date_presets=_date_presets(),
                             filter_is_count_performance=filter_is_count_performance,
                             filter_balance=filter_balance,
                             filter_can_settle=filter_can_settle,
                             filter_order_type=filter_order_type,
                             filter_settleable_from=filter_settleable_from,
                             filter_settleable_to=filter_settleable_to,
                             filter_invoice_from=filter_invoice_from,
                             filter_invoice_to=filter_invoice_to,
                             invoice_periods=_get_invoice_periods(project_ids),
                             staff_list=staff_list,
                             project_staff_display=project_staff_display,
                             total_count=total_count,
                             total_profit=float(total_profit_result),
                             summary_total_selling=summary_total_selling,
                             summary_total_cost=summary_total_cost,
                             summary_total_pl=float(summary_total_pl_result),
                             summary_total_balance=summary_total_balance,
                             summary_operator_profit=float(summary_operator_profit),
                             summary_sales_profit=float(summary_sales_profit),
                             summary_company_profit=float(summary_company_profit))

    except Exception as e:
        flash(f'加载数据失败: {str(e)}', 'error')
        import traceback
        traceback.print_exc()
        return redirect(url_for('statement_routes.statement_data'))



def _get_invoice_periods(project_ids):
    """取项目的有效发票日期范围和跨财年标记

    标记只是提醒人工判断提成归哪一年，不影响任何计算：
      跨年     有效发票分属两个或以上财年，提成可按发票金额分摊
      跨年重开 发票在开票财年之后才作废（作废日取总账冲销分录的日期），
               原收入可能还留在上一财年

    返回: {header_id: {'first', 'last', 'mark', 'tip'}}
    """
    from App_new.business.projects.models.invoice import ProjectInvoice
    from App_new.finance.models.journal_entry import JournalEntry
    from sqlalchemy import func

    if not project_ids:
        return {}

    start_month = current_app.config.get('FISCAL_YEAR_START_MONTH', 1)

    def fiscal_year(d):
        return d.year + 1 if start_month > 1 and d.month >= start_month else d.year

    rows = db.session.query(
        ProjectInvoice.id, ProjectInvoice.header_id, ProjectInvoice.invoice_number,
        ProjectInvoice.invoice_date, ProjectInvoice.status
    ).filter(ProjectInvoice.header_id.in_(project_ids)).all()

    cancelled_ids = [r.id for r in rows if r.status == 'cancelled']
    reversed_on = {}
    if cancelled_ids:
        reversed_on = dict(db.session.query(
            JournalEntry.source_id, func.max(JournalEntry.entry_date)
        ).filter(
            JournalEntry.source_type == 'invoice',
            JournalEntry.source_id.in_(cancelled_ids),
            JournalEntry.source_number.like('REV-%'),
            JournalEntry.status != 'draft'
        ).group_by(JournalEntry.source_id).all())

    valid, late_cancelled = {}, {}
    for r in rows:
        if r.status != 'cancelled':
            valid.setdefault(r.header_id, []).append(r.invoice_date)
        elif r.id in reversed_on and fiscal_year(reversed_on[r.id]) > fiscal_year(r.invoice_date):
            late_cancelled.setdefault(r.header_id, []).append(r)

    result = {}
    for pid in set(valid) | set(late_cancelled):
        dates = valid.get(pid, [])
        years = sorted({fiscal_year(d) for d in dates})
        marks, tips = [], []
        if len(years) > 1:
            marks.append('跨年')
            tips.append('有效发票分属 ' + '、'.join(f'FY{y}' for y in years) + '，提成可按发票金额分摊')
        if pid in late_cancelled:
            marks.append('跨年重开')
            tips.append('；'.join(
                f'发票 {r.invoice_number}（{r.invoice_date}）到 {reversed_on[r.id]} 才作废'
                for r in late_cancelled[pid]) + '，请确认原收入是否还留在上一财年')
        result[pid] = {
            'first': min(dates) if dates else None,
            'last': max(dates) if dates else None,
            'mark': '、'.join(marks),
            'tip': '；'.join(tips),
        }
    return result


def _estimate_unsettled(query):
    """对查询结果里的未结算项目实时估算利润分配（不写库）"""
    from App_new.business.projects.models.project import ProjectHeader
    from App_new.finance.utils.profit_distribution import estimate_profit_distributions

    ids = [r.id for r in query.filter(
        ProjectHeader.is_settled.isnot(True)
    ).with_entities(ProjectHeader.id).all()]
    return estimate_profit_distributions(ids)


def _settleable_date_subquery():
    """「可结算日」子查询：header_id -> 最后一项结算条件达成的日期

    系统里没有「收付完成日期」这个字段，can_settle 是每次查询实时算的布尔条件，
    不落库。但这个日期可以推导出来——它就是三件事里最晚发生的那一件：
        最后一张未作废发票的日期 / 最后一笔已付 EO 的付款日 / 最后一笔已确认收款的收款日

    刻意不落库：利润分配就是「算一次存起来」的反面教材，REF 一改就过期。
    推导出来的值不可能过期，代价只是多一个 join。

    注意：项目尚未满足全部结算条件时，这个值只表示「最后活动日」，
    要精确筛「何时变成可结算」请与 filter_can_settle=true 组合使用。
    """
    from sqlalchemy import func, union_all
    from App_new.business.projects.models.ref import ProjectRef
    from App_new.business.projects.models.eo import ProjectEO
    from App_new.business.projects.models.invoice import ProjectInvoice
    from App_new.business.projects.models.receipt import ProjectReceipt

    inv_d = db.session.query(
        ProjectInvoice.header_id.label('header_id'),
        ProjectInvoice.invoice_date.label('d')
    ).filter(ProjectInvoice.status != 'cancelled')

    eo_d = db.session.query(
        ProjectRef.header_id.label('header_id'),
        ProjectEO.paid_date.label('d')
    ).join(ProjectRef, ProjectEO.ref_id == ProjectRef.id).filter(ProjectEO.is_paid == True)

    rcpt_d = db.session.query(
        ProjectReceipt.header_id.label('header_id'),
        ProjectReceipt.payment_date.label('d')
    ).filter(ProjectReceipt.status == 'confirmed')

    combined = union_all(inv_d, eo_d, rcpt_d).alias('settleable_dates')
    return db.session.query(
        combined.c.header_id.label('header_id'),
        func.max(combined.c.d).label('settleable_date')
    ).group_by(combined.c.header_id).subquery()


def _date_presets():
    """日期筛选的快捷区间：[(名称, 开始, 结束)]"""
    from App_new.finance.routes.ledger_routes import fiscal_year_start

    today = datetime.now().date()
    month_start = today.replace(day=1)
    last_month_end = month_start - timedelta(days=1)
    next_month_start = (month_start + timedelta(days=32)).replace(day=1)
    fy_start = fiscal_year_start(today)
    ranges = [
        ('上个月', last_month_end.replace(day=1), last_month_end),
        ('本月', month_start, next_month_start - timedelta(days=1)),
        ('本财年', fy_start, fy_start.replace(year=fy_start.year + 1) - timedelta(days=1)),
        ('上财年', fy_start.replace(year=fy_start.year - 1), fy_start - timedelta(days=1)),
    ]
    return [(name, start.isoformat(), end.isoformat()) for name, start, end in ranges]


def build_performance_settlement_query(search, filter_consultant, filter_sales_consultant,
                                       filter_is_count_performance, filter_balance,
                                       filter_can_settle='', filter_order_type='',
                                       filter_settleable_from='', filter_settleable_to='',
                                       filter_invoice_from='', filter_invoice_to=''):
    """构建业绩结算查询的辅助函数（基于ProjectHeader）"""
    from App_new.business.projects.models.project import ProjectHeader, CustomerCompany

    # 收付完成日期只对「可结算」「已结算」有意义，页面也只在这两个标签页显示；
    # 其它标签页忽略它，免得网址里残留的条件在看不见的情况下生效
    if filter_is_count_performance != 'true' and filter_can_settle != 'true':
        filter_settleable_from = filter_settleable_to = ''

    has_filters = (filter_consultant or filter_sales_consultant or
                  filter_is_count_performance != '' or filter_balance != '' or
                  filter_can_settle != '' or filter_order_type != '' or
                  filter_settleable_from or filter_settleable_to or
                  filter_invoice_from or filter_invoice_to)

    query = ProjectHeader.query.options(
        db.joinedload(ProjectHeader.company),
        db.joinedload(ProjectHeader.settlement_batch)
    )

    if search and search.strip():
        # 搜索HID或公司名称
        query = query.outerjoin(CustomerCompany, ProjectHeader.company_id == CustomerCompany.id).filter(
            db.or_(
                ProjectHeader.hid.contains(search),
                CustomerCompany.company_name.contains(search)
            )
        )
    elif not has_filters:
        # 无搜索无筛选时，只显示有发票的项目
        from App_new.business.projects.models.invoice import ProjectInvoice
        has_invoice_subquery = db.session.query(ProjectInvoice.header_id).filter(
            ProjectInvoice.status != 'cancelled'
        ).distinct().subquery()
        query = query.filter(ProjectHeader.id.in_(db.select(has_invoice_subquery)))

    # 操作员筛选（通过 operator_ids 匹配员工ID）
    if filter_consultant:
        from sqlalchemy import func as sa_func
        query = query.filter(
            sa_func.find_in_set(str(filter_consultant), ProjectHeader.operator_ids) > 0
        )

    # 业务员筛选（通过 salesperson_ids 匹配员工ID）
    if filter_sales_consultant:
        from sqlalchemy import func as sa_func
        query = query.filter(
            sa_func.find_in_set(str(filter_sales_consultant), ProjectHeader.salesperson_ids) > 0
        )

    # 结算状态筛选
    if filter_is_count_performance != '':
        is_settled = filter_is_count_performance.lower() == 'true'
        query = query.filter(ProjectHeader.is_settled == is_settled)

    # 余额筛选 - 使用发票分配表正确计算收款
    if filter_balance != '':
        from sqlalchemy import func, union_all
        from App_new.business.projects.models.ref import ProjectRef
        from App_new.business.projects.models.receipt import ProjectReceipt, ReceiptInvoiceAllocation
        from App_new.business.projects.models.invoice import ProjectInvoice

        # 子查询：每个项目的总售价
        selling_subq = db.session.query(
            ProjectRef.header_id,
            func.coalesce(func.sum(ProjectRef.selling_price), 0).label('total_selling')
        ).group_by(ProjectRef.header_id).subquery()

        # 收款子查询：使用发票分配表正确处理跨项目收款
        invoice_alloc_bal = db.session.query(
            ProjectInvoice.header_id.label('header_id'),
            ReceiptInvoiceAllocation.allocated_amount.label('amount')
        ).join(
            ReceiptInvoiceAllocation, ReceiptInvoiceAllocation.invoice_id == ProjectInvoice.id
        ).join(
            ProjectReceipt, ReceiptInvoiceAllocation.receipt_id == ProjectReceipt.id
        ).filter(
            ProjectReceipt.status == 'confirmed',
            ProjectReceipt.ref_id == None
        )
        ref_rcpt_bal = db.session.query(
            ProjectReceipt.header_id.label('header_id'),
            ProjectReceipt.amount.label('amount')
        ).filter(
            ProjectReceipt.status == 'confirmed',
            ProjectReceipt.ref_id.isnot(None)
        )
        combined_bal = union_all(invoice_alloc_bal, ref_rcpt_bal).alias('combined_receipts_bal')
        receipt_subq = db.session.query(
            combined_bal.c.header_id,
            func.coalesce(func.sum(combined_bal.c.amount), 0).label('total_received')
        ).group_by(combined_bal.c.header_id).subquery()

        if filter_balance == 'zero_or_negative':
            # 余额 <= 0：收款 >= 售价
            query = query.outerjoin(selling_subq, ProjectHeader.id == selling_subq.c.header_id)\
                         .outerjoin(receipt_subq, ProjectHeader.id == receipt_subq.c.header_id)\
                         .filter(
                             func.coalesce(selling_subq.c.total_selling, 0) - func.coalesce(receipt_subq.c.total_received, 0) <= 0
                         )
        elif filter_balance == 'positive':
            # 余额 > 0：收款 < 售价
            query = query.outerjoin(selling_subq, ProjectHeader.id == selling_subq.c.header_id)\
                         .outerjoin(receipt_subq, ProjectHeader.id == receipt_subq.c.header_id)\
                         .filter(
                             func.coalesce(selling_subq.c.total_selling, 0) - func.coalesce(receipt_subq.c.total_received, 0) > 0
                         )

    # 收付完成日期筛选（推导值：最后一项结算条件达成日）
    if filter_settleable_from or filter_settleable_to:
        sd = _settleable_date_subquery()
        query = query.outerjoin(sd, ProjectHeader.id == sd.c.header_id)
        if filter_settleable_from:
            query = query.filter(sd.c.settleable_date >= filter_settleable_from)
        if filter_settleable_to:
            query = query.filter(sd.c.settleable_date <= filter_settleable_to)

    # 发票日期筛选：只要有一张有效发票在范围内就列出，只决定项目出不出现，
    # 订单类型和利润分配仍按整个项目的利润算
    if filter_invoice_from or filter_invoice_to:
        from App_new.business.projects.models.invoice import ProjectInvoice
        inv_q = db.session.query(ProjectInvoice.header_id).filter(ProjectInvoice.status != 'cancelled')
        if filter_invoice_from:
            inv_q = inv_q.filter(ProjectInvoice.invoice_date >= filter_invoice_from)
        if filter_invoice_to:
            inv_q = inv_q.filter(ProjectInvoice.invoice_date <= filter_invoice_to)
        query = query.filter(ProjectHeader.id.in_(inv_q))

    # 订单类型筛选
    if filter_order_type:
        # 未结算的按实时估算的类型筛选，与页面显示一致
        matched = [pid for pid, e in _estimate_unsettled(ProjectHeader.query).items()
                   if e['order_type'] == filter_order_type]
        query = query.filter(db.or_(
            db.and_(ProjectHeader.is_settled == True, ProjectHeader.order_type == filter_order_type),
            ProjectHeader.id.in_(matched or [-1])
        ))

    # 可结算状态筛选
    if filter_can_settle != '':
        from sqlalchemy import func, union_all
        from App_new.business.projects.models.ref import ProjectRef
        from App_new.business.projects.models.receipt import ProjectReceipt, ReceiptInvoiceAllocation
        from App_new.business.projects.models.eo import ProjectEO
        from App_new.business.projects.models.invoice import InvoiceItem, ProjectInvoice

        # 子查询：每个项目的REF数
        ref_count_subq = db.session.query(
            ProjectRef.header_id,
            func.count(ProjectRef.id).label('ref_count')
        ).group_by(ProjectRef.header_id).subquery()

        # 子查询：每个项目的EO数
        eo_count_subq = db.session.query(
            ProjectRef.header_id,
            func.count(ProjectEO.id).label('eo_count')
        ).join(ProjectRef, ProjectEO.ref_id == ProjectRef.id
        ).group_by(ProjectRef.header_id).subquery()

        # 子查询：每个项目已付款EO数
        paid_eo_subq = db.session.query(
            ProjectRef.header_id,
            func.count(ProjectEO.id).label('paid_count')
        ).join(ProjectRef, ProjectEO.ref_id == ProjectRef.id
        ).filter(ProjectEO.is_paid == True
        ).group_by(ProjectRef.header_id).subquery()

        # 子查询：每个项目的售价
        sell_subq = db.session.query(
            ProjectRef.header_id,
            func.coalesce(func.sum(ProjectRef.selling_price), 0).label('total_sell')
        ).group_by(ProjectRef.header_id).subquery()

        unpaid_subq = _invoice_unpaid_subquery()

        # 收款子查询：使用发票分配表正确处理跨项目收款
        # 方式1: 项目级别收款通过发票分配表统计
        invoice_alloc_q = db.session.query(
            ProjectInvoice.header_id.label('header_id'),
            ReceiptInvoiceAllocation.allocated_amount.label('amount')
        ).join(
            ReceiptInvoiceAllocation, ReceiptInvoiceAllocation.invoice_id == ProjectInvoice.id
        ).join(
            ProjectReceipt, ReceiptInvoiceAllocation.receipt_id == ProjectReceipt.id
        ).filter(
            ProjectReceipt.status == 'confirmed',
            ProjectReceipt.ref_id == None
        )

        # 方式2: REF级别直接收款
        ref_receipt_q = db.session.query(
            ProjectReceipt.header_id.label('header_id'),
            ProjectReceipt.amount.label('amount')
        ).filter(
            ProjectReceipt.status == 'confirmed',
            ProjectReceipt.ref_id.isnot(None)
        )

        combined = union_all(invoice_alloc_q, ref_receipt_q).alias('combined_receipts')
        rcpt_subq = db.session.query(
            combined.c.header_id,
            func.coalesce(func.sum(combined.c.amount), 0).label('total_rcpt')
        ).group_by(combined.c.header_id).subquery()

        # 可结算项目：ref>0, ref==eo, eo==paid_eo, ref==inv_ref, balance==0
        can_settle_query = db.session.query(ref_count_subq.c.header_id).outerjoin(
            eo_count_subq, ref_count_subq.c.header_id == eo_count_subq.c.header_id
        ).outerjoin(
            paid_eo_subq, ref_count_subq.c.header_id == paid_eo_subq.c.header_id
        ).outerjoin(
            sell_subq, ref_count_subq.c.header_id == sell_subq.c.header_id
        ).outerjoin(
            rcpt_subq, ref_count_subq.c.header_id == rcpt_subq.c.header_id
        ).outerjoin(
            unpaid_subq, ref_count_subq.c.header_id == unpaid_subq.c.header_id
        ).filter(
            ref_count_subq.c.ref_count > 0,
            ref_count_subq.c.ref_count == func.coalesce(eo_count_subq.c.eo_count, 0),
            func.coalesce(eo_count_subq.c.eo_count, 0) == func.coalesce(paid_eo_subq.c.paid_count, 0),
            func.coalesce(unpaid_subq.c.unpaid, 0) < 0.01   # 未收款按发票未收合计
        ).subquery()

        # 与 _get_can_settle_project_ids 用同一套判定（含开票），避免筛选和
        # 页面显示、结算闸门给出不同答案
        settleable_ids = _get_can_settle_project_ids()
        if filter_can_settle == 'true':
            query = query.filter(ProjectHeader.id.in_(settleable_ids or [-1]))
        else:
            query = query.filter(~ProjectHeader.id.in_(settleable_ids or [-1]))

    return query


@statement_blue.route('/performance_settlement_export', methods=['GET'])
@login_required
@staff_only
def performance_settlement_export():
    """导出业绩结算筛选结果为Excel（基于ProjectHeader）"""
    try:
        from sqlalchemy import func
        from App_new.business.projects.models.project import ProjectHeader
        from App_new.business.projects.models.ref import ProjectRef
        from App_new.business.projects.models.receipt import ProjectReceipt
        from App_new.business.projects.models.invoice import ProjectInvoice

        # 获取筛选参数
        search = request.args.get('search', '')
        filter_consultant = request.args.get('filter_consultant', '')
        filter_sales_consultant = request.args.get('filter_sales_consultant', '')
        filter_is_count_performance = request.args.get('filter_is_count_performance', '')
        filter_balance = request.args.get('filter_balance', '')
        filter_can_settle = request.args.get('filter_can_settle', '')
        filter_order_type = request.args.get('filter_order_type', '')
        # 收付完成日期筛选也要带上，否则导出的行数与页面显示的不一致
        filter_settleable_from = request.args.get('filter_settleable_from', '')
        filter_settleable_to = request.args.get('filter_settleable_to', '')
        filter_invoice_from = request.args.get('filter_invoice_from', '')
        filter_invoice_to = request.args.get('filter_invoice_to', '')

        # 构建查询
        query = build_performance_settlement_query(
            search, filter_consultant, filter_sales_consultant,
            filter_is_count_performance, filter_balance,
            filter_can_settle, filter_order_type,
            filter_settleable_from, filter_settleable_to,
            filter_invoice_from, filter_invoice_to
        )
        from sqlalchemy import func as sa_func
        query = query.order_by(sa_func.cast(sa_func.substring(ProjectHeader.hid, 2), db.Integer).asc())
        projects = query.all()

        if not projects:
            flash('没有数据可导出', 'warning')
            return redirect(url_for('statement_routes.performance_settlement'))

        # 批量获取财务数据
        project_ids = [p.id for p in projects]
        refs_data = db.session.query(
            ProjectRef.header_id,
            func.sum(ProjectRef.selling_price).label('total_selling'),
            func.sum(ProjectRef.cost_price).label('total_cost')
        ).filter(ProjectRef.header_id.in_(project_ids)).group_by(ProjectRef.header_id).all()
        finance_map = {}
        for row in refs_data:
            finance_map[row.header_id] = {
                'selling': float(row.total_selling or 0),
                'cost': float(row.total_cost or 0)
            }

        receipt_data = db.session.query(
            ProjectReceipt.header_id,
            func.sum(ProjectReceipt.amount).label('total_received')
        ).filter(
            ProjectReceipt.header_id.in_(project_ids),
            ProjectReceipt.status == 'confirmed'
        ).group_by(ProjectReceipt.header_id).all()
        receipt_map = {row.header_id: float(row.total_received or 0) for row in receipt_data}

        invoice_ids = {row.header_id for row in db.session.query(ProjectInvoice.header_id).filter(
            ProjectInvoice.header_id.in_(project_ids), ProjectInvoice.status != 'cancelled'
        ).distinct().all()}

        # 解析操作员/业务员显示名称
        staff_list_export = _get_staff_list()
        staff_name_map_export = _build_staff_name_map(staff_list_export)
        project_staff_display = _resolve_project_staff_display(projects, staff_name_map_export)

        invoice_periods = _get_invoice_periods(project_ids)

        # 未结算项目的分配实时估算，与页面一致
        estimates = _estimate_unsettled(query.order_by(None))

        # 准备Excel数据
        data = []
        for project in projects:
            est = {} if project.is_settled else estimates.get(project.id, {})
            order_type = project.order_type if project.is_settled else est.get('order_type')
            operator_profit = project.operator_profit if project.is_settled else est.get('operator')
            sales_profit = project.sales_profit if project.is_settled else est.get('sales')
            company_profit = project.company_profit if project.is_settled else est.get('company')
            fm = finance_map.get(project.id, {'selling': 0, 'cost': 0})
            period = invoice_periods.get(project.id, {})
            received = receipt_map.get(project.id, 0)
            psd = project_staff_display.get(project.id, {})
            data.append({
                'HID': project.hid,
                '公司名称': project.company.company_name if project.company else '',
                '创建日期': project.created_at.strftime('%Y-%m-%d') if project.created_at else '',
                '最早发票日': period['first'].strftime('%Y-%m-%d') if period.get('first') else '',
                '最晚发票日': period['last'].strftime('%Y-%m-%d') if period.get('last') else '',
                '跨年标记': period.get('mark', ''),
                '跨年说明': period.get('tip', ''),
                '总金额': fm['selling'],
                '成本': fm['cost'],
                '盈亏': fm['selling'] - fm['cost'],
                '余额': fm['selling'] - received,
                '操作员': psd.get('operator_names', project.operator_names or ''),
                '业务员': psd.get('salesperson_names', project.salesperson_names or ''),
                '是否已开票': '是' if project.id in invoice_ids else '否',
                '是否已核算业绩': '是' if project.is_settled else '否',
                '订单类型': order_type or '',
                '操作员利润': float(operator_profit or 0),
                '业务员利润': float(sales_profit or 0),
                '公司利润': float(company_profit or 0),
                '利润分配说明': '已结算' if project.is_settled else '估算',
            })

        df = pd.DataFrame(data)
        output = BytesIO()
        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            df.to_excel(writer, index=False, sheet_name='业绩结算数据')
            worksheet = writer.sheets['业绩结算数据']
            for idx, col in enumerate(df.columns):
                max_length = max(
                    df[col].astype(str).apply(len).max() if len(df) > 0 else 0,
                    len(col)
                ) + 2
                col_letter = get_column_letter(idx + 1)
                worksheet.column_dimensions[col_letter].width = min(max_length, 50)

        output.seek(0)
        filename = f'业绩结算数据_{datetime.now().strftime("%Y%m%d_%H%M%S")}.xlsx'

        return send_file(
            output,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name=filename
        )

    except Exception as e:
        logger.error(f'导出Excel失败: {str(e)}', exc_info=True)
        flash(f'导出失败: {str(e)}', 'error')
        return redirect(url_for('statement_routes.performance_settlement'))


def _create_commission_expenses(batch):
    """新结算单按员工生成待支付的提成费用单（不 commit）"""
    from App_new.finance.services.commission_expense import create_batch_expenses

    db.session.flush()
    rows = _build_batch_report(batch.id)['person_rows']
    return create_batch_expenses(batch, rows, datetime.now().date(), batch.settled_by)[0]


@statement_blue.route('/batch_settle_performance', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def batch_settle_performance():
    """批量结算（基于ProjectHeader），创建结算单"""
    try:
        from App_new.business.projects.models.project import ProjectHeader
        from App_new.finance.models.settlement_batch import SettlementBatch
        from decimal import Decimal

        data = request.get_json()
        project_ids = data.get('header_ids', [])
        remarks = data.get('remarks', '')

        if not project_ids:
            return jsonify({
                'success': False,
                'message': '请选择要结算的记录'
            }), 400

        projects = ProjectHeader.query.filter(
            ProjectHeader.id.in_(project_ids)
        ).all()

        if len(projects) != len(project_ids):
            return jsonify({
                'success': False,
                'message': '部分记录不存在'
            }), 400

        # 过滤未结算的项目
        unsettled = [p for p in projects if not p.is_settled]
        if not unsettled:
            return jsonify({
                'success': False,
                'message': '所选记录均已结算'
            }), 400

        # 校验所有项目是否满足可结算条件
        from sqlalchemy import func
        from App_new.business.projects.models.ref import ProjectRef
        from App_new.business.projects.models.receipt import ProjectReceipt, ReceiptInvoiceAllocation
        from App_new.business.projects.models.eo import ProjectEO
        from App_new.business.projects.models.invoice import InvoiceItem, ProjectInvoice

        unsettled_ids = [p.id for p in unsettled]

        ref_counts = {r.header_id: r.cnt for r in db.session.query(
            ProjectRef.header_id, func.count(ProjectRef.id).label('cnt')
        ).filter(ProjectRef.header_id.in_(unsettled_ids)).group_by(ProjectRef.header_id).all()}

        # 开票判定与页面显示、settle_blockers 同源（走 ref_ids，不数 invoice_items）
        fully_invoiced = ProjectRef.get_headers_fully_invoiced(unsettled_ids)

        eo_counts = {r.header_id: r.cnt for r in db.session.query(
            ProjectRef.header_id, func.count(ProjectEO.id).label('cnt')
        ).join(ProjectRef, ProjectEO.ref_id == ProjectRef.id
        ).filter(ProjectRef.header_id.in_(unsettled_ids)).group_by(ProjectRef.header_id).all()}

        paid_eos = {r.header_id: r.cnt for r in db.session.query(
            ProjectRef.header_id, func.count(ProjectEO.id).label('cnt')
        ).join(ProjectRef, ProjectEO.ref_id == ProjectRef.id
        ).filter(ProjectRef.header_id.in_(unsettled_ids), ProjectEO.is_paid == True
        ).group_by(ProjectRef.header_id).all()}

        selling_map = {r.header_id: float(r.total or 0) for r in db.session.query(
            ProjectRef.header_id, func.sum(ProjectRef.selling_price).label('total')
        ).filter(ProjectRef.header_id.in_(unsettled_ids)).group_by(ProjectRef.header_id).all()}

        # 收款计算：使用发票分配表正确处理跨项目收款
        # 方式1: 项目级别收款通过发票分配表统计
        alloc_data = db.session.query(
            ProjectInvoice.header_id,
            func.sum(ReceiptInvoiceAllocation.allocated_amount).label('total')
        ).join(
            ReceiptInvoiceAllocation, ReceiptInvoiceAllocation.invoice_id == ProjectInvoice.id
        ).join(
            ProjectReceipt, ReceiptInvoiceAllocation.receipt_id == ProjectReceipt.id
        ).filter(
            ProjectInvoice.header_id.in_(unsettled_ids),
            ProjectReceipt.status == 'confirmed',
            ProjectReceipt.ref_id == None
        ).group_by(ProjectInvoice.header_id).all()

        # 方式2: REF级别直接收款
        ref_rcpt_data = db.session.query(
            ProjectReceipt.header_id,
            func.sum(ProjectReceipt.amount).label('total')
        ).filter(
            ProjectReceipt.header_id.in_(unsettled_ids),
            ProjectReceipt.status == 'confirmed',
            ProjectReceipt.ref_id.isnot(None)
        ).group_by(ProjectReceipt.header_id).all()

        receipt_map = {}
        for r in alloc_data:
            receipt_map[r.header_id] = float(r.total or 0)
        for r in ref_rcpt_data:
            receipt_map[r.header_id] = receipt_map.get(r.header_id, 0) + float(r.total or 0)

        cannot_settle = []
        for p in unsettled:
            rc = ref_counts.get(p.id, 0)
            ec = eo_counts.get(p.id, 0)
            pc = paid_eos.get(p.id, 0)
            # 未收款按发票未收合计，与页面显示、settle_blockers 同源
            unpaid = ProjectReceipt.get_project_unpaid_amount(p.id)
            if not (rc > 0 and rc == ec and ec == pc
                    and fully_invoiced.get(p.id, False) and unpaid < 0.01):
                cannot_settle.append(p.hid)

        if cannot_settle:
            return jsonify({
                'success': False,
                'message': f'以下项目不满足结算条件：{", ".join(cannot_settle)}'
            }), 400

        # 没填员工的提成会没人领，先让用户确认
        if data.get('allow_missing_staff') is not True:
            warning = _missing_staff_warning(unsettled)
            if warning:
                return jsonify({'success': False, 'needs_confirm': True, 'message': warning})

        # 创建结算单
        batch = SettlementBatch()
        batch.batch_number = SettlementBatch.generate_batch_number()
        batch.settled_by = current_user.username if current_user else 'unknown'
        batch.settlement_date = datetime.utcnow()
        batch.remarks = remarks
        db.session.add(batch)
        db.session.flush()

        # 汇总数据
        total_profit = Decimal('0')
        total_operator = Decimal('0')
        total_sales = Decimal('0')
        total_company = Decimal('0')

        # 结算前按当前 REF 重算分成：不能直接读存量字段，
        # 否则没点过「计算利润分配」的项目会按 0 入账，改过价的会用旧数字
        from App_new.finance.utils.profit_distribution import apply_profit_distribution

        for project in unsettled:
            profit, operator, sales, company = apply_profit_distribution(project)

            project.is_settled = True
            project.settled_at = datetime.utcnow()
            project.settled_by = current_user.username if current_user else None
            project.settlement_batch_id = batch.id

            total_profit += profit
            total_operator += operator
            total_sales += sales
            total_company += company

        batch.project_count = len(unsettled)
        batch.total_profit = total_profit
        batch.total_operator_profit = total_operator
        batch.total_sales_profit = total_sales
        batch.total_company_profit = total_company

        # 按员工生成待支付的提成费用单，和结算单同一个事务
        expenses = _create_commission_expenses(batch)

        db.session.commit()

        return jsonify({
            'success': True,
            'message': (f'结算单 {batch.batch_number} 创建成功，包含 {len(unsettled)} 个项目'
                        f'，已生成 {len(expenses)} 张待支付提成费用单'),
            'count': len(unsettled),
            'batch_number': batch.batch_number,
            'batch_id': batch.id
        })

    except Exception as e:
        db.session.rollback()
        return jsonify({
            'success': False,
            'message': f'批量结算失败: {str(e)}'
        }), 500


@statement_blue.route('/batch_settle_all_filtered', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def batch_settle_all_filtered():
    """结算全部筛选结果（跨分页），根据前端传来的筛选参数查询所有匹配项目"""
    try:
        from App_new.business.projects.models.project import ProjectHeader
        from App_new.finance.models.settlement_batch import SettlementBatch
        from decimal import Decimal

        data = request.get_json()
        filters = data.get('filters', {})
        remarks = data.get('remarks', '')

        # 用筛选参数构建查询（与列表页相同逻辑）
        query = build_performance_settlement_query(
            filters.get('search', ''),
            filters.get('filter_consultant', ''),
            filters.get('filter_sales_consultant', ''),
            filters.get('filter_is_count_performance', ''),
            filters.get('filter_balance', ''),
            filters.get('filter_can_settle', ''),
            filters.get('filter_order_type', ''),
            # 收付完成日期筛选也必须带上：漏传的话「全部筛选结果-结算」
            # 会结算比页面显示更多的项目
            filters.get('filter_settleable_from', ''),
            filters.get('filter_settleable_to', ''),
            filters.get('filter_invoice_from', ''),
            filters.get('filter_invoice_to', '')
        )

        # 只取未结算的项目ID
        all_ids = [r.id for r in query.filter(
            ProjectHeader.is_settled == False
        ).with_entities(ProjectHeader.id).all()]

        if not all_ids:
            return jsonify({'success': False, 'message': '没有符合条件的未结算项目'}), 400

        # 校验可结算条件
        can_settle_ids = _get_can_settle_project_ids()
        cannot_settle_hids = []
        settleable_ids = []

        projects = ProjectHeader.query.filter(ProjectHeader.id.in_(all_ids)).all()
        for p in projects:
            if p.id in can_settle_ids:
                settleable_ids.append(p)
            else:
                cannot_settle_hids.append(p.hid)

        if not settleable_ids:
            return jsonify({
                'success': False,
                'message': f'没有满足结算条件的项目（{len(cannot_settle_hids)} 个不满足条件）'
            }), 400

        # 没填员工的提成会没人领，先让用户确认
        if data.get('allow_missing_staff') is not True:
            warning = _missing_staff_warning(settleable_ids)
            if warning:
                return jsonify({'success': False, 'needs_confirm': True, 'message': warning})

        # 创建结算单
        batch = SettlementBatch()
        batch.batch_number = SettlementBatch.generate_batch_number()
        batch.settled_by = current_user.username if current_user else 'unknown'
        batch.settlement_date = datetime.utcnow()
        batch.remarks = remarks
        db.session.add(batch)
        db.session.flush()

        total_profit = Decimal('0')
        total_operator = Decimal('0')
        total_sales = Decimal('0')
        total_company = Decimal('0')

        # 结算前重算分成（与 batch_settle_performance 同一口径）
        from App_new.finance.utils.profit_distribution import apply_profit_distribution

        for project in settleable_ids:
            profit, operator, sales, company = apply_profit_distribution(project)

            project.is_settled = True
            project.settled_at = datetime.utcnow()
            project.settled_by = current_user.username if current_user else None
            project.settlement_batch_id = batch.id

            total_profit += profit
            total_operator += operator
            total_sales += sales
            total_company += company

        batch.project_count = len(settleable_ids)
        batch.total_profit = total_profit
        batch.total_operator_profit = total_operator
        batch.total_sales_profit = total_sales
        batch.total_company_profit = total_company

        # 按员工生成待支付的提成费用单，和结算单同一个事务
        expenses = _create_commission_expenses(batch)

        db.session.commit()

        msg = (f'结算单 {batch.batch_number} 创建成功，包含 {len(settleable_ids)} 个项目'
               f'，已生成 {len(expenses)} 张待支付提成费用单')
        if cannot_settle_hids:
            msg += f'（跳过 {len(cannot_settle_hids)} 个不满足条件的项目）'

        return jsonify({
            'success': True,
            'message': msg,
            'count': len(settleable_ids),
            'skipped': len(cannot_settle_hids),
            'batch_number': batch.batch_number,
            'batch_id': batch.id
        })

    except Exception as e:
        db.session.rollback()
        return jsonify({
            'success': False,
            'message': f'批量结算失败: {str(e)}'
        }), 500


@statement_blue.route('/settlement_batches')
@login_required
@staff_only
def settlement_batch_list():
    """结算单列表页面"""
    from App_new.finance.models.settlement_batch import SettlementBatch

    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 20, type=int)
    search = request.args.get('search', '')

    query = SettlementBatch.query

    if search:
        query = query.filter(
            db.or_(
                SettlementBatch.batch_number.contains(search),
                SettlementBatch.settled_by.contains(search)
            )
        )

    query = query.order_by(SettlementBatch.settlement_date.desc())
    pagination = query.paginate(page=page, per_page=per_page, error_out=False)
    batches = pagination.items

    # 批量标记已结算时要区分：有费用单的直接付款，旧结算单没有的要问要不要补生成
    from App_new.finance.models.operating_expense import OperatingExpense
    from App_new.finance.routes.ledger_routes import fiscal_year_start
    payout_progress = {}
    for e in OperatingExpense.query.filter(
        OperatingExpense.settlement_batch_id.in_([b.id for b in batches] or [-1]),
        OperatingExpense.status != 'cancelled'
    ):
        row = payout_progress.setdefault(e.settlement_batch_id, {'paid': 0, 'total': 0, 'unpaid': 0, 'started': False})
        row['total'] += 1
        row['paid'] += e.status == 'paid'
        row['unpaid'] += e.unpaid_amount
        row['started'] = row['started'] or e.paid_total > 0

    return render_template('finance/statement/settlement_batch_list.html',
                         batches=batches,
                         payout_progress=payout_progress,
                         fiscal_start=fiscal_year_start(datetime.now().date()).isoformat(),
                         pagination=pagination,
                         search=search)


def _build_batch_report(batch_id):
    """组装一张结算单的全部报表数据

    页面、Excel、PDF 三处共用同一份数据，避免各算各的导致口径分叉
    （这个项目在结算口径上已经吃过好几次这种亏）。

    返回的都是整张结算单的口径，不含页面上的搜索/筛选/分页。
    """
    from App_new.finance.models.settlement_batch import SettlementBatch
    from App_new.business.projects.models.project import ProjectHeader
    from App_new.business.projects.models.ref import ProjectRef
    from sqlalchemy import func

    batch = SettlementBatch.query.get_or_404(batch_id)

    # 员工分配和合计都要覆盖整张结算单，所以先全量取出，最后才按页切片；
    # 否则翻到第 2 页时「员工利润分配」和合计行只会统计当页的 30 个项目
    all_projects = ProjectHeader.query.options(
        db.joinedload(ProjectHeader.company)
    ).filter(
        ProjectHeader.settlement_batch_id == batch_id
    ).order_by(ProjectHeader.id.asc()).all()

    # 批量获取财务数据
    project_ids = [p.id for p in all_projects]
    finance_data = {}
    if project_ids:
        refs_data = db.session.query(
            ProjectRef.header_id,
            func.sum(ProjectRef.selling_price).label('total_selling'),
            func.sum(ProjectRef.cost_price).label('total_cost')
        ).filter(ProjectRef.header_id.in_(project_ids)).group_by(ProjectRef.header_id).all()

        for row in refs_data:
            selling = float(row.total_selling or 0)
            cost = float(row.total_cost or 0)
            finance_data[row.header_id] = {
                'total_selling': selling,
                'total_cost': cost,
                'total_pl': selling - cost,
            }

    # 获取员工姓名映射
    staff_name_map = _build_staff_name_map(_get_staff_list())

    # 按员工ID汇总利润分配（整张结算单，不受分页影响）
    staff_summary = {}
    for p in all_projects:
        # 操作员利润按人数均分
        op_ids = [int(s.strip()) for s in (p.operator_ids or '').split(',') if s.strip() and s.strip().isdigit()]
        if op_ids and p.operator_profit:
            per_op = float(p.operator_profit) / len(op_ids)
            for uid in op_ids:
                key = f"operator_{uid}"
                if key not in staff_summary:
                    staff_summary[key] = {
                        'name': staff_name_map.get(uid, f'ID:{uid}'),
                        'role': '操作员',
                        'projects': 0,
                        'profit': 0
                    }
                staff_summary[key]['projects'] += 1
                staff_summary[key]['profit'] += per_op

        # 业务员利润按人数均分
        sp_ids = [int(s.strip()) for s in (p.salesperson_ids or '').split(',') if s.strip() and s.strip().isdigit()]
        if sp_ids and p.sales_profit:
            per_sp = float(p.sales_profit) / len(sp_ids)
            for uid in sp_ids:
                key = f"sales_{uid}"
                if key not in staff_summary:
                    staff_summary[key] = {
                        'name': staff_name_map.get(uid, f'ID:{uid}'),
                        'role': '业务员',
                        'projects': 0,
                        'profit': 0
                    }
                staff_summary[key]['projects'] += 1
                staff_summary[key]['profit'] += per_sp

    # 排序：按利润降序
    staff_list = sorted(staff_summary.values(), key=lambda x: -x['profit'])
    # 四舍五入
    for s in staff_list:
        s['profit'] = round(s['profit'], 2)

    # 按人合并成一行：同一人的操作员/业务员两个角色拆成两列。
    # 原来分「按人×角色」和「按人合计」两张表，一人身兼两职时两张表数字完全重复。
    person_map = {}
    for key, s in staff_summary.items():
        uid = int(key.split('_')[-1])
        row = person_map.setdefault(uid, {
            'user_id': uid,
            'name': s['name'],
            'operator_profit': 0, 'operator_projects': 0,
            'sales_profit': 0, 'sales_projects': 0,
            'total_profit': 0,
        })
        if s['role'] == '操作员':
            row['operator_profit'] += s['profit']
            row['operator_projects'] += s['projects']
        else:
            row['sales_profit'] += s['profit']
            row['sales_projects'] += s['projects']
        row['total_profit'] += s['profit']

    person_rows = sorted(person_map.values(), key=lambda x: -x['total_profit'])
    for r in person_rows:
        r['operator_profit'] = round(r['operator_profit'], 2)
        r['sales_profit'] = round(r['sales_profit'], 2)
        r['total_profit'] = round(r['total_profit'], 2)

    # 员工利润合计
    staff_total_profit = round(sum(r['total_profit'] for r in person_rows), 2)

    # 项目明细表的列合计：整张结算单的合计，不是当页的
    project_totals = {
        'selling': round(sum(finance_data.get(p.id, {}).get('total_selling', 0) for p in all_projects), 2),
        'cost': round(sum(finance_data.get(p.id, {}).get('total_cost', 0) for p in all_projects), 2),
        'pl': round(sum(finance_data.get(p.id, {}).get('total_pl', 0) for p in all_projects), 2),
        'operator': round(sum(float(p.operator_profit or 0) for p in all_projects), 2),
        'sales': round(sum(float(p.sales_profit or 0) for p in all_projects), 2),
        'company': round(sum(float(p.company_profit or 0) for p in all_projects), 2),
    }

    # 按订单类型汇总（整张结算单），从小单排到大单，没有类型的放最后
    type_map = {}
    for p in all_projects:
        row = type_map.setdefault(p.order_type or '', {
            'order_type': p.order_type or '', 'projects': 0, 'pl': 0, 'staff': 0, 'company': 0})
        row['projects'] += 1
        row['pl'] += finance_data.get(p.id, {}).get('total_pl', 0)
        row['staff'] += float(p.operator_profit or 0) + float(p.sales_profit or 0)
        row['company'] += float(p.company_profit or 0)
    type_order = {'小单': 0, '小单-中单过渡': 1, '中单': 2, '中单-大单过渡': 3, '大单': 4, '': 9}
    type_rows = sorted(type_map.values(), key=lambda r: (type_order.get(r['order_type'], 5), r['order_type']))

    # 解析全部项目的操作员/业务员显示名称（导出要用整份）
    all_staff_display = _resolve_project_staff_display(all_projects, staff_name_map)

    return {
        'batch': batch,
        'all_projects': all_projects,
        'finance_data': finance_data,
        'person_rows': person_rows,
        'staff_total_profit': staff_total_profit,
        'project_totals': project_totals,
        'type_rows': type_rows,
        'staff_display': all_staff_display,
        'staff_name_map': staff_name_map,
    }


@statement_blue.route('/settlement_batches/<int:batch_id>')
@login_required
@staff_only
def settlement_batch_detail(batch_id):
    """结算单详情页面"""
    from App_new.finance.routes.ledger_routes import fiscal_year_start
    from App_new.finance.services.commission_expense import get_batch_expenses, match_person_expenses

    report = _build_batch_report(batch_id)
    batch = report['batch']
    all_projects = report['all_projects']
    finance_data = report['finance_data']
    person_rows = report['person_rows']
    # 每个员工一张费用单，付款状态按人显示
    payout_expenses = get_batch_expenses(batch.id)
    match_person_expenses(person_rows, payout_expenses)
    staff_total_profit = report['staff_total_profit']
    project_totals = report['project_totals']
    staff_name_map = report['staff_name_map']

    # 项目明细：HID 搜索 + 操作员/业务员筛选 + 分页（一页 30 条）
    # 这些只影响下面这张明细表，员工分配和合计仍按整张结算单统计
    keyword = (request.args.get('q') or '').strip()
    filter_operator = (request.args.get('op') or '').strip()
    filter_salesperson = (request.args.get('sp') or '').strip()

    def _id_list(raw):
        return [x.strip() for x in (raw or '').split(',') if x.strip().isdigit()]

    # 下拉选项只列这张结算单里真实出现过的人，避免一长串无关员工
    operator_options, salesperson_options = {}, {}
    for p in all_projects:
        for uid in _id_list(p.operator_ids):
            operator_options.setdefault(uid, staff_name_map.get(int(uid), f'ID:{uid}'))
        for uid in _id_list(p.salesperson_ids):
            salesperson_options.setdefault(uid, staff_name_map.get(int(uid), f'ID:{uid}'))
    operator_options = sorted(operator_options.items(), key=lambda kv: kv[1])
    salesperson_options = sorted(salesperson_options.items(), key=lambda kv: kv[1])

    matched = all_projects
    if keyword:
        kw = keyword.upper()
        matched = [p for p in matched if kw in (p.hid or '').upper()]
    if filter_operator:
        matched = [p for p in matched if filter_operator in _id_list(p.operator_ids)]
    if filter_salesperson:
        matched = [p for p in matched if filter_salesperson in _id_list(p.salesperson_ids)]

    per_page = 30
    total_matched = len(matched)
    total_pages = max(1, (total_matched + per_page - 1) // per_page)
    page = request.args.get('page', 1, type=int) or 1
    page = min(max(page, 1), total_pages)
    start = (page - 1) * per_page
    projects = matched[start:start + per_page]
    project_pagination = {
        'page': page,
        'per_page': per_page,
        'total': total_matched,          # 当前搜索条件下的条数
        'total_all': len(all_projects),  # 整张结算单的条数
        'keyword': keyword,
        'operator': filter_operator,
        'salesperson': filter_salesperson,
        'filtered': bool(keyword or filter_operator or filter_salesperson),
        'total_pages': total_pages,
        'has_prev': page > 1,
        'has_next': page < total_pages,
        'start': start + 1 if total_matched else 0,
        'end': start + len(projects),
    }

    # 解析每个项目的操作员/业务员显示名称
    project_staff_display = _resolve_project_staff_display(projects, staff_name_map)

    return render_template('finance/statement/settlement_batch_detail.html',
                         batch=batch,
                         projects=projects,
                         finance_data=finance_data,
                         person_rows=person_rows,
                         staff_total_profit=staff_total_profit,
                         project_totals=project_totals,
                         type_rows=report['type_rows'],
                         project_pagination=project_pagination,
                         operator_options=operator_options,
                         salesperson_options=salesperson_options,
                         project_staff_display=project_staff_display,
                         payout_expenses=payout_expenses,
                         payout_label=_payout_label(batch),
                         fiscal_start=fiscal_year_start(datetime.now().date()).isoformat())


def _payout_label(batch, with_date=False):
    """公司结算状态文字：已结算 / 部分已结算 1/2 / 未结算"""
    from App_new.finance.services.commission_expense import get_batch_expenses

    if batch.is_paid_out:
        return '已结算' + (f' {batch.payout_date:%Y-%m-%d}' if with_date and batch.payout_date else '')
    expenses = get_batch_expenses(batch.id)
    if not any(e.paid_total for e in expenses):
        return '未结算'
    paid = sum(1 for e in expenses if e.status == 'paid')
    return f'部分已结算 {paid}/{len(expenses)}'


def _batch_report_rows(report):
    """把报表数据摊平成 Excel/PDF 都能直接用的三段表格"""
    batch = report['batch']

    info = [
        ('结算单号', batch.batch_number),
        ('结算日期', batch.settlement_date.strftime('%Y-%m-%d %H:%M') if batch.settlement_date else '-'),
        ('结算人', batch.settled_by or '-'),
        ('项目数', batch.project_count),
        ('状态', '已确认' if batch.status == 'confirmed' else '已撤销'),
        ('公司结算', _payout_label(batch)),
        ('公司结算日期', batch.payout_date.strftime('%Y-%m-%d') if batch.payout_date else '-'),
        ('公司结算操作人', batch.payout_by or '-'),
        ('公司结算备注', batch.payout_remarks or '-'),
        ('总利润', float(batch.total_profit or 0)),
        ('员工利润', float(batch.total_operator_profit or 0)),
        ('销售利润', float(batch.total_sales_profit or 0)),
        ('公司利润', float(batch.total_company_profit or 0)),
        ('备注', batch.remarks or '-'),
    ]

    staff_header = ['姓名', '操作员利润', '操作员单数', '销售利润', '业务员单数', '合计']
    staff_rows = [[
        r['name'], r['operator_profit'], r['operator_projects'],
        r['sales_profit'], r['sales_projects'], r['total_profit'],
    ] for r in report['person_rows']]
    staff_rows.append(['员工合计', '', '', '', '', report['staff_total_profit']])
    # 公司利润不是员工，单独一行并注明
    staff_rows.append(['公司利润（不参与员工分配）', '', '', '', '',
                       float(batch.total_company_profit or 0)])

    detail_header = ['HID', '公司', '创建日', '订单类型', '金额', '成本', '盈亏',
                     '操作员', '业务员', '员工利润', '销售利润', '公司利润']
    detail_rows = []
    for p in report['all_projects']:
        fd = report['finance_data'].get(p.id, {})
        psd = report['staff_display'].get(p.id, {})
        detail_rows.append([
            p.hid,
            p.company.company_name if p.company else '-',
            p.created_at.strftime('%Y-%m-%d') if p.created_at else '-',
            p.order_type or '-',
            round(fd.get('total_selling', 0), 2),
            round(fd.get('total_cost', 0), 2),
            round(fd.get('total_pl', 0), 2),
            psd.get('operator_names', p.operator_names or '-'),
            psd.get('salesperson_names', p.salesperson_names or '-'),
            float(p.operator_profit or 0),
            float(p.sales_profit or 0),
            float(p.company_profit or 0),
        ])

    t = report['project_totals']
    detail_total = ['合计（%d 个项目）' % len(report['all_projects']), '', '', '',
                    t['selling'], t['cost'], t['pl'], '', '',
                    t['operator'], t['sales'], t['company']]

    return info, (staff_header, staff_rows), (detail_header, detail_rows, detail_total)


@statement_blue.route('/settlement_batches/<int:batch_id>/export/excel')
@login_required
@staff_only
def settlement_batch_export_excel(batch_id):
    """结算单报表导出 Excel（三个工作表：结算单信息 / 员工利润分配 / 项目明细）"""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter

    report = _build_batch_report(batch_id)
    batch = report['batch']
    info, (staff_header, staff_rows), (detail_header, detail_rows, detail_total) = \
        _batch_report_rows(report)

    head_fill = PatternFill('solid', fgColor='2E7D32')
    head_font = Font(color='FFFFFF', bold=True)
    total_fill = PatternFill('solid', fgColor='E8F5E9')

    wb = Workbook()

    ws = wb.active
    ws.title = '结算单信息'
    ws.append(['项目', '内容'])
    for c in ws[1]:
        c.fill, c.font = head_fill, head_font
    for k, v in info:
        ws.append([k, v])
    ws.column_dimensions['A'].width = 18
    ws.column_dimensions['B'].width = 32

    def _sheet(title, header, rows, total_row=None):
        w = wb.create_sheet(title)
        w.append(header)
        for c in w[1]:
            c.fill, c.font, c.alignment = head_fill, head_font, Alignment(horizontal='center')
        for r in rows:
            w.append(r)
        if total_row:
            w.append(total_row)
            for c in w[w.max_row]:
                c.fill, c.font = total_fill, Font(bold=True)
        for i, name in enumerate(header, start=1):
            width = max(len(str(name)) * 2 + 4,
                        *(len(str(r[i - 1])) + 4 for r in rows)) if rows else len(str(name)) * 2 + 4
            w.column_dimensions[get_column_letter(i)].width = min(width, 40)
        w.freeze_panes = 'A2'
        return w

    _sheet('员工利润分配', staff_header, staff_rows)
    _sheet('项目明细', detail_header, detail_rows, detail_total)

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(
        buf,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name='%s.xlsx' % batch.batch_number,
    )


def _register_report_font():
    """注册中文字体

    优先用仓库里自带的微软雅黑（static/fonts/msyh.ttc，已入 git 会随部署上线），
    取不到就退到 reportlab 内置的 STSong-Light——它不需要字体文件，
    Linux 上也能正常输出中文，只是没有粗体。
    """
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont

    registered = pdfmetrics.getRegisteredFontNames()
    if 'MSYH' in registered:
        return 'MSYH', 'MSYHBD' if 'MSYHBD' in registered else 'MSYH'

    fonts_dir = os.path.join(current_app.static_folder, 'fonts')
    regular = os.path.join(fonts_dir, 'msyh.ttc')
    bold = os.path.join(fonts_dir, 'msyhbd.ttc')
    try:
        if os.path.exists(regular):
            pdfmetrics.registerFont(TTFont('MSYH', regular))
            if os.path.exists(bold):
                pdfmetrics.registerFont(TTFont('MSYHBD', bold))
                return 'MSYH', 'MSYHBD'
            return 'MSYH', 'MSYH'
    except Exception:
        logger.warning('微软雅黑注册失败，改用内置 STSong-Light', exc_info=True)

    if 'STSong-Light' not in registered:
        pdfmetrics.registerFont(UnicodeCIDFont('STSong-Light'))
    return 'STSong-Light', 'STSong-Light'


@statement_blue.route('/settlement_batches/<int:batch_id>/export/pdf')
@login_required
@staff_only
def settlement_batch_export_pdf(batch_id):
    """结算单报表导出 PDF（A4 横向）"""
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib import colors
    from reportlab.lib.units import mm
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.pdfbase import pdfmetrics
    from reportlab.platypus import (SimpleDocTemplate, Table, TableStyle,
                                    Paragraph, Spacer)

    report = _build_batch_report(batch_id)
    batch = report['batch']
    info, (staff_header, staff_rows), (detail_header, detail_rows, detail_total) = \
        _batch_report_rows(report)

    font, font_bold = _register_report_font()
    title_style = ParagraphStyle('t', fontName=font_bold, fontSize=15, leading=20)
    sub_style = ParagraphStyle('s', fontName=font, fontSize=9,
                               textColor=colors.HexColor('#6c757d'), leading=13)
    sec_style = ParagraphStyle('h', fontName=font_bold, fontSize=11, leading=16,
                               spaceBefore=8, spaceAfter=4)

    def money(v):
        # 单数这类整数不要加小数位，只有金额才格式化成两位
        if isinstance(v, bool) or v in (None, ''):
            return ''
        if isinstance(v, int):
            return str(v)
        if isinstance(v, float):
            return '%.2f' % v
        return v

    cell_font_size = 7.5
    cell_padding = 12  # Table 左右各 6pt 内边距

    def clip(text, width, bold=False):
        """超出列宽的文字截掉并加省略号

        中文没有空格，reportlab 不会自动换行，长公司名会直接压到后面几列上，
        所以按列宽逐字量一遍，放不下的部分直接不显示。
        """
        fname = font_bold if bold else font
        limit = width - cell_padding
        if limit <= 0 or pdfmetrics.stringWidth(text, fname, cell_font_size) <= limit:
            return text
        limit -= pdfmetrics.stringWidth('…', fname, cell_font_size)
        kept, used = [], 0
        for ch in text:
            cw = pdfmetrics.stringWidth(ch, fname, cell_font_size)
            if used + cw > limit:
                break
            kept.append(ch)
            used += cw
        return ''.join(kept) + '…'

    def make_table(header, rows, col_widths, total_row=None, right_cols=()):
        data = [header] + [[money(c) for c in r] for r in rows]
        if total_row:
            data.append([money(c) for c in total_row])
        last = len(data) - 1
        spans = []
        if total_row:
            # 合计行的标题后面是空格子，合并过去让它有足够宽度，也去掉中间的竖线
            row = data[last]
            end = 0
            while end + 1 < len(row) and row[end + 1] == '':
                end += 1
            if end:
                spans.append(('SPAN', (0, last), (end, last)))
        span_width = {c: sum(col_widths[c:e + 1]) for _, (c, _), (e, _) in spans}
        for i, row in enumerate(data):
            bold = i == 0 or (total_row and i == last)
            for j, cell in enumerate(row):
                if isinstance(cell, str) and j < len(col_widths):
                    width = span_width.get(j) if i == last else None
                    row[j] = clip(cell, width or col_widths[j], bold)
        style = [
            ('FONTNAME', (0, 0), (-1, -1), font),
            ('FONTNAME', (0, 0), (-1, 0), font_bold),
            ('FONTSIZE', (0, 0), (-1, -1), cell_font_size),
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#2E7D32')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#dfe3e8')),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#fafbfc')]),
        ]
        for c in right_cols:
            style.append(('ALIGN', (c, 1), (c, -1), 'RIGHT'))
        if total_row:
            style += [('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#E8F5E9')),
                      ('FONTNAME', (0, -1), (-1, -1), font_bold)]
        style += spans
        t = Table(data, colWidths=col_widths, repeatRows=1)
        t.setStyle(TableStyle(style))
        return t

    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4),
                            leftMargin=12 * mm, rightMargin=12 * mm,
                            topMargin=12 * mm, bottomMargin=12 * mm,
                            title='结算单 %s' % batch.batch_number)

    payout = _payout_label(batch, with_date=True)
    story = [
        Paragraph('结算单 %s' % batch.batch_number, title_style),
        Paragraph('结算日期 %s ｜ 结算人 %s ｜ 项目数 %s ｜ 状态 %s ｜ 公司结算 %s' % (
            batch.settlement_date.strftime('%Y-%m-%d %H:%M') if batch.settlement_date else '-',
            batch.settled_by or '-', batch.project_count,
            '已确认' if batch.status == 'confirmed' else '已撤销', payout), sub_style),
        Spacer(1, 6),
    ]

    summary = [['总利润', '员工利润', '销售利润', '公司利润'],
               [float(batch.total_profit or 0), float(batch.total_operator_profit or 0),
                float(batch.total_sales_profit or 0), float(batch.total_company_profit or 0)]]
    story += [make_table(summary[0], summary[1:], [55 * mm] * 4, right_cols=(0, 1, 2, 3)),
              Spacer(1, 4)]

    story += [Paragraph('员工利润分配', sec_style),
              make_table(staff_header, staff_rows,
                         [55 * mm, 30 * mm, 25 * mm, 30 * mm, 25 * mm, 30 * mm],
                         right_cols=(1, 2, 3, 4, 5)),
              Spacer(1, 4)]

    story += [Paragraph('项目明细（%d 个）' % len(report['all_projects']), sec_style),
              make_table(detail_header, detail_rows,
                         # 列宽按最长内容量过：HID 12 位要 23.3mm，日期/金额要 19mm，
                         # 剩下的都给公司名，横向 A4 可用宽度 273mm
                         [24 * mm, 47 * mm, 20 * mm, 18 * mm, 19 * mm, 19 * mm,
                          19 * mm, 24 * mm, 24 * mm, 19 * mm, 19 * mm, 19 * mm],
                         total_row=detail_total, right_cols=(4, 5, 6, 9, 10, 11))]

    doc.build(story)
    buf.seek(0)
    return send_file(buf, mimetype='application/pdf', as_attachment=True,
                     download_name='%s.pdf' % batch.batch_number)


@statement_blue.route('/settlement_batches/<int:batch_id>/cancel', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def settlement_batch_cancel(batch_id):
    """撤销结算单"""
    try:
        from App_new.finance.models.settlement_batch import SettlementBatch
        from App_new.business.projects.models.project import ProjectHeader

        from App_new.finance.services.commission_expense import cancel_batch_expenses, get_batch_expenses

        batch = SettlementBatch.query.filter_by(id=batch_id).with_for_update().first_or_404()
        if batch.status == 'cancelled':
            return jsonify({'success': False, 'message': '该结算单已撤销'}), 400

        # 分成已经发出去了，直接撤销会让账和实际付款对不上；
        # 要撤必须先把「公司结算」标记撤回，逼使用者确认这笔钱怎么处理
        if batch.payout_status == 'paid':
            return jsonify({
                'success': False,
                'message': '该结算单已标记为「公司已结算」（分成已发放），请先撤回该标记再撤销结算单'
            }), 400

        # 只付了其中几个员工的也一样
        paid_names = [e.payee_name for e in get_batch_expenses(batch_id) if e.paid_total]
        if paid_names:
            return jsonify({
                'success': False,
                'message': f'{"、".join(paid_names)} 的提成已标记为已结算，请先撤回再撤销结算单'
            }), 400

        # 回退所有关联项目的结算状态
        projects = ProjectHeader.query.filter(
            ProjectHeader.settlement_batch_id == batch_id
        ).all()
        for project in projects:
            project.is_settled = False
            project.settled_at = None
            project.settled_by = None
            project.settlement_batch_id = None

        # 待支付的提成费用单一起取消并冲销
        cancelled_expenses = cancel_batch_expenses(
            batch_id, current_user.username if current_user else 'unknown')

        batch.status = 'cancelled'
        db.session.commit()

        return jsonify({
            'success': True,
            'message': f'结算单 {batch.batch_number} 已撤销，{len(projects)} 个项目已恢复为未结算'
                       + (f'，{cancelled_expenses} 张提成费用单已取消' if cancelled_expenses else '')
        })

    except Exception as e:
        db.session.rollback()
        return jsonify({
            'success': False,
            'message': f'撤销失败: {str(e)}'
        }), 500


def _parse_payout_date(raw):
    """空值取当前时间；只给了日期就补 00:00"""
    if not raw:
        return datetime.now()
    for fmt in ('%Y-%m-%dT%H:%M', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%d'):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    raise ValueError('日期格式无法识别：%s' % raw)


def _pick_expenses(batch_id, expenses, user_ids):
    """取指定员工的费用单；user_ids 为 None 表示全部"""
    from App_new.finance.services.commission_expense import match_person_expenses

    if user_ids is None:
        return list(expenses)
    rows = _build_batch_report(batch_id)['person_rows']
    match_person_expenses(rows, expenses)
    picked = {r['user_id']: r['expense'] for r in rows if r['expense']}
    if not user_ids or any(uid not in picked for uid in user_ids):
        raise ValueError('所选员工没有可结算的提成，请刷新页面重试')
    return [picked[uid] for uid in user_ids]


def _sync_batch_payout(batch, operator):
    """有费用单的结算单：全部员工付清才算已结算，日期取最后一笔付款"""
    from App_new.finance.services.commission_expense import get_batch_expenses

    expenses = get_batch_expenses(batch.id)
    if expenses and all(e.status == 'paid' for e in expenses):
        batch.payout_status = 'paid'
        batch.payout_date = datetime.combine(max(e.cash_date for e in expenses), datetime.min.time())
        batch.payout_by = operator
    else:
        batch.payout_status = 'pending'
        batch.payout_date = None
        batch.payout_by = None


def _mark_batch_paid(batch, payout_date, remarks, operator, create_expense=False, accounts=None,
                     user_ids=None, amount=None):
    """标记结算单为公司已结算并付掉提成费用单（不 commit），单张和批量共用

    user_ids 只付这些员工，None 表示把没付的全部付掉；amount 只付一部分，仅限一个员工。
    返回 (本次付款的费用单列表, 本次付款合计, 是否补生成, 跳过的员工姓名)
    """
    from App_new.finance.services.commission_expense import (
        create_for_payout, get_batch_expenses, pay_expenses)

    if batch.status == 'cancelled':
        raise ValueError('结算单已撤销，无法标记公司结算')
    if batch.payout_status == 'paid':
        raise ValueError('该结算单已标记为公司已结算')

    remarks = (remarks or '').strip() or None
    generated, skipped = False, []
    expenses = get_batch_expenses(batch.id)
    if not expenses and create_expense:
        # 一次给全部员工生成，只付选中的，其余留作待支付
        expenses, skipped = create_for_payout(
            batch, _build_batch_report(batch.id)['person_rows'],
            payout_date.date(), operator, accounts)
        generated = True

    if expenses:
        picked = _pick_expenses(batch.id, expenses, user_ids)
        if user_ids is None:
            picked = [e for e in picked if e.status != 'paid']
        total = pay_expenses(picked, payout_date.date(), operator, amount)
        db.session.flush()
        _sync_batch_payout(batch, operator)
        # 分几次付的，后一次没填备注就保留前面的
        batch.payout_remarks = remarks or batch.payout_remarks
        return picked, total, generated, skipped

    if amount is not None:
        raise ValueError('分次付款需要先生成费用单')
    # 没有费用单就没有地方记「谁付了」，只能整张标记
    if user_ids is not None:
        payable = {r['user_id'] for r in _build_batch_report(batch.id)['person_rows']
                   if r['total_profit'] > 0}
        if set(user_ids) != payable:
            raise ValueError('只做标记、不生成费用单时，必须勾选全部员工')
    batch.payout_status = 'paid'
    batch.payout_date = payout_date
    batch.payout_remarks = remarks
    batch.payout_by = operator
    return [], Decimal('0'), False, []


@statement_blue.route('/settlement_batches/bulk_payout', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def settlement_batch_bulk_payout():
    """列表页勾选多张结算单，一次标记为公司已结算

    放在同一个事务里：有一张不行就全部不改，避免只做了一半对不上账。
    """
    from App_new.finance.models.settlement_batch import SettlementBatch

    current = None
    try:
        data = request.get_json(silent=True) or {}
        try:
            batch_ids = sorted({int(x) for x in data.get('batch_ids') or []})
        except (TypeError, ValueError):
            raise ValueError('结算单参数不正确')
        if not batch_ids:
            raise ValueError('请先勾选结算单')
        if not data.get('payout_date'):
            raise ValueError('请选择结算日期')
        payout_date = _parse_payout_date(data['payout_date'])
        operator = current_user.username if current_user else 'unknown'

        # 按 id 顺序加锁，避免两个人同时操作时重复付款或互相卡住
        batches = SettlementBatch.query.filter(
            SettlementBatch.id.in_(batch_ids)
        ).order_by(SettlementBatch.id).with_for_update().all()
        if len(batches) != len(batch_ids):
            raise ValueError('部分结算单不存在，请刷新页面重试')

        expenses, total = [], Decimal('0')
        for batch in batches:
            current = batch.batch_number
            paid, subtotal, _, _ = _mark_batch_paid(
                batch, payout_date, data.get('remarks'), operator,
                create_expense=data.get('create_expense') is True)
            expenses += paid
            total += subtotal
        current = None

        db.session.commit()
        msg = f'{len(batches)} 张结算单已标记为公司已结算'
        if expenses:
            msg += f'，{len(expenses)} 张提成费用单已付款，共 {total:.2f}'
        return jsonify({'success': True, 'message': msg})

    except ValueError as e:
        db.session.rollback()
        prefix = f'{current}：' if current else ''
        return jsonify({'success': False, 'message': f'{prefix}{e}\n所有勾选的结算单都没有改动'}), 400

    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


@statement_blue.route('/settlement_batches/<int:batch_id>/payout', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def settlement_batch_payout(batch_id):
    """标记 / 修改 / 撤回「公司结算」（分成是否已发放给员工）

    传 user_ids 只处理这些员工，不传就是整张单；全部员工付清后结算单才算已结算。

    与 status 无关：status 管单据是否有效，这里管钱有没有发出去。

    action:
      pay    标记为已结算，日期可指定（实际转账日常常不是操作那天）
      update 已标记后修改日期和备注
      unpay  撤回标记

    提成费用单跟着走：标记时付款，改日期时重付，撤回时变回待支付。
    旧结算单没有费用单，标记时传 create_expense=true 才补生成；否则只改标记。
    """
    try:
        from App_new.finance.models.settlement_batch import SettlementBatch
        from App_new.finance.services.commission_expense import (
            change_payment_date, get_batch_expenses, undo_payment)

        # 锁住这张单，避免连点两次生成两份费用
        batch = SettlementBatch.query.filter_by(id=batch_id).with_for_update().first_or_404()
        data = request.get_json(silent=True) or {}
        action = data.get('action', 'pay')
        operator = current_user.username if current_user else 'unknown'

        if batch.status == 'cancelled':
            return jsonify({'success': False, 'message': '结算单已撤销，无法标记公司结算'}), 400

        user_ids = data.get('user_ids')
        if user_ids is not None:
            try:
                user_ids = sorted({int(x) for x in user_ids})
            except (TypeError, ValueError):
                raise ValueError('员工参数不正确')
            if not user_ids:
                raise ValueError('请先勾选员工')

        if action == 'pay':
            amount = None
            if data.get('amount') not in (None, ''):
                try:
                    amount = Decimal(str(data['amount'])).quantize(Decimal('0.01'))
                except ArithmeticError:
                    raise ValueError('付款金额格式不正确')
            expenses, total, generated, skipped = _mark_batch_paid(
                batch, _parse_payout_date(data.get('payout_date')), data.get('remarks'), operator,
                create_expense=bool(data.get('create_expense')), accounts=data.get('accounts'),
                user_ids=user_ids, amount=amount)
            if not expenses:
                msg = f'结算单 {batch.batch_number} 已标记为公司已结算'
            else:
                names = '、'.join(e.payee_name for e in expenses)
                left = sum(e.unpaid_amount for e in expenses)
                msg = (f'{names} 本次付款 {total:.2f}，还有 {left:.2f} 未付' if left
                       else f'{names} 已标记为公司已结算，本次付款 {total:.2f}')
                if generated:
                    msg += '，已生成提成费用单'
                if skipped:
                    msg += f'（{"、".join(skipped)} 合计不大于 0，未生成）'
                if not batch.is_paid_out and not left:
                    msg += '。还有员工未结算'

        else:
            # 有费用单的按人改，没有费用单的只能整张改
            expenses = get_batch_expenses(batch_id)
            picked = [e for e in _pick_expenses(batch_id, expenses, user_ids) if e.paid_total] \
                if expenses else []
            if not picked and (expenses or batch.payout_status != 'paid'):
                return jsonify({'success': False, 'message': '尚未标记为公司已结算，无法修改或撤回'}), 400
            names = '、'.join(e.payee_name for e in picked) or f'结算单 {batch.batch_number}'

            if action == 'update':
                new_date = _parse_payout_date(data.get('payout_date'))
                if picked:
                    # 付款日期变了，付款分录按新日期重记
                    change_payment_date(picked, new_date.date(), operator)
                    db.session.flush()
                    _sync_batch_payout(batch, operator)
                else:
                    batch.payout_date = new_date
                    # 记录最后一次改动的人，而不是最初标记的人
                    batch.payout_by = operator
                batch.payout_remarks = (data.get('remarks') or '').strip() or None
                msg = f'{names} 的公司结算信息已更新'
            elif action == 'unpay':
                undo_payment(picked, operator)
                db.session.flush()
                if not any(e.paid_total for e in expenses):
                    batch.payout_remarks = None
                # 没有费用单、或还有人没付清，都回到未结算
                _sync_batch_payout(batch, operator)
                msg = f'{names} 的公司结算标记已撤回'
                if picked:
                    msg += '，提成费用单已变回待支付'
            else:
                raise ValueError('不支持的操作')

        db.session.commit()
        return jsonify({'success': True, 'message': msg})

    except ValueError as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)}), 400

    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'}), 500


@statement_blue.route('/settlement_batches/<int:batch_id>/expense_account', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def settlement_batch_expense_account(batch_id):
    """付款前修改某个员工提成的费用科目（7000 利润提成 / 7100 董事费用）"""
    try:
        from App_new.finance.models.settlement_batch import SettlementBatch
        from App_new.finance.services.commission_expense import change_batch_expense_account

        batch = SettlementBatch.query.get_or_404(batch_id)
        data = request.get_json(silent=True) or {}
        expense = change_batch_expense_account(
            batch, data.get('expense_id'), str(data.get('code') or ''),
            current_user.username if current_user else 'unknown')
        db.session.commit()
        return jsonify({'success': True, 'message': f'{expense.payee_name} 的费用科目已改为 {data["code"]}'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'修改失败: {str(e)}'}), 400


@statement_blue.route('/download_report/<report_type>', methods=['GET'])
@csrf.exempt
def download_report(report_type):
    """下载带有对比结果的报表文件"""
    try:
        from flask import session, send_file
        
        if report_type == 'A':
            file_path = session.get('report_a_path')
            filename = session.get('report_a_filename', '报表A_对比结果.xlsx')
        elif report_type == 'B':
            file_path = session.get('report_b_path')
            filename = session.get('report_b_filename', '报表B_对比结果.xlsx')
        else:
            return jsonify({'success': False, 'error': '无效的报表类型'})
        
        if not file_path or not os.path.exists(file_path):
            return jsonify({'success': False, 'error': '文件不存在，请重新进行对比'})
        
        return send_file(
            file_path,
            as_attachment=True,
            download_name=filename,
            mimetype='application/octet-stream'
        )
        
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})


@statement_blue.route('/batch_compare_reports', methods=['POST'])
@csrf.exempt
def batch_compare_reports():
    """批量对比两个文件夹中的报表"""
    try:
        print("=== 开始处理批量报表对比请求 ===")
        
        # 获取上传的文件
        folder_a_files = request.files.getlist('folder_a_files')
        folder_b_files = request.files.getlist('folder_b_files')
        
        print(f"Debug: 文件夹A文件数量 = {len(folder_a_files)}")
        print(f"Debug: 文件夹B文件数量 = {len(folder_b_files)}")
        
        if not folder_a_files:
            return jsonify({'success': False, 'error': '请选择文件夹A的文件'})
        
        if not folder_b_files:
            return jsonify({'success': False, 'error': '请选择文件夹B的文件'})
        
        # 过滤出Excel和CSV文件
        def filter_report_files(files):
            return [f for f in files if f.filename.lower().endswith(('.xlsx', '.xls', '.csv'))]
        
        folder_a_files = filter_report_files(folder_a_files)
        folder_b_files = filter_report_files(folder_b_files)
        
        print(f"Debug: 过滤后文件夹A文件数量 = {len(folder_a_files)}")
        print(f"Debug: 过滤后文件夹B文件数量 = {len(folder_b_files)}")
        
        if not folder_a_files:
            return jsonify({'success': False, 'error': '文件夹A中没有有效的报表文件'})
        
        if not folder_b_files:
            return jsonify({'success': False, 'error': '文件夹B中没有有效的报表文件'})
        
        return jsonify({
            'success': False,
            'error': '批量报表对比功能暂时不可用，正在开发中...'
        })
        
    except Exception as e:
        print(f"Debug: 批量对比最终错误: {str(e)}")
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)})


@statement_blue.route('/download_batch_report', methods=['GET'])
@csrf.exempt
def download_batch_report():
    """下载批量对比汇总报告"""
    try:
        from flask import session, send_file
        
        file_path = session.get('batch_report_path')
        filename = session.get('batch_report_filename', '批量报表对比报告.xlsx')
        
        if not file_path or not os.path.exists(file_path):
            return jsonify({'success': False, 'error': '报告文件不存在，请重新进行批量对比'})
        
        return send_file(
            file_path,
            as_attachment=True,
            download_name=filename,
            mimetype='application/octet-stream'
        )
        
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})


@statement_blue.route('/open_booking_folder', methods=['GET'])
@login_required
@staff_only
def open_booking_folder():
    """打开账单文件夹"""
    try:
        import subprocess
        from App_new.config import Config
        from pathlib import Path
        
        # 获取账单文件夹路径
        booking_folder = Path(Config.BILLING_DATA_PATH) / "BOOKING" / "Zz"
        
        if not booking_folder.exists():
            return jsonify({
                'error': f'文件夹不存在: {booking_folder}',
                'success': False
            }), 404
        
        # 在Windows中打开文件夹
        subprocess.Popen(f'explorer "{booking_folder}"')
        
        return jsonify({
            'success': True,
            'message': '文件夹已打开'
        })
        
    except Exception as e:
        error_msg = f'打开文件夹失败: {str(e)}'
        logger.error(error_msg, exc_info=True)
        return jsonify({'error': error_msg, 'success': False}), 500


@statement_blue.route('/export_unsettled', methods=['GET'])
@login_required
@staff_only
def export_unsettled_orders():
    """导出未结算订单到Excel"""
    try:
        logger.info('开始导出未结算订单')
        
        from App_new.utils.Invoice import CountHid
        from App_new.config import Config
        from pathlib import Path
        
        # 初始化CountHid类
        booking_path = Path(Config.BILLING_DATA_PATH) / 'BOOKING'
        
        if not booking_path.exists():
            error_msg = f'账单路径不存在: {booking_path}'
            logger.error(error_msg)
            return jsonify({'error': error_msg, 'success': False}), 404
        
        # 创建CountHid实例
        count_hid = CountHid(str(booking_path), name='Zz')
        
        # 导出未结算订单
        success = count_hid.export_unsettled_orders()
        
        if success:
            message = f'✅ 未结算订单已成功导出到: {booking_path / "Zz"} 文件夹'
            logger.info(message)
            return jsonify({
                'success': True,
                'message': message
            })
        else:
            error_msg = '导出失败：没有未结算订单或发生错误'
            logger.warning(error_msg)
            return jsonify({
                'error': error_msg,
                'success': False
            }), 400
            
    except Exception as e:
        error_msg = f'导出未结算订单时出错: {str(e)}'
        logger.error(error_msg, exc_info=True)
        return jsonify({'error': error_msg, 'success': False}), 500


# ==================== 旧预订数据导入到项目系统（已废弃） ====================
# import_to_project, import_to_project_import, import_to_project_batch_import 路由已删除
# 旧预订数据表已废弃，不再从该表导入数据


@statement_blue.route('/import_to_project/generate_eos/<int:project_id>', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def import_to_project_generate_eos(project_id):
    """为项目生成 EO"""
    from App_new.finance.services.import_to_project_service import ImportToProjectService

    try:
        service = ImportToProjectService(
            current_user_id=current_user.id,
            current_user_name=current_user.username
        )
        result = service.generate_eos_for_project(project_id)

        if result['success']:
            return jsonify(result)
        else:
            return jsonify(result), 400

    except Exception as e:
        logger.error(f'生成 EO 失败: {str(e)}', exc_info=True)
        return jsonify({'success': False, 'message': f'生成 EO 失败: {str(e)}'}), 500


# import_to_project_generate_receipt 和 import_to_project_preview 路由已删除
# （依赖旧预订数据表，该表已废弃）


# ==================== 外部系统 CSV 文件导入到项目系统 ====================

@statement_blue.route('/import_to_project/csv_import')
@login_required
@staff_only
def import_to_project_csv_import():
    """外部系统 CSV 文件导入页面"""
    return render_template('finance/statement/csv_import.html')


@statement_blue.route('/import_to_project/import_reservation_csv', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def import_reservation_csv():
    """导入 Reservation Listing Report.csv (HID + REF)"""
    from App_new.finance.services.import_to_project_service import ImportToProjectService
    import traceback

    try:
        logger.info('=== 开始导入 Reservation CSV ===')

        if 'file' not in request.files:
            logger.warning('未找到上传文件')
            return jsonify({'success': False, 'message': '请选择文件'}), 400

        file = request.files['file']
        if file.filename == '':
            logger.warning('文件名为空')
            return jsonify({'success': False, 'message': '请选择文件'}), 400

        if not file.filename.lower().endswith('.csv'):
            logger.warning(f'文件格式错误: {file.filename}')
            return jsonify({'success': False, 'message': '请选择 CSV 格式文件'}), 400

        # 读取文件内容
        file_content = file.read()
        logger.info(f'文件大小: {len(file_content)} 字节, 文件名: {file.filename}')

        # 获取导入选项
        options = {
            'create_eo': request.form.get('create_eo', 'false').lower() == 'true',
            'create_invoice': request.form.get('create_invoice', 'false').lower() == 'true',
        }
        logger.info(f'导入选项: {options}')

        # 导入 - 传递当前用户信息，确保导入的项目能被用户看到
        logger.info(f'创建 ImportToProjectService, user_id={current_user.id}')
        service = ImportToProjectService(
            current_user_id=current_user.id,
            current_user_name=current_user.username
        )

        logger.info('开始执行 import_reservation_csv...')
        result = service.import_reservation_csv(file_content, options)
        logger.info(f'导入完成: {result.get("message", "无消息")}')

        return jsonify(result)

    except Exception as e:
        error_trace = traceback.format_exc()
        logger.error(f'导入 Reservation CSV 失败: {str(e)}\n{error_trace}')
        print(f'[ERROR] 导入 Reservation CSV 失败: {str(e)}\n{error_trace}')
        return jsonify({'success': False, 'message': f'导入失败: {str(e)}'}), 500


@statement_blue.route('/import_to_project/import_eo_csv', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def import_eo_csv():
    """导入 Exchange Order Listing Report.csv (EO)"""
    from App_new.finance.services.import_to_project_service import ImportToProjectService

    try:
        if 'file' not in request.files:
            return jsonify({'success': False, 'message': '请选择文件'}), 400

        file = request.files['file']
        if file.filename == '':
            return jsonify({'success': False, 'message': '请选择文件'}), 400

        if not file.filename.lower().endswith('.csv'):
            return jsonify({'success': False, 'message': '请选择 CSV 格式文件'}), 400

        # 读取文件内容
        file_content = file.read()

        # 导入
        service = ImportToProjectService(
            current_user_id=current_user.id,
            current_user_name=current_user.username
        )
        result = service.import_eo_csv(file_content)

        return jsonify(result)

    except Exception as e:
        logger.error(f'导入 EO CSV 失败: {str(e)}', exc_info=True)
        return jsonify({'success': False, 'message': f'导入失败: {str(e)}'}), 500


@statement_blue.route('/import_to_project/import_invoice_csv', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def import_invoice_csv():
    """导入 Invoice Listing Report.csv (Invoice)"""
    from App_new.finance.services.import_to_project_service import ImportToProjectService

    try:
        if 'file' not in request.files:
            return jsonify({'success': False, 'message': '请选择文件'}), 400

        file = request.files['file']
        if file.filename == '':
            return jsonify({'success': False, 'message': '请选择文件'}), 400

        if not file.filename.lower().endswith('.csv'):
            return jsonify({'success': False, 'message': '请选择 CSV 格式文件'}), 400

        # 读取文件内容
        file_content = file.read()

        # 导入
        service = ImportToProjectService(
            current_user_id=current_user.id,
            current_user_name=current_user.username
        )
        result = service.import_invoice_csv(file_content)

        return jsonify(result)

    except Exception as e:
        logger.error(f'导入 Invoice CSV 失败: {str(e)}', exc_info=True)
        return jsonify({'success': False, 'message': f'导入失败: {str(e)}'}), 500


@statement_blue.route('/import_to_project/import_receipt_csv', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def import_receipt_csv():
    """导入 Receipt.csv (收款记录)"""
    from App_new.finance.services.import_to_project_service import ImportToProjectService

    try:
        if 'file' not in request.files:
            return jsonify({'success': False, 'message': '请选择文件'}), 400

        file = request.files['file']
        if file.filename == '':
            return jsonify({'success': False, 'message': '请选择文件'}), 400

        if not file.filename.lower().endswith('.csv'):
            return jsonify({'success': False, 'message': '请选择 CSV 格式文件'}), 400

        # 读取文件内容
        file_content = file.read()

        # 导入
        service = ImportToProjectService(
            current_user_id=current_user.id,
            current_user_name=current_user.username
        )
        result = service.import_receipt_csv(file_content)

        return jsonify(result)

    except Exception as e:
        logger.error(f'导入 Receipt CSV 失败: {str(e)}', exc_info=True)
        return jsonify({'success': False, 'message': f'导入失败: {str(e)}'}), 500


@statement_blue.route('/import/payment-voucher-csv', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def import_payment_voucher_csv():
    """导入 Payment Voucher CSV (付款凭证)"""
    from App_new.finance.services.import_to_project_service import ImportToProjectService

    try:
        if 'file' not in request.files:
            return jsonify({'success': False, 'message': '请选择文件'}), 400

        file = request.files['file']
        if file.filename == '':
            return jsonify({'success': False, 'message': '请选择文件'}), 400

        if not file.filename.lower().endswith('.csv'):
            return jsonify({'success': False, 'message': '请选择 CSV 格式文件'}), 400

        # 读取文件内容
        file_content = file.read()

        # 导入
        service = ImportToProjectService(
            current_user_id=current_user.id,
            current_user_name=current_user.username
        )
        result = service.import_payment_voucher_csv(file_content)

        return jsonify(result)

    except Exception as e:
        logger.error(f'导入 Payment Voucher CSV 失败: {str(e)}', exc_info=True)
        return jsonify({'success': False, 'message': f'导入失败: {str(e)}'}), 500
