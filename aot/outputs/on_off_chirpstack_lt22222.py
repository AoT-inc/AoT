# coding=utf-8
# Copyright (c) 2026, AoT Project Authors. All rights reserved.
"""On/Off output for one relay of a Dragino LT-22222-L, via ChirpStack.

Reuses the transport, site-wide downlink pacing and MQTT uplink listener of
on_off_chirpstack.OutputModule. Only three things differ:

  1) the command payload is built from the relay number instead of typed in
     (downlink 0x03: [03, RO1, RO2], 01=close, 00=open, 11=no action);
  2) confirmation comes from the LT-22222-L status uplink (FPort 2, MOD1,
     11 bytes) whose DIDORO byte carries the actual relay state
     (bit7=RO1, bit6=RO2, 1=closed);
  3) an optional device-side timed ON (downlink 0x05) so the relay opens by
     itself when the link or the gateway goes away.

Source for the byte layouts: Dragino LT-22222-L user manual (read 2026-11-29).
NOT yet verified on hardware -- see the notes on LT_DOWNLINK_FPORT_DEFAULT,
'poll_status' and 'device_timed' below.

@phase active
@stability experimental
@dependency on_off_chirpstack.OutputModule
"""
from aot.outputs import on_off_chirpstack as _base

# LT-22222-L sends every status uplink on FPort 2 (manual 3.3).
LT_UPLINK_FPORT = 2
# MOD1 payload: AVI1(2) AVI2(2) ACI1(2) ACI2(2) DIDORO(1) reserve(1) MOD(1)
LT_MOD1_LEN = 11
LT_DIDORO_INDEX = 8
LT_MOD_INDEX = 10
LT_RO_BIT = {1: 0x80, 2: 0x40}

# The manual does not name the downlink FPort. 2 is a starting value to be
# confirmed on the bench; the option stays editable for that reason.
LT_DOWNLINK_FPORT_DEFAULT = 2

LT_CMD_RELAY = 0x03
LT_CMD_RELAY_TIMED = 0x05
LT_RELAY_CLOSE = 0x01
LT_RELAY_OPEN = 0x00
LT_RELAY_NO_ACTION = 0x11
LT_POLL_PAYLOAD = bytes([0x08, 0xFF])
# 4-byte latch time in ms (firmware >= v1.6.0).
LT_TIMED_MAX_MS = 0xFFFFFFFF

measurements_dict = _base.measurements_dict
channels_dict = _base.channels_dict

_KEEP_BASE_OPTIONS = ('cs_server', 'cs_api_token', 'dev_eui', 'confirmed',
                      'debug_logging')


def _base_option(option_id):
    for opt in _base.OUTPUT_INFORMATION['custom_options']:
        if opt.get('id') == option_id:
            return opt
    raise KeyError(option_id)


OUTPUT_INFORMATION = dict(_base.OUTPUT_INFORMATION)
OUTPUT_INFORMATION.update({
    'output_name_unique': 'chirpstack_lt22222_relay',
    'output_name': "On/Off: Dragino LT-22222-L Relay (ChirpStack)",
    'message': (
        "Switches one relay (RO1 or RO2) of a Dragino LT-22222-L through "
        "ChirpStack and confirms it from the device's status uplink."
    ),
    'custom_options_message': (
        "Enter the ChirpStack server address, API key and DevEUI, then pick "
        "the relay. The command payload is built automatically."
    ),
    'custom_options': [
        _base_option('cs_server'),
        _base_option('cs_api_token'),
        _base_option('dev_eui'),
        {
            'id': 'relay',
            'type': 'select',
            'default_value': 1,
            'options_select': [
                (1, 'RO1'),
                (2, 'RO2')
            ],
            'name': 'Relay',
            'phrase': 'Relay output this channel switches'
        },
        {
            'id': 'f_port',
            'type': 'integer',
            'default_value': LT_DOWNLINK_FPORT_DEFAULT,
            'required': False,
            'name': 'Downlink FPort',
            'phrase': 'FPort the LT-22222-L receives commands on'
        },
        _base_option('confirmed'),
        {
            'id': 'poll_status',
            'type': 'bool',
            'default_value': False,
            'required': False,
            'name': 'Poll Status After Command',
            'phrase': ('Also send a status request (08 FF) after each command. '
                       'Turn on only if the device does not report its relay '
                       'state by itself; it doubles the downlinks.')
        },
        {
            'id': 'device_timed',
            'type': 'bool',
            'default_value': False,
            'required': False,
            'name': 'Device-Side Timed On',
            'phrase': ('For a timed ON, let the device open the relay by itself '
                       'when the time is up (needs firmware 1.6.0+). This '
                       'command also opens the other relay, so use it only '
                       'when the other relay is unused.')
        },
        _base_option('debug_logging'),
    ],
})


def relay_payload(relay, want_on):
    """Downlink 0x03 for one relay; the other relay is left untouched."""
    action = LT_RELAY_CLOSE if want_on else LT_RELAY_OPEN
    if relay == 2:
        return bytes([LT_CMD_RELAY, LT_RELAY_NO_ACTION, action])
    return bytes([LT_CMD_RELAY, action, LT_RELAY_NO_ACTION])


def timed_on_payload(relay, seconds):
    """Downlink 0x05: close one relay, revert after `seconds`.

    [05, 01, bb, ms(4)] -- 01 = revert to the original state afterwards; bb
    packs both relays (high nibble RO1, low nibble RO2, 1 = closed, 0 = open).
    There is no "no action" value here, so the OTHER relay is driven open.
    """
    ms = int(round(abs(float(seconds)) * 1000))
    ms = max(1, min(ms, LT_TIMED_MAX_MS))
    both = 0x01 if relay == 2 else 0x10
    return bytes([LT_CMD_RELAY_TIMED, 0x01, both]) + ms.to_bytes(4, 'big')


def relay_state_from_uplink(f_port, data, relay):
    """Actual relay state reported by a MOD1 status uplink, else None."""
    if f_port != LT_UPLINK_FPORT or data is None or len(data) != LT_MOD1_LEN:
        return None
    # Low 6 bits = working mode; other modes use other layouts.
    if (data[LT_MOD_INDEX] & 0x3F) != 1:
        return None
    return bool(data[LT_DIDORO_INDEX] & LT_RO_BIT[relay])


class OutputModule(_base.OutputModule):
    """One relay of a Dragino LT-22222-L (see the module docstring).

    @phase active
    @stability experimental
    @dependency on_off_chirpstack.OutputModule
    """
    def __init__(self, output, testing=False):
        super().__init__(output, testing=testing)
        # The parent populated its own option set; replace it with ours.
        self.setup_custom_options(OUTPUT_INFORMATION['custom_options'], output)
        self.options = self.setup_custom_options_json(
            OUTPUT_INFORMATION['custom_options'], output) or {}
        self._timed_on_s = {}

    def initialize(self):
        if not hasattr(self, '_timed_on_s'):
            self._timed_on_s = {}
        super().initialize()
        self.OUTPUT_INFORMATION = OUTPUT_INFORMATION

    # --- options -----------------------------------------------------------
    def _relay(self):
        try:
            relay = int(self._opt('relay', 1))
        except (TypeError, ValueError):
            relay = 1
        return relay if relay in LT_RO_BIT else 1

    def _flag(self, key):
        val = self._opt(key, False)
        if isinstance(val, str):
            return val.strip().lower() in ('1', 'true', 'yes', 'on')
        return bool(val)

    def supports_device_duration(self):
        return self._flag('device_timed')

    # --- command payload ---------------------------------------------------
    def _payload_bytes(self, which):
        relay = self._relay()
        if which == 'on':
            seconds = getattr(self, '_timed_on_s', {}).get(0)
            if seconds:
                return timed_on_payload(relay, seconds)
            return relay_payload(relay, True)
        return relay_payload(relay, False)

    def _request_status(self, output_channel):
        if not self._flag('poll_status'):
            return
        f_port = self._opt('f_port', LT_DOWNLINK_FPORT_DEFAULT)
        self._enqueue_raw(
            f_port, False, LT_POLL_PAYLOAD,
            merge_key=(self.unique_id, output_channel, 'poll'),
            label=f"{self.output_name} ch{output_channel} poll")

    def output_switch(self, state, output_type=None, amount=None, output_channel=0):
        timed = (state == 'on' and amount not in (None, 0)
                 and self.supports_device_duration())
        if not hasattr(self, '_timed_on_s'):
            self._timed_on_s = {}
        if timed:
            self._timed_on_s[output_channel] = abs(float(amount))
        else:
            self._timed_on_s.pop(output_channel, None)
        ret = super().output_switch(
            state, output_type=output_type, amount=amount,
            output_channel=output_channel)
        if isinstance(ret, tuple) and ret and ret[0] == 0:
            self._request_status(output_channel)
        return ret

    def _resend_command(self, output_channel, intent_state):
        ok = super()._resend_command(output_channel, intent_state)
        if ok:
            self._request_status(output_channel)
        return ok

    # --- confirmation ------------------------------------------------------
    def ingest_uplink(self, f_port, data):
        """Confirm from the LT-22222-L status frame.

        The device also reports on its own period, so a frame sent just before
        a command landed still carries the OLD state. While a command is
        pending, only a frame that matches its intent confirms it; a
        non-matching one is left for the resend/timeout machinery. With nothing
        pending, the frame is the truth and corrects the displayed state.
        """
        try:
            payload = self._to_bytes(data)
            try:
                f_port = int(f_port)
            except (TypeError, ValueError):
                return
            is_on = relay_state_from_uplink(f_port, payload, self._relay())
            if is_on is None:
                return
            pending = self._cmd_pending.get(0)
            if pending:
                intent = pending.get('intent')
                want_on = (intent == 'on') if isinstance(intent, str) else bool(intent)
                if want_on != is_on:
                    self._log_info(
                        "[AoT] LT-22222-L status does not match the pending "
                        "command yet; waiting")
                    return
            self.confirm_command(0, is_on, 'lt22222_status')
            self._log_info(
                f"[AoT] LT-22222-L confirmed {'ON' if is_on else 'OFF'} "
                f"(RO{self._relay()})")
        except Exception:
            pass

    on_device_uplink = ingest_uplink
