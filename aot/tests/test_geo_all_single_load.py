"""/geo/design 는 aot-geo-all.bundle.js 를 한 번만 싣는다.

페이지가 이 번들을 자기 순서(geo-design-core 뒤·geo-design-map 앞)로 직접 싣고,
layout 의 needs_map 블록이 문서 끝에서 같은 번들을 다시 실어 두 번 돌았다.
페이지는 최상위 `{% set geo_all_in_page = true %}` 로 알리고 layout 은 그때 건너뛴다.
"""
import os
import re

import jinja2

TEMPLATES = os.path.join(os.path.dirname(__file__), '..', 'aot_flask', 'templates')
BUNDLE = 'js/geo/dist/aot-geo-all.bundle.js'


def _read(rel):
    with open(os.path.join(TEMPLATES, rel), encoding='utf-8') as f:
        return f.read()


def test_layouts_skip_the_bundle_when_the_page_loads_it():
    for rel in ('layout.html', 'layout_default.html'):
        src = _read(rel)
        assert src.count(BUNDLE) == 1, rel
        guard = src[:src.index(BUNDLE)].rsplit('{% if', 1)[1]
        assert guard.strip().startswith('needs_map and not geo_all_in_page'), (rel, guard[:80])


def test_design_page_sets_the_flag_at_top_level_and_loads_once():
    src = _read('pages/geo/geo_design.html')
    head = src[:src.index('{% block')]
    assert re.search(r'{%\s*set geo_all_in_page = true\s*%}', head)
    assert src.count(BUNDLE) == 1


def test_child_top_level_set_reaches_the_layout_condition():
    # Same Jinja shape as layout/geo_design: the flag is read outside any block.
    env = jinja2.Environment(loader=jinja2.DictLoader({
        'layout.html': '{% block body %}{% endblock %}'
                       '{% if needs_map and not geo_all_in_page %}[layout-copy]{% endif %}',
        'with_flag.html': "{% extends 'layout.html' %}{% set geo_all_in_page = true %}"
                          '{% block body %}[page-copy]{% endblock %}',
        'without_flag.html': "{% extends 'layout.html' %}{% block body %}x{% endblock %}",
    }))
    assert env.get_template('with_flag.html').render(needs_map=True) == '[page-copy]'
    assert env.get_template('without_flag.html').render(needs_map=True) == 'x[layout-copy]'
    assert env.get_template('without_flag.html').render(needs_map=False) == 'x'
