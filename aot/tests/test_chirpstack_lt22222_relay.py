# coding=utf-8
"""Dragino LT-22222-L relay output (on_off_chirpstack_lt22222).

Covers the command payloads, the confirmation from the MOD1 status uplink
(including a stale frame during a pending command) and the optional status
poll / device-side timed ON.

No DB access: OutputModule is built via object.__new__() and wired with just the
attributes the code under test touches.
"""
import pytest

from aot.outputs import on_off_chirpstack_lt22222 as lt
from aot.outputs.on_off_chirpstack_lt22222 import OutputModule


class _FakeLogger:
    def info(self, *a, **k):
        pass

    warning = error = debug = info


def make_output(**options):
    inst = object.__new__(OutputModule)
    inst.options = dict(options)
    inst.output = None
    inst.unique_id = 'out-lt'
    inst.output_name = 'pump'
    inst.logger = _FakeLogger()
    inst.debug_logging = False
    inst.output_states = {0: False}
    inst.output_time_turned_on = {0: None}
    inst._timed_on_s = {}
    inst._confirm_init()
    return inst


def status_frame(ro1=0, ro2=0, di1=0, di2=0, mode=1):
    io = (ro1 << 7) | (ro2 << 6) | (di2 << 4) | (di1 << 3)
    return bytes([0x04, 0xAB, 0, 0, 0x13, 0x10, 0, 0, io, 0xFF, mode])


# ---- command payloads ----

@pytest.mark.parametrize('relay, on, expected', [
    (1, True, '030111'),
    (1, False, '030011'),
    (2, True, '031101'),
    (2, False, '031100'),
])
def test_relay_payload_leaves_the_other_relay_untouched(relay, on, expected):
    assert lt.relay_payload(relay, on).hex() == expected


def test_payload_bytes_follow_the_relay_option():
    inst = make_output(relay='2')
    assert inst._payload_bytes('on').hex() == '031101'
    assert inst._payload_bytes('off').hex() == '031100'


def test_unknown_relay_option_falls_back_to_ro1():
    assert make_output(relay='9')._payload_bytes('on').hex() == '030111'


def test_timed_on_payload_uses_four_byte_milliseconds():
    # 30 min = 1 800 000 ms = 0x001B7740
    assert lt.timed_on_payload(1, 1800).hex() == '050110001b7740'
    assert lt.timed_on_payload(2, 2).hex() == '050101000007d0'


def test_timed_on_payload_is_capped_at_four_bytes():
    assert lt.timed_on_payload(1, 10 ** 9)[-4:] == b'\xff\xff\xff\xff'


# ---- status frame parsing ----

def test_relay_state_reads_the_right_bit():
    frame = status_frame(ro1=1, ro2=0)
    assert lt.relay_state_from_uplink(2, frame, 1) is True
    assert lt.relay_state_from_uplink(2, frame, 2) is False


@pytest.mark.parametrize('f_port, frame', [
    (12, status_frame(ro1=1)),            # not the LT status port
    (2, status_frame(ro1=1)[:10]),        # wrong length
    (2, status_frame(ro1=1, mode=2)),     # counting mode: other layout
])
def test_relay_state_ignores_frames_it_cannot_read(f_port, frame):
    assert lt.relay_state_from_uplink(f_port, frame, 1) is None


def test_hardware_bits_in_the_mode_byte_are_ignored():
    frame = bytearray(status_frame(ro1=1))
    frame[10] = 0x40 | 1
    assert lt.relay_state_from_uplink(2, bytes(frame), 1) is True


# ---- confirmation ----

def test_status_uplink_confirms_on():
    inst = make_output(relay=1)
    inst.ingest_uplink(2, status_frame(ro1=1))
    confirmed = inst._cmd_confirmed.get(0)
    assert confirmed['state'] is True
    assert confirmed['source'] == 'lt22222_status'


def test_other_relay_does_not_confirm_mine():
    inst = make_output(relay=2)
    inst.ingest_uplink(2, status_frame(ro1=1, ro2=0))
    assert inst._cmd_confirmed.get(0)['state'] is False


def test_stale_status_does_not_settle_a_pending_command():
    inst = make_output(relay=1)
    inst.begin_command(0, 'on', False, dispatched_ok=True)
    assert inst.is_pending(0)

    inst.ingest_uplink(2, status_frame(ro1=0))   # sent before the ON landed
    assert inst.is_pending(0)
    assert inst._cmd_confirmed.get(0) is None

    inst.ingest_uplink(2, status_frame(ro1=1))
    assert not inst.is_pending(0)
    assert inst._cmd_confirmed.get(0)['state'] is True


def test_unsolicited_status_corrects_the_displayed_state():
    inst = make_output(relay=1)
    inst.output_states[0] = True
    inst.ingest_uplink(2, status_frame(ro1=0))
    assert inst.output_states[0] is False


def test_foreign_frames_are_ignored():
    inst = make_output(relay=1)
    inst.ingest_uplink(12, bytes([0xB0, 0x01, 0x01]))
    assert inst._cmd_confirmed.get(0) is None


# ---- optional behaviour ----

def test_status_poll_is_sent_only_when_enabled():
    sent = []

    def fake_enqueue_raw(f_port, confirmed, payload, merge_key=None, label=None):
        sent.append((int(f_port), bytes(payload), merge_key))
        return True

    off = make_output(relay=1, f_port=2)
    off._enqueue_raw = fake_enqueue_raw
    off._request_status(0)
    assert sent == []

    on = make_output(relay=1, f_port=2, poll_status=True)
    on._enqueue_raw = fake_enqueue_raw
    on._request_status(0)
    assert sent == [(2, b'\x08\xff', ('out-lt', 0, 'poll'))]


def test_device_timed_on_is_opt_in():
    assert make_output().supports_device_duration() is False
    assert make_output(device_timed=True).supports_device_duration() is True


def test_timed_on_switches_to_the_timed_command_and_back(monkeypatch):
    inst = make_output(relay=1, device_timed=True)
    seen = []
    monkeypatch.setattr(
        lt._base.OutputModule, 'output_switch',
        lambda self, state, output_type=None, amount=None, output_channel=0:
        seen.append(self._payload_bytes(state).hex()) or (0, 'success'))

    inst.output_switch('on', output_type='sec', amount=60)
    inst.output_switch('on')
    inst.output_switch('off')
    assert seen == ['0501100000ea60', '030111', '030011']


def test_timed_amount_is_ignored_without_the_option(monkeypatch):
    inst = make_output(relay=1)
    seen = []
    monkeypatch.setattr(
        lt._base.OutputModule, 'output_switch',
        lambda self, state, output_type=None, amount=None, output_channel=0:
        seen.append(self._payload_bytes(state).hex()) or (0, 'success'))

    inst.output_switch('on', output_type='sec', amount=60)
    assert seen == ['030111']


# ---- module metadata ----

def test_module_is_a_distinct_on_off_output():
    info = lt.OUTPUT_INFORMATION
    assert info['output_name_unique'] == 'chirpstack_lt22222_relay'
    assert info['output_name_unique'] != lt._base.OUTPUT_INFORMATION['output_name_unique']
    assert info['output_types'] == ['on_off']
    ids = [o['id'] for o in info['custom_options']]
    assert 'on_payload' not in ids and 'off_payload' not in ids
    assert {'relay', 'f_port', 'poll_status', 'device_timed', 'dev_eui'} <= set(ids)
