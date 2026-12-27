# coding=utf-8
"""Sub-AoT device in values_mode=owned (P3): manifest -> own values, poll loop, retirement."""
import json
from types import SimpleNamespace

import pytest

from aot.utils import remote_aot_values as rav
from aot.utils.remote_aot_client import RemoteAoTNotFound, RemoteAoTUnreachable
from aot.utils.timekit import iso_at, naive_utc, parse_utc, wall_to_utc

DEV = 'dev-1'


def _m(mid, name='T', dev='in-1', typ='input', meas='temperature', unit='C', owner='Probe'):
    return {'id': mid, 'device_id': dev, 'device_type': typ, 'name': name,
            'measurement': meas, 'unit': unit, 'device_name': owner}


def _manifest(*ms):
    return {'contract_version': 1, 'instance': {'id': 'c'}, 'measurements': list(ms)}


# ------------------------------------------------------------------ pure helpers
def test_mode_defaults_to_children():
    assert rav.values_mode({}) == 'children'
    assert rav.values_mode({'values_mode': 'junk'}) == 'children'
    assert rav.values_mode({'values_mode': 'owned'}) == 'owned'
    assert rav.values_mode(None) == 'children'


def test_specs_key_is_the_collection_format_and_skips_unknown_kinds():
    specs = rav.specs_from_manifest(_manifest(_m('a'), _m('b', typ='weird'), _m('a')))
    assert [s['key'] for s in specs] == ['in-1,a,input']
    assert specs[0]['name'] == 'Probe: T' and specs[0]['unit'] == 'C'
    assert rav.parse_key('in-1,a,input') == ('in-1', 'a', 'input')
    assert rav.parse_key('x,y') is None


def test_specs_unknown_manifest_is_none_not_empty():
    assert rav.specs_from_manifest(None) is None
    assert rav.specs_from_manifest({'measurements': None}) is None
    assert rav.specs_from_manifest(_manifest()) == []


# ------------------------------------------------------------------ poller
class FakeClient:
    def __init__(self):
        self.points = {}        # measurement id -> [[ts, v]]
        self.err = None
        self.batches = []
        self.batch_missing = False

    def data_batch(self, items):
        if self.err:
            raise self.err
        if self.batch_missing:
            raise RemoteAoTNotFound('404')
        self.batches.append(items)
        return [self.points.get(i['measurement_id']) for i in items]

    def past_data(self, d, t, m, secs):
        if self.err:
            raise self.err
        return self.points.get(m)


def _rows(*triples, removed=()):
    return [SimpleNamespace(unique_id='dm-%s' % k, channel=ch, measurement='temperature',
                            unit='C', removed_at=(1 if k in removed else None))
            for k, ch in triples]


def _poller(client, rows, extra=None):
    opts = {'values_period': 10, 'value_map': {'dm-a': 'in-1,a,input', 'dm-b': 'in-1,b,input'}}
    opts.update(extra or {})
    p = rav.OwnedValuesPoller(DEV, opts, client, lambda: rows)
    p.written = []
    p._dr_writer = lambda uid, vals, **kw: p.written.append((uid, vals, kw))
    return p


def test_step_writes_under_device_id_with_remote_timestamp():
    c = FakeClient()
    c.points = {'a': [[1000.0, 1.5], [1010.0, 2.5]]}
    p = _poller(c, _rows(('a', 0)))
    assert p.step() == 2
    uid, vals, kw = p.written[0]
    assert uid == DEV and kw == {'use_same_timestamp': False}
    assert vals[0]['value'] == 1.5
    assert vals[0]['timestamp_utc'] == naive_utc(parse_utc(1000.0))
    assert p.function_status()['link_ok'] is True


def test_overlap_is_not_written_twice():
    c = FakeClient()
    c.points = {'a': [[1000.0, 1.0]]}
    p = _poller(c, _rows(('a', 0)))
    p.step()
    c.points = {'a': [[1000.0, 1.0], [1005.0, 2.0]]}
    assert p.step() == 1


def test_one_batch_covers_all_values():
    c = FakeClient()
    p = _poller(c, _rows(('a', 0), ('b', 1)))
    p.step()
    assert len(c.batches) == 1 and len(c.batches[0]) == 2


def test_child_down_is_a_fault_and_writes_nothing():
    c = FakeClient()
    c.err = RemoteAoTUnreachable('down')
    p = _poller(c, _rows(('a', 0)))
    with pytest.raises(RemoteAoTUnreachable):
        p.step()
    assert p.written == []
    # through the runner: recorded as fault, thread keeps going
    p.run_device_listener(lambda: (_ for _ in ()).throw(RemoteAoTUnreachable('down')) if not p.device_stopping and p.stop_function() is None else None,
                          interval=0, error_backoff=0)
    st = p.function_status()
    assert st['link_ok'] is False and st['fault']


def test_stale_child_answers_but_has_nothing_new():
    c = FakeClient()
    c.points = {'a': [[1000.0, 1.0]]}
    p = _poller(c, _rows(('a', 0)))
    p.step()
    c.points = {'a': []}                 # reachable, no new points
    assert p.step() == 0
    assert p.function_status()['link_ok'] is True and len(p.written) == 1


def test_recovery_after_down_writes_what_was_missed():
    c = FakeClient()
    c.points = {'a': [[1000.0, 1.0]]}
    p = _poller(c, _rows(('a', 0)))
    p.step()
    c.err = RemoteAoTUnreachable('down')
    with pytest.raises(RemoteAoTUnreachable):
        p.step()
    p.mark_fault('down')
    c.err = None
    c.points = {'a': [[1000.0, 1.0], [1100.0, 3.0]]}
    assert p.step() == 1
    assert p.function_status()['fault'] is None


def test_retired_value_is_not_polled():
    c = FakeClient()
    c.points = {'a': [[1.0, 1.0]], 'b': [[1.0, 9.0]]}
    p = _poller(c, _rows(('a', 0), ('b', 1), removed=('b',)))
    p.step()
    assert [i['measurement_id'] for i in c.batches[0]] == ['a']
    assert [v for _, vals, _ in p.written for v in vals] == [0]


def test_no_values_defined_does_no_request():
    c = FakeClient()
    p = _poller(c, [])
    assert p.step() == 0 and c.batches == []


def test_old_child_without_data_batch_falls_back_per_channel():
    c = FakeClient()
    c.batch_missing = True
    c.points = {'a': [[1.0, 1.0]]}
    p = _poller(c, _rows(('a', 0)))
    assert p.step() == 1 and p._batch_ok is False


def test_dst_boundary_timestamps_keep_the_instant():
    """Epoch points are instants: a spring-forward gap in New York must not shift them."""
    before = wall_to_utc('2026-03-08 01:59:00', 'America/New_York')
    after = wall_to_utc('2026-03-08 03:00:00', 'America/New_York')
    c = FakeClient()
    c.points = {'a': [[before.timestamp(), 1.0], [after.timestamp(), 2.0]]}
    p = _poller(c, _rows(('a', 0)))
    p.step()
    t0 = p.written[0][1][0]['timestamp_utc']
    t1 = p.written[1][1][0]['timestamp_utc']
    assert (t1 - t0).total_seconds() == 60          # 1:59 EST -> 3:00 EDT is one minute
    assert iso_at(t1, 'America/New_York').endswith('-04:00')
    assert iso_at(t0, 'America/New_York').endswith('-05:00')


def test_module_factory_picks_by_mode():
    import importlib
    mod = importlib.import_module('aot.functions.custom_functions.device_remote_aot')
    legacy = mod.CustomModule(SimpleNamespace(custom_options='{"host":"h"}', unique_id='x'))
    assert not hasattr(legacy, 'loop') and not hasattr(legacy, 'listener')
    none = mod.CustomModule(SimpleNamespace(custom_options=None, unique_id='x'))
    assert not hasattr(none, 'listener')


# ------------------------------------------------------------------ DB: sync + panel
@pytest.fixture
def app_ctx():
    from flask import Flask
    from aot.aot_flask.extensions import db
    import aot.databases.models  # noqa: F401
    app = Flask(__name__)
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite://'
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    db.init_app(app)
    with app.app_context():
        db.create_all()
        yield db
        db.session.remove()
        db.drop_all()


def _device(db, opts):
    from aot.databases.models import CustomController
    c = CustomController(name='Sub', device='device_remote_aot', custom_options=json.dumps(opts))
    db.session.add(c)
    db.session.commit()
    return c


def _live(db, uid, removed=False):
    from aot.databases.models import DeviceMeasurements
    from aot.databases.models.measurement import INCLUDE_REMOVED_MEASUREMENTS
    rows = db.session.execute(
        db.select(DeviceMeasurements).where(DeviceMeasurements.device_id == uid)
        .execution_options(**{INCLUDE_REMOVED_MEASUREMENTS: removed})).scalars().all()
    return sorted(rows, key=lambda r: r.channel)


def test_sync_creates_values_no_children_and_map(app_ctx):
    from aot.databases.models import Input, Output
    db = app_ctx
    dev = _device(db, {'values_mode': 'owned'})
    counts = rav.sync_owned_values(dev, _manifest(*[_m(str(i)) for i in range(40)]))
    assert counts['created'] == 40
    assert len(_live(db, dev.unique_id)) == 40
    assert Input.query.count() == 0 and Output.query.count() == 0
    vm = json.loads(dev.custom_options)['value_map']
    assert set(vm.values()) == {'in-1,%d,input' % i for i in range(40)}


def test_vanished_value_retired_and_channels_not_reused(app_ctx):
    db = app_ctx
    dev = _device(db, {'values_mode': 'owned'})
    rav.sync_owned_values(dev, _manifest(_m('a'), _m('b')))
    counts = rav.sync_owned_values(dev, _manifest(_m('b'), _m('c')))
    assert counts['retired'] == 1 and counts['created'] == 1
    assert sorted(r.channel for r in _live(db, dev.unique_id, removed=True)) == [0, 1, 2]
    assert len(_live(db, dev.unique_id)) == 2


def test_unreadable_manifest_retires_nothing(app_ctx):
    db = app_ctx
    dev = _device(db, {'values_mode': 'owned'})
    rav.sync_owned_values(dev, _manifest(_m('a')))
    assert rav.sync_owned_values(dev, None) is None
    assert len(_live(db, dev.unique_id)) == 1


def test_save_carries_value_map_through_postsave(app_ctx):
    import importlib
    mod = importlib.import_module('aot.functions.custom_functions.device_remote_aot')
    db = app_ctx
    dev = _device(db, {'values_mode': 'owned', 'host': 'h'})
    post = {'values_mode': 'owned', 'host': 'h'}
    msgs = {'info': []}
    mod._sync_owned_values(msgs, dev, post, _manifest(_m('a')))
    assert len(post['value_map']) == 1
    # a later save drops non-form keys; _keep_stored restores them from presave
    new_post = {'host': 'h'}
    mod._keep_stored(post, new_post)
    assert new_post['values_mode'] == 'owned' and new_post['value_map'] == post['value_map']


def test_children_mode_save_does_not_define_values(app_ctx):
    import importlib
    mod = importlib.import_module('aot.functions.custom_functions.device_remote_aot')
    db = app_ctx
    dev = _device(db, {'host': 'h'})
    mod._sync_owned_values({'info': []}, dev, {'host': 'h'}, _manifest(_m('a')))
    assert _live(db, dev.unique_id, removed=True) == []


def test_picker_and_freshness_see_owned_values(app_ctx):
    from aot.utils.device_values import value_owning_devices
    db = app_ctx
    dev = _device(db, {'values_mode': 'owned'})
    rav.sync_owned_values(dev, _manifest(_m('a')))
    from unittest import mock
    with mock.patch('aot.utils.functions.device_module_names', return_value={'device_remote_aot'}):
        assert [d.unique_id for d in value_owning_devices()] == [dev.unique_id]


def test_panel_capabilities_read_owned_values(app_ctx):
    from unittest import mock

    from aot.utils.device_panel import capabilities as caps_mod
    db = app_ctx
    dev = _device(db, {'values_mode': 'owned', 'host': 'h'})
    rav.sync_owned_values(dev, _manifest(_m('a', name='Temp'), _m('b', name='Hum')))
    man = {'outputs': [], 'measurements': [_m('a', name='Temp'), _m('b', name='Hum')]}
    with mock.patch.object(caps_mod, 'manifest_for', lambda row, force=False: (man, True)):
        caps = caps_mod.capabilities_for(dev)
    assert {v['id'] for v in caps.values} == {'m_a', 'm_b'}
    unit, series, channel, measure = caps.binds['values']['m_a']
    assert series == dev.unique_id and measure == 'temperature'


def test_panel_state_reads_owned_series_and_freshness(app_ctx):
    from unittest import mock

    from aot.utils import timekit
    from aot.utils.device_panel import capabilities as caps_mod
    from aot.utils.device_panel import state as state_mod
    db = app_ctx
    dev = _device(db, {'values_mode': 'owned', 'host': 'h', 'values_period': 10})
    rav.sync_owned_values(dev, _manifest(_m('a')))
    man = {'outputs': [], 'measurements': [_m('a')]}
    with mock.patch.object(caps_mod, 'manifest_for', lambda row, force=False: (man, True)):
        caps = caps_mod.capabilities_for(dev)
    now = timekit.utc_now().timestamp()
    spec = caps.binds['values']['m_a']

    def fake_bulk(specs, past_sec=None):
        from aot.utils.influx import bulk_key
        return {bulk_key(*s): (now - 5, 21.5) for s in specs}
    with mock.patch('aot.utils.influx.query_last_values_bulk', fake_bulk):
        out, link = state_mod._remote_state(dev, caps, ['m_a'])
    assert spec[1] == dev.unique_id
    assert out['m_a']['v'] == 21.5 and out['m_a']['fresh'] is True
    assert link == {'linked': True, 'known': True}
    # older than three periods -> not fresh
    def old_bulk(specs, past_sec=None):
        from aot.utils.influx import bulk_key
        return {bulk_key(*s): (now - 300, 21.5) for s in specs}
    with mock.patch('aot.utils.influx.query_last_values_bulk', old_bulk):
        out, link = state_mod._remote_state(dev, caps, ['m_a'])
    assert out['m_a']['fresh'] is False
