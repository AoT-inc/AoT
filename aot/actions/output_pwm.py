# coding=utf-8

from flask_babel import lazy_gettext

from aot.config_translations import TRANSLATIONS
from aot.utils.lazy_text import lazy_join
from aot.databases.models import Actions
from aot.databases.models import Output
from aot.actions.base_action import AbstractFunctionAction
from aot.utils.constraints_pass import constraints_pass_positive_or_zero_value
from aot.utils.database import db_retrieve_table_daemon
from aot.utils.execution_context import run_in_thread

ACTION_INFORMATION = {
    'name_unique': 'output_pwm',
    'name': lazy_join(TRANSLATIONS['output']['title'], ': ', TRANSLATIONS['duty_cycle']['title']),
    'library': None,
    'manufacturer': 'AoT',
    'application': ['functions'],

    'url_manufacturer': None,
    'url_datasheet': None,
    'url_product_purchase': None,
    'url_additional': None,

    'message': lazy_gettext('Set a PWM Output to set a duty cycle.'),

    'usage': 'Executing <strong>self.run_action("ACTION_ID")</strong> will set the PWM output duty cycle. '
             'Executing <strong>self.run_action("ACTION_ID", value={"output_id": "959019d1-c1fa-41fe-a554-7be3366a9c5b", "channel": 0, "duty_cycle": 42})</strong> will set the duty cycle of the PWM output with the specified ID and channel. Don\'t forget to change the output_id value to an actual Output ID that exists in your system.',

    'custom_options': [
        {
            'id': 'output',
            'type': 'select_channel',
            'default_value': '',
            'required': True,
            'options_select': [
                'Output_Channels',
            ],
            'name': lazy_gettext('Output'),
            'phrase': 'Select an output to control'
        },
        {
            'id': 'duty_cycle',
            'type': 'float',
            'default_value': 0.0,
            'required': True,
            'constraints_pass': constraints_pass_positive_or_zero_value,
            'name': lazy_gettext('Duty Cycle'),
            'phrase': lazy_gettext('Duty cycle for the PWM (percent, 0.0 - 100.0)')
        }
    ]
}


class ActionModule(AbstractFunctionAction):
    """Set a PWM output to a specific duty cycle percentage.

    @phase active
    @stability stable
    @dependency AbstractFunctionAction
    """
    def __init__(self, action_dev, testing=False):
        super().__init__(action_dev, testing=testing, name=__name__)

        self.output_device_id = None
        self.output_channel_id = None
        self.duty_cycle = None

        action = db_retrieve_table_daemon(
            Actions, unique_id=self.unique_id)
        self.setup_custom_options(
            ACTION_INFORMATION['custom_options'], action)

        if not testing:
            self.try_initialize()

    def initialize(self):
        self.action_setup = True

    def run_action(self, dict_vars):
        """Set the PWM output to the configured or provided duty cycle."""
        try:
            output_id = dict_vars["value"]["output_id"]
        except Exception:
            output_id = self.output_device_id

        try:
            channel = dict_vars["value"]["channel"]
        except Exception:
            channel = self.get_output_channel_from_channel_id(
                self.output_channel_id)

        try:
            duty_cycle = dict_vars["value"]["duty_cycle"]
        except Exception:
            duty_cycle = self.duty_cycle

        output = db_retrieve_table_daemon(
            Output, unique_id=output_id, entry='first')

        if not output:
            msg = f" Error: Output with ID '{output_id}' not found."
            dict_vars['message'] += msg
            self.logger.error(msg)
            return dict_vars

        dict_vars['message'] += f" Set output {output_id} CH{channel} ({output.name}) duty cycle to {duty_cycle} %."

        run_in_thread(
            self.control.output_on,
            args=(output_id,),
            kwargs={'output_type': 'pwm',
                    'amount': duty_cycle,
                    'output_channel': channel})

        self.logger.debug(f"Message: {dict_vars['message']}")

        return dict_vars

    def is_setup(self):
        return self.action_setup
