# coding=utf-8
"""AoT Input: MAVLink vehicle telemetry (ArduPilot / PX4), stage 1 = read only.

The child Input of the device_mavlink_vehicle device. It owns the MAVLink socket on its own
listener thread, keeps the latest telemetry in memory, and writes one throttled batch of
measurements to InfluxDB (all channels of a batch share one timestamp).

Passive by design: the only thing sent is a telemetry-rate request (SET_MESSAGE_INTERVAL, with a
REQUEST_DATA_STREAM fallback). An optional ground-station heartbeat is OFF by default because a
vehicle with GCS failsafe enabled could react to losing it. No arm / takeoff / mode / mission
commands exist in this file.

Message handling is split into pure methods that take duck-typed messages (get_type() plus
attributes) so tests run without pymavlink or a network. pymavlink is imported only inside
listener()/initialize helpers.

Stage 3 will add an upload method to this class; keep the message loop easy to extend
(_on_message dispatches by message type through _handlers).
"""
import queue
import threading
import time

from flask_babel import lazy_gettext

from aot.inputs.base_input import AbstractInput
from aot.utils.actions import run_input_actions
from aot.utils.influx import add_measurements_influxdb
from aot.utils.timekit import naive_utc, utc_now

# Fixed channels. Names are fixed strings; latitude/longitude are found by measurement key.
measurements_dict = {
    0: {'measurement': 'latitude', 'unit': 'degree', 'name': 'Latitude'},
    1: {'measurement': 'longitude', 'unit': 'degree', 'name': 'Longitude'},
    2: {'measurement': 'altitude', 'unit': 'm', 'name': 'Relative altitude'},
    3: {'measurement': 'altitude', 'unit': 'm', 'name': 'Altitude AMSL'},
    4: {'measurement': 'speed', 'unit': 'm_s', 'name': 'Ground speed'},
    5: {'measurement': 'direction', 'unit': 'bearing', 'name': 'Heading'},
    6: {'measurement': 'battery', 'unit': 'percent', 'name': 'Battery'},
    7: {'measurement': 'electrical_potential', 'unit': 'V', 'name': 'Battery voltage'},
    8: {'measurement': 'boolean', 'unit': 'bool', 'name': 'Armed'},
    9: {'measurement': 'unitless', 'unit': 'none', 'name': 'Flight mode'},
    10: {'measurement': 'unitless', 'unit': 'none', 'name': 'GPS fix'},
    11: {'measurement': 'unitless', 'unit': 'none', 'name': 'Satellites'},
    12: {'measurement': 'unitless', 'unit': 'none', 'name': 'Vehicle type'},
}

POSITION_CHANNELS = (0, 1, 2, 3)

# MAVLink constants (numbers, so tests and decoding need no pymavlink).
MAV_TYPE_GCS = 6
MAV_AUTOPILOT_INVALID = 8
MAV_MODE_FLAG_SAFETY_ARMED = 128
MAV_CMD_SET_MESSAGE_INTERVAL = 511
MSG_IDS_AT_2HZ = (33, 1, 74, 24)   # GLOBAL_POSITION_INT, SYS_STATUS, VFR_HUD, GPS_RAW_INT
MIN_FIX_TYPE = 3                   # 3D fix
UINT16_MAX = 65535
UINT8_MAX = 255
# Mission upload protocol (MAVLink mission microservice). Only these message types are sent:
# MISSION_COUNT, MISSION_ITEM_INT, MISSION_REQUEST_LIST,
# MISSION_REQUEST_INT and the closing MISSION_ACK.
MAV_MISSION_TYPE_MISSION = 0
MAV_MISSION_ACCEPTED = 0
MISSION_ACK_NAMES = {1: 'error', 2: 'unsupported_frame', 3: 'unsupported', 4: 'no_space',
                     5: 'invalid', 13: 'invalid_sequence', 14: 'denied', 15: 'operation_cancelled'}
# AoT's own MAVLink identity: not the 255 that QGroundControl / Mission Planner / MAVProxy use,
# so a pilot's ground station on the same link is never mistaken for AoT (and replies addressed
# to that station are never taken as ours). 191 = MAV_COMP_ID_ONBOARD_COMPUTER.
AOT_SOURCE_SYSTEM = 254
AOT_SOURCE_COMPONENT = 191
# Mission items the upload accepts: navigation waypoints and the speed command only.
MAV_CMD_NAV_WAYPOINT = 16
MAV_CMD_DO_CHANGE_SPEED = 178
ALLOWED_MISSION_FRAMES = {MAV_CMD_NAV_WAYPOINT: (0, 3), MAV_CMD_DO_CHANGE_SPEED: (2,)}
MAX_MISSION_ITEMS = 700
MISSION_MESSAGES = ('MISSION_REQUEST', 'MISSION_REQUEST_INT', 'MISSION_ACK',
                    'MISSION_COUNT', 'MISSION_ITEM_INT', 'MISSION_ITEM')
UPLOAD_ITEM_TIMEOUT_S = 1.5
UPLOAD_RETRIES = 3
UPLOAD_DEADLINE_S = 60.0
READBACK_COORD_TOL = 1       # 1e-7 degree
READBACK_ALT_TOL_M = 0.1
READBACK_PARAM_TOL = 1e-3
# Fallback request_data_stream groups (never ALL): position, extended status, extra2.
MAV_DATA_STREAM_EXTENDED_STATUS = 3
MAV_DATA_STREAM_POSITION = 6
MAV_DATA_STREAM_EXTRA2 = 10
FALLBACK_STREAMS = (MAV_DATA_STREAM_POSITION, MAV_DATA_STREAM_EXTENDED_STATUS,
                    MAV_DATA_STREAM_EXTRA2)
REQUEST_STREAMS_DEFAULT = True
# Source messages that feed stored fields; each is tracked by receive time.
FIELD_SOURCES = ('GLOBAL_POSITION_INT', 'GPS_RAW_INT', 'VFR_HUD', 'SYS_STATUS')

_CUSTOM_OPTIONS = [
    {
        'id': 'mav_connection',
        'type': 'text',
        'default_value': 'udpin:0.0.0.0:14550',
        'required': True,
        'name': lazy_gettext('Connection'),
        'phrase': lazy_gettext(
            'udpin:0.0.0.0:14550 (the vehicle or its radio sends to this server) '
            'or tcp:<ip>:<port>')
    },
    {
        'id': 'mav_system_id',
        'type': 'integer',
        'default_value': 0,
        'required': True,
        'name': lazy_gettext('Vehicle system ID'),
        'phrase': lazy_gettext(
            '0 = the first vehicle heard. Set it when several vehicles share one link')
    },
    {
        'id': 'mav_stale_s',
        'type': 'float',
        'default_value': 5.0,
        'required': True,
        'name': lazy_gettext('Link lost after (seconds)'),
        'phrase': lazy_gettext('No heartbeat from the vehicle for this long = link lost')
    },
    {
        'id': 'mav_store_s',
        'type': 'float',
        'default_value': 1.0,
        'required': True,
        'name': lazy_gettext('Store interval while armed (seconds)'),
        'phrase': lazy_gettext('How often values are saved while the vehicle is armed')
    },
    {
        'id': 'mav_idle_store_s',
        'type': 'float',
        'default_value': 30.0,
        'required': True,
        'name': lazy_gettext('Store interval while disarmed (seconds)'),
        'phrase': lazy_gettext('How often values are saved while the vehicle is disarmed')
    },
    {
        'id': 'mav_request_streams',
        'type': 'bool',
        'default_value': REQUEST_STREAMS_DEFAULT,
        'required': False,
        'name': lazy_gettext('Ask the vehicle for telemetry rates'),
        'phrase': lazy_gettext(
            'On by default: AoT asks the vehicle to send position, battery and speed about '
            'twice a second, because ArduPilot sends nothing but heartbeats until asked. On a '
            'radio shared with a pilot\'s ground station this changes the message rates the '
            'vehicle uses on that link, and may slow it. Turn off to only listen, if the '
            'vehicle already streams telemetry to this server.')
    },
    {
        'id': 'mav_gcs_heartbeat',
        'type': 'bool',
        'default_value': False,
        'required': False,
        'name': lazy_gettext('Send ground station heartbeat'),
        'phrase': lazy_gettext(
            'Off by default: AoT only listens. Turn on only if the vehicle sends no data '
            'until it hears a ground station (some PX4 setups). While on, the vehicle sees '
            'AoT as a connected ground station. If the vehicle has its ground station '
            'failsafe enabled, losing this link (AoT restart, network drop) can make it '
            'return home or land.')
    },
]

INPUT_INFORMATION = {
    'input_name_unique': 'MAVLINK_VEHICLE',
    'input_manufacturer': 'MAVLink',
    'input_name': 'MAVLink Vehicle Telemetry',
    'input_name_short': 'MAVLink',
    'input_library': 'pymavlink',
    'measurements_name': 'Position, altitude, speed, heading, battery, state',
    'measurements_dict': measurements_dict,
    'channels_dict': {i: {} for i in measurements_dict},
    # Channels of one batch share a timestamp by construction; each channel dict still carries
    # its own timestamp_utc, and this flag must be False or the timestamps are dropped.
    'measurements_use_same_timestamp': False,

    'message': lazy_gettext(
        'Telemetry from a vehicle running ArduPilot or PX4 over MAVLink. Created '
        'by the MAVLink Vehicle device; change the connection on the device. Position is '
        'stored only while the vehicle has a GPS fix.'),

    'listener': True,
    'options_enabled': [
        'measurements_select',
        'period',
    ],
    'options_disabled': ['interface'],
    'interfaces': ['IP'],

    'dependencies_module': [
        ('pip-pypi', 'pymavlink', 'pymavlink==2.4.50'),
    ],

    'custom_options': _CUSTOM_OPTIONS,
}


class _Abort(Exception):
    """A send or wait cannot go on; `code` is the result code."""

    def __init__(self, code, detail=None):
        super().__init__(code)
        self.code = code
        self.detail = detail


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _finite(value, low, high):
    return (_is_number(value) and value == value and abs(value) != float('inf')
            and low <= value <= high)


def validate_mission_items(items):
    """Check an upload payload completely; -> clean list of items. Raises ValueError.

    Does not trust the caller (the Flask route or anyone reaching this method by name):
    count bounds, ordering, allowed commands and frames, coordinate and altitude ranges.
    """
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_MISSION_ITEMS:
        raise ValueError('items')
    clean = []
    for index, raw in enumerate(items):
        if not isinstance(raw, dict):
            raise ValueError('item %s' % index)
        cmd, frame = raw.get('command'), raw.get('frame')
        if (isinstance(cmd, bool) or cmd not in ALLOWED_MISSION_FRAMES
                or isinstance(frame, bool) or frame not in ALLOWED_MISSION_FRAMES[cmd]):
            raise ValueError('item %s: command or frame' % index)
        if raw.get('seq') != index or isinstance(raw.get('seq'), bool):
            raise ValueError('item %s: seq' % index)
        x, y = raw.get('x'), raw.get('y')
        if not (isinstance(x, int) and isinstance(y, int) and not isinstance(x, bool)
                and not isinstance(y, bool) and abs(x) <= 900000000 and abs(y) <= 1800000000):
            raise ValueError('item %s: coordinates' % index)
        z = raw.get('z')
        params = [raw.get('param%d' % k) for k in (1, 2, 3, 4)]
        if not _finite(z, -100.0, 1000.0) or not all(_finite(v, -1e6, 1e6) for v in params):
            raise ValueError('item %s: numbers' % index)
        if cmd == MAV_CMD_NAV_WAYPOINT and index > 0 and not 0 <= z <= 500:
            raise ValueError('item %s: altitude' % index)
        clean.append({'seq': index, 'frame': frame, 'command': cmd,
                      'param1': float(params[0]), 'param2': float(params[1]),
                      'param3': float(params[2]), 'param4': float(params[3]),
                      'x': x, 'y': y, 'z': float(z)})
    if clean[0]['command'] != MAV_CMD_NAV_WAYPOINT:
        raise ValueError('item 0: must be the home slot')
    return clean


class _Transfer:
    """One running upload. Private helpers only act on the transfer object that
    `upload_mission` created, so a plain args dict can never drive them."""

    def __init__(self, items, ts, tc):
        self.items = items
        self.ts = ts
        self.tc = tc
        self.q = queue.Queue()
        self.started = False     # MISSION_COUNT went out: the vehicle may have dropped its old mission
        self.deadline = time.monotonic() + UPLOAD_DEADLINE_S


class InputModule(AbstractInput):
    """Listens to a MAVLink vehicle and stores throttled telemetry.

    @phase active
    @stability experimental
    @dependency AbstractInput
    """

    BACKOFF_MAX_S = 30.0
    ACK_WAIT_S = 2.0
    CHANGE_WRITE_MIN_S = 1.0

    def __init__(self, input_dev, testing=False):
        super().__init__(input_dev, testing=testing, name=__name__)

        self.log_level_debug = None
        self.conn = None

        self.mav_connection = 'udpin:0.0.0.0:14550'
        self.mav_system_id = 0
        self.mav_stale_s = 5.0
        self.mav_store_s = 1.0
        self.mav_idle_store_s = 30.0
        self.mav_gcs_heartbeat = False
        self.mav_request_streams = REQUEST_STREAMS_DEFAULT
        self._seen = {}

        self._locked_sysid = None
        self._state = {}
        self._reset_link_state()
        self._last_write = None
        self._last_change_write = None
        self._last_written_armed = None
        self._last_written_mode = None
        self._reconnect_at = 0.0
        self._backoff = 1.0
        self._open_error_logged = False
        self._last_gcs_hb = None
        self._locked_compid = 1
        # Mission transfer: the listener thread routes MISSION_* messages into this queue
        # while an upload is running; the upload (another thread) only sends and reads it.
        self._mission_ctx = None
        self._mission_lock = threading.Lock()
        # Every *_send on the connection goes through _tx(), under this lock (listener thread
        # and upload thread both send).
        self._send_lock = threading.Lock()

        if not testing:
            self.setup_custom_options(INPUT_INFORMATION['custom_options'], input_dev)
            self.try_initialize()

    def initialize(self):
        self.log_level_debug = self.input_dev.log_level_debug

    # ------------------------------------------------------------------ #
    # Link state
    # ------------------------------------------------------------------ #
    def _reset_link_state(self):
        """Forget everything tied to the current link (called on link loss)."""
        self._state = {}
        self._seen = {}
        self._stream_sent_at = None
        self._stream_acked = False
        self._stream_fallback_sent = False

    def _stale_s(self):
        try:
            return float(self.mav_stale_s)
        except (TypeError, ValueError):
            return 5.0

    _hb_mono = None
    _hb_wall = None
    _link_lost = False

    def link_is_lost(self, now):
        """True once a heartbeat was seen and then missed for mav_stale_s."""
        return self._hb_mono is not None and (now - self._hb_mono) > self._stale_s()

    def comm_capable(self):
        return True

    def comm_last_success(self):
        return self._hb_wall

    def comm_is_fault(self, channel=None):
        if self._hb_mono is None:
            return False   # pending, not a fault
        return self.link_is_lost(time.monotonic())

    def comm_is_pending(self, channel=None):
        return self._hb_mono is None

    # ------------------------------------------------------------------ #
    # Message handling (pure; duck-typed messages)
    # ------------------------------------------------------------------ #
    def _on_message(self, msg, now):
        """Update the in-memory state from one message. now = time.monotonic()."""
        try:
            mtype = msg.get_type()
        except Exception:
            return
        if mtype in ('BAD_DATA', None):
            return
        handler = self._handlers().get(mtype)
        if handler is None:
            return
        if mtype == 'HEARTBEAT':
            handler(msg, now)
            return
        # Everything else only counts when it comes from the locked vehicle.
        if self._locked_sysid is None:
            return
        try:
            if msg.get_srcSystem() != self._locked_sysid:
                return
        except Exception:
            pass   # fakes without a source id are treated as from the vehicle
        handler(msg, now)

    def _handlers(self):
        return {
            'HEARTBEAT': self._on_heartbeat,
            'GLOBAL_POSITION_INT': self._on_global_position,
            'GPS_RAW_INT': self._on_gps_raw,
            'VFR_HUD': self._on_vfr_hud,
            'SYS_STATUS': self._on_sys_status,
            'COMMAND_ACK': self._on_command_ack,
            **{name: self._on_mission_message for name in MISSION_MESSAGES},
        }

    def _src_sysid(self, msg):
        try:
            return int(msg.get_srcSystem())
        except Exception:
            return int(getattr(msg, 'srcSystem', 0) or 0)

    def _on_heartbeat(self, msg, now):
        # Ground stations, and components without an autopilot (gimbal, camera...), are not
        # the vehicle.
        if msg.type == MAV_TYPE_GCS or msg.autopilot == MAV_AUTOPILOT_INVALID:
            return
        sysid = self._src_sysid(msg)
        wanted = int(self.mav_system_id or 0)
        if wanted:
            if sysid != wanted:
                return
            self._locked_sysid = wanted
        elif self._locked_sysid is None:
            self._locked_sysid = sysid
        elif sysid != self._locked_sysid:
            return

        if self._link_lost or self._hb_mono is None:
            if self._link_lost:
                self.logger.error("MAVLink link recovered (system %s)", self._locked_sysid)
            self._link_lost = False
            self._backoff = 1.0
            self._stream_sent_at = None
            self._stream_acked = False
            self._stream_fallback_sent = False
        try:
            self._locked_compid = int(msg.get_srcComponent()) or 1
        except Exception:
            pass
        self._hb_mono = now
        self._hb_wall = time.time()
        self._state['armed'] = bool(msg.base_mode & MAV_MODE_FLAG_SAFETY_ARMED)
        self._state['mode'] = int(msg.custom_mode)
        self._state['vehicle_type'] = int(msg.type)

    def _on_global_position(self, msg, now):
        self._seen['GLOBAL_POSITION_INT'] = now
        self._state['lat_raw'] = msg.lat
        self._state['lon_raw'] = msg.lon
        self._state['rel_alt'] = msg.relative_alt / 1000.0
        self._state['alt_amsl'] = msg.alt / 1000.0
        hdg = msg.hdg
        self._state['heading'] = None if hdg == UINT16_MAX else hdg / 100.0

    def _on_gps_raw(self, msg, now):
        self._seen['GPS_RAW_INT'] = now
        self._state['fix_type'] = int(msg.fix_type)
        sats = msg.satellites_visible
        self._state['satellites'] = None if sats == UINT8_MAX else int(sats)

    def _on_vfr_hud(self, msg, now):
        self._seen['VFR_HUD'] = now
        self._state['groundspeed'] = float(msg.groundspeed)

    def _on_sys_status(self, msg, now):
        self._seen['SYS_STATUS'] = now
        rem = msg.battery_remaining
        self._state['battery'] = None if rem == -1 else float(rem)
        volt = msg.voltage_battery
        self._state['voltage'] = None if volt == UINT16_MAX else volt / 1000.0

    def _on_command_ack(self, msg, now):
        if getattr(msg, 'command', None) == MAV_CMD_SET_MESSAGE_INTERVAL:
            # result 0 = accepted. Anything else means the fallback is needed.
            if getattr(msg, 'result', 1) == 0:
                self._stream_acked = True

    # ------------------------------------------------------------------ #
    # Batch building and throttled storing
    # ------------------------------------------------------------------ #
    def _fresh(self, source, now):
        seen = self._seen.get(source)
        return seen is not None and (now - seen) <= self._stale_s()

    def position_valid(self, now):
        s = self._state
        if not (self._fresh('GLOBAL_POSITION_INT', now) and self._fresh('GPS_RAW_INT', now)):
            return False
        fix = s.get('fix_type')
        if fix is None or fix < MIN_FIX_TYPE:
            return False
        if 'lat_raw' not in s:
            return False
        return not (s['lat_raw'] == 0 and s['lon_raw'] == 0)

    def _channel_values(self, now):
        """Channel -> value for everything valid and recently received (per source message)."""
        s = self._state
        out = {}
        fresh = lambda src: self._fresh(src, now)  # noqa: E731
        if self.position_valid(now):
            out[0] = s['lat_raw'] / 1e7
            out[1] = s['lon_raw'] / 1e7
            out[2] = s['rel_alt']
            out[3] = s['alt_amsl']
        if 'groundspeed' in s and fresh('VFR_HUD'):
            out[4] = s['groundspeed']
        if s.get('heading') is not None and fresh('GLOBAL_POSITION_INT'):
            out[5] = s['heading']
        if s.get('battery') is not None and fresh('SYS_STATUS'):
            out[6] = s['battery']
        if s.get('voltage') is not None and fresh('SYS_STATUS'):
            out[7] = s['voltage']
        if 'armed' in s:
            out[8] = 1.0 if s['armed'] else 0.0
            out[9] = float(s['mode'])
            out[12] = float(s['vehicle_type'])
        if 'fix_type' in s and fresh('GPS_RAW_INT'):
            out[10] = float(s['fix_type'])
        if s.get('satellites') is not None and fresh('GPS_RAW_INT'):
            out[11] = float(s['satellites'])
        return out

    def _channel_enabled(self, channel):
        try:
            return bool(self.is_enabled(channel))
        except Exception:
            return True

    def build_batch(self, timestamp_utc, now):
        """Measurement dict for add_measurements_influxdb; every channel has timestamp_utc."""
        batch = {}
        for channel, value in self._channel_values(now).items():
            if not self._channel_enabled(channel):
                continue
            meas = measurements_dict[channel]
            batch[channel] = {
                'measurement': meas['measurement'],
                'unit': meas['unit'],
                'value': value,
                'timestamp_utc': timestamp_utc,
            }
        return batch

    def _store_interval(self):
        armed = bool(self._state.get('armed'))
        return float(self.mav_store_s if armed else self.mav_idle_store_s)

    def _should_store(self, now):
        if self._hb_mono is None or self._link_lost or self.link_is_lost(now):
            return False
        if 'armed' not in self._state:
            return False
        if self._last_write is None:
            return True
        armed = self._state['armed']
        mode = self._state['mode']
        changed = (armed != self._last_written_armed or mode != self._last_written_mode)
        if changed and (self._last_change_write is None
                        or now - self._last_change_write >= self.CHANGE_WRITE_MIN_S):
            return True
        return now - self._last_write >= self._store_interval()

    def _maybe_store(self, now):
        """Write one batch if the throttle allows. Returns True when written."""
        if not self._should_store(now):
            return False
        batch = self.build_batch(naive_utc(utc_now()), now)
        if not batch:
            return False
        armed = self._state['armed']
        mode = self._state['mode']
        if armed != self._last_written_armed or mode != self._last_written_mode:
            self._last_change_write = now
        self._last_write = now
        self._last_written_armed = armed
        self._last_written_mode = mode
        try:
            _msg, batch = run_input_actions(
                self.unique_id, "", batch, bool(self.log_level_debug))
            add_measurements_influxdb(
                self.unique_id, batch,
                use_same_timestamp=INPUT_INFORMATION['measurements_use_same_timestamp'])
        except Exception as err:
            self.logger.error("Could not store MAVLink telemetry: %s", err)
        return True

    # ------------------------------------------------------------------ #
    # Link tick: loss detection, stream request, optional GCS heartbeat
    # ------------------------------------------------------------------ #
    def _tick(self, now):
        """Housekeeping after each receive. Returns True if the socket should be reopened."""
        if self._hb_mono is not None and not self._link_lost and self.link_is_lost(now):
            self._link_lost = True
            self.logger.error(
                "MAVLink link lost: no heartbeat for %.0f s", self._stale_s())
            self._reset_link_state()
            self._reconnect_at = now + self._backoff
            self._backoff = min(self._backoff * 2.0, self.BACKOFF_MAX_S)
            return True
        if self._hb_mono is not None and not self._link_lost:
            if self.mav_request_streams:
                self._request_streams(now)
            self._send_gcs_heartbeat(now)
        return False

    def _tx(self, send):
        """Run send(mav) on the connection under the send lock. Raises if there is no link."""
        with self._send_lock:
            conn = self.conn
            if conn is None:
                raise _Abort('link_lost')
            send(conn.mav)

    def _request_streams(self, now):
        """Once per link-up: ask for telemetry rates. No flight command is involved."""
        if not _is_number(now) or self.conn is None:
            return
        try:
            sysid = self._locked_sysid or 1
            if self._stream_sent_at is None:
                for msg_id in MSG_IDS_AT_2HZ:
                    self._tx(lambda mav, m=msg_id: mav.command_long_send(
                        sysid, 1, MAV_CMD_SET_MESSAGE_INTERVAL, 0,
                        m, 500000, 0, 0, 0, 0, 0))
                self._stream_sent_at = now
            elif (not self._stream_acked and not self._stream_fallback_sent
                  and now - self._stream_sent_at >= self.ACK_WAIT_S):
                # Older firmware: only the groups AoT reads, at 2 Hz (never ALL: on a shared
                # slow radio that could flood the link).
                for stream in FALLBACK_STREAMS:
                    self._tx(lambda mav, st=stream: mav.request_data_stream_send(
                        sysid, 1, st, 2, 1))
                self._stream_fallback_sent = True
        except Exception as err:
            self.logger.debug("Stream request failed: %s", err)

    def _send_gcs_heartbeat(self, now):
        if not _is_number(now) or not self.mav_gcs_heartbeat or self.conn is None:
            return
        if self._last_gcs_hb is not None and now - self._last_gcs_hb < 1.0:
            return
        self._last_gcs_hb = now
        try:
            # type 6 = GCS, autopilot 8 = none, base_mode 0, custom_mode 0, status 4 = active
            self._tx(lambda mav: mav.heartbeat_send(MAV_TYPE_GCS, MAV_AUTOPILOT_INVALID, 0, 0, 4))
        except Exception as err:
            self.logger.debug("GCS heartbeat failed: %s", err)

    # ------------------------------------------------------------------ #
    # Listener thread
    # ------------------------------------------------------------------ #
    def _open(self, now):
        try:
            from pymavlink import mavutil
            self.conn = mavutil.mavlink_connection(
                self.mav_connection, source_system=AOT_SOURCE_SYSTEM, source_component=AOT_SOURCE_COMPONENT,
                autoreconnect=True)
            self._open_error_logged = False
        except ImportError as err:
            self.conn = None
            if not self._open_error_logged:
                self._open_error_logged = True
                self.logger.error(
                    "pymavlink is not installed or cannot be loaded (%s). Install it from the "
                    "dependency page; the MAVLink input cannot receive until then.", err)
            self._reconnect_at = now + self.BACKOFF_MAX_S
        except Exception as err:
            self.conn = None
            if not self._open_error_logged:
                self._open_error_logged = True
                self.logger.error(
                    "Could not open MAVLink connection '%s': %s", self.mav_connection, err)
            self._reconnect_at = now + self._backoff
            self._backoff = min(self._backoff * 2.0, self.BACKOFF_MAX_S)

    def _close(self):
        conn, self.conn = self.conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def listener(self):
        while self.running:
            now = time.monotonic()
            if self.conn is None:
                if now < self._reconnect_at:
                    time.sleep(0.5)
                    continue
                self._open(now)
                if self.conn is None:
                    continue
            try:
                msg = self.conn.recv_match(blocking=True, timeout=1.0)
            except Exception as err:
                if not self.running:
                    break   # stop_input() closed the socket under us; not an error
                self.logger.error("MAVLink receive failed: %s", err)
                self._close()
                self._reconnect_at = time.monotonic() + self._backoff
                self._backoff = min(self._backoff * 2.0, self.BACKOFF_MAX_S)
                continue
            now = time.monotonic()
            if msg is not None:
                try:
                    self._on_message(msg, now)
                except Exception as err:
                    self.logger.error("MAVLink message error: %s", err)
            if self._tick(now):
                self._close()
                continue
            self._maybe_store(now)
        self._close()

    def stop_input(self):
        self.running = False
        self._close()

    # ------------------------------------------------------------------ #
    # Mission upload (the only command path). `upload_mission` is the one public entry; the
    # helpers below refuse anything that is not the _Transfer it created, and every send
    # re-checks link and armed state in _send_mission.
    # ------------------------------------------------------------------ #
    def _on_mission_message(self, msg, now):
        ctx = self._mission_ctx
        if ctx is None:
            return
        # Only replies from the vehicle (sysid is already checked) and addressed to AoT.
        try:
            if int(msg.get_srcComponent()) != self._locked_compid:
                return
        except AttributeError:
            pass
        if getattr(msg, 'target_system', None) != AOT_SOURCE_SYSTEM:
            return
        if getattr(msg, 'target_component', None) != AOT_SOURCE_COMPONENT:
            return
        if getattr(msg, 'mission_type', 0) != MAV_MISSION_TYPE_MISSION:
            return
        ctx.q.put(msg)

    def _vehicle_status(self, now):
        armed = self._state.get('armed')
        return {
            'link_ok': self._hb_mono is not None and not self._link_lost
                       and not self.link_is_lost(now),
            'armed': armed,
            'mode': self._state.get('mode'),
            'vehicle_type': self._state.get('vehicle_type'),
        }

    def _upload_refusal(self, status):
        if self.conn is None or not status['link_ok']:
            return 'link_lost'
        if status['armed'] is None:
            return 'state_unknown'
        if status['armed']:
            return 'armed'
        return None

    def upload_mission(self, args):
        """Upload mission items to the vehicle and read them back. Never starts anything.

        args: {'items': [dict...], 'dry_run': bool}. With dry_run only the vehicle state is
        checked and returned. Returns a plain dict {'ok', 'code', ...}; every failure carries a
        code, a timeout is never reported as success. `partial` is True when the vehicle may be
        left with an incomplete mission.
        """
        now = time.monotonic()
        status = self._vehicle_status(now)
        out = {'ok': False, 'code': None, 'status': status, 'partial': False}
        if not isinstance(args, dict):
            out['code'] = 'bad_items'
            return out
        refusal = self._upload_refusal(status)
        if refusal:
            out['code'] = refusal
            return out
        if args.get('dry_run') is True:
            out.update(ok=True, code='dry_run')
            return out
        try:
            items = validate_mission_items(args.get('items'))
        except ValueError as err:
            out['code'] = 'bad_items'
            out['detail'] = str(err)
            return out
        if not self._mission_lock.acquire(blocking=False):
            out['code'] = 'busy'
            return out
        ctx = _Transfer(items, self._locked_sysid or 1, self._locked_compid)
        self._mission_ctx = ctx
        try:
            code, detail = self._run_upload(ctx)
        except _Abort as stop:
            code, detail = stop.code, stop.detail
        except Exception as err:
            self.logger.error("MAVLink mission upload failed: %s", err)
            code, detail = 'error', str(err)
        finally:
            self._mission_ctx = None
            self._mission_lock.release()
        out['code'] = code
        out['ok'] = code == 'ok'
        out['detail'] = detail
        out['items'] = len(items)
        out['partial'] = bool(ctx.started and code != 'ok')
        out['seconds'] = round(time.monotonic() - now, 2)
        if code != 'ok':
            self.logger.error("MAVLink mission upload failed: %s %s", code, detail)
        return out

    def _own(self, ctx):
        if not isinstance(ctx, _Transfer) or ctx is not self._mission_ctx:
            raise _Abort('no_transfer')

    def _send_mission(self, ctx, send):
        """The innermost mission send: link and armed state are checked right here, every time."""
        self._own(ctx)
        with self._send_lock:
            refusal = self._upload_refusal(self._vehicle_status(time.monotonic()))
            if refusal:
                raise _Abort(refusal)
            if time.monotonic() > ctx.deadline:
                raise _Abort('timeout', 'upload took too long')
            send(self.conn.mav)

    def _wait_mission(self, ctx, types, timeout):
        """Next queued MISSION_* message of one of `types`, or None on timeout."""
        self._own(ctx)
        end = time.monotonic() + timeout
        while True:
            left = end - time.monotonic()
            if left <= 0:
                return None
            try:
                msg = ctx.q.get(timeout=left)
            except queue.Empty:
                return None
            if msg.get_type() in types:
                return msg

    def _run_upload(self, ctx):
        """Protocol: count, answer requests, ACK, read back. -> (code, detail).

        MISSION_COUNT replaces the vehicle's mission, so no MISSION_CLEAR_ALL is sent: a failed
        transfer then cannot leave the vehicle empty before the first item has been exchanged.
        """
        self._own(ctx)
        items, ts, tc = ctx.items, ctx.ts, ctx.tc
        n = len(items)

        def send_item(it):
            self._send_mission(ctx, lambda mav: mav.mission_item_int_send(
                ts, tc, it['seq'], it['frame'], it['command'], 0, 1,
                it['param1'], it['param2'], it['param3'], it['param4'],
                it['x'], it['y'], it['z'], MAV_MISSION_TYPE_MISSION))

        def send_count():
            self._send_mission(ctx, lambda mav: mav.mission_count_send(
                ts, tc, n, MAV_MISSION_TYPE_MISSION))
            ctx.started = True

        retries = 0
        last = None
        send_count()
        while True:
            msg = self._wait_mission(
                ctx, ('MISSION_REQUEST_INT', 'MISSION_REQUEST', 'MISSION_ACK'),
                UPLOAD_ITEM_TIMEOUT_S)
            if msg is None:
                retries += 1
                if retries > UPLOAD_RETRIES:
                    return 'timeout', 'no request after item %s' % (last,)
                if last is None:
                    send_count()
                else:
                    send_item(items[last])
                continue
            if msg.get_type() == 'MISSION_ACK':
                if msg.type != MAV_MISSION_ACCEPTED:
                    return 'rejected', MISSION_ACK_NAMES.get(msg.type, str(msg.type))
                if last != n - 1:
                    return 'rejected', 'acknowledged before the last item'
                break
            seq = msg.seq
            if not isinstance(seq, int) or not 0 <= seq < n:
                return 'rejected', 'vehicle asked for item %s of %s' % (seq, n)
            retries = 0
            last = seq
            send_item(items[seq])

        return self._read_back(ctx)

    def _read_back(self, ctx):
        self._own(ctx)
        items, ts, tc = ctx.items, ctx.ts, ctx.tc
        n = len(items)
        count = None
        for _ in range(UPLOAD_RETRIES):
            self._send_mission(ctx, lambda mav: mav.mission_request_list_send(
                ts, tc, MAV_MISSION_TYPE_MISSION))
            count = self._wait_mission(ctx, ('MISSION_COUNT',), UPLOAD_ITEM_TIMEOUT_S * 2)
            if count is not None:
                break
        if count is None:
            return 'readback_timeout', 'no mission count'
        if count.count != n:
            return 'readback_mismatch', 'vehicle holds %s items, sent %s' % (count.count, n)
        for seq in range(n):
            got = None
            for _ in range(UPLOAD_RETRIES):
                self._send_mission(ctx, lambda mav, q=seq: mav.mission_request_int_send(
                    ts, tc, q, MAV_MISSION_TYPE_MISSION))
                got = self._wait_mission(ctx, ('MISSION_ITEM_INT',), UPLOAD_ITEM_TIMEOUT_S)
                if got is not None and got.seq == seq:
                    break
                got = None
            if got is None:
                return 'readback_timeout', 'no item %s' % seq
            if seq == 0:
                continue   # the vehicle replaces the home slot with its own position
            want = items[seq]
            # The frame decides how a waypoint's altitude is read, so it must match. A speed
            # command has no position: ArduPilot stores it with frame 0 whatever was sent
            # (seen in SITL, Copter 4.0.3), so its frame is not compared.
            frame_ok = (want['command'] != MAV_CMD_NAV_WAYPOINT or got.frame == want['frame'])
            same = (got.command == want['command'] and frame_ok
                    and abs(got.x - want['x']) <= READBACK_COORD_TOL
                    and abs(got.y - want['y']) <= READBACK_COORD_TOL
                    and abs(got.z - want['z']) <= READBACK_ALT_TOL_M
                    and all(abs(getattr(got, 'param%d' % k) - want['param%d' % k])
                            <= READBACK_PARAM_TOL for k in (1, 2, 3, 4)))
            if not same:
                return 'readback_mismatch', 'item %s differs' % seq
        # Closes the transfer on the vehicle side.
        self._send_mission(ctx, lambda mav: mav.mission_ack_send(
            ts, tc, MAV_MISSION_ACCEPTED, MAV_MISSION_TYPE_MISSION))
        return 'ok', None

    @staticmethod
    def mode_name(vehicle_type, custom_mode):
        """Mode name for display, or the number as text when pymavlink is not installed."""
        try:
            from pymavlink import mavutil
            mapping = mavutil.mode_mapping_bynumber(vehicle_type)
            if mapping and custom_mode in mapping:
                return mapping[custom_mode]
        except Exception:
            pass
        return str(custom_mode)
