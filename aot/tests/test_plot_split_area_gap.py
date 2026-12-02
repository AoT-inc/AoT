# coding=utf-8
"""Area-based split (equal_area / area_m2) and aisle gap (gap_cm) of plot_split.

Pure geometry — no DB. The zone is a trapezoid so equal WIDTH pieces have clearly
different areas; that is the case these modes exist for.
"""
import inspect
import unittest

# Trapezoid ~ 60 m wide at the south, 20 m wide at the north, ~80 m tall (lon/lat).
_TRAP = {'type': 'Polygon', 'coordinates': [[
    [127.0000, 36.0000], [127.0006, 36.0000],
    [127.0004, 36.0007], [127.0002, 36.0007], [127.0000, 36.0000]]]}


def _areas(strips):
    return [s['area_m2'] for s in strips]


class TestAreaAndGapSplit(unittest.TestCase):
    def setUp(self):
        from aot.aot_flask.geo import plot_split
        self.ps = plot_split

    def test_equal_width_is_unequal_but_equal_area_is_equal(self):
        s_w, _ = self.ps.split_shape(_TRAP, parts=4, orientation='long',
                                     angle_deg=90)
        spread_w = max(_areas(s_w)) / min(_areas(s_w))
        s_a, info = self.ps.split_shape(_TRAP, parts=4, equal_area=True,
                                        angle_deg=90)
        a = _areas(s_a)
        self.assertGreater(spread_w, 1.5)
        self.assertEqual(len(a), 4)
        self.assertLess(max(a) / min(a), 1.005)
        self.assertEqual(info['mode'], 'equal_area')
        self.assertAlmostEqual(sum(a), info['source_area_m2'],
                               delta=info['source_area_m2'] * 0.01)

    def test_equal_area_is_deterministic(self):
        one = self.ps.split_shape(_TRAP, parts=3, equal_area=True, gap_cm=200)
        two = self.ps.split_shape(_TRAP, parts=3, equal_area=True, gap_cm=200)
        self.assertEqual(one[0], two[0])

    def test_equal_area_with_gap_keeps_pieces_equal_and_reports_gap(self):
        strips, info = self.ps.split_shape(_TRAP, parts=4, equal_area=True,
                                           gap_cm=300, angle_deg=90)
        a = _areas(strips)
        self.assertLess(max(a) / min(a), 1.005)
        self.assertGreater(info['gap_area_m2'], 0)
        total = sum(a) + info['gap_area_m2'] + info['unused_area_m2']
        self.assertAlmostEqual(total, info['source_area_m2'],
                               delta=info['source_area_m2'] * 0.01)

    def test_area_each_cuts_that_area_and_reports_leftover(self):
        strips, info = self.ps.split_shape(_TRAP, area_m2=500, angle_deg=90)
        for s in strips:
            self.assertAlmostEqual(s['area_m2'], 500.0, delta=2.0)
        self.assertEqual(info['mode'], 'area_each')
        # leftover is not turned into a smaller piece; it is reported
        self.assertGreaterEqual(info['unused_area_m2'], 0)
        self.assertLess(info['unused_area_m2'], 500.0 + 5)
        self.assertAlmostEqual(
            sum(_areas(strips)) + info['unused_area_m2'],
            info['source_area_m2'], delta=info['source_area_m2'] * 0.01)

    def test_area_each_with_parts_is_exact_or_refused(self):
        strips, _ = self.ps.split_shape(_TRAP, area_m2=500, parts=3,
                                        angle_deg=90)
        self.assertEqual(len(strips), 3)
        out, err = self.ps.split_shape(_TRAP, area_m2=500, parts=500)
        self.assertIsNone(out)
        self.assertIn('fit', err)

    def test_area_larger_than_shape_is_refused(self):
        out, err = self.ps.split_shape(_TRAP, area_m2=10 ** 9)
        self.assertIsNone(out)
        self.assertIn('larger than this shape', err)

    def test_gap_with_equal_width_parts_shrinks_pieces(self):
        _s, base = self.ps.split_shape(_TRAP, parts=3, orientation='long')
        s, info = self.ps.split_shape(_TRAP, parts=3, orientation='long',
                                      gap_cm=400)
        self.assertEqual(len(s), 3)
        self.assertAlmostEqual(
            info['strip_widths_m'][0],
            (sum(base['strip_widths_m']) - 2 * 4.0) / 3.0, delta=0.05)
        self.assertGreater(info['gap_area_m2'], 0)
        self.assertEqual(info['gap_cm'], 400.0)

    def test_gap_with_strip_width_and_widths(self):
        s, info = self.ps.split_shape(_TRAP, strip_width_cm=1000, gap_cm=200,
                                      orientation='long')
        self.assertGreater(len(s), 1)
        self.assertGreater(info['gap_area_m2'], 0)
        s2, info2 = self.ps.split_shape(_TRAP, widths_cm=[1000, 1500],
                                        gap_cm=500, orientation='long')
        self.assertEqual(len(s2), 2)
        self.assertGreater(info2['gap_area_m2'], 0)

    def test_no_gap_reports_zero_gap(self):
        _s, info = self.ps.split_shape(_TRAP, parts=2)
        self.assertEqual(info['gap_area_m2'], 0.0)
        self.assertEqual(info['mode'], 'width')

    def test_contradictions_are_errors_not_silent(self):
        cases = [
            dict(parts=3, equal_area=True, area_m2=500),
            dict(parts=3, equal_area=True, strip_width_cm=100),
            dict(area_m2=500, widths_cm=[100, 200]),
            dict(area_m2=500, strip_width_cm=100),
            dict(equal_area=True),                    # needs parts
            dict(parts=1, gap_cm=100),                # nothing to separate
            dict(parts=2, gap_cm=-5),
            dict(parts=2, gap_cm=10 ** 6),            # gap eats everything
            dict(parts=2, equal_area=True, gap_cm=10 ** 6),
            dict(area_m2=-1),
        ]
        for kw in cases:
            out, err = self.ps.split_shape(_TRAP, **kw)
            self.assertIsNone(out, kw)
            self.assertIsInstance(err, str, kw)

    def test_edge_margin_works_with_area_modes(self):
        s, info = self.ps.split_shape(_TRAP, parts=3, equal_area=True,
                                      edge_margin_m=2, angle_deg=90)
        a = _areas(s)
        self.assertLess(max(a) / min(a), 1.005)
        self.assertLess(sum(a), info['source_area_m2'])


class TestAreaGapWiring(unittest.TestCase):
    def test_rest_args_reach_the_engine(self):
        import aot.aot_flask.routes_geo  # noqa: F401 (registers the blueprint first)
        from aot.aot_flask import routes_geo_plot as r
        args, err = r.split_args_from({
            'zone_id': 'z', 'parts': 4, 'equal_area': True, 'gap_cm': 150})
        self.assertIsNone(err)
        kw = r.split_kwargs_from(args)
        self.assertTrue(kw['equal_area'])
        self.assertEqual(kw['gap_cm'], 150.0)
        self.assertIsNone(kw['area_m2'])
        args, _ = r.split_args_from({'zone_id': 'z', 'area_m2': '500',
                                     'equal_area': '0'})
        kw = r.split_kwargs_from(args)
        self.assertFalse(kw['equal_area'])
        self.assertEqual(kw['area_m2'], 500.0)

    def test_tools_accept_and_forward_the_new_arguments(self):
        from aot.tools.aot_data_tool_service import AoTDataToolService as S
        for fn in (S.propose_plot_split, S.apply_plot_split):
            params = inspect.signature(fn).parameters
            for name in ('equal_area', 'area_m2', 'gap_cm'):
                self.assertIn(name, params)

    def test_ops_expose_the_new_arguments(self):
        from aot.tools.domain import registry_data
        text = inspect.getsource(registry_data)
        for name in ('equal_area', 'area_m2', 'gap_cm'):
            self.assertGreaterEqual(text.count("'%s'" % name), 2)


if __name__ == '__main__':
    unittest.main()
