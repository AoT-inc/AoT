# coding=utf-8
"""Input driver review 2026-12 — hardware-bus drivers whose fault paths can be driven
with a stand-in sensor object (no bus, no library).

The readings below are the values the sensors themselves report on a fault, as the
drivers' own code describes them: DS18x20 power-on 85 C and out-of-range values
(ds18b20.py:141-146 rejects them), MAX31855 fault bits (d & 0x7) for which
max31855_dfrobot.read_celsius returns False.
"""
import logging
from types import SimpleNamespace

import pytest

from aot.inputs import ds1822, ds1825
from aot.inputs import max31855_dfrobot as MXD


def _bare(cls, sensor):
    m = object.__new__(cls)          # __init__ opens the bus
    m.logger = logging.getLogger('review2612.' + cls.__module__)
    m.sensor = sensor
    m.return_dict = {}
    m.is_enabled = lambda ch: True
    return m


# ─────────────────────────────────────────────────────────────────────────────
# DS1822 / DS1825: the range guard could never fire
# ─────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize('mod', [ds1822, ds1825])
class TestDs18xxRange:
    def _read(self, mod, value, monkeypatch):
        monkeypatch.setattr(mod.time, 'sleep', lambda s: None)
        m = _bare(mod.InputModule, SimpleNamespace(get_temperature=lambda: value))
        return m.get_measurement()

    def test_normal_reading_is_stored(self, mod, monkeypatch):
        assert self._read(mod, 21.4375, monkeypatch)[0]['value'] == 21.4375

    def test_power_on_85_is_dropped(self, mod, monkeypatch):
        assert self._read(mod, 85, monkeypatch) is None

    # Fixed: the guard read '-55 > t > 125' (never true); now matches ds18b20.
    @pytest.mark.parametrize('value', [-127.0, 126.0])
    def test_out_of_range_is_not_stored(self, mod, monkeypatch, value):
        r = self._read(mod, value, monkeypatch)
        assert r is None or r[0].get('value') is None

    # The datasheet range is -55 C to +125 C inclusive: the ends are readings.
    @pytest.mark.parametrize('value', [-55.0, 125.0])
    def test_datasheet_range_ends_are_stored(self, mod, monkeypatch, value):
        assert self._read(mod, value, monkeypatch)[0]['value'] == value


# ─────────────────────────────────────────────────────────────────────────────
# MAX31855 (DFRobot): a fault reading was averaged in as 0 C
# ─────────────────────────────────────────────────────────────────────────────
class TestMax31855DfrobotFault:
    def _read(self, readings, monkeypatch):
        monkeypatch.setattr(MXD.time, 'sleep', lambda s: None)
        it = iter(readings)
        m = _bare(MXD.InputModule, SimpleNamespace(read_celsius=lambda: next(it)))
        return m.get_measurement()

    def test_good_readings_are_averaged(self, monkeypatch):
        assert self._read([20.0, 22.0, 21.0, 21.0, 21.0], monkeypatch)[0]['value'] == 21.0

    def test_fault_flag_is_not_averaged_in_as_zero(self, monkeypatch):
        # read_celsius returns False when the fault bits (open/short thermocouple) are set.
        r = self._read([False, 20.0, 20.0, 20.0, 20.0], monkeypatch)
        assert r[0]['value'] == 20.0

    def test_all_fault_stores_nothing(self, monkeypatch):
        r = self._read([False] * 5, monkeypatch)
        assert r[0].get('value') is None


# DS18B20 uses the same guard (ds18b20_owshell too; it reads through owread, not covered here).
@pytest.mark.parametrize('value,stored', [(-55.0, True), (125.0, True), (125.5, False), (-127.0, False)])
def test_ds18b20_range_guard_matches_datasheet(monkeypatch, value, stored):
    from aot.inputs import ds18b20
    monkeypatch.setattr(ds18b20.time, 'sleep', lambda s: None)
    m = _bare(ds18b20.InputModule, SimpleNamespace(get_temperature=lambda: value))
    m.temperature_offset = 0
    r = m.get_measurement()
    assert (r is not None and r[0].get('value') == value) is stored
