# coding=utf-8
"""선택형 옵션에 온 이름 → 설정 화면이 저장하는 값. 옵션을 쓰는 모든 도구가 여기 하나만 부른다.

실행 쪽(데몬·위젯)은 id 만 읽는다. 이름이 글자 그대로 저장되면 오류 없이 연결이 빠진 채
돌기 때문에(2026-12-25: 통합환경제어의 연동 시설, 타이머 위젯의 출력), 이름은 저장 전에
풀고 **못 찾거나 여럿이면 거절**한다. 비슷한 이름으로 대신 고르지 않는다 — 한 번 저장되면
계속 그 장치를 움직이는 값이라, 대화 대상을 찾는 `domain/targets` 보다 엄격하다.

고를 수 있는 값은 웹 설정 폼(`form_options/Custom_Options.html`)과 같은 함수로 만든다.
"""
import difflib
import re

from aot.tools.name_key import name_key

#: 이름을 풀거나 목록과 맞춰 보는 옵션 종류.
HANDLED_TYPES = frozenset((
    'select', 'select_device', 'select_multi_device', 'select_channel',
    'select_measurement', 'select_measurement_channel', 'select_multi_measurement',
    'select_bay', 'select_custom_choices'))
#: 이름이 올 수 없는 종류 — 배율(숫자)과, AI 가 쓰지 않는 입력 액션 전용 칸.
NOT_NAMES = frozenset(('select_scale', 'select_measurement_from_this_input'))

_MULTI = ('select_multi_device', 'select_multi_measurement')
_UUID = re.compile(r'^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$', re.I)
_SPLIT = re.compile(r'[,/:>|()\[\]]+')
_LIST_CAP = 8


class _Choice(object):
    """고를 수 있는 값 하나. owner=(장치 id, 이름들), details=그 안의 채널·측정 (id, 이름들)."""

    __slots__ = ('value', 'label', 'owner_id', 'owner_names', 'detail_ids',
                 'detail_names', 'own_names')

    def __init__(self, value, label, owner_id, owner_names, detail_ids=(),
                 detail_names=(), own_names=()):
        self.value, self.label = value, str(label)
        self.owner_id = owner_id
        self.owner_names = [n for n in owner_names if n]
        self.detail_ids = set(detail_ids)
        self.detail_names = [str(n) for n in detail_names if n]
        # 사람이 붙인 채널·측정 이름 — 장치 이름 없이도 통한다.
        self.own_names = [n for n in own_names if n]


def _key(text):
    """비교 열쇠. 구분 기호는 '|' 로 남긴다 — '3/1' 과 '31' 이 같아지면 안 된다."""
    return '|'.join(k for k in (name_key(p) for p in _SPLIT.split(str(text or ''))) if k)


def _aliases():
    """{대상 id: [사용자가 등록한 다른 이름]} — 표가 아직 없으면 빈 dict."""
    out = {}
    try:
        from aot.databases.models import TargetAlias
        for row in TargetAlias.query.all():
            out.setdefault(row.target_id, []).append(row.alias)
    except Exception:                                       # noqa: BLE001
        pass
    return out


# ── 고를 수 있는 값 ──────────────────────────────────────────────────────────

def _device_choices(opt):
    """select_device — 폼과 같은 표·같은 거르개."""
    from aot.databases import models as M
    tables = {'Input': M.Input, 'Output': M.Output, 'PID': M.PID, 'Trigger': M.Trigger,
              'Camera': M.Camera, 'Function': M.CustomController,
              'Conditional': M.Conditional, 'Map': M.GeoMap,
              'GeoFacility': M.GeoFacility, 'Method': M.Method}
    alias = _aliases()
    flt = opt.get('filter')
    out = []
    for source in opt.get('options_select') or ():
        if source == 'GeoScope':
            from aot.aot_flask.routes_dashboard import _geo_scope_choices
            for m in _geo_scope_choices():
                out.append(_Choice(m['unique_id'], m['name'], m['unique_id'],
                                   [m['name']] + alias.get(m['unique_id'], [])))
                for s in m['sites']:
                    out.append(_Choice(
                        s['unique_id'], '%s / %s' % (m['name'], s['name']), m['unique_id'],
                        [m['name']], {s['unique_id']}, [s['name']],
                        [s['name']] + alias.get(s['unique_id'], [])))
            continue
        model = tables.get(source)
        if model is None:
            continue
        for row in model.query.all():
            if flt and getattr(row, flt['key'], None) != flt['value']:
                continue
            ids = {row.unique_id}
            if source == 'GeoFacility' and row.shape_uuid:
                ids.add(row.shape_uuid)      # 시설은 도형 id 로도 불린다
            names = [row.name]
            for i in ids:
                names += alias.get(i, [])
            out.append(_Choice(row.unique_id, row.name or row.unique_id, row.unique_id,
                               names, ids))
    return out


def _multi_device_choices(opt):
    """select_multi_device — 출력은 채널마다 하나(0번은 장치 id, 나머지는 id::채널)."""
    from aot.databases.models import Output, OutputChannel
    sources = [s for s in opt.get('options_select') or () if s != 'Output']
    out = _device_choices({'options_select': sources})
    if 'Output' in (opt.get('options_select') or ()):
        alias = _aliases()
        names = {o.unique_id: o.name for o in Output.query.all()}
        for ch in OutputChannel.query.order_by(OutputChannel.channel).all():
            if ch.output_id not in names:
                continue
            out.append(_channel_choice(
                ch.output_id if ch.channel == 0 else '%s::%s' % (ch.output_id, ch.channel),
                ch.output_id, names[ch.output_id], alias, ch))
    return out


def _channel_choice(value, owner_id, owner, alias, channel=None, measurement=None,
                    measure_names=()):
    ids, details, own = set(), [], []
    if channel is not None:
        ids.add(channel.unique_id)
        details += [channel.name, 'CH%s' % channel.channel]
        own.append(channel.name)
    if measurement is not None:
        ids.add(measurement.unique_id)
        details += [measurement.name, measurement.measurement] + list(measure_names)
        own.append(measurement.name)
        if channel is None:
            details.append('CH%s' % measurement.channel)
    shown = next((str(d) for d in details if d), '')
    if channel is None and measurement is not None:
        shown = ' '.join(str(x) for x in (measurement.name or measurement.measurement,
                                          'CH%s' % measurement.channel) if x)
    elif channel is not None and channel.name:
        shown = '%s (CH%s)' % (channel.name, channel.channel)
    return _Choice(value, '%s / %s' % (owner, shown) if shown else owner, owner_id,
                   [owner] + alias.get(owner_id, []), ids, details, own)


def _measured_choices(opt):
    """select_channel·select_measurement·select_measurement_channel·select_multi_measurement."""
    from aot.aot_flask.utils import utils_general as U
    from aot.databases import models as M
    from aot.utils.outputs import parse_output_information
    from aot.utils.system_pi import add_custom_measurements, add_custom_units
    sources = set(opt.get('options_select') or ())
    units = add_custom_units(M.Unit.query.all())
    meas = add_custom_measurements(M.Measurement.query.all())
    found = []
    if 'Input' in sources:
        found += U.choices_inputs(M.Input.query.all(), units, meas)
    if 'Function' in sources:
        found += U.choices_functions(M.CustomController.query.all(), units, meas)
    if 'PID' in sources:
        found += U.choices_pids(M.PID.query.all(), units, meas)
    if any(s.startswith('Output') for s in sources):
        outputs, kinds = M.Output.query.all(), parse_output_information()
        if 'Output' in sources:
            found += U.choices_outputs(outputs, M.OutputChannel, kinds, units, meas)
        if 'Output_PWM' in sources:
            found += U.choices_outputs_pwm(outputs, M.OutputChannel, kinds, units, meas)
        if 'Output_Channels' in sources:
            found += U.choices_outputs_channels(outputs, M.OutputChannel.query.all(), kinds)
        want = {'Output_Channels_Measurements': None,
                'Output_PWM_Channels_Measurements': 'pwm',
                'Output_Value_Channels_Measurements': 'value'}
        if sources & set(want):
            every = U.choices_outputs_channels_measurements(
                outputs, M.OutputChannel, kinds, units, meas)
            for source in sources & set(want):
                found += [c for c in every if want[source] is None
                          or want[source] in (c.get('types') or ())]
    alias = _aliases()
    owners = {r.unique_id: r.name for model in (M.Input, M.Output, M.PID, M.CustomController)
              for r in model.query.all()}
    measurements = {r.unique_id: r for r in M.DeviceMeasurements.query.all()}
    channels = {r.unique_id: r for r in M.OutputChannel.query.all()}
    out, seen = [], set()
    for c in found:
        if c['value'] in seen:
            continue
        seen.add(c['value'])
        ids = c['value'].split(',')
        row = next((measurements[i] for i in ids[1:] if i in measurements), None)
        shown = (meas.get(row.measurement) or {}).get('name') if row is not None else None
        out.append(_channel_choice(
            c['value'], ids[0], owners.get(ids[0]) or c['item'], alias,
            next((channels[i] for i in ids[1:] if i in channels), None), row,
            [shown] if shown else []))
    if 'Tag' in sources:
        for t in M.NoteTags.query.all():
            out.append(_Choice('%s,tag' % t.unique_id, t.name, t.unique_id, [t.name]))
    return out


def _bay_choices(facility_id):
    from aot.databases.models import GeoFacility
    from aot.space.facility_bays import compute_bay_slices, spec_from_row
    fac = GeoFacility.query.filter_by(unique_id=facility_id).first() if facility_id else None
    if fac is None:
        return None
    return [_Choice(s['id'], s.get('name') or s['id'], s['id'], [s.get('name'), s['id']])
            for s in compute_bay_slices(spec_from_row(fac)) or [] if s.get('id')]


# ── 맞추기 ───────────────────────────────────────────────────────────────────

def _matches(choices, text):
    """text 가 가리키는 선택지들. 이름이 정확히 같은 것만(띄어쓰기·대소문자·기호는 무시)."""
    head, _, rest = text.partition(',')
    head, rest = head.strip(), rest.strip()
    owned = [c for c in choices if c.owner_id == head or head in c.detail_ids]
    if owned:                                # '장치 id' 또는 '장치 id,채널 이름'
        want = _key(rest)
        return [c for c in owned if not rest or rest in c.detail_ids
                or want in {_key(n) for n in c.detail_names}]
    key = _key(text)
    if not key:
        return []

    def names(c, sep):
        return {_key(o) + sep + _key(d) for o in c.owner_names for d in c.detail_names}
    hit = [c for c in choices if key in {_key(n) for n in c.owner_names + c.own_names}
           or key in names(c, '|')]
    # '밸브 서쪽'처럼 띄어 쓴 것은 열쇠에서 붙는다 — 이름 그대로인 것이 없을 때만 본다.
    return hit or [c for c in choices if key in names(c, '')]


def _visible(choices):
    """그룹 밖 대상은 거절 문구에 이름을 싣지 않는다."""
    from aot.aot_flask.access import write_scope
    return [c for c in choices if write_scope.allows(c.owner_id)]


def _listing(choices, text=None):
    labels = list(dict.fromkeys(c.label for c in choices))
    if text and len(labels) > _LIST_CAP:
        near = difflib.get_close_matches(text, labels, n=_LIST_CAP, cutoff=0.3)
        labels = near or labels
    more = len(labels) - _LIST_CAP
    return '; '.join(labels[:_LIST_CAP]) + (' (+%d more)' % more if more > 0 else '')


def _pick(choices, value):
    """(저장할 값, 문제). 문제가 없으면 None."""
    text = str(value).strip()
    if any(c.value == text for c in choices):
        return text, None
    hit = _matches(choices, text)
    if len(hit) > 1:
        # 같은 이름 중 이 사람이 다룰 수 있는 것이 하나면 그것이다.
        hit = _visible(hit) or hit
    if len(hit) == 1:
        return hit[0].value, None
    if hit:
        shown = _visible(hit)
        return value, "'%s' matches more than one%s — name one exactly or give its id" % (
            text, ': ' + _listing(shown) if shown else '')
    shown = _visible(choices)
    return value, "has no choice '%s'%s" % (
        text, ' (choices: %s)' % _listing(shown, text) if shown
        else ' (nothing to choose from here yet)')


def _is_ids(text):
    parts = [p.strip() for p in str(text).split(',')]
    return all(_UUID.match(p) for p in parts)


def _measured(kind, choices, value):
    text = str(value).strip()
    parts = [p.strip() for p in text.split(',')]
    if len(parts) > 1 and _is_ids(text):
        if kind == 'select_measurement_channel':
            return ','.join(parts), None     # 짝이 맞는지는 _option_value_problem 이 본다
        if kind == 'select_channel' and len(parts) == 3:
            parts = [parts[0], parts[2]]     # 상세 조회의 output_select_value
        text = ','.join(parts)
        if kind != 'select_channel' and not any(c.value == text for c in choices):
            # 폼에 안 보이는 측정(꺼 둔 채널 등)도 실제로 있으면 받는다.
            from aot.databases.models import DeviceMeasurements
            if DeviceMeasurements.query.filter_by(
                    device_id=parts[0], unique_id=parts[1]).first() is not None:
                return text, None
    return _pick(choices, text)


def _fixed(options, value):
    """정해진 선택지(값, 표시 이름) — 표시 이름으로 와도 값으로 바꾼다. 못 찾으면 그대로."""
    pairs = [(o[0], o[1] if len(o) > 1 else o[0]) if isinstance(o, (list, tuple)) and o
             else (o, o) for o in options or ()]
    if any(value == v or str(value) == str(v) for v, _ in pairs):
        return value, True
    hit = [v for v, label in pairs if _key(value) and _key(label) == _key(value)]
    return (hit[0], True) if len(hit) == 1 else (value, not pairs)


def resolve_options(spec, values, stored=None):
    """옵션 값들의 이름을 저장 형태로 바꾼다 → (바꾼 dict, {옵션 id: 문제}).

    spec: {옵션 id: 모듈의 옵션 정의}. 정의에 없는 키와 이름이 올 수 없는 종류는 그대로 둔다.
    stored: 지금 저장된 옵션 — 구역 칸이 연동 시설을 찾을 때 쓴다."""
    out, bad, cache = dict(values), {}, {}

    def choices(build, opt):
        k = (build, tuple(opt.get('options_select') or ()), str(opt.get('filter')))
        if k not in cache:
            cache[k] = build(opt)
        return cache[k]

    # 구역은 시설 칸이 풀린 뒤에 본다.
    for key in sorted(values, key=lambda k: (spec.get(k) or {}).get('type') == 'select_bay'):
        opt, value = spec.get(key) or {}, values[key]
        kind = opt.get('type')
        if value in (None, '', []) or (kind not in HANDLED_TYPES
                                       and not opt.get('id_list_of')):
            continue
        if kind == 'select':
            out[key], _ = _fixed(opt.get('options_select'), value)
            continue
        if kind == 'select_custom_choices':
            listed = (stored or {}).get(key + '_choices')
            out[key], ok = _fixed(listed, value)
            if not ok:
                bad[key] = "must be one of: %s" % ', '.join(str(c[-1]) for c in listed[:20])
            continue
        if kind == 'select_bay':
            source = opt.get('bay_source_option', 'geo_facility_id')
            if source in bad:
                continue
            bays = _bay_choices(out.get(source) or (stored or {}).get(source))
            if bays is None:
                bad[key] = 'needs %s to be set to a facility first' % source
            else:
                out[key], why = _pick(bays, value)
                if why:
                    bad[key] = why
            continue
        if opt.get('id_list_of'):
            build, many = _device_choices, True
            opt = {'options_select': opt['id_list_of']}
            items = value if isinstance(value, (list, tuple)) else str(value).split(',')
            items = [i for i in items if str(i).strip()]
        else:
            many = kind in _MULTI
            build = (_device_choices if kind == 'select_device' else
                     _multi_device_choices if kind == 'select_multi_device' else
                     _measured_choices)
            items = list(value) if many and isinstance(value, (list, tuple)) else [value]
        got = []
        for item in items:
            if not isinstance(item, (str, int, float)) or isinstance(item, bool):
                bad[key] = 'expects a name or id'
                break
            listed = choices(build, opt)
            v, why = (_measured(kind, listed, item) if build is _measured_choices
                      else _pick(listed, item))
            if why:
                bad[key] = why
                break
            got.append(v)
        else:
            out[key] = (got if kind in _MULTI else
                        ','.join(dict.fromkeys(got)) if many else got[0])
    return out, bad
