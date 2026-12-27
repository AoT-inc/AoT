# coding=utf-8
"""Device runtime mixin + ensure_device_values (P1) and device consumers (P2)."""
import json
import threading
import time
from types import SimpleNamespace
from unittest import mock

import pytest

from aot.utils import device_runtime as dr


class _Dev(dr.DeviceRuntimeMixin):
    def __init__(self):
        self._device_runtime_init('dev-1')


# ---------------------------------------------------------------- runtime mixin
class TestRuntime:
    def test_listener_stops_within_two_seconds(self):
        d = _Dev()
        calls = []
        th = threading.Thread(target=d.run_device_listener,
                              args=(lambda: calls.append(1),), kwargs={'interval': 30})
        th.start()
        time.sleep(0.1)
        t0 = time.time()
        d.stop_function()
        th.join(timeout=2)
        assert not th.is_alive()
        assert time.time() - t0 < 2
        assert calls == [1]

    def test_step_error_is_fault_and_retried(self):
        d = _Dev()
        n = {'c': 0}

        def step():
            n['c'] += 1
            if n['c'] == 1:
                raise RuntimeError('boom')
            d.mark_ok()
            d.stop_function()

        d.run_device_listener(step, interval=0, error_backoff=0)
        assert n['c'] == 2
        st = d.function_status()
        assert st['link_ok'] is True and st['fault'] is None

    def test_status_before_any_exchange_is_not_ok(self):
        assert _Dev().function_status()['link_ok'] is False

    def test_fault_state(self):
        d = _Dev()
        d.mark_ok()
        d.mark_fault('timeout')
        st = d.function_status()
        assert st['link_ok'] is False and st['fault'] == 'timeout'

    def test_write_values_skips_none_and_uses_device_id(self):
        d = _Dev()
        got = []
        d._dr_writer = lambda uid, vals: got.append((uid, vals))
        n = d.write_values({0: {'measurement': 'x', 'unit': 'y', 'value': 1.5},
                            1: {'measurement': 'x', 'unit': 'y', 'value': None}})
        assert n == 1
        assert got == [('dev-1', {0: {'measurement': 'x', 'unit': 'y', 'value': 1.5}})]
        assert d.function_status()['link_ok'] is True

    def test_write_values_nothing_to_write(self):
        d = _Dev()
        d._dr_writer = mock.Mock()
        assert d.write_values({}) == 0
        d._dr_writer.assert_not_called()

    def test_runtime_uses_no_naive_clock(self):
        import ast
        import pathlib
        src = pathlib.Path(dr.__file__).read_text()
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, ast.Attribute) and node.attr in ('utcnow', 'today'):
                pytest.fail('naive clock used')


# ---------------------------------------------------------- ensure_device_values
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
        yield app, db
        db.session.remove()
        db.drop_all()


def _device(db):
    from aot.databases.models import CustomController
    c = CustomController()
    c.name = 'd'
    c.device = 'some_device'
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


def S(key, name=None, unit='C'):
    return {'key': key, 'name': name or key, 'measurement': 'temperature', 'unit': unit}


class TestEnsureValues:
    def test_creates_rows_owned_by_device(self, app_ctx):
        _, db = app_ctx
        dev = _device(db)
        out = dr.ensure_device_values(dev, [S('a'), S('b')])
        assert out['created'] == 2
        rows = _live(db, dev.unique_id)
        assert [r.channel for r in rows] == [0, 1]
        assert len(json.loads(dev.custom_options)['value_map']) == 2

    def test_second_run_is_idempotent(self, app_ctx):
        _, db = app_ctx
        dev = _device(db)
        dr.ensure_device_values(dev, [S('a'), S('b')])
        out = dr.ensure_device_values(dev, [S('a'), S('b')])
        assert out == {'created': 0, 'updated': 0, 'revived': 0, 'retired': 0, 'skipped': 0}

    def test_append_only_channels_and_retire(self, app_ctx):
        _, db = app_ctx
        dev = _device(db)
        dr.ensure_device_values(dev, [S('a'), S('b')])
        out = dr.ensure_device_values(dev, [S('b'), S('c')])
        assert out['retired'] == 1 and out['created'] == 1
        live = _live(db, dev.unique_id)
        assert [r.channel for r in live] == [1, 2]          # b keeps 1, c gets 2 (not 0)
        every = _live(db, dev.unique_id, removed=True)
        assert [r.channel for r in every] == [0, 1, 2]
        assert every[0].removed_at is not None

    def test_vanished_value_returning_is_revived_same_row(self, app_ctx):
        _, db = app_ctx
        dev = _device(db)
        dr.ensure_device_values(dev, [S('a')])
        uid = _live(db, dev.unique_id)[0].unique_id
        dr.ensure_device_values(dev, [])
        assert _live(db, dev.unique_id) == []
        out = dr.ensure_device_values(dev, [S('a')])
        assert out['revived'] == 1 and out['created'] == 0
        assert _live(db, dev.unique_id)[0].unique_id == uid

    def test_rename_updates_in_place(self, app_ctx):
        _, db = app_ctx
        dev = _device(db)
        dr.ensure_device_values(dev, [S('a', 'old')])
        out = dr.ensure_device_values(dev, [S('a', 'new', unit='F')])
        assert out['updated'] == 1
        r = _live(db, dev.unique_id)[0]
        assert r.name == 'new' and r.unit == 'F'

    def test_cap_skips_extra_values(self, app_ctx):
        _, db = app_ctx
        dev = _device(db)
        out = dr.ensure_device_values(dev, [S(str(i)) for i in range(5)], limit=3)
        assert out['created'] == 3 and out['skipped'] == 2

    def test_cap_read_from_custom_options(self, app_ctx):
        _, db = app_ctx
        dev = _device(db)
        dev.custom_options = json.dumps({'value_limit': 1})
        out = dr.ensure_device_values(dev, [S('a'), S('b')])
        assert out['created'] == 1 and out['skipped'] == 1

    def test_other_custom_options_survive(self, app_ctx):
        _, db = app_ctx
        dev = _device(db)
        dev.custom_options = json.dumps({'values_mode': 'owned'})
        dr.ensure_device_values(dev, [S('a')])
        assert json.loads(dev.custom_options)['values_mode'] == 'owned'

    def test_duplicate_keys_in_specs_create_once(self, app_ctx):
        _, db = app_ctx
        dev = _device(db)
        out = dr.ensure_device_values(dev, [S('a'), S('a')])
        assert out['created'] == 1


# ------------------------------------------------------------------- P2 consumers
class TestConsumers:
    def test_picker_label_device_vs_function(self, app_ctx):
        from aot.aot_flask.utils import utils_general as ug
        _, db = app_ctx
        dev = _device(db)
        fn = _device(db)
        fn.device = 'plain_function'
        db.session.commit()
        dr.ensure_device_values(dev, [S('a')])
        with mock.patch('aot.utils.functions.device_module_names',
                        return_value={'some_device'}):
            ch_dev = ug.form_function_choices([], dev, {}, {})
            from aot.databases.models import DeviceMeasurements
            row = DeviceMeasurements(device_id=fn.unique_id, channel=0,
                                     measurement='temperature', unit='C', name='n')
            db.session.add(row)
            db.session.commit()
            ch_fn = ug.form_function_choices([], fn, {}, {})
        assert ch_dev and ch_dev[0]['item'].startswith('[Device ')
        assert ch_fn and ch_fn[0]['item'].startswith('[Function ')

    def test_freshness_threshold_accepts_row_without_period(self):
        from aot.tools.aot_data_tool_service import AoTDataToolService as M
        period, thr = M._freshness_threshold(SimpleNamespace())
        assert period is None and thr == M._FRESHNESS_MIN_AGE_S

    def test_value_owning_devices_skips_empty_containers(self, app_ctx):
        from aot.utils.device_values import value_owning_devices
        _, db = app_ctx
        full, empty = _device(db), _device(db)
        dr.ensure_device_values(full, [S('a')])
        with mock.patch('aot.utils.functions.device_module_names',
                        return_value={'some_device'}):
            ids = {d.unique_id for d in value_owning_devices()}
            one = value_owning_devices(empty.unique_id)
        assert ids == {full.unique_id} and one == []
