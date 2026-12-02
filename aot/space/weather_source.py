# coding=utf-8
"""**지금 기상**의 출처를 고르는 한 곳 — 기상대가 있으면 기상대가 먼저다.

지도 위젯(`weather_state`), AI 날씨 조회(`tools/data_tools/measurement.py`), 환경 제어 (`facility_integration`),
구획 요약이 저마다 다른 규칙으로 "지금 날씨" 장치를 골랐다(2026-11-18 조사). 지도는 지정한 기상대만, AI 는
지정·추론·근처 30 km, 제어는 시설에 붙인 실외 센서만 봤고, 예보 모델(Open-Meteo 등)을 기상대로 지정하면
지도는 그 값을 현장 관측으로 표시했다. 고르는 규칙을 여기 하나로 모은다.

## 순서

1. 실측 기상대 — 대지에 **지정**(`bound`) → 대지 안에서 **추론**(`in_site`, 지정이 없을 때) → **근처**(`nearby`,
   대지 밖 ``NEAR_KM`` 안, 가까운 순)
2. 인터넷 기상 서비스(`service` — OpenWeatherMap·기상청 격자 등, 드라이버 `data_source='service'`) — 지정 → 추론.
   값은 실측 분석이어도 그 자리에 **설치한** 장비가 잰 것이 아니다(2026-11-21).
3. 모델 입력 — 지정 → 추론 (근처 서비스·모델은 쓰지 않는다: 다른 곳의 격자값은 지도 레이어보다 나을 것이 없다)

몇 시간 뒤를 내는 예보 입력(`data_time='forecast'`)은 "지금" 이 아니므로 어디에도 들지 않는다 — 미래는
`forecast_series` 의 몫이다. 값이 오래됐는지는 **항목마다** 쓰는 쪽이 본다(기상대가 바람을 못 주면 다음 출처의
바람). 여기서는 장치 순서와 표식(`scope`·`origin`·`distance_km`)만 정한다.

## 쓰임새(`purpose`)

* ``display`` — 지도·AI·요약. 위 순서 전부.
* ``control`` — 장치를 움직이는 값. **지정한 실측 기상대만.** 추론·근처는 엉뚱한 장치를 고를 수 있어 창을
  움직이는 근거로 쓰지 않는다(결정 D1·D2, 2026-11-18). 인터넷 기상 서비스도 뺀다(2026-11-21) — 사람이
  시설 실외 센서로 직접 붙인 것은 이 판정과 무관하게 그대로 읽힌다.
"""
import logging
import time

logger = logging.getLogger(__name__)

#: 대지 밖 기상대를 "그곳의 날씨" 로 쓰는 최대 거리(km). AI 도구가 쓰던 값과 같다(2026-10-09 이천·일본 장치 사고).
NEAR_KM = 30.0

OBSERVED = 'observed'
SERVICE = 'service'
MODEL = 'model'
FORECAST = 'forecast'

ORIGIN_RANK = {OBSERVED: 0, SERVICE: 1, MODEL: 2}

SCOPE_RANK = {'bound': 0, 'in_site': 1, 'nearby': 2}

# 기상대인지는 **드라이버**의 성질이다 — 측정값만으로 정하면 온습도 노드가 전부 기상대가 된다.
# 측정값 표(`WEATHER_MEASUREMENTS`)는 목록에 없는 드라이버(기상 마스트에 물린 MQTT·Modbus)를 위한 보조 그물이고,
# 기상대만 가진 측정(바람 방향·강수)만 묻는다. 새 기상 드라이버를 쓰면 여기에 더한다.
# (2026-11-18 `aot/tools/aot_data_tool_service.py` 에서 옮겼다 — 공간 패키지는 도구층을 import 하지 않는다.)
WEATHER_INPUT_DEVICES = frozenset({
    'KMA_weather_500',
    'KMA_weather_stn',
    'sensecap_weather',
    'ecowitt_weather',
    'OPENWEATHERMAP_CALL_WEATHER',
    'OPENWEATHERMAP_CALL_ONECALL',
})

WEATHER_MEASUREMENTS = frozenset({
    'direction',      # wind direction (unit 'bearing')
    'precipitation',
    'rain',
    'snowfall',
})


# ── 표식 ────────────────────────────────────────────────────────────────────

def _driver_sets():
    """(모델 드라이버, 미래 시각 드라이버). 못 읽으면 빈 집합 — **모르면 실측**이다(기존 판정과 같다)."""
    try:
        from aot.utils.inputs import forecast_time_input_drivers, model_input_drivers
        return frozenset(model_input_drivers() or ()), frozenset(forecast_time_input_drivers() or ())
    except Exception:                                       # noqa: BLE001
        logger.debug('[weather_source] 드라이버 표식 읽기 실패', exc_info=True)
        return frozenset(), frozenset()


def _service_drivers():
    """인터넷 기상 서비스 드라이버. 못 읽으면 빈 집합(그 입력은 실측으로 남는다 — 예전 동작)."""
    try:
        from aot.utils.inputs import service_input_drivers
        return frozenset(service_input_drivers() or ())
    except Exception:                                       # noqa: BLE001
        logger.debug('[weather_source] 서비스 표식 읽기 실패', exc_info=True)
        return frozenset()


def origin_of_driver(driver, models=None, future=None, services=None):
    """드라이버 → ``'observed'`` | ``'service'`` | ``'model'`` | ``'forecast'``(미래 시각 값 — 지금 값이 아니다)."""
    if models is None or future is None:
        m, f = _driver_sets()
        models = m if models is None else models
        future = f if future is None else future
    if services is None:
        services = _service_drivers()
    if driver and driver in future:
        return FORECAST
    if driver and driver in models:
        return MODEL
    if driver and driver in services:
        return SERVICE
    return OBSERVED


def rank(scope, origin, distance_km=None):
    """정렬 키 — 실측 > 인터넷 서비스 > 모델, 그 안에서 지정 > 추론 > 근처, 같으면 가까운 순."""
    return (ORIGIN_RANK.get(origin, len(ORIGIN_RANK)),
            SCOPE_RANK.get(scope, len(SCOPE_RANK)),
            distance_km if isinstance(distance_km, (int, float)) else float('inf'))


def order_sources(sources):
    """``[{scope, origin, distance_km, …}]`` → ``rank`` 순서(안정 정렬 — 같은 순위는 들어온 순서 유지)."""
    return sorted(sources or [], key=lambda s: rank(s.get('scope'), s.get('origin'), s.get('distance_km')))


def _source(device_id, driver, scope, origin, distance_km=None):
    out = {'device_id': device_id, 'driver': driver, 'scope': scope, 'origin': origin}
    if distance_km is not None:
        out['distance_km'] = round(float(distance_km), 1)
    return out


# ── 후보 ────────────────────────────────────────────────────────────────────

def weather_inputs():
    """``{unique_id: Input}`` — 기상을 재는 입력 전부(드라이버 목록 + 기상대만 가진 측정값)."""
    from aot.databases.models import DeviceMeasurements, Input

    rows = {}
    try:
        for i in Input.query.filter(Input.device.in_(sorted(WEATHER_INPUT_DEVICES))).all():
            rows[i.unique_id] = i
    except Exception:                                       # noqa: BLE001
        logger.exception('[weather_source] 기상 드라이버 조회 실패')
    try:
        extra = {r[0] for r in DeviceMeasurements.query.with_entities(
            DeviceMeasurements.device_id).filter(
                DeviceMeasurements.measurement.in_(sorted(WEATHER_MEASUREMENTS))).all() if r[0]}
        extra -= set(rows)
        if extra:
            for i in Input.query.filter(Input.unique_id.in_(list(extra))).all():
                rows[i.unique_id] = i
    except Exception:                                       # noqa: BLE001
        logger.debug('[weather_source] 바람·강수 측정 조회 실패', exc_info=True)
    return rows


def site_sources(site_uuid, purpose='display', models=None, future=None, services=None):
    """대지의 기상원 → 출처 목록(``rank`` 순). 지정이 있으면 지정만, 없으면 추론(``display`` 만)."""
    if not site_uuid:
        return []
    from aot.space import device_membership
    from aot.utils.inputs import input_driver_of

    if models is None or future is None:
        models, future = _driver_sets()
    if services is None:
        services = _service_drivers()
    if purpose == 'control':
        ids, kind = device_membership.bound_weather_device_ids(site_uuid), 'bound'
    else:
        ids, kind = device_membership.weather_device_ids(site_uuid)
        if kind == 'bound':
            # 지정 순서를 지킨다(`weather_device_ids` 는 id 순으로 정렬해 돌려준다).
            ids = device_membership.bound_weather_device_ids(site_uuid) or ids
    if kind not in ('bound', 'inferred'):
        return []
    scope = 'bound' if kind == 'bound' else 'in_site'
    out = []
    for dev_id in ids or []:
        if not dev_id:
            continue
        driver = input_driver_of(dev_id)
        origin = origin_of_driver(driver, models, future, services)
        if origin == FORECAST:
            continue
        if purpose == 'control' and origin != OBSERVED:
            continue
        out.append(_source(dev_id, driver, scope, origin))
    return order_sources(out)


_NEAR_CACHE = {}        # (lat3, lng3, km) -> (ts, [source])
NEAR_CACHE_S = 60.0


def nearby_sources(lat, lng, near_km=NEAR_KM, exclude=(), models=None, future=None, now=None, services=None):
    """좌표 ``near_km`` 안의 **실측** 기상대(켜진 것만) — 가까운 순. 좌표를 모르는 장치는 뺀다."""
    if lat is None or lng is None or not near_km or near_km <= 0:
        return []
    now = time.time() if now is None else now
    key = (round(float(lat), 3), round(float(lng), 3), float(near_km))
    hit = _NEAR_CACHE.get(key)
    if hit is None or now - hit[0] >= NEAR_CACHE_S:
        hit = (now, _scan_nearby(lat, lng, near_km, models, future, services))
        _NEAR_CACHE[key] = hit
    skip = set(exclude or ())
    return [dict(s) for s in hit[1] if s['device_id'] not in skip]


def _scan_nearby(lat, lng, near_km, models, future, services=None):
    from aot.utils.device_tz import resolve_location_coords
    from aot.utils.geo_distance import distance_m

    if models is None or future is None:
        models, future = _driver_sets()
    if services is None:
        services = _service_drivers()
    out = []
    for uid, row in weather_inputs().items():
        if not getattr(row, 'is_activated', True):
            continue
        origin = origin_of_driver(getattr(row, 'device', None), models, future, services)
        if origin != OBSERVED:
            continue
        try:
            dlat, dlng = resolve_location_coords(uid)
        except Exception:                                   # noqa: BLE001
            continue
        if dlat is None or dlng is None:
            continue
        km = distance_m(lat, lng, dlat, dlng) / 1000.0
        if km <= near_km:
            out.append(_source(uid, row.device, 'nearby', origin, km))
    return order_sources(out)


def current_weather_sources(site_uuid, lat=None, lng=None, purpose='display', near_km=NEAR_KM):
    """지금 기상의 출처 목록 — 앞의 것이 먼저다. 각 항목 ``{device_id, driver, scope, origin[, distance_km]}``.

    ``purpose='control'`` 이면 지정한 실측 기상대만. ``display`` 는 지정(또는 추론) + 근처 실측.
    """
    models, future = _driver_sets()
    services = _service_drivers()
    own = site_sources(site_uuid, purpose, models, future, services)
    if purpose == 'control':
        return own
    near = nearby_sources(lat, lng, near_km, exclude={s['device_id'] for s in own},
                          models=models, future=future, services=services)
    return order_sources(own + near)


def clear_cache():
    _NEAR_CACHE.clear()
