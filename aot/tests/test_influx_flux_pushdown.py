# coding=utf-8
"""Bulk Flux builders must filter tags with `==` chains, not `contains()`.

InfluxDB does not push `contains()` down to storage, so the whole range is read
(14-day window, 10 devices: 2.13 s vs 0.01 s on 8084). The slowdown is invisible
in results, so the contract here is the query text. Influx is not involved.
"""
import unittest
from unittest import mock

from aot.utils import influx as I


class _Capture(object):
    queries = []

    def __init__(self, **kw):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def query_api(self):
        return self

    def query(self, q):
        _Capture.queries.append(q)
        return []


class TestNoContains(unittest.TestCase):
    PARAMS = ('http://x', 't', 'aot_db', 2)

    def setUp(self):
        _Capture.queries = []

    def _run(self, fn, *args):
        with mock.patch.object(I, '_influx_connection_params', return_value=self.PARAMS), \
                mock.patch.object(I, 'InfluxDBClient', _Capture):
            fn(*args)
        self.assertTrue(_Capture.queries)
        return _Capture.queries

    def test_last_values_bulk(self):
        (q,) = self._run(I.query_last_values_bulk_status,
                         [('C', 'dev-a', 0, None), ('%', 'dev-b', 1, None), ('C', 'dev-b', 2, None)], 3600)
        self.assertNotIn('contains(', q)
        self.assertIn('r["_measurement"] == "%" or r["_measurement"] == "C"', q)
        self.assertIn('r["device_id"] == "dev-a" or r["device_id"] == "dev-b"', q)

    def test_twin_many(self):
        for q in self._run(I.read_twin_many, 'env_twin_field', ['d1', 'd2'], [4, 5], 0, 100):
            self.assertNotIn('contains(', q)
            self.assertIn('r["device_id"] == "d1" or r["device_id"] == "d2"', q)
            self.assertIn('r["channel"] == "4" or r["channel"] == "5"', q)

    def test_helper_escapes_and_empty(self):
        self.assertEqual(I._flux_any_eq('device_id', ['a"b']), 'r["device_id"] == "a\\"b"')
        self.assertEqual(I._flux_any_eq('device_id', []), 'false')



class _Row(object):
    def __init__(self, ts, val, **tags):
        import datetime
        self.values = dict(tags, _time=datetime.datetime.fromtimestamp(ts, datetime.timezone.utc),
                           _value=val, _measurement='s', device_id='d', channel='0',
                           measure='duration_time')


class _Table(object):
    def __init__(self, *rows):
        self.records = list(rows)


class TestNewestWinsAcrossSeries(unittest.TestCase):
    """One key can span several series (extra tags such as source_type). The `==`
    plan returns them in a different table order than `contains()` did (seen on
    8084), so the newest point must win, not the last table."""

    def _run(self, tables):
        class _C(_Capture):
            def query(self, q):
                return tables
        with mock.patch.object(I, '_influx_connection_params', return_value=('u', 't', 'b', 2)), \
                mock.patch.object(I, 'InfluxDBClient', _C):
            vals, ok = I.query_last_values_bulk_status([('s', 'd', 0, 'duration_time')], 3600)
        self.assertTrue(ok)
        return vals[('s', 'd', '0', 'duration_time')]

    def test_either_table_order(self):
        new = _Table(_Row(200, 4.5, source_type='env_coordinator'))
        old = _Table(_Row(100, 31.5, source_type='automation'))
        self.assertEqual(self._run([new, old]), [200.0, 4.5])
        self.assertEqual(self._run([old, new]), [200.0, 4.5])

if __name__ == '__main__':
    unittest.main()
