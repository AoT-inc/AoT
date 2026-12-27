"""Structured Conditional rules (B plan, 2026-11-28).

An AI never writes Conditional Python. It sends a rule (conditions joined by
all/any, then/else actions) in ``configure.function_create`` params; this module
checks it, creates the ConditionalConditions / Actions rows and generates the
Conditional statement from a fixed template. Only ids, comparison operators and
numbers reach the generated code — no free text.

The rule is kept in custom_options[RULE_KEY] together with a hash of the
generated statement. If a person edits the code in the web editor the hash no
longer matches and the function is treated as hand-written code.
"""
import hashlib
import json
import logging
import math

logger = logging.getLogger(__name__)

RULE_KEY = '__aot_rule__'
RULE_VERSION = 1
MARKER = '# AOT-RULE v1'

MAX_CONDITIONS = 10
MAX_ACTIONS = 10
MAX_AGE_LIMIT = 7 * 86400

_MEASUREMENT_TYPES = ('measurement', 'measurement_past_average', 'measurement_past_sum')
_NUMERIC_TYPES = _MEASUREMENT_TYPES + ('output_duration_on', 'sun_event_countdown')
CONDITION_TYPES = _NUMERIC_TYPES + ('output_state', 'controller_status', 'sun_state')
_OPS = ('>', '>=', '<', '<=', '==', '!=')

# Actions a rule may run. Shell commands, system shutdown/restart, Python
# execution, MQTT, mail and webhooks stay out (decision 2026-11-28).
ALLOWED_ACTIONS = (
    'output_on_off', 'output_pwm', 'output_value', 'output_actuator_paired',
    'pid_setpoint', 'pid_pause', 'pid_resume', 'create_note',
)

# Compact format shown by find.device_types for conditional_conditional.
RULE_FORMAT = {
    'params': {'rule': {
        'match': 'all | any',
        'conditions': [
            {'type': 'measurement | measurement_past_average | measurement_past_sum',
             'measurement': 'device_id,measurement_id (detail.device select_value)',
             'op': ' | '.join(_OPS), 'value': 'number',
             'max_age': 'seconds; older/missing value = hold (no action); window for past_*',
             'band': 'optional hysteresis: once true, stays true until value-band (>) / value+band (<)'},
            {'type': 'output_state', 'output': 'output_id,channel_id', 'is': 'on | off'},
            {'type': 'output_duration_on', 'output': 'output_id,channel_id', 'op': '...', 'value': 'seconds'},
            {'type': 'controller_status', 'controller': 'function/PID id', 'is': 'true | false'},
            {'type': 'sun_state', 'is': 'day | night',
             'start_offset_minutes': 'optional', 'end_offset_minutes': 'optional'},
            {'type': 'sun_event_countdown', 'event': 'sunrise | sunset | ...',
             'offset_minutes': 'optional', 'op': '...', 'value': 'seconds until event'},
        ],
        'then': [{'type': ' | '.join(ALLOWED_ACTIONS),
                  'options': 'that action\'s option keys (output = output_id,channel_id)'}],
        'else': ['same as then; optional'],
        'period': 'seconds between checks (>0)',
        'refractory': 'minimum seconds between two action runs; required >0 unless every measurement comparison has band>0',
        'fire': 'on_change (default: run a branch once when the result flips) | every_period',
    }},
    'notes': ('Missing or stale value in any condition = hold: no action that cycle. '
              'Created deactivated; activate with control.function_set.'),
}


# --------------------------------------------------------------------------- #
# validation
# --------------------------------------------------------------------------- #
def _num(v):
    if isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _output_channel(value):
    """Name, 'output_id,channel_id' or 3-part output_select_value → (output_id, channel_id)."""
    value, why = _by_name('select_channel', value, ('Output_Channels',))
    if why:
        return None, why
    parts = [p.strip() for p in str(value or '').split(',')]
    if len(parts) == 3 and all(parts):
        parts = [parts[0], parts[2]]
    if len(parts) != 2 or not all(parts):
        return None, "expects 'output_id,channel_id' (detail.device output_channels / output_select_value)"
    try:
        from aot.databases.models.output import OutputChannel
        ok = OutputChannel.query.filter_by(unique_id=parts[1], output_id=parts[0]).first() is not None
    except Exception:                                       # noqa: BLE001
        ok = True
    if not ok:
        return None, 'output channel %s is not a channel of output %s' % (parts[1], parts[0])
    return parts, None


def _by_name(kind, value, sources):
    """규칙 속 장치 이름 → 저장 형태(옵션과 같은 해석기). (값, 문제)."""
    if not isinstance(value, str) or not value.strip():
        return value, None                   # 빠진 값은 각 검사가 말한다
    from aot.tools.option_names import resolve_options
    got, bad = resolve_options({'v': {'type': kind, 'options_select': sources}}, {'v': value})
    return got['v'], bad.get('v')


def _measurement(value):
    value, why = _by_name('select_measurement', value, ('Input', 'Function', 'Output', 'PID'))
    if why:
        return None, why
    parts = [p.strip() for p in str(value or '').split(',')]
    if len(parts) != 2 or not all(parts):
        return None, "expects 'device_id,measurement_id' (detail.device fields=[measurements] select_value)"
    try:
        from aot.databases.models import DeviceMeasurements
        row = DeviceMeasurements.query.filter_by(unique_id=parts[1]).first()
        ok = row is not None and row.device_id == parts[0]
    except Exception:                                       # noqa: BLE001
        ok = True
    if not ok:
        return None, 'measurement %s is not a measurement of device %s' % (parts[1], parts[0])
    return parts, None


def _controller_exists(cid):
    try:
        from aot.databases.models.controller import CustomController
        from aot.databases.models.function import Conditional, Trigger
        from aot.databases.models.pid import PID
        return any(M.query.filter_by(unique_id=cid).first() is not None
                   for M in (CustomController, Conditional, PID, Trigger))
    except Exception:                                       # noqa: BLE001
        return True


def _check_condition(i, c, errors):
    where = 'conditions[%d]' % i
    if not isinstance(c, dict):
        errors.append('%s must be an object' % where)
        return None
    ctype = c.get('type')
    if ctype not in CONDITION_TYPES:
        errors.append('%s.type must be one of: %s' % (where, ', '.join(CONDITION_TYPES)))
        return None
    allowed = {'type'}
    out = {'type': ctype}
    if ctype in _NUMERIC_TYPES:
        allowed |= {'op', 'value'}
        if c.get('op') not in _OPS:
            errors.append('%s.op must be one of: %s' % (where, ' '.join(_OPS)))
        val = _num(c.get('value'))
        if val is None:
            errors.append('%s.value must be a number' % where)
        out.update(op=c.get('op'), value=val)
    if ctype in _MEASUREMENT_TYPES:
        allowed |= {'measurement', 'max_age', 'band'}
        parts, why = _measurement(c.get('measurement'))
        if why:
            errors.append('%s.measurement %s' % (where, why))
        age = _num(c.get('max_age'))
        if age is None or age <= 0 or age > MAX_AGE_LIMIT or age != int(age):
            errors.append('%s.max_age is required: whole seconds, 1..%d' % (where, MAX_AGE_LIMIT))
        band = _num(c.get('band', 0))
        if band is None or band < 0:
            errors.append('%s.band must be a number >= 0' % where)
        elif band and c.get('op') in ('==', '!='):
            errors.append('%s.band works only with > >= < <=' % where)
        out.update(measurement=','.join(parts) if parts else None,
                   max_age=int(age) if age else None, band=band or 0.0)
    if ctype in ('output_state', 'output_duration_on'):
        allowed |= {'output'}
        parts, why = _output_channel(c.get('output'))
        if why:
            errors.append('%s.output %s' % (where, why))
        out['output'] = ','.join(parts) if parts else None
    if ctype == 'output_state':
        allowed |= {'is'}
        if c.get('is') not in ('on', 'off'):
            errors.append("%s.is must be 'on' or 'off'" % where)
        out['is'] = c.get('is')
    if ctype == 'controller_status':
        allowed |= {'controller', 'is'}
        cid, why = _by_name('select_device', c.get('controller'),
                            ('Function', 'Conditional', 'PID', 'Trigger'))
        cid = str(cid or '').strip()
        if why:
            errors.append('%s.controller %s' % (where, why))
        elif not cid or not _controller_exists(cid):
            errors.append('%s.controller must be an existing function/PID id' % where)
        is_ = c.get('is', True)
        if is_ not in (True, False, 'true', 'false'):
            errors.append('%s.is must be true or false' % where)
        out.update(controller=cid, is_=is_ in (True, 'true'))
    if ctype == 'sun_state':
        allowed |= {'is', 'start_offset_minutes', 'end_offset_minutes'}
        if c.get('is') not in ('day', 'night'):
            errors.append("%s.is must be 'day' or 'night'" % where)
        out['is'] = c.get('is')
        for k in ('start_offset_minutes', 'end_offset_minutes'):
            v = _num(c.get(k, 0))
            if v is None or v != int(v):
                errors.append('%s.%s must be whole minutes' % (where, k))
            out[k] = int(v or 0)
    if ctype == 'sun_event_countdown':
        allowed |= {'event', 'offset_minutes'}
        from aot.config import SUN_EVENTS
        events = [e[0] for e in SUN_EVENTS]
        if c.get('event') not in events:
            errors.append('%s.event must be one of: %s' % (where, ', '.join(events)))
        v = _num(c.get('offset_minutes', 0))
        if v is None or v != int(v):
            errors.append('%s.offset_minutes must be whole minutes' % where)
        out.update(event=c.get('event'), offset_minutes=int(v or 0))
    unknown = sorted(set(c) - allowed)
    if unknown:
        errors.append('%s has unknown key(s): %s' % (where, ', '.join(unknown)))
    return out


def _action_spec(action_type):
    from aot.utils.actions import parse_action_information
    info = parse_action_information().get(action_type) or {}
    return {o['id']: o for o in (info.get('custom_options') or [])
            if isinstance(o, dict) and o.get('id')
            and o.get('type') not in ('message', 'new_line', 'button')}


def _check_action(branch, i, a, errors):
    where = '%s[%d]' % (branch, i)
    if not isinstance(a, dict):
        errors.append('%s must be an object' % where)
        return None
    atype = a.get('type')
    if atype not in ALLOWED_ACTIONS:
        errors.append('%s.type must be one of: %s' % (where, ', '.join(ALLOWED_ACTIONS)))
        return None
    unknown = sorted(set(a) - {'type', 'options'})
    if unknown:
        errors.append('%s has unknown key(s): %s (put action settings in options)'
                      % (where, ', '.join(unknown)))
    opts = a.get('options') or {}
    if not isinstance(opts, dict):
        errors.append('%s.options must be an object' % where)
        return None
    spec = _action_spec(atype)
    from aot.tools.data_tools.function import FunctionToolsMixin as _F
    out = {}
    for k in sorted(set(opts) - set(spec)):
        errors.append('%s.options.%s is not an option of %s (valid: %s)'
                      % (where, k, atype, ', '.join(sorted(spec))))
    for key, opt in spec.items():
        if key in opts:
            v = opts[key]
        elif opt.get('required') and opt.get('default_value') in (None, ''):
            errors.append('%s.options.%s is required' % (where, key))
            continue
        else:
            v = opt.get('default_value')
        kind = opt.get('type')
        if kind == 'select_channel':
            parts, why = _output_channel(v)
            if why:
                errors.append('%s.options.%s %s' % (where, key, why))
                continue
            v = ','.join(parts)
        elif kind == 'select_device':
            v, why = _by_name(kind, v, opt.get('options_select') or ())
            if why:
                errors.append('%s.options.%s %s' % (where, key, why))
                continue
            if not v or not _controller_exists(str(v)):
                errors.append('%s.options.%s must be an existing controller id' % (where, key))
                continue
        else:
            got, bad = _F._resolved_params({key: opt}, {key: v})
            v, why = got[key], bad.get(key)
            if why:
                errors.append('%s.options.%s %s' % (where, key, why))
                continue
        out[key] = v
    return {'type': atype, 'options': out}


def validate_rule(rule):
    """Return (normalized_rule, errors). errors empty = rule is usable."""
    errors = []
    if not isinstance(rule, dict):
        return None, ['rule must be an object (find.device_types conditional_conditional shows rule_format)']
    allowed = {'match', 'conditions', 'then', 'else', 'period', 'refractory', 'fire'}
    unknown = sorted(set(rule) - allowed)
    if unknown:
        errors.append('rule has unknown key(s): %s' % ', '.join(unknown))
    match = rule.get('match', 'all')
    if match not in ('all', 'any'):
        errors.append("rule.match must be 'all' or 'any'")
    conds = rule.get('conditions')
    if not isinstance(conds, list) or not 1 <= len(conds) <= MAX_CONDITIONS:
        errors.append('rule.conditions must be a list of 1..%d conditions' % MAX_CONDITIONS)
        conds = []
    branches = {}
    for b in ('then', 'else'):
        acts = rule.get(b) or []
        if not isinstance(acts, list) or len(acts) > MAX_ACTIONS:
            errors.append('rule.%s must be a list of at most %d actions' % (b, MAX_ACTIONS))
            acts = []
        branches[b] = acts
    if not branches['then'] and not branches['else']:
        errors.append('rule needs at least one action in then or else')
    period = _num(rule.get('period'))
    if period is None or period <= 0:
        errors.append('rule.period is required: seconds > 0')
    refractory = _num(rule.get('refractory', 0))
    if refractory is None or refractory < 0:
        errors.append('rule.refractory must be seconds >= 0')
    fire = rule.get('fire', 'on_change')
    if fire not in ('on_change', 'every_period'):
        errors.append("rule.fire must be 'on_change' or 'every_period'")

    norm_conds = [_check_condition(i, c, errors) for i, c in enumerate(conds)]
    norm = {
        'match': match,
        'conditions': [c for c in norm_conds if c],
        'then': [x for x in (_check_action('then', i, a, errors)
                             for i, a in enumerate(branches['then'])) if x],
        'else': [x for x in (_check_action('else', i, a, errors)
                             for i, a in enumerate(branches['else'])) if x],
        'period': period, 'refractory': refractory or 0.0, 'fire': fire,
    }
    # Anti-chatter: a threshold that flips back and forth must be damped by
    # either a minimum interval between runs or a band on every comparison.
    if refractory is not None and refractory <= 0:
        cmp = [c for c in norm['conditions'] if c['type'] in _MEASUREMENT_TYPES
               and c.get('op') not in ('==', '!=')]
        if not cmp or any(not c.get('band') for c in cmp):
            errors.append('rule.refractory must be > 0 unless every measurement '
                          'comparison (> >= < <=) has band > 0')
    return (None if errors else norm), errors


# --------------------------------------------------------------------------- #
# code generation
# --------------------------------------------------------------------------- #
def _cmp_expr(op, value, band):
    """Python comparison using `_x` (current) and `_p` (previous result)."""
    v = repr(float(value))
    if band and op in ('>', '>='):
        return '_x %s (%s if _p else %s)' % (op, repr(float(value) - band), v)
    if band and op in ('<', '<='):
        return '_x %s (%s if _p else %s)' % (op, repr(float(value) + band), v)
    return '_x %s %s' % (op, v)


def build_statement(rule, cond_ids, then_ids, else_ids):
    """Conditional statement for a validated rule. Ids are full unique_ids."""
    L = [MARKER + ' — generated from a structured rule. Editing it by hand turns it into ordinary code.',
         '_v = self.variables',
         '_r = []']
    for c, cid in zip(rule['conditions'], cond_ids):
        L.append('_x = self.condition(%r)' % cid)
        t = c['type']
        if t in _NUMERIC_TYPES:
            L.append('_p = _v.get(%r)' % cid)
            L.append('if _x is None:')
            L.append('    _r.append(None)')
            L.append('else:')
            L.append('    _x = float(_x)')
            L.append('    _r.append(%s)' % _cmp_expr(c['op'], c['value'], c.get('band') or 0))
            L.append('_v[%r] = _r[-1]' % cid)
        elif t == 'output_state':
            L.append("_r.append(None if _x is None else ((_x not in ('off', 0, 0.0, False)) == %r))"
                     % (c['is'] == 'on'))
        elif t == 'controller_status':
            L.append('_r.append(None if _x is None else (bool(_x) == %r))' % bool(c['is_']))
        elif t == 'sun_state':
            L.append('_r.append(None if _x is None else (bool(_x) == %r))' % (c['is'] == 'day'))
    L.append('if None in _r:')
    L.append('    self.logger.warning("rule: a condition has no fresh value - holding, no action")')
    L.append('else:')
    L.append('    _b = "then" if %s(_r) else "else"' % ('all' if rule['match'] == 'all' else 'any'))
    if rule['fire'] == 'on_change':
        L.append('    if _v.get("_branch") != _b:')
        ind = '        '
    else:
        L.append('    if True:')
        ind = '        '
    for name, ids in (('then', then_ids), ('else', else_ids)):
        L.append(ind + 'if _b == %r:' % name)
        if ids:
            for aid in ids:
                L.append(ind + '    self.run_action(%r)' % aid)
        else:
            L.append(ind + '    pass')
    if rule['fire'] == 'on_change':
        # A refractory block leaves action_fired False: keep the old branch so
        # the change is retried next cycle instead of being lost.
        L.append(ind + 'if self.action_fired or not (%r if _b == "then" else %r):'
                 % (bool(then_ids), bool(else_ids)))
        L.append(ind + '    _v["_branch"] = _b')
    return '\n'.join(L) + '\n'


def statement_hash(statement):
    return hashlib.sha256((statement or '').encode('utf-8')).hexdigest()[:16]


def is_structured(conditional):
    """True while the statement is still the one generated from the stored rule."""
    try:
        opts = json.loads(conditional.custom_options or '{}')
    except Exception:                                       # noqa: BLE001
        return False
    meta = opts.get(RULE_KEY) or {}
    return bool(meta) and meta.get('hash') == statement_hash(conditional.conditional_statement)


# --------------------------------------------------------------------------- #
# apply to a freshly created (deactivated) Conditional
# --------------------------------------------------------------------------- #
def apply_rule(conditional, rule, db):
    """Create condition/action rows and the generated code. Returns summary dict."""
    from aot.databases.models.function import Actions, ConditionalConditions

    cond_ids = []
    for c in rule['conditions']:
        row = ConditionalConditions(conditional_id=conditional.unique_id,
                                    condition_type=c['type'])
        if c['type'] in _MEASUREMENT_TYPES:
            row.measurement = c['measurement']
            row.max_age = c['max_age']
        if c['type'] in ('output_state', 'output_duration_on'):
            row.output_id = c['output']
        if c['type'] == 'controller_status':
            row.controller_id = c['controller']
        if c['type'] == 'sun_state':
            row.sun_offset_start_minutes = c['start_offset_minutes']
            row.sun_offset_end_minutes = c['end_offset_minutes']
        if c['type'] == 'sun_event_countdown':
            row.sun_event = c['event']
            row.sun_offset_start_minutes = c['offset_minutes']
        db.session.add(row)
        db.session.flush()
        cond_ids.append(row.unique_id)

    ids = {'then': [], 'else': []}
    pos = 0
    for b in ('then', 'else'):
        for a in rule[b]:
            opts = dict(a['options'])
            opts['gridstack_y'] = pos
            pos += 1
            row = Actions(function_id=conditional.unique_id, function_type='conditional',
                          action_type=a['type'], custom_options=json.dumps(opts))
            db.session.add(row)
            db.session.flush()
            ids[b].append(row.unique_id)

    statement = build_statement(rule, cond_ids, ids['then'], ids['else'])
    conditional.conditional_import = ''
    conditional.conditional_initialize = ''
    conditional.conditional_status = ''
    conditional.conditional_statement = statement
    conditional.period = rule['period']
    conditional.refractory_period = rule['refractory']
    try:
        opts = json.loads(conditional.custom_options or '{}')
    except Exception:                                       # noqa: BLE001
        opts = {}
    opts[RULE_KEY] = {'version': RULE_VERSION, 'rule': rule,
                      'hash': statement_hash(statement)}
    conditional.custom_options = json.dumps(opts)
    db.session.commit()
    write_code_file(conditional)
    return {'conditions': len(cond_ids), 'then_actions': len(ids['then']),
            'else_actions': len(ids['else'])}


def write_code_file(conditional, save=None):
    """Rewrite the file the daemon runs. function_add already wrote the example
    code to it at creation, and the daemon only generates the file when it is
    missing — without this the daemon keeps running the example (26-11-28)."""
    from aot.databases.models.function import Actions, ConditionalConditions
    if save is None:
        from flask import current_app
        if current_app.config.get('TESTING'):
            return
        from aot.utils.conditional import save_conditional_code as save
    errors, _lines, _status, _out = save(
        [], conditional.conditional_import, conditional.conditional_initialize,
        conditional.conditional_statement, conditional.conditional_status,
        conditional.unique_id, ConditionalConditions.query.all(), Actions.query.all(),
        timeout=conditional.pyro_timeout, test=False)
    if errors:
        raise RuntimeError('; '.join(map(str, errors)))


# --------------------------------------------------------------------------- #
# conflicts and preview (best effort, never block creation)
# --------------------------------------------------------------------------- #
def rule_outputs(rule):
    outs = set()
    for b in ('then', 'else'):
        for a in rule[b]:
            v = a['options'].get('output')
            if v:
                outs.add(str(v).split(',')[0])
    return outs


def output_conflicts(output_ids, exclude_id=None):
    """Names of other *active* controllers that already reference these outputs."""
    if not output_ids:
        return []
    names = set()
    try:
        from aot.databases.models import Output
        from aot.databases.models.controller import CustomController
        from aot.databases.models.function import Actions, Conditional, Trigger
        from aot.databases.models.pid import PID

        def _hit(text):
            return any(o in (text or '') for o in output_ids)

        for p in PID.query.filter_by(is_activated=True).all():
            if p.unique_id != exclude_id and (_hit(p.raise_output_id) or _hit(p.lower_output_id)):
                names.add(p.name)
        for c in CustomController.query.filter_by(is_activated=True).all():
            if c.unique_id != exclude_id and _hit(c.custom_options):
                names.add(c.name)
        active = {r.unique_id: r.name for M in (Conditional, Trigger)
                  for r in M.query.filter_by(is_activated=True).all()
                  if r.unique_id != exclude_id}
        if active:
            for a in Actions.query.filter(Actions.function_id.in_(list(active))).all():
                if _hit(a.custom_options):
                    names.add(active[a.function_id])
        # Report by output so the reader sees which device is shared.
        out_names = [o.name for o in Output.query.filter(Output.unique_id.in_(list(output_ids))).all()]
    except Exception as exc:                                # noqa: BLE001
        logger.warning('[conditional_rule] conflict check skipped: %s', exc)
        return []
    if not names:
        return []
    return [{'outputs': sorted(out_names), 'also_controlled_by': sorted(names)}]


def preview_now(conditional_id, rule):
    """Evaluate the stored conditions once with current values (band ignored)."""
    try:
        from aot.databases.models.function import ConditionalConditions
        from aot.utils.actions import get_condition_value
        rows = ConditionalConditions.query.filter_by(conditional_id=conditional_id).all()
        by_id = {r.unique_id: r for r in rows}
        meta_rows = list(by_id.values())
    except Exception as exc:                                # noqa: BLE001
        return {'error': 'preview unavailable: %s' % exc}
    results = []
    # Keep rule order: rows were created in that order (insertion id).
    meta_rows.sort(key=lambda r: r.id)
    for c, row in zip(rule['conditions'], meta_rows):
        try:
            x = get_condition_value(row.unique_id)
        except Exception:                                   # noqa: BLE001
            x = None
        met = None
        if x is not None:
            t = c['type']
            if t in _NUMERIC_TYPES:
                try:
                    xf = float(x)
                    met = {'>': xf > c['value'], '>=': xf >= c['value'], '<': xf < c['value'],
                           '<=': xf <= c['value'], '==': xf == c['value'],
                           '!=': xf != c['value']}[c['op']]
                    x = round(xf, 3)
                except (TypeError, ValueError):
                    met = None
            elif t == 'output_state':
                met = (x not in ('off', 0, 0.0, False)) == (c['is'] == 'on')
            elif t == 'controller_status':
                met = bool(x) == bool(c['is_'])
            elif t == 'sun_state':
                met = bool(x) == (c['is'] == 'day')
        results.append({'type': c['type'], 'now': x, 'met': met})
    mets = [r['met'] for r in results]
    if None in mets:
        would = 'hold'
    else:
        would = 'then' if (all(mets) if rule['match'] == 'all' else any(mets)) else 'else'
    return {'conditions': results, 'would_run': would}
