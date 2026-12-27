# coding=utf-8
"""MAVLink vehicle device (stage 1, read-only telemetry): decoding, gating, throttle, link state.

No pymavlink, no network: messages are tiny duck-typed fakes. One optional test pins the field
names against the real library when it is installed.
"""
import ast
import importlib.util
import os
import pathlib
import queue as queue_mod
import re
import time
from unittest.mock import patch

import pytest

from aot.config_devices_units import MEASUREMENTS, UNITS
from aot.functions.custom_functions import device_mavlink_vehicle as dev_mod
from aot.inputs import mavlink_vehicle as mv

_ROOT = pathlib.Path(__file__).resolve().parents[2]


class Msg:
    def __init__(self, mtype, src=1, comp=1, **kw):
        self._t = mtype
        self._src = src
        self._comp = comp
        self.__dict__.update(kw)

    def get_srcComponent(self):
        return self._comp

    def get_type(self):
        return self._t

    def get_srcSystem(self):
        return self._src


def hb(src=1, armed=False, mode=0, mtype=2, autopilot=3):
    return Msg('HEARTBEAT', src, type=mtype, autopilot=autopilot,
               base_mode=(128 if armed else 0) | 1, custom_mode=mode)


def gpos(lat=352000000, lon=1274600000, rel=12340, alt=50020, hdg=9050, src=1):
    return Msg('GLOBAL_POSITION_INT', src, lat=lat, lon=lon, relative_alt=rel, alt=alt, hdg=hdg)


def gps(fix=3, sats=10, src=1):
    return Msg('GPS_RAW_INT', src, fix_type=fix, satellites_visible=sats)


def sys_status(rem=87, volt=12587, src=1):
    return Msg('SYS_STATUS', src, battery_remaining=rem, voltage_battery=volt)


def vfr(gs=4.5, src=1):
    return Msg('VFR_HUD', src, groundspeed=gs)


class FakeDev:
    unique_id = 'mav-test'
    log_level_debug = False
    custom_options = '{}'


class FakeMav:
    def __init__(self):
        self.calls = []

    def command_long_send(self, *a):
        self.calls.append(('command_long', a))

    def request_data_stream_send(self, *a):
        self.calls.append(('request_data_stream', a))

    def heartbeat_send(self, *a):
        self.calls.append(('heartbeat', a))


class FakeConn:
    def __init__(self):
        self.mav = FakeMav()


@pytest.fixture
def inp():
    m = mv.InputModule(FakeDev(), testing=True)
    m.unique_id = 'mav-test'
    m.is_enabled = lambda ch: True
    return m


def feed_all(m, now=100.0, **kw):
    m._on_message(hb(armed=kw.get('armed', False), mode=kw.get('mode', 0)), now)
    m._on_message(gps(fix=kw.get('fix', 3), sats=kw.get('sats', 10)), now)
    m._on_message(gpos(**{k: v for k, v in kw.items() if k in ('lat', 'lon', 'hdg')}), now)
    m._on_message(sys_status(rem=kw.get('rem', 87), volt=kw.get('volt', 12587)), now)
    m._on_message(vfr(), now)


# 1 scaling
def test_scaling(inp):
    feed_all(inp, armed=True, mode=4)
    v = inp._channel_values(100.0)
    assert v[0] == pytest.approx(35.2)
    assert v[1] == pytest.approx(127.46)
    assert v[2] == pytest.approx(12.34)
    assert v[3] == pytest.approx(50.02)
    assert v[4] == pytest.approx(4.5)
    assert v[5] == pytest.approx(90.5)
    assert v[6] == 87.0
    assert v[7] == pytest.approx(12.587)
    assert v[8] == 1.0 and v[9] == 4.0 and v[10] == 3.0 and v[11] == 10.0 and v[12] == 2.0


# 2 fix gate
@pytest.mark.parametrize('kw', [{'fix': 0}, {'fix': 2}, {'lat': 0, 'lon': 0}])
def test_position_gated(inp, kw):
    feed_all(inp, **kw)
    v = inp._channel_values(100.0)
    assert not set(mv.POSITION_CHANNELS) & set(v)
    assert {4, 5, 6, 7, 8, 9, 12} <= set(v)


def test_position_absent_without_gps_message(inp):
    inp._on_message(hb(), 100.0)
    inp._on_message(gpos(), 100.0)
    assert 0 not in inp._channel_values(100.0)


# 3 sentinels
def test_sentinels(inp):
    feed_all(inp, rem=-1, volt=65535, hdg=65535, sats=255)
    v = inp._channel_values(100.0)
    for ch in (5, 6, 7, 11):
        assert ch not in v


# 4 throttle
def _store_calls(inp, fn):
    calls = []
    with patch.object(mv, 'add_measurements_influxdb', lambda *a, **k: calls.append(a)), \
            patch.object(mv, 'run_input_actions', lambda uid, s, b, d: ('', b)):
        fn(calls)
    return calls


def test_throttle_disarmed_30s_armed_1s(inp):
    def run(calls):
        feed_all(inp, now=100.0)
        assert inp._maybe_store(100.0) is True          # first sample
        inp._on_message(hb(), 110.0)
        assert inp._maybe_store(110.0) is False         # disarmed: 30 s
        inp._on_message(hb(), 128.0)
        inp._on_message(hb(), 131.0)
        assert inp._maybe_store(131.0) is True
        inp._on_message(hb(armed=True), 131.5)          # arming -> immediate write
        assert inp._maybe_store(132.2) is True
        assert inp._maybe_store(132.8) is False         # armed: 1 s
        assert inp._maybe_store(133.3) is True
    assert len(_store_calls(inp, run)) == 4


def test_change_write_min_gap(inp):
    def run(calls):
        feed_all(inp, now=100.0)
        inp._maybe_store(100.0)
        for t in (101.0, 101.5):
            inp._on_message(hb(mode=0), t)
        inp._on_message(hb(mode=5), 101.5)
        assert inp._maybe_store(101.5) is True
        inp._on_message(hb(mode=6), 101.6)
        assert inp._maybe_store(101.7) is False         # change flood is limited to 1/s
        assert inp._maybe_store(102.6) is True
    _store_calls(inp, run)


# 5 one timestamp, every channel carries it
def test_batch_shared_timestamp_and_key(inp):
    feed_all(inp)
    batch = []

    def run(calls):
        inp._maybe_store(100.0)
        batch.extend(calls)
    calls = _store_calls(inp, run)
    sent = calls[0][1]
    stamps = {c['timestamp_utc'] for c in sent.values()}
    assert len(stamps) == 1
    assert all({'measurement', 'unit', 'value', 'timestamp_utc'} <= set(c) for c in sent.values())
    assert mv.INPUT_INFORMATION['measurements_use_same_timestamp'] is False


# 6 link
def test_link_lost_stops_writes_and_logs_once(inp):
    errors = []

    class Log:
        def error(self, msg, *a):
            errors.append(msg % a if a else msg)

        def debug(self, *a):
            pass
    inp.logger = Log()
    feed_all(inp, now=100.0)
    inp._hb_wall = time.time()
    assert inp.comm_is_pending() is False
    assert inp._tick(103.0) is False
    assert inp._tick(106.0) is True                      # 6 s without heartbeat > 5 s
    assert inp._tick(107.0) is False                     # not repeated
    assert sum('link lost' in e for e in errors) == 1
    with patch.object(mv.time, 'monotonic', return_value=107.0):
        assert inp.comm_is_fault() is True
    assert inp._maybe_store(107.0) is False
    inp._on_message(hb(), 120.0)                         # recovery
    assert sum('recovered' in e for e in errors) == 1
    assert inp._link_lost is False
    inp._on_message(hb(), 121.0)
    assert sum('recovered' in e for e in errors) == 1


def test_pending_before_first_heartbeat(inp):
    assert inp.comm_is_pending() is True
    assert inp.comm_is_fault() is False
    assert inp.comm_last_success() is None


# 7 system id
def test_sysid_locks_on_first_non_gcs_heartbeat(inp):
    inp._on_message(hb(src=255, mtype=6, autopilot=8), 1.0)     # a ground station
    assert inp._locked_sysid is None
    inp._on_message(hb(src=7, mtype=26, autopilot=8), 1.0)      # gimbal: no autopilot
    assert inp._locked_sysid is None
    inp._on_message(hb(src=3), 1.0)
    assert inp._locked_sysid == 3
    inp._on_message(hb(src=4, armed=True), 1.0)
    inp._on_message(vfr(9.0, src=4), 1.0)
    assert inp._state['armed'] is False and 'groundspeed' not in inp._state


def test_explicit_sysid_honoured():
    m = mv.InputModule(FakeDev(), testing=True)
    m.mav_system_id = 5
    m._on_message(hb(src=1), 1.0)
    assert m._locked_sysid is None
    m._on_message(hb(src=5), 1.0)
    assert m._locked_sysid == 5


# 8 stream request, passive
def test_stream_request_once_with_fallback(inp):
    inp.conn = FakeConn()
    feed_all(inp, now=100.0)
    inp._tick(100.0)
    inp._tick(100.5)
    sent = inp.conn.mav.calls
    assert [c[0] for c in sent] == ['command_long'] * 4
    assert all(c[1][2] == 511 for c in sent)
    inp._tick(102.5)                                    # no ACK within 2 s -> fallback, once
    inp._tick(104.0)
    fb = [c[1] for c in inp.conn.mav.calls if c[0] == 'request_data_stream']
    assert [a[2] for a in fb] == [6, 3, 10]             # position, extended status, extra2
    assert all(a[2] != 0 for a in fb)                   # never MAV_DATA_STREAM_ALL


def test_ack_suppresses_fallback(inp):
    inp.conn = FakeConn()
    feed_all(inp, now=100.0)
    inp._tick(100.0)
    inp._on_message(Msg('COMMAND_ACK', command=511, result=0), 100.1)
    inp._tick(103.0)
    assert 'request_data_stream' not in [c[0] for c in inp.conn.mav.calls]


def test_stream_request_again_after_link_recovery(inp):
    inp.conn = FakeConn()
    feed_all(inp, now=100.0)
    inp._tick(100.0)
    inp._tick(106.0)                                    # lost
    inp.conn = FakeConn()
    inp._on_message(hb(), 110.0)
    inp._tick(110.0)
    assert len(inp.conn.mav.calls) == 4


def test_gcs_heartbeat_off_by_default_and_option_on(inp):
    inp.conn = FakeConn()
    feed_all(inp, now=100.0)
    inp._tick(100.0)
    assert 'heartbeat' not in [c[0] for c in inp.conn.mav.calls]
    inp.mav_gcs_heartbeat = True
    inp._tick(101.0)
    inp._tick(101.4)
    inp._tick(102.2)
    assert [c[0] for c in inp.conn.mav.calls].count('heartbeat') == 2
    opts = {o['id']: o for o in mv.INPUT_INFORMATION['custom_options']}
    assert opts['mav_gcs_heartbeat']['default_value'] is False
    assert 'failsafe' in str(opts['mav_gcs_heartbeat']['phrase'])


def test_request_option_off_sends_nothing(inp):
    inp.mav_request_streams = False
    inp.conn = FakeConn()
    feed_all(inp, now=100.0)
    inp._tick(100.0)
    inp._tick(105.0)
    assert inp.conn.mav.calls == []
    opts = {o['id']: o for o in mv.INPUT_INFORMATION['custom_options']}
    assert 'mav_request_streams' in opts
    assert 'mav_request_streams' in dev_mod._INHERITED


def _strip_comments_and_docstrings(src):
    tree = ast.parse(src)
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            out.append(node.id)
        elif isinstance(node, ast.Attribute):
            out.append(node.attr)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            out.append(node.value)
    return ' '.join(out)


def test_no_flight_commands_in_sources():
    banned = re.compile(
        r'ARM_DISARM|NAV_TAKEOFF|MISSION_START|SET_MODE|NAV_RETURN_TO_LAUNCH|NAV_LAND|'
        r'set_mode_send|DO_SET_MISSION_CURRENT|arducopter_arm|param_set|PARAM_SET|'
        r'DO_PAUSE_CONTINUE', re.I)   # mission upload messages are allowed since stage 3
    for rel in ('aot/inputs/mavlink_vehicle.py',
                'aot/functions/custom_functions/device_mavlink_vehicle.py'):
        text = _strip_comments_and_docstrings((_ROOT / rel).read_text(encoding='utf-8'))
        # Doc/help strings may mention what is not done, so only code names and short
        # constants are scanned: drop long strings.
        words = ' '.join(w for w in text.split(' ') if len(w) < 40)
        assert not banned.search(words), rel


def test_pymavlink_not_imported_at_module_top():
    tree = ast.parse((_ROOT / 'aot/inputs/mavlink_vehicle.py').read_text(encoding='utf-8'))
    for node in tree.body:
        if isinstance(node, ast.Import):
            assert not any(a.name.startswith('pymavlink') for a in node.names)
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or '').startswith('pymavlink')


# 9 registry
def test_latitude_longitude_registered():
    for key in ('latitude', 'longitude'):
        assert MEASUREMENTS[key]['meas'] == key
        assert MEASUREMENTS[key]['units'] == ['degree']
    assert 'degree' in UNITS


def test_measurements_dict_uses_registered_keys():
    for ch, d in mv.measurements_dict.items():
        assert d['measurement'] in MEASUREMENTS, ch
        assert d['unit'] in UNITS, ch
        assert d['unit'] in MEASUREMENTS[d['measurement']]['units'] or d['unit'] == 'none', ch


def test_input_flags():
    info = mv.INPUT_INFORMATION
    assert info['listener'] is True
    assert 'period' in info['options_enabled']
    assert info['input_name_unique'] == 'MAVLINK_VEHICLE'
    assert info['dependencies_module'] == [('pip-pypi', 'pymavlink', 'pymavlink==2.4.50')]


# 10 blueprint
def test_blueprint_inherit_options_exist_in_child_and_parent():
    child_ids = {o['id'] for o in mv.INPUT_INFORMATION['custom_options']}
    parent_ids = {o['id'] for o in dev_mod.FUNCTION_INFORMATION['custom_options']}
    spec = dev_mod.FUNCTION_INFORMATION['device_blueprint']['inputs'][0]
    assert spec['device'] == 'MAVLINK_VEHICLE'
    assert set(spec['inherit_options']) <= child_ids
    assert set(spec['inherit_options']) <= parent_ids
    assert child_ids == parent_ids
    for pa in dev_mod.FUNCTION_INFORMATION['custom_options']:
        ch = next(o for o in mv.INPUT_INFORMATION['custom_options'] if o['id'] == pa['id'])
        assert pa['default_value'] == ch['default_value'] and pa['type'] == ch['type']
    assert dev_mod.FUNCTION_INFORMATION['is_device'] is True
    assert 'outputs' not in dev_mod.FUNCTION_INFORMATION['device_blueprint']


# 11 time
@pytest.mark.parametrize('tz', ['Asia/Seoul', 'America/New_York'])
def test_batch_timestamp_is_naive_utc_regardless_of_tz(inp, tz):
    old = os.environ.get('TZ')
    os.environ['TZ'] = tz
    time.tzset()
    try:
        feed_all(inp)
        from aot.utils.timekit import naive_utc, utc_now
        before = naive_utc(utc_now())
        calls = _store_calls(inp, lambda c: inp._maybe_store(100.0))
        stamp = calls[0][1][0]['timestamp_utc']
        after = naive_utc(utc_now())
        assert stamp.tzinfo is None
        assert before <= stamp <= after
    finally:
        if old is None:
            os.environ.pop('TZ', None)
        else:
            os.environ['TZ'] = old
        time.tzset()


# real library pins field names
def test_real_pymavlink_field_names_and_scales():
    pytest.importorskip('pymavlink')
    from pymavlink.dialects.v20 import ardupilotmega as ap
    mav = ap.MAVLink(None, srcSystem=1, srcComponent=1)
    raw = [
        mav.heartbeat_encode(2, 3, 128 | 1, 5, 4, 3),
        mav.global_position_int_encode(0, 352000000, 1274600000, 50020, 12340, 0, 0, 0, 9050),
        mav.gps_raw_int_encode(0, 3, 352000000, 1274600000, 0, 0, 0, 0, 0, 10),
        mav.sys_status_encode(0, 0, 0, 0, 12587, 0, 87, 0, 0, 0, 0, 0, 0),
        mav.vfr_hud_encode(4.5, 4.5, 90, 50, 12.0, 0.0),
    ]
    dec = ap.MAVLink(None)
    m = mv.InputModule(FakeDev(), testing=True)
    m.is_enabled = lambda ch: True
    for msg in raw:
        for d in dec.parse_buffer(msg.pack(mav)) or []:
            m._on_message(d, 1.0)
    v = m._channel_values(1.0)
    assert v[0] == pytest.approx(35.2) and v[1] == pytest.approx(127.46)
    assert v[2] == pytest.approx(12.34) and v[7] == pytest.approx(12.587)
    assert v[8] == 1.0 and v[9] == 5.0


# per-field freshness
def test_stale_source_message_is_not_rewritten(inp):
    feed_all(inp, now=100.0)
    # heartbeats and GPS keep coming, SYS_STATUS and GLOBAL_POSITION_INT stop
    for t in (102.0, 104.0, 106.0):
        inp._on_message(hb(), t)
        inp._on_message(gps(), t)
        inp._on_message(vfr(), t)
    v = inp._channel_values(106.0)
    assert 6 not in v and 7 not in v                    # battery: SYS_STATUS stale
    assert not set(mv.POSITION_CHANNELS) & set(v)       # position: GLOBAL_POSITION_INT stale
    assert 5 not in v                                   # heading comes from the same message
    assert {4, 8, 10, 11} <= set(v)                     # still fresh
    inp._on_message(sys_status(), 106.5)
    assert 6 in inp._channel_values(106.5)


# missing / broken pymavlink
def test_open_without_pymavlink_logs_once_and_backs_off(inp, monkeypatch):
    import builtins
    real = builtins.__import__

    def fake(name, *a, **k):
        if name.startswith('pymavlink'):
            raise ImportError('No module named pymavlink')
        return real(name, *a, **k)
    errors = []

    class Log:
        def error(self, msg, *a):
            errors.append(msg % a if a else msg)
    inp.logger = Log()
    monkeypatch.setattr(builtins, '__import__', fake)
    inp._open(10.0)
    inp._open(50.0)
    assert inp.conn is None
    assert len(errors) == 1 and 'pymavlink is not installed' in errors[0]
    assert inp._reconnect_at == 50.0 + inp.BACKOFF_MAX_S


def test_listener_survives_missing_pymavlink_and_stops(inp, monkeypatch):
    inp.running = True
    calls = []

    def fake_open(now):
        calls.append(now)
        inp.conn = None
        inp._reconnect_at = now + 100.0
        inp.running = False
    monkeypatch.setattr(inp, '_open', fake_open)
    inp.listener()                                     # returns instead of raising
    assert len(calls) == 1


def test_open_failure_backoff_doubles_to_cap(inp, monkeypatch):
    import sys
    import types
    fake = types.ModuleType('pymavlink')
    fake.mavutil = types.SimpleNamespace(
        mavlink_connection=lambda *a, **k: (_ for _ in ()).throw(OSError('in use')))
    monkeypatch.setitem(sys.modules, 'pymavlink', fake)
    monkeypatch.setitem(sys.modules, 'pymavlink.mavutil', fake.mavutil)
    gaps = []
    for _ in range(8):
        before = inp._backoff
        inp._open(0.0)
        gaps.append((before, inp._reconnect_at))
    assert [g[1] for g in gaps][:4] == [1.0, 2.0, 4.0, 8.0]
    assert inp._backoff == inp.BACKOFF_MAX_S


def test_stop_input_closes_connection(inp):
    class C:
        closed = False

        def close(self):
            self.closed = True
    inp.running = True
    c = inp.conn = C()
    inp.stop_input()
    assert inp.running is False and inp.conn is None and c.closed


# ---------------------------------------------------------------------------
# Mission upload (stage 3): a simulated vehicle answers through the routing queue
# ---------------------------------------------------------------------------
def mission_items_fixture(n_way=3):
    items = [
        {'seq': 0, 'frame': 0, 'command': 16, 'param1': 0, 'param2': 0, 'param3': 0,
         'param4': 0, 'x': 352000000, 'y': 1274600000, 'z': 0.0},
        {'seq': 1, 'frame': 2, 'command': 178, 'param1': 1, 'param2': 4.0, 'param3': -1,
         'param4': 0, 'x': 0, 'y': 0, 'z': 0.0},
    ]
    for i in range(n_way):
        items.append({'seq': 2 + i, 'frame': 3, 'command': 16, 'param1': 0, 'param2': 0,
                      'param3': 0, 'param4': 0, 'x': 352000000 + i * 100,
                      'y': 1274600000, 'z': 15.0})
    return items


class SimVehicleMav:
    """Answers the mission protocol by putting messages on the running transfer's queue."""

    def __init__(self, inp, style='int', final_ack=0, drop=(), corrupt=None,
                 arm_after_item=None, target=(254, 191)):
        self.inp = inp
        self.style = style
        self.final_ack = final_ack
        self.drop = set(drop)
        self.corrupt = corrupt          # (seq, field)
        self.arm_after_item = arm_after_item
        self.target = target
        self.sent = []
        self.stored = {}
        self.count = 0

    def _put(self, mtype, **kw):
        kw.setdefault('target_system', self.target[0])
        kw.setdefault('target_component', self.target[1])
        # as the vehicle sends it: goes through the input's own routing
        self.inp._on_message(Msg(mtype, **kw), time.monotonic())

    def mission_count_send(self, ts, tc, n, mtype):
        self.sent.append('count')
        self.count = n
        self.stored = {}
        if 'request' not in self.drop:
            self._put('MISSION_REQUEST_INT' if self.style == 'int' else 'MISSION_REQUEST',
                      seq=0)

    def mission_item_int_send(self, ts, tc, seq, frame, cmd, cur, auto, p1, p2, p3, p4,
                              x, y, z, mtype):
        self.sent.append(('item', seq))
        if ('item', seq) in self.drop:
            return
        self.stored[seq] = dict(seq=seq, frame=frame, command=cmd, x=x, y=y, z=z,
                                param1=p1, param2=p2, param3=p3, param4=p4)
        if self.arm_after_item == seq:
            self.inp._on_message(hb(armed=True), time.monotonic())
        if seq + 1 < self.count:
            self._put('MISSION_REQUEST_INT' if self.style == 'int' else 'MISSION_REQUEST',
                      seq=seq + 1)
        else:
            self._put('MISSION_ACK', type=self.final_ack)

    def mission_request_list_send(self, ts, tc, mtype):
        self.sent.append('list')
        if 'count' not in self.drop:
            self._put('MISSION_COUNT', count=len(self.stored))

    def mission_request_int_send(self, ts, tc, seq, mtype):
        self.sent.append(('get', seq))
        it = dict(self.stored[seq])
        if self.corrupt and self.corrupt[0] == seq:
            it[self.corrupt[1]] = it[self.corrupt[1]] + (500 if self.corrupt[1] in 'xy' else 3)
        self._put('MISSION_ITEM_INT', **it)

    def mission_ack_send(self, ts, tc, typ, mtype):
        self.sent.append('final_ack')


@pytest.fixture
def up(inp, monkeypatch):
    monkeypatch.setattr(mv, 'UPLOAD_ITEM_TIMEOUT_S', 0.05)
    feed_all(inp, now=time.monotonic())
    inp._hb_mono = time.monotonic()
    inp.mav_stale_s = 60.0
    inp.conn = FakeConn()
    return inp


def test_upload_happy_path_with_request_int(up):
    mav = up.conn.mav = SimVehicleMav(up)
    out = up.upload_mission({'items': mission_items_fixture()})
    assert out['ok'] is True and out['code'] == 'ok' and out['items'] == 5
    assert out['partial'] is False
    assert mav.sent[0] == 'count'            # no CLEAR_ALL: the count replaces the mission
    assert [s[1] for s in mav.sent if isinstance(s, tuple) and s[0] == 'item'] == [0, 1, 2, 3, 4]
    assert mav.sent[-1] == 'final_ack'
    assert up._mission_ctx is None and not up._mission_lock.locked()


def test_upload_accepts_plain_mission_request(up):
    up.conn.mav = SimVehicleMav(up, style='plain')
    assert up.upload_mission({'items': mission_items_fixture()})['ok'] is True


def test_upload_refused_while_armed_nothing_sent(up):
    up._on_message(hb(armed=True), time.monotonic())
    mav = up.conn.mav = SimVehicleMav(up)
    out = up.upload_mission({'items': mission_items_fixture()})
    assert (out['ok'], out['code'], out['partial']) == (False, 'armed', False)
    assert mav.sent == []


def test_upload_refused_when_link_lost_or_state_unknown(up):
    mav = up.conn.mav = SimVehicleMav(up)
    up._hb_mono = time.monotonic() - 100
    assert up.upload_mission({'items': mission_items_fixture()})['code'] == 'link_lost'
    up._hb_mono = time.monotonic()
    up._state.pop('armed')
    assert up.upload_mission({'items': mission_items_fixture()})['code'] == 'state_unknown'
    assert mav.sent == []
    up.conn = None
    assert up.upload_mission({'items': mission_items_fixture()})['code'] == 'link_lost'


def test_dry_run_sends_nothing_and_reports_status(up):
    mav = up.conn.mav = SimVehicleMav(up)
    out = up.upload_mission({'dry_run': True})
    assert out['ok'] is True and out['status']['armed'] is False
    assert mav.sent == []


def test_upload_timeout_is_a_failure_and_says_partial(up):
    up.conn.mav = SimVehicleMav(up, drop={'request'})
    out = up.upload_mission({'items': mission_items_fixture()})
    assert (out['ok'], out['code'], out['partial']) == (False, 'timeout', True)


def test_lost_item_is_resent_then_succeeds(up):
    class Flaky(SimVehicleMav):
        first = True

        def mission_item_int_send(self, ts, tc, seq, *a):
            if seq == 3 and self.first:
                self.first = False
                self.sent.append(('item', seq))
                return              # the vehicle never saw it; we time out and resend
            super().mission_item_int_send(ts, tc, seq, *a)
    up.conn.mav = mav = Flaky(up)
    assert up.upload_mission({'items': mission_items_fixture()})['ok'] is True
    assert [s for s in mav.sent if s == ('item', 3)] == [('item', 3)] * 2


def test_vehicle_rejects_mission_no_space(up):
    up.conn.mav = SimVehicleMav(up, final_ack=4)
    out = up.upload_mission({'items': mission_items_fixture()})
    assert (out['ok'], out['code'], out['detail'], out['partial']) == (
        False, 'rejected', 'no_space', True)


@pytest.mark.parametrize('seq,field', [(3, 'x'), (3, 'z'), (3, 'frame'), (1, 'param2'),
                                       (2, 'param3'), (4, 'command')])
def test_readback_mismatch_is_reported(up, seq, field):
    up.conn.mav = SimVehicleMav(up, corrupt=(seq, field))
    out = up.upload_mission({'items': mission_items_fixture()})
    assert (out['ok'], out['code']) == (False, 'readback_mismatch')


def test_readback_float_tolerance_and_home_slot(up):
    class Home(SimVehicleMav):
        def mission_request_int_send(self, ts, tc, seq, mtype):
            super().mission_request_int_send(ts, tc, seq, mtype)
            if seq == 0:
                up._mission_ctx.q.queue[-1].x = 1     # the vehicle overwrote its home slot
            if seq == 1:
                up._mission_ctx.q.queue[-1].param2 += 1e-5   # float32 rounding
    up.conn.mav = Home(up)
    assert up.upload_mission({'items': mission_items_fixture()})['ok'] is True


def test_speed_command_frame_is_not_compared(up):
    class Normalised(SimVehicleMav):
        def mission_request_int_send(self, ts, tc, seq, mtype):
            super().mission_request_int_send(ts, tc, seq, mtype)
            if seq == 1:
                up._mission_ctx.q.queue[-1].frame = 0    # ArduPilot stores it as frame 0
    up.conn.mav = Normalised(up)
    assert up.upload_mission({'items': mission_items_fixture()})['ok'] is True


def test_readback_count_unanswered(up):
    up.conn.mav = SimVehicleMav(up, drop={'count'})
    assert up.upload_mission({'items': mission_items_fixture()})['code'] == 'readback_timeout'


def test_second_upload_while_running_is_busy(up):
    up._mission_lock.acquire()
    mav = up.conn.mav = SimVehicleMav(up)
    assert up.upload_mission({'items': mission_items_fixture()})['code'] == 'busy'
    assert mav.sent == []
    up._mission_lock.release()


# item 4: only replies from the vehicle, addressed to AoT, of mission type 0
def test_foreign_target_replies_are_ignored(up):
    up.conn.mav = mav = SimVehicleMav(up, target=(255, 190))     # a pilot's ground station
    out = up.upload_mission({'items': mission_items_fixture()})
    assert out['code'] == 'timeout'
    assert [s for s in mav.sent if isinstance(s, tuple)] == []   # never answered a foreign request


def test_reply_filter_cases(up):
    ctx = mv._Transfer(mission_items_fixture(), 1, 1)
    up._mission_ctx = ctx
    ok = dict(target_system=254, target_component=191)
    up._on_message(Msg('MISSION_ACK', type=0, **ok), 1.0)
    assert ctx.q.qsize() == 1
    up._on_message(Msg('MISSION_ACK', type=0, mission_type=0, **ok), 1.0)
    assert ctx.q.qsize() == 2
    up._on_message(Msg('MISSION_ACK', type=0, mission_type=1, **ok), 1.0)          # fence
    up._on_message(Msg('MISSION_ACK', type=0, target_system=255, target_component=191), 1.0)
    up._on_message(Msg('MISSION_ACK', type=0, target_system=254, target_component=190), 1.0)
    up._on_message(Msg('MISSION_ACK', type=0, comp=100, **ok), 1.0)                # other component
    up._on_message(Msg('MISSION_ACK', src=9, type=0, **ok), 1.0)                   # other vehicle
    up._on_message(Msg('MISSION_ACK', type=0), 1.0)                                # no target
    assert ctx.q.qsize() == 2
    up._mission_ctx = None
    up._on_message(Msg('MISSION_ACK', type=0, **ok), 1.0)                          # no transfer


def test_aot_uses_its_own_source_ids_not_the_ground_station_default():
    assert (mv.AOT_SOURCE_SYSTEM, mv.AOT_SOURCE_COMPONENT) == (254, 191)
    src = (_ROOT / 'aot/inputs/mavlink_vehicle.py').read_text(encoding='utf-8')
    assert 'source_system=AOT_SOURCE_SYSTEM' in src and 'source_system=255' not in src


# item 2: armed / link are re-checked before every send
def test_arming_mid_transfer_aborts_without_further_sends(up):
    mav = up.conn.mav = SimVehicleMav(up, arm_after_item=2)
    out = up.upload_mission({'items': mission_items_fixture()})
    assert (out['ok'], out['code'], out['partial']) == (False, 'armed', True)
    assert [s[1] for s in mav.sent if isinstance(s, tuple)] == [0, 1, 2]
    assert 'final_ack' not in mav.sent and 'list' not in mav.sent


def test_arming_during_readback_aborts(up):
    class ArmOnList(SimVehicleMav):
        def mission_request_list_send(self, ts, tc, mtype):
            super().mission_request_list_send(ts, tc, mtype)
            up._on_message(hb(armed=True), time.monotonic())
    up.conn.mav = mav = ArmOnList(up)
    out = up.upload_mission({'items': mission_items_fixture()})
    assert out['code'] == 'armed'
    assert not [s for s in mav.sent if isinstance(s, tuple) and s[0] == 'get']
    assert 'final_ack' not in mav.sent


def test_link_loss_mid_transfer_aborts(up):
    class Drop(SimVehicleMav):
        def mission_item_int_send(self, ts, tc, seq, *a):
            super().mission_item_int_send(ts, tc, seq, *a)
            if seq == 1:
                up._hb_mono = time.monotonic() - 1000
    up.conn.mav = mav = Drop(up)
    out = up.upload_mission({'items': mission_items_fixture()})
    assert out['code'] == 'link_lost'
    assert [s[1] for s in mav.sent if isinstance(s, tuple)] == [0, 1]


# item 1: nothing can send when reached the way call_module_function reaches it
JUNK = [{}, {'items': 'x', 'dry_run': False, 'x': 1}, {'items': [{'command': 400}]},
        {'items': mission_items_fixture(), 'dry_run': 0}, {'seq': 1}]


def _sendable_names():
    skip = {'listener', '_open'}      # these open sockets / run forever; they take no payload
    return [name for name, fn in vars(mv.InputModule).items()
            if callable(fn) and not name.startswith('__') and name not in skip]


@pytest.mark.parametrize('payload', JUNK)
def test_no_method_sends_when_called_with_a_plain_args_dict(up, payload):
    mav = up.conn.mav = SimVehicleMav(up)
    up.mav_gcs_heartbeat = True
    up._hb_mono = time.monotonic()
    names = _sendable_names()
    assert 'upload_mission' in names and '_run_upload' in names and '_read_back' in names
    for name in names:
        if name == 'upload_mission':
            continue      # public entry: checked below, validates its own payload
        before = list(mav.sent)
        try:
            getattr(up, name)(dict(payload))
        except Exception:
            pass
        up.conn = up.conn or FakeConn()
        assert mav.sent == before, name
        up.conn.mav = mav
        up.running = True
        if up._mission_ctx is not None:
            up._mission_ctx = None


@pytest.mark.parametrize('payload', JUNK[:3] + JUNK[4:])
def test_upload_mission_rejects_junk_payloads_without_sending(up, payload):
    mav = up.conn.mav = SimVehicleMav(up)
    out = up.upload_mission(dict(payload))
    assert out['ok'] is False and mav.sent == []


def test_helpers_refuse_even_while_a_real_transfer_is_running(up):
    ctx = mv._Transfer(mission_items_fixture(), 1, 1)
    up._mission_ctx = ctx
    mav = up.conn.mav = SimVehicleMav(up)
    for name in ('_run_upload', '_read_back'):
        with pytest.raises(Exception):
            getattr(up, name)({'items': mission_items_fixture()})
    with pytest.raises(mv._Abort):
        up._send_mission({'items': 1}, lambda m: m.mission_count_send(1, 1, 1, 0))
    assert mav.sent == []
    up._mission_ctx = None


def test_every_send_goes_through_the_send_lock(up):
    seen = []

    class Mav(SimVehicleMav):
        def mission_count_send(self, *a):
            seen.append(up._send_lock.locked())
            super().mission_count_send(*a)

        def command_long_send(self, *a):
            seen.append(up._send_lock.locked())

        def heartbeat_send(self, *a):
            seen.append(up._send_lock.locked())
    up.conn.mav = Mav(up)
    up.mav_gcs_heartbeat = True
    up._request_streams(time.monotonic())
    up._send_gcs_heartbeat(time.monotonic())
    up.upload_mission({'items': mission_items_fixture()})
    assert seen and all(seen)


def test_validate_mission_items_rules():
    ok = mission_items_fixture()
    assert len(mv.validate_mission_items(ok)) == 5
    def bad(mod):
        items = mission_items_fixture()
        mod(items)
        with pytest.raises(ValueError):
            mv.validate_mission_items(items)
    bad(lambda i: i[2].update(command=22))                  # takeoff
    bad(lambda i: i[2].update(command=21))                  # land
    bad(lambda i: i[2].update(command=20))                  # return to launch
    bad(lambda i: i[2].update(command=400))                 # arm / disarm
    bad(lambda i: i[2].update(frame=6))
    bad(lambda i: i[2].update(x=10 ** 10))
    bad(lambda i: i[2].update(y=2 * 10 ** 9))
    bad(lambda i: i[2].update(z=float('nan')))
    bad(lambda i: i[2].update(z=501.0))
    bad(lambda i: i[2].update(x=35.2))                      # degrees, not e7
    bad(lambda i: i[3].update(seq=9))
    bad(lambda i: i[0].update(command=178, frame=2))
    bad(lambda i: i.pop(0))
    with pytest.raises(ValueError):
        mv.validate_mission_items([])
    with pytest.raises(ValueError):
        mv.validate_mission_items('x')
    with pytest.raises(ValueError):
        mv.validate_mission_items(mission_items_fixture(mv.MAX_MISSION_ITEMS))


def test_upload_failure_logged_once_as_error(up):
    errors = []

    class Log:
        def error(self, msg, *a):
            errors.append(msg % a if a else msg)

        def debug(self, *a):
            pass
    up.logger = Log()
    up.conn.mav = SimVehicleMav(up, drop={'request'})
    up.upload_mission({'items': mission_items_fixture()})
    assert len(errors) == 1 and 'timeout' in errors[0]
