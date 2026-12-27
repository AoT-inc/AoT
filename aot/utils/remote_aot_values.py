# coding=utf-8
"""Sub-AoT device in ``values_mode=owned`` -- the device writes the child's values itself.

``children`` mode (legacy): a collection Input (``REMOTE_AOT``) polls the child and stores
values under the Input's id. ``owned`` mode (P3 of the Device design): the device controller
owns DeviceMeasurements and a poll loop writes the child's values under the device's own id.

Two halves, mirroring ``device_runtime``:

* ``specs_from_manifest`` / ``sync_owned_values`` -- web context (device save). Turn the
  child's ``/api/device/manifest`` measurements into ``ensure_device_values`` specs. The value
  key is ``"<device_id>,<measurement_id>,<measure_type>"`` (the format the collection Input
  already uses), so one key is enough to build a ``data_batch`` item.
* ``OwnedValuesPoller`` -- daemon context. One ``data_batch`` per period, per-key watermark so a
  value is written once, the child's own timestamps are kept.

Outputs/actions are not touched here (they stay child Output rows until the later phases).

@phase active
@stability experimental
@dependency RemoteAoTClient, device_runtime, timekit
"""
import json
import logging

from aot.utils.device_runtime import DeviceRuntimeMixin
from aot.utils.timekit import naive_utc, parse_utc, utc_now

logger = logging.getLogger(__name__)

VALUES_MODE_KEY = 'values_mode'
MODE_CHILDREN = 'children'
MODE_OWNED = 'owned'

#: Poll period (seconds) when the option is missing or invalid.
DEFAULT_PERIOD_S = 30
#: Look-back on the first poll after a (re)start, and the cap for any later window.
FIRST_WINDOW_S = 3600
MAX_WINDOW_S = 24 * 3600

_MEASURE_TYPES = ('input', 'function', 'output', 'pid')


def values_mode(options):
    """``owned`` only when explicitly set; everything else (absent, legacy, junk) is children."""
    mode = (options or {}).get(VALUES_MODE_KEY)
    return MODE_OWNED if mode == MODE_OWNED else MODE_CHILDREN


def load_options(text):
    try:
        data = json.loads(text) if text else {}
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def period_of(options):
    try:
        period = int((options or {}).get('values_period') or DEFAULT_PERIOD_S)
    except (TypeError, ValueError):
        period = DEFAULT_PERIOD_S
    return period if period >= 1 else DEFAULT_PERIOD_S


def value_key(device_id, measurement_id, measure_type):
    return '{d},{m},{t}'.format(d=device_id, m=measurement_id, t=measure_type)


def parse_key(key):
    """-> (device_id, measurement_id, measure_type) or None."""
    parts = str(key or '').split(',')
    if len(parts) != 3 or not parts[0] or not parts[1] or parts[2] not in _MEASURE_TYPES:
        return None
    return parts[0], parts[1], parts[2]


def specs_from_manifest(manifest):
    """Manifest measurements -> ``ensure_device_values`` specs, or None when unknown.

    None (older child without a manifest) means "do not touch the values"; an empty list
    means "the child really offers nothing".
    """
    if not isinstance(manifest, dict) or not isinstance(manifest.get('measurements'), list):
        return None
    specs, seen = [], set()
    for m in manifest['measurements']:
        if not isinstance(m, dict) or not m.get('id') or not m.get('device_id'):
            continue
        kind = m.get('device_type')
        if kind not in _MEASURE_TYPES:
            continue
        key = value_key(m['device_id'], m['id'], kind)
        if key in seen:
            continue
        seen.add(key)
        owner = (m.get('device_name') or '').strip()
        name = (m.get('name') or '').strip() or (m.get('measurement') or '').strip() or str(m['id'])
        specs.append({
            'key': key,
            'name': '{o}: {n}'.format(o=owner, n=name) if owner else name,
            'measurement': m.get('measurement') or '',
            'unit': m.get('unit') or '',
        })
    return specs


def sync_owned_values(device, manifest):
    """Create/refresh the device's own values from the child's manifest (web context).

    Never retires anything when the manifest could not be read (``manifest`` None / no list).
    :return: ``ensure_device_values`` counts, or None when nothing was done
    """
    specs = specs_from_manifest(manifest)
    if specs is None:
        return None
    from aot.utils.device_runtime import ensure_device_values
    return ensure_device_values(device, specs)


class OwnedValuesPoller(DeviceRuntimeMixin):
    """Daemon-side poll of the child; writes each new point under the device's id.

    ``channels_loader()`` returns the device's DeviceMeasurements rows (objects with
    ``unique_id``, ``channel``, ``measurement``, ``unit``, ``removed_at``); it is a seam so
    tests need no DB. ``value_map`` is ``custom_options['value_map']``.
    """

    def __init__(self, unique_id, options, client, channels_loader, skip_keys_loader=None):
        self._device_runtime_init(unique_id)
        self.options = options or {}
        self.client = client
        self._channels_loader = channels_loader
        self._skip_keys_loader = skip_keys_loader     # keys a legacy collection Input still writes
        self.period = period_of(self.options)
        self._watermark = {}          # key -> newest epoch written
        self._last_poll = None        # epoch of the last successful poll
        self._batch_ok = True

    # -- channel table -----------------------------------------------------
    def channel_table(self):
        """{key: (channel, measurement, unit)} for live values only."""
        value_map = self.options.get('value_map')
        value_map = value_map if isinstance(value_map, dict) else {}
        table = {}
        for row in self._channels_loader() or []:
            if getattr(row, 'removed_at', None) is not None:
                continue
            key = value_map.get(row.unique_id)
            if key is None or row.channel is None or parse_key(key) is None:
                continue
            table[key] = (row.channel, row.measurement or '', row.unit or '')
        return table

    # -- window ------------------------------------------------------------
    def _window_seconds(self, now):
        if self._last_poll is None:
            return FIRST_WINDOW_S
        elapsed = now - self._last_poll
        if elapsed < 0:
            return self.period          # clock went backwards: one period only
        return int(min(MAX_WINDOW_S, elapsed + self.period))   # one period of overlap

    # -- fetch -------------------------------------------------------------
    def _fetch(self, keys, past_seconds):
        from aot.utils.remote_aot_client import RemoteAoTError
        parsed = [parse_key(k) for k in keys]
        if self._batch_ok:
            items = [{'kind': 'past', 'unique_id': d, 'measure_type': t,
                      'measurement_id': m, 'period': str(past_seconds)}
                     for d, m, t in parsed]
            try:
                return self.client.data_batch(items)
            except RemoteAoTError as err:
                # An unreachable child must surface as a fault, not as "no batch support".
                from aot.utils.remote_aot_client import RemoteAoTNotFound
                if not isinstance(err, RemoteAoTNotFound):
                    raise
                logger.info("Remote AoT device: /data_batch missing (%s); per-channel reads", err)
                self._batch_ok = False
        results, last_err, failed = [], None, 0
        for d, m, t in parsed:
            try:
                results.append(self.client.past_data(d, t, m, past_seconds))
            except RemoteAoTError as err:
                last_err, failed = err, failed + 1
                results.append(None)
        if parsed and failed == len(parsed):
            raise last_err
        return results

    # -- one poll ----------------------------------------------------------
    def step(self):
        """Poll once. Raises when the child cannot be read (the runner records the fault)."""
        table = self.channel_table()
        if self._skip_keys_loader is not None:
            for key in self._skip_keys_loader() or ():
                table.pop(key, None)     # the active legacy Input writes it; never twice
        if not table:
            return 0
        keys = sorted(table)
        now = utc_now().timestamp()
        results = self._fetch(keys, self._window_seconds(now))
        written = 0
        for idx, key in enumerate(keys):
            points = results[idx] if idx < len(results) else None
            if not points:
                continue
            channel, measurement, unit = table[key]
            mark = self._watermark.get(key)
            for point in points:
                try:
                    ts, value = float(point[0]), float(point[1])
                except (TypeError, ValueError, IndexError):
                    continue
                if mark is not None and ts <= mark:
                    continue
                self.write_values({channel: {
                    'measurement': measurement, 'unit': unit, 'value': value,
                    'timestamp_utc': naive_utc(parse_utc(ts))}}, use_same_timestamp=False)
                written += 1
                if self._watermark.get(key) is None or ts > self._watermark[key]:
                    self._watermark[key] = ts
                mark = self._watermark[key]
        self._last_poll = now
        self.mark_ok()      # the child answered, even if it had nothing new
        return written

    def listener(self):
        self.run_device_listener(self.step, interval=self.period)
