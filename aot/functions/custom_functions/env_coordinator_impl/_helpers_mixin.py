# coding=utf-8
"""
_helpers_mixin.py — HelpersMixin: small per-cycle helpers.
"""

import json
import time
from datetime import datetime, timedelta
from typing import Any, Optional, Tuple

from aot.databases.models import Actions
from aot.functions.utils.env_control import (
    CH_DISPATCH_FAIL,
    REASON_SAFETY_POST_GATE,
    REASON_SAFETY_PRE_GATE,
    write_decision_log,
)
from aot.functions.utils.env_control import humid_regime as HR
from aot.functions.utils.env_control.log_channels import REASON_FROST_PROTECT
from aot.utils import clock_hhmm as _clock
from aot.utils import psychro
from aot.functions.utils.env_control.dispatch_adapters import (
    PulsedDoseAdapter, _raise_if_failed, screen_partial_ok)
from aot.functions.utils.env_control import pulse_fog as _PF
from aot.utils import sensor_status as _sensor_status
from aot.functions.utils.env_control.types import SituationReport
from aot.utils import measurement_freshness as _freshness
from aot.utils.database import db_retrieve_table_daemon


# ─────────────────────────────────────────────────────────────────────────────
# 실내 VPD 측정 잡음 필터 (2026-08-06 aot-005 야간 창호 진동)
# ─────────────────────────────────────────────────────────────────────────────
# VPD 는 센서가 직접 주는 값이 아니라 T·RH 에서 계산된다. 그래서 습도 센서의
# 최소 눈금(정수 %) 하나가 그대로 VPD 계단이 된다 — 23°C/85% 에서 RH 1%
# = 0.028kPa 로, 제어 허용오차(tolerance_vpd 기본 0.1kPa)의 28% 다. 외란이 전혀
# 없는 새벽에도 RH 가 85↔86 을 오가는 것만으로 조율기 입력이 계속 흔들리고,
# 그 흔들림이 개구부 명령에 실려 창이 밤새 움직였다(실측 6시간 12회).
#
# 대책: 지수이동평균으로 눈금 디더를 눌러 준다. 다만 순수 EMA 는 실제 전이
# (일출 직후 VPD 급상승 등)까지 늦추므로, 필터값과 원값이 _VPD_EMA_SNAP 이상
# 벌어지면 실제 전이로 보고 즉시 원값으로 붙는다. 덕분에 추종 지연은 항상
# _VPD_EMA_SNAP 이하로 유한하게 묶인다.
# @manual ai/env-control#l2-situationreport-evaluation
_VPD_EMA_ALPHA = 0.3    # 평활 계수. 시상수 ≈ (1-α)/α = 2.3 사이클
_VPD_EMA_SNAP  = 0.10   # kPa. 이만큼 벌어지면 즉시 추종(지연 상한이기도 하다)
# @manual-end


# @manual ai/env-control#l2-situationreport-evaluation
def smooth_vpd(prev: Optional[float], raw: float,
               alpha: float = _VPD_EMA_ALPHA,
               snap: float = _VPD_EMA_SNAP) -> float:
    """VPD 측정 EMA 한 스텝. prev=None(첫 샘플)이거나 snap 초과면 raw 를 그대로 쓴다."""
    if prev is None or abs(raw - prev) >= snap:
        return raw
    return prev + alpha * (raw - prev)


# 온도·습도도 같은 방식으로 거른다(2026-09-22). VPD 만 거르면 T/RH 를 직접 쓰는
# 곳 — 온도 상한 항, 분무 습도 잠금(보조 습도 목표 + 5 %, 히스테리시스 없음) — 에
# 습도 눈금 1 % 디더가 그대로 들어간다. **VPD 가 T/RH 계산값이면 걸러진 T/RH 로
# 다시 계산한다** — 둘을 따로 거르면 VPD 와 T/RH 가 서로 다른 순간을 말한다.
# snap 은 "실제 전이" 로 보고 즉시 따라붙는 폭이자 지연 상한이다: 온도 눈금
# 0.1 °C·습도 눈금 1 % 의 디더는 누르고, 그보다 확실히 큰 변화는 바로 반영한다.
# ⚠ **안전 판단은 원값을 쓴다.** 게이트(한파는 공간 극값)와 하드 한계는
#   `T_raw`/`RH_raw` 를 본다 — 보호를 필터 지연만큼 늦출 이유가 없다.
#   극한 고온 보호(`heat_protect`) 단계 1 은 예외로 **필터된 평균** `T` 를 본다 —
#   30 °C 대의 문턱을 극값이나 원값으로 재면 너무 잦게 선다(단계 2 는 하드 한계라 원값).
# @manual ai/env-control#l2-situationreport-evaluation
_T_EMA_SNAP  = 0.5      # °C
_RH_EMA_SNAP = 3.0      # %
# @manual-end


# ─────────────────────────────────────────────────────────────────────────────
# 야간 파킹의 결로 탈출구 (2026-09-22)
# ─────────────────────────────────────────────────────────────────────────────
# 결로 위험 = 실내 온도와 이슬점의 차(이슬점 여유)가 작다. 들어가는 문턱과 나오는
# 문턱을 나눈다 — 새벽 내내 여유가 문턱 위아래로 흔들리면 창이 따라 여닫힌다.
# **두 문턱의 정의는 `humid_regime` 하나다**(2026-10-09): 과습 구간 판정(`HR.ENTER_MARGIN_C`
# 2.0 / `HR.EXIT_MARGIN_C` 3.0)과 이 탈출구는 같은 "이슬점 여유" 이므로 따로 적지 않는다.
# 여유가 이보다 작으면 위험(20 °C 에서 RH ≈ 88 %), 탈출 중이면 EXIT 만큼 회복돼야 다시 닫는다.
# @manual ai/env-control#settings-ventilation
_MIX_FRACTION         = 0.1   # "조금 섞으면" — 외기 10 % 와 섞은 공기로 판정
_CONDENSATION_MIN_GAIN_C = 0.3  # 섞었을 때 여유가 이만큼은 늘어야 연다(이미 열려 있으면 절반)
# @manual-end


# ─────────────────────────────────────────────────────────────────────────────
# 야간 파킹 직전의 완충 구간 (2026-10-09 김제 육묘장3)
# ─────────────────────────────────────────────────────────────────────────────
# 해 질 무렵에는 실내 상대습도가 오르고 실외 공기가 더 건조해서, "환기하면 VPD 가 오른다" 가
# 창을 연다 — 그런데 10분 뒤 야간 파킹이 그 창을 닫는다. 실측: 16:48 12 % → 17:49 91 %
# (근거 1), 17:59 파킹 → 18:42 0 %. 열었다 닫는 모터 이동, 일몰 직전의 온도 하강, 찬 공기가
# 모종에 닿는 것이 전부 헛수고다.
# 그래서 파킹이 **시작되기 전** 이 시간 안에서는 창이 VPD·습도 요구로 **더 열리지 않는다**
# (닫는 쪽은 그대로, 안전·한계 사유는 그대로 이긴다 — `coordinator.decide_parking`).
# 창의 끝은 파킹 시작과 같은 기준에서 센다(`_night_vent_clock` 한 곳) — 일몰 기준이면
# 일몰 − 오프셋, 시각 기준이면 시작 시각. 45분은 사이클 4~5번이다: 위 실측의 오름세(17:09 40 % →
# 17:49 91 %)를 끊기엔 충분하고, 오후의 정상 환기를 건드리지 않을 만큼은 짧다.
# @manual ai/env-control#settings-ventilation
NIGHT_VENT_TAPER_S = 45 * 60.0
# @manual-end


def _svp_kpa(T: float) -> float:
    """포화 수증기압 [kPa] — 정본은 `psychro.svp`."""
    return psychro.svp(T)


def _dewpoint_from_e(e_kpa: float) -> Optional[float]:
    """수증기압 [kPa] → 이슬점 [°C]. 0 이하·None 이면 None — 정본은 `psychro.dewpoint`."""
    return psychro.dewpoint(e_kpa)


# @manual ai/env-control#settings-ventilation
def dewpoint_margin(T: Optional[float], RH: Optional[float]) -> Optional[float]:
    """실내 온도 − 이슬점(°C). 모르면 None."""
    if T is None or RH is None or RH <= 0:
        return None
    td = _dewpoint_from_e(RH / 100.0 * _svp_kpa(T))
    return None if td is None else T - td


# @manual ai/env-control#settings-ventilation
def condensation_escape(T_in, RH_in, T_out, RH_out,
                        was_escaping: bool = False,
                        warm_side: bool = False) -> bool:
    """야간 파킹을 풀어야 하는가 — 결로가 임박했고, 환기가 그것을 덜어 줄 때.

    외기를 `_MIX_FRACTION` 만큼 섞은 공기의 이슬점 여유가 지금보다 **커야** 한다.
    같은 기압에서 수증기압과 온도가 섞인 비율대로 선형으로 섞인다고 본다. 차가운
    외기는 실내를 식혀 상대습도를 올릴 수 있으므로(예: 실내 15 °C·95 %, 실외
    5 °C·90 %), 실외가 건조하다는 것만으로는 열지 않는다.

    실외 값을 모르면 풀지 않는다 — 파킹은 사용자가 켠 옵션이고, 모르는 채로
    푸는 것은 그 결정을 근거 없이 뒤집는 것이다(습도 상한 탈출구는 따로 있다).

    `warm_side` — 보온이 필요한 쪽(난방 요구 또는 실내가 목표+허용오차 이하)이면 실외가
    `HR.HEAT_DEMAND_COLD_DELTA_C` 넘게 차가울 때 열지 않는다(온도가 이슬점 판단을 이긴다).
    """
    if None in (T_in, RH_in, T_out, RH_out):
        return False
    margin = dewpoint_margin(T_in, RH_in)
    if margin is None:
        return False
    limit = HR.EXIT_MARGIN_C if was_escaping else HR.ENTER_MARGIN_C
    if margin >= limit:
        return False
    e_in  = RH_in / 100.0 * _svp_kpa(T_in)
    e_out = RH_out / 100.0 * _svp_kpa(T_out)
    T_mix = T_in + _MIX_FRACTION * (T_out - T_in)
    e_mix = e_in + _MIX_FRACTION * (e_out - e_in)
    td_mix = _dewpoint_from_e(e_mix)
    if td_mix is None:
        return False
    # ⚠ **여유가 "조금이라도" 늘면 여는 것으로는 부족하다** (2026-10-01). 섞은 공기가
    #   따뜻해서 여유가 0.2 °C 늘어나는 것만으로 밤새 창이 열렸다 — 실외 이슬점이 실내보다
    #   **높아** 습기를 들이는 중이었는데도(로컬 3포장 22~01시). 두 조건을 더한다:
    #   ① 실외 이슬점이 실내보다 `HR.RELIEF_DEW_GAP_C` 이상 낮다(수증기압 기준, 이미 열려
    #   있으면 절반) ② 여유가 `_CONDENSATION_MIN_GAIN_C` 이상 는다.
    if not HR.relief_allowed(T_in, RH_in, T_out, RH_out, was_open=was_escaping,
                             heat_demand=warm_side):
        return False
    gain_needed = _CONDENSATION_MIN_GAIN_C * (0.5 if was_escaping else 1.0)
    return (T_mix - td_mix) - margin >= gain_needed


# ─────────────────────────────────────────────────────────────────────────────
# 냉·난방 가동 감지 (hvac_interlock)
# ─────────────────────────────────────────────────────────────────────────────
# 냉난방과 환기가 맞서면 에너지를 그대로 버린다. 그런데 "지금 냉난방이 도는가"는
# 조율기가 그 장치를 직접 명령할 때만 자명하다 — 사람이 벽 스위치로 켜는 냉방기는
# 앱이 전기적으로 아무것도 모른다.
#
# **온도로 추론하지 않는다.** "일사가 있는데 실내가 실외보다 낮으면 냉방 중"은
# 그럴듯하지만 실측에서 무너졌다(aot-005, 냉방기 없는 30일 4218표본):
# 일사 300W/m² 이상 구간의 실내-실외 온도차 중앙값이 +0.03°C, 최솟값 -4.22°C 라
# 마진 1.5°C 를 줘도 낮 표본의 13%가 오탐이었다. 환기 중이거나 차광된 온실은
# 실외 기상대(햇볕·복사 지면 위)보다 얼마든지 시원할 수 있다. 이 추론으로
# 개구부를 잠그면 한여름 대낮에 온실을 가둔다.
#
# 그래서 근거는 둘 뿐이고, 없으면 연동은 발동하지 않는다.
#   1) 조율기가 명령한 cooler/heater 액추에이터 (직전 사이클 명령)
#   2) 사용자가 지정한 가동 감지 신호 — 스마트플러그 전력(W), CT 전류(A),
#      보조접점 on/off 등 무엇이든 '켜지면 값이 오르는' 측정값
_HVAC_KINDS = frozenset({'cooler', 'heater'})


def _gate_heat_view(owner, internal: dict) -> dict:
    """게이트가 볼 극한 고온 보호 — {'T': 실내 평균, 'threshold': 문턱 | None, 'tier': 직전 단계}.

    게이트는 보호 판정(`_evaluate_heat_protect`)보다 **먼저** 돈다 — 단계는 직전 사이클의 것이다
    (강풍 2단계 사이클에도 보호는 판정된다, `_act_on_triggered_gate`). 실내는 보호와 같은 필터된
    평균 `internal['T']`. 보호를 껐으면 문턱·단계 둘 다 없다 — 강풍 유지를 고온으로 줄이지 않는다.
    문턱은 보호 설정과 같은 함수로 읽는다(`_heat_protect_config` — 범위 자르기 포함).
    모듈 함수인 이유: 테스트·미리보기가 `_build_gate_env` 를 믹스인 없는 객체로 부른다.
    """
    T = (internal or {}).get('T')
    cfg_fn = getattr(owner, '_heat_protect_config', None)
    try:
        if callable(cfg_fn):
            cfg = cfg_fn(None)
            enabled, thr = bool(cfg.enabled), float(cfg.threshold)
        else:
            en = getattr(owner, 'heat_protect_enabled', None)
            enabled = True if en is None else bool(en)
            v = getattr(owner, 'heat_protect_threshold', None)
            thr = 30.0 if v is None else float(v)
    except (TypeError, ValueError):
        enabled, thr = True, 30.0
    if not enabled:
        return {'T': T, 'threshold': None, 'tier': 0}
    try:
        tier = int(getattr(getattr(owner, '_heat_state', None), 'tier', 0) or 0)
    except (TypeError, ValueError):
        tier = 0
    return {'T': T, 'threshold': thr, 'tier': tier}


def _first_not_none(*values):
    """앞에서부터 None 이 아닌 첫 값, 없으면 None.

    `internal.get('T_max', internal.get('T'))` 처럼 쓰면 키가 **있고 값이
    None** 일 때 폴백에 닿지 못한다 — 실내 측정이 없는 사이클이 정확히 그
    모양이다(`situation.assess` 주석).
    """
    for v in values:
        if v is not None:
            return v
    return None


class HelpersMixin:
    """Mixin: VPD setpoint, time window, end behaviors, sensor collection, gate env, dispatch."""

    _CACHED_TZ_SENTINEL = object()  # sentinel to distinguish "cache not yet resolved" state

    # ── Growth Schedule ───────────────────────────────────────────────────────

    # @manual ai/env-control#methods-setpoint-curves
    def _get_weeks_elapsed(self) -> float:
        """구획 시작일 이후 경과 주차(소수).

        **주차의 정본은 `aot.utils.method.weeks_elapsed_at()` 하나다.** 구획
        모달과 일지도 같은 함수를 쓴다 — 셋이 따로 세면 제어가 쓰는 목표와
        화면이 보여 주는 목표가 갈린다(예전에는 화면 둘이 `days // 7` 로
        내림해 최대 한 주치 어긋났다).

        Wall-clock policy: missed downtime is NOT compensated automatically.
        ⚠ 예전에는 `schedule_week_offset` 옵션으로 수동 보정했지만, 그 옵션은
        2026-08-27 에 뺐다(설계문서 D19 — `docs/design/coordinator-plot-targets.md`).
        생장 시계가 실측과 어긋나면 구획의 `started_on` 을 실제 파종일로
        고친다 — 정본이 하나면 두 곳에 적을 일이 없다.

        시작일의 정본은 구획의 `started_on` 이고, 날짜만 있는 값은 **시설
        시간대의 자정 00:00** 으로 읽는다(농부는 UTC 로 심지 않는다).
        Returns 0.0 when there is no plot (no start date to count from).
        """
        started = self._plot_targets().get('started_on')
        if not started:
            return 0.0

        fac_tz = self._get_facility_tz()
        if fac_tz is None:
            self.logger.warning(
                '_get_weeks_elapsed: no device location coordinates — '
                'cannot resolve the plot start date timezone. '
                'Set location coordinates on the device or link a GeoFacility.')
            return 0.0

        try:
            from aot.utils.method import weeks_elapsed_at
            weeks = weeks_elapsed_at(started, tz=fac_tz)
            if weeks is None:
                return 0.0
            return max(0.0, weeks)
        except Exception as exc:
            self.logger.warning('_get_weeks_elapsed parse error: %s', exc)
            return 0.0

    def _get_facility_tz(self) -> 'Any | None':
        """Resolve the timezone from device/facility location coordinates and return a pytz object.

        If a value resolved at initialize() is present in _cached_tz, return it immediately.
        (Zero per-cycle cost for DB queries and TimezoneFinder creation.)

        Priority:
          1. This Function itself (CustomController): timezone column -> latitude/longitude
          2. Linked GeoFacility -> GeoShape centroid coordinates
          3. Linked actuator Output device's timezone/coordinates
          4. Linked sensor Input device's timezone/coordinates (via Actions)
          5. None (handled by the caller — farmers have no UTC concept, so no UTC fallback is used)

        Uses aot.utils.device_tz.resolve_tz_from_coords to share the module cache.
        """
        # Cache hit — after initialize(), every cycle returns immediately here
        # _CACHED_TZ_SENTINEL: not yet resolved / None: resolved but no coordinates
        cached = getattr(self, '_cached_tz', self._CACHED_TZ_SENTINEL)
        if cached is not self._CACHED_TZ_SENTINEL:
            return cached

        import pytz
        from aot.utils.database import db_retrieve_table_daemon

        def _tz_from_row(row: Any) -> 'Any | None':
            """행(장치)의 시간대를 **배치에서** 해석한다(L4, 결정 ①: 공간 상속).
            장치는 더 이상 자기 timezone 컬럼을 두지 않는다 — `resolve_tz` 가
            배치 도형에서 상속 tz 를 푼다. 자리 기반(explicit 승격분 포함)으로
            풀리면 그 tz, 농장 전역 폴백뿐이면 None 으로 체인의 다음 링크로 내려간다.
            """
            if row is None:
                return None
            from aot.utils.timekit import resolve_tz, SOURCE_SYSTEM, SOURCE_UTC
            _tz, _src = resolve_tz(row)
            return None if _src in (SOURCE_SYSTEM, SOURCE_UTC) else _tz

        # ── 1. Function itself (CustomController record) ────────────────────
        try:
            from aot.databases.models.controller import CustomController as CC
            row = db_retrieve_table_daemon(CC, unique_id=self.unique_id)
            tz = _tz_from_row(row)
            if tz:
                return tz
        except Exception as exc:
            self.logger.warning('_get_facility_tz function-coord error: %s', exc)

        # ── 2. Linked GeoFacility ─────────────────────────────────────────
        # resolve_timezone() accesses self.shape (a lazy relationship), so it
        # must be called with an open session (using session_scope directly).
        facility_id = getattr(self, 'geo_facility_id_device_id', None) or ''
        if facility_id:
            try:
                from aot.databases.models.geo import GeoFacility
                from aot.config import AOT_DB_PATH
                from aot.databases.utils import session_scope
                with session_scope(AOT_DB_PATH) as sess:
                    fac = sess.query(GeoFacility).filter(
                        GeoFacility.unique_id == facility_id).first()
                    if fac is not None:
                        tz_obj = fac.resolve_timezone()
                        sess.expunge_all()
                        if tz_obj:
                            return tz_obj
            except Exception as exc:
                self.logger.debug('_get_facility_tz facility error: %s', exc)

        # ── 3. Linked actuator Output device ─────────────────────────────
        try:
            from aot.databases.models.output import Output
            profiles = getattr(self, '_profiles', [])
            for profile in profiles:
                act_id = getattr(profile, 'actuator_id', None)
                if not act_id:
                    continue
                out = db_retrieve_table_daemon(Output, unique_id=act_id)
                tz = _tz_from_row(out)
                if tz:
                    return tz
        except Exception as exc:
            self.logger.debug('_get_facility_tz actuator-coord error: %s', exc)

        # ── 4. Linked sensor Input device (via Actions) ──────────────────────
        try:
            from aot.databases.models.input import Input
            from aot.databases.models.function import Actions
            import json as _json
            actions = db_retrieve_table_daemon(Actions, entry='all',
                                               custom_name='function_id',
                                               custom_value=self.unique_id)
            for action in (actions or []):
                try:
                    opts = _json.loads(action.custom_options or '{}')
                    input_id = (opts.get('input_id')
                                or opts.get('measurement_device_id') or '')
                    if not input_id:
                        continue
                    inp = db_retrieve_table_daemon(Input, unique_id=input_id)
                    tz = _tz_from_row(inp)
                    if tz:
                        return tz
                except Exception:
                    continue
        except Exception as exc:
            self.logger.debug('_get_facility_tz input-coord error: %s', exc)

        return None

    # ── 구획(프로그램) 목표 ───────────────────────────────────────────────

    # @manual ai/env-control#targets-read, ai/env-control#targets-no-plot
    def _load_plot_targets(self) -> dict:
        """이 시설에서 지금 기르는 구획의 단계 목표를 읽는다 → dict.

        **목표의 정본은 프로그램이다.** 코디네이터는 안전 가이드라인(한계·guide
        범위)과 장비만 갖는다. 예전에는 같은 값을 함수 옵션에도 넣게 해서 사람이
        두 곳에 설정해야 했다.

        Flask 모델을 쓰므로 데몬 스레드에서는 앱 컨텍스트를 열어야 한다
        (`_profile_loader_mixin` 과 같은 방식). 실패하면 **빈 목표**를 돌려준다 —
        목표 없이 guide 범위 안에서 도는 것이 이미 정의된 동작이라, 여기서
        예외를 올려 사이클을 죽이는 것보다 낫다.
        """
        empty = {'vpd': {'value': None, 'method_id': None},
                 'co2': {'value': None, 'method_id': None},
                 'dli': None, 'gdd_daily': None, 'T_base': None,
                 'guide': {'temp_day': None, 'temp_night': None, 'rh': None},
                 'started_on': None, 'plot_uuid': None, 'plot_name': None,
                 'stage': None, 'reason': 'unavailable'}
        try:
            from aot.space import coordinator_plot
            from aot.databases.app_holder import run_in_app
            from aot.databases.models import CustomController

            def _read():
                fn = CustomController.query.filter_by(
                    unique_id=self.unique_id).first()
                return coordinator_plot.control_targets(fn) if fn else empty

            return run_in_app(_read, default=empty)
        except Exception as exc:                                # noqa: BLE001
            self.logger.debug('_load_plot_targets failed: %s', exc)
            return empty

    def _plot_targets(self) -> dict:
        """사이클 안에서 재사용하는 캐시. `_run_cycle` 이 매 사이클 비운다.

        사이클 하나에서 VPD·CO₂·DLI·GDD 가 각자 읽으면 DB 를 네 번 친다. 더
        나쁜 것은 **그 사이에 값이 바뀌면 한 사이클 안에서 서로 다른 목표를
        보게 되는 것**이다.
        """
        cached = getattr(self, '_plot_targets_cache', None)
        if cached is None:
            cached = self._load_plot_targets()
            self._plot_targets_cache = cached
        return cached

    # @manual ai/env-control#targets-read
    def _crop_params(self):
        """Big-Leaf 모델 상수 → `CropParams`.

        **정본은 구획의 프로그램**(`photosynthesis`)이고, 키 이름이 `CropParams`
        와 같아 그대로 얹는다. 프로그램에 없는 항목은 기본값이 남는다.

        구획이 없으면 기본값(generic)이다 — 광합성 모드는 "이 작물을 최적화"
        하는 기능이라 기를 것이 없으면 최적화할 대상도 없다. 예전에는 코드에
        박힌 작물 5종 중 하나를 함수 설정에서 고르게 했는데, 같은 작물 정보를
        프로그램과 함수 두 곳에서 고르는 셈이었다.
        """
        from aot.functions.utils.env_control.photosynthesis import CropParams

        cached = getattr(self, '_crop_params_cache', None)
        if cached is not None:
            return cached
        params = CropParams()
        model = (self._plot_targets() or {}).get('model') or {}
        for key, val in model.items():
            if hasattr(params, key) and val is not None:
                try:
                    setattr(params, key, float(val))
                except (TypeError, ValueError):
                    continue
        t_base = (self._plot_targets() or {}).get('T_base')
        if t_base is not None:
            params.T_base = float(t_base)
        name = (self._plot_targets() or {}).get('plot_name')
        if name:
            params.name = name
        self._crop_params_cache = params
        return params

    # @manual ai/env-control#targets-read, ai/env-control#settings-light
    def _light_saturation(self):
        """지금 기르는 작물의 광포화점 [W/m²] — 없으면 None.

        ⚠ **`light_max` 가 이 값을 겸하면 안 된다.** 그 칸의 뜻은 "차광막을
          닫는 광량"(설비·운영 정책)이고 광포화점은 **작물 성질**이라 출처가
          다르다. 겸하게 두면 차광을 일찍 하려고 낮추는 순간 광합성 모델이
          "빛은 이미 충분하다" 로 판정한다.

          2026-08-27 실측: `light_max=250` 인 코디네이터 둘이, 실측 일사가
          542·650 W/m² 인 환경에서 **광 제한을 영영 못 봤다**. 둘 다
          `photosynth_mode_enabled` 가 켜져 있어 그 판정이 제어로 흘렀다.

        정본은 구획의 프로그램(`photosynthesis.K_L`)이다 — 프리셋이 아니다.
        `_crop_params()` 가 이미 그 JSON 을 얹어 두므로 여기서 다시 읽지
        않는다: 두 벌이 되면 갈라지고, 갈라지면 화면과 제어가 다른 포화점을
        본다.

        None 이면 판정은 시스템 기본(`situation._LIGHT_SAT`, 600)으로
        돌아간다. **0 을 돌려주지 말 것** — 0 을 유효한 포화점으로 읽는 자리가
        생기면 "언제나 광 충분" 이 되어 위 사고가 그대로 재현된다.
        """
        from aot.functions.utils.env_control.photosynthesis import (
            light_saturation_wm2)
        try:
            return light_saturation_wm2(self._crop_params())
        except Exception as exc:                                # noqa: BLE001
            self.logger.debug('광포화점 파생 실패: %s', exc)
            return None

    # ── CO₂ setpoint ─────────────────────────────────────────────────────────

    # @manual ai/env-control#targets-read, ai/env-control#l1-envtarget-setpoint, ai/env-control#methods-setpoint-curves
    def _get_co2_setpoint(self) -> 'float | None':
        """지금 따라야 할 CO₂ 목표(ppm) → 없으면 None.

        **정본은 구획의 단계 목표다**(`targets.co2`). 곡선이 걸려 있으면
        (`targets_methods.co2`) 그 Method 를 돌린다. 구획이 없거나 이 항목에
        목표가 없으면 None 이고, 그때 CO₂ 제어는 쉰다.

        CO₂ 센서 출처는 geo/시설 fitting(measurement_type='co2')이 정한다.
        """
        tgt = self._plot_targets().get('co2') or {}
        method_id = (tgt.get('method_id') or '').strip()

        if not method_id:
            val = tgt.get('value')
            return float(val) if val and float(val) > 0 else None

        if getattr(self, '_co2_loaded_method_id', None) != method_id:
            self._co2_method_handler = None
            self._co2_loaded_method_id = method_id

        if self._co2_method_handler is None:
            try:
                from aot.utils.method import load_method_handler
                self._co2_method_handler = load_method_handler(method_id, self.logger)
            except Exception as exc:
                self.logger.error(
                    'CO₂ method load failed (%s): %s', method_id, exc)
                return self._co2_last_sp

        try:
            weeks_elapsed = self._get_weeks_elapsed() or None
            facility_tz   = self._get_facility_tz()
            sp_val, ended = self._co2_method_handler.calculate_setpoint(
                time.time(),
                weeks_elapsed=weeks_elapsed,
                facility_tz=facility_tz,
            )
            if ended:
                sp_val = self._co2_last_sp
            if sp_val is not None:
                self._co2_last_sp = float(sp_val)
            return self._co2_last_sp
        except Exception as exc:
            self.logger.error('CO₂ method calculate_setpoint error: %s', exc)
            return self._co2_last_sp

        return None

    # ── VPD setpoint ─────────────────────────────────────────────────────────

    # @manual ai/env-control#targets-read, ai/env-control#targets-no-plot, ai/env-control#l1-envtarget-setpoint, ai/env-control#methods-setpoint-curves
    def _get_vpd_setpoint(self) -> 'float | None':
        """지금 따라야 할 VPD 목표(kPa) → 없으면 None.

        **정본은 구획의 단계 목표다**(`targets.vpd` / `targets_methods.vpd`).
        없으면 None 이고, 그때 `_run_cycle` 은 guide 범위 중앙으로 돈다 —
        "구획이 없으면 안전 범위만" 이 이미 정의된 동작이다.
        """
        tgt = self._plot_targets().get('vpd') or {}
        method_id = (tgt.get('method_id') or '').strip()

        if not method_id:
            val = tgt.get('value')
            return float(val) if val and float(val) > 0 else None

        # Detect method_id change -> reset handler
        if getattr(self, '_vpd_loaded_method_id', None) != method_id:
            self._vpd_method_handler = None
            self._vpd_method_start = None
            self._vpd_loaded_method_id = method_id

        if self._vpd_method_handler is None:
            try:
                from aot.utils.method import load_method_handler, parse_db_time
                from aot.databases.models import CustomController
                from aot.utils.timekit import utc_now
                from aot.config import AOT_DB_PATH
                from aot.databases.utils import session_scope

                self._vpd_method_handler = load_method_handler(method_id, self.logger)

                # Load method_start_time stored in the DB (if absent, store the current time)
                with session_scope(AOT_DB_PATH) as sess:
                    ctrl = sess.query(CustomController).filter(
                        CustomController.unique_id == self.unique_id).first()
                    if ctrl is not None:
                        stored = parse_db_time(ctrl.method_start_time)
                        if stored is None:
                            stored = utc_now()
                            ctrl.method_start_time = stored.isoformat()
                            sess.commit()
                        self._vpd_method_start = stored
                        sess.expunge_all()

                if self._vpd_method_start is None:
                    self._vpd_method_start = utc_now()

            except Exception as exc:
                self.logger.error(
                    'VPD method load failed (%s): %s', method_id, exc)
                return self._vpd_last_sp

        try:
            weeks_elapsed = self._get_weeks_elapsed() or None
            facility_tz   = self._get_facility_tz()
            sp_val, ended = self._vpd_method_handler.calculate_setpoint(
                time.time(),
                method_start_time=self._vpd_method_start,
                weeks_elapsed=weeks_elapsed,
                facility_tz=facility_tz,
            )
            if ended:
                sp_val = self._vpd_last_sp
            if sp_val is not None:
                self._vpd_last_sp = float(sp_val)
            return self._vpd_last_sp
        except Exception as exc:
            self.logger.error('VPD method calculate_setpoint error: %s', exc)
            return self._vpd_last_sp

        return None

    # ── Photoperiod / time window ─────────────────────────────────────────────

    @staticmethod
    def _hours_to_hhmm(anchor: str, offset_hours: float) -> str:
        """Shift anchor HH:MM by offset_hours and return result as HH:MM string.

        Example: anchor='12:00', offset=-7.0 → '05:00'
        Wraps within 00:00–23:59 (24h clock).
        """
        try:
            ah, am = (int(x) for x in anchor.split(':'))
        except Exception:
            ah, am = 12, 0
        total_min = ah * 60 + am + int(round(offset_hours * 60))
        total_min = total_min % (24 * 60)
        return f'{total_min // 60:02d}:{total_min % 60:02d}'

    # @manual ai/env-control#time-control
    def _get_time_window(self) -> tuple[str, str]:
        """Return (start_hhmm, end_hhmm) for the active time window.

        When photo_method_id is set, the Method returns photoperiod length (hours)
        and the window is centred on photo_anchor. Falls back to static
        time_start / time_end when no Method is configured.
        """
        method_id = self.photo_method_id_device_id or ''
        if not method_id:
            return self.time_start or '06:00', self.time_end or '20:00'

        if getattr(self, '_photo_loaded_method_id', None) != method_id:
            self._photo_method_handler = None
            self._photo_loaded_method_id = method_id

        if self._photo_method_handler is None:
            try:
                from aot.utils.method import load_method_handler
                self._photo_method_handler = load_method_handler(method_id, self.logger)
            except Exception as exc:
                self.logger.error('Photoperiod method load failed (%s): %s', method_id, exc)
                return self.time_start or '06:00', self.time_end or '20:00'

        try:
            weeks_elapsed = self._get_weeks_elapsed() or None
            facility_tz   = self._get_facility_tz()
            photo_h, _ = self._photo_method_handler.calculate_setpoint(
                time.time(),
                weeks_elapsed=weeks_elapsed,
                facility_tz=facility_tz,
            )
            if photo_h is None or photo_h <= 0:
                return self.time_start or '06:00', self.time_end or '20:00'

            anchor = self.photo_anchor or '12:00'
            start  = self._hours_to_hhmm(anchor, -photo_h / 2.0)
            end    = self._hours_to_hhmm(anchor, +photo_h / 2.0)
            return start, end
        except Exception as exc:
            self.logger.error('Photoperiod method calculate error: %s', exc)
            return self.time_start or '06:00', self.time_end or '20:00'

    # @manual ai/env-control#time-control
    def _in_time_window(self) -> bool:
        """Return True if current time is within the active time window.

        시각은 **시설 현지 시각**이다(`_facility_local_now`). 서버 시각으로
        재면 다른 시간대의 시설이 서버의 하루를 따라 켜지고 꺼진다 — 광주기
        Method 는 이미 시설 시간대로 창을 계산하는데 비교만 서버 시각이면
        둘이 어긋난다.
        """
        try:
            now = _clock.minutes_of_day(self._facility_local_now())
            start, end = self._get_time_window()
            # ⚠ **분 단위 정수로 비교한다.** 예전에는 `'HH:MM'` 문자열끼리 사전식
            #   비교라 `'6:00'` 처럼 자리를 안 맞춘 값이면 창이 뒤집혔다. 못 읽는
            #   값(옛 설치에 남은 것)은 그 칸의 기본값으로 대신한다 — 저장 단계가
            #   이제 그런 값을 거부하므로(`constraints_pass_hhmm`) 새로 생기지 않는다.
            start_min = _clock.parse_hhmm(start)
            end_min = _clock.parse_hhmm(end)
            if start_min is None or end_min is None:
                self._log_unreadable_clock_once('time_start/time_end', start, end)
                start_min = 6 * 60 if start_min is None else start_min
                end_min = 20 * 60 if end_min is None else end_min
            # start > end 이면 자정을 넘는 창(overnight)이다.
            return _clock.in_window(now, start_min, end_min)
        except Exception:
            return True

    def _log_unreadable_clock_once(self, what, *values) -> None:
        """읽을 수 없는 시각 옵션을 한 번만 알린다(매 사이클이면 로그를 밀어낸다)."""
        seen = self.__dict__.setdefault('_unreadable_clock_logged', set())
        if what in seen:
            return
        seen.add(what)
        self.logger.error(
            '%s: 시각(HH:MM)으로 읽을 수 없는 값 %r — 기본값으로 대신한다. '
            '옵션을 HH:MM 로 다시 저장하세요.', what, values)

    # ── 야간 개구부 파킹 ───────────────────────────────────────────────────────

    # @manual ai/env-control#settings-ventilation
    def _night_vent_parked(self, internal: dict = None,
                           external: dict = None,
                           warm_side: bool = False) -> bool:
        """지금 개구부를 야간 파킹해야 하는가 — `_night_vent_decide` 의 앞쪽만 본다."""
        return self._night_vent_decide(internal, external, warm_side)[0]

    # @manual ai/env-control#settings-ventilation
    def _night_vent_decide(self, internal: dict = None,
                           external: dict = None,
                           warm_side: bool = False) -> Tuple[bool, Optional[float]]:
        """(지금 개구부를 야간 파킹해야 하는가, 파킹 시작까지 남은 초).

        둘째 값은 **파킹 직전 완충 구간**(`NIGHT_VENT_TAPER_S`) 안에서만 있고 아니면 None
        이다. 구간 안에서는 창이 VPD·습도 요구로 더 열리지 않는다(`coordinator.decide_parking`
        의 `taper_ids`). 하드 임계·결로 탈출구가 파킹을 푸는 순간에는 이 값도 None 이다 —
        열어야 하는 이유가 서 있는데 미리 묶어 둘 수는 없다.

        밤에는 습도가 오르고 이슬이 맺힌다. 해질 무렵 "쓸모 있어 보이던" 개구도 아침까지
        작물을 젖은 채로 둘 수 있어, 환기 대신 장치로 관리하는 편이
        나은 시간대다. 그래서 개구부만 닫고 **냉난방·제습은 그대로 돌린다.**

        ⚠ `time_enable`(시간창)과 섞지 말 것 — 그것은 창밖 시간에 제어를 통째로
          멈춘다(안전 게이트만 보고 종료 동작, `_run_outside_window`). 여기서 하는 것은 수단의
          제한이지 제어의 중단이 아니다. 공유하는 것은 동작이 아니라 기준축뿐이다.

        ## 탈출구 — 닫아 두는 것이 위험해지는 순간

        밤새 잠가 두면 결로·고온이 쌓인다. 하드 임계를 넘으면 파킹을 **푼다** —
        `_force_cool`(너무 덥다)·`_force_dehumid`(너무 습하다)가 그 신호다.
        이것이 없으면 "여력만 묻고 결과는 안 묻는" 실패가 그대로 재현된다.

        `_force_heat`(너무 춥다)는 탈출구가 아니다 — 그쪽은 하드 임계 처리가
        이미 개구부를 0 으로 강제하므로 파킹과 방향이 같다.

        하드 임계보다 앞에서 푸는 탈출구가 하나 더 있다 — **결로가 임박했고, 환기가
        그것을 실제로 덜어 줄 때**(`condensation_escape`). 닫아 두면 수분이 갇힌다.
        그러나 차가운 외기는 실내를 식혀 상대습도를 오히려 올릴 수도 있으므로
        "실외가 건조하다" 만으로는 열지 않는다 — 외기를 조금 섞었을 때 이슬점
        여유가 **벌어지는지** 습공기로 계산한다.

        ## 근거를 모르면 막지 않는다

        좌표가 없어 태양시를 못 구하면 **파킹하지 않는다.** 위치를 모른다는
        이유로 창을 밤새 잠그면, 사용자가 켠 적 없는 위험을 시스템이 만든다
        (`_evening_fog_blocked` 과 같은 판단). 완충 구간도 같다 — 파킹이 언제 시작할지
        모르면 그 앞을 셀 수 없다.
        """
        if not getattr(self, 'night_vent_park', False):
            return False, None

        internal = internal or {}
        if internal.get('_force_cool') or internal.get('_force_dehumid'):
            return False, None                # 선을 넘었다 — 열어서 빼야 한다

        # 난방 요구가 서 있으면(`_force_heat`) 결로 탈출로 열지 않는다 — 난방 중에 창을 여는 것은
        # 열을 버리는 일이다. 온도차가 큰 경우는 `condensation_escape` 가 거른다.
        #
        # **실외 값이 만료됐으면(`_stale` 마지막 캐시 · `_ext_synthetic` 지어낸 값) 탈출구로 열지 않는다**(근거 58,
        # 2026-10-12 김제). 탈출은 "실외가 건조하다" 는 **지금의** 값이 열 근거인데, 만료된 캐시의 옛 값은 그 근거가
        # 못 된다 — 10/10 22:30 밤새 제습으로 열린 창이 기상청 값이 끊긴 뒤에도 3 시간 13~25 % 로 남았다. 파킹이
        # 유지되면 창은 근거 19 로 닫힌다. 하드 임계(`_force_dehumid`)는 위에서 이미 파킹을 풀었으므로 그대로다.
        _ext = external or {}
        _ext_unknown = bool(_ext.get('_stale')) or bool(_ext.get('_ext_synthetic'))
        escape = (False if (internal.get('_force_heat') or _ext_unknown) else condensation_escape(
            internal.get('T'), internal.get('RH'),
            (external or {}).get('T'), (external or {}).get('RH'),
            was_escaping=bool(getattr(self, '_night_condensation_escape', False)),
            warm_side=warm_side))
        # 결로는 보온커튼 틈이 먼저다(`screen_policy`) — 틈을 다 쓰고도 남을 때만 창으로 뺀다.
        escape = escape and bool(getattr(self, '_screen_vent_escape_allowed', True))
        if escape != bool(getattr(self, '_night_condensation_escape', False)):
            # ⚠ error 등급 — 기본 로거가 ERROR 라 info 는 안 남는다. 바뀔 때만.
            self.logger.error(
                'EnvCoordinator 야간 파킹 %s — 결로 여유 %s',
                '해제(환기가 결로를 덜어 줌)' if escape else '복귀',
                'x' if internal.get('T') is None else '%.1f °C' % (
                    dewpoint_margin(internal.get('T'), internal.get('RH')) or 0.0))
        self._night_condensation_escape = escape
        if escape:
            return False, None

        return self._night_vent_clock()

    # @manual ai/env-control#settings-ventilation
    def _night_vent_clock(self) -> Tuple[bool, Optional[float]]:
        """(밤 구간 안인가, 파킹 시작까지 남은 초) — 파킹이 **언제** 시작하는지의 정본.

        둘째 값은 시작 **전** `NIGHT_VENT_TAPER_S` 안일 때만 값이 있다(밤 안이거나 더 이르면
        None). 일몰 기준이든 시각 기준이든 완충 구간의 끝은 파킹의 시작과 같은 줄에서 나온다 —
        따로 적으면 파킹은 10분 일찍 시작하는데 완충은 그 10분 뒤에 끝나는 어긋남이 생긴다.
        시각을 알 수 없으면 (False, None) — 근거를 모르면 막지 않는다.
        """
        basis = str(getattr(self, 'night_vent_basis', 'sun') or 'sun')
        if basis == 'clock':
            raw_start = getattr(self, 'night_vent_start', '') or '18:00'
            raw_end = getattr(self, 'night_vent_end', '') or '06:00'
            # 같은 파서(`aot.utils.clock_hhmm`) — `'6:00'` 같은 값도 분 단위로 바르게 읽는다.
            start_min = _clock.parse_hhmm(raw_start)
            end_min = _clock.parse_hhmm(raw_end)
            if start_min is None or end_min is None:
                self._log_unreadable_clock_once('night_vent_start/night_vent_end',
                                                raw_start, raw_end)
                start_min = 18 * 60 if start_min is None else start_min
                end_min = 6 * 60 if end_min is None else end_min
            try:
                now_dt = self._facility_local_now()
            except Exception as exc:
                self.logger.debug('야간 파킹 현지시각 실패 (파킹 안 함): %s', exc)
                return False, None
            # 자정을 넘는 구간이 정상이다 — 18:00~06:00 이 하룻밤이다.
            in_night = _clock.in_window(_clock.minutes_of_day(now_dt), start_min, end_min)
            if in_night:
                return True, None
            until = (start_min * 60 - (
                now_dt.hour * 3600 + now_dt.minute * 60 + now_dt.second)) % 86400
            return False, (float(until) if 0 < until <= NIGHT_VENT_TAPER_S else None)

        try:
            from aot.utils.solar import sun_times
            from aot.utils.timekit import utc_now
            st = sun_times(target_id=self.unique_id)
            if st is None or st.sunset is None:
                return False, None
            # ⚠ 음수 오프셋은 받지 않는다 — 일몰 **뒤에** 닫히게 되는데, 그
            #   지연이야말로 이 옵션이 없애려는 것이다.
            offset = max(0.0, float(
                getattr(self, 'night_vent_sunset_offset_min', 0.0) or 0.0))
            now = utc_now()
            park_start = st.sunset - timedelta(minutes=offset)
            if now >= park_start:
                return True, None
            # 자정을 넘긴 이른 새벽 — 아직 일출 전이면 계속 파킹.
            if st.sunrise is not None and now < st.sunrise:
                return True, None
            until = (park_start - now).total_seconds()
            return False, (until if until <= NIGHT_VENT_TAPER_S else None)
        except Exception as exc:
            self.logger.debug('야간 파킹 판정 실패 (파킹 안 함): %s', exc)
            return False, None

    # @manual ai/env-control#time-control, ai/env-control#settings-ventilation
    def _facility_local_now(self):
        """시설 현지 시각. 시간대를 모르면 농장 시각(그것도 모르면 UTC)으로 물러난다.

        같은 서버가 여러 지역의 시설을 돌리므로 서버 시각을 쓰면 쿠마모토
        온실이 서울 시각으로 밤을 맞는다. 운전 시간대(`_in_time_window`)와
        야간 파킹이 모두 이 시각을 쓴다. 예전에는 시설 시간대를 못 풀면 서버
        시계(`datetime.now()`, naive)로 물러났다 — 컨테이너 `TZ` 에 따라 값이 달랐다.
        물러나는 길은 timekit 의 폴백 사슬(장소 → 농장 → UTC) 하나다.
        이 메서드는 시험이 갈아끼우는 자리라 이름을 남긴다.
        """
        from aot.utils.timekit import FARM, to_tz, utc_now
        fac_tz = self._get_facility_tz()
        return to_tz(utc_now(), fac_tz if fac_tz is not None else FARM)

    # @manual ai/env-control#settings-screen
    def _warn_inert_options_once(self) -> None:
        """입력됐지만 **안 쓰이는** 값을 기동 후 한 번 알린다.

        저장 화면이 이 상태를 만들지 못하게 막지만, **이미 그런 설치**는 아무도
        알려 주지 않는다 — 실측(2026-08-27 쿠마모토): `actuation_period_sec`
        1200 을 적어 두고 실제로는 `gentle` 의 600 으로 돌고 있었다.

        ⚠ **한 번만 찍는다.** 매 사이클이면 정작 읽어야 할 로그를 밀어낸다.
        ⚠ **등급은 error 다.** 컨트롤러 로거는 `log_level_debug` 가 꺼져 있으면
          ERROR 라, warning 으로 찍으면 기본 설치에서 아무 데도 안 남는다.
        ⚠ **DB 행이 아니라 파싱된 속성을 본다.** 그것이 실제로 적용된 값이고,
          행을 어디에 들고 있는지에 의존하지 않는다.
        """
        if getattr(self, '_inert_logged', False):
            return
        self._inert_logged = True
        try:
            from aot.functions.custom_functions.env_coordinator_impl \
                ._function_info import _INERT_UNLESS, inert_options
            saved = {}
            for opt, cond, _need, gate in _INERT_UNLESS:
                for key in (opt, cond, gate):
                    if key and key not in saved:
                        saved[key] = getattr(self, key, None)
            for opt, cond, need in inert_options(saved):
                self.logger.error(
                    "설정한 '%s' 값(%r)은 지금 쓰이지 않습니다 — "
                    "'%s' 가 '%s' 일 때만 적용됩니다.",
                    opt, saved.get(opt), cond, need)
        except Exception:
            self.logger.debug('안 쓰이는 옵션 점검 실패', exc_info=True)

    def _warn_light_band_conflict_once(self) -> None:
        """광량 상·하한이 서로 모순이면 기동 후 한 번 알린다.

        차광막을 닫으면 그 아래 광량은 `상한 × 총 투과율`(피복 × 차광막) 까지
        떨어진다. 그 값이 하한보다 낮으면 **어떤 개도로도 두 기준을 함께
        만족할 수 없다** — 밝아서 닫으면 이번엔 어둡다.

        예(영양 육묘장): 상한 250 · 피복 0.85 · 차광막 0.5 → 닫으면 106 인데
        하한이 150 이다. 사람이 고쳐야 하는 설정이고, 제어는 그동안 차광을
        우선한다(`_check_hard_constraints`).

        ⚠ **한 번만, error 로** — `_warn_inert_options_once` 와 같은 이유다
          (기본 설치의 컨트롤러 로거는 ERROR 라 warning 은 안 남는다).
        """
        if getattr(self, '_light_band_logged', False):
            return
        self._light_band_logged = True
        try:
            lmax = float(getattr(self, 'light_max', 0.0) or 0.0)
            lmin = float(getattr(self, 'light_min', 0.0) or 0.0)
            if lmax <= 0.0 or lmin <= 0.0:
                return                      # 한쪽을 껐으면 모순이 성립하지 않는다
            tau = (self._facility_shade_transmittance()
                   * self._facility_cover_transmittance())
            if not (0.0 < tau <= 1.0):
                return
            closed = lmax * tau
            if lmin < closed:
                return                      # 정상 — 닫아도 하한 위다
            self.logger.error(
                '광량 상·하한이 서로 모순입니다 — 상한 %.0f 에서 차광막을 닫으면 '
                '%.0f W/m² 이 되어 하한 %.0f 아래입니다(총 투과율 %.2f). '
                '하한을 %.0f 미만으로 낮추거나 상한을 %.0f 이상으로 올리세요. '
                '그때까지는 차광을 우선하고 보광·개방 강제는 하지 않습니다.',
                lmax, closed, lmin, tau, closed, lmin / tau)
        except Exception:
            self.logger.debug('광량 밴드 점검 실패', exc_info=True)

    # ── Email notification helpers ─────────────────────────────────────────────────────

    def _get_email_actions(self) -> list:
        """Return the list of email actions registered on this Function (cached 5 min)."""
        now = time.time()
        cache_ts  = getattr(self, '_email_actions_ts',  0.0)
        cache_val = getattr(self, '_email_actions_cache', None)
        if cache_val is not None and (now - cache_ts) < 300:
            return cache_val

        try:
            actions = db_retrieve_table_daemon(Actions).filter(
                Actions.function_id == self.unique_id,
                Actions.action_type == 'email',
            ).all()
            self._email_actions_cache = actions
            self._email_actions_ts    = now
            return actions
        except Exception:
            return []

    def _send_critical_email(self, subject_key: str, message: str) -> None:
        """Send a critical event by email (same subject_key limited to once per day).

        subject_key: deduplication key (e.g. 'wind_gate', 'rain_gate', 'extreme_heat')
        message:     body text
        """
        now = time.time()
        if not hasattr(self, '_email_sent_ts'):
            self._email_sent_ts: dict = {}   # {subject_key: last_sent_ts}

        # Limit the same message to once per day
        last = self._email_sent_ts.get(subject_key, 0.0)
        if (now - last) < 86400:
            return

        email_actions = self._get_email_actions()
        if not email_actions:
            return

        try:
            from aot.utils.actions import parse_action_information, trigger_action
            dict_actions = parse_action_information()
            for action in email_actions:
                trigger_action(
                    dict_actions,
                    action.unique_id,
                    value={'message': message},
                )
            self._email_sent_ts[subject_key] = now
            self.logger.info(
                'EnvCoordinator: sent critical alert email [%s]', subject_key)
        except Exception as exc:
            self.logger.error(
                'EnvCoordinator: email send failed [%s] — %s', subject_key, exc)

    # ── P5-3: Authority alerts + Unattainable detection ─────────────────────────────

    def _emit_authority_alerts(self, situation: 'SituationReport') -> None:
        """State-transition / cooldown-based alerts — minimize repeat notifications.

        Design principles:
          1. Alert only on a state transition (OK->problem). Same state persisting = no alert.
          2. Non-actionable situations (NATURAL + no gradient) use a 24h cooldown.
             Nothing can be done anyway, so repeat alerts only accumulate fatigue.
          3. Actionable situations (an ACTIVE actuator present) use a 1h cooldown and may
             e-mail. PASSIVE-only (vents/screens) is informational, once a day — outdoor
             conditions may be the limit, which is not a device fault.
          4. When the state clears, reset the counter/cooldown -> alert again on next occurrence.
        """
        from aot.functions.utils.env_control.authority import (
            detect_unattainable, LEVEL_ACTIVE, LEVEL_PASSIVE, LEVEL_NATURAL,
            needed_direction_authority,
        )
        from aot.functions.utils.env_control.types import (
            MODE_NATURAL, MODE_DEGRADED,
        )

        now_ts = time.time()
        modes  = situation.modes
        auth   = situation.authority

        # ── Initialize alert cooldown state ──────────────────────────────────────────
        if not hasattr(self, '_alert_last_ts'):
            self._alert_last_ts: dict = {}    # {key: timestamp}
        if not hasattr(self, '_alert_state'):
            self._alert_state: dict = {}      # {key: bool} — current alert state

        def _should_alert(key: str, cooldown_h: float) -> bool:
            """False if within the cooldown or already alerted."""
            last = self._alert_last_ts.get(key, 0.0)
            return (now_ts - last) >= cooldown_h * 3600

        def _mark_alerted(key: str) -> None:
            self._alert_last_ts[key] = now_ts
            self._alert_state[key]   = True

        def _clear_alert(key: str) -> None:
            """Reset state when the condition clears — alert immediately on next occurrence."""
            self._alert_state.pop(key, None)
            self._alert_last_ts.pop(key, None)

        # ── 1. NATURAL/DEGRADED mode transition alerts ───────────────────────────────
        # Alert only at the moment of transition. Stay silent while the same mode persists.
        prev_modes = getattr(self, '_last_situation_modes', [])

        if MODE_NATURAL in modes and MODE_NATURAL not in prev_modes:
            self.logger.warning(
                'EnvCoordinator: no active actuators — control impossible, outdoor-tracking only')

        elif MODE_DEGRADED in modes and MODE_DEGRADED not in prev_modes:
            nat_vars = [k for k, v in auth.items() if v == LEVEL_NATURAL]
            self.logger.warning(
                'EnvCoordinator: %s uncontrollable (no actuators) — controlling remaining variables only',
                ', '.join(nat_vars))

        elif MODE_NATURAL not in modes and MODE_NATURAL in prev_modes:
            # Cleared: NATURAL -> normal
            self.logger.info('EnvCoordinator: returned to controllable state')

        self._last_situation_modes = list(modes)

        # ── 2. Unattainable detection + smart alerts ───────────────────────────────
        unattainable = detect_unattainable(
            env_target=situation.target,
            deviation_native=situation.deviation_native,
            authority=auth,
            unattainable_state=self._unattainable_state,
            threshold_cycles=10,
        )

        # Variables not unattainable this cycle -> clear counter/alert
        for var in list(self._alert_state.keys()):
            if var.startswith('unat_') and var[5:] not in (unattainable or []):
                _clear_alert(var)

        if unattainable:
            for var in unattainable:
                key = f'unat_{var}'
                tv  = situation.target.get(var)
                dev = situation.deviation_native.get(var, 0.0)

                # Decide the cooldown based on whether action is possible.
                # authority is keyed by direction ('T_up'/'CO2_down'…), so convert the
                # variable name into the direction key matching the deviation sign before
                # lookup. Looking up the raw variable name ('temperature'/'co2') always
                # falls to NATURAL, so the [action required] alert would never fire even
                # when actuators are present.
                var_auth = needed_direction_authority(auth, var, dev)
                # 장치 점검을 요구하는 것은 **능동** 장치가 있을 때뿐이다. 수동 장치
                # (창·커튼·차광)는 실외가 허락하는 만큼만 움직일 수 있어, 못 닿는 것이
                # 곧 고장이 아니다 — 실측(2026-09-24~26 영양 밤): VPD 를 올릴 수단이
                # 창·커튼뿐인데 "Actuator check needed" 가 36회, 긴급 메일 경로까지 탔다.
                actionable = (var_auth == LEVEL_ACTIVE)
                cooldown_h = 1.0 if actionable else 24.0

                if not _should_alert(key, cooldown_h):
                    continue   # within cooldown — stay silent

                if actionable:
                    self.logger.warning(
                        'EnvCoordinator: [action required] %s target %.1f unreachable '
                        '(deviation %.1f, 10+ cycles). Actuator check needed.',
                        var, tv.value if tv else 0.0, dev)
                    target_val = tv.value if tv else 0.0
                    current_val = target_val + dev
                    self._send_critical_email(
                        key,
                        f'[Environment Control Alert] {var} target ({target_val:.1f}) '
                        f'unreachable for 10+ cycles (current {current_val:.1f}, deviation {dev:+.1f}). '
                        f'Please check the relevant actuator.',
                    )
                elif var_auth == LEVEL_PASSIVE:
                    # 수동 장치뿐 — 하루 한 번, 조용히. 실외 조건이 한계일 수 있다.
                    self.logger.info(
                        'EnvCoordinator: %s target %.1f not reached (current %.1f) — only '
                        'passive devices (vents/screens) can move it, so outdoor conditions '
                        'may be the limit.',
                        var, tv.value if tv else 0.0, (tv.value if tv else 0.0) + dev)
                else:
                    # No device case: once a day only, quiet info level
                    self.logger.info(
                        'EnvCoordinator: %s has no control device — current %.1f (target %.1f). '
                        'If this message repeats tomorrow, consider adding a device.',
                        var, (tv.value if tv else 0.0) + dev, tv.value if tv else 0.0)

                _mark_alerted(key)

    # ── P5-5: Cumulative Goal Tracker ─────────────────────────────────────────

    # @manual ai/env-control#settings-advanced
    def _update_cumulative_tracker(self, internal: dict, cycle_sec: float,
                                   authority: dict) -> None:
        """Accumulate DLI/GDD and, at day rollover, save to DB + generate compensation suggestions."""
        from aot.functions.utils.env_control.cumulative_tracker import (
            DailyAccumulator, accumulate_cycle, generate_suggestions, save_daily_state,
            local_today,
        )

        # 일별 경계는 시설 로컬 타임존 기준(다른 일별 로직과 일관). 미해석 시 UTC.
        tz = getattr(self, '_cached_tz', None)

        # Initialize (lazy) — 로컬 날짜로 초기화해 기동 직후 허위 롤오버 방지
        if self._daily_acc is None:
            self._daily_acc = DailyAccumulator(day_local=local_today(tz))

        # DLI/GDD 목표와 GDD 기준온도는 **구획의 프로그램**이 정본이다.
        # T_base 가 갈리면 같은 구획의 GDD 가 화면(구획 모달)과 제어에서 서로
        # 다른 값이 된다 — 프로그램에 없을 때만 광합성 모델 작물에서 온다.
        pt = self._plot_targets()
        T_base = self._crop_params().T_base

        dli_t = float(pt.get('dli') or 0.0) or None
        gdd_t = float(pt.get('gdd_daily') or 0.0) or None

        # internal['light'] 는 시스템 관례상 W/m²(전천일사). light_unit 이 명시되면 사용.
        rolled = accumulate_cycle(
            acc=self._daily_acc,
            # ⚠ **막 아래 값이다.** DLI 는 작물이 하루에 받은 광이므로, 실외
            #   원본으로 쌓으면 차광막을 닫아 둔 날도 목표를 채운 것으로 나온다
            #   (2026-09-16 지적). `light_est` 는 차광막 개도와 피복 투과율을
            #   반영한 값이고, 실내 광센서가 있으면 그 실측 그대로다.
            light_value=internal.get('light_est', internal.get('light')),
            light_unit=internal.get('light_unit'),
            T_mean=internal.get('T', 20.0),
            VPD=internal.get('VPD', 0.5),
            CO2=internal.get('CO2', 400.0),
            cycle_sec=cycle_sec,
            T_base=T_base,
            tz=tz,
        )

        # Day rollover handling
        if rolled:
            suggestions = generate_suggestions(
                debt_dli  = (dli_t - self._daily_acc.dli) if dli_t else 0.0,
                debt_gdd  = (gdd_t - self._daily_acc.gdd) if gdd_t else 0.0,
                authority = authority,
                dli_target=dli_t,
                gdd_target=gdd_t,
            )
            save_daily_state(
                function_id=self.unique_id,
                acc=self._daily_acc,
                dli_target=dli_t,
                gdd_target=gdd_t,
                suggestions=suggestions,
            )
            for s in suggestions:
                self.logger.warning('CumulativeTracker: %s', s.message)

            # Initialize for the new day (로컬 날짜 기준)
            self._daily_acc = DailyAccumulator(day_local=local_today(tz))

        # Periodic interim save (every hour)
        elif (int(time.time()) % 3600) < int(cycle_sec):
            save_daily_state(
                function_id=self.unique_id,
                acc=self._daily_acc,
                dli_target=dli_t,
                gdd_target=gdd_t,
                suggestions=[],
            )

    # @manual ai/env-control#time-control, ai/env-control#actuators
    def _apply_end_behaviors(self, skip_ids=None) -> None:
        """Send end-of-window commands to each actuator based on its end_behavior setting.

        `skip_ids` 의 장치는 건너뛴다 — 같은 사이클에 보호 명령(하드 한계·부분
        게이트, `_run_outside_window`)을 받은 장치다. 둘이 겨루면 나중에 간 쪽이
        이기는데, 보호가 이겨야 한다.
        """
        skip_ids = set(skip_ids or ())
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
            parts      = str(output_val).split(',')
            device_id  = parts[0].strip()
            if device_id in skip_ids:
                continue
            channel_id = parts[1].strip() if len(parts) > 1 else None
            ch_obj = 0
            if channel_id:
                try:
                    ch_obj = self.get_output_channel_from_channel_id(channel_id)
                except Exception:
                    pass

            behavior = opts.get('end_behavior', 'nothing')
            if behavior == 'off':
                self.control.output_off(device_id, output_channel=ch_obj)
            elif behavior == 'on':
                self.control.output_on(device_id, output_channel=ch_obj)
            elif behavior == 'open_pct':
                pct = float(opts.get('end_open_pct', 0.0) or 0.0)
                self.control.output_on(device_id, output_type='value',
                                       amount=pct, output_channel=ch_obj)

    # @manual ai/env-control#settings-light
    def _facility_shade_transmittance(self) -> float:
        """연동 시설이 정한 차광막 투과율(0~1). 사이클마다 한 번만 읽는다.

        **차광막은 시설의 물건이고 그 성질은 시설이 안다** — 설계문서 D9
        (2026-08-27). 예전에는 이 함수가 사용자에게 `shade_transmittance` 를
        따로 물었고, 시설의 냉방부하 계산은 같은 값을 0.50 으로 하드코딩하고
        있었다. 같은 물성을 두 곳이 각자 알면 갈라지고, 갈라지면 화면마다
        다른 답이 나온다.

        ⚠ **못 읽으면 0 이 아니라 기본 가정으로 돌아간다.** 0 은 "빛이 하나도
          안 통과한다" 라서 실내 광량 추정이 0 으로 굳고, 그러면 대낮에
          보광등이 켜진다.

        ⚠ 액추에이터별 값(`capacity_meta['shade_transmittance']`)이 있으면
          그쪽이 이긴다 — 차광막이 여럿이고 천이 다를 수 있다. 이 값은 그것이
          없을 때의 기본값이다(`estimate_indoor_light(default_tau=...)`).
        """
        cached = getattr(self, '_shade_tau_cache', None)
        if cached is not None:
            return cached
        from aot.space.facility_calc import (
            DEFAULT_SHADE_TRANSMITTANCE, _shade_tau)
        tau = DEFAULT_SHADE_TRANSMITTANCE
        facility_id = getattr(self, 'geo_facility_id_device_id', None) or ''
        if facility_id:
            try:
                from aot.databases.models.geo import GeoFacility
                from aot.config import AOT_DB_PATH
                from aot.databases.utils import session_scope
                with session_scope(AOT_DB_PATH) as sess:
                    fac = sess.query(GeoFacility).filter(
                        GeoFacility.unique_id == facility_id).first()
                    env = (getattr(fac, 'envelope', None) or {}) if fac else {}
                    shade = ((env.get('curtain') or {}).get('shade') or {})
                    # 차광막이 없다고 선언한 시설이면 추정할 것이 없다 —
                    # 실내 광량은 실외 그대로다.
                    tau = _shade_tau(shade) if shade.get('enabled') else 1.0
            except Exception as exc:                            # noqa: BLE001
                self.logger.debug('차광막 투과율 조회 실패: %s', exc)
        self._shade_tau_cache = tau
        return tau

    # @manual ai/env-control#settings-light
    def _facility_cover_transmittance(self) -> float:
        """연동 시설 피복재의 일사 투과율(0~1). 못 읽으면 1.0(깎지 않음).

        지붕은 차광막이 없어도 늘 빛을 깎는다. 유리 0.85 · 2중 비닐 0.78 ·
        부직포 0.50 처럼 자재마다 다르므로, 이것을 빼면 광량 상·하한이 설비마다
        다른 것을 뜻하게 된다 — 같은 250 이 작물에게는 두 배 차이다.

        값의 정본은 시설이다(`capacity_meta['transmittance']`, 프로필 로더가
        시설 통합에서 실어 준다). **여기서 자재표를 다시 읽지 말 것** — 두 벌이
        되면 갈라지고, 갈라지면 화면과 제어가 다른 광량을 본다.

        ⚠ 못 읽을 때 0 을 쓰면 안 된다. 그러면 실내 광량이 0 으로 굳어 대낮에
          보광등이 켜진다(`_facility_shade_transmittance` 와 같은 판단).
        """
        cached = getattr(self, '_cover_tau_cache', None)
        if cached is not None:
            return cached
        tau = 1.0
        for p in (getattr(self, '_profiles', None) or []):
            v = (getattr(p, 'capacity_meta', None) or {}).get('transmittance')
            try:
                v = float(v or 0.0)
            except (TypeError, ValueError):
                continue
            if 0.0 < v <= 1.0:
                tau = v
                break
        self._cover_tau_cache = tau
        return tau

    # @manual ai/env-control#settings-ventilation
    def _hvac_running(self, prev_commands: dict = None) -> bool:
        """냉·난방이 지금 돌고 있는가. 근거가 없으면 False (모듈 상단 주석 참조).

        신호가 만료됐으면 **가동 중이 아닌 것으로 본다.** 반대로 잡으면 센서
        하나가 죽었다는 이유로 한여름 대낮에 개구부가 잠긴 채 방치된다 —
        에너지 손실보다 작물 손실이 크다. 대신 만료는 로그로 남긴다.

        Args:
            prev_commands: CoordinatorState.prev_commands (직전 사이클 명령).
                조율기가 냉난방을 직접 명령하는 구성에서만 의미가 있고,
                한 사이클 지연이 있다(명령은 openings 보다 뒤에 정해지므로
                같은 사이클 값을 앞당겨 쓸 수 없다).
        """
        # 1) 조율기가 명령한 냉난방 액추에이터
        if prev_commands:
            for p in getattr(self, '_profiles', []):
                if getattr(p, 'kind', '') in _HVAC_KINDS:
                    try:
                        if float(prev_commands.get(p.actuator_id, 0.0) or 0.0) > 0.0:
                            return True
                    except (TypeError, ValueError):
                        continue

        # 2) 사용자가 지정한 가동 감지 신호 (수동 조작 냉난방기용)
        dev = getattr(self, 'hvac_interlock_signal_device_id', None)
        meas = getattr(self, 'hvac_interlock_signal_measurement_id', None)
        if not dev or not meas:
            return False
        try:
            # 상한을 안 정했으면 이 신호의 **자기 주기**로 판정한다. 예전에는
            # 600초 고정이라, 10분보다 느린 접점 신호는 늘 만료로 읽혀 개구부
            # 잠금이 조용히 풀렸다.
            from aot.utils import measurement_freshness as _fresh
            _f = _fresh.lookup(_fresh.freshness_by_device([dev]), dev)
            max_age = _fresh.effective_max_age(
                self._sensor_max_age(), _f[0], _f[1], floor=300, factor=2.0)
            ts, val = self.get_last_measurement(dev, meas, max_age=int(max_age))
        except Exception as exc:
            self.logger.debug('냉난방 감지 신호 조회 실패: %s', exc)
            return False
        if ts is None or val is None:
            self.logger.warning(
                'EnvCoordinator: 냉난방 감지 신호가 만료됐다(%ds) — '
                '가동 중이 아닌 것으로 보고 개구부 잠금을 풀어 둔다.', int(max_age))
            return False
        try:
            on_value = float(getattr(self, 'hvac_interlock_on_value', 0.5) or 0.5)
            return float(val) >= on_value
        except (TypeError, ValueError):
            return False

    # @manual ai/env-control#water-supply
    def _water_supply_config(self):
        """분무용 물 공급 옵션 → `WaterSupplyConfig`. 켜지 않았거나 신호가 없으면 `bound=False`.

        판정 규칙은 `env_control/water_supply.py` 한 곳이다 — 여기는 옵션을 모으기만 한다.
        """
        from aot.functions.utils.env_control import water_supply as _WS
        dev = getattr(self, 'water_supply_signal_device_id', None)
        meas = getattr(self, 'water_supply_signal_measurement_id', None)
        bound = bool(getattr(self, 'water_supply_check', False)) and bool(dev) and bool(meas)
        try:
            thr = getattr(self, 'water_supply_threshold', None)
            thr = 0.5 if thr is None else float(thr)
        except (TypeError, ValueError):
            thr = 0.5
        return _WS.WaterSupplyConfig(
            bound=bound, threshold=thr,
            direction=_WS.normalise_direction(
                getattr(self, 'water_supply_direction', None)))

    # @manual ai/env-control#water-supply
    def _read_water_supply_value(self):
        """묶어 둔 물 공급 신호의 **신선한** 마지막 값. 없거나 만료면 None.

        신선도는 이 신호의 자기 주기로 가른다(`_hvac_running` 과 같은 규칙) — 수위 센서가
        10 분 주기여도 정상 장치가 만료로 읽히지 않는다. 읽기 실패도 None(= 모른다)이다:
        `water_supply.judge` 가 모르는 것을 "없다" 로 읽는다.
        """
        dev = getattr(self, 'water_supply_signal_device_id', None)
        meas = getattr(self, 'water_supply_signal_measurement_id', None)
        if not dev or not meas:
            return None
        try:
            from aot.utils import measurement_freshness as _fresh
            _f = _fresh.lookup(_fresh.freshness_by_device([dev]), dev)
            max_age = _fresh.effective_max_age(
                self._sensor_max_age(), _f[0], _f[1], floor=300, factor=2.0)
            ts, val = self.get_last_measurement(dev, meas, max_age=int(max_age))
        except Exception as exc:
            self.logger.debug('물 공급 신호 조회 실패: %s', exc)
            return None
        if ts is None or val is None:
            return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    # @manual ai/env-control#leaf-vpd
    def _read_leaf_temperature(self, T_air=None):
        """묶어 둔 엽온 신호 → `leaf_vpd.LeafReading`(°C). 판정의 정본은 `leaf_vpd.classify_leaf`.

        실내 센서와 같은 문을 지난다: 신선도는 이 신호의 자기 주기(`measurement_freshness`,
        물 공급 신호와 같은 규칙) · 범위(`sensor_status.check_value`) · 멈춘 센서
        (`FrozenTracker`, 실내 T 와 같은 창) · 공기와의 온도차. 만료면 `stale`, 데이터가 아예
        없으면 `missing` 이다(값 없이 한 번 더 물어 가른다 — `_note_miss` 와 같은 방식).

        ⚠ 값을 못 쓰면 **어림하지 않는다**(기온 − 1.5 °C 같은 고정 오프셋 없음). 추정 엽온을
          넣게 되면 여기서 `LeafReading(추정값, VALID)` 를 만들면 된다 — 판정은 출처를 묻지 않는다.
        """
        from aot.functions.utils.env_control import leaf_vpd as _LV
        dev = getattr(self, 'leaf_temp_signal_device_id', None)
        meas = getattr(self, 'leaf_temp_signal_measurement_id', None)
        if not dev or not meas:
            return _LV.LeafReading(None, _LV.LEAF_UNBOUND)
        try:
            _f = _freshness.lookup(_freshness.freshness_by_device([dev]), dev)
            max_age = _freshness.effective_max_age(
                self._sensor_max_age(), _f[0], _f[1], floor=300, factor=2.0)
            ts, val = self.get_last_measurement(dev, meas, max_age=int(max_age))
        except Exception as exc:                                # noqa: BLE001
            self.logger.debug('엽온 신호 조회 실패: %s', exc)
            return _LV.LeafReading(None, _sensor_status.MISSING)
        if ts is None or val is None:
            try:
                ts_any, _v = self.get_last_measurement(dev, meas, max_age=None)
            except Exception:                                   # noqa: BLE001
                ts_any = None
            return _LV.LeafReading(
                None, _sensor_status.STALE if ts_any is not None else _sensor_status.MISSING)
        try:
            val = float(val)
            unit = self._leaf_temp_unit(meas)
            if unit and unit not in ('C', 'c'):
                from aot.inputs.sensorutils import convert_from_x_to_y_unit
                val = convert_from_x_to_y_unit(unit, 'C', val)
                if val is None:
                    return _LV.LeafReading(None, _sensor_status.MISSING)
                val = float(val)
        except (TypeError, ValueError):
            return _LV.LeafReading(None, _sensor_status.OUT_OF_RANGE)
        reading = _LV.classify_leaf(val, T_air)
        if reading.status == _sensor_status.VALID:
            tracker = _sensor_status.tracker_of(self)
            if tracker.observe((dev, meas), 'T', reading.temp, ts):
                return _LV.LeafReading(None, _sensor_status.FROZEN)
        return reading

    def _leaf_temp_unit(self, meas_id) -> str:
        """엽온 채널의 저장 단위(변환이 걸렸으면 변환 단위). 모르면 ''(섭씨로 본다)."""
        cache = getattr(self, '_leaf_unit_cache', None)
        if not isinstance(cache, dict):
            cache = self._leaf_unit_cache = {}
        if meas_id not in cache:
            try:
                from aot.space.facility_sensors import _dm_row, _effective_raw_unit
                dm = _dm_row(meas_id)
                cache[meas_id] = _effective_raw_unit(dm) if dm is not None else ''
            except Exception:                                   # noqa: BLE001
                cache[meas_id] = ''
        return cache[meas_id]

    # @manual ai/env-control#settings-advanced
    def _sensor_max_age(self):
        """신선도 상한 — **정하지 않았으면 `None`** 이다(센서가 정한다).

        ⚠ **여기에 `or 120.0` 같은 폴백을 되살리지 말 것.** 그것이 이 옵션의
        자동 경로를 통째로 막고 있었다. `effective_max_age` 는 `requested=None`
        을 받으면 그 센서의 주기로 판정하는데(주기×2), 호출부가 항상 숫자를
        만들어 넘기면 그 분기에 **영영 도달하지 못한다.** 실제로 두 곳이 서로
        다른 폴백(120·600)을 들고 있었고, 그래서 같은 설정에 대해 제어 경로와
        감지 경로가 다르게 판정했다.

        `0` 은 '제한 없음' 이 아니라 **'안 정했다'** 로 읽는다 —
        `Input.max_age_s` 와 같은 판단이다. 제한 없음으로 받으면 실수로 0 을
        넣은 코디네이터가 몇 시간 전 값으로 물리 장비를 움직이게 된다.
        """
        # 규칙(0 = 미지정)은 정본에 있다 — 여기 다시 쓰면 갈라진다.
        return _freshness.as_seconds(getattr(self, 'sensor_max_age', None))

    # @manual ai/env-control#l2-situationreport-evaluation
    def _collect_internal(self, max_age=None, outdoor_data: dict = None) -> dict:
        """실내 센서 데이터 수집.

        Args:
            max_age:      센서 최대 허용 경과시간 (초)
            outdoor_data: _run_cycle 에서 이미 읽은 read_outdoor_sensors() 결과.
                          전달 시 outdoor 재조회를 생략한다 (InfluxDB 중복 쿼리 방지).
        """
        result = {}
        # 멈춘 센서 추적기 — 값이 오래 한 점에 붙은 센서는 범위 밖과 같이 버린다.
        # 낮(실외 일사 > 100 W/m²)이거나 최근 장치가 움직였으면 짧은 창을 쓴다.
        _frozen = _sensor_status.begin_frozen_cycle(
            self, solar=(outdoor_data or {}).get('solar_wm2'))
        _vpd_device = None      # 장치(센서)가 준 VPD — 제어 기준이 아니라 진단·폴백
        _axes: dict = {}        # 축별 상태 요약 (sensor_status) — internal 에 넣지 않는다
        _via: dict = {}         # 축 → 값을 대 준 출처가 센서 평균이 아닌 경우(예: 역할 폴백)

        # geo/facility single source: sensors_resolved (indoor) -> T, RH, CO2, VPD, light
        _sr = getattr(self, '_sensors_resolved', [])
        if _sr:
            try:
                from aot.space.facility_sensors import compute_spatial_internal
                spatial = compute_spatial_internal(
                    _sr, max_age=_freshness.as_seconds(max_age), with_status=True,
                    frozen=_frozen)
                for _k in ('T', 'RH', 'CO2', 'light'):
                    if spatial.get(_k) is not None:
                        result[_k] = spatial[_k]
                # 장치 VPD 는 제어에 쓰지 않고 따로 든다(아래 VPD 출처 판정).
                # `VPD_device` 가 없는 옛 모양의 응답은 vpd_measured 로 가른다.
                if 'VPD_device' in spatial:
                    _vpd_device = spatial.get('VPD_device')
                elif spatial.get('vpd_measured'):
                    _vpd_device = spatial.get('VPD')
                _axes.update(spatial.get('status') or {})
                # Spatial extremes — safety_gates judge heatwave/cold using max/min, not the average
                for _k in ('T_min', 'T_max', 'RH_min', 'RH_max'):
                    if spatial.get(_k) is not None:
                        result[_k] = spatial[_k]
                if spatial.get('hotspot_T'):
                    result['_spatial_hotspot_T'] = True
                if spatial.get('hotspot_RH'):
                    result['_spatial_hotspot_RH'] = True
                # Spatial outlier (faulty sensor) count — if greater than 0, a commissioning branch is possible
                if spatial.get('rejected_count'):
                    result['_spatial_rejected_count'] = spatial['rejected_count']
            except Exception as _se:
                self.logger.debug('facility spatial collect failed: %s', _se)

        # P0 fallback: when the spatial path returns none of T/RH/CO2
        # (all sensors expired, full MAD rejection, etc.) -> substitute a role-based weighted average.
        if not any(k in result for k in ('T', 'RH', 'CO2')) and _sr:
            try:
                from aot.space.facility_sensors import read_facility_sensors
                role_data = read_facility_sensors(
                    _sr, max_age=_freshness.as_seconds(max_age), frozen=_frozen)
                indoor = role_data.get('indoor') or {}
                # 역할 기반 경로는 공간 경로의 범위 검사를 거치지 않는다 — 여기서 같은
                # 검사를 한다(범위 밖이면 이 값도 쓰지 않는다).
                for _key, _field in (('T', 'temp_c'), ('RH', 'humidity_pct'),
                                     ('CO2', 'co2_ppm')):
                    if indoor.get(_field) is None or _key in result:
                        continue
                    _st, _val = _sensor_status.check_value(_key, indoor[_field])
                    if _st == _sensor_status.OUT_OF_RANGE:
                        _axes[_key] = _sensor_status.summarize(
                            [_sensor_status.OUT_OF_RANGE])
                        continue
                    result[_key] = _val
                    _via[_key] = 'role_fallback'
                if result:
                    self.logger.debug(
                        '_collect_internal: spatial failed -> using role-based fallback')
            except Exception as _fe:
                self.logger.debug(
                    '_collect_internal: role-based fallback failed: %s', _fe)

        # geo/facility single source: sensors_outdoor (outdoor) -> wind, wind_dir, solar
        # outdoor_data 가 전달된 경우 _run_cycle 에서 이미 읽은 결과를 재사용한다.
        _sr_out = getattr(self, '_sensors_resolved_outdoor', [])
        if _sr_out:
            od = outdoor_data
            if od is None:
                try:
                    from aot.space.facility_sensors import read_outdoor_sensors
                    od = read_outdoor_sensors(
                        _sr_out, max_age=_freshness.as_seconds(max_age), frozen=_frozen)
                except Exception as _se:
                    self.logger.debug('facility outdoor collect (wind/solar) failed: %s', _se)
                    od = {}
            if od:
                if od.get('wind_ms') is not None:
                    result['wind'] = od['wind_ms']
                if od.get('wind_deg') is not None:
                    result['wind_dir'] = od['wind_deg']
                # When there is no indoor light sensor, supplement with outdoor solar irradiance
                if od.get('solar_wm2') is not None and 'light' not in result:
                    result['light'] = od['solar_wm2']
                    # 이 값은 차광막 '바깥' 값이라 차광막 개도를 반영하지 못한다.
                    # 실내 광량 추정(estimate_indoor_light)을 적용해도 되는지
                    # 판별하는 플래그 — 실제 실내 센서가 있으면 이미 차광이
                    # 반영돼 있으므로 추정을 덧씌우면 이중 계산이 된다.
                    result['_light_is_outdoor'] = True

        _vpd_source = _sensor_status.VPD_NONE
        _vpd_diff = None

        # ── 측정 잡음 필터 (T·RH·VPD) ────────────────────────────────────────
        # 조율기의 입력이라 센서 눈금 디더가 그대로 개구부 명령이 된다.
        # 여기 한 곳에서 걸러 situation/coordinator/광합성/greybox 가 모두 같은
        # 값을 보게 한다 (제어와 진단이 갈리면 로그로 원인을 못 찾는다).
        # 측정이 없는 사이클은 상태를 갱신하지 않는다 — 센서 만료 뒤 복귀할 때
        # 낡은 필터값이 새 측정값을 끌어당기지 않도록.
        try:
            for _key, _attr, _snap in (('T', '_t_ema', _T_EMA_SNAP),
                                       ('RH', '_rh_ema', _RH_EMA_SNAP)):
                _raw = result.get(_key)
                if _raw is None:
                    continue
                _raw = float(_raw)
                _prev = getattr(self, _attr, None)
                if not isinstance(_prev, float):
                    _prev = None
                _f = smooth_vpd(_prev, _raw, snap=_snap)
                setattr(self, _attr, _f)
                result[_key + '_raw'] = _raw
                result[_key] = _f

            # ── VPD 출처 ────────────────────────────────────────────────────
            # 제어 VPD 는 **걸러진 실내 T/RH 에서 계산한 공기 VPD** 다. 장치가 준 VPD
            # 는 쓰지 않는다 — auto_vpd 처럼 엽온 어림(기온 - 1.5 °C) 기준이면 공기
            # VPD 보다 0.1~0.45 kPa 낮은데(10~35 °C, 2026-10-09 바른 잎–공기 식; 그 전
            # 식은 0.04~0.23), 목표와 `decompose_vpd_to_T_RH` 는 공기 VPD 를 가정한다.
            # 잎 기준 목표는 잰 엽온으로 **목표 쪽을** 옮긴다(`leaf_vpd`). 센서가 VPD 채널을 달고 있다는 이유만으로 같은 목표를
            # 추종하는 기준이 시설마다 달라지던 것을 없앤다. 장치 값과의 차이는
            # 진단으로 남긴다(`_vpd_device_diff`).
            # T 또는 RH 를 잃고 장치 VPD 만 살아 있을 때만 그것으로 잇는다.
            if result.get('T') is not None and result.get('RH') is not None:
                from aot.functions.utils.env_control.situation import compute_vpd
                result['VPD'] = round(compute_vpd(result['T'], result['RH']), 3)
                self._vpd_ema = result['VPD']
                _vpd_source = _sensor_status.VPD_COMPUTED
                if _vpd_device is not None:
                    _vpd_diff = round(float(_vpd_device) - result['VPD'], 3)
            elif _vpd_device is not None:
                _prev = getattr(self, '_vpd_ema', None)
                if not isinstance(_prev, float):
                    _prev = None   # 첫 샘플 / 재시작 직후
                _vpd_ema = smooth_vpd(_prev, float(_vpd_device))
                self._vpd_ema = _vpd_ema
                if abs(_vpd_ema - float(_vpd_device)) > 1e-9 and getattr(
                        self, 'log_level_debug', False):
                    self.logger.debug(
                        'VPD 잡음필터: 원값 %.3f → %.3f kPa',
                        float(_vpd_device), _vpd_ema)
                result['VPD'] = _vpd_ema
                _vpd_source = _sensor_status.VPD_DEVICE
        except (TypeError, ValueError):
            pass   # 측정값이 숫자가 아니면 원값을 그대로 둔다

        # ── 센서 상태 기록 (제어에는 쓰지 않는다) ────────────────────────────
        # `internal` 에 넣지 않는다 — 비어 있는지로 사이클 스킵을 가르는 호출부
        # (`_run_cycle` 의 `if not internal`)가 상태 키 하나 때문에 달라진다.
        _sensor_status.log_frozen_events(self, self.logger)
        self._indoor_status = _sensor_status.indoor_summary(
            result, _axes, _via, _vpd_source)
        self._vpd_source = _vpd_source
        self._vpd_device_value = _vpd_device
        self._vpd_device_diff = _vpd_diff
        return result

    # @manual ai/env-control#pre-gate-checked-before-l1l3
    def _build_gate_env(self, internal: dict, external: dict) -> dict:
        # ⚠ **없으면 None 이다, 0 이 아니다**(2026-09-19). 게이트는 "이번에 안
        #   왔다" 로 강우·풍속을 잃었는지 가른다(`SafetyPreGate._weather_view`).
        #   여기서 0 을 채우면 비 오던 중 센서가 끊긴 순간이 "비 그침" 으로 읽혀
        #   강우 게이트가 풀린다 — 그 구멍을 막는 것이 이 재정의의 목적이다.
        wind_val = internal.get('wind')
        if wind_val is None:
            wind_val = external.get('wind')
        wind_dir_val = internal.get('wind_dir')
        if wind_dir_val is None:
            wind_dir_val = external.get('wind_dir')
        # Cold judgment uses spatial extremes, not the average — if one corner is at a
        # dangerous level, emergency must fire even when the average is still normal.
        # (There is no heat gate since 2026-10-09 — the gate no longer reads `T_max`;
        # it stays in this dict as the spatial maximum. Extreme heat is `heat_protect`,
        # judged on the filtered average.)
        #
        # ⚠ **실내 온습도도 없으면 None 이다**(2026-09-20). 25 °C · 60 % 를 채우면
        #   둘이 한꺼번에 무너진다 — 게이트가 "실내 값을 잃었다" 를 영영 못 보고
        #   (그 판정이 이 값으로 선다), 폭염·한파 판정이 **지어낸 25 °C** 위에서
        #   돈다. 25 는 아무 일도 안 일어나는 값이라 조용히 통과하는데, 그것은
        #   안전하다는 뜻이 아니라 판정을 포기했다는 뜻이다.
        #   게이트 쪽은 `_first_num` 으로 받아 모르면 발동하지 않는다.
        # ⚠ 안전 판단은 **원값**이다 — 잡음 필터(`_collect_internal`)의 지연만큼
        #   보호를 늦출 이유가 없다. 극값(T_max/T_min)은 애초에 거르지 않는다.
        T_now  = _first_not_none(internal.get('T_raw'), internal.get('T'))
        RH_now = _first_not_none(internal.get('RH_raw'), internal.get('RH'))
        T_for_heat = _first_not_none(internal.get('T_max'), T_now)
        T_for_cold = _first_not_none(internal.get('T_min'), T_now)
        return {
            'internal': {
                'T':      T_now,
                'T_max':  T_for_heat,
                'T_min':  T_for_cold,
                'RH':     RH_now,
                'RH_max': _first_not_none(internal.get('RH_max'), RH_now),
                'RH_min': _first_not_none(internal.get('RH_min'), RH_now),
                # 육묘 일소 게이트 판정용 — 차광막 개도를 반영한 실내 추정 광량.
                # 없으면 게이트가 external['solar'] → 태양고도 어림값 순으로 폴백한다.
                'light_est': internal.get('light_est'),
                # 일몰 전 분무 중단 구간 여부 (광량과 무관하게 우선 차단).
                'evening_block': internal.get('evening_block', False),
                # 광 측정이 하나도 없을 때 쓰는 태양고도 기반 어림 일사.
                # 이 키를 빠뜨리면 게이트가 항상 None 을 보게 되어, 일사 센서가
                # 없는 시설은 감쇠만 받고 하드 잠금은 받지 못한다 — 폴백을 둔
                # 목적이 바로 그 경우라 여기서 끊기면 보호가 반쪽이 된다.
                '_nursery_light_fallback': internal.get('_nursery_light_fallback'),
            },
            'external': {
                'T':        external.get('T_ext', 20.0),
                'RH':       external.get('RH_ext', 60.0),
                'wind':     wind_val,
                'wind_dir': wind_dir_val,
                # 잰 돌풍(시설 실외 센서의 `wind_gust` 채널) — 없으면 None. 게이트는 돌풍을
                # 추정하지 않는다(`safety_gates.classify_wind`).
                'wind_gust': external.get('wind_gust'),
                'rain':     external.get('rain'),     # 없으면 None(위 wind 주석)
                # 강우의 출처 — 'model'(예보) 이면 전면 폐쇄 대신 단계 제한(근거 52).
                # 없으면 None → 게이트는 실측으로 본다(더 엄격한 쪽).
                'rain_origin': external.get('rain_origin'),
                # 기본값 0.0 을 넣지 않는다 — 육묘 일소 게이트가 "측정 없음"과
                # "측정 0"을 구분해야 태양고도 어림값 폴백으로 넘어갈 수 있다.
                # 여기서 0.0 을 채우면 일사 센서가 없는 시설은 게이트가 늘
                # 한밤중이라고 판단해 하드 잠금이 걸리지 않는다.
                'solar':    external.get('solar'),
            },
            'now_ts':      time.time(),
            # 서리 보호선이 따라가는 작물의 하드 하한(`safety_gates.frost_thresholds`) — 없으면 None.
            'temp_min':    getattr(self, 'temp_min', None),
            # 강풍 2단계의 고온 빠른 내림(`safety_gates._wind_hot`) — 실내 평균·보호 문턱·직전 보호 단계.
            'heat_protect': _gate_heat_view(self, internal),
            # `last_ext_ts`·`last_int_ts` 는 싣지 않는다 — 게이트는 나이를 재지
            # 않는다(`PreGateConfig.ext_context_max_age` 주석). 실외는 예전에
            # 기본값이 now 라 시설 센서 설치에서는 영영 신선, 수집기 설치에서는
            # 300초 뒤 창 폐쇄로 **설치마다 다른 동작**이 나왔다. 실내는 여기서
            # 매번 `time.time()` 을 실어 보내 나이가 언제나 0 이었고, 그래서
            # 실내 만료 게이트가 **한 번도 발동하지 못했다**(2026-09-20).
        }

    # ── Dispatch lifetime-protection constants ────────────────────────────────────────────────
    # @manual ai/env-control#actuators
    _DISPATCH_DEADBAND_PCT = 1.0    # if |new - prev| < this value, skip sending (%)
    _DISPATCH_WATCHDOG_SEC = 600.0  # even for the same value, force a re-confirm send every this period (s)
    _DISPATCH_STAGGER_SEC  = 1.0    # sequential send interval between devices (s) — spreads simultaneous batch-send load
    # @manual-end

    # ── Motor-driven actuator (side/roof vent) lifetime protection: motion gate ──────────────────
    # Even in steady state, the PI controller produces a target value that wobbles 1~3% every
    # cycle due to the integral term and sensor noise. With only the default deadband (1%), these
    # micro-fluctuations drive the motor every cycle, accelerating gearbox and limit-switch wear.
    # opening kinds reduce move frequency with the following triple gate:
    #   1) Quantize (step grid): snap the command to the move_step_pct grid -> absorb micro-fluctuations.
    #   2) Hysteresis: must diverge at least one step (move_step_pct) from the last sent value to move.
    #   3) Minimum move interval: suppress moves within the effective actuation period (see
    #      _actuation_params()) of the last ACTUAL move. During an emergency cycle
    #      (see CycleMixin._classify_emergency), this gate is bypassed down to
    #      emergency_period_sec so sudden weather changes / safety gates still move vents promptly.
    # step (=cmd_constraints.move_step_pct) is a per-actuator user option.
    # Default 5%, 0 = gate disabled -> micro-vibration is passed straight to the motor (legacy behavior).
    _MOTOR_KINDS = frozenset({'opening'})
    _MOTOR_MIN_MOVE_SEC = 180.0     # fallback when no profile/actuation_profile is resolvable (s)

    # ── Actuation-rate profiles (normal-cycle minimum move interval, seconds) ────────────────────
    # 'standard' matches the legacy _MOTOR_MIN_MOVE_SEC so existing installs are unaffected until
    # the user explicitly picks a different profile.
    # @manual ai/env-control#settings-target
    _ACTUATION_PROFILE_SEC = {
        'responsive': 60.0,
        'standard':   180.0,
        'gentle':     600.0,
    }
    # @manual-end

    # @manual ai/env-control#settings-target
    def _actuation_params(self) -> tuple:
        """Resolve (normal_min_dwell_sec, emergency_min_dwell_sec) from custom_options.

        normal_min_dwell_sec: minimum interval between vent moves in a normal (non-emergency)
                              cycle. Profile default, or actuation_period_sec when profile='custom'.
        emergency_min_dwell_sec: minimum interval enforced even during an emergency cycle
                              (prevents rapid back-to-back moves; does not delay the FIRST
                              emergency move once the interval has elapsed).
        """
        profile = getattr(self, 'actuation_profile', 'standard') or 'standard'
        if profile == 'custom':
            custom_sec = float(getattr(self, 'actuation_period_sec', 0.0) or 0.0)
            normal_sec = custom_sec if custom_sec > 0.0 else self._ACTUATION_PROFILE_SEC['standard']
        else:
            normal_sec = self._ACTUATION_PROFILE_SEC.get(profile, self._MOTOR_MIN_MOVE_SEC)
        emergency_sec = float(getattr(self, 'emergency_period_sec', 60.0) or 60.0)
        return normal_sec, emergency_sec

    # @manual ai/env-control#settings-target
    def _motor_motion_gate(
            self, target: float, last_sent: 'float | None', age: float,
            min_dwell: float, step: float) -> tuple[float, bool]:
        """Decide whether a motor-driven actuator should move and what value to send.

        Returns (send_val, should_move):
          - should_move=False -> skip sending this cycle (keep last_sent).
          - should_move=True  -> move to the quantized send_val.

        last_sent is always a value on the grid, so comparing against the quantized target gives hysteresis.
        If step <= 0, the caller skips the gate, so this is never reached.

        min_dwell is supplied by the caller — a normal cycle passes the actuation_profile
        period, an emergency cycle passes the (much shorter) emergency_period_sec. There is
        no magnitude-based bypass here: an urgent, large command is expressed by the caller
        choosing a small min_dwell (emergency=True), not by this function inferring urgency
        from the size of the move.
        """
        q = round(target / step) * step
        q = max(0.0, min(100.0, q))
        if last_sent is None:
            return q, True
        move = abs(q - last_sent)
        if move < step - 1e-6:
            return last_sent, False          # quantized result is the same step -> no move needed
        if age < min_dwell:
            return last_sent, False          # minimum move interval not met
        return q, True

    def _resolve_adapter(self, actuator_id: str) -> Any:
        """Dynamically select the DispatchAdapter for a single actuator (daemon-safe).

        Used to backfill on the fly when not present in _adapter_by_id. Selects an
        on_off / pwm / value (actuator_paired) / vol adapter based on the device's
        module type and output_types.
        Uses db_retrieve_table_daemon instead of the Flask Output.query.
        """
        try:
            from aot.functions.utils.env_control.dispatch_adapters import select_adapter
            from aot.utils.outputs import parse_output_information
            from aot.databases.models import Output
            from aot.utils.database import db_retrieve_table_daemon

            row = db_retrieve_table_daemon(Output, unique_id=actuator_id)
            module_name = row.output_type if row is not None else ''
            try:
                output_info = parse_output_information()
            except Exception:
                output_info = {}
            module_info = output_info.get(module_name, {}) or {}
            types_list = module_info.get('output_types') or []
            profile = getattr(self, '_by_id', {}).get(actuator_id)
            cap_meta = getattr(profile, 'capacity_meta', None) or {}
            return select_adapter(module_name, types_list, cap_meta,
                                  bool(module_info.get('self_positioning')))
        except Exception as exc:
            self.logger.warning(
                'EnvCoordinator: _resolve_adapter failed actuator=%s err=%s',
                actuator_id, exc)
            return None

    def _sync_prev_from_devices(self) -> None:
        """슬루 기준(prev_commands)을 actuator_paired 장치의 실제 위치로 동기화한다.

        코디네이터의 위치 기억(prev_commands, runtime_state)과 장치의 실측 위치
        (last_position_pct, output_channel)는 별도 저장되어 재시작·수동조작 시
        어긋날 수 있다. 어긋나면 slew 기준이 틀려 '닫기' 명령이 '열기' 동작으로
        실행되는 등 반대로 움직인다(현장 aot-005 차광막 사건). 장치를 위치의 single
        source of truth 로 보고 매 사이클 prev_commands 를 장치 위치로 맞춘다.

        last_position_pct(모터 위치)는 map_aperture_to_motor 의 역변환으로
        코디네이터 개도(aperture)로 환산한다.
        """
        state = getattr(self, '_coord_state', None)
        if state is None:
            return
        try:
            from aot.databases.models import OutputChannel
            from aot.databases.utils import session_scope
            from aot.config import AOT_DB_PATH
            opts_by_id = {}
            with session_scope(AOT_DB_PATH) as sess:
                for ch in sess.query(OutputChannel).filter(
                        OutputChannel.channel == 0).all():
                    opts_by_id[ch.output_id] = ch.custom_options
                sess.expunge_all()
        except Exception:
            self.logger.debug('prev_commands resync: DB read failed', exc_info=True)
            return

        for p in getattr(self, '_profiles', []):
            raw = opts_by_id.get(p.actuator_id)
            if not raw:
                continue
            try:
                opts = json.loads(raw or '{}')
            except Exception:
                continue
            if 'last_position_pct' not in opts:
                continue   # actuator_paired 만 보유 (팬·릴레이 제외)
            try:
                motor = float(opts.get('last_position_pct') or 0.0)
            except (TypeError, ValueError):
                continue
            s = p.cmd_constraints.effective_start_pct
            e = p.cmd_constraints.effective_end_pct
            aperture = ((motor - s) / (e - s) * 100.0) if e > s else motor
            aperture = max(0.0, min(100.0, aperture))
            # 장치가 보고한 실제 위치를 피드백 레코드에 싣는다(`effective_pct`·`state_dict` 가 읽는다).
            # 위치 피드백이 있는 장치(`last_position_pct`)만 채워진다 — 없는 장치는 None 그대로.
            try:
                self._feedback_registry.get(p.actuator_id).actual_pct = aperture
            except Exception:                                    # noqa: BLE001
                pass
            prev = state.prev_commands.get(p.actuator_id)
            if prev is None or abs(prev - aperture) > 0.5:
                state.prev_commands[p.actuator_id] = aperture
                self.logger.debug(
                    'prev_commands resync %s: %s → %.1f (device motor=%.1f%%)',
                    p.actuator_id[:8],
                    f'{prev:.1f}' if prev is not None else 'none', aperture, motor)

    def _evaluate_pre_gate(self, internal: dict, external: dict):
        """사전 안전 게이트 평가 — `(gate_env, gate_result)`. 실패는 호출자가 받는다.

        운전 시간대 밖(`_run_outside_window`)과 실내 값 없음(`_gate_without_internal`)
        이 같은 순서로 평가하도록 한 곳에 둔다.
        """
        self._compute_light_est(internal, external)
        gate_env = self._build_gate_env(internal, external)
        gate_result = self._pre_gate.evaluate(gate_env, self._profiles, self.unique_id)
        self._note_frost(gate_result, gate_env, internal)
        return gate_env, gate_result

    def _gate_without_internal(self, internal: dict, external: dict,
                               cycle_sec: float) -> None:
        """운전 시간대 안인데 실내 값이 하나도 없을 때 — 사전 안전 게이트만 집행한다.

        `_run_outside_window` 의 게이트 부분과 같다: 발동하면 같은 집행
        (`_act_on_triggered_gate`), 부분 게이트(풍향 차등·강우 단계 제한)면 그
        명령만 보낸다. 목표 추종(L1~L3)은 하지 않는다 — 실내를 모른다.
        평가가 실패하면 예전처럼 아무것도 보내지 않는다. 예전에는 실내 값이 없으면 게이트
        전에 사이클을 끝내, 실내 센서가 모두 죽은 낮에 비가 와도 창이 열린 채였다(검토 E-4).
        """
        if self._pre_gate is None:
            return
        try:
            gate_env, gate_result = self._evaluate_pre_gate(internal, external)
        except Exception as exc:
            self.logger.error(
                'EnvCoordinator: 실내 값 없음 — 사전 안전 게이트 평가 실패: %s', exc)
            return
        if gate_result is None:
            return
        if gate_result.triggered:
            self._act_on_triggered_gate(gate_result, gate_env, cycle_sec,
                                        time.time(), internal, external)
            return
        if getattr(gate_result, 'partial', False):
            final_cmds = dict(gate_result.forced_commands or {})
            self._outside_window_rain_caps(gate_result, final_cmds)
            if final_cmds:
                self._dispatch(final_cmds, cycle_sec, emergency=True)

    def _dispatch(self, commands: dict, cycle_sec: float = 60.0, emergency: bool = False) -> set:
        """장치 명령을 내보낸다. 출처를 env_coordinator 로 명시해 감사로그에 남긴다.

        컨트롤러 스레드 기본 출처는 클래스 이름에서 온 값(`customcontroller` 등)이라
        어느 자동화인지 감사로그에서 구분할 수 없다. 배분은 변화가 있을 때만 나가므로
        (`_dispatch_sent` 불감대) 관계형 감사로그를 잠글 빈도는 아니다.
        """
        from aot.utils.command_origin import TYPE_ENV_COORDINATOR
        from aot.utils.execution_context import (
            clear_execution_context, set_execution_context)
        set_execution_context(source_type=TYPE_ENV_COORDINATOR,
                              source_id=getattr(self, 'unique_id', None))
        try:
            return self._dispatch_commands(commands, cycle_sec, emergency)
        finally:
            clear_execution_context()

    def _dispatch_commands(self, commands: dict, cycle_sec: float = 60.0, emergency: bool = False) -> set:
        """Dispatch commands. Returns set of actuator_ids that FAILED.

        Lifetime protection (2026-05-18):
        - Deadband: if |new - prev_sent| < _DISPATCH_DEADBAND_PCT, skip sending.
        - No-change skip: if the value is the same and within _DISPATCH_WATCHDOG_SEC, skip.
        - Watchdog re-confirm: force a send once every _DISPATCH_WATCHDOG_SEC (state sync).

        Actuation rate (opening kinds only): the minimum interval between actual
        vent MOVES (not sends) is the actuation_profile period in a normal cycle,
        or emergency_period_sec when emergency=True (safety gate / large deviation /
        fast rate-of-change / just-changed setpoint — see CycleMixin._classify_emergency).
        The interval is measured from the last ACTUAL move (_dispatch_moved), not from
        the last send, so a same-value watchdog re-confirm never resets the dwell clock.

        P0 (2026-05-16): return the failure set, WARNING log, record CH_DISPATCH_FAIL.
        P0 (adapter): auto-convert to the appropriate output_type based on the device output_types.
          - on_off  relay   -> TimeProportionalAdapter (sec proportional)
          - pwm output      -> PwmAdapter
          - actuator_paired -> PairedAdapter (delegates internal conversion)
          - vol pump        -> VolumetricAdapter (mL conversion)
          - default (value) -> ValueAdapter (0-100% direct)
        """
        if not hasattr(self, '_dispatch_sent'):
            # {actuator_id: (sent_value, sent_ts)} — every actual transmission (moved or not)
            self._dispatch_sent: dict = {}
        if not hasattr(self, '_dispatch_moved'):
            # {actuator_id: moved_ts} — only transmissions where the value actually changed
            self._dispatch_moved: dict = {}

        # Adapter map — built in _reload_profiles(); empty dict if absent (uses default ValueAdapter)
        _adapters = getattr(self, '_adapter_by_id', {})

        now = time.time()
        failed: set = set()
        skipped = 0
        sent = 0  # number of devices actually sent — used to apply the 1-second sequential interval between devices

        for actuator_id, cmd in commands.items():
            val = (cmd.get('value', 0.0) if isinstance(cmd, dict)
                   else getattr(cmd, 'value', 0.0))
            ch = self._channel_map.get(actuator_id, 0)

            # ── Lifetime protection: compare against the previous sent value ────────────────────────────────
            # Prefer the per-actuator min_dwell_sec (= min_repeat_sec) setting,
            # otherwise use the system default watchdog period.
            profile = getattr(self, '_by_id', {}).get(actuator_id)
            watchdog_sec = (
                profile.cmd_constraints.min_dwell_sec
                if (profile and profile.cmd_constraints.min_dwell_sec > 30.0)
                else self._DISPATCH_WATCHDOG_SEC
            )
            prev_sent = self._dispatch_sent.get(actuator_id)
            will_move = True   # whether THIS send represents an actual position change

            # ── Motor-driven actuator (side/roof vent): motion gate ──────────────────
            # Suppress per-cycle micro-moves via quantize, hysteresis, and minimum move interval.
            # When the gate permits a move, replace val with the grid-snapped value.
            # The motor gate is active only for opening kinds + move_step_pct > 0. If step=0,
            # skip the gate and take the normal deadband path below, sending micro-vibration as-is.
            # ── 안전 게이트의 강제 명령은 억제를 지나지 않는다 ────────────────
            # 아래 두 억제(모터 모션 게이트·데드밴드)는 **모터 수명**을 위한
            # 것이고, 안전 게이트는 그보다 위다. 순서가 뒤집혀 있으면 마지막
            # 방어선이 수명 보호에 막힌다.
            #
            # 실측(2026-09-07 쿠마모토): 강우 게이트가 2시간 31분 동안 32회
            # 발동해 측창에 0% 를 강제했는데, 직전 전송값도 0 이라 히스테리시스
            # (`should_move=False`)에 걸려 **한 번도 전달되지 않았다.** 그동안
            # 버스 스케줄러는 재큐해 둔 옛 목표(69.8%)를 향해 창을 5%p 씩 열어
            # 올렸고, 게이트가 풀리자 곧바로 69.8% 로 돌아갔다. 즉 코디네이터가
            # 믿는 "직전에 0 을 보냈다" 와 실제 개도가 갈라져 있었고, 바로 그
            # 갈라짐 때문에 재확인 전송이 억제됐다.
            #
            # 안전 명령은 **매번 다시 보낸다.** 값이 같아도 보내는 것이
            # 확인 사살이고, 비용은 사이클당 전송 한 번뿐이다. `submit` 이
            # 진행 중인 반대 방향 이동을 끊고(`_interrupt`) 재큐를 무효화하는
            # 것도 이 전송이 실제로 도착해야 일어난다.
            _reason = (cmd.get('reason') if isinstance(cmd, dict)
                       else getattr(cmd, 'reason', None))
            safety_forced = _reason in (REASON_SAFETY_PRE_GATE,
                                        REASON_SAFETY_POST_GATE,
                                        REASON_FROST_PROTECT)

            step = (profile.cmd_constraints.move_step_pct
                    if (profile and profile.kind in self._MOTOR_KINDS) else 0.0)
            gate_active = step > 0.0 and not safety_forced
            if safety_forced:
                # 격자에는 맞춘다 — 모터가 격자 값을 기대하고, 이후 비교도
                # 격자 위에서 이뤄져야 한다. 억제만 건너뛴다.
                if step > 0.0:
                    val = max(0.0, min(100.0, round(val / step) * step))
                will_move = True
            elif gate_active:
                normal_sec, emergency_sec = self._actuation_params()
                period_eff = emergency_sec if emergency else normal_sec
                min_dwell = max(period_eff, profile.cmd_constraints.min_dwell_sec)
                # Watchdog cadence must not be shorter than the actuation period, or a
                # 'gentle' (600s) setting would be silently overridden by a faster
                # default re-confirm cycle.
                gate_watchdog_sec = max(self._DISPATCH_WATCHDOG_SEC, min_dwell)

                if prev_sent is None:
                    # First send: snap to the grid to ensure consistency of later comparisons.
                    val = max(0.0, min(100.0, round(val / step) * step))
                else:
                    prev_val, prev_ts = prev_sent
                    send_age = now - prev_ts
                    moved_ts = self._dispatch_moved.get(actuator_id, prev_ts)
                    move_age = now - moved_ts
                    if send_age < gate_watchdog_sec:
                        send_q, should_move = self._motor_motion_gate(
                            val, prev_val, move_age, min_dwell, step)
                        if not should_move:
                            skipped += 1
                            continue
                        val = send_q
                        will_move = True   # should_move True => val diverges >= step from prev_val
                    else:
                        # Watchdog period reached -> force a re-confirm with the grid value for state sync.
                        # This may or may not be an actual move — check against prev_val below.
                        val = max(0.0, min(100.0, round(val / step) * step))
                        will_move = abs(val - prev_val) >= (step - 1e-6)

            # Pulse-dosing actuators (fogger under nursery mode) must reach the
            # adapter EVERY cycle: the adapter itself decides pulse vs. drying
            # interval from its own clock. The deadband skip would suppress the
            # repeat sends and collapse the pulse train into a single spray.
            pulse_dosing = bool(
                profile and getattr(profile.cmd_constraints, 'pulse_dosing', False))

            # `safety_forced` 는 여기서도 빠진다 — 데드밴드는 "값이 그대로면
            # 보내지 않는다" 이고, 위 사건에서 값이 그대로인데 실제 개도가
            # 달랐던 것이 문제였다.
            if (not gate_active) and (not pulse_dosing) \
                    and (not safety_forced) and prev_sent is not None:
                prev_val, prev_ts = prev_sent
                age = now - prev_ts
                delta = abs(val - prev_val)
                if delta < self._DISPATCH_DEADBAND_PCT and age < watchdog_sec:
                    skipped += 1
                    continue  # no send needed

            try:
                # Sequential send: from the second device on, space _DISPATCH_STAGGER_SEC from the previous send.
                # (Prevents momentary load / communication collisions on simultaneous batch sends.)
                if sent > 0 and self._DISPATCH_STAGGER_SEC > 0:
                    time.sleep(self._DISPATCH_STAGGER_SEC)

                # curtain/shade: 부분 전개 시 스크린이 불균일 → 0/100 으로 스냅
                # (완전 닫힘 또는 완전 열림만 사용). 반전은 하지 않는다 — effect 모델·
                # 장치(actuator_paired, invert_direction=False) 모두 개도 규약
                # (100=열림, 0=닫힘)으로 일치하므로 코디네이터 개도를 그대로 보낸다.
                # 과거 'send_val=100-snapped' 반전은 옛 "0=최대효과" 규약 잔재였고,
                # effect 모델 규약수정 후엔 이중반전(닫기→열기)을 유발했다.
                # 정상 사이클은 기록 앞에서 이미 0/100 으로 정했다(`snap_screen_commands`,
                # 히스테리시스 포함) — 여기는 그 밖의 경로를 위한 안전망이다.
                send_val = val
                if (profile and profile.kind in ('curtain', 'shade')
                        and not screen_partial_ok(profile, val, _reason)):
                    # 위치를 잡는 커튼의 틈·램프 정지점(근거 46·47)만 그대로 간다 — 기록값 = 전송값.
                    send_val = 100.0 if val >= 50.0 else 0.0

                # Convert output_type + amount via the per-device-type adapter.
                # The adapter is dynamically selected based on the registered device type (on_off/pwm/value/vol).
                adapter = _adapters.get(actuator_id)
                if adapter is None:
                    # If unregistered, select dynamically on the fly (no hardcoded on/off fallback).
                    # In particular, controlling an actuator_paired with output_off turns both relays
                    # off to Stop, so the 0% (closed) command is ignored.
                    adapter = self._resolve_adapter(actuator_id)
                    if adapter is not None:
                        _adapters[actuator_id] = adapter
                if adapter is not None:
                    if _reason == _PF.PULSE_FOG_REASON and isinstance(adapter, PulsedDoseAdapter):
                        # 극한 고온·건조의 짧은 펄스(근거 57, `pulse_fog`). 쉬는 시간의 시계는 **코디네이터**가
                        # 쥔다 — 어댑터 맵은 10분마다 다시 지어진다(`_reload_profiles`). 이제 쉼은 새 어댑터로
                        # 넘겨지지만(`carry_adapter_state`), 이 15분은 설정이 아니라 규칙의 값이라 따로 쥔다.
                        # 켜는 시간은 어댑터에 상한(`pulse_cap`)만 얹어 사용자의 더 짧은 설정을 지킨다.
                        _rest = getattr(self, '_pulse_fog_next_ok', None)
                        if _rest is None:
                            _rest = self._pulse_fog_next_ok = {}
                        if now < _rest.get(actuator_id, 0.0):
                            adapter.send(self.control, actuator_id, 0.0, ch, cycle_sec)
                        else:
                            adapter.send(self.control, actuator_id, send_val, ch, cycle_sec,
                                         pulse_cap=(_PF.PF_ON_SEC, _PF.PF_MIN_OFF_SEC))
                            _rest[actuator_id] = now + _PF.PF_ON_SEC + _PF.PF_MIN_OFF_SEC
                    else:
                        adapter.send(self.control, actuator_id, send_val, ch, cycle_sec)
                else:
                    # Last-resort fallback: value-based passthrough. Send even 0% as
                    # output_on(amount=0) so the driver handles it as a closed target (no output_off).
                    # 데몬은 실패를 예외가 아니라 `(1, msg)` 로 돌려준다 — 어댑터와
                    # 같은 이음매로 올려야 `failed` 에 들어간다(검토 E-2, 2026-12-19).
                    _raise_if_failed(self.control.output_on(
                        actuator_id,
                        output_type='value',
                        amount=send_val,
                        output_channel=ch,
                    ), actuator_id, 'output_on(value)')
                self._dispatch_sent[actuator_id] = (val, now)
                if gate_active and will_move:
                    self._dispatch_moved[actuator_id] = now
                sent += 1
            except Exception as exc:
                failed.add(actuator_id)
                self.logger.warning(
                    'EnvCoordinator: dispatch failed actuator=%s val=%s ch=%s err=%s',
                    actuator_id, val, ch, exc)

        if skipped and getattr(self, 'log_level_debug', False):
            self.logger.debug(
                'EnvCoordinator: dispatch deadband skip %d/%d actuators',
                skipped, len(commands))
        if failed:
            try:
                write_decision_log(
                    self.unique_id, 'dispatch_fail_count',
                    CH_DISPATCH_FAIL, float(len(failed)))
            except Exception:
                pass
        return failed

    @staticmethod
    def _night_warm_side(internal: dict, situation) -> bool:
        """야간 결로 탈출의 `warm_side` — 보온이 필요한 쪽인가. 과습 열림(2.65)과 같은 함수(`HR.warm_side`).

        ⚠ 기준선은 'temperature' **제어 목표**(온도 제어 모드)이거나 유도 범위의 아래 끝(`T_guide_low`, VPD 직접
        모드)이다. VPD 직접 모드의 `_temperature_constraint` 는 유도 온도 목표(실내 + 0.6 × 필요한 만큼)라 늘 실내보다
        앞서 있어 '실내 ≤ 목표 + 허용오차' 가 늘 참이다 — 그것으로 읽으면 밤마다 결로 탈출이 `condensation_escape` 의
        온도 거름에 걸려 닫힌다(과습 열림이 김제 2026-10-13 에 겪은 것과 같은 함정).
        """
        ctx = getattr(situation, 'context', None) or {}
        return HR.warm_side(
            (internal or {}).get('T'), (getattr(situation, 'target', None) or {}).get('temperature'),
            ctx.get('T_guide_low'), force_heat=bool((internal or {}).get('_force_heat')))

    @staticmethod
    def _screen_temp_band(situation, guide) -> tuple:
        """스크린 판단의 온도 띠 `(T_low, T_high)` — `HR.temp_band_c` 한 곳(`_night_warm_side` 와 같은 기준선).

        ⚠ 'temperature' **제어 목표**만 목표 ∓ 허용오차로 쓴다. VPD 직접 모드의 `_temperature_constraint` 는 유도 온도
        목표라 실내보다 앞서 가서(습하면 위로·건조하면 아래로), 그것으로 띠를 그으면 보온커튼 밤 닫기가 습한 밤에는 늘
        '춥다'(건조한 밤에는 늘 '덥다'), 틈의 열 손실 판정이 늘 '추운 쪽' 이 된다. 그때는 유도 범위의 양 끝(`guide[0]`·`guide[1]`).
        """
        g = tuple(guide or ()) + (None, None)
        return HR.temp_band_c((getattr(situation, 'target', None) or {}).get('temperature'), g[0], g[1])
