# coding=utf-8
import csv
import datetime
import io
import logging
import os
import shlex
import shutil
import time
import zipfile
from collections import OrderedDict

from dateutil import relativedelta

from aot.config import (INSTALL_DIRECTORY, PATH_ACTIONS_CUSTOM,
                           PATH_FUNCTIONS_CUSTOM, PATH_TEMPLATE_USER,
                           PATH_INPUTS_CUSTOM, PATH_OUTPUTS_CUSTOM,
                           PATH_PYTHON_CODE_USER, PATH_USER_SCRIPTS,
                           PATH_WIDGETS_CUSTOM, SQL_DATABASE_AOT,
                           USAGE_REPORTS_PATH, PATH_NOTE_ATTACHMENTS,
                           PATH_NOTICE_ATTACHMENTS, PATH_FACILITY_PHOTOS,
                           PATH_GEO_ZONE_PHOTOS, PATH_STATIC)
from aot.databases.models import (Conversion, DeviceMeasurements,
                                     EnergyUsage, Misc, Output, OutputChannel)
from aot.utils.database import db_retrieve_table_daemon
from aot.utils.influx import (average_past_seconds,
                                 average_start_end_seconds, output_sec_on,
                                 output_sec_on_many)
from aot.utils.outputs import parse_output_information
from aot.utils.system_pi import (
    assure_path_exists, cmd_output,
    parse_custom_option_values_output_channels_json, return_measurement_info,
    set_user_grp)

logger = logging.getLogger("aot.tools")

# Matches ModelAssetManager.UPLOAD_SUBDIR in aot/aot_flask/geo/model_asset_io.py
# (kept as a plain path here since this module also runs outside Flask app
# context, e.g. from the scheduled backup_rsync.py function).
PATH_MODEL_ASSETS = os.path.join(PATH_STATIC, 'uploads', 'model_assets')

# Single source of truth for "uploaded user data" directories, shared by
# this module's create_settings_export(), utils_export.py's import_settings(),
# and aot/utils/docker_backup.py -- previously each had its own hand-copied
# list, and the "does this directory have real subfolders" question was
# answered inconsistently between them: PATH_NOTE_ATTACHMENTS actually has
# YYYY/MM subfolders (routes_notes_api.py) and DB rows store that relative
# path, but was wrongly treated as flat here, silently breaking note
# attachments on every export/import round trip. Zipping/copying always
# preserves the path relative to each source directory now, which is a
# no-op for the directories that genuinely are flat.
UPLOAD_DIRECTORIES = [
    (PATH_NOTE_ATTACHMENTS, "uploads_notes"),
    (PATH_NOTICE_ATTACHMENTS, "uploads_notice"),
    (PATH_FACILITY_PHOTOS, "uploads_facility_photos"),
    (PATH_GEO_ZONE_PHOTOS, "uploads_geo_zone_photos"),
    (PATH_MODEL_ASSETS, "model_assets"),
]


def _zip_write_dir(z, src_dir, zip_prefix, skip_names=frozenset()):
    """Write every file under src_dir into the open ZipFile z under
    zip_prefix/, preserving each file's path relative to src_dir."""
    if not os.path.exists(src_dir):
        return
    for folder_name, _sub_folders, filenames in os.walk(src_dir):
        for filename in filenames:
            if filename in skip_names or filename.endswith("pyc"):
                continue
            file_path = os.path.join(folder_name, filename)
            rel_path = os.path.relpath(file_path, src_dir).replace(os.sep, '/')
            z.write(file_path, f"{zip_prefix}/{rel_path}")


def create_measurements_export(influxdb_version, save_path=None):
    try:
        data = io.BytesIO()
        influx_backup_dir = os.path.join(INSTALL_DIRECTORY, 'influx_backup')

        # Delete influxdb directory if it exists
        if os.path.isdir(influx_backup_dir):
            shutil.rmtree(influx_backup_dir)

        # Create new directory (make sure it's empty)
        assure_path_exists(influx_backup_dir)

        settings = db_retrieve_table_daemon(Misc, entry='first')

        if influxdb_version.startswith("1."):
            cmd = "/usr/bin/influxd backup -database {} -portable {}".format(
                shlex.quote(settings.measurement_db_dbname),
                shlex.quote(influx_backup_dir))
            out, err, status = cmd_output(cmd, user='root')
        elif influxdb_version.startswith("2."):
            cmd = "/usr/bin/influx backup --org aot {}".format(
                shlex.quote(influx_backup_dir))
            out, err, status = cmd_output(cmd, user='root')
        else:
            msg = f"Could not determine influxdb version: {influxdb_version}"
            logger.error(msg)
            return 1, msg

        logger.info(f"out: {out}, error: {err}, status: {status}")

        if not status:
            # Zip all files in the influx_backup directory
            with zipfile.ZipFile(data, mode='w') as z:
                for _, _, files in os.walk(influx_backup_dir):
                    for filename in files:
                        z.write(os.path.join(influx_backup_dir, filename),
                                filename)
            data.seek(0)

            # Delete influxdb directory if it exists
            if os.path.isdir(influx_backup_dir):
                shutil.rmtree(influx_backup_dir)

            if save_path:
                with open(save_path, "wb") as f:
                    f.write(data.getbuffer())
                set_user_grp(save_path, 'aot', 'aot')
                return 0, save_path
            else:
                return 0, data
        else:
            msg = f"influxd backup command failed (status={status}): {err}"
            logger.error(msg)
            return 1, msg
    except Exception as err:
        logger.exception(f"Error: {err}")
        return 1, err


def create_settings_export(save_path=None):
    try:
        data = io.BytesIO()
        with zipfile.ZipFile(data, mode='w') as z:
            try:
                z.write(SQL_DATABASE_AOT,
                        os.path.basename(SQL_DATABASE_AOT))
            except Exception:
                # DB 없는 백업을 성공으로 내주지 않는다(호출부는 status != 0 을 실패로 처리).
                msg = f"Could not find database file {SQL_DATABASE_AOT}"
                logger.error(msg)
                return 1, msg

            export_directories = [
                (PATH_FUNCTIONS_CUSTOM, "custom_functions"),
                (PATH_ACTIONS_CUSTOM, "custom_actions"),
                (PATH_INPUTS_CUSTOM, "custom_inputs"),
                (PATH_OUTPUTS_CUSTOM, "custom_outputs"),
                (PATH_WIDGETS_CUSTOM, "custom_widgets"),
                (PATH_USER_SCRIPTS, "user_scripts"),
                (PATH_TEMPLATE_USER, "user_html"),
                (PATH_PYTHON_CODE_USER, "user_python_code"),
            ] + UPLOAD_DIRECTORIES
            for src_dir, zip_prefix in export_directories:
                _zip_write_dir(z, src_dir, zip_prefix, skip_names={"__init__.py"})
        data.seek(0)
        if save_path:
            with open(save_path, "wb") as f:
                f.write(data.getbuffer())
            set_user_grp(save_path, 'aot', 'aot')
            return 0, save_path
        else:
            return 0, data
    except Exception as err:
        logger.error(f"Error: {err}")
        return 1, err


def next_schedule(time_span='daily', set_day=None, set_hour=None):
    """
    Return the next local epoch to schedule a task
    Returns the epoch of the next day or nth day of the week or month

    :param time_span: str, 'daily', 'weekly', or 'monthly'
    :param set_hour: int, hour of the day
    :param set_day: int, day of the week (0 = Monday) or month (1-28)
    :return: float, local epoch of next schedule
    """
    now = time.time()

    time_now = datetime.datetime.now()
    current_day = time_now.day
    current_month = time_now.month
    current_year = time_now.year

    if time_span == 'monthly':
        new_month = current_month
        new_year = current_year
        future_time_test = time.mktime(datetime.datetime(
            year=current_year,
            month=current_month,
            day=set_day,
            hour=set_hour).timetuple())
        if future_time_test < now:
            if current_month == 12:
                new_month = 1
                new_year += 1
            else:
                new_month += 1
            future_time_test = time.mktime(datetime.datetime(
                year=new_year,
                month=new_month,
                day=set_day,
                hour=set_hour).timetuple())
        return future_time_test

    elif time_span == 'weekly':
        today_weekday = datetime.datetime.today().weekday()
        if today_weekday < (set_day - 1):
            days_to_add = (set_day - 1) - today_weekday
        else:
            days_to_add = 7 - (today_weekday - (set_day - 1))

        future_time_test = time.mktime(
            (datetime.date.today() +
             relativedelta.relativedelta(days=days_to_add)).timetuple()) + (3600 * set_hour)
        return future_time_test

    elif time_span == 'daily':
        future_time_test = time.mktime(datetime.datetime(
            year=current_year,
            month=current_month,
            day=current_day,
            hour=set_hour).timetuple())
        if future_time_test < now:
            future_time_test = time.mktime(
                (datetime.date.today() +
                 relativedelta.relativedelta(days=1)).timetuple()) + (3600 * set_hour)

        return future_time_test


def return_energy_usage(energy_usage, device_measurements_all, conversion_all):
    """Calculate energy usage from Inputs measuring amps."""
    energy_usage_stats = {}
    graph_info = {}
    for each_energy in energy_usage:
        graph_info[each_energy.unique_id] = {}
        energy_usage_stats[each_energy.unique_id] = {}
        energy_usage_stats[each_energy.unique_id]['hour'] = 0
        energy_usage_stats[each_energy.unique_id]['day'] = 0
        energy_usage_stats[each_energy.unique_id]['week'] = 0
        energy_usage_stats[each_energy.unique_id]['month'] = 0

        device_measurement = device_measurements_all.filter(
            DeviceMeasurements.unique_id == each_energy.measurement_id).first()
        if device_measurement:
            conversion = conversion_all.filter(
                Conversion.unique_id == device_measurement.conversion_id).first()
        else:
            conversion = None
        channel, unit, measurement = return_measurement_info(
            device_measurement, conversion)

        graph_info[each_energy.unique_id]['main'] = {}
        graph_info[each_energy.unique_id]['main']['device_id'] = each_energy.device_id
        graph_info[each_energy.unique_id]['main']['measurement_id'] = each_energy.measurement_id
        graph_info[each_energy.unique_id]['main']['channel'] = channel
        graph_info[each_energy.unique_id]['main']['unit'] = unit
        graph_info[each_energy.unique_id]['main']['measurement'] = measurement
        graph_info[each_energy.unique_id]['main']['start_time_epoch'] = (
            datetime.datetime.now() -
            datetime.timedelta(seconds=2629800)).strftime('%s')

        if unit == 'A':  # If unit is amps, proceed
            hour = average_past_seconds(
                each_energy.device_id, unit, channel, 3600,
                measure=measurement)
            if hour:
                energy_usage_stats[each_energy.unique_id]['hour'] = hour
            day = average_past_seconds(
                each_energy.device_id, unit, channel, 86400,
                measure=measurement)
            if day:
                energy_usage_stats[each_energy.unique_id]['day'] = day
            week = average_past_seconds(
                each_energy.device_id, unit, channel, 604800,
                measure=measurement)
            if week:
                energy_usage_stats[each_energy.unique_id]['week'] = week
            month = average_past_seconds(
                each_energy.device_id, unit, channel, 2629800,
                measure=measurement)
            if month:
                energy_usage_stats[each_energy.unique_id]['month'] = month

    return energy_usage_stats, graph_info


def calc_energy_usage(
        energy_usage_id,
        graph_info,
        start_string,
        end_string,
        energy_usage,
        device_measurements,
        conversion,
        volts):
    calculate_usage = {}
    picker_start = {}
    picker_end = {}

    # 칸의 기본값은 시스템 시각으로 채운다(routes_page.page_energy_usage) —
    # 같은 시계로 해석한다. 예전 mktime 은 컨테이너 OS 시계로 읽었다.
    from aot.utils.timekit import FARM, wall_to_utc
    start_seconds = int(wall_to_utc(
        datetime.datetime.strptime(start_string.strip(), '%m/%d/%Y %H:%M'), FARM).timestamp())
    end_seconds = int(wall_to_utc(
        datetime.datetime.strptime(end_string.strip(), '%m/%d/%Y %H:%M'), FARM).timestamp())

    start_str = datetime.datetime.fromtimestamp(
        start_seconds, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
    end_str = datetime.datetime.fromtimestamp(
        end_seconds, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')

    energy_device = energy_usage.filter(
        EnergyUsage.unique_id == energy_usage_id).first()
    device_measurement = device_measurements.filter(
        DeviceMeasurements.unique_id == energy_device.measurement_id).first()
    if device_measurement:
        conversion = conversion.filter(
            Conversion.unique_id == device_measurement.conversion_id).first()
    else:
        conversion = None
    channel, unit, measurement = return_measurement_info(
        device_measurement, conversion)

    picker_start[energy_device.unique_id] = start_string
    picker_end[energy_device.unique_id] = end_string

    if energy_device.unique_id not in graph_info:
        graph_info[energy_device.unique_id] = {}

    graph_info[energy_device.unique_id]['calculate'] = {}
    graph_info[energy_device.unique_id]['calculate']['device_id'] = energy_device.device_id
    graph_info[energy_device.unique_id]['calculate']['measurement_id'] = energy_device.measurement_id
    graph_info[energy_device.unique_id]['calculate']['channel'] = channel
    graph_info[energy_device.unique_id]['calculate']['unit'] = unit
    graph_info[energy_device.unique_id]['calculate']['measurement'] = measurement
    graph_info[energy_device.unique_id]['calculate']['start_time_epoch'] = start_seconds
    graph_info[energy_device.unique_id]['calculate']['end_time_epoch'] = end_seconds

    calculate_usage[energy_device.unique_id] = {}
    calculate_usage[energy_device.unique_id]['average_amps'] = 0
    calculate_usage[energy_device.unique_id]['kwh'] = 0

    average_amps = average_start_end_seconds(
        energy_device.device_id,
        unit,
        channel,
        start_str,
        end_str,
        measure=measurement)

    calculate_usage[energy_device.unique_id]['average_amps'] = 0
    calculate_usage[energy_device.unique_id]['kwh'] = 0
    calculate_usage[energy_device.unique_id]['hours'] = 0
    if average_amps:
        calculate_usage[energy_device.unique_id]['average_amps'] = average_amps
        hours = ((end_seconds - start_seconds) / 3600)
        if hours < 1:
            hours = 1
        calculate_usage[energy_device.unique_id]['kwh'] = volts * average_amps / 1000 * hours
        calculate_usage[energy_device.unique_id]['hours'] = hours

    return calculate_usage, graph_info, picker_start, picker_end


def return_output_usage(
        dict_outputs,
        table_misc,
        outputs,
        table_output_channels,
        custom_options_values_output_channels):
    """Return output usage and cost."""
    date_now = datetime.date.today()
    time_now = datetime.datetime.now()
    past_month_seconds = 0

    if table_misc.output_usage_dayofmonth == datetime.datetime.today().day:
        past_month_seconds = (time_now - time_now.replace(
            hour=0, minute=0, second=0, microsecond=0)).total_seconds()
    elif table_misc.output_usage_dayofmonth > datetime.datetime.today().day:
        first_day = date_now.replace(day=1)
        last_month = first_day - datetime.timedelta(days=1)
        past_month = last_month.replace(day=table_misc.output_usage_dayofmonth)
        past_month_seconds = (date_now - past_month).total_seconds()
    elif table_misc.output_usage_dayofmonth < datetime.datetime.today().day:
        past_month = date_now.replace(day=table_misc.output_usage_dayofmonth)
        past_month_seconds = (date_now - past_month).total_seconds()

    output_stats = OrderedDict()

    # Calculate output on duration for different time periods
    # Use OrderedDict to ensure proper order when saved to csv file
    output_stats['total_duration'] = dict.fromkeys(['1d', '1w', '1m', '1m_date', '1y'], 0)
    output_stats['total_kwh'] = dict.fromkeys(['1d', '1w', '1m', '1m_date', '1y'], 0)
    output_stats['total_cost'] = dict.fromkeys(['1d', '1w', '1m', '1m_date', '1y'], 0)

    # One read of the channel table instead of one per output; grouping keeps
    # each output's channels in the order the per-output filter returned them.
    channels_by_output = {}
    for each_channel in table_output_channels.query.all():
        channels_by_output.setdefault(each_channel.output_id, []).append(each_channel)

    windows = (86400, 604800, 2629743, int(past_month_seconds), 31556926)
    eligible = []
    for each_output in outputs:
        output_channels = channels_by_output.get(each_output.unique_id, [])
        for each_channel in output_channels:
            channel_options = custom_options_values_output_channels[each_output.unique_id][each_channel.channel]
            # Dynamic multi-channel outputs (e.g. mqtt_multi) declare
            # channels_dict[0] as a template and register runtime channels
            # 1..N dynamically; channels_dict[N] raises KeyError for N>=1
            # which causes this aggregator to skip those channels entirely,
            # so the Energy Usage / runtime page only ever shows channel 0.
            # Fall back to the template at [0] for those outputs.
            ch_decl = dict_outputs.get(each_output.output_type, {}).get('channels_dict', {})
            ch_def = ch_decl.get(each_channel.channel) or ch_decl.get(0) or {}
            if ('types' in ch_def and
                    'on_off' in ch_def['types'] and
                    'amps' in channel_options):
                eligible.append((each_output, each_channel, channel_options))

    # All windows for all channels in one query per window (was 5 queries and 5
    # daemon state calls per channel). None → InfluxDB v1 or a failed query:
    # the per-channel path below gives the answers it always gave.
    secs_on = output_sec_on_many(
        [(o.unique_id, c.channel) for o, c, _ in eligible], windows)

    for each_output, each_channel, channel_options in eligible:
        if secs_on is not None:
            _sec = secs_on[(str(each_output.unique_id), int(each_channel.channel))]
        else:
            _sec = {w: output_sec_on(each_output.unique_id, w,
                                     output_channel=each_channel.channel)
                    for w in windows}
        past_1d_hours = _sec[windows[0]] / 3600
        past_1w_hours = _sec[windows[1]] / 3600
        past_1m_hours = _sec[windows[2]] / 3600
        past_1m_date_hours = _sec[windows[3]] / 3600
        past_1y_hours = _sec[windows[4]] / 3600

        past_1d_kwh = table_misc.output_usage_volts * channel_options['amps'] * past_1d_hours / 1000
        past_1w_kwh = table_misc.output_usage_volts * channel_options['amps'] * past_1w_hours / 1000
        past_1m_kwh = table_misc.output_usage_volts * channel_options['amps'] * past_1m_hours / 1000
        past_1m_date_kwh = table_misc.output_usage_volts * channel_options['amps'] * past_1m_date_hours / 1000
        past_1y_kwh = table_misc.output_usage_volts * channel_options['amps'] * past_1y_hours / 1000

        if each_output.unique_id not in output_stats:
            output_stats[each_output.unique_id] = {}
        output_stats[each_output.unique_id][each_channel.unique_id] = {
            '1d': {
                'hours_on': past_1d_hours,
                'kwh': past_1d_kwh,
                'cost': table_misc.output_usage_cost * past_1d_kwh
            },
            '1w': {
                'hours_on': past_1w_hours,
                'kwh': past_1w_kwh,
                'cost': table_misc.output_usage_cost * past_1w_kwh
            },
            '1m': {
                'hours_on': past_1m_hours,
                'kwh': past_1m_kwh,
                'cost': table_misc.output_usage_cost * past_1m_kwh
            },
            '1m_date': {
                'hours_on': past_1m_date_hours,
                'kwh': past_1m_date_kwh,
                'cost': table_misc.output_usage_cost * past_1m_date_kwh
            },
            '1y': {
                'hours_on': past_1y_hours,
                'kwh': past_1y_kwh,
                'cost': table_misc.output_usage_cost * past_1y_kwh
            }
        }

        output_stats['total_duration']['1d'] += past_1d_hours
        output_stats['total_duration']['1w'] += past_1w_hours
        output_stats['total_duration']['1m'] += past_1m_hours
        output_stats['total_duration']['1m_date'] += past_1m_date_hours
        output_stats['total_duration']['1y'] += past_1y_hours

        output_stats['total_kwh']['1d'] += past_1d_kwh
        output_stats['total_kwh']['1w'] += past_1w_kwh
        output_stats['total_kwh']['1m'] += past_1m_kwh
        output_stats['total_kwh']['1m_date'] += past_1m_date_kwh
        output_stats['total_kwh']['1y'] += past_1y_kwh

        output_stats['total_cost']['1d'] += table_misc.output_usage_cost * past_1d_kwh
        output_stats['total_cost']['1w'] += table_misc.output_usage_cost * past_1w_kwh
        output_stats['total_cost']['1m'] += table_misc.output_usage_cost * past_1m_kwh
        output_stats['total_cost']['1m_date'] += table_misc.output_usage_cost * past_1m_date_kwh
        output_stats['total_cost']['1y'] += table_misc.output_usage_cost * past_1y_kwh

    return output_stats


def generate_output_usage_report():
    """
    Generate output usage report in a csv file

    """
    logger.debug("Generating output usage report...")
    try:
        assure_path_exists(USAGE_REPORTS_PATH)

        misc = db_retrieve_table_daemon(Misc, entry='first')
        output = db_retrieve_table_daemon(Output)
        output_channel = db_retrieve_table_daemon(OutputChannel)
        dict_outputs = parse_output_information()
        custom_options_values_output_channels = parse_custom_option_values_output_channels_json(
            output_channel.query.all(), dict_controller=dict_outputs, key_name='custom_channel_options')

        output_usage = return_output_usage(
            dict_outputs, misc, output.all(), output_channel, custom_options_values_output_channels)

        timestamp = time.strftime("%Y-%m-%d_%H-%M")
        file_name = f'output_usage_report_{timestamp}.csv'
        report_path_file = os.path.join(USAGE_REPORTS_PATH, file_name)

        with open(report_path_file, 'wb') as f:
            w = csv.writer(f)
            # Header row
            w.writerow([
                 'Relay ID',
                 'Relay Unique ID',
                 'Relay Name',
                 'Type',
                 'Past Day',
                 'Past Week',
                 'Past Month',
                 f'Past Month (from {misc.output_usage_dayofmonth})',
                 'Past Year'
            ])
            for key, value in output_usage.items():
                if key in ['total_duration', 'total_cost', 'total_kwh']:
                    # Totals rows
                    w.writerow(['', '', '',
                                key,
                                value['1d'],
                                value['1w'],
                                value['1m'],
                                value['1m_date'],
                                value['1y']])
                else:
                    # Each output rows
                    each_output = output.filter(Output.unique_id == key).first()
                    w.writerow([each_output.unique_id,
                                each_output.unique_id,
                                str(each_output.name).encode("utf-8"),
                                'hours_on',
                                value['1d']['hours_on'],
                                value['1w']['hours_on'],
                                value['1m']['hours_on'],
                                value['1m_date']['hours_on'],
                                value['1y']['hours_on']])
                    w.writerow([each_output.unique_id,
                                each_output.unique_id,
                                str(each_output.name).encode("utf-8"),
                                'kwh',
                                value['1d']['kwh'],
                                value['1w']['kwh'],
                                value['1m']['kwh'],
                                value['1m_date']['kwh'],
                                value['1y']['kwh']])
                    w.writerow([each_output.unique_id,
                                each_output.unique_id,
                                str(each_output.name).encode("utf-8"),
                                'cost',
                                value['1d']['cost'],
                                value['1w']['cost'],
                                value['1m']['cost'],
                                value['1m_date']['cost'],
                                value['1y']['cost']])

        set_user_grp(report_path_file, 'aot', 'aot')
    except Exception:
        logger.exception("Energy Usage Report Generation ERROR")
