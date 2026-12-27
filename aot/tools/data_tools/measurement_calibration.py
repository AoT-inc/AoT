"""Display-side site calibration for the measurement / weather tools.

Mixed into `MeasurementToolsMixin`; the tools only hold the call sites."""
import logging
import math

from aot.utils.timekit import parse_utc, utc_now

logger = logging.getLogger(__name__)


class MeasurementCalibrationMixin:
    @classmethod
    def _apply_valid_calibration(cls, row, dev, channel, unit):
        """Show the adopted valid-time correction (NASA POWER, satellite soil) on the latest reading of the channel.

        Only the latest reading changes (stats stay as read) and `valid_calibration` says so; when nothing is corrected
        `row` is left exactly as it was. A spread row ends in a slot average and is never corrected."""
        try:
            if getattr(dev, 'device', None) not in ('NASA_POWER_DAILY', 'SATELLITE_ANALYSIS'):
                return
            shown = row.get('readings_shown')
            if shown and not str(shown).startswith('latest '):
                return
            from aot.utils.fc_cal import valid as fc_valid
            last = row['readings'][-1]
            got = fc_valid.correct_reading(dev, channel, unit, last['v'])
            if not got:
                return
            label = {'applied': True, 'adjusted': [fc_valid.NAMES[got['var']]], 'revision': got['revision'],
                     'raw': {fc_valid.NAMES[got['var']]: got['raw']}}
            if got['probe']:
                label['scaled_to'] = 'one soil probe in the same plot; not valid for other plots'
            row['readings'] = row['readings'][:-1] + [dict(last, v=got['value'])]
            row['valid_calibration'] = label
        except Exception:                                   # noqa: BLE001 — a correction must never break the answer
            logger.debug("valid-time calibration skipped", exc_info=True)

    @classmethod
    def _apply_now_calibration(cls, out, target_shape, chosen, time_range):
        """Show the adopted correction on the latest reading of the site's Open-Meteo current-value input.

        The gates live in `fc_cal.now.correct_item`, the same call the map makes. Only the latest reading changes (stats
        stay as read) and `now_calibration` says so; when nothing is corrected `out` is left exactly as it was."""
        data = out.get('data')
        if not isinstance(data, list):
            return
        try:
            from aot.utils.fc_cal import now as fc_now
            if chosen.device != fc_now.DRIVER or cls._period_ended(time_range, target_shape.unique_id):
                return
            vars_of = {'temperature': ('T', 'C'), 'humidity': ('RH', 'percent'), 'speed': ('WS', 'm_s')}
            found = {}
            for i, row in enumerate(data):
                last = cls._last_point(row)
                var, unit = vars_of.get(row.get('measurement') if isinstance(row, dict) else None, (None, None))
                if var and var not in found and last and last.get('u') == unit:
                    found[var] = (i, last)
            if not found:
                return
            from aot.space import device_membership as dm
            site = target_shape if getattr(target_shape, 'type', None) == 'site' else None
            if site is None:
                feat = target_shape.feature if isinstance(target_shape.feature, dict) else {}
                site = dm.site_for_geometry(target_shape.geo_id, (feat or {}).get('geometry'))
            if site is None:
                return
            t_raw = found['T'][1]['v'] if 'T' in found else None
            now = utc_now().timestamp()
            applied = {}
            for var, (i, last) in found.items():
                got = fc_now.correct_item(site.unique_id, var, last['v'], {
                    'device_id': chosen.unique_id, 'driver': chosen.device,
                    'at': int(parse_utc(last['t']).timestamp()), 't_raw': t_raw}, now)
                if got:
                    applied[var] = (i, got)
            if not applied:
                return
            rows = list(data)
            for i, got in applied.values():
                readings = list(rows[i]['readings'])
                readings[-1] = dict(readings[-1], v=got['value'])
                rows[i] = dict(rows[i], readings=readings)
            label = fc_now.label({v: g for v, (_i, g) in applied.items()})
            if 'T' in applied or 'RH' in applied:
                shown = {v: rows[i]['readings'][-1]['v'] for v, (i, _last) in found.items()}
                rows = cls._rederive_now_rows(rows, shown.get('T'), shown.get('RH'), label)
            out['data'] = rows
            out['now_calibration'] = label
        except Exception:                                   # noqa: BLE001 — a correction must never break the answer
            logger.debug("[WEATHER_TOOL] now calibration skipped", exc_info=True)

    @staticmethod
    def _last_point(row):
        """The last reading of a row if it is a reading, else None — spread rows end in the average of a time slot.
        (`readings_shown` alone does not tell: a truncated series says "latest N of M" and still ends in the last point.)"""
        if not isinstance(row, dict):
            return None
        shown = row.get('readings_shown')
        if shown and not str(shown).startswith('latest '):
            return None
        return (row.get('readings') or [None])[-1]

    @classmethod
    def _rederive_now_rows(cls, rows, t_c, rh, label):
        """Dew point and VPD of the same input follow from temperature and humidity: recompute their latest reading from
        the values now shown, and leave the row out when that is not possible. Updates `label` in place."""
        from aot.utils.fc_cal.common import dew_point_c
        derived = {'dewpoint': ('C', 'dew point'), 'vapor_pressure_deficit': ('kPa', 'vapor pressure deficit')}
        out = []
        for row in rows:
            spec = derived.get(row.get('measurement')) if isinstance(row, dict) else None
            if spec is None:
                out.append(row)
                continue
            last = cls._last_point(row)
            if t_c is None or rh is None or not last or last.get('u') != spec[0]:
                continue
            if spec[0] == 'C':
                val = dew_point_c(t_c, rh)
            else:
                es = 0.61094 * math.exp(17.625 * t_c / (t_c + 243.04))
                val = es * (1.0 - min(100.0, max(0.0, rh)) / 100.0)
            readings = list(row['readings'])
            readings[-1] = dict(last, v=round(val, 2))
            out.append(dict(row, readings=readings))
            label['adjusted'].append(spec[1])
            label['raw'][spec[1]] = last['v']
        return out

    @staticmethod
    def _fill_overview_weather(out, data, src, w):
        """Latest value per measurement of the source device, plus the calibration label when values were corrected."""
        for d in data:
            if d.get('device_name') != src:
                continue
            r = (d.get('readings') or [])[-1:] or []
            if r:
                out[d.get('measurement')] = r[0].get('v')
                out.setdefault("at", r[0].get('t'))
        if len(out) > 1 and w.get('now_calibration'):
            out["now_calibration"] = w['now_calibration']       # corrected values travel with their label and raw

    @staticmethod
    def _mark_forecast_calibration(result, notes, cal):
        if cal["applied"]:
            # 현장 관측으로 고친 값이다 — 원본(모델 값)이 아니라는 것과 무엇을 고쳤는지만 알린다.
            result["forecast_calibration"] = {"applied": True, "adjusted": cal["variables"], "revision": cal["rev"]}
            notes.append("Values marked by `forecast_calibration` are the model forecast adjusted to this "
                         "site's own weather-station history (adjusted: %s); other variables are unadjusted."
                         % ", ".join(cal["variables"]))
        else:
            result["forecast_calibration"] = {"applied": False}
