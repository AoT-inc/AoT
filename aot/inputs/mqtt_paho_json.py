# coding=utf-8
import datetime
import json
import time

from flask_babel import lazy_gettext
from aot.utils.actions import run_input_actions
from aot.config_translations import TRANSLATIONS
from aot.databases.models import Conversion
from aot.databases.models import InputChannel
from aot.inputs.base_input import AbstractInput
from aot.utils.constraints_pass import constraints_pass_positive_value
from aot.utils.constraints_pass import constraints_pass_positive_or_zero_value
from aot.utils.database import db_retrieve_table_daemon
from aot.utils.influx import add_measurements_influxdb
from aot.utils.inputs import parse_measurement
from aot.utils.utils import random_alphanumeric
from aot.utils.timekit import naive_utc, utc_now

# Measurements
measurements_dict = {}

# Channels
channels_dict = {
    0: {}
}

# Input information
INPUT_INFORMATION = {
    'input_name_unique': 'MQTT_PAHO_JSON',
    'input_manufacturer': 'MQTT',
    'input_name': 'MQTT Subscribe (JSON payload)',
    'input_name_short': 'MQTT JSON',
    'input_library': 'paho-mqtt, jmespath',
    'measurements_name': 'Variable measurements',
    'measurements_dict': measurements_dict,
    'channels_dict': channels_dict,

    'measurements_variable_amount': True,
    'channel_quantity_same_as_measurements': True,
    'measurements_use_same_timestamp': False,

    'message': 'A single topic is subscribed to and the returned JSON payload contains one or '
               'more key/value pairs. The given JSON Key is used as a JMESPATH expression to find the '
               'corresponding value that will be stored for that channel. Be sure you select and '
               'save the Measurement Unit for each channel. Once the unit has been saved, '
               'you can convert to other units in the Convert Measurement section.'
               ' Example expressions for jmespath (https://jmespath.org) include '
               '<i>temperature</i>, <i>sensors[0].temperature</i>, and <i>bathroom.temperature</i> which refer to '
               'the temperature as a direct key within the first entry of sensors or as a subkey '
               'of bathroom, respectively. Jmespath elements and keys that contain special characters '
               'have to be enclosed in double quotes, e.g. <i>"sensor-1".temperature</i>. Warning: If using '
               'multiple MQTT Inputs or Functions, ensure the Client IDs are unique.',

    # This input runs on its own listener thread (see listener() below) and
    # never polls on a period, so the standard period field is left out —
    # only the measurement-freshness override is exposed (max_age_only).
    'listener': True,
    'options_enabled': [
        'measurements_select',
        'period',        # expected interval between values — a listener does not poll on it,
                        # but freshness falls back to it until arrivals are measured
    ],
    'options_disabled': ['interface'],
    'interfaces': ['AoT'],

    'dependencies_module': [
        ('pip-pypi', 'paho', 'paho-mqtt==1.5.1'),
        ('pip-pypi', 'jmespath', 'jmespath==0.10.0')
    ],

    'custom_options': [
        {
            'id': 'mqtt_hostname',
            'type': 'text',
            'default_value': 'localhost',
            'required': True,
            'name': TRANSLATIONS["host"]["title"],
            'phrase': TRANSLATIONS["host"]["phrase"]
        },
        {
            'id': 'mqtt_port',
            'type': 'integer',
            'default_value': 1883,
            'required': True,
            'name': TRANSLATIONS["port"]["title"],
            'phrase': TRANSLATIONS["port"]["phrase"]
        },
        {
            'id': 'mqtt_channel',
            'type': 'text',
            'default_value': 'mqtt/test/input',
            'required': True,
            'name': lazy_gettext('Topic'),
            'phrase': lazy_gettext('The topic to subscribe to')
        },
        {
            'id': 'mqtt_keepalive',
            'type': 'integer',
            'default_value': 60,
            'required': True,
            'constraints_pass': constraints_pass_positive_value,
            'name': lazy_gettext('Keep Alive'),
            'phrase': lazy_gettext('Maximum amount of time between received signals. Set to 0 to disable.')
        },
        {
            'id': 'mqtt_clientid',
            'type': 'text',
            'default_value': 'client_{}'.format(random_alphanumeric(8)),
            'required': True,
            'name': lazy_gettext('Client ID'),
            'phrase': lazy_gettext('Unique client ID for connecting to the server')
        },
        {
            'id': 'mqtt_login',
            'type': 'bool',
            'default_value': False,
            'name': lazy_gettext('Use Login'),
            'phrase': lazy_gettext('Send login credentials')
        },
        {
            'id': 'mqtt_use_tls',
            'type': 'bool',
            'default_value': False,
            'name': lazy_gettext('Use TLS'),
            # TLS 는 로그인 여부와 무관하게 연결 자체를 암호화한다 — 예전 문구가
            # "로그인 자격증명을 TLS로 보낸다"처럼 Use Login 에 종속된 것처럼 읽혀
            # 로그인을 안 쓰는 연결에서도 TLS 를 켜는 의미가 흐려져 있었다.
            'phrase': lazy_gettext('Encrypt the connection to the broker with TLS')
        },
        {
            'id': 'mqtt_tls_ca_cert',
            'type': 'text',
            'default_value': '',
            'required': False,
            'name': lazy_gettext('TLS CA Certificate'),
            'phrase': lazy_gettext(
                'Path to the CA certificate file that signed the broker certificate. '
                'Leave blank to use the system CA store (for brokers with a '
                'publicly-trusted certificate, e.g. Let\'s Encrypt).')
        },
        {
            'id': 'mqtt_username',
            'type': 'text',
            'default_value': 'user',
            'required': False,
            'name': lazy_gettext('Username'),
            'phrase': lazy_gettext('Username for connecting to the server')
        },
        {
            'id': 'mqtt_password',
            'type': 'text',
            'default_value': '',
            'required': False,
            'name': lazy_gettext('Password'),
            'phrase': lazy_gettext('Password for connecting to the server. Leave blank to disable.')
        },
        {
            'id': 'mqtt_use_websockets',
            'type': 'bool',
            'default_value': False,
            'required': False,
            'name': lazy_gettext('Use Websockets'),
            'phrase': lazy_gettext('Use websockets to connect to the server.')
        },
        {
            'id': 'mqtt_min_interval',
            'type': 'integer',
            'default_value': 0,
            'required': False,
            'constraints_pass': constraints_pass_positive_or_zero_value,
            'name': lazy_gettext('Minimum Store Interval (seconds)'),
            'phrase': lazy_gettext(
                'MQTT publishers push values on their own schedule. To keep the '
                'database from filling with near-duplicates, messages that arrive '
                'sooner than this many seconds after the last stored one are '
                'ignored. 0 (default) stores every message. Common publisher '
                'intervals: 10-60 s for fast sensors, 300 s (5 min) for typical '
                'Tasmota/Zigbee/Shelly telemetry, 600-900 s for slow environmental '
                'sensors.')
        },
        {
            'id': 'mqtt_store_retained',
            'type': 'bool',
            'default_value': False,
            'required': False,
            'name': lazy_gettext('Store retained messages'),
            'phrase': lazy_gettext(
                'When off (default), messages the broker re-sends from its '
                'retained store right after subscribing are not saved as '
                'measurements, because they are old values that would otherwise '
                'be stamped with the current time. Turn on only if the publisher '
                'sends its state as retained messages only.')
        }
    ],

    'custom_channel_options': [
        {
            'id': 'name',
            'type': 'text',
            'default_value': '',
            'required': False,
            'name': TRANSLATIONS['name']['title'],
            'phrase': TRANSLATIONS['name']['phrase']
        },
        {
            'id': 'json_name',
            'type': 'text',
            'default_value': '',
            'required': True,
            'name': lazy_gettext('JMESPATH Expression'),
            'phrase': lazy_gettext('JMESPATH expression to find value in JSON response')
        }
    ]
}


class InputModule(AbstractInput):
    """Retrieves measurement values from MQTT broker by subscribing to a topic and parsing JSON payloads.

    @phase active
    @stability stable
    @dependency AbstractInput
    """

    def __init__(self, input_dev, testing=False):
        super().__init__(input_dev, testing=testing, name=__name__)

        self.log_level_debug = None
        self.client = None
        self.jmespath = None
        self.options_channels = None

        self.mqtt_hostname = None
        self.mqtt_port = None
        self.mqtt_channel = None
        self.mqtt_keepalive = None
        self.mqtt_clientid = None
        self.mqtt_login = None
        self.mqtt_use_tls = None
        self.mqtt_tls_ca_cert = None
        self.mqtt_username = None
        self.mqtt_password = None
        self.mqtt_use_websockets = None
        self.mqtt_store_retained = None
        self.mqtt_min_interval = None
        self._last_store = {}

        # Communication status (comm_* contract) — see comm_is_fault() below.
        self._comm_connected = False
        self._comm_last_ts = None

        if not testing:
            self.setup_custom_options(
                INPUT_INFORMATION['custom_options'], input_dev)
            self.try_initialize()

    def initialize(self):
        import paho.mqtt.client as mqtt
        import jmespath

        self.jmespath = jmespath
        self.log_level_debug = self.input_dev.log_level_debug

        input_channels = db_retrieve_table_daemon(
            InputChannel).filter(InputChannel.input_id == self.input_dev.unique_id).all()
        self.options_channels = self.setup_custom_channel_options_json(
            INPUT_INFORMATION['custom_channel_options'], input_channels)

        self.client = mqtt.Client(
            self.mqtt_clientid,
            transport='websockets' if self.mqtt_use_websockets else 'tcp')
        self.logger.debug("Client created with ID {}".format(self.mqtt_clientid))
        if self.mqtt_login:
            if not self.mqtt_password:
                self.mqtt_password = None
            self.logger.debug("Sending username and password credentials")
            self.client.username_pw_set(self.mqtt_username, self.mqtt_password)
        if self.mqtt_use_tls:
            self.client.tls_set(ca_certs=self.mqtt_tls_ca_cert or None)

    def listener(self):
        self.callbacks_connect()
        self.connect()
        self.client.loop_start()

    def callbacks_connect(self):
        """Connect the callback functions."""
        try:
            self.logger.debug("Connecting MQTT callback functions")
            self.client.on_connect = self.on_connect
            self.client.on_disconnect = self.on_disconnect
            self.client.on_message = self.on_message
            self.client.on_subscribe = self.on_subscribe
            self.logger.debug("MQTT callback functions connected")
        except Exception:
            self.logger.error("Unable to connect mqtt callback functions")

    def connect(self):
        """Set up the connection to the MQTT Server."""
        try:
            self.client.connect(
                self.mqtt_hostname,
                port=self.mqtt_port,
                keepalive=self.mqtt_keepalive)
            self.logger.info("Connected to {} as {}".format(
                self.mqtt_hostname, self.mqtt_clientid))
        except Exception:
            self.logger.error("Could not connect to mqtt host: {}:{}".format(
                self.mqtt_hostname, self.mqtt_port))

    def subscribe(self):
        """Subscribe to the proper MQTT channel to listen to."""
        try:
            self.logger.debug("Subscribing to MQTT topic '{}'".format(
                self.mqtt_channel))
            self.client.subscribe(self.mqtt_channel)
        except Exception:
            self.logger.error("Could not subscribe to MQTT channel '{}'".format(
                self.mqtt_channel))

    def on_connect(self, client, obj, flags, rc):
        self._comm_connected = (rc == 0)
        self.logger.debug(f"Connected: {rc}")
        self.subscribe()

    def on_disconnect(self, client, userdata, rc):
        self.mqtt_note_disconnect(rc)

    # ------------------------------------------------------------------ #
    # Communication status (AbstractBaseController.comm_*, consumed through
    # InputController.comm_*). Broker-connection state, not "a message arrived
    # recently": these topics carry whatever the publisher decides to send, so
    # a quiet publisher is not a broken link. A recent message does prove the
    # link alive, though — see AbstractInput.mqtt_link_fault() (a flapping link
    # read as offline while values kept arriving, 2026-11-13).
    # ------------------------------------------------------------------ #
    def comm_capable(self):
        return True

    def comm_last_success(self):
        return self._comm_last_ts

    def comm_is_fault(self, channel=None):
        return self.mqtt_link_fault()

    def comm_is_pending(self, channel=None):
        return False

    def on_subscribe(self, client, obj, mid, granted_qos):
        self.logger.debug("Subscribed to mqtt topic: {}, {}, {}".format(
            self.mqtt_channel, mid, granted_qos))

    def on_log(self, mqttc, obj, level, string):
        self.logger.info("Log: {}".format(string))

    def on_message(self, client, userdata, msg):
        # retained 메시지는 측정으로 저장하지 않는다 (기본). 브로커는 구독 직후
        # 마지막 retained 메시지를 즉시 다시 보내는데, 이것은 방금 잰 값이 아니라
        # 이미 오래된 값이다. 그런데 아래에서 수신 시각(utcnow)을 붙여 저장하므로,
        # 데몬이 재시작될 때마다 낡은 값이 '지금 측정한 값'으로 둔갑한다
        # (2026-10-14: 07:29:32 의 마지막 실측이 재시작 직후 08:03:17 로 다시
        # 기록돼, 환경제어가 34분 묵은 값을 신선한 실측으로 읽고 창을 열고
        # 커튼을 닫았다).
        # 페이로드 안의 측정 시각을 쓰도록 하는 입력 설정이 이 입력에는 없으므로
        # '원래 시각으로 저장' 하는 길은 없다 — 건너뛰는 것이 유일하게 안전하다.
        # (시각 필드를 쓰는 옵션이 생기면, 그때는 retained 라도 원래 시각이라
        # 저장해도 된다.) 상태를 retained 로만 내보내는 장치를 쓰는 설치를 위해
        # 'Store retained messages' 옵션을 켜면 예전처럼 저장한다.
        # 건너뛴 메시지는 _comm_last_ts 도 갱신하지 않는다: 낡은 값이 '방금 수신'
        # 으로 보이면 안 된다 (브로커 연결 여부는 _comm_connected 가 따로 안다).
        if getattr(msg, 'retain', False) and not self.mqtt_store_retained:
            self.logger.debug(
                "Ignoring retained message on '{}' (Store retained messages is off)".format(
                    msg.topic))
            return

        # Any delivered message proves the broker link is alive, recorded before
        # decoding so an undecodable payload still counts as proof of life.
        self._comm_last_ts = time.time()
        try:
            payload = msg.payload.decode()
            self.logger.debug(
                "Received message: topic: {}, payload: {}".format(
                    msg.topic, payload))
        except Exception as exc:
            self.logger.error(
                "Payload could not be decoded: {}".format(exc))
            return

        # Unified parsing for both JSON and URL-encoded form payloads
        from urllib.parse import parse_qsl, unquote_plus

        # Determine payload format: JSON or URL form
        raw = msg.payload.decode(errors='ignore')
        payload = raw.strip()
        try:
            if payload.startswith('{') and payload.endswith('}'):
                # JSON format
                json_values = json.loads(payload)
            else:
                # URL-encoded key=value&... format
                items = parse_qsl(payload, keep_blank_values=True)
                json_values = {key: unquote_plus(value) for key, value in items}
        except Exception as err:
            self.logger.error(
                f"Error parsing payload '{payload}': {err}")
            return

        if self._throttled('input'):
            self.logger.debug(
                "Skipping message on '{}': inside minimum store interval".format(msg.topic))
            return

        datetime_utc = naive_utc(utc_now())
        measurement = {}
        for each_channel in self.channels_measurement:
            json_name = self.options_channels['json_name'][each_channel]
            self.logger.debug("Searching JSON for {}".format(json_name))

            try:
                jmesexpression = self.jmespath.compile(json_name)
                result = jmesexpression.search(json_values)
                if result is None or (isinstance(result, str) and not result.strip()):
                    self.logger.debug(f"Value for {json_name} not found or empty; skipping.")
                    continue
                try:
                    value = float(result)
                except (TypeError, ValueError):
                    self.logger.debug(f"Non-numeric value for {json_name}: {result}; skipping.")
                    continue
                self.logger.debug(
                    "Found key: {}, value: {}".format(json_name, value))
                measurement[each_channel] = {}
                measurement[each_channel]['measurement'] = self.channels_measurement[each_channel].measurement
                measurement[each_channel]['unit'] = self.channels_measurement[each_channel].unit
                measurement[each_channel]['value'] = value
                measurement[each_channel]['timestamp_utc'] = datetime_utc
                measurement = self.check_conversion(each_channel, measurement)
            except Exception as err:
                self.logger.error(
                    "Error in JSON '{}' finding '{}': {}".format(
                        json_values, json_name, err))

        message, measurement = run_input_actions(self.unique_id, "", measurement, self.log_level_debug)

        self.logger.debug(f"Adding measurement to influxdb: {measurement}")
        add_measurements_influxdb(
            self.unique_id,
            measurement,
            use_same_timestamp=INPUT_INFORMATION['measurements_use_same_timestamp'])

    def _throttled(self, key):
        """True if a message for `key` arrives inside the minimum store interval.

        Records the store time when it lets the message through. 0 = off.
        """
        interval = self.mqtt_min_interval or 0
        if interval <= 0:
            return False
        now = time.monotonic()
        last = self._last_store.get(key)
        if last is not None and now - last < interval:
            return True
        self._last_store[key] = now
        return False

    def check_conversion(self, channel, measurement):
        # Convert value/unit is conversion_id present and valid
        try:
            if self.channels_conversion[channel]:
                conversion = db_retrieve_table_daemon(
                    Conversion,
                    unique_id=self.channels_measurement[channel].conversion_id)
                if conversion:
                    meas = parse_measurement(
                        self.channels_conversion[channel],
                        self.channels_measurement[channel],
                        measurement,
                        channel,
                        measurement[channel],
                        timestamp=measurement[channel]['timestamp_utc'])

                    measurement[channel]['measurement'] = meas[channel]['measurement']
                    measurement[channel]['unit'] = meas[channel]['unit']
                    measurement[channel]['value'] = meas[channel]['value']
        except Exception:
            self.logger.exception("Checking conversion")
        
        return measurement

    def stop_input(self):
        """Called when Input is deactivated."""
        self.running = False
        self._comm_connected = False
        self.client.loop_stop()
        self.client.disconnect()
