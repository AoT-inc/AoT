import logging

logger = logging.getLogger(__name__)


from aot.aot_flask.extensions import db


def _runtime_unconfirmed(result):
    """저장은 됐는데 데몬이 켜기/끄기를 받았는지 모른다 — `performed: "unknown"`.

    `daemon_warning` 만 싣던 시절에는 success_with_warning 이 그대로 실행으로
    읽혀, 데몬이 계속 돌고 있는데도 모델이 "껐다" 고 말할 수 있었다.
    """
    from aot.tools.mcp_safety_gate import mark_runtime_unconfirmed
    return mark_runtime_unconfirmed(result)


def function_module_info(function_type):
    """함수 모듈 정의(FUNCTION_INFORMATION) — 기본 종류(FUNCTION_INFO)가 아니면.

    웹 '함수 추가' 목록은 기본 종류와 함수 모듈(Bang-Bang·pH/EC 조절·통합환경
    제어 등, `parse_function_information`)을 함께 낸다. AI 생성 도구는 기본
    종류만 받아 모듈은 웹에서만 만들 수 있었다(26-11-27 실측)."""
    from aot.config import FUNCTION_INFO
    if not function_type or function_type in FUNCTION_INFO:
        return None
    try:
        from aot.utils.functions import parse_function_information
        return parse_function_information().get(function_type) or None
    except Exception as e:                                  # noqa: BLE001
        logger.debug("function module lookup failed: %s", e)
        return None


def creatable_function_types():
    """{function_type: 표시 이름} — 기본 종류 + 함수 모듈, 웹 추가 목록과 같다."""
    from aot.config import FUNCTION_INFO
    out = {t: (v.get('name') or t) for t, v in FUNCTION_INFO.items()}
    try:
        from aot.utils.functions import parse_function_information
        for t, v in parse_function_information().items():
            out.setdefault(t, v.get('function_name_short') or v.get('function_name') or t)
    except Exception as e:                                  # noqa: BLE001
        logger.debug("function module list failed: %s", e)
    return out


class FunctionToolsMixin:

    #: DaemonControl/공용 리졸버 레이블 → get_function_list 의 function_type 값.
    _LABEL_TO_KIND = {'Conditional': 'conditional', 'Trigger': 'trigger',
                      'PID': 'pid', 'Function': 'custom'}

    @classmethod
    def _resolve_function_target(cls, function_id):
        """function_id(unique_id) 또는 이름 → (row, kind, controller_type, 오류dict|None).

        `kind` 는 get_function_list 의 function_type 값('conditional'|'trigger'|
        'pid'|'custom'), `controller_type` 은 DaemonControl 이 쓰는 레이블
        ('Conditional'|'Trigger'|'PID'|'Function').

        이름은 unique 제약이 없다 — 로컬 서버에 활성/비활성 "Env Coordinator"
        가 실제로 둘 있었다. 예전에는 각 호출부가 네 테이블을 따로
        `(unique_id == x) | (name == x)).first()` 로 짚어, 이름이 겹치면 행
        순서로 아무거나 하나를 집었다(활성인지 비활성인지도 운에 맡겨졌다).
        해석 자체는 `function_resolver.resolve_function` 하나에 — 이 도구뿐
        아니라 schedule.py::_set_entity_activation, AIActionService,
        calendar_sync_service 도 같은 함수를 쓴다. 여기서는 그 결과를 이
        모듈의 (row, kind, controller_type, err) 모양으로 옮길 뿐이다.

        쓰기 시점 그룹 스코프(write_scope.enforce)는 여기서 걸지 않는다 —
        읽기 도구(get_function_detail)가 이 리졸버를 그대로 쓸 수 있어야
        하기 때문이다. 쓰기 도구는 확정된 row 로 스스로 묻는다(기존 방식).
        """
        from aot.services.resolvers.function_resolver import resolve_function

        match = resolve_function(function_id)

        if match.error:
            if match.candidates is None:
                return None, None, None, {"error": match.error}
            return None, None, None, {
                "error": match.error,
                "needs_disambiguation": True,
                "query": str(function_id or '').strip(),
                "candidates": [
                    {"id": c["id"], "name": c["name"],
                     "function_type": cls._LABEL_TO_KIND.get(c["kind"], c["kind"]),
                     "is_activated": c["is_activated"], "tab": c["tab"]}
                    for c in match.candidates
                ],
                "candidates_shown": len(match.candidates),
                "candidates_total": match.candidates_total,
            }

        if match.row is None:
            return None, None, None, {"error": f"Function not found: {function_id}"}

        return (match.row, cls._LABEL_TO_KIND.get(match.kind, match.kind),
                match.kind, None)

    @staticmethod
    def _facility_names_for(rows):
        """함수가 어느 시설용인지 — custom_options 의 geo_facility_id 로 푼다.
        시설을 가리키지 않는 함수는 결과에 없다."""
        import json as _json
        try:
            from aot.databases.models import GeoFacility
            names = {f.unique_id: f.name for f in GeoFacility.query.all()}
        except Exception:
            return {}
        out = {}
        for r in rows:
            try:
                o = _json.loads(r.custom_options) if r.custom_options else {}
            except (ValueError, TypeError):
                continue
            fid = o.get('geo_facility_id') if isinstance(o, dict) else None
            if not fid:
                continue
            d = {"facility_id": fid, "facility_name": names.get(fid)}
            bay = (o.get('bay_scope') or '').strip()
            if bay:
                d["bay_scope"] = bay
            out[r.unique_id] = d
        return out

    @staticmethod
    def _facility_id_forms(fid):
        """시설은 시설 id(GeoFacility.unique_id)와 도형 id(shape_uuid) 둘로 불린다 — 둘 다 모은다."""
        forms = {fid}
        try:
            from aot.databases.models import GeoFacility
            fac = GeoFacility.query.filter(
                (GeoFacility.unique_id == fid) | (GeoFacility.shape_uuid == fid)).first()
            if fac is not None:
                forms.update((fac.unique_id, fac.shape_uuid))
        except Exception:
            pass
        return forms

    @staticmethod
    def _possible_unused_copies(rows):
        """꺼져 있고, 이름·종류·시설이 같은 다른 행이 있으며, 그 행이 켜져 있거나 설정이 똑같은 행의 id 모음.

        표시용 후보일 뿐이다 — 지우거나 끄는 판단은 사용자 몫이고 서버는 아무것도 바꾸지 않는다."""
        groups = {}
        for r in rows:
            try:
                import json as _json
                o = _json.loads(r.custom_options) if r.custom_options else {}
            except (ValueError, TypeError):
                o = {}
            fid = o.get('geo_facility_id') if isinstance(o, dict) else None
            key = (str(r.name or '').strip(), str(getattr(r, 'device', '') or ''), str(fid or ''))
            groups.setdefault(key, []).append((r, r.custom_options or ''))
        out = set()
        for members in groups.values():
            if len(members) < 2:
                continue
            for r, opts in members:
                if getattr(r, 'is_activated', False):
                    continue
                others = [(x, ox) for x, ox in members if x is not r]
                if any(getattr(x, 'is_activated', False) or ox == opts for x, ox in others):
                    out.add(r.unique_id)
        return out

    @classmethod
    def _coordinator_twin(cls, options, exclude_id=None):
        """같은 시설·같은 구획 범위(bay_scope)에 이미 있는 다른 환경제어 함수 행, 없으면 None.

        막는 데 쓰지 않는다 — 계획·모의로 한 시설에 방식이 다른 환경제어를 여럿 두고 시험하는 것은 사용자의 자유다.
        알리는 데만 쓴다(`_coordinator_overlap`)."""
        import json as _json
        if not isinstance(options, dict):
            return None
        fid = str(options.get('geo_facility_id') or '').strip()
        if not fid:
            return None
        bay = str(options.get('bay_scope') or '').strip()
        forms = cls._facility_id_forms(fid)
        try:
            from aot.databases.models.controller import CustomController
            rows = CustomController.query.filter_by(device='env_coordinator').all()
        except Exception:
            return None
        for r in rows:
            if exclude_id and r.unique_id == exclude_id:
                continue
            try:
                o = _json.loads(r.custom_options) if r.custom_options else {}
            except (ValueError, TypeError):
                continue
            if not isinstance(o, dict):
                continue
            if str(o.get('geo_facility_id') or '').strip() in forms \
                    and str(o.get('bay_scope') or '').strip() == bay:
                return r
        return None

    @staticmethod
    def _coordinator_overlap(twin):
        """응답에 덧붙이는 알림(막지 않는다). 둘 다 켜져 실제로 같은 구동기를 움직이게 될 때만 조심하라는 말이 의미가 있다."""
        on = bool(getattr(twin, 'is_activated', False))
        return {"overlaps": {"function_id": twin.unique_id, "name": twin.name, "is_activated": on},
                "overlap_note": (
                    "Another coordinator covers this facility and bay scope too (%s). Keeping several for planning or "
                    "what-if tests is fine; only activate one at a time per facility and bay, because active ones "
                    "drive the same actuators." % ("it is active" if on else "it is inactive"))}

    @classmethod
    def get_function_list(cls, function_type=None, active_only=False, limit=None, offset=None, query=None):
        """
        Returns all registered Function-type controllers with their name, type,
        activation state, and period. Trigger entries also carry trigger_type
        (e.g. 'trigger_sequence') so a sequence can be told apart from a plain
        timer/edge trigger without a separate get_function_detail call per row.

        :param function_type: Filter by type string — one of 'conditional',
                              'trigger', 'pid', 'custom' (or a custom driver
                              name such as 'env_coordinator'). Case-insensitive.
                              None returns all types.
        :param active_only:   If True, returns only is_activated=True entries.
        :param query:         Part of the function name (or custom driver name),
                              case-insensitive. None returns all.
        :returns:             {"functions": {type: [...]}, "count": int} — see
                              below for why this is grouped by type rather than
                              one flat list.

        **Grouped by type, not a flat list** (2026-09-29). A flat list repeats
        `"function_type": "conditional"` on every one of dozens/hundreds of
        rows — pure repetition once the grouping key already says it. Grouping
        hoists it to the dict key instead: same information, no per-row copy.
        Also drops `period`/`trigger_type`/`device` per row when null instead
        of serializing `null` — a farm with mostly non-periodic functions was
        carrying that literal on every row for nothing.
        """
        try:
            from aot.databases.models.function import Conditional, Trigger
            from aot.databases.models.controller import CustomController
            from aot.databases.models.pid import PID

            # Normalize filter
            _type_filter = function_type.lower().strip() if function_type else None

            _KINDS = ('conditional', 'trigger', 'pid', 'custom')
            # 네 종류가 아닌 값은 custom 의 드라이버 이름(env_coordinator 등)
            # 으로도 받는다. 예전엔 오류 없이 빈 결과라 모델이 "없다" 로 읽었다.
            _driver = None
            if _type_filter and _type_filter not in _KINDS:
                _driver = _type_filter
                _type_filter = 'custom'

            def _should_include(type_key):
                return _type_filter is None or _type_filter == type_key

            _q = str(query or '').strip().lower()

            def _keep(r):
                if active_only and not getattr(r, 'is_activated', False):
                    return False
                return not _q or _q in str(r.name or '').lower() \
                    or _q in str(getattr(r, 'device', '') or '').lower()

            def _row(r, **extra_fields):
                d = {"function_id": r.unique_id, "name": r.name,
                     "is_activated": bool(getattr(r, 'is_activated', False))}
                period = getattr(r, 'period', None)
                if period is not None:
                    d["period"] = period
                for k, v in extra_fields.items():
                    if v is not None:
                        d[k] = v
                return d

            groups = {}

            if _should_include('conditional'):
                rows = [r for r in Conditional.query.all() if _keep(r)]
                if rows:
                    groups['conditional'] = [_row(r) for r in rows]

            if _should_include('trigger'):
                rows = [r for r in Trigger.query.all() if _keep(r)]
                if rows:
                    groups['trigger'] = [
                        _row(r, trigger_type=getattr(r, 'trigger_type', None))
                        for r in rows]

            if _should_include('pid'):
                rows = [r for r in PID.query.all() if _keep(r)]
                if rows:
                    groups['pid'] = [_row(r) for r in rows]

            if _should_include('custom'):
                rows = [r for r in CustomController.query.all() if _keep(r)]
                if _driver:
                    rows = [r for r in rows
                            if str(getattr(r, 'device', '') or '').lower() == _driver]
                if rows:
                    fac_names = cls._facility_names_for(rows)
                    copies = cls._possible_unused_copies(CustomController.query.all())
                    groups['custom'] = [
                        _row(r, device=getattr(r, 'device', None),
                             **fac_names.get(r.unique_id, {}),
                             **({"inactive_sibling": True} if r.unique_id in copies else {}))
                        for r in rows]

            count = sum(len(v) for v in groups.values())
            _page_info = None
            if limit or offset:
                flat = [(g, r) for g, rows in groups.items() for r in rows]
                flat, _page_info = cls._page_rows(flat, limit, offset)
                groups = {}
                for g, r in flat:
                    groups.setdefault(g, []).append(r)
                count = len(flat)
            out = {"functions": groups, "count": count}
            if _page_info:
                out["page"] = _page_info
            if _driver and not count:
                import difflib
                drivers = sorted({str(getattr(r, 'device', '') or '')
                                  for r in CustomController.query.all()} - {''})
                out["valid_function_types"] = list(_KINDS) + drivers
                close = difflib.get_close_matches(
                    _driver, list(_KINDS) + drivers, n=1, cutoff=0.5)
                if close:
                    out["did_you_mean"] = close[0]
            # 이름이 같은 함수(예: Env Coordinator 둘)는 이름으로 구분되지
            # 않는다 — 시설 표시가 구분 수단임을 말해 준다.
            flat_rows = [f for rows in groups.values() for f in rows]
            names = [f["name"] for f in flat_rows]
            dups = sorted({n for n in names if names.count(n) > 1})
            if dups:
                out["duplicate_names"] = dups
                out["note"] = (
                    "Some functions share a name (see duplicate_names). Tell "
                    "them apart by facility_name/facility_id (environment "
                    "coordinators) or function_id — never by name alone.")
                # 이름도 시설도 같은 쌍(예: 한 시설의 환경제어 둘, 하나만 켜짐)은 시설로도 못 가른다 — 켜짐 여부와 아이디가 구분 수단이다.
                same = {(f["name"], f.get("facility_id")) for f in flat_rows
                        if f.get("facility_id")
                        and sum(1 for g in flat_rows
                                if g["name"] == f["name"] and g.get("facility_id") == f["facility_id"]) > 1}
                if same:
                    out["note"] += (
                        " Some share the same facility too (two coordinators for one facility): "
                        "tell them apart by is_activated and function_id; ask the user before "
                        "touching either.")
                if any(f.get("inactive_sibling") for f in flat_rows):
                    out["note"] += (" inactive_sibling marks an inactive function with the same name, kind and facility as another "
                                    "(a what-if variant or a leftover copy) - a hint only; never remove or change one "
                                    "without asking the user.")
            return out
        except Exception as e:
            logger.exception("Error in get_function_list")
            return {"error": f"Error while querying Function list: {str(e)}"}

    # @manual ai/overview#sequences-configuration-edits-need-no-approval
    @classmethod
    def _sequence_detail(cls, trig):
        """Ordered steps + weekly schedule of a trigger_sequence.

        Without this a sequence looks like a name and a period, so the AI can
        neither explain what it does nor tell a valve from the pump. The
        controller already derives the whole picture for the widget
        (get_static_status: per-step start/end, group, duration, mode), so read
        that rather than recomputing the slot maths here. DB-derived and
        read-only — no daemon RPC, so it answers the same from any process.
        """
        try:
            from aot.utils.sequence_status import static_status
            status = static_status(trig.unique_id)
        except Exception as exc:
            logger.warning(f"[_sequence_detail] step read failed: {exc}")
            return {"steps_error": str(exc)}

        if not isinstance(status, dict) or status.get('error'):
            return {"steps_error": str((status or {}).get('error'))}

        steps = []
        for s in status.get('steps') or []:
            # '-' 는 "가리키는 장치를 못 찾았다" 는 뜻인데, 그대로 넘기면
            # 모델은 그냥 빈 값으로 읽고 사용자에게 아무 말도 하지 않는다.
            _detail = s.get('device_detail')
            if _detail == '-':
                _detail = "missing — the referenced device no longer exists"
            step = {
                "action_id": s.get('unique_id'),
                "device": _detail,
                "label": s.get('display_name') or _detail,
                # 'single' takes its turn in the running order; 'total' spans
                # the whole cycle (a field's pump, typically).
                "mode": s.get('type'),
                "group": s.get('group_name'),
                "enabled": s.get('enabled'),
                "duration_seconds": s.get('original_duration'),
                "starts_at_seconds": s.get('start'),
                "ends_at_seconds": s.get('end'),
            }
            if s.get('type') == 'total':
                step["lead_seconds"] = s.get('total_lead')
                step["lag_seconds"] = s.get('total_lag')
            steps.append(step)

        # The resolved plan for EVERY weekday, not just today. Without this a
        # caller configuring Friday from a Thursday session has no way to check
        # what it built — 'steps' above is today's slot maths only.
        from aot.controllers.controller_trigger_sequence import SequenceTriggerController
        weekly_plan = []
        for idx in range(7):
            try:
                plan = SequenceTriggerController.plan_for_day(trig.unique_id, idx)
            except Exception as exc:
                logger.warning(f"[_sequence_detail] plan_for_day({idx}) failed: {exc}")
                continue
            if plan.get('runs'):
                weekly_plan.append(plan)

        return {
            "window_start": status.get('window_start'),
            "window_end": status.get('window_end'),
            "cycle_period_seconds": status.get('period'),
            "weekdays": status.get('weekdays'),
            "schedule": status.get('schedule'),
            "weekly_plan": weekly_plan,
            "steps": steps,
            "step_count": len(steps),
            "steps_note": (
                "'weekly_plan' is what actually happens, per weekday, in wall-clock "
                "time — read that to answer 'when does it water?' and to check any "
                "change you just made. 'steps' below is the raw step list with "
                "today's offsets in seconds. Steps sharing a group run together. A "
                "'total' step spans the whole cycle; its lead/lag hold it inside the "
                "other steps' window (pump starts after the valve opens, stops before "
                "it closes). A weekday can override which steps run, their group and "
                "their duration — so ONE sequence covers different days; never create "
                "a second sequence just because a day differs."
            ),
        }

    @classmethod
    def get_function_detail(cls, function_id):
        """
        Returns detailed configuration for a specific Function-type controller.
        Searches Conditional, Trigger, PID, and CustomController by unique_id
        or name (exact match).

        :param function_id: unique_id (UUID string) or exact name of the function.
        :returns:           dict with full field set for the matched entity.
        """
        try:
            if not function_id:
                return {"error": "function_id is required."}

            # 응답에서 null 필드를 뺀다(응답 요약, claude/mcp-response-diet).
            def _drop_none(d):
                """null 값 필드는 아예 싣지 않는다 — 있는 채로 비어 있는
                필드와 "이 항목에는 원래 이 개념이 없다"는 구분이 안 필요한
                자리라, 조용히 뺀다(응답이 짧아질 뿐 뜻은 그대로다)."""
                return {k: v for k, v in d.items() if v is not None}

            row, kind, _label, err = cls._resolve_function_target(function_id)
            if err:
                return err

            if kind == 'conditional':
                cond = row
                return _drop_none({
                    "function_id": cond.unique_id,
                    "name": cond.name,
                    "function_type": "conditional",
                    "is_activated": bool(getattr(cond, 'is_activated', False)),
                    "period": getattr(cond, 'period', None),
                    "start_offset": getattr(cond, 'start_offset', None),
                    "refractory_period": getattr(cond, 'refractory_period', None),
                    "use_pylint": getattr(cond, 'use_pylint', None),
                    "log_level_debug": getattr(cond, 'log_level_debug', None),
                    "tab_id": getattr(cond, 'tab_id', None),
                })

            if kind == 'trigger':
                trig = row
                detail = _drop_none({
                    "function_id": trig.unique_id,
                    "name": trig.name,
                    "function_type": "trigger",
                    "trigger_type": getattr(trig, 'trigger_type', None),
                    "is_activated": bool(getattr(trig, 'is_activated', False)),
                    "period": getattr(trig, 'period', None),
                    "timer_start_time": getattr(trig, 'timer_start_time', None),
                    "timer_end_time": getattr(trig, 'timer_end_time', None),
                    "log_level_debug": getattr(trig, 'log_level_debug', None),
                    "tab_id": getattr(trig, 'tab_id', None),
                })
                if getattr(trig, 'trigger_type', None) == 'trigger_sequence':
                    detail.update(cls._sequence_detail(trig))
                return detail

            if kind == 'pid':
                pid = row
                return _drop_none({
                    "function_id": pid.unique_id,
                    "name": pid.name,
                    "function_type": "pid",
                    "is_activated": bool(getattr(pid, 'is_activated', False)),
                    "period": getattr(pid, 'period', None),
                    "setpoint": getattr(pid, 'setpoint', None),
                    "log_level_debug": getattr(pid, 'log_level_debug', None),
                    "tab_id": getattr(pid, 'tab_id', None),
                })

            # kind == 'custom'
            ctrl = row
            detail = _drop_none({
                "function_id": ctrl.unique_id,
                "name": ctrl.name,
                "function_type": "custom",
                "device": getattr(ctrl, 'device', None),
                "is_activated": bool(getattr(ctrl, 'is_activated', False)),
                "period": getattr(ctrl, 'period', None),
                "log_level_debug": getattr(ctrl, 'log_level_debug', None),
                "tab_id": getattr(ctrl, 'tab_id', None),
            })
            detail.update(cls._function_options_view(ctrl))
            return detail
        except Exception as e:
            logger.exception("Error in get_function_detail")
            return {"error": f"Error while querying Function details: {str(e)}"}

    @classmethod
    def activate_function_tool(cls, function_id):
        """
        Activates a Function-type controller (Conditional, Trigger, PID, or
        CustomController). Updates is_activated=True in DB and signals the daemon.
        Refuses to activate a trigger_sequence that has no steps yet.

        NOTE: This tool is in APPROVAL_REQUIRED_TOOLS — the planning service
        will intercept it and request human confirmation before execution.

        :param function_id: unique_id (UUID) or exact name of the function.
        :returns:           {"status": "success", ...} or {"error": "..."}
        """
        return cls._set_function_activation(function_id, activate=True)

    @classmethod
    def deactivate_function_tool(cls, function_id):
        """
        Deactivates a Function-type controller (Conditional, Trigger, PID, or
        CustomController). Updates is_activated=False in DB and signals the daemon.

        NOTE: This tool is in APPROVAL_REQUIRED_TOOLS — the planning service
        will intercept it and request human confirmation before execution.

        :param function_id: unique_id (UUID) or exact name of the function.
        :returns:           {"status": "success", ...} or {"error": "..."}
        """
        return cls._set_function_activation(function_id, activate=False)

    @classmethod
    def _set_function_activation(cls, function_id, activate):
        """
        Internal helper shared by activate_function_tool and deactivate_function_tool.
        Resolves function type, updates DB, and calls DaemonControl.
        """
        try:
            from aot.databases.models.function import Actions
            from aot.aot_flask.extensions import db as _db
            from aot.aot_client import DaemonControl

            if not function_id:
                return {"error": "function_id is required."}

            # 이름이 겹치면(활성/비활성 "Env Coordinator" 둘 — 실제 사례)
            # 고르지 않는다. _resolve_function_target 은 하나로 확정되지
            # 않으면 needs_disambiguation 을 낸다 — 여기서 그대로 돌려준다.
            mod, _kind, controller_type, err = cls._resolve_function_target(function_id)
            if err:
                return err

            # 쓰기 시점 그룹 스코프 — id·이름 어느 쪽으로 찾았든 **찾은 행**으로
            # 묻는다(쓰기 호출이 묶여 있을 때만; write_scope.enforce).
            from aot.aot_flask.access import write_scope
            write_scope.enforce(mod)

            # A trigger_sequence with no steps has nothing to run — activating it
            # would flip is_activated on real device control with no configured
            # actions. create_sequence_function already refuses to create one
            # empty; mirror that guard here so an empty one can't be activated
            # later either (same message style as configure_sequence_day).
            if activate and controller_type == 'Trigger' and getattr(mod, 'trigger_type', None) == 'trigger_sequence':
                has_steps = Actions.query.filter(Actions.function_id == mod.unique_id).first()
                if not has_steps:
                    # 도구 이름을 싣지 않는다 — 단계 편집은 설정 묶음이라 운영
                    # 키의 목록에 없는 이름을 가리키게 된다.
                    return {"error": f"'{mod.name}' has no steps yet — add devices to "
                                      "its sequence before activating it."}

            # Update DB
            mod.is_activated = activate
            _db.session.commit()

            # Signal daemon
            action_label = 'activate' if activate else 'deactivate'
            try:
                daemon = DaemonControl()
                if activate:
                    ret_err, ret_msg = daemon.controller_activate(mod.unique_id)
                else:
                    ret_err, ret_msg = daemon.controller_deactivate(mod.unique_id)

                if ret_err:
                    logger.warning(
                        f"[_set_function_activation] Daemon warning for {mod.unique_id}: {ret_msg}"
                    )
                    return _runtime_unconfirmed({
                        "status": "success_with_warning",
                        "function_id": mod.unique_id,
                        "name": mod.name,
                        "function_type": controller_type,
                        "is_activated": activate,
                        "daemon_warning": ret_msg,
                        "message": f"DB update complete. Daemon response: {ret_msg}",
                    })
            except Exception as daemon_err:
                # Daemon may be offline — DB update succeeded, log warning
                logger.warning(
                    f"[_set_function_activation] Daemon call failed for {mod.unique_id}: {daemon_err}"
                )
                return _runtime_unconfirmed({
                    "status": "success_with_warning",
                    "function_id": mod.unique_id,
                    "name": mod.name,
                    "function_type": controller_type,
                    "is_activated": activate,
                    "daemon_warning": str(daemon_err),
                    "message": "DB update complete. The daemon may be offline.",
                })

            logger.info(
                f"[_set_function_activation] {action_label} OK: "
                f"{controller_type}/{mod.unique_id} ({mod.name})"
            )
            return {
                "status": "success",
                "function_id": mod.unique_id,
                "name": mod.name,
                "function_type": controller_type,
                "is_activated": activate,
                "message": f"'{mod.name}' {'activated' if activate else 'deactivated'}",
            }
        except Exception as e:
            logger.exception("Error in _set_function_activation")
            return {"error": f"Error while {'activating' if activate else 'deactivating'} Function: {str(e)}"}

    @classmethod
    def get_active_functions_summary(cls, **kwargs):
        """
        Returns a summary of all currently active Function-type controllers.
        Designed for AI context injection — provides a compact view of what
        automation is currently running.

        :returns: {"active_functions": [...], "count": int}
        """
        try:
            from aot.databases.models.function import Conditional, Trigger
            from aot.databases.models.controller import CustomController
            from aot.databases.models.pid import PID

            active = []

            for r in Conditional.query.filter_by(is_activated=True).all():
                active.append({
                    "function_id": r.unique_id,
                    "name": r.name,
                    "function_type": "conditional",
                    "is_activated": True,
                    "period": getattr(r, 'period', None),
                })

            for r in Trigger.query.filter_by(is_activated=True).all():
                active.append({
                    "function_id": r.unique_id,
                    "name": r.name,
                    "function_type": "trigger",
                    "trigger_type": getattr(r, 'trigger_type', None),
                    "is_activated": True,
                    "period": getattr(r, 'period', None),
                })

            for r in PID.query.filter_by(is_activated=True).all():
                active.append({
                    "function_id": r.unique_id,
                    "name": r.name,
                    "function_type": "pid",
                    "is_activated": True,
                    "period": getattr(r, 'period', None),
                })

            for r in CustomController.query.filter_by(is_activated=True).all():
                active.append({
                    "function_id": r.unique_id,
                    "name": r.name,
                    "function_type": "custom",
                    "device": getattr(r, 'device', None),
                    "is_activated": True,
                    "period": getattr(r, 'period', None),
                })

            return {"active_functions": active, "count": len(active)}
        except Exception as e:
            logger.exception("Error in get_active_functions_summary")
            return {"error": f"Error while querying active Function summary: {str(e)}"}

    @classmethod
    def create_function_tool(cls, function_type=None, name=None, params=None, **extra):
        """
        Creates a new function of the given type.
        function_type: a FUNCTION_INFO key or a function module (bang_bang,
                       REGULATE_PH_EC, ...; same list as the web add menu), e.g.
                       'trigger_sequence' (sequential device control),
                       'conditional_conditional', 'pid_pid', 'trigger_timer_duration'.
        name: optional display name (falls back to function module default)
        params: dict of custom_options values to override after creation.
                For select_measurement fields, use 'device_id,measurement_id' format.
        Returns: {"function_id": "...", "name": "...", "function_type": "..."}

        Hardened: tolerates unexpected top-level kwargs (e.g. an LLM inventing
        `devices=[...]`) instead of raising TypeError — they are ignored with a
        warning, and an invalid/missing function_type returns the valid list so the
        model can self-correct rather than crash. Device/action wiring (which valves,
        order, timing) is NOT set here — it is configured after creation via the
        function editor / modify_function_options.
        """
        import json as _json
        from aot.aot_flask.utils.utils_function import function_add

        _types = creatable_function_types()
        _valid = sorted(_types)

        if not function_type:
            return {"error": "function_type is required.", "valid_function_types": _valid}

        if function_type not in _types:
            return {
                "error": f"Unknown function_type '{function_type}'. There is no dedicated "
                         f"parameter for a device list — to control several devices in "
                         f"order, create a 'trigger_sequence' function, then configure its "
                         f"steps.",
                "valid_function_types": _valid,
            }

        # An LLM sometimes invents top-level args (e.g. devices=[...]). These cannot be
        # mapped to custom_options blindly, so ignore them (never crash) and report it
        # back so the caller learns the correct shape ({function_type, name, params}).
        ignored_args = list(extra.keys())
        if ignored_args:
            logger.warning(f"[create_function] ignoring unexpected args {ignored_args} "
                           f"(only function_type/name/params are accepted)")

        # 구조화 규칙(B안, 26-11-28) — Conditional 은 코드를 받지 않고 규칙만
        # 받는다. 검사를 통과해야 행을 만든다(틀리면 빈 Conditional 도 없다).
        _rule = None
        if function_type == 'conditional_conditional' and isinstance(params, dict) \
                and 'rule' in params:
            _problem = cls._rule_problem(params)
            if _problem:
                return _problem
            from aot.tools.data_tools.conditional_rule import validate_rule
            _rule, _ = validate_rule(params['rule'])
            from aot.aot_flask.access import scope as _scope
            from aot.aot_flask.access import write_scope
            # 이름은 앞 단계 판정에 안 보인다 — id 로 바뀐 규칙으로 묻는다.
            write_scope.enforce(list(dict.fromkeys(_scope._uuid_values(_rule))))
            params = None

        # 모듈 옵션 제약(값 검사) — 만들기 **전에** 본다. 거부할 값이면 빈 함수
        # 행도 남기지 않는다(외기 수집기의 예보 입력 거부 등, 2026-10-13 E4).
        params, _problem = cls._create_params(function_type, params)
        if _problem:
            return _problem

        # Conditional 의 칸 이름을 params 로 주면 효과 없이 저장된다 — 만들기
        # 전에 거절해 빈 함수 행을 남기지 않는다.
        if function_type == 'conditional_conditional' and params:
            from aot.databases.models.function import Conditional as _Cond
            _shadow = cls._column_shadow_problem(_Cond, params)
            if _shadow:
                return _shadow

        # 쓰기 시점 그룹 스코프 — 새 함수 행 자체는 탭 없이 생기지만, `params`
        # 에 적은 장치(select_measurement 의 'device_id,measurement_id' 등)를
        # 이 함수가 읽고 움직이게 된다. 만들기 **전에** 그 값들로 묻는다.
        # 스코프 대상이 아닌 uuid 는 그냥 지나간다.
        if params:
            from aot.aot_flask.access import scope as _scope
            from aot.aot_flask.access import write_scope
            write_scope.enforce(list(dict.fromkeys(_scope._uuid_values(params))))

        # 같은 시설·범위의 환경제어가 이미 있어도 만든다 — 계획·모의로 여럿 두는 것은 사용자의 자유다. 응답에 알리기만 한다.
        _overlap = None
        if function_type == 'env_coordinator' and isinstance(params, dict):
            _twin = cls._coordinator_twin(params)
            if _twin is not None:
                _overlap = cls._coordinator_overlap(_twin)

        # Minimal form shim — function_add only reads .function_type.data
        class _FakeForm:
            class _Field:
                def __init__(self, data): self.data = data
            def __init__(self, ft): self.function_type = self._Field(ft)

        try:
            messages, dep_name, unmet_deps, dep_msg, new_function_id = function_add(_FakeForm(function_type))
        except Exception as e:
            logger.error(f"[create_function] function_add raised: {e}")
            return {"error": str(e)}

        if messages.get("error"):
            return {"error": "; ".join(messages["error"]), "unmet_deps": unmet_deps}

        if not new_function_id:
            return {"error": "Function created but unique_id not returned"}

        # Look up the newly created record by unique_id. `Function` MUST stay in this
        # list: function_add() creates a plain Function row for 'function_actions', and
        # while it was missing here new_func stayed None for that type — so `name` and
        # `params` were silently dropped and the result reported name "" while the row
        # kept its 'Function Name' default. Same class of omission as the one that made
        # delete_function() report false-positive deletes. If a new controller table is
        # ever added, add it here too.
        from aot.databases.models.controller import CustomController
        from aot.databases.models.function import Conditional, Function, Trigger
        from aot.databases.models.pid import PID

        unapplied = []
        new_func = None
        for Model in [CustomController, Conditional, PID, Trigger, Function]:
            try:
                row = Model.query.filter_by(unique_id=new_function_id).first()
                if row:
                    new_func = row
                    break
            except Exception:
                continue

        if new_func is None:
            # Never fail silently again: the row exists (function_add returned its id)
            # but no known model matched it, so nothing below can be applied.
            logger.error(f"[create_function] created {new_function_id} but no controller "
                         f"model matched it; name/params not applied")
            if name:
                unapplied.append("name")
            if params:
                unapplied.append("params")

        # Apply display name if provided
        if new_func and name:
            new_func.name = name
            db.session.commit()

        # Apply custom params if provided
        logger.info(f"[create_function] new_func={new_func}, params={params}")
        if new_func and params and isinstance(params, dict):
            # Not every controller table has custom_options — `Function` does not.
            # Assigning to a missing column would set a throwaway Python attribute and
            # commit cleanly, reporting success for options that were never stored.
            if not hasattr(type(new_func), 'custom_options'):
                logger.warning(f"[create_function] {type(new_func).__name__} has no "
                               f"custom_options column; params not applied")
                unapplied.append("params")
            else:
                existing = {}
                try:
                    existing = _json.loads(getattr(new_func, 'custom_options', None) or '{}')
                except Exception:
                    existing = {}
                logger.info(f"[create_function] existing before update: {existing}")
                existing.update(params)
                logger.info(f"[create_function] existing after update: {existing}")
                new_func.custom_options = _json.dumps(existing)
                db.session.commit()
                logger.info(f"[create_function] custom_options committed: {new_func.custom_options[:200]}")

        function_id = new_function_id

        # Never auto-activate on creation — this is an absolute rule, not just a default:
        # a freshly-created function has no device steps/targets configured yet, and
        # activation must always be its own explicit, approval-gated step
        # (activate_function), never bundled into creation. Do not reintroduce an
        # 'activate' bypass parameter here.
        result = {
            "function_id": function_id,
            "name": getattr(new_func, 'name', ''),
            "function_type": function_type,
            "status": "created",
            "activated": False,
            "note": ("Created deactivated — configure its options/steps, then "
                     "activate with activate_function."),
        }
        if ignored_args:
            result["ignored_args"] = ignored_args
            result["note"] = ("Ignored non-schema arg(s): "
                              f"{ignored_args}. The function was created (deactivated & empty); "
                              "configure its device steps, then activate.")
        if unapplied:
            # Say so rather than returning a clean result for settings that never landed.
            result["unapplied"] = sorted(set(unapplied))
            result["note"] = (f"Created, but {sorted(set(unapplied))} could not be applied "
                              f"to a '{function_type}' function — set them via the function "
                              "editor / modify_function_options, then activate.")
        if _overlap:
            result.update(_overlap)
        if _rule is not None and new_func is not None:
            from aot.tools.data_tools import conditional_rule as _cr
            try:
                result["rule"] = _cr.apply_rule(new_func, _rule, db)
            except Exception as e:                          # noqa: BLE001
                db.session.rollback()
                logger.exception("[create_function] rule apply failed")
                result["status"] = "created_without_rule"
                result["error"] = "rule could not be applied: %s" % e
                return result
            result["note"] = ("Created deactivated with the rule's conditions and "
                              "actions. Activate with control.function_set.")
            result["preview_now"] = _cr.preview_now(new_function_id, _rule)
            _conf = _cr.output_conflicts(_cr.rule_outputs(_rule), new_function_id)
            if _conf:
                result["output_conflicts"] = _conf
        return result

    @classmethod
    def _create_params(cls, function_type, params):
        """만들 함수의 params → (이름을 id 로 바꾼 params, 거절 본문 또는 None).

        지켜야 할 옛 요청이 없으니 고치기(validate_function_options)와 같은 키·값 검사를
        만들기 전에 다 한다. 틀린 키가 조용히 저장되면 모듈이 기본값으로 돈다(목표값을
        줬는데 50 으로 제어하는 식)."""
        if not params or not isinstance(params, dict):
            return params, None
        module = function_module_info(function_type)
        if not module:
            # 기본 종류로 등록됐지만 모듈 정의도 있는 것.
            from aot.utils.functions import parse_function_information
            module = parse_function_information().get(function_type)
        if not module:
            return params, None
        spec = {o['id']: o for o in (module.get('custom_options') or [])
                if isinstance(o, dict) and o.get('id')
                and o.get('type') not in cls._NON_VALUE_OPTION_TYPES}
        unknown = sorted(k for k in params if k not in spec)
        params, bad = cls._resolved_params(spec, params)
        if not unknown and not bad:
            return params, None
        parts = []
        if unknown:
            parts.append("unknown option key(s): %s" % ', '.join(unknown))
        if bad:
            parts.append("invalid value(s): %s" % '; '.join(
                '%s %s' % (k, v) for k, v in sorted(bad.items())))
        out = {"error": "; ".join(parts) + ". Nothing was created.",
               "valid_keys": sorted(spec)}
        if bad:
            out["invalid"] = bad
        return params, out

    @classmethod
    def _resolved_params(cls, spec, params, stored=None):
        """(이름을 저장 형태로 바꾼 params, {옵션 id: 문제}) — 이름 풀이 뒤 값 검사까지."""
        from aot.tools.option_names import resolve_options
        params, bad = resolve_options(spec, params, stored)
        for k, v in params.items():
            if k in spec and k not in bad:
                why = cls._option_value_problem(spec[k], v)
                if why:
                    bad[k] = why
        return params, bad

    @classmethod
    def _rule_problem(cls, params):
        """Rule params 의 문제(거절 본문) 또는 None."""
        from aot.tools.data_tools.conditional_rule import validate_rule
        extra = sorted(k for k in params if k != 'rule')
        if extra:
            return {"error": "with a rule, params takes only 'rule' (period, refractory "
                             "go inside it); got: %s. Nothing was created." % ', '.join(extra)}
        _, errors = validate_rule(params.get('rule'))
        if errors:
            # 이유는 rule_errors 에만 — 응답의 이름 바꾸기가 error 문장 속 동작 이름
            # (create_note)을 도구 이름(record.note)으로 바꾼다(26-11-28).
            return {"error": "invalid rule (%d problem(s), see rule_errors). "
                             "Nothing was created." % len(errors),
                    "rule_errors": errors,
                    "rule_format": "detail.device_type_options kind=function device_type=conditional_conditional"}
        return None

    @classmethod
    def validate_create_function(cls, function_type=None, params=None, **_extra):
        """create_function 을 승인 전에 본다 — 구조화 규칙과 모듈 옵션(틀린 것을
        사람에게 승인받지 않게). 문제 없으면 None."""
        if function_type == 'conditional_conditional' and isinstance(params, dict) \
                and 'rule' in params:
            return cls._rule_problem(params)
        return cls._create_params(function_type, params)[1]

    @classmethod
    def modify_function_options(cls, function_id, params):
        """
        Updates custom_options fields of an existing function.
        params: dict — keys are custom_option IDs, values are the new settings.
                For select_measurement fields: 'device_id,measurement_id' string.
        Also triggers daemon reload so the change takes effect immediately.
        """
        import json as _json
        if not function_id or not params:
            return {"error": "function_id and params are required"}
        # 실행층이 게이트 앞에서 이미 부르지만(_pre_gate_validation), 처리기를
        # 직접 부르는 경로도 틀린 키를 저장하지 않게 한 번 더 본다.
        problem = cls.validate_function_options(function_id, params)
        if problem:
            return problem

        from aot.databases.models.controller import CustomController
        from aot.databases.models.function import Conditional, Function, Trigger
        from aot.databases.models.pid import PID

        func = None
        for Model in [CustomController, Conditional, PID, Trigger, Function]:
            try:
                row = Model.query.filter_by(unique_id=function_id).first()
                if row:
                    func = row
                    break
            except Exception:
                continue

        if func is None:
            return {"error": f"Function not found: {function_id}"}

        # 이름으로 온 장치·시설을 id 로 — 아래 스코프 판정이 실제 대상을 보게 먼저 푼다.
        spec = cls._function_option_spec(func)
        if spec:
            try:
                stored = _json.loads(getattr(func, 'custom_options', None) or '{}')
            except ValueError:
                stored = {}
            params, _ = cls._resolved_params(spec, params, stored)

        # 쓰기 시점 그룹 스코프(write_scope.enforce) — 고칠 함수 행으로 묻고,
        # 새로 적는 값 속 장치로도 묻는다(함수를 그룹 밖 장치에 연결하는 것도
        # 그 장치를 움직이게 하는 쓰기다).
        from aot.aot_flask.access import scope as _scope
        from aot.aot_flask.access import write_scope
        write_scope.enforce(func)
        write_scope.enforce(list(dict.fromkeys(_scope._uuid_values(params))))

        # Only CustomController and Conditional have a custom_options column. For
        # PID/Trigger/Function the settings are real columns, so the write below
        # would set an unmapped attribute that commit() silently drops — reporting
        # success while changing nothing. This guard used to name Trigger alone, so
        # PID kept failing silently and Function was not even looked up. Test by
        # column, not by class, so a new controller table cannot reopen the hole.
        if not hasattr(type(func), 'custom_options'):
            kind = type(func).__name__
            hint = ("For a trigger_sequence use modify_sequence_schedule (window, "
                    "period, weekdays). Other trigger types must be edited in the "
                    "web UI." if isinstance(func, Trigger) else
                    "Edit it in the web UI.")
            err = {"error": (f"This function is a {kind}; its settings are columns, "
                             f"not custom_options, so this tool cannot change them. {hint}"),
                   "function_id": function_id,
                   "controller_type": kind}
            if isinstance(func, Trigger):
                err["trigger_type"] = getattr(func, 'trigger_type', None)
            return err

        # Capture BEFORE the edit: a deactivated function must stay deactivated.
        was_activated = bool(getattr(func, 'is_activated', False))

        existing = {}
        try:
            existing = _json.loads(getattr(func, 'custom_options', None) or '{}')
        except Exception:
            existing = {}

        existing.update(params)   # 이름은 위에서 이미 id 로 바꿨다
        _overlap = None
        if getattr(func, 'device', None) == 'env_coordinator' \
                and ('geo_facility_id' in params or 'bay_scope' in params):
            _twin = cls._coordinator_twin(existing, exclude_id=function_id)
            if _twin is not None:
                _overlap = cls._coordinator_overlap(_twin)
        func.custom_options = _json.dumps(existing)
        db.session.commit()

        # Reload in daemon so changes take effect without manual restart — but ONLY
        # if it was already running. daemon.controller_activate() is not a reload
        # primitive: it sets is_activated=True in the database and starts the
        # controller thread (aot_daemon.py). Calling it unconditionally meant that
        # editing the options of a DEACTIVATED function turned it on — and since
        # this tool is config_only (approval-exempt), that handed an unapproved
        # path to real device control, breaking the config_only contract in
        # tool_registry.py ("이 도구만으로는 어떤 장비도 움직이지 않는다").
        # Activation stays where it belongs: activate_function, which needs approval.
        reloaded = False
        if was_activated:
            try:
                from aot.aot_client import DaemonControl
                daemon = DaemonControl()
                daemon.controller_deactivate(function_id)
                daemon.controller_activate(function_id)
                reloaded = True
            except Exception as e:
                logger.warning(f"[modify_function_options] daemon reload failed (non-fatal): {e}")

        result = {"function_id": function_id, "status": "modified",
                  "changed": list(params.keys()),
                  "activated": was_activated, "reloaded": reloaded}
        if _overlap:
            result.update(_overlap)
        if not was_activated:
            result["note"] = ("Saved while deactivated — it stays deactivated. "
                              "Activate with activate_function (requires approval).")
        return result

    #: 옵션 정의 중 값이 아닌 것 — 키로 받지 않는다. 정본은 파서의
    #: DISPLAY_ONLY_TYPES(abstract_base_controller)이고 이것은 그 사본이다
    #: (test_function_option_view 가 둘이 같은지 본다). 예전 사본은 네 종류뿐이라
    #: 접힘 앵커(grp_*_fold)와 범위 밴드 id('temperature' 등)가 옵션 키로
    #: 통과했다 — 프로필 벤치마크(26-09-24) lat_24 에서 모델이 목표 온도를
    #: 'temperature' 에 적으라고 안내한 원인이다(값을 싣지 않는 표식이라 저장돼도
    #: 아무것도 바뀌지 않는다).
    _NON_VALUE_OPTION_TYPES = (
        'new_line', 'header', 'collapse_start', 'collapse_end', 'env_status',
        'scale_group', 'range_band', 'actuator_enable', 'message', 'button')

    #: get_function_detail 이 싣는 옵션 수 상한과 뜻 한 줄의 글자 수.
    _OPTION_VIEW_CAP = 80
    _OPTION_MEANING_CHARS = 90
    _OPTION_CHOICES_CAP = 8
    #: 값만 보고 종류를 알 수 있는 옵션 — get_function_detail 에서 type 을 뺀다.
    _PLAIN_OPTION_TYPES = ('float', 'integer', 'bool', 'text')

    @staticmethod
    def _column_shadow_problem(model_cls, params):
        """custom_options 로 들어가면 효과가 없는 키 → 거절 응답. 문제 없으면 None.

        Conditional 은 모듈 옵션 정의가 없어 키 검사를 건너뛰었다. 그래서
        `conditional_statement`·`period` 처럼 **DB 칸** 이름을 params 로 주면
        custom_options JSON 에만 쌓이고 칸은 그대로인데 "modified" 로 답했다
        (26-11-27 실측, 거짓 성공). 칸 이름과 같은 키, 그리고 내부 예약 키는
        받지 않는다. 다른 키는 사용자 코드가 get_custom_option() 으로 읽을 수
        있으니 그대로 둔다."""
        if not isinstance(params, dict) or not params:
            return None
        try:
            columns = set(model_cls.__table__.columns.keys())
        except Exception:                                   # noqa: BLE001
            return None
        columns.discard('custom_options')
        shadow = sorted(k for k in params if k in columns)
        reserved = sorted(k for k in params
                          if isinstance(k, str) and k.startswith('__aot_'))
        if not shadow and not reserved:
            return None
        parts = []
        if shadow:
            parts.append(
                "%s %s a setting column of this %s, not an option — this tool only "
                "writes options, so the value would be stored where nothing reads "
                "it. The condition code, conditions, actions and timing of a "
                "%s are edited in the web function editor"
                % (', '.join(shadow), 'is' if len(shadow) == 1 else 'are',
                   model_cls.__name__, model_cls.__name__))
        if reserved:
            parts.append("%s %s reserved for internal state"
                         % (', '.join(reserved), 'is' if len(reserved) == 1 else 'are'))
        return {"error": "; ".join(parts) + ". Nothing was changed.",
                "not_options": shadow + reserved}

    @classmethod
    def _function_module_info(cls, func):
        """함수 모듈 정의(FUNCTION_INFORMATION). CustomController 가 아니면 None."""
        from aot.databases.models.controller import CustomController
        if not isinstance(func, CustomController) or not getattr(func, 'device', None):
            return None
        try:
            from aot.utils.functions import parse_function_information
            return parse_function_information().get(func.device) or None
        except Exception as e:                              # noqa: BLE001
            logger.debug("option spec lookup failed: %s", e)
            return None

    @classmethod
    def _function_option_spec(cls, func):
        """이 함수가 받는 옵션 → {option_id: 정의}. 알 수 없으면 None.

        정의는 함수 모듈의 custom_options(웹 설정 화면과 같은 원천)다.
        CustomController 만 모듈이 있다 — 나머지 종류는 None(검사 생략)."""
        info = cls._function_module_info(func)
        if not info:
            return None
        spec = {}
        for opt in info.get('custom_options') or []:
            if isinstance(opt, dict) and opt.get('id') \
                    and opt.get('type') not in cls._NON_VALUE_OPTION_TYPES:
                spec[opt['id']] = opt
        return spec or None

    @classmethod
    def _marker_ids(cls, info):
        """모듈 옵션 중 값을 싣지 않는 표식의 id(범위 밴드·접힘 앵커 등)."""
        return {o['id'] for o in (info or {}).get('custom_options') or []
                if isinstance(o, dict) and o.get('id')
                and o.get('type') in cls._NON_VALUE_OPTION_TYPES}

    @staticmethod
    def _is_fold_anchor(key):
        """접힘 앵커 id(grp_<첫 옵션>_fold). 배치가 바뀌면 옛 앵커가 저장값에
        남는다 — 지금 모듈 표식에 없어도 값이 아니다."""
        return key.startswith('grp_') and key.endswith('_fold')

    @staticmethod
    def _option_ranges(info):
        """모듈의 범위 밴드 → {밴드 id: {min_key, max_key, hard_min_key, hard_max_key, unit, name}}.

        범위 밴드(type 'range_band')는 화면의 손잡이 둘짜리 막대다 — 값을 싣지
        않고, 실제 값은 guide_min/guide_max(머무르려는 범위)와 hard_min/hard_max
        (넘지 않는 한계) 옵션에 있다."""
        out = {}
        for opt in (info or {}).get('custom_options') or []:
            if not isinstance(opt, dict) or opt.get('type') != 'range_band' \
                    or not opt.get('id'):
                continue
            band = {}
            for src, dst in (('guide_min', 'min_key'), ('guide_max', 'max_key'),
                             ('hard_min', 'hard_min_key'),
                             ('hard_max', 'hard_max_key')):
                if opt.get(src):
                    band[dst] = opt[src]
            if not band:
                continue
            if opt.get('name'):
                band['name'] = str(opt['name'])
            if opt.get('unit'):
                band['unit'] = str(opt['unit']).strip()
            out[opt['id']] = band
        return out

    @staticmethod
    def _first_sentence(text, limit):
        # 문구에는 gettext 서식용 '%%' 가 있다 — 모델에게는 '%' 로 보인다.
        text = ' '.join(str(text or '').replace('%%', '%').split())
        if not text:
            return ''
        cut = text.find('. ')
        if 0 < cut < limit:
            return text[:cut + 1]
        return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'

    @classmethod
    def _function_options_view(cls, func):
        """get_function_detail 에 싣는 옵션 목록 — modify_function_options 의 키.

        프로필 벤치마크(26-09-24) lat_24 에서 모델은 옵션 키를 볼 곳이 없어
        target_temperature 같은 키를 지어냈다(거절 응답의 valid_keys 로만 알 수
        있었고, 거기엔 이름뿐이라 'temperature' 를 목표값으로 읽었다). 원천은
        모듈의 옵션 정의(웹 설정 화면과 같다) — 키·종류·이름(단위)·뜻 한 줄·
        지금 값. 범위 밴드는 키가 아니므로 `ranges` 로 따로 싣고 어느 키가 그
        양 끝인지 알린다. 모듈이 `ai_options_note` 를 두면 함께 싣는다.

        모듈 정의가 없으면(조건·PID·트리거, 모르는 모듈) 빈 dict."""
        import json as _json
        info = cls._function_module_info(func)
        spec = cls._function_option_spec(func) if info else None
        if not spec:
            return {}
        try:
            stored = _json.loads(getattr(func, 'custom_options', None) or '{}')
        except Exception:                                   # noqa: BLE001
            stored = {}
        if not isinstance(stored, dict):
            stored = {}
        options = []
        for key, opt in spec.items():
            row = {"key": key}
            # 종류는 값만 봐서 알 수 없을 때만 싣는다(선택형·장치/측정 선택 등).
            if opt.get('type') not in cls._PLAIN_OPTION_TYPES:
                row["type"] = opt.get('type')
            if opt.get('name'):
                row["name"] = str(opt['name'])
            if opt.get('unit') and str(opt['unit']).strip() not in row.get("name", ""):
                row["unit"] = str(opt['unit']).strip()
            row["value"] = stored.get(key, opt.get('default_value'))
            # 뜻 한 줄은 기본 화면에 보이는 옵션에만 — 세부 조정(advanced_only)은
            # 이름으로 충분하고, 다 실으면 통합환경제어 한 건이 6천 토큰을 넘었다.
            if not opt.get('advanced_only'):
                meaning = cls._first_sentence(opt.get('phrase'),
                                              cls._OPTION_MEANING_CHARS)
                if meaning:
                    row["meaning"] = meaning
            if opt.get('type') == 'select':
                choices = []
                for o in opt.get('options_select') or []:
                    v = o[0] if isinstance(o, (list, tuple)) and o else o
                    if isinstance(v, (str, int, float)):
                        choices.append(v)
                if choices:
                    row["choices"] = choices[:cls._OPTION_CHOICES_CAP]
            options.append(row)
        view = {"options": options[:cls._OPTION_VIEW_CAP]}
        if len(options) > cls._OPTION_VIEW_CAP:
            view["options_omitted"] = len(options) - cls._OPTION_VIEW_CAP
        notes = ["Keys for modify_function_options are options[].key."]
        ranges = cls._option_ranges(info)
        if ranges:
            for band in ranges.values():
                for k in ('min_key', 'max_key', 'hard_min_key', 'hard_max_key'):
                    if band.get(k) in spec:
                        band[k[:-4]] = stored.get(band[k],
                                                  spec[band[k]].get('default_value'))
            view["ranges"] = ranges
            notes.append("A range (%s) is not a key and not a target value: "
                         "change its min/max keys." % ", ".join(sorted(ranges)))
        extra = info.get('ai_options_note')
        if extra:
            notes.append(str(extra))
        view["options_note"] = " ".join(notes)
        return view

    @staticmethod
    def _option_value_problem(opt, value):
        """정의에 비춰 값이 틀렸으면 이유 문자열, 아니면 None. 모르는 종류는 통과."""
        kind = opt.get('type')
        if kind == 'integer':
            if isinstance(value, bool):
                return 'expects an integer'
            try:
                if float(value) != int(float(value)):
                    return 'expects an integer'
            except (TypeError, ValueError):
                return 'expects an integer'
        elif kind == 'float':
            if isinstance(value, bool):
                return 'expects a number'
            try:
                float(value)
            except (TypeError, ValueError):
                return 'expects a number'
        elif kind == 'bool':
            if not (isinstance(value, bool) or value in (0, 1)
                    or str(value).strip().lower() in ('true', 'false', '0', '1')):
                return 'expects true or false'
        elif kind == 'select':
            allowed = []
            for o in opt.get('options_select') or []:
                allowed.append(o[0] if isinstance(o, (list, tuple)) and o else o)
            allowed = [a for a in allowed if isinstance(a, (str, int, float))]
            if allowed and value not in allowed and str(value) not in map(str, allowed):
                return 'must be one of: %s' % ', '.join(map(str, allowed[:20]))
        if kind == 'select_measurement_channel' and value not in (None, ''):
            # '출력,측정,출력 채널' 세 부분이어야 한다(abstract_base_controller 가 셋째를
            # 출력 채널 id 로 읽는다). 두 부분이면 저장은 되는데 채널이 없어 함수가
            # 켜져도 출력을 못 움직인다(26-11-28 커넥터 실측).
            parts = [p.strip() for p in str(value).split(',')]
            if len(parts) != 3 or not all(parts):
                return ("expects 'output_id,measurement_id,output_channel_id' "
                        "(detail.device fields=[measurements] output_select_value)")
            try:
                from aot.databases.models.output import OutputChannel
                ok = OutputChannel.query.filter_by(
                    unique_id=parts[2], output_id=parts[0]).first() is not None
            except Exception:                               # noqa: BLE001
                ok = True
            if not ok:
                return ("output channel %s is not a channel of output %s "
                        "(detail.device fields=[measurements] output_select_value)"
                        % (parts[2], parts[0]))
        if kind in ('select_measurement', 'select_measurement_channel'):
            # 모듈이 선언한 제약(웹 설정 폼과 같은 함수) — 예: 외기 수집기의
            # "지금 값" 칸에 몇 시간 뒤 예보 입력을 고르면 거부(2026-10-13, E4).
            check = opt.get('constraints_pass')
            if callable(check) and value not in (None, ''):
                try:
                    passed, errors, _ = check(None, value)
                except Exception:                           # noqa: BLE001
                    passed, errors = True, []
                if not passed:
                    return '; '.join(str(e) for e in errors) or 'rejected'
        return None

    #: 정의(custom_options)에 없지만 모듈이 저장값에서 직접 읽는 키 — 모듈이
    #: get_custom_option/set_custom_option 으로 쓰는 상태값. modify_function_options
    #: 는 정의 키와, 저장돼 있는 이 키들만 받는다. 모듈 소스에서 읽는 것을 확인한
    #: 것만 적는다(test_function_option_view 가 소스와 맞춰 본다). 통합환경제어
    #: (env_coordinator)는 없다 — 옛 버전의 target_*·tolerance_*·priority_*·
    #: actuator_N_* 등은 26-09-24 에 모듈 코드를 뒤져 아무도 읽지 않음을 확인했다.
    _STORED_KEYS_READ = {
        'CAMERA_LIBCAMERA': frozenset((
            'still_last_file', 'still_last_ts', 'timer_loop', 'tl_active',
            'tl_capture_number', 'tl_duration_sec', 'tl_end_str', 'tl_last_file',
            'tl_last_ts', 'tl_pause', 'tl_period_sec', 'tl_start_epoch',
            'tl_start_str', 'video_last_file', 'video_last_ts')),
        'REGULATE_PH_EC': frozenset((
            'ml_ec_a', 'ml_ec_b', 'ml_ec_c', 'ml_ec_d', 'ml_ph_lower',
            'ml_ph_raise', 'sec_ec_a', 'sec_ec_b', 'sec_ec_c', 'sec_ec_d',
            'sec_ph_lower', 'sec_ph_raise')),
        'SUM_ACCUMULATE': frozenset(('last_processed_instant', 'last_sum_time')),
        'lorawan_class_scheduler': frozenset((
            'device_slot_map', 'override_until', 'sched_last_transition_ts',
            'sched_state')),
    }

    @classmethod
    def validate_function_options(cls, function_id=None, params=None, **_extra):
        """modify_function_options 의 인자를 **승인·조언 전용 거절보다 먼저**
        검사한다(tool_execution._pre_gate_validation). 문제 없으면 None.

        재측정(26-09-23 lat_24): 조언 전용 모드에서 모델이 없는 옵션 키를 지어내
        보냈고, 서버는 인자를 보기 전에 "쓰기 불가" 로 답해 모델은 키가 틀렸다는
        것을 끝내 몰랐다. 처리기는 키를 검사하지 않고 그대로 저장한다 — 틀린
        키가 조용히 남는 것도 여기서 막는다.

        유효한 키 = 모듈의 옵션 정의 ∪ (저장된 키 중 모듈이 아직 읽는 것 —
        `_STORED_KEYS_READ`). 예전엔 저장된 키를 다 받았는데, 옛 버전이 남긴
        키(통합환경제어의 target_temperature 등)도 받아 저장하고 "성공" 했다 —
        지금 모듈은 그 키를 읽지 않아 아무 효과가 없는 거짓 성공이었다. 그런
        키는 효과가 없다고 말하고 지금 키를 가리켜 거절한다. 정의를 모르는
        종류는 키 검사를 하지 않는다(거짓 거절보다 낫다)."""
        import json as _json
        if not isinstance(params, dict) or not params:
            return {"error": "params must be a non-empty object of {option_id: value}"}
        if not function_id:
            return None
        from aot.databases.models.controller import CustomController
        from aot.databases.models.function import Conditional, Function, Trigger
        from aot.databases.models.pid import PID
        func = None
        for Model in (CustomController, Conditional, PID, Trigger, Function):
            try:
                func = Model.query.filter_by(unique_id=function_id).first()
            except Exception:                               # noqa: BLE001
                func = None
            if func is not None:
                break
        if func is None:
            return {"error": "Function not found: %s" % function_id}
        if not hasattr(type(func), 'custom_options'):
            return {"error": ("This function is a %s; its settings are columns, not "
                              "options, so modify_function_options cannot change "
                              "them.%s" % (type(func).__name__,
                                          " For a sequence's timing use "
                                          "modify_sequence_schedule."
                                          if isinstance(func, Trigger) else ""))}
        if isinstance(func, Conditional):
            problem = cls._column_shadow_problem(Conditional, params)
            if problem:
                return problem
        spec = cls._function_option_spec(func)
        if spec is None:
            return None
        try:
            stored = _json.loads(getattr(func, 'custom_options', None) or '{}')
        except Exception:                                   # noqa: BLE001
            stored = {}
        if not isinstance(stored, dict):
            stored = {}
        # 정의 밖의 저장된 키는 모듈이 저장값에서 직접 읽는다고 확인한 것만
        # 받는다(모듈이 스스로 적는 상태값 등). 표식 id(범위 밴드
        # 'temperature'·접힘 앵커 grp_*_fold)나 옛 버전이 남긴 키는 저장돼
        # 있어도 아무도 읽지 않는다.
        still_read = cls._STORED_KEYS_READ.get(getattr(func, 'device', None) or '', ())
        known = set(spec) | {k for k in stored if k in still_read}
        unknown = sorted(k for k in params if k not in known)
        markers = cls._marker_ids(cls._function_module_info(func))
        stale = [k for k in unknown if k in stored and k not in markers
                 and not cls._is_fold_anchor(k)]
        _, bad = cls._resolved_params(spec, params, stored)
        if not unknown and not bad:
            return None
        parts = []
        if unknown:
            parts.append("unknown option key(s): %s" % ', '.join(unknown))
        if stale:
            parts.append("%s %s left over in this function's saved settings from "
                         "an older version; the current function does not read "
                         "%s, so changing %s would have no effect — use the "
                         "current keys (get_function_detail options[].key)"
                         % (', '.join(stale),
                            'is' if len(stale) == 1 else 'are',
                            'it' if len(stale) == 1 else 'them',
                            'it' if len(stale) == 1 else 'them'))
        if bad:
            parts.append("invalid value(s): %s" % '; '.join(
                '%s %s' % (k, why) for k, why in sorted(bad.items())))
        out = {"error": "; ".join(parts) + ". Nothing was changed.",
               # 이름만, 정렬해서 — 옵션이 수십 개인 함수가 있어 설명을 붙이면
               # 응답이 불어난다. 뜻은 가까운 후보(did_you_mean)로 좁힌다.
               "valid_keys": sorted(known)}
        if unknown:
            import difflib
            near = {k: difflib.get_close_matches(k, sorted(known), n=3, cutoff=0.5)
                    for k in unknown}
            # 범위 이름(temperature 등)이나 그것을 품은 지어낸 키
            # (target_temperature — 벤치마크 lat_24)는 목표값 칸을 찾는 것이다.
            # 그런 칸은 없고, 범위의 양 끝 키를 가리킨다.
            ranges = cls._option_ranges(cls._function_module_info(func))
            ranged = False
            for k in unknown:
                for rid in sorted(ranges, key=len, reverse=True):
                    if rid == k or rid in k.lower():
                        band = ranges[rid]
                        near[k] = [band[x] for x in ('min_key', 'max_key',
                                                      'hard_min_key',
                                                      'hard_max_key')
                                   if band.get(x)]
                        ranged = True
                        break
            near = {k: v for k, v in near.items() if v}
            if near:
                out["did_you_mean"] = near
            if ranged:
                out["error"] += (" There is no single target-value option for a "
                                 "range: set its min/max keys (see "
                                 "get_function_detail ranges and options_note).")
        return out

    # @manual ai/overview#sequences-configuration-edits-need-no-approval
    @classmethod
    def configure_sequence_day(cls, function_id, day, slots, start=None, end=None,
                               period_seconds=None, repeat=False):
        """Set a whole weekday's run plan on a sequence in ONE call.

        Doing this through modify_sequence_step meant one approval per step per
        field — about twenty gated calls to lay out a single evening's watering,
        which is enough friction that a caller gives up and makes a second
        sequence instead (that is exactly what happened on 2026-08-06). Here a
        caller says what a farmer says — "from 21:00, v321 and v322 together for
        40 minutes, then v331 and v332 together for an hour" — and that is one
        approval.

        slots: ordered list of {devices: [name|action_id, ...], minutes|seconds,
        group?}. Devices in the same slot run simultaneously. Any step of the
        sequence not named here is switched OFF for this weekday only; other
        weekdays keep their own plan.
        """
        import json as _json
        from aot.databases.models.function import Actions
        from aot.databases.models.output import Output
        from aot.utils.weekly_schedule import (
            parse_schedule, from_legacy, validate, minutes_to_hhmm, time_to_minutes,
            DAY_NAMES)
        from aot.utils import sequence_schedule
        from aot.controllers.controller_trigger_sequence import SequenceTriggerController

        if not function_id:
            return {"error": "function_id is required"}
        if not isinstance(slots, list) or not slots:
            return {"error": "slots must be a non-empty ordered list, e.g. "
                             "[{'devices': ['v321','v322'], 'minutes': 40}, ...]"}
        try:
            day = int(day)
        except (TypeError, ValueError):
            return {"error": f"day must be 0-6 (0=Mon), got {day!r}"}
        if not 0 <= day <= 6:
            return {"error": f"day must be 0-6 (0=Mon), got {day}"}

        # 이름이 겹치면(다른 종류에도 같은 이름이 있을 수 있다) 고르지
        # 않는다 — Conditional/PID/CustomController까지 함께 보고, 하나로
        # 확정되지 않으면 needs_disambiguation 을 그대로 돌려준다.
        row, kind, _label, err = cls._resolve_function_target(function_id)
        if err:
            return err
        if kind != 'trigger':
            return {"error": f"'{row.name}' is a {kind} function, not a sequence."}
        trig = row
        # 쓰기 시점 그룹 스코프 — 이름으로 찾았어도 찾은 시퀀스로 묻는다.
        from aot.aot_flask.access import write_scope
        write_scope.enforce(trig)
        if trig.trigger_type != 'trigger_sequence':
            return {"error": f"'{trig.name}' is a {trig.trigger_type}, not a sequence."}

        steps = Actions.query.filter(Actions.function_id == trig.unique_id).all()
        if not steps:
            return {"error": f"'{trig.name}' has no steps yet — add devices to it first."}

        out_names = {o.unique_id: o.name for o in Output.query.all()}
        index, catalog = {}, []
        for a in steps:
            try:
                o = _json.loads(a.custom_options) if a.custom_options else {}
            except Exception:
                o = {}
            dev = out_names.get(str(o.get('output') or a.do_unique_id or '').split(',')[0], '')
            label = (o.get('display_name') or '').strip()
            for key in filter(None, (a.unique_id, dev, label)):
                index.setdefault(key.lower(), a.unique_id)
            catalog.append(label and f"{label} ({dev})" or dev)

        resolved, unknown = [], []
        for i, slot in enumerate(slots):
            if not isinstance(slot, dict):
                return {"error": f"slots[{i}] must be an object with 'devices' and a duration"}
            names = slot.get('devices') or slot.get('device')
            names = [names] if isinstance(names, str) else list(names or [])
            if not names:
                return {"error": f"slots[{i}] has no 'devices'"}
            if slot.get('minutes') is not None:
                secs = float(slot['minutes']) * 60
            elif slot.get('seconds') is not None:
                secs = float(slot['seconds'])
            else:
                return {"error": f"slots[{i}] needs 'minutes' (or 'seconds')"}
            if secs <= 0:
                return {"error": f"slots[{i}] duration must be positive"}
            ids = []
            for n in names:
                uid = index.get(str(n).strip().lower())
                (ids.append(uid) if uid else unknown.append(n))
            resolved.append({"ids": ids, "seconds": secs,
                             "group": (slot.get('group') or '').strip()})
        if unknown:
            return {"error": f"Not steps of '{trig.name}': {unknown}",
                    "available_steps": sorted(set(catalog))}

        listed = [uid for s in resolved for uid in s['ids']]
        if len(listed) != len(set(listed)):
            return {"error": "The same step appears in more than one slot."}

        sched = sequence_schedule.load(trig)
        sched['mode'] = 'per_day'
        entry = sched['days'].setdefault(str(day), {})

        # Run order is global (there is no per-weekday order map), so only
        # PERMUTE the order values these steps already hold. Steps that run on
        # other days keep their own values and their position relative to this
        # set, which is what stops one day's layout from scrambling another's.
        opts_of = {}
        for a in steps:
            try:
                opts_of[a.unique_id] = _json.loads(a.custom_options) if a.custom_options else {}
            except Exception:
                opts_of[a.unique_id] = {}
        pool = sorted(opts_of[u].get('gridstack_y', opts_of[u].get('position', 0)) or 0
                      for u in listed)
        by_uid = {a.unique_id: a for a in steps}
        for pos, uid in zip(pool, listed):
            opts_of[uid]['gridstack_y'] = pos
            by_uid[uid].custom_options = _json.dumps(opts_of[uid])

        actions_map, groups_map, durations_map = {}, {}, {}
        for i, s in enumerate(resolved):
            gname = s['group'] or (f"g{i + 1}" if len(s['ids']) > 1 else '')
            for uid in s['ids']:
                actions_map[uid] = True
                groups_map[uid] = gname
                durations_map[uid] = s['seconds']
        for a in steps:
            if a.unique_id not in actions_map:
                actions_map[a.unique_id] = False

        entry['actions'] = actions_map
        entry['groups'] = groups_map
        entry['durations'] = durations_map
        entry['enabled'] = True

        span = sum(s['seconds'] for s in resolved)  # overlap=0 assumed for sizing
        overlap = float(trig.output_duration or 0)
        if overlap and len(resolved) > 1:
            span += overlap * (len(resolved) - 1)

        entry['start'] = str(start) if start else entry.get('start') or '00:00'
        if end:
            entry['end'] = '24:00' if str(end) == '00:00' else str(end)
        else:
            try:
                fin = time_to_minutes(entry['start']) + int((span + 59) // 60)
                entry['end'] = minutes_to_hhmm(min(fin, 1440))
            except ValueError:
                return {"error": f"start must be 'HH:MM', got {entry['start']!r}"}
        entry['period'] = int(period_seconds) if period_seconds else (
            int(span) if not repeat else int(entry.get('period') or span))

        # 저장은 정본 모듈 하나로 — 검증하고, 레거시 창 컬럼도 한 규칙으로 맞춘다.
        # 예전에는 JSON 과 timer_weekday 만 쓰고 시작·종료·주기 거울은 옛 값으로
        # 남겨 두었다.
        errors = sequence_schedule.save(trig, sched)
        if errors:
            db.session.rollback()
            return {"error": "The resulting schedule is not valid", "details": errors}
        db.session.commit()

        try:
            from aot.aot_client import DaemonControl
            DaemonControl().refresh_daemon_trigger_settings(trig.unique_id)
        except Exception as exc:
            logger.warning(f"[configure_sequence_day] daemon refresh failed "
                           f"(saved, applies on next start): {exc}")

        plan = SequenceTriggerController.plan_for_day(trig.unique_id, day)
        return {
            "function_id": trig.unique_id,
            "name": trig.name,
            "status": "configured",
            "plan": plan,
            "note": (f"{DAY_NAMES[day]} only. Steps not listed are off for this weekday; "
                     "other weekdays are untouched. Read 'plan' back to the user — it is "
                     "the actual wall-clock result, not the request."),
        }

    @classmethod
    def _modify_sequence_step_for_day(cls, action, opts, day, enabled=None, group_name=None,
                                      duration_seconds=None, global_only=None):
        """Per-weekday override for one step, stored in the trigger's schedule.

        A sequence is one ordered step list, but weekly_schedule v1 lets each
        weekday override which steps run (`actions`), how they are grouped
        (`groups`) and how long they run (`durations`). That is how one sequence
        covers, say, a Thursday-evening pass and a Friday-dawn pass with
        different valves — no second sequence needed. The maps live on the
        Trigger, not on the step, so this writes there.
        """
        import json as _json
        from aot.databases.models.function import Actions, Trigger
        from aot.utils.weekly_schedule import (
            parse_schedule, from_legacy, validate, day_action_group, DAY_NAMES)
        from aot.utils import sequence_schedule

        blocked = [k for k, v in (global_only or {}).items() if v is not None]
        if blocked:
            return {"error": f"{', '.join(blocked)} cannot be set per weekday — a "
                             "weekday can override which steps run, their group and "
                             "their duration, nothing else. Call again without 'day' "
                             "to change these for every day."}
        if enabled is None and group_name is None and duration_seconds is None:
            return {"error": "With 'day', pass at least one of enabled, group_name, "
                             "duration_seconds."}
        try:
            day = int(day)
        except (TypeError, ValueError):
            return {"error": f"day must be 0-6 (0=Mon), got {day!r}"}
        if not 0 <= day <= 6:
            return {"error": f"day must be 0-6 (0=Mon), got {day}"}

        trig = Trigger.query.filter_by(unique_id=action.function_id).first()
        if not trig:
            return {"error": f"Sequence not found for step {action.unique_id}"}

        sched = sequence_schedule.load(trig)
        sched['mode'] = 'per_day'
        entry = sched['days'].setdefault(str(day), {})
        uid = action.unique_id

        if enabled is not None:
            entry.setdefault('actions', {})[uid] = bool(enabled)
        if group_name is not None:
            # '' is meaningful here: "explicitly ungrouped on this day".
            entry.setdefault('groups', {})[uid] = str(group_name).strip()

        propagated = []
        if duration_seconds is not None:
            try:
                dur = float(duration_seconds)
            except (TypeError, ValueError):
                return {"error": f"duration_seconds must be a number, got {duration_seconds!r}"}
            if dur < 0:
                return {"error": f"duration_seconds cannot be negative, got {dur}"}
            entry.setdefault('durations', {})[uid] = dur
            # Same invariant as the global path: a group runs on one duration,
            # so every member sharing this day's effective group follows.
            eff = day_action_group(sched, day, uid, (opts.get('group_name') or '').strip() or None)
            if eff:
                for sib in Actions.query.filter(
                        Actions.function_id == action.function_id,
                        Actions.unique_id != uid).all():
                    try:
                        sopts = _json.loads(sib.custom_options) if sib.custom_options else {}
                    except Exception:
                        sopts = {}
                    sib_eff = day_action_group(
                        sched, day, sib.unique_id,
                        (sopts.get('group_name') or '').strip() or None)
                    if sib_eff == eff:
                        entry['durations'][sib.unique_id] = dur
                        propagated.append(sib.unique_id)

        errors = sequence_schedule.save(trig, sched)
        if errors:
            db.session.rollback()
            return {"error": "Invalid schedule after the per-day change", "details": errors}
        db.session.commit()

        try:
            from aot.aot_client import DaemonControl
            DaemonControl().refresh_daemon_trigger_settings(trig.unique_id)
        except Exception as exc:
            logger.warning(f"[modify_sequence_step] daemon refresh failed "
                           f"(saved, applies on next start): {exc}")

        result = {
            "action_id": uid,
            "function_id": trig.unique_id,
            "status": "modified",
            "scope": f"{DAY_NAMES[day]} only",
            "day": day,
            "runs_this_day": entry.get('actions', {}).get(uid, opts.get('enabled', True)),
            "group_this_day": entry.get('groups', {}).get(
                uid, (opts.get('group_name') or '').strip() or None) or None,
            "duration_this_day": entry.get('durations', {}).get(uid, opts.get('action_duration')),
            "note": ("This overrides the step's global setting on this weekday only; "
                     "other weekdays are untouched."),
        }
        if propagated:
            result["duration_propagated_to"] = propagated
        return result

    # @manual ai/overview#sequences-configuration-edits-need-no-approval
    @classmethod
    def modify_sequence_step(cls, action_id, group_name=None, duration_seconds=None,
                             mode=None, enabled=None, display_name=None,
                             lead_seconds=None, lag_seconds=None, order=None,
                             day=None):
        """Configure ONE step of a trigger_sequence.

        create_sequence_function only lays down uniform steps (same duration,
        all 'single', never grouped), so without this the AI can build the
        skeleton of a sequence but not the shape a real irrigation run needs —
        valves opening together, different durations per slot, a pump spanning
        the rest. Those live in the step's custom_options, which
        modify_function_options cannot reach (it is Trigger-blind, and steps
        are Actions rows anyway).

        Mirrors the web routes' rules rather than inventing new ones:
        - a device group has ONE common duration, so setting the duration of a
          grouped step propagates to every member (function_sequence_update_
          action_duration);
        - joining an existing group inherits that group's duration;
        - a 'total' step cannot be grouped, and lead/lag apply only to it
          (function_sequence_update_step).
        """
        import json as _json
        from aot.databases.models.function import Actions

        if not action_id:
            return {"error": "action_id is required (from get_function_detail steps[].action_id)"}
        if all(v is None for v in (group_name, duration_seconds, mode, enabled,
                                   display_name, lead_seconds, lag_seconds, order)):
            return {"error": "Nothing to change: pass at least one of group_name, "
                             "duration_seconds, mode, enabled, display_name, "
                             "lead_seconds, lag_seconds, order."}
        if mode is not None and mode not in ('single', 'total'):
            return {"error": f"mode must be 'single' or 'total', got {mode!r}"}

        action = Actions.query.filter_by(unique_id=action_id).first()
        if not action:
            return {"error": f"Step not found: {action_id}"}
        # 쓰기 시점 그룹 스코프 — 단계(자식 행)는 **부모 함수**로 묻는다
        # (write_scope 가 Actions.function_id 를 따라간다).
        from aot.aot_flask.access import write_scope
        write_scope.enforce(action)

        try:
            opts = _json.loads(action.custom_options) if action.custom_options else {}
        except Exception:
            opts = {}

        if day is not None:
            return cls._modify_sequence_step_for_day(
                action, opts, day, enabled=enabled, group_name=group_name,
                duration_seconds=duration_seconds,
                global_only={'mode': mode, 'display_name': display_name,
                             'lead_seconds': lead_seconds, 'lag_seconds': lag_seconds,
                             'order': order})

        effective_mode = mode or opts.get('sequence_mode', 'single')

        def _members_of(name):
            """Sibling steps sharing group `name` (excludes this one)."""
            out = []
            for m in Actions.query.filter(
                    Actions.function_id == action.function_id,
                    Actions.unique_id != action.unique_id).all():
                try:
                    mo = _json.loads(m.custom_options) if m.custom_options else {}
                except Exception:
                    mo = {}
                if (mo.get('group_name') or '').strip() == name:
                    out.append((m, mo))
            return out

        if display_name is not None:
            if str(display_name).strip():
                opts['display_name'] = str(display_name).strip()
            else:
                opts.pop('display_name', None)

        if order is not None:
            # Run order is by gridstack_y (the key the widget's drag-reorder
            # writes, see routes_function.function_save_order) — steps have no
            # separate ordering column. Without this the AI can group and time a
            # sequence but not decide which slot goes first, which for irrigation
            # is half the meaning of "sequence".
            try:
                opts['gridstack_y'] = int(order)
            except (TypeError, ValueError):
                return {"error": f"order must be an integer, got {order!r}"}

        if enabled is not None:
            opts['enabled'] = bool(enabled)

        if mode is not None:
            opts['sequence_mode'] = effective_mode

        inherited = None
        if effective_mode == 'total':
            # Total steps are never grouped; margins are theirs alone.
            opts.pop('group_name', None)
            for key, val in (('total_lead', lead_seconds), ('total_lag', lag_seconds)):
                if val is None:
                    continue
                try:
                    margin = max(0.0, float(val))
                except (TypeError, ValueError):
                    return {"error": f"{key} must be a number of seconds, got {val!r}"}
                if margin:
                    opts[key] = margin
                else:
                    opts.pop(key, None)
        else:
            opts.pop('total_lead', None)
            opts.pop('total_lag', None)
            if group_name is not None:
                name = str(group_name).strip()
                if not name:
                    opts.pop('group_name', None)
                else:
                    opts['group_name'] = name
                    # Joining an existing group inherits its common duration,
                    # unless this call sets one explicitly.
                    if duration_seconds is None:
                        for _m, mo in _members_of(name):
                            if 'action_duration' in mo:
                                opts['action_duration'] = mo['action_duration']
                                inherited = mo['action_duration']
                                break

        propagated = []
        if duration_seconds is not None:
            try:
                dur = float(duration_seconds)
            except (TypeError, ValueError):
                return {"error": f"duration_seconds must be a number, got {duration_seconds!r}"}
            if dur < 0:
                return {"error": f"duration_seconds cannot be negative, got {dur}"}
            opts['action_duration'] = dur
            # One group, one duration — keep the invariant whichever member was edited.
            current_group = (opts.get('group_name') or '').strip()
            if current_group:
                for m, mo in _members_of(current_group):
                    mo['action_duration'] = dur
                    m.custom_options = _json.dumps(mo)
                    propagated.append(m.unique_id)

        action.custom_options = _json.dumps(opts)
        db.session.commit()

        try:
            from aot.aot_client import DaemonControl
            DaemonControl().refresh_daemon_trigger_settings(action.function_id)
        except Exception as exc:
            logger.warning(f"[modify_sequence_step] daemon refresh failed "
                           f"(saved, applies on next start): {exc}")

        result = {
            "action_id": action.unique_id,
            "function_id": action.function_id,
            "status": "modified",
            "mode": opts.get('sequence_mode', 'single'),
            "group": opts.get('group_name'),
            "duration_seconds": opts.get('action_duration'),
            "enabled": opts.get('enabled', True),
            "display_name": opts.get('display_name'),
            "order": opts.get('gridstack_y'),
        }
        if opts.get('sequence_mode') == 'total':
            result["lead_seconds"] = opts.get('total_lead', 0)
            result["lag_seconds"] = opts.get('total_lag', 0)
        if inherited is not None:
            result["note"] = (f"Joined group '{opts.get('group_name')}' and inherited its "
                              f"common duration ({inherited}s).")
        if propagated:
            result["duration_propagated_to"] = propagated
            result["note"] = (f"A group shares one duration, so {len(propagated)} other "
                              f"step(s) in '{opts.get('group_name')}' were set to {opts['action_duration']}s too.")
        return result

    # @manual ai/overview#sequences-configuration-edits-need-no-approval
    @classmethod
    def modify_sequence_schedule(cls, function_id, start=None, end=None,
                                 period_seconds=None, weekdays=None, day=None):
        """Change when a trigger_sequence runs: window, cycle period, weekdays.

        The schedule of record is Trigger.timer_schedule (weekly_schedule v1);
        the legacy timer_* columns are only a fallback the controller uses when
        that JSON is absent, so writing them alone changes nothing for any
        sequence that has one. This edits the JSON and back-syncs the columns,
        exactly as the web form's /function_sequence_update_schedule does.

        Reload goes through refresh_daemon_trigger_settings, which keeps the
        running cycle — deactivate/activate would force every output off and
        restart the cycle from zero, cutting irrigation short mid-run.

        day: 0=Mon..6=Sun. Given, the window/period apply to that weekday only
        (switching the schedule to per_day mode); omitted, they apply to every
        enabled day. weekdays replaces the set of enabled days.
        """
        import json as _json
        from aot.utils.weekly_schedule import (
            parse_schedule, from_legacy, validate, to_legacy, build_warnings,
            get_today_idx)
        from aot.utils import sequence_schedule

        if not function_id:
            return {"error": "function_id is required"}
        if start is None and end is None and period_seconds is None and weekdays is None:
            return {"error": "Nothing to change: pass at least one of "
                             "start, end, period_seconds, weekdays."}

        # 이름이 겹치면(다른 종류에도 같은 이름이 있을 수 있다) 고르지
        # 않는다 — 하나로 확정되지 않으면 needs_disambiguation 을 돌려준다.
        row, kind, _label, err = cls._resolve_function_target(function_id)
        if err:
            return err
        if kind != 'trigger':
            return {"error": f"'{row.name}' is a {kind} function, not a sequence."}
        trig = row
        # 쓰기 시점 그룹 스코프 — 이름으로 찾았어도 찾은 시퀀스로 묻는다.
        from aot.aot_flask.access import write_scope
        write_scope.enforce(trig)
        if trig.trigger_type != 'trigger_sequence':
            return {"error": f"'{trig.name}' is a {trig.trigger_type}, not a sequence."}

        sched = sequence_schedule.load(trig)

        # "00:00" as an end means end-of-day, stored as "24:00" (a literal
        # 00:00 end would fail validation as start >= end).
        if end is not None and str(end).strip() == '00:00':
            end = '24:00'

        if day is not None:
            try:
                day = int(day)
            except (TypeError, ValueError):
                return {"error": f"day must be 0-6 (0=Mon), got {day!r}"}
            if not 0 <= day <= 6:
                return {"error": f"day must be 0-6 (0=Mon), got {day}"}
            sched['mode'] = 'per_day'
            targets = [str(day)]
        else:
            targets = [k for k in (str(i) for i in range(7))
                       if sched['days'].get(k, {}).get('enabled', True)] or \
                      [str(i) for i in range(7)]

        for key in targets:
            entry = sched['days'].setdefault(key, {})
            if start is not None:
                entry['start'] = str(start)
            if end is not None:
                entry['end'] = str(end)
            if period_seconds is not None:
                entry['period'] = int(float(period_seconds))
        if day is None:
            shared = sched.setdefault('shared', {})
            if start is not None:
                shared['start'] = str(start)
            if end is not None:
                shared['end'] = str(end)
            if period_seconds is not None:
                shared['period'] = int(float(period_seconds))

        if weekdays is not None:
            if isinstance(weekdays, str):
                weekdays = [t.strip() for t in weekdays.split(',') if t.strip()]
            try:
                wanted = {int(w) for w in weekdays}
            except (TypeError, ValueError):
                return {"error": f"weekdays must be numbers 0-6 (0=Mon), got {weekdays!r}"}
            if not wanted or any(not 0 <= w <= 6 for w in wanted):
                return {"error": f"weekdays must be numbers 0-6 (0=Mon), got {weekdays!r}"}
            for i in range(7):
                sched['days'].setdefault(str(i), {})['enabled'] = (i in wanted)

        # 저장은 정본 모듈 하나로. 예전에는 여기서만 per_day 의 레거시 주기를
        # "오늘 요일" 로 덮어써, 같은 컬럼이 저장 경로마다 다른 뜻이 됐다. 오늘의
        # 주기는 이제 읽을 때 JSON 에서 계산한다(sequence_schedule.today_period).
        errors = sequence_schedule.save(trig, sched)
        if errors:
            db.session.rollback()
            return {"error": "Invalid schedule", "details": errors}

        db.session.commit()

        try:
            from aot.aot_client import DaemonControl
            DaemonControl().refresh_daemon_trigger_settings(trig.unique_id)
        except Exception as exc:
            logger.warning(f"[modify_sequence_schedule] daemon refresh failed "
                           f"(saved, applies on next start): {exc}")

        # Report the days actually edited, not the legacy columns: to_legacy()
        # summarises the whole week from the FIRST ENABLED day, so after a
        # day-scoped edit those columns describe some other day. Relaying them
        # as "the new window" would tell the user the wrong time.
        day_names = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']
        applied = []
        for key in targets:
            entry = sched['days'].get(key, {})
            applied.append({
                "day": int(key),
                "day_name": day_names[int(key)],
                "start": entry.get('start'),
                "end": entry.get('end'),
                "period_seconds": entry.get('period'),
                "runs_on_this_day": bool(entry.get('enabled', True)),
            })

        return {
            "function_id": trig.unique_id,
            "name": trig.name,
            "status": "modified",
            "mode": sched.get('mode'),
            "applied": applied,
            "enabled_weekdays": [
                {"day": i, "day_name": day_names[i]}
                for i in range(7)
                if sched['days'].get(str(i), {}).get('enabled', True)
            ],
            "warnings": build_warnings(sched),
            "note": ("'applied' lists only the weekdays this call changed. Other "
                     "weekdays keep their own window/period — check 'schedule' in "
                     "get_function_detail before telling the user the sequence "
                     "runs at one time every day."),
        }

    # @manual ai/overview#sequences-configuration-edits-need-no-approval
    @classmethod
    def create_sequence_function(cls, name=None, device_ids=None, state='on',
                                 step_duration=0, pause_seconds=0, **extra):
        """Create a trigger_sequence AND fill its steps — one ordered output action per
        device — so it is actually configured, not an empty shell. This is what "밸브
        순차 제어 시퀀스" means: create the trigger, add an output_on_off action for each
        valve in order. Always created deactivated — this tool is config_only (no human
        approval gate) precisely because activation is a separate, approval-gated step
        (activate_function). Do not add an 'activate' bypass here again: a config_only
        tool that can also flip is_activated would let real device control turn on
        without any approval.

        device_ids: ordered list of Output unique_ids (the valves).
        state: 'on'/'off' applied to every step. step_duration: seconds each step runs
        (0 = until the next step). pause_seconds: delay between steps.
        Returns {function_id, steps:[names], step_count, activated}."""
        import json as _json
        from aot.aot_flask.utils.utils_function import function_add
        from aot.databases.models import Output
        from aot.databases.models.function import Actions, Trigger
        try:
            from aot.databases.models import OutputChannel
        except Exception:
            OutputChannel = None

        if not device_ids or not isinstance(device_ids, (list, tuple)):
            return {"error": "device_ids (ordered list of Output ids) is required"}

        # 쓰기 시점 그룹 스코프 — 이 시퀀스가 움직일 장치 전부를 **만들기 전에**
        # 묻는다(만든 뒤에 거부하면 빈 시퀀스가 남는다).
        from aot.aot_flask.access import write_scope
        for _did in device_ids:
            _row = Output.query.filter_by(unique_id=_did).first() \
                if isinstance(_did, str) else None
            if _row is not None:
                write_scope.enforce(_row)

        # A step drives one channel. This tool takes no channel, so an output
        # with several channels cannot be given a step without guessing one —
        # refuse before anything is created (no half-built sequence to approve)
        # and name the channels, like operate_device's 'ambiguous' refusal.
        if OutputChannel is not None:
            for _did in device_ids:
                _chs = OutputChannel.query.filter_by(output_id=_did).order_by(
                    OutputChannel.channel).all() if isinstance(_did, str) else []
                if len(_chs) > 1:
                    _o = Output.query.filter_by(unique_id=_did).first()
                    _listed = ", ".join(
                        f"CH{c.channel}" + (f" '{c.name}'" if getattr(c, 'name', '') else '')
                        for c in _chs)
                    return {"error": (
                                f"Output '{_o.name if _o else _did}' has {len(_chs)} "
                                f"channels ({_listed}); a sequence step needs one channel "
                                f"and this tool cannot choose it. Add that step in the "
                                f"Function page's sequence editor. Nothing was created."),
                            "reason_code": "ambiguous"}

        # 1. Create the trigger_sequence. function_add does NOT activate (activation is
        #    a separate step), so actions can be added while it is deactivated.
        form = cls._FakeForm(function_type='trigger_sequence')
        try:
            ret = function_add(form)
        except Exception as e:
            logger.error(f"[create_sequence] function_add raised: {e}")
            return {"error": str(e)}
        messages = ret[0] if isinstance(ret, (list, tuple)) else {}
        new_id = ret[-1] if isinstance(ret, (list, tuple)) else None
        if messages.get("error"):
            return {"error": "; ".join(messages["error"])}
        if not new_id:
            return {"error": "Sequence function created but id not returned"}

        trig = Trigger.query.filter_by(unique_id=new_id).first()
        if name and trig:
            trig.name = name

        # 2. One ordered output_on_off action per device (position sets run order).
        _off = str(state).lower() in ('off', 'false', '0', 'close', 'stop')
        st = 'off' if _off else 'on'
        steps = []
        for i, did in enumerate(device_ids):
            o = Output.query.filter_by(unique_id=did).first()
            if not o:
                continue
            chid = ''
            if OutputChannel is not None:
                # At most one row here (several were refused above).
                ch = OutputChannel.query.filter_by(output_id=did).first()
                chid = ch.unique_id if ch else ''
            co = {
                "output": f"{did},{chid}",
                "state": st,
                "duration": 0.0,
                "action_duration": float(step_duration or 0),
                "sequence_mode": "single",
                "position": i,
            }
            act = Actions(
                function_id=new_id, function_type='trigger',
                action_type='output_on_off', custom_options=_json.dumps(co),
                pause_duration=float(pause_seconds or 0),
            )
            if hasattr(act, 'save'):
                act.save()
            else:
                db.session.add(act)
            steps.append(o.name)
        db.session.commit()

        if not steps:
            return {"error": "None of the given device_ids resolved to Outputs; "
                             "no steps added.", "function_id": new_id}

        # Always created deactivated — this is a config_only (unapproved) tool, so it
        # must never be the thing that turns on real device control. Activation is a
        # separate, approval-gated step via activate_function.
        result = {
            "function_id": new_id, "function_type": "trigger_sequence",
            "name": (trig.name if trig else name), "status": "created",
            "steps": steps, "step_count": len(steps), "activated": False,
            "note": "Created deactivated — activate with activate_function (requires approval).",
        }
        if extra:
            result["ignored_args"] = list(extra.keys())
        return result

    @classmethod
    def delete_function(cls, function_id=None, **extra):
        """Delete a Function/Controller by unique_id (completes function CRUD)."""
        from aot.aot_flask.utils.utils_misc import determine_controller_type
        if not function_id:
            return {"error": "function_id is required"}

        # function_del() only deletes rows from the plain `Function` table
        # (function_actions type). Conditional/PID/Trigger/CustomController live in
        # their own tables, so calling function_del() on those unique_ids silently
        # no-ops (no matching row to delete) while this tool still reported
        # "status": "deleted" — a false-positive delete. Dispatch by actual
        # controller_type, same as the web route (routes_function.py) and
        # function_duplicate() already do.
        controller_type = determine_controller_type(function_id)
        if not controller_type or controller_type == 'Input':
            return {"error": f"No function/controller found with id '{function_id}'"}
        # 쓰기 시점 그룹 스코프 — 지울 함수로 묻는다.
        from aot.aot_flask.access import write_scope
        write_scope.enforce(function_id)

        # 켜진 채 지우면 데몬에서 먼저 끈다. 웹 삭제 함수들의 "켜져 있으면 끄기"는
        # 로그인 사용자 권한을 묻는 웹 경로라 MCP 호출에서는 조용히 막히고, 행만
        # 지워져 데몬 컨트롤러가 고아로 계속 돌았다(26-11-28 맥미니 실측).
        stop_warning = None
        if cls._is_activated_row(function_id):
            stopped = cls._set_function_activation(function_id, activate=False)
            if stopped.get("error"):
                return {"error": "Could not stop it before deleting: %s. Nothing was "
                                 "deleted." % stopped["error"]}
            stop_warning = stopped.get("daemon_warning")

        try:
            if controller_type == "Conditional":
                from aot.aot_flask.utils.utils_conditional import conditional_del
                messages = conditional_del(function_id)
            elif controller_type == "PID":
                from aot.aot_flask.utils.utils_pid import pid_del
                messages = pid_del(function_id)
            elif controller_type == "Trigger":
                from aot.aot_flask.utils.utils_trigger import trigger_del
                messages = trigger_del(function_id)
            elif controller_type == "Function_Custom":
                from aot.aot_flask.utils.utils_controller import controller_del
                messages = controller_del(function_id)
            else:  # "Function"
                from aot.aot_flask.utils.utils_function import function_del
                messages = function_del(function_id)
        except Exception as e:
            logger.error(f"[delete_function] delete raised: {e}")
            return {"error": str(e)}
        if isinstance(messages, dict) and messages.get("error"):
            return {"error": "; ".join(messages["error"])}
        out = {"function_id": function_id, "status": "deleted"}
        if stop_warning:
            out["daemon_warning"] = stop_warning
        return out

    @staticmethod
    def _is_activated_row(function_id):
        from aot.databases.models.controller import CustomController
        from aot.databases.models.function import Conditional, Trigger
        from aot.databases.models.pid import PID
        for Model in (Conditional, PID, Trigger, CustomController):
            row = Model.query.filter_by(unique_id=function_id).first()
            if row is not None:
                return bool(getattr(row, 'is_activated', False))
        return False

