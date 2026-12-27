# coding=utf-8
"""Plant count and size in the AI plot tools: same numbers as the 3D map layer."""
import unittest
from unittest import mock

from aot.space import plot_context
from aot.space import plot_visual as pv
from aot.tests.test_plot_visual import (STAGES, _item, _program, _row, _running,
                                        _sized)
from aot.tools.aot_data_tool_service import AoTDataToolService
from aot.tools.data_tools import crop_compact


def _cls():
    class T(AoTDataToolService):
        @classmethod
        def _plot_terrain_of(cls, row, containers):
            return None
    return T


def _plot(layout=None, **kw):
    row = _row(**kw)
    row.layout = layout
    return row


def _brief(row, item, program, **kw):
    def to_dict(r, programs=None, **_kw):
        programs['g1'] = program
        return dict(item)
    with mock.patch.object(plot_context, 'to_dict', side_effect=to_dict), \
            mock.patch.object(plot_context, 'facility_control_for_plot',
                              return_value=None):
        return _cls()._plot_brief(row, **kw)


SAVED = {'plant_spacing_cm': 25, 'bed_pitch_cm': 150, 'rows_per_bed': 2}


class FactsFor(unittest.TestCase):
    def test_counts_equal_what_the_map_draws(self):
        for layout in (None, SAVED, {'angle_deg': 75}, {'margin_cm': 100},
                       {'bed_pitch_cm': 160, 'rows_per_bed': 3},
                       {'plant_spacing_cm': 40, 'angle_deg': 10}):
            row, item, prog = _plot(layout), _item(_running(2, 5, 5)), _program(STAGES)
            drawn = pv.visual_for(row, item, prog)['arrangement']['total_plants']
            self.assertEqual(
                pv.facts_for(row, item, prog)['capacity']['total_plants'], drawn, layout)

    def test_count_basis(self):
        item = _item(_running(2, 5, 5))

        def basis(layout, stages):
            return pv.facts_for(_plot(layout), item,
                                _program(stages))['capacity']['count_basis']
        self.assertEqual(basis(SAVED, STAGES), 'saved_layout')
        self.assertEqual(basis(None, STAGES), 'auto_program_width')
        self.assertEqual(basis(None, [{}] * 3), 'auto_form_default')
        self.assertEqual(basis({'bed_pitch_cm': 160, 'rows_per_bed': 2}, [{}] * 3),
                         'auto_form_default')

    def test_height_only_program_leaves_width_and_spacing_default(self):
        stages = [{'size': {'height_cm': 40}}]
        out = pv.facts_for(_plot(), _item(_running(1, 1, 9)), _program(stages))
        self.assertEqual(out['capacity']['count_basis'], 'auto_form_default')
        self.assertEqual(out['size']['today']['height_basis'], 'program')
        self.assertEqual(out['size']['today']['width_basis'], 'form_default')

    def test_today_and_mature_bases_differ_before_the_first_sized_stage(self):
        out = pv.facts_for(_plot(), _item(_running(1, 5, 5)),
                           _program([{}, _sized(60, 40)]))
        self.assertEqual(out['size']['today']['height_basis'], 'form_default')
        self.assertEqual(out['size']['mature'],
                         {'height_cm': 60, 'width_cm': 40,
                          'height_basis': 'program', 'width_basis': 'program'})

    def test_past_end_is_the_last_stage(self):
        out = pv.facts_for(_plot(), _item({'state': 'past_end'}), _program(STAGES))
        self.assertEqual(out['size']['today'],
                         {'height_cm': 100, 'width_cm': 50,
                          'height_basis': 'program', 'width_basis': 'program'})

    def test_no_program_counts_only_a_saved_spacing_and_has_no_size(self):
        self.assertEqual(pv.facts_for(_plot(), _item(), None),
                         {'capacity': None, 'size': None})
        out = pv.facts_for(_plot(SAVED), _item(), None)
        self.assertIsNone(out['size'])
        self.assertEqual(out['capacity']['count_basis'], 'saved_layout')

    def test_ground_cover_without_spacing_has_no_count(self):
        out = pv.facts_for(_plot(subject='호박'), _item(_running(1, 1, 9)),
                           _program([{}]))
        self.assertIsNone(out['capacity'])
        self.assertIsNotNone(out['size'])

    def test_automatic_zero_is_not_a_count(self):
        out = pv.facts_for(_plot(), _item(_running(1, 1, 9)),
                           _program([_sized(100, 4000)]))
        self.assertIsNone(out['capacity'])


class PlotDetail(unittest.TestCase):
    def test_automatic_count_is_labelled_as_an_assumption(self):
        d = _brief(_plot(), _item(_running(2, 5, 5)), _program(STAGES))
        cap = d['capacity_estimate']
        self.assertEqual(cap['count_basis'], 'auto_program_width')
        self.assertTrue(cap['basis'].startswith('ASSUMED'))
        self.assertIn('Do not state it', cap['ask_user'])
        self.assertIn('plant_size', d)
        notes = ' '.join(_cls()._plot_reading_notes(d))
        self.assertIn('ask_user', notes)
        self.assertIn("'plant_size'", notes)

    def test_beds_without_plant_spacing_still_get_the_warning(self):
        d = _brief(_plot({'bed_pitch_cm': 160, 'rows_per_bed': 2}),
                   _item(_running(2, 5, 5)), _program(STAGES))
        self.assertIn('NOT a recorded', d['capacity_estimate']['ask_user'])

    def test_saved_layout_has_no_assumption_text(self):
        cap = _brief(_plot(SAVED), _item(_running(2, 5, 5)),
                     _program(STAGES))['capacity_estimate']
        self.assertEqual(cap['count_basis'], 'saved_layout')
        self.assertNotIn('ask_user', cap)
        self.assertNotIn('ASSUMED', cap['basis'])

    def test_caller_spacing_wins(self):
        cap = _brief(_plot(SAVED), _item(_running(2, 5, 5)), _program(STAGES),
                     row_spacing_cm=100, plant_spacing_cm=100)['capacity_estimate']
        self.assertEqual(cap['plant_spacing_cm'], 100)
        self.assertNotIn('count_basis', cap)

    def test_no_numbers(self):
        cases = [
            (_plot(), _item(_running(2, 5, 5), active=False)),
            (_plot(), _item(_running(2, 5, 5), planned=True)),
            (_plot(), _item({'state': 'not_started'})),
            (_plot(kind='livestock'), _item(_running(2, 5, 5))),
            (_plot(own=False), _item(_running(2, 5, 5))),
        ]
        for row, item in cases:
            d = _brief(row, item, _program(STAGES))
            self.assertNotIn('capacity_estimate', d, item)
            self.assertNotIn('plant_size', d, item)

    def test_a_failure_in_the_estimate_does_not_break_the_detail(self):
        with mock.patch.object(pv, 'facts_for', side_effect=RuntimeError):
            d = _brief(_plot(), _item(_running(2, 5, 5)), _program(STAGES))
        self.assertNotIn('plant_size', d)


class PlotList(unittest.TestCase):
    def _attach(self, plots):
        items, stash = [], {}
        for n, (layout, item) in enumerate(plots):
            uid = 'p%d' % n
            items.append({'unique_id': uid})
            stash[uid] = (_plot(layout), item)
        est = _cls()._attach_plant_counts(items, stash, {'g1': _program(STAGES)})
        return items, est

    def test_key_carries_the_basis(self):
        running = _item(_running(2, 5, 5))
        items, est = self._attach([(SAVED, running), (None, running),
                                   (None, _item(planned=True))])
        self.assertTrue(est)
        self.assertEqual(set(items[0]), {'unique_id', 'plants'})
        self.assertEqual(set(items[1]), {'unique_id', 'plants_est'})
        self.assertEqual(set(items[2]), {'unique_id'})

    def test_no_note_when_every_count_is_saved(self):
        _items, est = self._attach([(SAVED, _item(_running(2, 5, 5)))])
        self.assertFalse(est)

    def test_summary_stashes_the_full_dict(self):
        stash = {}
        _brief(_plot(), _item(_running(2, 5, 5)), _program(STAGES),
               summary=True, stash=stash)
        self.assertEqual(stash['p1'][1]['stage']['index'], 2)

    def test_compact_shape_keeps_counts_and_the_warning(self):
        note = AoTDataToolService._LIST_PLANTS_EST_NOTE
        out = crop_compact.compact_list({
            'plots': [{'unique_id': 'a', 'subject': '무', 'plants_est': 120},
                      {'unique_id': 'b', 'subject': '무', 'plants': 80},
                      {'unique_id': 'c', 'subject': '무'}],
            '_reading': ['other', note]})
        self.assertEqual(out['plots'][0]['plants_est'], 120)
        self.assertEqual(out['plots'][1]['plants'], 80)
        self.assertNotIn('plants', out['plots'][2])
        self.assertEqual(out['_reading'], [crop_compact._NOTE, note])


if __name__ == '__main__':
    unittest.main()
