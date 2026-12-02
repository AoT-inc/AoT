# coding=utf-8
"""지도 설비 종류 표 — 모든 영역(물·기후·전력·센서·구조)의 **단일 출처**.

`kind` 는 `feature.properties.sub_type` 에 그대로 저장된다. 패널·MCP(`find.map_equipment`)·
설비 제품 라이브러리·3D 모델 레지스트리(`aot-equip-models.js`)가 이 표를 읽는다.
물 회로 시뮬레이션은 이 표 전체가 아니라 `water_net/parts.py`(물 보기)만 본다.

규칙
- 종류를 늘리는 일은 `Kind(...)` 한 줄이다(+ 라벨 msgid). JS 모델은 선택이다 —
  없으면 영역 기본 상자(`_generic`)로 그려진다.
- `kind` 는 영역을 가로질러 유일해야 하고, 배관 이음 코드(`mT`·`tee` …)·`pipe*` 접두어와 겹치면
  안 된다(`kinds_conflicts()` 와 시험이 막는다).
- `dims_m` = (가로, 세로, 높이) 기본 발자국. 제품 데이터가 덮어쓸 수 있다.
- 정격은 `feature.properties` 의 숫자다. 비우면 키를 지운다(0 으로 두지 않는다).
- 어느 영역이든 특정 업종을 가정하지 않는다(중립 표현).
"""
from typing import Callable, Dict, List, NamedTuple, Optional, Tuple


def _(msgid):
    """번역 추출용 표시. 실제 번역은 `panel_catalog(translate)` 에서 한다."""
    return msgid


class Rating(NamedTuple):
    key: str      # feature.properties 키
    unit: str
    label: str    # msgid
    step: str     # 입력 칸 step


class Kind(NamedTuple):
    kind: str                       # sub_type
    domain: str                     # DOMAINS 의 id
    group: str                      # 영역 안 묶음 id (GROUPS[domain])
    label: str                      # msgid
    dims_m: Tuple[float, float, float]  # (w, d, h) 미터
    code: str                       # L1 스프라이트 글자(2~3자)
    ratings: Tuple[Rating, ...]
    builder: Optional[str] = None   # JS 모델 키. None 이면 kind 와 같다

    @property
    def builder_key(self) -> str:
        return self.builder or self.kind


# 영역 id → 제목 msgid (순서가 곧 화면 순서)
DOMAINS: Tuple[Tuple[str, str], ...] = (
    ('water', _('Water')),
    ('climate', _('Climate')),
    ('power', _('Power')),
    ('sensor', _('Sensor and communication')),
    ('structure', _('Structure')),
)

# 영역 → ((묶음 id, 제목 msgid), ...)
GROUPS: Dict[str, Tuple[Tuple[str, str], ...]] = {
    'water': (('supply', _('Water supply')), ('filter', _('Filter')), ('valve', _('Valve')),
              ('conn', _('Connection')), ('meter', _('Metering')), ('treat', _('Treatment'))),
    'climate': (('air', _('Air')), ('heat', _('Heating and cooling')),
                ('mist', _('Misting')), ('opening', _('Openings'))),
    'power': (('dist', _('Distribution')), ('source', _('Power source'))),
    'sensor': (('weather', _('Weather')), ('probe', _('Probe')),
               ('comms', _('Communication')), ('vision', _('Vision'))),
    'structure': (('building', _('Building')), ('site', _('Site'))),
}

_R_MAX_LPM = Rating('max_lpm', 'L/min', _('Max flow'), '1')
_R_BASE_HEIGHT_M = Rating('base_height_m', 'm', _('Base height'), '0.1')
_R_CAPACITY_L = Rating('capacity_l', 'L', _('Capacity'), '10')
_R_RATED_LPM = Rating('rated_lpm', 'L/min', _('Rated flow'), '1')
_R_HEAD_M = Rating('head_m', 'm', _('Head'), '0.5')
_R_POWER_KW = Rating('power_kw', 'kW', _('Power'), '0.1')
_R_LOSS_KPA = Rating('loss_kpa', 'kPa', _('Pressure loss'), '1')
_R_SIZE_MM = Rating('size_mm', 'mm', _('Size'), '1')
_R_POWER_W = Rating('power_w', 'W', _('Power'), '1')
_R_MAX_LPH = Rating('max_lph', 'L/h', _('Max flow (hourly)'), '1')
_R_AIRFLOW_M3H = Rating('airflow_m3h', 'm3/h', _('Airflow'), '10')
_R_DEHUM_LPD = Rating('dehum_lpd', 'L/day', _('Dehumidifying capacity'), '1')
_R_HEAT_KW = Rating('heat_kw', 'kW', _('Heating capacity'), '0.1')
_R_COOL_KW = Rating('cool_kw', 'kW', _('Cooling capacity'), '0.1')
_R_PRESSURE_KPA = Rating('pressure_kpa', 'kPa', _('Operating pressure'), '10')
_R_FORCE_N = Rating('force_n', 'N', _('Force'), '10')
_R_TORQUE_NM = Rating('torque_nm', 'N·m', _('Torque'), '1')
_R_RATED_KVA = Rating('rated_kva', 'kVA', _('Rated apparent power'), '1')
_R_RATED_A = Rating('rated_a', 'A', _('Rated current'), '1')
_R_RATED_KV = Rating('rated_kv', 'kV', _('Rated voltage'), '0.1')
_R_FUEL_L = Rating('fuel_l', 'L', _('Fuel capacity'), '1')
_R_PEAK_KW = Rating('peak_kw', 'kW', _('Peak power'), '0.1')
_R_CAPACITY_KWH = Rating('capacity_kwh', 'kWh', _('Energy capacity'), '0.1')
_R_RATED_KW = Rating('rated_kw', 'kW', _('Rated power'), '0.1')
_R_HEIGHT_M = Rating('height_m', 'm', _('Mounting height'), '0.1')
_R_DEPTH_CM = Rating('depth_cm', 'cm', _('Probe depth'), '1')
_R_AREA_M2 = Rating('area_m2', 'm2', _('Floor area'), '0.5')
# 저수지 수면 높이: 탱크 바닥 높이와 같은 키(`base_height_m`)를 쓰고 라벨만 다르다.
_SURFACE_H = Rating('base_height_m', 'm', _('Surface height'), '0.1')

KINDS: Tuple[Kind, ...] = (
    Kind('source_river', 'water', 'supply', _('River'), (8.0, 3.0, 0.5), 'RIV', (_R_MAX_LPM,)),
    Kind('source_reservoir', 'water', 'supply', _('Reservoir'), (8.0, 6.0, 1.0), 'RSV', (_R_MAX_LPM, _SURFACE_H,)),
    Kind('source_well', 'water', 'supply', _('Well'), (1.2, 1.2, 1.5), 'WEL', (_R_MAX_LPM,)),
    Kind('source_tap', 'water', 'supply', _('Tap water'), (0.5, 0.4, 0.9), 'TAP', (_R_MAX_LPM,)),
    Kind('tank', 'water', 'supply', _('Water tank'), (2.0, 2.0, 2.2), 'TNK', (_R_CAPACITY_L, _R_BASE_HEIGHT_M,)),
    Kind('pump', 'water', 'supply', _('Pump'), (0.9, 0.4, 0.5), 'PMP', (_R_RATED_LPM, _R_HEAD_M, _R_POWER_KW,)),
    Kind('filter_disc', 'water', 'filter', _('Disc'), (0.5, 0.5, 1.0), 'FDC', (_R_LOSS_KPA,)),
    Kind('filter_screen', 'water', 'filter', _('Screen'), (0.4, 0.4, 1.0), 'FSC', (_R_LOSS_KPA,)),
    Kind('filter_sand', 'water', 'filter', _('Sand'), (1.0, 1.0, 1.6), 'FSN', (_R_LOSS_KPA,)),
    Kind('valve_union', 'water', 'valve', _('Union valve'), (0.4, 0.2, 0.3), 'VUN', (_R_SIZE_MM,)),
    Kind('valve_adapter', 'water', 'valve', _('Adapter valve'), (0.4, 0.2, 0.3), 'VAD', (_R_SIZE_MM,)),
    Kind('valve_inline', 'water', 'valve', _('Inline valve'), (0.4, 0.2, 0.3), 'VIN', (_R_SIZE_MM,)),
    Kind('conn_suction', 'water', 'conn', _('Suction'), (0.4, 0.3, 0.6), 'SUC', (_R_SIZE_MM,)),
    Kind('conn_elbow', 'water', 'conn', _('Elbow'), (0.25, 0.25, 0.25), 'ELB', (_R_SIZE_MM,)),
    Kind('conn_tee', 'water', 'conn', _('Tee'), (0.4, 0.2, 0.25), 'TEE', (_R_SIZE_MM,)),
    Kind('conn_reducer', 'water', 'conn', _('Reducer'), (0.4, 0.2, 0.2), 'RED', (_R_SIZE_MM,)),
    Kind('flow_meter', 'water', 'meter', _('Flow meter'), (0.5, 0.25, 0.4), 'FLM', (_R_SIZE_MM, _R_MAX_LPM,)),
    Kind('valve_solenoid', 'water', 'meter', _('Solenoid valve'), (0.35, 0.2, 0.35), 'SOL', (_R_SIZE_MM, _R_POWER_W,)),
    Kind('dosing_unit', 'water', 'treat', _('Dosing unit'), (0.8, 0.6, 1.0), 'DOS', (_R_MAX_LPH, _R_POWER_W,)),
    Kind('manifold', 'water', 'conn', _('Manifold'), (1.6, 0.4, 0.5), 'MAN', (_R_SIZE_MM,)),
    Kind('circulation_fan', 'climate', 'air', _('Circulation fan'), (0.6, 0.5, 0.6), 'CFN', (_R_AIRFLOW_M3H, _R_POWER_KW,)),
    Kind('exhaust_fan', 'climate', 'air', _('Exhaust fan'), (1.3, 0.5, 1.3), 'EFN', (_R_AIRFLOW_M3H, _R_POWER_KW,)),
    Kind('dehumidifier', 'climate', 'air', _('Dehumidifier'), (0.6, 0.4, 1.0), 'DEH', (_R_DEHUM_LPD, _R_POWER_KW,)),
    Kind('co2_injector', 'climate', 'air', _('CO2 injector'), (0.5, 0.5, 1.3), 'CO2', (_R_MAX_LPM, _R_CAPACITY_L,)),
    Kind('heater', 'climate', 'heat', _('Heater'), (1.0, 0.6, 0.9), 'HTR', (_R_HEAT_KW,)),
    Kind('cooler', 'climate', 'heat', _('Cooler'), (1.0, 0.7, 1.0), 'CLR', (_R_COOL_KW,)),
    Kind('heat_pump', 'climate', 'heat', _('Heat pump'), (1.1, 0.5, 0.9), 'HPM', (_R_HEAT_KW, _R_COOL_KW,)),
    Kind('fogger', 'climate', 'mist', _('Fogger'), (0.5, 0.5, 1.4), 'FOG', (_R_MAX_LPH, _R_PRESSURE_KPA,)),
    Kind('vent_motor', 'climate', 'opening', _('Vent motor'), (0.5, 0.25, 0.3), 'VNT', (_R_FORCE_N, _R_POWER_W,)),
    Kind('curtain_motor', 'climate', 'opening', _('Curtain motor'), (0.5, 0.3, 0.35), 'CUR', (_R_TORQUE_NM, _R_POWER_W,)),
    Kind('transformer', 'power', 'dist', _('Transformer'), (1.2, 0.9, 1.4), 'TRF', (_R_RATED_KVA,)),
    Kind('switchboard', 'power', 'dist', _('Switchboard'), (0.8, 0.4, 1.8), 'SWB', (_R_RATED_A,)),
    Kind('junction_box', 'power', 'dist', _('Junction box'), (0.4, 0.2, 0.6), 'JBX', (_R_RATED_A,)),
    Kind('power_pole', 'power', 'dist', _('Power pole'), (0.5, 0.5, 8.0), 'POL', (_R_RATED_KV,)),
    Kind('generator', 'power', 'source', _('Generator'), (1.6, 0.7, 1.0), 'GEN', (_R_RATED_KVA, _R_FUEL_L,)),
    Kind('solar_array', 'power', 'source', _('Solar array'), (2.0, 1.1, 1.4), 'SOA', (_R_PEAK_KW,)),
    Kind('battery_bank', 'power', 'source', _('Battery bank'), (1.0, 0.6, 1.2), 'BAT', (_R_CAPACITY_KWH,)),
    Kind('inverter', 'power', 'source', _('Inverter'), (0.5, 0.2, 0.6), 'INV', (_R_RATED_KW,)),
    Kind('weather_station', 'sensor', 'weather', _('Weather station'), (0.8, 0.8, 3.0), 'WXS', (_R_HEIGHT_M,)),
    Kind('rain_gauge', 'sensor', 'weather', _('Rain gauge'), (0.3, 0.3, 0.7), 'RNG', (_R_HEIGHT_M,)),
    Kind('soil_probe', 'sensor', 'probe', _('Soil probe'), (0.25, 0.25, 0.5), 'SPR', (_R_DEPTH_CM,)),
    Kind('sensor_node', 'sensor', 'probe', _('Sensor node'), (0.3, 0.2, 1.2), 'SND', (_R_HEIGHT_M,)),
    Kind('gateway', 'sensor', 'comms', _('Gateway'), (0.4, 0.3, 3.0), 'GWY', (_R_HEIGHT_M,)),
    Kind('antenna_mast', 'sensor', 'comms', _('Antenna mast'), (0.6, 0.6, 10.0), 'ANT', (_R_HEIGHT_M,)),
    Kind('camera', 'sensor', 'vision', _('Camera'), (0.4, 0.4, 3.5), 'CAM', (_R_HEIGHT_M,)),
    Kind('control_room', 'structure', 'building', _('Control room'), (3.0, 2.5, 2.6), 'CTL', (_R_AREA_M2,)),
    Kind('storage_shed', 'structure', 'building', _('Storage shed'), (2.5, 1.8, 2.2), 'SHD', (_R_AREA_M2,)),
    Kind('silo', 'structure', 'building', _('Bin / silo'), (2.2, 2.2, 4.5), 'SIL', (_R_CAPACITY_L,)),
    Kind('pad', 'structure', 'site', _('Equipment pad'), (2.0, 1.5, 0.15), 'PAD', (_R_AREA_M2,)),
)

# 자동 배관 이음·연결점이 쓰는 코드(aot-geo-layer.js `_isConnDot`). kind 와 겹치면 안 된다.
CONNECTION_CODES: Tuple[str, ...] = (
    'mT', 'mbT', 'bT', 'mE', 'bE', 'tee', 'elbow', 'connection',
)

_BY_KIND = {k.kind: k for k in KINDS}


def kinds(domain: Optional[str] = None) -> Tuple[str, ...]:
    """sub_type 전체(순서 고정). domain 을 주면 그 영역만."""
    return tuple(k.kind for k in KINDS if domain is None or k.domain == domain)


def is_kind(sub_type) -> bool:
    return sub_type in _BY_KIND


def get(kind) -> Optional[Kind]:
    return _BY_KIND.get(kind)


def of_domain(domain: str) -> Tuple[Kind, ...]:
    return tuple(k for k in KINDS if k.domain == domain)


def ratings_for(kind) -> Tuple[Rating, ...]:
    k = _BY_KIND.get(kind)
    return k.ratings if k is not None else ()


def rating_keys() -> Tuple[str, ...]:
    """정격 키 전체(중복 없이, 첫 등장 순서)."""
    seen: List[str] = []
    for k in KINDS:
        for r in k.ratings:
            if r.key not in seen:
                seen.append(r.key)
    return tuple(seen)


def kinds_conflicts() -> List[str]:
    """표 불변식 위반 목록(비면 정상)."""
    bad: List[str] = []
    domain_ids = {d for d, _t in DOMAINS}
    seen = set()
    for k in KINDS:
        if k.kind in CONNECTION_CODES:
            bad.append(f'{k.kind}: 배관 이음 코드와 같다')
        if k.kind.startswith('pipe'):
            bad.append(f'{k.kind}: pipe 접두어는 배관 분기에 걸린다')
        if k.kind in seen:
            bad.append(f'{k.kind}: 중복')
        seen.add(k.kind)
        if k.domain not in domain_ids:
            bad.append(f'{k.kind}: 모르는 영역 {k.domain}')
        elif k.group not in {g for g, _t in GROUPS[k.domain]}:
            bad.append(f'{k.kind}: 모르는 묶음 {k.group}')
        if len(k.dims_m) != 3 or not all(v > 0 for v in k.dims_m):
            bad.append(f'{k.kind}: dims_m 은 양수 3개')
    return bad


def panel_catalog(translate: Callable[[str], str] = lambda s: s) -> dict:
    """화면용 전체 목록(모든 영역).

    {'domains': [{'id','title','groups':[{'id','title','parts':[{'kind','label','domain','dims_m','builder','code'}]}]}],
     'ratings': {kind: [{'key','unit','label','step'}]}}
    """
    def _r(r: Rating) -> dict:
        return {'key': r.key, 'unit': r.unit, 'label': translate(r.label), 'step': r.step}

    domains = []
    for did, dtitle in DOMAINS:
        groups = []
        for gid, gtitle in GROUPS[did]:
            ps = [{'kind': k.kind, 'label': translate(k.label), 'domain': k.domain,
                   'dims_m': list(k.dims_m), 'builder': k.builder_key, 'code': k.code}
                  for k in KINDS if k.domain == did and k.group == gid]
            if ps:
                groups.append({'id': gid, 'title': translate(gtitle), 'parts': ps})
        domains.append({'id': did, 'title': translate(dtitle), 'groups': groups})
    return {'domains': domains, 'ratings': {k.kind: [_r(r) for r in k.ratings] for k in KINDS}}
