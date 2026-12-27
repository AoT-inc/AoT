# coding=utf-8
"""대지 하나의 보정 점검 — 읽기 → 짝짓기 → 맞춤 → 전진 검증 → 채택/되돌림 → 저장·성적·알림 (설계 §4).

`calibrate_site` 한 번이 (종류, 변수, 리드대) 전부를 새로 점검한다. 변수 하나(IO + 검증)마다 시간 제한(`Params.time_budget_s`)을 걸어,
넘으면 그 변수는 건너뛰고 **이전 상태를 그대로 둔다**(`deferred`, 다음 점검에서 다시). 한 대지씩만 돈다(호출하는 쪽 `job` 이 보장).

읽기는 `Sources`(기본 `InfluxSources`), 쓰기는 `store` 를 거친다. 시험은 둘을 바꿔 끼운다.
"""
import logging
import time
from typing import List, Optional

from . import coverage, pairing, store, valid
from .common import (BANDS, DAY_S, HOUR_S, KIND_H, Ctx, Pair, Params, PICKER_VERSION, ST_ADOPTED, ST_CANDIDATE, ST_DEFERRED,
                     ST_FEW, ST_NO_FC, ST_NO_OBS, ST_OFF, ST_REVERTED, USED_STATES, VALID_KINDS, VARS, KIND_D, KIND_N, current_picker,
                     usable)
from .methods import method_for
from .sources import OBS_KEY
from .validate import Timeout, decide, forward_validate, seed_of, summarize

logger = logging.getLogger('aot.fc_cal')


def _clean(x):
    """JSON 에 못 쓰는 값(NaN·inf)을 None 으로 — 지표 사전·요약을 안전하게."""
    if isinstance(x, float):
        return None if x != x or x in (float('inf'), float('-inf')) else round(x, 6)
    if isinstance(x, dict):
        return {k: _clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_clean(v) for v in x]
    return x


def _entry(kind, var, band, status, reason, **kw):
    e = {'kind': kind, 'var': var, 'band': band, 'status': status, 'reason': reason, 'method': None,
         'coef': None, 'meta': {}, 'window_start': None, 'window_end': None}
    e.update(kw)
    e['meta'] = dict(e['meta'], picker=PICKER_VERSION)
    return e


def _all_bands(kind, var, status, reason, **meta):
    return [_entry(kind, var, b, status, reason, meta=dict(meta)) for b in BANDS[kind]]


def _obs_label(spec):
    return '%s CH%s' % (spec['device_id'], spec['channel'])


def _input_of(info, kind):
    if kind == KIND_N:
        return (info.get('now') or {}).get('input')
    if kind in VALID_KINDS:
        return ((info.get('valid') or {}).get(kind) or {}).get('input')
    return info['hourly_input'] if kind == KIND_H else info['daily_input']


def _spec_of(info, kind, var):
    if kind in VALID_KINDS:
        return valid.obs_spec((info.get('valid') or {}).get(kind) or {}, kind, var, info['obs'])
    return info['obs'].get(OBS_KEY[var])


def _build_pairs(io, info, ctx, kind, var, now, p):
    """→ (쌍 목록, 중단 이유). 이유가 있으면 쌍은 비어 있다."""
    t0 = now - p.window_days * DAY_S
    spec = _spec_of(info, kind, var)
    inp = _input_of(info, kind)
    if kind in VALID_KINDS:
        src = info['valid'][kind]
        t0 = now - max(p.window_days, valid.WINDOW_DAYS) * DAY_S
        raw = valid.raw_days(kind, io.valid_points(inp, var, src['src'], t0, now + DAY_S), ctx)
        if not raw:
            return [], (ST_NO_FC, 'no_valid_data')
        hourly = io.obs_hourly(spec, t0 - DAY_S, now + HOUR_S, 'mean')
        obs = valid.obs_days(kind, var, hourly, ctx, src.get('lon'), now)
        if not obs:
            return [], (ST_NO_OBS, 'no_obs_data')
        pairs = valid.pairs_of(raw, obs)
    elif kind == KIND_N:
        chans = info['now']['channels']
        fc = io.now_hourly(chans[var], t0, now + HOUR_S) if var in chans else {}
        if not fc:
            return [], (ST_NO_FC, 'no_l0')
        obs = io.obs_hourly(spec, t0 - HOUR_S, now + HOUR_S, 'mean')
        if not obs:
            return [], (ST_NO_OBS, 'no_obs_data')
        fc_t = obs_t = None
        if var == 'RH':
            fc_t = io.now_hourly(chans['T'], t0, now + HOUR_S) if 'T' in chans else {}
            tspec = info['obs'].get('T')
            obs_t = io.obs_hourly(tspec, t0 - HOUR_S, now + HOUR_S, 'mean') if tspec else {}
        pairs = pairing.now_pairs(var, fc, obs, fc_t, obs_t)
    elif kind == KIND_H:
        fc_rows = io.fc_hourly(inp, var, t0, now)
        if not fc_rows:
            return [], (ST_NO_FC, 'no_l0')
        obs = io.obs_hourly(spec, t0 - HOUR_S, now + HOUR_S, 'mean')
        if not obs:
            return [], (ST_NO_OBS, 'no_obs_data')
        aux_fc = obs_aux = None
        if var == 'RH':
            aux_fc = {(t, lead): v for t, lead, v in io.fc_hourly(inp, 'T', t0, now)}
            tspec = info['obs'].get('T')
            obs_aux = io.obs_hourly(tspec, t0 - HOUR_S, now + HOUR_S, 'mean') if tspec else {}
        elif var == 'RAIN':
            aux_fc = {(t, lead): v / 100.0 for t, lead, v in io.fc_hourly(inp, 'POP', t0, now)}
        pairs = pairing.hourly_pairs(var, fc_rows, obs, aux_fc, obs_aux)
    else:
        fc_rows = io.fc_daily(inp, var, t0, now)
        if not fc_rows:
            return [], (ST_NO_FC, 'no_l0')
        fn_obs, fn_day = ('max', max) if var == 'TMAX' else ('min', min) if var == 'TMIN' else ('mean', sum)
        hourly = io.obs_hourly(spec, t0 - DAY_S, now + HOUR_S, fn_obs)
        obs = pairing.daily_from_hourly(hourly, fn_day, ctx)
        if not obs:
            return [], (ST_NO_OBS, 'no_obs_data')
        aux_fc = None
        if var == 'RAIN':
            aux_fc = {(t, lead): v / 100.0 for t, lead, v in io.fc_daily(inp, 'POP', t0, now)}
        pairs = pairing.daily_pairs(var, fc_rows, obs, aux_fc)
    pairs = [pr for pr in pairs if pr.t <= now]
    if not pairs:
        return [], (ST_FEW, 'no_pairs')
    return pairs, None


def _check_budget(deadline):
    """The reads (samples, freshness, RH's temperature series) count against the variable's time budget too."""
    if time.monotonic() > deadline:
        raise Timeout()


def _calibrate_var(io, info, ctx, kind, var, now, p, mode, prev, site_id, t_state):
    if mode == 'off':
        return _all_bands(kind, var, ST_OFF, 'mode_off')
    inp = _input_of(info, kind)
    if not inp:
        return _all_bands(kind, var, ST_NO_FC, 'no_input')
    spec = _spec_of(info, kind, var)
    if spec is None:
        return _all_bands(kind, var, ST_NO_OBS, 'no_channel')
    deadline = time.monotonic() + p.time_budget_s
    pairs, stop = _build_pairs(io, info, ctx, kind, var, now, p)
    _check_budget(deadline)
    if stop:
        return _all_bands(kind, var, stop[0], stop[1], obs=_obs_label(spec))
    by_band = pairing.split_bands(kind, pairs)
    method = method_for(kind, var)
    if var == 'T' and kind in (KIND_H, KIND_N):
        t_state['pairs'] = by_band
    responding = getattr(io, 'obs_responding', None)
    responding = True if responding is None else bool(responding(spec, now))
    _check_budget(deadline)
    out = []
    for band in BANDS[kind]:
        bp = by_band.get(band) or []
        if not bp:
            out.append(_entry(kind, var, band, ST_FEW, 'no_pairs', meta={'obs': _obs_label(spec)}))
            continue
        prev_e = prev.get((kind, var, band)) or {}
        prev_status = prev_e.get('status')
        prev_used = usable(prev_e) and bool(prev_e.get('coef'))
        model = method.fit(bp, now, p, ctx)
        t_pairs = None
        if var == 'RH' and kind in (KIND_H, KIND_N) and band in t_state.get('used', ()):
            # Validate humidity the way it is applied: on top of the corrected temperature. Whether T is in use is
            # today's state, also for past days of the walk-forward — an accepted approximation.
            t_pairs = (t_state.get('pairs') or {}).get(band)
            if not t_pairs:         # temperature timed out or failed this run: the RH pairs carry both temperatures
                t_pairs = [Pair(pr.t, pr.lead, pr.aux[0], pr.aux[1], None) for pr in bp
                           if pr.aux and None not in pr.aux]
        vres = forward_validate(method, bp, now, p, ctx, deadline, t_pairs=t_pairs)
        summ = summarize(vres, kind, var, p, seed_of(site_id, kind, var, band))
        status, reason = decide(summ, prev_status, prev_e.get('meta'), now, p, kind, mode,
                                has_model=model is not None or prev_used)
        if kind in VALID_KINDS and len(bp) < valid.MIN_OVERLAP_DAYS:
            status, reason = ST_FEW, 'valid_days'       # whatever was decided, also 'always on'
        if status == ST_ADOPTED and not prev_used and not responding:
            status, reason = ST_CANDIDATE, 'obs_not_responding'
        if model is None and prev_used:
            model = prev_e['coef']                      # 관측이 잠시 끊겨도 쓰던 계수는 그대로 쓴다
        meta = _clean({'metrics': summ['metrics'], 'ci_lo': summ['ci_lo'], 'ci_hi': summ['ci_hi'],
                       'days': summ['days'], 'n': summ['n'], 'recent': summ['recent'],
                       'obs': _obs_label(spec), 'obs_source': info.get('obs_source'),
                       'reduced': p.reduced_mode})
        if kind == KIND_N or kind in VALID_KINDS:
            meta['input'] = inp                         # coefficients belong to this input (and `obs`: to this sensor)
        if status == ST_REVERTED:
            meta['reverted_at'] = (prev_e.get('meta') or {}).get('reverted_at') \
                if prev_status == ST_REVERTED else now
        out.append(_entry(kind, var, band, status, reason, method=method.name, coef=model, meta=meta,
                          window_start=min(pr.t for pr in bp), window_end=max(pr.t for pr in bp)))
    return out


def _coverage(io, info, site_id, now, p, mode, entries, row, timed_out):
    """Coverage report for the site window, computed with this run so opening the window reads no Influx. On failure, or
    when the run already ran out of time (the report re-reads the same data), the previous report stays."""
    if mode == 'off':
        return None
    if not timed_out:
        try:
            cov = coverage.site_coverage(site_id, io, now, params=p, statuses=coverage.statuses_of(entries), info=info)
            if cov['items']:
                return cov
        except Exception:                                   # noqa: BLE001 — a report must not fail the calibration
            logger.warning('[fc_cal] coverage report failed: %s', site_id, exc_info=True)
    return (row.result_dict() if row is not None else {}).get('coverage')


def _deferred(kind, var, prev):
    """시간 제한을 넘긴 변수 — 이전 상태를 그대로 옮기고, 이전이 없으면 `deferred`."""
    out = []
    for band in BANDS[kind]:
        e = prev.get((kind, var, band))
        if e:
            out.append(_entry(kind, var, band, e['status'], e['reason'], method=e.get('method'), coef=e.get('coef'),
                              meta=dict(e.get('meta') or {}, deferred=True),
                              window_start=e.get('window_start'), window_end=e.get('window_end')))
        else:
            out.append(_entry(kind, var, band, ST_DEFERRED, 'time_budget', meta={'deferred': True}))
    return out


def _events(prev, entries, info):
    evs = []
    for e in entries:
        key = (e['kind'], e['var'], e['band'])
        was = prev.get(key)
        was_used = usable(was) and bool(was.get('coef'))
        now_used = usable(e) and bool(e.get('coef'))
        if was_used == now_used:
            continue
        meta = e.get('meta') or {}
        detail = {'reason': e.get('reason'), 'metrics': meta.get('metrics'), 'ci_lo': meta.get('ci_lo'),
                  'days': meta.get('days'), 'recent': meta.get('recent'), 'obs': meta.get('obs'),
                  'before_status': was['status'] if was else None, 'after_status': e['status']}
        evs.append({'event': 'adopted' if now_used else 'reverted', 'kind': e['kind'], 'var': e['var'],
                    'band': e['band'], 'detail': detail})
    return evs


def _retired_events(stored, entries):
    """One revert per variable whose correction was learned with an older ground-truth picker and is not replaced now.

    Without it the history on the site window would end on "now adjusted" while the original value is in use."""
    used_now = {(e['kind'], e['var']) for e in entries if usable(e) and e.get('coef')}
    evs = {}
    for (kind, var, band), e in stored.items():
        if current_picker(e) or e.get('status') not in USED_STATES or not e.get('coef'):
            continue
        if (kind, var) in used_now or (kind, var) in evs:
            continue
        evs[(kind, var)] = {'event': 'reverted', 'kind': kind, 'var': var, 'band': band,
                            'detail': {'reason': 'sensor_basis', 'before_status': e['status']}}
    return list(evs.values())


# @manual geo/map-widget#site-forecast-calibration
def calibrate_site(site_id, io, now=None, params: Optional[Params] = None, mode=None, writer=None, email=True,
                   dry=False):
    """한 대지의 보정을 점검하고 저장한다 → 요약 사전. 호출자가 DB 세션을 감싼다(앱 컨텍스트).

    `dry` 면 계산·판정만 하고 **아무것도 쓰지 않는다**(판·성적·알림·점검 기록 없음) — 개발서버에서 이력이 얼마나 쌓였나
    볼 때 쓴다(`aot/scripts/fc_cal_run.py --dry`)."""
    from aot.aot_flask.extensions import db
    now = time.time() if now is None else float(now)
    p = params or Params()
    info = io.site_info(site_id)
    mode = mode or store.site_mode(site_id)
    stored = store.active_entries(site_id)
    # Entries from another ground-truth picker do not exist for this run: no "kept", no cooldown, and no revert event
    # or e-mail when they go away. Their rev is replaced below.
    prev = {k: e for k, e in stored.items() if current_picker(e)}
    migrating = len(prev) != len(stored)
    # Coefficients of the now kind belong to one current-value input. If that input is gone or replaced they are not
    # carried over, and the revision is rewritten without them.
    now_input = _input_of(info, KIND_N)
    now_gone = [k for k, e in prev.items() if k[0] == KIND_N
                and (not now_input or (e.get('meta') or {}).get('input', now_input) != now_input)]

    def valid_gone(key, e):
        # Valid-time coefficients belong to one input and one sensor channel; a soil fit means nothing on another probe.
        kind, var, _band = key
        meta = e.get('meta') or {}
        inp, spec = _input_of(info, kind), _spec_of(info, kind, var)
        return not inp or spec is None or meta.get('input', inp) != inp or meta.get('obs', _obs_label(spec)) != _obs_label(spec)

    now_gone += [k for k, e in prev.items() if k[0] in VALID_KINDS and valid_gone(k, e)]
    dropped = [prev.pop(k) for k in now_gone]               # pop all of them before any() can short-circuit
    now_dropped = any(usable(e) for e in dropped)
    valid_kinds = tuple(k for k in VALID_KINDS if _input_of(info, k))
    kinds = (KIND_H, KIND_D) + ((KIND_N,) if now_input else ()) + valid_kinds

    def t_state_of(kind):
        # Temperature bands in use; replaced by this run's result unless temperature times out or fails.
        return {'used': {b for (k, v, b), e in prev.items() if (k, v) == (kind, 'T') and usable(e) and e.get('coef')}}

    t_states = {k: t_state_of(k) for k in kinds}
    ctx = Ctx(info['tz'], info['lat'], info['lon'])
    entries: List[dict] = []
    timed_out = []
    scored = set()                                          # now variables whose check finished in this run
    scored_valid = set()                                    # the same for the valid-time kinds, as 'kind/var'
    for kind in kinds:
        t_state = t_states[kind]
        for var in VARS[kind]:
            try:
                got = _calibrate_var(io, info, ctx, kind, var, now, p, mode, prev, site_id, t_state)
                entries += got
                if kind == KIND_N and any(e['status'] not in (ST_NO_OBS, ST_NO_FC, ST_OFF) for e in got):
                    scored.add(var)                         # a variable without data has not had its first run
                if kind in VALID_KINDS and any(e['status'] not in (ST_NO_OBS, ST_NO_FC, ST_OFF) for e in got):
                    scored_valid.add('%s/%s' % (kind, var))
                if var == 'T':
                    t_state['used'] = {e['band'] for e in got if usable(e) and e.get('coef')}
            except Timeout:
                timed_out.append('%s/%s' % (kind, var))
                entries += _deferred(kind, var, prev)
            except Exception:                           # noqa: BLE001 — 한 변수의 오류가 나머지를 막지 않는다
                logger.exception('[fc_cal] 점검 실패 %s %s/%s', site_id, kind, var)
                entries += _deferred(kind, var, prev)
    row = store.site_row(site_id, create=not dry)
    rev = row.active_rev if row is not None else 0
    events = []
    # Per variable: one that timed out or failed so far has not had its first run yet.
    now_checked = set((row.result_dict().get('now_checked') if row is not None else None) or ())
    valid_checked = set((row.result_dict().get('valid_checked') if row is not None else None) or ())

    def first_run(ev):
        if ev['kind'] in VALID_KINDS:
            return '%s/%s' % (ev['kind'], ev['var']) not in valid_checked
        return ev['kind'] == KIND_N and ev['var'] not in now_checked
    if store.changed_effect(prev, entries) or migrating or now_dropped:
        events = _events(prev, entries, info)
        if migrating:
            events += _retired_events(stored, entries)
        if not dry:
            rev = store.write_rev(site_id, entries, now)
            # The first run after a picker change re-decides everything at once, and the first run that scores a new kind
            # (now, valid-time) can adopt all of it from existing history: record those events, mail nobody.
            quiet = [ev for ev in events if migrating or first_run(ev)]
            loud = [ev for ev in events if ev not in quiet]
            for evs, mail in ((loud, email), (quiet, False)):
                if evs:
                    store.add_events(site_id, info.get('name'), rev, evs, now, email=mail)
    if not dry:
        store.write_scores(site_id, entries, rev, now, writer=writer)
    summary = {'site': site_id, 'at': now, 'rev': rev, 'mode': mode, 'obs_source': info.get('obs_source'), 'timed_out': timed_out,
               'reduced': p.reduced_mode,
               'items': [{'kind': e['kind'], 'var': e['var'], 'band': e['band'], 'status': e['status'],
                          'reason': e.get('reason'),
                          'skill': ((e.get('meta') or {}).get('metrics') or {}).get('skill'),
                          'n': ((e.get('meta') or {}).get('metrics') or {}).get('n')} for e in entries]}
    if not dry:
        done = now_checked | (scored if mode != 'off' else set())
        if done:
            summary['now_checked'] = sorted(done)
        done_valid = valid_checked | (scored_valid if mode != 'off' else set())
        if done_valid:
            summary['valid_checked'] = sorted(done_valid)
        cov = _coverage(io, info, site_id, now, p, mode, entries, row, timed_out)
        if cov:
            summary['coverage'] = cov
        store.save_run(site_id, now, _clean(summary))
        db.session.commit()
    summary['dry'] = dry
    summary['events'] = [(ev['event'], ev['kind'], ev['var'], ev['band']) for ev in events]
    return summary
