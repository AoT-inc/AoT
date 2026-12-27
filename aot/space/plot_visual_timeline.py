# coding=utf-8
"""Crop 3D on a chosen date: one size schedule per plot, fetched once.

The browser interpolates a date from the schedule, so moving the slider costs
the server nothing. Stage resolution (which can read Influx for GDD plots) runs
at most once per plot and request.

This module only READS stage resolution. The drawing needs answers that other
callers of `plot_context` must not get (a past date before the stage anchor, a
future date past an unconfirmed gate), so those rules live here and
`plot_context` is left as it is:

- Days up to the reference day (today, or the last day of an ended plot) follow
  the recorded/derived stage starts, and the reference day itself equals what
  the today-only drawing shows.
- Days after it are an estimate from planned stage lengths. An unconfirmed
  stage gate does not freeze them: the next stage is assumed to start tomorrow.

Schedule of one plot: `segs` = [{from, to, f0, f1, h0, h1, w0, w1, basis}],
`from` inclusive, `to` exclusive. On day d inside a segment
f = f0 + (f1 - f0) * (d - from + 1) / (to - from) and the size is
h0 + (h1 - h0) * smoothstep(f), the same curve `plot_visual` uses. Before the
first segment the plot has that segment's start size; in a gap or after the
last one it keeps the previous segment's end size.
"""
import logging
import math
from datetime import timedelta

from aot.space import plot_context as pc
from aot.space import plot_visual as pv
from aot.utils.timekit import today_at

logger = logging.getLogger(__name__)

# Plots that ended longer ago than this are not sent; also caps the slider.
HISTORY_DAYS = 730
FUTURE_DAYS = 730
_ONE = timedelta(days=1)


def _gdd_rate(gdd):
    """Mean daily gain over the last two weeks of the series, or None."""
    gains = [g for _day, g in (gdd.get('series') or [])[-14:]]
    rate = sum(gains) / len(gains) if gains else 0
    return rate if rate > 0 else None


def _length(bound, stage_def, rate):
    """Planned length of a stage in days, or None (open / uncountable)."""
    days = bound.get('days') if bound else None
    if bound and bound.get('starts_on') and bound.get('ends_on'):
        n = (bound['ends_on'] - bound['starts_on']).days + 1
        if n > 0:
            return n
    if days:
        return days
    try:
        gdd = float(stage_def.get('gdd'))
    except (TypeError, ValueError):
        return None
    if rate and gdd > 0 and math.isfinite(gdd):
        return min(FUTURE_DAYS, int(math.ceil(gdd / rate)))
    return None


def spans_for(plot, brief, program_row, today, anchors=None, events=None):
    """[(from, to_exclusive, stage_index, f0, f1)] for one plot, oldest first."""
    sched = pc.stage_schedule(plot, program=brief, on=today, anchors=anchors,
                              programs={brief['unique_id']: program_row})
    if sched is None:
        return []
    full = pc.effective_stages(plot, program_row)
    n = len(full)
    base = sched['base_index']
    run = sched['run']

    bounds = {b['index']: b for b in
              pc._past_boundaries(plot, sched, events=events) + sched['boundaries']}
    starts = {i: b['starts_on'] for i, b in bounds.items()}

    started = plot.started_on
    ended = plot.ended_on if plot.ended_on and plot.ended_on <= today else None
    ref = max(started, ended - _ONE) if ended else today
    planned_only = started > today

    spans = []

    def add(a, b, index, f0, f1):
        if a is not None and b is not None and b > a:
            spans.append((a, b, index, f0, f1))

    rate = None
    if planned_only:
        k, cursor = 1, started
    else:
        gdd_cache = {}
        at = dict(sched, ref=ref, not_started=False)
        stage = pc.stage_of(plot, program=brief, sched=at, gdd_cache=gdd_cache)
        if not stage or stage.get('state') not in ('running', 'past_end'):
            return []
        gdd = next(iter(gdd_cache.values()), None)
        if gdd and gdd.get('usable'):
            rate = _gdd_rate(gdd)
            threshold = 0.0
            for j, st in enumerate(run):
                if j > 0:
                    crossed = pc._as_date(pc._gdd_crossed_on(gdd, threshold))
                    if crossed is not None:
                        starts[base + j + 1] = crossed
                try:
                    threshold += float(st.get('gdd'))
                except (TypeError, ValueError):
                    break

        k = min(n, max(1, int(stage.get('index') or n)))
        k_start = min(starts.get(k) or (started if k == 1 else ref), ref)
        k_start = max(k_start, started)

        # Stages already left behind.
        for i in range(1, k):
            a = starts.get(i) or (started if i == 1 else None)
            later = [starts[j] for j in range(i + 1, k) if starts.get(j)]
            b = min(later + [k_start])
            if a is not None:
                add(max(a, started), b, i, 0.0, 1.0)

        planned_len = _length(bounds.get(k), full[k - 1], rate)
        if stage['state'] == 'past_end':
            add(k_start, k_start + timedelta(days=planned_len or 1), n, 0.0, 1.0)
            return spans
        f_now = pv.stage_fraction(stage)
        held = bool(stage.get('pending'))
        open_stage = stage.get('days_left') is None and stage.get('gdd_left') is None
        if held:
            b = bounds.get(k) or {}
            done_on = min(b.get('ends_on') or ref, ref)
            add(k_start, max(done_on, k_start) + _ONE, k, 0.0, 1.0)
            cursor = ref + _ONE
        elif open_stage:
            add(k_start, ref + _ONE, k, f_now, f_now)
            cursor = None
        else:
            add(k_start, ref + _ONE, k, 0.0, f_now)
            if stage.get('source') == 'gdd':
                left = stage.get('gdd_left') or 0
                if planned_len:
                    remain = int(round(planned_len * (1 - f_now)))
                elif rate:
                    remain = int(math.ceil(left / rate))
                else:
                    remain = None
            else:
                remain = max(0, int(stage.get('days_left') or 0))
            if remain is None or ended:
                cursor = None       # no basis for a date: hold today's size
            else:
                remain = min(remain, FUTURE_DAYS)
                add(ref + _ONE, ref + _ONE + timedelta(days=remain), k, f_now, 1.0)
                cursor = ref + _ONE + timedelta(days=remain)
        k += 1

    if ended or cursor is None:
        return spans
    for i in range(k, n + 1):
        length = _length(bounds.get(i), full[i - 1], rate)
        if not length:
            add(cursor, cursor + _ONE, i, 1.0, 1.0)   # open stage: its end size
            break
        add(cursor, cursor + timedelta(days=length), i, 0.0, 1.0)
        cursor += timedelta(days=length)
    return spans


def segments(spans, stages, form):
    out = []
    mh, mw, sh, sw = pv.FORMS[form]
    for a, b, index, f0, f1 in spans:
        h0, _max_h, prog = pv._dimension(stages, index, 0.0, 'height_cm', mh, sh)
        h1 = pv._dimension(stages, index, 1.0, 'height_cm', mh, sh)[0]
        w0 = pv._dimension(stages, index, 0.0, 'width_cm', mw, sw)[0]
        w1 = pv._dimension(stages, index, 1.0, 'width_cm', mw, sw)[0]
        out.append({'from': a.isoformat(), 'to': b.isoformat(),
                    'f0': round(f0, 4), 'f1': round(f1, 4),
                    'h0': round(h0, 3), 'h1': round(h1, 3),
                    'w0': round(w0, 3), 'w1': round(w1, 3),
                    'basis': 'program' if prog else 'form_default'})
    return out


def plot_schedule(row, programs=None, anchors=None, events=None):
    """One plot -> schedule dict, or None when it is never drawn."""
    if not row.has_own_geometry() or (row.kind or 'vegetation') != 'vegetation':
        return None
    if row.started_on is None:
        return None
    if row.ended_on is not None and row.ended_on <= row.started_on:
        return None
    today = today_at(row)
    if row.ended_on is not None and (today - row.ended_on).days > HISTORY_DAYS:
        return None

    brief = pc.program_brief(row, programs=programs)
    program_row = None
    if brief and not brief.get('missing'):
        program_row = (programs or {}).get(brief.get('unique_id'))
        if program_row is None:
            from aot.databases.models import GeoProgram
            program_row = GeoProgram.query.filter_by(
                unique_id=brief.get('unique_id')).first()
    stages = pc.effective_stages(row, program_row) if program_row is not None else []

    # Everything that does not change with the date (form, rows, outline frame,
    # mature size) comes from the today-only function, asked as if grown.
    grown = {'active': True, 'planned': False,
             'stage': {'state': 'past_end'} if stages else None}
    visual = pv.visual_for(row, grown, program_row if stages else None)
    if visual is None:
        return None

    segs, expected = [], row.expected_end_on
    if stages and visual.get('form'):
        segs = segments(spans_for(row, brief, program_row, today,
                                  anchors=anchors, events=events),
                        stages, visual['form'])
    if stages and expected is None and row.ended_on is None:
        expected, _src = pc.expected_end(row, program=brief, anchors=anchors,
                                         programs=programs)
    if not segs and visual['basis'] != 'none':
        # A program is attached but no stage could be resolved: no invented size.
        visual = pv.visual_for(row, grown, None)

    return {
        'unique_id': row.unique_id,
        'name': row.name, 'subject': row.subject, 'variety': row.variety,
        'color': row.color, 'kind': row.kind or 'vegetation',
        'feature': row.feature,
        'started_on': row.started_on.isoformat(),
        'ended_on': row.ended_on.isoformat() if row.ended_on else None,
        'expected_end_on': expected.isoformat() if expected else None,
        'visual': visual,
        'segs': segs,
    }


def for_map(map_uuid):
    """Every plot of the map that can appear on some slider date."""
    from aot.databases.models import GeoPlot

    rows = GeoPlot.query.filter_by(geo_id=map_uuid).order_by(GeoPlot.started_on).all()
    uuids = [r.unique_id for r in rows]
    events = pc.stage_events_for(uuids)
    anchors = pc.stage_anchors_for(uuids, events=events)
    programs = {}
    out = []
    for row in rows:
        try:
            item = plot_schedule(row, programs=programs, anchors=anchors,
                                 events=events)
        except Exception:                                   # noqa: BLE001
            logger.warning('plot visual timeline failed for %s', row.unique_id,
                           exc_info=True)
            continue
        if item is not None:
            out.append(item)
    return {'today': today_at(map_uuid).isoformat(), 'plots': out}
