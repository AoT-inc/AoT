# -*- coding: utf-8 -*-
"""장치 추가 '고르는 창' 데이터(utils_device_catalog.*_picker_data) 시험.

분류 표는 사람이 관리하므로 낡는다. 새 모듈이 들어왔는데 표에 없으면
조용히 '기타'로 빠지는 대신 여기서 실패하게 한다.
- 연결 방식: 모듈의 원래 interfaces 값이 표(INTERFACE_TO_CONN)에 없거나,
  연결 방식이 하나도 안 나오는 모듈
- 목적: 측정 키가 어느 목적 그룹에도, SYSTEM_MEASUREMENTS 에도 없는 것
- GIS: 국가(ISO 3166 두 글자 또는 GL)·역할·키 칸 판정
그리고 창이 고른 값은 숨긴 기존 <select> 의 option 과 정확히 같아야 한다
(창은 그 select 에 값을 넣고 기존 [추가] 단추를 누를 뿐이다).
"""
import pytest
from babel import Locale
from flask import Flask
from flask_babel import Babel

from aot.aot_flask.utils import utils_device_catalog as cat
from aot.config import PATH_INPUTS_GIS
from aot.utils.inputs import parse_input_information
from aot.utils.outputs import parse_output_information


@pytest.fixture(scope='module')
def ctx():
    app = Flask(__name__)
    Babel(app)
    with app.test_request_context('/'):
        yield


@pytest.fixture(scope='module')
def dict_inputs():
    return parse_input_information()


@pytest.fixture(scope='module')
def dict_outputs():
    return parse_output_information()


def _plain_inputs(dict_inputs):
    return {k: v for k, v in dict_inputs.items()
            if not v.get('file_path', '').startswith(PATH_INPUTS_GIS)}


def _gis_inputs(dict_inputs):
    return {k: v for k, v in dict_inputs.items() if k.startswith('gis_')}


def _ifaces(info):
    return cat._as_list(info.get('interfaces'))


def _flat_select_values(groups):
    return sorted(choice[0] for choices in groups.values() for choice in choices)


def _item_values(data):
    return sorted(c['v'] for item in data['items'] for c in item['c'])


# --- 연결 방식 -------------------------------------------------------------

def test_every_raw_interface_is_mapped(dict_inputs, dict_outputs):
    raw = set()
    for info in list(_plain_inputs(dict_inputs).values()) + list(dict_outputs.values()):
        raw.update(_ifaces(info))
    missing = sorted(raw - set(cat.INTERFACE_TO_CONN))
    assert not missing, '연결 방식 표(INTERFACE_TO_CONN)에 없는 interfaces 값: %s' % missing


def test_mapped_conn_keys_exist():
    keys = {k for k, _ in cat.CONN_LABELS}
    used = set(cat.INTERFACE_TO_CONN.values())
    for table in (cat.INPUT_CONN_BY_MODULE, cat.OUTPUT_CONN_BY_MODULE):
        for conns in table.values():
            used.update(conns)
    assert used <= keys, sorted(used - keys)


def test_every_input_has_a_connection(dict_inputs):
    none = [k for k, v in _plain_inputs(dict_inputs).items()
            if not cat.module_conns(k, _ifaces(v), cat.INPUT_CONN_BY_MODULE)]
    assert not none, '연결 방식이 없는 입력(INPUT_CONN_BY_MODULE 에 추가): %s' % none


def test_every_output_has_a_connection(dict_outputs):
    none = [k for k, v in dict_outputs.items()
            if not cat.module_conns(k, _ifaces(v), cat.OUTPUT_CONN_BY_MODULE)]
    assert not none, '연결 방식이 없는 출력(OUTPUT_CONN_BY_MODULE 에 추가): %s' % none


def test_module_tables_have_no_stale_names(dict_inputs, dict_outputs):
    assert not sorted(set(cat.INPUT_CONN_BY_MODULE) - set(dict_inputs))
    assert not sorted(set(cat.OUTPUT_CONN_BY_MODULE) - set(dict_outputs))


# --- 목적 ------------------------------------------------------------------

def test_every_measurement_has_a_purpose_or_is_ignored(dict_inputs):
    grouped = set().union(*[keys for _, keys in cat.INPUT_GROUPS])
    stray = {}
    for module, info in _plain_inputs(dict_inputs).items():
        for key in cat._measurement_keys(info):
            if key not in grouped and key not in cat.INPUT_IGNORED_KEYS:
                stray.setdefault(key, []).append(module)
    assert not stray, ('목적 그룹(INPUT_GROUPS)에도 INPUT_IGNORED_KEYS 에도 없는 측정: %s'
                       % stray)


def test_measurement_keys_are_in_one_group():
    seen = {}
    for label, keys in cat.INPUT_GROUPS:
        for key in keys:
            assert key not in seen, (key, seen.get(key), str(label))
            seen[key] = str(label)
    assert not (cat.INPUT_IGNORED_KEYS & set(seen))
    assert cat.INPUT_COMPANION_KEYS <= set(seen)


def test_every_input_lands_in_a_real_purpose(ctx, dict_inputs):
    """'기타'는 안전망일 뿐 — 기본 모듈이 거기로 빠지면 표를 고친다."""
    other = [k for k, v in _plain_inputs(dict_inputs).items()
             if cat.input_purposes(cat._measurement_keys(v), k) == [str(cat.INPUT_GROUP_OTHER)]]
    assert not other, other


def test_input_purpose_table_has_no_stale_names(dict_inputs):
    assert not sorted(set(cat.INPUT_PURPOSE_BY_MODULE) - set(_plain_inputs(dict_inputs)))


def test_companion_temperature_does_not_add_purpose(ctx):
    # CO2 센서가 보정용 온도 때문에 '온도·습도'에 들어가지 않는다
    assert cat.input_purposes(['co2', 'temperature', 'humidity']) == [str(cat.PURPOSE_AIR)]
    # 날씨 서비스는 날씨에만
    assert cat.input_purposes(['temperature', 'humidity', 'rain', 'speed']) == [
        str(cat.PURPOSE_WEATHER)]
    # 곁들이 값뿐이면 그 그룹들
    assert cat.input_purposes(['temperature', 'humidity', 'pressure', 'altitude']) == [
        str(cat.PURPOSE_TEMP_HUM), str(cat.PURPOSE_WEATHER)]
    assert cat.input_purposes(['temperature', 'battery']) == [str(cat.PURPOSE_TEMP_HUM)]


@pytest.mark.parametrize('module, expected', [
    ('SCD30', ['PURPOSE_AIR']),
    ('BME280', ['PURPOSE_TEMP_HUM', 'PURPOSE_WEATHER']),
    ('BME680', ['PURPOSE_AIR']),
    ('ecowitt_weather', ['PURPOSE_LIGHT', 'PURPOSE_WEATHER']),   # 일사량은 빛
    ('KMA_weather_500', ['PURPOSE_WEATHER']),                   # 시정은 날씨
    ('ADS1115_CP', ['PURPOSE_SIGNAL']),
    ('ATLAS_PH', ['PURPOSE_WATER']),
    ('CHIRP', ['PURPOSE_LIGHT', 'PURPOSE_SOIL']),
    ('ATLAS_FLOW', ['PURPOSE_FLOW']),
    ('VL53L0X', ['PURPOSE_MOTION']),
    ('INPUT_System_Uptime', ['PURPOSE_SYSTEM']),
    ('RPi', ['PURPOSE_SYSTEM']),
    ('MQTT_PAHO', ['PURPOSE_GENERIC']),
])
def test_input_purpose_examples(ctx, dict_inputs, module, expected):
    info = dict_inputs[module]
    assert cat.input_purposes(cat._measurement_keys(info), module) == [
        str(getattr(cat, name)) for name in expected]


def test_configurable_inputs_are_general_purpose(ctx):
    assert cat.input_purposes([]) == [str(cat.PURPOSE_GENERIC)]


def test_rain_is_weather(ctx):
    assert cat.input_purposes(['rain']) == [str(cat.PURPOSE_WEATHER)]
    assert cat.input_purposes(['evapotranspiration']) == [str(cat.PURPOSE_WEATHER)]


def test_every_output_has_a_kind(ctx, dict_outputs):
    other = [k for k in dict_outputs
             if cat.output_purposes(k) == [str(cat.OUTPUT_GROUP_OTHER)]]
    assert not other, '종류가 없는 출력(OUTPUT_GROUPS 에 추가): %s' % other


def test_output_kind_table(dict_outputs):
    seen = {}
    for label, modules in cat.OUTPUT_GROUPS:
        for module in modules:
            assert module not in seen, (module, seen.get(module), str(label))
            seen[module] = str(label)
    assert not sorted(set(seen) - set(dict_outputs))


def test_output_signal_badges_cover_types(ctx, dict_outputs):
    known = {k for k, _ in cat.OUTPUT_TYPE_LABELS}
    bad = {k: cat._as_list(v.get('output_types')) for k, v in dict_outputs.items()
           if set(cat._as_list(v.get('output_types'))) - known}
    assert not bad, bad
    assert cat.output_signal_badges(['volume', 'on_off']) == ['On/Off', 'Volume']


def test_every_function_has_a_kind(ctx):
    from aot.config import FUNCTIONS
    from aot.aot_flask.utils.utils_general import choices_custom_functions
    values = [v for v, _ in FUNCTIONS] + ['trigger_sequence'] + [
        c['value'] for c in choices_custom_functions()]
    builtin = {v for v, _ in FUNCTIONS}
    custom = [v for v in values
              if cat.function_kind(v, builtin) == cat.FUNCTION_GROUP_CUSTOM]
    assert not custom, '종류가 없는 함수(FUNCTION_GROUPS 에 추가): %s' % custom


def test_function_kind_table():
    from aot.config import FUNCTIONS
    from aot.utils.functions import parse_function_information
    known = set(parse_function_information()) | {v for v, _ in FUNCTIONS} | {
        'trigger_sequence'}
    seen = set()
    for _, values in cat.FUNCTION_GROUPS:
        assert not (values & seen)
        seen |= values
    assert not sorted(seen - known)


# --- 고른 값 = 숨긴 select 의 값 ---------------------------------------------

def test_input_values_match_select(ctx):
    assert _item_values(cat.input_picker_data()) == _flat_select_values(cat.input_add_choices())


def test_output_values_match_select(ctx):
    assert _item_values(cat.output_picker_data()) == _flat_select_values(cat.output_add_choices())


def test_function_values_match_groups(ctx):
    groups = cat.function_add_groups(
        [{'value': 'a_trigger', 'item': 'A'}, {'value': 'trigger_sequence', 'item': 'Seq'},
         {'value': 'custom_x', 'item': 'X'}, {'value': 'SUM_ACCUMULATE', 'item': 'S'}],
        builtin_values={'a_trigger'})
    data = cat.function_picker_data(groups)
    assert _item_values(data) == ['SUM_ACCUMULATE', 'a_trigger', 'custom_x', 'trigger_sequence']
    kind_of = {i['c'][0]['v']: i['f']['kind'][0] for i in data['items']}
    assert kind_of['trigger_sequence'] == str(cat.FUNCTION_GROUP_CONTROL)
    assert kind_of['a_trigger'] == str(cat.FUNCTION_GROUP_TRIGGER)
    assert kind_of['SUM_ACCUMULATE'] == str(cat.FUNCTION_GROUP_CALC)
    assert kind_of['custom_x'] == str(cat.FUNCTION_GROUP_CUSTOM)
    kinds = {v['k'] for v in data['facets'][0]['v']}
    for item in data['items']:
        assert set(item['f']['kind']) <= kinds


def test_gis_values_match_form_rule(ctx, dict_inputs):
    data = cat.gis_picker_data(dict_inputs)
    assert _item_values(data) == sorted(_gis_inputs(dict_inputs))


@pytest.mark.parametrize('builder', ['input', 'output', 'gis'])
def test_item_facet_values_are_listed(ctx, dict_inputs, builder):
    """칩으로 보이지 않는 값이 항목에 달려 있으면 그 항목은 걸러지지 않는다."""
    data = {'input': cat.input_picker_data, 'output': cat.output_picker_data,
            'gis': lambda: cat.gis_picker_data(dict_inputs)}[builder]()
    listed = {f['k']: {v['k'] for v in f['v']} for f in data['facets']}
    for item in data['items']:
        for axis, values in item['f'].items():
            if axis == 'maker':   # 적은 제조사는 칩 없이 검색으로 찾는다
                continue
            assert set(values) <= listed[axis], (item['n'], axis, values)


# --- GIS 값 ----------------------------------------------------------------

def test_gis_country_is_iso_or_world(dict_inputs):
    territories = Locale('en').territories
    bad = {}
    for key, info in _gis_inputs(dict_inputs).items():
        codes = info.get('country')
        if not codes:
            bad[key] = codes
            continue
        for code in codes:
            if code != cat.GIS_COUNTRY_WORLD and not (
                    len(code) == 2 and code.isupper() and code in territories):
                bad[key] = codes
    assert not bad, '국가 값은 ISO 3166 두 글자 또는 GL: %s' % bad


def test_gis_layer_role_is_known(dict_inputs):
    roles = {k for k, _ in cat.GIS_ROLE_LABELS}
    bad = {k: v.get('layer_role') for k, v in _gis_inputs(dict_inputs).items()
           if v.get('layer_role') not in roles}
    assert not bad, bad


@pytest.mark.parametrize('module, expected', [
    ('gis_kma', 'required'),
    ('gis_vworld', 'required'),
    ('gis_rainviewer', 'optional'),   # requires_key 는 True 지만 키 칸은 선택
    ('gis_bing', 'optional'),
    ('gis_kakao', 'none'),
    ('gis_osm', 'none'),
])
def test_gis_key_status(dict_inputs, module, expected):
    assert cat.gis_key_status(dict_inputs[module]) == expected


def test_gis_card_name_drops_country_prefix(ctx, dict_inputs):
    names = {i['c'][0]['v']: i['n'] for i in cat.gis_picker_data(dict_inputs)['items']}
    assert names['gis_osm'] == 'OpenStreetMap'
