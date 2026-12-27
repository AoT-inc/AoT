# coding=utf-8
"""Validate a device panel spec against the device's capability list (design §3.3).

Every write path (web editor, later AI) goes through `validate_spec`. It returns **all** errors
in one list so an author (person or AI) can fix them in one round, and a normalized spec with
`device_module` and `capability_hash` set by the server -- the hash in the input is ignored.

Rules in short: known keys only, known component types, every referenced value / action / action
argument exists in the capability list and has a compatible kind, plain-text labels (no markup),
and hard size caps. No HTML, CSS or script can be stored because no key accepts them.

Error messages are fixed English strings with a stable `code`: this is a developer-facing check
(JSON editor, AI authoring), not end-user copy.

@phase active
@stability experimental
"""
import json

from aot.utils.device_panel.capabilities import ID_RE

SPEC_VERSION = 1
MAX_SECTIONS = 12
MAX_COMPONENTS = 40
MAX_SPEC_BYTES = 16 * 1024
MAX_LABEL = 40

_TOP_KEYS = {'spec', 'device_module', 'capability_hash', 'action_hashes', 'title', 'sections'}
_SECTION_KEYS = {'id', 'span', 'compact', 'title', 'components'}

#: type -> (allowed keys besides `type`, required keys)
_COMPONENTS = {
    'number': ({'value', 'label', 'decimals'}, {'value'}),
    'text_value': ({'value', 'label'}, {'value'}),
    'state': ({'value', 'label'}, {'value'}),
    'gauge': ({'value', 'label', 'warn_below', 'alarm_below'}, {'value'}),
    'freshness': ({'of', 'label'}, {'of'}),
    'map': ({'value', 'label', 'trail', 'work_paths'}, {'value'}),
    'ref_select': ({'ref', 'bind_arg', 'label'}, {'ref', 'bind_arg'}),
    'action': ({'action', 'label'}, {'action'}),
}

#: component type -> value kinds it can show
_KINDS = {
    'number': ('number',),
    'text_value': ('text', 'enum'),
    'state': ('bool',),
    'gauge': ('number',),
    'map': ('geo_point',),
}


class _Errors:
    def __init__(self):
        self.items = []

    def add(self, path, code, message):
        self.items.append({'path': path, 'code': code, 'message': message})


def _plain_text(value, path, errors, what='label'):
    if not isinstance(value, str):
        errors.add(path, 'bad_type', '%s must be text' % what)
        return False
    if len(value) > MAX_LABEL:
        errors.add(path, 'too_long', '%s is longer than %d characters' % (what, MAX_LABEL))
        return False
    if '<' in value or '>' in value or '\x00' in value:
        errors.add(path, 'markup', '%s must be plain text (no < or >)' % what)
        return False
    return True


def _check_keys(obj, allowed, path, errors):
    for key in obj:
        if key not in allowed:
            errors.add('%s.%s' % (path, key) if path else key, 'unknown_key',
                       'unknown key "%s"' % key)


def _number(value, path, errors, low=None, high=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        errors.add(path, 'bad_type', 'must be a number')
        return False
    if (low is not None and value < low) or (high is not None and value > high):
        errors.add(path, 'out_of_range', 'must be between %s and %s' % (low, high))
        return False
    return True


def validate_spec(spec, caps):
    """-> (errors list, normalized spec or None). `caps` is a `Capabilities`."""
    errors = _Errors()
    if not isinstance(spec, dict):
        errors.add('', 'bad_type', 'the panel must be a JSON object')
        return errors.items, None
    try:
        size = len(json.dumps(spec, ensure_ascii=False).encode('utf-8'))
    except (TypeError, ValueError):
        errors.add('', 'bad_type', 'the panel is not valid JSON data')
        return errors.items, None
    if size > MAX_SPEC_BYTES:
        errors.add('', 'too_big', 'the panel is larger than %d KB' % (MAX_SPEC_BYTES // 1024))
        return errors.items, None

    _check_keys(spec, _TOP_KEYS, '', errors)
    if spec.get('spec') != SPEC_VERSION:
        errors.add('spec', 'bad_version', '"spec" must be %d' % SPEC_VERSION)
    if 'device_module' in spec and spec['device_module'] != caps.device_module:
        errors.add('device_module', 'wrong_device', 'this panel is for another device type')
    if 'title' in spec:
        _plain_text(spec['title'], 'title', errors, 'title')

    sections = spec.get('sections')
    if not isinstance(sections, list) or not sections:
        errors.add('sections', 'bad_type', '"sections" must be a non-empty list')
        sections = []
    if len(sections) > MAX_SECTIONS:
        errors.add('sections', 'too_many', 'at most %d sections' % MAX_SECTIONS)

    refs_bound = {}          # (action, arg) -> True when a ref_select binds it
    action_components = []   # (path, action id)
    total = 0
    seen_sections = set()
    for si, section in enumerate(sections[:MAX_SECTIONS]):
        spath = 'sections[%d]' % si
        if not isinstance(section, dict):
            errors.add(spath, 'bad_type', 'a section must be an object')
            continue
        _check_keys(section, _SECTION_KEYS, spath, errors)
        sid = section.get('id')
        if not isinstance(sid, str) or not ID_RE.match(sid):
            errors.add(spath + '.id', 'bad_id', 'section id must match [a-z0-9_]{1,40}')
        elif sid in seen_sections:
            errors.add(spath + '.id', 'duplicate', 'duplicate section id')
        else:
            seen_sections.add(sid)
        if not (isinstance(section.get('span'), int) and not isinstance(section.get('span'), bool)
                and 1 <= section['span'] <= 12):
            errors.add(spath + '.span', 'out_of_range', '"span" must be an integer 1-12')
        if 'compact' in section and not isinstance(section['compact'], bool):
            errors.add(spath + '.compact', 'bad_type', '"compact" must be true or false')
        if 'title' in section:
            _plain_text(section['title'], spath + '.title', errors, 'title')
        components = section.get('components')
        if not isinstance(components, list):
            errors.add(spath + '.components', 'bad_type', '"components" must be a list')
            continue
        for ci, comp in enumerate(components):
            total += 1
            if total > MAX_COMPONENTS:
                if total == MAX_COMPONENTS + 1:
                    errors.add(spath, 'too_many', 'at most %d components' % MAX_COMPONENTS)
                continue
            _component(comp, '%s.components[%d]' % (spath, ci), caps, errors,
                       refs_bound, action_components)

    for path, action_id in action_components:
        action = caps.action(action_id)
        if action is None:
            continue
        for arg, definition in (action.get('args') or {}).items():
            if definition.get('type') == 'ref' and definition.get('required') \
                    and (action_id, arg) not in refs_bound:
                errors.add(path, 'arg_unbound',
                           'action "%s" needs a ref_select bound to "%s.%s"'
                           % (action_id, action_id, arg))

    if errors.items:
        return errors.items, None
    out = {
        'spec': SPEC_VERSION,
        'device_module': caps.device_module,
        'capability_hash': caps.hash,
        'sections': sections,
    }
    if 'title' in spec:
        out['title'] = spec['title']
    # Server-set, like capability_hash: the definition of each bound action at save time.
    from aot.utils.device_panel.state import spec_action_hashes
    out['action_hashes'] = spec_action_hashes(out, caps)
    return [], out


def _value_ref(comp, key, path, caps, errors):
    value_id = comp.get(key)
    if not isinstance(value_id, str) or not ID_RE.match(value_id):
        errors.add('%s.%s' % (path, key), 'bad_id', '"%s" must be a value id' % key)
        return None
    value = caps.value(value_id)
    if value is None:
        errors.add('%s.%s' % (path, key), 'unknown_value',
                   'the device has no value "%s"' % value_id)
    return value


def _component(comp, path, caps, errors, refs_bound, action_components):
    if not isinstance(comp, dict):
        errors.add(path, 'bad_type', 'a component must be an object')
        return
    ctype = comp.get('type')
    if ctype not in _COMPONENTS:
        errors.add(path + '.type', 'unknown_type', 'unknown component type')
        return
    allowed, required = _COMPONENTS[ctype]
    _check_keys(comp, allowed | {'type'}, path, errors)
    for key in required:
        if key not in comp:
            errors.add('%s.%s' % (path, key), 'missing', '"%s" is required' % key)
    if 'label' in comp:
        _plain_text(comp['label'], path + '.label', errors)

    if ctype in _KINDS:
        value = _value_ref(comp, 'value', path, caps, errors) if 'value' in comp else None
        if value is not None and value['kind'] not in _KINDS[ctype]:
            errors.add(path + '.value', 'kind_mismatch',
                       '"%s" shows %s values, "%s" is %s'
                       % (ctype, '/'.join(_KINDS[ctype]), value['id'], value['kind']))
        if ctype == 'gauge' and value is not None and not value.get('range'):
            errors.add(path + '.value', 'no_range', 'the gauge needs a value with a known range')
        if ctype == 'number' and 'decimals' in comp:
            _number(comp['decimals'], path + '.decimals', errors, 0, 6)
        if ctype == 'gauge':
            for key in ('warn_below', 'alarm_below'):
                if key in comp:
                    _number(comp[key], '%s.%s' % (path, key), errors)
        if ctype == 'map':
            if 'trail' in comp:
                _number(comp['trail'], path + '.trail', errors, 0, 500)
            if 'work_paths' in comp and not isinstance(comp['work_paths'], bool):
                errors.add(path + '.work_paths', 'bad_type', '"work_paths" must be true or false')
    elif ctype == 'freshness':
        if 'of' in comp:
            _value_ref(comp, 'of', path, caps, errors)
    elif ctype == 'action':
        action_id = comp.get('action')
        if isinstance(action_id, str):
            if caps.action(action_id) is None:
                errors.add(path + '.action', 'unknown_action',
                           'the device has no action "%s"' % action_id)
            else:
                action_components.append((path, action_id))
        elif 'action' in comp:
            errors.add(path + '.action', 'bad_id', '"action" must be an action id')
    elif ctype == 'ref_select':
        bind = comp.get('bind_arg')
        if isinstance(bind, str) and '.' in bind:
            action_id, _, arg = bind.partition('.')
            action = caps.action(action_id)
            definition = ((action or {}).get('args') or {}).get(arg)
            if definition is None or definition.get('type') != 'ref':
                errors.add(path + '.bind_arg', 'unknown_arg',
                           '"%s" is not a ref argument of an action of this device' % bind)
            elif comp.get('ref') != definition.get('ref'):
                errors.add(path + '.ref', 'ref_mismatch',
                           'this argument takes "%s"' % definition.get('ref'))
            else:
                refs_bound[(action_id, arg)] = True
        elif 'bind_arg' in comp:
            errors.add(path + '.bind_arg', 'bad_id', '"bind_arg" must look like "action.arg"')
