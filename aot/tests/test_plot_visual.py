# coding=utf-8
"""Plant growth 3D phase 1: what `/api/geo/plots?visual=1` adds per plot."""
import math
import unittest
from types import SimpleNamespace
from unittest import mock

import flask

from aot.aot_flask import routes_geo  # noqa: F401  (import order: registers routes_geo_plot)
from aot.aot_flask import routes_geo_plot
from aot.space import plot_context
from aot.space import plot_visual as pv

LAT = 35.8
_M_LAT = 111320.0
_M_LNG = _M_LAT * math.cos(math.radians(LAT))


def _feature(length_m=40.0, width_m=10.0, angle_deg=30.0):
    a = math.radians(angle_deg)
    ring = []
    for x, y in ((0, 0), (length_m, 0), (length_m, width_m), (0, width_m), (0, 0)):
        rx, ry = x * math.cos(a) - y * math.sin(a), x * math.sin(a) + y * math.cos(a)
        ring.append([127.0 + rx / _M_LNG, LAT + ry / _M_LAT])
    return {'type': 'Feature', 'geometry': {'type': 'Polygon', 'coordinates': [ring]}}


def _row(own=True, kind='vegetation', subject='상추', feature=None):
    return SimpleNamespace(
        unique_id='p1', kind=kind, subject=subject, program_uuid='g1',
        feature=feature or _feature(), facility_uuid=None if own else 'f1',
        bay_id=None, has_own_geometry=lambda: own)


def _program(stages, name='상추', subject='lettuce'):
    return SimpleNamespace(name=name, subject=subject,
                           stage_list=lambda: list(stages))


def _running(index, done, left):
    return {'state': 'running', 'source': 'days', 'index': index,
            'day_in_stage': done, 'days_left': left}


def _item(stage=None, **kw):
    out = {'unique_id': 'p1', 'active': True, 'planned': False}
    if stage is not None:
        out['stage'] = stage
    out.update(kw)
    return out


def _sized(h, w):
    return {'size': {'height_cm': h, 'width_cm': w}}


STAGES = [_sized(10, 12), _sized(60, 40), _sized(100, 50)]


class Fraction(unittest.TestCase):
    def test_days(self):
        self.assertAlmostEqual(pv.stage_fraction(_running(1, 5, 15)), 0.25)

    def test_clamped_both_ways(self):
        self.assertEqual(pv.stage_fraction(_running(1, 40, -10)), 1.0)
        self.assertEqual(pv.stage_fraction(_running(1, -3, 20)), 0.0)

    def test_open_ended_and_uncountable_hold(self):
        self.assertEqual(pv.stage_fraction(_running(3, 5, None)), 1.0)
        self.assertEqual(pv.stage_fraction(_running(3, None, None)), 1.0)
        self.assertEqual(pv.stage_fraction(_running(3, 0, 0)), 1.0)

    def test_gdd(self):
        st = {'source': 'gdd', 'gdd_in_stage': 30.0, 'gdd_left': 90.0}
        self.assertAlmostEqual(pv.stage_fraction(st), 0.25)
        st['gdd_left'] = None
        self.assertEqual(pv.stage_fraction(st), 1.0)


class Size(unittest.TestCase):
    def _h(self, stage, stages=STAGES):
        return pv.size_of(stage, stages, 'bush')['height_m']

    def test_first_stage_starts_at_the_seedling_size(self):
        self.assertAlmostEqual(self._h(_running(1, 0, 20)), pv.FORMS['bush'][2])

    def test_midway_is_smoothstep_between_stage_ends(self):
        self.assertAlmostEqual(self._h(_running(2, 10, 10)), 0.35)
        self.assertAlmostEqual(self._h(_running(2, 5, 15)), 0.1 + 0.5 * 0.15625,
                               places=3)

    def test_held_stage_does_not_overshoot(self):
        self.assertAlmostEqual(self._h(_running(2, 400, 0)), 0.6)

    def test_open_last_stage_holds_its_size(self):
        self.assertAlmostEqual(self._h(_running(3, 1, None)), 1.0)

    def test_past_end_holds_the_last_size(self):
        self.assertAlmostEqual(self._h({'state': 'past_end', 'index': 3}), 1.0)

    def test_not_started_has_no_size(self):
        self.assertIsNone(pv.size_of({'state': 'not_started'}, STAGES, 'bush'))

    def test_stage_without_size_takes_the_nearest_earlier_one(self):
        stages = [_sized(10, 12), {}, {}]
        out = pv.size_of(_running(3, 3, 7), stages, 'bush')
        self.assertAlmostEqual(out['height_m'], 0.1)
        self.assertEqual(out['basis'], 'program')

    def test_stage_before_the_first_sized_one_uses_the_form_curve(self):
        stages = [{}, _sized(60, 40)]
        out = pv.size_of(_running(1, 10, 10), stages, 'bush')
        self.assertEqual(out['basis'], 'form_default')

    def test_width_only_is_not_a_program_height(self):
        stages = [{'size': {'width_cm': 80}}]
        out = pv.size_of(_running(1, 1, None), stages, 'bush')
        self.assertEqual(out['basis'], 'form_default')
        self.assertAlmostEqual(out['width_m'], 0.8)

    def test_no_sizes_reaches_the_archetype_at_the_end(self):
        out = pv.size_of({'state': 'past_end'}, [{}, {}, {}], 'tree')
        self.assertEqual(out['basis'], 'form_default')
        self.assertAlmostEqual(out['height_m'], 3.5)
        self.assertAlmostEqual(out['width_m'], 3.0)

    def test_default_curve_never_shrinks(self):
        stages = [{}] * 5
        hs = [pv.size_of(_running(i, d, 10 - d), stages, 'upright')['height_m']
              for i in range(1, 6) for d in (0, 5, 10)]
        self.assertEqual(hs, sorted(hs))

    def test_garbage_sizes_are_ignored(self):
        for bad in ({'height_cm': 'tall'}, {'height_cm': -3}, {'height_cm': 'nan'}, 7):
            out = pv.size_of(_running(1, 1, 1), [{'size': bad}], 'bush')
            self.assertEqual(out['basis'], 'form_default', bad)


class Form(unittest.TestCase):
    def test_mapping(self):
        cases = {
            '상추': 'rosette', '토마토': 'climbing', '방울토마토': 'climbing',
            'cherry_tomato': 'climbing', '파프리카': 'bush', 'いちご': 'rosette',
            '과채류': 'bush', '엽채류': 'rosette', '검정콩': 'bush', '팥 3구': 'bush',
            '참깨(슈퍼태강)': 'upright', '들깨 2구': 'bush', '무': 'rosette',
            '배': 'tree', '배추': 'rosette', '호박': 'ground_cover',
            'peanut': 'bush', 'pea': 'climbing', 'Sweet Potatoes': 'bush',
        }
        for text, form in cases.items():
            self.assertEqual(pv.form_of(text), form, text)

    def test_unknown_is_bush(self):
        self.assertEqual(pv.form_of('왕대왕', None, 'custom'), 'bush')
        self.assertEqual(pv.form_of(None, ''), 'bush')

    def test_variety_that_is_also_a_crop_name_does_not_beat_the_program(self):
        # '여주' is bitter melon, and also a radish variety in real data.
        self.assertEqual(pv.form_of('여주', '무', 'cucumber'), 'rosette')

    def test_first_text_that_matches_wins(self):
        self.assertEqual(pv.form_of('왕대왕', '무', 'cucumber'), 'rosette')


class Rect(unittest.TestCase):
    def test_long_side_angle(self):
        for angle in (0, 30, 90, 135):
            got = pv.rect_of(_row(feature=_feature(angle_deg=angle)))['angle_deg']
            diff = abs(got - angle) % 180
            self.assertLess(min(diff, 180 - diff), 0.5, angle)
            self.assertTrue(0 <= got < 180)

    def test_center_is_inside(self):
        lng, lat = pv.rect_of(_row(feature=_feature(angle_deg=0)))['center']
        self.assertAlmostEqual((lng - 127.0) * _M_LNG, 20, delta=0.5)
        self.assertAlmostEqual((lat - LAT) * _M_LAT, 5, delta=0.5)


class VisualFor(unittest.TestCase):
    def test_form_default(self):
        out = pv.visual_for(_row(), _item(_running(2, 5, 5)), _program([{}] * 3))
        self.assertEqual((out['basis'], out['form']), ('form_default', 'rosette'))
        self.assertEqual(out['arrangement']['mode'], 'rows')
        self.assertEqual(out['rect']['length_m'], 40.0)

    def test_counts_are_capacity_estimate_at_mature_width(self):
        out = pv.visual_for(_row(), _item(_running(1, 1, 9)), _program([{}] * 3))
        want = plot_context.capacity_estimate(
            {'width_m': out['rect']['width_m'], 'length_m': out['rect']['length_m']},
            row_spacing_cm=30, plant_spacing_cm=30)
        arr = out['arrangement']
        self.assertEqual((arr['rows'], arr['plants_per_row'], arr['total_plants']),
                         (want['rows_possible'], want['plants_per_row'],
                          want['total_plants']))

    def test_spacing_does_not_change_as_the_plant_grows(self):
        prog = _program([{}] * 3)
        early = pv.visual_for(_row(), _item(_running(1, 1, 9)), prog)
        late = pv.visual_for(_row(), _item(_running(3, 9, 1)), prog)
        self.assertLess(early['height_m'], late['height_m'])
        self.assertEqual(early['arrangement'], late['arrangement'])

    def test_program_basis(self):
        out = pv.visual_for(_row(), _item(_running(2, 10, 10)), _program(STAGES))
        self.assertEqual(out['basis'], 'program')
        self.assertEqual(out['arrangement']['plant_spacing_m'], 0.5)

    def test_tree_is_grid_and_ground_cover_is_cover(self):
        out = pv.visual_for(_row(subject='배'), _item(_running(1, 1, 9)), _program([{}]))
        self.assertEqual(out['arrangement']['mode'], 'grid')
        out = pv.visual_for(_row(subject='호박'), _item(_running(1, 1, 9)), _program([{}]))
        self.assertEqual(out['arrangement'], {'mode': 'cover'})

    def test_no_program_is_none_basis(self):
        out = pv.visual_for(_row(), _item(), None)
        self.assertEqual(out['basis'], 'none')
        self.assertIsNone(out['height_m'])
        self.assertIsNone(out['form'])

    def test_unresolvable_stage_is_none_basis(self):
        out = pv.visual_for(_row(), _item(), _program([]))
        self.assertEqual(out['basis'], 'none')

    def test_facility_plot_is_not_drawn_and_its_outline_is_never_read(self):
        with mock.patch.object(pv.plot_layout, 'geometry_of') as geo, \
                mock.patch.object(pv.plot_layout, 'dimensions') as dims:
            out = pv.visual_for(_row(own=False), _item(_running(1, 1, 9)), _program(STAGES))
        self.assertIsNone(out)
        geo.assert_not_called()
        dims.assert_not_called()

    def test_not_drawn(self):
        prog = _program(STAGES)
        self.assertIsNone(pv.visual_for(_row(kind='livestock'), _item(), prog))
        self.assertIsNone(pv.visual_for(_row(), _item({'state': 'not_started'}), prog))
        self.assertIsNone(pv.visual_for(_row(), _item(planned=True), prog))
        self.assertIsNone(pv.visual_for(_row(), _item(active=False), prog))

    def test_plot_stage_override_is_the_stage_list_used(self):
        row = _row()
        row.stage_override_map = lambda: {
            'removed': ['a'], 'added': [], 'guidance': {}, 'targets': {}}
        prog = _program([dict(_sized(10, 10), key='a'), dict(_sized(80, 40), key='b')])
        out = pv.visual_for(row, _item({'state': 'past_end'}), prog)
        self.assertAlmostEqual(out['height_m'], 0.8)


class SizeEditsAndSeasons(unittest.TestCase):
    """A size typed into the program later: which plots follow it."""

    def _visual(self, stages, **item_kw):
        item = _item({'state': 'past_end'}, **item_kw)
        return pv.visual_for(_row(), item, _program(stages))

    def test_ended_plot_is_not_drawn_whatever_the_program_says_now(self):
        for stages in ([{}, {}], [_sized(10, 12), _sized(80, 20)]):
            self.assertIsNone(self._visual(
                stages, active=False, ended_on='2026-06-30',
                program={'version': 3}))

    def test_active_plot_on_an_older_version_follows_the_current_sizes(self):
        before = self._visual([{}, {}], program={'version': 3})
        self.assertEqual(before['basis'], 'form_default')
        after = self._visual([_sized(10, 12), _sized(80, 20)],
                             program={'version': 3, 'latest_version': 5})
        self.assertEqual((after['basis'], after['height_m'], after['width_m']),
                         ('program', 0.8, 0.2))


class Attach(unittest.TestCase):
    def test_never_resolves_the_stage_again(self):
        items = [_item(_running(2, 5, 5))]
        with mock.patch.object(plot_context, 'stage_of', side_effect=AssertionError), \
                mock.patch.object(plot_context, 'stage_schedule', side_effect=AssertionError):
            pv.attach([_row()], items, {'g1': _program([{}] * 3)})
        self.assertIn('visual', items[0])

    def test_one_broken_plot_does_not_break_the_list(self):
        items = [_item(), _item()]
        with mock.patch.object(pv, 'visual_for',
                               side_effect=[ValueError('x'), {'basis': 'none'}]):
            pv.attach([_row(), _row()], items, {})
        self.assertNotIn('visual', items[0])
        self.assertEqual(items[1]['visual'], {'basis': 'none'})


class ListRoute(unittest.TestCase):
    def _get(self, query):
        app = flask.Flask(__name__)
        row = _row()
        row.geo_id, row.program_uuid = 'm1', None
        with app.test_request_context('/api/geo/plots' + query), \
                mock.patch.object(plot_context, 'active_plots', return_value=[row]), \
                mock.patch.object(plot_context, 'stage_events_for', return_value={}), \
                mock.patch.object(plot_context, 'stage_anchors_for', return_value={}), \
                mock.patch.object(plot_context, 'to_dict',
                                  side_effect=lambda *a, **k: _item()), \
                mock.patch('aot.space.device_membership.load_containers',
                           return_value=[]), \
                mock.patch('aot.databases.models.GeoMap') as geo_map:
            geo_map.query.all.return_value = []
            return routes_geo_plot._api_plots_list_impl().get_json()['plots'][0]

    def test_absent_by_default(self):
        self.assertNotIn('visual', self._get('?map_uuid=m1'))

    def test_present_on_opt_in(self):
        self.assertEqual(self._get('?map_uuid=m1&visual=1')['visual']['basis'], 'none')


if __name__ == '__main__':
    unittest.main()
