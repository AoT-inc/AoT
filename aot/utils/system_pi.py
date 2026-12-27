# coding=utf-8
import base64
import copy
import datetime
import grp
import json
import logging
import os
import pwd
import shutil
import signal
import socket
import subprocess
import time
from aot.utils.timekit import FARM, to_tz, utc_now
from collections import OrderedDict
from threading import Timer
from uuid import UUID

from aot.config import INSTALL_DIRECTORY
from aot.config_devices_units import MEASUREMENTS
from aot.config_devices_units import UNITS
from aot.config_devices_units import UNIT_CONVERSIONS
from aot.databases.models import CustomController
from aot.databases.models import DeviceMeasurements
from aot.databases.models import Input
from aot.databases.models import Output
from aot.utils.database import db_retrieve_table
from aot.utils.database import db_retrieve_table_daemon

logger = logging.getLogger("aot.system_pi")


def parse_custom_option_values(controllers, dict_controller=None):
    # Check if controllers is iterable or a single controller
    try:
        _ = iter(controllers)
    except TypeError:
        iter_controller = [controllers]  # Not iterable
    else:
        iter_controller = controllers  # iterable

    custom_options_values = {}

    for each_controller in iter_controller:
        custom_options_values[each_controller.unique_id] = {}
        if each_controller.custom_options:

            # Determine if custom_options should be parsed as JSON or CSV
            if each_controller.custom_options.startswith("{"):
                custom_options = parse_custom_option_values_json(
                    controllers, dict_controller, unique_id=each_controller.unique_id)
                custom_options_values.update({each_controller.unique_id: custom_options})
            else:
                custom_options = parse_custom_option_values_csv(
                    controllers, dict_controller, unique_id=each_controller.unique_id)
                custom_options_values.update({each_controller.unique_id: custom_options})

    return custom_options_values


# TODO: Remove in place of JSON function, below, in next major version
def parse_custom_option_values_csv(controllers, dict_controller=None, unique_id=None):
    # Check if controllers is iterable or a single controller
    try:
        _ = iter(controllers)
    except TypeError:
        iter_controller = [controllers]  # Not iterable
    else:
        iter_controller = controllers  # iterable

    custom_options_values = {}
    for each_controller in iter_controller:
        custom_options_values[each_controller.unique_id] = {}
        if each_controller.custom_options:
            for each_option in each_controller.custom_options.split(';'):
                option = each_option.split(',')[0]
                if len(each_option.split(',')) > 2:
                    value = ','.join(each_option.split(',')[1:])
                elif len(each_option.split(',')) > 1:
                    value = each_option.split(',')[1]
                else:
                    continue
                custom_options_values[each_controller.unique_id][option] = value

        if dict_controller:
            # Set default values if option not saved in database entry
            if each_controller.__tablename__ in ['custom_controller', 'input']:
                dev_name = each_controller.device
            elif each_controller.__tablename__ == 'output':
                dev_name = each_controller.output_type
            else:
                logger.error("Table name not recognized: {}".format(each_controller.__tablename__))
                continue

            if 'custom_options' in dict_controller[dev_name]:
                dict_custom_options = dict_controller[dev_name]['custom_options']
            else:
                dict_custom_options = {}
            for each_option in dict_custom_options:
                if ('id' in each_option and
                        'default_value' in each_option and
                        each_option['id'] not in custom_options_values[each_controller.unique_id]):
                    option_value = each_option['default_value']
                    # If this is a time input field, parse it to seconds
                    if (each_option.get('type') == 'text' and
                            'class' in each_option and
                            'aot-time-input' in each_option['class']):
                        try:
                            from aot.utils.time_utils import parse_flexible_time
                            parsed_time = parse_flexible_time(option_value)
                            if parsed_time:
                                option_value = parsed_time['total_seconds']
                        except Exception:
                            pass
                    custom_options_values[each_controller.unique_id][each_option['id']] = option_value
                elif 'id' in each_option and each_option['id'] in custom_options_values[each_controller.unique_id]:
                    # Also parse existing values if they are time inputs
                    if (each_option.get('type') == 'text' and
                            'class' in each_option and
                            'aot-time-input' in each_option['class']):
                        option_value = custom_options_values[each_controller.unique_id][each_option['id']]
                        try:
                            from aot.utils.time_utils import parse_flexible_time
                            parsed_time = parse_flexible_time(option_value)
                            if parsed_time:
                                custom_options_values[each_controller.unique_id][each_option['id']] = parsed_time['total_seconds']
                        except Exception:
                            pass

    if unique_id:
        return custom_options_values[unique_id]

    return custom_options_values


def parse_custom_option_values_json(
        controllers,
        dict_controller=None,
        key_name='custom_options',
        unique_id=None):
    # Check if controllers is iterable or a single controller
    try:
        _ = iter(controllers)
    except TypeError:
        iter_controller = [controllers]  # Not iterable
    else:
        iter_controller = controllers  # iterable

    custom_options_values = {}
    for each_controller in iter_controller:
        custom_options_values[each_controller.unique_id] = {}
        if each_controller.custom_options:
            try:
                custom_options_values[each_controller.unique_id] = json.loads(
                    each_controller.custom_options)
            except Exception:
                custom_options_values[each_controller.unique_id] = {}

        if dict_controller:
            # Set default values if option not saved in database entry
            if each_controller.__tablename__ in ['custom_controller', 'input']:
                dev_name = each_controller.device
            elif each_controller.__tablename__ == 'output':
                dev_name = each_controller.output_type
            elif each_controller.__tablename__ == 'widget':
                dev_name = each_controller.graph_type
            else:
                logger.error("Table name not recognized: {}".format(each_controller.__tablename__))
                continue

            if dev_name in dict_controller and key_name in dict_controller[dev_name]:
                dict_custom_options = dict_controller[dev_name][key_name]
            else:
                dict_custom_options = {}
            for each_option in dict_custom_options:
                if ('id' in each_option and
                        'default_value' in each_option and
                        each_option['id'] not in custom_options_values[each_controller.unique_id]):
                    option_value = each_option['default_value']
                    # If this is a time input field, parse it to seconds
                    if (each_option.get('type') == 'text' and
                            'class' in each_option and
                            'aot-time-input' in each_option['class']):
                        try:
                            from aot.utils.time_utils import parse_flexible_time
                            parsed_time = parse_flexible_time(option_value)
                            if parsed_time:
                                option_value = parsed_time['total_seconds']
                        except Exception:
                            pass
                    custom_options_values[each_controller.unique_id][each_option['id']] = option_value
                elif 'id' in each_option and each_option['id'] in custom_options_values[each_controller.unique_id]:
                    # Also parse existing values if they are time inputs
                    if (each_option.get('type') == 'text' and
                            'class' in each_option and
                            'aot-time-input' in each_option['class']):
                        option_value = custom_options_values[each_controller.unique_id][each_option['id']]
                        try:
                            from aot.utils.time_utils import parse_flexible_time
                            parsed_time = parse_flexible_time(option_value)
                            if parsed_time:
                                custom_options_values[each_controller.unique_id][each_option['id']] = parsed_time['total_seconds']
                        except Exception:
                            pass

    if unique_id:
        return custom_options_values[unique_id]

    return custom_options_values


# TODO: Combine parse_custom_option_values_*_channels_json() functions by naming output_id and input_id the same
def parse_custom_option_values_output_channels_json(
        controllers,
        dict_controller=None,
        key_name='custom_channel_options'):
    # Check if controllers is iterable or a single controller
    try:
        _ = iter(controllers)
    except TypeError:
        iter_controller = [controllers]  # Not iterable
    else:
        iter_controller = controllers  # iterable

    # Output type per output id, read in one query instead of one per channel
    # (dashboard: 98 reads of the output table for 98 channels).
    output_type_by_id = {}
    if dict_controller:
        iter_controller = list(iter_controller)
        _ids = list(dict.fromkeys(c.output_id for c in iter_controller if c.output_id))
        if _ids:
            output_type_by_id = {
                o.unique_id: o.output_type
                for o in Output.query.filter(Output.unique_id.in_(_ids)).all()}

    custom_options_values = {}
    for each_controller in iter_controller:
        if each_controller.output_id not in custom_options_values:
            custom_options_values[each_controller.output_id] = {}
        if each_controller.custom_options:
            custom_options_values[each_controller.output_id][each_controller.channel] = json.loads(
                each_controller.custom_options)

        if dict_controller:
            # Set default values if option not saved in database entry
            if each_controller.output_id not in output_type_by_id:
                continue
            dev_name = output_type_by_id[each_controller.output_id]

            if dev_name in dict_controller and key_name in dict_controller[dev_name]:
                dict_custom_options = dict_controller[dev_name][key_name]
            else:
                dict_custom_options = {}
            for each_option in dict_custom_options:
                if 'id' in each_option and 'default_value' in each_option:
                    if each_controller.channel not in custom_options_values[each_controller.output_id]:
                        custom_options_values[each_controller.output_id][each_controller.channel] = {}
                    if each_option['id'] not in custom_options_values[each_controller.output_id][each_controller.channel]:
                        # If a select type has cast_value set, cast the value as that type
                        if each_option['type'] == 'select' and 'cast_value' in each_option:
                            if each_option['cast_value'] == 'integer':
                                each_option['default_value'] = int(each_option['default_value'])
                            elif each_option['cast_value'] == 'float':
                                each_option['default_value'] = float(each_option['default_value'])
                        custom_options_values[each_controller.output_id][each_controller.channel][each_option['id']] = each_option['default_value']

    return custom_options_values


def parse_custom_option_values_function_channels_json(
        controllers,
        dict_controller=None,
        key_name='custom_channel_options'):
    # Check if controllers is iterable or a single controller
    try:
        _ = iter(controllers)
    except TypeError:
        iter_controller = [controllers]  # Not iterable
    else:
        iter_controller = controllers  # iterable

    # Device type per id in one query instead of one per channel
    # (inputs page: 114 reads of the input table).
    type_by_id = {}
    if dict_controller:
        iter_controller = list(iter_controller)
        _ids = list(dict.fromkeys(c.function_id for c in iter_controller if c.function_id))
        if _ids:
            type_by_id = {
                d.unique_id: d.device
                for d in CustomController.query.filter(CustomController.unique_id.in_(_ids)).all()}

    custom_options_values = {}
    for each_controller in iter_controller:
        if each_controller.function_id not in custom_options_values:
            custom_options_values[each_controller.function_id] = {}
        if each_controller.custom_options:
            custom_options_values[each_controller.function_id][each_controller.channel] = json.loads(
                each_controller.custom_options)

        if dict_controller:
            # Set default values if option not saved in database entry
            if each_controller.function_id not in type_by_id:
                continue
            dev_name = type_by_id[each_controller.function_id]

            if dev_name in dict_controller and key_name in dict_controller[dev_name]:
                dict_custom_options = dict_controller[dev_name][key_name]
            else:
                dict_custom_options = {}
            for each_option in dict_custom_options:
                if 'id' in each_option and 'default_value' in each_option:
                    if each_controller.channel not in custom_options_values[each_controller.function_id]:
                        custom_options_values[each_controller.function_id][each_controller.channel] = {}
                    if each_option['id'] not in custom_options_values[each_controller.function_id][each_controller.channel]:
                        # If a select type has cast_value set, cast the value as that type
                        if each_option['type'] == 'select' and 'cast_value' in each_option:
                            if each_option['cast_value'] == 'integer':
                                each_option['default_value'] = int(each_option['default_value'])
                            elif each_option['cast_value'] == 'float':
                                each_option['default_value'] = float(each_option['default_value'])
                        custom_options_values[each_controller.function_id][each_controller.channel][each_option['id']] = each_option['default_value']

    return custom_options_values


def parse_custom_option_values_input_channels_json(
        controllers,
        dict_controller=None,
        key_name='custom_channel_options'):
    # Check if controllers is iterable or a single controller
    try:
        _ = iter(controllers)
    except TypeError:
        iter_controller = [controllers]  # Not iterable
    else:
        iter_controller = controllers  # iterable

    # Device type per id in one query instead of one per channel
    # (inputs page: 114 reads of the input table).
    type_by_id = {}
    if dict_controller:
        iter_controller = list(iter_controller)
        _ids = list(dict.fromkeys(c.input_id for c in iter_controller if c.input_id))
        if _ids:
            type_by_id = {
                d.unique_id: d.device
                for d in Input.query.filter(Input.unique_id.in_(_ids)).all()}

    custom_options_values = {}
    for each_controller in iter_controller:
        if each_controller.input_id not in custom_options_values:
            custom_options_values[each_controller.input_id] = {}
        if each_controller.custom_options:
            custom_options_values[each_controller.input_id][each_controller.channel] = json.loads(
                each_controller.custom_options)

        if dict_controller:
            # Set default values if option not saved in database entry
            if each_controller.input_id not in type_by_id:
                continue
            dev_name = type_by_id[each_controller.input_id]

            if dev_name in dict_controller and key_name in dict_controller[dev_name]:
                dict_custom_options = dict_controller[dev_name][key_name]
            else:
                dict_custom_options = {}
            for each_option in dict_custom_options:
                if 'id' in each_option and 'default_value' in each_option:
                    if each_controller.channel not in custom_options_values[each_controller.input_id]:
                        custom_options_values[each_controller.input_id][each_controller.channel] = {}
                    if each_option['id'] not in custom_options_values[each_controller.input_id][each_controller.channel]:
                        # If a select type has cast_value set, cast the value as that type
                        if each_option['type'] == 'select' and 'cast_value' in each_option:
                            if each_option['cast_value'] == 'integer':
                                each_option['default_value'] = int(each_option['default_value'])
                            elif each_option['cast_value'] == 'float':
                                each_option['default_value'] = float(each_option['default_value'])
                        custom_options_values[each_controller.input_id][each_controller.channel][each_option['id']] = each_option['default_value']

    return custom_options_values


def add_custom_units(units):
    return_units = copy.deepcopy(UNITS)

    for each_unit in units:
        return_units.update(
            {each_unit.name_safe: {
                'unit': each_unit.unit,
                'name': each_unit.name}})

    # Sort dictionary by keys, ignoring case
    sorted_keys = sorted(list(return_units), key=lambda s: s.casefold())
    sorted_dict_units = OrderedDict()
    for each_key in sorted_keys:
        sorted_dict_units[each_key] = return_units[each_key]

    return sorted_dict_units


def dpkg_package_exists(package_name):
    start = "dpkg-query -W -f='${Status}'"
    end = '2>/dev/null | grep -c "ok installed"'
    cmd = "{} {} {}".format(start, package_name, end)
    _, _, stat = cmd_output(cmd, user="root")
    if not stat:
        return True


def return_measurement_info(device_measurement, conversion):
    """Return unit, measurement, and channel of a device measurement."""
    try:
        unit = None
        measurement = None
        channel = None

        if device_measurement:
            channel = device_measurement.channel

        if (device_measurement and
                device_measurement.conversion_id and
                conversion):
            unit = conversion.convert_unit_to
        elif (device_measurement and
                hasattr(device_measurement, 'rescaled_unit') and
                hasattr(device_measurement, 'rescaled_measurement') and
                device_measurement.rescaled_unit and
                device_measurement.rescaled_measurement):
            unit = device_measurement.rescaled_unit
            measurement = device_measurement.rescaled_measurement
        else:
            if device_measurement:
                unit = device_measurement.unit
                measurement = device_measurement.measurement

        return channel, unit, measurement
    except Exception:
        logger.exception("{}, {}".format(device_measurement, conversion))
        return None, None, None


def add_custom_measurements(measurements):
    """
    Returns the measurement dictionary appended with custom measurements/units
    """
    return_measurements = copy.deepcopy(MEASUREMENTS)

    for each_measure in measurements:
        if each_measure.name_safe not in return_measurements:
            return_measurements.update(
                {each_measure.name_safe: {
                    'meas': each_measure.name_safe,
                    'units': each_measure.units.split(','),
                    'name': each_measure.name}})
        else:
            for each_unit in each_measure.units.split(','):
                if each_unit not in return_measurements[each_measure.name_safe]['units']:
                    return_measurements[each_measure.name_safe]['units'].append(each_unit)

    # Sort dictionary by keys
    sorted_keys = sorted(list(return_measurements), key=lambda s: s.casefold())
    sorted_dict_measurements = OrderedDict()
    for each_key in sorted_keys:
        sorted_dict_measurements[each_key] = return_measurements[each_key]

    return sorted_dict_measurements


def all_conversions(conversions):
    conversions_combined = OrderedDict()
    for each_conversion in conversions:
        convert_str = '{fr}_to_{to}'.format(
            fr=each_conversion.convert_unit_from,
            to=each_conversion.convert_unit_to)
        equation_str = each_conversion.equation
        if convert_str not in UNIT_CONVERSIONS:
            conversions_combined[convert_str] = equation_str

    # Sort dictionary by keys
    sorted_keys = sorted(list(conversions_combined), key=lambda s: s.casefold())
    sorted_dict_conversions = OrderedDict()
    for each_key in sorted_keys:
        sorted_dict_conversions[each_key] = conversions_combined[each_key]

    return sorted_dict_conversions


def get_measurement(measurement_id):
    """Find measurement."""
    device_measurement = db_retrieve_table_daemon(
        DeviceMeasurements).filter(
        DeviceMeasurements.unique_id == measurement_id).first()
    if device_measurement:
        return device_measurement
    else:
        return None


def time_between_range(start_time, end_time, tz=None):
    """
    Check if the current time is between start_time and end_time.

    :param tz: Optional IANA timezone string (e.g. 'Asia/Seoul').  When
               provided, "now" is evaluated in that timezone so that
               HH:MM values entered by the user are compared against
               their local clock, not the server's UTC clock.
    :return: 1 is within range, 0 if not within range
    :rtype: int
    """
    try:
        start_h_str = start_time.split(":")[0]
        start_m_str = start_time.split(":")[1]

        # Handle 24:00 as 23:59 or 00:00 (End of day)
        start_hour = int(start_h_str)
        start_min = int(start_m_str)
        if start_hour >= 24: start_hour = 23; start_min = 59

        end_h_str = end_time.split(":")[0]
        end_m_str = end_time.split(":")[1]

        end_hour = int(end_h_str)
        end_min = int(end_m_str)
        if end_hour >= 24: end_hour = 23; end_min = 59

        # Resolve "now" in the device's local timezone when available.
        # tz 이름이 없거나 못 풀면 농장 시각(timekit 폴백 사슬).
        now_time = to_tz(utc_now(), str(tz) if tz else FARM).time().replace(second=0, microsecond=0)

        if ((start_hour < end_hour) or
                (start_hour == end_hour and start_min < end_min)):
            if datetime.time(start_hour, start_min) <= now_time <= datetime.time(end_hour, end_min):
                return 1  # Yes now within range
        else:
            if now_time >= datetime.time(start_hour, start_min) or now_time <= datetime.time(end_hour, end_min):
                return 1  # Yes now within range
    except Exception as e:
        # Prevent crash on invalid time
        logger.error(f"Error in time_between_range({start_time}, {end_time}, tz={tz}): {e}")
        return 0
    return 0  # No now not within range


def _wall_time_today(time_str, tz, now):
    """(오늘 그 벽시각의 naive 값, 시간대, 지금 UTC). 못 읽으면 None.

    "오늘" 은 `tz` 시계의 오늘이다. tz 가 없으면 농장 시계 — 컨테이너 OS
    시계(time.ctime/mktime)로 읽지 않는다.
    """
    from aot.utils.timekit import utc_now, resolve_tz, SOURCE_EXPLICIT
    local_tz, _src = resolve_tz(str(tz) if tz else FARM)
    if tz and _src != SOURCE_EXPLICIT:
        return None                 # 모르는 이름 — 예전처럼 읽지 못한 것으로 본다
    now_utc = now if now is not None else utc_now()
    now_local = to_tz(now_utc, local_tz)
    parts = time_str.split(':')
    h, m, s = int(parts[0]), int(parts[1]), int(parts[2]) if len(parts) > 2 else 0
    # Build the target as a NAIVE wall-clock, then localize via wall_to_utc
    # so the correct offset for that date is applied. A pytz aware
    # .replace(hour=...) keeps "now"'s fixed offset and drifts by 1h
    # across a DST boundary (audit P2, timezone-management.md §11).
    naive_target = now_local.replace(tzinfo=None, hour=h, minute=m,
                                     second=s, microsecond=0)
    return naive_target, local_tz, now_utc


def epoch_of_next_time(time_str, tz=None, now=None):
    """
    Take time string (HH:MM:SS) and return the epoch of the time in the future.

    :param tz: Optional IANA timezone string.  When provided, the target
               time is interpreted as a wall-clock time in that timezone,
               not in UTC / system-local time.  This ensures a user who
               sets "08:00" gets 08:00 in their local timezone.
    :param now: 기준 시각(UTC aware). 없으면 지금. 시험에서 시계를 고정할 때 쓴다.
    :return: epoch 초. 시각·시간대를 읽지 못하면 None.

    DST 로 그 벽시각이 없는 날(봄 02:30)은 표준시로 읽혀 한 시간 뒤(03:30)에,
    두 번 있는 날(가을 01:30)은 두 번째에 **한 번** 온다 — `wall_to_utc` 규약.
    """
    try:
        from aot.utils.timekit import wall_to_utc
        parsed = _wall_time_today(time_str, tz, now)
        if parsed is None:
            return None
        naive_target, local_tz, now_utc = parsed
        target = wall_to_utc(naive_target, local_tz)
        if target <= now_utc:
            target = wall_to_utc(naive_target + datetime.timedelta(days=1), local_tz)
        return target.timestamp()
    except Exception:
        return None


def epoch_of_last_time(time_str, tz=None, now=None):
    """그 벽시각이 **가장 최근에** 온 순간(지금 이하)의 epoch. 못 읽으면 None.

    `epoch_of_next_time(...) - 86400` 으로 구하면 DST 가 바뀌는 날 하루가
    23·25시간이라 한 시간 어긋난다. 날짜를 하루 빼고 그 날의 오프셋으로 다시
    읽는다.
    """
    try:
        from aot.utils.timekit import wall_to_utc
        parsed = _wall_time_today(time_str, tz, now)
        if parsed is None:
            return None
        naive_target, local_tz, now_utc = parsed
        target = wall_to_utc(naive_target, local_tz)
        if target > now_utc:
            target = wall_to_utc(naive_target - datetime.timedelta(days=1), local_tz)
        return target.timestamp()
    except Exception:
        return None


# raspi-config nonint get_* 이 돌려주는 값: 0 = 켜짐, 1 = 꺼짐 (종료 코드가 아니라 stdout).
RASPI_CONFIG_GETTERS = {
    'i2c_enabled': 'get_i2c',
    'one_wire_enabled': 'get_onewire',
    'serial_enabled': 'get_serial_hw',              # 직렬 하드웨어(UART)
    'serial_console_enabled': 'get_serial_cons',    # 직렬 위 로그인 셸
    'spi_enabled': 'get_spi',
    'ssh_enabled': 'get_ssh',
}


def raspi_config_available():
    """raspi-config 로 인터페이스를 다룰 수 있는 환경인가 (파이 네이티브 설치)."""
    from aot.utils.system_environment import is_docker
    return not is_docker() and shutil.which('raspi-config') is not None


def _raspi_config_get(getter, timeout=10):
    """raspi-config nonint <getter> 를 실행해 True/False/None(알 수 없음)을 돌려준다."""
    try:
        result = subprocess.run(
            ['raspi-config', 'nonint', getter],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    out = (result.stdout or '').strip()
    if out == '0':
        return True
    if out == '1':
        return False
    return None


def get_raspi_config_settings():
    """/settings/pi 화면용 현재 상태.

    raspi-config 가 없으면(Docker, 비 Pi) available=False 만 채워 돌려준다.
    개별 값은 True/False, 읽지 못하면 None.
    """
    settings = {'available': raspi_config_available(),
                'hostname': socket.gethostname()}
    if not settings['available']:
        return settings
    for key, getter in RASPI_CONFIG_GETTERS.items():
        settings[key] = _raspi_config_get(getter)
    return settings


PIGPIOD_STATE_FILES = (
    ('low', 'pigpiod_low.service'),
    ('high', 'pigpiod_high.service'),
    ('disabled', 'pigpiod_disabled.service'),
    ('uninstalled', 'pigpiod_uninstalled.service'),
)


def get_pigpiod_state(systemd_dir='/etc/systemd/system'):
    """pigpiod 현재 상태: 'low'(1 ms) | 'high'(5 ms) | 'disabled' | 'uninstalled' | ''(알 수 없음).

    upgrade_commands.sh 가 상태마다 systemd 디렉터리에 남기는 서비스 파일로 판정한다.
    """
    for state, filename in PIGPIOD_STATE_FILES:
        if os.path.lexists(os.path.join(systemd_dir, filename)):
            return state
    return ''


def cmd_output(command, stdout_pipe=True, shell=True, timeout=360, user='aot', cwd='/home'):
    """
    Executes a bash command and returns the output

    :param command: Bash command to execute
    :param stdout_pipe: Capture output
    :param shell: Set the shell argument
    :param timeout: Kill process if it runs longer than this many seconds
    :param user: The user to execute the command as
    :param cwd: The current working directory of the environment
    :return: tuple of output, errors, status
    """
    cmd_success = True

    def report_ids(msg):
        logger.debug('{msg}: uid={uid}, gid={gid}, groups={grp}'.format(
            msg=msg, uid=os.getuid(), gid=os.getgid(), grp=os.getgroups()))

    def getgroups(user):
        gids = [g.gr_gid for g in grp.getgrall() if user in g.gr_mem]
        gid = pwd.getpwnam(user).pw_gid
        if grp.getgrgid(gid).gr_gid not in gids:
            gids.append(int(grp.getgrgid(gid).gr_gid))
        return gids

    def demote(user_uid, user_gid, user_groups):
        def result():
            report_ids('starting demotion')
            os.setgroups(user_groups)
            os.setgid(user_gid)
            os.setuid(user_uid)
            report_ids('finished demotion')
        return result

    fallback_mode = False
    try:
        pw_record = pwd.getpwnam(user)
    except KeyError:
        fallback_mode = True
        logger.warning("User '{}' not found. Falling back to current process user.".format(user))
        pw_record = pwd.getpwuid(os.getuid())
        user = pw_record.pw_name
    user_name = pw_record.pw_name
    user_home_dir = pw_record.pw_dir
    user_uid = pw_record.pw_uid
    user_gid = pw_record.pw_gid
    user_groups = getgroups(user)
    env = os.environ.copy()
    env['HOME'] = user_home_dir
    env['LOGNAME'] = user_name
    env['PWD'] = cwd
    env['USER'] = user_name
    
    
    preexec = None
    if os.geteuid() == 0 and not fallback_mode:
        preexec = demote(user_uid, user_gid, user_groups)

    if stdout_pipe:
        cmd = subprocess.Popen(command,
                               stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE,
                               shell=shell,
                               preexec_fn=preexec,
                               cwd=cwd,
                               env=env)
    else:
        cmd = subprocess.Popen(command,
                               shell=shell,
                               preexec_fn=preexec,
                               cwd=cwd,
                               env=env)

    def kill_process():
        nonlocal cmd_success
        cmd_success = False
        logger.error(
            "cmd_output() with PID {} timed out after {} seconds "
            "with command '{}'. Killing PID.".format(
                cmd.pid, timeout, command))
        os.kill(cmd.pid, signal.SIGTERM)

    # Add timeout functionality
    timer = Timer(timeout, kill_process)
    try:
        timer.start()
        cmd_out, cmd_err = cmd.communicate()
    finally:
        timer.cancel()

    cmd_status = cmd.wait()

    if cmd_success:
        return cmd_out, cmd_err, cmd_status
    else:
        return None, None, None


def internet(host="8.8.8.8", port=53, timeout=3):
    """
    Checks if there is an internet connection
    Host: 8.8.8.8 (google-public-dns-a.google.com)
    OpenPort: 53/tcp
    Service: domain (DNS/TCP)
    """
    try:
        socket.setdefaulttimeout(timeout)
        socket.socket(socket.AF_INET,
                      socket.SOCK_STREAM).connect((host, port))
        return True
    except Exception as e:
        logger.error(
            "Function 'internet()' raised exception: {err}".format(err=e))
    return False


#
# Validation
#

def str_is_float(text):
    """Returns true if the object represents a float value (either a string representing a float or an actual number)."""
    try:
        if text.isalpha():
            return False
        float(text)
        return True
    except ValueError:
        return False


def is_int(test_var, check_range=None):
    """
    Test if var is integer (and also between range)
    check_range should be a list of minimum and maximum values
    e.g. check_range=[0, 100]
    """
    try:
        _ = int(test_var)
    except ValueError:
        return False
    except TypeError:
        return False

    if check_range:
        if not (check_range[0] <= int(test_var) <= check_range[1]):
            return False

    return True


def valid_uuid(uuid_str):
    try:
        val = UUID(uuid_str)
    except Exception:
        logger.exception(1)
        return False
    return val.hex == uuid_str.replace('-', '')


#
# File tools
#

def assure_path_exists(path):
    """Create path if it doesn't exist."""
    if not os.path.exists(path):
        os.makedirs(path)
        os.chmod(path, 0o774)
        set_user_grp(path, 'aot', 'aot')
    return path


def can_perform_backup():
    """
    Ensure there is enough space to perform a backup
    Returns value sin bytes
    """
    free_before = get_directory_free_space('/var/AoT-backups')
    # Must mirror aot/scripts/aot_backup_create.sh's rsync --exclude list, or
    # this estimate overstates the backup and can refuse an upgrade that fits.
    backup_size = get_directory_size(
        INSTALL_DIRECTORY,
        exclude=['env', 'cameras', 'aot/databases/site_model/layers'],
        exclude_names=['node_modules', '__pycache__'])
    free_after = free_before - backup_size
    return backup_size, free_before, free_after


def find_owner(filename):
    """Return the owner of a file."""
    return pwd.getpwuid(os.stat(filename).st_uid).pw_name


def get_directory_free_space(path):
    statvfs = os.statvfs(path)
    return statvfs.f_frsize * statvfs.f_bavail


def get_directory_size(start_path='.', exclude=None, exclude_names=None):
    """
    Returns the size of a directory
    A list of directories may be excluded

    exclude       -- paths relative to start_path (e.g. 'env' means only
                     start_path/env), matching this function's original behavior.
    exclude_names -- directory names pruned wherever they occur, at any depth
                     (e.g. 'node_modules'), which `exclude` cannot express.
    """
    total_size = 0
    exclude_names = set(exclude_names or ())
    for dirpath, dirnames, filenames in os.walk(start_path):
        if exclude_names:
            # Pruned in place so os.walk never descends into them at all.
            dirnames[:] = [d for d in dirnames if d not in exclude_names]
        skip_dir = False
        if exclude:
            for each_exclusion in exclude:
                test_exclude = os.path.join(start_path, each_exclusion)
                if dirpath.startswith(test_exclude + '/'):
                    skip_dir = True
        if not skip_dir:
            for f in filenames:
                fp = os.path.join(dirpath, f)
                total_size += os.path.getsize(fp)
    return total_size


def set_user_grp(filepath, user, group):
    """Set the UID and GUID of a file."""
    try:
        uid = pwd.getpwnam(user).pw_uid
        gid = grp.getgrnam(group).gr_gid
        os.chown(filepath, uid, gid)
    except KeyError:
        logger.warning(f"User '{user}' or group '{group}' not found. Skipping chown for {filepath}")
    except PermissionError:
        logger.warning(f"Permission denied while setting owner for {filepath}")
    except Exception as err:
        logger.error(f"Error setting owner for {filepath}: {err}")

#
# Converters
#

def base64_encode_bytes(key_bytes):
    encoded_bytes = base64.b64encode(key_bytes)
    encoded_str = str(encoded_bytes, "utf-8")
    return encoded_str

def celsius_to_kelvin(celsius):
    try:
        kelvin = celsius + 273.15
        return kelvin
    except TypeError:
        logger.error("Input must be an int or float")


def check_missing_ids(current_ids, db_list):
    try:
        ids = current_ids.split(",")
        for each_db in db_list:
            for each_entry in each_db:
                if each_entry.unique_id not in ids:
                    ids.append(each_entry.unique_id)
        return ",".join(ids)
    except Exception:
        return current_ids


def csv_to_list_of_str(str_csv):
    """return a list of strings from a string of csv strings."""
    list_str = []
    if str_csv:
        for x in str_csv.split(','):
            try:
                list_str.append(x)
            except Exception:
                pass
    return list_str


def list_to_csv(display_order):
    str_csv = [str(i) for i in display_order]
    return ','.join(str_csv)


def get_sec(time_str):
    """Convert HH:MM:SS string into number of seconds."""
    h, m, s = time_str.split(':')
    return int(h) * 3600 + int(m) * 60 + int(s)

