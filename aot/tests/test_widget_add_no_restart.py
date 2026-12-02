# -*- coding: utf-8 -*-
"""위젯 종류를 처음 추가해도 웹 서버를 다시 띄우지 않는다 — 회귀 가드.

배경 — 2026-11-24. 대시보드에 어떤 종류의 위젯을 시스템에서 처음 놓으면
`/reload_flask/<id>` 로 보내 웹 서버를 10초 뒤 재시작하고 "10초 기다리세요"
화면을 띄웠다. 이 재시작은 위젯 주소를 "DB 에 있는 종류만" 등록하던 시절의
흔적이다. 지금은 시작할 때 모든 종류의 주소를 등록하고
(`app.register_widget_endpoints`, c06dee3cc), 화면 조각은 추가할 때 다시 써서
대시보드를 열 때 읽는다 — 재시작이 할 일이 없다.

여기서 고정하는 것:
  * 처음 놓는 종류든 두 번째든, 추가는 곧장 그 대시보드로 돌아간다.
  * 대기·재시작 주소(`/reload_flask/...`)는 없다.
  * AI 도구(create_widget) 설명이 재시작을 안내하지 않는다.
"""
import os
import sys
import unittest
from unittest import mock

sys.path.append(
    os.path.abspath(os.path.join(os.path.realpath(__file__), '../../..')))

from aot.tests.test_dashboard_add_post_only import _DashboardAddFixture  # noqa: E402

WIDGET_TYPE = 'widget_spacer'


class TestFirstWidgetOfTypeNoRestart(_DashboardAddFixture):

    def setUp(self):
        super().setUp()
        # 화면 조각 파일을 실제 템플릿 폴더에 쓰지 않는다.
        patcher = mock.patch(
            'aot.aot_flask.utils.utils_dashboard.generate_widget_html')
        self.generate = patcher.start()
        self.addCleanup(patcher.stop)
        with self.app.app_context():
            self.dash_uid = self.Dashboard.query.first().unique_id

    def _add(self):
        return self.client.post(
            '/dashboard/{}'.format(self.dash_uid),
            data={'dashboard_id': self.dash_uid,
                  'widget_type': WIDGET_TYPE,
                  'name': 'spacer',
                  'refresh_duration': '30',
                  'widget_add': 'Add'})

    def _widget_count(self):
        from aot.databases.models import Widget
        with self.app.app_context():
            return Widget.query.filter(
                Widget.graph_type == WIDGET_TYPE).count()

    def test_first_of_type_goes_straight_back_to_dashboard(self):
        self._login('editor')
        self.assertEqual(self._widget_count(), 0)
        resp = self._add()
        self.assertEqual(self._widget_count(), 1)
        self.assertEqual(resp.status_code, 302)
        location = resp.headers['Location']
        self.assertNotIn('reload_flask', location)
        self.assertTrue(location.endswith('/dashboard/{}'.format(self.dash_uid)),
                        location)
        # 화면 조각은 여전히 다시 쓴다 — 재시작 대신 이것이 새 종류를 보이게 한다.
        self.generate.assert_called()

    def test_second_of_type_behaves_the_same(self):
        self._login('editor')
        self._add()
        resp = self._add()
        self.assertEqual(self._widget_count(), 2)
        self.assertTrue(resp.headers['Location'].endswith(
            '/dashboard/{}'.format(self.dash_uid)))

    def test_no_restart_route(self):
        for rule in self.app.url_map.iter_rules():
            self.assertNotIn('reload_flask', rule.rule)
        from aot.aot_flask import routes_dashboard
        self.assertFalse(hasattr(routes_dashboard, 'restart_flask_auto_advance_page'))


class TestAiToolDoesNotAskForRestart(unittest.TestCase):

    def test_create_widget_description_has_no_restart_note(self):
        from aot.tools.tool_registry import _MCP_TOOL_PAYLOADS
        create = [t for t in _MCP_TOOL_PAYLOADS if t.get('tool_name') == 'create_widget']
        self.assertEqual(len(create), 1)
        self.assertNotIn('restart', create[0]['description'].lower())


if __name__ == '__main__':
    unittest.main()
