# coding=utf-8
"""What the map needs to draw the crop of an open-field plot in 3D.

One function decides size and arrangement; the browser only places and draws.
The result is attached to the plot list the map already loads
(`GET /api/geo/plots?visual=1`), and derives the growth position from the
`stage` that list already computed: stage resolution can cost about a second
per GDD plot on a Pi, so nothing here may call `stage_of` again.

It is deliberately NOT part of `plot_context.to_dict()`: that dict also feeds
AI/MCP tool responses, widgets and write responses.
"""
import logging
import math
import re

from aot.space import plot_layout

logger = logging.getLogger(__name__)

_STORED = object()      # visual_for default: read the plot's stored layout

# form -> (mature height m, mature width m, seedling height m, seedling width m).
# Archetype averages for drawing. Never shown as a number without the
# `form_default` basis next to them (`facts_for`, the AI plot tools).
FORMS = {
    'rosette':      (0.30, 0.30, 0.04, 0.05),
    'bush':         (0.70, 0.50, 0.06, 0.06),
    'upright':      (1.50, 0.35, 0.08, 0.05),
    'climbing':     (1.90, 0.50, 0.15, 0.10),
    'tree':         (3.50, 3.00, 0.80, 0.50),
    'ground_cover': (0.30, 0.90, 0.04, 0.10),
}
DEFAULT_FORM = 'bush'
_MODES = {'tree': 'grid', 'ground_cover': 'cover'}

# Species keys of seed_programs._CROP_NAMES and category keys of _CATEGORY_MAP.
_SPECIES_FORM = {
    'tomato': 'climbing', 'cherry_tomato': 'climbing', 'cucumber': 'climbing',
    'paprika': 'bush', 'strawberry': 'rosette',
    'lettuce': 'rosette', 'spinach': 'rosette',
}
_CATEGORY_FORM = {
    'fruiting_vegetable': 'bush', 'leafy_vegetable': 'rosette',
    'root_vegetable': 'rosette', 'herb': 'bush', 'ornamental': 'bush',
}
# Subjects the seed catalogue has no key for. `subject` is free text.
_EXTRA_FORM = {
    'upright': ('참깨', 'sesame', '수수', 'sorghum', '옥수수', 'corn', 'maize',
                '벼', 'rice', '밀', 'wheat', '보리', 'barley', '파', '대파',
                '마늘', 'garlic', '양파', 'onion'),
    'bush': ('들깨', 'perilla', '콩', 'soybean', 'bean', '팥', '녹두', '땅콩',
             'peanut', '고추', '파프리카', '가지', 'eggplant', 'pepper',
             '감자', 'potato', '브로콜리', '브로커리', 'broccoli', '장미', 'rose'),
    'rosette': ('무', 'radish', '배추', '양배추', 'cabbage', '당근', 'carrot',
                '딸기', 'いちご', 'イチゴ', '苺'),
    'climbing': ('포도', 'grape', '완두', 'pea'),
    'ground_cover': ('호박', 'pumpkin', 'squash', '수박', 'watermelon',
                     '참외', 'melon', '고구마', '잔디', 'grass', 'turf'),
    'tree': ('배', 'pear', '사과', 'apple', '감', '복숭아', 'peach', '자두',
             'plum', '매실', '밤', '초피', 'tree', '나무'),
}
# One-character Korean names that commonly end a compound (검정콩, 적팥).
# Every other one-character keyword matches a whole token only ('배' != '배추').
_SUFFIX_OK = ('콩', '팥')

_keywords_cache = None


def _keywords():
    """[(keyword, form)], longest keyword first so '양배추' beats '배추'."""
    global _keywords_cache
    if _keywords_cache is None:
        from aot.scripts.seed_programs import _CATEGORY_MAP, _CROP_NAMES
        table = {}
        for form, words in _EXTRA_FORM.items():
            for w in words:
                table[w] = form
        for key, cat in _CATEGORY_MAP.items():
            table[cat['name']] = _CATEGORY_FORM.get(key, DEFAULT_FORM)
        for key, name in _CROP_NAMES.items():
            form = _SPECIES_FORM.get(key, DEFAULT_FORM)
            table[name] = form
            table[key.replace('_', ' ')] = form
        _keywords_cache = sorted(table.items(), key=lambda kv: -len(kv[0]))
    return _keywords_cache


def _match_form(text):
    low = str(text or '').lower().replace('_', ' ')
    if not low.strip():
        return None
    tokens = [t for t in re.split(r'[\W\d_]+', low) if t]
    for word, form in _keywords():
        if word.isascii():
            # Whole words (optionally plural): 'pea' must not match 'peanut'.
            if re.search(r'(?<![a-z])%s(e?s)?(?![a-z])' % re.escape(word), low):
                return form
        elif len(word) >= 2:
            if word in low:
                return form
        elif any(t == word or (word in _SUFFIX_OK and t.endswith(word))
                 for t in tokens):
            return form
    return None


def form_of(*texts):
    """First text that names a known crop wins; unknown -> bush."""
    for text in texts:
        form = _match_form(text)
        if form:
            return form
    return DEFAULT_FORM


def _smoothstep(t):
    t = min(1.0, max(0.0, t))
    return t * t * (3.0 - 2.0 * t)


def _program_cm(stage_def, key):
    size = stage_def.get('size') if isinstance(stage_def, dict) else None
    if not isinstance(size, dict):
        return None
    try:
        v = float(size.get(key))
    except (TypeError, ValueError):
        return None
    return v / 100.0 if math.isfinite(v) and v > 0 else None


def stage_fraction(stage):
    """How far through the current stage, 0..1."""
    if stage.get('source') == 'gdd':
        done, left = stage.get('gdd_in_stage'), stage.get('gdd_left')
    else:
        done, left = stage.get('day_in_stage'), stage.get('days_left')
    if left is None or done is None:
        return 1.0          # open-ended stage (or uncountable): hold its size
    total = done + left
    if total <= 0:
        return 1.0
    return min(1.0, max(0.0, float(done) / total))


def _dimension(stages, index, fraction, key, mature, seedling):
    """(metres now, largest metres over the run, came from the program)."""
    n = len(stages)
    ends, from_program, carried = [], [], None
    for k, st in enumerate(stages, start=1):
        own = _program_cm(st, key)
        if own is not None:
            carried = own
        if carried is not None:
            ends.append(carried)
            from_program.append(True)
        else:
            ends.append(seedling + (mature - seedling) * _smoothstep(k / n))
            from_program.append(False)
    start = ends[index - 2] if index > 1 else seedling
    end = ends[index - 1]
    value = start + (end - start) * _smoothstep(fraction)
    sized = [e for e, p in zip(ends, from_program) if p]
    return value, (max(sized) if sized else mature), from_program[index - 1]


def size_of(stage, stages, form):
    """Stage payload + effective stage list -> size dict, or None if unknowable."""
    state = stage.get('state')
    if state not in ('running', 'past_end') or not stages:
        return None
    n = len(stages)
    if state == 'past_end':
        index, fraction = n, 1.0
    else:
        try:
            index = min(n, max(1, int(stage.get('index'))))
        except (TypeError, ValueError):
            return None
        fraction = stage_fraction(stage)
    mh, mw, sh, sw = FORMS[form]
    h, max_h, h_prog = _dimension(stages, index, fraction, 'height_cm', mh, sh)
    w, max_w, _w_prog = _dimension(stages, index, fraction, 'width_cm', mw, sw)
    return {'basis': 'program' if h_prog else 'form_default',
            'height_m': round(h, 3), 'width_m': round(w, 3),
            'mature_height_m': round(max_h, 3), 'mature_width_m': round(max_w, 3)}


def rect_of(row, layout=None):
    """Rectangle the rows are laid in -> {center, angle_deg, length_m, width_m}, or None.

    `angle_deg` is the row direction, counter-clockwise from east, in [0, 180):
    the stored direction, else the LONG side of the minimum rotated rectangle.
    """
    frame = plot_layout.frame(row, layout)
    if not frame:
        return None
    return {k: frame[k] for k in ('center', 'angle_deg', 'length_m', 'width_m')}


def _arrangement(dims, layout, mode, spacing_cm):
    """Rows/plants for drawing. `spacing_cm` is the automatic spacing."""
    cap = plot_layout.count(dims, layout, default_spacing_cm=spacing_cm)
    plant_cm = cap['plant_spacing_cm']
    out = {'mode': mode,
           'plant_spacing_m': plant_cm / 100.0,
           'rows': cap['rows_possible'],
           'plants_per_row': cap['plants_per_row'],
           'total_plants': cap['total_plants']}
    layout = layout or {}
    if 'count_length_m' in dims:
        # Turned rows: the client's grid spans the whole box and clips to the outline.
        out['cells_per_row'] = int(max(
            dims['length_m'] * 100.0 - 2 * layout.get('margin_cm', 0), 0) // plant_cm)
    if 'bed_pitch_cm' in layout:
        out['bed_pitch_m'] = layout['bed_pitch_cm'] / 100.0
        out['rows_per_bed'] = layout['rows_per_bed']
        out['row_spacing_m'] = out['bed_pitch_m'] / layout['rows_per_bed']
    else:
        out['row_spacing_m'] = layout.get('row_spacing_cm', plant_cm) / 100.0
    if layout.get('margin_cm'):
        out['margin_m'] = layout['margin_cm'] / 100.0
    return out


def visual_for(row, item, program_row, layout=_STORED):
    """One plot -> visual dict, or None when nothing is to be drawn.

    `item` is that plot's `plot_context.to_dict()` result; its `stage` is reused.
    `layout` defaults to the stored one; the editor preview passes an unsaved one.
    """
    # Facility plots derive the WHOLE facility outline from `geometry_of()`.
    if not row.has_own_geometry():
        return None
    if (row.kind or 'vegetation') != 'vegetation':
        return None
    if not item.get('active') or item.get('planned'):
        return None
    stage = item.get('stage') or {}
    if stage.get('state') == 'not_started':
        return None

    if layout is _STORED:
        layout = plot_layout.of(row)
    frame = plot_layout.frame(row, layout)
    if not frame:
        return None
    rect = {k: frame[k] for k in ('center', 'angle_deg', 'length_m', 'width_m')}

    size = None
    form = None
    if stage and program_row is not None:
        from aot.space.plot_context import effective_stages
        form = form_of(row.subject, program_row.name, program_row.subject)
        size = size_of(stage, effective_stages(row, program_row), form)
    if size is None:
        # No size is invented. With an entered plant spacing the positions are
        # known, so the client marks them flat on the ground.
        if layout and 'plant_spacing_cm' in layout:
            arrangement = _arrangement(frame, layout, 'rows', None)
        else:
            arrangement = {'mode': 'cover'}
        return {'basis': 'none', 'form': None, 'height_m': None, 'width_m': None,
                'mature_height_m': None, 'mature_width_m': None,
                'arrangement': arrangement, 'rect': rect}

    mode = _MODES.get(form, 'rows')
    if mode == 'cover' and layout and (
            'plant_spacing_cm' in layout or 'bed_pitch_cm' in layout):
        mode = 'rows'
    if mode == 'cover':
        arrangement = {'mode': mode}
    else:
        arrangement = _arrangement(frame, layout, mode,
                                   round(size['mature_width_m'] * 100.0, 1))
    out = {'form': form, 'arrangement': arrangement, 'rect': rect}
    out.update(size)
    return out


def _axis_bases(stage, stages, key):
    """(basis of today's value, basis of the mature value) for one dimension."""
    sized = [_program_cm(st, key) is not None for st in stages]
    if stage.get('state') == 'past_end':
        index = len(stages)
    else:
        index = min(len(stages), max(1, int(stage.get('index'))))
    name = lambda hit: 'program' if hit else 'form_default'    # noqa: E731
    return name(any(sized[:index])), name(any(sized))


def facts_for(row, item, program_row):
    """Plant count and size of one plot for the AI tools, or None.

    -> {'capacity': plot_layout.count() result + `count_basis`, or None,
        'size': {'today': {...}, 'mature': {...}}, or None}
    Everything is taken from `visual_for`, so the numbers are the ones the map
    draws. `count_basis` is 'saved_layout' when a person entered the plant
    spacing; otherwise plants were spaced at the mature width and it is
    'auto_program_width' or 'auto_form_default'.
    """
    vis = visual_for(row, item, program_row)
    if vis is None:
        return None
    size = None
    width_mature = None
    if vis['basis'] != 'none':
        from aot.space.plot_context import effective_stages
        stage = item.get('stage') or {}
        stages = effective_stages(row, program_row)
        h_now, h_max = _axis_bases(stage, stages, 'height_cm')
        w_now, width_mature = _axis_bases(stage, stages, 'width_cm')

        def cm(prefix, h_basis, w_basis):
            return {'height_cm': int(round(vis[prefix + 'height_m'] * 100)),
                    'width_cm': int(round(vis[prefix + 'width_m'] * 100)),
                    'height_basis': h_basis, 'width_basis': w_basis}
        size = {'today': cm('', h_now, w_now),
                'mature': cm('mature_', h_max, width_mature)}

    cap = None
    if vis['arrangement'].get('total_plants') is not None:
        layout = plot_layout.of(row)
        saved = 'plant_spacing_cm' in (layout or {})
        spacing = (round(vis['mature_width_m'] * 100.0, 1)
                   if vis['mature_width_m'] is not None else None)
        cap = plot_layout.count(plot_layout.frame(row, layout), layout,
                                default_spacing_cm=spacing)
        if cap and saved:
            cap['count_basis'] = 'saved_layout'
        elif cap and cap['total_plants']:
            cap['count_basis'] = 'auto_' + (
                'program_width' if width_mature == 'program' else 'form_default')
        else:
            cap = None      # "0 plants" at a spacing nobody chose says nothing
    return {'capacity': cap, 'size': size}


def attach(rows, items, programs):
    """Add `visual` to the list items that have something to draw, in place.

    `programs` is the `{program_uuid: GeoProgram}` cache `to_dict` already
    filled, so no program is read again. A plot that fails is left without
    `visual`; it must not take the list response down with it.
    """
    for row, item in zip(rows, items):
        try:
            vis = visual_for(row, item,
                             programs.get(getattr(row, 'program_uuid', None)))
        except Exception:                                   # noqa: BLE001
            logger.warning('plot visual failed for %s', item.get('unique_id'),
                           exc_info=True)
            continue
        if vis is not None:
            item['visual'] = vis
    return items
