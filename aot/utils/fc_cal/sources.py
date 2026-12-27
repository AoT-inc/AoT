# coding=utf-8
"""보정 입력 읽기 — 대지의 예보 출처(L0)와 위치로 정해진 현장 관측 (설계 §4.1).

**The ground truth is an installed on-site sensor only.** Per variable: a qualifying bound weather device (in bound order),
else a qualifying device inferred inside the site (never `nearby`). Qualifying = not a model, forecast-time or service
driver and not in `NOT_INSTALLED_DRIVERS`; inferred devices and twin-config picks must also not be indoors. There is no
fallback to a weather service or model: a variable without a sensor stays uncorrected. This filter lives only here —
which inputs control, the map and AI treat as a weather station is decided elsewhere and is not affected.
Provenance labels (measured, mirror, virtual) are not filtered: a dev server's mirror sensor is a copy of field data.
A twin-config (`twin_config`) temperature or rain channel keeps priority among qualifying channels.

`Sources` 는 러너가 부르는 읽기 틈새다. 시험은 같은 모양의 가짜를 넣는다(`aot/tests/test_fc_cal_runner.py`).
"""
import logging
import statistics
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger('aot.fc_cal')

#: 관측 변수 열쇠 — 예보 변수 T·TMAX·TMIN 은 'T', RH 는 'RH', …
OBS_KEY = {'T': 'T', 'TMAX': 'T', 'TMIN': 'T', 'RH': 'RH', 'WS': 'WS', 'SOL': 'SOL', 'RAIN': 'RAIN', 'SM': 'SM', 'ST': 'ST'}
_ISO = '%Y-%m-%dT%H:%M:%S.%fZ'
_RH_UNITS = ('%', 'percent', 'pct')
_SOL_SCALE = {'w_m2': 1.0, 'w/m2': 1.0, 'wm-2': 1.0, 'w/m²': 1.0, 'w_m^2': 1.0, 'kw_m2': 1000.0, 'kw/m2': 1000.0}
_RH_NAMES = ('humidity', 'relative_humidity')
_SOL_NAMES = ('radiation', 'solar_radiation', 'shortwave_radiation', 'irradiance', 'ghi', 'solar')


#: Drivers that do not measure with equipment installed at the site. The first three carry no driver marker; the rest
#: are marked already and are repeated here so that a failed marker read cannot admit them as sensors.
#: Generic carriers (MQTT, REMOTE_AOT, TTN/ChirpStack, Python) and user-owned vendor stations (Ecowitt, SenseCAP) qualify.
NOT_INSTALLED_DRIVERS = frozenset({
    'KMA_weather_stn', 'KMA_forecast', 'SATELLITE_ANALYSIS',
    'KMA_weather_500', 'OPENWEATHERMAP_CALL_WEATHER', 'OPENWEATHERMAP_CALL_ONECALL',
    'OPEN_METEO_FORECAST', 'OPEN_METEO_HOURLY_FORECAST', 'OPEN_METEO_DAILY_FORECAST', 'NASA_POWER_DAILY',
})

#: Physical range of an hourly value in standard units; outside it the hour is dropped. Condensing humidity sensors read
#: slightly above 100 %: those hours are kept and clamped to 100 (`obs_hourly`).
VALID_RANGE = {'T': (-60.0, 60.0), 'RH': (0.0, 105.0), 'WS': (0.0, 75.0), 'SOL': (-20.0, 1500.0), 'RAIN': (0.0, 300.0),
               'SM': (0.0, 1.0), 'ST': (-40.0, 70.0)}
FLATLINE_HOURS = 6
#: Saturated humidity legitimately stays constant for hours (fog, rain).
RH_SATURATED = 99.0
MAX_MIN_SAMPLES = 3
#: "Not responding" for adoption: no reading within max(period x factor, floor), or within the device's own max age.
RESPONDING_FLOOR_S = 3600
RESPONDING_FACTOR = 3.0


def min_samples(counts, period) -> int:
    """Samples an hour needs: min(3, what the device period allows, what the device actually delivers in a typical hour).

    The median cap covers push devices (MQTT, LoRaWAN) whose `period` says nothing about how often they report."""
    need = MAX_MIN_SAMPLES
    if period and period > 0:
        need = min(need, max(1, int(3600.0 // float(period))))
    nonzero = [c for c in counts if c > 0]
    if nonzero:
        # Two thirds of a typical hour, so that one lost uplink does not drop the hour.
        need = min(need, max(1, round(0.67 * statistics.median_low(nonzero))))
    return need


def valid_hours(key, means, counts=None, period=None) -> set:
    """Hour-end timestamps usable as ground truth. `means` = {t: hourly mean, standard unit}; `counts` = {t: samples},
    None when unknown (the sample check is then skipped). Rejected hours are dropped, never filled."""
    lo, hi = VALID_RANGE[key]
    ok = {t for t, v in means.items() if lo <= v <= hi}
    if counts is not None:
        need = min_samples(counts.values(), period)
        ok = {t for t in ok if counts.get(t, 0) >= need}
    if key in ('T', 'RH'):
        run = []

        def close():
            if len(run) >= FLATLINE_HOURS:
                ok.difference_update(run)

        for t in sorted(means):
            v = means[t]
            if run and t - run[-1] == 3600.0 and abs(v - means[run[0]]) < 1e-9:
                run.append(t)
                continue
            close()
            run = [] if key == 'RH' and v >= RH_SATURATED else [t]
        close()
    return ok


def classify_obs(measurement, unit='', name='', medium='air') -> Optional[str]:
    """현장 장치 채널 하나 → 보정 관측 변수('T'·'RH'·'WS'·'SOL'·'RAIN') 또는 None. 좁게 고른다."""
    from aot.space.weather_state import classify_field_measurement
    if medium == 'soil':
        return None
    m = (measurement or '').lower()
    u = (unit or '').strip().lower()
    n = (name or '').lower()
    kind = classify_field_measurement(measurement, unit, name)
    if kind == 'temp':
        return 'T'
    if kind == 'precip':
        return 'RAIN'
    if kind == 'wind_speed':
        return 'WS'
    if (m in _RH_NAMES or any(k in n for k in ('습도', 'humidity'))) and u in _RH_UNITS \
            and 'soil' not in n and '토양' not in n and 'leaf' not in n:
        return 'RH'
    if (m in _SOL_NAMES or any(k in n for k in ('일사', 'solar radiation', 'irradiance'))) and u in _SOL_SCALE:
        return 'SOL'
    return None


def standardize(key, value, unit, name='', driver=None):
    """측정값 → 보정 표준 단위(T °C · RH % · WS m/s · SOL W/m² · RAIN mm/h). 모르면 None."""
    from aot.space.weather_state import to_standard
    if value is None:
        return None
    u = (unit or '').strip().lower()
    if key in ('T', 'ST'):
        return to_standard('temp', value, unit)
    if key == 'SM':                       # soil probe: volumetric water content in m3/m3
        return float(value) / 100.0 if u in _RH_UNITS else float(value) if u == 'm3_m3' else None
    if key == 'WS':
        return to_standard('wind_speed', value, unit)
    if key == 'RAIN':
        return to_standard('precip', value, unit, name, driver)
    if key == 'RH':
        return float(value) if u in _RH_UNITS else None
    if key == 'SOL':
        s = _SOL_SCALE.get(u)
        return None if s is None else float(value) * s
    return None


def _iso(t):
    return datetime.fromtimestamp(float(t), timezone.utc).strftime(_ISO)


class InfluxSources:
    """실제 읽기 — Flask 앱 컨텍스트 안에서 쓴다."""

    # ── 대지 ──────────────────────────────────────────────────────────────

    def sites(self) -> List[str]:
        from aot.databases.models import GeoShape
        return [s.unique_id for s in GeoShape.query.filter_by(type='site').all()]

    def has_forecast(self, site_id) -> bool:
        """대지에 예보 출처가 지정돼 있나(점검할 거리가 있나) — 싸게 판정한다."""
        from aot.space import forecast_series as fs
        return bool(fs.designated_ids(site_id))

    def has_valid(self, site_id) -> bool:
        """Whether the site has an input with a valid-time series to score (`valid`) — also a reason to run."""
        from .valid import has_source
        return has_source(site_id)

    def valid_points(self, input_id, var, src, t0, t1) -> List[Tuple[float, float]]:
        from .valid import read
        return read(input_id, var, src, t0, t1)

    def site_tz(self, site_id) -> str:
        from aot.space import forecast_series as fs
        return fs._site_tz_name(site_id)

    def site_info(self, site_id) -> dict:
        """대지의 보정 맥락: 시간대·위치·예보 출처 입력(시간별·일별 각 하나)·관측 채널표."""
        from aot.space import forecast_series as fs
        from aot.databases.models import GeoShape
        ids = fs.designated_ids(site_id)
        hourly_ids, daily = fs.split_kinds(ids)
        lat, lon = fs._site_point(site_id)
        shape = GeoShape.query.filter_by(unique_id=site_id).first()
        rejected: Dict[str, list] = {}
        obs, src = self._observation_specs(site_id, rejected)
        from .now import shadow_input
        from .valid import site_sources
        return {'now': shadow_input(site_id, hourly_ids[0] if hourly_ids else None),
                'valid': site_sources(site_id),
                'site_id': site_id, 'name': getattr(shape, 'name', None) or site_id,
                'tz': fs._site_tz_name(site_id), 'lat': lat, 'lon': lon,
                'hourly_input': hourly_ids[0] if hourly_ids else None,
                'daily_input': daily[0][0] if daily else None,
                'obs': obs, 'obs_source': src, 'obs_rejected': rejected}

    def _observation_specs(self, site_id, rejected: Optional[Dict[str, list]] = None,
                           qualifying: Optional[Dict[str, list]] = None) -> Tuple[Dict[str, dict], str]:
        """-> ({variable key: channel spec}, source label). `rejected`, when given, is filled with the devices that have
        a channel for a variable but did not qualify ({key: [{device_id, driver, reason}]}) — for the coverage report.
        `qualifying`, when given, is filled with every channel that qualifies, not only the chosen one ({key: [spec]}) —
        for the "is any sensor speaking" check of `now`."""
        from aot.space import device_membership
        from aot.space.weather_state import _effective_unit
        from aot.databases.models import DeviceMeasurements
        from aot.utils.inputs import (forecast_time_input_drivers, input_driver_of, model_input_drivers,
                                      service_input_drivers)
        skip = (set(forecast_time_input_drivers()) | set(model_input_drivers()) | set(service_input_drivers())
                | NOT_INSTALLED_DRIVERS)
        devs, kind = device_membership.weather_device_ids(site_id)
        if kind == 'bound':
            bound = device_membership.bound_weather_device_ids(site_id) or list(devs)
            inferred = self._inferred_ids(site_id)
        else:
            bound, inferred = [], list(devs or [])
        out: Dict[str, dict] = {}
        scopes = set()
        indoor: Dict[str, bool] = {}

        def reject(dev, driver, reason, keys=None):
            if rejected is None:
                return
            try:                                    # diagnostics only: must not abort the picker
                if keys is None:
                    keys = set()
                    for r in DeviceMeasurements.query.filter(DeviceMeasurements.device_id == dev).all():
                        meas, unit = _effective_unit(r)
                        k = classify_obs(meas, unit, r.name, device_membership.channel_medium(r))
                        if k:
                            keys.add(k)
                for k in sorted(keys):
                    got = rejected.setdefault(k, [])
                    if not any(x['device_id'] == dev for x in got):
                        got.append({'device_id': dev, 'driver': driver, 'reason': reason})
            except Exception:                       # noqa: BLE001
                logger.debug('[fc_cal] rejection reason not recorded: %s', dev, exc_info=True)

        def is_indoor(dev):
            if dev not in indoor:
                indoor[dev] = self._is_indoor(dev)
            return indoor[dev]

        for scope, ids in (('bound', bound), ('inferred', [d for d in inferred if d not in bound])):
            for dev in ids:
                driver = input_driver_of(dev)
                if driver in skip:
                    reject(dev, driver, 'not_a_sensor')
                    continue
                if scope == 'inferred' and is_indoor(dev):
                    reject(dev, driver, 'indoor')
                    continue
                rows = DeviceMeasurements.query.filter(DeviceMeasurements.device_id == dev).order_by(
                    DeviceMeasurements.id).all()
                for r in rows:
                    meas, unit = _effective_unit(r)
                    key = classify_obs(meas, unit, r.name, device_membership.channel_medium(r))
                    if key and (key not in out or qualifying is not None) \
                            and standardize(key, 1.0, unit, r.name, driver) is not None:
                        spec = self._spec(r, key, driver)         # 표준 단위로 못 바꾸는 채널(단위 없음 등)은 건너뛴다
                        if qualifying is not None:
                            qualifying.setdefault(key, []).append(spec)
                        if key not in out:
                            out[key] = spec
                            scopes.add(scope)
        for key, spec in self._twin_overrides(site_id).items():
            dev = spec['device_id']
            if spec['driver'] in skip or (dev not in bound and is_indoor(dev)):
                # a user pick keeps priority but cannot admit a non-qualifying input
                reject(dev, spec['driver'], 'not_a_sensor' if spec['driver'] in skip else 'indoor', {key})
                continue
            out[key] = spec
            if qualifying is not None:
                qualifying.setdefault(key, []).append(spec)
            scopes.add('bound' if dev in bound else 'twin')
        src = 'none' if not out else 'bound' if 'bound' in scopes else 'inferred' if 'inferred' in scopes else kind
        return out, src

    @staticmethod
    def _inferred_ids(site_id) -> List[str]:
        """In-site devices that look like weather stations — the inference branch of `weather_device_ids`, which that
        function skips as soon as anything is bound."""
        from aot.space import device_membership as dm
        from aot.databases.models import DeviceMeasurements
        inside = dm.device_ids_in_area(site_id)
        if not inside:
            return []
        rows = DeviceMeasurements.query.with_entities(DeviceMeasurements.device_id).filter(
            DeviceMeasurements.device_id.in_(list(inside)),
            DeviceMeasurements.measurement.in_(list(dm.WEATHER_MARKER_MEASUREMENTS))).all()
        return sorted({r[0] for r in rows if r[0]})

    @staticmethod
    def _is_indoor(device_id) -> bool:
        """Bound as a facility fitting, or placed inside a facility polygon. A child without a place of its own follows
        its parent device. Unknown because of an error counts as indoor: better no correction than a wrong one."""
        try:
            from aot.databases.models import GeoBinding, Input
            from aot.space import device_membership as dm
            base = str(device_id).split('::')[0]
            ids = [base]
            row = Input.query.filter_by(unique_id=base).first()
            if row is not None and row.parent_device_id:
                ids.append(row.parent_device_id)
            for b in GeoBinding.query.filter(GeoBinding.device_id.in_(ids), GeoBinding.valid_to.is_(None)).all():
                if b.spatial_kind in ('fitting', 'actuator'):
                    return True
                if b.spatial_kind == 'sensor_role' and not (b.role or '').startswith('outdoor'):
                    return True
            for uid in ids:
                pl = dm._locate_device(uid)
                if pl is None:
                    continue
                # `facility` as a source is a role binding (outdoor sensor / weather of a facility): anchored, not inside.
                return pl.source != 'facility' and any(r.kind in ('facility', 'bay') for r in pl.chain)
            return False
        except Exception:                                   # noqa: BLE001
            logger.warning('[fc_cal] indoor check failed, device excluded: %s', device_id, exc_info=True)
            return True

    @staticmethod
    def _spec(row, key, driver):
        from aot.space.weather_state import _effective_unit
        from aot.databases.models import Conversion
        from aot.utils.system_pi import return_measurement_info
        conv = Conversion.query.filter_by(unique_id=row.conversion_id).first() if row.conversion_id else None
        channel, unit, measurement = return_measurement_info(row, conv)
        _m, std_unit = _effective_unit(row)
        return {'key': key, 'device_id': row.device_id, 'channel': channel, 'unit': unit,
                'measure': measurement, 'std_unit': std_unit or unit, 'name': row.name or '', 'driver': driver}

    def _twin_overrides(self, site_id) -> Dict[str, dict]:
        """사용자가 트윈 설정에서 직접 고른 기온·비 채널은 상속을 덮어쓴다."""
        out: Dict[str, dict] = {}
        try:
            from aot.databases.models import DeviceMeasurements
            from aot.utils import twin_config as TC
            from aot.utils.inputs import input_driver_of
            _en, cfg = TC.read('site', site_id)
            for tkey, key in (('t_air', 'T'), ('rain', 'RAIN')):
                ser = (cfg.get('inputs') or {}).get(tkey)
                if not ser:
                    continue
                row = DeviceMeasurements.query.filter_by(device_id=ser['unique_id'], channel=ser['channel']).first()
                if row is not None:
                    out[key] = self._spec(row, key, input_driver_of(ser['unique_id']))
        except Exception:                                   # noqa: BLE001
            logger.debug('[fc_cal] 트윈 설정 관측 읽기 실패: %s', site_id, exc_info=True)
        return out

    # ── coverage report ───────────────────────────────────────────────────

    @staticmethod
    def device_name(device_id) -> Optional[str]:
        from aot.databases.models import Input
        row = Input.query.filter_by(unique_id=str(device_id).split('::')[0]).first()
        return row.name if row is not None else None

    @staticmethod
    def fc_channel_enabled(input_id, kind, var) -> Optional[bool]:
        """Whether the forecast input has a channel for `var` switched on. A daily input stores L0 only for enabled
        channel groups; an hourly input stores L0 regardless of channels. None = cannot tell (treated as enabled)."""
        if kind != 'd':
            return None
        from aot.databases.models import DeviceMeasurements
        from aot.utils.inputs import daily_forecast_drivers, input_driver_of
        md = daily_forecast_drivers().get(input_driver_of(input_id))
        if not md:
            return None
        want = {'TMAX': ('temperature', 'max'), 'TMIN': ('temperature', 'min'), 'RAIN': ('rain', 'sum')}[var]
        chans = {ch for ch, m in md.items() if (m.get('measurement'), m.get('daily_stat')) == want}
        if not chans:
            return None
        rows = DeviceMeasurements.query.filter(DeviceMeasurements.device_id == input_id,
                                               DeviceMeasurements.channel.in_(sorted(chans))).all()
        return any(r.is_enabled for r in rows) if rows else None

    # ── 값 ────────────────────────────────────────────────────────────────

    def fc_hourly(self, input_id, var, t0, t1) -> List[Tuple[float, int, float]]:
        from aot.utils import fc_store, influx
        rows = influx.read_layer_points(fc_store.M_HOURLY, input_id, {'var': var}, t0, t1)
        return [(ts, int(tags['lead_h']), v) for ts, v, tags in rows if tags.get('lead_h') is not None]

    def fc_daily(self, input_id, var, t0, t1) -> List[Tuple[float, int, float]]:
        from aot.utils import fc_store, influx
        rows = influx.read_layer_points(fc_store.M_DAILY, input_id, {'var': var}, t0, t1)
        return [(ts, int(tags['lead_d']), v) for ts, v, tags in rows if tags.get('lead_d') is not None]

    def _obs_series(self, spec, t0, t1, fn) -> Optional[Dict[float, float]]:
        """One aggregate of the channel per hour → {window end epoch: value}. None when the query itself failed."""
        from aot.utils import influx
        tables = influx.query_flux(spec['unit'], spec['device_id'], measure=spec.get('measure'),
                                   channel=spec['channel'], start_str=_iso(t0), end_str=_iso(t1),
                                   group_sec=3600, group_fn=fn)
        if tables is None:
            return None
        out: Dict[float, float] = {}
        for tb in tables:
            for rec in tb.records:
                if fn == 'count':
                    v = rec.get_value()
                else:
                    v = standardize(spec['key'], rec.get_value(), spec['std_unit'], spec.get('name', ''),
                                    spec.get('driver'))
                if v is not None:
                    out[rec.get_time().timestamp()] = float(v)
        return out

    def obs_hourly(self, spec, t0, t1, fn='mean') -> Dict[float, float]:
        """관측 채널의 시간 값 → {창 끝 정시 epoch: 표준 단위 값}. 창 = 직전 1시간. 기록이 없는 시간은 빠진다.

        Hours failing `valid_hours` (range, too few samples, flatline) are dropped, for every `fn`."""
        from aot.utils import measurement_freshness as mf
        means = self._obs_series(spec, t0, t1, 'mean')
        if not means:
            return {}
        counts = self._obs_series(spec, t0, t1, 'count')
        period, _max_age = mf.lookup(mf.freshness_by_device([spec['device_id']]), spec['device_id'])
        ok = valid_hours(spec['key'], means, counts, period)
        vals = means if fn == 'mean' else (self._obs_series(spec, t0, t1, fn) or {})
        lo, hi = VALID_RANGE[spec['key']]
        top = 100.0 if spec['key'] == 'RH' else hi
        return {t: min(v, top) for t, v in vals.items() if t in ok and lo <= v <= hi}

    def now_hourly(self, spec, t0, t1) -> Dict[float, float]:
        """Hourly means of the current-value input's channel, standard units. Range check only: a model value may
        legitimately repeat."""
        lo, hi = VALID_RANGE[spec['key']]
        top = 100.0 if spec['key'] == 'RH' else hi
        means = self._obs_series(spec, t0, t1, 'mean') or {}
        return {t: min(v, top) for t, v in means.items() if lo <= v <= hi}

    def obs_responding(self, spec, now) -> bool:
        """Whether the channel has a reading fresh enough. An unanswerable query counts as responding."""
        from aot.utils import influx
        from aot.utils import measurement_freshness as mf
        period, max_age = mf.lookup(mf.freshness_by_device([spec['device_id']]), spec['device_id'])
        age = mf.effective_max_age(None, period, max_age, floor=RESPONDING_FLOOR_S, factor=RESPONDING_FACTOR)
        tables = influx.query_flux(spec['unit'], spec['device_id'], measure=spec.get('measure'),
                                   channel=spec['channel'], start_str=_iso(now - age), end_str=_iso(now), limit=1)
        return tables is None or any(tb.records for tb in tables)
