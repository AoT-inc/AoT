# coding=utf-8
"""Lookup of device controllers that own value definitions (structure Y)."""
import logging

logger = logging.getLogger(__name__)


def value_owning_devices(only_id=None):
    """Device controllers (is_device modules) that own at least one DeviceMeasurements row.

    Devices that own no values (today's empty containers) are skipped: they
    would all read as 'no data' although they never report values.
    """
    try:
        from aot.databases.models import CustomController, DeviceMeasurements
        from aot.utils.functions import device_module_names
        names = device_module_names()
        if not names:
            return []
        q = CustomController.query.filter(CustomController.device.in_(list(names)))
        if only_id:
            q = q.filter(CustomController.unique_id == only_id)
        rows = q.all()
        if not rows:
            return []
        owned = {r[0] for r in DeviceMeasurements.query.with_entities(
            DeviceMeasurements.device_id).filter(
            DeviceMeasurements.device_id.in_([r.unique_id for r in rows])).distinct().all()}
        return [r for r in rows if r.unique_id in owned]
    except Exception:                                       # noqa: BLE001
        logger.debug("[FRESHNESS] device scan failed", exc_info=True)
        return []
