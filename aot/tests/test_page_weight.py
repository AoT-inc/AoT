# coding=utf-8
"""Page weight guards (2026-12 page-weight pass).

Each test pins one reduction so it cannot silently grow back, and pins that
what was moved or removed is still reachable where it is used.
"""
import os
import re

TEMPLATES = os.path.join(os.path.dirname(__file__), '..', 'aot_flask', 'templates')


def _read(rel):
    with open(os.path.join(TEMPLATES, rel), encoding='utf-8') as f:
        return f.read()


def _all_templates():
    for root, _dirs, files in os.walk(TEMPLATES):
        for name in files:
            if name.endswith('.html'):
                path = os.path.join(root, name)
                yield os.path.relpath(path, TEMPLATES).replace(os.sep, '/')


# ---------------------------------------------------------------------------
# 1. window.AOT_GEO_CONFIG is emitted once, by the layout.
#
# Map pages used to assign it again from their own template with the same
# value (~61KB each time). Every page extends layout.html, whose <head>
# assignment runs before any page block, so the page copy only added bytes.
# ---------------------------------------------------------------------------
_GEO_ASSIGN = re.compile(r'window\.AOT_GEO_CONFIG\s*=\s*\{\{\s*\(?\s*geo_config')


def test_geo_config_assigned_only_by_layout():
    offenders = [rel for rel in _all_templates()
                 if rel not in ('layout.html', 'layout_default.html')
                 and _GEO_ASSIGN.search(_read(rel))]
    assert offenders == [], offenders


def test_layout_assigns_geo_config_before_page_blocks():
    src = _read('layout_default.html')
    assigns = [m.start() for m in _GEO_ASSIGN.finditer(src)]
    assert len(assigns) == 1, assigns
    # Page scripts (head and body blocks) must run after the assignment.
    for block in ('head', 'body'):
        m = re.search(r'\{%-?\s*block ' + block + r'\b', src)
        assert m is not None, block
        assert assigns[0] < m.start(), block


# ---------------------------------------------------------------------------
# 2. Dashboard settings modals are rendered only for the dashboard being shown.
#
# The only opener is the gear on the dashboard page, filtered to the current
# dashboard. The layout used to render one modal per dashboard on every page
# (14 locally, ~3KB each). The layout must use the same filter as the opener,
# so the modal the gear targets is always present.
# ---------------------------------------------------------------------------
_CURRENT_DASH = re.compile(
    r'\{%\s*for each_dash in dashboards if each_dash\.unique_id == dashboard_id\s*%\}')


def test_dashboard_settings_modal_rendered_only_for_current_dashboard():
    for rel in ('layout_default.html', 'layout.html'):
        src = _read(rel)
        start = src.index('id="modal_config_{{ each_dash.unique_id }}"')
        loop = src.rfind('{% for each_dash', 0, start)
        assert _CURRENT_DASH.match(src, loop), rel


def test_dashboard_gear_targets_the_rendered_modal():
    src = _read('pages/dashboard.html')
    gear = src.index('data-target="#modal_config_{{ each_dash.unique_id }}"')
    loop = src.rfind('{% for each_dash', 0, gear)
    assert _CURRENT_DASH.match(src, loop)


def test_dashboard_group_scope_script_only_with_a_dashboard():
    src = _read('layout_default.html')
    marker = src.index('// ---- 대시보드 그룹 부여')
    gate = src.rfind('{% if dashboard_id is defined and dashboard_id %}', 0, marker)
    assert gate != -1 and src.find('{% endif %}', gate) > marker


# ---------------------------------------------------------------------------
# 3. Scheduler page: device clocks are resolved in one batch.
#
# `resolve_tz(row)` per device ran the location resolver once per row (N+1,
# 108 rows took 2.3s). `timekit.resolve_tz_many` must give exactly the same
# (tz, source) per row as `resolve_tz`, without per-row `locate` calls.
# ---------------------------------------------------------------------------
from datetime import datetime as _dt, timezone as _tzutc  # noqa: E402
from unittest import mock  # noqa: E402

from aot.tests.geo.test_device_location import (  # noqa: E402
    DEV, _Base, _bind, _named, _poly, _pt, _shape)


class TestResolveTzMany(_Base):

    def setUp(self):
        super().setUp()
        from aot.utils import timekit as tk
        self.tk = tk
        self._orig = tk._system_tz_name
        tk._system_tz_name = lambda: 'Europe/Berlin'

    def tearDown(self):
        self.tk._system_tz_name = self._orig
        super().tearDown()

    def _rows(self):
        from aot.aot_flask.geo.device_placement import MARKER_TYPE
        from aot.databases.models import GeoShape, Input, Output
        # DEV: marker in a site on another timezone (inherited).
        GeoShape.query.filter_by(unique_id='site-1').first().timezone = 'America/New_York'
        _shape('mk-1', MARKER_TYPE, _pt(37.01, 127.01))
        _bind('shape', 'mk-1', 'marker')
        # An input with no placement (site fallback) and a deleted-id output.
        Input(unique_id='in-unplaced', name='센서', device='X').save()
        Output(unique_id='out-2', name='출력2').save()
        return [Output.query.filter_by(unique_id=DEV).first(),
                Input.query.filter_by(unique_id='in-unplaced').first(),
                Output.query.filter_by(unique_id='out-2').first(),
                GeoShape.query.filter_by(unique_id='zone-1').first()]

    def test_same_answer_as_resolve_tz_per_row(self):
        rows = self._rows()
        expected = [self.tk.resolve_tz(r) for r in rows]
        got = self.tk.resolve_tz_many(rows)
        self.assertEqual([(str(t), s) for t, s in got],
                         [(str(t), s) for t, s in expected])
        tz, src = got[0]
        self.assertEqual((tz.zone, src), ('America/New_York', self.tk.SOURCE_INHERITED))
        # DST boundary on the inherited clock.
        self.assertEqual(_dt(2026, 3, 8, 6, 59, tzinfo=_tzutc.utc).astimezone(tz).isoformat(),
                         '2026-03-08T01:59:00-05:00')
        self.assertEqual(_dt(2026, 3, 8, 7, 0, tzinfo=_tzutc.utc).astimezone(tz).isoformat(),
                         '2026-03-08T03:00:00-04:00')

    def test_no_per_row_locate(self):
        rows = self._rows()
        from aot.space import device_location
        with mock.patch.object(device_location, 'locate',
                               side_effect=AssertionError('per-row locate')):
            self.tk.resolve_tz_many(rows)

    def test_batch_failure_falls_back_to_per_row(self):
        rows = self._rows()
        expected = [self.tk.resolve_tz(r) for r in rows]
        from aot.space import device_location
        with mock.patch.object(device_location, 'locate_many',
                               side_effect=RuntimeError('boom')):
            got = self.tk.resolve_tz_many(rows)
        self.assertEqual([(str(t), s) for t, s in got],
                         [(str(t), s) for t, s in expected])


# ---------------------------------------------------------------------------
# 4. Area filter choices (graph-async, journal hub) read each map once.
#
# `area_choices` judged every named site/zone separately and each judgement
# re-read the map's markers and all its shapes (64 areas took 2.6s). The
# answer must stay the same as judging each area on its own.
# ---------------------------------------------------------------------------
class TestAreaChoicesPerMapLoad(_Base):

    def _areas(self):
        from aot.aot_flask.geo.device_placement import MARKER_TYPE
        from aot.databases.models import GeoMap
        GeoMap(unique_id='map-2', name='둘째').save()
        # zone-1 holds a device marker; zones on both maps are empty.
        _shape('mk-1', MARKER_TYPE, _pt(37.01, 127.01))
        _bind('shape', 'mk-1', 'marker')
        for i in range(2, 6):
            _shape('zone-%d' % i, 'zone',
                   _named(_poly(37.05 + i * 0.001, 127.05, 37.051 + i * 0.001, 127.051), '빈%d' % i))
            _shape('m2-zone-%d' % i, 'zone',
                   _named(_poly(36.0, 126.0, 36.01, 126.01), '둘째%d' % i), geo_id='map-2')

    def test_same_choices_as_judging_each_area_alone(self):
        from aot.databases.models import GeoShape
        from aot.space import device_membership as DM
        self._areas()
        got = DM.area_choices()
        kept = sorted(c['value'] for c in got)
        alone = sorted(s.unique_id for s in GeoShape.query.filter(
            GeoShape.type.in_(DM._CONTAINER_TYPES)).all()
            if (DM._feature(s).get('properties') or {}).get('name')
            and DM._area_has_anything(s))
        self.assertEqual(kept, alone)
        self.assertIn('zone-1', kept)
        self.assertNotIn('zone-2', kept)

    def test_markers_and_shapes_read_once_per_map(self):
        from aot.space import device_membership as DM
        self._areas()
        real = DM.load_markers
        with mock.patch.object(DM, 'load_markers', side_effect=real) as lm:
            DM.area_choices()
        self.assertEqual(sorted(c.args[0] for c in lm.call_args_list), ['map-1', 'map-2'])


# ---------------------------------------------------------------------------
# 5. Audit log resolves the viewer's clock once, not once per row.
#
# `tz_of(VIEWER)` without a personal timezone falls back to the farm clock,
# which is read from the DB each call (200 rows took 0.8s). The formatter
# takes a pre-resolved tz; the text must be the same as resolving it itself.
# ---------------------------------------------------------------------------
def test_utc_to_local_time_with_given_tz_matches_own_resolution():
    import pytz
    from aot.aot_flask.utils import utils_general as ug
    from aot.utils import timekit as tk
    ny = pytz.timezone('America/New_York')
    stamps = [_dt(2026, 3, 8, 6, 59), _dt(2026, 3, 8, 7, 0), _dt(2026, 12, 19, 15, 30)]
    with mock.patch.object(tk, 'tz_of', return_value=ny):
        own = [ug.utc_to_local_time(s) for s in stamps]
    given = [ug.utc_to_local_time(s, tz=ny) for s in stamps]
    assert own == given
    # DST boundary on the given clock.
    assert given[0].startswith('2026-03-08 01:59:00') and '-05:00' in given[0]
    assert given[1].startswith('2026-03-08 03:00:00') and '-04:00' in given[1]


def test_audit_log_resolves_viewer_clock_once():
    import inspect
    from aot.aot_flask import routes_page
    src = inspect.getsource(routes_page.page_audit_log)
    loop = src.index('for entry in entries')
    assert 'viewer_tz = tz_of(VIEWER)' in src[:loop]
    assert 'tz=viewer_tz' in src[loop:]


# ---------------------------------------------------------------------------
# 6. Map-free pages ship the map config without its layer list.
#
# `needs_map` is false only for blueprints with no map template; those pages
# load neither MapLibre nor the map bundles, and nothing else reads
# `AOT_GEO_CONFIG.layers` (~52KB). Theme colours and default position stay.
# ---------------------------------------------------------------------------
def test_layout_omits_layers_only_when_no_map():
    for rel in ('layout_default.html', 'layout.html'):
        src = _read(rel)
        m = _GEO_ASSIGN_ANY.search(src)
        assert m, rel
        assert "geo_config if needs_map else geo_config | omit('layers')" in m.group(0), rel


_GEO_ASSIGN_ANY = re.compile(r'window\.AOT_GEO_CONFIG\s*=\s*\{\{.*?\}\};')


def test_layers_readers_are_only_loaded_with_the_map_stack():
    # Every script that reads `.layers` lives in a map bundle, which the
    # layout loads only `{% if needs_map %}`. A global (always-loaded) script
    # reading it would break map-free pages; the global ones are common/,
    # notes/ and ai/ — none may read the layer list.
    base = os.path.join(os.path.dirname(__file__), '..', 'aot_flask', 'static', 'js')
    for sub in ('common', 'notes', 'ai'):
        root = os.path.join(base, sub)
        for dirpath, _d, files in os.walk(root):
            for name in files:
                if not name.endswith('.js'):
                    continue
                with open(os.path.join(dirpath, name), encoding='utf-8') as f:
                    src = f.read()
                assert not re.search(r'AOT_GEO_CONFIG[^;\n]*\.layers', src), (sub, name)


def _render_geo_assign(needs_map):
    """Render the layout's map-config lines the way Jinja will, and return
    the JS lines that are not comments."""
    import jinja2
    src = _read('layout_default.html')
    start = src.index('// Inject Server Data for Map Defaults')
    end = src.index('\n', _GEO_ASSIGN_ANY.search(src, start).end())
    env = jinja2.Environment()
    env.filters['omit'] = lambda v, *keys: {k: x for k, x in v.items() if k not in keys}
    env.filters['tojson'] = lambda v: __import__('json').dumps(v)
    out = env.from_string(src[start:end]).render(
        geo_config={'default_lat': 1.0, 'layers': [{'id': 'x'}], 'theme_config': {}},
        needs_map=needs_map)
    return [ln.strip() for ln in out.splitlines()
            if ln.strip() and not ln.strip().startswith('//')]


def test_rendered_geo_config_assignment_is_live_code():
    # A Jinja comment with whitespace control once glued the assignment onto
    # the `//` comment above it, so window.AOT_GEO_CONFIG was never set.
    for needs_map, has_layers in ((True, True), (False, False)):
        code = _render_geo_assign(needs_map)
        assigns = [ln for ln in code if ln.startswith('window.AOT_GEO_CONFIG =')]
        assert len(assigns) == 1, (needs_map, code)
        assert ('"layers"' in assigns[0]) is has_layers
        assert '"theme_config"' in assigns[0] and '"default_lat"' in assigns[0]
