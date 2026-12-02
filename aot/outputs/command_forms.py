# coding=utf-8
"""Which command form each kind of Output takes.

base_output.output_on_off() answers success without doing anything when a
module gets a form it does not take ('sec' on a pwm-only dimmer, 'on' on a
value output). Callers that speak in plain states — operate_device and the
in-app AI manifest — pick the form here instead of guessing.
"""


def _output_module_traits(output_type):
    """(output_types, is_position) of an Output module.

    is_position: a paired open/close actuator or a self-positioning value
    output (Matter window covering) — the map's 3-way control, where Open and
    Close are positions 100 and 0 and Off is Stop.
    """
    from aot.outputs.paired_actuator_common import (
        is_paired_actuator, is_self_positioning_output)
    from aot.utils.outputs import parse_output_information
    info = (parse_output_information() or {}).get(output_type) or {}
    types = list(info.get('output_types') or [])
    return types, is_paired_actuator(output_type) or is_self_positioning_output(output_type)


def plan_output_command(state, output_type, value, duration):
    """The daemon command for operate_device's `state` on this kind of Output.

    Returns {'state', 'output_type', 'amount'} or {'error'}. The daemon's
    output_on_off() answers success without doing anything when a module gets
    a command form it does not take (2026-10-09: 'on' and 'set_value' on a
    dimmer, 'open' on a covering) — so pick the form the module takes, or
    refuse before sending.
    """
    types, is_position = _output_module_traits(output_type)
    level, err = _parse_level(value)
    if err:
        return {'error': err}

    if state == 'set_value':
        if level is None and duration:
            level = float(duration)     # 옛 호출: 값을 duration 자리에 실어 보냈다
        if 'value' not in types and 'pwm' not in types:
            return {'error': f"This output ({output_type}) takes no value; use on/off."}
        if level is None:
            return {'error': "set_value needs value: the number to set "
                             "(PWM duty or position: 0-100 %)."}
        form = 'value' if 'value' in types else 'pwm'
        err = _range_refusal(level, form, is_position)
        if err:
            return {'error': err}
        return {'state': 'on', 'output_type': form, 'amount': level}

    if state in ('off', 'close'):
        if state == 'close' and is_position:
            # Close is position 0; off is Stop (it would leave it half open).
            return {'state': 'on', 'output_type': 'value', 'amount': 0.0}
        return {'state': 'off', 'output_type': 'sec', 'amount': 0}

    # on / open
    if is_position:
        return {'state': 'on', 'output_type': 'value', 'amount': 100.0}
    if 'on_off' in types or not types:
        return {'state': 'on', 'output_type': 'sec', 'amount': duration}
    if 'pwm' in types:
        if level is not None and level > 0:
            err = _range_refusal(level, 'pwm', False)
            if err:
                return {'error': err}
            return {'state': 'on', 'output_type': 'pwm', 'amount': level}
        return {'state': 'on', 'output_type': 'pwm', 'amount': 100.0}
    return {'error': f"This output ({output_type}) is set by value; "
                     f"use state='set_value' with value."}


def _parse_level(value):
    """value -> (float or None, None) or (None, error). '40', 40, '40%' are all 40."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None, None
    raw = value.strip().rstrip('%').strip() if isinstance(value, str) else value
    try:
        level = float(raw)
    except (TypeError, ValueError):
        return None, f"value must be a number, got {value!r}."
    if level != level or level in (float('inf'), float('-inf')):
        return None, f"value must be a finite number, got {value!r}."
    return level, None


def _range_refusal(level, form, is_position):
    """Why this level cannot go out, or None.

    A PWM module and a position output take 0-100 %. Outside that the module
    returns without switching and the daemon still answers success
    (pwm_python.output_switch: `100 >= amount >= 0` else return) — refuse here
    instead of reporting a change that never happened. Other value outputs
    (setpoints, MQTT values) carry their own units, so they are not bounded.
    """
    if (form == 'pwm' or is_position) and not 0 <= level <= 100:
        what = 'position' if is_position else 'PWM duty'
        return f"value {level:g} is out of range: {what} is 0-100 %."
    return None


def value_range(output_type):
    """'0-100 %' when this Output's set_value is a PWM duty or a position, else None."""
    types, is_position = _output_module_traits(output_type)
    if is_position or ('pwm' in types and 'value' not in types):
        return '0-100 %'
    return None


def parse_run_seconds(duration_seconds=None, duration_minutes=None):
    """A timed run asked in seconds or in minutes -> (whole seconds, None) or (None, error).

    (None, None) when neither is given. Never truncates: 0.5 minutes is 30 seconds,
    and anything that would round to under one second is refused instead of
    becoming 0 (which meant "no timer" - the output stayed on, 2026-10-30).
    """
    if duration_seconds is not None and duration_minutes is not None:
        return None, "Give the run time once: duration_seconds or duration_minutes, not both."
    name, raw, unit = (('duration_seconds', duration_seconds, 1.0)
                       if duration_seconds is not None
                       else ('duration_minutes', duration_minutes, 60.0))
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None, None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None, f"{name} must be a number, got {raw!r}."
    if value != value or value in (float('inf'), float('-inf')) or value <= 0:
        return None, f"{name} must be greater than 0, got {raw!r}."
    seconds = int(round(value * unit))
    if seconds < 1:
        return None, f"{name}={raw!r} is under one second; the shortest run is 1 second."
    return seconds, None


def run_time_text(seconds):
    """30 -> '30 s', 300 -> '5 min', 90 -> '1 min 30 s'."""
    seconds = int(seconds)
    minutes, rest = divmod(seconds, 60)
    if not minutes:
        return f"{rest} s"
    return f"{minutes} min" + (f" {rest} s" if rest else "")


def timed_value_revert(output_type):
    """Where a set_value with a run time goes back to: {'state'} or {'error'}.

    The same rule as a timed run ('on' for N seconds, then off by itself — not
    back to whatever it was before): the output returns to its rest state, not
    to the level read before the command. A position output (side vent,
    curtain, covering) closes (position 0); a PWM output switches off. Other
    value outputs (setpoints, MQTT values) have no rest state — refuse instead
    of leaving the value set when a return was asked for.
    """
    types, is_position = _output_module_traits(output_type)
    if is_position:
        return {'state': 'close'}
    if 'pwm' in types:
        return {'state': 'off'}
    return {'error': (f"This output ({output_type}) has no rest state to return to; set_value "
                      "with a run time only works on PWM and position outputs. Set the value "
                      "without a run time and change it back yourself.")}


def timed_run_refusal(state, output_type):
    """Why this state/output cannot take a timed run, or None.

    A run time means "on, then off by itself"; for set_value it means "this value,
    then back to rest" (timed_value_revert). Off and close have no timer; the daemon
    would drop the number and the output would stay as commanded. Checked before
    approval, for direct requests only - the scheduler replays old jobs that carry
    a default duration for any output.
    """
    state = str(state or '').lower()
    if state == 'set_value':
        return timed_value_revert(output_type).get('error')
    if state != 'on':
        return ("A run time only applies to state 'on' (it switches itself off afterwards) "
                "or 'set_value' (it returns to rest afterwards).")
    plan = plan_output_command('on', output_type, None, 1)
    if 'error' in plan or plan['output_type'] != 'sec':
        return (f"This output ({output_type}) has no timed run; switch it with on/off or "
                "set_value, and switch it off yourself.")
    return None


def output_capabilities(output_type):
    """operate_device states this Output module takes — the same rule as
    plan_output_command(), so the AI manifest cannot offer a state the tool
    would refuse (2026-10-09: every non-'pwm' module, dimmers and coverings
    included, was listed as on_off)."""
    types, is_position = _output_module_traits(output_type)
    if is_position:
        return ["open", "close", "off", "set_value"]
    caps = []
    if 'on_off' in types or not types:
        caps += ["on", "off"]
    if 'pwm' in types:
        caps += ["on", "off", "set_value"]
    if 'value' in types:
        caps += ["set_value", "off"]
    return list(dict.fromkeys(caps))
