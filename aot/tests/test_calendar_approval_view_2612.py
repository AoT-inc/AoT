# coding=utf-8
"""Calendar-imported device jobs: what runs, and what the approver sees.

2026-12-21 screen check (.local/reports/screen-verify-20261221.md):
- The AI → 요청 detail showed only the event title, so the approver could not
  see how the wording was read (#906: '열기 50%' → open, a bare '50%' → off).
- A 10-minute event became a 5-minute run: `_build_imported_job` used a 5-minute
  default that beat the event length, and execution follows
  params.duration_minutes.
"""
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import pytest

from aot.ai.services import calendar_sync_service as C
from aot.aot_flask import routes_scheduler
from aot.utils import calendar_event_format as fmt

_START = datetime(2026, 12, 23, 1, 0)          # naive UTC, as the importer uses
_OUT = SimpleNamespace(unique_id='out-1', name='v22')


def _event(state_line, minutes=10, all_day=False, extra=''):
    if all_day:
        start, end = {'date': '2026-12-23'}, {'date': '2026-12-24'}
    else:
        start = {'dateTime': '2026-12-23T10:00:00+09:00'}
        end = {'dateTime': (datetime(2026, 12, 23, 10, 0) + timedelta(minutes=minutes))
               .strftime('2026-12-23T%H:%M:00+09:00')}
    return {'summary': 'SV ' + state_line,
            'description': '장치: v22\n상태: {}{}'.format(state_line, extra),
            'start': start, 'end': end}


def _import(event):
    fields = fmt.parse_event_fields(event['summary'], event['description'])
    start = C._rfc3339_to_naive_utc(event['start'].get('dateTime') or event['start'].get('date'))
    end = C._rfc3339_to_naive_utc(event['end'].get('dateTime') or event['end'].get('date'))
    with mock.patch('aot.services.resolvers.device_resolver.resolve_output',
                    return_value=SimpleNamespace(row=_OUT, error=None)):
        job = C._build_imported_job(SimpleNamespace(user_id=None), fields, event, start, end)
    return job, json.loads(job.params_json)


@pytest.mark.parametrize('line, state', [
    ('열기 50%', 'open'),
    ('닫기 10분', 'close'),
    ('끄기 10분', 'off'),
    ('50%', 'off'),          # #906 keeps bare numbers as before — shown, not hidden
])
def test_import_reads_state_and_runs_for_the_event_length(line, state):
    job, params = _import(_event(line, minutes=10))
    assert job.action_type == 'control_output'
    assert job.state == 'DRAFT'
    assert params['state'] == state
    assert params['duration_minutes'] == 10
    assert job.duration_sec == 600


def test_explicit_duration_line_still_wins():
    job, params = _import(_event('켜기', minutes=10, extra='\n시간: 3'))
    assert params['duration_minutes'] == 3
    assert job.duration_sec == 180


def test_all_day_event_keeps_the_short_default():
    """A date-only event is a day long; that is not a run time for a device."""
    job, params = _import(_event('켜기', all_day=True))
    assert params['duration_minutes'] == 5


def test_a_later_edit_to_the_event_length_moves_the_run_time():
    job, _ = _import(_event('켜기', minutes=10))
    job.last_edited_at = None
    with mock.patch.object(C, 'utc_now', return_value=datetime(2026, 12, 21)):
        C._apply_google_event_to_job(job, _event('켜기', minutes=20))
    assert json.loads(job.params_json)['duration_minutes'] == 20
    assert job.duration_sec == 1200


def _row(params, action_type='control_output', duration_sec=600):
    return SimpleNamespace(action_type=action_type, params_json=json.dumps(params),
                           duration_sec=duration_sec)


@pytest.mark.parametrize('state', ['open', 'close', 'off', 'on'])
def test_detail_shows_the_command_that_will_run(state):
    cmd, minutes = routes_scheduler._job_command_display(
        _row({'state': state, 'duration_minutes': 10}))
    assert cmd == fmt.state_display(state)
    assert minutes == 10


def test_detail_duration_is_the_run_time_not_the_slot():
    """Rows imported before the fix: the run follows params (5), not the slot (10)."""
    _cmd, minutes = routes_scheduler._job_command_display(
        _row({'state': 'on', 'duration_minutes': 5}, duration_sec=600))
    assert minutes == 5


def test_detail_value_command_and_non_device_jobs():
    cmd, _ = routes_scheduler._job_command_display(_row({'state': 'set_value', 'value': 42}))
    assert cmd.endswith('42')
    cmd, minutes = routes_scheduler._job_command_display(
        _row({'content': 'weeding'}, action_type='human', duration_sec=1800))
    assert cmd is None and minutes == 30


def test_detail_template_has_the_command_row():
    import os
    path = os.path.join(os.path.dirname(routes_scheduler.__file__),
                        'templates', 'pages', 'ai', 'ai.html')
    src = open(path, encoding='utf-8').read()
    assert "d.display_command" in src and "_('Command')" in src
    assert 'd.display_duration_min' in src
    assert 'd.duration_sec // 60' not in src
