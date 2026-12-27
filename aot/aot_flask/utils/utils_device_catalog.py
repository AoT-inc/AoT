# -*- coding: utf-8 -*-
#
# utils_device_catalog.py - "장치 추가" 드롭다운의 그룹·검색 선택지 생성
#
"""input/output/function 페이지 상단 '추가' 드롭다운의 선택지를 만든다.

목록이 200개 가까이 되면서 세 가지 문제가 있었다.

1. 평면 나열이라 훑을 기준이 없다.
2. 옵션 문구가 모듈 메타데이터 원문(영문)이라, 한국어 등 다른 언어로는
   bootstrap-select 의 live search 가 아예 걸리지 않는다. AoT 는 22개 언어로
   출시되므로 검색창이 사실상 영어 사용자 전용이었다.
3. 제조사·이름·측정항목·라이브러리·인터페이스를 한 줄에 다 이어붙여 길다.

여기서 세 가지를 한꺼번에 처리한다.

- optgroup: 입력은 측정 대상, 출력은 움직이는 장치 종류, 함수는 종류로 묶는다.
- data-tokens: 번역된 측정명·제조사·인터페이스·모듈명을 검색 토큰으로 붙인다.
  bootstrap-select 는 text/subtext/tokens 셋을 모두 대문자 contains 로 훑으므로
  (static/js/aot/aot-selectpicker.js 의 검색 함수 참고) 토큰만 붙이면 어떤
  언어로도 검색이 걸린다.
- data-subtext: 라이브러리·측정항목처럼 부차적인 정보를 흐린 작은 글씨로 분리해
  주 문구가 눈에 먼저 들어오게 한다. (둘째 줄로 내리지 않는 이유: 행이 세로로
  길어지면 "메뉴가 너무 길다"는 원래 문제가 도로 커진다.)

주의 — 그룹 라벨과 측정명은 요청 언어로 번역되어야 하므로 공개 함수는 요청마다
호출해야 한다. 폼 클래스 본문(=import 시점)에서 부르면 첫 요청의 언어로 고정된다.
언어와 무관한 모듈 파싱 결과만 프로세스 수명 동안 캐시한다. 사용자가 커스텀 모듈을
설치하면 utils_settings 가 reload_frontend() 로 프론트엔드를 재기동하므로 캐시도
함께 버려진다.
"""

import logging

from flask_babel import lazy_gettext

from aot.aot_flask.utils.utils_general import generate_form_input_list
from aot.aot_flask.utils.utils_general import generate_form_output_list
from aot.config import PATH_INPUTS_GIS
from aot.config_devices_units import MEASUREMENTS
from aot.utils.inputs import parse_input_information
from aot.utils.outputs import parse_output_information

logger = logging.getLogger("aot.utils_device_catalog")


#: 입력 목적 그룹(칩 순서). 한 모듈은 여러 그룹에 속할 수 있다.
#:
#: 예전에는 "그룹 키를 하나라도 재면 그 그룹"이었다. 그러면 CO2 센서·날씨 서비스·
#: 토양 센서가 보정용으로 함께 재는 온도 때문에 '온도·습도'에 몰렸다(157개 중 77개).
#: 그래서 키를 둘로 나눈다.
#: - 특징 키: 그 장치를 사는 이유인 측정. 특징 키가 있으면 특징 키의 그룹만 단다.
#: - 곁들이 키(INPUT_COMPANION_KEYS): 온도·습도·기압처럼 다른 센서에 덤으로 붙는
#:   측정. 특징 키가 하나도 없을 때만 그룹을 단다(BME280 = 온도·습도 + 날씨·기압).
#: 규칙으로 안 되는 모듈은 INPUT_PURPOSE_BY_MODULE 에 직접 적는다.
PURPOSE_TEMP_HUM = lazy_gettext('Temperature & Humidity')
PURPOSE_AIR = lazy_gettext('Air Quality')
PURPOSE_LIGHT = lazy_gettext('Light')
PURPOSE_WEATHER = lazy_gettext('Weather')
PURPOSE_SOIL = lazy_gettext('Soil Moisture')
PURPOSE_WATER = lazy_gettext('Water Quality')
PURPOSE_FLOW = lazy_gettext('Flow')
PURPOSE_MOTION = lazy_gettext('Distance & Motion')
PURPOSE_POWER = lazy_gettext('Power & Energy')
PURPOSE_SIGNAL = lazy_gettext('Signal & Analog Input')
PURPOSE_SYSTEM = lazy_gettext('System Status')

INPUT_GROUPS = (
    (PURPOSE_TEMP_HUM, frozenset({
        'temperature',
        'humidity',
        'dewpoint',
        'vapor_pressure_deficit'})),
    (PURPOSE_AIR, frozenset({
        'co2',
        'voc',
        'o2',
        'methane',
        'resistance',          # BME680 의 가스 저항(VOC 지표)
        'particulate_matter_1_0',
        'particulate_matter_2_5',
        'particulate_matter_10_0'})),
    (PURPOSE_LIGHT, frozenset({
        'light',
        'uvi',
        'radiation',           # 일사량(Solar Radiation) — 대기질이 아니다
        'color_red',
        'color_green',
        'color_blue',
        'color_x',
        'color_y',
        'color_Y'})),
    (PURPOSE_WEATHER, frozenset({
        'precipitation',
        'rain',
        'evapotranspiration',
        'snowfall',
        'direction',
        'speed',
        'sky_condition',
        'visibility',
        'pressure',
        'altitude'})),
    (PURPOSE_SOIL, frozenset({
        'moisture',
        'volumetric_water_content',
        'electrical_conductivity_soil'})),
    (PURPOSE_WATER, frozenset({
        'ion_concentration',   # pH
        'electrical_conductivity',
        'dissolved_oxygen',
        'oxidation_reduction_potential',
        'salinity',
        'total_dissolved_solids',
        'specific_gravity'})),
    (PURPOSE_FLOW, frozenset({
        'volume',
        'rate_volume'})),
    (PURPOSE_MOTION, frozenset({
        'length',
        'acceleration',
        'acceleration_x',
        'acceleration_y',
        'acceleration_z',
        'angle',
        'latitude',
        'longitude',
        'revolutions',
        'magnetic_flux_density'})),
    (PURPOSE_POWER, frozenset({
        'electrical_potential',
        'electrical_current',
        'power',
        'power_apparent',
        'power_reactive',
        'power_factor',
        'energy'})),
    (PURPOSE_SIGNAL, frozenset({
        'adc',
        'frequency',
        'duty_cycle',
        'pulse_width',
        'edge',
        'gpio_state'})),
    (PURPOSE_SYSTEM, frozenset({
        'cpu_load_1m',
        'cpu_load_5m',
        'cpu_load_15m',
        'disk_space',
        'version',
        'boolean'})),
)

#: 다른 센서에 덤으로 붙는 측정. 특징 키가 없을 때만 그룹을 단다.
INPUT_COMPANION_KEYS = frozenset({
    'temperature',
    'humidity',
    'dewpoint',
    'vapor_pressure_deficit',
    'pressure',
    'altitude'})

#: 목적을 정하지 않는 측정(배터리 잔량·신호 세기·원시 값·지속 시간).
#: 어느 그룹에도, 여기에도 없는 측정 키가 생기면 시험이 실패한다.
INPUT_IGNORED_KEYS = frozenset({
    'battery',
    'rssi',
    'snr',
    'unitless',
    'duration_time'})

#: 규칙으로 맞게 나오지 않는 입력. 여기 적힌 목적이 규칙 결과를 대신한다.
INPUT_PURPOSE_BY_MODULE = {
    # 범용 ADC — 전압을 읽지만 쓰는 사람은 '아날로그 센서 연결'로 찾는다
    'ADS1015_CP': (PURPOSE_SIGNAL,),
    'ADS1115_CP': (PURPOSE_SIGNAL,),
    'ADS1256': (PURPOSE_SIGNAL,),
    'ADS1x15': (PURPOSE_SIGNAL,),
    'MCP3008': (PURPOSE_SIGNAL,),
    'MCP3008_circuitpython': (PURPOSE_SIGNAL,),
    'MCP3208': (PURPOSE_SIGNAL,),
    'MCP342x': (PURPOSE_SIGNAL,),
    # pH/EC 보드가 보정용 전압을 함께 낸다
    'ADS1256_ANALOG_PH_EC': (PURPOSE_WATER,),
    # 분광 센서 — 측정 키가 'adc' 라 규칙으로는 신호로 간다
    'AS7262': (PURPOSE_LIGHT,),
    # 'length' 는 근접·파장 값이지 거리 센서가 아니다
    'ATLAS_RGB': (PURPOSE_LIGHT,),
    'SI1145': (PURPOSE_LIGHT,),
    # 식물 센서 — EC 키가 수질용이지만 흙에 꽂는다
    'MIFLORA': (PURPOSE_SOIL, PURPOSE_LIGHT, PURPOSE_TEMP_HUM),
    # 여러 센서를 한 판에 얹은 것 — 곁들이 값도 주된 용도다
    'PI_SENSE_HAT': (PURPOSE_TEMP_HUM, PURPOSE_WEATHER, PURPOSE_MOTION),
    'RUUVITAG': (PURPOSE_TEMP_HUM, PURPOSE_MOTION),
    # 시스템 안의 온도·지속 시간
    'RPi': (PURPOSE_SYSTEM,),
    'AOT_RESOURCE_PRESSURE': (PURPOSE_SYSTEM,),
    'INPUT_System_Uptime': (PURPOSE_SYSTEM,),
    'input_spacer': (PURPOSE_SYSTEM,),
    # 측정값을 실행 때 정하지만 기상 센서다
    'sensecap_weather': (PURPOSE_WEATHER,),
}

#: 어느 그룹에도 걸리지 않는 입력. 시험이 이 경우를 막으므로 안전망일 뿐이다.
INPUT_GROUP_OTHER = lazy_gettext('System & Other')

#: AoT 가 직접 만든 모듈. 기존 폼도 이들을 목록 맨 앞에 두었는데 경계가 보이지
#: 않아 구분이 되지 않았다. 별도 그룹으로 올려 둔다.
GROUP_AOT = lazy_gettext('AoT Devices')

#: 출력 목적 = 무엇을 움직이나. 예전에는 output_types(신호 방식)로 나눠
#: '켜기/끄기'에 56개 중 38개가 몰렸다. 신호 방식은 카드 꼬리표로 옮겼다.
#: 모듈 정보에 장치 종류 칸이 없으므로 모듈별 표로 정한다. 표에 없는 출력이 생기면
#: 시험이 실패한다(사용자가 설치한 출력은 OUTPUT_GROUP_OTHER).
OUTPUT_KIND_RELAY = lazy_gettext('Relay & GPIO')
OUTPUT_KIND_PLUG = lazy_gettext('Smart Plug & Wi-Fi')
OUTPUT_KIND_LIGHT = lazy_gettext('Lighting')
OUTPUT_KIND_MOTOR = lazy_gettext('Pump, Motor & Valve')
OUTPUT_KIND_ANALOG = lazy_gettext('Analog Output (DAC)')
OUTPUT_KIND_REMOTE = lazy_gettext('Remote & Protocol')
OUTPUT_KIND_SCRIPT = lazy_gettext('Script & Virtual')

OUTPUT_GROUPS = (
    (OUTPUT_KIND_RELAY, frozenset({
        '52pi_4channel_Relay',
        'Grove_Multichannel_Relay',
        'MCP23017',
        'PCF8574',
        'PCF8575',
        'XL9535',
        'SEQUENT_HAT_8_RELAY',
        'SPARKFUN_RELAY_BOARDS_4',
        'wired',
        'output_on_off_pinctrl',
        'pwm',
        'pwm_rpi_gpio',
        'wireless_rpi_rf',
        'chirpstack_lt22222_relay'})),
    (OUTPUT_KIND_PLUG, frozenset({
        'output_kasa_plugs',
        'hs300',
        'hs300_0_4_2_alt_02',
        'kp303',
        'kp303_0_4_2_alt_02',
        'ecowitt_output',
        'MATTER_ON_OFF'})),
    (OUTPUT_KIND_LIGHT, frozenset({
        'output_kasa_rgb_bulbs',
        'output_neopixel_rgb',
        'output_neopixel_rgb_spi',
        'pwm_pca9685',
        'MATTER_LEVEL'})),
    (OUTPUT_KIND_MOTOR, frozenset({
        'atlas_ezo_pmp',
        'grove_i2c_motor_driver_v1_0',
        'grove_i2c_motor_driver_v1_3',
        'DC_MOTOR_L298N',
        'DC_MOTOR_L298N_2',
        'MCP23017_PUMP',
        'PCF8574_PUMP',
        'peristaltic_pump',
        'stepper_bipolar_generic',
        'stepper_uln2003',
        'MATTER_COVERING',
        'actuator_paired',
        'actuator_paired_bus'})),
    (OUTPUT_KIND_ANALOG, frozenset({
        'ds3502',
        'mcp4728',
        'OUTPUT_GP8XXX_IIC_DUAL_DAC_0_10_VDC'})),
    (OUTPUT_KIND_REMOTE, frozenset({
        'MQTT_PAHO',
        'MQTT_PAHO_MULTI',
        'MQTT_PAHO_PWM',
        'MQTT_PAHO_VALUE',
        'MODBUS_TCP_COIL',
        'chirpstack_downlink',
        'remote_output',
        'remote_output_pwm',
        'device_action'})),
    (OUTPUT_KIND_SCRIPT, frozenset({
        'python',
        'python_pwm',
        'command',
        'command_pwm',
        'virtual_on_off_multi',
        'virtual_on_off_single',
        'output_spacer'})),
)

OUTPUT_GROUP_OTHER = lazy_gettext('System & Other')

#: 출력 카드 꼬리표 = 신호 방식(output_types)
OUTPUT_TYPE_LABELS = (
    ('on_off', lazy_gettext('On/Off')),
    ('pwm', 'PWM'),
    ('value', lazy_gettext('Value')),
    ('volume', lazy_gettext('Volume')),
)

#: 함수 종류. 모듈 정보에 종류 칸이 없으므로 값별 표로 정한다. 표에 없는 함수는
#: 사용자가 설치한 것으로 보고 '사용자 함수'로 간다(시험이 기본 함수 누락을 잡는다).
FUNCTION_GROUP_CONTROL = lazy_gettext('Control')
FUNCTION_GROUP_TRIGGER = lazy_gettext('Triggers & Schedule')
FUNCTION_GROUP_CALC = lazy_gettext('Calculation')
FUNCTION_GROUP_DISPLAY = lazy_gettext('Display')
FUNCTION_GROUP_SYSTEM = lazy_gettext('Communication & System')
FUNCTION_GROUP_CUSTOM = lazy_gettext('Custom Functions')

FUNCTION_GROUPS = (
    # trigger_sequence 는 값만 trigger_ 로 시작할 뿐 트리거가 아니라 시퀀스다
    (FUNCTION_GROUP_CONTROL, frozenset({
        'function_actions',
        'conditional_conditional',
        'pid_pid',
        'pid_autotune',
        'trigger_sequence',
        'bang_bang',
        'bang_bang_on_off',
        'bang_bang_pwm',
        'REGULATE_PH_EC',
        'env_coordinator',
        'function_adafruit_neokey_01'})),
    (FUNCTION_GROUP_TRIGGER, frozenset({
        'trigger_edge',
        'trigger_camera_event',
        'trigger_output',
        'trigger_output_pwm',
        'trigger_timer_daily_time_point',
        'trigger_timer_daily_time_span',
        'trigger_timer_duration',
        'trigger_run_pwm_method',
        'trigger_sunrise_sunset'})),
    (FUNCTION_GROUP_CALC, frozenset({
        'AVG_LAST_MULTI',
        'AVG_PAST_SINGLE',
        'AoT_AVG_MULTI',
        'AoT_VPD',
        'DIFFERENCE',
        'EQUATION_MULTI',
        'EQUATION_SINGLE',
        'HUMIDITY_BULB',
        'REDUNDANCY',
        'STAT_LAST_MULTI',
        'STAT_PAST_SINGLE',
        'SUM_ACCUMULATE',
        'SUM_LAST_MULTI',
        'SUM_PAST_SINGLE',
        'VAP_PRESS_DEFICIT',
        'VERIFICATION'})),
    (FUNCTION_GROUP_DISPLAY, frozenset({
        'display_generic_lcd_16x2_i2c',
        'display_generic_lcd_20x4_i2c',
        'display_grove_lcd_16x2_i2c',
        'display_ssd1306_oled_128x32_i2c',
        'display_ssd1306_oled_128x32_i2c_2lines',
        'display_ssd1306_oled_128x32_spi',
        'display_ssd1306_oled_128x32_spi_2lines',
        'display_ssd1306_oled_128x64_i2c',
        'display_ssd1306_oled_128x64_i2c_4lines',
        'display_ssd1306_oled_128x64_spi',
        'display_ssd1306_oled_128x64_spi_4lines',
        'display_ssd1309_oled_128x64_i2c'})),
    (FUNCTION_GROUP_SYSTEM, frozenset({
        'BACKUP_REMOTE_RSYNC',
        'CAMERA_LIBCAMERA',
        'ext_context_collector',
        'lorawan_class_scheduler',
        'lorawan_mode_manager',
        'example_function_generic',
        'function_spacer'})),
)


def _as_list(value):
    """interfaces 처럼 리스트일 수도, 단일 문자열일 수도 있는 필드를 리스트로."""
    if not value:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _measurement_keys(info):
    """모듈의 measurements_dict 에서 측정 키를 순서대로 뽑는다."""
    keys = []
    for each_measure in (info.get('measurements_dict') or {}).values():
        if not isinstance(each_measure, dict):
            continue
        measurement = each_measure.get('measurement')
        if measurement and measurement not in keys:
            keys.append(measurement)
    return keys


def _measurement_labels(measure_keys):
    """측정 키를 요청 언어의 측정명으로 (MEASUREMENTS 의 이름이 이미 번역 대상)."""
    labels = []
    for each_key in measure_keys:
        if each_key not in MEASUREMENTS:
            continue
        label = str(MEASUREMENTS[each_key]['name'])
        if label not in labels:
            labels.append(label)
    return labels


def _tokens(*parts):
    """검색 토큰 문자열을 만든다.

    bootstrap-select 는 data-tokens 전체를 대문자 contains 로 훑기 때문에 단어를
    쪼갤 필요는 없지만, 중복을 걷어내면 문자열이 짧아져 옵션 200개분의 DOM 이
    가벼워진다.
    """
    tokens = []
    for each_part in parts:
        if not each_part:
            continue
        for token in str(each_part).replace('/', ' ').replace(',', ' ').split():
            token = token.strip('()[]:')
            if token and token not in tokens:
                tokens.append(token)
    return ' '.join(tokens)


def _add(groups, label, choice):
    """그룹 라벨(문자열)에 선택지 하나를 넣는다."""
    groups.setdefault(str(label), []).append(choice)


def _prune(groups):
    """비어 있는 그룹은 optgroup 을 만들지 않는다."""
    return {label: choices for label, choices in groups.items() if choices}


_input_catalog_cache = None


def _input_catalog():
    """언어와 무관한 입력 모듈 카탈로그. 프로세스 수명 동안 한 번만 만든다."""
    global _input_catalog_cache

    if _input_catalog_cache is not None:
        return _input_catalog_cache

    entries = []
    dict_inputs = parse_input_information()

    for each_input in generate_form_input_list(dict_inputs):
        info = dict_inputs[each_input]

        # GIS 입력은 이 드롭다운이 아니라 geo 페이지에서 추가한다
        if info.get('file_path', '').startswith(PATH_INPUTS_GIS):
            continue

        manufacturer = info.get('input_manufacturer') or ''
        entries.append({
            'module': each_input,
            'manufacturer': manufacturer,
            'is_aot': manufacturer == 'AoT',
            'name': info.get('input_name') or each_input,
            'measurements_name': info.get('measurements_name') or '',
            'library': info.get('input_library') or '',
            'interfaces': _as_list(info.get('interfaces')),
            'measure_keys': _measurement_keys(info)})

    _input_catalog_cache = entries
    return _input_catalog_cache


_output_catalog_cache = None


def _output_catalog():
    """언어와 무관한 출력 모듈 카탈로그. 프로세스 수명 동안 한 번만 만든다."""
    global _output_catalog_cache

    if _output_catalog_cache is not None:
        return _output_catalog_cache

    entries = []
    dict_outputs = parse_output_information()

    for each_output in generate_form_output_list(dict_outputs):
        info = dict_outputs[each_output]

        manufacturer = info.get('output_manufacturer') or ''
        entries.append({
            'module': each_output,
            'manufacturer': manufacturer,
            'is_aot': manufacturer == 'AoT',
            'name': info.get('output_name') or each_output,
            'library': info.get('output_library') or '',
            'interfaces': _as_list(info.get('interfaces')),
            'output_types': _as_list(info.get('output_types')),
            'measure_keys': _measurement_keys(info)})

    _output_catalog_cache = entries
    return _output_catalog_cache


def _input_group_label(entry):
    """숨긴 select 의 optgroup — 고르는 창의 첫 목적과 같게 둔다."""
    if entry['is_aot']:
        return GROUP_AOT
    return input_purposes(entry['measure_keys'], entry['module'])[0]


def _output_group_label(entry):
    if entry['is_aot']:
        return GROUP_AOT
    return output_purposes(entry['module'])[0]


def _ordered_groups(labels):
    """optgroup 출력 순서를 미리 잡아 둔 빈 dict."""
    return {str(label): [] for label in labels}


def input_add_choices():
    """input 페이지 '추가' 드롭다운의 그룹 choices.

    WTForms 3.1 의 그룹 choices 형식({그룹라벨: [(값, 라벨, render_kw)]})으로
    돌려주면 Select 위젯이 optgroup 과 옵션 속성까지 그려 준다.

    값 형식('<모듈>,<인터페이스>')은 기존과 완전히 같다. 서버 처리와 저장 형식은
    건드리지 않고 보이는 방식만 바꾼다.
    """
    groups = _ordered_groups(
        [GROUP_AOT] + [label for label, _ in INPUT_GROUPS]
        + [PURPOSE_GENERIC, INPUT_GROUP_OTHER])

    for entry in _input_catalog():
        group_label = _input_group_label(entry)

        if entry['manufacturer']:
            name = '{manuf}: {name}'.format(
                manuf=entry['manufacturer'], name=entry['name'])
        else:
            name = entry['name']

        measurement_labels = _measurement_labels(entry['measure_keys'])
        subtext = entry['measurements_name']
        if entry['library']:
            subtext = '{sub} ({lib})'.format(
                sub=subtext, lib=entry['library']) if subtext else entry['library']

        base_tokens = _tokens(
            entry['module'],
            entry['manufacturer'],
            entry['name'],
            entry['measurements_name'],
            entry['library'],
            ' '.join(measurement_labels),
            ' '.join(entry['measure_keys']))

        if entry['interfaces']:
            for each_interface in entry['interfaces']:
                _add(groups, group_label, (
                    '{mod},{int}'.format(mod=entry['module'], int=each_interface),
                    '{name} [{int}]'.format(name=name, int=each_interface),
                    {'data-subtext': subtext,
                     'data-tokens': _tokens(base_tokens, each_interface)}))
        else:
            _add(groups, group_label, (
                '{mod},'.format(mod=entry['module']),
                name,
                {'data-subtext': subtext,
                 'data-tokens': base_tokens}))

    return _prune(groups)


def output_add_choices():
    """output 페이지 '추가' 드롭다운의 그룹 choices. 값 형식은 기존과 동일하다."""
    groups = _ordered_groups(
        [GROUP_AOT] + [label for label, _ in OUTPUT_GROUPS] + [OUTPUT_GROUP_OTHER])

    for entry in _output_catalog():
        group_label = _output_group_label(entry)
        name = entry['name']
        subtext = entry['library']

        base_tokens = _tokens(
            entry['module'],
            entry['manufacturer'],
            entry['name'],
            entry['library'],
            ' '.join(_measurement_labels(entry['measure_keys'])),
            ' '.join(entry['measure_keys']),
            ' '.join(entry['output_types']))

        if entry['interfaces']:
            for each_interface in entry['interfaces']:
                _add(groups, group_label, (
                    '{mod},{int}'.format(mod=entry['module'], int=each_interface),
                    '{name} [{int}]'.format(name=name, int=each_interface),
                    {'data-subtext': subtext,
                     'data-tokens': _tokens(base_tokens, each_interface)}))
        else:
            _add(groups, group_label, (
                '{mod},'.format(mod=entry['module']),
                name,
                {'data-subtext': subtext,
                 'data-tokens': base_tokens}))

    # 그룹 안에서는 기존처럼 표시 이름 순
    for choices in groups.values():
        choices.sort(key=lambda choice: choice[1])

    return _prune(groups)


def function_add_groups(choices_functions_add, builtin_values):
    """function 페이지 '추가' 드롭다운을 그룹으로 묶어 템플릿에 넘길 구조.

    이 드롭다운만 WTForms 폼이 아니라 템플릿에서 직접 <select> 를 그리므로
    (function.html), dict 대신 렌더링하기 쉬운 리스트로 돌려준다.

    :param choices_functions_add: [{'value': ..., 'item': ...}] 기존 평면 목록
    :param builtin_values: 내장 함수 value 집합. 표(FUNCTION_GROUPS)에 없는 내장
        함수는 트리거로, 표에 없는 나머지는 사용자가 설치한 함수로 본다.
    """
    grouped = _ordered_groups(
        [label for label, _ in FUNCTION_GROUPS] + [FUNCTION_GROUP_CUSTOM])

    for each_choice in choices_functions_add:
        value = each_choice['value']
        group_label = function_kind(value, builtin_values)

        _add(grouped, group_label, {
            'value': value,
            'item': each_choice['item'],
            'tokens': _tokens(value, each_choice['item'])})

    return [{'label': label, 'options': options}
            for label, options in grouped.items() if options]


# ---------------------------------------------------------------------------
# 장치 고르는 창(aot-device-picker.js)에 넘길 데이터
# ---------------------------------------------------------------------------
#
# 드롭다운은 장치마다 그룹 하나만 줄 수 있고, 사용자가 실제로 아는 조건(무엇을
# 재는지, 어떻게 연결하는지, 키가 있는지)으로는 거를 수 없었다. 고르는 창은
# 장치마다 분류(facet) 여러 축에 값 여러 개를 달고, 창이 축마다 칩을 그린다.
#
# 저장 값은 손대지 않는다. 각 항목의 choices 값은 페이지에 숨겨 둔 기존 <select>
# 의 option value 와 정확히 같고, 창은 그 select 에 값을 넣고 기존 [추가] 단추를
# 누를 뿐이다. 모듈의 'interfaces' 값도 고치지 않는다 — 그 값이 저장되는 추가 값
# ('<모듈>,<인터페이스>')의 일부이고, 추가 뒤 설정 칸(I2C 주소 등)을 정한다.
# 그래서 화면에 보일 연결 방식은 아래 표로 따로 옮긴다.

#: 연결 방식 축. (키, 화면 이름). 고유명사라 번역하지 않는 것은 문자열 그대로.
CONN_LABELS = (
    ('i2c', 'I2C'),
    ('spi', 'SPI'),
    ('serial', 'UART'),
    ('usb', 'USB'),
    ('gpio', 'GPIO'),
    ('onewire', '1-Wire'),
    ('bluetooth', 'Bluetooth'),
    ('lorawan', 'LoRaWAN'),
    ('mqtt', 'MQTT'),
    ('network', lazy_gettext('Network')),
    ('board', 'HAT'),
    ('system', lazy_gettext('System')),
)

#: 모듈의 원래 interfaces 값 → 연결 방식 키. 여기 없는 값이 생기면
#: test_device_catalog_picker 가 실패한다(조용히 '기타'로 빠지지 않게).
INTERFACE_TO_CONN = {
    'I2C': 'i2c',
    'SPI': 'spi',
    'UART': 'serial',
    'FTDI': 'usb',
    'GPIO': 'gpio',
    'GROVE': 'gpio',
    '1WIRE': 'onewire',
    'BT': 'bluetooth',
    'IP': 'network',
    'HTTP': 'network',
    'API': 'network',
    'RPi': 'system',
    'AoT': 'system',
    'PYTHON': 'system',
    'SHELL': 'system',
}

#: interfaces 값이 없거나, 값('AoT' 등)이 사용자가 아는 연결 방식을 말하지 않는
#: 모듈. 여기 적힌 것은 interfaces 에서 옮긴 값을 대신한다.
INPUT_CONN_BY_MODULE = {
    # LoRaWAN 네트워크 서버를 거쳐 받는 것
    'TTN_DATA_STORAGE': ('lorawan',),
    'TTN_DATA_STORAGE_TTN_V3': ('lorawan',),
    'TTN_DATA_STORAGE_TTN_V3_JMESPATH': ('lorawan',),
    'chirpstack_mqtt_jmespath': ('lorawan',),
    'chirpstack_rest_jmespath': ('lorawan',),
    'chirpstack_rak3172_valve_hb': ('lorawan',),
    # MQTT 구독
    'MQTT_PAHO': ('mqtt',),
    'MQTT_PAHO_JSON': ('mqtt',),
    'ecowitt_MQTT': ('mqtt',),
    # 인터넷 서비스·같은 망의 기기
    'KMA_forecast': ('network',),
    'KMA_weather_500': ('network',),
    'KMA_weather_stn': ('network',),
    'OPENWEATHERMAP_CALL_ONECALL': ('network',),
    'OPENWEATHERMAP_CALL_WEATHER': ('network',),
    'OPEN_METEO_DAILY_FORECAST': ('network',),
    'OPEN_METEO_FORECAST': ('network',),
    'OPEN_METEO_HOURLY_FORECAST': ('network',),
    'NASA_POWER_DAILY': ('network',),
    'SATELLITE_ANALYSIS': ('network',),
    'ecowitt_soil_sensor': ('network',),
    'ecowitt_temp_and_humidity_sensor': ('network',),
    'ecowitt_weather': ('network',),
    'sensecap_weather': ('network',),
    'TH16_10': ('network',),
    'TH16_10_DS18B20': ('network',),
    'TH16_10_Generic': ('network',),
    'REMOTE_AOT': ('network',),
    'SERVER_PING': ('network',),
    'SERVER_PORT_OPEN': ('network',),
    # 라즈베리 파이 위에 얹는 확장 보드
    'input_rpi_power_monitor': ('board',),
    'input_rpi_power_monitor_2': ('board',),
    # AoT·운영체제 안의 값
    'AOT_OUTPUT_STATE': ('system',),
    'AOT_RAM': ('system',),
    'AOT_RESOURCE_PRESSURE': ('system',),
    'AOT_VERSION': ('system',),
    'INPUT_System_Uptime': ('system',),
    'RPiCPULoad': ('system',),
    'RPiFreeSpace': ('system',),
    'TEST_SAVE_VALUE': ('system',),
    'input_spacer': ('system',),
}

OUTPUT_CONN_BY_MODULE = {
    'MQTT_PAHO': ('mqtt',),
    'MQTT_PAHO_MULTI': ('mqtt',),
    'MQTT_PAHO_PWM': ('mqtt',),
    'MQTT_PAHO_VALUE': ('mqtt',),
    'chirpstack_downlink': ('lorawan',),
    'chirpstack_lt22222_relay': ('lorawan',),
    'command': ('system',),
    'output_spacer': ('system',),
    'virtual_on_off_multi': ('system',),
    'virtual_on_off_single': ('system',),
    'device_action': ('system',),
    'actuator_paired': ('system',),
    'actuator_paired_bus': ('system',),
}

#: 잴 값을 사용자가 정하는 범용 입력(MQTT·Modbus·LoRaWAN·코드 등)의 목적.
#: 측정 대상으로 분류할 수 없으므로 연결 방식 축으로 찾게 된다.
PURPOSE_GENERIC = lazy_gettext('General Purpose (Configurable)')

#: GIS 레이어 역할 축
GIS_ROLE_LABELS = (
    ('base', lazy_gettext('Base Map')),
    ('overlay', lazy_gettext('Overlay')),
    ('terrain', lazy_gettext('Terrain')),
)

#: GIS 키 축. 모듈의 requires_key 는 지도 로더가 키 조회에 쓰는 값이라
#: (aot-map-loader.js) 의미를 바꾸지 않고, 키 칸의 required 로 따로 판정한다.
GIS_KEY_LABELS = (
    ('required', lazy_gettext('Required')),
    ('optional', lazy_gettext('Optional')),
    ('none', lazy_gettext('None')),
)

#: GIS 키 칸으로 보는 custom_options id
GIS_KEY_OPTION_IDS = frozenset({'api_key', 'client_id', 'consumer_key'})

#: 국가 값 'GL' = 전 세계. 나머지는 ISO 3166 두 글자.
GIS_COUNTRY_WORLD = 'GL'

#: 제조사 축은 모듈이 이만큼 이상인 제조사만 칩으로 보인다(나머지는 검색).
MAKER_MIN_COUNT = 3


def module_conns(module, interfaces, by_module):
    """모듈 하나의 연결 방식 키 목록. 표에 없는 원래 값은 버린다(시험이 잡는다)."""
    if module in by_module:
        return list(by_module[module])
    conns = []
    for each_interface in interfaces:
        conn = INTERFACE_TO_CONN.get(each_interface)
        if conn and conn not in conns:
            conns.append(conn)
    return conns


def input_purposes(measure_keys, module=None):
    """입력 하나의 목적 라벨 목록(여러 개일 수 있다). 규칙은 INPUT_GROUPS 주석."""
    if module in INPUT_PURPOSE_BY_MODULE:
        return [str(label) for label in INPUT_PURPOSE_BY_MODULE[module]]
    if not measure_keys:
        return [str(PURPOSE_GENERIC)]
    keys = set(measure_keys) - INPUT_IGNORED_KEYS
    distinctive = keys - INPUT_COMPANION_KEYS
    if distinctive:
        keys = distinctive
    labels = [str(label) for label, group_keys in INPUT_GROUPS if keys & group_keys]
    return labels or [str(INPUT_GROUP_OTHER)]


def output_purposes(module):
    """출력 하나의 목적(무엇을 움직이나). 표에 없는 출력은 '기타'."""
    labels = [str(label) for label, modules in OUTPUT_GROUPS if module in modules]
    return labels or [str(OUTPUT_GROUP_OTHER)]


def output_signal_badges(output_types):
    """출력 카드 꼬리표 — 신호 방식."""
    types = set(output_types)
    return [str(label) for key, label in OUTPUT_TYPE_LABELS if key in types]


def function_kind(value, builtin_values=()):
    """함수 하나의 종류 라벨."""
    for label, values in FUNCTION_GROUPS:
        if value in values:
            return label
    if value in builtin_values:
        return FUNCTION_GROUP_TRIGGER
    return FUNCTION_GROUP_CUSTOM


def gis_key_status(info):
    """'required' | 'optional' | 'none' — 키 칸이 있는지, 필수인지로 판정."""
    key_ids = set(GIS_KEY_OPTION_IDS)
    if info.get('key_field'):
        key_ids.add(info['key_field'])
    for each_option in info.get('custom_options') or []:
        if not isinstance(each_option, dict) or each_option.get('id') not in key_ids:
            continue
        return 'required' if each_option.get('required') else 'optional'
    return 'none'


def _ui_labels(title):
    return {
        'title': str(title),
        'search': str(lazy_gettext('Search')),
        'all': str(lazy_gettext('All')),
        'add': str(lazy_gettext('Add')),
        'cancel': str(lazy_gettext('Cancel')),
        'empty': str(lazy_gettext('No results')),
        'connection': str(lazy_gettext('Connection')),
    }


def _setup_data(kind):
    """고르는 창의 설치 흐름(준비 상태·[설치 후 추가]) — input·output 만.
    주소 자리 `__M__` 은 JS 가 모듈 키로 바꾼다."""
    from flask import url_for
    from werkzeug.routing import BuildError
    try:
        urls = {
            'readiness': url_for('routes_admin.admin_device_setup_readiness', kind=kind),
            'install': url_for('routes_admin.admin_device_setup_install', kind=kind, module='__M__'),
            'status': url_for('routes_admin.admin_device_setup_status', kind=kind, module='__M__'),
            'page': url_for('routes_admin.admin_dependencies', device='__M__'),
        }
    except BuildError:          # 관리 경로가 없는 앱(시험) — 창은 예전처럼 고르기만 한다
        return None
    return dict(urls, **{
        'l': {
            'needs': str(lazy_gettext('Needs install')),
            'missing': str(lazy_gettext('Needs these packages')),
            'note': str(lazy_gettext('Installing takes a few minutes. The daemon and the web '
                                     'page restart when it finishes, then the device is added.')),
            'install_add': str(lazy_gettext('Install and add')),
            'installing': str(lazy_gettext('Installing…')),
            'busy': str(lazy_gettext('Another install is running. Try again when it finishes.')),
            'failed': str(lazy_gettext('The packages could not be installed.')),
            'log': str(lazy_gettext('See the install log')),
            'no_perm': str(lazy_gettext('Installing packages needs the Edit Controllers permission.')),
        },
    })


def _facet(key, label, values):
    """values: [(값 키, 화면 이름)]. 항목이 하나도 안 걸리는 값은 창이 숨긴다."""
    return {'k': key, 'l': str(label),
            'v': [{'k': str(k), 'l': str(l)} for k, l in values]}


def _maker_values(entries):
    counts = {}
    for entry in entries:
        maker = entry['manufacturer']
        if maker and not entry['is_aot']:
            counts[maker] = counts.get(maker, 0) + 1
    makers = sorted((m for m, c in counts.items() if c >= MAKER_MIN_COUNT),
                    key=lambda m: (-counts[m], m.lower()))
    values = [('AoT', str(GROUP_AOT))] if any(e['is_aot'] for e in entries) else []
    return values + [(m, m) for m in makers]


def _conn_label_map():
    return {key: str(label) for key, label in CONN_LABELS}


def _choice_label(raw_interface, conn_labels):
    """카드 안 연결 방식 칩 글자. 원래 값과 화면 이름이 다르면 둘 다."""
    conn = INTERFACE_TO_CONN.get(raw_interface)
    label = conn_labels.get(conn) if conn else None
    if not label or label == raw_interface:
        return raw_interface
    return '{label} ({raw})'.format(label=label, raw=raw_interface)


def _mark_same_names(items, libraries):
    """이름·제조사가 같은 카드(예: 라이브러리만 다른 SCD30 두 개)는 제조사 줄에
    라이브러리를 붙여 구별되게 한다. 같지 않은 카드는 짧게 둔다."""
    seen = {}
    for idx, item in enumerate(items):
        seen.setdefault((item['n'], item['m']), []).append(idx)
    for same in seen.values():
        if len(same) < 2:
            continue
        for idx in same:
            if libraries[idx]:
                items[idx]['m'] = ' · '.join(x for x in (items[idx]['m'], libraries[idx]) if x)


def input_picker_data():
    """input 페이지 고르는 창 데이터. 요청 언어로 번역되므로 요청마다 부른다."""
    entries = _input_catalog()
    conn_labels = _conn_label_map()
    items = []
    libraries = []

    for entry in entries:
        measurement_labels = _measurement_labels(entry['measure_keys'])
        maker = 'AoT' if entry['is_aot'] else entry['manufacturer']
        if entry['interfaces']:
            choices = [{'v': '{mod},{int}'.format(mod=entry['module'], int=each),
                        'l': _choice_label(each, conn_labels)}
                       for each in entry['interfaces']]
        else:
            choices = [{'v': '{mod},'.format(mod=entry['module']), 'l': ''}]
        items.append({
            'n': entry['name'],
            'm': entry['manufacturer'],
            's': ', '.join(measurement_labels) or entry['measurements_name'],
            't': _tokens(entry['module'], entry['manufacturer'], entry['name'],
                         entry['measurements_name'], entry['library'],
                         ' '.join(measurement_labels), ' '.join(entry['measure_keys']),
                         ' '.join(entry['interfaces'])),
            'f': {'purpose': input_purposes(entry['measure_keys'], entry['module']),
                  'conn': module_conns(entry['module'], entry['interfaces'],
                                       INPUT_CONN_BY_MODULE),
                  'maker': [maker] if maker else []},
            'c': choices})
        libraries.append(entry['library'])

    _mark_same_names(items, libraries)
    items.sort(key=lambda i: (i['n'].lower(), i['m'].lower()))
    purposes = ([(str(label), label) for label, _ in INPUT_GROUPS]
                + [(str(PURPOSE_GENERIC), PURPOSE_GENERIC),
                   (str(INPUT_GROUP_OTHER), INPUT_GROUP_OTHER)])
    return {
        'ui': _ui_labels(str(lazy_gettext('Input')) + ': ' + str(lazy_gettext('Select'))),
        'facets': [_facet('purpose', lazy_gettext('Purpose'), purposes),
                   _facet('conn', lazy_gettext('Connection'), CONN_LABELS),
                   _facet('maker', lazy_gettext('Manufacturer'), _maker_values(entries))],
        'items': items,
        'setup': _setup_data('input')}


def output_picker_data():
    """output 페이지 고르는 창 데이터."""
    entries = _output_catalog()
    conn_labels = _conn_label_map()
    items = []
    libraries = []

    for entry in entries:
        maker = 'AoT' if entry['is_aot'] else entry['manufacturer']
        if entry['interfaces']:
            choices = [{'v': '{mod},{int}'.format(mod=entry['module'], int=each),
                        'l': _choice_label(each, conn_labels)}
                       for each in entry['interfaces']]
        else:
            choices = [{'v': '{mod},'.format(mod=entry['module']), 'l': ''}]
        items.append({
            'n': entry['name'],
            'm': entry['manufacturer'] if entry['manufacturer'] != 'None' else '',
            's': entry['library'],
            't': _tokens(entry['module'], entry['manufacturer'], entry['name'],
                         entry['library'], ' '.join(entry['output_types']),
                         ' '.join(_measurement_labels(entry['measure_keys'])),
                         ' '.join(entry['interfaces'])),
            'f': {'purpose': output_purposes(entry['module']),
                  'conn': module_conns(entry['module'], entry['interfaces'],
                                       OUTPUT_CONN_BY_MODULE),
                  'maker': [maker] if maker and maker != 'None' else []},
            'b': output_signal_badges(entry['output_types']),
            'c': choices})
        libraries.append(entry['library'])

    _mark_same_names(items, libraries)
    items.sort(key=lambda i: (i['n'].lower(), i['m'].lower()))
    purposes = ([(str(label), label) for label, _ in OUTPUT_GROUPS]
                + [(str(OUTPUT_GROUP_OTHER), OUTPUT_GROUP_OTHER)])
    maker_entries = [e for e in entries if e['manufacturer'] != 'None']
    return {
        'ui': _ui_labels(str(lazy_gettext('Output')) + ': ' + str(lazy_gettext('Select'))),
        'facets': [_facet('purpose', lazy_gettext('Purpose'), purposes),
                   _facet('conn', lazy_gettext('Connection'), CONN_LABELS),
                   _facet('maker', lazy_gettext('Manufacturer'),
                          _maker_values(maker_entries))],
        'items': items,
        'setup': _setup_data('output')}


def function_picker_data(groups):
    """function 페이지 고르는 창 데이터. groups 는 function_add_groups() 결과."""
    items = []
    for each_group in groups:
        for each_option in each_group['options']:
            items.append({
                'n': str(each_option['item']),
                'm': '',
                's': '',
                't': each_option['tokens'],
                'f': {'kind': [str(each_group['label'])]},
                'c': [{'v': each_option['value'], 'l': ''}]})
    items.sort(key=lambda i: i['n'].lower())
    kinds = [(str(g['label']), g['label']) for g in groups]
    return {
        'ui': _ui_labels(str(lazy_gettext('Function')) + ': ' + str(lazy_gettext('Select'))),
        'facets': [_facet('kind', lazy_gettext('Kind'), kinds)],
        'items': items}


def _country_label(code, territories):
    if code == GIS_COUNTRY_WORLD:
        return territories.get('001', code)
    return territories.get(code, code)


def gis_picker_data(dict_inputs=None):
    """geo/layer 페이지 고르는 창 데이터. 값은 GISInputAdd 의 선택지와 같은 규칙
    (모듈 키가 'gis_' 로 시작)으로 고른다."""
    from flask_babel import get_locale
    try:
        territories = get_locale().territories
    except Exception:  # 요청 밖 등 — 코드 그대로 보인다
        territories = {}

    if dict_inputs is None:
        dict_inputs = parse_input_information()

    items = []
    countries = []
    for key, info in dict_inputs.items():
        if not key.startswith('gis_'):
            continue
        country_codes = list(info.get('country') or [])
        for code in country_codes:
            if code not in countries:
                countries.append(code)
        name = info.get('input_name', key)
        # 이름 앞의 국가 접두사("KR: ")는 지역 칩이 대신하므로 카드에서는 뗀다
        if country_codes and name.startswith('{}: '.format(country_codes[0])):
            name = name[len(country_codes[0]) + 2:]
        key_status = gis_key_status(info)
        items.append({
            'n': name,
            'm': str(info.get('input_manufacturer') or ''),
            's': str(info.get('message') or ''),
            't': _tokens(key, name, info.get('input_manufacturer'),
                         ' '.join(country_codes),
                         ' '.join(_country_label(c, territories) for c in country_codes)),
            'f': {'role': [info.get('layer_role') or 'base'],
                  'region': country_codes,
                  'key': [key_status]},
            'b': [] if key_status == 'none' else [
                '{} · {}'.format(str(lazy_gettext('API Key')),
                                 dict(GIS_KEY_LABELS)[key_status])],
            'c': [{'v': key, 'l': ''}]})

    items.sort(key=lambda i: i['n'].lower())
    countries.sort(key=lambda c: (c != GIS_COUNTRY_WORLD, c))
    return {
        'ui': _ui_labels(lazy_gettext('Select GIS Service')),
        'facets': [_facet('role', lazy_gettext('Role'), GIS_ROLE_LABELS),
                   _facet('region', lazy_gettext('Region'),
                          [(c, _country_label(c, territories)) for c in countries]),
                   _facet('key', lazy_gettext('API Key'), GIS_KEY_LABELS)],
        'items': items}
