"""Security fixes from the 2026-11-22 dev-server audit.

1. `GET /api/v1/ai/discovery` listed every input/output/function name and id
   to anonymous callers. It now needs login + `view_settings`.
2. A strict CSP is sent as report-only next to the permissive enforced one,
   and `/csp-report` logs each distinct violation once.
"""
import base64
import json
import logging
import os
import tempfile
import unittest
from unittest import mock

from flask import Flask, jsonify

from aot.aot_flask import csp_report

HDR = {'Accept': 'application/vnd.aot.v1+json'}
PATH = '/api/v1/ai/discovery'
_STATE = {}


def _build():
    from flask import Blueprint
    from flask_babel import Babel
    from flask_restx import Api

    import aot.databases.models  # noqa: F401
    from aot.aot_flask.api import api as global_api
    from aot.aot_flask.api.ai import ns_ai
    from aot.aot_flask.app import extension_login_manager
    from aot.aot_flask.extensions import db
    from aot.databases.models import Input, Misc, Output, Role, User

    tmp = tempfile.TemporaryDirectory()
    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI='sqlite:///' + os.path.join(tmp.name, 't.db'),
                      SQLALCHEMY_TRACK_MODIFICATIONS=False, SECRET_KEY='x', TESTING=True)
    db.init_app(app)
    bp = Blueprint('api_discovery_test', __name__, url_prefix='/api')
    api = Api(bp, default_mediatype='application/vnd.aot.v1+json')
    for media, fn in global_api.representations.items():
        api.representations[media] = fn
    api.add_namespace(ns_ai)
    Babel(app)
    app.register_blueprint(bp)
    extension_login_manager(app)

    keys = {}
    with app.app_context():
        db.create_all()
        db.session.add(Misc())
        admin = Role(name='Admin', edit_settings=True, view_settings=True)
        nobody = Role(name='Nobody', view_settings=False)
        db.session.add_all([admin, nobody])
        db.session.commit()
        for name, role in (('full', admin), ('noperm', nobody)):
            u = User(name='u_' + name, email=name + '@example.com', role_id=role.id)
            u.set_password('correct horse battery staple')
            db.session.add(u)
            db.session.flush()
            keys[name] = base64.b64encode(u.issue_api_key(name, 'full')).decode()
        db.session.add(Input(name='Secret sensor', device='TEST'))
        db.session.add(Output(name='Secret valve', output_type='TEST'))
        db.session.commit()
    return dict(app=app, tmp=tmp, keys=keys, client=app.test_client())


def setUpModule():
    _STATE.update(_build())


def tearDownModule():
    _STATE['tmp'].cleanup()


class DiscoveryAuthTest(unittest.TestCase):
    def get(self, key=None):
        headers = dict(HDR)
        if key:
            headers['X-API-KEY'] = _STATE['keys'][key]
        return _STATE['client'].get(PATH, headers=headers)

    def test_anonymous_is_401_and_leaks_nothing(self):
        r = self.get()
        self.assertEqual(r.status_code, 401)
        self.assertNotIn(b'Secret', r.data)

    def test_role_without_view_settings_is_403(self):
        r = self.get('noperm')
        self.assertEqual(r.status_code, 403)
        self.assertNotIn(b'Secret', r.data)

    def test_view_settings_key_gets_the_list(self):
        r = self.get('full')
        self.assertEqual(r.status_code, 200)
        body = json.loads(r.data)
        self.assertEqual([i['name'] for i in body['entities']['inputs']], ['Secret sensor'])
        self.assertEqual([o['name'] for o in body['entities']['outputs']], ['Secret valve'])


def _csp_app():
    app = Flask(__name__)
    app.config['TESTING'] = True

    @app.route('/page')
    def page():
        return '<html></html>'

    @app.route('/page2')
    def page2():
        return '<html></html>'

    @app.route('/data')
    def data():
        return jsonify(ok=True)

    @app.route('/sandboxed')
    def sandboxed():
        return '<html></html>'
    sandboxed.talisman_view_options = {'content_security_policy': {'default-src': "'none'"}}

    with mock.patch.dict(os.environ, {'AOT_CSP_REPORT_ONLY': '1'}):
        csp_report.install(app)
    return app.test_client()


class CspReportOnlyTest(unittest.TestCase):
    def setUp(self):
        csp_report._seen.clear()
        csp_report._sent.clear()
        self.client = _csp_app()

    def test_html_gets_strict_report_only_header(self):
        h = self.client.get('/page').headers['Content-Security-Policy-Report-Only']
        self.assertIn("script-src 'self' 'report-sample'", h)
        self.assertNotIn('unsafe-eval', h)
        self.assertNotIn('*', h)
        self.assertIn('report-uri /csp-report', h)
        self.assertIn('report-to csp', h)
        self.assertEqual(self.client.get('/page').headers['Reporting-Endpoints'], 'csp="/csp-report"')

    def test_header_is_sampled_per_endpoint(self):
        got = ['Content-Security-Policy-Report-Only' in self.client.get('/page').headers
               for _ in range(csp_report.SAMPLE_PER_ENDPOINT + 2)]
        self.assertEqual(got, [True] * csp_report.SAMPLE_PER_ENDPOINT + [False, False])
        # a different page has its own budget, and the window resets
        self.assertIn('Content-Security-Policy-Report-Only', self.client.get('/page2').headers)
        csp_report._sent.clear()
        self.assertTrue(csp_report.should_attach('page', now=0))
        for _ in range(csp_report.SAMPLE_PER_ENDPOINT - 1):
            csp_report.should_attach('page', now=1)
        self.assertFalse(csp_report.should_attach('page', now=2))
        self.assertTrue(csp_report.should_attach('page', now=csp_report.SAMPLE_WINDOW_S + 1))

    def test_cross_origin_files_collapse_to_one_line(self):
        items = [{'directive': 'font-src', 'document': 'https://ai.example/login',
                  'blocked': f'https://fonts.example/s/a.{i}.woff2'} for i in range(90)]
        items.append({'directive': 'script-src-elem', 'document': 'https://ai.example/login',
                      'blocked': 'https://ai.example/static/x.js'})
        with self.assertLogs(csp_report.logger, logging.WARNING) as logs:
            self.assertEqual(csp_report.record(items), 2)
        self.assertIn('blocked=https://fonts.example ', logs.output[0])
        self.assertIn('blocked=https://ai.example/static/x.js ', logs.output[1])

    def test_json_and_own_csp_views_are_skipped(self):
        self.assertNotIn('Content-Security-Policy-Report-Only', self.client.get('/data').headers)
        self.assertNotIn('Content-Security-Policy-Report-Only', self.client.get('/sandboxed').headers)

    def test_report_uri_format_is_logged_once(self):
        report = {'csp-report': {
            'document-uri': 'https://ai.example/dashboard?token=abc',
            'effective-directive': 'script-src-elem',
            'blocked-uri': 'https://cdn.example/lib.js?k=secret',
            'source-file': 'https://ai.example/static/js/a.js?v=1',
            'line-number': 12}}
        with self.assertLogs(csp_report.logger, logging.WARNING) as logs:
            for _ in range(3):
                r = self.client.post('/csp-report', data=json.dumps(report),
                                     content_type='application/csp-report')
                self.assertEqual(r.status_code, 204)
        self.assertEqual(len(logs.output), 1)
        line = logs.output[0]
        self.assertIn('blocked=https://cdn.example ', line)
        self.assertIn('page=/dashboard ', line)
        self.assertNotIn('secret', line)
        self.assertNotIn('token', line)

    def test_reporting_api_format(self):
        body = [{'type': 'csp-violation', 'body': {
            'effectiveDirective': 'script-src-elem', 'blockedURL': 'inline',
            'sourceFile': 'https://ai.example/x', 'lineNumber': 3, 'sample': 'alert(1)'}}]
        items = csp_report.parse_reports(json.dumps(body).encode())
        self.assertEqual(items[0]['blocked'], 'inline')
        self.assertEqual(csp_report.record(items), 1)

    def test_hostile_bodies_are_harmless(self):
        self.assertEqual(csp_report.parse_reports(b'not json'), [])
        self.assertEqual(csp_report.parse_reports(b'[1, "x", {"body": 5}]'), [])
        with self.assertLogs(csp_report.logger, logging.WARNING) as logs:
            csp_report.record([{'directive': 'script-src\nFAKE LOG LINE', 'blocked': 'inline'}])
        self.assertNotIn('\n', logs.output[0])
        big = json.dumps({'csp-report': {'blocked-uri': 'x' * (csp_report.MAX_BODY + 1)}})
        r = self.client.post('/csp-report', data=big, content_type='application/csp-report')
        self.assertEqual(r.status_code, 204)
        self.assertEqual(len(csp_report._seen), 1)   # only the record() above

    def test_distinct_violations_are_capped(self):
        with mock.patch.object(csp_report, 'MAX_DISTINCT', 2), \
                self.assertLogs(csp_report.logger, logging.WARNING):
            n = csp_report.record([{'blocked': f'https://h{i}.example/'} for i in range(5)])
        self.assertEqual(n, 2)

    def test_off_switch(self):
        app = Flask(__name__)
        with mock.patch.dict(os.environ, {'AOT_CSP_REPORT_ONLY': '0'}):
            csp_report.install(app)
        self.assertNotIn('csp_report', app.view_functions)


if __name__ == '__main__':
    unittest.main()
