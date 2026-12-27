# coding=utf-8
"""AI screen control for work paths: navigate opens one plot's work path page,
map_control shapes kind=work_path turns the map widget layer on or off."""
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock


def _S():
    from aot.tools.aot_data_tool_service import AoTDataToolService
    return AoTDataToolService


class WorkPathScreenTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from flask import Flask
        from aot.aot_flask.extensions import db
        import aot.databases.models  # noqa: F401

        cls._tmp = tempfile.TemporaryDirectory()
        app = Flask(__name__)
        app.config['SQLALCHEMY_DATABASE_URI'] = \
            'sqlite:///' + os.path.join(cls._tmp.name, 'screen.db')
        app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
        db.init_app(app)
        cls._ctx = app.app_context()
        cls._ctx.push()
        db.create_all()
        from datetime import date
        from aot.databases.models import GeoPlot
        row = GeoPlot(geo_id='map-a', subject='들깨 2구', started_on=date(2026, 8, 14))
        db.session.add(row)
        db.session.commit()
        cls.plot_uuid = row.unique_id

    @classmethod
    def tearDownClass(cls):
        cls._ctx.pop()
        cls._tmp.cleanup()

    def _nav(self, item):
        return _S()._screen_action_args({'user_id': None}, 'navigate', 'work path',
                                        None, None, None, item=item)

    def test_navigate_opens_the_plots_work_path_page(self):
        args, problem = self._nav(self.plot_uuid)
        self.assertIsNone(problem)
        self.assertEqual(args['url'], '/plots/%s/work-path' % self.plot_uuid)
        self.assertEqual(args['page'], 'work path')
        self.assertEqual(args['label'], '들깨 2구')

    def test_navigate_without_a_plot_says_to_pass_one(self):
        for item in (None, '', 'no-such-plot'):
            args, problem = self._nav(item)
            self.assertIsNone(args)
            self.assertIn('target', problem)

    def test_the_page_is_classified_with_its_plot(self):
        from aot.utils import web_presence as wp
        self.assertEqual(wp.classify_page('/plots/%s/work-path' % self.plot_uuid),
                         ('work path', self.plot_uuid))
        self.assertEqual(wp.classify_page('/plots'), ('plots', None))
        self.assertEqual(_S()._screen_page_label(
            {'page_kind': 'work path', 'page_ref': self.plot_uuid}),
            "work path of plot '들깨 2구'")

    def test_navigate_does_not_report_the_plot_as_unused(self):
        S = _S()
        # The caller passes item=None for a plot page; any other navigate reports it.
        self.assertFalse(S._screen_unused('navigate', item=None))
        self.assertIn('item', str(S._screen_unused('navigate', item='x')))

    def test_map_control_shapes_takes_work_path(self):
        S = _S()
        with mock.patch.object(S, '_screen_pick_map', classmethod(
                lambda cls, target, widget: (SimpleNamespace(unique_id='w1', name='지도'), None))):
            on, problem = S._screen_map_control_args(None, None, 'shapes', True, 'work_path', None)
            self.assertIsNone(problem)
            self.assertEqual((on['kind'], on['value']), ('work_path', True))
            off, _p = S._screen_map_control_args(None, None, 'shapes', 'off', 'work_path', None)
            self.assertFalse(off['value'])
            _a, bad = S._screen_map_control_args(None, None, 'shapes', True, 'route', None)
            self.assertIn('work_path', bad)

    def test_navigate_takes_a_plot_only_for_the_work_path_page(self):
        from aot.tools.domain.dispatch import _narrowed_kinds
        from aot.tools.domain.registry_data import OPS
        act = next(o for o in OPS if (o.tool, o.op) == ('screen', 'act'))
        self.assertEqual(_narrowed_kinds(act, {'action': 'navigate', 'page': 'work path'}),
                         {'plot'})
        self.assertEqual(_narrowed_kinds(act, {'action': 'navigate'}), {'dashboard', 'tab'})
        self.assertEqual(_narrowed_kinds(act, {'action': 'navigate', 'page': 'plots'}),
                         {'dashboard', 'tab'})
        self.assertIn('work path', act.extra_args['page'])

if __name__ == '__main__':
    unittest.main()
