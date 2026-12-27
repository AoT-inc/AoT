# coding=utf-8
"""`aot/aot_flask/geo/irrigation_status.py` — 마지막 관수 판정의 방어 경로.

원칙: 무엇이 관수인지 아는 근거(시설 관수 피팅·프로그램의 관수 함수)가 없으면 아무 말도 하지 않고(None), 근거는 있는데 기록이
없으면 '기록 없음' 을 따로 말한다. 조회가 실패해도 화면이 깨지지 않는다. DB 대신 조회 경계를 대체한다.
"""
from types import SimpleNamespace

import pytest

from aot.aot_flask.geo import irrigation_status as I
from aot.databases import models
from aot.space import device_binding, irrigation_nozzles, plot_context
from aot.utils import runtime


class _Query:
    def __init__(self, rows=None, error=None):
        self.rows, self.error = rows or [], error

    def filter_by(self, **kw):
        return self

    def filter(self, *a):
        return self

    def first(self):
        if self.error:
            raise self.error
        return self.rows[0] if self.rows else None

    def all(self):
        if self.error:
            raise self.error
        return list(self.rows)


def _model(rows=None, error=None):
    return SimpleNamespace(query=_Query(rows, error), function_id=SimpleNamespace(in_=lambda v: list(v)))


class TestOutputsFromFacility:
    def test_no_facility_id_is_empty(self):
        assert I._outputs_from_facility(None) == set()

    def test_lookup_failure_is_empty(self, monkeypatch):
        monkeypatch.setattr(models, 'GeoFacility', _model(error=RuntimeError('db')))
        assert I._outputs_from_facility('F') == set()

    def test_only_irrigation_fittings_with_an_actuator_count(self, monkeypatch):
        monkeypatch.setattr(models, 'GeoFacility', _model([SimpleNamespace()]))
        fittings = [{'kind': 'irrigation_valve', 'actuator_id': 'o1'},
                    {'kind': 'irrigation_layer', 'actuator_id': 'o2'},
                    {'kind': 'irrigation_valve', 'actuator_id': None},
                    {'kind': 'fan', 'actuator_id': 'o3'},
                    'not-a-dict', None]
        monkeypatch.setattr(device_binding, 'resolved_refs', lambda fac: (fittings, None))
        assert I._outputs_from_facility('F') == {'o1', 'o2'}


class TestOutputsFromPlotProgram:
    def _stage(self, monkeypatch, st):
        monkeypatch.setattr(plot_context, 'stage_of', lambda plot: st)

    def test_no_plot(self):
        assert I._outputs_from_plot_program(None) == set()

    @pytest.mark.parametrize('st', [None, {}, {'state': 'idle'}, {'state': 'done', 'resources': []}])
    def test_only_a_running_stage_counts(self, monkeypatch, st):
        self._stage(monkeypatch, st)
        assert I._outputs_from_plot_program(object()) == set()

    def test_no_irrigation_function_found_is_empty(self, monkeypatch):
        self._stage(monkeypatch, {'state': 'running', 'resources': [
            {'role': 'light', 'found': True, 'functions': [{'id': 'f1'}]},
            {'role': 'irrigation', 'found': False, 'functions': [{'id': 'f2'}]},
            {'role': 'irrigation', 'found': True, 'functions': [{'id': None}]}]})
        assert I._outputs_from_plot_program(object()) == set()

    def test_action_targets_strip_channel_and_blank_refs(self, monkeypatch):
        self._stage(monkeypatch, {'state': 'running', 'resources': [
            {'role': 'irrigation', 'found': True, 'functions': [{'id': 'f1'}, {'id': 'f2'}]}]})
        rows = [SimpleNamespace(do_unique_id='o1,3'), SimpleNamespace(do_unique_id=' o2 '),
                SimpleNamespace(do_unique_id=''), SimpleNamespace(do_unique_id=None)]
        monkeypatch.setattr(models, 'Actions', _model(rows))
        assert I._outputs_from_plot_program(object()) == {'o1', 'o2'}

    def test_action_query_failure_is_empty(self, monkeypatch):
        self._stage(monkeypatch, {'state': 'running', 'resources': [
            {'role': 'irrigation', 'found': True, 'functions': [{'id': 'f1'}]}]})
        monkeypatch.setattr(models, 'Actions', _model(error=RuntimeError('db')))
        assert I._outputs_from_plot_program(object()) == set()


class TestLastRun:
    def test_returns_start_and_duration(self, monkeypatch):
        monkeypatch.setattr(runtime, 'get_started_at', lambda oid, ch, lookback_days: 1000.0)
        monkeypatch.setattr(runtime, 'get_last_duration', lambda oid, ch, lookback_days: 90)
        assert I._last_run('o') == (1000.0, 90)

    def test_failure_means_unknown_not_crash(self, monkeypatch):
        monkeypatch.setattr(runtime, 'get_started_at', lambda *a, **k: (_ for _ in ()).throw(OSError('influx')))
        assert I._last_run('o') == (None, None)


class TestLastIrrigation:
    NOW = 1_800_000_000.0

    @pytest.fixture(autouse=True)
    def _clock(self, monkeypatch):
        import time
        monkeypatch.setattr(time, 'time', lambda: self.NOW)

    def _wire(self, monkeypatch, facility=(), program=(), runs=None, output_name='밸브1', wetting=False,
              output_error=None, nozzle_error=None, fac_row=True):
        monkeypatch.setattr(I, '_outputs_from_facility', lambda f: set(facility))
        monkeypatch.setattr(I, '_outputs_from_plot_program', lambda p: set(program))
        monkeypatch.setattr(I, '_last_run', lambda oid: (runs or {}).get(oid, (None, None)))
        out_row = SimpleNamespace(name=output_name) if output_name else None
        monkeypatch.setattr(models, 'Output', _model([out_row] if out_row else [], output_error))
        monkeypatch.setattr(models, 'GeoFacility', _model([SimpleNamespace()] if fac_row else []))
        monkeypatch.setattr(device_binding, 'resolved_refs', lambda fac: ([], None))

        def nozzles(refs):
            if nozzle_error:
                raise nozzle_error
            return {'o1': {'wetting': wetting}}
        monkeypatch.setattr(irrigation_nozzles, 'nozzles_by_actuator', nozzles)

    def test_no_basis_says_nothing(self, monkeypatch):
        self._wire(monkeypatch)
        assert I.last_irrigation('F', object()) is None

    def test_basis_without_records_reports_no_record_with_its_source(self, monkeypatch):
        self._wire(monkeypatch, program=['o9'])
        assert I.last_irrigation(None, object()) == {'at': None, 'hours_ago': None, 'duration_s': None,
                                                     'device': None, 'source': 'program'}

    def test_latest_run_wins_and_hours_ago_is_exact(self, monkeypatch):
        at_new = self.NOW - 5400          # 1.5 시간 전
        self._wire(monkeypatch, facility=['o1'], program=['o2'],
                   runs={'o1': (self.NOW - 7200, 60), 'o2': (at_new, 120.7)})
        got = I.last_irrigation('F', object())
        assert got['at'] == at_new and got['hours_ago'] == 1.5 and got['duration_s'] == 120
        assert got['source'] == 'program' and got['device'] == '밸브1' and 'output_uuid' not in got

    def test_facility_source_wins_when_both_claim_the_same_output(self, monkeypatch):
        self._wire(monkeypatch, facility=['o1'], program=['o1'], runs={'o1': (self.NOW - 3600, None)})
        got = I.last_irrigation('F', object())
        assert got['source'] == 'facility' and got['duration_s'] is None and got['hours_ago'] == 1.0

    def test_output_name_lookup_failure_leaves_device_none(self, monkeypatch):
        self._wire(monkeypatch, facility=['o1'], runs={'o1': (self.NOW - 60, 5)}, output_error=RuntimeError('db'))
        assert I.last_irrigation('F')['device'] is None

    def test_missing_output_row_leaves_device_none(self, monkeypatch):
        self._wire(monkeypatch, facility=['o1'], runs={'o1': (self.NOW - 60, 5)}, output_name=None)
        assert I.last_irrigation('F')['device'] is None

    def test_wetting_nozzles_mark_the_run_as_humidifying(self, monkeypatch):
        self._wire(monkeypatch, facility=['o1'], runs={'o1': (self.NOW - 60, 5)}, wetting=True)
        assert I.last_irrigation('F')['wetting'] is True

    def test_nozzle_failure_defaults_to_not_wetting(self, monkeypatch):
        self._wire(monkeypatch, facility=['o1'], runs={'o1': (self.NOW - 60, 5)},
                   nozzle_error=RuntimeError('x'))
        assert I.last_irrigation('F')['wetting'] is False

    def test_plot_only_has_no_facility_to_judge_wetting(self, monkeypatch):
        self._wire(monkeypatch, program=['o1'], runs={'o1': (self.NOW - 60, 5)}, wetting=True)
        assert I.last_irrigation(None, object())['wetting'] is False
