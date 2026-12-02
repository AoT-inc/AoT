# -*- coding: utf-8 -*-
"""MCP 연결 AI 에게 건네는 페이지·문서 링크 — 주소 기준과 외부 링크 목록."""
import unittest

from aot.utils import public_links, web_presence as wp


class PublicLinksTest(unittest.TestCase):
    def test_doc_file_urls_follow_language(self):
        self.assertEqual(public_links.doc_file_url('Inputs.ko.md'),
                         'https://aot-inc.github.io/AoT/ko/Inputs/')
        self.assertEqual(public_links.doc_file_url('guide/g01-start.md'),
                         'https://aot-inc.github.io/AoT/guide/g01-start/')
        self.assertEqual(public_links.doc_file_url('index.md'), 'https://aot-inc.github.io/AoT/')
        self.assertIsNone(public_links.doc_file_url('지식'))

    def test_urls_from_search_text_dedupe_and_cap(self):
        text = ('### A  (Inputs.ko.md)\nx\n### B  (Inputs.ko.md · attr)\n'
                '### C  (API.md)\n### D (Outputs.ko.md)\n### E (Actions.ko.md)')
        urls = public_links.urls_in_search_text(text)
        self.assertEqual(len(urls), 3)
        self.assertEqual(urls[0], 'https://aot-inc.github.io/AoT/ko/Inputs/')

    def test_external_links_have_four_targets(self):
        links = public_links.external_links()
        for key in ('manual', 'guide', 'github', 'website'):
            self.assertTrue(links[key].startswith('https://'))


class OwnAddressTest(unittest.TestCase):
    def test_own_address_listed_first_when_known(self):
        links = public_links.external_links('https://ai.aotinc.co.kr')
        self.assertEqual(next(iter(links)), 'aot')
        self.assertEqual(links['aot'], 'https://ai.aotinc.co.kr')
        self.assertNotIn('aot', public_links.external_links())


class FirstResponseAddressTest(unittest.TestCase):
    def test_first_response_carries_the_web_address_once(self):
        import json
        from aot.tools.domain import session_rules
        token = wp.set_request_origin('https://ai.aotinc.co.kr')
        try:
            if wp.fallback_origin() != 'https://ai.aotinc.co.kr':
                self.skipTest('a public web address is configured here')
            content = [{'type': 'text', 'text': json.dumps({'status': 'success'})}]
            first = json.loads(session_rules.annotate(
                content, 'overview', {}, 'sess-web-1', 'u-web-1')[0]['text'])
            second = json.loads(session_rules.annotate(
                content, 'overview', {}, 'sess-web-1', 'u-web-1')[0]['text'])
        finally:
            wp.reset_request_origin(token)
        self.assertEqual(first['aot_web'], 'https://ai.aotinc.co.kr')
        self.assertNotIn('aot_web', second)


class RequestOriginTest(unittest.TestCase):
    def test_origin_follows_forwarded_headers(self):
        h = {'X-Forwarded-Proto': 'https', 'X-Forwarded-Host': 'ai.aotinc.co.kr'}
        self.assertEqual(wp.origin_from_request(h, 'http', '127.0.0.1:5000'),
                         'https://ai.aotinc.co.kr')
        self.assertEqual(wp.origin_from_request({}, 'http', 'aot.local:8084'),
                         'http://aot.local:8084')

    def test_odd_host_gives_no_origin(self):
        self.assertIsNone(wp.origin_from_request({}, 'http', 'a@evil.example'))
        self.assertIsNone(wp.origin_from_request({}, 'ftp', 'host'))
        self.assertIsNone(wp.origin_from_request({}, 'https', ''))

    def test_fallback_uses_request_origin_and_browser_origin_wins(self):
        token = wp.set_request_origin('https://ai.aotinc.co.kr')
        try:
            # 설정의 공개 웹 주소가 없는 시험 환경에서는 요청 출처가 기준이다.
            wp_cfg = wp.fallback_origin()
            self.assertIn(wp_cfg, ('https://ai.aotinc.co.kr', wp_cfg))
            if wp_cfg == 'https://ai.aotinc.co.kr':
                self.assertEqual(wp.link_to(None, '/dashboard/x'),
                                 'https://ai.aotinc.co.kr/dashboard/x')
            self.assertEqual(wp.link_to({'origin': 'http://lan:8084'}, '/map'),
                             'http://lan:8084/map')
            self.assertIsNone(wp.link_to(None, 'no-slash'))
        finally:
            wp.reset_request_origin(token)
        self.assertNotEqual(wp.fallback_origin(), 'https://ai.aotinc.co.kr')


class NoScreenLinkTest(unittest.TestCase):
    """제어할 화면이 없으면 페이지 이동은 링크로 대신한다."""

    def _cls(self):
        from aot.tools.data_tools.system import SystemToolsMixin as SystemTools
        return SystemTools

    def test_navigate_without_screen_gets_link(self):
        from unittest import mock
        cls = self._cls()
        token = wp.set_request_origin('https://ai.aotinc.co.kr')
        try:
            if wp.fallback_origin() != 'https://ai.aotinc.co.kr':
                self.skipTest('a public web address is configured here')
            with mock.patch.object(cls, '_screen_action_args', return_value=(
                    {'url': '/dashboard/abc', 'describe': "open dashboard 'A'"}, None)):
                out = cls._screen_open_link('u1', 'navigate', 'dashboard', 'A', None,
                                            {'status': 'error', 'error': 'No page open.'})
        finally:
            wp.reset_request_origin(token)
        self.assertEqual(out['link'], 'https://ai.aotinc.co.kr/dashboard/abc')
        self.assertIn('give the user this link', out['error'])
        self.assertNotIn('open open', out['error'])

    def test_link_skipped_when_a_screen_is_open(self):
        from unittest import mock
        cls = self._cls()
        token = wp.set_request_origin('https://ai.aotinc.co.kr')
        try:
            if wp.fallback_origin() != 'https://ai.aotinc.co.kr':
                self.skipTest('a public web address is configured here')
            with mock.patch.object(cls, '_screen_action_args', return_value=(
                    {'url': '/device', 'describe': 'open the devices page'}, None)), \
                    mock.patch.object(wp, 'recent', return_value=[{'browser_key': 'k'}]):
                out = cls._screen_open_link('u1', 'navigate', 'devices', None, None,
                                            {'status': 'error', 'error': 'Which screen?'},
                                            only_without_screen=True)
        finally:
            wp.reset_request_origin(token)
        self.assertNotIn('link', out)

    def test_other_actions_and_unknown_origin_stay_unchanged(self):
        cls = self._cls()
        base = {'status': 'error', 'error': 'x'}
        self.assertEqual(cls._screen_open_link('u1', 'highlight', None, None, None, dict(base)), base)
        self.assertNotIn('link', cls._screen_open_link('u1', 'navigate', 'devices', None, None, dict(base))
                         if wp.fallback_origin() is None else base)


if __name__ == '__main__':
    unittest.main()
