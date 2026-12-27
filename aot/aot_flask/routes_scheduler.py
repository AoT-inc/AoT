# coding=utf-8
"""
Scheduler routes - Page views and API endpoints for the collaborative scheduler.
"""
import json
import logging
from datetime import datetime, timezone
from types import SimpleNamespace

import flask_login
from flask import Blueprint, render_template, request, jsonify, redirect, url_for
from flask_babel import gettext
from flask_login import login_required

from aot.databases.models import db, Misc, Output, OutputChannel, Input
from aot.utils.timekit import iso_at, FARM, to_tz, iso_utc
from aot.databases.models.scheduler import SchedulerJobMeta, SchedulerAuditLog
from aot.ai.services.ai_scheduler_service import (
    AISchedulerService, JobPermissionDenied, JOB_STATE_DRAFT, JOB_STATE_PENDING,
    JOB_STATE_COMPLETED, JOB_STATE_FAILED, JOB_STATE_ARCHIVED
)
from aot.aot_flask.access import write_scope
from aot.aot_flask.utils.utils_general import current_user_id
from aot.aot_flask.utils.utils_general import user_has_permission

logger = logging.getLogger(__name__)
blueprint = Blueprint('routes_scheduler', __name__)


def _current_user_row():
    """로그인한 사람의 User 행(요청마다 새로 읽는다)."""
    from aot.databases.models import User
    uid = write_scope.current_user_uuid()
    if not uid:
        return None
    return User.query.filter(User.unique_id == uid).first()


def _scope_refused_response():
    try:
        db.session.rollback()
    except Exception:
        logger.exception('[scheduler-guard] 세션 되돌리기 실패')
    return jsonify({'error': write_scope.deny_message(),
                    'reason_code': 'group_scope'}), 403


# ---------------------------------------------------------------------------
# Page routes
# ---------------------------------------------------------------------------

def _resolve_target_name(target_id):
    """Best-effort id→name lookup for CARD/MODAL DISPLAY ONLY (not the AI-facing
    name→id resolver — that's AoTDataToolService._resolve_note_target). Tries
    GeoShape (zone/site/facility) first, then Output/Input. Returns None if the
    id is empty/'none' or nothing matches — caller falls back to a neutral label,
    never a raw UUID (that's the whole point: the card must never show one)."""
    if not target_id or target_id == 'none':
        return None
    try:
        import json as _json
        from aot.databases.models.geo import GeoShape
        shape = GeoShape.query.filter_by(unique_id=target_id).first()
        if shape is not None:
            feat = shape.feature if isinstance(shape.feature, dict) else _json.loads(shape.feature or '{}')
            name = (feat.get('properties') or {}).get('name')
            if name:
                return name
    except Exception:
        pass
    try:
        for model in (Output, Input):
            row = model.query.filter_by(unique_id=target_id).first()
            if row is not None:
                return row.name
    except Exception:
        pass
    return None


def _resolve_target_names(target_ids):
    """`{id: _resolve_target_name(id)}` for many ids in three queries.

    The schedule list called `_resolve_target_name` per row — a GeoShape, then an
    Output, then an Input query each (2026-12-20: 246 queries for 110 rows). Same
    order of preference: a named shape, else an Output name, else an Input name.
    """
    ids = [t for t in dict.fromkeys(target_ids) if t and t != 'none']
    names = {}
    if not ids:
        return names
    try:
        import json as _json
        from aot.databases.models.geo import GeoShape
        for shape in GeoShape.query.filter(GeoShape.unique_id.in_(ids)).all():
            if shape.unique_id in names:
                continue  # .first() in the per-id lookup: keep the first row
            try:
                feat = shape.feature if isinstance(shape.feature, dict) else _json.loads(shape.feature or '{}')
                name = (feat.get('properties') or {}).get('name')
            except Exception:
                name = None
            names[shape.unique_id] = name or None
    except Exception:
        pass
    names = {k: v for k, v in names.items() if v}
    for model in (Output, Input):
        rest = [t for t in ids if t not in names]
        if not rest:
            break
        try:
            for row in model.query.filter(model.unique_id.in_(rest)).all():
                names.setdefault(row.unique_id, row.name)
        except Exception:
            pass
    return names


def _enrich_jobs_display(jobs):
    """`_enrich_job_display` for a list, with the location names read in one go."""
    names = _resolve_target_names(j.target_id for j in jobs)
    for j in jobs:
        _enrich_job_display(j, names=names)
    return jobs


def _job_command_display(job):
    """(명령, 켜 두는 분) — 승인하는 사람이 **실제로 무엇이 실행될지** 보게 한다.

    장치 제어 예약은 제목(사람이 쓴 글)과 실행할 명령(해석한 결과)이 다를 수
    있다 — 캘린더에서 들인 '열기 50%' 는 열기로, 숫자만 쓴 '50%' 는 끄기로
    읽힌다(#906). 제목만 보여 주면 그 해석을 승인하는 사람이 볼 수 없다.
    시간은 실행이 따르는 값(params.duration_minutes)을 먼저 쓴다.
    """
    try:
        raw = getattr(job, 'params_json', None)
        params = json.loads(raw) if raw else {}
    except Exception:
        params = {}
    if not isinstance(params, dict):
        params = {}
    minutes = None
    if params.get('duration_minutes'):
        try:
            minutes = int(float(params['duration_minutes']))
        except (TypeError, ValueError):
            minutes = None
    if minutes is None and getattr(job, 'duration_sec', None):
        minutes = job.duration_sec // 60
    if getattr(job, 'action_type', None) != 'control_output':
        return None, minutes
    state = params.get('state')
    if state == 'set_value' and params.get('value') is not None:
        return '{} {}'.format(gettext('Value'), params['value']), minutes
    from aot.utils.calendar_event_format import state_display
    return (state_display(state) if state else None), minutes


def _approved_before_display(job, fmt):
    """What was approved before a calendar edit sent the job back for approval
    (calendar_sync._hold_for_reapproval) — '명령 · 분 · 시각 · 대상', or None."""
    try:
        params = json.loads(getattr(job, 'params_json', None) or '{}')
        snap = params.get('_approved_before') if isinstance(params, dict) else None
    except Exception:
        snap = None
    if not isinstance(snap, dict):
        return None
    old = SimpleNamespace(action_type=getattr(job, 'action_type', None),
                          params_json=json.dumps(snap), duration_sec=snap.get('duration_sec'))
    command, minutes = _job_command_display(old)
    when = None
    if snap.get('schedule_time'):
        try:
            when = fmt(datetime.fromisoformat(snap['schedule_time']), '%Y-%m-%d %H:%M')
        except Exception:
            when = None
    target = snap.get('target_name')
    if not target and snap.get('target_id') and snap.get('target_id') != getattr(job, 'target_id', None):
        target = _resolve_target_name(snap['target_id'])
    parts = [command, '{} {}'.format(minutes, gettext('min')) if minutes else None, when, target]
    return ' · '.join(str(p) for p in parts if p)


# @manual ai/scheduler#time-display
def _enrich_job_display(job, names=None):
    """Attach human-facing display fields to a SchedulerJobMeta ROW (plain Python
    attributes, not DB columns) so the template never has to touch target_id/
    params_json directly. Reuses AoTDataToolService._schedule_summary (already
    tested via the AI schedule tools) for content/location/editable/deletable,
    with a live id→name fallback when the row predates location-linking (no
    params.target_name stored) or has no summary-derivable location."""
    from aot.tools.aot_data_tool_service import AoTDataToolService
    summary = AoTDataToolService._schedule_summary(job)
    job.display_content = summary['content']
    if summary['location']:
        job.display_location = summary['location']
    elif names is not None:
        job.display_location = names.get(job.target_id)
    else:
        job.display_location = _resolve_target_name(job.target_id)
    job.display_editable = summary['editable']
    job.display_deletable = summary['deletable']
    job.display_worker = summary['worker']
    # Display in the job's ANCHOR tz (device-local by policy) so the datetime-local
    # edit seed matches how edit_schedule_tool re-interprets it on save (device
    # anchor). Using the system clock here while the save path anchors to the
    # device tz would reintroduce the 9h round-trip drift. (timezone-management.md §6·§7)
    anchor = getattr(job, 'anchor_tz', None)
    anchor_source = getattr(job, 'anchor_source', None)
    if not anchor and job.target_id and job.target_id != 'none':
        try:
            from aot.utils.timekit import SOURCE_SYSTEM, SOURCE_UTC, resolve_tz
            _tz, anchor_source = resolve_tz(job.target_id)
            anchor_source = 'system' if anchor_source in (SOURCE_SYSTEM, SOURCE_UTC) else 'device'
            anchor = str(_tz)
        except Exception:
            anchor = None

    def _fmt(dt, pattern):
        if not dt:
            return None
        # Uses the module-level to_tz. A local `from ... import to_tz` here made
        # to_tz local to the whole function, so rows without an anchor raised
        # UnboundLocalError and /scheduler returned 500 (v26.11.2-3).
        return to_tz(dt, anchor or FARM).strftime(pattern)

    job.display_created_at = _fmt(job.created_at, '%m/%d %H:%M') or '-'
    job.display_schedule_time = _fmt(job.schedule_time, '%Y-%m-%d %H:%M')
    job.display_end_time = _fmt(job.end_time, '%Y-%m-%d %H:%M')
    job.display_tz = anchor  # shown as a label next to the time so device≠viewer is explicit
    job.display_command, job.display_duration_min = _job_command_display(job)
    job.display_approved_before = _approved_before_display(job, _fmt)
    # 위치를 몰라 시스템 시간대로 추정한 앵커 — '장치 현지 시각' 이라고 말하지
    # 않는다. (§3.2: 시스템 tz 사용은 라벨한다)
    job.display_tz_guess = (anchor_source == 'system')
    return job


# @manual ai/scheduler#manual-tasks, ai/scheduler#history
@blueprint.route('/scheduler', methods=['GET'])
@login_required
def page_scheduler():
    """Scheduler main page - Timeline + Proposal Queue."""
    if not user_has_permission('edit_controllers'):
        return redirect(url_for('routes_ai_agent.page_ai_dashboard'))

    # 기계가 스스로 남긴 실행 기록(automated_fire)은 **기본으로 숨긴다.**
    #
    # 실측: 전체 323건 중 249건(77%)이 automated_fire 다. 최근 200건을 그대로
    # 실으면 사람이 만든 일정(13건)·장치 예약(12건)이 그 속에 묻혀, 이 화면이
    # "내 일을 보는 곳" 이 아니라 "로그를 보는 곳" 이 된다.
    #
    # 숨기되 **몇 건을 숨겼는지 화면에 적는다** — 말없이 빼면 "일정이
    # 사라졌다" 로 읽힌다. 토글(`?show_automated=1`)로 언제든 되돌린다.
    show_automated = request.args.get('show_automated') in ('1', 'true', 'True')

    base = SchedulerJobMeta.query
    automated_count = base.filter(
        SchedulerJobMeta.action_type == 'automated_fire').count()
    if not show_automated:
        base = base.filter(SchedulerJobMeta.action_type != 'automated_fire')

    jobs = base.order_by(SchedulerJobMeta.created_at.desc()).limit(200).all()
    _enrich_jobs_display(jobs)

    # 책임자 — 없으면(시스템 예약·지워진 책임자) 화면에 "책임자 없음" 으로
    # 드러내고, 사용자 관리 권한이 있는 사람은 여기서 지정한다(설계 §6-2a).
    _owner_names = {}
    try:
        from aot.databases.models import User
        _ids = {j.user_id for j in jobs if j.user_id is not None}
        if _ids:
            _owner_names = {u.id: u.name for u in
                            User.query.filter(User.id.in_(_ids)).all()}
    except Exception:
        logger.exception('[scheduler] 책임자 이름 조회 실패')
    for j in jobs:
        j.display_owner = _owner_names.get(j.user_id)
    # 후보는 예약마다 — 그 예약을 만들 수 있었던 사람만(Guest·Kiosk·Monitor
    # 는 빠진다, `owner_candidates`). 지정 라우트도 같은 판정으로 거부한다.
    can_assign_owner = user_has_permission('edit_users', silent=True)
    _people = _roles = None
    for j in jobs:
        j.owner_candidates = []
        if not can_assign_owner or j.display_owner:
            continue
        try:
            if _people is None:
                from aot.databases.models import Role
                _people = AISchedulerService.human_users()
                _roles = {r.id: r for r in Role.query.all()}
            j.owner_candidates = [
                {'unique_id': u.unique_id, 'name': u.name}
                for u in AISchedulerService.owner_candidates(
                    j, users=_people, roles=_roles)]
        except Exception:
            logger.exception('[scheduler] 책임자 후보 조회 실패')

    drafts = [j for j in jobs if j.state == JOB_STATE_DRAFT]
    active_jobs = [j for j in jobs if j.state in (JOB_STATE_PENDING, 'RUNNING')]
    completed_jobs = [j for j in jobs if j.state in (JOB_STATE_COMPLETED, JOB_STATE_FAILED, JOB_STATE_ARCHIVED)]

    # Manual task creation target lists.
    # NOTE: intentionally NOT AIActionService.get_action_manifest() — that manifest is
    # AI-automation scoped (Output.is_ai_enabled, PID.is_activated) and hid most real
    # devices from a human manually creating a task (e.g. 5 of 49 outputs on this box).
    # A human picking a target here should see every real device, regardless of
    # whether the AI is separately permitted to touch it.
    from aot.databases.models import AIAgent, PID, Function
    from aot.databases.models.geo import GeoShape
    from aot.utils.timekit import FARM, tz_of

    # Each target carries its anchor tz (device-local) so the new-task form can
    # show a live dual-clock (device time / your time / UTC). tz is read from the
    # materialized device.timezone column — O(1), no per-row finder. §6·§7
    # tz_guess: 위치를 몰라 시스템 시간대로 추정한 대상 — 화면이 '장치 현지' 라
    # 말하지 않고 추정이라고 적는다(§3.2).
    from aot.utils.timekit import SOURCE_SYSTEM, SOURCE_UTC, resolve_tz_many

    # 장치마다 resolve_tz 를 부르면 위치 리졸버가 행마다 다시 적재한다(N+1,
    # 2026-12-19 실측 108행에 2.3초). 같은 답을 한 번에 푼다.
    out_rows = Output.query.order_by(Output.name).all()
    pid_rows = PID.query.order_by(PID.name).all()
    fn_rows = Function.query.order_by(Function.name).all()
    _tz_fields = {}
    _all_rows = out_rows + pid_rows + fn_rows
    for row, (tz, src) in zip(_all_rows, resolve_tz_many(_all_rows)):
        _tz_fields[id(row)] = {'tz': str(tz), 'tz_guess': src in (SOURCE_SYSTEM, SOURCE_UTC)}

    def _row_tz_fields(row):
        return _tz_fields[id(row)]

    channels_by_output = {}
    for ch in OutputChannel.query.order_by(OutputChannel.channel).all():
        channels_by_output.setdefault(ch.output_id, []).append(ch)

    manual_outputs = []
    for o in out_rows:
        channels = channels_by_output.get(o.unique_id, [])
        manual_outputs.append({
            'unique_id': o.unique_id,
            'name': o.name,
            'type': o.output_type,
            **_row_tz_fields(o),
            'channels': [{'index': ch.channel, 'name': ch.name or f'CH{ch.channel}'} for ch in channels],
        })

    manual_pids = [{'unique_id': p.unique_id, 'name': p.name, **_row_tz_fields(p)}
                   for p in pid_rows]
    manual_functions = [{'unique_id': f.unique_id, 'name': f.name, **_row_tz_fields(f)}
                        for f in fn_rows]

    manual_zones = []
    for z in GeoShape.query.filter_by(type='zone').all():
        meta = z.meta_json if z.meta_json else {}
        try:
            _ztz = z.resolve_timezone()
        except Exception:
            _ztz = None
        ztz = str(_ztz) if _ztz is not None else str(tz_of(FARM))
        manual_zones.append({'unique_id': z.unique_id, 'name': meta.get('name', f'Zone_{z.id}'),
                             'tz': ztz, 'tz_guess': _ztz is None})

    active_agents = AIAgent.query.filter_by(is_activated=True).all()

    # _mcp_pending_approvals.html include 가 요구한다. 물리 제어 목록은 게이트가
    # 정본이다 — 화면에 하드코딩하면 도구가 늘 때 조용히 어긋나고, 그 어긋남이
    # 곧 "확인 없이 밸브가 열리는" 상태가 된다.
    from aot.tools import mcp_safety_gate as gate

    return render_template('pages/ai/scheduler.html',
                           show_automated=show_automated,
                           automated_count=automated_count,
                           physical_tools=sorted(gate.PHYSICAL_TOOLS),
                           drafts=drafts,
                           active_jobs=active_jobs,
                           completed_jobs=completed_jobs,
                           all_jobs=jobs,
                           outputs=manual_outputs,
                           pids=manual_pids,
                           functions=manual_functions,
                           zones=manual_zones,
                           active_agents=active_agents,
                           can_assign_owner=can_assign_owner,
                           active_page='ai_scheduler',
                           settings=Misc.query.first())


# @manual ai/scheduler#ask-ai
@blueprint.route('/api/v1/scheduler/smart_propose', methods=['POST'])
@login_required
def api_smart_propose():
    """Process natural language command using an AI agent.

    @ANCHOR: PHASE3_AGENT_LOOP_MIGRATION (docs/design/ai-agent-loop.md §10)
    Was AIAgentService.process_natural_language_command (legacy router
    pipeline). Migrated straight to AgentLoopService.run() — it already
    resolves both 'auto' and an explicit agent_id (AgentLoopService._resolve_agent),
    and returns the same {status, insight, proposed_actions, ...} shape via the
    same _dispatch_actions this endpoint's frontend (scheduler.html askAI())
    already expects, so no caller-side change was needed.
    """
    # 이 화면(page_scheduler)과 형제 쓰기 경로가 보는 권한과 같다.
    if not user_has_permission('edit_controllers', silent=True):
        return jsonify({'status': 'error', 'message': 'permission denied'}), 403
    data = request.json
    agent_id = data.get('agent_id')
    command = data.get('command')

    if not agent_id or not command:
        return jsonify({'status': 'error', 'message': 'Missing agent_id or command'}), 400

    from aot.ai.services.agent_loop_service import AgentLoopService
    result = AgentLoopService.run(command, agent_id=agent_id)
    return jsonify(result)


# ---------------------------------------------------------------------------
# API endpoints
# ---------------------------------------------------------------------------

@blueprint.route('/api/v1/scheduler/jobs', methods=['GET'])
@login_required
def api_get_jobs():
    """Get all jobs, optionally filtered by state."""
    state = request.args.get('state')
    jobs = AISchedulerService.get_jobs(state=state)
    return jsonify([_serialize_job(j) for j in jobs])


@blueprint.route('/api/v1/scheduler/drafts', methods=['GET'])
@login_required
def api_get_drafts():
    """Get all DRAFT proposals awaiting review."""
    drafts = AISchedulerService.get_drafts()
    return jsonify([_serialize_job(d) for d in drafts])


# @manual ai/scheduler#manual-tasks
# @manual geo/map-widget#scheduled-on
@blueprint.route('/api/v1/scheduler/propose', methods=['POST'])
@login_required
def api_propose_job():
    """Create a new job (manual task by human)."""
    if not user_has_permission('edit_controllers'):
        return jsonify({'error': 'Permission denied'}), 403

    data = request.get_json()
    if not data:
        return jsonify({'error': 'Invalid JSON'}), 400

    required = ['action_type', 'target_id']
    for field in required:
        if field not in data:
            return jsonify({'error': f'Missing field: {field}'}), 400

    try:
        schedule_time = None
        _anchor_name = None
        _anchor_src = None
        if data.get('schedule_time'):
            # data['schedule_time'] is the raw value of an <input type="datetime-local">:
            # a naive wall-clock string, no offset. Confirmed policy: for a device
            # task this is the DEVICE'S own local time, so anchor to the target's
            # tz (device-local), not the browser/system clock. Storage is UTC;
            # display re-derives device-local. (timezone-management.md §6)
            # A value WITH an offset is an absolute instant instead — the map
            # widget's wheel picks a time on the viewer's clock and sends
            # Date.toISOString(); reading that as a device wall clock shifted
            # it by the viewer↔device offset.
            from aot.tools.aot_data_tool_service import AoTDataToolService
            from aot.utils.timekit import wall_to_utc
            _atz, _anchor_name, _anchor_src = \
                AoTDataToolService._resolve_schedule_anchor(data.get('target_id'))
            schedule_time = wall_to_utc(data['schedule_time'], _atz)

        action_type = data['action_type']
        target_id = data['target_id']
        params = data.get('params', {})

        # 'output' is a deprecated action_type — ActionResolverRegistry hard-blocks it
        # (LegacyGuardResolver, see resolvers/registry.py) so any job saved with it would
        # fire on schedule and immediately fail with LEGACY_BLOCKED. All physical device
        # control must go through action_type='mcp_tool_call' / tool_name='operate_device'
        # (same translation AIActionService.get_action_manifest() documents via mcp_binding).
        if action_type == 'output':
            # 사람이 대시보드에서 만든 장치 예약이다. **MCP 로 보내지 않는다.**
            #
            # 예전에는 여기서 mcp_tool_call/operate_device 로 바꿔 보냈다 —
            # "'output' 은 폐기됐고 모든 물리 제어는 MCP 도구로" 라는 규칙 때문이다.
            # 그런데 그 도구는 AI 호출자를 전제로 MCP **서버** 쪽 승인 게이트를 갖고
            # 있고, 스케줄러가 넘기는 _approved=True 는 로컬 리졸버까지만 살아남는다
            # (MCPBridgeService.call_tool 에 승인 인자가 없다). 그래서 "대시보드에서
            # 예약 → 실행 시각에 사람 승인을 다시 요구 → 그 시각엔 아무도 없음" 이
            # 되어 **한 번도 켜지지 않았다**. 2026-08-13 실측: 예약 6건 전부 정시에
            # 트리거되고도 미실행, 승인 큐에 pending 확인요청만 8건 쌓였다.
            #
            # human_device_control 은 대시보드 즉시 버튼과 같은 데몬 경로로 직접
            # 실행하며, _approved=True 없이는 거부된다(AI 경로는 그대로 둔다).
            action_type = 'human_device_control'
            _p = {'state': params.get('state', 'on')}
            if params.get('channel') is not None:
                _p['channel'] = params.get('channel')
            if params.get('amount'):
                _p['duration_sec'] = params.get('amount')
            params = _p

        # 만드는 사람의 역할·그룹 스코프 — **실제로 돌 도구와 인자**로 묻는다
        # (설계 §6-2a). 이 엔드포인트는 action_type·params 를 그대로 받으므로
        # 도구 호출 예약(`virtual_tool_call` 등)도 여기로 들어온다. 겉의
        # edit_controllers 만 보면 그룹 밖 함수·장치를 고치는 예약을 걸고
        # 발화 때 그대로 돌았다. 발화할 때도 같은 판정을 다시 한다.
        _denial = AISchedulerService.job_denial(
            _current_user_row(), action_type, target_id, params)
        if _denial:
            logger.warning('[scheduler-guard] propose refused (%s)', action_type)
            return jsonify({'error': _denial}), 403

        meta = AISchedulerService.propose_job(
            action_type=action_type,
            target_id=target_id,
            params=params,
            reasoning=data.get('reasoning', 'Manual task'),
            schedule_time=schedule_time,
            duration_sec=data.get('duration_sec', 0),
            schedule_cron=data.get('schedule_cron'),
            proposed_by='HUMAN',
            approval_required=False,
            priority=data.get('priority', 1),
            # 예약을 만든 사람. 발화 시 이 신원으로 스코프를 **다시** 묻는다
            # — 없으면 "지금 못 켜니 1분 뒤로 예약" 이 제어 게이트의 우회로가
            # 된다(docs/design/access-scope-groups.md §6-3·§8-7).
            user_id=current_user_id()
        )
        # Persist the device-local tz anchor so display re-derives device time.
        if _anchor_name:
            try:
                meta.anchor_tz = _anchor_name
                meta.anchor_source = _anchor_src
                db.session.commit()
            except Exception:
                pass
        return jsonify(_serialize_job(meta)), 201
    except Exception as e:
        logger.exception("Error proposing job")
        return jsonify({'error': str(e)}), 500


# @manual ai/scheduler#ai-proposals
@blueprint.route('/api/v1/scheduler/approve/<int:job_id>', methods=['POST'])
@login_required
def api_approve_job(job_id):
    """Approve a DRAFT job."""
    if not user_has_permission('edit_controllers'):
        return jsonify({'error': 'Permission denied'}), 403

    data = request.get_json(silent=True) or {}
    approver = _current_user_row()
    if approver is None:
        return jsonify({'error': 'Permission denied'}), 403
    try:
        # 승인자의 역할·그룹 스코프를 실행될 최종 인자로 판정하고, 책임자가
        # 없는 AI 초안이면 승인자를 책임자로 적는다(발화 때 다시 판정).
        meta = AISchedulerService.approve_job(
            job_id,
            adjusted_params=data.get('adjusted_params'),
            user_feedback=data.get('feedback'),
            approver=approver,
        )
        return jsonify(_serialize_job(meta))
    except JobPermissionDenied as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 403
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        logger.exception("Error approving job")
        return jsonify({'error': str(e)}), 500


# @manual ai/scheduler#ai-proposals
@blueprint.route('/api/v1/scheduler/reject/<int:job_id>', methods=['POST'])
@login_required
def api_reject_job(job_id):
    """Reject a DRAFT job."""
    if not user_has_permission('edit_controllers'):
        return jsonify({'error': 'Permission denied'}), 403

    data = request.get_json(silent=True) or {}
    try:
        # 거부도 그 예약(이 움직이는 대상)에 대한 쓰기다 — 웹의 일정 삭제와 같다.
        with write_scope.acting_as_current_user(tool='reject_job'):
            write_scope.enforce(SchedulerJobMeta.query.get(job_id))
            meta = AISchedulerService.reject_job(
                job_id,
                user_feedback=data.get('feedback')
            )
        return jsonify(_serialize_job(meta))
    except write_scope.WriteScopeDenied:
        return _scope_refused_response()
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        logger.exception("Error rejecting job")
        return jsonify({'error': str(e)}), 500


# @manual ai/scheduler#ai-proposals
@blueprint.route('/api/v1/scheduler/jobs/<int:job_id>', methods=['PUT'])
@login_required
def api_update_job(job_id):
    """Edit an existing job's time/duration/content/worker/location.

    Reuses AoTDataToolService.edit_schedule_tool — NOT the older, cruder
    /api/scheduler/job/<id> PUT in routes_ai_api.py, which overwrites
    params_json wholesale and never reschedules the underlying APScheduler
    trigger on a time change (a real correctness gap for device-control jobs).
    edit_schedule_tool merges params properly and calls job.modify(...) on the
    live APScheduler job when the schedule time changes.
    """
    if not user_has_permission('edit_controllers'):
        return jsonify({'error': 'Permission denied'}), 403

    data = request.get_json(silent=True) or {}
    from aot.tools.aot_data_tool_service import AoTDataToolService
    # 처리기를 곧바로 부르므로 여기서 로그인한 사람으로 묶는다 — 묶지 않으면
    # 처리기의 쓰기 시점 강제(`_resolve_schedule_job`·`_target_by_id`)가
    # "사람이 없는 호출" 로 보고 아무것도 막지 않는다(설계 §6-2a).
    try:
        with write_scope.acting_as_current_user(tool='edit_schedule'):
            result = AoTDataToolService.edit_schedule_tool(
                job_id=str(job_id),
                date=data.get('date'),
                time=data.get('time'),
                content=data.get('content'),
                worker=data.get('worker'),
                target_name=data.get('target_name'),
                duration_minutes=data.get('duration_minutes'),
                at=data.get('at'),
            )
    except write_scope.WriteScopeDenied:
        return _scope_refused_response()
    if result.get('error'):
        status = 404 if 'not found' in result['error'].lower() else 400
        return jsonify(result), status
    return jsonify(result)


# @manual ai/scheduler#ai-proposals
@blueprint.route('/api/v1/scheduler/jobs/<int:job_id>', methods=['DELETE'])
@login_required
def api_delete_job(job_id):
    """Cancel a job (soft-delete → ARCHIVED) and remove its APScheduler trigger
    if one is registered. Reuses AoTDataToolService.delete_schedule_tool for
    the same reason as api_update_job above."""
    if not user_has_permission('edit_controllers'):
        return jsonify({'error': 'Permission denied'}), 403

    # silent=True 는 필수다. 본문(reason)은 선택인데, silent 없이 부르면 Flask 가
    # Content-Type 이 application/json 이 아닌 요청에 **415 를 던지고 뷰에 들어오지도
    # 않는다** — `or {}` 는 실행될 기회가 없다. 취소 버튼처럼 본문 없이 DELETE 만
    # 보내는 호출부가 정상인데도 실패한다(지도 위젯의 [예약 취소] 가 그랬다).
    data = request.get_json(silent=True) or {}
    from aot.tools.aot_data_tool_service import AoTDataToolService
    # 편집과 같은 이유로 로그인한 사람으로 묶는다.
    try:
        with write_scope.acting_as_current_user(tool='delete_schedule'):
            result = AoTDataToolService.delete_schedule_tool(
                job_id=str(job_id),
                reason=data.get('reason'),
            )
    except write_scope.WriteScopeDenied:
        return _scope_refused_response()
    if result.get('error'):
        status = 404 if 'not found' in result['error'].lower() else 400
        return jsonify(result), status
    return jsonify(result)


# @manual ai/scheduler#ai-proposals
@blueprint.route('/api/v1/scheduler/jobs/<int:job_id>/owner', methods=['POST'])
@login_required
def api_assign_job_owner(job_id):
    """책임자 없는 예약에 책임자를 지정한다 — 사용자 관리 권한(edit_users).

    사람을 책임자로 세우는 일은 그 사람의 권한으로 예약을 돌리게 하는
    일이라 사용자 관리와 같은 권한으로 막는다(설정 → 사용자와 같은 판정).
    새 책임자는 그 종류의 예약을 **만들 수 있는 역할**이어야 하고
    (`owner_role_denial` — 만드는 입구와 같은 권한), 그 사람으로 `job_denial`
    이 통과해야 한다. 아니면 403. 지정은 예약 감사 기록과 감사 로그에 남는다.
    """
    if not user_has_permission('edit_users', silent=True):
        return jsonify({'error': 'Permission denied'}), 403
    data = request.get_json(silent=True) or {}
    owner_uuid = data.get('user_id')
    if not isinstance(owner_uuid, str) or not owner_uuid.strip():
        return jsonify({'error': 'user_id is required'}), 400
    from aot.databases.models import User
    new_owner = User.query.filter(User.unique_id == owner_uuid.strip()).first()
    if new_owner is None:
        return jsonify({'error': 'User not found'}), 404
    meta = SchedulerJobMeta.query.get(job_id)
    if meta is None:
        return jsonify({'error': 'Job not found'}), 404
    try:
        with write_scope.acting_as_current_user(tool='assign_schedule_owner'):
            write_scope.enforce(meta)
    except write_scope.WriteScopeDenied:
        return _scope_refused_response()
    try:
        meta = AISchedulerService.assign_job_owner(
            job_id, new_owner, assigned_by=_current_user_row())
    except JobPermissionDenied as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 403
    except LookupError as e:
        return jsonify({'error': str(e)}), 404
    except ValueError as e:
        return jsonify({'error': str(e)}), 409
    from aot.utils import audit
    audit.audit_log('schedule.owner_assign', target_type='SchedulerJob',
                    target_id=meta.id, target_name=new_owner.name,
                    after={'owner': new_owner.name})
    return jsonify({'status': 'success', 'job_id': meta.id,
                    'owner': new_owner.name})


@blueprint.route('/api/v1/scheduler/jobs/<int:job_id>/location', methods=['GET'])
@login_required
def api_job_location(job_id):
    """Resolve (lat, lng) for a job's target_id, for the calendar widget's
    edit-modal map preview. Deliberately its own on-demand endpoint rather
    than a field on calendar_events' bulk feed — resolve_location_coords does
    up to ~8 DB lookups per call (GeoShape, then up to 7 device tables), fine
    for one job when its modal opens, but an N+1 storm across a month of
    events on every calendar refresh."""
    meta = SchedulerJobMeta.query.get(job_id)
    if meta is None:
        return jsonify({'error': 'Schedule not found'}), 404
    from aot.utils.device_tz import resolve_location_coords
    lat, lng = resolve_location_coords(meta.target_id)
    return jsonify({'lat': lat, 'lng': lng})


@blueprint.route('/api/v1/scheduler/calendar_events', methods=['GET'])
@login_required
def api_calendar_events():
    """Calendar-widget event feed — additive, NOT a replacement for
    /api/v1/scheduler/timeline (that one is consumed as-is by this page's own
    FullCalendar instance; changing its shape would risk breaking it).

    Unlike /timeline, this supports FullCalendar's own start/end range params
    (so a month view only pays for a month of rows) and a `sources` filter
    (comma-separated: 'schedule' | 'note' | 'notice' — see
    aot/utils/calendar_event_providers.py). Event titles are resolved
    content+location (never a raw target_id/UUID).

    세 소스를 한 피드로 합치는 이유: 저장 위치가 셋일 뿐 사용자에게는 같은
    것이다(문장 + 어디 + 언제). 실제로 경계가 양방향으로 새고 있다 —
    `action_type='note'` 인 일정과 `category='schedule'` 인 노트가 둘 다 있다.
    """
    from aot.utils.calendar_event_providers import CALENDAR_EVENT_PROVIDERS

    start = request.args.get('start')
    end = request.args.get('end')
    limit = request.args.get('limit', 500, type=int)
    # Optional bucket filter (ai|user|device) so the widget can show each AoT
    # category as its own toggle-able source. None = all buckets.
    category = request.args.get('category') or None
    requested_sources = [s.strip() for s in request.args.get('sources', 'schedule').split(',') if s.strip()]

    events = []
    for source in requested_sources:
        provider = CALENDAR_EVENT_PROVIDERS.get(source)
        if provider is None:
            # Unregistered source (e.g. a future 'notice'/'note' the frontend
            # already offers before the backend ships it) — ignore, not error,
            # so frontend/backend rollout doesn't have to be lockstep.
            continue
        try:
            events.extend(provider(start=start, end=end, limit=limit, category=category))
        except Exception:
            logger.exception("api_calendar_events: provider '%s' failed", source)

    return jsonify(events)


# @manual ai/scheduler#time-display
def _job_target_tz_name(job):
    """Resolve the IANA tz a job should display in (device-local — the
    confirmed anchor policy, docs/design/timezone-management.md §12).

    For mcp_tool_call jobs the physical device lives in
    params.arguments.device_id (target_id is the MCP server, which has no
    location); otherwise target_id is the device/shape itself. Falls back to
    the system tz (resolve_location_tz's own chain) when nothing resolves.
    """
    from aot.utils.timekit import tz_of
    tid = job.target_id
    try:
        if job.action_type == 'mcp_tool_call' and job.params_json:
            args = (json.loads(job.params_json) or {}).get('arguments') or {}
            tid = args.get('device_id') or tid
    except Exception:
        pass
    try:
        return str(tz_of(tid))
    except Exception:
        return 'UTC'


# @manual ai/scheduler#timeline-device-timeline
@blueprint.route('/api/v1/scheduler/timeline', methods=['GET'])
@login_required
def api_timeline_events():
    """Return jobs formatted for FullCalendar."""
    # 페이지 목록과 **같은 기본값**을 쓴다 — 목록에서 숨긴 것이 달력에는
    # 그대로 뜨면 두 화면이 다른 말을 한다.
    _tl = SchedulerJobMeta.query.filter(
        SchedulerJobMeta.state.in_([JOB_STATE_DRAFT, JOB_STATE_PENDING, 'RUNNING', JOB_STATE_COMPLETED])
    )
    if request.args.get('show_automated') not in ('1', 'true', 'True'):
        _tl = _tl.filter(SchedulerJobMeta.action_type != 'automated_fire')
    jobs = _tl.order_by(SchedulerJobMeta.created_at.desc()).limit(200).all()

    events = []
    _names = _resolve_target_names(j.target_id for j in jobs)
    for j in jobs:
        tz_name = _job_target_tz_name(j)
        # 달력 제목은 사람 말이다 — 예전에는 "control_output: 3f2a9c1e"(대상 UUID 앞
        # 8자)였다. 목록 카드와 같은 풀이(_enrich_job_display)를 쓴다.
        _enrich_job_display(j, names=_names)
        title = j.display_content or ''
        if j.display_location:
            title = f"{title} · {j.display_location}" if title else j.display_location
        event = {
            'id': j.id,
            'title': title,
            # UTC+offset ISO so FullCalendar places the event at the correct
            # absolute instant. Previously .isoformat() on a naive-UTC column
            # emitted no offset → FullCalendar read it as browser-local and
            # shifted every event by the viewer's UTC offset.
            'start': iso_utc(j.schedule_time or j.created_at),
            'className': _state_to_css_class(j.state),
            'extendedProps': {
                'state': j.state,
                'proposed_by': j.proposed_by,
                'reasoning': j.reasoning or '',
                'action_type': j.action_type,
                'priority': j.priority,
                'tz': tz_name,   # device-local tz for display/labeling
            }
        }
        # 상태 색은 className(fc-event-draft 등)과 scheduler.css 의 토큰이 정한다 —
        # 여기서 고정색을 인라인으로 넣으면 CSS 가 !important 없이 이길 수 없다.
        events.append(event)
    return jsonify(events)


# @manual ai/scheduler#time-display
def _serialize_job(meta):
    """Serialize SchedulerJobMeta to dict."""
    # Device-local (anchor tz) view of schedule_time, alongside the legacy
    # system-tz `schedule_time` kept for back-compat. §6·§7
    anchor = getattr(meta, 'anchor_tz', None)
    if not anchor and meta.target_id and meta.target_id != 'none':
        try:
            anchor = str(_job_target_tz_name(meta))
        except Exception:
            anchor = None
    schedule_local = None
    if meta.schedule_time and anchor:
        try:
            from aot.utils.timekit import to_tz
            schedule_local = to_tz(meta.schedule_time, anchor).isoformat()
        except Exception:
            schedule_local = None
    return {
        'id': meta.id,
        'unique_id': meta.unique_id,
        'action_type': meta.action_type,
        'target_id': meta.target_id,
        'params': json.loads(meta.params_json) if meta.params_json else {},
        'schedule_time': iso_at(meta.schedule_time, FARM),  # tz: UTC→user_tz for display (legacy)
        'schedule_time_local': schedule_local,  # device-local (anchor tz) ISO
        'anchor_tz': anchor,
        'anchor_source': getattr(meta, 'anchor_source', None),  # 'system' = 위치 몰라 추정
        'schedule_cron': json.loads(meta.schedule_cron) if meta.schedule_cron else None,
        'proposed_by': meta.proposed_by,
        'reasoning': meta.reasoning,
        'approval_required': meta.approval_required,
        'priority': meta.priority,
        'state': meta.state,
        'decided_by': meta.decided_by,
        'decided_at': iso_utc(meta.decided_at),    # UTC+offset ISO; client renders in viewer tz
        'user_feedback': meta.user_feedback,
        'executed_at': iso_utc(meta.executed_at),  # UTC+offset ISO; client renders in viewer tz
        'execution_result': meta.execution_result,
        'created_at': iso_utc(meta.created_at)     # UTC+offset ISO; client renders in viewer tz
    }


# @manual ai/scheduler#timeline-device-timeline
def _state_to_css_class(state):
    """Map job state to CSS class for FullCalendar events."""
    mapping = {
        'DRAFT': 'fc-event-draft',
        'PENDING': 'fc-event-pending',
        'RUNNING': 'fc-event-running',
        'COMPLETED': 'fc-event-completed',
        'FAILED': 'fc-event-failed',
        'ARCHIVED': 'fc-event-archived'
    }
    return mapping.get(state, '')
