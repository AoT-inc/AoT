# coding=utf-8
"""`aot/twin/node.py` — 트윈 노드의 큐·격리 규칙(원칙 1: 어떤 실패도 노드 밖으로 번지지 않는다).

서버 하나가 안 닿거나 작업 하나가 터져도 다른 서버·대상은 돌아야 하고, 실패는 보고에 남아야 한다. 출처·싱크는
가짜, 시계는 주입한다. 모델 실행은 `engine.run_target` 을 바꿔 끼워 결과 모양만 본다.
"""
from types import SimpleNamespace

import pytest

from aot.twin import node as N
from aot.twin.settings import NodeSettings, SettingsError
from aot.twin.types import Status, TargetKind, TargetSpec

CLOCK = 1_800_000_000.0


class FakeSource:
    def __init__(self, server_id, targets, alive=True, boom=None):
        self.server_id, self.targets, self.alive, self.boom = server_id, targets, alive, boom

    def ping(self):
        if self.boom:
            raise self.boom
        return self.alive

    def list_targets(self):
        return list(self.targets)


class FakeSink:
    def __init__(self, rejected=0, error=None):
        self.writes = []
        self.rejected, self.error = rejected, error

    def write(self, pts):
        self.writes.append(list(pts))
        return SimpleNamespace(written=len(pts) - self.rejected, rejected=self.rejected, error=self.error)


def _spec(server, tid, kind=TargetKind.FIELD, **opts):
    return TargetSpec(server_id=server, kind=kind, target_id=tid, options=opts)


def _node(channels):
    return N.TwinNode(NodeSettings(), channels=channels, clock=lambda: CLOCK)


class TestEnqueue:
    def test_only_reachable_servers_are_queued(self):
        node = _node({
            'a': (FakeSource('a', [_spec('a', 'p1'), _spec('a', 'p2')]), FakeSink()),
            'b': (FakeSource('b', [_spec('b', 'p3')], alive=False), FakeSink()),
            'c': (FakeSource('c', [_spec('c', 'p4')], boom=ConnectionError('dns')), FakeSink()),
        })
        assert node.enqueue_all() == 2
        jobs = []
        while True:
            j = node.queues.get(timeout=0)          # 서버당 한 번에 한 작업 — 끝내야 다음이 나온다
            if j is None:
                break
            jobs.append(j)
            node.queues.done(j)
        assert sorted(j.target_key for j in jobs) == [('a', 'field', 'p1'), ('a', 'field', 'p2')]
        assert all(j.enqueued_at == CLOCK for j in jobs)

    def test_settings_are_validated(self):
        with pytest.raises(SettingsError):
            N.TwinNode(NodeSettings(period_s=10), channels={})


class TestProcess:
    def test_success_reports_status_points_and_bands(self, monkeypatch):
        out = SimpleNamespace(grids={'daily': [1.0, 2.0, 3.0]},
                              quantiles={'daily': {'theta_root': {'p10': [0.1, 0.2, 0.3],
                                                                   'p50': [0.21, 0.222, 0.3],
                                                                   'p90': [0.4, 0.5, 0.6]}}})
        res = SimpleNamespace(status=Status.DEGRADED, reason='no sensor', info={'model': 'bucket'},
                              output=out, act=[], effects=[{'id': 'v1'}])
        seen = {}

        def run_target(spec, src, model, cap, now, period_s):
            seen.update(spec=spec, now=now)
            return res

        monkeypatch.setattr(N.engine, 'run_target', run_target)
        monkeypatch.setattr(N.models, 'get', lambda kind, name: 'MODEL')
        monkeypatch.setattr(N, 'flatten', lambda o: ['p1', 'p2', 'p3'])
        monkeypatch.setattr(N, 'run_act_points', lambda o, act: ['a1'])
        sink = FakeSink(rejected=1)
        node = _node({'a': (FakeSource('a', [_spec('a', 'p1')]), sink)})
        reps = node.run_once()
        (rep,) = reps
        assert (rep.status, rep.reason, rep.points, rep.written, rep.rejected) == \
            (Status.DEGRADED, 'no sensor', 4, 3, 1)
        assert sink.writes == [['a1', 'p1', 'p2', 'p3']]              # 작동 계열 먼저, 머리말은 끝
        assert rep.info['band_var'] == 'theta_root' and rep.info['band']['p50'] == [0.21, 0.22, 0.3]
        assert rep.info['effects'] == [{'id': 'v1'}] and rep.info['model'] == 'bucket'
        assert seen['now'] == CLOCK
        assert node.reports == reps
        assert N.TwinNode.cycle_ok(reps) is False                     # 쓰기 거부가 있었다

    def test_a_crashing_job_is_contained_and_others_still_run(self, monkeypatch):
        def run_target(spec, *a, **k):
            if spec.target_id == 'bad':
                raise ZeroDivisionError('boom')
            return SimpleNamespace(status=Status.OK, reason='', info={}, output=None, act=[], effects=[])

        monkeypatch.setattr(N.engine, 'run_target', run_target)
        monkeypatch.setattr(N.models, 'get', lambda kind, name: 'MODEL')
        monkeypatch.setattr(N, 'flatten', lambda o: [])
        monkeypatch.setattr(N, 'run_act_points', lambda o, act: [])
        node = _node({'a': (FakeSource('a', [_spec('a', 'bad'), _spec('a', 'good')]), FakeSink())})
        reps = {r.target_key[2]: r for r in node.run_once()}
        assert reps['bad'].error == 'ZeroDivisionError: boom' and reps['bad'].status is None
        assert reps['good'].error is None and reps['good'].status == Status.OK
        assert N.TwinNode.cycle_ok(list(reps.values())) is False
        assert N.TwinNode.cycle_ok([reps['good']]) is True
        assert N.TwinNode.cycle_ok([]) is False


class TestHelpers:
    def test_bands_prefers_field_then_facility(self):
        assert N._bands(None) == {}
        fac = SimpleNamespace(grids={'fast': [0, 600]}, quantiles={'fast': {'T': {'p50': [20.0, 21.004]}}})
        assert N._bands(fac) == {'band_var': 'T', 'band_t': [0.0, 600.0], 'band': {'p50': [20.0, 21.0]}}
        empty = SimpleNamespace(grids={}, quantiles={})
        assert N._bands(empty) == {}

    def test_build_channel_off_and_remote(self):
        assert N.build_channel(SimpleNamespace(mode='off')) is None
        srv = SimpleNamespace(mode='remote', url='https://example.invalid', api_key=lambda env: 'k',
                              timeout_s=5, verify_tls=True, server_id='r', targets=[], ping_path='/ping',
                              ingest_path='/ingest')
        src, sink = N.build_channel(srv)
        assert type(src).__name__ == 'RemoteSource' and type(sink).__name__ == 'RemoteSink'
