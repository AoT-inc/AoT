# coding=utf-8
"""Runtime helpers for device controllers (structure Y of the Device design).

A device controller is a CustomController row whose module declares
``is_device``. Under structure Y the device owns its connection and writes its
values as its own DeviceMeasurements (like a Function does); Input/Output
children exist only on demand.

Two halves:

* ``DeviceRuntimeMixin`` -- used inside the daemon by the device module class.
  Gives a stop event, a listener wrapper that exits on stop, link state for
  ``function_status()`` and ``write_values()``.
* ``ensure_device_values`` -- used in a web/DB context (device save). Creates or
  refreshes the DeviceMeasurements the device owns. Append-only: a channel
  number is never reused or renumbered; vanished values are retired through
  ``removed_at`` (never deleted, past data keeps its definition).

Freshness judgement is not done here; it stays in ``measurement_freshness``.
"""
import json
import logging
import threading

from aot.utils.timekit import naive_utc, utc_now

logger = logging.getLogger(__name__)

DEFAULT_VALUE_LIMIT = 200


class DeviceRuntimeMixin:
    """Mixin for a device module class (``CustomModule``) run by the Function controller.

    The controller calls ``loop()``/``listener()`` if present and
    ``stop_function()`` on shutdown. This mixin supplies the pieces a device
    needs to implement them safely.
    """

    def _device_runtime_init(self, unique_id=None):
        self._dr_stop = threading.Event()
        self._dr_lock = threading.Lock()
        self._dr_unique_id = unique_id
        self._dr_last_ok = None          # epoch seconds of the last good exchange
        self._dr_fault = None            # last fault text, None when healthy
        self._dr_writer = None           # test seam, defaults to the Influx writer

    # -- stop handling -----------------------------------------------------
    @property
    def device_stopping(self):
        return self._dr_stop.is_set()

    def device_wait(self, seconds):
        """Sleep up to ``seconds``; return True if a stop was requested meanwhile."""
        return self._dr_stop.wait(timeout=max(0.0, float(seconds)))

    def stop_function(self):
        """Called by the Function controller on shutdown; ends listener loops."""
        self._dr_stop.set()
        closer = getattr(self, 'device_close', None)
        if callable(closer):
            try:
                closer()
            except Exception:
                logger.exception("device_close failed")

    def run_device_listener(self, step, interval=1.0, error_backoff=5.0):
        """Run ``step()`` repeatedly until stopped; use as the body of ``listener()``.

        An exception in ``step`` is recorded as a fault and retried after
        ``error_backoff`` seconds; it never ends the thread. The stop event is
        checked between steps so shutdown completes within one wait slice.
        """
        while not self._dr_stop.is_set():
            wait = interval
            try:
                step()
            except Exception as err:
                self.mark_fault(str(err) or err.__class__.__name__)
                logger.exception("device step failed")
                wait = error_backoff
            if self._dr_stop.wait(timeout=max(0.0, float(wait))):
                break

    # -- link state --------------------------------------------------------
    def mark_ok(self):
        with self._dr_lock:
            self._dr_last_ok = utc_now().timestamp()
            self._dr_fault = None

    def mark_fault(self, message):
        with self._dr_lock:
            self._dr_fault = str(message)

    def function_status(self):
        with self._dr_lock:
            return {
                'link_ok': self._dr_fault is None and self._dr_last_ok is not None,
                'last_ok': self._dr_last_ok,
                'fault': self._dr_fault,
            }

    # -- values ------------------------------------------------------------
    def write_values(self, values, use_same_timestamp=True):
        """Store ``{channel: {'measurement', 'unit', 'value'}}`` under this device's id.

        Entries with ``value`` None are skipped by the writer. Returns the number
        of channels handed to the writer. A successful hand-off counts as a good
        exchange.
        """
        clean = {ch: dict(m) for ch, m in (values or {}).items()
                 if isinstance(m, dict) and m.get('value') is not None}
        if not clean:
            return 0
        writer = self._dr_writer
        if writer is None:
            from aot.utils.influx import add_measurements_influxdb
            writer = add_measurements_influxdb
        if use_same_timestamp:
            writer(self._dr_unique_id, clean)
        else:
            # entries carry their own 'timestamp_utc' (naive UTC); keep it
            writer(self._dr_unique_id, clean, use_same_timestamp=False)
        self.mark_ok()
        return len(clean)


def _load_options(device):
    try:
        opts = json.loads(device.custom_options) if device.custom_options else {}
    except (TypeError, ValueError):
        opts = {}
    return opts if isinstance(opts, dict) else {}


def ensure_device_values(device, specs, limit=None):
    """Create/refresh the DeviceMeasurements a device controller owns.

    :param device: CustomController row (device_id of the measurements = its unique_id)
    :param specs: iterable of ``{'key', 'name', 'measurement', 'unit'}``; ``key`` is the
        device's own stable identifier of the value (e.g. the remote measurement id)
    :param limit: max number of live values (default ``custom_options['value_limit']``
        or 200); keys beyond it are skipped and counted
    :return: ``{'created', 'updated', 'revived', 'retired', 'skipped'}`` counts

    The ``custom_options['value_map']`` JSON maps measurement unique_id -> key.
    Channel numbers are append-only (max of all rows incl. retired, + 1).
    Needs a DB session (web context); commits once.
    """
    from aot.databases.models import DeviceMeasurements
    from aot.databases.models.measurement import INCLUDE_REMOVED_MEASUREMENTS
    from aot.databases.sqla import db

    opts = _load_options(device)
    if limit is None:
        try:
            limit = int(opts.get('value_limit') or DEFAULT_VALUE_LIMIT)
        except (TypeError, ValueError):
            limit = DEFAULT_VALUE_LIMIT
    value_map = opts.get('value_map')
    value_map = dict(value_map) if isinstance(value_map, dict) else {}

    rows = db.session.execute(
        db.select(DeviceMeasurements).where(
            DeviceMeasurements.device_id == device.unique_id
        ).execution_options(**{INCLUDE_REMOVED_MEASUREMENTS: True})
    ).scalars().all()
    by_uid = {r.unique_id: r for r in rows}
    by_key = {}
    for uid, key in value_map.items():
        if uid in by_uid:
            by_key[key] = by_uid[uid]
    next_channel = max([r.channel for r in rows if r.channel is not None] + [-1]) + 1

    out = {'created': 0, 'updated': 0, 'revived': 0, 'retired': 0, 'skipped': 0}
    wanted = set()
    for spec in specs or []:
        key = str(spec.get('key'))
        if key in wanted:
            continue
        row = by_key.get(key)
        if row is None and len(wanted) >= limit:
            out['skipped'] += 1
            continue
        wanted.add(key)
        name = str(spec.get('name') or '')
        measurement = spec.get('measurement') or ''
        unit = spec.get('unit') or ''
        if row is None:
            row = DeviceMeasurements()
            row.device_id = device.unique_id
            row.device_type = device.device
            row.name = name
            row.measurement = measurement
            row.unit = unit
            row.channel = next_channel
            next_channel += 1
            db.session.add(row)
            db.session.flush()
            value_map[row.unique_id] = key
            by_key[key] = row
            out['created'] += 1
            continue
        changed = False
        if row.removed_at is not None:
            row.removed_at = None
            out['revived'] += 1
        for attr, val in (('name', name), ('measurement', measurement), ('unit', unit)):
            if getattr(row, attr) != val:
                setattr(row, attr, val)
                changed = True
        if changed:
            out['updated'] += 1

    now = naive_utc(utc_now())
    for key, row in by_key.items():
        if key not in wanted and row.removed_at is None:
            row.removed_at = now
            out['retired'] += 1

    opts['value_map'] = value_map
    device.custom_options = json.dumps(opts)
    db.session.commit()
    return out
