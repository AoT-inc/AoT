# coding=utf-8
#
# device_action.py - Output that forwards to one action of a device (Device design P5)
#
"""An Output created on demand ("expose") from one device action.

The Output is the automation face of a device action: schedules, PID, Functions and widgets
drive it like any on/off or PWM Output. It never talks to the device itself. On every switch
it asks the daemon to run the action (`DaemonControl.device_action_run`), which re-checks the
action id against the device's *current* capabilities and runs it through fixed calls. Nothing
here builds a method name from channel options.

@phase active
@stability experimental
@dependency AbstractOutput, DaemonControl, device_panel.automation
"""
from flask_babel import lazy_gettext

from aot.databases.models import OutputChannel
from aot.outputs.base_output import AbstractOutput
from aot.utils.database import db_retrieve_table_daemon
from aot.utils.lazy_text import lazy_format

measurements_dict = {
    0: {'measurement': 'duration_time', 'unit': 's'},
    1: {'measurement': 'duty_cycle', 'unit': 'percent'},
}

channels_dict = {
    0: {'types': ['on_off', 'pwm'], 'measurements': [0, 1]},
}

#: Channel option keys the expose route writes. Read-only in practice: the driver refuses a
#: device_id that is not this Output's own parent device.
OPT_DEVICE = 'device_id'
OPT_ACTION = 'action_id'
OPT_KIND = 'kind'

OUTPUT_INFORMATION = {
    'output_name_unique': 'device_action',
    'output_name': lazy_format("{}: {}", lazy_gettext('Device'), lazy_gettext('Action')),
    'output_library': 'Internal',
    'measurements_dict': measurements_dict,
    'channels_dict': channels_dict,
    'output_types': ['on_off', 'pwm'],

    'message': 'Forwards to one action of a device. Create it with "Expose" on the device page, '
               'not by hand.',

    'options_enabled': [
        'button_on',
        'button_send_duration',
    ],
    'options_disabled': ['interface'],

    'custom_channel_options': [
        {
            'id': OPT_DEVICE,
            'type': 'text',
            'default_value': '',
            'required': False,
            'name': lazy_gettext('Device'),
            'phrase': lazy_gettext('Set by "Expose" on the device page.'),
        },
        {
            'id': OPT_ACTION,
            'type': 'text',
            'default_value': '',
            'required': False,
            'name': lazy_gettext('Action'),
            'phrase': lazy_gettext('Set by "Expose" on the device page.'),
        },
        {
            'id': OPT_KIND,
            'type': 'text',
            'default_value': '',
            'required': False,
            'name': lazy_gettext('Type'),
            'phrase': lazy_gettext('Set by "Expose" on the device page.'),
        },
    ],
}

KINDS = ('on_off', 'pwm')


class OutputModule(AbstractOutput):
    """Forward on/off and duty commands to a device action.

    @phase active
    @stability experimental
    @dependency AbstractOutput, DaemonControl
    """

    def __init__(self, output, testing=False):
        super().__init__(output, testing=testing, name=__name__)
        output_channels = db_retrieve_table_daemon(
            OutputChannel).filter(OutputChannel.output_id == self.output.unique_id).all()
        self.options_channels = self.setup_custom_channel_options_json(
            OUTPUT_INFORMATION['custom_channel_options'], output_channels)
        self.last_known = None          # last state the device accepted; None = unknown

    def initialize(self):
        self.setup_output_variables(OUTPUT_INFORMATION)
        self.output_setup = True

    # -- own target ------------------------------------------------------
    def _target(self):
        """-> (device_id, action_id, kind) or None when the options are not usable."""
        opts = self.options_channels
        device_id = (opts.get(OPT_DEVICE) or [''])[0]
        action_id = (opts.get(OPT_ACTION) or [''])[0]
        kind = (opts.get(OPT_KIND) or [''])[0]
        parent = self.output.parent_device_id
        # An edited device id must not reach another device's actions: expose checked scope
        # for the parent device only.
        if not device_id or not action_id or kind not in KINDS or device_id != parent:
            return None
        return device_id, action_id, kind

    def _run(self, state, amount, caller):
        target = self._target()
        if target is None:
            self.logger.error("device_action %s: options do not match the parent device",
                              self.unique_id)
            return False
        from aot.aot_client import DaemonControl
        device_id, action_id, kind = target
        result = DaemonControl().device_action_run(
            device_id, action_id, kind, state, amount,
            'automation:%s' % (caller or self.unique_id))
        ok = bool(isinstance(result, dict) and result.get('ok'))
        if not ok:
            self.logger.error("device_action %s refused or failed: %s", self.unique_id, result)
        return ok

    # -- Output API ------------------------------------------------------
    def output_switch(self, state, output_type=None, amount=None, duty_cycle=None,
                      output_channel=None):
        if not self.is_setup():
            self.logger.error('Output not set up')
            return
        if state not in ('on', 'off'):
            return
        target = self._target()
        kind = target[2] if target else None
        if kind == 'pwm':
            duty = duty_cycle if duty_cycle is not None else amount
            if state == 'on' and duty is None:
                self.logger.error("device_action %s: no duty given", self.unique_id)
                return
            try:
                level = float(duty) if state == 'on' else 0.0
            except (TypeError, ValueError):
                self.logger.error("device_action %s: invalid duty %r", self.unique_id, duty)
                return
            ok = self._run(state, level, None)
            if ok:
                self.last_known = level
        else:
            seconds = amount if output_type == 'sec' else None
            ok = self._run(state, seconds, None)
            if ok:
                self.last_known = (state == 'on')
        self.output_states[0] = self.last_known if ok else self.output_states.get(0)

    def is_on(self, output_channel=None):
        """Last state the device accepted; None while unknown (never switched / refused)."""
        if not self.is_setup():
            return None
        return self.last_known

    def is_setup(self):
        return self.output_setup

    def stop_output(self):
        # Leave the device as it is: the child Output owns its own lease/timeout rules.
        self.output_setup = False
