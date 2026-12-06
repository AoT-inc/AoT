# coding=utf-8
"""Picking a plot's zone when a site holds two or more zones (p7_20).

The pick (`GeoPlot.chosen_zone_uuid`) is a preference: membership readers honour it
only while that zone still exists on the plot's own map, else they fall back to
spatial containment. Uses a temp sqlite DB only.
"""
import os
import tempfile
import unittest
from datetime import timedelta

from aot.utils.timekit import FARM, today_at


def _rect(x0, y0, x1, y1):
    return {'type': 'Polygon',
            'coordinates': [[[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]]}


def _feat(geom, name=''):
    return {'type': 'Feature', 'properties': {'name': name}, 'geometry': geom}


# A plot straddling the A|B border inside site S1.
_STRADDLE = _rect(0.003, 0.004, 0.006, 0.006)


class TestPlotChosenZone(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from flask import Flask
        from aot.aot_flask.extensions import db
        import aot.databases.models  # noqa: F401

        cls._tmp = tempfile.TemporaryDirectory()
        app = Flask(__name__)
        app.config['SQLALCHEMY_DATABASE_URI'] = \
            'sqlite:///' + os.path.join(cls._tmp.name, 'chosen_zone.db')
        app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
        db.init_app(app)
        cls._ctx = app.app_context()
        cls._ctx.push()
        db.create_all()

        from aot.databases.models import GeoShape
        shapes = [
            ('S1', 'site', _rect(0.0, 0.0, 0.01, 0.01), 'Site 1'),
            ('A', 'zone', _rect(0.0, 0.0, 0.005, 0.01), 'Zone A'),
            ('B', 'zone', _rect(0.005, 0.0, 0.01, 0.01), 'Zone B'),
            ('S2', 'site', _rect(0.02, 0.0, 0.03, 0.01), 'Site 2'),
            ('C', 'zone', _rect(0.02, 0.0, 0.025, 0.01), 'Zone C'),
            ('D', 'zone', _rect(0.025, 0.0, 0.03, 0.01), 'Zone D'),
            # Same uuid space, other map: must never be honoured for map m1.
            ('X', 'zone', _rect(0.0, 0.0, 0.01, 0.01), 'Other map zone'),
        ]
        for uid, typ, geom, name in shapes:
            GeoShape(unique_id=uid, geo_id='m2' if uid == 'X' else 'm1',
                     type=typ, feature=_feat(geom, name)).save()

    @classmethod
    def tearDownClass(cls):
        from aot.aot_flask.extensions import db
        db.session.remove()
        cls._ctx.pop()
        cls._tmp.cleanup()

    # ── helpers ──────────────────────────────────────────────────────────
    def _save(self, geom=_STRADDLE, **over):
        from aot.aot_flask.geo import plot_io
        payload = {'map_uuid': 'm1', 'feature': _feat(geom),
                   'subject': 'lettuce',
                   'started_on': today_at(FARM).isoformat()}
        payload.update(over)
        return plot_io.save_plot(payload)

    def _row(self, uid):
        from aot.databases.models import GeoPlot
        return GeoPlot.query.filter_by(unique_id=uid).first()

    def _derived(self):
        from aot.space import plot_context
        return plot_context.zone_choices('m1', _STRADDLE)['derived'].unique_id

    def _other(self):
        return 'B' if self._derived() == 'A' else 'A'

    # ── candidates ───────────────────────────────────────────────────────
    def test_choices_are_the_zones_of_the_plots_site(self):
        from aot.space import plot_context
        ch = plot_context.zone_choices('m1', _STRADDLE)
        self.assertEqual(ch['site'].unique_id, 'S1')
        self.assertEqual([z.unique_id for z in ch['zones']], ['A', 'B'])
        self.assertIn(ch['derived'].unique_id, ('A', 'B'))

    # ── save + read ──────────────────────────────────────────────────────
    def test_no_pick_keeps_spatial_derivation(self):
        from aot.space import plot_context
        created, err = self._save()
        self.assertIsNone(err)
        self.assertIsNone(created['chosen_zone_uuid'])
        zone = plot_context.zone_for_plot(self._row(created['unique_id']))
        self.assertEqual(zone.unique_id, self._derived())

    def test_pick_wins_over_spatial_derivation(self):
        from aot.space import plot_context
        other = self._other()
        created, err = self._save(chosen_zone_uuid=other)
        self.assertIsNone(err)
        row = self._row(created['unique_id'])
        self.assertEqual(row.chosen_zone_uuid, other)
        self.assertEqual(plot_context.zone_for_plot(row).unique_id, other)
        listed = plot_context.to_dict(row)
        self.assertEqual(listed['zone_uuid'], other)
        self.assertEqual(listed['zone_name'], 'Zone ' + other)

    def test_pick_is_seen_by_the_containment_query(self):
        """`_plot_ids_inside` (site summary, scope) uses its own loop — same rule."""
        from aot.utils.geo_hierarchy import _plot_ids_inside
        other = self._other()
        created, _ = self._save(chosen_zone_uuid=other)
        uid = created['unique_id']
        for use_cache in (False, True, True):     # compute, store, then cache hit
            inside = _plot_ids_inside([other], geo_ids=['m1'],
                                      use_cache=use_cache)
            self.assertIn(uid, inside)
            self.assertNotIn(uid, _plot_ids_inside(
                [self._derived()], geo_ids=['m1'], use_cache=use_cache))

    def test_place_path_follows_the_pick(self):
        from aot.space import device_membership
        other = self._other()
        created, _ = self._save(chosen_zone_uuid=other)
        tree = device_membership.PlaceIndex()
        self.assertEqual(tree.plot_container(
            self._row(created['unique_id'])).unique_id, other)

    def test_zone_of_another_site_is_rejected(self):
        _, err = self._save(chosen_zone_uuid='C')
        self.assertIsNotNone(err)

    def test_zone_of_another_map_is_rejected(self):
        _, err = self._save(chosen_zone_uuid='X')
        self.assertIsNotNone(err)

    def test_empty_value_clears_the_pick(self):
        from aot.aot_flask.geo import plot_io
        from aot.space import plot_context
        created, _ = self._save(chosen_zone_uuid=self._other())
        saved, err = plot_io.save_plot({'unique_id': created['unique_id'],
                                        'chosen_zone_uuid': ''})
        self.assertIsNone(err)
        self.assertIsNone(saved['chosen_zone_uuid'])
        self.assertEqual(plot_context.zone_for_plot(
            self._row(created['unique_id'])).unique_id, self._derived())

    def test_partial_save_keeps_the_pick(self):
        from aot.aot_flask.geo import plot_io
        other = self._other()
        created, _ = self._save(chosen_zone_uuid=other)
        saved, err = plot_io.save_plot({'unique_id': created['unique_id'],
                                        'name': 'renamed'})
        self.assertIsNone(err)
        self.assertEqual(saved['chosen_zone_uuid'], other)

    def test_moving_to_another_site_drops_the_pick(self):
        from aot.aot_flask.geo import plot_io
        created, _ = self._save(chosen_zone_uuid=self._other())
        saved, err = plot_io.save_plot({
            'unique_id': created['unique_id'],
            'feature': _feat(_rect(0.021, 0.004, 0.023, 0.006))})
        self.assertIsNone(err)
        self.assertIsNone(saved['chosen_zone_uuid'])
        self.assertEqual(saved['zone_uuid'], 'C')

    def test_ended_plot_cannot_change_zone(self):
        from aot.aot_flask.geo import plot_io
        created, _ = self._save(
            started_on=(today_at(FARM) - timedelta(days=10)).isoformat())
        plot_io.end_plot(created['unique_id'])
        _, err = plot_io.save_plot({'unique_id': created['unique_id'],
                                    'chosen_zone_uuid': self._other()})
        self.assertIsNotNone(err)

    def test_stale_pick_falls_back_to_derivation(self):
        """Zone regenerated or deleted: the stale uuid is ignored, not followed."""
        from aot.space import plot_context
        created, _ = self._save()
        row = self._row(created['unique_id'])
        row.chosen_zone_uuid = 'gone-zone'
        self.assertEqual(plot_context.zone_for_plot(row).unique_id,
                         self._derived())
        row.chosen_zone_uuid = 'X'        # exists, but on another map
        self.assertEqual(plot_context.zone_for_plot(row).unique_id,
                         self._derived())


if __name__ == '__main__':
    unittest.main()
