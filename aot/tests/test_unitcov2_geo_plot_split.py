# coding=utf-8
"""`aot/aot_flask/geo/plot_split.py` — 구역을 띠(구획 제안)로 나누는 순수 기하.

기준 대지는 35.8N 127.1E 의 100 m × 60 m 직사각형(독립 계산 면적 6000 m²)이다. 조각 면적·개수는 직접 계산한 값과 맞춘다
(모듈은 평균 위도 등장방형 근사 → 허용 오차 1~2 %). 저장하지 않는 제안이므로 DB 가 필요 없다.
"""
import math

import pytest
from shapely.geometry import Polygon

from aot.aot_flask.geo import plot_split as PS

LAT0, LNG0 = 35.8, 127.1


def _deg_lat_m(lat):
    p = math.radians(lat)
    return 111132.92 - 559.82 * math.cos(2 * p) + 1.175 * math.cos(4 * p)


def _deg_lng_m(lat):
    p = math.radians(lat)
    return 111412.84 * math.cos(p) - 93.5 * math.cos(3 * p) + 0.118 * math.cos(5 * p)


def _rect(w_m, h_m, rot_deg=0.0, lat=LAT0, lng=LNG0):
    c, s = math.cos(math.radians(rot_deg)), math.sin(math.radians(rot_deg))
    out = []
    for x, y in [(0, 0), (w_m, 0), (w_m, h_m), (0, h_m), (0, 0)]:
        out.append([lng + (x * c - y * s) / _deg_lng_m(lat), lat + (x * s + y * c) / _deg_lat_m(lat)])
    return {'type': 'Polygon', 'coordinates': [out]}


FIELD = _rect(100, 60)          # 6000 m²
FIELD_AREA = 6000.0


def _ok(*a, **k):
    strips, info = PS.split_shape(*a, **k)
    assert strips is not None, info
    return strips, info


def _err(*a, **k):
    strips, msg = PS.split_shape(*a, **k)
    assert strips is None and isinstance(msg, str)
    return msg


class TestValidation:
    def test_no_polygon(self):
        assert _err({}, parts=2) == 'no polygon to split'
        assert _err(None, parts=2) == 'no polygon to split'

    def test_nothing_asked(self):
        assert 'give parts' in _err(FIELD)

    @pytest.mark.parametrize('kw,fragment', [
        ({'widths_cm': 'abc'}, 'list of numbers'),
        ({'widths_cm': [1, 'x']}, 'list of numbers'),
        ({'widths_cm': []}, 'at least 1 piece'),
        ({'widths_cm': [100, 0]}, 'greater than 0'),
        ({'parts': 'x'}, 'whole number'),
        ({'parts': 0}, '1 or more'),
        ({'parts': 2, 'edge_margin_m': 'x'}, 'edge_margin_m must be a number'),
        ({'parts': 2, 'edge_margin_m': -1}, 'cannot be negative'),
        ({'parts': 2, 'gap_cm': 'x'}, 'gap_cm must be a number'),
        ({'parts': 2, 'gap_cm': -5}, 'gap_cm cannot be negative'),
        ({'area_m2': 'x'}, 'area_m2 must be a number'),
        ({'area_m2': 0}, 'greater than 0'),
        ({'parts': 2, 'equal_area': True, 'area_m2': 100}, 'cannot be combined'),
        ({'parts': 2, 'equal_area': True, 'strip_width_cm': 100}, 'size pieces by area'),
        ({'area_m2': 100, 'widths_cm': [100]}, 'size pieces by area'),
        ({'equal_area': True}, 'needs parts'),
        ({'parts': 1, 'gap_cm': 50}, 'nothing to separate'),
        ({'parts': 2, 'orientation': 'diagonal'}, "orientation must be 'long' or 'short'"),
        ({'parts': 2, 'angle_deg': 'x'}, 'angle_deg must be a number'),
        ({'parts': 2, 'angle_deg': 180}, 'less than 180'),
        ({'parts': 2, 'angle_deg': -1}, 'less than 180'),
        ({'strip_width_cm': 'x'}, 'strip_width_cm must be a number'),
        ({'strip_width_cm': 0}, 'greater than 0'),
        ({'strip_width_cm': 'x', 'parts': 3}, 'strip_width_cm must be a number'),
        ({'strip_width_cm': -1, 'parts': 3}, 'greater than 0'),
    ])
    def test_rejects_with_a_reason(self, kw, fragment):
        assert fragment in _err(FIELD, **kw)

    def test_unprojectable_shape(self):
        assert _err({'type': 'Polygon', 'coordinates': [[]]}, parts=2) in (
            'no polygon to split', 'could not project the shape')


class TestWidthModes:
    def test_four_equal_parts_each_quarter_of_the_field(self):
        strips, info = _ok(FIELD, parts=4)
        assert [s['index'] for s in strips] == [1, 2, 3, 4]
        for s in strips:
            assert s['area_m2'] == pytest.approx(FIELD_AREA / 4, rel=0.02)
        assert sum(s['area_m2'] for s in strips) == pytest.approx(info['covered_area_m2'], abs=0.5)
        assert info['mode'] == 'width' and info['count'] == 4 and info['orientation'] == 'short'
        assert info['source_area_m2'] == pytest.approx(FIELD_AREA, rel=0.01)
        assert info['strip_widths_m'] == pytest.approx([25.0] * 4, rel=0.01)

    def test_parts_one_is_the_whole_field(self):
        strips, info = _ok(FIELD, parts=1)
        assert len(strips) == 1 and strips[0]['area_m2'] == pytest.approx(FIELD_AREA, rel=0.01)
        assert info['aspect_ratio'] is None

    def test_parts_given_as_text_number(self):
        assert len(_ok(FIELD, parts='3')[0]) == 3

    def test_margin_shrinks_the_pieces_to_the_inner_shape(self):
        strips, info = _ok(FIELD, parts=1, edge_margin_m=10)
        assert strips[0]['area_m2'] == pytest.approx(80 * 40, rel=0.02)
        assert info['edge_margin_m'] == 10.0

    def test_margin_that_eats_the_shape_is_refused(self):
        assert 'leaves nothing' in _err(FIELD, parts=2, edge_margin_m=40)

    def test_strip_width_makes_floor_of_across_over_width_strips_with_even_margins(self):
        strips, info = _ok(FIELD, strip_width_cm=160)
        # 긴 변(100 m)을 따라 놓이고 짧은 축 60 m 를 1.6 m 씩: floor(60/1.6)=37, 남는 0.8 m 는 양쪽 0.4 m
        assert info['count'] == 37 and info['orientation'] == 'long'
        for s in strips:
            assert s['length_m'] == pytest.approx(100.0, abs=1.2)
            assert s['area_m2'] == pytest.approx(160.0, rel=0.03)

    def test_strip_wider_than_the_field_is_refused(self):
        assert 'less than one' in _err(FIELD, strip_width_cm=7000)

    def test_exact_count_and_width_leave_margin_both_sides(self):
        strips, info = _ok(FIELD, parts=5, strip_width_cm=160)
        assert len(strips) == 5 and info['strip_widths_m'] == [1.6] * 5
        assert 'exactly 160 cm' in info['note']
        assert info['unused_area_m2'] == pytest.approx(FIELD_AREA - 5 * 160, rel=0.02)

    def test_exact_count_that_does_not_fit_is_refused(self):
        assert 'need' in _err(FIELD, parts=50, strip_width_cm=160)

    def test_per_piece_widths(self):
        strips, info = _ok(FIELD, widths_cm=[1000, 2000, 3000])
        # 조각은 긴 변(100 m)을 따라 쌓이므로 폭 10·20·30 m × 60 m
        assert [s['area_m2'] for s in strips] == pytest.approx([600, 1200, 1800], rel=0.02)
        assert info['widths_clamped_from_cm'] is None and 'custom widths' in info['note']

    def test_last_piece_is_shortened_to_what_fits_and_says_so(self):
        strips, info = _ok(FIELD, widths_cm=[6000, 7000])        # 60 + 70 m 는 100 m 에 안 들어간다 → 마지막은 40 m
        assert len(strips) == 2 and strips[1]['area_m2'] == pytest.approx(40 * 60, rel=0.03)
        assert info['widths_clamped_from_cm'] == 7000 and 'did not fit' in info['note']

    def test_widths_that_overflow_before_the_last_piece_are_refused(self):
        assert 'add up to' in _err(FIELD, widths_cm=[11000, 100])

    def test_too_many_pieces_is_refused_not_truncated(self):
        assert 'more than this tool will propose' in _err(FIELD, strip_width_cm=10)
        assert 'more than this tool will propose' in _err(FIELD, parts=201)

    def test_gap_is_left_between_pieces_and_accounted_for(self):
        strips, info = _ok(FIELD, parts=3, gap_cm=200)
        assert len(strips) == 3
        assert info['gap_area_m2'] == pytest.approx(2 * 2.0 * 60, rel=0.05)      # 통로 2개 × 2 m × 60 m
        total = sum(s['area_m2'] for s in strips) + info['gap_area_m2'] + info['unused_area_m2']
        assert total == pytest.approx(info['source_area_m2'], rel=0.01)
        assert 'gap is left' in info['note']

    def test_gap_too_wide_for_the_pieces(self):
        assert 'leaves no room' in _err(FIELD, parts=3, gap_cm=40000)

    def test_pieces_shorter_than_minimum_bed_length_are_dropped_then_nothing_usable(self):
        assert 'nothing usable' in _err(FIELD, parts=3, min_bed_length_m=1000)

    def test_custom_angle_overrides_orientation(self):
        strips, info = _ok(FIELD, parts=3, angle_deg=90, orientation='long')
        assert info['orientation'] == 'custom' and info['orientation_deg'] == 90.0
        assert 'custom 90 deg' in info['note']

    def test_tilted_field_is_split_along_its_own_axes(self):
        strips, info = _ok(_rect(100, 60, rot_deg=25.0), parts=4)
        for s in strips:
            assert s['area_m2'] == pytest.approx(1500.0, rel=0.03)

    def test_long_narrow_pieces_trigger_aspect_warning_with_matching_advice(self):
        long_field = _rect(400, 20)
        _, info_long = _ok(long_field, parts=2, orientation='long')
        assert info_long['aspect_ratio'] > PS._ASPECT_RATIO_WARNING and "orientation='short'" in info_long['note']
        _, info_short = _ok(long_field, parts=2, orientation='short', angle_deg=None)
        assert info_short['aspect_ratio'] is not None

    def test_custom_angle_with_narrow_pieces_notes_ratio(self):
        # 400×20 m 를 동서(0°)로 2등분: 조각 400 m × 10 m → 40:1
        _, info = _ok(_rect(400, 20), parts=2, angle_deg=0)
        assert info['aspect_ratio'] == pytest.approx(40.0, rel=0.05) and 'at this angle' in info['note']

    def test_accepts_a_row_with_feature(self):
        from types import SimpleNamespace
        row = SimpleNamespace(feature={'geometry': FIELD}, facility_uuid=None, bay_id=None)
        assert len(_ok(row, parts=2)[0]) == 2

    def test_deterministic(self):
        assert PS.split_shape(FIELD, parts=3, gap_cm=100) == PS.split_shape(FIELD, parts=3, gap_cm=100)


class TestAreaModes:
    def test_equal_area_on_a_rectangle_is_equal_width_too(self):
        strips, info = _ok(FIELD, parts=5, equal_area=True)
        assert info['mode'] == 'equal_area' and info['piece_area_m2'] == pytest.approx(1200.0, rel=0.02)
        for s in strips:
            assert s['area_m2'] == pytest.approx(1200.0, rel=0.02)
        assert 'same area' in info['note']

    def test_fixed_area_pieces_leave_leftover_at_far_end(self):
        strips, info = _ok(FIELD, area_m2=1000)
        assert len(strips) == 6 and info['mode'] == 'area_each'      # 6000 / 1000
        assert info['unused_area_m2'] == pytest.approx(0.0, abs=FIELD_AREA * 0.01)

    def test_fixed_area_count_is_floor_of_total_over_piece(self):
        strips, info = _ok(FIELD, area_m2=1900)
        assert len(strips) == 3
        for s in strips:
            assert s['area_m2'] == pytest.approx(1900.0, rel=0.02)
        assert info['unused_area_m2'] == pytest.approx(FIELD_AREA - 3 * 1900, rel=0.05)

    def test_exact_part_count_that_cannot_fit_is_refused(self):
        assert 'only' in _err(FIELD, area_m2=2000, parts=5)
        assert 'only' in _err(FIELD, area_m2=2000, parts=5, gap_cm=100)

    def test_piece_bigger_than_the_shape_is_refused(self):
        assert 'larger than this shape' in _err(FIELD, area_m2=7000)

    def test_equal_area_with_unusable_gap_is_refused(self):
        assert 'leaves no room' in _err(FIELD, parts=4, equal_area=True, gap_cm=40000)

    def test_too_many_area_pieces_is_refused(self):
        assert 'more than this tool will propose' in _err(FIELD, area_m2=10)


class TestCumulativeArea:
    def _l_shape(self):
        # 가로 4 × 세로 2 에서 오른쪽 위 2×1 을 뺀 L 자(면적 6)
        return Polygon([(0, 0), (4, 0), (4, 1), (2, 1), (2, 2), (0, 2)])

    def test_total_and_monotone_cumulative_function(self):
        flat = self._l_shape()
        total, area_at, y_at = PS._cumulative_area(flat, *flat.bounds)
        assert total == pytest.approx(6.0)
        assert area_at(-1) == 0.0 and area_at(5) == pytest.approx(6.0)
        ys = [i / 20.0 for i in range(0, 41)]
        vals = [area_at(y) for y in ys]
        assert vals == sorted(vals)
        assert area_at(1.0) == pytest.approx(4.0)               # 아래 4×1 띠
        assert area_at(1.5) == pytest.approx(5.0)               # + 폭 2 × 0.5

    def test_inverse_recovers_height_for_a_target_area(self):
        flat = self._l_shape()
        _t, area_at, y_at = PS._cumulative_area(flat, *flat.bounds)
        for target in (0.5, 4.0, 4.5, 5.9):
            assert area_at(y_at(target)) == pytest.approx(target, abs=1e-6)

    def test_fallback_for_old_shapely_reads_rings_directly(self, monkeypatch):
        import shapely
        real = shapely.get_coordinates

        def old_shapely(g, **kw):
            if kw:                                   # shapely 내부의 .coords 는 키워드로 부른다 — 그것은 살려 둔다
                return real(g, **kw)
            raise AttributeError('shapely 1.x has no get_coordinates')
        monkeypatch.setattr(shapely, 'get_coordinates', old_shapely)
        donut = Polygon([(0, 0), (4, 0), (4, 4), (0, 4)], [[(1, 1), (3, 1), (3, 3), (1, 3)]])
        total, area_at, _ = PS._cumulative_area(donut, *donut.bounds)
        assert total == pytest.approx(12.0) and area_at(2.0) == pytest.approx(6.0)
        from shapely.geometry import MultiPolygon
        multi = MultiPolygon([Polygon([(0, 0), (1, 0), (1, 1), (0, 1)]), Polygon([(2, 0), (3, 0), (3, 1), (2, 1)])])
        assert PS._cumulative_area(multi, *multi.bounds)[0] == pytest.approx(2.0)


class TestLongestEdgeAngle:
    def test_axis_aligned_and_rotated_rectangles(self):
        wide = Polygon([(0, 0), (10, 0), (10, 4), (0, 4)])
        assert PS._longest_edge_angle(wide) % 180 == pytest.approx(0.0)
        tall = Polygon([(0, 0), (4, 0), (4, 10), (0, 10)])
        assert PS._longest_edge_angle(tall) % 180 == pytest.approx(90.0)
        from shapely import affinity
        tilted = affinity.rotate(wide, 30, origin=(0, 0))
        assert PS._longest_edge_angle(tilted) % 180 == pytest.approx(30.0)

    def test_degenerate_ring_has_no_angle(self):
        class Fake:
            class exterior:
                coords = [(0, 0), (1, 1)]
        assert PS._longest_edge_angle(Fake()) is None
