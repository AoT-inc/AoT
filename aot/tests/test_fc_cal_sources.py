# coding=utf-8
"""예보 현장 보정 D4 — 관측 채널 해석: 위치(기상원 지정·상속)가 정하고, 출처 표시로 거르지 않는다.

진짜 sqlite 모델. 미러 센서(범용 MQTT 드라이버)·가상 표시 센서도 쓰고, 입력 모듈이 스스로 관측이 아니라고 밝힌
것(`data_origin: model`)만 뺀다. 사용자가 트윈 설정에서 직접 고른 기온·비 채널은 상속을 덮어쓴다.
"""
import unittest
from unittest import mock

from flask import Flask

from aot.aot_flask.extensions import db
from aot.databases.models import DeviceMeasurements, GeoMap, GeoShape, Input, Misc
from aot.utils import twin_config as TC
from aot.databases.models import GeoBinding, GeoFacility
from aot.utils.fc_cal import sources as S
from aot.utils.fc_cal.sources import InfluxSources

CH = (('temperature', 'C', '기온'), ('humidity', 'percent', '습도'), ('radiation', 'W_m2', '일사'),
      ('speed', 'm_s', '풍속'), ('precipitation', 'mm_h', '강우'), ('temperature', 'C', '지온'))


class SourcesTest(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.config.update(SQLALCHEMY_DATABASE_URI='sqlite://', SQLALCHEMY_TRACK_MODIFICATIONS=False)
        db.init_app(self.app)
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        db.session.add(Misc())
        GeoMap(unique_id='m1', name='지도', category='design').save()
        GeoShape(unique_id='site-1', geo_id='m1', type='site',
                 feature={'type': 'Feature', 'geometry': {'type': 'Polygon', 'coordinates': [[
                     [126.88, 35.86], [126.88, 35.87], [126.89, 35.87], [126.89, 35.86], [126.88, 35.86]]]},
                     'properties': {'name': 'A'}}).save()
        for dev, drv in (('wx-mirror', 'MQTT_PAHO_JSON'), ('wx-model', 'OPEN_METEO_WEATHER'),
                         ('wx-virtual', 'SIMULATED_STATION')):
            db.session.add(Input(unique_id=dev, device=drv, name=dev))
            for i, (m, u, n) in enumerate(CH):
                db.session.add(DeviceMeasurements(device_id=dev, channel=i, measurement=m, unit=u, name=n))
        db.session.commit()
        self.devs = ['wx-model', 'wx-mirror']
        self.kind = 'bound'
        self.inside = []                    # devices `device_ids_in_area` finds in the site
        for target, fn in (('aot.space.device_membership.weather_device_ids',
                            lambda sid: (self.devs, self.kind)),
                           ('aot.space.device_membership.bound_weather_device_ids',
                            lambda sid: list(self.devs) if self.kind == 'bound' else []),
                           ('aot.space.device_membership.device_ids_in_area', lambda sid, **kw: set(self.inside)),
                           ('aot.utils.inputs.service_input_drivers',
                            lambda: frozenset({'OPENWEATHERMAP_CALL_WEATHER', 'SOME_SERVICE'})),
                           ('aot.utils.inputs.model_input_drivers', lambda: frozenset({'OPEN_METEO_WEATHER'})),
                           ('aot.utils.inputs.forecast_time_input_drivers', lambda: frozenset()),
                           ('aot.utils.inputs.input_driver_of',
                            lambda d: getattr(Input.query.filter_by(unique_id=d).first(), 'device', None))):
            p = mock.patch(target, side_effect=fn)
            p.start()
            self.addCleanup(p.stop)

    def add_device(self, dev, driver, channels=CH, **kw):
        db.session.add(Input(unique_id=dev, device=driver, name=dev, **kw))
        for i, (m, u, n) in enumerate(channels):
            db.session.add(DeviceMeasurements(device_id=dev, channel=i, measurement=m, unit=u, name=n))
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def test_mirror_station_is_used_and_model_input_is_skipped(self):
        specs, src = InfluxSources()._observation_specs('site-1')
        self.assertEqual(src, 'bound')
        self.assertEqual(set(specs), {'T', 'RH', 'SOL', 'WS', 'RAIN'})
        self.assertTrue(all(s['device_id'] == 'wx-mirror' for s in specs.values()))     # 모델 입력은 건너뛴다
        self.assertEqual(specs['T']['channel'], 0)                                       # 지온(채널 5)이 아니다
        self.assertEqual((specs['RAIN']['unit'], specs['RAIN']['driver']), ('mm_h', 'MQTT_PAHO_JSON'))

    def test_no_provenance_filtering_virtual_station_is_used(self):
        self.devs = ['wx-virtual']
        specs, _ = InfluxSources()._observation_specs('site-1')
        self.assertEqual(specs['T']['device_id'], 'wx-virtual')

    def test_twin_config_choice_overrides_inheritance(self):
        db.session.add(Input(unique_id='my-t', device='MQTT_PAHO_JSON', name='내 기온'))
        db.session.add(DeviceMeasurements(device_id='my-t', channel=3, measurement='temperature', unit='C',
                                          name='기온'))
        db.session.commit()
        TC.save('site', 'site-1', True,
                {'inputs': {'t_air': {'unique_id': 'my-t', 'unit': 'C', 'channel': 3, 'provenance': 'virtual'}}},
                set_enabled=True)
        specs, _ = InfluxSources()._observation_specs('site-1')
        self.assertEqual((specs['T']['device_id'], specs['T']['channel']), ('my-t', 3))
        self.assertEqual(specs['RH']['device_id'], 'wx-mirror')                          # 나머지는 상속 그대로

    def test_override_pointing_at_a_model_input_is_ignored(self):
        TC.save('site', 'site-1', True,
                {'inputs': {'t_air': {'unique_id': 'wx-model', 'unit': 'C', 'channel': 0, 'provenance': 'measured'}}},
                set_enabled=True)
        specs, _ = InfluxSources()._observation_specs('site-1')
        self.assertEqual(specs['T']['device_id'], 'wx-mirror')

    def test_no_weather_station_means_no_specs(self):
        self.devs = []
        specs, _ = InfluxSources()._observation_specs('site-1')
        self.assertEqual(specs, {})

    # ── ground truth = installed on-site sensors ──────────────────────────

    def test_not_installed_set_is_pinned(self):
        self.assertEqual(S.NOT_INSTALLED_DRIVERS, {
            'KMA_weather_stn', 'KMA_forecast', 'SATELLITE_ANALYSIS', 'KMA_weather_500', 'OPENWEATHERMAP_CALL_WEATHER',
            'OPENWEATHERMAP_CALL_ONECALL', 'OPEN_METEO_FORECAST', 'OPEN_METEO_HOURLY_FORECAST',
            'OPEN_METEO_DAILY_FORECAST', 'NASA_POWER_DAILY'})

    def test_service_public_station_and_satellite_are_not_ground_truth(self):
        for drv in ('SOME_SERVICE', 'KMA_weather_stn', 'SATELLITE_ANALYSIS', 'KMA_forecast'):
            self.add_device('d-' + drv, drv)
            self.devs = ['d-' + drv]
            self.assertEqual(InfluxSources()._observation_specs('site-1'), ({}, 'none'), drv)

    def test_user_owned_vendor_stations_qualify(self):
        for drv in ('ecowitt_weather', 'sensecap_weather', 'REMOTE_AOT'):
            self.add_device('d-' + drv, drv)
            self.devs = ['d-' + drv]
            specs, _ = InfluxSources()._observation_specs('site-1')
            self.assertEqual(specs['T']['device_id'], 'd-' + drv)

    def test_bound_service_falls_back_to_the_inferred_sensor(self):
        self.add_device('wx-svc', 'SOME_SERVICE')
        self.devs, self.inside = ['wx-svc'], ['wx-svc', 'wx-mirror']
        specs, src = InfluxSources()._observation_specs('site-1')
        self.assertEqual(src, 'inferred')
        self.assertEqual(set(specs), {'T', 'RH', 'SOL', 'WS', 'RAIN'})
        self.assertTrue(all(s['device_id'] == 'wx-mirror' for s in specs.values()))

    def test_choice_is_per_variable(self):
        self.add_device('wx-nowind', 'MQTT_PAHO_JSON', CH[:3])
        self.devs, self.inside = ['wx-nowind'], ['wx-mirror']
        specs, src = InfluxSources()._observation_specs('site-1')
        self.assertEqual(src, 'bound')
        self.assertEqual({k: s['device_id'] for k, s in specs.items()},
                         {'T': 'wx-nowind', 'RH': 'wx-nowind', 'SOL': 'wx-nowind', 'WS': 'wx-mirror', 'RAIN': 'wx-mirror'})

    def test_bound_order_wins(self):
        self.add_device('a-second', 'MQTT_PAHO_JSON')
        self.devs = ['wx-mirror', 'a-second']
        specs, _ = InfluxSources()._observation_specs('site-1')
        self.assertEqual(specs['T']['device_id'], 'wx-mirror')

    def _bind(self, dev, kind, spatial_id, role):
        db.session.add(GeoBinding(device_id=dev, device_kind='input', spatial_kind=kind, spatial_id=spatial_id,
                                  role=role))
        db.session.commit()

    def _facility(self):
        GeoShape(unique_id='fac-shape', geo_id='m1', type='facility',
                 feature={'type': 'Feature', 'geometry': {'type': 'Polygon', 'coordinates': [[
                     [126.882, 35.862], [126.882, 35.864], [126.884, 35.864], [126.884, 35.862], [126.882, 35.862]]]},
                     'properties': {}}).save()
        db.session.add(GeoFacility(unique_id='fac-1', shape_uuid='fac-shape', geo_id='m1', name='house'))
        db.session.commit()

    def _marker(self, dev, lon, lat):
        GeoShape(unique_id='mk-' + dev, geo_id='m1', type='marker',
                 feature={'type': 'Feature', 'geometry': {'type': 'Point', 'coordinates': [lon, lat]},
                          'properties': {}}).save()
        self._bind(dev, 'shape', 'mk-' + dev, 'marker')

    def test_inferred_device_bound_as_a_facility_fitting_is_excluded(self):
        self._facility()
        self._bind('wx-mirror', 'fitting', 'fac-1:s1', 'sensor')
        self.devs, self.kind = ['wx-mirror'], 'inferred'
        self.assertEqual(InfluxSources()._observation_specs('site-1')[0], {})

    def test_inferred_device_placed_inside_a_facility_is_excluded(self):
        self._facility()
        self._marker('wx-mirror', 126.883, 35.863)
        self.devs, self.kind = ['wx-mirror'], 'inferred'
        self.assertEqual(InfluxSources()._observation_specs('site-1')[0], {})

    def test_inferred_device_placed_outside_the_facility_is_used(self):
        self._facility()
        self._marker('wx-mirror', 126.887, 35.868)
        self.devs, self.kind = ['wx-mirror'], 'inferred'
        specs, src = InfluxSources()._observation_specs('site-1')
        self.assertEqual((specs['T']['device_id'], src), ('wx-mirror', 'inferred'))

    def test_bound_station_is_trusted_even_inside_a_facility(self):
        self._facility()
        self._marker('wx-mirror', 126.883, 35.863)
        specs, _ = InfluxSources()._observation_specs('site-1')
        self.assertEqual(specs['T']['device_id'], 'wx-mirror')

    def test_indoor_override_is_ignored(self):
        self._facility()
        self.add_device('in-t', 'MQTT_PAHO_JSON', CH[:1])
        self._marker('in-t', 126.883, 35.863)
        TC.save('site', 'site-1', True,
                {'inputs': {'t_air': {'unique_id': 'in-t', 'unit': 'C', 'channel': 0, 'provenance': 'measured'}}},
                set_enabled=True)
        specs, _ = InfluxSources()._observation_specs('site-1')
        self.assertEqual(specs['T']['device_id'], 'wx-mirror')

    def test_service_override_is_ignored(self):
        self.add_device('svc-t', 'SOME_SERVICE', CH[:1])
        TC.save('site', 'site-1', True,
                {'inputs': {'t_air': {'unique_id': 'svc-t', 'unit': 'C', 'channel': 0, 'provenance': 'measured'}}},
                set_enabled=True)
        specs, _ = InfluxSources()._observation_specs('site-1')
        self.assertEqual(specs['T']['device_id'], 'wx-mirror')

    def test_control_and_map_station_lists_are_unchanged(self):
        """The filter lives in fc_cal only: the station picker for control / map / AI still sees the same devices."""
        from aot.space import weather_source as WS
        self.add_device('wx-svc', 'SOME_SERVICE')
        self.add_device('wx-stn', 'KMA_weather_stn')
        self.add_device('wx-sat', 'SATELLITE_ANALYSIS')
        self.devs = ['wx-svc', 'wx-stn', 'wx-sat', 'wx-mirror']
        self.assertEqual([s['device_id'] for s in WS.site_sources('site-1', 'control')],
                         ['wx-stn', 'wx-sat', 'wx-mirror'])
        self.assertEqual([(s['device_id'], s['origin']) for s in WS.site_sources('site-1', 'display')],
                         [('wx-stn', 'observed'), ('wx-sat', 'observed'), ('wx-mirror', 'observed'),
                          ('wx-svc', 'service')])


H = 3600.0


class HourValidity(unittest.TestCase):
    def ok(self, key, values, counts=None, period=None):
        means = {(i + 1) * H: v for i, v in enumerate(values)}
        c = None if counts is None else {(i + 1) * H: n for i, n in enumerate(counts)}
        return sorted(int(t / H) for t in S.valid_hours(key, means, c, period))

    def test_physical_range(self):
        self.assertEqual(self.ok('T', [20.0, -999.0, 85.0, 21.0]), [1, 4])
        self.assertEqual(self.ok('RH', [50.0, 140.0, -1.0, 100.0, 104.0, 106.0]), [1, 4, 5])
        self.assertEqual(self.ok('WS', [1.0, -3.0, 200.0]), [1])
        self.assertEqual(self.ok('SOL', [500.0, 3000.0]), [1])
        self.assertEqual(self.ok('RAIN', [0.0, -1.0, 999.0]), [1])

    def test_flatline_temperature(self):
        self.assertEqual(self.ok('T', [10.0] + [20.0] * 6 + [11.0]), [1, 8])
        self.assertEqual(self.ok('T', [20.0] * 5), [1, 2, 3, 4, 5])

    def test_flatline_needs_consecutive_hours(self):
        means = {t * H: 20.0 for t in (1, 2, 3, 7, 8, 9)}
        self.assertEqual(len(S.valid_hours('T', means)), 6)

    def test_flatline_humidity_only_below_saturation(self):
        self.assertEqual(self.ok('RH', [100.0] * 12), list(range(1, 13)))
        self.assertEqual(self.ok('RH', [99.0] * 8), list(range(1, 9)))
        self.assertEqual(self.ok('RH', [63.0] * 8), [])

    def test_no_flatline_rule_for_rain_sun_wind(self):
        for key in ('RAIN', 'SOL', 'WS'):
            self.assertEqual(self.ok(key, [0.0] * 12), list(range(1, 13)))

    def test_sparse_hour(self):
        self.assertEqual(self.ok('T', [20.0, 21.0, 22.0, 23.0], [60, 60, 2, 60], 60), [1, 2, 4])
        self.assertEqual(self.ok('T', [20.0, 21.0], [60], 60), [1])

    def test_slow_and_push_devices_are_not_asked_for_more_than_they_deliver(self):
        self.assertEqual(self.ok('T', [20.0, 21.0, 22.0], [1, 1, 1], 3600), [1, 2, 3])
        self.assertEqual(self.ok('T', [20.0, 21.0, 22.0], [2, 2, 2], 15), [1, 2, 3])      # push device, default period
        self.assertEqual(self.ok('T', [20.0, 21.0, 22.0], [2, 2, 1], 1800), [1, 2, 3])

    def test_one_lost_uplink_keeps_the_hour(self):
        self.assertEqual(self.ok('T', [20.0, 21.0, 22.0, 23.0, 24.0], [3, 3, 3, 2, 1], 1200), [1, 2, 3, 4])


class ObsHourly(unittest.TestCase):
    def _io(self, series):
        io = InfluxSources()
        p = mock.patch.object(io, '_obs_series', side_effect=lambda spec, t0, t1, fn: series.get(fn))
        p.start()
        self.addCleanup(p.stop)
        q = mock.patch('aot.utils.measurement_freshness.freshness_by_device', return_value={'d': (60.0, None)})
        q.start()
        self.addCleanup(q.stop)
        return io

    def test_rejected_hours_are_dropped_for_every_aggregate(self):
        means = {H: 20.0, 2 * H: 21.0, 3 * H: 22.0}
        io = self._io({'mean': means, 'count': {H: 60.0, 2 * H: 1.0, 3 * H: 60.0},
                       'max': {H: 24.0, 2 * H: 25.0, 3 * H: 999.0}})
        spec = {'key': 'T', 'device_id': 'd'}
        self.assertEqual(io.obs_hourly(spec, 0, 4 * H), {H: 20.0, 3 * H: 22.0})
        self.assertEqual(io.obs_hourly(spec, 0, 4 * H, 'max'), {H: 24.0})

    def test_condensing_humidity_is_clamped(self):
        io = self._io({'mean': {H: 103.0, 2 * H: 80.0, 3 * H: 110.0}})
        self.assertEqual(io.obs_hourly({'key': 'RH', 'device_id': 'd'}, 0, 4 * H), {H: 100.0, 2 * H: 80.0})

    def test_responding(self):
        io = InfluxSources()
        spec = {'key': 'T', 'device_id': 'd', 'unit': 'C', 'channel': 0}
        rec = mock.Mock(records=[object()])
        with mock.patch('aot.utils.measurement_freshness.freshness_by_device', return_value={'d': (60.0, None)}):
            for tables, want in (([rec], True), ([], False), (None, True)):
                with mock.patch('aot.utils.influx.query_flux', return_value=tables):
                    self.assertIs(io.obs_responding(spec, 1000000.0), want)


if __name__ == '__main__':
    unittest.main()
