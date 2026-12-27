"""Shaping of AI plot responses: plant count, plant size, detail trimming (mixed into SpaceToolsMixin)."""
import logging

logger = logging.getLogger(__name__)


class PlotPlantFactsMixin:

    _AUTO_COUNT_BASIS = {
        'auto_program_width': (
            "ASSUMED: no plant spacing is saved on this plot, so plants were spaced "
            "at the mature width from the programme (the map draws the same). "),
        'auto_form_default': (
            "ASSUMED: no plant spacing is saved on this plot and the programme has "
            "no plant width, so plants were spaced at a generic width for this kind "
            "of plant (the map draws the same). "),
    }
    _AUTO_COUNT_ASK = (
        "total_plants is NOT a recorded or counted number. Do not state it as how "
        "many plants are growing: call it a rough estimate, say the spacing was "
        "assumed, and ask the grower for the real plant spacing (and bed layout) "
        "or their own count.")

    @classmethod
    def _plant_facts(cls, row, d, programs):
        """지도 3D 와 같은 계산의 포기 수·크기. 실패해도 구획 응답은 나간다."""
        try:
            from aot.space import plot_visual
            return plot_visual.facts_for(
                row, d, programs.get(getattr(row, 'program_uuid', None)))
        except Exception:                                   # noqa: BLE001
            logger.warning('plot facts failed for %s', d.get('unique_id'),
                           exc_info=True)
            return None

    @classmethod
    def _attach_plant_counts(cls, items, stash, programs):
        """목록 한 쪽에 구획별 포기 수만 얹는다. 키가 곧 근거다:
        `plants` = 저장된 배치로 센 값, `plants_est` = 가정한 간격으로 센 값."""
        estimated = False
        for item in items:
            got = stash.get(item.get('unique_id')) if isinstance(item, dict) else None
            facts = cls._plant_facts(got[0], got[1], programs) if got else None
            cap = (facts or {}).get('capacity')
            if not cap:
                continue
            saved = cap['count_basis'] == 'saved_layout'
            item['plants' if saved else 'plants_est'] = cap['total_plants']
            estimated = estimated or not saved
        return estimated

    _LIST_PLANTS_EST_NOTE = (
        "'plants' = counted from the plot's saved spacing. 'plants_est' = spacing "
        "was ASSUMED: give it only as a rough estimate, also inside a total. Rows "
        "with neither have no count; say so when you add them up.")

    _PLANT_SIZE_NOTE = (
        "'plant_size' is estimated from the stage and date, not measured. "
        "basis 'program' = sizes entered in the programme; 'form_default' = a "
        "generic size for this kind of plant, used for drawing — say so and "
        "do not give it as this crop's size.")

    @classmethod
    def _with_plant_facts(cls, row, d, programs, cap):
        """Puts `plant_size` on `d` and returns the capacity estimate to use."""
        facts = cls._plant_facts(row, d, programs)
        if not facts:
            return cap
        # 호출자가 준 간격·저장된 배치가 이긴다. 둘 다 없을 때만 지도가 그리는 자동 배치.
        if not cap and facts['capacity']:
            cap = dict(facts['capacity'])
            if cap['count_basis'] != 'saved_layout':
                cap['basis'] = cls._AUTO_COUNT_BASIS[cap['count_basis']] + cap['basis']
                cap['ask_user'] = cls._AUTO_COUNT_ASK
        if facts['size']:
            d['plant_size'] = facts['size']
        return cap

    @classmethod
    def _thin_plot_detail(cls, brief):
        """get_plot 응답에서 반복되는 큰 열 둘을 줄인다. 제자리에서 고친다.

        벤치 실측(2026-09-29, get_plot 단건, 6단계 프로그램): `stage_schedule`
        이 최대 4,946자 — 단계마다 `guidance` 문장(현재 단계 것은 이미
        `stage.guidance` 에 있다)과 목표 4개짜리 `targets` 배열(현재 단계
        것은 이미 `stage.targets` 에 있다)을 **6단계 전부** 실은 탓이다.
        날짜·상태(`starts_on`/`ends_on`/`state`)는 그대로 둔다 — 프로그램
        조회 도구(`get_program`/`list_programs`)는 운영 키의 도구 묶음
        밖(설정 전용)이라, 여기서마저 빼면 그 키로는 전체 일정을 **어디서도
        다시 볼 수 없다**(2026-09-29 리뷰: 처음엔 개수만 남기려 했다가,
        `get_program` 을 가리키는 문구가 운영 도구 응답에 설정 전용 도구를
        가리켜서는 안 된다는 검사에 걸려 되돌렸다 — 되찾을 데가 없는 값은
        가볍게라도 남겨야 한다). `timeline.stages`(1,071자, 6단계의 시작일·
        진행률)는 `stage_schedule` 의 날짜와 겹치므로 그대로 뺀다 —
        get_control_state 의 구획 요약과 같은 규칙(`_plot_ctl_brief`).

        뺀 것은 **뺐다는 사실**을 응답에 남긴다 — 없는 값처럼 보이면 안 된다.
        """
        if not isinstance(brief, dict):
            return brief
        sched = brief.get('stage_schedule')
        if isinstance(sched, list) and sched:
            brief['stage_schedule'] = [
                {k: v for k, v in st.items() if k not in ('guidance', 'targets')}
                for st in sched if isinstance(st, dict)]
            brief['stage_schedule_note'] = (
                "Per-stage guidance text and target values are not repeated "
                "here (only dates/state) — 'stage.guidance'/'stage.targets' "
                "already carry the CURRENT stage's in full.")
        tl = brief.get('timeline')
        if isinstance(tl, dict) and 'stages' in tl:
            brief['timeline'] = {k: v for k, v in tl.items() if k != 'stages'}
            brief['timeline_note'] = (
                "'timeline' here is summary scalars only (today_pct, "
                "elapsed_days, total_days...) — the full per-stage start "
                "dates are in 'stage_schedule' and current position in "
                "'stage.index'/'stage.total'; a stage-by-stage percentage "
                "breakdown is not repeated a third time.")
        return brief
