# coding=utf-8
# @manual Device#values
"""Own values of a device for the device page (P4 of the Device design).

A value-owning device (structure Y) stores its values as its own DeviceMeasurements. This
module reads the newest stored value of each and judges freshness with the shared rule in
``measurement_freshness`` (3x the sampling period, floor 300 s -- the same rule the AI
freshness tool applies to devices).

@phase active
@stability experimental
@dependency DeviceMeasurements, influx, measurement_freshness
"""
import logging

from aot.utils.measurement_freshness import effective_max_age
from aot.utils.timekit import utc_now

logger = logging.getLogger(__name__)

FRESHNESS_FACTOR = 3
FRESHNESS_FLOOR_S = 300
#: Never read more than this many values for one page view (a sub-AoT can own hundreds).
MAX_VALUES = 200
#: How far back the "newest value" lookup reaches.
LOOKBACK_S = 7 * 86400


def _period(device_row):
    from aot.utils.remote_aot_values import load_options, period_of
    options = load_options(getattr(device_row, 'custom_options', None))
    if options.get('values_mode') == 'owned':
        return period_of(options)
    return None


def freshness_state(age_s, max_age_s):
    """'none' (never seen), 'fresh' or 'stale'."""
    if age_s is None:
        return 'none'
    return 'fresh' if age_s <= max_age_s else 'stale'


def device_values(device_row):
    """-> list of dicts {measurement_id, name, unit, value, age_s, state, max_age_s}.

    Values the device retired (``removed_at``) or the user disabled are left out.
    """
    from aot.databases.models import Conversion, DeviceMeasurements
    from aot.utils.influx import read_influxdb_single
    from aot.utils.system_pi import return_measurement_info

    max_age = effective_max_age(None, _period(device_row), None,
                                floor=FRESHNESS_FLOOR_S, factor=FRESHNESS_FACTOR)
    rows = DeviceMeasurements.query.filter(
        DeviceMeasurements.device_id == device_row.unique_id).all()
    rows = [m for m in rows if getattr(m, 'removed_at', None) is None
            and getattr(m, 'is_enabled', True)]
    rows.sort(key=lambda m: (m.channel if m.channel is not None else 9999))
    now = utc_now().timestamp()
    out = []
    for m in rows[:MAX_VALUES]:
        value, age = None, None
        try:
            conversion = (Conversion.query.filter(Conversion.unique_id == m.conversion_id).first()
                          if m.conversion_id else None)
            channel, unit, measurement = return_measurement_info(m, conversion)
            last_time, last_value = read_influxdb_single(
                device_row.unique_id, unit, channel, measure=measurement,
                duration_sec=LOOKBACK_S, value='LAST')
            if last_time is not None:
                value = last_value
                age = max(0.0, now - float(last_time))
        except Exception:                                   # noqa: BLE001
            logger.debug("device value read failed: %s ch%s", device_row.unique_id, m.channel,
                         exc_info=True)
        out.append({
            'measurement_id': m.unique_id,
            'name': m.name or m.measurement or 'CH%s' % m.channel,
            'unit': m.unit or '',
            'value': value,
            'age_s': None if age is None else int(age),
            'max_age_s': max_age,
            'state': freshness_state(age, max_age),
        })
    return out
