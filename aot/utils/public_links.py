# -*- coding: utf-8 -*-
"""공개 주소 모음 — 매뉴얼·가이드·GitHub·웹사이트.

앱 도움말 메뉴(`layout.html`, `app.py` 의 `manual_url`)와 같은 주소다. MCP 로 연결된 AI 가 사용자에게
"원문을 보시려면" 하고 건넬 때 쓴다. 매뉴얼(mkdocs-static-i18n)은 en=루트, ko=/ko, ja=/ja 로 발행된다.
"""
import re

MANUAL_BASE = 'https://aot-inc.github.io/AoT'
GITHUB = 'https://github.com/AoT-inc/AoT'
WEBSITE = 'https://aotinc.co.kr'
GUIDE_PATH = 'guide/g01-start/'
MANUAL_LANGS = ('ko', 'ja')

_DOC_FILE = re.compile(r'\(((?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+(?:\.(ko|ja))?\.md)[\s,)]')


def manual_url(path='', lang=None):
    """매뉴얼 주소 — 번역이 없는 언어는 영어(루트)."""
    lang = (lang or '').split('_')[0].split('-')[0]
    prefix = '/' + lang if lang in MANUAL_LANGS else ''
    return '%s%s/%s' % (MANUAL_BASE, prefix, (path or '').lstrip('/'))


def doc_file_url(filename):
    """`Inputs.ko.md`·`guide/g01-start.md` 같은 docs/ 파일을 공개 매뉴얼 주소로. 문서 파일이 아니면 None."""
    m = re.fullmatch(r'((?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+)(?:\.(ko|ja))?\.md', filename or '')
    if not m:
        return None
    stem, lang = m.group(1), m.group(2)
    if stem == 'index':
        stem = ''
    return manual_url(stem + '/' if stem else '', lang)


def urls_in_search_text(text, limit=3):
    """검색 결과 글(`### 제목  (파일.md …)`)에 나온 문서 파일의 공개 주소 — 겹침 없이 나온 순서대로."""
    out = []
    for m in _DOC_FILE.finditer(text or ''):
        url = doc_file_url(m.group(1))
        if url and url not in out:
            out.append(url)
            if len(out) >= limit:
                break
    return out


def external_links(own_origin=None):
    """`help` 개요에 싣는 짧은 목록. 매뉴얼·가이드는 /ko, /ja 를 끼우면 그 언어.
    own_origin: 이 AoT 의 웹 주소(사용자가 접속 주소를 물을 때) — 모르면 싣지 않는다."""
    return {
        **({'aot': own_origin} if own_origin else {}),
        'manual': manual_url(),
        'guide': manual_url(GUIDE_PATH),
        'github': GITHUB,
        'website': WEBSITE,
        'lang': "manual/guide: Korean = {0}/ko/, Japanese = {0}/ja/".format(MANUAL_BASE),
    }
