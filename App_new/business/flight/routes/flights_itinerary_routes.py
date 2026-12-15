import re
from flask import Blueprint, render_template, request, jsonify, redirect, url_for, flash, current_app
from flask_login import login_required, current_user
from ..models.models import FlightSchedule, AirportData
# 使用轻量 simple_cache 避免未初始化的 Cache.app 错误
from App_new.utils.cache import simple_cache
from App_new.utils.ConvertFlightItinerary import format_flight_info, organize_text
from App_new.utils.utils import FlightData as flight
from App_new.exts import csrf, db
from App_new.utils.decorators import staff_only

flights_itinerary = Blueprint('flights_itinerary', __name__, url_prefix='/flights_itinerary')

def init_cache(app):
    """初始化缓存"""
    # 暂时使用简单缓存，避免Redis连接问题
    cache.init_app(app, config={
        'CACHE_TYPE': 'simple',
        'CACHE_DEFAULT_TIMEOUT': 300
    })

# 一城多机场：行程只写城市名分不清是哪个机场，这些三字码输出机场名（中文见 MULTI_AIRPORT_NAMES_CN）。
# 不按机场表里同城市计数来判断——表里混着城市代码(TYO/OSA)、军用机场(XSP 新加坡
# Seletar、BWH 槟城空军基地)和外国同名城市(加拿大 Sydney)，算出来新加坡也成了多机场。
MULTI_AIRPORT_NAMES_EN = {
    # 中国
    'PEK': 'Beijing Capital International Airport',
    'PKX': 'Beijing Daxing International Airport',
    'PVG': 'Shanghai Pudong International Airport',
    'SHA': 'Shanghai Hongqiao International Airport',
    'CTU': 'Chengdu Shuangliu International Airport',
    'TFU': 'Chengdu Tianfu International Airport',
    'TPE': 'Taiwan Taoyuan International Airport',
    'TSA': 'Taipei Songshan Airport',
    # 日韩
    'NRT': 'Tokyo Narita International Airport',
    'HND': 'Tokyo Haneda Airport',
    'KIX': 'Osaka Kansai International Airport',
    'ITM': 'Osaka Itami Airport',
    'ICN': 'Seoul Incheon International Airport',
    'GMP': 'Seoul Gimpo International Airport',
    # 东南亚
    'BKK': 'Bangkok Suvarnabhumi Airport',
    'DMK': 'Bangkok Don Mueang International Airport',
    'CGK': 'Jakarta Soekarno-Hatta International Airport',
    'HLP': 'Jakarta Halim Perdanakusuma International Airport',
    'KUL': 'Kuala Lumpur International Airport',
    'SZB': 'Kuala Lumpur Subang Airport',
    # 中东/欧洲
    'DXB': 'Dubai International Airport',
    'DWC': 'Dubai Al Maktoum International Airport',
    'IST': 'Istanbul Airport',
    'SAW': 'Istanbul Sabiha Gokcen International Airport',
    'LHR': 'London Heathrow Airport',
    'LGW': 'London Gatwick Airport',
    'STN': 'London Stansted Airport',
    'LTN': 'London Luton Airport',
    'LCY': 'London City Airport',
    'CDG': 'Paris Charles de Gaulle Airport',
    'ORY': 'Paris Orly Airport',
    'FCO': 'Rome Fiumicino Airport',
    'CIA': 'Rome Ciampino Airport',
    'MXP': 'Milan Malpensa Airport',
    'LIN': 'Milan Linate Airport',
    'BGY': 'Milan Bergamo Airport',
    'SVO': 'Moscow Sheremetyevo International Airport',
    'DME': 'Moscow Domodedovo International Airport',
    'VKO': 'Moscow Vnukovo International Airport',
    # 美洲
    'JFK': 'New York John F. Kennedy International Airport',
    'LGA': 'New York LaGuardia Airport',
    'EWR': 'Newark Liberty International Airport',
    'IAD': 'Washington Dulles International Airport',
    'DCA': 'Washington Reagan National Airport',
    'ORD': "Chicago O'Hare International Airport",
    'MDW': 'Chicago Midway International Airport',
    'IAH': 'Houston George Bush Intercontinental Airport',
    'HOU': 'Houston Hobby Airport',
    'GRU': 'Sao Paulo Guarulhos International Airport',
    'CGH': 'Sao Paulo Congonhas Airport',
    'YYZ': 'Toronto Pearson International Airport',
    'YTZ': 'Toronto Billy Bishop City Airport',
}


# 同一批一城多机场的中文名（中文行程用）；键必须和 MULTI_AIRPORT_NAMES_EN 一致
MULTI_AIRPORT_NAMES_CN = {
    'PEK': '北京首都国际机场',
    'PKX': '北京大兴国际机场',
    'PVG': '上海浦东国际机场',
    'SHA': '上海虹桥国际机场',
    'CTU': '成都双流国际机场',
    'TFU': '成都天府国际机场',
    'TPE': '台北桃园国际机场',
    'TSA': '台北松山机场',
    'NRT': '东京成田国际机场',
    'HND': '东京羽田机场',
    'KIX': '大阪关西国际机场',
    'ITM': '大阪伊丹机场',
    'ICN': '首尔仁川国际机场',
    'GMP': '首尔金浦国际机场',
    'BKK': '曼谷素万那普机场',
    'DMK': '曼谷廊曼国际机场',
    'CGK': '雅加达苏加诺-哈达国际机场',
    'HLP': '雅加达哈利姆国际机场',
    'KUL': '吉隆坡国际机场',
    'SZB': '吉隆坡梳邦机场',
    'DXB': '迪拜国际机场',
    'DWC': '迪拜阿勒马克图姆国际机场',
    'IST': '伊斯坦布尔机场',
    'SAW': '伊斯坦布尔萨比哈·格克琴国际机场',
    'LHR': '伦敦希思罗机场',
    'LGW': '伦敦盖特威克机场',
    'STN': '伦敦斯坦斯特德机场',
    'LTN': '伦敦卢顿机场',
    'LCY': '伦敦城市机场',
    'CDG': '巴黎戴高乐机场',
    'ORY': '巴黎奥利机场',
    'FCO': '罗马菲乌米奇诺机场',
    'CIA': '罗马钱皮诺机场',
    'MXP': '米兰马尔彭萨机场',
    'LIN': '米兰利纳特机场',
    'BGY': '米兰贝加莫机场',
    'SVO': '莫斯科谢列梅捷沃国际机场',
    'DME': '莫斯科多莫杰多沃国际机场',
    'VKO': '莫斯科伏努科沃国际机场',
    'JFK': '纽约肯尼迪国际机场',
    'LGA': '纽约拉瓜迪亚机场',
    'EWR': '纽瓦克自由国际机场',
    'IAD': '华盛顿杜勒斯国际机场',
    'DCA': '华盛顿里根国家机场',
    'ORD': '芝加哥奥黑尔国际机场',
    'MDW': '芝加哥中途国际机场',
    'IAH': '休斯顿乔治·布什洲际机场',
    'HOU': '休斯顿霍比机场',
    'GRU': '圣保罗瓜鲁柳斯国际机场',
    'CGH': '圣保罗孔戈尼亚斯机场',
    'YYZ': '多伦多皮尔逊国际机场',
    'YTZ': '多伦多比利·毕晓普市机场',
}

_CJK_RE = re.compile(r'[一-鿿]')


def _clean_city_name_cn(city_cn, airport_cn):
    """中文城市名：表里少数 city_name 存的是英文（SINGAPORE、LUTON），
    这时退回中文机场名；都没有中文就用首字母大写的英文"""
    city_cn = (city_cn or '').strip()
    if _CJK_RE.search(city_cn):
        return city_cn
    airport_cn = (airport_cn or '').strip()
    if _CJK_RE.search(airport_cn):
        return airport_cn
    return city_cn.title() if city_cn.isupper() else (city_cn or airport_cn)


def _clean_city_name_en(city_en):
    """机场表里的城市英文名多是全大写（JINAN、HOUSTON,TX），转成首字母大写并去掉州代码"""
    city_en = (city_en or '').strip()
    if ',' in city_en:
        city_en = city_en.split(',')[0].strip()
    if city_en.isupper():
        city_en = city_en.title()
    return city_en


def city_language(iata_code: str):
    """三字码 → (中文名, 英文名)

    中英文都用城市名（济南 / Jinan），
    只有一城多机场（PVG/SHA、NRT/HND…）才用机场名区分（上海浦东国际机场）。
    """
    if not iata_code:
        return "未知机场", "Unknown Airport"

    iata_code = iata_code.strip().upper()
    if iata_code in MULTI_AIRPORT_NAMES_EN:
        return MULTI_AIRPORT_NAMES_CN[iata_code], MULTI_AIRPORT_NAMES_EN[iata_code]

    try:
        airport = AirportData.query.with_entities(
            AirportData.city_name, AirportData.airport_name_cn,
            AirportData.city_name_en, AirportData.airport_name_en
        ).filter_by(airport_IATA=iata_code).first()

        if not airport:
            print(f"No airport data found for IATA code: {iata_code}")
            return "未知机场", "Unknown Airport"

        city_cn, airport_cn, city_en, airport_en = airport
        name_cn = _clean_city_name_cn(city_cn, airport_cn) or "未知机场"
        # 没有城市英文名时退回机场英文名
        name_en = _clean_city_name_en(city_en) or airport_en
        return name_cn, name_en
    except Exception as e:
        import traceback
        print(f"Error fetching airport data for {iata_code}: {e}\n{traceback.format_exc()}")
        return "未知机场", "Unknown Airport"

def request_schedule_data(flight_number):
    """获取航班时刻表数据"""
    try:
        # 标准化航班号
        flight_number = flight_number.replace(" ", "").upper()
        # 查询数据库
        # 简单缓存键 - 已禁用缓存以保证数据实时性
        # cache_key = f"schedule:{flight_number}"
        # cached = simple_cache.get(cache_key)
        # if cached is not None:
        #     return cached

        schedule = FlightSchedule.query.filter_by(flight_number=flight_number).first()
        
        if schedule:
            result = {
                'flight_number': schedule.flight_number,
                'airline_code': schedule.airline_code,
                'airline_num': schedule.airline_num,
                'schedule_city': schedule.schedule_city,
                'schedule_timing': schedule.schedule_timing
            }
            # simple_cache.set(cache_key, result, expire_minutes=5)
            return result
        return None
    except Exception as e:
        print(f"Error fetching schedule data for {flight_number}: {e}")
        return None

# ==================== 文本 → 航段 → 行程文案 的共用逻辑 ====================

# 订位系统的航段行长这样（行程转换真正认的格式）：
#   1. MU  568 S  05AUG SINPVG HK1  1635   2205  O*       E SA  1
# 用它区分用户粘进来的是「已解析好的航段」还是「网页原文」：
# 前者直接格式化，后者要先过一遍 parse_flights。
_SEGMENT_LINE_RE = re.compile(
    r'^\s*\d+\.\s+[A-Z0-9]{2}\s+\d{1,4}\s+\w\s+\d{2}[A-Z]{3}\s+[A-Z]{6}\s+\w{2,3}\d?\s+\d{3,4}'
)


def _looks_like_segments(text):
    """只要有一行是航段格式，就当整段文本是航段"""
    return any(_SEGMENT_LINE_RE.match(line) for line in (text or '').splitlines())


def _lookup_iata(name):
    """根据城市/机场名称查找IATA代码（手动输入格式用）"""
    from App_new.business.flight.models.models import AirportData

    # 去掉括号内容，如 "新加坡（樟宜机场）" → "新加坡" 和 "樟宜机场"
    clean_name = re.sub(r'[（(][^）)]*[）)]', '', name).strip()
    paren_content = re.search(r'[（(]([^）)]*)[）)]', name)

    # 搜索列表：先原名，再去括号名，再括号内容
    search_names = [name.strip()]
    if clean_name != name.strip():
        search_names.append(clean_name)
    if paren_content:
        search_names.append(paren_content.group(1).strip())

    for search_name in search_names:
        sn = search_name.upper()
        # 精确匹配城市名或机场名
        airport = AirportData.query.filter(
            db.or_(
                db.func.upper(AirportData.city_name) == sn,
                db.func.upper(AirportData.city_name_en) == sn,
                db.func.upper(AirportData.airport_name_cn) == sn,
                db.func.upper(AirportData.airport_name_en) == sn,
            )
        ).first()
        if airport:
            return airport.airport_IATA

        # 模糊匹配
        airport = AirportData.query.filter(
            db.or_(
                AirportData.city_name.ilike(f'%{search_name}%'),
                AirportData.city_name_en.ilike(f'%{search_name}%'),
                AirportData.airport_name_cn.ilike(f'%{search_name}%'),
                AirportData.airport_name_en.ilike(f'%{search_name}%'),
            )
        ).first()
        if airport:
            return airport.airport_IATA

        # 括号内容(多为城市名)之前，先拆机场名里的关键词逐个模糊匹配机场名：
        # "Kansai International (Osaka)" → "Kansai" 命中 KANSAIAPT=KIX；
        # 直接按城市 "Osaka" 查会落到 ITM/OSA，不准
        if search_name == clean_name and ' ' in clean_name:
            for word in clean_name.split():
                if len(word) < 4 or word.upper() in _GENERIC_AIRPORT_WORDS:
                    continue
                airport = AirportData.query.filter(
                    AirportData.airport_name_en.ilike(f'%{word}%')
                ).first()
                if airport:
                    return airport.airport_IATA

    return None


# 机场英文名里的通用词，拆词匹配时跳过
_GENERIC_AIRPORT_WORDS = {'INTERNATIONAL', 'INTL', 'INTL.', 'AIRPORT', 'APT', 'TERMINAL'}


def parse_text_to_segments(input_text):
    """把各来源的航班文本解析成航段格式（订位系统格式）

    :return: (segments, format_detected, warning)；识别不出格式时 segments 为 None
    """
    from App_new.utils.parse_flights import parse_flights, resolve_airport_codes, format_segments

    result = parse_flights(input_text)
    if not result['success']:
        return None, None, None

    warning = None

    # 手动输入格式里存的是城市/机场名，要先查成 IATA 代码
    if result['format_detected'] == '手动输入':
        resolve_airport_codes(result['flights'], _lookup_iata)
        result['segments'] = format_segments(result['flights'])

        unknown = []
        for f in result['flights']:
            if f['dep_code'] == '???':
                unknown.append(f.get('_original_dep', f['dep_code']))
            if f['arr_code'] == '???':
                unknown.append(f.get('_original_arr', f['arr_code']))
        if unknown:
            warning = f'以下城市/机场未找到IATA代码: {", ".join(set(unknown))}，显示为???'
    else:
        # 网页原文里三字码不一定都有（如 Trip.com/Skyscanner 到达机场只给
        # "Kansai International (Osaka)"），解析器给 ???，这里按机场名回查机场表
        unknown = []
        changed = False
        for f in result['flights']:
            for side in ('dep', 'arr'):
                name = f.get(f'{side}_airport_name')
                if f.get(f'{side}_code') == '???' and name:
                    code = _lookup_iata(name)
                    if code:
                        f[f'{side}_code'] = code
                        changed = True
                    else:
                        unknown.append(name)
        if changed:
            result['segments'] = format_segments(result['flights'])
        if unknown:
            warning = f'以下机场未找到IATA代码: {", ".join(set(unknown))}，显示为???'

    return result['segments'], result['format_detected'], warning


def convert_text_to_itinerary(input_text, language='chinese', luggage='', price='',
                              keep_blank_fare_luggage=False):
    """一步到位：网页原文 / 航段 → 行程文案

    原来必须先在「航班解析」标签解析成航段、再发到「机票行程转换」。
    这里把两步合一：不是航段格式就先自动解析成航段，再走同一套格式化，
    「航班解析」标签保留给需要看中间航段的场合。

    :return: (output_text, format_detected, warning)
    :raises ValueError: 文本识别不出任何航班
    """
    input_text = (input_text or '').strip()
    if not input_text:
        raise ValueError('请输入行程数据')

    segments = input_text
    detected = '航段格式'
    warning = None

    if not _looks_like_segments(input_text):
        segments, detected, warning = parse_text_to_segments(input_text)
        if not segments:
            raise ValueError(
                '未能识别航班信息格式。支持：订位系统航段格式，或 Trip.com、携程、'
                'Google Flights、酷航、新航、航空公司官网、手动输入的网页原文'
            )

    # format_flight_info 遇到认不出的行会静默跳过，只剩票价/行李。
    # 一步到位后用户看不到中间的航段，这里必须显式报错，否则只会得到一个空框。
    if not organize_text(segments):
        raise ValueError('识别到文本但解析不出航班明细，请检查内容，'
                         '或改用「航班解析」标签逐步排查')

    output_text = format_flight_info(
        city_language, texts=segments,
        language='EN' if (language or '').lower() == 'english' else 'CN',
        luggage=luggage, price=price,
        keep_blank_fare_luggage=keep_blank_fare_luggage
    )
    return output_text, detected, warning


@flights_itinerary.route('/booking_code', methods=['GET'])
@login_required
@staff_only
def booking_code():
    """订位代码页面"""
    return render_template('business/flight/flight_booking_code.html')

@flights_itinerary.route('/booking_code_simple', methods=['GET'])
@login_required
@staff_only
def booking_code_simple():
    """简化的订位代码页面"""
    return render_template('business/flight/flight_booking_code.html')

# 页面内三个工具标签：itinerary=机票行程转换 / parse=航班解析 / booking_code=订位代码生成
_CONVERSION_TABS = ('itinerary', 'parse', 'booking_code')

# 旧标签值兼容：原来这个标签叫 athina，存过书签的链接不能直接失效
_LEGACY_TABS = {'athina': 'booking_code'}


@flights_itinerary.route('/conversion', methods=['GET'])
@login_required
@staff_only
def conversion():
    """机票工具整合页面

    通过 ?tab= 参数区分当前激活的标签页，便于刷新/收藏/分享时保留标签状态。
    非法或缺省值一律回退到 itinerary（第一个标签）。
    """
    tab = request.args.get('tab', 'itinerary')
    tab = _LEGACY_TABS.get(tab, tab)
    if tab not in _CONVERSION_TABS:
        tab = 'itinerary'
    return render_template('business/flight/flight_itinerary_tools.html',
                           output_text="", active_tab=tab)

@flights_itinerary.route('/itinerary_conversion', methods=['GET', 'POST'])
@login_required
@staff_only
def itinerary_conversion():
    """行程转换功能

    输入既可以是订位系统的航段，也可以直接是 Trip.com/携程/Google Flights 等
    网页复制的原文 —— 不是航段就自动先解析成航段，不必再手动跑一趟「航班解析」。
    """
    if request.method == 'POST':
        is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        input_text = request.form.get('input_text', '')
        language = request.form.get('language', 'chinese')
        luggage = request.form.get('luggage', '')
        price = request.form.get('price', '')

        try:
            output_text, detected, warning = convert_text_to_itinerary(
                input_text, language=language, luggage=luggage, price=price)
        except ValueError as e:
            # 输入本身的问题（空、认不出格式），属于用户可改的，回 400
            if is_ajax:
                return jsonify({'error': str(e)}), 400
            flash(str(e), 'error')
            return render_template('flights/flight_conversion.html',
                                   input_text=input_text, output_text="")
        except Exception as e:
            error_msg = f'处理失败：{str(e)}'
            if is_ajax:
                return jsonify({'error': error_msg}), 500
            flash(error_msg, 'error')
            return render_template('flights/flight_conversion.html', output_text="")

        if is_ajax:
            return jsonify({
                'success': True,
                'output_text': output_text,
                'input_text': input_text,
                'language': language,
                'luggage': luggage,
                'price': price,
                'format_detected': detected,
                'warning': warning,
            })
        return render_template('flights/flight_conversion.html',
                               input_text=input_text,
                               output_text=output_text,
                               language=language,
                               luggage=luggage,
                               price=price)

    # GET请求返回行程转换页面
    return render_template('flights/flight_conversion.html', output_text="")

@flights_itinerary.route('/api/convert_itinerary', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def api_convert_itinerary():
    """机票行程转换（干净 JSON 版，供 Hermes/脚本调用）

    与 /itinerary_conversion 同一套格式化逻辑，但只收 JSON、只回 JSON，
    无需伪造 X-Requested-With 头。

    text 既可以是订位系统的航段，也可以是各订票网站复制的原文，
    不是航段会自动先解析成航段（与页面「机票行程转换」同一套逻辑）。

    请求体：
        {"text": "<行程文本或网页原文>", "language": "chinese|english",
         "luggage": "<行李，可选>", "price": "<价格，可选>"}
    返回：
        {"success": true, "output_text": "...", "language": "...",
         "format_detected": "...", "warning": null}
        {"success": false, "error": "..."}
    """
    data = request.get_json(silent=True) or {}
    input_text = (data.get('text') or '').strip()
    language = (data.get('language') or 'chinese').strip().lower()
    luggage = data.get('luggage') or ''
    price = data.get('price') or ''

    if not input_text:
        return jsonify({'success': False, 'error': '请提供行程文本 text'}), 400

    try:
        output_text, detected, warning = convert_text_to_itinerary(
            input_text, language=language, luggage=luggage, price=price)
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({'success': False, 'error': f'行程转换失败：{str(e)}'}), 500

    return jsonify({
        'success': True,
        'output_text': output_text,
        'language': language,
        'format_detected': detected,
        'warning': warning,
    })


@flights_itinerary.route('/generate_booking_code', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def generate_booking_code():
    """
    生成订位代码API
    """
    try:
        # 获取并验证请求数据
        data = request.get_json()

        if not data:
            return jsonify({'error': '未提供任何订单数据'}), 400

        itinerary = ""
        num = 1

        for entry in data:
            try:
                # 获取并验证航班信息
                flight_number = entry.get('flightNumber', '').strip().replace(" ", "").upper()
                flight_date = entry.get('flightDate', '').strip().replace(" ", "").upper()

                if not flight_number or not flight_date:
                    return jsonify({'error': f'订单条目 {num} 缺少航班号或日期'}), 400

                # 获取航班时刻表数据
                schedule_dic = request_schedule_data(flight_number)

                if not schedule_dic:
                    return jsonify({
                        'error': f'未找到航班号 {flight_number} 的时刻表数据。请先在航班时刻表中添加该航班信息。'
                    }), 404

                try:
                    # 生成预订代码
                    r = flight.generate_booking_code_text(num, schedule_dic, flight_date)

                    if r.startswith("An error occurred") or r.startswith("Database error"):
                        return jsonify({'error': r}), 500
                    itinerary += f"{r}\n"
                    num += 1
                except Exception as e:
                    return jsonify({
                        'error': f'生成航班 {flight_number} 的预订代码时出错：{str(e)}'
                    }), 500

            except Exception as e:
                return jsonify({
                    'error': f'处理航班信息时出错：{str(e)}'
                }), 500

        return jsonify({'itinerary': itinerary})

    except Exception as e:
        return jsonify({'error': str(e)}), 500


_OCR_IMAGE_MAX_BYTES = 10 * 1024 * 1024


class _ImageInputError(ValueError):
    """图片入参问题（缺图、格式不对、过大），返回 400"""


def _read_request_image():
    """从请求里取图片：multipart 文件字段 image，或 JSON image（base64，带不带 data: 前缀都行）

    :return: (PIL.Image, options dict)  options 为 language/luggage/price 等其余参数
    """
    import base64
    import io
    from PIL import Image, UnidentifiedImageError

    file = request.files.get('image')
    if file and file.filename:
        raw = file.read()
        options = request.form
    else:
        data = request.get_json(silent=True) or {}
        image_b64 = (data.get('image') or '').strip()
        if not image_b64:
            raise _ImageInputError('请提供图片：multipart 文件字段 image，或 JSON {"image": "<base64>"}')
        if ',' in image_b64 and image_b64.startswith('data:'):
            image_b64 = image_b64.split(',', 1)[1]
        try:
            raw = base64.b64decode(image_b64, validate=False)
        except Exception:
            raise _ImageInputError('image 不是有效的 base64')
        options = data

    if len(raw) > _OCR_IMAGE_MAX_BYTES:
        raise _ImageInputError(f'图片过大（{len(raw) // 1024} KB），请压缩到 10 MB 以内')
    try:
        img = Image.open(io.BytesIO(raw))
        img.load()
    except (UnidentifiedImageError, OSError):
        raise _ImageInputError('无法识别的图片格式，请用 PNG/JPG/WEBP')
    return img, options


def _ocr_to_segments(img):
    """OCR → 航段。返回 (result_dict, status)；失败时 result 里带 ocr_text 方便人工修改"""
    from App_new.utils.ocr_flight_extract import ocr_image

    ocr_text = ocr_image(img)
    if not ocr_text.strip():
        return {'success': False, 'error': '图片里没有识别到文字，请换一张更清晰的截图', 'ocr_text': ''}, 422

    segments, detected, warning = parse_text_to_segments(ocr_text)
    if not segments:
        return {'success': False,
                'error': '识别到文字，但认不出航班信息（ocr_text 为识别原文，可人工修改后调 convert_itinerary）',
                'ocr_text': ocr_text}, 422

    return {'success': True, 'segments': segments, 'format_detected': detected,
            'warning': warning, 'ocr_text': ocr_text}, 200


@flights_itinerary.route('/api/ocr_image', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def ocr_image_to_segments():
    """截图识别：图片 → OCR 文字 → 航段（订位系统格式）。页面「截图识别」用

    入参：multipart 文件 image，或 JSON {"image": "<base64 / data URL>"}
    返回：
        {"success": true, "segments": "...", "format_detected": "...", "warning": null, "ocr_text": "..."}
        {"success": false, "error": "...", "ocr_text": "..."}   ← 识别出文字但认不出航班时也带回原文，方便手改
    """
    try:
        img, _ = _read_request_image()
        result, status = _ocr_to_segments(img)
    except _ImageInputError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        current_app.logger.exception('截图识别失败')
        return jsonify({'success': False, 'error': f'图片识别失败：{str(e)}'}), 500
    return jsonify(result), status


@flights_itinerary.route('/api/image_to_itinerary', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def api_image_to_itinerary():
    """★一步到位（给 Hermes）：行程截图 → OCR → 航段 → 格式化中/英文行程单

    入参（二选一）：
        multipart：image=<文件>，可选表单字段 language/luggage/price
        JSON：{"image": "<base64 或 data URL>", "language": "chinese|english", "luggage": "", "price": ""}
    返回：
        200 {"success": true, "output_text": "...", "segments": "...", "format_detected": "...",
             "warning": null, "ocr_text": "...", "language": "chinese"}
        400 入参问题（缺图/非图片/过大）
        422 图片识别不出文字或航班（带 ocr_text 原文）
    """
    try:
        img, options = _read_request_image()
        result, status = _ocr_to_segments(img)
    except _ImageInputError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        current_app.logger.exception('截图转行程失败')
        return jsonify({'success': False, 'error': f'图片识别失败：{str(e)}'}), 500
    if not result['success']:
        return jsonify(result), status

    language = (options.get('language') or 'chinese').strip().lower()
    try:
        output_text, _, _ = convert_text_to_itinerary(
            result['segments'], language=language,
            luggage=options.get('luggage') or '', price=options.get('price') or '',
            keep_blank_fare_luggage=True)  # 截图里没有票价/行李，留空行给人手动补
    except ValueError as e:
        result.update(success=False, error=str(e))
        return jsonify(result), 422

    result.update(output_text=output_text, language=language)
    return jsonify(result)


@flights_itinerary.route('/parse_flights', methods=['POST'])
@csrf.exempt
@login_required
@staff_only
def parse_flights_api():
    """解析航班信息API - 支持 Trip.com / Ctrip / Google Flights / Scoot / 手动输入格式"""
    try:
        data = request.get_json()
        if not data:
            return jsonify({'error': '未提供数据'}), 400

        input_text = data.get('text', '')
        if not input_text.strip():
            return jsonify({'error': '请输入航班信息'}), 400

        segments, detected, warning = parse_text_to_segments(input_text)

        if not segments:
            return jsonify({
                'error': '未能识别航班信息格式。支持的格式：Trip.com、携程、Google Flights、酷航、航空公司官网（土耳其航空等）、手动输入'
            }), 400

        return jsonify({
            'success': True,
            'segments': segments,
            'format_detected': detected,
            'flight_count': len(segments.splitlines()),
            'warning': warning,
        })

    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': f'解析失败：{str(e)}'}), 500

