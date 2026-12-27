# coding=utf-8
"""A linked calendar job that was approved goes back for approval when a later
calendar edit changes what will run (state/value, target, start, run length).

Approval covers what was shown at approval time. Until approved again the job
does not run — neither the approved meaning (its APScheduler trigger is removed,
and the run itself skips a DRAFT job) nor the new one. Edits that change nothing
executable (title wording, free text) leave it approved.
"""
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import pytest

from aot.ai.services import calendar_sync_service as C
from aot.aot_flask import routes_scheduler
from aot.tests.test_calendar_approval_view_2612 import _event, _import


def _approved(line='열기', minutes=10):
    job, _ = _import(_event(line, minutes=minutes))
    job.id = 7
    job.state = 'PENDING'
    job.last_edited_at = None
    return job


def _edit(job, event, relink=None):
    sched = mock.MagicMock()
    sched.get_job.return_value = object()
    stats = {}
    patches = [mock.patch.object(C, '_job_import_denial', return_value=None),
               mock.patch.object(C, 'utc_now', return_value=datetime(2026, 12, 21)),
               mock.patch('aot.ai.services.ai_scheduler_service.get_scheduler', return_value=sched)]
    if relink:
        patches.append(mock.patch.object(C, '_resolve_target_by_name', return_value=relink))
    for p in patches:
        p.start()
    try:
        ok = C._apply_if_allowed(SimpleNamespace(id=1), job, event,
                                 allow_relink=bool(relink), stats=stats)
    finally:
        for p in patches:
            p.stop()
    return ok, sched, stats


def _held(job):
    return json.loads(job.params_json).get(C.REAPPROVAL_KEY)


def test_state_change_sends_it_back_and_removes_the_trigger():
    job = _approved('열기')
    ok, sched, stats = _edit(job, _event('닫기'))
    assert ok and job.state == 'DRAFT' and job.approval_required
    assert json.loads(job.params_json)['state'] == 'close'
    assert _held(job)['state'] == 'open'
    sched.remove_job.assert_called_once_with('scheduler_meta_7')
    assert stats['reapproval'] == 1


def test_value_only_wording_in_state_line_that_reads_the_same_stays_approved():
    """'열기' → '열기 50%' reads as open either way (#906) — nothing executable changed."""
    job = _approved('열기')
    ok, sched, _ = _edit(job, _event('열기 50%'))
    assert ok and job.state == 'PENDING' and _held(job) is None
    sched.remove_job.assert_not_called()


def test_target_change_sends_it_back():
    job = _approved('켜기')
    ev = _event('켜기')
    ev['description'] = ev['description'].replace('장치: v22', '장치: v23')
    _edit(job, ev, relink=('out-2', 'output', 'v23'))
    assert job.state == 'DRAFT' and job.target_id == 'out-2'
    assert _held(job)['target_id'] == 'out-1' and _held(job)['target_name'] == 'v22'


def test_run_length_change_sends_it_back():
    job = _approved('켜기', minutes=10)
    _edit(job, _event('켜기', minutes=20))
    assert job.state == 'DRAFT'
    assert _held(job)['duration_minutes'] == 10
    assert json.loads(job.params_json)['duration_minutes'] == 20


def test_start_change_sends_it_back():
    job = _approved('켜기')
    ev = _event('켜기')
    ev['start'] = {'dateTime': '2026-12-23T11:00:00+09:00'}
    ev['end'] = {'dateTime': '2026-12-23T11:10:00+09:00'}
    _edit(job, ev)
    assert job.state == 'DRAFT' and _held(job)['schedule_time'].startswith('2026-12-23T01:00')


def test_title_and_free_text_edits_stay_approved():
    job = _approved('켜기')
    ev = _event('켜기')
    ev['summary'] = 'SV 다른 제목'
    ev['description'] += '\n메모: 아침에 확인'
    ok, sched, stats = _edit(job, ev)
    assert ok and job.state == 'PENDING' and _held(job) is None
    assert 'reapproval' not in stats


def test_never_approved_draft_is_only_updated():
    job, _ = _import(_event('열기'))
    job.id = 8
    job.last_edited_at = None
    _edit(job, _event('닫기'))
    assert job.state == 'DRAFT' and _held(job) is None
    assert json.loads(job.params_json)['state'] == 'close'


def test_human_task_edit_is_not_held():
    job = SimpleNamespace(id=9, state='PENDING', action_type='human', target_id='none',
                          params_json=json.dumps({'content': 'weeding'}),
                          schedule_time=datetime(2026, 12, 23, 1), end_time=None,
                          duration_sec=1800, last_edited_at=None, last_edited_by=None)
    _edit(job, {'summary': 'pruning', 'description': '',
                'start': {'dateTime': '2026-12-23T11:00:00+09:00'},
                'end': {'dateTime': '2026-12-23T11:30:00+09:00'}})
    assert job.state == 'PENDING'


def test_a_second_edit_keeps_the_first_approved_meaning():
    job = _approved('열기')
    _edit(job, _event('닫기'))
    _edit(job, _event('끄기'))
    assert job.state == 'DRAFT' and _held(job)['state'] == 'open'


def test_detail_shows_old_and_new():
    job = _approved('열기')
    _edit(job, _event('닫기'))
    fmt = lambda dt, pattern: dt.strftime(pattern)
    old = routes_scheduler._approved_before_display(job, fmt)
    new, minutes = routes_scheduler._job_command_display(job)
    from aot.utils.calendar_event_format import state_display
    assert old.startswith(state_display('open')) and '2026-12-23 01:00' in old
    assert new == state_display('close') and minutes == 10
    src = open(routes_scheduler.__file__.replace('routes_scheduler.py', 'templates/pages/ai/ai.html'),
               encoding='utf-8').read()
    assert "_('Approved before')" in src and "_('Does not run')" in src


def test_detail_has_nothing_extra_for_ordinary_drafts():
    job, _ = _import(_event('열기'))
    assert routes_scheduler._approved_before_display(job, lambda d, p: '') is None


def test_scheduled_run_skips_a_job_awaiting_approval():
    from aot.ai.services import ai_scheduler_service as S
    row = SimpleNamespace(state='DRAFT')
    q = mock.MagicMock(); q.get.return_value = row
    with mock.patch.object(S, '_flask_app', mock.MagicMock()), \
            mock.patch('aot.databases.models.scheduler.SchedulerJobMeta') as M, \
            mock.patch('aot.ai.services.ai_action_service.AIActionService.execute_action') as run:
        M.query = q
        out = S._execute_scheduled_action('control_output', 'out-1', {'state': 'on'}, meta_id=7)
    assert out == {'status': 'skipped', 'reason': 'awaiting_approval'}
    run.assert_not_called()


def test_approval_clears_the_marker_and_replaces_an_old_trigger():
    from aot.ai.services import ai_scheduler_service as S
    meta = SimpleNamespace(id=7, state='DRAFT', action_type='control_output', target_id='out-1',
                           params_json=json.dumps({'state': 'close', C.REAPPROVAL_KEY: {'state': 'open'}}),
                           schedule_time=datetime(2030, 1, 1), schedule_cron=None, user_id=1,
                           user_feedback=None)
    q = mock.MagicMock(); q.get.return_value = meta
    sched = mock.MagicMock()
    with mock.patch('aot.databases.models.scheduler.SchedulerJobMeta') as M, \
            mock.patch.object(S, 'get_scheduler', return_value=sched), \
            mock.patch.object(S.db.session, 'commit'), \
            mock.patch.object(S.AISchedulerService, '_log_audit'):
        M.query = q
        S.AISchedulerService.approve_job(7)
    assert meta.state == 'PENDING'
    assert C.REAPPROVAL_KEY not in json.loads(meta.params_json)
    assert sched.add_job.call_args.kwargs.get('replace_existing') is True


def test_push_does_not_delete_the_google_event_of_a_held_job():
    import inspect
    src = inspect.getsource(C.push_connection)
    assert 'held_ids' in src and 'job_id in held_ids' in src
