# coding=utf-8
#
# remote_output_pwm.py - Output for controlling a remote AoT PWM Output
#
import copy
import time
from threading import Thread

from flask_babel import lazy_gettext
from sqlalchemy import and_

from aot.databases.models import DeviceMeasurements, OutputChannel
from aot.outputs.base_output import AbstractOutput
from aot.utils.database import db_retrieve_table_daemon
from aot.utils.influx import add_measurements_influxdb, read_influxdb_single
from aot.utils.remote_aot_client import RemoteAoTClient, RemoteAoTError
from aot.utils.system_pi import return_measurement_info
from aot.utils.lazy_text import lazy_format

measurements_dict = {
    0: {
        'measurement': 'duty_cycle',
        'unit': 'percent'
    }
}

channels_dict = {
    0: {
        'types': ['pwm'],
        'measurements': [0]
    }
}

# Output information
OUTPUT_INFORMATION = {
    'output_name_unique': 'remote_output_pwm',
    'output_name': lazy_format("{} AoT Output: {}", lazy_gettext('Remote'), lazy_gettext('PWM')),
    'measurements_dict': measurements_dict,
    'channels_dict': channels_dict,
    'output_library': 'requests',
    'output_types': ['pwm'],

    'message': 'This Output allows remote control of another AoT PWM Output over a network using the API.',

    'options_disabled': ['interface'],

    'dependencies_module': [
        ('pip-pypi', 'requests', 'requests==2.33.0')
    ],

    'interfaces': ['API'],

    'custom_commands': [
        {
            'type': 'message',
            'default_value': """Set the Duty Cycle."""
        },
        {
            'id': 'duty_cycle',
            'type': 'float',
            'default_value': 0,
            'name': 'Duty Cycle',
            'phrase': lazy_gettext('The duty cycle to set')
        },
        {
            'id': 'set_duty_cycle',
            'type': 'button',
            'wait_for_return': True,
            'name': 'Set Duty Cycle'
        }
    ],

    'custom_options_message': lazy_gettext(
        'Enter the API key and IP/Host address of your remote AoT and save to populate '
        'the Remote Output dropdown selection. You will need to refresh the page after '
        'saving for the Remote AoT Output dropdown to populate. Configure which Remote '
        'AoT Output you would like to control and save again. You must select a PWM '
        'Output Channel for this to work. Selecting an On/Off, Volume, or other channel '
        'will cause an error. '
        'SECURITY: an AoT API key carries every permission of the user it belongs to, so '
        'this key grants control of the remote server. Keep TLS verification enabled '
        'unless you understand the risk — with it off, anyone who can intercept the '
        'connection can read the key.'),

    'custom_options': [
        {
            'id': 'host',
            'type': 'text',
            'default_value': '',
            'required': True,
            'name': "Remote AoT Host",
            'phrase': lazy_gettext('The host or IP address of the remote AoT (a port may be included, e.g. 192.168.0.9:8084)')
        },
        {
            'id': 'api_key',
            'type': 'text',
            'default_value': '',
            'required': True,
            'name': "Remote AoT API Key",
            'phrase': lazy_gettext('The API key of the remote AoT, exactly as shown on that server')
        },
        {
            'id': 'scheme',
            'type': 'select',
            'default_value': 'https',
            'options_select': [
                ('https', 'HTTPS'),
                ('http', 'HTTP')
            ],
            'name': lazy_gettext('Protocol'),
            'phrase': lazy_gettext('Use HTTPS unless the remote AoT is only reachable over plain HTTP on a trusted network')
        },
        {
            'id': 'verify_tls',
            'type': 'bool',
            'default_value': True,
            'name': lazy_gettext('Verify TLS Certificate'),
            'phrase': lazy_gettext('Verify the remote server certificate. Turn this off only for a self-signed certificate on a trusted network — while off, the API key can be read by a man in the middle')
        },
        {
            'id': 'request_timeout',
            'type': 'integer',
            'default_value': 60,
            'name': lazy_gettext('Request Timeout (Seconds)'),
            'phrase': lazy_gettext('HTTP read timeout for duty cycle commands. Must be longer than the slowest command on the remote host')
        },
        {
            'id': 'state_query_period',
            'type': 'integer',
            'default_value': 120,
            'name': "State Query Period (Seconds)",
            'phrase': lazy_gettext('How often to query the state of the output')
        }
    ],

    'custom_channel_options': [
        {
            'id': 'remote_output',
            'type': 'select_custom_choices',
            'default_value': '',
            'name': 'Remote AoT Output',
            'phrase': lazy_gettext('The Remote AoT Output to control')
        },
        {
            'id': 'state_startup',
            'type': 'select',
            'default_value': '',
            'options_select': [
                (-1, 'Do Nothing'),
                (0, 'Off'),
                ('set_duty_cycle', lazy_gettext('User Set Value')),
                ('last_duty_cycle', lazy_gettext('Last Known Value'))
            ],
            'name': lazy_gettext('Startup State'),
            'phrase': lazy_gettext('Set the state when AoT starts')
        },
        {
            'id': 'startup_value',
            'type': 'float',
            'default_value': 0.0,
            'name': "Start Duty Cycle",
            'phrase': lazy_gettext('The duty cycle to set at startup, if enabled')
        },
        {
            'id': 'state_shutdown',
            'type': 'select',
            'default_value': '',
            'options_select': [
                (-1, 'Do Nothing'),
                (0, 'Off'),
                ('set_duty_cycle', lazy_gettext('User Set Value'))
            ],
            'name': lazy_gettext('Shutdown State'),
            'phrase': lazy_gettext('Set the state when AoT shuts down')
        },
        {
            'id': 'shutdown_value',
            'type': 'float',
            'default_value': 0.0,
            'name': "Shutdown Duty Cycle",
            'phrase': lazy_gettext('The duty cycle to set at shutdown, if enabled')
        },
        {
            'id': 'pwm_invert_signal',
            'type': 'bool',
            'default_value': False,
            'name': lazy_gettext('Invert Signal'),
            'phrase': lazy_gettext('Invert the PWM signal')
        },
        {
            'id': 'pwm_invert_stored_signal',
            'type': 'bool',
            'default_value': False,
            'name': lazy_gettext('Invert Stored Signal'),
            'phrase': lazy_gettext('Invert the value that is saved to the measurement database')
        }
    ]
}


class OutputModule(AbstractOutput):
    """Control another AoT PWM output over a network via the AoT REST API.

    @phase active
    @stability stable
    @dependency AbstractOutput, requests
    """
    def __init__(self, output, testing=False):
        super().__init__(output, testing=testing, name=__name__)

        self.api_key = None
        self.host = None
        self.scheme = 'https'
        self.verify_tls = True
        self.request_timeout = 60
        self.state_query_period = None

        # HTTP/인증/TLS 는 공용 클라이언트가 담당한다 —
        # aot/utils/remote_aot_client.py 헤더 참조.
        self._client = None
        # 원격에 닿지만 고른 채널이 원격 목록에서 사라진 채널(parse_output_state_info).
        self._remote_missing = set()
        # 마지막 /api/outputs 조회가 닿았는가(None = 아직 조회 전). 닿지 않으면
        # 듀티를 모르는 것이므로 "모름"(fault)으로 보고한다 — on_off 와 같은 규칙.
        # 예전에는 이 판정이 없어 끊겨도 마지막 듀티가 그대로 보였다(장치화 계획 D5).
        self._remote_reachable = None

        self.api_output = None
        self.query_timer = 0

        self.setup_custom_options(
            OUTPUT_INFORMATION['custom_options'], output)

        output_channels = db_retrieve_table_daemon(
            OutputChannel).filter(OutputChannel.output_id == self.output.unique_id).all()
        self.options_channels = self.setup_custom_channel_options_json(
            OUTPUT_INFORMATION['custom_channel_options'], output_channels)

    def initialize(self):
        self.setup_output_variables(OUTPUT_INFORMATION)

        if self.api_key and self.host:
            self._client = RemoteAoTClient(
                host=self.host,
                api_key=self.api_key,
                scheme=self.scheme,
                verify_tls=self.verify_tls,
                request_timeout=self.request_timeout,
                logger_=self.logger)
            self.get_remote_output_information()
            if self.api_output:
                self.parse_remote_output_info()
            else:
                self.output_setup = False

        try:
            if self.output_setup:
                # Set up thread to query output states
                query_states = Thread(target=self.remote_state_query)
                query_states.daemon = True
                query_states.start()


                state_string = ""
            if self.options_channels['state_startup'][0] == 0:
                self.output_switch('off')
                self.logger.info("PWM turned off (0 % duty cycle)")
            elif self.options_channels['state_startup'][0] == 'set_duty_cycle':
                self.output_switch('on', amount=self.options_channels['startup_value'][0])
                self.logger.info("PWM set to {} % duty cycle (user-specified value)".format(
                    self.options_channels['startup_value'][0]))
            elif self.options_channels['state_startup'][0] == 'last_duty_cycle':
                device_measurement = db_retrieve_table_daemon(DeviceMeasurements).filter(
                    and_(DeviceMeasurements.device_id == self.unique_id,
                         DeviceMeasurements.channel == 0)).first()

                last_measurement = None
                if device_measurement:
                    channel, unit, measurement = return_measurement_info(device_measurement, None)
                    last_measurement = read_influxdb_single(
                        self.unique_id,
                        unit,
                        channel,
                        measure=measurement,
                        value='LAST')

                if last_measurement:
                    self.logger.info(
                        "PWM set to {} % duty cycle (last known value)".format(
                            last_measurement[1]))
                    self.output_switch('on', amount=last_measurement[1])
                else:
                    self.logger.error(
                        "Output instructed at startup to be set to "
                        "the last known duty cycle, but a last known "
                        "duty cycle could not be found in the measurement "
                        "database")
        except Exception as except_msg:
            self.logger.exception(
                "Output was unable to be setup: {err}".format(err=except_msg))

    def remote_state_query(self):
        """Periodically query output states"""
        while self.running:
            now = time.time()

            if self.state_query_period and self.query_timer < now:
                # allow_clear=False: 일시 실패 때도 채널 id 해석용 마지막 목록을
                # 남긴다. 그 낡은 목록으로 상태를 덮지는 않는다 — 못 읽었으면
                # 모르는 채로 두고 comm_is_fault() 가 "모름" 으로 보고한다.
                self.get_remote_output_information(allow_clear=False)
                if self._remote_reachable:
                    self.parse_output_state_info()
                self.query_timer = now + self.state_query_period

            time.sleep(1)

    def get_remote_output_information(self, allow_clear=True):
        if not self._client:
            self._remote_reachable = False
            if allow_clear:
                self.api_output = None
            return

        try:
            response_dict = self._client.outputs()
        except RemoteAoTError as err:
            # Previously an unreachable host raised out of this method and killed
            # the state-query thread, so the output stopped tracking the remote
            # for the rest of the process. Failures are now handled here.
            self.logger.error(f"Remote output information request failed: {err}")
            self._remote_reachable = False
            if allow_clear:
                self.api_output = None
            return

        self._remote_reachable = True
        self.api_output = response_dict

    def parse_remote_output_info(self):
        remote_output_choices = []

        if 'output devices' in self.api_output and self.api_output['output devices']:
            self.output_setup = True
            for each_out in self.api_output['output devices']:
                if ('unique_id' in each_out and
                        'output channels' in self.api_output and
                        self.api_output['output channels']):
                    for each_chan in self.api_output['output channels']:
                        if each_out["unique_id"] == each_chan["output_id"]:
                            name = f'{each_out["name"]}: [{each_out["interface"]}] CH{each_chan["channel"]}'
                            if each_chan['name']:
                                name += f': {each_chan["name"]}'
                            remote_output_choices.append(
                                (f'{each_out["unique_id"]},{each_chan["unique_id"]}', name))

        self.logger.debug(f"Remote Outputs: {remote_output_choices}")

        if self.output_setup:
            for each_chan in channels_dict:
                self.set_custom_channel_option(each_chan, "remote_output_choices", remote_output_choices)

    def parse_output_state_info(self):
        if not self.output_setup:
            self.logger.error("Output not set up, can't parse API info")
            return

        # A failed poll leaves api_output None. Without this guard the `'output
        # states' in self.api_output` test below raises TypeError inside the
        # state-query thread, which then dies silently and stops tracking the
        # remote for the rest of the process. (remote_output_on_off.py has
        # always had this guard; this file did not.)
        if not self.api_output:
            return

        for each_chan in channels_dict:
            if ('output states' in self.api_output and
                    self.options_channels['remote_output'][each_chan] and
                    ',' in self.options_channels['remote_output'][each_chan]):
                output_unique_id = self.options_channels['remote_output'][each_chan].split(",")[0]
                channel_unique_id = self.options_channels['remote_output'][each_chan].split(",")[1]

                device_channel = self.get_channel_entry_from_id(channel_unique_id)
                if device_channel is None:
                    # 원격에 닿았는데 고른 채널이 목록에 없다 = 원격에서 지워졌다.
                    # 마지막 상태를 계속 보이면 없는 장치를 켜져/꺼져 있다고 말하게
                    # 된다 — "모름"(fault)으로 보고한다(장치화 계획 D4).
                    if each_chan not in self._remote_missing:
                        self.logger.warning(
                            "Remote output channel %s no longer exists on the remote "
                            "AoT; reporting its state as unknown", channel_unique_id)
                    self._remote_missing.add(each_chan)
                    continue
                self._remote_missing.discard(each_chan)

                if (output_unique_id in self.api_output['output states'] and
                        str(device_channel) in self.api_output['output states'][output_unique_id]):
                    if self.api_output['output states'][output_unique_id][str(device_channel)]:
                        try:
                            self.output_states[each_chan] = float(
                                self.api_output['output states'][output_unique_id][str(device_channel)])
                        except Exception:
                            self.output_states[each_chan] = None

    def send_remote_output(self, channel, state):
        """Set the remote duty cycle. Returns True on success, False otherwise.

        The caller (output_switch) records the measurement, so a failure has to
        be reported rather than swallowed — otherwise a command that never
        reached the remote host is stored as if it had been applied.
        """
        if not self._client:
            self.logger.error("Remote AoT host or API key is not configured")
            return False

        if (not self.options_channels['remote_output'][channel] or
                ',' not in self.options_channels['remote_output'][channel]):
            self.logger.error("No remote output configured for this channel")
            return False

        output_unique_id = self.options_channels['remote_output'][channel].split(",")[0]
        channel_unique_id = self.options_channels['remote_output'][channel].split(",")[1]

        device_channel = self.get_channel_entry_from_id(channel_unique_id)
        if device_channel is None:
            self.logger.error("Could not resolve remote output channel")
            return False

        read_timeout = max(5, int(self.request_timeout or 15))
        try:
            self._client.set_output_duty_cycle(
                output_unique_id, device_channel, state,
                read_timeout=read_timeout)
        except RemoteAoTError as err:
            self.logger.error(f"Remote output request failed: {err}")
            return False

        self.output_states[channel] = state
        return True

    def get_channel_entry_from_id(self, channel_id):
        if not self.api_output or 'output channels' not in self.api_output:
            return

        for channel in self.api_output['output channels']:
            if channel_id == channel['unique_id']:
                return channel['channel']

        self.logger.error("Could not determine channel table.")

    def output_switch(self, state, output_type=None, amount=None, output_channel=0):
        measure_dict = copy.deepcopy(measurements_dict)

        if state == 'on':
            if self.options_channels['pwm_invert_signal'][output_channel]:
                amount = 100.0 - abs(amount)
        elif state == 'off':
            if self.options_channels['pwm_invert_signal'][output_channel]:
                amount = 100
            else:
                amount = 0

        if not self.send_remote_output(output_channel, amount):
            # The command never reached the remote host. Returning before the
            # influx write matters: storing the duty cycle here would record a
            # value the remote output never took, and every later reading of
            # "last known duty cycle" (including the 'last_duty_cycle' startup
            # state above) would trust it.
            msg = "Failed to set duty cycle on the remote AoT"
            return 1, msg

        self.logger.debug("Duty cycle set to {dc:.2f} %".format(dc=amount))

        if self.options_channels['pwm_invert_stored_signal'][output_channel]:
            amount = 100.0 - abs(amount)

        measure_dict[0]['value'] = amount
        add_measurements_influxdb(self.unique_id, measure_dict)

        return 0, "success"

    def comm_is_fault(self, output_channel=0):
        """접속정보가 없으면 fault — on_off 쪽과 같은 이유.

        보고하지 않으면 output_state() 가 None 을 돌려주고 /outputstate 응답에
        이 출력만 null 로 남는다.
        """
        if not self._client:
            return True
        # None = 아직 조회 전 — 시작 직후를 고장으로 보고하지 않는다.
        if self._remote_reachable is False:
            return True
        if output_channel in self._remote_missing:
            return True
        return super().comm_is_fault(output_channel)

    def is_on(self, output_channel=0):
        if self.is_setup():
            try:
                return self.output_states[output_channel]
            except Exception as e:
                self.logger.error("Status check error: {}".format(e))

    def is_setup(self):
        return self.output_setup

    def stop_output(self):
        """Called when Output is stopped."""
        if self.is_setup():
            for channel in channels_dict:
                if self.options_channels['state_shutdown'][channel] == 0:
                    self.output_switch('off')
                elif self.options_channels['state_shutdown'][channel] == 'set_duty_cycle':
                    self.output_switch('on', amount=self.options_channels['shutdown_value'][channel])
        self.running = False

    def set_duty_cycle(self, args_dict):
        if 'duty_cycle' not in args_dict:
            self.logger.error("Cannot set without duty cycle")
            return
        return_str = self.control.output_on(
            self.output.unique_id,
            output_type='pwm',
            amount=args_dict["duty_cycle"],
            output_channel=0)
        return f"Setting duty cycle: {return_str}"
