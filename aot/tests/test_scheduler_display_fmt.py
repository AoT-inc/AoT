"""`/scheduler` row display times.

v26.11.2-3: a local `from aot.utils.timekit import to_tz` inside `_fmt` shadowed
the module import, so any job row without an anchor timezone raised
UnboundLocalError and the whole page returned 500.
"""
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

from aot.aot_flask import routes_scheduler
from aot.utils.timekit import FARM, to_tz

_SUMMARY = {'content': 'c', 'location': 'here', 'editable': True, 'deletable': True, 'worker': 'w'}


def _job(**kw):
    base = dict(target_id='none', anchor_tz=None, anchor_source=None,
                created_at=datetime(2026, 3, 8, 6, 30),        # naive UTC
                schedule_time=datetime(2026, 3, 8, 6, 30),
                end_time=None)
    base.update(kw)
    return SimpleNamespace(**base)


def _enrich(job):
    with mock.patch('aot.tools.aot_data_tool_service.AoTDataToolService._schedule_summary',
                    return_value=_SUMMARY):
        routes_scheduler._enrich_job_display(job)
    return job


def test_job_without_anchor_uses_farm_clock_instead_of_crashing():
    job = _enrich(_job())
    expected = to_tz(datetime(2026, 3, 8, 6, 30), FARM).strftime('%Y-%m-%d %H:%M')
    assert job.display_schedule_time == expected
    assert job.display_end_time is None
    assert job.display_tz is None


def test_anchor_tz_is_used_across_a_dst_boundary():
    # US DST starts 2026-03-08 07:00 UTC: 06:30 UTC = 01:30 EST, 07:30 UTC = 03:30 EDT.
    job = _enrich(_job(anchor_tz='America/New_York',
                       schedule_time=datetime(2026, 3, 8, 6, 30),
                       end_time=datetime(2026, 3, 8, 7, 30)))
    assert job.display_schedule_time == '2026-03-08 01:30'
    assert job.display_end_time == '2026-03-08 03:30'
    assert job.display_tz == 'America/New_York'


def test_anchor_in_another_hemisphere():
    job = _enrich(_job(anchor_tz='Australia/Sydney', schedule_time=datetime(2026, 1, 1, 0, 0)))
    assert job.display_schedule_time == '2026-01-01 11:00'   # AEDT +11
