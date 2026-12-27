# coding=utf-8
"""`aot/inputs/kma_weather_forecast.py` — 기상청 단기예보 응답 해석(네트워크 없이).

발표 시각 고르기, 예보 항목 → 측정값 변환, 최저·최고 기온 보충을 실제 응답 모양(`items.item` 목록)으로 시험한다.
API 호출과 파일 저장은 건드리지 않는다. 시각은 모두 KST 벽시계 문자열로 주입한다(이 모듈의 규약).
"""
import datetime
import logging

import pytest

from aot.inputs import kma_weather_forecast as K


def _mod(offset=4):
    m = object.__new__(K.InputModule)        # __init__ 은 API 키·장치 행을 읽는다 — 변환 메서드만 쓴다
    m.logger = logging.getLogger('unitcov.kma')
    m.forecast_offset = offset
    m.return_dict = {}
    return m


def _wall(s):
    return datetime.datetime.strptime(s, '%Y%m%d%H%M')


def _item(cat, value, fdate='20261220', ftime='1500', bdate='20261220', btime='1100'):
    return {'baseDate': bdate, 'baseTime': btime, 'category': cat,
            'fcstDate': fdate, 'fcstTime': ftime, 'fcstValue': value, 'nx': 60, 'ny': 127}


class TestCodeConversions:
    @pytest.mark.parametrize('deg,text', [
        (0, '북풍'), (44.9, '북풍'), (45, '북동풍'), (90, '동풍'), (135, '남동풍'), (180, '남풍'),
        (225, '남서풍'), (270, '서풍'), (315, '북서풍'), (359.9, '북서풍'), (360, '북풍'),
        (-10, '북서풍'), (725, '북풍'),
    ])
    def test_wind_direction_sectors_follow_docstring(self, deg, text):
        assert K.wind_direction_to_korean(deg) == text

    @pytest.mark.parametrize('code,text', [(1, '맑음'), ('3', '구름많음'), (4, '흐림'),
                                           (2, '2'), ('x', 'x')])
    def test_sky(self, code, text):
        assert K.sky_code_to_text(code) == text

    @pytest.mark.parametrize('code,text', [(0, '없음'), ('1', '비'), (2, '비/눈'), (3, '눈'),
                                           (4, '소나기'), (7, '7')])
    def test_pty(self, code, text):
        assert K.pty_code_to_text(code) == text

    def test_fix_korean_repairs_latin1_mojibake_and_keeps_good_text(self):
        garbled = '맑음'.encode('utf-8').decode('latin1')
        assert K.fix_korean(garbled) == '맑음'
        assert K.fix_korean('맑음') == '맑음'
        assert K.fix_korean('abc') == 'abc'

    @pytest.mark.parametrize('code,value', [('적설없음', 0.0), ('3.5', 3.5), (2, 2.0),
                                            ('적설없음'.encode('utf-8').decode('latin1'), 0.0),
                                            ('없음', 0.0)])
    def test_sno_plain_values(self, code, value):
        assert K.sno_code_to_value(code) == value

    def test_sno_with_unit_suffix_is_read_as_its_number(self):
        assert K.sno_code_to_value('2.0cm') == 2.0
        assert K.sno_code_to_value(' 1.5 cm ') == 1.5

    @pytest.mark.parametrize('code', ['적설없음', 'cm', '', None, '-'])
    def test_sno_without_a_number_is_no_snow(self, code):
        assert K.sno_code_to_value(code) == 0.0


class TestBaseTime:
    @pytest.mark.parametrize('now,expected', [
        ('202612200210', ('20261220', '0200')),
        ('202612201109', ('20261220', '0800')),
        ('202612201110', ('20261220', '1100')),
        ('202612202359', ('20261220', '2300')),
        ('202701010005', ('20261231', '2300')),    # 연도 경계
    ])
    def test_latest_published_announcement(self, now, expected):
        assert _mod().get_valid_base_time(_wall(now)) == expected

    # 00:10–02:09 에는 그날 첫 발표(0200)가 아직 없으므로 가장 최근 발표는 전날 2300 이다
    # (예전엔 전날 0200 — 약 21시간 묵은 예보를 받았다).
    @pytest.mark.parametrize('now,expected', [
        ('202612200010', ('20261219', '2300')),
        ('202612200209', ('20261219', '2300')),
        ('202603010100', ('20260228', '2300')),
        ('202701010130', ('20261231', '2300')),
    ])
    def test_after_midnight_uses_previous_day_2300(self, now, expected):
        assert _mod().get_valid_base_time(_wall(now)) == expected

    # 바뀌지 않는 이웃: 02:10 부터는 그날 0200.
    def test_first_announcement_of_the_day_from_0210(self):
        assert _mod().get_valid_base_time(_wall('202612200210')) == ('20261220', '0200')

    # 발표 시각은 기상청 시계(KST)로 고른다 — 장치가 뉴욕이어도, 뉴욕 서머타임 경계여도 같다
    # (2026-12-21 사용자 결정. 예전 시험은 장치 시계의 벽시각으로 골랐다).
    # 2026-03-08 은 뉴욕 DST 시작일, 2026-11-01 은 끝나는 날이다.
    @pytest.mark.parametrize('utc_iso,expected', [
        ('2026-03-08T06:30:00Z', ('20260308', '1400')),   # 01:30 EST = 15:30 KST
        ('2026-03-08T07:30:00Z', ('20260308', '1400')),   # 03:30 EDT = 16:30 KST
        ('2026-11-01T05:30:00Z', ('20261101', '1400')),   # 01:30 EDT = 14:30 KST
        ('2026-03-07T16:30:00Z', ('20260307', '2300')),   # 11:30 EST = 01:30 KST (자정 직후 창)
    ])
    def test_base_time_at_new_york_dst_instants_follows_kst(self, utc_iso, expected):
        from aot.utils.kma_clock import kma_wall
        from aot.utils.timekit import parse_utc
        assert _mod().get_valid_base_time(kma_wall(parse_utc(utc_iso))) == expected

    # 실제 수집 경로: '지금' 은 utc_now 를 기상청 시계(KST)로 바꿔 첫 요청의 발표 시각을 고른다.
    # 뉴욕 장치도 KST 15:30 의 최신 발표(1400)를 받는다 — 예전엔 뉴욕 01:30 으로 전날 2300 을 받았다.
    @pytest.mark.parametrize('where,utc_iso,expected', [
        ('Asia/Seoul', '2026-12-19T16:30:00Z', ('20261219', '2300')),        # 01:30 KST
        ('America/New_York', '2026-03-08T06:30:00Z', ('20260308', '1400')),  # 15:30 KST
    ])
    def test_measurement_requests_the_latest_announcement_on_the_kma_clock(
            self, monkeypatch, where, utc_iso, expected):
        from aot.utils.timekit import parse_utc
        m = _mod()
        m.api_key, m.nx, m.ny, m.input_dev = 'k', 60, 127, where
        asked = []
        monkeypatch.setattr(K, 'utc_now', lambda: parse_utc(utc_iso))
        monkeypatch.setattr(m, '_fetch_api_data', lambda d, t: asked.append((d, t)) or [], raising=False)
        monkeypatch.setattr(m, 'generate_forecast_json', lambda: None, raising=False)
        m.get_measurement()
        assert asked[0] == expected

    @pytest.mark.parametrize('base,expected', [
        (('20261220', '0500'), ('20261220', '0200')),
        (('20261220', '2300'), ('20261220', '2000')),
        (('20261220', '0200'), ('20261219', '2300')),
        (('20270101', '0200'), ('20261231', '2300')),
        (('20280301', '0200'), ('20280229', '2300')),   # 윤년
    ])
    def test_previous_announcement(self, base, expected):
        assert _mod().get_previous_base_time(*base) == expected


class TestPublicationAndTargetTimes:
    def test_publication_time_from_first_item(self):
        items = [_item('TMP', '3', bdate='20261220', btime='1100')]
        assert _mod()._calculate_publication_time(items) == _wall('202612201100')

    @pytest.mark.parametrize('offset,store_is_now', [(1, True), (3, True), (4, False), (0, False)])
    def test_store_time_is_now_only_for_near_offsets(self, offset, store_is_now):
        pub = _wall('202612201100')
        now = _wall('202612201130')
        target, store = _mod(offset)._calculate_target_and_store_times(pub, now)
        assert target == pub + datetime.timedelta(hours=offset)
        assert store == (now if store_is_now else target)


class TestExtractMeasurements:
    def _items_1500(self):
        f = dict(fdate='20261220', ftime='1500')
        return [_item('TMP', '4', **f), _item('REH', '55', **f), _item('WSD', '2.3', **f),
                _item('VEC', '290', **f), _item('SKY', '3', **f), _item('POP', '20', **f),
                _item('PTY', '0', **f), _item('SNO', '적설없음', **f),
                _item('TMX', '6.0', **f),
                _item('TMN', '-3.0', fdate='20261220', ftime='0600'),
                _item('TMP', '9', fdate='20261220', ftime='1600')]

    def test_values_for_target_hour_are_converted(self):
        m = _mod()
        target = _wall('202612201500')
        store = target
        assert m._extract_and_set_measurements(self._items_1500(), target, store) is True
        r = m.return_dict
        assert r['TMP']['value'] == 4.0 and r['REH']['value'] == 55.0
        assert r['WSD']['value'] == 2.3 and r['VEC']['value'] == 290.0
        assert r['SKY']['value'] == '구름많음' and r['PTY']['value'] == '없음'
        assert r['SNO']['value'] == 0.0 and r['POP']['value'] == 20.0
        assert r['TMX']['value'] == 6.0
        assert r['TMN']['value'] == -3.0           # 같은 날 06시 항목으로 보충
        assert r['TMP']['timestamp_utc'] == store and r['TMP']['unit'] == 'C'

    def test_every_category_gets_a_default_even_when_missing(self):
        m = _mod()
        items = [_item('TMP', '4')]
        assert m._extract_and_set_measurements(items, _wall('202612201500'), None) is True
        assert set(m.return_dict) == set(K.measurements_dict)
        assert m.return_dict['REH']['value'] == 0.0

    def test_no_item_at_target_returns_false(self):
        m = _mod()
        assert m._extract_and_set_measurements(self._items_1500(), _wall('202612201800'), None) is False

    def test_bad_numbers_default_to_zero_and_bad_timestamps_are_skipped(self):
        m = _mod()
        items = [_item('TMP', 'N/A'), _item('REH', None),
                 {'category': 'WSD', 'fcstDate': 'bad', 'fcstTime': 'x', 'fcstValue': '9',
                  'baseDate': '20261220', 'baseTime': '1100'},
                 _item('UUU', '1.2')]
        assert m._extract_and_set_measurements(items, _wall('202612201500'), None) is True
        assert m.return_dict['TMP']['value'] == 0.0
        assert m.return_dict['REH']['value'] == 0.0
        assert m.return_dict['WSD']['value'] == 0.0
        assert 'UUU' not in m.return_dict

    def test_tmx_prefers_the_latest_announcement(self):
        m = _mod()
        items = [_item('TMP', '4'),
                 _item('TMX', '5.0', ftime='1500', btime='0500'),
                 _item('TMX', '7.0', ftime='1500', btime='0800')]
        # 목표가 15시가 아니어도 같은 날 15시 TMX 중 가장 늦은 발표를 쓴다
        items = [dict(i, fcstTime='1400') if i['category'] == 'TMP' else i for i in items]
        m._extract_and_set_measurements(items, _wall('202612201400'), None)
        assert m.return_dict['TMX']['value'] == 7.0

    def test_tmn_falls_back_to_day_before_publication(self):
        m = _mod()
        items = [_item('TMP', '4', bdate='20261220'),
                 _item('TMN', '-5.0', fdate='20261219', ftime='0600', bdate='20261220')]
        m._extract_and_set_measurements(items, _wall('202612201500'), None)
        assert m.return_dict['TMN']['value'] == -5.0

    def test_value_set_repairs_a_non_dict_return_dict(self):
        m = _mod()
        m.return_dict = None
        m.value_set('TMP', 1.5, 'when')
        assert m.return_dict['TMP']['value'] == 1.5 and m.return_dict['TMP']['timestamp'] == 'when'
