# coding=utf-8
"""`aot/utils/calendar_event_format.py` — 구글 캘린더 일정 ⇄ AoT 일정 필드 (`키: 값`).

운영자가 구글 캘린더에서 쓴 글을 AoT 가 장치 제어로 읽는다(`calendar_sync_service`). 상태 낱말을 잘못 읽으면
열라고 쓴 창을 닫는다. 앱 밖(번역 없음)에서 돌므로 쓰는 낱말은 영어 원문이다.
"""
import pytest

from aot.utils import calendar_event_format as F


class TestNormalizeState:
    @pytest.mark.parametrize('word,expected', [
        ('on', 'on'), ('ON', 'on'), ('켜짐', 'on'), ('킬 것', 'on'), ('enable', 'on'), ('1', 'on'),
        ('off', 'off'), ('꺼', 'off'), ('정지', 'off'), ('false', 'off'), ('0', 'off'),
        ('open', 'open'), ('열기', 'open'), ('개방', 'open'),
        ('close', 'close'), ('닫힘', 'close'), ('차단', 'close'),
        ('켜기(ON)', 'on'), ('꺼짐(OFF)', 'off'),
    ])
    def test_synonyms_and_inflections(self, word, expected):
        assert F.normalize_state(word) == expected

    @pytest.mark.parametrize('word', [None, '', '   ', 'maybe', '반쯤'])
    def test_unrecognised_is_none(self, word):
        assert F.normalize_state(word) is None

    def test_written_english_labels_round_trip(self):
        for canon in ('on', 'off', 'open', 'close'):
            assert F.normalize_state(F.state_display(canon)) == canon

    # 문구 안의 숫자가 낱말을 이기지 않는다 — 예전엔 on/off 동의어의 '1'/'0' 이 먼저 걸려
    # "끄기 10분" 이 켜기로, "열기 50%" 가 끄기로 읽혔다(장치 명령이 반대로 나갔다).
    @pytest.mark.parametrize('word,expected', [
        ('열기 50%', 'open'), ('open 50%', 'open'), ('개방 30%', 'open'), ('1번 밸브 열기', 'open'),
        ('close 10', 'close'), ('닫기 10분', 'close'), ('차단 10분', 'close'), ('폐쇄 100%', 'close'),
        ('끄기 10분', 'off'), ('끄기 1시간', 'off'), ('정지 10분', 'off'), ('중지 1회', 'off'),
        ('1번 펌프 끄기', 'off'), ('disable 10 min', 'off'),
    ])
    def test_numbers_in_the_text_do_not_override_the_word(self, word, expected):
        assert F.normalize_state(word) == expected

    # 더 긴 낱말이 이긴다: 'inactive' 안의 'active', 'deactivate' 안의 'activate' 로 켜지 않는다.
    @pytest.mark.parametrize('word', ['pump inactive', 'deactivated now', 'inactive mode'])
    def test_longer_off_word_wins_over_the_on_word_inside_it(self, word):
        assert F.normalize_state(word) == 'off'

    # 바뀌지 않는 이웃: 켜기 문구, 숫자만 쓴 값(예전 그대로), 괄호 영문 병기.
    @pytest.mark.parametrize('word,expected', [
        ('켜기 10분', 'on'), ('켜기 1시간', 'on'), ('2번 펌프 끄기', 'off'),
        ('켜기(ON)', 'on'), ('끄기(OFF)', 'off'),
        ('50%', 'off'), ('10', 'on'), ('0', 'off'), ('1', 'on'),
    ])
    def test_unchanged_readings(self, word, expected):
        assert F.normalize_state(word) == expected

    def test_state_line_in_an_event_reaches_the_parsed_fields(self):
        fields = F.parse_event_fields('밸브', '장치: 1번 밸브\n상태: 끄기 10분\n지속: 10분')
        assert fields['state'] == 'off' and fields['duration'] == 10


class TestSmallHelpers:
    def test_state_display(self):
        assert F.state_display('on') == 'On'
        assert F.state_display('weird') == 'weird'
        assert F.state_display(None) == ''

    @pytest.mark.parametrize('word,expected', [
        ('Kp', 'kp'), ('비례', 'kp'), ('i', 'ki'), ('미분 게인', 'kd'), ('방식', 'method'),
        ('target', 'setpoint'), ('unknown', 'setpoint'), ('', 'setpoint'),
    ])
    def test_normalize_pid_setting(self, word, expected):
        assert F.normalize_pid_setting(word) == expected

    @pytest.mark.parametrize('val,expected', [('60', 60.0), ('25.5도', 25.5), ('-3.5', -3.5),
                                              ('60%', 60.0), ('none', None)])
    def test_parse_number(self, val, expected):
        assert F._parse_number(val) == expected

    @pytest.mark.parametrize('val,expected', [(None, ''), (60.0, '60'), (25.5, '25.5'),
                                              ('abc', 'abc'), (float('inf'), 'inf')])
    def test_num_renders_without_trailing_zero(self, val, expected):
        assert F._num(val) == expected


class TestParseEventFields:
    def test_korean_labels(self):
        desc = '장소: A동\n장치: 관수펌프\n상태: 켜기\n지속: 30분\n담당: 김씨'
        assert F.parse_event_fields('물주기', desc) == {
            'location': 'A동', 'device': '관수펌프', 'state': 'on', 'duration': 30,
            'worker': '김씨', 'content': '물주기'}

    def test_english_bullets_and_fullwidth_colon(self):
        desc = '- Device： Fan\n* State: off\n• Value: 60%'
        assert F.parse_event_fields('', desc) == {'device': 'Fan', 'state': 'off', 'value': 60.0}

    def test_explicit_content_wins_over_summary(self):
        f = F.parse_event_fields('title', '내용: 잎 따기')
        assert f['content'] == '잎 따기'

    def test_labeled_summary_is_parsed_not_used_as_content(self):
        f = F.parse_event_fields('장치: 환풍기', '')
        assert f == {'device': '환풍기'}

    def test_unknown_labels_and_plain_lines_are_ignored(self):
        f = F.parse_event_fields('', '아무 말\n색깔: 빨강\nhttp://x')
        assert f == {}

    def test_unparseable_numbers_and_states_are_dropped(self):
        f = F.parse_event_fields('', '값: 많이\n상태: 글쎄\n지속: 조금\n목표: 25도')
        assert f == {'setpoint': 25.0}

    def test_pid_function_and_activate_fields(self):
        f = F.parse_event_fields('', 'PID: 난방\n설정: kp\n함수: 아침 환기\n활성화: 토양센서')
        assert f == {'pid': '난방', 'setting': 'kp', 'function': '아침 환기', 'activate': '토양센서'}

    def test_later_line_overrides_earlier_for_same_field(self):
        f = F.parse_event_fields('', '장치: A\n기기: B')
        assert f['device'] == 'B'

    def test_none_inputs(self):
        assert F.parse_event_fields(None, None) == {}


class TestFormatRoundTrip:
    """AoT 가 쓴 글을 다시 읽으면 같은 값이 나와야 한다 — 그래야 구글에서 고친 것이 돌아온다."""

    def test_device_description_round_trips(self):
        d = F.format_job_description('device', device='Pump', state='on', duration_min=5, value=60.0)
        assert d.splitlines()[:4] == ['Device: Pump', 'Value: 60', 'State: On', 'Duration: 5min']
        assert F.parse_event_fields('', d) == {'device': 'Pump', 'value': 60.0, 'state': 'on',
                                               'duration': 5}

    def test_user_task_round_trips(self):
        d = F.format_job_description('user', content='Prune', location='House 1', worker='Kim')
        f = F.parse_event_fields('Prune · House 1', d)
        assert f == {'location': 'House 1', 'content': 'Prune', 'worker': 'Kim'}

    def test_pid_setpoint_round_trips(self):
        d = F.format_job_description('pid', pid='Heater', setpoint=25.0)
        f = F.parse_event_fields('', d)
        assert f == {'pid': 'Heater', 'setpoint': 25.0}

    def test_pid_other_setting_writes_setting_and_value(self):
        d = F.format_job_description('pid', pid='Heater', setting='kp', value=1.5)
        assert d.splitlines()[:3] == ['PID: Heater', 'Setting: kp', 'Value: 1.5']

    def test_pid_setpoint_falls_back_to_value(self):
        d = F.format_job_description('pid', value=22)
        assert d.splitlines()[0] == 'Setpoint: 22'

    def test_activate_and_function(self):
        assert F.format_job_description('activate', target='Soil').splitlines()[0] == 'Activate: Soil'
        fn = F.format_job_description('function', function='Vent AM').splitlines()
        assert fn[:2] == ['Function: Vent AM', 'State: Run']

    def test_description_always_ends_with_the_keep_marker(self):
        d = F.format_job_description('ai')
        assert d.splitlines()[-1].startswith('— Keep the')
        assert d.splitlines()[-2] == ''


class TestFormatSummary:
    @pytest.mark.parametrize('kwargs,expected', [
        (dict(category='activate', target='Soil'), 'Soil · Activate'),
        (dict(category='deactivate'), ' · Deactivate'),
        (dict(category='pid', pid='Heater', setpoint=25.0), 'Heater → 25'),
        (dict(category='pid', setting='kd', value=0.5), 'PID kd 0.5'),
        (dict(category='function'), 'Function · Run'),
        (dict(category='device', device='Fan', value=40), 'Fan 40'),
        (dict(category='device', device='Fan', state='off'), 'Fan Off'),
        (dict(category='device'), 'Device control'),
        (dict(category='device', content='check'), 'check'),
        (dict(category='user', content='Prune', location='H1'), 'Prune · H1'),
        (dict(category='user'), 'Schedule'),
    ])
    def test_summaries(self, kwargs, expected):
        assert F.format_job_summary(**kwargs) == expected
