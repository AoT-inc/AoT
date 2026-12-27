# coding=utf-8
"""`aot/utils/github_release_info.py` — GitHub 태그 → 최신 릴리스·업그레이드 있음 판정.

인앱 업그레이드가 이 판정을 믿는다. 버전 정렬이 문자열 순서로 돌면 26.9.x 가 26.12.x 보다 '최신' 이 되고,
태그 해석이 틀리면 업그레이드 버튼이 뜨지 않는다. GitHub API 는 `git/refs/tags` 응답 모양의 가짜로 대신한다.
"""
import io
import json

import pytest

from aot.utils import github_release_info as GR


def _refs(*tags):
    return [{'ref': 'refs/tags/%s' % t, 'object': {'sha': 'x'}} for t in tags]


def _release(monkeypatch, body):
    monkeypatch.setattr(GR, 'urlopen', lambda uri: io.BytesIO(json.dumps(body).encode()))
    return GR.AoTRelease(tag_uri='https://example.invalid/tags')


def _with_tags(*tags):
    r = object.__new__(GR.AoTRelease)
    r.aot_tags = list(tags)
    return r


class TestTagParsing:
    def test_only_semver_release_tags_are_kept(self, monkeypatch):
        body = _refs('v26.12.3', 'v26.9.1', 'nightly', 'v26.12') + [{'ref': 'refs/heads/main'}, {'nope': 1}]
        assert _release(monkeypatch, body).aot_tags == ['v26.12.3', 'v26.9.1']

    def test_network_failure_leaves_no_tags(self, monkeypatch):
        def fail(uri):
            raise OSError('offline')
        monkeypatch.setattr(GR, 'urlopen', fail)
        r = GR.AoTRelease(tag_uri='https://example.invalid/tags')
        assert r.aot_tags == []
        upgrade, releases, tags, latest, errors = r.github_upgrade_exists()
        assert upgrade is False and latest is None and errors and 'rate-limited' in errors[0]

    def test_rate_limit_error_object_is_not_a_tag_list(self, monkeypatch):
        r = _release(monkeypatch, {'message': 'API rate limit exceeded'})
        assert r.aot_tags == []


class TestOrdering:
    def test_numeric_not_lexical_sort(self):
        assert GR.AoTRelease.sort_reverse_list(['26.9.4', '26.12.1', '26.10.0', '25.12.9']) == \
            ['26.12.1', '26.10.0', '26.9.4', '25.12.9']

    def test_latest_release_and_url(self):
        r = _with_tags('v26.9.4', 'v26.12.1', 'v26.10.0')
        assert r.github_latest_release() == '26.12.1'
        assert r.return_latest_version_url(True) == '26.12.1'
        assert r.return_latest_version_url(False) == 'https://github.com/AoT-inc/AoT/tarball/v26.12.1'

    def test_major_filter(self):
        r = _with_tags('v25.12.9', 'v26.1.0', 'v26.12.3')
        assert r.github_releases(25) == ['25.12.9']
        assert r.return_latest_maj_version_url(True, 26) == '26.12.3'
        assert r.return_latest_maj_version_url(False, 25) == 'https://github.com/AoT-inc/AoT/tarball/v25.12.9'

    def test_no_tags(self):
        r = _with_tags()
        assert r.github_latest_release() is None and r.github_releases(26) == []
        assert r.return_latest_version_url(True) is None


class TestUpgradeDecision:
    @pytest.mark.parametrize('tags,expected', [
        (('v26.12.3',), False),
        (('v26.12.2', 'v26.12.3'), False),
        (('v26.12.3', 'v26.12.10'), True),
        (('v26.12.3', 'v27.1.0'), True),      # 해가 바뀐 새 주 버전도 '최신 태그' 로 잡힌다
    ])
    def test_against_installed_version(self, monkeypatch, tags, expected):
        monkeypatch.setattr(GR, 'AOT_VERSION', '26.12.3')
        upgrade, releases, all_tags, latest, errors = _with_tags(*tags).github_upgrade_exists()
        assert upgrade is expected and errors == []

    def test_is_latest_installed(self, monkeypatch):
        monkeypatch.setattr(GR, 'AOT_VERSION', '26.12.3')
        assert _with_tags('v26.12.3', 'v26.11.9').is_latest_installed() is True
        assert _with_tags('v26.12.4', 'v26.12.3').is_latest_installed() is False
