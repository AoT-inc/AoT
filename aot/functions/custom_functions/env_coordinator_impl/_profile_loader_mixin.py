# coding=utf-8
"""
_profile_loader_mixin.py — ProfileLoaderMixin: _reload_profiles().
"""

import json
from typing import Any, Callable

from aot.databases.models import Actions, Output
from aot.utils.database import db_retrieve_table_daemon

from aot.functions.utils.env_control.effect_functions import build_effect_model
from aot.functions.utils.env_control.group_expander import expand_group_commands
from aot.functions.utils.env_control.types import (
    ActuatorGroup, ActuatorProfile, CmdConstraints, ManualLockState,
    parse_disabled_actuators,
)

from ._function_info import _FACILITY_SLOT_KIND, _KIND_CAPABILITIES

_K_PRIMARY = {
    'opening':      'K_OPENING_T',
    'cooler':       'K_COOLER_T',
    'heater':       'K_HEATER_T',
    'fogger':       'K_FOG_RH',
    'co2_injector': 'K_CO2_INJ',
    'shade':        'K_SHADE_T',
    # ⚠ 효과 함수가 읽는 키는 `K_CURTAIN_U` 다(보온커튼은 외피 열교환 계수 U).
    #   예전에 `K_CURTAIN_T` 로 적어 수동 K 오버라이드가 조용히 무시됐다.
    'curtain':      'K_CURTAIN_U',
    'lighting':     'K_LIGHT_PPFD',
}

# kind 별 전력 소비 기본값 (kW at 100%). 에너지 비용 계산에 사용.
# 종류별 기본 kW — 정본은 `env_control.energy`(PI 비용 순서와 MPC 에너지 항이 함께 쓴다).
from aot.functions.utils.env_control.energy import KIND_DEFAULT_KW as _KIND_RATED_KW  # noqa: E402

# kind 별 배기팬 기본 정격 풍량 (m³/h). rated_m3h 미설정 시 fallback.
_KIND_DEFAULT_RATED_M3H = {
    'exhaust_fan':  3000.0,
    'intake_fan':   3000.0,
    'circulation_fan': 1500.0,
}

# kind 별 idle/안전 기본 개도(%). 규약: 100=열림, 0=닫힘.
# 스크린(보온커튼·차광막)은 할 일 없을 때 '걷힘(100=열림)'이 안전 — 닫으면(0)
# 단열/차광이 켜져 더운 낮에 열을 가두거나 빛을 막는다. 능동 배치(보온·차광)는
# 제어 법칙·안전게이트(폭염/한파)가 필요 시 명령한다. 개구부·팬은 0(닫힘/OFF).
# @manual ai/env-control#actuators-safe-default
_KIND_SAFE_DEFAULT = {
    'curtain': 100.0,
    'shade':   100.0,
}
# @manual-end


# @manual ai/env-control#actuators-safe-default
def _resolve_safe_default_pct(opts: dict, existing_default: 'float | None',
                               kind: str) -> float:
    """`env_actuator` 액션의 `safe_default_pct` 를 해석한다.

    ⚠ 이 필드는 액션 폼에서 빠졌다(예전 P2-3 시절 남은 옵션). 그래서
    `opts.get('safe_default_pct')` 는 이제 사실상 항상 없는 값이다 — `0.0` 을
    기본값으로 두고 무조건 덮어쓰면, 병합 때마다 시설 도면에서 자동 발견된
    안전 위치(보온커튼·차광막 = 100, 걷힘)를 0(닫힘)으로 지운다. 정전·통신
    두절 시 가야 할 자리가 뒤집히는 안전 사고다.

    값이 없으면(폼에 없거나 빈 문자열) **덮어쓰지 않는다** — 병합이면 기존
    프로필의 값을, 신규면 kind 별 안전 기본값을 그대로 쓴다. 폼이 나중에
    되살아나 실제 값을 보내면 그 값이 그대로 이긴다.
    """
    raw = opts.get('safe_default_pct')
    if raw not in (None, ''):
        return float(raw)
    if existing_default is not None:
        return existing_default
    return _KIND_SAFE_DEFAULT.get(kind, 0.0)


# 습윤형 분무기 기본 펄스 도징 (육묘장 모드가 꺼져 있을 때).
# 잎을 적시는 분무기를 개도(%)로 연속 변조하면 사이클의 절반을 계속 뿌리게 되어
# 잎이 마를 틈이 없다. 이는 육묘가 아닌 시설에서도 병해 유발 조건이므로 기본값
# 자체를 펄스로 둔다. 육묘장 모드는 여기서 더 조인다(짧게, 더 긴 건조).
# @manual ai/env-control#settings-hvac
_FOG_DEFAULT_MAX_ON_SEC  = 30.0
_FOG_DEFAULT_MIN_OFF_SEC = 180.0
# @manual-end


# 실외 센서가 하나라도 연결돼 있으면 있어야 할 채널.
# 없으면 `ext_context_fallback` 이 **실외=실내로 지어낸다** — 그러면 내외 차가
# 0 이라 환기 무익 판정이 서서 창이 닫히고, 풍향은 기본 0°(정북)로 들어가
# 북향이 아닌 측창이 영구 leeward 가 된다. 화면은 "기상대 연결됨" 으로 보이고
# 제어는 지어낸 숫자로 도는데 **아무 경고도 없었다**(2026-08-26 イチゴ: 기상대에
# `light` 채널 하나만 묶여 있었고 온도·습도·풍속·풍향이 전부 null 이었다).
_OUTDOOR_REQUIRED_MTYPES = {
    'temperature':    '실외 온도',
    'humidity':       '실외 습도',
    'wind_speed':     '풍속',
    'wind_direction': '풍향',
}


def _missing_outdoor_channels(sensors_outdoor: list) -> list:
    """실외 센서는 붙었는데 채널이 안 묶인 것들의 한국어 이름.

    실외 센서 자체가 하나도 없으면 빈 목록이다 — 그건 "실외를 안 쓰는 설치" 라
    정상이고, 여기서 경고하면 노이즈가 된다. 경고할 값이 있는 경우는
    **연결해 놓고 반만 묶은** 상태 하나뿐이다.
    """
    if not sensors_outdoor:
        return []
    have = {(s.get('measurement_type') or '').strip()
            for s in sensors_outdoor}
    return [label for mtype, label in _OUTDOOR_REQUIRED_MTYPES.items()
            if mtype not in have]


def _is_wetting_fog(kind: str, capacity_meta: dict, *, conservative=True) -> bool:
    """잎을 적시는 분무기인가 — safety_gates.is_wetting_fogger 와 같은 기준.

    프로필을 만들기 *전에* 판정해야 하므로 ActuatorProfile 대신 kind 와
    capacity_meta 로 본다.

    ## "노즐 정보 없음" 의 뜻은 **부르는 자리에 따라 다르다** (2026-08-26)

    `conservative=True`(기본) 는 **안전 판정용**이다 — 일소 잠금처럼 "모르면
    잠근다" 가 옳은 자리. 잎이 타는 것보다 분무를 못 하는 편이 낫다.

    `conservative=False` 는 **기능을 빼는 판정용**이다. 거기서 "모르면 습윤" 은
    뜻이 정반대가 된다 — 노즐을 모른다는 이유로 가습기를 환경 제어에서 통째로
    빼면, 시설에 가습기가 있는데도 코디네이터가 "이를 조절할 장치가 없습니다"
    라고 보고한다(2026-08-26 영양 육묘장 실측).

    ⚠ 그리고 이 자리에서는 **모르는 것이 아니다.** 관수 계열은 스프링클러가
      하나라도 있어야 'fogger' 로 등록되므로(`_irrigation_actuator_kind`),
      노즐 요약은 반드시 붙어 있다. 노즐이 비어 있는 fogger 는 설비 팔레트로
      놓은 **가습기 그 자체**다 — 관수 노즐이 아니라 습윤 여부를 물을 대상이
      아니다.
    """
    if kind != 'fogger':
        return False
    nozzle = (capacity_meta or {}).get('nozzle')
    if nozzle is None:
        return conservative
    return bool(nozzle.get('wetting'))


# @manual ai/env-control#settings-hvac
def _fog_excluded_from_env(coordinator: Any, kind: str, capacity_meta: dict) -> bool:
    """이 분무기를 환경 제어 대상에서 통째로 뺄지.

    관수와 가습을 한 장치로 처리하는 시설이 있다. 그런 노즐은 관수용으로
    설계돼 있어 1회 살수가 가습에 필요한 양보다 훨씬 많은데, 코디네이터가
    가습용으로 쓰면 짧은 펄스를 하루에도 수십 번 반복하게 된다. 그 얕은
    수막은 흘러내리지 못하고 잎에서 그대로 말라 물에 녹아 있던 성분을
    잎 위에 남긴다(아침에 흠뻑 주면 흘러내리며 오히려 씻긴다).

    이 옵션을 끄면 코디네이터가 해당 액추에이터의 **프로필 자체를 만들지
    않는다.** 명령을 0 으로 보내는 게 아니라 아예 만들지 않는 것이 핵심이다 —
    조율기는 명령을 못 받은 프로필에 safe_default(분무기는 0.0) 를 채워 넣고,
    습윤형 분무기는 펄스 도징 대상이라 디스패치 데드밴드도 면제되므로,
    프로필이 남아 있으면 매 사이클 output_off 가 나가 별도 관수 제어를
    10 분 안에 꺼버린다.

    고압 미세포그(비습윤)와 그 외 액추에이터는 영향받지 않는다.
    """
    # ⚠ **여기서는 보수적 판정을 쓰지 않는다**(위 `_is_wetting_fog` 주석).
    #   기능을 빼는 자리라 "모르면 습윤" 이 곧 "모르면 가습 수단을 없앤다" 가
    #   된다. 노즐이 없는 fogger 는 설비 팔레트의 가습기이지 관수 노즐이 아니다.
    if not _is_wetting_fog(kind, capacity_meta, conservative=False):
        return False
    val = getattr(coordinator, 'use_wetting_fog_for_humidity', True)
    if val is None:
        return False        # 미설정 = 기본값(사용) — 종전 동작 유지
    return not bool(val)


# @manual ai/env-control#settings-hvac
def _fog_pulse_constraints(coordinator: Any, kind: str, capacity_meta: dict) -> dict:
    """습윤형 분무기에 적용할 관수식 펄스 도징 파라미터.

    가습량을 펄스 폭이 아니라 펄스 빈도로 조절한다 — 관수가 일정 간격으로
    정량을 주는 방식과 같다. 드립·고압 미세포그(비습윤)에는 적용하지 않는다.

    Returns:
        CmdConstraints 키워드 dict (미적용이면 빈 dict)
    """
    if not _is_wetting_fog(kind, capacity_meta):
        return {}
    # **`nursery_mode` 로 가르지 않는다** (2026-08-30).
    #
    # 이 두 값은 "분무 빈도" 축(`misting_care`)이 단계마다 심는 것이고, 그
    # 축은 육묘부터 성체까지 **모든 단계**에서 쓴다. 예전에는 여기서
    # `nursery_mode` 가 False 면 축이 심어 둔 값을 무시하고 기본값으로
    # 돌아갔다 — 육묘 모드를 "드물게" 한 단계에만 두는 순간, 보통·자주·
    # 아주 자주를 고른 사람의 설정이 조용히 안 먹는다.
    #
    # 미설정이면 종전 기본값 그대로다(업그레이드로 달라지는 설치 없음).
    return {
        'max_on_sec':  float(
            getattr(coordinator, 'nursery_max_on_sec', None)
            or _FOG_DEFAULT_MAX_ON_SEC),
        'min_off_sec': float(
            getattr(coordinator, 'nursery_min_off_sec', None)
            or _FOG_DEFAULT_MIN_OFF_SEC),
    }


# @manual ai/env-control#actuators
def _build_cost_fn(
        kind: str, base_cost: float,
        capacity_meta: dict) -> Callable[[dict, float], float]:
    """env·pct 를 실제로 사용하는 cost_fn 생성.

    에너지 비용 = rated_kW × (pct/100) × elec_price_per_kWh (kWh/cycle 근사).
    wear_cost = 명령 변화에 비례 (cycle_sec 없이 pct 비례 근사).
    총 비용 = base_cost + energy_cost. 낮을수록 helpers 정렬에서 우선.
    """
    # 전기 kW(채널 전기소모량 × 사용 전압) → 설비 정격 → 종류 기본값 — `energy.actuator_kw`.
    # ⚠ capacity_meta 를 **나중에 읽는다** — 전기 kW 는 프로필을 만든 뒤 붙는다
    #   (`_attach_electric_kw`). 만들 때 값을 고정하면 그 값이 영영 안 들어간다.
    from aot.functions.utils.env_control.energy import actuator_kw

    def cost_fn(env: dict, pct: float) -> float:
        elec = float(env.get('elec_price_per_kWh', 1.0) or 1.0)
        energy = actuator_kw(kind, capacity_meta) * (pct / 100.0) * elec
        return base_cost + energy

    return cost_fn


# @manual ai/env-control#settings-facility
def _bay_capacity_fraction(bay_slices, bay_id):
    """구역 하나가 시설에서 차지하는 **폭 비율** → float|None.

    구역은 bay 범위를 병합해 만들 수 있어 폭이 제각각이다. 개수로 나누면
    (`1 / bay 수`) 병합 구역의 체적·외피·환기 면적이 통째로 틀어진다 —
    4동 중 A(1~3동)·B(4동)라면 실제 3:1 이 1:1 이 된다.

    분모는 **모든 구역 폭의 합**이다. 시설 전폭을 쓰면 단동 연립의 동 사이
    간격(spacing)이 분모에 섞이는데, 나누려는 것은 실내이지 틈이 아니다.
    합을 쓰면 조각들의 비율이 정확히 1.0 으로 닫힌다.

    폭을 알 수 없으면(옛 슬라이스·계산 실패) **None** 을 돌려준다 — 0 이나 1 을
    지어내면 그 구역만 조용히 다른 크기로 제어된다.
    """
    def _w(sl):
        try:
            w = float(sl.get('x_max')) - float(sl.get('x_min'))
        except (TypeError, ValueError):
            return None
        return w if w > 0 else None

    total = 0.0
    mine = None
    for sl in (bay_slices or []):
        w = _w(sl)
        if w is None:
            return None
        total += w
        if sl.get('id') == bay_id:
            mine = w
    if mine is None or total <= 0:
        return None
    return mine / total


def _paired_outside_facility_scope(candidate_ids, facility_uuid, my_geo_id) -> set:
    """시설이 정해진 코디네이터의 자동 발견에서 뺄 actuator_paired 출력 id.

    자동 발견은 DB 전체의 paired 출력을 훑는다. 다른 시설 소유·다른 지도의
    마커는 앞의 두 판정이 이미 걸렀지만, **어느 시설에도 매이지 않고 지도에도
    없는 출력**(시험용 `TEST 측창` 따위, 바인딩이 모두 끝난 옛 장치)은 둘 다
    비껴가 시설 코디네이터에 줄줄이 편입됐다 — 김제 스냅숏에서 6개. 시설에
    없는 장치라 환경이 반응하지 않는데도 매 사이클 개도 명령이 나간다.

    시설을 정한 코디네이터는 **"내 시설 것" 이라는 증거가 있는 출력만** 데려온다.

      * 내 시설의 fitting/actuator 슬롯에 현재 바인딩이 있다
        (시설 경로가 이미 등록하므로 여기까지 오면 비활성·구역 밖으로 뺀 것 —
        `by_id`·`bay_excluded_ids`·`disabled_actuators` 가 그 판단을 이어받는다)
      * 내 시설의 지도에 마커가 있다 (`7401dace9` 가 정한 기준)

    다른 시설의 슬롯에 현재 바인딩이 있으면 마커가 내 지도에 있어도 남의 것이다.
    시설을 안 정한 코디네이터(수동 설치)는 이 판정을 받지 않는다 — 호출하지 않는다.
    """
    ids = {c for c in (candidate_ids or []) if c}
    if not ids or not facility_uuid:
        return set()
    from aot.space.device_binding import shapes_for_devices
    from aot.databases.models import GeoBinding

    mine, elsewhere = set(), set()
    prefix = facility_uuid + ':'
    for dev, sid in (GeoBinding.query.with_entities(
            GeoBinding.device_id, GeoBinding.spatial_id).filter(
            GeoBinding.device_id.in_(ids),
            GeoBinding.spatial_kind.in_(('fitting', 'actuator')),
            GeoBinding.valid_to.is_(None)).all()):
        (mine if sid.startswith(prefix) else elsewhere).add(dev)

    on_my_map = set()
    if my_geo_id:
        for dev, shapes in shapes_for_devices(ids - mine - elsewhere).items():
            if any(s.geo_id == my_geo_id for s in shapes):
                on_my_map.add(dev)
    return ids - mine - on_my_map


class ProfileLoaderMixin:
    """Mixin: actuator profile loading from facility, paired outputs, and manual actions."""

    # ── 형제 코디네이터가 이미 맡은 구역 ───────────────────────────────────
    # 같은 시설에 구역을 정한 코디네이터가 따로 돌고 있으면, 구역을 안 정한
    # 이 코디네이터는 그 구역 장치를 건드리면 안 된다. 안 그러면 같은 장치에
    # 두 코디네이터가 다른 명령을 낸다.
    #
    # ⚠ **자기 자신은 뺀다.** 안 빼면 구역을 정한 코디네이터가 자기 구역을
    #   "남이 맡았다" 로 읽는다 — 그런데 이 함수는 구역을 안 정한 쪽에서만
    #   불리므로 실제로는 걸리지 않는다. 그래도 조건을 남겨 둔다: 나중에
    #   호출부가 늘면 그때 조용히 틀린다.
    def _bays_claimed_by_siblings(self, facility_uuid: str) -> set:
        if not facility_uuid:
            return set()
        try:
            from aot.databases.models import CustomController
            rows = db_retrieve_table_daemon(CustomController)
            mine = getattr(self, 'unique_id', None)
            claimed = set()
            for row in (rows.all() if hasattr(rows, 'all') else rows):
                if row.unique_id == mine or not row.is_activated:
                    continue
                if (row.device or '') != 'env_coordinator':
                    continue
                opts = json.loads(row.custom_options or '{}')
                # ⚠ 저장되는 키는 `geo_facility_id` 다. 속성 이름
                #   (`self.geo_facility_id_device_id`)은 select_device 옵션이
                #   붙이는 접미사라 **DB 키와 다르다** — 속성 이름으로 조회하면
                #   언제나 빈 손이라 이 판정이 통째로 죽는데, 증상은 "형제가
                #   없다" 와 구분되지 않는다(2026-08-26 실측).
                linked = (opts.get('geo_facility_id')
                          or opts.get('geo_facility_id_device_id') or '')
                if linked != facility_uuid:
                    continue
                scope = str(opts.get('bay_scope') or '').strip()
                if scope:
                    claimed.add(scope)
            return claimed
        except Exception:
            self.logger.debug('형제 코디네이터 조회 실패', exc_info=True)
            return set()

    # @manual ai/env-control#actuators, ai/env-control#settings-facility
    def _reload_profiles(self) -> None:
        """Hybrid loader: facility-derived profiles + manual env_actuator action profiles.

        Order:
          1. If geo_facility_id_device_id is set → load GeoFacility, iterate
             facility.actuators and build ActuatorProfile per slot with GIS metadata.
          2. Scan actuator_paired Output devices.
          3. Iterate env_actuator Actions and build/merge profiles.
          4. Parse ActuatorGroup definitions from GeoFacility.groups.
          5. Remove followers from _profiles (coordinator only routes leaders).
        """
        profiles = []
        channel_map = {}
        by_id = {}  # actuator_id → profile
        n_facility = 0
        # D1/D2: 초기화 (통합 데이터 없을 때 빈 상태 유지)
        self._vent_openings            = []
        self._facility_orientation_deg = 0.0
        self._sensors_resolved         = []
        self._sensors_resolved_outdoor = []
        self._sensors_forecast         = []  # facility weather_bindings → forecast Input 장치
        self._bay_scope_active         = None
        # 자동 제어에서 뺀 장치 목록 — 시설 경로(섹션 1)와 자동 발견(섹션 2)이 채운다.
        # 시설이 없거나 통합 적재가 실패한 사이클에 옛 목록이 남지 않게 비운다.
        self._excluded_actuators       = []
        # bay_scope 로 제외된 액추에이터 — 섹션 2(자동 발견)가 재등록하지 않도록 차단
        bay_excluded_ids: set = set()
        level_excluded_ids: set = set()
        n_manual_new = 0
        n_manual_merged = 0

        # ── 1. Facility-driven profiles (B2: via get_facility_integration) ─────
        # Uses the same normalized payload as the B1 HTTP endpoint so that
        # G1-accurate vent areas (fittings-authoritative) and fitting-level
        # actuator bindings are automatically reflected here.
        facility_uuid = self.geo_facility_id_device_id or ''
        integ = None  # 섹션 4(그룹 파싱) 에서도 재사용
        if facility_uuid:
            from aot.space.facility_integration import get_facility_integration
            from aot.space.facility_geo_helpers import shape_azimuth_area

            try:
                # get_facility_integration 은 Flask-SQLAlchemy Model.query 를 사용한다.
                # 데몬 스레드에서는 앱 컨텍스트가 없을 수 있으므로 기존 앱 참조로 컨텍스트를 열어 호출한다.
                from aot.databases.app_holder import run_in_app
                integ, integ_err = run_in_app(
                    lambda: get_facility_integration(facility_uuid, bypass_cache=True),
                    default=(None, 'Flask app context unavailable in daemon'))
            except Exception as _e:
                integ, integ_err = None, str(_e)

            if integ_err:
                self.logger.warning(
                    '_reload_profiles: integration load failed for "%s": %s',
                    facility_uuid, integ_err)
                integ = None

            if integ:
                # ── 시설 모형의 위층 장치 ─────────────────────────────────────
                # `control_view` 는 서버가 위층 장치를 뺀 값이다. 층을 모르는 옛 구역 제어에
                # 2층 센서가 섞이지 않게 한다. 모형이 없는 시설은 이 칸이 없어 아무것도 바뀌지
                # 않는다. integ 는 공유 dict 이므로 덮어쓰지 않고 새 dict 를 만든다.
                _control = integ.get('control_view') or {}
                if _control:
                    integ = dict(integ, **_control)
                    level_excluded_ids = set(_control.get('excluded_actuators') or [])
                    self.logger.info(
                        '_reload_profiles: 위층 장치 %d개는 제어에서 뺍니다',
                        len(level_excluded_ids))

                # ── Bay(구역) scope 검증 ──────────────────────────────────────
                # bay_scope 설정 시 해당 bay 귀속 센서/액추에이터만 사용한다.
                # integ 는 TTL 캐시 공유 dict 이므로 변형하지 않고 로컬 필터링.
                bay_scope = str(getattr(self, 'bay_scope', '') or '').strip()
                bays_avail = integ.get('bays') or []
                # ── 없는 구역을 가리키면 **시설 전체로 넓히지 않는다** ─────────
                # 예전에는 경고 한 줄만 남기고 `bay_scope = ''` 로 되돌려
                # 시설 전체를 잡았다. 사용자는 "이 구역만 제어한다" 고 믿는데
                # 실제로는 **온 시설의 장치를 건드린다** — 오타 하나나 구역
                # 이름 변경이 제어 범위를 통째로 넓히는 셈이다(2026-08-26).
                # 게다가 컨트롤러 로거는 기본이 ERROR 라 그 경고는 **아무 데도
                # 안 남는다**(`base_controller.py`).
                #
                # 넓히는 대신 **아무것도 맡지 않는다.** 둘 다 사용자가 원한 것이
                # 아니지만, 안 하는 쪽은 눈에 보이고(장치가 안 움직인다) 넓히는
                # 쪽은 안 보인 채 남의 구역을 조작한다.
                self._bay_scope_missing = None
                if bay_scope and not any(
                        b.get('id') == bay_scope for b in bays_avail):
                    self.logger.error(
                        '구역 "%s" 을(를) 시설 "%s" 에서 찾지 못했습니다 '
                        '(있는 구역: %s) — 이 코디네이터는 아무 장치도 맡지 '
                        '않습니다. 구역 이름을 확인하세요.',
                        bay_scope, facility_uuid,
                        [b.get('id') for b in bays_avail])
                    # ⚠ 파생 상태도 함께 비운다 — 하나라도 옛 값이 남으면
                    #   "프로필은 없는데 그룹·어댑터는 있다" 는 어긋난 상태가
                    #   되고, 다음 사이클이 그 위에서 돈다.
                    self._bay_scope_missing = bay_scope
                    self._bay_scope_active  = bay_scope
                    self._profiles     = []
                    self._sensors_resolved = []
                    self._vent_openings    = []
                    self._channel_map  = {}
                    self._actuator_idx = {}
                    self._by_id        = {}
                    self._groups       = []
                    return
                self._bay_scope_active = bay_scope or None

                # D1: 캐시 — 사이클마다 wind_biased_opening() 에 재사용
                self._vent_openings = integ.get('vent_openings') or []
                self._facility_orientation_deg = float(
                    ((integ.get('geometry_3d') or {}).get('orientation_deg')) or 0.0
                )
                # D2: 캐시 — _collect_internal() 에서 위치 가중 측정값 보완
                # bay_scope 시 해당 bay 귀속 실내 센서만 사용 (실외 센서는 시설 공통).
                self._sensors_resolved = [
                    s for s in (integ.get('sensors_resolved') or [])
                    if not bay_scope or s.get('bay_id') == bay_scope
                ]
                # 실외 센서 캐시 — _cycle_mixin 에서 T_ext/RH_ext 직접 판독
                self._sensors_resolved_outdoor = integ.get('sensors_outdoor') or []
                self._outdoor_missing = _missing_outdoor_channels(
                    self._sensors_resolved_outdoor)
                if self._outdoor_missing:
                    # ⚠ ERROR 로 남긴다. 입력·컨트롤러 로거는 log_level_debug 가
                    # 꺼져 있으면 ERROR 로 설정되므로(base_controller), warning 은
                    # 기본 설치에서 **아무 데도 안 남는다**.
                    self.logger.error(
                        '실외 센서가 연결돼 있는데 채널이 비어 있습니다: %s. '
                        '이 값들은 측정되지 않으며 제어기가 "실외=실내" 로 '
                        '지어냅니다 — 환기 판정·풍향 가중치가 그 위에서 돕니다. '
                        '시설 편집기에서 기상 센서의 해당 채널을 함께 선택하세요.',
                        ', '.join(self._outdoor_missing))
                # 기상/예보 바인딩 캐시 — forecast_feedforward 가 KMA 파일 대신 소비
                self._sensors_forecast = integ.get('sensors_forecast') or []

                capacity_meta_base = integ.get('capacity_meta') or {}
                # Stage 2: irrigation_summary → facility 전체 유량 캐시
                # VolumetricAdapter 가 flow_lpm 을 capacity_meta 에서 읽는다.
                irr_summary = integ.get('irrigation_summary') or {}
                irr_totals  = irr_summary.get('totals') or {}
                irr_flow_lpm = float(irr_totals.get('flow_lpm') or 0.0)
                capacity_meta = {
                    'volume_m3':           float(capacity_meta_base.get('volume_m3') or 0.0),
                    'u_effective':         float(capacity_meta_base.get('u_effective') or 0.0),
                    'envelope_m2':         float(capacity_meta_base.get('envelope_m2') or 0.0),
                    'vent_open_m2':        float(capacity_meta_base.get('vent_open_m2') or 0.0),
                    'vent_open_source':    capacity_meta_base.get('vent_open_source') or 'none',
                    # G3 보강: 일사 투과율 (shade/solar 효과 정규화)
                    'transmittance':       float(
                        capacity_meta_base.get('transmittance')
                        or (integ.get('computed') or {}).get('transmittance')
                        or 0.80
                    ),
                    # Stage 2: 시설 전체 관수 총 유량 (VolumetricAdapter / fogger physics)
                    'irrigation_flow_lpm': irr_flow_lpm,
                }
                gis_resolved = 0
                facility_name = integ.get('name') or facility_uuid
                actuators_list = integ.get('actuators_resolved') or []
                vent_source = capacity_meta.get('vent_open_source') or 'none'

                # ── 사용자가 자동 제어에서 뺀 장치 ─────────────────────────
                # 수리 중이거나 손으로 잡아 둔 장치를 계속 움직이면 사람이
                # 만지는 중에 돌 수 있고, 고장난 장치를 향해 적분이 쌓여 남은
                # 장치까지 이상하게 돈다.
                #
                # ⚠ **여기서 거른다** — 프로필을 만들기 전이다. 그래야 안전
                # 게이트까지 함께 빠진다(`_build_forced_commands` 는
                # `profiles` 를 순회한다). 뒤에서 명령만 막으면 게이트가 그
                # 장치를 계속 강제하는데, 수리 중인 장치야말로 아무것도
                # 보내면 안 된다. `vent_openings` 도 같이 걸러야 환기 능력
                # 계산이 없는 장치를 세지 않는다(bay_scope 와 같은 이유).
                #
                # ⚠ `getattr(..., None)` 로 감싸지 말 것. 옵션 선언이 사라지면
                # 여기서 AttributeError 로 드러나야 한다 — 폴백을 두면 제외가
                # 조용히 안 걸리고, 사용자는 화면에서 껐는데 왜 도는지 알 수
                # 없다(이 옵션을 만들 때 실제로 그 상태를 한 번 만들었다).
                disabled_ids = parse_disabled_actuators(self.disabled_actuators)
                # 기능 상태(`_refresh_capability`)가 "사람이 뺀 장치" 와 이름을
                # 말할 수 있게 걸러지기 **전에** 적어 둔다.
                self._actuator_names = {
                    ar.get('output_uuid'): (ar.get('output_name') or '')
                    for ar in actuators_list if ar.get('output_uuid')}
                self._excluded_actuators = [
                    {'name': ar.get('output_name') or (ar.get('output_uuid') or '')[:8],
                     'kind': ar.get('kind'), 'reason': 'disabled'}
                    for ar in actuators_list
                    if (ar.get('output_uuid') or '') in disabled_ids]
                if disabled_ids:
                    n_before_dis = len(actuators_list)
                    actuators_list = [
                        ar for ar in actuators_list
                        if (ar.get('output_uuid') or '') not in disabled_ids
                    ]
                    kept_ids = {ar.get('output_uuid') for ar in actuators_list}
                    self._vent_openings = [
                        op for op in self._vent_openings
                        if op.get('actuator_id') in kept_ids
                        or not op.get('actuator_id')
                    ]
                    # 조용히 빼지 않는다 — "왜 저 장치가 안 도나" 에 답할
                    # 근거가 로그에 있어야 한다. 사용자가 끈 것이므로 경고가
                    # 아니라 정보다.
                    self.logger.info(
                        "자동 제어 제외: %d개 (설정) — 남은 액추에이터 %d/%d",
                        n_before_dis - len(actuators_list),
                        len(actuators_list), n_before_dis)

                # ── Bay scope: 액추에이터 필터 + 물리량 bay 비례 축소 ──────────
                # 귀속 불가(bay_ids=[]) 액추에이터는 시설 공통으로 보고 제외 —
                # 같은 시설의 bay 코디네이터끼리 명령이 충돌하지 않도록 한다.
                if bay_scope:
                    n_before = len(actuators_list)
                    _all_act_ids = {
                        ar.get('output_uuid') for ar in actuators_list}
                    actuators_list = [
                        ar for ar in actuators_list
                        if bay_scope in (ar.get('bay_ids') or [])
                    ]
                    allowed_act_ids = {
                        ar.get('output_uuid') for ar in actuators_list}
                    bay_excluded_ids = _all_act_ids - allowed_act_ids
                    self._vent_openings = [
                        op for op in self._vent_openings
                        if op.get('actuator_id') in allowed_act_ids
                    ]
                    # ── 배분은 **폭 비율**이다, 개수가 아니다 (2026-08-26) ────
                    # 예전에는 `1 / bay 개수` 였는데, 구역은 bay 범위를 **병합**해
                    # 만들 수 있어 폭이 제각각이다(`compute_bay_slices` 가
                    # bay_start~bay_end 로 x_min/x_max 를 정확히 계산해 둔다).
                    # 4동 중 A(1~3동)·B(4동)로 나누면 실제 3:1 인 체적·외피·환기
                    # 면적이 1:1 로 배분됐다 — 좁은 구역은 열용량을 3배로 보고
                    # 과열을 못 잡고, 넓은 구역은 반대로 과잉 반응한다.
                    #
                    # 분모는 **모든 구역 폭의 합**이다(시설 전폭이 아니다).
                    # 단동 연립은 동 사이 간격(spacing)이 있어 전폭에는 그 틈이
                    # 섞이는데, 나누려는 것은 실내이지 틈이 아니다. 합을 쓰면
                    # 조각들의 비율이 정확히 1.0 으로 닫힌다.
                    bay_frac = _bay_capacity_fraction(bays_avail, bay_scope)
                    if bay_frac is None:
                        # 폭을 모르면 예전처럼 개수로 나눈다 — 근거가 없다고
                        # 배분을 포기하면 시설 전체 용량으로 제어하게 된다.
                        bay_frac = 1.0 / max(1, len(bays_avail))
                        self.logger.warning(
                            '_reload_profiles: bay "%s" 의 폭을 알 수 없어 '
                            '개수로 나눕니다(1/%d) — 구역 폭이 다르면 용량이 '
                            '어긋납니다', bay_scope, max(1, len(bays_avail)))
                    for _k in ('volume_m3', 'envelope_m2', 'vent_open_m2',
                               'irrigation_flow_lpm'):
                        capacity_meta[_k] = capacity_meta[_k] * bay_frac
                    self.logger.info(
                        '_reload_profiles: bay_scope "%s" — %d/%d actuator(s), '
                        '%d indoor sensor(s), capacity x%.3f',
                        bay_scope, len(actuators_list), n_before,
                        len(self._sensors_resolved), bay_frac)
                else:
                    # ── 구역을 안 정한 코디네이터는 **남의 구역을 비켜 간다** ──
                    # 구역 간 충돌 회피는 예전에 "양쪽 다 bay_scope 가 있을 때"
                    # 만 돌았다. 한쪽이 전체 시설이면 그쪽이 남의 구역 장치까지
                    # 그대로 잡아가, 두 코디네이터가 같은 장치에 다른 명령을
                    # 낸다(2026-08-26 지적).
                    #
                    # 구역을 정한 형제가 **있을 때만** 비켜 간다 — 형제가 없으면
                    # 예전과 똑같이 시설 전체를 맡는다. 그래야 구역을 쓰지 않는
                    # 설치가 업그레이드로 조용히 달라지지 않는다.
                    claimed = self._bays_claimed_by_siblings(facility_uuid)
                    if claimed:
                        n_before = len(actuators_list)
                        _all_act_ids = {
                            ar.get('output_uuid') for ar in actuators_list}
                        actuators_list = [
                            ar for ar in actuators_list
                            if not (set(ar.get('bay_ids') or []) & claimed)
                        ]
                        allowed_act_ids = {
                            ar.get('output_uuid') for ar in actuators_list}
                        bay_excluded_ids = _all_act_ids - allowed_act_ids
                        self._vent_openings = [
                            op for op in self._vent_openings
                            if op.get('actuator_id') in allowed_act_ids
                        ]
                        if bay_excluded_ids:
                            self.logger.info(
                                '_reload_profiles: 구역 %s 은(는) 다른 '
                                '코디네이터가 맡고 있어 장치 %d개를 비켜 갑니다 '
                                '(%d/%d 사용)',
                                sorted(claimed), len(bay_excluded_ids),
                                len(actuators_list), n_before)

                # 이슈 B: fittings 권위 모드에서는 vent_open_m2 균등 분할 fallback
                # 을 끈다 (이중 회계 방지). envelope-only 모드일 때만 균등 분할.
                #
                # compute_capacity 는 두 근거가 모두 있으면 'fittings+envelope' 를
                # 내보내는데, 이는 배선된 외피 창이 있는 시설의 정상 상태다.
                # `!= 'fittings'` 로 비교하던 동안 이 가드는 **이중 회계가 실제로
                # 일어나는 바로 그 상황에서만 비켜갔다.** 부분 일치로 바꿔,
                # JS 쪽 소비자(aot-facility-design.js 의 indexOf('fitting'))와도
                # 같은 계약을 읽게 한다.
                if 'fittings' not in (vent_source or ''):
                    vent_slots = [
                        a for a in actuators_list
                        if a.get('kind') == 'opening' and a.get('slot_key')
                        and 'vent' in (a.get('slot_key') or '')
                    ]
                    vent_fallback_per_slot = (
                        (capacity_meta['vent_open_m2'] / len(vent_slots))
                        if vent_slots else 0.0)
                else:
                    vent_fallback_per_slot = 0.0

                # 이슈 C: GeoShape N+1 → 한 번에 bulk fetch.
                # [GB-6] 조회는 geo_binding 리졸버 경유(사망 컬럼 직접 조회 금지).
                output_uuids_all = [ar.get('output_uuid') for ar in actuators_list
                                    if ar.get('output_uuid')]
                shape_lookup: dict = {}
                try:
                    if output_uuids_all:
                        from aot.space.device_binding import (
                            shapes_for_devices)
                        for dev, rows in shapes_for_devices(
                                output_uuids_all).items():
                            if rows:
                                shape_lookup[dev] = rows[0]
                except Exception as exc:
                    self.logger.debug(
                        '_reload_profiles: GeoShape bulk fetch failed: %s', exc)

                # 종류를 못 알아본 설비 — 아래에서 **한 번** 알린다.
                unmapped: list = []

                for ar in actuators_list:
                    output_uuid = ar.get('output_uuid')
                    kind        = ar.get('kind')
                    if not output_uuid:
                        continue
                    if not kind:
                        # ⚠ **조용히 버리지 말 것** (2026-09-20). 사용자는 시설
                        #   도면에 장치를 배치하고 Output 까지 물렸는데 제어에
                        #   한 번도 안 나타난다 — 화면 어디에도 이유가 없다.
                        #   바로 위 `_FITTING_KIND_TO_ACTUATOR_KIND` 주석이
                        #   기록하는 2026-07-31 육묘장 사고가 정확히 이것이고,
                        #   그때도 "조용히 버린다" 는 사실만 주석에 남고 로그는
                        #   없었다. 습윤 분무 제외가 바로 아래에서 error 로
                        #   남기는 것과 같은 무게다 — 장치 하나가 환경 제어에서
                        #   통째로 빠지는 일이다.
                        unmapped.append((ar.get('output_name') or output_uuid[:8],
                                         ar.get('fitting_kind') or '미상'))
                        continue

                    # 관수 겸용 분무기 제외 — 프로필을 만들지 않아야 조율기의
                    # safe_default(0.0) 채움조차 일어나지 않는다. 조용히 빠지면
                    # "왜 가습이 안 되나" 를 추적할 수 없으므로 반드시 남긴다.
                    if _fog_excluded_from_env(self, kind, {'nozzle': ar.get('nozzle')}):
                        # ⚠ **`info` 가 아니라 `error` 다.** 컨트롤러 로거는
                        #   `log_level_debug` 가 꺼져 있으면 레벨이 ERROR 라
                        #   (`base_controller.py`), info 는 **아무 데도 안
                        #   남는다.** 바로 위 주석이 "조용히 빠지면 왜 가습이
                        #   안 되나를 추적할 수 없으므로 반드시 남긴다" 고 적어
                        #   두었는데 실제로는 안 남고 있었다(2026-08-26).
                        #   장치 하나가 환경 제어에서 통째로 빠지는 일이라
                        #   등급을 올릴 근거도 충분하다.
                        self.logger.error(
                            '환경 제어 제외: %s (습윤형 분무 — 관수 전용으로 둠). '
                            '가습은 스크린·개구부·팬으로 처리한다.', output_uuid)
                        continue

                    # G1 area: use per-actuator vent_openings_area_m2 when > 0,
                    # otherwise fall back to envelope-derived estimates.
                    g1_area = float(ar.get('vent_openings_area_m2') or 0.0)
                    slot_key = ar.get('slot_key') or ''
                    if g1_area > 0:
                        area_m2 = g1_area
                    elif 'vent' in slot_key:
                        area_m2 = vent_fallback_per_slot
                    elif slot_key == 'thermal_curtain':
                        area_m2 = capacity_meta['envelope_m2']
                    elif slot_key == 'shade_curtain':
                        area_m2 = float(
                            (integ.get('computed') or {}).get('roof_m2') or 0.0)
                    else:
                        area_m2 = 0.0

                    # GIS azimuth: still resolved from GeoShape (fitting surface_normals
                    # require a coordinate-system convention not yet standardised here).
                    azimuth_deg = None
                    shape = shape_lookup.get(output_uuid)
                    if shape and shape.feature:
                        az_shp, ar_shp = shape_azimuth_area(shape.feature)
                        if az_shp is not None:
                            azimuth_deg = az_shp
                            gis_resolved += 1
                        if ar_shp is not None and ar_shp > 0 and area_m2 == 0.0:
                            # Only override area from GIS when integration produced 0.
                            area_m2 = ar_shp

                    # 액추에이터별 사양 보강 (rated_m3h, rated_kW_thermal)
                    act_capacity_meta = dict(capacity_meta)
                    rated_m3h = float(ar.get('rated_m3h') or 0.0)
                    if rated_m3h <= 0:
                        rated_m3h = _KIND_DEFAULT_RATED_M3H.get(kind, 0.0)
                    if rated_m3h > 0:
                        act_capacity_meta['rated_m3h'] = rated_m3h
                    rated_kw = float(ar.get('rated_kW_thermal') or 0.0)
                    if rated_kw > 0:
                        act_capacity_meta['rated_kW_thermal'] = rated_kw

                    # P3: per-actuator irrigation flow (facility_integration 4c)
                    # irrigation_layer.actuator_id 기반으로 집계된 emitter 유량을
                    # 액추에이터별 capacity_meta 에 주입한다.
                    # VolumetricAdapter 는 이 값을 사용해 on_sec → ml 를 환산한다.
                    per_act_flow_lpm = float(ar.get('flow_lpm') or 0.0)
                    if per_act_flow_lpm > 0.0:
                        act_capacity_meta['irrigation_flow_lpm'] = per_act_flow_lpm
                    # else: falls back to facility-total irrigation_flow_lpm already in
                    # act_capacity_meta (copied from capacity_meta at dict() above)

                    # 노즐 배치에서 산출된 엽면 습윤 특성 (facility_integration 4c).
                    # 육묘 일소 게이트가 이 값으로 습윤형 분무 여부를 판정한다.
                    nozzle_meta = ar.get('nozzle')
                    if nozzle_meta:
                        act_capacity_meta['nozzle'] = nozzle_meta

                    # 증발 효과용 유량 — `irrigation_flow_lpm` 과 **다른 값**이다.
                    #
                    #  * `irrigation_flow_lpm` : 투여량 환산용(VolumetricAdapter).
                    #    드립을 포함한 총 유량이고, 위에서 보듯 액추에이터 값이
                    #    없으면 시설 합계로 폴백한다.
                    #  * `fog_flow_lpm`        : 공기 중으로 나가 증발하는 유량.
                    #    드립은 뿌리로 가므로 제외하고, **폴백도 하지 않는다.**
                    #
                    # 두 값을 하나로 쓰다가 사고가 났다(2026-08-20 로컬 육묘장):
                    # 노즐이 없는 SIM 가습기가 시설 전체 관수 216 L/min(드립
                    # 에미터 324개)을 물려받아, 증발냉각 효과가 9448 m³ 온실에서
                    # **45.6 °C/사이클** 로 나왔다. 그 한 값이 결합 drive 의
                    # 가중치를 20배로 지배해 나머지 축을 전부 무의미하게 만들었다.
                    #
                    # 노즐 정보가 없으면 키를 넣지 않는다 — effect 쪽이 그때
                    # 물리 계산을 포기하고 보수적 K 상수로 떨어진다. 모르는 값을
                    # 남의 값으로 메우지 않는 것이 요점이다.
                    _spr_lph = float((nozzle_meta or {}).get('sprinkler_flow_lph') or 0.0)
                    if _spr_lph > 0.0:
                        act_capacity_meta['fog_flow_lpm'] = _spr_lph / 60.0

                    effect_model = build_effect_model(kind, {})
                    profile = ActuatorProfile(
                        actuator_id=output_uuid,
                        kind=kind,
                        capabilities=ar.get('capabilities') or _KIND_CAPABILITIES.get(kind, []),
                        cost_fn=_build_cost_fn(kind, 5.0, act_capacity_meta),
                        response_sec=60.0,
                        safe_default=_KIND_SAFE_DEFAULT.get(kind, 0.0),
                        manual_lock=ManualLockState(),
                        effect_model=effect_model,
                        cmd_constraints=CmdConstraints(
                            **_fog_pulse_constraints(
                                self, kind, act_capacity_meta)),
                        geo_facility_id=facility_uuid,
                        slot_key=slot_key or None,
                        azimuth_deg=azimuth_deg,
                        area_m2=area_m2,
                        vent_form=ar.get('vent_form'),
                        capacity_meta=act_capacity_meta,
                    )
                    profiles.append(profile)
                    by_id[output_uuid] = profile
                    channel_map[output_uuid] = 0
                    n_facility += 1

                # ⚠ **바뀔 때만** 찍는다 — 프로필 재적재는 주기적으로 돌므로
                #   매번이면 같은 줄이 하루 내내 쌓여 읽어야 할 로그를 밀어낸다.
                _unmapped_key = sorted(unmapped)
                if _unmapped_key != getattr(self, '_last_unmapped_actuators', None):
                    if unmapped:
                        self.logger.error(
                            '통합환경제어가 다루지 않는 종류라 제외한 설비 %d개: %s '
                            '— 시설 편집기에서 종류를 환경 장치(개구부·차광막·'
                            '보온커튼·냉난방·가습·CO₂·보광·팬) 중 하나로 지정하면 '
                            '제어에 들어옵니다.',
                            len(unmapped),
                            ', '.join('%s(%s)' % (n, k) for n, k in _unmapped_key))
                    self._last_unmapped_actuators = _unmapped_key

                self.logger.debug(
                    '_reload_profiles: %d facility-derived actuator(s) from "%s" '
                    '(gis_resolved=%d/%d, vent_source=%s)',
                    n_facility, facility_name, gis_resolved, n_facility,
                    capacity_meta.get('vent_open_source', 'n/a'))

        # ── 2. paired 액추에이터 Outputs (자동 발견) ──────────────────────────
        # actuator_paired(전용 릴레이) + actuator_paired_bus(공유 버스) 양쪽 모두.
        n_paired = 0
        try:
            from aot.space.facility_geo_helpers import shape_azimuth_area
            from aot.outputs.paired_actuator_common import (
                KIND_TO_PROFILE_KIND, PAIRED_ACTUATOR_OUTPUT_TYPES)
            paired_outputs = Output.query.filter(
                Output.output_type.in_(PAIRED_ACTUATOR_OUTPUT_TYPES)).all()
        except Exception:
            paired_outputs = []
            KIND_TO_PROFILE_KIND = {}

        # ── 다른 시설 코디네이터가 이미 맡은 액추에이터 제외 ───────────────────
        # 위 쿼리는 시설 구분 없이 DB 전체의 actuator_paired 출력을 담는다 —
        # "우리 시설이 아직 등록 안 한 장치"만 노릴 셈이었지만, 실제로는
        # **다른 시설의 코디네이터가 이미 자기 것으로 삼은 장치**까지 그렇게
        # 읽는다. 데몬은 모든 코디네이터를 한 프로세스에서 돌리므로, 그 결과
        # 이 코디네이터가 남의 시설 개구부에 매 사이클 실제 개도 명령을
        # 내보냈다(실측 2026-09-22: bf1874fb 가 7753aa42 소유 側面窓 左/右·
        # 天窓·측창 좌/우에 dispatch. 그림자 MPC 요약에는 `_actuator_names`
        # 우리 시설 actuators_resolved 에서만 채움 에 없어 name=None 으로
        # 찍혀 발견됨).
        #
        # "누가 이 장치를 쓰는가" 는 geo_binding/GeoShape 를 직접 다시 풀지
        # 않는다 — 같은 지도에 시설이 여럿 겹쳐 있고(예: 맵 하나에 시설 4개),
        # 레거시 facility.fittings/actuators 폴백까지 섞여 있어 여기서
        # 다시 판정하면 또 다른 방식으로 틀린다. 대신 **같은 판정을 이미
        # 하는 곳**(`get_facility_integration` 의 `actuators_resolved`) 을
        # 다른 시설 코디네이터마다 그대로 불러 "이미 임자가 있다" 는 사실만
        # 가져온다 — `_bays_claimed_by_siblings` 와 같은 형제 조회 방식이다.
        foreign_paired_ids: set = set()
        if paired_outputs:
            try:
                from aot.databases.models import CustomController
                from aot.space.facility_integration import get_facility_integration
                cand_ids = {o.unique_id for o in paired_outputs}
                mine = getattr(self, 'unique_id', None)
                sibling_facilities: set = set()
                rows = db_retrieve_table_daemon(CustomController)
                for row in (rows.all() if hasattr(rows, 'all') else rows):
                    if row.unique_id == mine or (row.device or '') != 'env_coordinator':
                        continue
                    try:
                        opts = json.loads(row.custom_options or '{}')
                    except Exception:
                        continue
                    linked = (opts.get('geo_facility_id')
                              or opts.get('geo_facility_id_device_id') or '')
                    if linked and linked != facility_uuid:
                        sibling_facilities.add(linked)
                for sib_uuid in sibling_facilities:
                    try:
                        sib_integ, sib_err = get_facility_integration(sib_uuid)
                    except Exception:
                        sib_integ, sib_err = None, 'exception'
                    if sib_err or not sib_integ:
                        continue
                    for ar in (sib_integ.get('actuators_resolved') or []):
                        oid = ar.get('output_uuid')
                        if oid in cand_ids:
                            foreign_paired_ids.add(oid)
                if foreign_paired_ids:
                    self.logger.info(
                        '_reload_profiles: 다른 시설 코디네이터 소유 '
                        'actuator_paired 출력 %d개 자동 등록에서 제외',
                        len(foreign_paired_ids))
            except Exception:
                self.logger.debug(
                    'actuator_paired 시설 소속 판정 실패 — 필터 없이 진행',
                    exc_info=True)

        # ── 고아 장치(다른 시설 지도에 마커만 남은 장치) 제외 ───────────────────
        # 위 판정은 "지금 실제로 제어 중인" 장치만 잡는다. 하지만 액추에이터
        # 역할 바인딩이 끊긴 뒤에도 지도 마커(GeoShape)는 그대로 남는 장치가
        # 있다 — 실측 2026-09-22: `側面窓 左/右` 는 7753aa42(イチゴ) 시설
        # 지도에 마커만 남았고 실제 제어 바인딩은 2026-08-28에 끝나 있어,
        # 위 판정으로는 못 잡고 임자 없는 장치로 보여 아무 시설 전체-스코프
        # 코디네이터에나 계속 자동 등록됐다(bf1874fb 도 매 사이클 실제
        # dispatch).
        #
        # 지도 위 정확한 시설(맵 하나에 시설이 여럿 겹칠 수 있다 — 예:
        # "Japan" 맵에 4개)까지는 가리지 않는다 — GeoShape 에 그 계층을 풀
        # 방법이 없다(마커 shape 는 parent_id 가 비어 있다). 대신 **내 시설의
        # 지도(geo_id)와 다른 지도**에 마커가 있는 장치만 걸러낸다 — "정확히
        # 누구 것인가"는 몰라도 "내 지도 위 장치가 아니다"는 확실하기 때문.
        # 지도를 아예 안 쓰는 설치(마커가 전혀 없는 장치)는 기존 동작대로
        # 그대로 자동 등록된다.
        if paired_outputs:
            try:
                from aot.space.device_binding import shapes_for_devices
                from aot.databases.models import GeoFacility
                my_facility = (GeoFacility.query.filter_by(
                    unique_id=facility_uuid).first() if facility_uuid else None)
                my_geo_id = my_facility.geo_id if my_facility else None
                if my_geo_id:
                    remaining = [o.unique_id for o in paired_outputs
                                if o.unique_id not in foreign_paired_ids]
                    shapes_by_dev = shapes_for_devices(remaining)
                    orphaned = {
                        dev_id for dev_id, shapes in shapes_by_dev.items()
                        if shapes and my_geo_id not in {s.geo_id for s in shapes}}
                    if orphaned:
                        self.logger.info(
                            '_reload_profiles: 다른 지도에 마커만 남은 '
                            'actuator_paired 출력 %d개 자동 등록에서 제외',
                            len(orphaned))
                        foreign_paired_ids |= orphaned
            except Exception:
                self.logger.debug(
                    'actuator_paired 지도 배치 판정 실패 — 필터 없이 진행',
                    exc_info=True)

        # ── 시설 소속 증거가 없는 출력 제외 ─────────────────────────────────────
        # 위 두 판정은 "남의 것" 임이 확인된 장치만 거른다. 어느 시설에도 매이지
        # 않고 지도에도 없는 출력은 임자가 없는 것이 아니라 **이 시설과 무관한**
        # 것인데, 그대로 통과해 시설 코디네이터에 편입됐다. 시설을 정한 코디네이터는
        # 내 시설·내 지도에 닿는 출력만 데려온다(`_paired_outside_facility_scope`).
        # 시설이 없는 코디네이터(수동 설치)는 예전 그대로 전체를 훑는다.
        if paired_outputs and facility_uuid:
            try:
                from aot.databases.models import GeoFacility
                _fac = GeoFacility.query.filter_by(unique_id=facility_uuid).first()
                _unrelated = _paired_outside_facility_scope(
                    [o.unique_id for o in paired_outputs
                     if o.unique_id not in foreign_paired_ids],
                    facility_uuid, _fac.geo_id if _fac else None)
                if _unrelated:
                    self.logger.info(
                        '_reload_profiles: 이 시설과 무관한 actuator_paired '
                        '출력 %d개 자동 등록에서 제외', len(_unrelated))
                    foreign_paired_ids |= _unrelated
            except Exception:
                # 시설을 정한 코디네이터가 범위를 판정하지 못했으면 **아무것도
                # 데려오지 않는다.** 예전에는 "필터 없이 진행" 해 다른 시설 슬롯에
                # 매인 출력까지 편입돼 매 사이클 명령이 나갔다(검토 E-1,
                # 2026-12-19 — 2026-09-22 시설 간 오염과 같은 종류). 시설 경로
                # (`by_id`)로 등록된 장치는 영향이 없고, 다음 다시 읽기에서 판정이
                # 서면 돌아온다. 기본 로그 레벨(ERROR)에서도 보이게 남긴다.
                skipped = {o.unique_id for o in paired_outputs} - set(by_id)
                foreign_paired_ids |= skipped
                self.logger.error(
                    'actuator_paired 시설 범위 판정 실패 — 이번에는 자동 발견 출력 '
                    '%d개를 편입하지 않습니다', len(skipped), exc_info=True)

        # 사용자가 자동 제어에서 뺀 장치 — 시설 경로(섹션 1)가 거르는 것과 **같은
        # 목록**을 자동 발견에도 건다. 안 걸면 화면에서 껐는데 발견 경로가 같은
        # 장치를 다시 등록해 계속 움직인다(시설 경로에서 빠진 바로 그 장치가 발견
        # 대상이기도 하다). 프로필을 만들기 전에 거르므로 안전 게이트도 함께 빠진다.
        paired_disabled_ids = parse_disabled_actuators(self.disabled_actuators)

        for out in paired_outputs:
            out_uuid = out.unique_id
            if out_uuid in by_id:
                continue
            # bay_scope 로 제외된 시설 액추에이터의 자동 재등록 방지
            if out_uuid in bay_excluded_ids or out_uuid in level_excluded_ids:
                continue
            if out_uuid in foreign_paired_ids:
                continue

            try:
                from aot.databases.models import OutputChannel
                ch = OutputChannel.query.filter_by(output_id=out_uuid, channel=0).first()
                ch_opts = json.loads(ch.custom_options or '{}') if ch else {}
            except Exception:
                ch_opts = {}

            actuator_kind = ch_opts.get('actuator_kind') or 'side_vent'
            profile_kind = KIND_TO_PROFILE_KIND.get(actuator_kind)
            if not profile_kind:
                continue
            if out_uuid in paired_disabled_ids:
                # 건강 점검·기능 상태가 "사람이 뺀 장치" 를 이름으로 말할 수 있게 적는다.
                self._excluded_actuators.append(
                    {'name': out.name or out_uuid[:8], 'kind': profile_kind,
                     'reason': 'disabled'})
                continue

            azimuth_deg = ch_opts.get('azimuth_deg')
            area_m2     = ch_opts.get('area_m2')
            cost        = float(ch_opts.get('cost', 5.0) or 5.0)
            k_override  = float(ch_opts.get('k_override', 0.0) or 0.0)

            # 유효 구간: actuator_paired 채널 옵션에서 읽어 CmdConstraints 에 반영
            eff_start = float(ch_opts.get('effective_start_pct') or 0.0)
            eff_end   = float(ch_opts.get('effective_end_pct') or 100.0)
            # 최소 작동 조건/양자화 격자 (%). 미설정=기본 5%, 0=비활성. (0 보존 위해 None 만 기본 처리)
            _ms = ch_opts.get('move_step_pct')
            move_step = float(_ms) if _ms not in (None, '') else 5.0
            # full_stroke_sec: 방향별 값의 평균, 하나만 있으면 그 값, 없으면 0 (slew 제한 비활성)
            t_open  = float(ch_opts.get('travel_time_open_sec')  or 0.0)
            t_close = float(ch_opts.get('travel_time_close_sec') or 0.0)
            if t_open > 0 and t_close > 0:
                full_stroke = (t_open + t_close) / 2.0
            else:
                full_stroke = t_open or t_close

            if azimuth_deg is None or area_m2 is None:
                try:
                    # [GB-6] 사망 컬럼 직접 조회 금지 — 리졸버 경유.
                    from aot.space.device_binding import (
                        shapes_for_device)
                    rows = shapes_for_device(out_uuid)
                    shape = rows[0] if rows else None
                except Exception:
                    shape = None
                if shape and shape.feature:
                    az_shp, ar_shp = shape_azimuth_area(shape.feature)
                    if azimuth_deg is None and az_shp is not None:
                        azimuth_deg = az_shp
                    if area_m2 is None and ar_shp is not None and ar_shp > 0:
                        area_m2 = ar_shp

            k = {}
            if k_override:
                k_key = _K_PRIMARY.get(profile_kind)
                if k_key:
                    k[k_key] = k_override

            paired_cap_meta = {}
            rated_m3h_p = _KIND_DEFAULT_RATED_M3H.get(profile_kind, 0.0)
            if rated_m3h_p > 0:
                paired_cap_meta['rated_m3h'] = rated_m3h_p

            effect_model = build_effect_model(profile_kind, k)
            profile = ActuatorProfile(
                actuator_id=out_uuid,
                kind=profile_kind,
                capabilities=_KIND_CAPABILITIES.get(profile_kind, []),
                cost_fn=_build_cost_fn(profile_kind, cost, paired_cap_meta),
                response_sec=60.0,
                safe_default=_KIND_SAFE_DEFAULT.get(profile_kind, 0.0),
                manual_lock=ManualLockState(),
                effect_model=effect_model,
                cmd_constraints=CmdConstraints(
                    full_stroke_sec=full_stroke,
                    effective_start_pct=eff_start,
                    effective_end_pct=eff_end,
                    move_step_pct=move_step,
                ),
                slot_key='actuator_paired',
                azimuth_deg=azimuth_deg,
                area_m2=area_m2,
                capacity_meta=paired_cap_meta,
            )
            profiles.append(profile)
            by_id[out_uuid] = profile
            channel_map[out_uuid] = 0
            n_paired += 1

        if n_paired:
            self.logger.debug(
                '_reload_profiles: %d paired-actuator output(s) auto-discovered', n_paired)

        # ── 3. Manual env_actuator actions (merge or append) ─────────────────
        actions = db_retrieve_table_daemon(Actions).filter(
            Actions.function_id == self.unique_id,
            Actions.action_type == 'env_actuator',
        ).all()

        for action in actions:
            try:
                opts = json.loads(action.custom_options or '{}')
            except Exception:
                continue

            output_val = opts.get('output', '')
            if not output_val:
                continue
            parts = str(output_val).split(',')
            device_id  = parts[0].strip() if parts else ''
            channel_id = parts[1].strip() if len(parts) > 1 else None

            kind             = opts.get('kind', '') or ''
            cost             = float(opts.get('cost', 5.0) or 5.0)
            k_override       = float(opts.get('k_override', 0.0) or 0.0)
            full_stroke_sec  = float(opts.get('full_stroke_sec', 0.0) or 0.0)
            min_repeat_sec   = float(opts.get('min_repeat_sec', 0.0) or 0.0)
            # P2-3: safe_default_pct — 안전 게이트 발동 또는 E-stop 시 이동할 위치 (0~100%).
            # 0 = OFF. 예: 보온커튼 파킹 위치 50%, 차광막 열림 유지 100%.
            # ⚠ 이 필드는 액션 폼에서 빠졌다 — 실제 해석은 `existing` 이 정해진
            # 뒤(아래) `_resolve_safe_default_pct()` 로 미룬다. 여기서 미리
            # `0.0` 기본값으로 읽으면 병합 때마다 자동 발견된 안전 위치를 지운다.

            if not device_id or not kind:
                continue

            # 시설 경로와 같은 규칙을 수동 등록에도 적용한다. 여기서 빠뜨리면
            # 도면에서 제외한 분무기를 env_actuator 액션으로 되살릴 수 있어
            # 제외가 반쪽이 된다. 노즐 정보가 없으면 보수적으로 습윤형 취급.
            _prev = by_id.get(device_id)
            if _fog_excluded_from_env(
                    self, kind, (_prev.capacity_meta if _prev else None) or {}):
                self.logger.info(
                    '환경 제어 제외(수동 등록): %s (습윤형 분무 — 관수 전용으로 둠)',
                    device_id)
                continue

            ch_obj = 0
            if channel_id:
                try:
                    ch_obj = self.get_output_channel_from_channel_id(channel_id)
                except Exception:
                    ch_obj = 0

            k = {}
            if k_override:
                k_key = _K_PRIMARY.get(kind)
                if k_key:
                    k[k_key] = k_override

            effect_model = build_effect_model(kind, k)

            manual_cap_meta = {}
            rated_m3h_m = _KIND_DEFAULT_RATED_M3H.get(kind, 0.0)
            if rated_m3h_m > 0:
                manual_cap_meta['rated_m3h'] = rated_m3h_m
            # 차광포 투과율(0~1). 실내 광센서가 없을 때 실외 일사 + 차광막 개도로
            # 실내 광량을 추정하는 데 쓴다. 0 = 미설정(추정 안 함).
            shade_tr = float(opts.get('shade_transmittance', 0.0) or 0.0)
            if kind == 'shade' and 0.0 < shade_tr <= 1.0:
                manual_cap_meta['shade_transmittance'] = shade_tr

            # ── actuator_paired ch_opts 에서 effective range / travel time 읽기 ──
            # action 폼에는 이 값들이 없으므로 출력 채널 옵션에서 직접 조회한다.
            # merge 경우: 자동 발견에서 이미 채워진 값을 우선 사용하고,
            #             full_stroke_sec 는 action 폼 값이 0 이면 자동 발견값 유지.
            # new 경우: 출력이 actuator_paired 이면 ch_opts 에서 읽어 반영한다.
            existing = by_id.get(device_id)
            eff_start = 0.0
            eff_end   = 100.0
            # 최소 작동 조건/양자화 격자 (%). 우선순위: action 폼 > 기존(자동발견) > paired ch_opts > 기본 5%.
            # None = 미지정. 0 은 "비활성"으로 유효한 값이므로 보존한다.
            _ms_opt   = opts.get('move_step_pct')
            move_step = float(_ms_opt) if _ms_opt not in (None, '') else None

            if existing:
                # 자동 발견에서 설정된 effective range 보존
                eff_start = existing.cmd_constraints.effective_start_pct
                eff_end   = existing.cmd_constraints.effective_end_pct
                if move_step is None:
                    move_step = existing.cmd_constraints.move_step_pct
                # action 폼에서 full_stroke_sec 를 명시하지 않았으면 자동 발견값 유지
                if full_stroke_sec <= 0.0:
                    full_stroke_sec = existing.cmd_constraints.full_stroke_sec
            else:
                # 신규 프로필: actuator_paired 이면 ch_opts 에서 직접 읽음
                try:
                    from aot.databases.models import Output as _Output, OutputChannel as _OC
                    from aot.outputs.paired_actuator_common import (
                        PAIRED_ACTUATOR_OUTPUT_TYPES as _PAIRED_TYPES)
                    _out = _Output.query.filter_by(unique_id=device_id).first()
                    if _out and _out.output_type in _PAIRED_TYPES:
                        _ch = _OC.query.filter_by(output_id=device_id, channel=0).first()
                        if _ch:
                            _co = json.loads(_ch.custom_options or '{}')
                            eff_start = float(_co.get('effective_start_pct') or 0.0)
                            eff_end   = float(_co.get('effective_end_pct') or 100.0)
                            if move_step is None:
                                _ms_co = _co.get('move_step_pct')
                                if _ms_co not in (None, ''):
                                    move_step = float(_ms_co)
                            if full_stroke_sec <= 0.0:
                                _t_open  = float(_co.get('travel_time_open_sec')  or 0.0)
                                _t_close = float(_co.get('travel_time_close_sec') or 0.0)
                                if _t_open > 0 and _t_close > 0:
                                    full_stroke_sec = (_t_open + _t_close) / 2.0
                                else:
                                    full_stroke_sec = _t_open or _t_close
                except Exception:
                    pass

            if move_step is None:
                move_step = 5.0

            # 육묘 펄스 도징: 시설 도면에서 이미 노즐 정보를 받은 프로필이면
            # 그 습윤 판정을 그대로 쓰고, 수동 등록만 있으면 보수적으로 적용한다.
            _pulse_meta = (existing.capacity_meta if existing else None) or manual_cap_meta
            cmd_constraints = CmdConstraints(
                full_stroke_sec=full_stroke_sec,
                min_dwell_sec=min_repeat_sec if min_repeat_sec > 0 else 30.0,
                effective_start_pct=eff_start,
                effective_end_pct=eff_end,
                move_step_pct=move_step,
                **_fog_pulse_constraints(self, kind, _pulse_meta),
            )

            if existing:
                existing.cost_fn = _build_cost_fn(kind, cost,
                                                  existing.capacity_meta or manual_cap_meta)
                existing.effect_model = effect_model
                existing.cmd_constraints = cmd_constraints
                # P2-3: 명시값만 반영 — 값이 없으면(폼에서 빠졌으므로 지금은
                # 항상 없다) 자동 발견된 안전 위치를 지우지 않고 보존한다.
                existing.safe_default = _resolve_safe_default_pct(
                    opts, existing.safe_default, kind)
                # 시설 도면에서 자동 발견된 프로필은 capacity_meta 가 이미 채워져
                # 있어 통째로 교체하지 않는다. 다만 action 폼에서만 들어오는 값
                # (차광포 투과율)은 병합해야 유실되지 않는다.
                if 'shade_transmittance' in manual_cap_meta:
                    if existing.capacity_meta is None:
                        existing.capacity_meta = {}
                    existing.capacity_meta['shade_transmittance'] = \
                        manual_cap_meta['shade_transmittance']
                channel_map[device_id] = ch_obj
                n_manual_merged += 1
            else:
                profile = ActuatorProfile(
                    actuator_id=device_id,
                    kind=kind,
                    capabilities=_KIND_CAPABILITIES.get(kind, []),
                    cost_fn=_build_cost_fn(kind, cost, manual_cap_meta),
                    response_sec=60.0,
                    # P2-3: 값이 없으면(지금은 항상 없다) kind 별 안전 기본값
                    # (보온커튼·차광막=100, 그 외=0)으로 — 무조건 0 이 아니다.
                    safe_default=_resolve_safe_default_pct(opts, None, kind),
                    manual_lock=ManualLockState(),
                    effect_model=effect_model,
                    cmd_constraints=cmd_constraints,
                    capacity_meta=manual_cap_meta,
                )
                profiles.append(profile)
                by_id[device_id] = profile
                channel_map[device_id] = ch_obj
                n_manual_new += 1

        # ── 4. P2-4: 복합 액추에이터 그룹 파싱 ───────────────────────────────────
        # 이슈 D: integ 페이로드의 groups + actuators_slot_map 을 사용하여
        # GeoFacility 재조회를 제거. integ 가 None 이면 그룹도 비어 있음.
        groups: list = []
        if facility_uuid and integ:
            try:
                fac_groups = integ.get('groups') or {}
                raw_acts   = integ.get('actuators_slot_map') or {}
                if isinstance(fac_groups, dict) and fac_groups:
                    for gid, gcfg in fac_groups.items():
                        mode        = gcfg.get('mode', 'symmetric')
                        leader_slot = gcfg.get('leader', '')
                        member_slots = gcfg.get('members', [leader_slot])
                        thr         = float(gcfg.get('threshold_pct', 50.0))
                        # slot_key 조회 실패 시 값 자체를 UUID로 직접 사용 (fallback)
                        leader_id   = raw_acts.get(leader_slot, '') or leader_slot
                        member_ids  = [raw_acts.get(s, '') or s for s in member_slots
                                       if (raw_acts.get(s, '') or s)]
                        if leader_id and len(member_ids) >= 2:
                            groups.append(ActuatorGroup(
                                group_id=gid, mode=mode,
                                leader_id=leader_id, member_ids=member_ids,
                                threshold_pct=thr,
                            ))
                    if groups:
                        self.logger.debug(
                            '_reload_profiles: %d 그룹 로드됨', len(groups))
            except Exception:
                self.logger.exception(
                    '_reload_profiles: 그룹 파싱 실패 — 그룹 없이 계속')

        # 위층 장치가 든 그룹은 쓰지 않는다 — 리더 명령이 뺀 장치로 확장되지 않게 한다.
        if level_excluded_ids and groups:
            groups = [g for g in groups
                      if not ({g.leader_id, *g.member_ids} & level_excluded_ids)]

        # bay_scope 시 구성원 전원이 bay 안에 있는 그룹만 유지 — 리더 명령이
        # group_expander 를 통해 bay 밖 팔로워로 확장되는 것을 차단한다.
        if getattr(self, '_bay_scope_active', None) and groups:
            _registered = {p.actuator_id for p in profiles}
            _kept = [g for g in groups
                     if g.leader_id in _registered
                     and all(m in _registered for m in g.member_ids)]
            if len(_kept) != len(groups):
                self.logger.info(
                    '_reload_profiles: bay_scope "%s" — %d/%d group(s) kept '
                    '(groups spanning other bays excluded)',
                    self._bay_scope_active, len(_kept), len(groups))
            groups = _kept

        self._groups = groups

        # ── 5. 팔로워 전용 프로파일 제거 (coordinator 는 리더만 처리) ─────────────
        follower_ids: set = set()
        for grp in groups:
            follower_ids.update(grp.follower_ids())
        leader_profiles = [p for p in profiles if p.actuator_id not in follower_ids]

        self._profiles    = leader_profiles
        self._channel_map = channel_map
        self._actuator_idx = {p.actuator_id: i for i, p in enumerate(leader_profiles)}
        self._by_id       = by_id   # _dispatch deadband 에서 CmdConstraints 참조용

        # ── Stage 0/P0: 어댑터 맵 빌드 (장치 output_types → DispatchAdapter) ──
        # by_id 는 leader + follower 모두 포함 → 팔로워도 직접 dispatch 할 때 필요.
        self._rebuild_adapter_map(by_id)

        self.logger.debug(
            '_reload_profiles: total=%d (facility=%d, paired=%d, '
            'manual_new=%d, manual_merged=%d, groups=%d)',
            len(leader_profiles), n_facility, n_paired,
            n_manual_new, n_manual_merged, len(groups))

        self._attach_electric_kw()
        self._mark_screen_positional()
        self._warn_shared_actuators(facility_uuid)

        # ── Commissioning bridge: consume pending calibration anchors ─────────
        if facility_uuid:
            self._apply_pending_commissioning_anchors(facility_uuid)

    def _rebuild_adapter_map(self, by_id: dict) -> None:
        """어댑터 맵을 새로 짓고, 옛 맵의 사이클 간 상태를 넘긴다.

        재적재(10분 주기·`cmd_reload`)마다 어댑터가 새로 만들어진다. 설정이 바뀌었을 수
        있으니 새로 짓는 것은 맞지만, 펄스 도징 어댑터의 쉼(`_blocked_until`)까지 0 으로
        돌아가면 방금 뿌린 분무기가 재적재 직후 바로 다시 뿌린다. 같은 장치·같은 종류면
        런타임 상태만 이어받는다(`dispatch_adapters.carry_adapter_state`).
        """
        prev = getattr(self, '_adapter_by_id', None) or {}
        try:
            from aot.functions.utils.env_control.dispatch_adapters import (
                build_adapter_map, carry_adapter_state)
            new_map = build_adapter_map(by_id)
            carried = carry_adapter_state(prev, new_map)
            self._adapter_by_id = new_map
            self.logger.debug(
                '_reload_profiles: adapter map built (%d entries, 상태 이어받음 %d)',
                len(new_map), len(carried))
        except Exception as _ae:
            self._adapter_by_id = {}
            self.logger.warning(
                '_reload_profiles: adapter map build failed — value passthrough 사용: %s', _ae)

    # @manual ai/env-control#curtain-gap
    def _mark_screen_positional(self) -> None:
        """스크린이 **부분 개도**를 잡을 수 있는가 → `capacity_meta['screen_positional']`.

        위치를 받는 어댑터(Paired·Value — on/off 릴레이·PWM 은 아니다)이고 전 주행 시간을
        알 때만 참이다. 주행 시간은 프로필(`full_stroke_sec`, 자동 발견·Action)이나 출력 채널
        옵션(`travel_time_open/close_sec`, 시설 도면 경로는 프로필에 싣지 않는다)에서 읽고
        `capacity_meta['screen_stroke_s']` 에 남긴다(왕복 방지의 최소 유지 시간도 이것을 쓴다).
        참이 아니면 커튼 틈·아침 램프를 내지 않는다(`screen_policy`) — 0/100 만 쓴다.
        """
        from aot.functions.utils.env_control.dispatch_adapters import (
            PairedAdapter, ValueAdapter)
        screens = [p for p in (getattr(self, '_profiles', None) or [])
                   if getattr(p, 'kind', '') in ('curtain', 'shade')]
        if not screens:
            return
        travel = {}
        try:
            from aot.databases.models import OutputChannel
            from aot.databases.utils import session_scope
            from aot.config import AOT_DB_PATH
            with session_scope(AOT_DB_PATH) as sess:
                for ch in sess.query(OutputChannel).filter(
                        OutputChannel.output_id.in_([p.actuator_id for p in screens]),
                        OutputChannel.channel == 0).all():
                    try:
                        o = json.loads(ch.custom_options or '{}')
                        t_o = float(o.get('travel_time_open_sec') or 0.0)
                        t_c = float(o.get('travel_time_close_sec') or 0.0)
                    except (TypeError, ValueError):
                        continue
                    travel[ch.output_id] = ((t_o + t_c) / 2.0 if t_o > 0 and t_c > 0
                                            else (t_o or t_c))
        except Exception as exc:                                # noqa: BLE001
            self.logger.debug('스크린 주행 시간 조회 실패 — 0/100 으로만 쓴다: %s', exc)
        adapters = getattr(self, '_adapter_by_id', None) or {}
        for p in screens:
            stroke = max(float(getattr(p.cmd_constraints, 'full_stroke_sec', 0.0) or 0.0),
                         float(travel.get(p.actuator_id) or 0.0))
            meta = p.capacity_meta if p.capacity_meta is not None else {}
            meta['screen_stroke_s'] = stroke
            meta['screen_positional'] = bool(
                stroke > 0.0
                # ⚠ `ValueAdapter` 는 기반 클래스의 별칭이라 isinstance 로는 on/off·PWM 도 걸린다.
                and type(adapters.get(p.actuator_id)) in (PairedAdapter, ValueAdapter))
            p.capacity_meta = meta

    def _warn_shared_actuators(self, facility_uuid: str) -> None:
        """내가 제어하는 장치를 **다른 시설의 활성 코디네이터도** 제어하는가.

        두 코디네이터가 같은 장치를 잡으면 서로의 명령을 덮어쓴다. 판단이
        반대인 날에는 한쪽이 열고 다른 쪽이 닫는 톱니가 되는데, 양쪽 로그에는
        각자 정상 근거(`주작용`·`무구배`)만 남아 **아무 에러도 없다.**
        실측(2026-09-25 로컬): 쿠마모토가 육묘장3 의 측창을 19일간 함께 제어해
        10분 주기로 0→12→6→0 이 반복됐는데, 한 번도 보고되지 않았다.

        ⚠ **빼지 않고 알리기만 한다.** 어느 쪽이 주인인지는 시스템이 모른다 —
          원장을 정본으로 읽게 고친 뒤에도 두 시설에 동시에 유효한 바인딩이
          있으면 여기 걸린다. 임의로 한쪽을 빼면 멀쩡한 시설의 장치가 멈춘다.
        ⚠ 같은 시설의 코디네이터끼리는 보지 않는다 — 구역(bay) 분할이 정상
          구성이고, 그 판정은 `_bays_claimed_by_siblings` 가 따로 맡는다.
        ⚠ **바뀔 때만** 찍고, 등급은 error — 컨트롤러 로거는 `log_level_debug`
          가 꺼져 있으면 ERROR 라 warning 은 기본 설치에서 안 남는다.
        """
        try:
            mine = set(getattr(self, '_by_id', {}) or {})
            if not mine:
                self._last_shared_actuators = []
                return
            from aot.databases.models import CustomController, Output
            from aot.space.facility_integration import get_facility_integration
            shared: dict = {}
            rows = db_retrieve_table_daemon(CustomController)
            for row in (rows.all() if hasattr(rows, 'all') else rows):
                if (row.unique_id == getattr(self, 'unique_id', None)
                        or (row.device or '') != 'env_coordinator'
                        or not row.is_activated):
                    continue
                try:
                    opts = json.loads(row.custom_options or '{}')
                except Exception:
                    continue
                linked = (opts.get('geo_facility_id')
                          or opts.get('geo_facility_id_device_id') or '')
                if not linked or linked == facility_uuid:
                    continue
                integ, err = get_facility_integration(linked)
                if err or not integ:
                    continue
                for ar in (integ.get('actuators_resolved') or []):
                    oid = ar.get('output_uuid')
                    if oid in mine and ar.get('kind'):
                        shared.setdefault(oid, []).append(row.name)
            key = sorted((k, tuple(sorted(v))) for k, v in shared.items())
            if key != getattr(self, '_last_shared_actuators', None):
                if shared:
                    names = {o.unique_id: o.name for o in Output.query.filter(
                        Output.unique_id.in_(list(shared))).all()}
                    self.logger.error(
                        '다른 시설의 코디네이터와 같은 장치를 제어하고 있습니다: %s '
                        '— 두 코디네이터가 서로의 명령을 덮어씁니다. 어느 시설의 '
                        '장치인지 시설 편집기에서 한쪽 연결을 정리하세요.',
                        '; '.join('%s ↔ %s' % (names.get(k, k[:8]), ', '.join(v))
                                  for k, v in sorted(shared.items())))
                elif getattr(self, '_last_shared_actuators', None):
                    self.logger.error('장치 공유가 풀렸습니다 — 이제 이 코디네이터만 제어합니다.')
                self._last_shared_actuators = key
        except Exception:
            self.logger.debug('공유 장치 점검 실패', exc_info=True)

    # @manual ai/env-control#actuators
    def _attach_electric_kw(self) -> None:
        """각 장치의 전기소모량(출력 채널 `amps` × 사용 전압)을 capacity_meta['elec_kw'] 로.

        출력 사용량(kWh) 통계가 쓰는 값과 같다(`utils/tools.py`). PI 비용 순서와 MPC
        에너지 항이 `energy.actuator_kw` 로 이 값을 먼저 쓴다. 값이 없거나 0 이면 붙이지
        않는다 — 설비 정격·종류 기본값으로 물러난다. 실패해도 적재를 멈추지 않는다.
        """
        try:
            from aot.config import AOT_DB_PATH
            from aot.databases.models import Misc, OutputChannel
            from aot.databases.utils import session_scope
            from aot.functions.utils.env_control.energy import electric_kw
            ids = [p.actuator_id for p in self._profiles]
            if not ids:
                return
            with session_scope(AOT_DB_PATH) as sess:
                misc = sess.query(Misc).first()
                volts = getattr(misc, 'output_usage_volts', None) if misc else None
                chans = sess.query(OutputChannel).filter(
                    OutputChannel.output_id.in_(ids)).all()
                by_out = {}
                for ch in chans:
                    try:
                        opts = json.loads(ch.custom_options or '{}')
                    except Exception:
                        opts = {}
                    by_out.setdefault(ch.output_id, {})[ch.channel] = opts.get('amps')
                sess.expunge_all()
            cmap = getattr(self, '_channel_map', {}) or {}
            for p in self._profiles:
                chs = by_out.get(p.actuator_id) or {}
                want = cmap.get(p.actuator_id, 0)
                want = want if isinstance(want, int) else 0
                amps = chs.get(want, chs.get(0))
                kw = electric_kw(amps, volts)
                if kw > 0.0:
                    # ⚠ **제자리에서** 고친다 — 비용 함수(`_build_cost_fn`)가 만들 때 받은
                    #   이 dict 를 들고 있다. 새 dict 로 바꾸면 비용 순서에 영영 안 닿는다.
                    if p.capacity_meta is None:
                        p.capacity_meta = {}
                    p.capacity_meta['elec_kw'] = kw
        except Exception:
            self.logger.debug('_reload_profiles: 전기소모량 읽기 실패 — 기본값 사용',
                              exc_info=True)

    def _apply_pending_commissioning_anchors(self, facility_uuid: str) -> None:
        """Read unconsumed commissioning_state anchors and inject into calibration.

        Anchors written by the device check wizard (verdict='ok') seed each
        RLSCalibrator's k_hat with the measured value so the CalibrationRegistry
        gains a trusted K baseline immediately. sensor_suspect flags also force
        ActuatorFeedbackRegistry trust_score to its floor.

        Variable naming: the wizard records var='T'|'RH'|'CO2' but the
        RLSCalibrator slots are keyed by 'temperature'|'humidity'|'co2'. We
        translate at read time.
        """

        # Build actuator_id → kind map from currently loaded profiles

        try:
            from aot.databases.models import GeoFacility
            from aot.config import AOT_DB_PATH
            from aot.databases.utils import session_scope
            from sqlalchemy.orm.attributes import flag_modified

            with session_scope(AOT_DB_PATH) as sess:
                facility = sess.query(GeoFacility).filter_by(
                    unique_id=facility_uuid).first()
                if facility is None:
                    return
                state = dict(facility.commissioning_state or {})
                # 기능 상태가 점검 판정을 근거로 싣는다(읽기만, 1단계).
                self._commissioning_state = dict(state)
                if not state.get('pending_anchors'):
                    # Still apply sensor_suspect flags (idempotent, fast)
                    self._apply_sensor_suspect_flags(state.get('commissioning_flags', {}))
                    return

                anchors = list(state.get('calibration_anchors', []))
                consumed_count = 0
                for anchor in anchors:
                    if anchor.get('consumed'):
                        continue
                    # ⚠ 점검 기준값을 RLS 에 **심지 않는다**(2026-09-22). RLS 가 이제
                    #   배우는 것은 모델 대비 배율 θ(무차원)인데, 점검의 k_measured 는
                    #   시험 중 관측된 변화량(native)이라 같은 자리에 넣으면 모델을
                    #   그 배수로 키운다. 예전 K 모델에서도 단위가 달랐다. 기준값은
                    #   시설 상태에 그대로 남는다 — 그 시험의 예측값을 함께 남기게
                    #   되면 θ = 관측/예측 으로 옮길 수 있다.
                    anchor['consumed'] = True
                    consumed_count += 1

                # Apply sensor_suspect flags
                self._apply_sensor_suspect_flags(state.get('commissioning_flags', {}))

                if consumed_count:
                    state['calibration_anchors'] = anchors
                    state['pending_anchors'] = False
                    facility.commissioning_state = state
                    flag_modified(facility, 'commissioning_state')
                    sess.commit()
                    self.logger.info(
                        'commissioning: applied %d calibration anchor(s) '
                        'from facility %s', consumed_count, facility_uuid)
        except Exception as exc:
            self.logger.debug('commissioning anchor apply failed: %s', exc)

    def _apply_sensor_suspect_flags(self, flags: dict) -> None:
        """Drop trust_score to floor for actuators flagged as sensor_suspect."""
        for aid, flag_val in (flags or {}).items():
            if flag_val == 'sensor_suspect':
                fb = self._feedback_registry._records.get(aid)
                if fb and fb.trust_score > 0.1:
                    fb.trust_score = 0.1
                    fb.mismatch_count += 10
