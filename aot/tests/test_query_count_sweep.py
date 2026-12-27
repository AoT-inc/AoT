# -*- coding: utf-8 -*-
"""Query-count guards for the 2026-12 sweep: answers unchanged, round trips fixed.

Each test pins how many SQL statements / InfluxDB queries a path makes for a
fixture with several rows, so it cannot slide back to one query per row, and
checks the answer against the per-row path on the same data.
"""
import os
import re
import sys
from types import SimpleNamespace

sys.path.append(
    os.path.abspath(os.path.join(os.path.realpath(__file__), '../../..')))


# --------------------------------------------------------------------------
# Energy usage page: seconds on per output channel (`return_output_usage`)
# --------------------------------------------------------------------------

# (device_id, channel, source_id, age_seconds, seconds_on). Several series per
# channel (source tags) so the per-series SUM tables have to be added up.
_POINTS = [
    ('o1', '0', 'user', 100, 3600.0), ('o1', '0', 'fn', 200, 4.25),
    ('o1', '0', 'user', 700000, 1800.5), ('o1', '1', 'ai', 50, 60.0),
    ('o2', '0', 'user', 3000000, 7200.0), ('o2', '0', 'user', 10, 0.125),
    ('o3', '0', 'fn', 20000000, 99.0), ('o3', '0', 'fn', 90000, 12.0),
    ('o4', '0', 'user', 10, 5.0),  # not asked for: must not leak in
]


def _fake_client(calls):
    """InfluxDBClient stand-in that evaluates the Flux filters it is given."""

    class _Api:
        def query(self, q):
            calls.append(q)
            m = re.search(r'range\(start: -(\d+)(s|d)\)', q)
            span = int(m.group(1)) * (86400 if m.group(2) == 'd' else 1)
            devs = set(re.findall(r'r\["device_id"\] == "([^"]+)"', q))
            ch = re.search(r'r\["channel"\] == "([^"]+)"', q)
            tables = {}
            for dev, c, src, age, val in _POINTS:
                if dev not in devs or age > span or (ch and c != ch.group(1)):
                    continue
                tables.setdefault((dev, c, src), 0)
                tables[(dev, c, src)] += val
            return [SimpleNamespace(records=[SimpleNamespace(values={
                        'device_id': d, 'channel': c, 'source_id': s, '_value': v})])
                    for (d, c, s), v in sorted(tables.items())]

    class _Client:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def query_api(self):
            return _Api()

    return _Client


def _patch_influx(monkeypatch, calls, version='2', on_now=None):
    from aot.utils import influx
    settings = SimpleNamespace(
        measurement_db_name='influxdb', measurement_db_version=version,
        measurement_db_host='influxdb', measurement_db_port=8086,
        measurement_db_user='u', measurement_db_password='p',
        measurement_db_dbname='aot', measurement_db_retention_policy='autogen')
    monkeypatch.setattr(influx, 'InfluxDBClient', _fake_client(calls))
    monkeypatch.setattr(influx, '_misc_settings', lambda: settings)
    monkeypatch.setattr(
        influx, 'db_retrieve_table_daemon',
        lambda table, **kw: settings if kw.get('entry')
        else SimpleNamespace(unique_id=kw.get('unique_id')))
    state_calls = []

    class _Daemon:
        def output_state(self, oid, output_channel=0):
            state_calls.append((oid, output_channel))
            return 'on' if (on_now or {}).get((oid, output_channel)) else 'off'

        def output_sec_currently_on(self, oid, output_channel=0):
            return on_now[(oid, output_channel)]

    monkeypatch.setattr(influx, 'DaemonControl', _Daemon)
    return influx, state_calls


_WINDOWS = (86400, 604800, 2629743, 0, 31556926)  # 0 = full history, as for day-of-month
_PAIRS = [('o1', 0), ('o1', 1), ('o2', 0), ('o3', 0)]


def test_output_sec_on_many_matches_per_pair(monkeypatch):
    on_now = {('o2', 0): 900000.0}  # on right now, longer than the 1 d / 1 w windows
    calls = []
    influx, _ = _patch_influx(monkeypatch, calls, on_now=on_now)
    expected = {p: {w: influx.output_sec_on(p[0], w, output_channel=p[1]) for w in _WINDOWS}
                for p in _PAIRS}
    assert len(calls) == len(_PAIRS) * len(_WINDOWS)

    calls.clear()
    got = influx.output_sec_on_many(_PAIRS, _WINDOWS)
    assert got == expected
    assert got[('o1', 0)][86400] == 3604.25          # series added, old point outside 1 d
    assert got[('o2', 0)][86400] == 86400 + 0.125     # currently-on part capped at the window
    assert got[('o3', 0)][0] == 111.0                 # 0 → full history, like query_flux


def test_output_sec_on_many_round_trips_do_not_grow_with_rows(monkeypatch):
    calls = []
    influx, state_calls = _patch_influx(monkeypatch, calls)
    influx.output_sec_on_many(_PAIRS, _WINDOWS)
    assert len(calls) == len(_WINDOWS)                # one query per window, not per pair
    assert len(state_calls) == len(_PAIRS)            # one daemon state call per pair
    assert all('contains(' not in q for q in calls)   # filter stays pushed down (#868)


def test_output_sec_on_many_defers_when_not_v2(monkeypatch):
    calls = []
    influx, _ = _patch_influx(monkeypatch, calls, version='1')
    assert influx.output_sec_on_many(_PAIRS, _WINDOWS) is None
    assert calls == []


def _usage_fixture():
    outputs = [SimpleNamespace(unique_id=o, output_type='relay') for o in ('o1', 'o2', 'o3')]
    channels = [SimpleNamespace(output_id=o, channel=c, unique_id=f'{o}-{c}')
                for o, c in (('o1', 0), ('o1', 1), ('o2', 0), ('o3', 0))]
    opts = {o.unique_id: {c.channel: {'amps': 2.0} for c in channels
                          if c.output_id == o.unique_id} for o in outputs}
    dict_outputs = {'relay': {'channels_dict': {0: {'types': ['on_off']}}}}
    misc = SimpleNamespace(output_usage_dayofmonth=15, output_usage_volts=220.0,
                           output_usage_cost=0.1)
    reads = []

    class _Query:
        def all(self):
            reads.append('all')
            return list(channels)

        def filter(self, cond):
            reads.append('filter')
            return SimpleNamespace(all=lambda: [c for c in channels if c.output_id == cond])

    table = SimpleNamespace(output_id=None, query=_Query())
    # `table.output_id == x` in the old per-output code compared the column to the
    # id; with a plain attribute that is `None == x` → False, so hand it the id.
    table.output_id = _Eq()
    return dict_outputs, misc, outputs, table, opts, reads


class _Eq:
    def __eq__(self, other):
        return other


def test_return_output_usage_same_answer_fixed_round_trips(monkeypatch):
    from aot.utils import tools
    calls = []
    influx, _ = _patch_influx(monkeypatch, calls)
    monkeypatch.setattr(tools, 'output_sec_on', influx.output_sec_on)
    monkeypatch.setattr(tools, 'output_sec_on_many', influx.output_sec_on_many)

    dict_outputs, misc, outputs, table, opts, reads = _usage_fixture()
    got = tools.return_output_usage(dict_outputs, misc, outputs, table, opts)
    assert reads == ['all']                  # one channel-table read, not one per output
    # One Influx query per distinct window. The month window is "days since the
    # usage day", so on some dates it equals the 1-day or 1-week window and the
    # batched query shares it (12-22 with day 15 = 7 days = the week window).
    assert 1 <= len(calls) <= 5

    # Per-row path on the same data: force the fallback.
    calls.clear()
    monkeypatch.setattr(tools, 'output_sec_on_many', lambda *a, **k: None)
    want = tools.return_output_usage(dict_outputs, misc, outputs, table, opts)
    assert len(calls) == 4 * 5
    assert got == want
    assert list(got) == list(want)
    assert got['o1']['o1-0']['1d']['hours_on'] == 3604.25 / 3600


# --------------------------------------------------------------------------
# SQL-backed fixtures (in-memory SQLite) and a statement counter
# --------------------------------------------------------------------------
import contextlib  # noqa: E402

import pytest  # noqa: E402


@pytest.fixture
def sqldb():
    from flask import Flask
    from aot.aot_flask.extensions import db
    app = Flask(__name__)
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite://'
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    db.init_app(app)
    with app.app_context():
        db.create_all()
        yield db
        db.session.remove()
        db.drop_all()


@contextlib.contextmanager
def _count_sql(db):
    from sqlalchemy import event
    seen = []

    def _hook(conn, cursor, statement, *a):
        seen.append(statement)
    event.listen(db.engine, 'before_cursor_execute', _hook)
    try:
        yield seen
    finally:
        event.remove(db.engine, 'before_cursor_execute', _hook)


_DICT_OUTPUTS = {
    'relay': {'output_types': ['on_off'],
              'channels_dict': {0: {'measurements': [0], 'types': ['on_off']}},
              'custom_channel_options': [
                  {'id': 'amps', 'type': 'float', 'default_value': 0.5},
                  {'id': 'mode', 'type': 'select', 'cast_value': 'integer', 'default_value': '2'}]},
    'pwm': {'output_types': ['pwm'],
            'channels_dict': {0: {'measurements': [0], 'types': ['pwm']}}},
}


def _outputs(db, n=4):
    from aot.databases.models import Conversion, DeviceMeasurements, Output, OutputChannel
    Conversion(unique_id='cv-1', convert_unit_from='s', convert_unit_to='min',
               equation='x/60').save()
    outs = []
    for i in range(n):
        typ = 'pwm' if i == n - 1 else 'relay'
        o = Output(unique_id=f'out-{i}', name=f'출력 {i}', output_type=typ)
        o.save()
        outs.append(o)
        OutputChannel(unique_id=f'ch-{i}', output_id=o.unique_id, channel=0,
                      name=f'채널 {i}',
                      custom_options='{"amps": 1.5}' if i == 0 else None).save()
        DeviceMeasurements(unique_id=f'dm-{i}', device_id=o.unique_id, channel=0,
                           name=f'측정 {i}', unit='s', measurement='duration_time',
                           conversion_id='cv-1' if i == 1 else '').save()
    return outs


def _per_output_reference(outs, include_channel_id_in_value=True, only=None):
    """The pre-sweep loop: one channel query per output, per-row measurement reads."""
    from aot.aot_flask.utils import utils_general as ug
    from aot.databases.models import OutputChannel
    choices = []
    for o in outs:
        if only and not only(o):
            continue
        chans = OutputChannel.query.filter(OutputChannel.output_id == o.unique_id).all()
        choices = ug.form_output_channel_measurement_choices(
            choices, o, chans, _DICT_OUTPUTS, {}, {},
            include_channel_id_in_value=include_channel_id_in_value)
    return choices


def test_output_channel_measurement_choices_fixed_queries(sqldb):
    from aot.aot_flask.utils import utils_general as ug
    from aot.databases.models import OutputChannel
    outs = _outputs(sqldb)
    want = _per_output_reference(outs)
    with _count_sql(sqldb) as seen:
        got = ug.choices_outputs_channels_measurements(outs, OutputChannel, _DICT_OUTPUTS, {}, {})
    assert got == want and len(got) == 4
    assert len(seen) == 3   # channels, measurements, conversions — not 1 + 2 per output


def test_output_pwm_choices_fixed_queries(sqldb):
    from aot.aot_flask.utils import utils_general as ug
    from aot.databases.models import OutputChannel
    outs = _outputs(sqldb, n=5)
    for o in outs[:3]:
        o.output_type = 'pwm'
    sqldb.session.commit()
    want = _per_output_reference(outs, include_channel_id_in_value=False,
                                 only=lambda o: o.output_type == 'pwm')
    with _count_sql(sqldb) as seen:
        got = ug.choices_outputs_pwm(outs, OutputChannel, _DICT_OUTPUTS, {}, {})
    assert got == want and len(got) == 4
    assert len(seen) == 3


def test_output_channel_option_defaults_one_output_read(sqldb):
    from aot.databases.models import OutputChannel
    from aot.utils.system_pi import parse_custom_option_values_output_channels_json
    _outputs(sqldb)
    chans = OutputChannel.query.all()
    with _count_sql(sqldb) as seen:
        got = parse_custom_option_values_output_channels_json(
            chans, dict_controller=_DICT_OUTPUTS, key_name='custom_channel_options')
    assert len(seen) == 1   # one read of the output table, not one per channel
    assert got['out-0'][0] == {'amps': 1.5, 'mode': 2}      # saved value kept, default filled
    assert got['out-1'][0] == {'amps': 0.5, 'mode': 2}
    assert got['out-3'] == {}                                # type without channel options


@pytest.mark.parametrize('kind', ['input', 'function'])
def test_channel_option_defaults_one_device_read(sqldb, kind):
    from aot.databases.models import CustomController, Input, InputChannel
    from aot.databases.models.controller import FunctionChannel
    from aot.utils import system_pi
    model, chan, idattr, parse = {
        'input': (Input, InputChannel, 'input_id',
                  system_pi.parse_custom_option_values_input_channels_json),
        'function': (CustomController, FunctionChannel, 'function_id',
                     system_pi.parse_custom_option_values_function_channels_json),
    }[kind]
    for i in range(3):
        model(unique_id=f'd-{i}', name=f'장치 {i}', device='typ' if i < 2 else 'bare').save()
        chan(**{idattr: f'd-{i}'}, channel=0,
             custom_options='{"gain": 3}' if i == 0 else '').save()
    chan(**{idattr: 'gone'}, channel=0).save()          # device row deleted: skipped as before
    dict_controller = {'typ': {'custom_channel_options': [
        {'id': 'gain', 'type': 'float', 'default_value': 1.0},
        {'id': 'mode', 'type': 'select', 'cast_value': 'float', 'default_value': '0.5'}]}}
    rows = chan.query.all()
    with _count_sql(sqldb) as seen:
        got = parse(rows, dict_controller=dict_controller, key_name='custom_channel_options')
    assert len(seen) == 1
    assert got['d-0'][0] == {'gain': 3, 'mode': 0.5}
    assert got['d-1'][0] == {'gain': 1.0, 'mode': 0.5}
    assert got['d-2'] == {} and got['gone'] == {}


# --------------------------------------------------------------------------
# Schedule list: location names (`routes_scheduler._resolve_target_names`)
# --------------------------------------------------------------------------

def test_schedule_target_names_match_per_id(sqldb):
    from aot.aot_flask import routes_scheduler as rs
    from aot.databases.models import GeoMap, Input, Output
    from aot.tests.geo.test_device_location import MAP, _named, _poly, _shape
    GeoMap(unique_id=MAP, name='지도').save()
    _shape('sh-1', 'zone', _named(_poly(37.0, 127.0, 37.1, 127.1), '1구역'))
    _shape('sh-2', 'zone', _poly(37.0, 127.0, 37.1, 127.1))     # no name → falls through
    Output(unique_id='sh-2', name='같은 id 출력').save()
    Output(unique_id='o-1', name='펌프').save()
    Output(unique_id='o-2', name='').save()
    Input(unique_id='i-1', name='온도').save()
    ids = ['sh-1', 'sh-2', 'o-1', 'o-2', 'i-1', 'gone', 'none', '', None, 'o-1']
    want = {i: rs._resolve_target_name(i) for i in ids}
    with _count_sql(sqldb) as seen:
        got = rs._resolve_target_names(ids)
    assert {i: got.get(i) for i in ids} == want
    assert want['sh-1'] == '1구역' and want['sh-2'] == '같은 id 출력' and want['i-1'] == '온도'
    assert len(seen) == 3   # shapes, outputs, inputs — not up to 3 per row


# --------------------------------------------------------------------------
# Farm clock read once per GET request (`timekit._farm_tz_once`)
# --------------------------------------------------------------------------

@pytest.mark.parametrize('zone', ['America/New_York', 'Asia/Seoul'])
def test_farm_clock_read_once_per_get(monkeypatch, zone):
    import datetime
    from flask import Flask
    from aot.utils import timekit
    reads = []

    def _name():
        reads.append(1)
        return zone
    monkeypatch.setattr(timekit, '_system_tz_name', _name)
    app = Flask(__name__)
    # 2026-03-08 07:30Z is 02:30 EST → the US spring-forward hour; 06:30Z is before it.
    before = datetime.datetime(2026, 3, 8, 6, 30, tzinfo=datetime.timezone.utc)
    after = datetime.datetime(2026, 3, 8, 7, 30, tzinfo=datetime.timezone.utc)
    with app.test_request_context('/scheduler', method='GET'):
        got = [timekit.to_tz(t, timekit.FARM).isoformat() for t in (before, after) * 3]
        assert timekit.resolve_tz('none')[0].zone == zone   # '' / 'none' fall back to the same read
    assert len(reads) == 1
    reads.clear()
    want = [timekit.to_tz(t, timekit.FARM).isoformat() for t in (before, after) * 3]
    assert got == want                                      # same answers as reading each time
    assert len(reads) == 6                                  # outside a request: no cache
    if zone == 'America/New_York':
        assert got[:2] == ['2026-03-08T01:30:00-05:00', '2026-03-08T03:30:00-04:00']
    reads.clear()
    with app.test_request_context('/settings/general', method='POST'):
        timekit.to_tz(before, timekit.FARM)
        timekit.to_tz(before, timekit.FARM)
    assert len(reads) == 2                                  # a POST may change the zone: no cache


# --------------------------------------------------------------------------
# /data_batch 'last' items (`routes_general._run_last_jobs`)
# --------------------------------------------------------------------------

def _jobs():
    # (index, unique_id, unit, channel, measurement, period)
    return [(0, 'in-1', 'C', 0, 'temperature', '600'),
            (1, 'in-2', 'C', 1, 'temperature', '600'),
            (2, 'in-3', '%', 0, 'humidity', '600'),
            (3, 'in-4', 'C', None, 'temperature', '600'),   # no channel: per-item may match more
            (4, 'in-5', 'C', 0, None, '600'),               # no measure: same
            (5, 'in-6', 'C', 0, 'temperature', '0')]        # unbounded: never in the bulk query


def _run(monkeypatch, bulk, ran):
    from aot.aot_flask import routes_general as rg
    per_item = []
    monkeypatch.setattr(rg, 'query_last_values_bulk_status', lambda specs, past_sec: (bulk, ran))
    monkeypatch.setattr(rg, '_query_last_value',
                        lambda uid, *a: per_item.append(uid) or [1.0, 7.0])
    results = [None] * 6
    rg._run_last_jobs(_jobs(), results)
    return results, sorted(per_item)


def test_last_jobs_quiet_series_not_asked_again(monkeypatch):
    from aot.utils.influx import bulk_key
    bulk = {bulk_key('C', 'in-1', 0, 'temperature'): [100.0, 21.5]}
    results, per_item = _run(monkeypatch, bulk, ran=True)
    assert results[0] == [100.0, 21.5]
    assert results[1] is None and results[2] is None       # ran, no point: "no value"
    assert per_item == ['in-4', 'in-5', 'in-6']            # only where per-item could differ


def test_last_jobs_failed_bulk_still_falls_back(monkeypatch):
    results, per_item = _run(monkeypatch, {}, ran=False)
    assert per_item == ['in-1', 'in-2', 'in-3', 'in-4', 'in-5', 'in-6']
    assert results == [[1.0, 7.0]] * 6


def test_last_params_without_conversion_no_lookup(sqldb):
    from aot.aot_flask import routes_general as rg
    from aot.databases.models import DeviceMeasurements
    for i in range(3):
        DeviceMeasurements(unique_id=f'm-{i}', device_id=f'in-{i}', channel=i, unit='C',
                           measurement='temperature', conversion_id='' if i else None).save()
    meas, conv = rg._prefetch_last_metadata(['m-0', 'm-1', 'm-2'])
    with _count_sql(sqldb) as seen:
        got = [rg._resolve_last_params(f'm-{i}', meas, conv) for i in range(3)]
    assert seen == []
    assert got == [('C', 0, 'temperature'), ('C', 1, 'temperature'), ('C', 2, 'temperature')]


# --------------------------------------------------------------------------
# Map device list coordinates (`timekit.resolve_coords_many`)
# --------------------------------------------------------------------------

def _placed_devices(sqldb):
    from aot.aot_flask.geo.device_placement import MARKER_TYPE
    from aot.databases.models import GeoMap, GeoShape, Input, Output
    from aot.tests.geo.test_device_location import DEV, MAP, _bind, _named, _poly, _pt, _shape
    GeoMap(unique_id=MAP, name='지도').save()
    _shape('site-1', 'site', _named(_poly(37.0, 127.0, 37.1, 127.1), '대지'),
           timezone='Asia/Seoul')
    Output(unique_id=DEV, name='출력').save()
    _shape('mk-1', MARKER_TYPE, _pt(37.01, 127.01))
    _bind('shape', 'mk-1', 'marker')
    for i in range(3):
        did = f'out-m{i}'
        Output(unique_id=did, name=f'출력 {i}').save()
        _shape(f'mk-o{i}', MARKER_TYPE, _pt(37.02 + i / 100, 127.03))
        _bind('shape', f'mk-o{i}', 'marker', dev=did)
    Input(unique_id='in-unplaced', name='센서', device='X').save()
    Output(unique_id='out-unplaced', name='출력 x').save()
    return ([Output.query.filter_by(unique_id=d).first()
             for d in (DEV, 'out-m0', 'out-m1', 'out-m2', 'out-unplaced')]
            + [Input.query.filter_by(unique_id='in-unplaced').first(),
               GeoShape.query.filter_by(unique_id='site-1').first(), None])


def test_resolve_coords_many_matches_per_row(sqldb):
    from aot.utils import timekit as tk
    rows = _placed_devices(sqldb)
    want = [tk.resolve_coords(r) for r in rows]
    with _count_sql(sqldb) as seen_many:
        got = tk.resolve_coords_many(rows)
    assert [tuple(c) + (c.basis,) for c in got] == [tuple(c) + (c.basis,) for c in want]
    assert got[0][2] == tk.SOURCE_INHERITED and got[0][:2] == (37.01, 127.01)

    # Round trips do not grow with the number of placed devices.
    with _count_sql(sqldb) as seen_one:
        tk.resolve_coords_many(rows[:1] + rows[4:6])
    assert len(seen_many) == len(seen_one)


# --------------------------------------------------------------------------
# Pages that map every measurement to its unit: one conversion read
# (/live, /graph-async, /input). Real app on the test DB, rendering mocked.
# --------------------------------------------------------------------------
import unittest  # noqa: E402
import uuid  # noqa: E402
from unittest import mock  # noqa: E402


class TestMeasurementUnitPages(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from aot.tests._live_db_guard import refuse_live_db
        refuse_live_db()
        from aot.aot_flask.app import create_app
        cls.app = create_app()
        cls.app.config['WTF_CSRF_ENABLED'] = False
        cls.app.config['TESTING'] = True
        cls.ctx = cls.app.app_context()
        cls.ctx.push()

    @classmethod
    def tearDownClass(cls):
        cls.ctx.pop()

    def setUp(self):
        from aot.aot_flask.extensions import db
        from aot.databases.models import Conversion, DeviceMeasurements, Role, User
        self.tag = 'zz_qc_' + uuid.uuid4().hex[:6]
        role = Role(name=self.tag, edit_settings=True, edit_controllers=True,
                    view_settings=True, view_stats=True, view_logs=True,
                    edit_users=False)
        db.session.add(role)
        db.session.commit()
        user = User(name=self.tag, role_id=role.id, is_enabled=True)
        db.session.add(user)
        self.conv = Conversion(unique_id=self.tag + '-cv', convert_unit_from='C',
                               convert_unit_to='F', equation='x*1.8+32')
        db.session.add(self.conv)
        self.meas = []
        for i in range(4):
            m = DeviceMeasurements(unique_id=f'{self.tag}-m{i}', device_id=f'{self.tag}-d',
                                   channel=i, unit='C', measurement='temperature',
                                   conversion_id=self.conv.unique_id if i % 2 else '')
            self.meas.append(m)
        db.session.add_all(self.meas)
        from aot.databases.models import DisplayOrder
        self.made_order = None
        if DisplayOrder.query.first() is None:   # the pages read this row; the test DB may lack it
            self.made_order = DisplayOrder()
            db.session.add(self.made_order)
        db.session.commit()
        self.user_id = user.get_id()
        self.client = self.app.test_client()

    def tearDown(self):
        from aot.aot_flask.extensions import db
        from aot.databases.models import Conversion, DeviceMeasurements, Role, User
        db.session.rollback()
        DeviceMeasurements.query.filter(
            DeviceMeasurements.unique_id.like(self.tag + '%')).delete(synchronize_session=False)
        Conversion.query.filter(Conversion.unique_id == self.tag + '-cv').delete()
        User.query.filter(User.name == self.tag).delete()
        Role.query.filter(Role.name == self.tag).delete()
        if self.made_order is not None:
            from aot.databases.models import DisplayOrder
            DisplayOrder.query.filter(DisplayOrder.id == self.made_order.id).delete()
        db.session.commit()
        db.session.remove()

    def _get(self, path, module):
        from flask import g
        from sqlalchemy import event
        from aot.aot_flask.extensions import db
        for name in ('_aot_scope_cache', '_login_user'):
            if hasattr(g, name):
                delattr(g, name)
        with self.client.session_transaction() as sess:
            sess['_user_id'] = self.user_id
            sess['_fresh'] = True
        seen, ctx = [], {}

        def _hook(conn, cursor, statement, *a):
            if 'FROM conversion' in statement:
                seen.append(statement)

        def _render(template, **kw):
            ctx.update(kw)
            return '<html></html>'
        event.listen(db.engine, 'before_cursor_execute', _hook)
        try:
            with mock.patch(f'aot.aot_flask.{module}.render_template', side_effect=_render):
                resp = self.client.get(path)
        finally:
            event.remove(db.engine, 'before_cursor_execute', _hook)
        self.assertEqual(resp.status_code, 200, path)
        return seen, ctx

    def _expect_units(self, units):
        for i, m in enumerate(self.meas):
            self.assertEqual(units[m.unique_id], 'F' if i % 2 else 'C')

    def test_live_reads_conversions_once(self):
        seen, ctx = self._get('/live', 'routes_page')
        self.assertEqual(len(seen), 1)
        self._expect_units(ctx['dict_measure_units'])

    def test_graph_async_reads_conversions_once(self):
        seen, ctx = self._get('/graph-async', 'routes_page')
        self.assertLessEqual(len(seen), 1 + 1)   # this loop's one read + choices prefetch
        self._expect_units(ctx['dict_measure_units'])

    def test_input_page_reads_conversions_once(self):
        seen, ctx = self._get('/input', 'routes_input')
        units = ctx['dict_measure_units']
        units = getattr(units, 'value', units)
        self._expect_units(units)
        self.assertLessEqual(len(seen), 2)       # unit map + output choices prefetch


# --------------------------------------------------------------------------
# Device timeline (`routes_ai_api.get_device_timeline`)
# --------------------------------------------------------------------------

def test_device_timeline_jobs_in_one_query(sqldb, monkeypatch):
    import datetime
    import json
    from flask import current_app
    from aot.aot_flask import routes_ai_api as api
    from aot.databases.models import Output, SchedulerJobMeta
    from aot.utils import influx
    t0 = datetime.datetime(2026, 12, 20, 1, 0)
    for i in range(4):
        Output(unique_id=f'o-{i}', name=f'출력 {i}').save()
        for k in range(i):          # o-1: 1 job, o-2: 2 jobs, o-3: 3 jobs
            SchedulerJobMeta(action_type='output', target_id=f'o-{i}', state='PENDING',
                             schedule_time=t0 + datetime.timedelta(hours=k)).save()
    SchedulerJobMeta(action_type='output', target_id='o-1', state='DONE',
                     schedule_time=t0).save()
    scoped = []
    monkeypatch.setattr(api, 'get_device_runtime',
                        lambda did, hours: scoped.append(influx._SCOPE_MISC.get() is not None) or [])
    monkeypatch.setattr(api, '_', lambda s: s)
    view = api.get_device_timeline.__wrapped__
    with current_app.test_request_context('/api/scheduler/device_timeline?hours=24'):
        with _count_sql(sqldb) as seen:
            body = json.loads(view().get_data())
    jobs = [s for s in seen if 'FROM scheduler_jobs_meta' in s]
    assert len(jobs) == 1                       # not one per device
    assert scoped == [True] * 4                 # settings read once for all runtime reads
    assert [g['id'] for g in body['groups']] == ['o-0', 'o-1', 'o-2', 'o-3']
    per = [i['group'] for i in body['items']]
    assert per == ['o-1', 'o-2', 'o-2', 'o-3', 'o-3', 'o-3']


# --------------------------------------------------------------------------
# Note list tag names (`routes_page.inject_functions`)
# --------------------------------------------------------------------------

def test_note_tag_names_looked_up_once_per_get(monkeypatch):
    from flask import Flask
    from aot.aot_flask import routes_page
    from aot.aot_flask.utils import utils_notes
    calls = []
    monkeypatch.setattr(utils_notes, 'get_note_tag_from_unique_id',
                        lambda t: calls.append(t) or f'#{t}')
    inject = routes_page.inject_functions.__wrapped__
    app = Flask(__name__)
    with app.test_request_context('/notes', method='GET'):
        for _note in range(3):                       # 3 notes, each rendering its tag twice
            fn = inject()['get_note_tag_from_unique_id']
            got = [fn('t-1'), fn('t-1'), fn('t-2'), fn('t-2'), fn('')]
    assert got == ['#t-1', '#t-1', '#t-2', '#t-2', '#']
    assert calls == ['t-1', 't-2', '']
    calls.clear()
    with app.test_request_context('/notes', method='POST'):
        inject()['get_note_tag_from_unique_id']('t-1')
        inject()['get_note_tag_from_unique_id']('t-1')
    assert calls == ['t-1', 't-1']                   # no cache outside GET
