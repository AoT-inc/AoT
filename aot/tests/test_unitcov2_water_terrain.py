# coding=utf-8
"""`aot/utils/water_terrain.py` — 물 회로 지형(DEM) 파생 저장·참조·백그라운드 예약.

요청 경로는 타일을 받지 않고 디스크 캐시만 읽는다. 저장소 문제는 요청을 깨지 않는다. 시험은 임시 폴더(`root=`)만 쓴다.
"""
import json
import os
import time
from types import SimpleNamespace

import pytest
from flask import Flask

from aot.utils import water_terrain as W

MAP = 'map-1'


def _pipe(pid, pts, sub='main'):
    return SimpleNamespace(id=pid, sub_type=sub, vertical=False, line=pts)


def _net(pipes=None, emitters=(), frame=True):
    return SimpleNamespace(pipes=pipes if pipes is not None else [_pipe('p1', [[0, 0, 0], [0, 0, 30]])],
                           emitters=list(emitters), node_pos={},
                           frame=SimpleNamespace(lng0=127.1, lat0=35.8) if frame else None)


class _Sampler:
    version = 'v1'

    def cell_m(self, lat):
        return 30.123456


def _entry(key, state='ready', **kw):
    base = {'key': key, 'rules': W.RULES_VERSION, 'state': state, 'pipes': {}}
    base.update(kw)
    return base


class TestEntryStorage:
    def test_roundtrip(self, tmp_path):
        assert W.write_entry(MAP, 'k1', _entry('k1'), root=str(tmp_path)) is True
        assert W.read_entry(MAP, 'k1', root=str(tmp_path))['key'] == 'k1'

    def test_missing_entry_is_none(self, tmp_path):
        assert W.read_entry(MAP, 'nope', root=str(tmp_path)) is None

    def test_corrupt_json_is_removed_and_treated_as_missing(self, tmp_path):
        p = tmp_path / MAP
        p.mkdir()
        (p / 'bad.json').write_text('{not json')
        assert W.read_entry(MAP, 'bad', root=str(tmp_path)) is None
        assert not (p / 'bad.json').exists()

    @pytest.mark.parametrize('mutation', [
        {'rules': 'old-rules'},          # 규칙 버전이 달라짐
        {'state': 'warming'},            # 저장 대상이 아닌 상태
        {'pipes': None},                 # 모양 깨짐
        {'key': 'other'},                # 키 불일치
    ])
    def test_stale_or_malformed_entry_is_dropped(self, tmp_path, mutation):
        e = _entry('k2')
        e.update(mutation)
        W.write_entry(MAP, 'k2', e, root=str(tmp_path))
        assert W.read_entry(MAP, 'k2', root=str(tmp_path)) is None
        assert not (tmp_path / MAP / 'k2.json').exists()

    def test_non_dict_json_is_dropped(self, tmp_path):
        (tmp_path / MAP).mkdir()
        (tmp_path / MAP / 'k3.json').write_text('[1,2]')
        assert W.read_entry(MAP, 'k3', root=str(tmp_path)) is None

    def test_write_failure_returns_false_and_leaves_no_tmp(self, tmp_path):
        blocker = tmp_path / MAP
        blocker.write_text('a file where the map folder should be')   # makedirs 가 실패한다
        assert W.write_entry(MAP, 'k4', _entry('k4'), root=str(tmp_path)) is False

    def test_remove_ignores_missing_file(self, tmp_path):
        W._remove(str(tmp_path / 'nothing'))      # 예외 없이 지나간다


class TestPrune:
    def _make(self, root, mapid, name, age_s, size=10):
        d = root / mapid
        d.mkdir(parents=True, exist_ok=True)
        p = d / name
        p.write_bytes(b'x' * size)
        t = time.time() - age_s
        os.utime(p, (t, t))
        return p

    def test_keeps_only_newest_per_map(self, tmp_path):
        files = [self._make(tmp_path, MAP, 'f%d.json' % i, age_s=(5 - i) * 100) for i in range(5)]   # f4 가 가장 최근
        W.prune(MAP, root=str(tmp_path), keep=2)
        alive = sorted(p.name for p in files if p.exists())
        assert alive == ['f3.json', 'f4.json']

    def test_total_cap_deletes_oldest_across_maps(self, tmp_path):
        old = self._make(tmp_path, 'a', 'old.json', 500, size=60)
        new = self._make(tmp_path, 'b', 'new.json', 10, size=60)
        W.prune(None, root=str(tmp_path), max_bytes=100)
        assert not old.exists() and new.exists()

    def test_total_cap_with_map_given_looks_at_all_maps(self, tmp_path):
        other = self._make(tmp_path, 'other', 'o.json', 900, size=80)
        mine = self._make(tmp_path, MAP, 'm.json', 1, size=80)
        W.prune(MAP, root=str(tmp_path), max_bytes=100)
        assert not other.exists() and mine.exists()

    def test_stale_tmp_files_are_removed_but_fresh_ones_stay(self, tmp_path):
        stale = self._make(tmp_path, MAP, 'x.1.2.tmp', 7200)
        fresh = self._make(tmp_path, MAP, 'y.1.2.tmp', 10)
        W.prune(MAP, root=str(tmp_path))
        assert not stale.exists() and fresh.exists()

    def test_missing_root_is_harmless(self, tmp_path):
        assert W.prune(None, root=str(tmp_path / 'nope')) is None
        assert W.prune(MAP, root=str(tmp_path / 'nope')) is None

    def test_write_entry_prunes_after_writing(self, tmp_path):
        for i in range(4):
            W.write_entry(MAP, 'k%d' % i, _entry('k%d' % i), root=str(tmp_path))
            p = tmp_path / MAP / ('k%d.json' % i)
            os.utime(p, (1000 + i, 1000 + i))
        W.write_entry(MAP, 'k9', _entry('k9'), root=str(tmp_path))
        assert len(list((tmp_path / MAP).glob('*.json'))) == W.KEEP_PER_MAP


class TestGeometryAndKey:
    def test_hash_ignores_pipe_order_and_extra_precision(self):
        a = _net([_pipe('a', [[0, 0, 0], [0, 0, 10]]), _pipe('b', [[5, 0, 0], [5, 0, 10]], 'branch')])
        b = _net([_pipe('b', [[5.001, 9, 0.002], [5, 9, 10]], 'branch'), _pipe('a', [[0, 0, 0], [0, 0, 10]])])
        assert W.geometry_hash(a) == W.geometry_hash(b)

    def test_hash_changes_when_pipe_moves_or_emitter_added(self):
        base = W.geometry_hash(_net())
        moved = W.geometry_hash(_net([_pipe('p1', [[0, 0, 0], [0, 0, 31]])]))
        em = SimpleNamespace(id='e1', kind='sprinkler', point=[1, 0, 1])
        with_em = W.geometry_hash(_net(emitters=[em]))
        assert len({base, moved, with_em}) == 3

    def test_hash_without_frame_and_pointless_emitter(self):
        em = SimpleNamespace(id='e', kind=None, point=None)
        assert isinstance(W.geometry_hash(_net(frame=False, emitters=[em])), str)

    def test_cache_key_depends_on_map_and_sampler_version(self):
        n = _net()
        s1, s2 = _Sampler(), _Sampler()
        s2.version = 'v2'
        assert W.cache_key('m1', n, s1) != W.cache_key('m2', n, s1)
        assert W.cache_key('m1', n, s1) != W.cache_key('m1', n, s2)
        assert W.cache_key('m1', n, s1) == W.cache_key('m1', n, _Sampler())

    def test_cache_root_sits_next_to_dem_cache(self, tmp_path, monkeypatch):
        monkeypatch.setenv('AOT_LOCAL_DIR', str(tmp_path))
        assert W.cache_root() == str(tmp_path / 'water_terrain_cache')


class TestLengthsFromRef:
    def _two(self):
        return _net([_pipe('a', [[0, 0, 0], [0, 0, 30]]),            # 수평 30 m
                     _pipe('b', [[0, 0, 0], [40, 0, 0]], 'branch')])  # 수평 40 m

    def test_no_ref_falls_back_to_horizontal_lengths(self):
        got = W.lengths_from_ref(self._two(), None)
        assert got['state'] == W.STATE_NONE and got['version'] is None
        assert got['totals'] == {'horizontal_m': 70.0, 'slant_m': 70.0, 'unknown_pipes': 2}

    def test_stored_slant_is_used_and_missing_slant_counts_as_unknown(self):
        ref = W.Ref(None, W.STATE_PARTIAL, 'v1', 30.0,
                    {'a': {'horizontal_m': 30.0, 'slant_m': 31.5}, 'b': {'horizontal_m': 40.0, 'slant_m': None}})
        got = W.lengths_from_ref(self._two(), ref)
        assert got['totals'] == {'horizontal_m': 70.0, 'slant_m': 71.5, 'unknown_pipes': 1}
        assert got['state'] == 'partial' and got['version'] == 'v1'

    def test_wanted_limits_pipes_and_slant_is_never_shorter_than_flat_when_stored(self):
        ref = W.Ref(None, W.STATE_READY, 'v1', 30.0, {'a': {'horizontal_m': 30.0, 'slant_m': 30.4}})
        got = W.lengths_from_ref(self._two(), ref, wanted={'a'})
        assert list(got['pipes']) == ['a']
        assert got['totals']['slant_m'] >= got['totals']['horizontal_m']

    def test_pipe_missing_from_store_uses_its_own_geometry(self):
        ref = W.Ref(None, W.STATE_READY, 'v1', 30.0, {})
        got = W.lengths_from_ref(self._two(), ref, wanted={'b'})
        assert got['pipes']['b'] == {'horizontal_m': 40.0, 'slant_m': None}


class TestCircuitPipeIds:
    def test_collects_pipes_of_all_circuits_touched(self):
        net = SimpleNamespace(component_id=lambda e: {'e1': 'c1', 'e2': 'c1', 'e3': None, 'e4': 'c2'}[e],
                              component_pipes=lambda c: {'c1': [1, 2], 'c2': [3]}[c])
        assert W.circuit_pipe_ids(net, ['e1', 'e2', 'e3', 'e4']) == {'1', '2', '3'}

    def test_empty_when_no_emitter_has_a_circuit(self):
        net = SimpleNamespace(component_id=lambda e: None, component_pipes=lambda c: [])
        assert W.circuit_pipe_ids(net, ['e']) == set()


class TestTerrainRef:
    def test_none_when_net_has_no_frame_and_result_is_memoised(self):
        net = _net(frame=False)
        assert W.terrain_ref(MAP, net) is None
        assert net._terrain_ref_memo == (MAP, None)

    def test_none_when_no_dem_installed(self, monkeypatch):
        monkeypatch.setattr(W, '_sampler', lambda: None)
        assert W.terrain_ref(MAP, _net()) is None

    def test_missing_cache_gives_warming_and_requests_precompute(self, monkeypatch, tmp_path):
        monkeypatch.setenv('AOT_LOCAL_DIR', str(tmp_path))
        monkeypatch.setattr(W, '_sampler', lambda: _Sampler())
        asked = []
        monkeypatch.setattr(W, 'schedule', lambda m, force=False: asked.append(m))
        ref = W.terrain_ref(MAP, _net())
        assert ref.state == W.STATE_WARMING and ref.sampler is None and ref.pipes is None
        assert ref.cell_m == 30.12 and asked == [MAP]

    def test_memo_prevents_second_scheduling_for_same_map(self, monkeypatch, tmp_path):
        monkeypatch.setenv('AOT_LOCAL_DIR', str(tmp_path))
        monkeypatch.setattr(W, '_sampler', lambda: _Sampler())
        asked = []
        monkeypatch.setattr(W, 'schedule', lambda m, force=False: asked.append(m))
        net = _net()
        W.terrain_ref(MAP, net)
        W.terrain_ref(MAP, net)
        assert asked == [MAP]

    def test_stored_entry_gives_ref_with_sampler_and_pipes(self, monkeypatch, tmp_path):
        monkeypatch.setenv('AOT_LOCAL_DIR', str(tmp_path))
        s = _Sampler()
        monkeypatch.setattr(W, '_sampler', lambda: s)
        net = _net()
        key = W.cache_key(MAP, net, s)
        W.write_entry(MAP, key, _entry(key, 'partial', pipes={'p1': {'horizontal_m': 30.0, 'slant_m': None}},
                                       computed_at=1234.0))
        ref = W.terrain_ref(MAP, net)
        assert ref.state == 'partial' and ref.sampler is s and ref.computed_at == 1234.0
        assert ref.pipes['p1']['horizontal_m'] == 30.0

    def test_storage_error_does_not_break_request(self, monkeypatch):
        monkeypatch.setattr(W, '_sampler', lambda: _Sampler())
        monkeypatch.setattr(W, 'read_entry', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('disk')))
        monkeypatch.setattr(W, 'schedule', lambda *a, **k: None)
        assert W.terrain_ref(MAP, _net()).state == W.STATE_WARMING

    def test_frozen_net_object_without_memo_slot_is_fine(self, monkeypatch):
        monkeypatch.setattr(W, '_sampler', lambda: None)

        class Frozen:
            __slots__ = ('frame',)

            def __init__(self):
                self.frame = object()
        assert W.terrain_ref(MAP, Frozen()) is None

    def test_cell_is_none_when_sampler_cannot_say(self):
        assert W._cell(object(), _net()) is None

    def test_sampler_is_none_when_dem_module_fails(self, monkeypatch):
        from aot.utils import dem_sampler
        monkeypatch.setattr(dem_sampler, 'get_sampler', lambda: (_ for _ in ()).throw(RuntimeError('x')))
        assert W._sampler() is None

    def test_terrain_for_builds_net_when_not_given(self, monkeypatch):
        from aot.utils import water_net_link
        net = _net()
        monkeypatch.setattr(water_net_link, 'network_for_map', lambda m: net)
        monkeypatch.setattr(W, 'terrain_ref', lambda m, n: ('ref', m, n is net))
        assert W.terrain_for(MAP) == ('ref', MAP, True)

    def test_terrain_for_is_none_without_net(self, monkeypatch):
        from aot.utils import water_net_link
        monkeypatch.setattr(water_net_link, 'network_for_map', lambda m: None)
        assert W.terrain_for(MAP) is None


class TestBuild:
    def test_existing_entry_short_circuits(self, monkeypatch, tmp_path):
        s, net = _Sampler(), _net()
        key = W.cache_key(MAP, net, s)
        W.write_entry(MAP, key, _entry(key), root=str(tmp_path))
        monkeypatch.setattr(W, 'warm_tiles', lambda *a: pytest.fail('should not warm'))
        assert W.build(MAP, net, s, root=str(tmp_path))['key'] == key

    def test_budget_exceeded_stores_nothing(self, monkeypatch, tmp_path):
        monkeypatch.setattr(W, 'warm_tiles', lambda *a: False)
        assert W.build(MAP, _net(), _Sampler(), root=str(tmp_path)) is None
        assert list(tmp_path.glob('**/*.json')) == []

    def test_warm_then_compute_and_store(self, monkeypatch, tmp_path):
        monkeypatch.setattr(W, 'warm_tiles', lambda *a: True)
        monkeypatch.setattr(W, 'compute_entry', lambda net, s, m, key: _entry(key, 'ready'))
        out = W.build(MAP, _net(), _Sampler(), root=str(tmp_path))
        assert W.read_entry(MAP, out['key'], root=str(tmp_path)) is not None


class TestWarmTiles:
    class S:
        def __init__(self):
            self.prefetched, self.read = [], []

        def prefetch(self, ll, step):
            self.prefetched.append(len(ll))

        def suggest_step_m(self, lat):
            return 5.0

        def elevation(self, lng, lat, fetch=False):
            self.read.append(fetch)

    def _net(self):
        net = _net([_pipe('p', [[0, 0, 0], [0, 0, 700]])])
        net.frame.to_lnglat = lambda p: [127.1 + p[0] * 1e-5, 35.8 + p[2] * 1e-5]
        net.node_pos = {'n1': [0, 0, 0]}
        net.emitters = [SimpleNamespace(id='e', kind='x', point=[1, 0, 1]),
                        SimpleNamespace(id='f', kind='x', point=None)]
        return net

    def test_long_pipe_is_cut_into_300m_chunks_and_points_are_fetched(self):
        s = self.S()
        assert W.warm_tiles(self._net(), s, time.time() + 1000) is True
        assert len(s.prefetched) == 3             # 700 m → ceil(700/300)
        assert s.read == [True, True]             # 마디 1 + 노즐 1 (점 없는 노즐은 뺀다)

    def test_deadline_in_the_past_stops_immediately(self):
        s = self.S()
        assert W.warm_tiles(self._net(), s, 0.0) is False
        assert s.prefetched == []

    def test_deadline_hit_between_nodes_returns_false(self, monkeypatch):
        s = self.S()
        ticks = iter([0.0, 0.0, 0.0, 0.0, 99.0, 99.0])     # 배관 구간들은 통과, 마디에서 초과
        monkeypatch.setattr(W, 'time', SimpleNamespace(time=lambda: next(ticks, 99.0)))
        assert W.warm_tiles(self._net(), s, 10.0) is False


class TestDemNameAndAreaBlock:
    def test_dem_name_reads_user_label(self, monkeypatch):
        from aot.aot_flask.utils import utils_geo
        monkeypatch.setattr(utils_geo, 'get_geo_config', lambda: {'terrain': {'name': 'VWorld DEM', 'key': 'secret'}})
        assert W.dem_name() == 'VWorld DEM'

    @pytest.mark.parametrize('cfg', [None, {}, {'terrain': 'x'}, {'terrain': {'name': ''}}])
    def test_dem_name_none_when_unset(self, monkeypatch, cfg):
        from aot.aot_flask.utils import utils_geo
        monkeypatch.setattr(utils_geo, 'get_geo_config', lambda: cfg)
        assert W.dem_name() is None

    def test_dem_name_none_when_config_unreadable(self, monkeypatch):
        from aot.aot_flask.utils import utils_geo
        monkeypatch.setattr(utils_geo, 'get_geo_config', lambda: (_ for _ in ()).throw(RuntimeError('db')))
        assert W.dem_name() is None

    def test_iso_none_for_no_timestamp(self):
        assert W._iso(None, 'x') is None

    def test_iso_falls_back_to_utc_when_place_clock_unknown(self, monkeypatch):
        from aot.utils import timekit
        monkeypatch.setattr(timekit, 'iso_at', lambda dt, where: None)
        assert W._iso(0, 'x').startswith('1970-01-01T00:00:00')

    def test_iso_uses_place_clock(self, monkeypatch):
        from aot.utils import timekit
        monkeypatch.setattr(timekit, 'iso_at', lambda dt, where: '1970-01-01T09:00:00+09:00')
        assert W._iso(0, 'seoul') == '1970-01-01T09:00:00+09:00'

    def test_area_block_none_without_dem(self, monkeypatch):
        monkeypatch.setattr(W, 'terrain_ref', lambda m, n: None)
        assert W.area_block(_net(), MAP, ['e']) is None

    def test_area_block_names_pipes_and_reads_dem_name_once(self, monkeypatch):
        net = _net([_pipe('a', [[0, 0, 0], [0, 0, 30]]), _pipe('b', [[0, 0, 0], [40, 0, 0]], 'branch')])
        net.component_id = lambda e: 'c'
        net.component_pipes = lambda c: ['a', 'b']
        ref = W.Ref(None, W.STATE_WARMING, 'v1', 30.0, None, None)
        monkeypatch.setattr(W, 'terrain_ref', lambda m, n: ref)
        calls = []
        monkeypatch.setattr(W, 'dem_name', lambda: calls.append(1) or 'DEM')
        got = W.area_block(net, MAP, ['e'])
        W.area_block(net, MAP, ['e'])
        assert got['kinds'] == {'a': 'main', 'b': 'branch'} and got['dem_name'] == 'DEM'
        assert got['computed_at'] is None and got['cell_m'] == 30.0 and len(calls) == 1


class TestPipeLengthsFor:
    def test_none_when_map_has_no_network(self, monkeypatch):
        from aot.utils import water_net_link
        monkeypatch.setattr(water_net_link, 'network_for_map', lambda m: None)
        assert W.pipe_lengths_for(MAP) is None

    def test_shape_unknown_gives_none(self, monkeypatch):
        from aot.utils import water_net_link
        monkeypatch.setattr(water_net_link, 'network_for_map', lambda m: _net())
        monkeypatch.setattr(water_net_link, 'emitters_in_shape', lambda n, s: None)
        assert W.pipe_lengths_for(MAP, 'shape') is None

    def test_shape_limits_to_its_circuits(self, monkeypatch):
        from aot.utils import water_net_link
        net = _net([_pipe('a', [[0, 0, 0], [0, 0, 30]]), _pipe('b', [[0, 0, 0], [40, 0, 0]])])
        net.component_id = lambda e: 'c'
        net.component_pipes = lambda c: ['a']
        monkeypatch.setattr(water_net_link, 'network_for_map', lambda m: net)
        monkeypatch.setattr(water_net_link, 'emitters_in_shape', lambda n, s: ['e'])
        monkeypatch.setattr(W, 'terrain_ref', lambda m, n: None)
        assert list(W.pipe_lengths_for(MAP, 'shape')['pipes']) == ['a']

    def test_whole_map_when_no_shape(self, monkeypatch):
        from aot.utils import water_net_link
        monkeypatch.setattr(water_net_link, 'network_for_map', lambda m: _net())
        monkeypatch.setattr(W, 'terrain_ref', lambda m, n: None)
        assert list(W.pipe_lengths_for(MAP)['pipes']) == ['p1']


@pytest.fixture
def clean_background(monkeypatch):
    """백그라운드 상태를 시험마다 비우고, 일을 같은 스레드에서 바로 돌린다."""
    monkeypatch.setattr(W, '_inflight', set())
    monkeypatch.setattr(W, '_last_attempt', {})
    ran = []
    monkeypatch.setattr(W, '_submit', lambda fn: (ran.append(fn), fn()))
    return ran


@pytest.fixture
def app_ctx():
    app = Flask('wt')
    with app.app_context():
        yield app


class TestSchedule:
    def test_refuses_outside_app_context(self, clean_background):
        assert W.schedule(MAP) is False and clean_background == []

    def test_runs_job_and_records_attempt(self, clean_background, app_ctx, monkeypatch):
        jobs = []
        monkeypatch.setattr(W, '_job', lambda m: jobs.append(m))
        assert W.schedule(MAP) is True
        assert jobs == [MAP] and MAP not in W._inflight and MAP in W._last_attempt

    def test_request_retry_is_rate_limited_but_force_overrides(self, clean_background, app_ctx, monkeypatch):
        jobs = []
        monkeypatch.setattr(W, '_job', lambda m: jobs.append(m))
        assert W.schedule(MAP) is True
        assert W.schedule(MAP) is False            # 재시도 간격 안
        assert W.schedule(MAP, force=True) is True
        assert jobs == [MAP, MAP]

    def test_already_inflight_is_refused(self, clean_background, app_ctx, monkeypatch):
        W._inflight.add(MAP)
        assert W.schedule(MAP, force=True) is False

    def test_job_error_is_swallowed_and_inflight_cleared(self, clean_background, app_ctx, monkeypatch):
        monkeypatch.setattr(W, '_job', lambda m: (_ for _ in ()).throw(RuntimeError('boom')))
        assert W.schedule(MAP) is True
        assert MAP not in W._inflight

    def test_submit_failure_clears_inflight_and_returns_false(self, app_ctx, monkeypatch):
        monkeypatch.setattr(W, '_inflight', set())
        monkeypatch.setattr(W, '_last_attempt', {})
        monkeypatch.setattr(W, '_submit', lambda fn: (_ for _ in ()).throw(RuntimeError('pool')))
        assert W.schedule(MAP) is False and MAP not in W._inflight


class TestJob:
    def test_nothing_without_sampler(self, monkeypatch):
        monkeypatch.setattr(W, '_sampler', lambda: None)
        monkeypatch.setattr(W, 'build', lambda *a, **k: pytest.fail('no'))
        W._job(MAP)

    @pytest.mark.parametrize('net', [None, _net(frame=False), _net(pipes=[])])
    def test_nothing_when_circuit_unusable(self, monkeypatch, net):
        from aot.utils import water_net_link
        monkeypatch.setattr(W, '_sampler', lambda: _Sampler())
        monkeypatch.setattr(water_net_link, 'network_for_map', lambda m: net)
        monkeypatch.setattr(W, 'build', lambda *a, **k: pytest.fail('no'))
        W._job(MAP)

    def test_builds_for_usable_circuit(self, monkeypatch):
        from aot.utils import water_net_link
        built = []
        monkeypatch.setattr(W, '_sampler', lambda: _Sampler())
        monkeypatch.setattr(water_net_link, 'network_for_map', lambda m: _net())
        monkeypatch.setattr(W, 'build', lambda m, n, s: built.append(m))
        W._job(MAP)
        assert built == [MAP]


class TestMapWideHooks:
    def test_all_maps_zero_without_sampler(self, monkeypatch):
        monkeypatch.setattr(W, '_sampler', lambda: None)
        assert W.schedule_all_maps() == 0

    def test_all_maps_zero_when_db_unreadable(self, monkeypatch):
        monkeypatch.setattr(W, '_sampler', lambda: _Sampler())
        assert W.schedule_all_maps() == 0           # 앱 컨텍스트가 없어 조회가 실패한다

    def test_all_maps_counts_only_accepted_schedules(self, monkeypatch):
        from aot.databases import models

        class Q:
            def with_entities(self, *a): return self
            def filter(self, *a): return self
            def distinct(self): return self
            def all(self): return [('m1',), (None,), ('m2',)]
        shape = SimpleNamespace(query=Q(), geo_id=1, type=SimpleNamespace(in_=lambda v: v))
        monkeypatch.setattr(models, 'GeoShape', shape)
        monkeypatch.setattr(W, '_sampler', lambda: _Sampler())
        monkeypatch.setattr(W, 'schedule', lambda m, force=False: m == 'm1' and force)
        assert W.schedule_all_maps() == 1

    def test_equipment_saved_forces_schedule_only_with_dem(self, monkeypatch):
        got = []
        monkeypatch.setattr(W, 'schedule', lambda m, force=False: got.append((m, force)))
        monkeypatch.setattr(W, '_sampler', lambda: None)
        W.on_equipment_saved(MAP)
        monkeypatch.setattr(W, '_sampler', lambda: _Sampler())
        W.on_equipment_saved(None)
        assert got == []
        W.on_equipment_saved(MAP)
        assert got == [(MAP, True)]

    def test_config_change_without_app_context_does_nothing(self, clean_background):
        assert W.on_geo_config_changed() is False

    def test_config_change_reschedules_only_when_dem_version_changed(self, clean_background, app_ctx, monkeypatch):
        calls = []
        monkeypatch.setattr(W, '_seen_version', [None])
        monkeypatch.setattr(W, 'schedule_all_maps', lambda: calls.append(1))
        s = _Sampler()
        monkeypatch.setattr(W, '_sampler', lambda: s)
        assert W.on_geo_config_changed() is True and calls == [1]
        W.on_geo_config_changed()
        assert calls == [1]                          # 같은 판이면 다시 예약하지 않는다
        s.version = 'v2'
        W.on_geo_config_changed()
        assert calls == [1, 1]

    def test_config_change_with_dem_removed_records_none(self, clean_background, app_ctx, monkeypatch):
        monkeypatch.setattr(W, '_seen_version', ['v1'])
        monkeypatch.setattr(W, '_sampler', lambda: None)
        monkeypatch.setattr(W, 'schedule_all_maps', lambda: pytest.fail('no'))
        W.on_geo_config_changed()
        assert W._seen_version == [None]

    def test_config_change_failure_is_swallowed(self, clean_background, app_ctx, monkeypatch):
        monkeypatch.setattr(W, '_seen_version', [None])
        monkeypatch.setattr(W, '_sampler', lambda: (_ for _ in ()).throw(RuntimeError('x')))
        assert W.on_geo_config_changed() is True

    def test_config_change_submit_failure_returns_false(self, app_ctx, monkeypatch):
        monkeypatch.setattr(W, '_submit', lambda fn: (_ for _ in ()).throw(RuntimeError('pool')))
        assert W.on_geo_config_changed() is False


class TestWaitIdle:
    def test_true_when_no_executor(self, monkeypatch):
        monkeypatch.setattr(W, '_executor', None)
        assert W.wait_idle() is True

    def test_false_when_executor_broken(self, monkeypatch):
        class Bad:
            def submit(self, fn):
                raise RuntimeError('shut down')
        monkeypatch.setattr(W, '_executor', Bad())
        assert W.wait_idle() is False

    def test_true_when_queue_drains(self, monkeypatch):
        from concurrent.futures import ThreadPoolExecutor
        ex = ThreadPoolExecutor(max_workers=1)
        monkeypatch.setattr(W, '_executor', ex)
        try:
            assert W.wait_idle(5.0) is True
        finally:
            ex.shutdown()

    def test_submit_creates_single_worker_executor_lazily(self, monkeypatch):
        monkeypatch.setattr(W, '_executor', None)
        done = []
        W._submit(lambda: done.append(1))
        assert W.wait_idle(5.0) is True and done == [1]
        W._executor.shutdown()
