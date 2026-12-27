import logging
import time
import json
import threading

import pytz

from aot.utils.timekit import utc_now


from aot.aot_client import DaemonControl
from aot.config import AOT_DB_PATH
from aot.controllers.base_controller import AbstractController
from aot.databases.models import Trigger, Actions, Input, CustomController, InputChannel, DeviceMeasurements, Output, OutputChannel, Misc, SMTP, PID, FunctionRuntimeState
from aot.databases.utils import session_scope
from aot.utils.database import db_retrieve_table_daemon
from aot.utils.actions import parse_action_information, trigger_controller_actions, trigger_action
from aot.utils.system_pi import time_between_range
from aot.utils.influx import get_last_measurement
from aot.utils.timekit import format_labeled, tz_of
from aot.utils.command_origin import TYPE_SEQUENCE as SOURCE_SEQUENCE
from aot.utils.execution_context import set_execution_context, clear_execution_context
from aot.utils import sequence_schedule
from aot.utils.weekly_schedule import (
    DAY_NAMES, active_entry_now, day_action_enabled, day_action_group,
    day_action_duration, from_legacy, is_continuity_boundary, get_today_idx,
    continuous_window_end_epoch, parse_schedule, time_to_minutes, to_legacy,
    window_bounds_epoch, window_start_epoch
)

logger = logging.getLogger(__name__)

# 안전장치가 **정상적으로 개입한** 사건을 남기는 알림 로거. 오류가 아니므로
# warning 이 맞지만, 컨트롤러 로거(`self.logger`)는 log_level_debug 가 꺼지면
# ERROR 로 올라가기 때문에(base_controller.set_log_level_debug — 기본값이 꺼짐)
# 거기에 warning 으로 남기면 한 줄도 기록되지 않는다. 이 로거는 그 게이트를
# 받지 않는 `aot` 의 직계 자식이라(모듈 로거의 자식으로 만들면 ERROR 를 그대로
# 물려받는다) 기본 설정에서도 warning 이 그대로 남는다.
notice_logger = logging.getLogger('aot.sequence_notice')


from aot.utils.sequence_status import (  # noqa: F401  (7c: 순수 계산은 utils 로 옮겼고 여기서 다시 내보낸다)
    _ambiguous_output_tabs,
    resolve_device_details,
    _resolve_device_detail,
    _parse_opts,
    _group_key,
    _margins,
    _total_window,
    _build_slots,
    _format_plan_warning_en,
    build_sequence_status_facts,
    static_status,
)


class SequenceTriggerController(AbstractController, threading.Thread):
    """Sequence trigger controller that executes ordered actions in a timed cycle.

    @phase active
    @stability stable
    @dependency AbstractController, Trigger, Actions, DaemonControl
    @owner foreman
    """

    def _step_output_state(self, opts, states_snapshot=None):
        """Actual device state of a step's target output, or None for non-output
        steps. Reads from a states snapshot (output_states_all) fetched once per
        status build to avoid an RPC per step. Channel-index lookups are cached."""
        try:
            out_ref = opts.get('output')
            if not out_ref:
                return None
            if ',' not in str(out_ref):
                oid = str(out_ref).strip()
                ch_idx = 0
                if not oid:
                    return None
            else:
                oid, cuid = str(out_ref).split(',', 1)
                oid = oid.strip()
                cuid = cuid.strip()
                if cuid in self._chan_idx_cache:
                    ch_idx = self._chan_idx_cache[cuid]
                else:
                    ch_obj = db_retrieve_table_daemon(OutputChannel).filter(
                        OutputChannel.unique_id == cuid).first()
                    ch_idx = ch_obj.channel if ch_obj else 0
                    self._chan_idx_cache[cuid] = ch_idx
            if isinstance(states_snapshot, dict):
                chans = states_snapshot.get(oid)
                if isinstance(chans, dict):
                    # channel keys may be int or str depending on the transport
                    return chans.get(ch_idx, chans.get(str(ch_idx)))
                return None
            # Fallback: single query (used if no snapshot was provided)
            return self.control.output_state(oid, output_channel=ch_idx)
        except Exception:
            return None

    def __init__(self, ready, unique_id):
        threading.Thread.__init__(self)
        super().__init__(ready, unique_id=unique_id, name=__name__)
        self.ready = ready
        self.unique_id = unique_id
        
        # Initialize sequence specific vars
        self.control = DaemonControl()
        self.cycle_start_time = None
        self._fresh_activation = False
        self._had_persisted_cycle = False
        self._handover = {}          # 사이클 경계에서 끄지 않고 넘긴 출력 → 옛 스텝
        self._out_key_cache = {}
        self.activation_timestamp = 0
        self.current_schedule = []
        self.active_actions = set()
        # 켠 스텝 → 그때 켠 `(출력 id, 채널)`. 스텝의 출력 지정이 도는 중에 바뀌어도
        # OFF·재개 확인은 **실제로 켠 출력**으로 간다(검토 S-2, 2026-12-19).
        self._on_targets = {}
        self._close_grace_started = None
        self._runt_logged_start = None
        self._skip_logged_start = None
        self.all_actions_cache = []
        self._chan_idx_cache = {}  # OutputChannel.unique_id -> channel index
        self.logger = logger # Use module-level logger initially
        self.logger_instance = logging.getLogger(f"{__name__}_{unique_id.split('-')[0]}")

    def function_status(self):
        """Returns the status of the controller."""
        steps = []
        cycle_start = self.cycle_start_time
        now = time.time()
        elapsed = now - cycle_start if cycle_start else 0
        
        # Determine status text.
        # `status_code` 는 화면 문구를 고를 **코드**이고 `status_text` 는 로그·
        # 진단용 영어다. 문구는 Flask 쪽이 코드로 고른다 — 여기서 만든 영어는
        # 뷰어의 언어로 바뀔 방법이 없다.
        status_code = 'idle'
        status_text = "Idle"
        wait_s = None
        if self.is_activated:
            if self.start_latency > 0 and (now - self.activation_timestamp) < self.start_latency:
                 wait_s = self.start_latency - (now - self.activation_timestamp)
                 status_code = 'waiting'
                 status_text = f"Waiting ({wait_s:.0f}s)"
            elif not active_entry_now(self.schedule, self.device_tz):
                 status_code = 'outside_window'
                 status_text = "Outside Window"
            elif cycle_start:
                 status_code = 'running'
                 status_text = "Running"
            else:
                 status_code = 'activated'
                 status_text = "Activated"

        if not hasattr(self, 'all_actions_cache'):
             return {'is_activated': self.is_activated,
                     'status_text': 'Initializing',
                     'status_code': 'initializing',
                     'status_facts': {'kind': 'sequence', 'state': 'initializing'}}

        # One snapshot of all output states per status build (not per step) so the
        # widget can show each step's actual device state (pending/fault/offline).
        try:
            _states_snapshot = self.control.output_states_all()
        except Exception:
            _states_snapshot = None

        for act in self.all_actions_cache:
             try:
                 opts = json.loads(act.custom_options) if act.custom_options else {}
             except Exception:
                 opts = {}
             
             # Find in schedule to get start/end times if scheduled
             sched_item = next((i for i in self.current_schedule if i['action'].unique_id == act.unique_id), None)
             
             # Get Action Description (ACTION Column)
             action_desc = act.name if hasattr(act, 'name') and act.name else act.action_type
             if act.action_type in self.dict_actions:
                 # str() — 액션 이름은 lazy_gettext 라 그대로 두면 데몬 RPC(Pyro5)가
                 # `LazyString` 을 직렬화하지 못해 상태 전체가 오류로 돌아온다.
                 action_desc = str(self.dict_actions[act.action_type]['name'])

             # Get Device Details (NAME Column)
             target_id = act.do_unique_id or opts.get('output') or opts.get('input')
             device_detail = _resolve_device_detail(target_id)

             # Prepare original duration for display
             display_duration = ""
             try:
                 if 'action_duration' in opts: display_duration = str(opts['action_duration'])
                 elif 'duration' in opts: display_duration = str(opts['duration'])
             except Exception: pass

             steps.append({
                 'unique_id': act.unique_id,
                 'action_id': act.id,
                 'action_name': action_desc,  # Renamed from 'name'
                 'device_detail': device_detail, # New field
                 'type': opts.get('sequence_mode', 'single'),
                 'enabled': opts.get('enabled', True),
                 'start': sched_item['start'] if sched_item else None,
                 'end': sched_item['end'] if sched_item else None,
                 'original_duration': display_duration,
                 'group_name': (opts.get('group_name') or '').strip() or None,
                 'display_name': (opts.get('display_name') or '').strip() or None,
                 'total_lead': _margins(opts)[0],
                 'total_lag': _margins(opts)[1],
                 'is_active': act.unique_id in self.active_actions,
                 # Actual device state of the target output ('on'/'off'/'pending'/
                 # 'fault'/number/None) so the widget shows offline/pending per step
                 # instead of trusting the schedule alone.
                 'output_state': self._step_output_state(opts, _states_snapshot),
             })
             
        today_idx = get_today_idx(self.device_tz)
        active = active_entry_now(self.schedule, self.device_tz)
        today_entry = self.schedule.get('days', {}).get(str(today_idx), {})
        status = {
            'is_activated': self.is_activated,
            'status_text': status_text,
            'status_code': status_code,
            'window_start': today_entry.get('start', self.window_start_time),
            'window_end': today_entry.get('end', self.window_end_time),
            'period': self.sequence_cycle_duration,
            'cycle_start_time': cycle_start if cycle_start else 0,
            'elapsed': elapsed,
            'weekdays': self.timer_weekday,
            'schedule': self.schedule,
            'today': today_idx,
            'today_window': {'start': active[1]['start'], 'end': active[1]['end'], 'period': active[1]['period']} if active else None,
            'steps': steps
        }
        status['status_facts'] = build_sequence_status_facts(
            status, status_code, wait_s=wait_s)
        return status

    @staticmethod
    def get_static_status(unique_id):
        """Returns the status of the sequence from DB (for inactive controllers)."""
        return static_status(unique_id)

    @staticmethod
    def plan_for_day(unique_id, day_idx, labels=True):
        """What this sequence actually does on one weekday, as wall-clock slots.

        get_static_status() answers only for *today*, so anyone configuring
        another weekday had no way to check their work — the schedule JSON says
        which steps are enabled and how long they run, but the running order and
        the resulting times come from slot maths that lived only inside the
        controller. Resolving it here lets callers (the AI tools, tests) show
        "Thu 21:00-21:40 v321+v322" instead of a raw map.

        Read-only and DB-derived; safe to call from any process.

        ``labels=False`` skips resolving each step's device name (``devices`` /
        ``excluded`` come back empty strings). Callers that only read
        ``runs`` / ``warning_codes`` — the dashboard's per-weekday badges — pass
        it: with labels, 7 weekdays x ~8 steps cost ~56 name lookups (up to 4
        queries each) and made the dashboard's first HTML ~0.7s slower
        (측정: 김제 대시보드 view 1.35s 중 0.74s).
        """
        trigger = db_retrieve_table_daemon(Trigger, unique_id=unique_id)
        if not trigger:
            return {"error": f"Trigger {unique_id} not found"}

        sched = sequence_schedule.load(trigger)
        entry = (sched.get('days') or {}).get(str(day_idx), {})
        day_name = DAY_NAMES[day_idx] if 0 <= day_idx <= 6 else str(day_idx)

        out = {
            "day": day_idx,
            "day_name": day_name,
            "runs": bool(entry.get('enabled', True)),
            "window_start": entry.get('start'),
            "window_end": entry.get('end'),
            "period_seconds": entry.get('period'),
            "slots": [],
            "excluded": [],
            "warnings": [],
        }
        if not out["runs"]:
            return out

        actions = db_retrieve_table_daemon(Actions).filter(
            Actions.function_id == unique_id).all()
        try:
            actions = sorted(actions, key=lambda x: x.position)
        except Exception:
            actions = sorted(actions, key=lambda x: x.id)

        # 이름은 대상 전체를 표마다 한 번씩만 읽어 둔다(`resolve_device_details`).
        # 스텝마다 낱개로 풀면 스텝 수 x 표 수만큼 조회가 곱해진다.
        details = None
        if labels:
            details = resolve_device_details([
                a.do_unique_id or _parse_opts(a).get('output') or _parse_opts(a).get('input')
                for a in actions
                if not (_parse_opts(a).get('display_name') or '').strip()])

        def _label(a):
            if not labels:
                return ''
            o = _parse_opts(a)
            return (o.get('display_name') or '').strip() or _resolve_device_detail(
                a.do_unique_id or o.get('output') or o.get('input'), details)

        on, off = [], []
        for a in actions:
            o = _parse_opts(a)
            (on if day_action_enabled(sched, day_idx, a.unique_id,
                                      o.get('enabled', True)) else off).append(a)
        out["excluded"] = [_label(a) for a in off]

        singles = [a for a in on if _parse_opts(a).get('sequence_mode', 'single') != 'total']
        totals = [a for a in on if _parse_opts(a).get('sequence_mode', 'single') == 'total']

        overlap = float(trigger.output_duration or 0)
        slots = _build_slots(
            singles, lambda a: day_action_group(sched, day_idx, a.unique_id, _group_key(a)))

        try:
            base_min = time_to_minutes(entry.get('start') or '00:00')
        except ValueError:
            base_min = 0

        def _clock(seconds):
            total = int(base_min * 60 + seconds)
            return f"{(total // 3600) % 24:02d}:{(total % 3600) // 60:02d}"

        prev_end = span = 0.0
        for i, (gname, members) in enumerate(slots):
            rep = members[0]
            step = float(day_action_duration(
                sched, day_idx, rep.unique_id,
                float(_parse_opts(rep).get('action_duration', 0) or 0)))
            head = overlap if i > 0 else 0
            tail = overlap if i < len(slots) - 1 else 0
            start_t = max(0.0, prev_end - overlap) if i > 0 else 0.0
            end_t = start_t + head + step + tail
            prev_end = end_t
            span = max(span, end_t)
            out["slots"].append({
                "starts_at": _clock(start_t), "ends_at": _clock(end_t),
                "minutes": round((end_t - start_t) / 60, 1),
                "devices": [_label(a) for a in members],
                "simultaneous": len(members) > 1,
                "group": gname,
            })

        for a in totals:
            s, e = _total_window(_parse_opts(a), span or float(entry.get('period') or 0))
            out["slots"].append({
                "starts_at": _clock(s), "ends_at": _clock(e),
                "minutes": round((e - s) / 60, 1),
                "devices": [_label(a)], "simultaneous": False,
                "group": None, "spans_whole_cycle": True,
            })

        out["one_pass_seconds"] = span
        try:
            window_sec = (time_to_minutes(entry['end']) - time_to_minutes(entry['start'])) * 60
        except (KeyError, ValueError):
            window_sec = None
        period = float(entry.get('period') or 0)

        # Structured twin of the English sentences below. The AI tools
        # (get_function_detail, configure_sequence_day) read out["warnings"]
        # verbatim, but the web UI (function settings modal, sequence widget)
        # needs the SAME findings translated — keeping the facts here as data
        # (not just English prose) lets aot.aot_flask.utils.utils_trigger.
        # sequence_schedule_day_warnings() localize them without
        # re-implementing this slot maths. 2026-09-25: before this, the web UI
        # only ever showed a "period > window" toast (weekly_schedule.
        # build_warnings), missing the restart-mid-pass and repeats-per-day
        # cases below entirely.
        warning_codes = []
        if not out["slots"]:
            warning_codes.append({"code": "empty"})
        if window_sec is not None and span > window_sec:
            warning_codes.append({"code": "window_cutoff", "span": span, "window_sec": window_sec})
        if period and span > period:
            warning_codes.append({"code": "period_restart", "span": span, "period": period})
        # Only a genuine repeat is worth flagging. The old guard (period <
        # window) fired even when the window fits exactly one pass, producing
        # "runs about 1 times that day, not once" — self-contradictory, and the
        # caller relays these warnings to the user verbatim.
        repeats = int(window_sec // period) if (window_sec and period) else 0
        out["runs_per_day"] = repeats or (1 if out["slots"] else 0)
        if repeats >= 2 and out["slots"]:
            warning_codes.append({"code": "repeats_per_day", "period": period,
                                   "window_sec": window_sec, "repeats": repeats})

        out["warning_codes"] = warning_codes
        out["warnings"] = [_format_plan_warning_en(w) for w in warning_codes]
        return out

    def initialize_variables(self, cold_start=True):
        """`cold_start=True` 는 스레드가 갓 시작된 경우(데몬 기동/재활성화) —
        이때만 저장된 사이클을 재개한다. `refresh_settings()` 가 부르는
        `cold_start=False` 에서는 재개를 건너뛴다 — 그 이유는 아래 참조."""
        self.trigger = db_retrieve_table_daemon(Trigger, unique_id=self.unique_id)
        if not self.trigger:
            self.running = False
            return

        self.is_activated = self.trigger.is_activated

        # Honor the per-function debug log option: with it off the logger sits at
        # INFO and the demoted debug() operational logs are dropped; turning it on
        # records them.
        self.log_level_debug = self.trigger.log_level_debug
        self.set_log_level_debug(self.log_level_debug)

        # Resolve device timezone so window comparisons use the user's local clock,
        # not the server's UTC clock.  Falls back to UTC if coords/tz are missing.
        self.device_tz = str(tz_of(self.trigger))

        # Keep legacy fields for backward compat / static status fallback
        self.window_start_time = self.trigger.timer_start_time or "00:00"
        self.window_end_time = self.trigger.timer_end_time or "00:00"
        self.sequence_cycle_duration = float(self.trigger.period or 3600)
        self.action_overlap_duration = float(self.trigger.output_duration or 0)
        self.start_latency = float(self.trigger.timer_start_offset or 0)
        # 0 은 여기서 "설정 안 됨" 이 아니라 **"신선도 제한 없음"** 이다 —
        # get_dynamic_duration() 이 이 값을 InfluxDB 쿼리의 past_sec 로
        # 넘기면 query_flux() 가 `if past_sec:` 로만 판정해 0(과 None)
        # 둘 다 range 필터 없이 전체 이력을 본다. None(컬럼이 비어 있음)만
        # 300 으로 대체하고, 명시적 0 은 그대로 둔다 — 0 을 "유효한 값"
        # 으로 보존하는 쪽은 test_sequence_widget_display_refresh.py 의
        # test_zero_is_a_real_value_not_a_missing_one 이 이미 지키고 있다.
        # (2026-09-25: 새 시퀀스가 이 컬럼 기본값 0 을 그대로 물려받는
        # 문제는 함수 생성 시점에서 고친다 — utils_function.function_add()
        # 참고. 여기서 0 의 의미 자체를 바꾸지 않는다.)
        self.input_validity_duration = float(
            self.trigger.time_offset_minutes if self.trigger.time_offset_minutes is not None else 300)
        self.timer_weekday = getattr(self.trigger, 'timer_weekday', None) or ''

        # Weekly schedule: parse from timer_schedule JSON, fall back to legacy columns
        self.schedule = sequence_schedule.load(self.trigger)
        # 주기는 레거시 컬럼(per_day 면 첫 활성 요일의 거울)이 아니라 오늘 항목에서
        # 읽는다. 재개 판단(_load_runtime_state 의 '낡음')이 이 값을 쓴다.
        self.sequence_cycle_duration = sequence_schedule.today_period(
            self.schedule, self.device_tz, self.sequence_cycle_duration)
        # Track which day's window is currently active (for continuity detection)
        self.active_weekday = None
        
        self.dict_actions = parse_action_information()

        # Resume an in-progress cycle across a daemon restart (see
        # _load_runtime_state) instead of always starting fresh at elapsed=0.
        #
        # **비활성 시퀀스는 절대 재개하지 않는다.** initialize_variables 는 데몬
        # 기동 때만 도는 게 아니라 refresh_settings() 를 통해 설정 변경·순서
        # 저장·활성 토글에서도 돈다. 예전에는 여기에 가드가 없어서, 꺼 놓은
        # 시퀀스에 대해서도 _load_runtime_state → _resync_after_resume →
        # output_on 까지 내려가 **밸브를 남은 시간만큼 다시 열었다**.
        # active_actions 는 이 함수가 지우지 않으므로, 로드를 건너뛰어도 돌고
        # 있던 스텝은 loop() 의 비활성 분기가 stop_all_active() 로 끝까지 끈다.
        #
        # **`cold_start=False`(refresh_settings) 에서는 활성이어도 건너뛴다.**
        # 이것이 뒤에 발견된 두 번째, 더 조용한 변종이다 — 실측(로컬,
        # 2026-09-04 20:20:38): 창이 막 닫혀 loop() 스레드가 `stop_all_active()`
        # 로 밸브 2개를 끄는 바로 그 순간, 위젯의 요일별 시간휠 저장이 쏜
        # `refresh_daemon_trigger_settings` RPC 가 **다른 스레드에서** 이
        # 함수를 동시에 돌렸다. 그 RPC 시점엔 아직 `is_activated=True` 였으므로
        # 가드를 통과해 `_load_runtime_state()` 가 **막 껐지만 DB 저장이 아직
        # 안 끝난** 예전 스냅샷(active_actions에 그 2개가 남아 있음)을 읽었고,
        # `_resync_after_resume()` 는 실제 장치가 꺼진 것을 "재시작으로 꺼졌다"
        # 로 오인해 남은 시간만큼 **다시 켰다**(로그: "재개했으나 출력이 꺼져
        # 있습니다 … 남은 1162초만큼 다시 켭니다" × 2, 창 닫힘 오류 로그 직후
        # 28ms/76ms 뒤). 사용자 보고("종료 시간을 바꿔도/비활성화해도 멈추지
        # 않는다")와 정확히 일치한다.
        #
        # `refresh_settings()` 는 재시작이 아니라 "이미 살아서 돌고 있는
        # 스레드의 설정을 다시 읽는 것"이다 — 그 스레드의 `self.active_actions`
        # 가 이미 정본이므로, DB 스냅샷으로 되읽을 이유가 없고 되읽으면 방금
        # 위와 같이 살아있는 상태를 낡은 스냅샷으로 덮어쓸 위험만 남는다.
        self._had_persisted_cycle = False
        if self.is_activated:
            if cold_start:
                self._load_runtime_state()
        elif self.active_actions:
            self.logger.debug(
                f"Sequence {self.unique_id}: 비활성 상태라 사이클을 재개하지 않는다 "
                f"(진행 중이던 스텝 {len(self.active_actions)}개는 loop 이 끈다).")

        # 방금 켠 것인가(위 두 갈래 어느 쪽도 사이클을 복원하지 못한 진짜 콜드
        # 스타트) — `_next_cycle_start()` 가 첫 사이클의 기준점을 격자가 아니라
        # **지금**으로 잡게 하는 신호다. 격자 앵커링(2026-08-28 표류 수정,
        # [[project_sequence_cycle_grid_drift]])은 "하루 내내 도는 스레드가
        # 몇 시간에 한 번씩 사이클을 새로 여는 상황"의 표류를 막으려는 것이지,
        # "방금 활성화한 순간" 과는 무관하다. 그런데 `cycle_start_time is None`
        # 조건만으로 갈리다 보니 활성화 직후 첫 판정도 같은 분기를 타서, 창이
        # 3시간 주기인데 오후 2시 50분에 켜면 즉시 "14:30 격자점부터 이미
        # 2시간 20분 지남" 으로 계산돼 이번 슬롯의 모든 스텝이 이미 끝난
        # 것처럼 처리됐다(실측 2026-09-05: `resume_on_activate=처음부터 시작`
        # 로 재활성화했는데도 elapsed 8936초로 시작 — 재개 저장 상태와는
        # 무관한 별도 경로).
        #
        # ⚠ **`cycle_start_time is None` 만으로 가르면 데몬 재시작까지 휩쓴다.**
        # 저장된 사이클이 주기보다 낡으면 `_load_runtime_state` 도 복원을
        # 포기하므로 그때도 None 인데, 그것은 "사용자가 방금 켰다" 가 아니라
        # "데몬이 한 주기 넘게 내려가 있었다" 이다. 거기서 지금을 기준으로
        # 잡으면 그날 남은 사이클이 전부 재시작 시각으로 밀려 — 정각 05:30·
        # 06:30 으로 5일 연속 검증했던 격자가 깨진다(2026-08-28 표류 수정).
        # 그래서 **저장된 사이클이 있었는지**(`_had_persisted_cycle`, 낡아서
        # 못 썼더라도 True)를 함께 본다:
        #
        #   저장 사이클 없음(신규·"처음부터 시작"으로 비운 뒤) → 지금부터
        #   저장 사이클 있었음(복원했거나 낡음)               → 격자
        #
        # 한 번 쓰고 나면(`_next_cycle_start`) 꺼진다 — 그날 남은 시간 동안의
        # 자연스러운 창 재개방/요일 전환은 여전히 격자에 맞춘다.
        self._fresh_activation = (
            cold_start
            and self.cycle_start_time is None
            and not self._had_persisted_cycle)

        self.ready.set()
        self.running = True

    # ------------------------------------------------------------------ #
    # Runtime-state persistence (resume across daemon restart)
    # ------------------------------------------------------------------ #
    def _load_runtime_state(self):
        """Restore cycle_start_time / active_weekday / active_actions from
        FunctionRuntimeState so a daemon restart resumes the in-progress
        cycle instead of restarting it from elapsed=0 (which would otherwise
        re-issue ON downlinks for outputs that are already running and
        extend their total on-time). Only takes effect if run_finally()
        actually persisted state on the previous shutdown (see below) --
        an ungraceful kill (SIGKILL/crash) leaves no persisted state and
        this simply falls through to the normal fresh-cycle start.
        """
        try:
            with session_scope(AOT_DB_PATH) as sess:
                row = sess.query(FunctionRuntimeState).filter(
                    FunctionRuntimeState.function_id == self.unique_id).first()
                if row is None or not row.last_cycle_ts:
                    return
                ts = float(row.last_cycle_ts)
                active_vars = json.loads(row.active_vars_json or '{}')
                sess.expunge_all()

            # 여기까지 왔다는 것은 **이 시퀀스가 돌던 사이클이 저장돼 있었다**는
            # 뜻이다(낡아서 못 쓰더라도). `_fresh_activation` 이 이 사실을 본다 —
            # 아래 '낡음' 분기로 빠져도 그것은 "사용자가 방금 켰다" 가 아니라
            # "데몬이 오래 내려가 있었다" 이므로, 첫 사이클을 지금부터가 아니라
            # 격자에 맞춰야 한다(2026-08-28 표류 수정을 그대로 유지).
            self._had_persisted_cycle = True

            # Don't resume a cycle whose scheduled window has already fully
            # elapsed while the daemon was down (e.g. down for days) --
            # starting fresh is the correct/expected behavior there.
            elapsed = time.time() - ts
            if elapsed >= self.sequence_cycle_duration:
                self.logger.debug(
                    f"Sequence {self.unique_id}: persisted cycle from "
                    f"{ts} is stale (older than the cycle period) — starting fresh.")
                return
            if elapsed < 0:
                # 저장 시각이 지금보다 미래 = 시계가 뒤로 간 채 올라왔다(시계 장치
                # 없는 보드가 마지막 저장 시각으로 부팅 등). 그대로 복원하면 경과가
                # 음수라 시계가 따라잡을 때까지 사이클이 서지 않는다. 격자에 맞춰
                # 새로 시작한다(위 `_had_persisted_cycle` 가 격자 정렬을 맡는다).
                self.logger.warning(
                    f"Sequence {self.unique_id}: 저장된 사이클 시각이 지금보다 "
                    f"{-elapsed:.0f}초 미래입니다(시계 역행) — 복원하지 않고 새로 시작합니다.")
                return

            self.cycle_start_time = ts
            self.active_weekday = active_vars.get('active_weekday')
            restored_actions = active_vars.get('active_actions') or []
            self.active_actions = set(restored_actions)
            # 이 키가 없는 옛 저장분이면 비어 있고, 그때는 예전처럼 현재 설정으로 푼다.
            self._on_targets = {}
            for aid, t in (active_vars.get('on_targets') or {}).items():
                try:
                    if aid in self.active_actions and t and t[0]:
                        self._on_targets[aid] = (t[0], int(t[1]))
                except (TypeError, ValueError, IndexError):
                    continue

            # Rebuild the schedule for the resumed cycle directly (bypassing
            # start_new_cycle(), which would call stop_all_active() and undo
            # the very continuity we're restoring).
            self.build_cycle_schedule()

            # 복원한 믿음을 장치의 실제 상태와 맞춘다.
            self._resync_after_resume()

            self.logger.info(
                f"Sequence {self.unique_id}: resumed cycle from persisted state "
                f"(elapsed={time.time() - ts:.0f}s, {len(restored_actions)} "
                f"action(s) already active) — no re-dispatch on restart.")
        except Exception:
            self.logger.exception(
                f"Sequence {self.unique_id}: runtime state load failed — "
                "starting with a clean cycle.")

    def _save_runtime_state(self):
        """Persist cycle_start_time / active_weekday / active_actions so a
        later restart can resume via _load_runtime_state(). Called on every
        active_actions transition (see turn_on_action/turn_off_action) and
        as a final flush from run_finally() on a process-level stop."""
        try:
            with session_scope(AOT_DB_PATH) as sess:
                row = sess.query(FunctionRuntimeState).filter(
                    FunctionRuntimeState.function_id == self.unique_id).first()
                if row is None:
                    row = FunctionRuntimeState(function_id=self.unique_id)
                    sess.add(row)
                row.last_cycle_ts = float(self.cycle_start_time or 0.0)
                row.active_vars_json = json.dumps({
                    'active_weekday': self.active_weekday,
                    'active_actions': list(self.active_actions),
                    'on_targets': {
                        aid: list(t) for aid, t in self._on_target_map().items()
                        if aid in self.active_actions},
                })
                row.updated_at = time.time()
                sess.commit()
        except Exception:
            self.logger.exception(
                f"Sequence {self.unique_id}: runtime state save failed — "
                "a restart before the next successful save will start fresh.")

    @staticmethod
    def _resume_on_activate(db_trigger):
        """다시 켤 때 이어서 가는가. 알 수 없으면 **이어서**(기존 동작)로 본다.

        컬럼이 없는 설치나 조회 실패에서 '처음부터' 로 넘어가면, 아무도 그렇게
        정하지 않았는데 진행 중이던 관수가 사라진다.
        """
        try:
            value = getattr(db_trigger, 'resume_on_activate', None)
        except Exception:
            return True
        return True if value is None else bool(value)

    def _clear_runtime_state(self):
        """저장된 사이클을 지운다 — 다음에 켜면 처음부터 시작한다.

        비활성화가 "잠깐 멈춤" 인지 "그만" 인지는 시스템이 알 수 없다. 그래서
        시퀀스의 `resume_on_activate` 로 사용자가 정한다. 지우지 않으면
        `_load_runtime_state()` 가 주기 안에서는 그 사이클을 되살리므로, 설정을
        고치고 다시 돌리려는 사람은 주기가 지나기를 기다리는 수밖에 없었다.
        """
        try:
            with session_scope(AOT_DB_PATH) as sess:
                row = sess.query(FunctionRuntimeState).filter(
                    FunctionRuntimeState.function_id == self.unique_id).first()
                if row is None:
                    return
                row.last_cycle_ts = 0.0
                row.active_vars_json = json.dumps({})
                row.updated_at = time.time()
                sess.commit()
            self.logger.info(
                f"Sequence {self.unique_id}: 저장된 사이클을 지웠습니다 — "
                "다시 켜면 처음부터 시작합니다.")
        except Exception:
            self.logger.exception(
                f"Sequence {self.unique_id}: runtime state clear failed — "
                "다시 켤 때 이전 사이클을 이어서 갈 수 있습니다.")

    def get_dynamic_duration(self, source_id):
        if not source_id:
            return None
        
        input_id = source_id
        measurement_id = None

        # Handle comma-separated IDs (InputID, MeasurementID)
        if ',' in source_id:
            parts = source_id.split(',')
            input_id = parts[0]
            if len(parts) > 1 and parts[1].strip():
                measurement_id = parts[1].strip()

        # Check Input
        inp = db_retrieve_table_daemon(Input, unique_id=input_id)
        if inp:
            found_val = None
            
            # Strategy: If specific measurement ID is provided, try that first and exclusively
            if measurement_id:
                val_tuple = get_last_measurement(input_id, measurement_id, max_age=int(self.input_validity_duration))
                if val_tuple and val_tuple[0] is not None and val_tuple[1] is not None:
                     try:
                         val = float(val_tuple[1])
                         age = time.time() - float(val_tuple[0])
                         found_val = abs(val)
                         self.logger.debug(f"Dynamic Duration ACCEPTED (Specific): {found_val} (Raw={val}, Age={age:.1f}s)")
                         return found_val
                     except Exception as e:
                         self.logger.error(f"Error parsing dynamic value tuple {val_tuple}: {e}")
            
            # --- Fallbacks if no measurement ID provided or lookup failed (only if no specific ID was requested?)
            # Actually, if the user requested a specific ID (measurement_id) and it failed, we probably shouldn't guess others.
            # But technically, if the ID was just garbage or old format, falling back *might* be okay, 
            # but in this case (Temperature vs Dewpoint), falling back is EXACTLY what caused the bug (finding the wrong one).
            
            if measurement_id:
                 self.logger.warning(f"Specific dynamic duration ID {measurement_id} yielded no value. Returning None.")
                 return None

            # ... below is for when NO specific measurement ID is provided (legacy or single-value inputs)
            
            # Strategy: Find valid measurement ID from InputChannels
            channels = db_retrieve_table_daemon(InputChannel).filter(InputChannel.input_id == input_id).all()
            meas_ids = [c.unique_id for c in channels]
            
            # Fallback 1: Use Input ID itself as measurement ID (common for single-value inputs)
            if not meas_ids:
                meas_ids.append(input_id)

            # Fallback 2: Check Input object attributes directly (in-memory updates)
            direct_value = None
            for attr in ('last_value', 'value', 'measurement'):
                if hasattr(inp, attr):
                    val = getattr(inp, attr)
                    if val is not None:
                        direct_value = val
                        break
            
            if direct_value is not None:
                 try:
                     final_val = abs(float(direct_value))
                     self.logger.debug(f"Dynamic Duration ACCEPTED (Direct): {final_val}")
                     return final_val
                 except Exception:
                     pass

            # Fallback 3: Check DeviceMeasurements table (for inputs without explicit channels)
            if not meas_ids or meas_ids == [input_id]: # Avoid duplicates if fallback 1 ran
                 if meas_ids == [input_id]: meas_ids = []
                 dev_meas = db_retrieve_table_daemon(DeviceMeasurements).filter(DeviceMeasurements.device_id == input_id).all()
                 for dm in dev_meas:
                     meas_ids.append(dm.unique_id)
            
            # Fallback 4: Use Input ID itself as measurement ID (last resort)
            if not meas_ids:
                meas_ids.append(input_id)

            for meas_id in meas_ids:
                # Pass max_age to let InfluxDB filter by time, matching controller_pid.py logic
                val_tuple = get_last_measurement(input_id, meas_id, max_age=int(self.input_validity_duration))

                if val_tuple and val_tuple[0] is not None and val_tuple[1] is not None:
                    try:
                        ts = float(val_tuple[0])
                        val = float(val_tuple[1])
                        
                        # Age check is sufficiently handled by get_last_measurement (InfluxDB query)
                        # but we can log it for info.
                        age = time.time() - ts
                        
                        found_val = abs(val)
                        self.logger.debug(f"Dynamic Duration ACCEPTED: {found_val} (Raw={val}, Age={age:.1f}s)")
                        return found_val
                    except Exception as e:
                        self.logger.error(f"Error parsing dynamic value tuple {val_tuple}: {e}")
            
            if found_val is None:
                 self.logger.warning(f"No valid measurements found for Input {input_id}")
                
        else:
             self.logger.warning(f"Input object {input_id} not found in DB")

        # Check PID
        pid_obj = db_retrieve_table_daemon(PID, unique_id=input_id)
        if pid_obj:
            if measurement_id:
                meas_ids = [measurement_id]
            else:
                dev_meas = db_retrieve_table_daemon(DeviceMeasurements).filter(DeviceMeasurements.device_id == input_id).all()
                meas_ids = [dm.unique_id for dm in dev_meas]

            for meas_id in meas_ids:
                val_tuple = get_last_measurement(input_id, meas_id, max_age=int(self.input_validity_duration))
                if val_tuple and val_tuple[0] is not None and val_tuple[1] is not None:
                    try:
                        val = float(val_tuple[1])
                        found_val = abs(val)
                        self.logger.debug(f"Dynamic Duration ACCEPTED (PID): {found_val}")
                        return found_val
                    except Exception as e:
                        self.logger.error(f"Error parsing dynamic value tuple {val_tuple}: {e}")

            self.logger.warning(f"No valid measurements found for PID {input_id}")
            return None

        # Check CustomController (Function) - Placeholder for future expansion
        func = db_retrieve_table_daemon(CustomController, unique_id=source_id)
        if func:
             pass

        return None

    def build_cycle_schedule(self):
        """Builds the schedule for the new cycle."""
        actions = db_retrieve_table_daemon(Actions).filter(Actions.function_id == self.unique_id).all()
        
        # Sort actions by GridStack position. Actions.position resolves the
        # drag-reorder key (gridstack_y) with legacy 'position' fallback, so
        # this stays in sync with the modal's visual order.
        try:
            actions = sorted(actions, key=lambda x: x.position)
        except Exception as e:
            self.logger.error(f"Error sorting actions: {e}")
            actions = sorted(actions, key=lambda x: x.id)
            
        self.all_actions_cache = actions

        # Filter Enabled Actions (per-day actions map overrides global flag)
        day_idx = self.active_weekday if self.active_weekday is not None else get_today_idx(self.device_tz)
        enabled_actions = []
        for a in actions:
            try:
                opts = json.loads(a.custom_options) if a.custom_options else {}
            except Exception:
                opts = {}

            if day_action_enabled(self.schedule, day_idx, a.unique_id, opts.get('enabled', True)):
                 enabled_actions.append(a)
            else:
                 self.logger.debug(f"Action {a.unique_id} skipped (Disabled for day {day_idx})")

        schedule = []
        
        # Split actions
        single_actions = [a for a in enabled_actions if (json.loads(a.custom_options).get('sequence_mode', 'single') if a.custom_options else 'single') != 'total']
        total_actions = [a for a in enabled_actions if (json.loads(a.custom_options).get('sequence_mode', 'single') if a.custom_options else 'single') == 'total']
        
        # 1. Process Single Actions to determine total sequence time.
        #    Grouped actions (shared group_name) collapse into one slot so they
        #    fire simultaneously with a single common duration. Group membership
        #    and duration honor per-weekday overrides for the active day.
        prev_end_time = 0.0
        max_end_time = 0.0

        def _group_of(a):
            return day_action_group(self.schedule, day_idx, a.unique_id, _group_key(a))
        def _dur_of(a):
            return day_action_duration(self.schedule, day_idx, a.unique_id,
                                       float(_parse_opts(a).get('action_duration', 0)))

        slots = _build_slots(single_actions, _group_of)
        count = len(slots)
        overlap = self.action_overlap_duration

        for i, (gname, members) in enumerate(slots):
            # A group's duration is common: use the representative (first-seen,
            # lowest-position member) for the slot's base/dynamic duration.
            rep = members[0]
            opts = _parse_opts(rep)

            base_duration = float(_dur_of(rep))
            dyn_source = opts.get('action_duration_id')

            # Step Time (Base Duration)
            step_time = base_duration

            if dyn_source:
                dyn_val = self.get_dynamic_duration(dyn_source)
                self.logger.debug(f"Action {rep.unique_id} Dynamic Source {dyn_source} -> {dyn_val}")
                if dyn_val is not None and dyn_val > 0:
                    step_time = dyn_val
                else:
                    self.logger.debug(f"Action {rep.unique_id} Dynamic Value invalid/none, using base: {base_duration}")

            # [Logic Update] Determine Overlaps based on position (Head/Tail)
            head_overlap = overlap if i > 0 else 0
            tail_overlap = overlap if i < count - 1 else 0

            # Total active duration = Head + Base + Tail
            total_on_duration = head_overlap + step_time + tail_overlap

            # Start Time
            if i == 0:
                start_t = 0.0
            else:
                # Start 'overlap' seconds before the previous one ends
                # This naturally handles the head overlap extension alignment
                start_t = prev_end_time - overlap

            if start_t < 0: start_t = 0.0

            end_t = start_t + total_on_duration

            self.logger.debug(f"Schedule: slot={gname or rep.unique_id} members={len(members)} start={start_t:.1f} end={end_t:.1f} step={step_time} head={head_overlap} tail={tail_overlap}")

            # Update previous end time for next iteration
            prev_end_time = end_t

            if end_t > max_end_time:
                max_end_time = end_t

            # Every member of the slot shares the same on/off window.
            for action in members:
                schedule.append({
                        'action': action,
                        'start': start_t,
                        'end': end_t,
                        'is_output': 'output' in action.action_type,
                        'type': 'single',
                        'group_name': gname
                    })

        # Total Sequence Duration derived from Single actions
        total_mode_duration = max_end_time
        if total_mode_duration == 0:
             # If no single actions, maybe fallback to period? 
             # Or 0? User said "Sum of all single operation times" (actually meant "Span of sequence").
             # If no single actions, this mode is useless or just runs for period?
             # Let's fallback to period if 0, to avoid breaking pure 'total' setups.
             total_mode_duration = self.sequence_cycle_duration

        # 2. Add Total Actions
        for action in total_actions:
             start_t, end_t = _total_window(
                 _parse_opts(action), total_mode_duration,
                 self.logger, action.unique_id)
             schedule.append({
                    'action': action,
                    'start': start_t,
                    'end': end_t,
                    'is_output': 'output' in action.action_type,
                    'type': 'total'
                })
            
        self.current_schedule = schedule

    def loop(self):
        last_log_time = 0
        was_activated = self.is_activated
        
        while self.running:
            if not self.is_activated:
                if was_activated:
                     self.logger.debug(f"Sequence {self.unique_id} DEACTIVATED. Stopping all actions.")
                     self.stop_all_active()
                     was_activated = False
                     self.activation_timestamp = 0

                if time.time() - last_log_time > 10:
                    self.logger.debug(f"Sequence {self.unique_id} loop running but NOT ACTIVATED.")
                    last_log_time = time.time()
                time.sleep(1.0)
                continue
            
            if not was_activated:
                self.logger.debug(f"Sequence {self.unique_id} ACTIVATED. Latency={self.start_latency}s")
                was_activated = True
                self.activation_timestamp = time.time()

            now = time.time()
            
            # Check Start Latency
            if self.start_latency > 0:
                 elapsed_latency = now - self.activation_timestamp
                 if elapsed_latency < self.start_latency:
                     if time.time() - last_log_time > 5:
                         self.logger.debug(f"Waiting for latency... {self.start_latency - elapsed_latency:.1f}s remaining. (Lat={self.start_latency}, Elapsed={elapsed_latency:.1f})")
                         last_log_time = time.time()
                     time.sleep(1.0)
                     continue
            
            # Check schedule: weekday + time window in one call (device-local timezone)
            active = active_entry_now(self.schedule, self.device_tz)

            if time.time() - last_log_time > 300:
                self.logger.debug(
                    f"Schedule check: active={active is not None}, "
                    f"local={self._local_clock_label(self.device_tz)}"
                )
                last_log_time = time.time()

            if not active:
                # 자연 종료가 코앞이면 잠깐 기다린다 — 여기서 바로 끄면 드라이버가
                # 남길 개방 시간 기록을 빼앗는다.
                if self._within_close_grace(now):
                    # 기다리기만 하면 아무 일도 일어나지 않는다. 스텝을 끝내는
                    # 것은 `process_cycle` 이고, 그것을 건너뛰면 `active_actions`
                    # 는 영영 비지 않아 유예는 매번 만료되고 멀쩡히 끝난 스텝이
                    # "중간에 끊겼다" 로 보고된다. 끄기만 시킨다 — 창 밖에서
                    # 다음 스텝을 새로 켜서는 안 되기 때문이다.
                    self.process_cycle(now, off_only=True)
                    time.sleep(0.2)
                    continue
                self._close_grace_started = None
                self._runt_logged_start = None
                self._skip_logged_start = None
                if time.time() - last_log_time > 60:
                    self.logger.debug(f"Sequence {self.unique_id}: outside scheduled window.")
                    last_log_time = time.time()
                self.cycle_start_time = None
                self.active_weekday = None
                self.stop_all_active(reason='예정 시간대(창)가 닫혔습니다')
                time.sleep(1.0)
                continue

            current_day, current_entry = active
            self._close_grace_started = None

            # Detect day transition
            if self.active_weekday is not None and self.active_weekday != current_day:
                if is_continuity_boundary(self.schedule, self.active_weekday, current_day):
                    # Continuity: keep cycle running, just update the day tracker
                    self.logger.debug(
                        f"Continuity boundary: day {self.active_weekday} -> {current_day}, cycle preserved."
                    )
                    self.active_weekday = current_day
                    # New cycles from here will use current_entry's period (set in start_new_cycle)
                else:
                    # Non-continuity day change: reset cycle
                    self.logger.debug(
                        f"Day changed {self.active_weekday} -> {current_day} (no continuity): resetting cycle."
                    )
                    self.active_weekday = current_day
                    self.cycle_start_time = None
                    self.stop_all_active()
            else:
                self.active_weekday = current_day

            # Inside Window
            period = self._entry_period(current_entry)
            next_start = self._next_cycle_start(current_entry, now, period)
            if next_start is not None:
                self.logger.debug(
                    f"Starting new cycle. now={now}, cycle_start={self.cycle_start_time}, "
                    f"grid_start={next_start}, limit={period}")
                self.start_new_cycle(next_start, period=period, at=now)
            
            self.process_cycle(now)
            
            time.sleep(0.1)

    @staticmethod
    def _local_clock_label(tz):
        """상태 로그용 '지금' — 장소 시계에 **어느 시계인지** 붙인다.

        라벨 없는 `HH:MM` 은 로그를 읽는 사람이 자기 시계로 읽는다. 시간대를
        못 풀면 UTC 로 적고 그렇게 라벨을 붙인다(`tz_of` 가 UTC 로 떨어뜨린다).
        """
        try:
            return format_labeled(utc_now(), tz_of(tz), '%a %Y-%m-%d %H:%M')
        except Exception:
            return format_labeled(utc_now(), 'UTC', '%a %Y-%m-%d %H:%M')

    # OFF 재시도 정책 (turn_off_action). 루프가 0.1초마다 도므로 간격 없이
    # 재시도하면 장치를 두들기게 된다.
    OFF_RETRY_INTERVAL_SEC = 5.0
    OFF_MAX_ATTEMPTS = 5

    # 시퀀스가 싣는 출력층 타이머의 여유 (_action_value · _renew_on).
    # 타이머는 시퀀스가 멈췄을 때의 안전장치다 — 정상 운전에서는 시퀀스의 OFF 나
    # 이어받기가 먼저 와야 하므로 스텝 끝보다 조금 늦게 끝나게 한다.
    RENEW_GRACE_S = 10.0

    # 창이 닫혔을 때 자연 종료를 기다려 주는 시간 (_within_close_grace).
    WINDOW_CLOSE_GRACE_SEC = 5.0

    def _entry_period(self, entry):
        """이 요일 항목의 사이클 주기. 0/None 은 신뢰하지 않고 컨트롤러 값으로."""
        try:
            period = float((entry or {}).get('period') or 0)
        except (TypeError, ValueError):
            period = 0.0
        return period if period > 0 else float(self.sequence_cycle_duration or 3600)

    def _next_cycle_start(self, entry, now, period):
        """새 사이클을 시작해야 하면 그 **격자 위 시작 시각**을, 아니면 None.

        기준점을 `now` 로 잡지 않는 것이 요점이다. 스텝 전환마다 붙는 지연
        (원격 출력은 동기 HTTP 라 왕복이 0.2초일 수도 60초일 수도 있다)이
        `= now` 에서는 그대로 다음 기준점에 상속돼 영구 누적되고, 그 누적량이
        매번 달라 "설정한 시각과 다르게 들쭉날쭉" 이 된다. 여기서는

          - 첫 사이클: 창 시작 앵커에서 `now` 이전 최근 격자점
          - 이후: 직전 기준점에 `+= period` (지연이 길면 건너뛰되 격자는 유지)

        로 잡는다. 타이머 트리거가 `+= period` / `epoch_of_next_time` 으로
        격자를 지키는 것과 같은 방식이며, 그래서 같은 원격 출력을 써도 타이머만
        시각이 맞았다.

        ⚠ **`_fresh_activation` 은 이 규칙의 유일한 예외다.** 방금 활성화됐고
        복원할 사이클이 없으면(`initialize_variables` 참조) 격자점이 아니라
        **지금**을 첫 사이클의 기준으로 쓴다 — 격자 앵커링은 "하루 내내 도는
        스레드가 몇 시간마다 사이클을 새로 여는" 표류를 막으려는 것이지, 막
        켠 순간과는 무관하다. 오후 2시 50분에(3시간 주기 창에서) 활성화하면
        격자로는 "14:30 부터 이미 2시간 20분 지남" 이 되어 이번 슬롯의 스텝이
        전부 이미 끝난 것처럼 처리된다 — `resume_on_activate` 로 "처음부터
        시작" 을 골라도 이 경로는 건드리지 않으므로 그 옵션과 무관하게
        재발한다(실측 2026-09-05, elapsed 8936초로 시작). 한 번 쓰면 꺼지므로
        그날 나머지 창 재개방·요일 전환은 여전히 격자를 따른다 — 표류 방지는
        그대로 유효하다.
        """
        if self.cycle_start_time is None:
            if getattr(self, '_fresh_activation', False):
                self._fresh_activation = False
                return self._reject_runt(entry, now, now)
            anchor = window_start_epoch(entry, self.device_tz, now)
            if anchor is None or anchor > now:
                # 창 시작을 계산할 수 없거나(스키마 손상) 아직 이르면 지금부터.
                return now
            # 앵커에서 now 를 넘지 않는 마지막 격자점.
            return self._reject_runt(entry, anchor + (int((now - anchor) // period) * period), now)

        if now - self.cycle_start_time >= period:
            start = self.cycle_start_time
            skipped = 0
            while start + period <= now:
                start += period
                skipped += 1
            if skipped > 1 and self._skip_logged_start != start:
                # 격자는 지켰지만 사이클을 통째로 건너뛴 것은 조용히 넘기면 안 된다.
                #
                # **격자점당 한 번만 남긴다 — `_reject_runt` 와 같은 이유다.**
                # 바로 아래 `_reject_runt` 가 None 을 돌려주면 호출자는
                # `cycle_start_time` 을 갱신하지 않는다. 그러면 0.1초 루프가 다음
                # 틱에 같은 계산을 다시 해 같은 줄을 또 찍고, 창이 닫힐 때까지
                # 초당 열 줄씩 쌓인다(실측 2026-09-20: 한 시퀀스가 자정 무렵
                # 이 한 줄로 로그를 가득 채워 그 시간대의 진짜 오류가 묻혔다).
                self._skip_logged_start = start
                self.logger.error(
                    f"Sequence {self.unique_id}: {skipped - 1} cycle(s) skipped — "
                    f"a step transition took longer than one period ({period:.0f}s).")
            return self._reject_runt(entry, start, now)

        return None

    def _within_close_grace(self, now):
        """창이 닫혔지만 진행 중 스텝이 **자연 종료를 코앞에 둔** 경우 True.

        창 길이와 한 pass 가 딱 맞아떨어지는 설정 — 문서가 권하는 기본형이다 —
        에서는 마지막 스텝의 duration 만료와 창 종료가 같은 순간에 온다. 창
        판정이 먼저 이기면 드라이버가 스스로 끝내기 전에 바깥에서 OFF 가 들어가고,
        그 세션의 **개방 시간이 기록되지 않는다**. 실측(2026-08-27): 창 07:30 에
        걸린 v12 와 펌프는 ON 마커만 남고 duration 없이 사라진 반면, 06:30 에
        창 안에서 끝난 v11 은 3600.09초로 남았다.

        몇 초만 기다리면 드라이버가 정상 종료하며 기록을 남긴다. 기다리는 것은
        자연 종료가 임박한 경우뿐이고, 유예를 넘기면 기다리지 않는다 —
        밸브를 열어 둔 채로 두는 쪽이 기록을 잃는 것보다 나쁘다.
        """
        if not self.active_actions or self.cycle_start_time is None:
            return False

        elapsed = now - self.cycle_start_time
        pending = [i for i in self.current_schedule
                   if i['action'].unique_id in self.active_actions]
        if not pending:
            return False

        # 아직 한참 남은 스텝이 있으면 그것은 자연 종료가 아니라 진짜 절단이다.
        # 기다려 봐야 창만 넘긴다.
        try:
            if any(float(i['end']) - elapsed > self.WINDOW_CLOSE_GRACE_SEC
                   for i in pending):
                return False
        except (TypeError, ValueError, KeyError):
            return False

        if self._close_grace_started is None:
            self._close_grace_started = now
            return True
        return (now - self._close_grace_started) < self.WINDOW_CLOSE_GRACE_SEC

    def _one_pass_seconds(self):
        """직전에 세운 계획에서 한 pass 가 걸리는 시간."""
        try:
            schedule = getattr(self, 'current_schedule', None) or []
            return max((float(i['end']) for i in schedule), default=0.0)
        except (TypeError, ValueError, KeyError):
            return 0.0

    def _reject_runt(self, entry, start, now):
        """남은 창이 한 pass 를 못 담으면 그 사이클을 아예 시작하지 않는다.

        `창 길이 % 주기` 가 0 이 아니면 창 끝에 반드시 짧은 사이클이 생긴다.
        그때 밸브는 열리자마자 창이 닫혀 강제로 끊기고, 그렇게 끊긴 스텝은
        개방 시간이 기록되지 않아 흔적조차 남지 않는다. 물을 주다 만 것도
        문제지만, 준 적 없다고 보이는 쪽이 더 위험하다.

        한 pass 길이를 모르면(첫 사이클이라 계획이 아직 없음) 판단하지 않고
        그대로 진행한다 — 모른다고 멈추는 것이 더 나쁘다.

        **한 격자점당 한 번만 남긴다.** 여기서 `None` 을 돌려주면 호출자는
        `cycle_start_time` 을 갱신하지 않으므로, 0.1초짜리 루프가 창이 닫힐
        때까지 같은 판정을 되풀이한다. 로그로 치면 초당 열 줄이다 — 실측에서
        30분 창 하나가 17,118줄을 남겼고, 그 사이 진짜 경고는 묻힌다.
        """
        one_pass = self._one_pass_seconds()
        if not one_pass:
            return start
        # 창 끝은 **실제로 닫히는 시각**이다 — 다음 요일로 이어지는(24:00→00:00)
        # 창이면 자정이 아니라 이어진 창의 끝이다(`continuous_window_end_epoch`).
        # 루프는 그 경계에서 사이클을 끊지 않으므로, 여기서 자정을 끝으로 보면
        # 멀쩡한 사이클을 거부했다가 자정에 잘린 채로 이어 켠다.
        day = getattr(self, 'active_weekday', None)
        schedule = getattr(self, 'schedule', None)
        if day is not None and schedule:
            win_end = continuous_window_end_epoch(schedule, day, self.device_tz, now)
        else:
            _, win_end = window_bounds_epoch(entry, self.device_tz, now)
        if win_end is None or start + one_pass <= win_end:
            return start
        if self._runt_logged_start != start:
            self._runt_logged_start = start
            self.logger.error(
                f"Sequence {self.unique_id}: 남은 창이 한 번 돌기에 부족해 "
                f"({win_end - start:.0f}초 남음 / {one_pass:.0f}초 필요) "
                "이번 사이클은 건너뜁니다.")
        return None

    def start_new_cycle(self, now, period=None, at=None):
        """`now` 는 새 사이클의 **격자 위 시작 시각**, `at` 은 지금 시각.

        `at` 은 바로 뒤에 `process_cycle(at)` 이 쓸 시각과 **같아야** 한다. 무엇을
        이어받을지(끄지 않을지) 여기서 정하고 그 이어받기를 `process_cycle` 이
        마무리하므로, 둘이 다른 시계를 보면 판정이 어긋난다.
        """
        if period is not None:
            self.sequence_cycle_duration = period
        old_schedule = list(getattr(self, 'current_schedule', None) or [])
        self.cycle_start_time = now
        # 새 계획을 **먼저** 세운다 — 무엇을 이어받을지 알아야 무엇을 끌지 정할 수
        # 있다. 예전에는 전부 끄고 나서 세웠고, 그래서 새 사이클 첫 스텝이 방금
        # 끈 출력을 그대로 쓰면 경계마다 OFF→ON 이 나갔다(아래 _end_previous_cycle).
        try:
            self.build_cycle_schedule()
        except Exception:
            # 계획을 못 세우면 무엇을 이어받을지 모른다 — 예전처럼 전부 끈다.
            self.current_schedule = old_schedule
            self.stop_all_active()
            self._completed_actions = set()
            raise
        # 새 사이클이니 "이번 사이클에 이미 끝난 스텝" 기록도 비운다.
        self._completed_actions = set()
        self._end_previous_cycle(
            old_schedule, (time.time() if at is None else at) - now)
        self.logger.debug(f"Started new cycle at {now}. Schedule has {len(self.current_schedule)} items.")
        for i, item in enumerate(self.current_schedule):
             self.logger.debug(f" - Item {i}: Action {item['action'].unique_id} [{item['start']} ~ {item['end']}]")

    def _end_previous_cycle(self, old_schedule, elapsed):
        """지난 사이클의 스텝을 끝낸다 — **새 사이클이 곧바로 이어 쓰는 출력은 끄지 않는다.**

        스텝이 주기를 꽉 채우는 설정(펌프 total, 스텝 하나짜리 시퀀스 등)에서는
        지난 사이클의 마지막 스텝과 새 사이클의 첫 스텝이 같은 출력을 쓴다. 예전에는
        경계에서 전부 끄고 곧바로 다시 켜서, 같은 출력에 **수 밀리초 간격으로
        OFF→ON** 이 나갔다. 펄스로 구동하는 밸브(CLOSE 코일이 도는 중에 OPEN 이
        온다)나 펌프(매 주기 멈췄다 선다)에는 그것이 실제 부담이다
        (보고: C동 예전 설정, 2026-09-21).

        이어받는 출력은 OFF 를 보내지 않고 `_handover` 에 넘긴다. 바로 다음
        `process_cycle` 이 새 스텝을 **이어받기 ON**(`_renew_on`)으로 켜고, 아무도
        이어받지 않으면 그때 정상적으로 끈다 — 넘겨 둔 채 잊히는 출력은 없다.

        서로 다른 출력이 경계에서 바뀌는 것은 그대로다(끄고 켠다).
        """
        keep = self._output_keys_desired_at(elapsed)
        handover = {}
        for act_id in self._off_order(self.active_actions, old_schedule):
            item = next((i for i in old_schedule
                         if i['action'].unique_id == act_id), None)
            key = self._live_key(item['action']) if item else None
            if key is not None and key in keep and key not in handover:
                handover[key] = act_id
                self.active_actions.discard(act_id)
                continue
            if item:
                self.turn_off_action(item['action'], item)
            else:
                self._force_off_unscheduled(act_id)
        self._handover = handover
        if handover:
            self._save_runtime_state()

    def _output_key(self, action):
        """이 스텝이 켜는 출력 `(출력 id, 채널)`. 합칠 수 없는 스텝이면 None.

        합치는 대상은 **출력을 켜는 on/off 스텝**뿐이다. PWM·값 설정·알림 같은
        스텝은 "켜진 채로 둔다" 가 성립하지 않는다.

        판정을 스텝이 아니라 출력으로 하는 이유: 서로 다른 스텝이 같은 출력을 쓰는
        일이 정상적으로 있다(예: 그룹 a·b 가 액비 밸브를 함께 씀). 스텝으로 보면
        그 경계에서 새 스텝을 먼저 켜고(이미 켜져 있음) 옛 스텝을 끄므로 **출력은
        꺼졌는데 컨트롤러는 켜져 있다고 믿는다** — 한 슬롯 내내 밸브가 닫힌다.

        채널 해석에 DB 조회가 들 수 있어 옵션 문자열까지 키로 캐시한다(옵션이
        바뀌면 저절로 다시 계산된다). 전환 시점에만 부른다.
        """
        if action is None or getattr(action, 'action_type', None) != 'output_on_off':
            return None
        cache = getattr(self, '_out_key_cache', None)
        if cache is None:
            cache = self._out_key_cache = {}
        ck = (action.unique_id, getattr(action, 'custom_options', None),
              getattr(action, 'do_unique_id', None))
        if ck in cache:
            return cache[ck]
        key = None
        try:
            opts = json.loads(action.custom_options) if action.custom_options else {}
            # 사람이 지속시간을 넣어 둔 스텝은 "그 시간만 켜고 끈다" 는 뜻이라
            # 켜진 채로 이어받는 대상이 아니다(_action_value 참조).
            if (str(opts.get('state', 'on')).lower() in ('on', '1', 'true')
                    and not self._configured_duration(action)):
                key = self._resolve_output_target(action)
        except Exception:
            key = None
        cache[ck] = key
        return key

    def _live_key(self, action):
        """이미 켠 스텝의 출력 키 — 켠 뒤 출력 지정이 바뀌었으면 **켠 출력**이다.

        이어받기 판정(같은 출력이면 끄지 않는다)이 지금 설정으로 키를 풀면, 도는
        중에 출력을 V1→V3 로 고친 스텝이 "V3 를 다음 스텝이 쓴다" 로 읽혀 끄지
        않고 놓아주고, 실제로 열린 V1 은 아무도 닫지 않는다(검토 S-2).
        """
        key = self._output_key(action)
        if key is None:
            return None
        return self._on_target_map().get(getattr(action, 'unique_id', None)) or key

    def _output_keys_desired_at(self, elapsed):
        keys = set()
        for item in getattr(self, 'current_schedule', None) or []:
            if item['start'] <= elapsed < item['end']:
                key = self._output_key(item['action'])
                if key is not None:
                    keys.add(key)
        return keys

    def _renew_on(self, action, item):
        """같은 출력을 이어받는 스텝을 켠다 — **장치에는 아무것도 보내지 않는다.**

        출력은 이미 켜져 있으므로 출력층이 명령을 내보내지 않고 타이머만 새 세션
        (이 스텝의 길이)으로 갈아 끼운다. 일반 ON 을 다시 보내면 안 되는 이유:
        출력층은 이미 켜진 출력의 연장을 **첫 세션 끝에서 자른다**(PID 가 매 주기
        ON 을 보내 끝없이 연장하는 것을 막는 상한). 그러면 옛 끝 시각에 출력층이
        스스로 끄고, 시퀀스는 켜져 있다고 믿어 다시 켜지 않는다.

        출력이 실제로는 꺼져 있었다면(방금 스스로 꺼졌거나 실패) 출력층의 일반
        경로가 ON 을 보낸다 — 켜야 하는 상황이므로 그것이 맞다.
        """
        target = self._resolve_output_target(action)
        if not target:
            self.turn_on_action(action, item)
            return
        out_id, channel_index = target
        self._on_target_map()[action.unique_id] = target
        # 여유를 더한다 — 이 타이머의 끝은 다음 경계와 같은 순간이라, 그 경계의
        # 이어받기·OFF 가 루프 지연으로 조금만 늦어도 출력층이 먼저 끄고 곧바로 다시
        # 켜지는 OFF→ON 이 되살아난다. 스텝이 끝나면 시퀀스가 어차피 명시적으로
        # 끄거나 다시 이어받으므로 여유는 시퀀스가 멈췄을 때만 드러난다.
        duration = (item['end'] - item['start']) + self.RENEW_GRACE_S
        self.logger.debug(f"Action ON (renew, same output handed over): {action.unique_id}")
        set_execution_context(source_type=SOURCE_SEQUENCE, source_id=self.unique_id)
        try:
            ret = self.control.output_on(
                out_id, output_type='sec', amount=duration,
                output_channel=channel_index,
                additional_options={'renew_session': True})
        except Exception as err:
            ret = (1, str(err))
        finally:
            clear_execution_context()
        if isinstance(ret, (tuple, list)) and ret and ret[0]:
            self.logger.error(
                f"Action {action.unique_id}: 같은 출력을 이어받으며 타이머를 갱신하지 "
                f"못했습니다 — {ret[1] if len(ret) > 1 else ret[0]}. 이 출력은 앞 스텝의 "
                "끝 시각에 꺼질 수 있습니다.")
        self.active_actions.add(action.unique_id)
        self._save_runtime_state()

    def _release_without_off(self, act_id):
        """끝난 스텝을 놓아준다 — 같은 출력을 다른 스텝이 이어받았으므로 끄지 않는다."""
        self.active_actions.discard(act_id)
        self._on_target_map().pop(act_id, None)
        self._save_runtime_state()

    def _off_order(self, action_ids, schedule=None):
        """Order ids for shutdown: 'total' steps first, then the rest.

        active_actions is a set, so iterating it directly gave an arbitrary
        (hash-dependent) shutdown order -- the pump could be switched off
        before or after the valves it feeds, differing run to run. Stopping
        total steps first drains the line pressure before any valve closes.
        Returns a plain list, safe to iterate while the set is mutated.
        """
        if schedule is None:
            schedule = self.current_schedule
        type_of = {item['action'].unique_id: item.get('type')
                   for item in schedule}
        return sorted(action_ids, key=lambda a: 0 if type_of.get(a) == 'total' else 1)

    def process_cycle(self, now, off_only=False):
        """스텝을 켜고 끈다.

        `off_only` 는 창이 닫힌 뒤 유예 중에 쓴다. 끝난 스텝은 정상적으로
        끄되 새 스텝은 켜지 않는다 — 창 밖에서 밸브를 여는 것은 유예의 취지가
        아니다.

        **같은 출력은 끊지 않고 이어받는다**(`_output_key`). 새로 켤 스텝의 출력을
        이미 다른 스텝이(또는 방금 끝난 사이클이, `_handover`) 켜 두었으면 일반 ON
        대신 이어받기 ON 을 쓰고, 끝난 스텝의 출력을 지금 도는 다른 스텝이 쓰고
        있으면 OFF 를 보내지 않는다. 출력이 다를 때는 예전 그대로다.
        """
        elapsed = now - self.cycle_start_time

        desired_active = set()
        completed = getattr(self, '_completed_actions', None)
        if completed is None:
            completed = self._completed_actions = set()
        handover = getattr(self, '_handover', None) or {}
        self._handover = {}
        held = None     # 지금 켜져 있는 스텝들의 출력 — 전환이 있을 때만 계산

        for item in self.current_schedule:
            if item['start'] <= elapsed < item['end']:
                desired_active.add(item['action'].unique_id)
                # ensure ON
                if item['action'].unique_id not in self.active_actions:
                    if off_only:
                        continue
                    # 이번 사이클에서 이미 끝난 스텝은 다시 켜지 않는다.
                    # `refresh_settings()` 가 스케줄을 다시 세우면 슬롯 경계가
                    # 움직인다 — 예를 들어 앞 스텝의 시간을 줄이면 뒤 스텝들이
                    # 통째로 앞당겨지므로, **이미 물을 준 스텝의 창이 지금
                    # elapsed 를 다시 품게 되어** 그 밸브가 한 번 더 열린다.
                    # 설정을 고쳤을 뿐인데 관수가 두 번 되는 것이라 사용자는
                    # 원인을 짐작할 수 없다.
                    if item['action'].unique_id in completed:
                        continue
                    self.logger.debug(f"Desired matched: Action {item['action'].unique_id} at elapsed {elapsed}")
                    key = self._output_key(item['action'])
                    if key is not None:
                        if held is None:
                            held = {self._live_key(self._item_for(a)['action'])
                                    for a in self.active_actions if self._item_for(a)}
                        if key in handover or key in held:
                            handover.pop(key, None)
                            self._renew_on(item['action'], item)
                            held.add(key)
                            continue
                    self.turn_on_action(item['action'], item)
                    if key is not None and held is not None:
                        held.add(key)

        # 넘겨받았는데 아무 스텝도 이어 쓰지 않은 출력 — 이제 정상적으로 끈다.
        # 집합에 되돌려 두면 아래 OFF 루프가 끈다(계획에 없으면 DB 로 되짚어).
        for act_id in handover.values():
            self.active_actions.add(act_id)

        # Turn OFF things that shouldn't be active
        # Create a copy to iterate because we modify the set
        current_active_ids = self._off_order(self.active_actions)
        running_keys = None   # 계속 도는(원하는) 스텝들의 출력 — 끌 것이 있을 때만 계산
        for act_id in current_active_ids:
            if act_id not in desired_active:
                # Need action object to turn off
                # Find in schedule (or cache)
                # item can be found by ID
                found_item = next((i for i in self.current_schedule if i['action'].unique_id == act_id), None)
                if found_item:
                    key = self._live_key(found_item['action'])
                    if key is not None:
                        if running_keys is None:
                            running_keys = {
                                self._live_key(self._item_for(a)['action'])
                                for a in self.active_actions
                                if a in desired_active and self._item_for(a)}
                        if key in running_keys:
                            # 같은 출력을 지금 도는 다른 스텝이 쓰고 있다 — 끄면
                            # 그 스텝의 밸브가 닫힌다. 놓아주기만 한다.
                            self._release_without_off(act_id)
                            completed.add(act_id)
                            continue
                    if self.turn_off_action(found_item['action'], found_item):
                        completed.add(act_id)
                else:
                    # 계획에 없는데 켜져 있는 스텝. 예전에는 여기서 집합에서만
                    # 빼고 **OFF 를 보내지 않았다** — 그러면 밸브는 열린 채로
                    # 남고 컨트롤러는 그것을 잊는다(아무도 닫지 않는다).
                    # 계획에서 사라지는 것은 정상적으로 일어난다: 사용자가 그
                    # 스텝을 오늘 요일에서 끄거나 지우면 다음 재계산에서 빠진다.
                    # `stop_all_active()` 는 이미 DB 로 되짚어 끄고 있었다 —
                    # 같은 처리를 여기서도 한다.
                    self._force_off_unscheduled(act_id)

    def _item_for(self, act_id):
        return next((i for i in self.current_schedule
                     if i['action'].unique_id == act_id), None)

    def turn_on_action(self, action, item):
        self.logger.debug(f"Action ON: {action.unique_id}")
        duration = item['end'] - item['start']
        # 출처를 밝히고 명령한다. 안 심으면 `resolve_origin()` 이 판정을 전부
        # 흘려보내 'unknown' 으로 남는다 — 행위자도 IP 도 없는 감사 기록은
        # 정상적인 시퀀스 동작과 진짜 인증 우회를 구별하지 못하게 만든다.
        self._remember_target(action)
        set_execution_context(source_type=SOURCE_SEQUENCE, source_id=self.unique_id)
        try:
            trigger_action(self.dict_actions, action.unique_id,
                           value=self._action_value(action, duration))
        finally:
            # 스레드는 재사용된다. 안 지우면 다음 명령이 이 출처를 뒤집어쓴다.
            clear_execution_context()
        self.active_actions.add(action.unique_id)
        self._save_runtime_state()

    @staticmethod
    def _configured_duration(action):
        """스텝 옵션에 사람이 넣은 지속시간(초). 없거나 0 이면 0."""
        try:
            opts = json.loads(action.custom_options) if action.custom_options else {}
            return abs(float(opts.get('duration') or 0))
        except (TypeError, ValueError):
            return 0.0

    def _action_value(self, action, duration):
        """`trigger_action` 에 넘길 값. **스텝 길이를 출력에 실제로 닿게 한다.**

        예전에는 `{'message': …, 'duration': 스텝길이}` 로 넘겼는데 액션은
        `dict_vars["value"]["duration"]`(한 겹 더 감싼 자리)을 읽는다. 그래서
        KeyError → 스텝 옵션의 `duration`(기본 0 = 무기한)으로 조용히 폴백했고,
        **시퀀스가 켠 출력은 전부 무기한**이었다(2026-09-21 실측: 감사 로그 ON 이
        `amount=0.0`). 스텝 길이는 "시퀀스가 멈춰도 밸브는 제때 닫힌다" 는 안전
        타이머인데 한 번도 걸린 적이 없던 것이다.

        한정 두 가지:
          - `output_on_off` 에만 싣는다. `output_ramp_pwm` 은 같은 자리를 **램프
            시간**으로 읽고, `create_note` 는 `value` 를 스칼라로 쓴다 — 거기에
            스텝 길이를 넣으면 뜻이 바뀐다.
          - 스텝 옵션에 사람이 지속시간을 넣어 두었으면(펄스처럼 쓰는 스텝) 그
            값을 그대로 둔다. 지금까지 실제로 그렇게 동작했고, 설정한 사람의
            뜻이다.
        """
        value = {'message': f"Sequence {self.unique_id}: "}
        if (getattr(action, 'action_type', None) == 'output_on_off'
                and not self._configured_duration(action)):
            # 여유를 더한다. 타이머 끝이 스텝 끝과 같은 순간이면 출력층이 먼저
            # 끄고 시퀀스가 한 번 더 끄는 **중복 OFF** 가 스텝마다 나간다
            # (sequence_sim 첫 실행에서 드러났다). 정상 운전에서는 시퀀스의 OFF
            # 가 먼저 오고, 이 타이머는 시퀀스가 멈췄을 때만 쓰인다.
            value['value'] = {'duration': duration + self.RENEW_GRACE_S}
        return value

    def _on_target_map(self):
        """`_on_targets` — 스레드를 __init__ 없이 만든 경우(시험 하네스)에도 있게."""
        m = self.__dict__.get('_on_targets')
        if m is None:
            m = self._on_targets = {}
        return m

    def _target_for(self, action):
        """이미 켠 스텝이면 **그때 켠** 출력, 아니면 지금 설정이 가리키는 출력."""
        aid = getattr(action, 'unique_id', None)
        target = self._on_target_map().get(aid) if aid is not None else None
        return target if target else self._resolve_output_target(action)

    def _remember_target(self, action):
        if getattr(action, 'action_type', None) != 'output_on_off':
            return
        try:
            target = self._resolve_output_target(action)
        except Exception:
            target = None
        if target:
            self._on_target_map()[action.unique_id] = target

    def _resolve_output_target(self, action):
        """스텝이 가리키는 `(출력 unique_id, 채널 index)`. 못 구하면 None."""
        target_id = action.do_unique_id
        if not target_id and action.custom_options:
            try:
                target_id = json.loads(action.custom_options).get('output', None)
            except Exception:
                pass
        if not target_id:
            return None

        out_id = target_id
        channel_index = 0
        if ',' in str(target_id):
            parts = str(target_id).split(',')
            out_id = parts[0]
            if len(parts) > 1:
                raw_chan = parts[1]
                try:
                    channel_index = int(raw_chan)
                except (TypeError, ValueError):
                    try:
                        resolved = self.get_output_channel_from_channel_id(raw_chan)
                        if resolved is not None:
                            channel_index = resolved
                        else:
                            self.logger.warning(
                                f"Could not resolve channel index from UUID {raw_chan}")
                    except Exception as e:
                        self.logger.error(f"Error resolving channel: {e}")
        return out_id, channel_index

    def _resync_after_resume(self):
        """재개 직후, 켜져 있다고 복원한 스텝이 **실제로도** 켜져 있는지 맞춘다.

        데몬이 내려갈 때 출력의 `state_shutdown` 이 OFF 면 장치는 꺼진 채로
        올라온다. 그런데 재개는 "이미 돌고 있다" 고 보고 재전송을 하지 않으므로,
        컨트롤러의 믿음과 장치의 실제가 어긋난 채 그 사이클의 남은 시간이 통째로
        사라진다 — 관수라면 그날 물을 덜 준 것이고, 개방 시간 기록도 남지 않아
        아무도 모른다. 실측(2026-08-28): 재시작 시점에 52분째 열려 있던 밸브가
        꺼진 채 올라왔고, 남은 8분은 그대로 증발했다.

        다시 켤 때는 **남은 시간만큼만** 켠다. 원래 지속시간으로 켜면 재시작할
        때마다 그 스텝의 총 개방시간이 늘어난다.

        상태를 못 읽으면(통신 오류) 건드리지 않는다 — 모르는 채로 켜면 이미 열린
        밸브를 연장하게 되고, 그쪽이 더 나쁘다.
        """
        # 이 함수는 밸브를 **여는** 경로다. 호출부가 이미 걸러 주지만, 여기서도
        # 한 번 더 막는다 — 비활성 시퀀스가 어떤 경로로든 출력을 켜는 일은 없어야
        # 한다(실제로 그런 사고가 있었다).
        if not self.is_activated:
            return
        if not self.active_actions or self.cycle_start_time is None:
            return
        elapsed = time.time() - self.cycle_start_time

        for act_id in list(self.active_actions):
            item = next((i for i in self.current_schedule
                         if i['action'].unique_id == act_id), None)
            if item is None or not item.get('is_output'):
                continue

            remaining = float(item['end']) - elapsed
            if remaining <= 0:
                # 데몬이 내려가 있는 사이에 이 스텝의 시간이 다 지났다.
                self.active_actions.discard(act_id)
                continue

            target = self._target_for(item['action'])
            if not target:
                continue
            out_id, channel_index = target

            try:
                state = self.control.output_state(out_id, channel_index)
            except Exception as err:
                self.logger.error(f"Action {act_id}: 재개 상태 조회 실패 — {err}")
                continue
            if state != 'off':
                continue        # 켜져 있거나 알 수 없다 — 그대로 둔다

            # 오류가 아니라 안전장치가 제대로 작동한 것이다 — 재시작으로 꺼진
            # 출력을 남은 시간만큼 되살린다. 등급은 warning 이되 기본 설정에서도
            # 보이도록 notice_logger 로 남긴다(위 정의 참조).
            notice_logger.warning(
                f"Action {act_id}: 재개했으나 출력이 꺼져 있습니다"
                f"(종료 시 state_shutdown 으로 내려간 것으로 보입니다). "
                f"남은 {remaining:.0f}초만큼 다시 켭니다.")
            set_execution_context(source_type=SOURCE_SEQUENCE, source_id=self.unique_id)
            try:
                # 남은 시간에 여유를 더한다 — 타이머 끝이 스텝 끝과 같은 순간이면
                # 출력층과 시퀀스가 둘 다 끄는 중복 OFF 가 된다(_action_value 와
                # 같은 이유, sequence_sim S05 에서 드러났다).
                self.control.output_on(
                    out_id, output_type='sec', amount=remaining + self.RENEW_GRACE_S,
                    output_channel=channel_index)
            except Exception as err:
                self.logger.error(f"Action {act_id}: 재개 재전송 실패 — {err}")
            finally:
                clear_execution_context()

    def _dispatch_off(self, action, item):
        """실제 OFF 명령을 보내고 **성공했는지** 돌려준다.

        `DaemonControl.output_off` 는 `(code, msg)` 를 준다 — code 1 이 실패이고,
        Pyro5 타임아웃·통신오류도 예외가 아니라 `(1, msg)` 로 돌아온다. 예전에는
        이 반환값을 통째로 버려서, 명령이 나가지 못한 경우에도 호출자가 성공으로
        읽었다.

        **큐를 쓰는 출력에서 code 0 은 "접수됐다" 는 뜻이다**(LoRaWAN 등,
        `on_off_chirpstack.output_switch` 참조). 전파 실패는 여기가 아니라 장치
        확인이 판정하고, 그쪽이 재전송과 fault·revert 를 담당한다. 그래서 아래
        재시도는 **접수 자체가 안 된 경우**를 위한 것이지 전파 재시도가 아니다 —
        전파까지 여기서 다시 시도하면 한 명령을 세 계층이 각자 재시도하게 되고,
        그 중복이 곧 다운링크 포화였다.
        """
        if not item.get('is_output'):
            return True

        target = self._target_for(action)
        if not target:
            # 재시도해도 대상이 생기지 않는다. 되풀이 대신 한 번 크게 남긴다 —
            # 이 경우 출력은 켜진 채로 남아 있을 수 있다.
            self.logger.error(
                f"Action {action.unique_id}: 출력 스텝인데 대상 ID 가 없어 OFF 를 "
                "보내지 못했습니다. 해당 출력이 켜진 채 남아 있을 수 있습니다 — "
                "스텝의 출력 지정을 확인하십시오.")
            return False
        out_id, channel_index = target

        set_execution_context(source_type=SOURCE_SEQUENCE, source_id=self.unique_id)
        try:
            ret = self.control.output_off(out_id, output_channel=channel_index)
        except Exception as err:
            self.logger.error(f"Action {action.unique_id}: OFF 전송 실패 — {err}")
            return False
        finally:
            clear_execution_context()

        # (code, msg): code 0 만 성공. 튜플이 아닌 구현은 성공으로 본다.
        if isinstance(ret, (tuple, list)) and ret and ret[0]:
            self.logger.error(
                f"Action {action.unique_id}: OFF 가 거부되었습니다 — {ret[1] if len(ret) > 1 else ret[0]}")
            return False
        return True

    def turn_off_action(self, action, item):
        """OFF 를 보내고, **성공했을 때만** active 에서 뺀다.

        예전에는 결과와 무관하게 `active_actions.remove()` 를 해서, 명령이 나가지
        못했는데도 컨트롤러는 "껐다" 고 간주했다. 그러면 밸브가 열린 채 남고
        아무도 그것을 모른다. 실패하면 active 로 남겨 다음 주기에 다시 시도한다.

        무한 재시도는 하지 않는다. `process_cycle` 은 0.1초마다 도는데 실패할
        때마다 명령을 쏘면 그 자체가 장치를 두들기는 꼴이라, 재시도는
        `OFF_RETRY_INTERVAL_SEC` 간격으로만 하고 `OFF_MAX_ATTEMPTS` 회에서 멈춘다.
        멈출 때는 조용히 지우지 않고 ERROR 를 남긴다.
        """
        self.logger.debug(f"Action OFF: {action.unique_id}")
        if not hasattr(self, '_off_failures'):
            self._off_failures = {}

        aid = action.unique_id
        fail = self._off_failures.get(aid)
        if fail and (time.time() - fail['last']) < self.OFF_RETRY_INTERVAL_SEC:
            return False       # 백오프 중 — 이번 턴은 건너뛴다

        if self._dispatch_off(action, item):
            self._off_failures.pop(aid, None)
            self.active_actions.discard(aid)
            self._on_target_map().pop(aid, None)
            self._save_runtime_state()
            return True

        attempts = (fail['count'] if fail else 0) + 1
        self._off_failures[aid] = {'count': attempts, 'last': time.time()}
        if attempts >= self.OFF_MAX_ATTEMPTS:
            self.logger.error(
                f"Action {aid}: OFF 를 {attempts}회 시도했으나 모두 실패했습니다. "
                "재시도를 멈춥니다 — 이 출력은 켜진 채 남아 있을 수 있으니 "
                "직접 확인하십시오.")
            self._off_failures.pop(aid, None)
            self.active_actions.discard(aid)
            self._on_target_map().pop(aid, None)
            self._save_runtime_state()
            return False

        self.logger.error(
            f"Action {aid}: OFF 실패({attempts}/{self.OFF_MAX_ATTEMPTS}) — "
            f"{self.OFF_RETRY_INTERVAL_SEC:.0f}초 뒤 다시 시도합니다.")
        return False

    def stop_all_active(self, reason=''):
        """진행 중인 것을 전부 끈다(펌프 먼저 — `_off_order` 참조).

        창이 닫혀서 부를 때는 **아직 끝나지 않은 스텝을 중간에 끊는 것**이다.
        그 사실을 남기지 않으면 아무 기록도 없이 사라진다 — 창 끝에 걸린 스텝은
        duration 이 남지 않는 경우가 있어, 얼마나 열려 있었는지를 확인할 방법이
        사라진다.

        자연 종료가 코앞이었던 스텝은 여기까지 오지 않는다 — 창이 닫히면 유예
        동안 `process_cycle(off_only=True)` 가 정상적으로 끝내 준다. 그러고도
        남아 있다면 그건 진짜 절단이다.
        """
        if self.active_actions and reason:
            self.logger.error(
                f"Sequence {self.unique_id}: {reason} — 진행 중이던 스텝 "
                f"{len(self.active_actions)}개를 중간에 끊습니다. 이 스텝들은 "
                "개방 시간 기록이 남지 않을 수 있습니다.")
        for act_id in self._off_order(self.active_actions):
            # Find action info
            found_item = next((i for i in self.current_schedule if i['action'].unique_id == act_id), None)

            if found_item:
                self.turn_off_action(found_item['action'], found_item)
            else:
                self._force_off_unscheduled(act_id)

    def _force_off_unscheduled(self, act_id):
        """계획에 없는데 켜져 있는 스텝을 **DB 로 되짚어** 끈다.

        스텝이 계획에서 빠지는 것은 정상적으로 일어난다 — 사용자가 그 스텝을
        오늘 요일에서 끄거나 아예 지우면 다음 재계산에서 사라진다. 그때 집합에서
        빼기만 하면 **밸브는 열린 채 남고 컨트롤러는 그것을 잊는다.** 아무도
        닫지 않으므로 창이 닫혀도, 시퀀스를 꺼도 그대로다.

        출력이 아닌 스텝(알림 등)은 끌 것이 없으므로 집합에서만 뺀다.
        """
        try:
            action = db_retrieve_table_daemon(Actions, unique_id=act_id)
        except Exception:
            self.logger.error(
                f"Action {act_id}: 계획에 없어 DB 로 되짚으려 했으나 조회에 "
                "실패했습니다 — 이 출력이 켜진 채 남아 있을 수 있습니다.")
            self.active_actions.discard(act_id)
            return
        if action and 'output' in (action.action_type or ''):
            # turn_off_action 이 성공했을 때만 집합에서 뺀다(실패 시 재시도).
            self.turn_off_action(action, {'is_output': True})
        else:
            self.active_actions.discard(act_id)

    def run_finally(self):
        # Distinguish a process-level stop (daemon restart, e.g. `systemctl
        # restart aot`) from a genuine deactivation of this trigger. Both
        # reach here via stop_controller(), but controller_deactivate() sets
        # Trigger.is_activated=False in the DB *before* calling
        # stop_controller() -- a daemon-wide restart never touches that flag.
        # On a genuine deactivation we still force everything off (unchanged
        # behavior); on a bare restart we persist the in-progress cycle and
        # deliberately leave outputs as-is so resuming doesn't interrupt
        # already-running irrigation with a needless OFF-then-ON.
        try:
            db_trigger = db_retrieve_table_daemon(Trigger, unique_id=self.unique_id)
            still_activated = bool(db_trigger and db_trigger.is_activated)
        except Exception:
            still_activated = False  # uncertain -> safe default: force off

        if still_activated and self.cycle_start_time is not None:
            self._save_runtime_state()
            self.logger.info(
                f"Sequence {self.unique_id}: process stopping while still "
                "activated -- state persisted for resume, outputs left running.")
        else:
            self.stop_all_active()
            # OFF 가 실패한 스텝이 남았으면 이 스레드가 끝나기 전에 다시 시도한다.
            # 루프가 더는 돌지 않으므로 여기서 안 하면 재시도가 영영 없고, 출력은
            # 안전 타이머까지 켜진 채 남는다(검토 S-3, 2026-12-19). 실패가 없으면
            # 한 번도 돌지 않는다. 횟수는 `turn_off_action` 의 상한이 끝낸다.
            for _ in range(self.OFF_MAX_ATTEMPTS):
                if not (getattr(self, '_off_failures', None) and self.active_actions):
                    break
                time.sleep(self.OFF_RETRY_INTERVAL_SEC)
                self.stop_all_active()
            # 사용자가 의도적으로 끈 경우다. 다시 켤 때 이어서 갈지 처음부터
            # 갈지는 시퀀스 설정이 정한다 — 기본은 이어서(기존 동작).
            #
            # 데몬 재시작은 여기까지 오지 않는다(위 분기에서 still_activated).
            # 그래서 이 옵션은 재시작 재개를 건드리지 않는다.
            if not self._resume_on_activate(db_trigger):
                self._clear_runtime_state()


    def refresh_settings(self):
        # Preserve the cycle start timestamp so the current cycle isn't disrupted.
        # After reload, re-derive sequence_cycle_duration from the active schedule
        # entry (not from trigger.period, which may differ in per_day mode) so that
        # period changes take effect for the current and next cycle.
        #
        # cold_start=False: this thread is already alive and running its own
        # loop() -- self.active_actions/cycle_start_time are already the source
        # of truth. Re-running _load_runtime_state() here would race loop()'s
        # own turn_off_action()/_save_runtime_state() calls and can reopen an
        # output the live thread just closed (see initialize_variables()).
        saved_cycle_start = self.cycle_start_time
        self.initialize_variables(cold_start=False)
        if saved_cycle_start is not None:
            self.cycle_start_time = saved_cycle_start
            active = active_entry_now(self.schedule, self.device_tz)
            if active:
                _, entry = active
                self.sequence_cycle_duration = float(entry.get('period', self.sequence_cycle_duration))
        # Reload action cache so function_status() immediately reflects any
        # position changes saved by function_save_order (drag-drop reorder).
        try:
            actions = db_retrieve_table_daemon(Actions).filter(
                Actions.function_id == self.unique_id).all()
            actions = sorted(actions, key=lambda x: x.position)
            self.all_actions_cache = actions
        except Exception as e:
            self.logger.warning(f"refresh_settings: could not reload action cache: {e}")

        # 진행 중인 사이클의 계획도 다시 세운다. 예전에는 `self.schedule`(창)만
        # 다시 읽고 `current_schedule`(스텝별 시작·끝)은 그대로 두어서, 작동
        # 중에 스텝 길이·교차 시간·요일별 on/off 를 고치면 **다음 사이클까지
        # 반영되지 않았다** — 주기가 3시간이면 세 시간 뒤다. 저장은 됐고 화면도
        # 새 값을 보여주므로 사용자는 반영된 줄 안다.
        #
        # 다시 세울 때 두 가지가 함께 필요하다(둘 다 이 커밋에서 붙였다):
        #   - 이미 끝난 스텝은 다시 켜지 않는다(`_completed_actions`) — 슬롯
        #     경계가 움직이면 끝난 스텝의 창이 지금 elapsed 를 다시 품는다.
        #   - 계획에서 빠진 스텝은 집합에서 빼지 말고 **꺼야 한다**
        #     (`_force_off_unscheduled`) — 안 그러면 밸브가 열린 채 잊힌다.
        # 스텝의 출력 지정이 바뀌었을 수 있다 — 이어받기 판정을 새로 한다.
        self._out_key_cache = {}
        if self.cycle_start_time is not None:
            try:
                self.build_cycle_schedule()
            except Exception as e:
                self.logger.error(
                    f"refresh_settings: 사이클 계획을 다시 세우지 못했습니다 — "
                    f"이번 사이클은 옛 계획으로 계속합니다: {e}")
        # Reset active_weekday so next loop re-evaluates the current window
        self.active_weekday = None
        return "Sequence settings refreshed"

