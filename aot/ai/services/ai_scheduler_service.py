# coding=utf-8
"""
AISchedulerService - APScheduler integration for AI-driven task scheduling.

Manages the lifecycle of scheduled jobs including AI-proposed drafts,
human approval workflow, and persistent job storage via SQLAlchemyJobStore.
"""
import logging
import json
import re
import threading
import uuid
import pytz
from datetime import datetime, timezone, timedelta
from aot.utils.timekit import utc_now
from aot.utils.timekit import to_tz, FARM

from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.events import EVENT_JOB_EXECUTED, EVENT_JOB_ERROR, EVENT_JOB_MISSED

from aot.config import DATABASE_PATH
from aot.aot_flask.extensions import db
from aot.utils.execution_context import set_execution_context, clear_execution_context

logger = logging.getLogger(__name__)


# Scheduler DB is separate from main aot.db to avoid lock contention
SCHEDULER_DB_PATH = f'sqlite:///{DATABASE_PATH}/aot_scheduler.db'

# Job state constants
class JobPermissionDenied(PermissionError):
    """이 사람은 이 예약을 만들거나 승인할 수 없다(역할·그룹 스코프)."""


class InactiveOwner(ValueError):
    """꺼진 계정은 예약의 책임자가 될 수 없다."""


#: 사람 작업(`action_type='human'`)을 만들고·고치고·지우는 역할 권한.
#: 편집자(제어) 이상만 — 그 아래 역할은 보기만 한다(2026-09-23 결정). "보기
#: 전용인데 이것만은 된다" 는 예외가 현장 작업자를 헷갈리게 해서, 지도·노트·
#: 스케줄러·AI 도구·구글 달력 가져오기가 모두 이 한 값을 본다.
# @manual ai/scheduler#ai-proposals
HUMAN_TASK_PERMISSION = 'edit_controllers'
# @manual-end


# @manual ai/scheduler#job-states
JOB_STATE_DRAFT = 'DRAFT'
JOB_STATE_PENDING = 'PENDING'
JOB_STATE_RUNNING = 'RUNNING'
JOB_STATE_COMPLETED = 'COMPLETED'
JOB_STATE_FAILED = 'FAILED'
JOB_STATE_ARCHIVED = 'ARCHIVED'

JOB_STATES = [
    JOB_STATE_DRAFT, JOB_STATE_PENDING, JOB_STATE_RUNNING,
    JOB_STATE_COMPLETED, JOB_STATE_FAILED, JOB_STATE_ARCHIVED
]
# @manual-end

# Singleton instances
_scheduler = None
_flask_app = None
_last_fired_at = {}  # For throttling: { 'trigger_id': timestamp }



def get_scheduler():
    """Return the global scheduler instance, creating it if needed."""
    global _scheduler
    if _scheduler is None:
        import logging as _logging
        _logging.getLogger('apscheduler.executors').setLevel(_logging.WARNING)
        _scheduler = BackgroundScheduler(
            timezone=pytz.utc,  # APScheduler requires a pytz tz (has .localize/.normalize); stdlib timezone.utc is rejected
            # Explicit UTC — without this, APScheduler defaults to the OS/system-local
            # tz (tzlocal) for any naive datetime/cron field it's given. Storage
            # convention here is naive-UTC everywhere; tz_utils.py's docstring assumes
            # "Docker container timezone is always treated as UTC", but that's not
            # guaranteed (this dev box's OS tz is Asia/Seoul) — pin it instead of
            # hoping the OS matches, so a naive schedule_time is never misfired ~9h off.
            jobstores={
                'default': SQLAlchemyJobStore(url=SCHEDULER_DB_PATH)
            },
            job_defaults={
                'coalesce': True,
                'max_instances': 1,
                'misfire_grace_time': 300
            }
        )
        _scheduler.add_listener(_job_event_listener, EVENT_JOB_EXECUTED | EVENT_JOB_ERROR)
        # 건너뛴 실행(misfire)도 들어야 한다. 예전에는 EXECUTED|ERROR 만 들어서,
        # 앱이 misfire_grace_time 보다 오래 내려가 있으면 그 예약은 **한 번도
        # 돌지 않고 조용히 사라졌다** — meta 행은 PENDING(1회성) 이나 직전 실행의
        # COMPLETED(반복) 로 남아 아무도 누락을 알아채지 못한다.
        _scheduler.add_listener(_job_missed_listener, EVENT_JOB_MISSED)
    return _scheduler


def _ai_scheduler_mcp_health_job():
    """Background job to check health of all activated MCP servers.

    Skipped unless AI background operation is active (ai_runtime_state
    .ai_background_active: AI enabled AND started AND at least one activated
    agent) — no AI code path can reach MCP tools otherwise, so probing servers
    (and keeping their subprocesses warm) is wasted work. Any live subprocesses
    are torn down on the transition so OFF means OFF.
    """
    from aot.ai.services.mcp_bridge_service import MCPBridgeService
    global _flask_app
    if not _flask_app:
        logger.error("[027_STEP_1] MCP health job called without _flask_app")
        return

    with _flask_app.app_context():
        try:
            from aot.ai.services import ai_runtime_state
            if not ai_runtime_state.ai_background_active():
                # Tear down any subprocesses left running from a prior ON window
                if getattr(MCPBridgeService, '_instances', None):
                    try:
                        MCPBridgeService.shutdown_all()
                        logger.debug(
                            "[027_STEP_1] %s — MCP bridge subprocesses shut down",
                            ai_runtime_state.background_skip_reason())
                    except Exception as _sd_err:
                        logger.warning(f"[027_STEP_1] MCP shutdown_all failed: {_sd_err}")
                return

            MCPBridgeService.health_check_all()
        except Exception as e:
            logger.error(f"[027_STEP_1] Error in MCP health check job: {e}")


# Last error reported per source, so a stuck one says it once instead of once
# per interval. { source_id: "joined error text" }
_context_sync_last_error = {}


def _prune_orphan_jobs(scheduler, prefix, live_ids, tag):
    """Drop per-entity jobs whose entity is no longer active.

    The jobstore is persistent, so deactivating a source/connection leaves its
    job behind. That used to be self-healing — the job noticed on its next fire
    and removed itself — but the runtime gate now returns *before* that check
    whenever AI is stopped, which is precisely when the job would otherwise sit
    there firing forever with nothing to do.
    """
    try:
        for job in scheduler.get_jobs():
            if not job.id.startswith(prefix):
                continue
            if job.id[len(prefix):] in live_ids:
                continue
            scheduler.remove_job(job.id)
            logger.info("%s Removed orphan job %s (entity inactive/deleted)", tag, job.id)
    except Exception as exc:
        logger.warning("%s Orphan job prune failed: %s", tag, exc)


# 데몬이 잡스토어를 다시 읽게 만드는 심박. 하는 일이 없다.
#
# **AI 잡이 아니라서 _OWNED_JOB_IDS 에 넣지 않는다.** AI 를 꺼도 사용자 예약은
# 실행돼야 하고, 그러려면 다른 프로세스가 넣은 잡을 데몬이 알아채야 한다.
_HEARTBEAT_JOB_ID = 'scheduler_heartbeat'
_HEARTBEAT_SEC = 60


def _scheduler_heartbeat():
    """하는 일 없음 — 데몬 스케줄러를 깨워 잡스토어를 다시 읽게 한다."""


# init_app 이 등록하는 잡 전부. **끄는 길**이 이 목록에 달려 있다 — 새 잡을
# 여기 안 적으면, 그 잡은 한번 등록된 뒤 스위치를 꺼도 지울 수 없게 된다.
_OWNED_JOB_IDS = (
    'ai_scheduler_mcp_health',
    'ai_scheduler_weather_summary',
    'ai_scheduler_user_string_translation',
    'ai_scheduler_context_broadcast',
    'ai_scheduler_realtime_alert_check',
    'tier_reclassification',
    'audit_log_purge',
)
# 엔티티마다 하나씩 생기는 잡들(소스·연결 수만큼). id 를 미리 셀 수 없어
# 접두사로 지운다.
_OWNED_JOB_PREFIXES = ('context_source_sync_', 'calendar_sync_')


def _remove_owned_jobs(scheduler):
    """이 서비스가 등록하는 잡을 전부 지운다.

    잡스토어가 DB 영속이라 **등록을 건너뛰는 것만으로는 꺼지지 않는다.**
    예전에 켜져 있을 때 저장된 잡이 그대로 남아 스위치와 무관하게 계속
    깨어난다(실측 2026-09-08: ai_enabled 를 끄고 재시작해도 잡 10개가 전부
    생존, 다음 실행 시각까지 잡혀 있었다). 스위치를 끄는 길이 실제로
    있어야 한다.
    """
    def _ids():
        try:
            return {j.id for j in scheduler.get_jobs()}
        except Exception:
            return set()

    before = _ids()
    for jid in _OWNED_JOB_IDS:
        try:
            scheduler.remove_job(jid)
        except Exception:
            pass                      # 원래 없으면 그만이다
    try:
        for job in list(scheduler.get_jobs()):
            if job.id.startswith(_OWNED_JOB_PREFIXES):
                scheduler.remove_job(job.id)
    except Exception as exc:
        logger.warning('[AIScheduler] 잡 정리 실패: %s', exc)
    # 실제로 사라진 것만 센다 — remove_job 은 없는 id 에 예외를 올리는 구현도
    # 있고 조용히 지나가는 구현도 있어, 호출 횟수로 세면 숫자가 거짓이 된다.
    return len(before - _ids())


# @ANCHOR: CONTEXT_SOURCE_SYNC_JOB_FUNC
def _context_source_sync_job(source_id):
    """
    Background job: sync a single AIContextSource by source_id.
    Runs inside Flask app context so DB and extensions are available.
    Delegates to sync_source() which handles last_synced_at / last_sync_status updates.

    Skipped unless AI autonomy is on (ai_runtime_state.ai_autonomy_enabled: AI
    enabled AND started). Pulling external data into the AI context is exactly
    the "AI works on its own" behaviour the start switch governs — no model is
    called, so ai_background_active (which also demands an agent) would be too
    strict.
    """
    global _flask_app
    if not _flask_app:
        logger.error("[ContextSourceSync] Job called without _flask_app, source_id=%s", source_id)
        return

    with _flask_app.app_context():
        try:
            from aot.ai.services import ai_runtime_state
            if not ai_runtime_state.ai_autonomy_enabled():
                logger.debug("[ContextSourceSync] %s — source_id=%s skipped",
                             ai_runtime_state.background_skip_reason(), source_id)
                return

            from aot.ai.services.context_source_service import sync_source
            messages = sync_source(source_id)
            if messages.get("error"):
                # Source gone/deactivated is an expected, self-healing condition — drop the
                # recurring job so it stops firing; log at INFO, not WARNING (was noise).
                if any("not found or inactive" in e for e in messages["error"]):
                    job_id = f'context_source_sync_{source_id}'
                    _context_sync_last_error.pop(source_id, None)
                    try:
                        get_scheduler().remove_job(job_id)
                        logger.info("[ContextSourceSync] Removed stale job %s (source inactive/deleted)", job_id)
                    except Exception:
                        pass
                else:
                    # Real sync failure — loud once. A misconfigured source (no
                    # file_path, no API key) fails identically every interval and
                    # will not fix itself; repeating it hourly buries the log
                    # without telling anyone anything new. A *changed* error is
                    # new information, so it gets its own warning.
                    text = '; '.join(messages["error"])
                    if _context_sync_last_error.get(source_id) == text:
                        logger.debug("[ContextSourceSync] source_id=%s still failing: %s",
                                     source_id, text)
                    else:
                        _context_sync_last_error[source_id] = text
                        logger.warning(
                            "[ContextSourceSync] source_id=%s errors: %s "
                            "(repeats logged at DEBUG until this changes)",
                            source_id, messages["error"])
            else:
                if _context_sync_last_error.pop(source_id, None):
                    logger.info("[ContextSourceSync] source_id=%s recovered", source_id)
                logger.debug("[ContextSourceSync] source_id=%s synced successfully", source_id)
        except Exception as exc:
            logger.exception("[ContextSourceSync] Unhandled error for source_id=%s: %s", source_id, exc)


# @ANCHOR: CALENDAR_SYNC_JOB_FUNC
def _calendar_sync_job(connection_id):
    """Background job: two-way sync one UserCalendarConnection (Google Calendar).
    Runs inside app context; delegates to calendar_sync_service.sync_connection
    which handles token refresh + last_synced_at/status.

    Skipped unless AI autonomy is on (ai_runtime_state.ai_autonomy_enabled: AI
    enabled AND started), same gate as the context-source sync: OFF means
    nothing in the AI scheduler moves on its own. Connecting a calendar does not
    by itself start the sync — the AI service has to be running too.
    """
    global _flask_app
    if not _flask_app:
        logger.error("[CalendarSync] Job called without _flask_app, connection_id=%s", connection_id)
        return
    with _flask_app.app_context():
        try:
            from aot.ai.services import ai_runtime_state
            if not ai_runtime_state.ai_autonomy_enabled():
                logger.debug("[CalendarSync] %s — connection_id=%s skipped",
                             ai_runtime_state.background_skip_reason(), connection_id)
                return

            from aot.ai.services.calendar_sync_service import sync_connection
            messages = sync_connection(connection_id)
            if messages.get("error"):
                if any("not found or inactive" in e for e in messages["error"]):
                    job_id = f'calendar_sync_{connection_id}'
                    try:
                        get_scheduler().remove_job(job_id)
                        logger.info("[CalendarSync] Removed stale job %s (connection inactive/deleted)", job_id)
                    except Exception:
                        pass
                else:
                    logger.warning("[CalendarSync] connection_id=%s errors: %s", connection_id, messages["error"])
            else:
                pull = messages.get("pull") or {}
                if pull.get("skipped") or pull.get("refused"):
                    # 화면에는 연결 상태(last_sync_status)로 남는다 — 로그에도 남긴다.
                    logger.warning("[CalendarSync] connection_id=%s import restricted: %s",
                                   connection_id, pull)
                else:
                    logger.debug("[CalendarSync] connection_id=%s synced: %s", connection_id, messages)
        except Exception as exc:
            logger.exception("[CalendarSync] Unhandled error for connection_id=%s: %s", connection_id, exc)


def ensure_calendar_sync_job(connection_id, interval_min=15, run_soon=True):
    """Register/refresh the per-connection Google Calendar sync job. Called on
    connect so a new link starts syncing without waiting for an app restart.
    run_soon schedules a first fire ~10s out for immediate feedback. Best-effort:
    a failure here is logged, not raised (the startup registration is the
    backstop)."""
    try:
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        kwargs = dict(
            func=_calendar_sync_job,
            args=[connection_id],
            trigger='interval',
            minutes=max(1, int(interval_min or 15)),
            id=f'calendar_sync_{connection_id}',
            coalesce=True,
            max_instances=1,
            replace_existing=True,
        )
        if run_soon:
            kwargs['next_run_time'] = _dt.now(_tz.utc) + _td(seconds=10)
        get_scheduler().add_job(**kwargs)
        return True
    except Exception as exc:
        logger.warning("[CalendarSync] ensure_calendar_sync_job failed for %s: %s", connection_id, exc)
        return False


def remove_calendar_sync_job(connection_id):
    """Drop the per-connection sync job on disconnect. Best-effort."""
    try:
        get_scheduler().remove_job(f'calendar_sync_{connection_id}')
        return True
    except Exception:
        return False


# @ANCHOR: AI_SCHEDULER_WEATHER_SUMMARY  [2026-03-24 — 001_WEATHER_LOGIC_UPGRADE patch_4]
def _weather_summary_job():
    """
    Background job: generate a structured Weather Summary Note every 6 hours.
    Stores result in Notes(category='ai_weather_summary') for instant context
    retrieval by the AI without triggering real-time data queries.
    """
    global _flask_app
    if not _flask_app:
        logger.error("[WeatherSummary] Job called without _flask_app")
        return

    with _flask_app.app_context():
        try:
            from aot.databases.models import Input, Notes
            from aot.ai.services.ai_doc_service import AiDocService
            from aot.ai.services.ai_action_service import AIActionService
            from aot.ai.services import ai_runtime_state
            from aot.aot_flask.extensions import db

            # Skip unless AI background operation is active — this job produces
            # AI output, so it has nothing to do without a started service and
            # at least one activated agent.
            if not ai_runtime_state.ai_background_active():
                logger.debug("[WeatherSummary] %s — skipping",
                             ai_runtime_state.background_skip_reason())
                return

            # 1. Identify weather-tagged input devices
            all_inputs = Input.query.filter_by(is_activated=True).all()
            weather_inputs = [
                inp for inp in all_inputs
                if AiDocService.classify_weather_device(inp.name, getattr(inp, 'notes', '') or '')
            ]

            if not weather_inputs:
                logger.debug("[WeatherSummary] No weather devices found. Skipping.")
                return

            # 2. Fetch latest reading for each weather device
            readings = []
            for inp in weather_inputs:
                try:
                    res = AIActionService.execute_action(
                        'virtual_tool_call',
                        'system_internal',
                        {
                            'server_id': 'system_internal',
                            'tool_name': 'get_sensor_detail',
                            'arguments': {'unique_id': inp.unique_id, 'limit': 1},
                        }
                    )
                    if res.get('status') == 'success':
                        readings.append({
                            'device': inp.name,
                            'unique_id': inp.unique_id,
                            'data': res.get('data') or res.get('result'),
                        })
                except Exception as _exc:
                    logger.debug("[WeatherSummary] Failed to fetch %s: %s", inp.unique_id, _exc)

            if not readings:
                logger.warning("[WeatherSummary] No readings retrieved from weather devices.")
                return

            # 3. Compose summary note
            summary_lines = [f"[Weather Summary] Generated: {to_tz(utc_now(), FARM).strftime('%Y-%m-%d %H:%M')}"]
            for r in readings:
                summary_lines.append(f"  - {r['device']}: {r['data']}")
            summary_text = '\n'.join(summary_lines)

            # 4. Upsert: replace existing active summary to keep table lean
            existing = Notes.query.filter_by(
                category='ai_weather_summary', name='Weather Summary Note'
            ).first()
            if existing:
                existing.note = summary_text
            else:
                note = Notes(
                    name='Weather Summary Note',
                    note=summary_text,
                    category='ai_weather_summary',
                )
                db.session.add(note)
            db.session.commit()
            logger.info("[WeatherSummary] Summary updated with %d device(s).", len(readings))

        except Exception as exc:
            logger.error("[WeatherSummary] Job failed: %s", exc)


# @ANCHOR: REALTIME_ALERT_CHECK_JOB
# Per-scope cooldown tracker: scope_key -> last_alert datetime
_realtime_alert_last_sent: dict = {}
# scope_key -> (signature, level, sent_at) of the last alert actually sent
_realtime_alert_last_state: dict = {}
_realtime_alert_lock = threading.Lock()


def _realtime_alert_check_job() -> None:
    """
    Background job: lightweight, LLM-free threshold check for device anomalies.

    Runs every REALTIME_ALERT_CHECK_MINUTES (default 5 min).  Unlike the
    full context broadcast job this function never calls an AI model — it
    only evaluates rule-based thresholds via AIAnomalyDetector and pushes
    an admin email if a violation is detected and dedup rules allow it.

    Call Hierarchy
    --------------
    AISummaryService.gather_scope_data(scope_type='system')
      ↓
    AIAnomalyDetector._check_threshold_violations(current_data, previous_summary=None)
      ↓  (if violations at warning/critical level)
    NotificationService.send_anomaly_alert(...)  → email to admins (if SMTP set)
      (The in-app SSE toast path was removed 2026-07-19: it held a gthread
       worker per tab and starved the pool. Email is the only push channel.)

    Flood control: warning/critical only; the same violation set is re-sent
    only after REALTIME_ALERT_REPEAT_HOURS; a new/escalated set goes out at
    once, but never closer than REALTIME_ALERT_COOLDOWN_MINUTES.

    Parent  : APScheduler (interval trigger, period = REALTIME_ALERT_CHECK_MINUTES)
              registered inside AISchedulerService.init_app()
    Children: AISummaryService.gather_scope_data()
              AIAnomalyDetector._check_threshold_violations()
              NotificationService.send_anomaly_alert()
    """
    global _flask_app, _realtime_alert_last_sent
    if not _flask_app:
        return

    with _flask_app.app_context():
        try:
            from aot.config.mcp_config import REALTIME_ALERT_COOLDOWN_MINUTES
            from aot.ai.services.ai_summary_service import AISummaryService
            from aot.ai.services.ai_anomaly_detector import AIAnomalyDetector
            from aot.ai.services.notification_service import NotificationService
            from aot.ai.services import ai_runtime_state
            from datetime import datetime, timezone

            # Skip unless the AI service has been started. This one gates on
            # ai_autonomy_enabled, not ai_background_active: the check is
            # rule-based and calls no model, so an empty agent roster is no
            # reason to stop alerting. What must stop it is the operator
            # deciding the AI service isn't running.
            if not ai_runtime_state.ai_autonomy_enabled():
                logger.debug("[RealtimeAlert] AI 자율 작동 꺼짐 — skipping")
                return

            current_data = AISummaryService.gather_scope_data('system', None)
            violations = AIAnomalyDetector._check_threshold_violations(current_data, None)
            if not violations:
                return

            level = AIAnomalyDetector._determine_alert_level(violations)
            if level not in ('warning', 'critical'):
                return

            from aot.config.mcp_config import REALTIME_ALERT_REPEAT_HOURS

            scope_key = 'system:None'
            now = utc_now()
            signature = tuple(sorted(
                (v.get('type', ''), v.get('level', '')) for v in violations
            ))
            with _realtime_alert_lock:
                last = _realtime_alert_last_sent.get(scope_key)
                if last is not None:
                    elapsed_minutes = (now - last).total_seconds() / 60
                    if elapsed_minutes < REALTIME_ALERT_COOLDOWN_MINUTES:
                        logger.debug(
                            "[RealtimeAlert] cooldown active (%.1f / %d min), skip",
                            elapsed_minutes, REALTIME_ALERT_COOLDOWN_MINUTES,
                        )
                        return
                prev = _realtime_alert_last_state.get(scope_key)
                if prev is not None and prev[0] == signature:
                    if (now - prev[2]).total_seconds() / 3600 < REALTIME_ALERT_REPEAT_HOURS:
                        logger.debug("[RealtimeAlert] same violations already sent, skip")
                        return
                _realtime_alert_last_sent[scope_key] = now
                _realtime_alert_last_state[scope_key] = (signature, level, now)

            anomaly_results = {
                'anomaly_detected': True,
                'alert_level': level,
                'anomalies': violations,
            }
            result = NotificationService.send_anomaly_alert(
                anomaly_results=anomaly_results,
                scope_info={'scope_type': 'system', 'scope_id': None, 'scope_name': 'System'},
            )
            logger.warning(
                "[RealtimeAlert] %s: %s → email %s",
                level.upper(), violations[0].get('message', 'Threshold exceeded'),
                (result or {}).get('status'),
            )

        except Exception as exc:
            logger.error("[RealtimeAlert] Job failed: %s", exc, exc_info=True)


# @ANCHOR: CONTEXT_BROADCAST_JOB
def _context_broadcast_job() -> None:
    """
    Background job: build and broadcast a unified domain context snapshot
    to all active facilities on a configurable interval.

    Call Hierarchy (6-step sequence)
    ---------------------------------
    Step 1 — DomainContextLoader.get_all_active_facilities()
               Retrieve the list of facility IDs that have an active domain
               module registered in the facility registry.

    Step 2 — AIContextService.get_master_context(tier='standard')
               Fetch the current master context object (system-wide sensor
               readings, recent events, notes) used as the shared backdrop
               for all per-facility reasoning.

    Step 3 — DomainContextLoader.load_active_module(facility_id)
               For each facility returned in step 1, load its fully resolved
               domain module (YAML config + operational state).

    Step 4 — AISummaryService.get_summary_history(scope_type='facility', scope_id=facility_id, limit=CONTEXT_ACCUMULATION_DEPTH)
               Retrieve recent AI summary records up to
               CONTEXT_ACCUMULATION_DEPTH entries to provide temporal
               context for the reasoning engine.

    Step 5 — Forward the domain module into the summary prompt
               domain_module (crop/growth-stage/pest/weather, Step 3) is
               passed straight through as generate_system_summary's
               domain_context kwarg, which folds it into the same prompt as
               gather_scope_data's device/env_control data (see
               AISummaryService.generate_system_summary). master_context and
               summary_history are gathered above but NOT forwarded here —
               master_context is a system-wide capability snapshot with no
               facility-specific value for this prompt, and summary_history's
               deeper trend view beyond generate_system_summary's own
               get_latest_summary() call is a separate, not-yet-built
               improvement (see .local/plans/phase6_knowledge_digest_design.md
               multi-site addendum).

    Step 6 — AISummaryService.generate_system_summary(scope_type='facility', scope_id=facility_id, domain_context=domain_module)
               Persist the reasoning output as a new AISystemSummary record,
               making it available for future context retrieval cycles.

    Parent  : APScheduler (interval trigger, period = CONTEXT_BROADCAST_INTERVAL_HOURS)
              registered inside AISchedulerService.init_app()
    Children: DomainContextLoader.get_all_active_facilities()
              AIContextService.get_master_context(tier='standard')
              DomainContextLoader.load_active_module(facility_id)
              AISummaryService.get_summary_history(scope_type='facility', scope_id=facility_id, limit=CONTEXT_ACCUMULATION_DEPTH)
              AISummaryService.generate_system_summary(scope_type='facility', scope_id=facility_id, domain_context=domain_module)
    """
    global _flask_app
    if not _flask_app:
        logger.warning("[ContextBroadcast] _flask_app not set — skipping (no app context)")
        return

    # The entire job body must run inside an application context — get_master_context()
    # and the summary/domain queries below all touch the DB via Flask-SQLAlchemy.
    with _flask_app.app_context():
        from aot.ai.services import ai_runtime_state

        # Feature toggle check: skip unless AI background operation is active
        # (enabled AND started AND at least one activated agent), or when the
        # context-broadcast sub-toggle is off.
        _settings = ai_runtime_state.get_settings()
        if not ai_runtime_state.ai_background_active(_settings):
            logger.debug("[ContextBroadcast] %s — skipping",
                         ai_runtime_state.background_skip_reason(_settings))
            return
        if _settings.context_broadcast_enabled is False:
            logger.debug("[ContextBroadcast] Disabled via AI Settings — skipping")
            return

        from aot.ai.services.domain_context_loader import DomainContextLoader
        from aot.ai.services.ai_context_service import AIContextService
        from aot.ai.services.ai_summary_service import AISummaryService
        from aot.config.mcp_config import CONTEXT_ACCUMULATION_DEPTH

        try:
            # Step 1 — get all active facilities
            facilities = DomainContextLoader.get_all_active_facilities()
        except Exception as exc:
            logger.error("[ContextBroadcast] Step 1 failed: %s", exc)
            return

        try:
            # Step 2 — fetch master context once for all facilities
            master_context = AIContextService.get_master_context(tier='standard')
        except Exception as exc:
            logger.error("[ContextBroadcast] Step 2 failed: %s", exc)
            master_context = {}

        for facility_id in facilities:
            try:
                # Step 3 — load domain module for this facility
                domain_module = DomainContextLoader.load_active_module(facility_id)
            except Exception as exc:
                logger.error("[ContextBroadcast] Step 3 failed for %s: %s", facility_id, exc)
                continue

            try:
                # Step 4 — retrieve recent summary history
                summary_history = AISummaryService.get_summary_history(
                    scope_type='facility',
                    scope_id=facility_id,
                    limit=CONTEXT_ACCUMULATION_DEPTH,
                )
            except Exception as exc:
                logger.error("[ContextBroadcast] Step 4 failed for %s: %s", facility_id, exc)
                summary_history = []

            # Step 5 — domain_module (crop/growth-stage/pest/weather, Step 3) is
            # forwarded into the summary prompt below via domain_context.
            # master_context and summary_history are gathered but not
            # forwarded here — see the docstring's Step 5 note.
            _ = master_context, summary_history  # gathered above; not yet consumed (see docstring)

            try:
                # Step 6 — persist reasoning output as a new system summary
                AISummaryService.generate_system_summary(
                    scope_type='facility',
                    scope_id=facility_id,
                    domain_context=domain_module,
                )
            except Exception as exc:
                logger.error("[ContextBroadcast] Step 6 failed for %s: %s", facility_id, exc)


# @ANCHOR: TIER_RECLASSIFICATION_JOB
def _tier_reclassification_job() -> None:
    """
    Background job: periodic tier reclassification for adaptive document storage.

    Runs every hour (configurable via AdaptiveStorageSettings.reclassification_interval_hours).
    Queries documents due for tier evaluation, executes tier migration decisions,
    and logs all tier transition events.

    Call Hierarchy
    --------------
    Parent  : APScheduler (interval trigger, default 1 hour)
              registered inside AISchedulerService.init_app()
    Children: TierDecisionService.evaluate_and_log()
              TierMigrationService.migrate_document()

    @phase active
    """
    global _flask_app
    if not _flask_app:
        logger.warning("[TierReclassification] _flask_app not set — skipping job")
        return

    with _flask_app.app_context():
        try:
            from aot.ai.services.tier_decision_engine import TierDecisionEngine, TierDecisionService, TierMigrationService
            from aot.databases.models import Notes
            from aot.databases.models.tier_adaptive_storage import AdaptiveStorageSettings

            # Check if adaptive storage is enabled
            settings = AdaptiveStorageSettings.query.first()
            if not settings or not settings.enabled:
                logger.debug("[TierReclassification] Adaptive storage disabled — skipping job")
                return

            batch_size = settings.batch_size or 100

            # Get documents to evaluate (Notes model with tier field)
            documents = Notes.query.filter(
                Notes.is_archived == False
            ).limit(batch_size).all()

            evaluated = 0
            promotions = 0
            demotions = 0
            migrations = 0
            errors = 0

            for doc in documents:
                try:
                    # Determine current tier (default to 2 if not set)
                    current_tier = getattr(doc, 'tier', 2) or 2

                    # Evaluate tier
                    result = TierDecisionEngine.evaluate_tier(
                        document=doc,
                        access_history=None,  # TODO: pass actual access history
                        current_tier=current_tier,
                        document_type='notes'
                    )

                    # Log the decision
                    TierDecisionService.evaluate_and_log(
                        document=doc,
                        document_type='notes',
                        access_history=None,
                        current_tier=current_tier,
                        triggered_by='scheduled'
                    )

                    # Execute tier migration if needed
                    if result.should_promote and current_tier > 1:
                        target_tier = max(1, current_tier - 1)
                        migration_result = TierMigrationService.migrate_document(
                            document=doc,
                            target_tier=target_tier,
                            triggered_by='scheduled'
                        )
                        if migration_result['success']:
                            migrations += 1
                            promotions += 1

                    elif result.should_demote and current_tier < 3:
                        target_tier = min(3, current_tier + 1)
                        migration_result = TierMigrationService.migrate_document(
                            document=doc,
                            target_tier=target_tier,
                            triggered_by='scheduled'
                        )
                        if migration_result['success']:
                            migrations += 1
                            demotions += 1

                    evaluated += 1

                except Exception as doc_err:
                    logger.warning(f"[TierReclassification] Failed to evaluate doc {getattr(doc, 'unique_id', 'unknown')}: {doc_err}")
                    errors += 1

            logger.info(
                "[TierReclassification] Batch complete: evaluated=%d, migrations=%d, promotions=%d, demotions=%d, errors=%d",
                evaluated, migrations, promotions, demotions, errors
            )

        except Exception as exc:
            logger.error("[TierReclassification] Job failed: %s", exc, exc_info=True)


# @ANCHOR: AUDIT_LOG_PURGE_JOB
def _audit_log_purge_job() -> None:
    """Background job: drop audit rows past their retention period.

    Covers three tables, on two different retention clocks:

      - audit_log: config.AUDIT_LOG_RETENTION_DAYS (1 year — the minimum the
        personal-data safeguards standard requires for access records)
      - mcp_audit_log + mcp_confirmation: config.MCP_AUDIT_RETENTION_DAYS
        (90 days — AI tool call history, not an access record, and far
        higher volume)

    Without this the tables grow without bound. The MCP pair was left out of
    this job when it was written, so those two grew unbounded regardless of
    the "90일 보존" the model docstring claimed.

    Each table's purge swallows its own exceptions, so one failing does not
    stop the others.

    Module-level (not a closure) because APScheduler has to be able to
    reference the function by qualified name.
    """
    global _flask_app
    if not _flask_app:
        logger.warning("[AuditLogPurge] _flask_app not set — skipping job")
        return

    with _flask_app.app_context():
        try:
            from aot.utils.audit import purge_old_audit_logs, purge_old_mcp_logs

            deleted = purge_old_audit_logs()
            if deleted:
                logger.info("[AuditLogPurge] Removed %d expired audit entries", deleted)

            mcp_logs, mcp_confirms = purge_old_mcp_logs()
            if mcp_logs or mcp_confirms:
                logger.info("[AuditLogPurge] Removed %d expired MCP audit entries "
                            "and %d expired confirmations", mcp_logs, mcp_confirms)
        except Exception as exc:
            logger.error("[AuditLogPurge] Job failed: %s", exc, exc_info=True)

        # AI 카드(P1): 만료 행 정리 + 어느 행도 가리키지 않는 고아 파일 쓸기. 위 정리가
        # 실패해도 이쪽은 돌고, 이쪽이 실패해도 위는 이미 끝났다.
        try:
            from aot.utils import ai_screen_cards

            rows, orphans = ai_screen_cards.sweep()
            if rows or orphans:
                logger.info("[AuditLogPurge] AI cards: removed %d expired rows and "
                            "%d orphan files", rows, orphans)
        except Exception as exc:
            logger.error("[AuditLogPurge] AI card purge failed: %s", exc, exc_info=True)


def _user_string_translation_job() -> None:
    """Background job: 사용자 지정 이름을 UI 언어로 번역해 캐시에 채운다.

    두 가지를 한다 — DB 의 사용자 문자열 중 미등록분을 큐에 적재하고, 큐에 쌓인
    것을 배치로 번역한다. 대상 언어는 실제로 쓰이는 언어(사용자 계정 언어)로
    한정한다. 22개 언어를 전부 미리 채우는 것은 낭비다.

    이름은 유한하고 거의 변하지 않으므로, 초기 채움이 끝나면 이 잡은 대부분
    아무 일도 하지 않는다.

    docs/design/user-string-live-translation.md
    """
    global _flask_app
    if not _flask_app:
        return

    with _flask_app.app_context():
        try:
            from aot.ai.services import user_string_translator as ust
            # 수집(sync_sources)은 DB 만 읽으므로 AI 가 없어도 의미가 있다 —
            # 관리 화면에서 사람이 채울 목록이 된다. 번역(run_batch)만 엔진을
            # 요구하고, 없으면 그 안에서 조용히 반환한다.
            if not ust.is_enabled():
                return

            from aot.config import LANGUAGES
            from aot.databases.models import User

            # 실제로 쓰이는 언어만 채운다.
            langs = set()
            try:
                for (lang,) in User.query.with_entities(User.language).all():
                    if lang and lang in LANGUAGES:
                        langs.add(lang)
            except Exception:
                pass
            if not langs:
                return

            for lang in sorted(langs):
                added = ust.sync_sources(lang)
                result = ust.run_batch(target_lang=lang)
                if added or result.get('translated'):
                    logger.info(
                        "[UserStringTranslation] %s: queued %d, translated %d, "
                        "remaining %d", lang, added, result.get('translated', 0),
                        result.get('remaining', 0))
        except Exception as exc:
            logger.error("[UserStringTranslation] Job failed: %s", exc,
                         exc_info=True)


#: 한 번에 셀 건너뛴 회차의 상한 — 분 단위 반복이 며칠 내려가 있었어도 루프가 길어지지 않게.
_MAX_SKIPPED_COUNT = 10000


def _skipped_fire_times(trigger, previous_run, this_run):
    """`previous_run` 과 `this_run` 사이(양끝 제외)에 예정돼 있던 회차들.

    `coalesce=True` 는 앱이 내려가 있던 동안 밀린 회차를 **마지막 하나만** 실행하고
    나머지는 이벤트 없이 버린다 — `EVENT_JOB_MISSED` 도 안 난다(검토 S-6,
    2026-12-19). 실행 횟수는 그대로 두고(합쳐 한 번이 의도다) 버려진 회차를
    기록하려고 센다. 모르면 빈 목록이다.
    """
    if trigger is None or previous_run is None or this_run is None:
        return []
    try:
        from aot.utils.timekit import parse_utc
        prev = parse_utc(previous_run)
        this = parse_utc(this_run)
    except Exception:
        return []
    out = []
    # `previous_run` 은 실제 실행 시각(executed_at)이라 예정 시각보다 조금 늦다.
    # 첫 회차는 previous_fire_time=None 으로 트리거 자체 격자에서 찾는다.
    t_prev = None
    t_now = prev + timedelta(microseconds=1)
    while len(out) < _MAX_SKIPPED_COUNT:
        try:
            nxt = trigger.get_next_fire_time(t_prev, t_now)
        except Exception:
            return out
        if nxt is None or parse_utc(nxt) >= this:
            break
        out.append(nxt)
        t_prev = nxt
        t_now = nxt + timedelta(microseconds=1)
    return out


def _skipped_runs_note(job_id, scheduled_run_time):
    """직전 실행 이후 합쳐져 버려진 회차가 있으면 맨 앞에 붙일 한 줄, 없으면 ''."""
    try:
        from aot.databases.models.scheduler import SchedulerJobMeta
        meta_id = int(str(job_id).replace('scheduler_meta_', ''))
        meta = SchedulerJobMeta.query.get(meta_id)
        previous = getattr(meta, 'executed_at', None) if meta else None
        job = _scheduler.get_job(job_id) if _scheduler else None
        skipped = _skipped_fire_times(getattr(job, 'trigger', None),
                                      previous, scheduled_run_time)
    except Exception:
        logger.debug("Job %s: skipped-run count unavailable", job_id, exc_info=True)
        return ''
    if not skipped:
        return ''
    logger.error("Job %s: %d earlier scheduled run(s) were skipped while the app "
                 "was down (first %s, last %s) — only the latest ran",
                 job_id, len(skipped), skipped[0], skipped[-1])
    return (f"MISSED {len(skipped)} earlier run(s): {skipped[0]} .. {skipped[-1]} "
            f"were NOT executed (app down; coalesced) | ")


def _job_event_listener(event):
    """Handle job execution results and update metadata."""
    from aot.ai.services.ai_scheduler_service import AISchedulerService, _flask_app
    if not _flask_app:
        logger.error("Job event listener called without _flask_app")
        return

    with _flask_app.app_context():
        try:
            # 앞에 붙인다 — 결과 문자열은 2000자에서 잘린다(update_job_state).
            _missed = _skipped_runs_note(
                event.job_id, getattr(event, 'scheduled_run_time', None))
            if event.exception:
                logger.error(f"Job {event.job_id} failed: {event.exception}")
                AISchedulerService.update_job_state(event.job_id, JOB_STATE_FAILED,
                                                    execution_result=_missed + str(event.exception))
            else:
                # 예외가 없다고 실행된 것이 아니다. MCP 도구는 승인 게이트에 걸리면
                # 예외 대신 {"status":"pending_approval", ... "It was NOT executed"}
                # 를 정상 반환한다. 그걸 그대로 COMPLETED 로 적으면 **한 번도 켜지지
                # 않은 예약이 성공으로 기록**된다 — 2026-08-13 지도 위젯 예약 6건이
                # 전부 정시에 트리거되고도 장치를 켜지 못한 채 COMPLETED 였다.
                # 승인 큐에는 아무도 답할 수 없는 pending 확인요청만 쌓였다.
                _rv = event.retval
                _not_run = AISchedulerService._retval_indicates_not_executed(_rv)
                if _not_run:
                    logger.error("Job %s fired on time but did NOT execute: %s",
                                 event.job_id, _not_run)
                    AISchedulerService.update_job_state(
                        event.job_id, JOB_STATE_FAILED,
                        execution_result=f"{_missed}NOT EXECUTED: {_not_run} | {_rv}")
                else:
                    logger.debug(f"Job {event.job_id} completed")
                    AISchedulerService.update_job_state(event.job_id, JOB_STATE_COMPLETED,
                                                        execution_result=_missed + str(_rv))
        except Exception as e:
            logger.exception(f"Error in job event listener for {event.job_id}: {e}")


def _job_missed_listener(event):
    """건너뛴 실행(EVENT_JOB_MISSED)을 눈에 보이는 실패로 남긴다.

    APScheduler 는 예정 시각이 misfire_grace_time 을 넘어서야 잡을 집으면
    실행하지 않고 이 이벤트만 낸다(앱이 내려가 있었거나, 잡스토어가 밀렸거나,
    같은 잡이 max_instances 로 겹쳤을 때). 아무도 듣지 않으면:
      - 1회성 예약: meta 는 PENDING 인 채로 영원히 남고 APScheduler 잡은 사라진다.
      - 반복(cron) 예약: 직전 성공의 COMPLETED 가 그대로 남아 **이번 회차가
        건너뛰어진 사실이 어디에도 없다.**
    두 경우 다 화면상 '문제 없음'으로 보이는 미실행이다.
    """
    from aot.ai.services.ai_scheduler_service import AISchedulerService, _flask_app
    if not _flask_app:
        logger.error("Job missed listener called without _flask_app")
        return
    with _flask_app.app_context():
        try:
            _when = getattr(event, 'scheduled_run_time', None)
            logger.error("Job %s MISSED its scheduled run at %s — it did NOT execute",
                         event.job_id, _when)
            AISchedulerService.update_job_state(
                event.job_id, JOB_STATE_FAILED,
                execution_result=(f"NOT EXECUTED: misfire — scheduled run at {_when} was "
                                  f"skipped (app down or past misfire_grace_time)"))
        except Exception as e:
            logger.exception(f"Error in job missed listener for {event.job_id}: {e}")


class AISchedulerService:
    """
    Service layer for managing scheduled jobs with Human-AI collaboration.
    Draft jobs proposed by AI require human approval before being promoted
    to PENDING state and actually scheduled in APScheduler.

    @phase active
    @stability stable
    @dependency SchedulerJobMeta
    """

    # 도구가 "실행하지 않았다" 고 말하는 응답을 판별한다.
    #
    # 예외를 던지지 않는 미실행이 여러 형태로 온다:
    #   - 승인 게이트: {"status":"pending_approval", "reason_code":"awaiting_user", ...}
    #   - 내부 오류를 감싼 성공: {"status":"success","result":{... "status":"error" ...}}
    # MCP 응답은 result.content[].text 안에 JSON 문자열이 한 겹 더 들어 있어서
    # 상위 status 만 보면 전부 success 로 보인다. 그래서 문자열까지 훑는다 —
    # 구조가 바뀌어도 조용히 통과하지 않는 쪽을 택한다(과소탐지보다 과대탐지).
    _NOT_RUN_MARKERS = (
        'pending_approval', 'awaiting_user', 'was NOT executed',
        'LEGACY_BLOCKED', 'requires_approval', 'not_executed',
        # 승인 게이트의 거부 어휘. gate() 는 승인 대기 말고도 여러 이유로
        # "실행하지 않음"을 돌려주는데, 그 응답에는 'pending_approval' 이 없다:
        #   insufficient_role · write_disabled · rate_limited · user_declined ·
        #   confirmation_expired/rejected/params_mismatch/already_used …
        # 전부 status='refused' 다. 이 줄들이 없으면 레이트 리밋에 걸린 예약이
        # 그대로 COMPLETED 로 기록된다.
        'insufficient_role', 'write_disabled', 'rate_limited', 'user_declined',
        'confirmation_not_found', 'confirmation_tool_mismatch',
        'confirmation_already_used', 'confirmation_rejected',
        'confirmation_expired', 'confirmation_params_mismatch',
        'needs_disambiguation',
        # 승인 경로의 그룹 스코프 거부(2026-09-18) — 승인자가 대상 장치의
        # 그룹 밖이면 `_decide()` 가 이 reason_code 로 거부하고 실행하지
        # 않는다. `_scope_denies()`(위, §8-7 발화 시점 재검사)와는 다른
        # 자리지만 같은 뜻이라, 둘 다 "미실행"으로 잡아야 한다.
        'group_scope_denied',
        # 승인되지 않았거나 승인자가 기록되지 않은 요청(`execute_approved`).
        'not_approved',
        # 승인 상태 전이 선점 실패(2026-10-08) — 다른 요청이 먼저 결정했거나
        # 지금 실행 중이다. 어느 쪽이든 **이번 호출은** 실행하지 않았다.
        'already_decided', 'confirmation_in_progress',
        # 승인 뒤 대상이 지워졌거나 바뀌어 실행하지 않음(도메인 틀, 2026-10-13
        # — docs/design/mcp-domain-surface.md §9-2).
        'target_changed',
    )

    # AoT MCP 서버가 **모든** tools/call 응답에 찍는 단일 판정 축
    # (mcp_safety_gate.CALL_STATES / aot_mcp_server._execute_tool).
    # 도구별 status 어휘(created/modified/placed…12종)를 몰라도 "이번 호출에서
    # 실제로 돌았는가"만 답한다. 문자열 마커보다 이쪽이 정본이다.
    _EXECUTED_CALL_STATES = frozenset({'executed', 'already_executed'})
    _CALL_STATE_RE = re.compile(r'["\']call_state["\']\s*:\s*["\']([a-z_]+)["\']')
    _IS_ERROR_RE = re.compile(r'["\']isError["\']\s*:\s*(?:True|true)')

    @staticmethod
    def job_owner_uuid(meta_id):
        """예약의 책임자(`SchedulerJobMeta.user_id`)의 uuid. 없으면 None.

        None 이면 **시스템 예약**이다 — 사람이 만든 적도, 사람이 승인한 적도
        없는 행(함수·데몬·백그라운드 AI 가 만든 것, 이 규칙 이전의 기존 예약).
        사람이 승인하면 `approve_job` 이 승인자를 책임자로 적으므로 그 뒤로는
        None 이 아니다. 책임자가 지워졌거나 **꺼진**(`is_enabled=False`)
        경우도 None(판정 근거가 사라졌다 — 여기서 거부하면 사람을 지우거나
        끄는 것만으로 남의 예약이 멈추고, 꺼진 사람의 권한으로 돌게 둘 수도
        없다). 다만 말없이 면제되지는 않는다 — 계정 삭제·끄기는
        `release_owner_jobs` 로, 남아 있는 끊긴 책임자는 기동 때
        `backfill_job_owners` 로 "책임자 없음" 으로 돌려 스케줄러 화면에
        드러내고 관리자가 지정한다.
        """
        if not meta_id:
            return None
        from aot.databases.models import User
        from aot.databases.models.scheduler import SchedulerJobMeta
        meta = SchedulerJobMeta.query.filter(
            SchedulerJobMeta.id == meta_id).first()
        if meta is None or meta.user_id is None:
            return None
        owner = User.query.filter(User.id == meta.user_id).first()
        if owner is None or not owner.is_enabled:
            return None
        return owner.unique_id

    @staticmethod
    def job_is_write(action_type, target_id, params):
        """이 예약을 실행하면 무언가를 바꾸는가 — 인앱 실행과 같은 분류."""
        from aot.ai.services.ai_action_service import AIActionService
        at = str(action_type).lower().strip() if action_type else action_type
        try:
            tool, _args = AIActionService._action_tool_and_args(
                at, target_id, params)
            return AIActionService._is_write_action(at, tool)
        except Exception:
            logger.exception('[scheduler-guard] 쓰기 분류 실패 — 쓰기로 본다')
            return True

    # @manual ai/scheduler#ai-proposals
    @staticmethod
    def job_write_permission(action_type, target_id, params):
        """`job_denial` 의 1단계(역할)가 요구할 권한 — 읽기 예약이면 None.

        지정 화면이 후보를 거를 때 쓴다(그룹 스코프는 사람마다 달라 지정
        때 `job_denial` 이 따로 본다). 판정이 깨지면 'edit_controllers'
        — 모르면 좁게.
        """
        from aot.ai.services.ai_action_service import AIActionService
        at = str(action_type).lower().strip() if action_type else action_type
        try:
            tool, _args = AIActionService._action_tool_and_args(
                at, target_id, params)
            if not AIActionService._is_write_action(at, tool):
                return None
            from aot.tools.mcp_safety_gate import required_write_permission
            return required_write_permission(tool)
        except Exception:
            logger.exception('[scheduler-guard] 필요 권한 판정 실패')
            return 'edit_controllers'

    # @manual ai/scheduler#ai-proposals
    @staticmethod
    def job_denial(user, action_type, target_id, params):
        """`user` 가 이 예약(을 만들기·승인하기·발화하기)을 해도 되는가.

        막으면 사유 문자열, 통과면 None. 정본 설계: `docs/design/
        access-scope-groups.md` §6-2a·§8-7.

        **실제로 돌 도구**로 판정한다 — 겉의 `target_id` 가 아니다. 도구
        호출 예약(`virtual_tool_call`·`mcp_tool_call`)은 겉이 서버·도구
        이름이고 대상은 인자 안에 있다. 인자 풀기는 인앱 실행과 같은 한 벌
        (`tool_call_args` — `use_tool` 도 벗긴다)이다:

          1. 역할 — 안쪽 도구의 `required_write_permission`(웹의 같은 동작과
             같은 권한). 읽기 도구면 통과.
          2. 그룹 스코프 — `scope.can_operate_tool_call(scope_arguments(...))`
             (이름으로 준 대상도 처리기와 같은 리졸버로 풀어 본다).

        판정이 깨지면 **거부**로 닫는다 — 사람이 책임지는 예약이다.
        `user` 가 None 이면(사람이 없는 시스템 예약) 부르지 말 것.
        """
        from aot.ai.services.ai_action_service import AIActionService
        at = str(action_type).lower().strip() if action_type else action_type
        try:
            tool, args = AIActionService._action_tool_and_args(
                at, target_id, params)
            if not AIActionService._is_write_action(at, tool):
                return None
            if user is None:
                return 'a signed-in user is required'
            from aot.databases.models import Role
            from aot.tools.mcp_auth import role_row_allows
            from aot.tools.mcp_safety_gate import required_write_permission
            perm = required_write_permission(tool)
            role = Role.query.filter(Role.id == user.role_id).first()
            if role is None or (perm and not role_row_allows(role, perm)):
                return 'Insufficient permission: %s' % perm

            from aot.aot_flask.access import scope
            from aot.tools.tool_execution import scope_arguments
            _keys = (('device_id', 'output_id', 'unique_id')
                     if at in ('virtual_tool_call', 'mcp_tool_call')
                     else ('target_id',))
            for key in _keys:
                if isinstance(args.get(key), str):
                    args[key] = scope.resolve_device_token(args[key])
                    # 장치 자리의 값은 uuid 모양이 아니어도 장치로 묻는다 —
                    # 아래 판정은 uuid 모양의 값만 훑는다.
                    if (scope.is_scoped_device(args[key])
                            and not scope.can_operate_device(args[key],
                                                             user=user)):
                        return scope.deny_message()
            allowed, _denied = scope.can_operate_tool_call(
                tool, scope_arguments(tool, args, is_write=True), user=user,
                write_tools=frozenset({tool}))
            if not allowed:
                return scope.deny_message()
            return None
        except Exception:
            logger.exception('[scheduler-guard] 권한 판정 실패 — 거부로 닫는다')
            return 'permission check failed'

    @staticmethod
    def _scope_denies(meta_id, action_type, target_id, params=None):
        """발화 시점 재검사 — 책임자의 역할과 그룹 스코프. 막으면 사유, 통과면 None.

        정본 설계: `docs/design/access-scope-groups.md` §6-2a·§8-7

        판정 신원은 **예약의 책임자**(`job_owner_uuid` — 만든 사람, 없으면
        승인한 사람)다. APScheduler 는 신원 없이 발화하므로 이미 있는 컬럼을
        쓴다 — 그래야 **이 변경 이전에 만들어진 예약도 같은 검사를 받는다**.

        예전에는 겉의 `target_id`(도구 호출이면 인자의 `device_id`)만 봤다.
        도구 호출 예약의 겉은 도구 이름이라 "대상 없음 = 통과" 가 됐고,
        `modify_function_options` 로 그룹 밖 조건 함수를 고치는 예약이 그대로
        돌았다(2026-09-23 재현). 이제 `job_denial` 이 실제로 돌 도구와 인자로
        묻는다. 발화 자체도 책임자로 묶어 처리기가 실제 대상에서 다시 묻는다.

        면제는 **시스템 예약**(책임자 없음)뿐이다 — "물을 사람이 없다".
        기존 예약 중 책임자가 없는 것이 여기 들어가며, 그 건수는
        `check_scope_grants.py` 의 `legacy-schedule` 이 보여준다.

        ⚠ **반복(cron) 예약은 회차마다 이 검사를 받는다.** 한 번 거부됐다고
        잡을 지우지 않는다 — 그룹이 다시 부여되면 그대로 이어져야 하고,
        지우면 사람이 만든 것을 시스템이 없앤 것이 된다.

        판정이 깨지면 거부로 닫는다(책임자가 있는 예약만 여기까지 온다).
        """
        if not meta_id:
            return None
        try:
            from aot.databases.models import User
            owner_uuid = AISchedulerService.job_owner_uuid(meta_id)
            if owner_uuid is None:
                return None
            owner = User.query.filter(User.unique_id == owner_uuid).first()
        except Exception:
            logger.exception('[scheduler-guard] 책임자 조회 실패 — 거부로 닫는다')
            return 'permission check failed'
        if owner is None:
            return None
        denial = AISchedulerService.job_denial(owner, action_type, target_id,
                                               params)
        if denial:
            return 'owner %s: %s' % (owner.name, denial)
        return None

    @staticmethod
    def _retval_indicates_not_executed(retval):
        """미실행으로 보이면 그 근거 문자열을, 정상 실행이면 None 을 돌려준다.

        판정 순서:
          1) 최상위 dict 의 status (호출 래퍼가 스스로 실패라고 말한 경우)
          2) 페이로드 어디에든 있는 call_state (MCP 응답의 정본 축)
          3) 문자열 마커 (구조를 못 알아본 경우의 그물)
        과소탐지보다 과대탐지를 택한다 — 안 켜진 예약을 성공으로 적는 쪽이
        훨씬 위험하다.
        """
        if retval is None:
            return None
        if isinstance(retval, dict):
            st = str(retval.get('status', '')).lower()
            if st in ('error', 'failed', 'blocked', 'pending_approval', 'refused'):
                return f"status={retval.get('status')}"
        blob = str(retval)
        for state in AISchedulerService._CALL_STATE_RE.findall(blob):
            if state not in AISchedulerService._EXECUTED_CALL_STATES:
                return f"call_state={state}"
        # MCP standard error flag. MCPBridgeService.call_tool already turns
        # isError into status "error" (#900); this stays as a second check for
        # results that reach here another way (e.g. a nested raw MCP result).
        if AISchedulerService._IS_ERROR_RE.search(blob):
            return 'isError=true'
        for mk in AISchedulerService._NOT_RUN_MARKERS:
            if mk.lower() in blob.lower():
                return mk
        return None

    @staticmethod
    def init_app(app, execute=False):
        """스케줄러를 이 프로세스에 붙인다.

        **예약을 실행하는 프로세스는 데몬 하나뿐이다**(`execute=True`).
        `create_app()` 은 웹·MCP·점검 스크립트 등 여러 곳에서 불리는데, 잡스토어는
        DB 하나를 공유하므로 두 곳이 실행하면 **같은 예약이 두 번 발화한다** —
        그 예약에는 장치 제어가 들어 있어 밸브가 두 번 열린다.
        (설계: docs/design/scheduler-process-separation.md 안 A)

        실측(2026-09-08): 웹 워커와 데몬이 동시에 `aot_scheduler.db` 를 열고
        있었다. `AOT_SKIP_SCHEDULER` 가 `aot_mcp` 에만 걸려 있었기 때문인데,
        "안 끄면 켜짐" 이라 새 프로세스가 생길 때마다 빠뜨리면 조용히 늘어난다.
        그래서 기본값을 뒤집었다 — `create_app(run_scheduler=True)` 를 넘기는
        데몬만 실행하고, 나머지는 전부 실행하지 않는다. 빠뜨렸을 때의 결과가
        "두 번 발화" 가 아니라 "안 켜짐" 이 되어 검증으로 잡힌다.

        **실행하지 않는 프로세스도 멈춘 채(paused) 띄운다.** 아예 안 띄우면
        APScheduler 가 `add_job` 을 잡스토어가 아니라 자기 메모리
        (`_pending_jobs`)에 담고 `start()` 때 비우므로, 웹이나 MCP 에서 승인한
        예약이 **DB 에 닿지 못하고 조용히 사라진다**(APScheduler 가 남기는
        "Adding job tentatively" 가 그 신호다). paused 는 STOPPED 가 아니라서
        등록·해제가 잡스토어로 곧장 간다 — 실행만 안 한다.
        """
        global _flask_app
        _flask_app = app
        from aot.databases.app_holder import set_app
        set_app(app)

        # 신호 핸들러는 **모든 프로세스**가 단다 — 요청을 처리하는 쪽에도 필요하다.
        from aot.utils.signals import trigger_fired, conditional_fired
        trigger_fired.connect(_on_trigger_fired)
        conditional_fired.connect(_on_conditional_fired)

        scheduler = get_scheduler()
        if not scheduler.running:
            scheduler.start(paused=not execute)
        elif execute:
            # 같은 프로세스에서 create_app() 이 먼저 실행 없이 불렸을 수 있다
            # (ai_action_service 가 그렇게 부른다). 데몬이 나중에 올라와도
            # 실행 권한을 되찾도록 순서에 의존하지 않는다.
            try:
                from apscheduler.schedulers.base import STATE_PAUSED
                if scheduler.state == STATE_PAUSED:
                    scheduler.resume()
            except Exception:
                logger.warning('[AIScheduler] 스케줄러 재개 실패', exc_info=True)

        if not execute:
            logger.info('예약 실행은 데몬이 맡는다 — 이 프로세스는 등록·해제만 '
                        '한다(paused).')
            return

        # 데몬은 **심박**을 하나 둔다. APScheduler 는 다음 잡의 실행 시각까지
        # 잠드는데, 잡이 하나도 없으면 깨어날 이유가 없어 무기한 잠든다. 그
        # 사이 웹에서 승인한 예약은 잡스토어에만 있고 실행되지 않는다. 하는 일
        # 없는 잡 하나로 주기적으로 깨워 잡스토어를 다시 읽게 한다.
        # (즉시성이 필요해지면 데몬 RPC 로 깨우는 것이 다음 단계다 — 그때도
        #  RPC 가 실패할 때를 위해 이 심박은 남겨야 한다.)
        try:
            scheduler.add_job(func=_scheduler_heartbeat, trigger='interval',
                              seconds=_HEARTBEAT_SEC, id=_HEARTBEAT_JOB_ID,
                              coalesce=True, max_instances=1,
                              replace_existing=True)
        except Exception:
            logger.warning('[AIScheduler] 심박 등록 실패 — 다른 프로세스가 넣은 '
                           '예약이 늦게 잡힐 수 있다', exc_info=True)

        # 백그라운드 잡은 **2단계**(ai_running)가 켜져야 등록한다.
        #
        # 예전에는 여기서 ai_enabled(1단계)만 봤다. 그런데 1단계는 모델 주석이
        # 못박은 대로 "AI 메뉴/페이지를 노출한다" 일 뿐이고, 사람이 부르지
        # 않아도 도는 작동은 2단계의 몫이다("이것만으로는 채팅도, 백그라운드
        # 작동도 실제로 동작하지 않는다"). 그래서 메뉴만 켜 둔 설치에서도 잡이
        # 전부 등록돼 주기마다 깨어났다(실측 2026-09-08: ai_running=False,
        # 활성 에이전트 0 인데 60초 헬스체크까지 10개 전부 등록·예약됨).
        # 개별 잡이 실행 시점에 ai_runtime_state 로 다시 판정해 대개 그냥
        # 돌아가긴 했지만, 그것은 "안 도는 것" 이 아니라 "돌다가 되돌아오는
        # 것" 이다 — 워커가 하나뿐인 이 앱에서는 그 깨어남도 남의 요청과 같은
        # 스레드를 쓴다.
        #
        # 판정은 ai_runtime_state 를 거친다 — 모델 주석이 "판정은 반드시
        # ai_runtime_state 를 거칠 것" 이라고 지정한 정본이다.
        #
        # 활성 에이전트까지 요구하는 ai_background_active 가 아니라
        # ai_autonomy_enabled(1 AND 2)를 쓰는 이유: 에이전트가 없어도 할 일이
        # 있는 잡(규칙 기반 실시간 알림 등)이 있고, 에이전트 유무는 각 잡이
        # 실행 시점에 스스로 본다. 여기서 에이전트까지 요구하면 모델을 붙인
        # 뒤에도 재시작 전까지 아무 잡도 생기지 않는다.
        with app.app_context():
            try:
                from aot.ai.services import ai_runtime_state
                autonomy_on = ai_runtime_state.ai_autonomy_enabled()
                skip_reason = (None if autonomy_on
                               else ai_runtime_state.background_skip_reason())
            except Exception:
                autonomy_on, skip_reason = False, '판정 실패'

        if not autonomy_on:
            # **등록을 건너뛰는 것만으로는 꺼지지 않는다** — 잡스토어가 DB
            # 영속이라 예전에 켜져 있을 때 저장된 잡이 그대로 남는다.
            removed = _remove_owned_jobs(scheduler)
            logger.info('AI 백그라운드 미작동(%s) — 예약 잡을 등록하지 않았고 '
                        '남아 있던 %d개를 정리했습니다.', skip_reason, removed)
            return

        # @ANCHOR: AI_SCHEDULER_MCP_HEALTH_CHECK
        try:
            scheduler.add_job(
                func=_ai_scheduler_mcp_health_job,
                trigger='interval',
                seconds=60,
                id='ai_scheduler_mcp_health',
                coalesce=True,
                max_instances=1,
                replace_existing=True
            )
        except Exception as _mcp_s1_err:
            logger.warning(f"[027_STEP_1] Could not register MCP health check: {_mcp_s1_err}")

        # @ANCHOR: AI_SCHEDULER_WEATHER_SUMMARY (registration site)
        try:
            scheduler.add_job(
                func=_weather_summary_job,
                trigger='interval',
                hours=6,
                id='ai_scheduler_weather_summary',
                coalesce=True,
                max_instances=1,
                replace_existing=True,
            )
        except Exception as _ws_err:
            logger.warning("[WeatherSummary] Could not register weather summary job: %s", _ws_err)

        # @ANCHOR: USER_STRING_TRANSLATION_JOB (registration site)
        # 15분 주기 — 이름이 새로 생기면 다음 주기에 잡힌다. 기능이 꺼져 있으면
        # 잡 본문이 즉시 반환하므로 등록해 두어도 비용이 없다.
        try:
            scheduler.add_job(
                func=_user_string_translation_job,
                trigger='interval',
                minutes=15,
                id='ai_scheduler_user_string_translation',
                coalesce=True,
                max_instances=1,
                replace_existing=True,
            )
        except Exception as _ust_err:
            logger.warning("[UserStringTranslation] Could not register job: %s",
                           _ust_err)

        # @ANCHOR: CONTEXT_BROADCAST_JOB (registration site)
        try:
            from aot.config.mcp_config import CONTEXT_BROADCAST_INTERVAL_HOURS
            scheduler.add_job(
                func=_context_broadcast_job,
                trigger='interval',
                hours=CONTEXT_BROADCAST_INTERVAL_HOURS,
                id='ai_scheduler_context_broadcast',
                coalesce=True,
                max_instances=1,
                replace_existing=True,
            )
        except Exception as _cb_err:
            logger.warning("[ContextBroadcast] Could not register context broadcast job: %s", _cb_err)

        # @ANCHOR: REALTIME_ALERT_CHECK_JOB (registration site)
        try:
            from aot.config.mcp_config import REALTIME_ALERT_CHECK_MINUTES
            scheduler.add_job(
                func=_realtime_alert_check_job,
                trigger='interval',
                minutes=REALTIME_ALERT_CHECK_MINUTES,
                id='ai_scheduler_realtime_alert_check',
                coalesce=True,
                max_instances=1,
                replace_existing=True,
            )
        except Exception as _ra_err:
            logger.warning("[RealtimeAlert] Could not register realtime alert check job: %s", _ra_err)

        # @ANCHOR: CONTEXT_SOURCE_SYNC_JOBS (registration site)
        try:
            from aot.databases.models.ai_context_source import AIContextSource
            with app.app_context():
                # is_active 와 is_enabled 는 서로 다른 것을 뜻한다:
                #   is_active  = 삭제되지 않았다 (삭제는 소프트삭제다)
                #   is_enabled = 운영자가 "이 소스를 쓰겠다" 고 켰다
                # 예전엔 여기서 is_active 만 봤다. 그래서 **운영자가 끈 소스를
                # 스케줄러가 계속 동기화**했다(실측: 비활성 document 소스가
                # 매시간 'file_path is required' 오류를 적립). 수동 동기화
                # 라우트는 이미 is_enabled 를 검사하고 있었으니, 두 경로가
                # 서로 다른 기준으로 돌고 있던 셈이다 — 여기를 맞춘다.
                active_sources = AIContextSource.query.filter_by(
                    is_active=True, is_enabled=True).all()
            for source in active_sources:
                interval_min = source.sync_interval_min or 60
                if interval_min <= 0:
                    continue
                job_id = f'context_source_sync_{source.source_id}'
                scheduler.add_job(
                    func=_context_source_sync_job,
                    args=[str(source.source_id)],
                    trigger='interval',
                    minutes=interval_min,
                    id=job_id,
                    coalesce=True,
                    max_instances=1,
                    replace_existing=True,
                )
            _prune_orphan_jobs(
                scheduler, 'context_source_sync_',
                {str(s.source_id) for s in active_sources}, '[ContextSourceSync]')
        except Exception as _css_err:
            logger.warning("[ContextSourceSync] Could not register context source sync jobs: %s", _css_err)

        # @ANCHOR: CALENDAR_SYNC_JOBS (registration site)
        try:
            from aot.databases.models.calendar_integration import UserCalendarConnection
            with app.app_context():
                active_connections = UserCalendarConnection.query.filter_by(is_active=True).all()
            for conn in active_connections:
                interval_min = conn.sync_interval_min or 15
                if interval_min <= 0:
                    continue
                scheduler.add_job(
                    func=_calendar_sync_job,
                    args=[conn.id],
                    trigger='interval',
                    minutes=interval_min,
                    id=f'calendar_sync_{conn.id}',
                    coalesce=True,
                    max_instances=1,
                    replace_existing=True,
                )
            _prune_orphan_jobs(
                scheduler, 'calendar_sync_',
                {str(c.id) for c in active_connections}, '[CalendarSync]')
        except Exception as _cal_err:
            logger.warning("[CalendarSync] Could not register calendar sync jobs: %s", _cal_err)

        # @ANCHOR: TIER_RECLASSIFICATION_JOB (registration site)
        try:
            scheduler.add_job(
                func=_tier_reclassification_job,
                trigger='interval',
                hours=1,
                id='tier_reclassification',
                coalesce=True,
                max_instances=1,
                replace_existing=True,
            )
        except Exception as _tr_err:
            logger.warning("[TierReclassification] Could not register tier reclassification job: %s", _tr_err)

        # @ANCHOR: AUDIT_LOG_PURGE_JOB (registration site)
        # Daily is plenty — retention is measured in days, so a finer interval
        # would just re-scan the table for nothing.
        try:
            scheduler.add_job(
                func=_audit_log_purge_job,
                trigger='interval',
                hours=24,
                id='audit_log_purge',
                coalesce=True,
                max_instances=1,
                replace_existing=True,
            )
        except Exception as _ap_err:
            logger.warning("[AuditLogPurge] Could not register audit log purge job: %s", _ap_err)


    @staticmethod
    def trigger_context_broadcast_now() -> bool:
        """
        Reschedule the context broadcast job to run immediately.
        Called by anomaly detection when alert_level is 'warning' or 'critical'.

        Call Hierarchy
        --------------
        Parent  : AISummaryService.generate_system_summary() (OI-02 event trigger)
        Children: APScheduler _scheduler.get_job().modify()
        """
        # @ANCHOR: TRIGGER_CONTEXT_BROADCAST_NOW
        global _scheduler
        if not _scheduler:
            logger.warning("[ContextBroadcast] trigger_context_broadcast_now: _scheduler not initialized.")
            return False
        try:
            from datetime import datetime, timezone
            job = _scheduler.get_job('ai_scheduler_context_broadcast')
            if job:
                job.modify(next_run_time=utc_now())
                logger.info("[ContextBroadcast] Triggered immediately via anomaly event (OI-02).")
                return True
            logger.warning("[ContextBroadcast] trigger_context_broadcast_now: job not found.")
            return False
        except Exception as exc:
            logger.warning("[ContextBroadcast] Immediate trigger failed: %s", exc)
            return False

    # @manual ai/scheduler#ai-proposals
    @staticmethod
    def propose_job(action_type, target_id, params, reasoning,
                    schedule_time=None, schedule_cron=None, duration_sec=0,
                    proposed_by='AI', approval_required=True, priority=1, **kwargs):
        """
        Register a new job as DRAFT. Does NOT schedule in APScheduler yet.
        Commits the session. For atomic multi-model transactions use
        propose_job_no_commit() and commit externally.
        """
        meta = AISchedulerService.propose_job_no_commit(
            action_type, target_id, params, reasoning,
            schedule_time=schedule_time, schedule_cron=schedule_cron,
            duration_sec=duration_sec, proposed_by=proposed_by,
            approval_required=approval_required, priority=priority, **kwargs
        )
        db.session.commit()

        # If human-proposed and no approval needed, auto-promote
        if proposed_by == 'HUMAN' and not approval_required:
            return AISchedulerService.approve_job(meta.id)

        logger.info(f"Job proposed as DRAFT (id={meta.id}, by={proposed_by}): {reasoning[:80]}")
        return meta

    # @manual ai/scheduler#ai-proposals
    @staticmethod
    def propose_job_no_commit(action_type, target_id, params, reasoning,
                              schedule_time=None, schedule_cron=None, duration_sec=0,
                              proposed_by='AI', approval_required=True, priority=1, **kwargs):
        """
        Phase 5: no-commit variant of propose_job().
        Creates SchedulerJobMeta (state=DRAFT) and adds to session,
        but does NOT call db.session.commit(). The caller is responsible for
        committing (or rolling back) the session. flush() is NOT called here
        so the caller controls ID generation timing.
        Used by NotePromotionPipeline for atomic AITask + SchedulerJobMeta creation.
        Ref: 010_IMPLEMENTATION_PLAN.yaml C-2
        """
        from aot.databases.models.scheduler import SchedulerJobMeta

        # Calculate end_time if start time and duration are provided
        end_time = None
        if schedule_time and duration_sec > 0:
            end_time = schedule_time + timedelta(seconds=duration_sec)

        from aot.databases.models.scheduler import ScheduleType
        meta = SchedulerJobMeta(
            action_type=action_type,
            target_id=target_id,
            params_json=json.dumps(params) if isinstance(params, dict) else params,
            reasoning=reasoning,
            proposed_by=proposed_by,
            approval_required=approval_required,
            priority=priority,
            state=JOB_STATE_DRAFT,
            source_type=kwargs.get('source_type', 'scheduler'),
            schedule_time=schedule_time,
            duration_sec=duration_sec,
            end_time=end_time,
            schedule_cron=json.dumps(schedule_cron) if schedule_cron else None,
            schedule_type=kwargs.get('schedule_type', ScheduleType.ai_system),
            user_id=(kwargs['user_id'] if 'user_id' in kwargs
                     else AISchedulerService._bound_person_id())
        )
        db.session.add(meta)
        return meta

    @staticmethod
    def _bound_person_id():
        """지금 쓰기를 하는 사람(`write_scope` 묶음, 없으면 인앱 요청자)의
        `User.id`. 사람이 없는 호출이면 None.

        호출자가 `user_id` 를 넘기지 않은 예약에 책임자를 채운다 — 인앱 AI 의
        `schedule_device_control`·`add_schedule` 처럼 사람이 시킨 예약이
        "시스템 예약" 으로 남아 발화 시 재검사를 빠져나가지 않게.
        """
        try:
            from aot.aot_flask.access import write_scope
            uid = None
            principal = write_scope.current()
            if principal is not None and not principal.anonymous:
                uid = principal.user_uuid
            if not uid:
                from aot.ai import ai_request_context
                rq = ai_request_context.get_requester()
                uid = rq.user_uuid if rq is not None else None
            if not uid:
                return None
            from aot.databases.models import User
            row = User.query.filter(User.unique_id == uid).first()
            return row.id if row is not None else None
        except Exception:
            logger.exception('[scheduler-guard] 예약 책임자 확인 실패')
            return None

    # @manual ai/scheduler#ai-proposals
    @staticmethod
    def approve_job(meta_id, adjusted_params=None, user_feedback=None,
                    decided_by='HUMAN', approver=None):
        """
        Approve a DRAFT job → promote to PENDING and schedule in APScheduler.

        Args:
            meta_id: SchedulerJobMeta.id
            adjusted_params: optional dict to override original params
            user_feedback: optional human note about the approval
            decided_by: actor who approved ('HUMAN' or 'AI'). Default 'HUMAN'.
        Returns:
            updated SchedulerJobMeta

            approver: 승인한 사람(User 행). 사람이 화면에서 승인할 때 넘긴다.
                있으면 그 사람의 역할·그룹 스코프로 **실행될 최종 인자**를
                판정하고(`job_denial`), 막히면 `JobPermissionDenied` 를 던진다
                (상태는 DRAFT 그대로 — 권한 있는 다른 사람이 승인할 수 있다).
                책임자가 없는 예약(AI 초안)이면 승인자를 책임자로 적는다 —
                발화 때 그 사람으로 다시 판정한다. 책임자가 이미 있으면 그대로
                둔다: 승인자는 지금, 책임자는 발화할 때마다 판정받으므로 **둘 다**
                통과해야 돈다(설계 §6-2a).

        Note: Jobs with action_type='human' are never scheduled in APScheduler —
        they represent human work items that require no automated execution.
        """
        from aot.databases.models.scheduler import SchedulerJobMeta

        meta = SchedulerJobMeta.query.get(meta_id)
        if not meta or meta.state != JOB_STATE_DRAFT:
            raise ValueError(f"Job {meta_id} is not in DRAFT state")

        if approver is not None:
            try:
                effective = (adjusted_params if adjusted_params
                             else json.loads(meta.params_json or '{}'))
            except Exception:
                effective = None
            denial = ('stored job parameters are unreadable'
                      if effective is None else
                      AISchedulerService.job_denial(
                          approver, meta.action_type, meta.target_id,
                          effective))
            if denial:
                logger.warning('[scheduler-guard] approval refused for job %s',
                               meta_id)
                raise JobPermissionDenied(denial)
            if meta.user_id is None:
                meta.user_id = approver.id

        if adjusted_params:
            meta.params_json = json.dumps(adjusted_params)
        # 다시 승인됨 — '이전에 승인한 내용' 표시는 이제 끝난 일이다(calendar_sync).
        if '_approved_before' in (meta.params_json or ''):
            _p = json.loads(meta.params_json)
            _p.pop('_approved_before', None)
            meta.params_json = json.dumps(_p)
        if user_feedback:
            meta.user_feedback = user_feedback

        meta.state = JOB_STATE_PENDING
        meta.decided_at = utc_now()
        meta.decided_by = decided_by

        # Human-type jobs are reminder/calendar entries — no automated execution needed
        if meta.action_type == 'human':
            db.session.commit()
            logger.info(f"Job {meta_id} approved as human schedule (no APScheduler trigger)")
            AISchedulerService._log_audit(meta, 'APPROVED', user_feedback)
            return meta

        # Schedule the actual job in APScheduler
        scheduler = get_scheduler()
        job_kwargs = {
            'action_type': meta.action_type,
            'target_id': meta.target_id,
            'params': json.loads(meta.params_json),
            'meta_id': meta.id  # passed to _execute_scheduled_action for state update
        }

        if meta.schedule_time:
            # meta.schedule_time is naive-UTC (project storage convention). APScheduler
            # has no explicit timezone= configured, so it defaults to the SYSTEM-LOCAL tz
            # (Asia/Seoul on this box) for naive run_date values — that silently fired
            # jobs 9h off (or dropped them past misfire_grace_time) until this datetime
            # was made explicitly UTC-aware so APScheduler converts it correctly.
            run_date = meta.schedule_time
            if run_date.tzinfo is None:
                run_date = run_date.replace(tzinfo=timezone.utc)
            scheduler.add_job(
                _execute_scheduled_action,
                trigger='date',
                run_date=run_date,
                id=f'scheduler_meta_{meta.id}',
                replace_existing=True,  # 재승인: 지우지 못한 옛 트리거를 새 내용으로
                kwargs=job_kwargs,
                misfire_grace_time=3600  # fire even if run_date was up to 1h ago
            )
        elif meta.schedule_cron:
            trigger_args = json.loads(meta.schedule_cron)
            trigger_type = trigger_args.pop('trigger', 'cron')

            # For recurring 'cron' schedules the hour/minute are wall-clock numbers in
            # the DEVICE'S local time (confirmed anchor policy). Hand the anchor tz to
            # APScheduler's CronTrigger via timezone= so it fires at that local
            # wall-clock AND follows DST — instead of freezing it to a fixed UTC hour
            # (drifts 1h across a DST boundary) or interpreting it in the system tz
            # (wrong for a device in another zone). (timezone-management.md §6)
            if trigger_type == 'cron':
                anchor_tz = None
                _name = getattr(meta, 'anchor_tz', None)
                if _name:
                    try:
                        from aot.utils.timekit import resolve_tz, SOURCE_EXPLICIT
                        _atz, _src = resolve_tz(_name)
                        # 저장된 이름이 유효한 IANA 일 때만 쓴다 — 아니면 대상 장치 시계로 내려간다
                        anchor_tz = _atz if _src == SOURCE_EXPLICIT else None
                    except Exception:
                        anchor_tz = None
                if anchor_tz is None:
                    try:
                        from aot.utils.timekit import tz_of
                        _tid = meta.target_id
                        if meta.action_type == 'mcp_tool_call':
                            _args = (json.loads(meta.params_json) if meta.params_json else {}).get('arguments') or {}
                            _tid = _args.get('device_id') or _tid
                        anchor_tz = tz_of(_tid)  # pytz; falls back to system tz
                    except Exception:
                        anchor_tz = None
                if anchor_tz is not None:
                    trigger_args['timezone'] = anchor_tz

            scheduler.add_job(
                _execute_scheduled_action,
                trigger=trigger_type,
                id=f'scheduler_meta_{meta.id}',
                replace_existing=True,  # 재승인: 지우지 못한 옛 트리거를 새 내용으로
                kwargs=job_kwargs,
                **trigger_args
            )
        else:
            # Immediate one-time execution
            scheduler.add_job(
                _execute_scheduled_action,
                id=f'scheduler_meta_{meta.id}',
                replace_existing=True,  # 재승인: 지우지 못한 옛 트리거를 새 내용으로
                kwargs=job_kwargs
            )

        db.session.commit()
        logger.info(f"Job {meta_id} approved and scheduled")

        # Log to audit
        AISchedulerService._log_audit(meta, 'APPROVED', user_feedback)
        return meta

    # @manual ai/scheduler#ai-proposals
    @staticmethod
    def reject_job(meta_id, user_feedback=None):
        """
        Reject a DRAFT job → move to ARCHIVED.
        Stores rejection reason for AI feedback loop.
        """
        from aot.databases.models.scheduler import SchedulerJobMeta

        meta = SchedulerJobMeta.query.get(meta_id)
        if not meta or meta.state != JOB_STATE_DRAFT:
            raise ValueError(f"Job {meta_id} is not in DRAFT state")

        meta.state = JOB_STATE_ARCHIVED
        meta.user_feedback = user_feedback or ''
        meta.decided_at = utc_now()

        meta.decided_by = 'HUMAN'
        db.session.commit()

        # Store rejection as semantic context for AI learning
        AISchedulerService._store_feedback_as_note(meta, 'REJECTED', user_feedback)
        AISchedulerService._log_audit(meta, 'REJECTED', user_feedback)

        logger.info(f"Job {meta_id} rejected: {user_feedback}")
        return meta

    # @manual ai/scheduler#job-states
    @staticmethod
    def update_job_state(job_id, new_state, execution_result=None):
        """Update job metadata state after execution events."""
        from aot.databases.models.scheduler import SchedulerJobMeta

        # job_id from APScheduler is 'scheduler_meta_{id}'
        if isinstance(job_id, str) and job_id.startswith('scheduler_meta_'):
            meta_id = int(job_id.replace('scheduler_meta_', ''))
        else:
            meta_id = job_id

        meta = SchedulerJobMeta.query.get(meta_id)
        if meta:
            meta.state = new_state
            if execution_result:
                meta.execution_result = execution_result[:2000]
            meta.executed_at = utc_now()

            db.session.commit()

    # ------------------------------------------------------------------
    # 책임자 없는 예약 — 채우기·풀기·지정 (설계 §6-2a "책임자 없는 예약")
    # ------------------------------------------------------------------

    @staticmethod
    def _audit_owner(meta, decision, feedback, actor='SYSTEM'):
        """책임자 변경을 예약 감사 기록에 남긴다(커밋은 호출자가)."""
        from aot.databases.models.scheduler import SchedulerAuditLog
        db.session.add(SchedulerAuditLog(
            job_meta_id=meta.id, actor=actor, decision=decision,
            feedback=feedback or '', previous_state=meta.state or '',
            new_state=meta.state or ''))

    # @manual ai/scheduler#ai-proposals
    @staticmethod
    def owner_eligible(user):
        """책임자가 될 수 있는 계정인가 — 사람이고, 켜져 있다.

        내부 AI 서비스 계정은 사람이 아니다. 꺼진 계정(`is_enabled=False`)은
        지워진 계정과 같게 본다 — 로그인할 수 없는 사람의 권한으로 예약이
        돌면 안 된다.
        """
        from aot.tools.mcp_auth import SERVICE_ACCOUNT_PROVIDER
        return (user is not None
                and bool(getattr(user, 'is_enabled', False))
                and (user.auth_provider or '') != SERVICE_ACCOUNT_PROVIDER)

    #: 예약 종류별로 **그 예약을 만들 수 있는 역할 권한**(어느 하나면 된다).
    #: 만드는 입구의 권한을 그대로 옮긴 표다 — 입구가 바뀌면 여기도 바꾼다.
    #: 지금은 모든 종류가 `edit_controllers`(편집자)다. 사람 작업('human')도
    #: 같다(2026-09-23 결정 — "보기만 / 편집자" 둘로만 나눈다): 스케줄러 화면·
    #: AI `add_schedule`·지도와 노트의 예정(`_create_human_schedule`)·구글
    #: 달력 가져오기가 모두 `HUMAN_TASK_PERMISSION` 을 요구한다.
    _CREATE_PERMISSIONS = {'human': (HUMAN_TASK_PERMISSION,)}
    _CREATE_PERMISSIONS_DEFAULT = ('edit_controllers',)

    # @manual ai/scheduler#ai-proposals
    @staticmethod
    def create_permissions(action_type):
        """이 종류의 예약을 만들 수 있는 역할 권한들(어느 하나면 된다)."""
        at = str(action_type or '').lower().strip()
        return AISchedulerService._CREATE_PERMISSIONS.get(
            at, AISchedulerService._CREATE_PERMISSIONS_DEFAULT)

    # @manual ai/scheduler#ai-proposals
    @staticmethod
    def owner_role_denial(user, action_type):
        """`user` 가 이 종류의 예약을 **만들 수 있는 역할**인가. 막으면 사유.

        책임자는 예약을 자기 권한으로 돌리는 사람이다. 만들 수 없는 사람을
        책임자로 세우면 그 사람 이름으로 못 할 일을 돌리게 된다 — 안쪽 도구가
        읽기 수준인 예약(`job_denial` 이 누구에게나 통과시키는 것)도 마찬가지다.
        역할 판정은 웹과 같은 함의 규칙(`mcp_auth.role_row_allows`)이다.
        """
        from aot.databases.models import Role
        from aot.tools.mcp_auth import role_row_allows
        perms = AISchedulerService.create_permissions(action_type)
        role = (Role.query.filter(Role.id == user.role_id).first()
                if user is not None else None)
        if role is not None and any(role_row_allows(role, p) for p in perms):
            return None
        return ('owner cannot create this kind of job — requires %s'
                % ' or '.join(perms))

    @staticmethod
    def human_users():
        """책임자 후보 — 켜져 있는 사람 계정만(`owner_eligible`)."""
        from aot.databases.models import User
        return [u for u in User.query.order_by(User.name).all()
                if AISchedulerService.owner_eligible(u)]

    # @manual ai/scheduler#ai-proposals
    @staticmethod
    def owner_candidates(meta, users=None, roles=None):
        """이 예약의 책임자 지정 상자에 내놓을 사람.

        켜진 사람 계정(`owner_eligible`) 중 이 종류의 예약을 **만들 수 있는
        역할**(`owner_role_denial`)이고, `job_denial` 의 역할 단계
        (`job_write_permission`)도 통과하는 사람만. 그룹 스코프는 지정 때
        `job_denial` 이 본다. `users`·`roles`(id→Role)는 화면이 여러 예약에
        한 번만 읽어 넘긴다.
        """
        from aot.databases.models import Role
        from aot.tools.mcp_auth import role_row_allows
        params = AISchedulerService._stored_params(meta)
        if params is None:
            return []
        if users is None:
            users = AISchedulerService.human_users()
        if roles is None:
            roles = {r.id: r for r in Role.query.all()}
        creates = AISchedulerService.create_permissions(meta.action_type)
        perm = AISchedulerService.job_write_permission(
            meta.action_type, meta.target_id, params)
        out = []
        for u in users:
            role = roles.get(u.role_id)
            if role is None or not any(role_row_allows(role, p)
                                       for p in creates):
                continue
            if perm and not role_row_allows(role, perm):
                continue
            out.append(u)
        return out

    @staticmethod
    def owner_person(value, users):
        """기록 칸의 값 하나 → 그 값이 가리키는 사람 계정. 아니면 None.

        **uuid 모양이고 지금 있는 사람 계정의 `unique_id` 와 같을 때만**
        사람이다. 이름으로는 잇지 않는다 — 기록 칸에는 분류어('AI'·'HUMAN'·
        'SYSTEM'·'CALENDAR' …)가 섞여 있고, 누군가 계정 이름을 그 낱말로
        바꾸면 남의 예약이 그 사람 것이 된다.
        """
        if not isinstance(value, str):
            return None
        token = value.strip()
        try:
            uuid.UUID(token)
        except (ValueError, AttributeError, TypeError):
            return None
        for u in users:
            if u.unique_id == token:
                return u
        return None

    @staticmethod
    def _stored_params(meta):
        """예약에 저장된 인자 — 읽을 수 없으면 None."""
        try:
            params = json.loads(meta.params_json or '{}')
        except Exception:
            return None
        return params if isinstance(params, dict) else None

    # @manual ai/scheduler#ai-proposals
    @staticmethod
    def backfill_job_owners():
        """책임자 없는 예약에 기록으로 알 수 있는 책임자를 한 번 채운다.

        기동 때 데몬이 부른다. 몇 번 불러도 결과가 같다(책임자가 있는 행은
        건드리지 않는다). `decided_by` → `proposed_by` → `last_edited_by`
        순서로 **처음 사람을 가리키는 칸**(`owner_person` — uuid 만, 이름은
        보지 않는다)을 찾고, 그 사람이 이 종류의 예약을 만들 수 있는 역할이고
        (`owner_role_denial`) 그 사람으로 `job_denial` 이 통과할 때만 쓴다.
        막히면 그대로 두고 로그를 남긴다(다음 칸의 다른 사람으로 넘어가지
        않는다 — 기록된 사람이 못 하는 일을 다른 사람에게 떠넘기지 않는다).
        채우지 못한 예약은 계속 돌고(시스템 예약 면제), 스케줄러 화면에
        "책임자 없음" 으로 보여 관리자가 지정한다(`assign_job_owner`).

        먼저 **지워졌거나 꺼진 계정**을 가리키는 책임자를 풀어 책임자 없는
        예약으로 돌린다(SQLite 는 외래 키 `ON DELETE SET NULL` 을 강제하지
        않을 수 있고, 이 규칙 이전에 꺼진 계정도 있다).

        Returns: {'assigned': n, 'released': n, 'denied': n, 'remaining': n}
        """
        from aot.databases.models import User
        from aot.databases.models.scheduler import SchedulerJobMeta
        users = AISchedulerService.human_users()
        by_id = {u.id: u for u in User.query.all()}
        released = assigned = denied = 0
        try:
            for meta in SchedulerJobMeta.query.filter(
                    SchedulerJobMeta.user_id.isnot(None)).all():
                owner = by_id.get(meta.user_id)
                if owner is None:
                    reason = 'owner account no longer exists'
                elif not owner.is_enabled:
                    reason = 'owner account disabled'
                else:
                    continue
                meta.user_id = None
                AISchedulerService._audit_owner(meta, 'OWNER_REMOVED', reason)
                released += 1
            for meta in SchedulerJobMeta.query.filter(
                    SchedulerJobMeta.user_id.is_(None)).all():
                person = column = None
                for column in ('decided_by', 'proposed_by', 'last_edited_by'):
                    person = AISchedulerService.owner_person(
                        getattr(meta, column, None), users)
                    if person is not None:
                        break
                if person is None:
                    continue
                params = AISchedulerService._stored_params(meta)
                denial = (AISchedulerService.owner_role_denial(
                              person, meta.action_type)
                          or ('stored job parameters are unreadable'
                              if params is None else AISchedulerService.job_denial(
                                  person, meta.action_type, meta.target_id,
                                  params)))
                if denial:
                    denied += 1
                    logger.warning('[scheduler-owner] 예약 #%s: 기록된 사람(%s, %s)'
                                   '으로 판정이 막혀 책임자 없음으로 둔다 — %s',
                                   meta.id, person.name, column, denial)
                    continue
                meta.user_id = person.id
                AISchedulerService._audit_owner(
                    meta, 'OWNER_BACKFILL',
                    'owner %s from %s' % (person.name, column))
                assigned += 1
            db.session.commit()
        except Exception:
            db.session.rollback()
            logger.exception('[scheduler-owner] 책임자 채우기 실패 — 그대로 둔다')
            return {'assigned': 0, 'released': 0, 'denied': 0,
                    'remaining': None}
        remaining = SchedulerJobMeta.query.filter(
            SchedulerJobMeta.user_id.is_(None)).count()
        logger.info('[scheduler-owner] 책임자 채우기: 채움 %d, 해제 %d, '
                    '판정 막힘 %d, 책임자 없음 %d',
                    assigned, released, denied, remaining)
        return {'assigned': assigned, 'released': released,
                'denied': denied, 'remaining': remaining}

    # @manual ai/scheduler#ai-proposals
    @staticmethod
    def release_owner_jobs(user, reason='owner account deleted', commit=True):
        """사람 계정을 지우거나 끌 때 부른다 — 그 사람이 책임자인 예약을
        "책임자 없음" 으로 돌리고 감사 기록을 남긴다.

        예약은 **멈추지 않는다**(현장 예약을 한꺼번에 세우지 않는다는 결정).
        책임자 없는 예약과 같이 계속 돌고, 스케줄러 화면에 드러나 관리자가
        새 책임자를 지정한다. 말없이 면제되는 대신 보이는 면제가 된다.

        `commit=False` 면 커밋하지 않는다 — 계정 삭제·끄기와 **한 커밋**으로
        묶어, 삭제가 실패했는데 예약만 풀려 있는 일이 없게 한다(호출자가
        실패 때 되돌린다).
        Returns: 풀린 예약 수.
        """
        from aot.databases.models.scheduler import SchedulerJobMeta
        if user is None or getattr(user, 'id', None) is None:
            return 0
        rows = SchedulerJobMeta.query.filter(
            SchedulerJobMeta.user_id == user.id).all()
        for meta in rows:
            meta.user_id = None
            AISchedulerService._audit_owner(
                meta, 'OWNER_REMOVED', '%s: %s' % (reason, user.name or ''))
        if rows:
            if commit:
                db.session.commit()
            logger.warning('[scheduler-owner] 계정(%s)의 예약 %d건을 '
                           '책임자 없음으로 돌림', reason, len(rows))
        return len(rows)

    # @manual ai/scheduler#ai-proposals
    @staticmethod
    def assign_job_owner(meta_id, new_owner, assigned_by=None):
        """책임자 없는 예약에 책임자를 지정한다(관리자 동작).

        새 책임자가 이 종류의 예약을 만들 수 있는 역할인지(`owner_role_denial`)
        보고, 새 책임자로 `job_denial` 을 돌려 — 발화 때마다 받을 것과 같은
        역할·그룹 판정 — 막히면 `JobPermissionDenied` 를 던지고 아무것도
        바꾸지 않는다. 지정 뒤로는 발화마다 그 사람으로 다시 판정한다.
        없는 예약이면 `LookupError`, 책임자가 이미 있거나 보관된 예약이면
        `ValueError`(바꾸기는 이 동작의 범위가 아니다). 꺼진 계정은
        `InactiveOwner`(`ValueError`)로 거부한다.
        """
        from aot.databases.models.scheduler import SchedulerJobMeta
        from aot.tools.mcp_auth import SERVICE_ACCOUNT_PROVIDER
        meta = SchedulerJobMeta.query.get(meta_id)
        if meta is None:
            raise LookupError('job not found')
        if meta.state == JOB_STATE_ARCHIVED:
            raise ValueError('job is archived')
        if AISchedulerService.job_owner_uuid(meta_id) is not None:
            raise ValueError('job already has an owner')
        if (new_owner is None
                or (new_owner.auth_provider or '') == SERVICE_ACCOUNT_PROVIDER):
            raise JobPermissionDenied('owner must be a person')
        if not new_owner.is_enabled:
            raise InactiveOwner('owner account is disabled — enable the '
                                'account first or choose another person')
        # 만들 수 있는 사람만 책임자가 된다 — 안쪽 도구가 읽기 수준이라
        # `job_denial` 이 통과시키는 예약도 여기서 막힌다.
        role_denial = AISchedulerService.owner_role_denial(
            new_owner, meta.action_type)
        if role_denial:
            raise JobPermissionDenied(role_denial)
        params = AISchedulerService._stored_params(meta)
        denial = ('stored job parameters are unreadable' if params is None
                  else AISchedulerService.job_denial(
                      new_owner, meta.action_type, meta.target_id, params))
        if denial:
            raise JobPermissionDenied(denial)
        meta.user_id = new_owner.id
        AISchedulerService._audit_owner(
            meta, 'OWNER_ASSIGNED',
            'owner %s assigned by %s' % (
                new_owner.name, getattr(assigned_by, 'name', None) or '-'),
            actor='HUMAN')
        db.session.commit()
        return meta

    @staticmethod
    def get_jobs(state=None):
        """Get all jobs, optionally filtered by state."""
        from aot.databases.models.scheduler import SchedulerJobMeta
        query = SchedulerJobMeta.query.order_by(SchedulerJobMeta.created_at.desc())
        if state:
            query = query.filter_by(state=state)
        return query.all()

    @staticmethod
    def get_drafts():
        """Get all pending AI proposals awaiting human review."""
        return AISchedulerService.get_jobs(state=JOB_STATE_DRAFT)

    # @ANCHOR: SCHEDULE_CATEGORY_KEYWORDS — lightweight keyword classifier over
    # free-text schedule content, mirroring the existing pattern in
    # AiDocService.classify_weather_device. No schema change (no `category`
    # column on SchedulerJobMeta) — content stays free text, category is derived
    # on read for context-injection grouping only.
    _CATEGORY_KEYWORDS = (
        ('방제', ('방제', '농약', '살포', '병해충', '해충', '살균', '살충')),
        ('정식', ('정식', '이식', '아주심기', '육묘', '파종')),
        ('수확', ('수확', '채취', '따기')),
        ('출하', ('출하', '납품', '배송', '포장작업')),
        ('점검', ('점검', '진단', '확인', '체크')),
        ('청소', ('청소', '세척', '소독')),
        ('관수', ('관수', '급수', '물주기')),
    )

    @staticmethod
    def _classify_schedule_category(content: str) -> str:
        """Return a category label for schedule content, '기타' if no keyword matches."""
        text = (content or '')
        for label, keywords in AISchedulerService._CATEGORY_KEYWORDS:
            if any(kw in text for kw in keywords):
                return label
        return '기타'

    @staticmethod
    def get_schedule_horizon(days_ahead: int = 30, limit: int = 100) -> dict:
        """
        Return upcoming human-scheduled entries from SchedulerJobMeta, bucketed
        into a multi-layer horizon so the AI can reference near-term work in
        detail while staying aware of the month ahead without a token blowout.

        Queries rows where action_type='human', state in (PENDING, APPROVED),
        and schedule_time falls within the next `days_ahead` days (default 30),
        ordered by schedule_time ascending, capped at `limit` rows.

        Returns:
            dict: {
                'imminent':   list[dict] — next 48h, full detail
                'this_week':  list[dict] — 48h to 7 days, full detail
                'this_month': list[dict] — 7 to `days_ahead` days, full detail
                              (get_human_schedule_context summarizes this tier
                              as per-category counts to control context size)
                'truncated':  bool — True if `limit` rows were hit (more may exist
                              beyond `days_ahead` or within it but past the cap)
            }
            Each entry dict: {job_id, job_name, location, target_id,
            category, schedule_time (ISO 8601 UTC), user_id}.
            Returns all-empty-lists dict (never raises) on error.
        """
        # @ANCHOR: GET_SCHEDULE_HORIZON [2026-07-20 — replaces get_pending_human_schedules]
        empty = {'imminent': [], 'this_week': [], 'this_month': [], 'truncated': False}
        try:
            from aot.databases.models.scheduler import SchedulerJobMeta
            now = utc_now()
            week_cutoff = now + timedelta(hours=48)
            month_cutoff = now + timedelta(days=days_ahead)

            rows = (
                SchedulerJobMeta.query
                .filter(
                    SchedulerJobMeta.action_type == 'human',
                    SchedulerJobMeta.state.in_(['PENDING', 'APPROVED']),
                    SchedulerJobMeta.schedule_time >= now,
                    SchedulerJobMeta.schedule_time <= month_cutoff,
                )
                .order_by(SchedulerJobMeta.schedule_time.asc())
                .limit(limit + 1)  # fetch one extra to detect truncation
                .all()
            )

            truncated = len(rows) > limit
            rows = rows[:limit]

            result = {'imminent': [], 'this_week': [], 'this_month': [], 'truncated': truncated}
            for row in rows:
                # job_name/location from params (content + resolved location entity),
                # NOT target_id — target_id is the entity link (a uuid), unreadable as
                # a label. Location makes the future-reference context place-aware.
                try:
                    _p = json.loads(row.params_json) if row.params_json else {}
                except Exception:
                    _p = {}
                content = _p.get('content') or row.reasoning or 'work item'
                entry = {
                    'job_id': row.unique_id,
                    'job_name': content,
                    'location': _p.get('target_name') or None,
                    'target_id': row.target_id if row.target_id and row.target_id != 'none' else None,
                    'category': AISchedulerService._classify_schedule_category(content),
                    'user_id': row.user_id,
                }
                # schedule_time is stored naive (SQLite has no tz type); the project
                # convention is that a naive stored datetime IS UTC (see tz_utils.py).
                # Attach tzinfo BEFORE using it anywhere — both for the aware-cutoff
                # comparison below and for the returned isoformat string, so a bare
                # 'YYYY-MM-DDTHH:MM:SS' (no offset) is never handed to the LLM as if
                # it were local time (it isn't — it's UTC).
                row_time = row.schedule_time
                if row_time is not None and row_time.tzinfo is None:
                    row_time = row_time.replace(tzinfo=timezone.utc)
                entry['schedule_time'] = row_time.isoformat() if row_time else None

                if row_time is not None and row_time <= week_cutoff:
                    result['imminent'].append(entry)
                elif row_time is not None and row_time <= (now + timedelta(days=7)):
                    result['this_week'].append(entry)
                else:
                    result['this_month'].append(entry)
            return result
        except Exception:
            logger.exception("get_schedule_horizon: query failed")
            return empty

    @staticmethod
    def _log_audit(meta, decision, feedback=None):
        """Record decision in the audit log."""
        from aot.databases.models.scheduler import SchedulerAuditLog
        log = SchedulerAuditLog(
            job_meta_id=meta.id,
            actor='HUMAN',
            decision=decision,
            feedback=feedback or '',
            previous_state=JOB_STATE_DRAFT,
            new_state=meta.state
        )
        db.session.add(log)
        db.session.commit()

    @staticmethod
    def _store_feedback_as_note(meta, decision, feedback):
        """Store human feedback as a semantic note for AI context."""
        if not feedback:
            return
        try:
            from aot.databases.models import Notes
            note = Notes(
                name=f"Scheduler {decision}: {meta.action_type} on {meta.target_id}",
                note=f"[{decision}] {feedback}\nOriginal reasoning: {meta.reasoning}",
                category='ai_semantic'
            )
            db.session.add(note)
            db.session.commit()
            # --- EKG FEEDBACK WIRE (005_EDGE_OPTIMIZED_SPECIFICATION / Phase 5 C-4) ---
            try:
                from aot.ai.services.experience_knowledge_graph import EKGService
                from aot.databases.models.ekg import HumanNote
                EKGService.ingest([HumanNote.from_notes_row(note)])
            except Exception as _ekg_exc:
                logger.debug("[EKG] Feedback wire non-critical error: %s", _ekg_exc)
            # --- END EKG WIRE ---
        except Exception as e:
            logger.warning(f"Failed to store feedback as note: {e}")

# @manual ai/overview#safety-approval-model, ai/scheduler#ai-proposals
def _execute_scheduled_action(action_type, target_id, params, meta_id=None):
    """
    Wrapper function called by APScheduler to execute an action.
    Routes through SafetyService validation before actual execution.
    _approved=True: this is a human-approved scheduled execution.
    """
    from aot.ai.services.ai_action_service import AIActionService
    from aot.ai.services.safety_service import SafetyService

    if not _flask_app:
        logger.error("Scheduled action called without _flask_app context")
        return {"status": "error", "message": "Missing app context"}

    with _flask_app.app_context():
        try:
            # 다시 승인을 기다리는 예약(캘린더 편집으로 DRAFT 가 됨)은 돌지 않는다 —
            # 트리거를 못 지웠어도 승인한 옛 내용으로도, 바뀐 내용으로도 실행하지 않는다.
            # (상태를 못 읽으면 예전처럼 진행한다 — 주된 보호는 트리거 삭제다.)
            try:
                from aot.databases.models.scheduler import SchedulerJobMeta as _M
                _row = _M.query.get(meta_id) if meta_id else None
            except Exception:
                _row = None
            if _row is not None and _row.state == JOB_STATE_DRAFT:
                logger.warning("Scheduled action %s skipped: awaiting approval", meta_id)
                return {"status": "skipped", "reason": "awaiting_approval"}
            # 그룹 스코프 재검사 (A1a — docs/design/access-scope-groups.md §6-3·§8-7)
            #
            # **생성 시 한 번 검사하는 것으로는 부족하다.** 잡스토어는 영구이고
            # 발화는 신원 없이 일어나므로, 재검사가 없으면 (1) 그룹에서 뺀
            # 사람이 어제 걸어 둔 예약이 계속 발화하고 (2) "지금 못 켜니 1분
            # 뒤로 예약" 이 제어 게이트의 우회로가 된다. 후자는 게이트를 켠 뒤
            # 남는 구멍 중 **사람이 의도적으로 쓸 수 있는 유일한 것**이라
            # 데몬 면제(§6-1)와 같은 무게로 다루면 안 된다.
            _denied = AISchedulerService._scope_denies(meta_id, action_type,
                                                       target_id, params)
            if _denied:
                logger.error("Scheduled action %s did NOT execute: %s",
                             action_type, _denied)
                if meta_id:
                    AISchedulerService.update_job_state(
                        meta_id, JOB_STATE_FAILED,
                        'NOT EXECUTED: %s' % _denied)
                return {"status": "error", "message": _denied,
                        "call_state": "refused"}

            # Safety validation first
            SafetyService.validate(action_type, target_id, params)

            # 발화를 **책임자로 묶는다**(설계 §6-2a) — 처리기가 실제로 쓸 행을
            # 손에 쥔 자리에서 그 사람의 그룹 스코프로 다시 묻는다. 위의 앞
            # 판정은 인자를 훑는 짐작이라, 처리기가 이름·일정 id 등으로 대상을
            # 푸는 길까지 다 알 수 없다. 요청자 표지도 함께 묶어 인앱 실행층
            # (`execute_action`)이 역할·스코프를 같은 사람으로 판정하게 한다.
            # 책임자가 없으면(시스템 예약) 아무것도 묶지 않는다 — 지금과 같다.
            from aot.ai import ai_request_context as _ai_ctx
            from aot.aot_flask.access import write_scope as _ws
            _owner = AISchedulerService.job_owner_uuid(meta_id)
            _bind = bool(_owner) and AISchedulerService.job_is_write(
                action_type, target_id, params)
            _prev_rq = (_ai_ctx.set_requester(_ai_ctx.Requester(_owner))
                        if _owner else None)

            # Set execution context for the scheduled job
            set_execution_context(source_type='scheduler', source_id=target_id)
            try:
                with _ws.acting_as(_owner if _bind else None,
                                   tool=action_type) as _principal:
                    # _approved=True: job was approved by human via approve_job(); bypass PC-089 gate.
                    result = AIActionService.execute_action(action_type, target_id, params, _approved=True)
                    if _bind and _ws.was_denied(_principal):
                        result = dict(_ws.refusal(), status='error')
                logger.info(f"Scheduled action executed: {action_type} on {target_id} -> {result.get('status')}")
            except _ws.WriteScopeDenied as exc:
                # 실행층이 잡지 못한 거부 — 스케줄러 스레드로 올려 보내지 않고
                # 이 예약만 거부로 끝낸다.
                try:
                    db.session.rollback()
                except Exception:
                    logger.exception('[scheduler-guard] 세션 되돌리기 실패')
                result = dict(_ws.refusal(exc), status='error')
            finally:
                clear_execution_context()
                if _owner:
                    _ai_ctx.restore_requester(_prev_rq)

            # Update SchedulerJobMeta state after execution.
            #
            # 최상위 status 만 보면 안 된다 — 승인 게이트에 걸린 MCP 호출은
            # {"status":"success","result":{...content[].text 안에 pending_approval...}}
            # 로 온다. _job_event_listener 가 나중에 같은 판정을 한 번 더 하지만,
            # 여기서도 같은 헬퍼를 쓰는 이유가 둘 있다: (1) 리스너가 어떤 이유로든
            # 못 돌면 이 값이 최종본이 되고, (2) 아래 500자 자르기가 근거를 잘라내지
            # 않도록 근거 문자열을 **맨 앞**에 붙여야 한다.
            if meta_id:
                import json as _json
                try:
                    _payload = _json.dumps(result, ensure_ascii=False, default=str)
                except Exception:
                    _payload = str(result)
                _not_run = AISchedulerService._retval_indicates_not_executed(result)
                if _not_run:
                    logger.error("Scheduled action %s on %s did NOT execute: %s",
                                 action_type, target_id, _not_run)
                    AISchedulerService.update_job_state(
                        meta_id, JOB_STATE_FAILED,
                        f"NOT EXECUTED: {_not_run} | {_payload}"[:2000])
                elif result.get('status') == 'success':
                    AISchedulerService.update_job_state(
                        meta_id, JOB_STATE_COMPLETED, _payload[:2000])
                else:
                    AISchedulerService.update_job_state(
                        meta_id, JOB_STATE_FAILED,
                        f"status={result.get('status')} | {_payload}"[:2000])

            return result

        except Exception as e:
            logger.exception(f"Error executing scheduled action {action_type} on {target_id}")
            if meta_id:
                try:
                    AISchedulerService.update_job_state(meta_id, JOB_STATE_FAILED, str(e)[:500])
                except Exception:
                    pass
            return {"status": "error", "message": str(e)}

def _on_trigger_fired(sender, **kwargs):
    """Signal handler for trigger_fired."""
    _handle_fired_event('trigger', kwargs.get('trigger_id'), kwargs.get('name'), kwargs.get('next_run'))

def _on_conditional_fired(sender, **kwargs):
    """Signal handler for conditional_fired."""
    _handle_fired_event('conditional', kwargs.get('conditional_id'), kwargs.get('name'), kwargs.get('next_run'))

def _handle_fired_event(source_type, source_id, name, next_run_epoch):
    """Common logic for handling automated fire events with throttling."""
    from aot.ai.services.ai_scheduler_service import _flask_app, _last_fired_at, AISchedulerService
    import time
    from datetime import datetime
    
    now = time.time()
    last_fire = _last_fired_at.get(source_id, 0)

    # Root cause fixed at the source: controller_conditional.py now only
    # sends conditional_fired when AbstractConditional.action_fired was set
    # this cycle (run_action()/run_all_actions() actually called), not on
    # every period tick — see project_scheduler_conditional_flood_incident
    # memory (41,000+ noise rows/month on aot-005 before this). This 5s
    # window is just a plain duplicate-delivery guard, not a volume cap.
    if now - last_fire < 5:
        return
        
    _last_fired_at[source_id] = now
    
    if not _flask_app:
        return

    with _flask_app.app_context():
        try:
            from aot.databases.models.scheduler import SchedulerJobMeta
            from aot.aot_flask.extensions import db
            
            # Record a completed "shadow" job for the timeline
            next_run = datetime.fromtimestamp(next_run_epoch, tz=timezone.utc) if next_run_epoch else None

            
            from aot.databases.models.scheduler import ScheduleType
            meta = SchedulerJobMeta(
                action_type='automated_fire',
                target_id=source_id,
                params_json='{}',
                reasoning=f"Automated execution of {source_type}: {name}",
                proposed_by='SYSTEM',
                approval_required=False,
                state='COMPLETED',
                source_type=source_type,
                executed_at=utc_now(),
                schedule_time=next_run,
                schedule_type=ScheduleType.ai_system,
                user_id=None
            )
            db.session.add(meta)
            db.session.commit()
            logger.debug(f"Recorded automated {source_type} firing for {source_id}")
        except Exception as e:
            logger.error(f"Failed to record automated fire event: {e}")
