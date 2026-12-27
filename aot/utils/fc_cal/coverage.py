# coding=utf-8
"""Coverage report: per (kind, variable) of a site, what can be learned now and, if nothing, why not.

`site_coverage` only reads through `io` (a `sources.InfluxSources` or a fake of the same shape) and writes nothing. It
uses the same picker (`io.site_info`), the same pairing and the same window as the calibration run. The daily run stores
the result in the site row (`runner.calibrate_site` -> `store.save_run`), so the site window never scans Influx;
`aot/scripts/fc_cal_run.py --coverage` computes it on demand and prints it.
"""
import logging
import time
from datetime import date
from typing import Dict, Iterable, List, Mapping, Optional, Tuple

from . import pairing, valid
from .common import (BANDS, DAY_S, HOUR_S, KIND_D, KIND_H, KIND_N, PICKER_VERSION, ST_CANDIDATE, ST_REVERTED, USED_STATES,
                     VALID_KINDS, VARS, Ctx, Params)
from .sources import OBS_KEY

logger = logging.getLogger('aot.fc_cal')

# `next` codes. `add_sensor` and `wait` carry an argument: 'add_sensor:RH', 'wait:6_days'.
N_ADD_FORECAST = 'add_forecast_source'
N_ENABLE_CHANNEL = 'enable_forecast_channel'
N_ADD_SENSOR = 'add_sensor:%s'
N_WAIT = 'wait:%d_days'
N_READY = 'ready'
N_ADOPTED = 'adopted'
N_NOT_BETTER = 'not_better'
N_COOLDOWN = 'cooldown'
N_SENSOR_SILENT = 'sensor_not_reporting'

#: Why a variable has no qualifying observation; the first one present among the rejected devices is reported.
NO_DEVICE = 'no_device'
_REJECT_ORDER = ('indoor', 'not_a_sensor')

Statuses = Mapping[Tuple[str, str, str], Tuple[str, Optional[str]]]     # (kind, var, band) -> (status, reason)


def statuses_of(entries: Iterable[dict]) -> Dict[Tuple[str, str, str], Tuple[str, Optional[str]]]:
    return {(e['kind'], e['var'], e['band']): (e['status'], e.get('reason')) for e in entries}


def next_step(kind, var, has_input, channel_enabled, has_sensor, has_readings,
              bands: Mapping[str, Tuple[str, Optional[str]]], overlap_days, p: Params) -> str:
    """The one thing that stands between this variable and a correction, most basic first."""
    if not has_input:
        return N_ADD_FORECAST
    if channel_enabled is False:
        return N_ENABLE_CHANNEL
    if not has_sensor:
        return N_ADD_SENSOR % OBS_KEY[var]
    if any(st in USED_STATES for st, _reason in bands.values()):
        return N_ADOPTED
    if not has_readings:
        return N_SENSOR_SILENT
    reasons = {reason for st, reason in bands.values() if st in (ST_CANDIDATE, ST_REVERTED)}
    if reasons & {'not_better', 'recent_worse'} and overlap_days >= p.min_days:
        return N_NOT_BETTER
    if 'obs_not_responding' in reasons:
        return N_SENSOR_SILENT
    if 'cooldown' in reasons:
        return N_COOLDOWN
    # The walk-forward scores nothing until `train_min_days` have passed, and adoption needs `min_days` scored days.
    need = valid.MIN_OVERLAP_DAYS if kind in VALID_KINDS else p.train_min_days + p.min_days
    if overlap_days < need:
        return N_WAIT % (need - overlap_days)
    return N_READY


def _valid_variable(io, info, ctx, kind, var, now, p, statuses) -> dict:
    """One variable of a valid-time kind: the same facts, counted in valid days."""
    t0 = now - max(p.window_days, valid.WINDOW_DAYS) * DAY_S
    src = info['valid'][kind]
    spec = valid.obs_spec(src, kind, var, info['obs'])
    out = {'kind': kind, 'var': var, 'forecast': False, 'l0_first': None, 'l0_last': None, 'l0_days': 0,
           'obs': {'reason': 'no_probe', 'rejected': []} if spec is None and kind == valid.KIND_S
           else _observation(io, info, OBS_KEY[var]) if spec is None
           else _observation(io, {'obs': {var: spec}}, var),
           'obs_days': 0, 'overlap_days': 0, 'target_hours': 0,
           'bands': {b: statuses[(kind, var, b)][0] for b in BANDS[kind] if (kind, var, b) in statuses}}
    raw = valid.raw_days(kind, io.valid_points(src['input'], var, src['src'], t0, now + DAY_S), ctx)
    out['forecast'] = bool(raw)
    if raw:
        out.update(l0_first=date.fromordinal(min(raw) + valid._EPOCH_ORDINAL).isoformat(),
                   l0_last=date.fromordinal(max(raw) + valid._EPOCH_ORDINAL).isoformat(), l0_days=len(raw))
    obs = {}
    if spec is not None:
        obs = valid.obs_days(kind, var, io.obs_hourly(spec, t0 - DAY_S, now + HOUR_S, 'mean'), ctx, src.get('lon'), now)
        out['obs_days'] = len(obs)
        out['overlap_days'] = len(valid.pairs_of(raw, obs))
    out['next'] = next_step(kind, var, True, None, spec is not None, bool(obs),
                            {b: statuses[(kind, var, b)] for b in out['bands']}, out['overlap_days'], p)
    return out


def _observation(io, info, key) -> dict:
    spec = info['obs'].get(key)
    if spec is not None:
        name = getattr(io, 'device_name', lambda d: None)(spec['device_id'])
        return {'driver': spec.get('driver'), 'device': name or spec['device_id'], 'channel': spec['channel']}
    rejected = (info.get('obs_rejected') or {}).get(key) or []
    reasons = {r['reason'] for r in rejected}
    reason = next((r for r in _REJECT_ORDER if r in reasons), NO_DEVICE)
    name_of = getattr(io, 'device_name', lambda d: None)
    return {'reason': reason, 'rejected': [{'driver': r.get('driver'), 'device': name_of(r['device_id']) or r['device_id'],
                                            'reason': r['reason']} for r in rejected]}


def _variable(io, info, ctx, kind, var, now, p, statuses, obs_cache) -> dict:
    t0 = now - p.window_days * DAY_S
    cur = info.get('now') or {}
    inp = cur.get('input') if kind == KIND_N else info['hourly_input'] if kind == KIND_H else info['daily_input']
    out = {'kind': kind, 'var': var, 'forecast': False, 'l0_first': None, 'l0_last': None, 'l0_days': 0,
           'obs': _observation(io, info, OBS_KEY[var]), 'obs_days': 0, 'overlap_days': 0, 'target_hours': 0,
           'bands': {b: statuses[(kind, var, b)][0] for b in BANDS[kind] if (kind, var, b) in statuses}}
    enabled = None
    has_readings = False
    fc_rows: List = []
    if kind == KIND_N:
        # the "forecast" of this kind is the recorded history of the current-value input
        spec_fc = (cur.get('channels') or {}).get(var)
        out['forecast'] = spec_fc is not None
        if spec_fc is not None:
            fc_rows = [(t, 0, v) for t, v in io.now_hourly(spec_fc, t0, now + HOUR_S).items()]
    elif inp:
        enabled = getattr(io, 'fc_channel_enabled', lambda *a: None)(inp, kind, var)
        out['forecast'] = enabled is not False
        fc_rows = (io.fc_hourly if kind == KIND_H else io.fc_daily)(inp, var, t0, now)
    day_of = (lambda t: ctx.day_of(t)[0]) if kind == KIND_D else (lambda t: ctx.local(t)[0])
    l0_days = {day_of(t) for t, _lead, _v in fc_rows if t <= now}
    if l0_days:
        out.update(l0_first=date.fromordinal(min(l0_days)).isoformat(), l0_last=date.fromordinal(max(l0_days)).isoformat(),
                   l0_days=len(l0_days))
    spec = info['obs'].get(OBS_KEY[var])
    if spec is not None:
        key = OBS_KEY[var]
        if key not in obs_cache:                        # one read per channel, shared by the hourly and daily kinds
            obs_cache[key] = io.obs_hourly(spec, t0 - DAY_S, now + HOUR_S, 'mean')
        hourly = obs_cache[key]
        has_readings = any(t0 < t <= now for t in hourly)
        if kind == KIND_D:
            obs = pairing.daily_from_hourly(hourly, sum, ctx)
            out['obs_days'] = len(obs)
            pairs = pairing.daily_pairs(var, fc_rows, obs)
        else:
            out['obs_days'] = len({ctx.local_end(t)[0] for t in hourly if t0 < t <= now})
            pairs = pairing.now_pairs(var, {t: v for t, _l, v in fc_rows}, hourly) if kind == KIND_N \
                else pairing.hourly_pairs(var, fc_rows, hourly)
        # Distinct target times: the same hour forecast at several leads is one observation.
        targets = {pr.t for pr in pairs if pr.t <= now}
        out['overlap_days'] = len({day_of(t) for t in targets})
        out['target_hours'] = len(targets) if kind != KIND_D else 0
    out['next'] = next_step(kind, var, bool(inp), enabled, spec is not None, has_readings,
                            {b: statuses[(kind, var, b)] for b in out['bands']}, out['overlap_days'], p)
    return out


def site_coverage(site_id, io, now, params: Optional[Params] = None, statuses: Optional[Statuses] = None,
                  info: Optional[dict] = None) -> dict:
    """-> {'picker', 'at', 'window_days', 'items': [one dict per (kind, var)]}.

    `statuses` are the per-band results of the last (or current) calibration run; without them `next` is decided from the
    data alone. A variable whose reads fail or exceed the time budget is left out of `items`."""
    p = params or Params()
    info = info or io.site_info(site_id)
    ctx = Ctx(info['tz'], info['lat'], info['lon'])
    items = []
    obs_cache: Dict[str, Mapping[float, float]] = {}
    deadline = time.monotonic() + p.time_budget_s
    valid_kinds = tuple(k for k in VALID_KINDS if (info.get('valid') or {}).get(k))
    for kind in (KIND_H, KIND_D) + ((KIND_N,) if info.get('now') else ()) + valid_kinds:
        for var in VARS[kind]:
            if time.monotonic() > deadline:
                logger.warning('[fc_cal] coverage time budget exceeded: %s at %s/%s', site_id, kind, var)
                break
            try:
                items.append(_valid_variable(io, info, ctx, kind, var, now, p, statuses or {}) if kind in VALID_KINDS
                             else _variable(io, info, ctx, kind, var, now, p, statuses or {}, obs_cache))
            except Exception:                           # noqa: BLE001 — one variable must not hide the others
                logger.warning('[fc_cal] coverage failed: %s %s/%s', site_id, kind, var, exc_info=True)
    return {'picker': PICKER_VERSION, 'at': now, 'window_days': p.window_days, 'items': items}


def format_table(name, cov: dict) -> str:
    """Plain-text table for the CLI."""
    head = ('var', 'L0 days', 'L0 range', 'observation', 'obs d', 'overlap d', 'hours', 'bands', 'next')
    rows = [head]
    for it in cov['items']:
        ob = it['obs']
        if ob.get('reason'):
            seen = ', '.join('%s [%s] %s' % (r['device'], r['driver'], r['reason']) for r in ob.get('rejected') or [])
            obs = '- %s%s' % (ob['reason'], ' (%s)' % seen if seen else '')
        else:
            obs = '%s [%s] CH%s' % (ob['device'], ob['driver'], ob['channel'])
        rows.append(('%s/%s' % (it['kind'], it['var']), str(it['l0_days']),
                     '%s..%s' % (it['l0_first'], it['l0_last']) if it['l0_first'] else '-', obs, str(it['obs_days']),
                     str(it['overlap_days']), str(it['target_hours']) if it['kind'] != KIND_D else '-',
                     ' '.join('%s:%s' % kv for kv in it['bands'].items()) or '-', it['next']))
    widths = [max(len(r[i]) for r in rows) for i in range(len(head))]
    lines = ['%s  (window %s d)' % (name, cov['window_days'])]
    lines += ['  '.join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in rows]
    return '\n'.join(lines)
