# coding=utf-8
"""`aot/twin/models/facility_greybox.py` — 시설 트윈 부품의 순수 보조 함수.

장치 상태 눈금 바꾸기(`apply_scale`)가 틀리면 트윈이 창을 반쯤 열린 것으로 보고, 위험 판정(`facility_risks`)이
틀리면 결로·고온 확률이 지도에 잘못 뜬다.
"""
from types import SimpleNamespace

import pytest

from aot.twin.models import facility_greybox as G


class TestApplyScale:
    def test_without_scale_values_are_untouched(self):
        ref = SimpleNamespace(scale=None)
        vals = (0.0, 512.0, -3.0)
        out = G.apply_scale(ref, vals)
        assert out == [0.0, 512.0, -3.0] and isinstance(out, list)

    def test_maps_range_to_percent_and_clips(self):
        ref = SimpleNamespace(scale=(0.0, 1023.0))
        assert G.apply_scale(ref, [0.0, 511.5, 1023.0, -10.0, 2000.0]) == \
            [0.0, 50.0, 100.0, 0.0, 100.0]

    def test_inverted_range_maps_inverted(self):
        ref = SimpleNamespace(scale=(100.0, 0.0))     # 100 = 닫힘, 0 = 열림 인 장치
        assert G.apply_scale(ref, [100.0, 25.0, 0.0]) == [0.0, 75.0, 100.0]

    def test_empty(self):
        assert G.apply_scale(SimpleNamespace(scale=(0, 1)), []) == []


def _target(**options):
    return SimpleNamespace(options=options)


class TestFacilityRisks:
    def test_default_thresholds_are_strict_inequalities(self):
        traj = [{'T': 32.0, 'RH': 50.0}, {'T': 32.1, 'RH': 50.0},
                {'T': 5.0, 'RH': 50.0}, {'T': 4.9, 'RH': 50.0}]
        r = G.facility_risks(traj, _target())
        assert r['heat'] == [0.0, 1.0, 0.0, 0.0]
        assert r['frost'] == [0.0, 0.0, 0.0, 1.0]

    def test_custom_thresholds_from_options(self):
        traj = [{'T': 28.0, 'RH': 85.0}]
        r = G.facility_risks(traj, _target(T_high='27', T_low=29, RH_high=80))
        assert r == {'heat': [1.0], 'frost': [1.0], 'humid': [1.0], 'condensation': [0.0]}

    def test_humid_threshold(self):
        r = G.facility_risks([{'T': 20.0, 'RH': 90.0}, {'T': 20.0, 'RH': 90.5}], _target())
        assert r['humid'] == [0.0, 1.0]

    def test_condensation_when_dew_point_within_one_degree(self):
        # 20 °C 에서 RH 95 % 이슬점 ≈ 19.2 °C(간격 0.8) → 결로, RH 90 % ≈ 18.3 °C(간격 1.7) → 아님
        r = G.facility_risks([{'T': 20.0, 'RH': 95.0}, {'T': 20.0, 'RH': 90.0}], _target())
        assert r['condensation'] == [1.0, 0.0]

    def test_saturated_air_is_condensation(self):
        r = G.facility_risks([{'T': 12.0, 'RH': 100.0}], _target())
        assert r['condensation'] == [1.0]

    def test_zero_humidity_does_not_crash(self):
        r = G.facility_risks([{'T': 20.0, 'RH': 0.0}], _target())
        assert r['condensation'] == [0.0]

    def test_empty_trajectory(self):
        r = G.facility_risks([], _target())
        assert r == {'heat': [], 'frost': [], 'humid': [], 'condensation': []}

    def test_outputs_are_aligned_with_trajectory(self):
        traj = [{'T': 15.0 + i, 'RH': 60.0} for i in range(10)]
        r = G.facility_risks(traj, _target())
        assert all(len(v) == 10 for v in r.values())
        assert all(x in (0.0, 1.0) for v in r.values() for x in v)


class TestEffectDevices:
    @pytest.mark.parametrize('eff', [None, [], {}, {'devices': []}, 'x'])
    def test_nothing_configured(self, eff):
        assert G._effect_devices(eff) == []

    def test_only_complete_entries_become_devices(self):
        eff = {'devices': [
            {'id': 7, 'kind': 'vent', 'ratings': {'area_m2': 3}, 'vent_form': 'roof'},
            {'id': 'x'},                     # 역할 없음
            {'kind': 'heat'},                # id 없음
            'junk',
            {'id': 'h1', 'kind': 'heat'},
        ]}
        devs = G._effect_devices(eff)
        assert len(devs) == 2
        first = devs[0]
        assert (first.actuator_id, first.kind, dict(first.ratings), first.vent_form) == \
            ('7', 'vent', {'area_m2': 3}, 'roof')
        assert devs[1].actuator_id == 'h1' and dict(devs[1].ratings) == {}


class TestGreyParams:
    def test_defaults_without_options(self):
        from aot.functions.utils.env_control.greybox.params import GreyboxParams
        assert G._grey_params({}).to_dict() == GreyboxParams().to_dict()
        assert G._grey_params({'greybox': {}}).to_dict() == GreyboxParams().to_dict()
        assert G._grey_params({'greybox': 'bad'}).to_dict() == GreyboxParams().to_dict()

    def test_volume_override_is_applied(self):
        p = G._grey_params({'greybox': {'volume_m3': 1234.0}})
        assert p.volume_m3 == 1234.0
