# -*- coding: utf-8 -*-
#
# forms_settings.py - Settings Flask Forms
#

from flask_babel import lazy_gettext
from flask_wtf import FlaskForm
from wtforms import BooleanField
from wtforms import DecimalField
from wtforms import FileField
from wtforms import FloatField
from wtforms import IntegerField
from wtforms import PasswordField
from wtforms import SelectMultipleField
from wtforms import SelectField
from wtforms import StringField
from wtforms import SubmitField
from wtforms import TextAreaField
from wtforms import validators
from wtforms import widgets
from wtforms.fields import EmailField
from wtforms.validators import DataRequired
from wtforms.validators import Optional
from wtforms.widgets import NumberInput
from wtforms.widgets import TextArea

from aot.aot_flask.utils import credential_rules
from aot.config import lazy_join
from aot.utils.utils import PASSWORD_MIN_LENGTH

from aot.config_translations import TRANSLATIONS
from aot.aot_flask.forms.forms_authentication import _strip_whitespace
import json
import os
from aot.utils.lazy_text import lazy_join

# Load Theme Defaults from JSON (Single Source of Truth)
THEME_DEFAULTS = {}
try:
    # Use absolute path for reliability
    _theme_json_path = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), 'static', 'json', 'theme_defaults.json')
    if os.path.exists(_theme_json_path):
        with open(_theme_json_path, 'r') as f:
            THEME_DEFAULTS = json.load(f)
except Exception as e:
    print(f"Error loading theme_defaults.json: {e}")

# settings/custom_ui 색상 필드 단일 목록 (Single Source of Truth)
# 폼 정의(SettingsCustomUI)·저장(utils_settings.settings_custom_ui_mod)·
# 프리셋 API(routes_settings.settings_custom_ui_presets)가 공유한다.
#
# 2026-07 필드 통합 (color-system.md §3-2): 이름은 다르지만 실제로는 같은
# 요소(주/보조 버튼 배경)를 가리키던 필드들을 통합했다. bg_btn_on/off 는
# 장치 ON/OFF 상태 표시라 값이 다른 게 자연스러워 통합하지 않고 남겼다.
THEME_COLOR_FIELDS = [
    'brand_primary', 'brand_secondary', 'brand_accent',
    'text_color_primary', 'text_color_secondary', 'text_color_tertiary',
    'bd_primary', 'bd_secondary',
    # 2026-09-10 컨트롤 면. 그전까지 --aot-surface-control 이
    # --aot-surface-body(bd_secondary)를 그대로 따라가, 바닥 위에 놓인
    # 셀렉트·입력칸이 면과 **같은 값**이라 통째로 사라졌다. 값을
    # 나눌 수 있어야 고쳐지는 문제라 필드를 분가시킨다.
    'bd_control',
    'bg_active', 'bg_inactive', 'bg_warning',
    'bg_on', 'bg_off', 'bg_pending', 'tint_warning_bg', 'tint_warning_fg',
    # 2026-09-09 무응답(comm_fault)을 상태 계열로 옮긴다. 그전까지 이 자리가
    # tint_danger_bg(의미 계열)를 빌려 써서, 같은 "장치 상태" 축인 일시정지
    # (bg_warning)와 계열이 달랐다 — 운영자가 한쪽만 바꾸면 정상 운영(멈춤)과
    # 고장의 무게가 조용히 뒤집힌다. 색값을 맞추는 것으로는 재발한다.
    'bg_fault',
    # 의미 색상 — 성공/경고/위험/정보. 상태 표시(장치 ON/OFF·활성)와는 다른
    # 축이다. 종전에는 aot-theme-variables.css 에 고정돼 있어 운영자가 바꿀 수
    # 없었고, 그 탓에 페이지들이 장치 상태색을 빌려 쓰는 일이 생겼다.
    'color_success', 'color_warning', 'color_danger', 'color_info',
    'tint_success_bg', 'tint_success_fg', 'tint_danger_bg', 'tint_danger_fg',
    'tint_info_bg', 'tint_info_fg',
    # 알림/안내 박스(.aot-notice-box) 테두리 — 위 tint bg/fg 쌍과 같은 축.
    'bg_llm', 'bg_mcp',
    'btn_primary_bg', 'btn_secondary_bg',
    'bg_btn_on', 'bg_btn_off',
    'bg_btn_pause', 'bg_btn_hold', 'bd_btn_border',
    # 슬라이드 토글 꺼짐 트랙. 켜짐은 band_3 을 쓰지만 꺼짐은 전역 테두리색
    # (--aot-border-neutral)을 빌려 쓰고 있어 이 페이지에서 못 바꿨다.
    'toggle_track_off',
    # 컨테이너 안 항목 구분선(--aot-border-neutral, 121곳). 그전까지
    # custom_ui 밖의 고정색이라 운영자가 못 바꿨다. 기본값은 현재값 그대로라
    # 화면은 바뀌지 않고 제어권만 생긴다.
    'bd_divider',
    # 옅은 구분선(--aot-border-light, 53곳). bd_divider 와 굵기가 아니라
    # **무게**가 다르다 — 값이 촘촘히 늘어설 때(목록 행 사이)는 이쪽이다.
    'bd_divider_soft',
    # AI 카드(자막·수신함·뷰어) 면과 그 짝 글자 (2026-10-20). 어두운 면 + 밝은 글자 한 쌍 —
    # 시스템 화면과 갈라 보이게 하려는 사용자 지시(P3). 면은 알파 0.8 로만 쓴다(글자는 불투명).
    # 둘은 반드시 짝으로 바꾼다(같은 값이 되면 글자가 사라진다). 다크 테마도 이 쌍은 그대로다.
    'ai_surface_bg', 'ai_surface_fg',
    # 측정 밴드 5색 (--aot-band-1..5) — 게이지/센서 라벨 등
    'band_1', 'band_2', 'band_3', 'band_4', 'band_5',
    # 차트 시리즈 앞 6색 (GRAPH_SERIES_PALETTE 라이트/다크 공통 구간)
    'chart_1', 'chart_2', 'chart_3', 'chart_4', 'chart_5', 'chart_6'
]

# 구 필드명 -> 신규 통합 필드명 (우선순위 순, 먼저 존재하는 값을 채택).
# 구 필드는 전부 새 필드로 흡수되거나(bd_btn_tertiary -> brand_accent 는 값이
# 이미 같아 흡수만 하고 대응 신규 필드 없음) 폐기된다.
LEGACY_THEME_FIELD_MAP = {
    # 2026-09-08: badge_upgrade 를 없애면서, 그 아래 달려 있던 더 오래된 키들
    # (bg_upgrade · bg_btn_upgrade)까지 btn_primary_bg 로 이어 붙인다. 사슬을
    # 끊으면 예전에 배지색을 손수 정해 둔 설치가 그 값을 조용히 잃는다.
    'btn_primary_bg': ['bd_btn_primary', 'bd_tertiary', 'bg_btn_active',
                       'badge_upgrade', 'bg_upgrade', 'bg_btn_upgrade'],
    'btn_secondary_bg': ['bd_btn_secondary', 'bg_btn_inactive'],
}
LEGACY_THEME_FIELDS_DROP = {
    'bd_tertiary', 'bd_btn_primary', 'bg_btn_active',
    'bd_btn_secondary', 'bg_btn_inactive',
    'bd_btn_tertiary', 'bg_upgrade', 'bg_btn_upgrade',
    # 2026-09-08 정리. 사용처가 안내 상자 테두리 한 곳뿐이라, 같은 짝의
    # fg 에서 파생시키고(color-mix) 필드를 없앴다. 업그레이드 배지는 값도
    # 쓰임도 주 버튼 배경과 같아 btn_primary_bg 로 합쳤다.
    'tint_success_border', 'tint_warning_border',
    'tint_danger_border', 'tint_info_border', 'badge_upgrade',
}


# 신설 필드가 참고할 **기존** 필드 (구 필드를 지우지 않는다 —
# LEGACY_THEME_FIELD_MAP 과 다른 점이다. 그쪽은 통합이고 이쪽은 분가다).
# 2026-09-09 bg_fault: 그전까지 무응답 배경이 tint_danger_bg 였으므로,
# 그 값을 손수 정해 둔 설치가 분가하면서 색을 잃지 않게 한 번 물려준다.
THEME_FIELD_SEED_FROM = {
    'bg_fault': 'tint_danger_bg',
    # bd_control(컨트롤 면)은 **일부러 여기 넣지 않는다.** 다른 분가와 달리
    # 물려받을 값(bd_secondary)이 곧 고장이기 때문이다 — 두 값이 같아서
    # 바닥 위 컨트롤이 사라진 것이 분가의 이유였다. 물려주면 기존 설치는
    # 고장난 채로 남는다. 값이 없으면 routes_general.custom_css 가 폼
    # 기본값(#F3F6F5)으로 떨어뜨리므로, 손대지 않은 설치가 고쳐진다.
}


def migrate_theme_dict(theme_dict):
    """구 필드명(bd_tertiary 등, 2026-07 통합 이전)을 신규 필드로 이관하고
    구 키를 제거한다. 저장된 custom_theme_json·프리셋을 읽는 모든 지점
    (routes_settings GET, routes_general.custom_css, settings_custom_ui_mod)
    에서 사용에 앞서 호출할 것 — 매번 계산되는 순수 함수라 DB 기록 없이도
    호출 시점마다 최신 필드셋으로 보여줄 수 있다."""
    if not isinstance(theme_dict, dict):
        return theme_dict
    for new_field, old_fields in LEGACY_THEME_FIELD_MAP.items():
        if new_field not in theme_dict:
            for old in old_fields:
                if old in theme_dict:
                    theme_dict[new_field] = theme_dict[old]
                    break
    for old in LEGACY_THEME_FIELDS_DROP:
        theme_dict.pop(old, None)
    for new_field, seed_from in THEME_FIELD_SEED_FROM.items():
        if new_field not in theme_dict and seed_from in theme_dict:
            theme_dict[new_field] = theme_dict[seed_from]
    return theme_dict


#
# Settings (Email)
#

class SettingsEmail(FlaskForm):
    smtp_host = StringField(
        lazy_gettext('SMTP Host'),
        render_kw={"placeholder": lazy_gettext('SMTP Host')},
        validators=[DataRequired()]
    )
    smtp_port = IntegerField(
        lazy_gettext('SMTP Port'),
        validators=[Optional()]
    )
    smtp_protocol = StringField(
        lazy_gettext('SMTP Protocol'),
        validators=[DataRequired()]
    )
    smtp_user = StringField(
        lazy_gettext('SMTP User'),
        render_kw={"placeholder": lazy_gettext('SMTP User')}
    )
    smtp_password = PasswordField(
        lazy_gettext('SMTP Password'),
        render_kw={"placeholder": TRANSLATIONS['password']['title']}
    )
    smtp_from_email = EmailField(
        lazy_gettext('From Email'),
        render_kw={"placeholder": TRANSLATIONS['email']['title']},
        validators=[
            DataRequired(),
            validators.Email()
        ]
    )
    def validate_smtp_user(self, field):
        # 로그인 없는 프로토콜은 사용자가 필요 없다
        if self.smtp_protocol.data != 'unencrypted_no_login':
            DataRequired()(self, field)

    smtp_hourly_max = IntegerField(
        lazy_gettext('Max Emails per Hour'),
        render_kw={"placeholder": lazy_gettext('Max Emails per Hour')},
        validators=[validators.NumberRange(
            min=1,
            message=lazy_gettext('Must be able to send at least one email.')
        )],
        widget=NumberInput()
    )
    send_test = SubmitField(lazy_gettext('Send Test Email'))
    send_test_to_email = EmailField(
        lazy_gettext('Test Email Recipient'),
        render_kw={"placeholder": lazy_gettext('Recipient Email Address')},
        validators=[
            validators.Email(),
            validators.Optional()
        ]
    )
    save = SubmitField(lazy_gettext('Save'))



#
# Settings (General)
#

class SettingsTwin(FlaskForm):
    """설정 > 디지털트윈(settings/twin) — 실행 시각과 옵션."""
    twin_run_times = StringField(lazy_gettext('Digital Twin Run Times'))
    twin_auto_forecast = BooleanField(lazy_gettext('Create forecast inputs automatically'))


class SettingsGeneral(FlaskForm):
    landing_page = StringField(lazy_gettext('Landing Page'))
    index_page = StringField(lazy_gettext('Index Page'))
    language = StringField(lazy_gettext('Language'))
    # 농장 전역 기본 시간대(`Misc.timezone`, docs/design/timezone-management.md
    # §3.2). 사용자 폼의 동명 필드는 **개인 표시용**(`User.timezone`)이라
    # 서로 다른 값이다 — 이걸 혼동해 개인 설정만 바꾸면 데몬 로그·감사로그·
    # 시퀀스 창은 그대로 남는다(실측 2026-09-21).
    system_timezone = StringField(lazy_gettext('System Timezone'))
    # 초 단위 정수다. 값은 그대로 문자열로 오고 DB 컬럼(Integer)이 받으므로
    # 저장 경로는 그대로다 — 바뀌는 것은 화면에 나오는 입력 종류뿐이다
    # (폰에서 숫자 자판이 뜨고, 옵션 행의 컨트롤 폭 사다리가 96px 로 잡는다).
    rpyc_timeout = StringField(
        lazy_gettext('Pyro Timeout'), widget=NumberInput(step='1', min=1))
    daemon_debug_mode = BooleanField(lazy_gettext('Enable Daemon Debug Logging'))
    force_https = BooleanField(lazy_gettext('Force HTTPS'))
    hide_success = BooleanField(lazy_gettext('Hide Success Messages'))
    hide_info = BooleanField(lazy_gettext('Hide Info Messages'))
    hide_warning = BooleanField(lazy_gettext('Hide Warning Messages'))
    hide_ai_messages = BooleanField(lazy_gettext('Hide AI Messages'))
    ai_card_auto = BooleanField(lazy_gettext('AI result cards'))
    ai_shortcut_url = StringField(lazy_gettext('AI shortcut link'))
    hide_tooltips = BooleanField(lazy_gettext('Hide Tooltips'))

    use_database = StringField(lazy_gettext('Database'))
    measurement_db_retention_policy = StringField(lazy_gettext('Data Retention Policy'))
    measurement_db_host = StringField(lazy_gettext('Database Hostname'))
    measurement_db_port = IntegerField(lazy_gettext('Port'))
    measurement_db_dbname = StringField(lazy_gettext('Database Name'))
    measurement_db_user = StringField(lazy_gettext('Database Username'))
    measurement_db_password = PasswordField(lazy_gettext('Database Password'))

    grid_cell_height = IntegerField(
        lazy_gettext('Grid Cell Height (px)'), widget=NumberInput())
    max_amps = DecimalField(
        lazy_gettext('Max Current (A)'), widget=NumberInput(step='any'))
    output_stats_volts = IntegerField(
        lazy_gettext('Voltage'), widget=NumberInput())
    output_stats_cost = DecimalField(
        lazy_gettext('Cost per kWh'), widget=NumberInput(step='any'))
    output_stats_currency = StringField(lazy_gettext('Currency Unit'))
    # 월 중 며칠인가 — 1~31 이다.
    output_stats_day_month = StringField(
        lazy_gettext('Base Day of Month'), widget=NumberInput(step='1', min=1, max=31))
    output_usage_report_gen = BooleanField(lazy_gettext('Generate Usage/Cost Report'))
    output_usage_report_span = StringField(lazy_gettext('Report Generation Period'))
    output_usage_report_day = IntegerField(
        lazy_gettext('Report Generation Day of Week/Month'), widget=NumberInput())
    output_usage_report_hour = IntegerField(
        lazy_gettext('Report Generation Hour'),
        validators=[validators.NumberRange(
            min=0,
            max=23,
            message=lazy_gettext("Hour range: 0-23")
        )],
        widget=NumberInput()
    )
    stats_opt_out = BooleanField(lazy_gettext('Opt out of Statistics Collection'))
    stats_detail_opt_in = BooleanField(lazy_gettext('Send Detailed Statistics'))
    stats_areas = BooleanField(lazy_gettext('Send Approximate Site Areas'))
    enable_upgrade_check = BooleanField(lazy_gettext('Enable Update Check'))
    net_test_ip = StringField(lazy_gettext('Internet Test IP Address'))
    net_test_port = IntegerField(
        lazy_gettext('Internet Test Port'), widget=NumberInput())
    net_test_timeout = IntegerField(
        lazy_gettext('Internet Test Timeout'), widget=NumberInput())

    matter_enabled = BooleanField(lazy_gettext('Use Matter (Experimental)'))
    twin_enabled = BooleanField(lazy_gettext('Use Digital Twin (Experimental)'))
    twin_run_times = StringField(lazy_gettext('Digital Twin Run Times'))
    data_retention_days = IntegerField(
        lazy_gettext('Data Retention (days)'), widget=NumberInput())
    ai_enabled = BooleanField(lazy_gettext('Enable AI Service'))
    mcp_http_enabled = BooleanField(lazy_gettext('Enable External MCP Server'))
    user_string_translation_enabled = BooleanField(
        lazy_gettext('Translate User-Defined Names'))

    sample_rate_controller_conditional = DecimalField(
        lazy_join(lazy_gettext('Sample Rate'), ' (', lazy_gettext('Seconds'), '): ', lazy_gettext('Conditional')),
        widget=NumberInput(step='any'))
    sample_rate_controller_function = DecimalField(
        lazy_join(lazy_gettext('Sample Rate'), ' (', lazy_gettext('Seconds'), '): ', lazy_gettext('Function')),
        widget=NumberInput(step='any'))
    sample_rate_controller_input = DecimalField(
        lazy_join(lazy_gettext('Sample Rate'), ' (', lazy_gettext('Seconds'), '): ', lazy_gettext('Input')),
        widget=NumberInput(step='any'))
    sample_rate_controller_output = DecimalField(
        lazy_join(lazy_gettext('Sample Rate'), ' (', lazy_gettext('Seconds'), '): ', lazy_gettext('Output')),
        widget=NumberInput(step='any'))
    sample_rate_controller_pid = DecimalField(
        lazy_join(lazy_gettext('Sample Rate'), ' (', lazy_gettext('Seconds'), '): ', lazy_gettext('PID')),
        widget=NumberInput(step='any'))
    sample_rate_controller_widget = DecimalField(
        lazy_join(lazy_gettext('Sample Rate'), ' (', lazy_gettext('Seconds'), '): ', lazy_gettext('Widget')),
        widget=NumberInput(step='any'))

    settings_general_save = SubmitField(lazy_gettext('Save'))


class SettingsMap(FlaskForm):
    map_name = StringField(
        lazy_gettext('Map Name'),
        validators=[Optional()]
    )
    map_use_satellite = BooleanField(
        lazy_gettext('Use Satellite Map'),
        default=False
    )
    map_api_key = StringField(
        lazy_gettext('Map API Key'),
        validators=[Optional()]
    )
    map_latitude = FloatField(
        lazy_gettext('Default Latitude'),
        validators=[Optional()]
    )
    map_longitude = FloatField(
        lazy_gettext('Default Longitude'),
        validators=[Optional()]
    )
    map_location_label = StringField(
        lazy_gettext('Location Label/Address'),
        validators=[Optional()]
    )
    map_locked = BooleanField(
        lazy_gettext('Lock Map'),
        default=False
    )
    save = SubmitField(lazy_gettext('Save'))


#
# Settings (Controller)
#

class Controller(FlaskForm):
    import_controller_file = FileField()
    import_controller_upload = SubmitField(lazy_gettext('Import Controller Module'))


class ControllerDel(FlaskForm):
    controller_id = StringField(widget=widgets.HiddenInput())
    delete_controller = SubmitField(lazy_gettext('Delete'))


#
# Settings (Action)
#

class Action(FlaskForm):
    import_action_file = FileField()
    import_action_upload = SubmitField(lazy_gettext('Import Action Module'))


class ActionDel(FlaskForm):
    action_id = StringField(widget=widgets.HiddenInput())
    delete_action = SubmitField(lazy_gettext('Delete'))


#
# Settings (Input)
#

class Input(FlaskForm):
    import_input_file = FileField()
    import_input_upload = SubmitField(lazy_gettext('Import Input Module'))


class InputDel(FlaskForm):
    input_id = StringField(widget=widgets.HiddenInput())
    delete_input = SubmitField(lazy_gettext('Delete'))


#
# Settings (Output)
#

class Output(FlaskForm):
    import_output_file = FileField()
    import_output_upload = SubmitField(lazy_gettext('Import Output Module'))


class OutputDel(FlaskForm):
    output_id = StringField(widget=widgets.HiddenInput())
    delete_output = SubmitField(lazy_gettext('Delete'))


#
# Settings (Widget)
#

class Widget(FlaskForm):
    import_widget_file = FileField()
    import_widget_upload = SubmitField(lazy_gettext('Import Widget Module'))


class WidgetDel(FlaskForm):
    widget_id = StringField(widget=widgets.HiddenInput())
    delete_widget = SubmitField(lazy_gettext('Delete'))


#
# Settings (Measurement)
#

class MeasurementAdd(FlaskForm):
    id = StringField(
        lazy_gettext('Measurement ID'), validators=[DataRequired()])
    name = StringField(
        lazy_gettext('Measurement Name'), validators=[DataRequired()])
    units = SelectMultipleField(lazy_gettext('Measurement Units'))
    add_measurement = SubmitField(lazy_gettext('Add Measurement'))


class MeasurementMod(FlaskForm):
    measurement_id = StringField(lazy_gettext('Measurement ID'), widget=widgets.HiddenInput())
    id = StringField(lazy_gettext('Measurement ID'))
    name = StringField(lazy_gettext('Measurement Name'))
    units = SelectMultipleField(lazy_gettext('Measurement Units'))
    save_measurement = SubmitField(lazy_gettext('Save'))
    delete_measurement = SubmitField(lazy_gettext('Delete'))


class UnitAdd(FlaskForm):
    id = StringField(lazy_gettext('Unit ID'), validators=[DataRequired()])
    name = StringField(
        lazy_gettext('Unit Name'), validators=[DataRequired()])
    unit = StringField(
        lazy_gettext('Unit Symbol'), validators=[DataRequired()])
    add_unit = SubmitField(lazy_gettext('Add Unit'))


class UnitMod(FlaskForm):
    unit_id = StringField(lazy_gettext('Unit ID'), widget=widgets.HiddenInput())
    id = StringField(lazy_gettext('Unit ID'))
    name = StringField(lazy_gettext('Unit Name'))
    unit = StringField(lazy_gettext('Unit Symbol'))
    save_unit = SubmitField(lazy_gettext('Save'))
    delete_unit = SubmitField(lazy_gettext('Delete'))


class ConversionAdd(FlaskForm):
    convert_unit_from = StringField(
        lazy_gettext('Convert Unit From'), validators=[DataRequired()])
    convert_unit_to = StringField(
        lazy_gettext('Convert Unit To'), validators=[DataRequired()])
    equation = StringField(
        lazy_gettext('Equation'), validators=[DataRequired()])
    add_conversion = SubmitField(lazy_gettext('Add Equation'))


class ConversionMod(FlaskForm):
    conversion_id = StringField(lazy_gettext('Equation ID'), widget=widgets.HiddenInput())
    convert_unit_from = StringField(lazy_gettext('Convert Unit From'))
    convert_unit_to = StringField(lazy_gettext('Convert Unit To'))
    equation = StringField(lazy_gettext('Equation'))
    save_conversion = SubmitField(lazy_gettext('Save'))
    delete_conversion = SubmitField(lazy_gettext('Delete'))


#
# Settings (User)
#

class UserRoles(FlaskForm):
    name = StringField(
        lazy_gettext('Role Name'), validators=[DataRequired()])
    view_logs = BooleanField(lazy_gettext('View Logs'))
    view_stats = BooleanField(lazy_gettext('View Statistics'))
    view_camera = BooleanField(lazy_gettext('View Camera'))
    view_settings = BooleanField(lazy_gettext('View Settings'))
    edit_users = BooleanField(lazy_gettext('Edit Users'))
    edit_controllers = BooleanField(lazy_gettext('Edit Controllers'))
    # 작기 운영(p6_51) — 설정보다 **낮은** 권한이라 목록에서도 그 앞에 둔다.
    edit_plots = BooleanField(lazy_gettext('Edit Plots'))
    edit_settings = BooleanField(lazy_gettext('Edit Settings'))
    reset_password = BooleanField(lazy_gettext('Reset Password'))
    # AI 채팅 사용(p6_73) — LLM 호출 비용이 드는 자리라 view_* 와 분리한다.
    use_ai_chat = BooleanField(lazy_gettext('Use AI Chat'))
    # 그룹 스코프 면제(p6_52). 다른 항목이 "무엇을 할 수 있는가"(동사)라면
    # 이것은 "어디까지"(목적어)라, 목록 맨 아래에 따로 둔다.
    bypass_group_scope = BooleanField(
        lazy_gettext('Access all groups'))
    role_id = StringField(lazy_gettext('Role ID'), widget=widgets.HiddenInput())
    user_role_add = SubmitField(lazy_gettext('Add Role'))
    user_role_save = SubmitField(lazy_gettext('Save'))
    user_role_delete = SubmitField(lazy_gettext('Delete'))


class UserGroups(FlaskForm):
    """사용자 그룹 — 권한의 **목적어** 축 (docs/design/access-scope-groups.md).

    역할이 "무엇을 할 수 있는가" 를 정하고, 그룹이 "무엇에 대해" 를 정한다.
    둘을 합치지 않는다 — "A그룹 관리자 역할" 을 만들면 역할 수가 그룹 수만큼
    곱해지고, 그게 지금 모두에게 Editor 를 주고 있는 이유와 같은 원인이다.
    """
    name = StringField(
        lazy_gettext('Group Name'), validators=[DataRequired()])
    description = StringField(lazy_gettext('Description'))
    group_id = StringField(lazy_gettext('Group ID'), widget=widgets.HiddenInput())
    # 멤버·부여는 체크박스 다중 선택이라 폼 필드로 두지 않고 request.form 에서
    # getlist 로 읽는다. WTForms 의 SelectMultipleField 는 선택지를 서버가 미리
    # 알아야 하는데, 대상이 네 테이블에 흩어져 있어 그 목록을 폼이 만들 수 없다.
    user_group_add = SubmitField(lazy_gettext('Add Group'))
    user_group_save = SubmitField(lazy_gettext('Save'))
    user_group_delete = SubmitField(lazy_gettext('Delete'))


class User(FlaskForm):
    default_login_page = StringField(lazy_gettext('Default Login Page'))
    settings_user_save = SubmitField(lazy_gettext('Save'))


class UserAdd(FlaskForm):
    # 라벨이 그냥 '사용자'였을 때는 바로 아래 '이름' 칸과 구분이 되지 않았다.
    # 이 칸은 로그인에 쓰는 계정이고 만든 뒤에는 바꿀 수 없으므로 그렇게 부른다.
    user_name = StringField(
        lazy_gettext('Login account'), validators=[DataRequired()],
        filters=[_strip_whitespace])
    full_name = StringField(lazy_gettext('Display Name'))
    email = EmailField(
        TRANSLATIONS['email']['title'],
        validators=[
            DataRequired(),
            validators.Email()
        ]
    )
    password_new = PasswordField(
        TRANSLATIONS['password']['title'],
        validators=[
            DataRequired(),
            validators.EqualTo('password_repeat',
                               message=lazy_gettext('Passwords must match.')),
            validators.Length(
                min=PASSWORD_MIN_LENGTH,
                message=credential_rules.password_too_short()
            )
        ]
    )
    password_repeat = PasswordField(
        lazy_gettext('Confirm Password'), validators=[DataRequired()])
    code = PasswordField(lazy_join(
        lazy_gettext('Keypad Code'), ' (', lazy_gettext('Optional'), ')'))
    addRole = StringField(
        lazy_gettext('Role'), validators=[DataRequired()])
    theme = StringField(
        lazy_gettext('Theme'), validators=[DataRequired()])
    user_add = SubmitField(lazy_gettext('Add User'))



class UserPreferences(FlaskForm):
    theme = StringField(lazy_gettext('Theme'))
    language = StringField(lazy_gettext('Language'))
    timezone = StringField(lazy_gettext('Timezone'))  # IANA tz for personal display; empty = system default
    user_preferences_save = SubmitField(lazy_gettext('Save'))


class AccountSelf(FlaskForm):
    """Self-service account editing (nav-bar 'User Settings' modal) — a
    logged-in user editing their own name/email/password/language. Unlike
    UserMod (admin editing any user), no role/permission fields — those stay
    admin-only in Settings > Users.

    name/email 은 Optional 이다. 이 모달은 이름·이메일·비밀번호·언어·시간대를
    한 폼으로 받고, account_self_update() 는 **빈 칸 = 변경 없음** 으로 읽는다
    (`rename = new_name and new_name != user.name` 꼴). 여기에 DataRequired 를
    걸면 그 계약이 깨진다 — 이메일이 없는 계정(구글 가입 직후·관리자 스크립트로
    만든 계정)은 언어만 바꾸려 해도 **폼 전체가 검증에서 떨어져 아무것도 저장되지
    않는다.** 사용자에게는 "언어를 골라 저장했는데 안 먹는다" 로 보인다.
    값이 들어오면 그때만 형식을 검사한다."""
    name = StringField(TRANSLATIONS['user']['title'],
                       validators=[validators.Optional()])
    email = EmailField(
        TRANSLATIONS['email']['title'],
        validators=[validators.Optional(), validators.Email()])
    password_new = PasswordField(
        lazy_gettext('New Password'),
        validators=[
            validators.Optional(),
            validators.EqualTo('password_repeat', message=lazy_gettext('Passwords must match.'))
        ])
    password_repeat = PasswordField(lazy_gettext('Confirm Password'))
    language = StringField(lazy_gettext('Language'))
    timezone = StringField(lazy_gettext('Timezone'))  # IANA tz for personal display; empty = system default
    # 사용자 지정 이름을 UI 언어로 번역해 보여줄지. 체크박스라 True/False 만
    # 오지만, DB 의 NULL(=미지정)은 켬으로 읽는다.
    translate_user_strings = BooleanField(
        lazy_gettext('Translate User-Defined Names'))
    # 스마트폰 화면 배율(%). 모달의 셀렉트가 90~150(5 단위)과 빈 값(=기본 115)만
    # 보낸다 — 범위 검사는 account_self_update() 가 한다(빈 칸 = 기본값 계약 유지).
    ui_zoom_phone = StringField(lazy_gettext('Mobile Screen Size'))
    # 컴퓨터 화면 배율(%) — 같은 규칙, 빈 값 = 기본(100).
    ui_zoom_desktop = StringField(lazy_gettext('Computer Screen Size'))
    # 경량 모드 — 모달 셀렉트가 ''(끔)·'phone'·'always' 만 보낸다. 검사는 account_self_update().
    ui_lite_mode = StringField(lazy_gettext('Lightweight Mode'))
    user_account_save = SubmitField(lazy_gettext('Save'))


#: API 키 설정 모듈의 화면 이름 — 값은 tool_registry.TOOL_MODULES 와 같은 순서
#: (test_mcp_tool_profiles 가 대조한다). 설명(모델에게 가는 영문 한 줄)은
#: tool_registry.TOOL_MODULE_SUMMARIES, 사람에게는 이 이름과 칸의 title 이다.
API_KEY_TOOL_MODULE_CHOICES = [
    ('plots', lazy_gettext('Plots and crop programs')),
    ('map', lazy_gettext('Map and locations')),
    ('automation', lazy_gettext('Building automations')),
    ('devices', lazy_gettext('Device definitions')),
    ('dashboard', lazy_gettext('Dashboards')),
    ('library', lazy_gettext('Documents and library')),
    ('admin', lazy_gettext('System and AI settings')),
]


#: Where approvals sent through a key count (user_api_key.APPROVAL_CHANNELS). The first one is the default.
API_KEY_APPROVAL_CHOICES = [
    ('chat', lazy_gettext('In the chat or by voice')),
    ('web_physical', lazy_gettext('Device control on the AoT screen only')),
    ('web', lazy_gettext('Everything on the AoT screen only')),
]


class UserMod(FlaskForm):
    user_id = StringField(lazy_gettext('User ID'), widget=widgets.HiddenInput())
    # 발급하려는 키에 붙일 이름("ChatGPT", "Claude Desktop"). 한 사람이 키를
    # 여러 개 갖게 된 뒤로(p6_32) 이름이 없으면 어느 키가 무엇인지 알 수 없어,
    # 끊을 때 무엇이 끊기는지 모른 채 끊게 된다.
    api_key_name = StringField(lazy_gettext('Key Name'))
    # 이 키로 무엇을 할 수 있는지. 기본은 'full' — 값을 안 고르고 발급했을 때
    # 예전과 같이 동작해야 한다. 좁히는 것은 명시적 선택이어야 한다.
    api_key_scope = SelectField(
        lazy_gettext('Permissions'),
        choices=[('full', lazy_gettext('Full access')),
                 ('readonly', lazy_gettext('Read only')),
                 # 다른 AoT 가 이 서버를 하위 장치로 붙일 때(user_api_key.SCOPE_DEVICE)
                 ('device', lazy_gettext('Device link (read + output control)'))],
        default='full')
    # 외부 MCP 에 보여 줄 도구 묶음 = 운영(항상) + 고른 설정 모듈(2026-09-29).
    # 기본은 운영만 — 모듈마다 대화마다 AI 에 보내는 도구 설명이 늘어나므로
    # 고르는 사람이 필요한 것만 켠다. 바탕 값은 숨은 칸이다: 화면은 언제나
    # 'operations' 를 보내고, 예전처럼 'configuration' 을 보내는 호출자는
    # 모듈 전부로 받는다(user_api_key.tool_profile_columns).
    api_key_tool_profile = StringField(widget=widgets.HiddenInput(),
                                       default='operations')
    # 켤 설정 모듈 — 체크박스(user_detail.html 이 choices 로 그린다). 전부
    # 체크하면 'configuration' 으로 저장된다(앞으로 생길 모듈까지 포함).
    api_key_tool_modules = SelectMultipleField(
        lazy_gettext('Setup modules'), choices=API_KEY_TOOL_MODULE_CHOICES,
        default=[])
    # Where approvals sent through this key count (p7_25); default = chat and voice, as before.
    api_key_approval = SelectField(
        lazy_gettext('Approval'), choices=API_KEY_APPROVAL_CHOICES, default='chat')
    # The row's choice, copied here on submit like api_key_profile_value.
    api_key_approval_value = StringField(widget=widgets.HiddenInput())
    # 폐기·묶음 변경 대상 키의 unique_id.
    api_key_id = StringField(widget=widgets.HiddenInput())
    user_revoke_api_key = SubmitField(lazy_gettext('Revoke'))
    # 발급된 키의 묶음 바꾸기 — 누른 줄의 선택값을 제출 직전에 옮겨 담는다
    # (users.html). 키를 다시 발급하지 않아도 다음 목록 요청부터 반영된다.
    api_key_profile_value = StringField(widget=widgets.HiddenInput())
    user_api_key_profile_save = SubmitField(lazy_gettext('Change'))
    full_name = StringField(lazy_gettext('Display Name'))
    is_enabled = BooleanField(lazy_gettext('Account Enabled'))
    email = EmailField(
        TRANSLATIONS['email']['title'],
        render_kw={"placeholder": TRANSLATIONS['email']['title']},
        validators=[
            DataRequired(),
            validators.Email()])
    password_new = PasswordField(
        TRANSLATIONS['password']['title'],
        render_kw={"placeholder": lazy_gettext("New Password")},
        validators=[
            validators.Optional(),
            validators.EqualTo(
                'password_repeat',
                message=lazy_gettext('Passwords must match.')
            ),
            validators.Length(
                min=PASSWORD_MIN_LENGTH,
                message=credential_rules.password_too_short()
            )
        ]
    )
    password_repeat = PasswordField(
        lazy_gettext('Confirm Password'),
        render_kw={"placeholder": lazy_gettext("Confirm Password")})
    code = PasswordField(
        lazy_gettext('Keypad Code'),
        render_kw={"placeholder": lazy_gettext("Keypad Code")})
    api_key = StringField(lazy_gettext('API Key'), render_kw={"placeholder": lazy_gettext("API Key (Base64)")})
    role_id = IntegerField(
        lazy_gettext('Role ID'),
        validators=[DataRequired()],
        widget=NumberInput()
    )
    theme = StringField(lazy_gettext('Theme'))
    user_generate_api_key = SubmitField(lazy_gettext("Generate API Key"))
    user_save = SubmitField(lazy_gettext('Save'))
    user_approve = SubmitField(lazy_gettext('Approve'))
    user_delete = SubmitField(lazy_gettext('Delete'))


class APIKeyAdd(FlaskForm):
    name = StringField(lazy_gettext('Name'), validators=[DataRequired()], render_kw={"placeholder": lazy_gettext("Key Alias (e.g. OpenWeather)")})
    provider = StringField(lazy_gettext('Provider/Manufacturer'), render_kw={"placeholder": lazy_gettext("Manufacturer or Service Name")})
    key = StringField(lazy_gettext('API Key'), validators=[DataRequired()], render_kw={"placeholder": lazy_gettext("API Key Body")})
    url = StringField(lazy_gettext('Related URL'), render_kw={"placeholder": lazy_gettext("Supplier Website Address")})
    tag = StringField(lazy_gettext('Tag'), render_kw={"placeholder": lazy_gettext("Classification tags (comma separated)")})
    description = TextAreaField(lazy_gettext('Description'), render_kw={"placeholder": lazy_gettext("Detailed information about the key")})
    api_key_add_submit = SubmitField(lazy_gettext("Add"))


class APIKeyMod(APIKeyAdd):
    api_key_id = StringField(lazy_gettext('API Key ID'), validators=[DataRequired()])
    api_key_mod_submit = SubmitField(lazy_gettext("Modify"))
    api_key_delete = SubmitField(lazy_gettext("Delete"))
    user_delete = SubmitField(lazy_gettext('Delete'))


#
# Settings (Pi)
#

class SettingsPi(FlaskForm):
    pigpiod_state = StringField(lazy_gettext('pigpiod Status'), widget=widgets.HiddenInput())
    enable_i2c = SubmitField(lazy_gettext('Enable I2C'))
    disable_i2c = SubmitField(lazy_gettext('Disable I2C'))
    enable_one_wire = SubmitField(lazy_gettext('Enable 1-Wire'))
    disable_one_wire = SubmitField(lazy_gettext('Disable 1-Wire'))
    enable_serial = SubmitField(lazy_gettext('Enable Serial Hardware'))
    disable_serial = SubmitField(lazy_gettext('Disable Serial Hardware'))
    enable_serial_console = SubmitField(lazy_gettext('Enable Serial Login Shell'))
    disable_serial_console = SubmitField(lazy_gettext('Disable Serial Login Shell'))
    enable_spi = SubmitField(lazy_gettext('Enable SPI'))
    disable_spi = SubmitField(lazy_gettext('Disable SPI'))
    enable_ssh = SubmitField(lazy_gettext('Enable SSH'))
    disable_ssh = SubmitField(lazy_gettext('Disable SSH'))
    hostname = StringField(lazy_gettext('Hostname'))
    change_hostname = SubmitField(lazy_gettext('Change Hostname'))
    pigpiod_sample_rate = StringField(lazy_gettext('pigpiod Sample Rate Settings'))
    change_pigpiod_sample_rate = SubmitField(lazy_gettext('Apply'))


#
# Settings (Diagnostic)
#

class SettingsDiagnostic(FlaskForm):
    delete_dashboard_elements = SubmitField(lazy_gettext('Delete All Dashboard Elements'))
    delete_inputs = SubmitField(lazy_gettext('Delete All Inputs'))
    delete_notes_tags = SubmitField(lazy_gettext('Delete All Notes and Note Tags'))
    delete_outputs = SubmitField(lazy_gettext('Delete All Outputs'))
    delete_functions = SubmitField(lazy_gettext('Delete All Functions'))
    delete_settings_database = SubmitField(lazy_gettext('Delete Settings Database'))
    delete_file_dependency = SubmitField(lazy_join(lazy_gettext('Delete File'), ': .dependency'))
    delete_file_upgrade = SubmitField(lazy_join(lazy_gettext('Delete File'), ': .upgrade'))
    recreate_influxdb_db_1 = SubmitField(lazy_gettext('Recreate InfluxDB 1.x Database'))
    recreate_influxdb_db_2 = SubmitField(lazy_gettext('Recreate InfluxDB 2.x Database'))
    reset_email_counter = SubmitField(lazy_gettext('Reset Email Counter'))
    install_dependencies = SubmitField(lazy_gettext('Install Required Packages'))
    regenerate_widget_html = SubmitField(lazy_gettext('Regenerate Widget HTML'))
    upgrade_master = SubmitField(lazy_gettext('Master Upgrade Settings'))

#
# Settings (Custom UI)
#

class SettingsCustomUI(FlaskForm):
    brand_display = StringField(lazy_gettext('Brand Display'))
    title_display = StringField(lazy_gettext('Title Display'))
    hostname_override = StringField(lazy_gettext('Brand Text'))
    brand_image = FileField(lazy_gettext('Brand Image'))
    brand_image_height = IntegerField(lazy_gettext('Brand Image Height'))
    favicon_display = StringField(lazy_gettext('Favicon Display'))
    brand_favicon = FileField(lazy_gettext('Favicon Image'))
    custom_css = StringField(lazy_gettext('Custom CSS'), widget=TextArea())
    custom_layout = StringField(lazy_gettext('Custom Layout'), widget=TextArea())

    brand_primary = StringField(lazy_gettext('Brand Primary'), default=THEME_DEFAULTS.get('brand_primary', '#13261B'), render_kw={"type": "color"})
    brand_secondary = StringField(lazy_gettext('Brand Secondary'), default=THEME_DEFAULTS.get('brand_secondary', '#5E6B64'), render_kw={"type": "color"})
    brand_accent = StringField(lazy_gettext('Brand Accent'), default=THEME_DEFAULTS.get('brand_accent', '#F3F6F5'), render_kw={"type": "color"})
    text_color_primary = StringField(lazy_gettext('Text Color Primary'), default=THEME_DEFAULTS.get('text_color_primary', '#13261B'), render_kw={"type": "color"})
    text_color_secondary = StringField(lazy_gettext('Text Color Secondary'), default=THEME_DEFAULTS.get('text_color_secondary', '#5E6B64'), render_kw={"type": "color"})
    text_color_tertiary = StringField(lazy_gettext('Text Color Tertiary'), default=THEME_DEFAULTS.get('text_color_tertiary', '#FFFFFF'), render_kw={"type": "color"})
    bd_primary = StringField(lazy_gettext('BG Primary'), default=THEME_DEFAULTS.get('bd_primary', '#FFFFFF'), render_kw={"type": "color"})
    # 2026-09-09 #F3F6F5 -> #e0e6e3. 테두리를 걷어내면(ui-guide §2-2) 카드와
    # 바닥은 밝기 차이만으로 구분되는데, 흰색과 명도차가 3 정도라 그 역할을
    # 못 했다 — 선이 있었기 때문에 여태 드러나지 않았을 뿐이다.
    bd_secondary = StringField(lazy_gettext('BG Secondary'), default=THEME_DEFAULTS.get('bd_secondary', '#e0e6e3'), render_kw={"type": "color"})
    bd_control = StringField(lazy_gettext('Control Surface'), default=THEME_DEFAULTS.get('bd_control', '#F3F6F5'), render_kw={"type": "color"})
    bg_active = StringField(lazy_gettext('BG Active'), default=THEME_DEFAULTS.get('bg_active', '#D1D5D5'), render_kw={"type": "color"})
    bg_inactive = StringField(lazy_gettext('BG Inactive'), default=THEME_DEFAULTS.get('bg_inactive', '#F3F6F5'), render_kw={"type": "color"})
    # 장치 offline/응답없음(comm_fault) 카드 배경 — 기존 --bg-pause/--aot-bg-pause
    # 토큰을 노출한 것(입력/출력/함수 카드, PID, 시퀀스 위젯 "오프라인" 표시 등
    # 이미 전역에서 소비 중이었으나 custom_ui 미노출 상태였다).
    bg_warning = StringField(lazy_gettext('Warning State'), default=THEME_DEFAULTS.get('bg_warning', '#989E9E'), render_kw={"type": "color"})
    # 출력/입력 "채널 행"(카드 안의 개별 채널)의 켜짐/꺼짐 배경 — --bg-active/
    # --bg-inactive(카드 전체 하이라이트)와는 다른 토큰(--bg-on/--bg-off)이라
    # 별도 필드다. 시설 위젯·센서 라벨의 표면색으로도 재사용된다.
    bg_on = StringField(lazy_gettext('Channel On'), default=THEME_DEFAULTS.get('bg_on', '#B5BABA'), render_kw={"type": "color"})
    bg_off = StringField(lazy_gettext('Channel Off'), default=THEME_DEFAULTS.get('bg_off', '#F3F6F5'), render_kw={"type": "color"})
    # 명령 전송 후 장치 확인 대기 중 배경(--bg-hold). PID 유지 버튼(bg_btn_hold,
    # --aot-btn-bg-hold)과는 다른 토큰이니 혼동 금지.
    bg_pending = StringField(lazy_gettext('Pending'), default=THEME_DEFAULTS.get('bg_pending', '#F0AD4E'), render_kw={"type": "color"})
    bg_fault = StringField(lazy_gettext('Unresponsive'), default=THEME_DEFAULTS.get('bg_fault', '#FBE7E7'), render_kw={"type": "color"})
    # "실행 중이지만 확인 불가"(comm_capable=false 이면서 on) 장치를 표시하는 틴트.
    # aot-output-state.js paintUnverifiedRunning()이 채널 행에 인라인
    # !important 로 강제 적용해 bg_on/bg_off 를 덮어쓴다 — 지금까지 하드코딩
    # 이라 사용자가 "다른 색이 강제 적용된다"고 느꼈던 원인.
    # 2026-08-04: 무응답(comm_fault) 이름 강조(paintNameWarning)는 여기서
    # 분리해 tint_danger_* 로 옮겼다. 이 필드 이름이 "확인 불가" 하나만
    # 가리키는데 두 상태가 같이 매달려 있어, 그 뜻대로 색을 고른 사용자에게서
    # 무응답 장치가 초록(#B8DBC7)으로 강조되는 결과가 나왔다.
    tint_warning_bg = StringField(lazy_gettext('Unverified Running Tint'), default=THEME_DEFAULTS.get('tint_warning_bg', '#FFF3E2'), render_kw={"type": "color"})
    tint_warning_fg = StringField(lazy_gettext('Unverified Running Tint Text'), default=THEME_DEFAULTS.get('tint_warning_fg', '#94650A'), render_kw={"type": "color"})
    color_success = StringField(lazy_gettext('Success'), default=THEME_DEFAULTS.get('color_success', '#96C064'), render_kw={"type": "color"})
    color_warning = StringField(lazy_gettext('Warning'), default=THEME_DEFAULTS.get('color_warning', '#FEA60B'), render_kw={"type": "color"})
    color_danger = StringField(lazy_gettext('Danger'), default=THEME_DEFAULTS.get('color_danger', '#DF5353'), render_kw={"type": "color"})
    color_info = StringField(lazy_gettext('Info'), default=THEME_DEFAULTS.get('color_info', '#029ACF'), render_kw={"type": "color"})
    tint_success_bg = StringField(lazy_gettext('Success Tint'), default=THEME_DEFAULTS.get('tint_success_bg', '#EEF6E6'), render_kw={"type": "color"})
    tint_success_fg = StringField(lazy_gettext('Success Tint Text'), default=THEME_DEFAULTS.get('tint_success_fg', '#557A30'), render_kw={"type": "color"})
    tint_danger_bg = StringField(lazy_gettext('Danger Tint'), default=THEME_DEFAULTS.get('tint_danger_bg', '#FBE7E7'), render_kw={"type": "color"})
    tint_danger_fg = StringField(lazy_gettext('Danger Tint Text'), default=THEME_DEFAULTS.get('tint_danger_fg', '#B23B3B'), render_kw={"type": "color"})
    tint_info_bg = StringField(lazy_gettext('Info Tint'), default=THEME_DEFAULTS.get('tint_info_bg', '#E7F4FB'), render_kw={"type": "color"})
    tint_info_fg = StringField(lazy_gettext('Info Tint Text'), default=THEME_DEFAULTS.get('tint_info_fg', '#06709B'), render_kw={"type": "color"})
    bg_llm = StringField(lazy_gettext('BG LLM Badge'), default=THEME_DEFAULTS.get('bg_llm', '#6277C7'), render_kw={"type": "color"})
    bg_mcp = StringField(lazy_gettext('BG MCP Badge'), default=THEME_DEFAULTS.get('bg_mcp', '#64C762'), render_kw={"type": "color"})
    # 2026-07 통합: bg_upgrade(nav 배지) + bg_btn_upgrade(버튼) — 둘 다 같은
    # '업그레이드 알림' 개념이라 하나로. color-system.md §3-2 참조.
    # 2026-07 통합: bd_tertiary + bd_btn_primary + bg_btn_active — 전부
    # '채워진 주 버튼 배경'을 가리키던 별개 필드였다(color-system.md §3-2).
    btn_primary_bg = StringField(lazy_gettext('Primary Button Background'), default=THEME_DEFAULTS.get('btn_primary_bg', '#13261B'), render_kw={"type": "color"})
    # 2026-07 통합: bd_btn_secondary + bg_btn_inactive.
    btn_secondary_bg = StringField(lazy_gettext('Secondary Button Background'), default=THEME_DEFAULTS.get('btn_secondary_bg', '#5E6B64'), render_kw={"type": "color"})
    # ON/OFF 는 장치 상태 표시라 주/보조 버튼과 값이 달라지는 게 자연스러워
    # 통합하지 않고 별도 필드로 남겼다.
    bg_btn_on = StringField(lazy_gettext('Btn BG On'), default=THEME_DEFAULTS.get('bg_btn_on', '#13261B'), render_kw={"type": "color"})
    bg_btn_off = StringField(lazy_gettext('Btn BG Off'), default=THEME_DEFAULTS.get('bg_btn_off', '#5E6B64'), render_kw={"type": "color"})
    bg_btn_pause = StringField(lazy_gettext('Btn BG Pause'), default=THEME_DEFAULTS.get('bg_btn_pause', '#989E9E'), render_kw={"type": "color"})
    toggle_track_off = StringField(lazy_gettext('Toggle Track Off'), default=THEME_DEFAULTS.get('toggle_track_off', '#DDDDDD'), render_kw={"type": "color"})
    bd_divider = StringField(lazy_gettext('Divider Line'), default=THEME_DEFAULTS.get('bd_divider', '#DDDDDD'), render_kw={"type": "color"})
    bd_divider_soft = StringField(lazy_gettext('Divider Line (Soft)'), default=THEME_DEFAULTS.get('bd_divider_soft', '#f0f0f0'), render_kw={"type": "color"})
    ai_surface_bg = StringField(lazy_gettext('AI Card Surface'), default=THEME_DEFAULTS.get('ai_surface_bg', '#13261B'), render_kw={"type": "color"})
    ai_surface_fg = StringField(lazy_gettext('AI Card Text'), default=THEME_DEFAULTS.get('ai_surface_fg', '#FFFFFF'), render_kw={"type": "color"})
    bg_btn_hold = StringField(lazy_gettext('Btn BG Hold'), default=THEME_DEFAULTS.get('bg_btn_hold', '#D1D5D5'), render_kw={"type": "color"})
    bd_btn_border = StringField(lazy_gettext('Btn Border Base'), default=THEME_DEFAULTS.get('bd_btn_border', '#B6BABA'), render_kw={"type": "color"})
    # 측정 밴드 5색 (--aot-band-1..5, 차가움→적정→뜨거움)
    band_1 = StringField(lazy_gettext('Band 1 (Very Low)'), default=THEME_DEFAULTS.get('band_1', '#2DB4FF'), render_kw={"type": "color"})
    band_2 = StringField(lazy_gettext('Band 2 (Low)'), default=THEME_DEFAULTS.get('band_2', '#54BCC1'), render_kw={"type": "color"})
    band_3 = StringField(lazy_gettext('Band 3 (Optimal)'), default=THEME_DEFAULTS.get('band_3', '#32c85a'), render_kw={"type": "color"})
    band_4 = StringField(lazy_gettext('Band 4 (High)'), default=THEME_DEFAULTS.get('band_4', '#FEAE5F'), render_kw={"type": "color"})
    band_5 = StringField(lazy_gettext('Band 5 (Very High)'), default=THEME_DEFAULTS.get('band_5', '#CF5C58'), render_kw={"type": "color"})
    # 차트 시리즈 앞 6색 (GRAPH_SERIES_PALETTE 공통 구간)
    chart_1 = StringField(lazy_gettext('Chart Series 1'), default=THEME_DEFAULTS.get('chart_1', '#FEA60B'), render_kw={"type": "color"})
    chart_2 = StringField(lazy_gettext('Chart Series 2'), default=THEME_DEFAULTS.get('chart_2', '#8BC1C1'), render_kw={"type": "color"})
    chart_3 = StringField(lazy_gettext('Chart Series 3'), default=THEME_DEFAULTS.get('chart_3', '#93B261'), render_kw={"type": "color"})
    chart_4 = StringField(lazy_gettext('Chart Series 4'), default=THEME_DEFAULTS.get('chart_4', '#F4D624'), render_kw={"type": "color"})
    chart_5 = StringField(lazy_gettext('Chart Series 5'), default=THEME_DEFAULTS.get('chart_5', '#DF5353'), render_kw={"type": "color"})
    chart_6 = StringField(lazy_gettext('Chart Series 6'), default=THEME_DEFAULTS.get('chart_6', '#008DDE'), render_kw={"type": "color"})

    settings_custom_ui_save = SubmitField(lazy_gettext('Save'))


class SettingsChirpStack(FlaskForm):
    """ChirpStack LNS connection + device registration actions."""
    chirpstack_grpc_server = StringField(lazy_gettext('ChirpStack gRPC Server'))
    # API token is selected from the system API Keys store (Settings > API Keys),
    # not pasted here. choices are populated in the route from APIKey records.
    chirpstack_api_token = SelectField(lazy_gettext('API Token'), choices=[], validators=[Optional()])
    chirpstack_mqtt_host = StringField(lazy_gettext('MQTT Broker Host'))
    chirpstack_mqtt_port = IntegerField(lazy_gettext('MQTT Broker Port'))
    save_conn = SubmitField(lazy_gettext('Save Connection'))
    refresh = SubmitField(lazy_gettext('Refresh Devices'))
    # Hidden fields populated by the per-device register buttons
    action = StringField()      # 'add_input' | 'add_output' | 'assign_scheduler'
    dev_eui = StringField()
    dev_name = StringField()
    scheduler_id = StringField()  # target scheduler unique_id ('' = unassign)
