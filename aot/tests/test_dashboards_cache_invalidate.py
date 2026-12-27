"""Dashboard add/rename/delete/lock must be visible in _cached_dashboards() at once (no 10 s TTL wait)."""
import unittest


class DashboardsCacheInvalidateTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from aot.tests._live_db_guard import refuse_live_db
        refuse_live_db()
        from aot.aot_flask.app import create_app
        cls.app = create_app()
        cls.app.config['TESTING'] = True
        cls.ctx = cls.app.app_context()
        cls.ctx.push()

    @classmethod
    def tearDownClass(cls):
        cls.ctx.pop()

    @staticmethod
    def _names():
        from aot.aot_flask.routes_static import _cached_dashboards
        return {d.unique_id: d.name for d in _cached_dashboards()}

    def test_add_rename_delete_visible_immediately(self):
        from aot.aot_flask.extensions import db
        from aot.aot_flask.routes_static import invalidate_dashboards_cache
        from aot.aot_flask.utils import utils_dashboard
        from aot.databases.models import Dashboard

        invalidate_dashboards_cache()
        self._names()                       # warm the cache
        d = Dashboard()
        d.name = 'cache-inv-test'
        d.save()
        uid = d.unique_id
        try:
            # a direct save does not invalidate; the helper used by the mutation paths does
            utils_dashboard._invalidate_dashboards()
            self.assertEqual(self._names().get(uid), 'cache-inv-test')

            class _F:                       # minimal form stand-in
                class dashboard_id: data = uid
                class name: data = 'cache-inv-renamed'
            from unittest import mock
            with mock.patch('aot.aot_flask.access.scope.can_operate', return_value=True), \
                    mock.patch.object(utils_dashboard, 'flash_success_errors'), \
                    mock.patch.object(utils_dashboard, 'url_for', return_value='/'), \
                    self.app.test_request_context('/', method='POST'):
                utils_dashboard.dashboard_mod(_F)
                self.assertEqual(self._names().get(uid), 'cache-inv-renamed')

                class _D:
                    class dashboard_id: data = uid
                utils_dashboard.dashboard_del(_D)
                self.assertNotIn(uid, self._names())
        finally:
            Dashboard.query.filter(Dashboard.unique_id == uid).delete()
            db.session.commit()
            invalidate_dashboards_cache()


class InvalidateWithoutCacheExtensionTest(unittest.TestCase):
    """A minimal app without flask_caching must not break the write the helper follows."""

    def test_noop_when_cache_extension_missing(self):
        from flask import Flask
        from aot.aot_flask import routes_static
        routes_static._dashboards_cache.update({'objs': [1], 'ts': 5.0})
        with Flask(__name__).app_context():
            routes_static.invalidate_dashboards_cache()    # must not raise
        self.assertIsNone(routes_static._dashboards_cache['objs'])
        self.assertEqual(routes_static._dashboards_cache['ts'], 0.0)
