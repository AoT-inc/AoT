# coding=utf-8
"""
This module contains the AbstractInput Class which acts as a template
for all inputs.  It is not to be used directly. The AbstractInput Class
ensures that certain methods and instance variables are included in each
Input.

All Inputs should inherit from this class and overwrite methods that raise
NotImplementedErrors
"""
import datetime
import logging
import time

from aot.controllers.abstract_base_controller import AbstractBaseController
from aot.databases.models import Input
from aot.utils.database import disabled_measurement_channels
from aot.utils.timekit import naive_utc, utc_now


class AbstractInput(AbstractBaseController):
    """
    Base Input class that ensures certain methods and values are present
    in inputs.
    """
    def __init__(self, input_dev, testing=False, name=__name__):
        if not testing:
            super().__init__(input_dev.unique_id, testing=testing, name=__name__)
        else:
            super().__init__(None, testing=testing, name=__name__)

        self.logger = None
        self.setup_logger(testing=testing, name=name, input_dev=input_dev)
        self.input_dev = input_dev
        self._measurements = None
        self.return_dict = {}
        self.filter_avg = {}
        self.avg_max = {}
        self.avg_index = {}
        self.avg_meas = {}
        # [L2] 위치의 정본은 배치 — locate/resolve_coords 우선, 행 컬럼은 리졸버의
        # 레거시 폴백 안에서만 읽힌다(배치가 없을 때 대지 기준 파생 포함).
        self.latitude = self.longitude = None
        try:
            from aot.utils.timekit import resolve_coords
            _lat, _lng, _src = resolve_coords(input_dev)
            if _lat is not None and _lng is not None:
                self.latitude, self.longitude = _lat, _lng
        except Exception:
            pass
        self.acquiring_measurement = False
        self.running = True

        if not testing:
            self.unique_id = input_dev.unique_id
            self.initialize_measurements()

    def __iter__(self):
        """Support the iterator protocol."""
        return self

    def __repr__(self):
        """Representation of object."""
        return_str = '<{cls}'.format(cls=type(self).__name__)
        if self._measurements:
            for each_channel, channel_data in self._measurements.items():
                return_str += '({ts},{chan},{meas},{unit},{val})'.format(
                    ts=channel_data['time'],
                    chan=each_channel,
                    meas=channel_data['measurement'],
                    unit=channel_data['unit'],
                    val=channel_data['value'])
            return_str += '>'
            return return_str
        else:
            return "Measurements dictionary empty"

    def __str__(self):
        """Return measurement information."""
        return_str = ''
        skip_first_separator = False
        if self._measurements:
            for each_channel, channel_data in self._measurements.items():
                if skip_first_separator:
                    return_str += ';'
                else:
                    skip_first_separator = True
                return_str += '{ts},{chan},{meas},{unit},{val}'.format(
                    ts=channel_data['time'],
                    chan=each_channel,
                    meas=channel_data['measurement'],
                    unit=channel_data['unit'],
                    val=channel_data['value'])
            return return_str
        else:
            return "Measurements dictionary empty"

    def __next__(self):
        return self.next()

    def next(self):
        """Get next measurement reading."""
        if self.read():  # raised an error
            raise StopIteration  # required
        return self.measurements

    @property
    def measurements(self):
        """Store measurements."""
        if self._measurements is None:  # update if needed
            self.read()
        return self._measurements

    def initialize(self):
        self.logger.error(
            "{cls} did not overwrite the initialize() method. All "
            "subclasses of the AbstractInput class are required to overwrite "
            "this method".format(cls=type(self).__name__))
        raise NotImplementedError

    def get_measurement(self):
        self.logger.error(
            "{cls} did not overwrite the get_measurement() method. All "
            "subclasses of the AbstractInput class are required to overwrite "
            "this method".format(cls=type(self).__name__))
        raise NotImplementedError

    def read(self):
        """
        Takes a reading

        :returns: None on success or 1 on error
        """
        self._measurements = None
        try:
            self._measurements = self.get_measurement()
            if self._measurements is not None:
                return  # success - no errors
        except TimeoutError as error:
            msg = "TimeoutError: {}".format(error)
            if logging.getLevelName(self.logger.getEffectiveLevel()) == 'DEBUG':
                self.logger.exception(msg)
            else:
                self.logger.error(msg)
        except IOError as e:
            msg = "{cls}.get_measurement() method raised IOError: " \
                  "{err}".format(cls=type(self).__name__, err=e)
            if logging.getLevelName(self.logger.getEffectiveLevel()) == 'DEBUG':
                self.logger.exception(msg)
            else:
                self.logger.error(msg)
        except Exception as e:
            msg = "{cls} raised an exception when taking a reading: " \
                  "{err}".format(cls=type(self).__name__, err=e)
            if logging.getLevelName(self.logger.getEffectiveLevel()) == 'DEBUG':
                self.logger.exception(msg)
            else:
                self.logger.error(msg)
        return 1

    def initialize_measurements(self):
        try:
            if self.device_measurements:
                return
        except Exception:
            pass
        self.setup_device_measurement(self.unique_id)

    def is_enabled(self, channel):
        if channel not in self.channels_measurement:
            self.logger.error(f"Channel {channel} not found by is_enabled()")
            return
        # channels_measurement 는 컨트롤러 기동 때 뜬 스냅샷이라, 설정에서
        # 채널을 켜고 끈 결과가 재시작 전까지 반영되지 않았다. 정본인 DB 를
        # 짧은 TTL 로 다시 읽는다.
        return channel not in disabled_measurement_channels(self.unique_id)

    def setup_logger(self, testing=None, name=None, input_dev=None):
        name = name if name else __name__
        if not testing and input_dev:
            log_name = "{}_{}".format(name, input_dev.unique_id.split('-')[0])
        else:
            log_name = name
        self.logger = logging.getLogger(log_name)
        if not testing and input_dev:
            if input_dev.log_level_debug:
                self.logger.setLevel(logging.DEBUG)
            else:
                # 시스템 전역 로그 규칙: 장치 단위 INFO/WARNING 은 사용자가
                # log_level_debug 옵션을 켠 경우에만 기록. 기본은 ERROR 이상만 저장.
                self.logger.setLevel(logging.ERROR)
            
    def start_input(self):
        """Not used yet."""
        self.running = True
    
    def pre_stop(self):
        """Executed when the controller is instructed to stop."""
        pass

    def stop_input(self):
        """Called when Input is deactivated."""
        self.running = False

    # ------------------------------------------------------------------ #
    # MQTT 수신 입력의 통신 판정 (comm_* 계약) — mqtt_paho·mqtt_paho_json·ecowitt_mqtt·
    # chirpstack_MQTT_jmespath 가 같이 쓴다. 드라이버는 `_comm_connected`(on_connect/
    # on_disconnect)·`_comm_last_ts`(마지막 메시지)·`mqtt_keepalive` 를 둔다.
    #
    # 예전에는 "지금 이 순간 브로커에 붙어 있는가" 하나만 봤다. 연결이 끊겼다 붙었다를
    # 되풀이하면(같은 Client ID 를 쓰는 다른 접속이 서로를 밀어내는 경우 등) 값은 계속
    # 들어오는데 조회한 순간이 끊긴 틈이면 '응답 없음' 이 됐다(2026-11-13 00:12: 미러
    # 입력 8개가 13초 전에 값을 받았는데 comm_offline 목록에 들었다). 받은 메시지는 링크가
    # 살아 있었다는 증거이므로, 끊긴 상태라도 마지막 메시지가 keepalive 의 1.5 배(최소
    # 60 초) 안이면 고장으로 보지 않는다. 조용한 발행자를 고장으로 보지 않는 것은 그대로다
    # (연결돼 있으면 메시지가 없어도 정상).
    # ------------------------------------------------------------------ #
    MQTT_RECENT_FACTOR = 1.5
    MQTT_RECENT_MIN_S = 60.0
    #: 이 시간 안에 비정상 끊김이 이만큼이면 한 번 ERROR 로 남긴다(입력 로거 기본 레벨이 ERROR 다).
    MQTT_FLAP_WINDOW_S = 600.0
    MQTT_FLAP_COUNT = 3

    def mqtt_recent_window(self):
        """끊긴 상태에서도 정상으로 볼 '최근 메시지' 기간(초)."""
        try:
            keepalive = float(getattr(self, 'mqtt_keepalive', None) or 0)
        except (TypeError, ValueError):
            keepalive = 0.0
        return max(self.MQTT_RECENT_MIN_S, keepalive * self.MQTT_RECENT_FACTOR)

    def mqtt_link_fault(self, now=None):
        """브로커 링크 고장인가: 끊겨 있고, 최근 메시지로도 살아 있음이 증명되지 않을 때만 True."""
        if getattr(self, '_comm_connected', False):
            return False
        last = getattr(self, '_comm_last_ts', None)
        if last is None:
            return True
        now = time.time() if now is None else now
        return (now - last) > self.mqtt_recent_window()

    def mqtt_note_disconnect(self, rc, now=None):
        """on_disconnect 공통 처리 — 연결 상태를 내리고, 비정상 끊김(rc != 0)이 잦으면 ERROR 한 줄.

        단발 끊김은 DEBUG(자동 재연결이 곧 붙인다), 10 분에 3 번 이상이면 그 10 분에 한 번 ERROR.
        끊김 이유가 남지 않아 원인을 못 찾았던 일(2026-11-13)을 되풀이하지 않으려는 것이다.
        """
        self._comm_connected = False
        if not rc:
            self.logger.debug("MQTT disconnected: rc=%s", rc)
            return
        now = time.time() if now is None else now
        drops = [t for t in (getattr(self, '_mqtt_drops', None) or [])
                 if now - t < self.MQTT_FLAP_WINDOW_S]
        drops.append(now)
        self._mqtt_drops = drops
        last_logged = getattr(self, '_mqtt_flap_logged', None)
        if len(drops) >= self.MQTT_FLAP_COUNT and (
                last_logged is None or now - last_logged >= self.MQTT_FLAP_WINDOW_S):
            self._mqtt_flap_logged = now
            self.logger.error(
                "MQTT link dropped %d times in %d min (last rc=%s). If messages keep arriving "
                "between drops, another client may be using the same Client ID '%s'.",
                len(drops), int(self.MQTT_FLAP_WINDOW_S // 60), rc,
                getattr(self, 'mqtt_clientid', None))
        else:
            self.logger.debug("MQTT disconnected: rc=%s", rc)

    def value_get(self, channel):
        """
        Returns the value of a channel, if set.
        :param channel: measurement channel
        :type channel: int
        :return: measurement value
        :rtype: float
        """
        if (channel in self.return_dict and
                'value' in self.return_dict[channel]):
            return self.return_dict[channel]['value']

    def value_set(self, chan, value, timestamp=None):
        """
        Sets the measurement value for a channel
        :param chan: measurement channel
        :type chan: int
        :param value: measurement value
        :type value: float
        :param timestamp: measurement timestamp
        :type timestamp: datetime.datetime
        :return:
        """
        if value is None:
            self.logger.error(
                f"Error 100: Cannot set a value of '{value}' of type {type(value)}. Must be a float or string "
                f"representing a float. See https://aot-inc.github.io/AoT/Error-Codes#error-100 for more info.")
            return

        if not self.is_enabled(chan):
            return

        self.return_dict[chan]['value'] = float(value)

        if timestamp:
            self.return_dict[chan]['timestamp_utc'] = timestamp
        else:
            self.return_dict[chan]['timestamp_utc'] = naive_utc(utc_now())

    #
    # Accessory functions
    #

    def filter_average(self, name, init_max=0, measurement=None):
        """
        Return the average of several recent measurements
        Use to smooth erratic measurements

        :param name: name of the measurement
        :param init_max: initialize_measurements variables for this name
        :param measurement: add measurement to pool and return average of past init_max measurements
        :return: int or float, whichever measurements come in as
        """
        if name not in self.filter_avg:
            self.filter_avg[name] = {}
            if init_max < 2:
                self.logger.error("init_max must be greater than 1")
            else:
                self.filter_avg[name]['max'] = init_max
                self.filter_avg[name]['meas'] = []
                self.filter_avg[name]['index'] = 0

        if measurement is None:
            return

        if 0 <= self.filter_avg[name]['index'] < len(self.filter_avg[name]['meas']):
            self.filter_avg[name]['meas'][self.filter_avg[name]['index']] = measurement
        else:
            self.filter_avg[name]['meas'].append(measurement)
        average = sum(self.filter_avg[name]['meas']) / float(len(self.filter_avg[name]['meas']))

        if self.filter_avg[name]['index'] >= self.filter_avg[name]['max'] - 1:
            self.filter_avg[name]['index'] = 0
        else:
            self.filter_avg[name]['index'] += 1

        return average

    def is_acquiring_measurement(self):
        return self.acquiring_measurement

    def set_custom_option(self, option, value):
        return self._set_custom_option(Input, self.unique_id, option, value)

    def get_custom_option(self, option, default_return=None):
        return self._get_custom_option(Input, self.unique_id, option, default_return=default_return)

    def delete_custom_option(self, option):
        return self._delete_custom_option(Input, self.unique_id, option)
