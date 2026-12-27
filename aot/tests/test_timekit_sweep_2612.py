# coding=utf-8
"""2026-12 time-rule sweep: values that used to follow the server OS clock.

The default compose files start the container with TZ=Asia/Seoul, and other
installations run elsewhere. Each case runs with the *process* clock moved to a
zone west of UTC with DST (America/Los_Angeles, on both 2026 DST transition
days), to the date-line zone UTC+14 (Pacific/Kiritimati) and to Asia/Seoul. The
answer must not depend on the process clock.
"""
import calendar
import datetime
import os
import time
import unittest
from contextlib import contextmanager
from unittest import mock

import pytz

PROCESS_ZONES = ('America/Los_Angeles', 'Pacific/Kiritimati', 'Asia/Seoul', 'UTC')

# naive UTC instants on the 2026 US DST transition days (and around the date line)
INSTANTS = (
    datetime.datetime(2026, 3, 8, 9, 59, 0),    # LA 01:59 PST, one minute before spring-forward
    datetime.datetime(2026, 3, 8, 10, 0, 0),    # LA 03:00 PDT
    datetime.datetime(2026, 11, 1, 8, 30, 0),   # LA 01:30 PDT (first pass)
    datetime.datetime(2026, 11, 1, 9, 30, 0),   # LA 01:30 PST (second pass)
    datetime.datetime(2026, 12, 31, 10, 30, 0),  # Kiritimati 2027-01-01 00:30
)


@contextmanager
def process_tz(name):
    old = os.environ.get('TZ')
    os.environ['TZ'] = name
    time.tzset()
    try:
        yield
    finally:
        if old is None:
            os.environ.pop('TZ', None)
        else:
            os.environ['TZ'] = old
        time.tzset()


def _epoch(naive_utc):
    return float(calendar.timegm(naive_utc.timetuple()))


class TestSeriesStitchEpochs(unittest.TestCase):
    """Binding segment bounds are naive UTC columns; `.timestamp()` on them read
    the server clock, so rebind markers and segment edges moved by the container offset."""

    def test_segment_bounds_do_not_follow_the_process_clock(self):
        from aot.aot_flask.utils.utils_series_stitch import segments_payload
        for zone in PROCESS_ZONES:
            for t in INSTANTS:
                seg = {'device_id': 'd', 'device_name': 'n', 'valid_from': t,
                       'valid_to': t + datetime.timedelta(hours=1), 'has_data': True}
                with process_tz(zone):
                    out = segments_payload([seg])[0]
                self.assertEqual(out['from'], _epoch(t), (zone, t))
                self.assertEqual(out['to'], _epoch(t) + 3600, (zone, t))


class TestOutputTriggerMessageStamp(unittest.TestCase):
    """The message an Output Trigger hands to its actions (notes, e-mail) carried the
    server OS wall clock. It must carry the output's own clock."""

    def _run(self, process_zone, device_zone, instant):
        from aot.outputs import base_output
        out = object.__new__(base_output.AbstractOutput)
        out.control = mock.MagicMock()
        out.logger = mock.MagicMock()
        out.is_on = mock.MagicMock(return_value=False)     # the 'off' branch
        out.output_state = mock.MagicMock(return_value='off')
        trig = mock.MagicMock(unique_id='abcd-1234', output_state='off')
        trig.name = 'T'
        query = mock.MagicMock()
        query.filter.return_value = query
        query.all.return_value = [trig]
        aware = pytz.utc.localize(instant)
        with process_tz(process_zone), \
                mock.patch.object(base_output, 'db_retrieve_table_daemon', return_value=query), \
                mock.patch.object(base_output, 'utc_now', return_value=aware), \
                mock.patch('aot.utils.timekit.tz_of', return_value=pytz.timezone(device_zone)), \
                mock.patch.object(base_output.time, 'time', return_value=aware.timestamp()):
            out.check_triggers('out-1', amount=None, output_channel=0)
        msg = out.control.trigger_all_actions.call_args_list[0].kwargs['message']
        return msg.split('\n', 1)[0]

    def test_stamp_is_the_output_clock(self):
        for zone in PROCESS_ZONES:
            for dev_zone in ('America/Los_Angeles', 'Pacific/Kiritimati'):
                for t in INSTANTS:
                    want = pytz.utc.localize(t).astimezone(
                        pytz.timezone(dev_zone)).strftime('%Y-%m-%d %H:%M:%S')
                    self.assertEqual(self._run(zone, dev_zone, t), want, (zone, dev_zone, t))


class TestKmaStationTime(unittest.TestCase):
    """KMA ASOS `TM` is KST wall clock. It was written to InfluxDB as if it were UTC,
    so every reading sat 9 h in the future (looked permanently fresh to control),
    and the duplicate check compared against the server-clock epoch."""

    def _response(self, tm):
        cols = [tm] + ['1.0'] * 45            # 46 columns; WD,WS,PS,TA,HM all numeric
        return mock.MagicMock(text='# header\n' + ' '.join(cols) + '\n',
                              raise_for_status=mock.MagicMock())

    def _run(self, process_zone, tm, existing=()):
        from aot.inputs import kma_weather_stn_L as kma
        inp = kma.InputModule.__new__(kma.InputModule)
        inp.logger = mock.MagicMock()
        inp.api_key, inp.stn = 'k', '108'
        inp.last_tm_processed = None
        inp.input_dev = mock.MagicMock(unique_id='kma-1')
        inp.is_enabled = lambda ch: True
        with process_tz(process_zone), \
                mock.patch.object(kma.requests, 'get', return_value=self._response(tm)), \
                mock.patch('aot.utils.influx.read_influxdb_list', return_value=list(existing)), \
                mock.patch.object(kma, 'add_measurements_influxdb') as write:
            out = inp.get_measurement()
        return out, write

    def test_tm_is_stored_as_the_utc_instant(self):
        cases = (('202612191400', datetime.datetime(2026, 12, 19, 5, 0)),
                 ('202701010000', datetime.datetime(2026, 12, 31, 15, 0)),   # new-year boundary
                 ('202603081900', datetime.datetime(2026, 3, 8, 10, 0)),     # LA spring-forward
                 ('202611011830', datetime.datetime(2026, 11, 1, 9, 30)))    # LA second 01:30
        for zone in PROCESS_ZONES:
            for tm, want in cases:
                out, write = self._run(zone, tm)
                self.assertTrue(write.called, (zone, tm))
                for ch in range(6):
                    self.assertEqual(out[ch]['timestamp_utc'], want, (zone, tm, ch))

    def test_duplicate_check_uses_the_same_instant(self):
        for zone in PROCESS_ZONES:
            epoch = _epoch(datetime.datetime(2026, 12, 19, 5, 0))
            out, write = self._run(zone, '202612191400', existing=[(epoch, 1.0)])
            self.assertIsNone(out, zone)
            self.assertFalse(write.called, zone)


if __name__ == '__main__':
    unittest.main()
