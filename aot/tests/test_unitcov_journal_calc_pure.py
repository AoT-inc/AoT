# coding=utf-8
"""`aot/aot_flask/geo/plot_journal/calc.py` — 일지의 순수 판정 함수.

목표 편차·계량기 사용량·노트 묶기·빈 구간 접기·단계 찾기는 문서에 숫자를 쓰는 자리다. 이 함수들의 원칙은
"근거 없이 숫자를 지어내지 않는다" 이고, 시험은 그 원칙이 지켜지는지 본다. DB·Influx 는 쓰지 않는다.
"""
import datetime

import pytest

from aot.aot_flask.geo.plot_journal import calc as C


class TestDeltaFor:
    @pytest.mark.parametrize('target,args,expected', [
        ({'value': 25.0}, (27.346,), (2.35, None)),
        ({'value': '25'}, (24,), (-1.0, None)),
        ({'value': 25.0, 'source': 'method'}, (27,), (None, 'method')),
        ({'value': None, 'method_uuid': 'm'}, (27,), (None, 'method')),
        ({'value': None}, (27,), (None, 'no-target')),
        ({'value': 25.0, 'observable': False}, (27,), (None, 'unobservable')),
        ({'value': 25.0, 'shape': 'daily'}, (27,), (None, 'daily-shape')),
        ({'value': 25.0}, (None,), (None, 'no-reading')),
        ({'value': 'abc'}, (27,), (None, 'no-reading')),
    ])
    def test_whole_day_targets(self, target, args, expected):
        assert C.delta_for(target, *args) == expected

    def test_day_and_night_targets_use_their_own_phase_average(self):
        night = {'value': 12.0, 'when': 'night'}
        day = {'value': 25.0, 'when': 'day'}
        assert C.delta_for(night, 35.6, avg_day=35.6, avg_night=13.0) == (1.0, None)
        assert C.delta_for(day, 20.0, avg_day=26.5, avg_night=13.0) == (1.5, None)

    def test_phase_target_without_phase_average_is_not_compared_to_daily_mean(self):
        assert C.delta_for({'value': 12.0, 'when': 'night'}, 35.6) == (None, 'when')
        assert C.delta_for({'value': 12.0, 'when': 'night'}, 35.6, avg_night='x') == (None, 'no-reading')

    def test_daily_shape_is_checked_after_phase(self):
        t = {'value': 17.0, 'shape': 'daily', 'when': 'day'}
        assert C.delta_for(t, 20, avg_day=18.0) == (1.0, None)


class TestMeterUsage:
    def test_only_cumulative_meters_are_selected(self):
        series = [{'measurement': 'Volume '}, {'measurement': 'flow_rate'}, {'measurement': None}, {}]
        assert C.cumulative_meter_series(series) == [{'measurement': 'Volume '}]
        assert C.cumulative_meter_series(None) == []

    def test_usage_is_max_minus_min_and_resets_are_not_invented(self):
        d1, d2, d3, d4 = (datetime.date(2026, 12, d) for d in (1, 2, 3, 4))
        stat = {'unit': 'l', 'by_bucket': {
            d1: {'min': 100.0, 'max': 152.3456},
            d2: {'min': 152.3, 'max': 152.3},
            d3: {'min': 160.0, 'max': 5.0},          # 계량기 교체
            d4: {'min': None, 'max': 9.0}}}
        assert C.usage_from_stats(stat) == {
            d1: {'amount': 52.346, 'unit': 'l'}, d2: {'amount': 0.0, 'unit': 'l'}, d3: None, d4: None}
        assert C.usage_from_stats({}) == {}


class TestNotesByBucket:
    LABELS_DAY = [datetime.date(2026, 12, d) for d in (14, 15, 16)]

    def test_local_date_of_note_time_decides_the_bucket(self):
        notes = [{'time': '2026-12-15T00:30:00+09:00', 'id': 1},
                 {'time': '2026-12-15T23:59:59+09:00', 'id': 2},
                 {'time': '2026-12-20T09:00:00+09:00', 'id': 3},     # 범위 밖
                 {'time': None, 'id': 4}, {'time': 'yesterday', 'id': 5}, {'id': 6}]
        out = C.notes_by_bucket(notes, self.LABELS_DAY, 'Asia/Seoul')
        assert [n['id'] for n in out[datetime.date(2026, 12, 15)]] == [1, 2]
        assert out[datetime.date(2026, 12, 14)] == [] and out[datetime.date(2026, 12, 16)] == []

    def test_week_buckets_start_on_monday(self):
        monday = datetime.date(2026, 12, 14)
        out = C.notes_by_bucket([{'time': '2026-12-20T10:00:00+09:00'}], [monday], 'Asia/Seoul',
                                granularity='week')
        assert len(out[monday]) == 1

    def test_month_buckets(self):
        first = datetime.date(2026, 12, 1)
        out = C.notes_by_bucket([{'time': '2026-12-31T10:00:00'}], [first], None, granularity='month')
        assert len(out[first]) == 1


class TestCollapseEdgeGaps:
    def _b(self, key, empty, label=None):
        return {'key': key, 'date_label': label or key, 'empty': empty, 'env': ['x'] if not empty else []}

    def test_leading_and_trailing_gaps_fold_but_middle_gap_stays(self):
        rows = [self._b('2026-11-02', True), self._b('2026-11-09', True),
                self._b('2026-11-16', False), self._b('2026-11-23', True), self._b('2026-11-30', False),
                self._b('2026-12-07', True, '2026-12-07 ~ 2026-12-13')]
        out = C.collapse_edge_gaps(rows)
        assert [b['key'] for b in out] == ['2026-11-02', '2026-11-16', '2026-11-23', '2026-11-30',
                                           '2026-12-07']
        assert out[0]['gap_count'] == 2 and out[0]['date_label'] == '2026-11-02 ~ 2026-11-09'
        assert 'gap_count' not in out[2]                        # 가운데 빈 구간은 사실 그대로
        assert out[-1]['gap_count'] == 1 and out[-1]['date_label'] == '2026-12-07 ~ 2026-12-13'

    def test_all_empty_is_one_row(self):
        out = C.collapse_edge_gaps([self._b('a', True), self._b('b', True)])
        assert len(out) == 1 and out[0]['gap_count'] == 2 and out[0]['empty'] is True

    def test_nothing(self):
        assert C.collapse_edge_gaps(None) == []


class TestStageAndOutputs:
    STAGES = [{'name': 'nursery', 'starts_on': '2026-11-01', 'ends_on': '2026-11-30'},
              {'name': 'vegetative', 'starts_on': '2026-12-01', 'ends_on': None},
              {'name': 'broken', 'starts_on': 'soon'}]

    @pytest.mark.parametrize('day,name', [
        (datetime.date(2026, 10, 31), None), (datetime.date(2026, 11, 1), 'nursery'),
        (datetime.date(2026, 11, 30), 'nursery'), (datetime.date(2026, 12, 1), 'vegetative'),
        (datetime.date(2027, 6, 1), 'vegetative')])
    def test_stage_at(self, day, name):
        st = C.stage_at(self.STAGES, day)
        assert (st or {}).get('name') == name
        assert C.stage_at([], day) is None

    def test_outputs_without_water_excludes_supply_parts(self):
        rows = [{'output_id': 'v1', 'water': {'mm': 3}}, {'output_id': 'v2', 'water': None},
                {'output_id': 'pump', 'water': None}, {'name': 'fan'}]
        assert C.outputs_without_water(rows, supply_outputs=['pump']) == {'v2', 'fan'}
