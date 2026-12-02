# coding=utf-8
#
# remote_output_on_off.py - Output for controlling a remote AoT On/Off Output
#
import time
from threading import Thread

from flask_babel import lazy_gettext

from aot.databases.models import OutputChannel
from aot.outputs.base_output import AbstractOutput
from aot.utils.database import db_retrieve_table_daemon
from aot.utils.remote_aot_client import RemoteAoTClient, RemoteAoTError
from aot.utils.lazy_text import lazy_format
from aot.utils.timekit import utc_now

measurements_dict = {
    0: {
        'measurement': 'duration_time',
        'unit': 's'
    }
}

channels_dict = {
    0: {
        'types': ['on_off'],
        'measurements': [0]
    }
}

#: 기한 없는 켜짐에 붙이는 기한(초)의 하한. 실제 기한은 상태 조회 주기의 3배다 —
#: 조회 한두 번을 놓쳐도 꺼지지 않고, 연결이 끊기면 그만큼 뒤에 꺼진다.
LEASE_MIN_S = 60
#: 상태 조회 주기를 꺼 둔(0) 출력이 기한을 연장할 때 쓰는 주기(초).
LEASE_FALLBACK_PERIOD_S = 120

# Output information
OUTPUT_INFORMATION = {
    'output_name_unique': 'remote_output',
    'output_name': lazy_format("{} AoT Output: {}", lazy_gettext('Remote'), lazy_gettext('On/Off')),
    'measurements_dict': measurements_dict,
    'channels_dict': channels_dict,
    'output_library': 'requests',
    'output_types': ['on_off'],

    # The remote API POST response confirms the command was applied; the periodic
    # status poll corrects drift. Small window covers the HTTP round-trip.
    'command_timeout_default_s': 5,

    'message': 'This Output allows remote control of another AoT On/Off Output over a network using the API.',

    'options_enabled': [
        'button_on',
        'button_send_duration'
    ],
    'options_disabled': ['interface'],

    'dependencies_module': [
        ('pip-pypi', 'requests', 'requests==2.33.0'),
    ],

    'interfaces': ['API'],

    'custom_options_message': lazy_gettext(
        'Enter the API key and IP/Host address of your remote AoT and save to populate '
        'the Remote Output dropdown selection. You will need to refresh the page after '
        'saving for the Remote AoT Output dropdown to populate. Configure which Remote '
        'AoT Output you would like to control and save again. You must select an On/Off '
        'Output Channel for this to work. Selecting a PWM, Volume, or other channel will '
        'cause an error. '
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
            'id': 'state_query_period',
            'type': 'integer',
            'default_value': 120,
            'name': "State Query Period (Seconds)",
            'phrase': lazy_gettext('How often to query the state of the output')
        },
        {
            'id': 'request_timeout',
            'type': 'integer',
            'default_value': 60,
            'name': "Request Timeout (Seconds)",
            'phrase': lazy_gettext('HTTP read timeout for ON/OFF commands. Must be longer than the slowest command on the remote host (e.g. if the remote command has time.sleep(15), set this to at least 20).')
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
            'default_value': -1,
            'options_select': [
                (-1, 'Do Nothing'),
                (0, 'Off'),
                (1, 'On')
            ],
            'name': lazy_gettext('Startup State'),
            'phrase': lazy_gettext('Set the state when AoT starts')
        },
        {
            'id': 'state_shutdown',
            'type': 'select',
            'default_value': -1,
            'options_select': [
                (-1, 'Do Nothing'),
                (0, 'Off'),
                (1, 'On')
            ],
            'name': lazy_gettext('Shutdown State'),
            'phrase': lazy_gettext('Set the state when AoT shuts down')
        },
        {
            'id': 'on_link_loss',
            'type': 'select',
            'default_value': 'off_at_deadline',
            'options_select': [
                ('off_at_deadline', lazy_gettext('Turn off when the deadline passes')),
                ('keep', lazy_gettext('Keep the last state'))
            ],
            'name': lazy_gettext('If the Connection Is Lost'),
            'phrase': lazy_gettext(
                'An On without a duration is sent with a deadline that this server keeps '
                'extending while it can reach the remote AoT. If the connection is lost, the '
                'remote turns the output off when the deadline passes. "Keep the last state" '
                'sends no deadline, so the remote output stays on until it is told otherwise.')
        },
        {
            'id': 'command_force',
            'type': 'bool',
            'default_value': False,
            'name': lazy_gettext('Force Command'),
            'phrase': lazy_gettext('Always send the command if instructed, regardless of the current state')
        },
        {
            'id': 'trigger_functions_startup',
            'type': 'bool',
            'default_value': False,
            'name': lazy_gettext('Trigger Functions at Startup'),
            'phrase': lazy_gettext('Whether to trigger functions when the output switches at startup')
        }
    ]
}


class OutputModule(AbstractOutput):
    """Control another AoT On/Off output over a network via the AoT REST API.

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
        self.state_query_period = None
        self.request_timeout = 60

        # HTTP/인증/TLS 는 전부 공용 클라이언트가 담당한다. 예전에는 이 파일과
        # remote_output_pwm.py 가 각자 requests 호출을 갖고 있어 verify=False 가
        # 네 곳에 흩어져 있었다(aot/utils/remote_aot_client.py 헤더 참조).
        self._client = None

        self.api_output = None
        self.query_timer = 0

        # Communication status. Two independent levels, because "I can reach the
        # remote AoT" and "the remote AoT can reach its device" are different
        # questions and either one failing means we do not know our own state:
        #
        #   _remote_reachable    — did the last /api/outputs poll succeed
        #                          (None = not polled yet, so a fresh start is
        #                          not reported as a failure)
        #   _remote_device_fault — channels the REMOTE AoT itself reports as
        #                          'fault'. It runs the same status stack we do,
        #                          so its verdict about its own device is more
        #                          authoritative than anything we could infer,
        #                          and is passed straight through rather than
        #                          being flattened into on/off.
        self._remote_reachable = None
        self._remote_device_fault = set()
        # 원격에 닿지만 고른 채널이 원격 목록에서 사라진 채널(parse_output_state_info).
        self._remote_missing = set()
        # 기한(lease)을 붙여 켠 채널 — 기한 없는 켜짐을 "끊기면 기한 끝에 끔" 으로
        # 보낸 것. 상태 조회 때마다 연장한다(_renew_leases, 장치화 계획 D4b).
        self._leased = set()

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

                for channel in channels_dict:
                    if self.options_channels['state_startup'][channel] == 1:
                        self.output_switch("on", output_channel=channel)
                    elif self.options_channels['state_startup'][channel] == 0:
                        self.output_switch("off", output_channel=channel)
                    else:
                        continue

                    startup = 'ON' if self.options_channels['state_startup'][channel] else 'OFF'
                    self.logger.info(f"Output setup and turned {startup}")

                    if self.options_channels['trigger_functions_startup'][channel]:
                        try:
                            self.check_triggers(self.unique_id, output_channel=channel)
                        except Exception as err:
                            self.logger.error(
                                f"Could not check Trigger for channel {channel} of output {self.unique_id}: {err}")
        except Exception as except_msg:
            self.logger.exception(
                "Output was unable to be setup: {err}".format(err=except_msg))

    def remote_state_query(self):
        """Periodically query output states"""
        while self.running:
            now = time.time()

            period = self.state_query_period
            if not period and self._leased:
                # 조회를 꺼 두었어도 기한을 붙인 켜짐은 연장해야 한다.
                period = self._lease_seconds() / 3.0
            if period and self.query_timer < now:
                # allow_clear=False: keep last good api_output on transient failure
                # so send_remote_output can still resolve channel ids.
                self.get_remote_output_information(allow_clear=False)
                # **폴이 실패했으면 상태 반영을 건너뛴다.** allow_clear=False 는
                # 채널 id 해석을 위해 마지막 성공분을 일부러 남겨 두는데, 그
                # 낡은 payload 를 parse_output_state_info() 에 그대로 흘리면
                # confirm_command(..., 'remote-status') 가 몇 분 전 상태를
                # "장치가 방금 이렇게 보고했다" 로 기록한다. 그러면 (1) 원격에서
                # 이미 바뀐 상태가 옛 값으로 되돌아가고, (2) want_on=True 인
                # 경우 output_time_turned_on 이 재앵커링돼 진행 중인 개방
                # 시간이 잘린다. 못 읽었으면 모르는 채로 두는 것이 맞다 —
                # comm_is_fault() 가 이미 _remote_reachable=False 를 fault 로
                # 보고하므로 화면에도 "모름"으로 드러난다.
                if self._remote_reachable:
                    self.parse_output_state_info()
                    self._renew_leases()
                self.query_timer = now + period

            time.sleep(1)

    def get_remote_output_information(self, allow_clear=True):
        """Fetch output list from the remote host.

        allow_clear=False: on transient failure keep the last good api_output so
        send_remote_output can still resolve channels during a temporary outage.
        """
        if not self._client:
            self._remote_reachable = False
            if allow_clear:
                self.api_output = None
            return

        try:
            response_dict = self._client.outputs()
        except RemoteAoTError as err:
            # Unreachable, rejected auth or a non-200 body all mean the same
            # thing here: no usable state, so our view of every channel on that
            # host is stale from this moment regardless of what was last seen.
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
                    # The remote's reported state is the authoritative report:
                    # route through confirm_command to resolve pending, correct
                    # optimistic state and clear faults (drift correction).
                    remote_state = self.api_output['output states'][output_unique_id][str(device_channel)]
                    if remote_state == "on":
                        self._remote_device_fault.discard(each_chan)
                        self.confirm_command(each_chan, True, 'remote-status')
                    elif remote_state == "off":
                        self._remote_device_fault.discard(each_chan)
                        self.confirm_command(each_chan, False, 'remote-status')
                    elif remote_state == "fault":
                        # The remote AoT reaches us fine but cannot confirm its
                        # OWN device. Passed through as our fault instead of
                        # being dropped: without this the channel would keep
                        # showing its last known on/off, i.e. we would report a
                        # state that the machine actually holding the device has
                        # already declared unknown.
                        self._remote_device_fault.add(each_chan)
                    # 'pending' is transient (a command in flight on the remote)
                    # and resolves to on/off/fault on a later poll — left alone
                    # so a normal command round-trip does not flap the display.

    def send_remote_output(self, channel, state, duration=None, renew_session=False):
        if not self._client:
            raise RuntimeError("Remote AoT host or API key is not configured")

        if (not self.options_channels['remote_output'][channel] or
                ',' not in self.options_channels['remote_output'][channel]):
            raise RuntimeError("No remote output configured for this channel")

        output_unique_id = self.options_channels['remote_output'][channel].split(",")[0]
        channel_unique_id = self.options_channels['remote_output'][channel].split(",")[1]

        device_channel = self.get_channel_entry_from_id(channel_unique_id)
        if device_channel is None:
            raise RuntimeError("Could not resolve remote output channel")

        # read timeout = self.request_timeout (configurable, default 60 s) — it
        # must outlast the slowest handler on the remote host. The connect
        # timeout stays short so a dead host fails fast (client default).
        read_timeout = max(5, int(self.request_timeout or 15))
        try:
            # Raises unless the remote answered 200 AND reported success; a
            # non-success body must not be read as an applied command.
            self._client.set_output_state(
                output_unique_id, device_channel, state,
                read_timeout=read_timeout,
                duration=duration, renew_session=renew_session)
        except RemoteAoTError as err:
            self.logger.error(f"Remote output request failed: {err}")
            raise RuntimeError(str(err))
        # Success: the remote applied the command. State confirmation is handled
        # by the caller (output_switch -> confirm_command).

    def get_channel_entry_from_id(self, channel_id):
        if not self.api_output or 'output channels' not in self.api_output:
            return

        for channel in self.api_output['output channels']:
            if channel_id == channel['unique_id']:
                return channel['channel']

        self.logger.error("Could not determine channel table.")

    def confirmation_capable(self):
        """The remote AoT reports each output's actual state (POST response +
        periodic status poll), so commands are confirmed, not fire-and-forget."""
        return True

    def comm_is_fault(self, output_channel=0):
        """Fault if we cannot reach the remote AoT, or if the remote AoT says it
        cannot reach the device — plus the usual per-command timeout.

        Reaching the remote host successfully is what makes this output "online"
        at the transport level; but a healthy API connection to a machine whose
        own device is offline is still not a working output, so the remote's
        verdict is honoured rather than masked by our successful connection.
        """
        # 접속정보가 없으면 원격 장치를 관측할 수도 조작할 수도 없다. 이걸 fault
        # 로 보고하지 않으면 is_setup() 이 False 라 is_on() 이 None 을 돌려주고,
        # output_state() 가 그대로 None 을 반환해 /outputstate 응답에 이 출력만
        # **null** 로 남는다(다른 출력은 'on'/'off'). 화면은 그 null 을 상태
        # 없음으로 그리고, 사용자는 무엇이 잘못됐는지 알 방법이 없다 —
        # 청사진이 만든 직후의 원격 출력이 정확히 이 상태다(host 가 빈 값).
        if not self._client:
            return True

        # None = no poll has completed yet. Not a fault: at startup the state
        # thread has simply not run, and reporting every remote output as failed
        # for the first poll interval would be a false alarm.
        if self._remote_reachable is False:
            return True
        if output_channel in self._remote_device_fault:
            return True
        if output_channel in self._remote_missing:
            return True
        return super().comm_is_fault(output_channel)

    def _lease_seconds(self):
        period = self.state_query_period or LEASE_FALLBACK_PERIOD_S
        try:
            period = float(period)
        except (TypeError, ValueError):
            period = LEASE_FALLBACK_PERIOD_S
        return max(LEASE_MIN_S, 3 * period)

    def _keeps_on_link_loss(self, output_channel):
        try:
            return self.options_channels['on_link_loss'][output_channel] == 'keep'
        except Exception:
            return False   # 설정이 없으면 기본값(기한 끝에 끔) — 더 안전한 쪽

    def _deadline_for(self, output_channel, seconds):
        """원격에 실을 켜짐 기한. 기한이 있는 켜짐은 그대로, 없으면 lease 를 붙인다.

        상위 연결이 끊겼을 때 하위 출력의 기본 동작은 "기한이 끝나면 끈다" 다
        (사용자 결정 26-11-14). 기한 없는 켜짐도 lease 를 붙여 보내고 상태 조회
        때마다 연장한다. 출력마다 "유지" 를 고르면 예전처럼 기한 없이 보낸다.
        """
        if seconds and seconds > 0:
            self._leased.discard(output_channel)
            return seconds
        if self._keeps_on_link_loss(output_channel):
            self._leased.discard(output_channel)
            return None
        self._leased.add(output_channel)
        return self._lease_seconds()

    def _remote_state(self, output_channel):
        """마지막 조회에서 원격이 보고한 상태('on'/'off'/'fault'/'pending'). 모르면 None."""
        try:
            link = self.options_channels['remote_output'][output_channel]
            out_id, chan_id = link.split(',')[:2]
            device_channel = self.get_channel_entry_from_id(chan_id)
            return self.api_output['output states'][out_id][str(device_channel)]
        except Exception:
            return None

    def _renew_leases(self):
        """기한을 붙여 켠 채널의 기한을 다시 늘린다(상태 조회 직후, 원격에 닿을 때만).

        원격이 이미 꺼졌다고 보고하면 연장하지 않는다 — 하위의 안전 규칙이나 다른
        명령이 끈 것을 연장 요청이 다시 켜면 "마지막 명령을 따른다" 가 깨진다.
        끈 사실은 같은 조회의 parse_output_state_info() 가 이 서버 상태에 반영한다.
        """
        for ch in list(self._leased):
            if not self.output_states.get(ch):
                self._leased.discard(ch)
                continue
            if self._remote_state(ch) != 'on':
                continue
            try:
                self.send_remote_output(
                    ch, True, duration=self._lease_seconds(), renew_session=True)
            except Exception as err:
                # 다음 조회에서 다시 시도한다. 그 사이 기한이 끝나면 원격이 끈다.
                self.logger.warning("Could not extend the remote deadline: %s", err)

    def _remaining_seconds(self, output_channel):
        """지금 켜져 있어야 할 남은 시간(초). 기한 없는 켜짐이면 None."""
        until = (getattr(self, 'output_on_until', None) or {}).get(output_channel)
        if until is not None and (getattr(self, 'output_on_duration', None) or {}).get(output_channel):
            left = (until - utc_now()).total_seconds()
            return left if left > 0 else None
        pending = (getattr(self, '_cmd_duration', None) or {}).get(output_channel)
        return pending if pending else None

    def _resend_command(self, output_channel, intent_state):
        try:
            on = intent_state == 'on'
            self.send_remote_output(
                output_channel, on,
                duration=(self._deadline_for(output_channel, self._remaining_seconds(output_channel))
                          if on else None))
            return True
        except Exception:
            return False

    def on_timer_retargeted(self, output_channel, seconds, renew=False):
        """이 서버의 타이머가 연장·이어받기로 바뀌면 원격 타이머도 맞춘다.

        원격은 켤 때 받은 길이로 스스로 끄므로(output_switch 참조), 여기서
        알리지 않으면 이 서버는 켜져 있다고 믿는데 원격은 옛 끝 시각에 꺼진다.
        """
        if not seconds or seconds <= 0:
            return
        self._leased.discard(output_channel)   # 이제 기한 있는 켜짐이다
        self.send_remote_output(
            output_channel, True, duration=seconds, renew_session=renew)

    def output_switch(self, state, output_type=None, amount=None, output_channel=0):
        # Returns an opt-in (code, msg) tuple: code 0 = success, 1 = failure.
        # base_output.output_on_off() detects this tuple and propagates a
        # failure return code to the caller (e.g. the timer widget) instead of
        # always reporting success.
        prev_state = bool(self.output_states.get(output_channel) or False)
        try:
            if state == 'on':
                # 켜짐 시간은 원격에도 실어 보낸다. 끄는 명령은 이 서버도 끝에
                # 보내지만(이중 OFF 는 무해), 그 사이 연결이 끊기면 원격이 자기
                # 타이머로 끈다 — 예전에는 state 만 보내서 켜진 채 남았다.
                duration = None
                if output_type in ('sec', None) and amount:
                    duration = abs(float(amount))
                self.send_remote_output(
                    output_channel, True,
                    duration=self._deadline_for(output_channel, duration))
            elif state == 'off':
                self._leased.discard(output_channel)
                self.send_remote_output(output_channel, False)
            # POST succeeded -> the remote applied it. Arm the state machine and
            # confirm synchronously (the status poll later corrects any drift).
            self.begin_command(output_channel, state, prev_state, dispatched_ok=True)
            self.confirm_command(output_channel, state == 'on', 'remote-post')
            return 0, "success"
        except Exception as e:
            msg = "State change error: {}".format(e)
            self.logger.exception(msg)
            # Dispatch failed -> no phantom on; leave prior state untouched.
            self.begin_command(output_channel, state, prev_state, dispatched_ok=False)
            return 1, msg

    def is_on(self, output_channel=0):
        if self.is_setup():
            try:
                return self.resolve_is_on(
                    output_channel, bool(self.output_states.get(output_channel) or False))
            except Exception as e:
                self.logger.error("Status check error: {}".format(e))

    def is_setup(self):
        return self.output_setup

    def stop_output(self):
        """Called when Output is stopped."""
        if self.is_setup():
            for channel in channels_dict:
                if self.options_channels['state_shutdown'][channel] == 1:
                    self.output_switch('on', output_channel=channel)
                elif self.options_channels['state_shutdown'][channel] == 0:
                    self.output_switch('off', output_channel=channel)
        self.running = False
