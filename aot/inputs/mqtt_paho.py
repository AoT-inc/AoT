# coding=utf-8
import datetime
import time

from flask_babel import lazy_gettext

from aot.config_translations import TRANSLATIONS
from aot.databases.models import Conversion
from aot.databases.models import InputChannel
from aot.inputs.base_input import AbstractInput
from aot.utils.actions import run_input_actions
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
    'input_name_unique': 'MQTT_PAHO',
    'input_manufacturer': 'MQTT',
    'input_name': 'MQTT Subscribe (Value payload)',
    'input_name_short': 'MQTT Value',
    'input_library': 'paho-mqtt',
    'measurements_name': 'Variable measurements',
    'measurements_dict': measurements_dict,
    'channels_dict': channels_dict,

    'measurements_variable_amount': True,
    'channel_quantity_same_as_measurements': True,
    'measurements_use_same_timestamp': False,

    'message': 'A topic is subscribed to for each channel Subscription Topic and the returned '
               'payload value will be stored for that channel. Be sure you select and save the '
               'Measurement Unit for each of the channels. Once the unit has been saved, you '
               'can convert to other units in the Convert Measurement section. Warning: If using '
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
        ('pip-pypi', 'paho', 'paho-mqtt==1.5.1')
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
            # TLS 는 로그인 여부와 무관하게 연결 자체를 암호화한다 — mqtt_paho_json.py
            # 와 같은 이유로 문구를 Use Login 에 종속되지 않게 고친다.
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
            'id': 'subscribe_topic',
            'type': 'text',
            'default_value': '',
            'required': True,
            'name': lazy_gettext('Subscription Topic'),
            'phrase': lazy_gettext('The MQTT topic to subscribe to')
        }
    ]
}


class InputModule(AbstractInput):
    """Retrieves measurement values from MQTT broker by subscribing to topics with raw value payloads.

    @phase active
    @stability stable
    @dependency AbstractInput
    """

    def __init__(self, input_dev, testing=False):
        super().__init__(input_dev, testing=testing, name=__name__)

        self.log_level_debug = None
        self.client = None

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

        # Reference implementation of the listener-driver retrofit described in
        # io_link_health_infra_plan.md 2.4 — comm_capable()/comm_last_success()/
        # comm_is_fault() give InputController.comm_* (aot/controllers/
        # controller_input.py) something to delegate to instead of the honest
        # "False/unknown" default every other listener-type Input still returns.
        self._comm_connected = False
        self._comm_last_ts = None

        if not testing:
            self.setup_custom_options(
                INPUT_INFORMATION['custom_options'], input_dev)
            self.try_initialize()

    def initialize(self):
        import paho.mqtt.client as mqtt

        self.log_level_debug = self.input_dev.log_level_debug

        input_channels = db_retrieve_table_daemon(
            InputChannel).filter(InputChannel.input_id == self.input_dev.unique_id).all()
        self.options_channels = self.setup_custom_channel_options_json(
            INPUT_INFORMATION['custom_channel_options'], input_channels)

        self.client = mqtt.Client(
            self.mqtt_clientid,
            transport='websockets' if self.mqtt_use_websockets else 'tcp')
        self.logger.debug(f"Client created with ID {self.mqtt_clientid}")
        if self.mqtt_login:
            if not self.mqtt_password:
                self.mqtt_password = None
            self.logger.debug("Sending username and password credentials")
            self.client.username_pw_set(self.mqtt_username, self.mqtt_password)
        if self.mqtt_use_tls:
            self.client.tls_set(ca_certs=self.mqtt_tls_ca_cert or None)

    def listener(self):
        try:
            self.callbacks_connect()
            self.connect()
            self.client.loop_start()
        except:
            self.logger.exception("Input listener error")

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
            self.logger.info(f"Connected to {self.mqtt_hostname} as {self.mqtt_clientid}")
        except Exception:
            self.logger.error(f"Could not connect to mqtt host: {self.mqtt_hostname}:{self.mqtt_port}")

    def subscribe(self):
        """Set up the subscriptions to the proper MQTT channels to listen to."""
        try:
            for channel in self.channels_measurement:
                self.logger.debug(f"Subscribing to MQTT topic '{self.channels_measurement[channel].name}'")
                self.client.subscribe(self.options_channels['subscribe_topic'][channel])
        except Exception:
            self.logger.error(f"Could not subscribe to MQTT channel '{self.mqtt_channel}'")

    def on_connect(self, client, obj, flags, rc):
        self.logger.debug(f"Connected: {rc}")
        self._comm_connected = (rc == 0)
        self.subscribe()

    def on_disconnect(self, client, userdata, rc):
        self.mqtt_note_disconnect(rc)

    # ------------------------------------------------------------------ #
    # AbstractBaseController.comm_* interface, consumed via
    # InputController.comm_*() (aot/controllers/controller_input.py) since
    # this driver runs on its own listener thread, not the polling loop.
    # ------------------------------------------------------------------ #
    def comm_capable(self):
        return True

    def comm_last_success(self):
        return self._comm_last_ts

    def comm_is_fault(self, channel=None):
        # Broker-connection state (on_connect/on_disconnect), not "a message
        # arrived recently" — a quiet publisher is not a broken link. Mirrors
        # the Output side's _shared_link.is_healthy() concept. A recent message
        # still proves the link alive (AbstractInput.mqtt_link_fault).
        return self.mqtt_link_fault()

    def comm_is_pending(self, channel=None):
        return False

    def on_subscribe(self, client, obj, mid, granted_qos):
        self.logger.debug(f"Subscribed to mqtt topic: {self.mqtt_channel}, {mid}, {granted_qos}")

    def on_log(self, mqttc, obj, level, string):
        self.logger.info(f"Log: {string}")

    def on_message(self, client, userdata, msg):
        # retained 메시지는 측정으로 저장하지 않는다 (기본) — 구독 직후 브로커가
        # 다시 보내는 낡은 값에 수신 시각(utcnow)이 붙어 '방금 잰 값'이 되기
        # 때문이다. 사정은 mqtt_paho_json.py 의 같은 자리 주석 참고. 이 입력에도
        # 페이로드 시각을 쓰는 설정이 없어 건너뛰는 것이 안전하다. 'Store retained
        # messages' 를 켜면 예전처럼 저장하고, 건너뛴 메시지는 _comm_last_ts 도
        # 갱신하지 않는다.
        if getattr(msg, 'retain', False) and not self.mqtt_store_retained:
            self.logger.debug(
                "Ignoring retained message on '{}' (Store retained messages is off)".format(
                    msg.topic))
            return

        try:
            payload = msg.payload.decode()
            self.logger.debug(f"Received message: topic: {msg.topic}, payload: {payload}")
        except Exception as exc:
            self.logger.error(f"Payload could not be decoded: {exc}")
            return

        # Any decodable message proves the broker link is alive, independent of
        # whether it maps to a configured channel below.
        self._comm_last_ts = time.time()

        datetime_utc = naive_utc(utc_now())
        measurement = {}
        channel = None
        for each_channel in self.channels_measurement:
            if self.options_channels['subscribe_topic'][each_channel] == msg.topic:
                self.logger.debug(f"Found channel {each_channel} with topic '{self.options_channels['subscribe_topic'][each_channel]}'")
                channel = each_channel

        if channel is None:
            self.logger.error(f"Could not determine channel for topic '{msg.topic}'")
            return

        if self._throttled(channel):
            self.logger.debug(f"Skipping message on '{msg.topic}': inside minimum store interval")
            return

        try:
            value = float(payload)
            self.logger.debug(f"Payload represents a float: {value}")
            measurement[channel] = {}
            measurement[channel]['measurement'] = self.channels_measurement[channel].measurement
            measurement[channel]['unit'] = self.channels_measurement[channel].unit
            measurement[channel]['value'] = value
            measurement[channel]['timestamp_utc'] = datetime_utc
            measurement = self.check_conversion(channel, measurement)

            if measurement:
                message, measurement = run_input_actions(self.unique_id, "", measurement, self.log_level_debug)

                self.logger.debug(f"Adding measurement to influxdb: {measurement}")
                add_measurements_influxdb(
                    self.unique_id,
                    measurement,
                    use_same_timestamp=INPUT_INFORMATION['measurements_use_same_timestamp'])
        except Exception as err:
            self.logger.error(f"Error processing message payload '{payload}': {err}")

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
