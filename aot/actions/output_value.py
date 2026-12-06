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
    'name_unique': 'output_value',
    'name': lazy_join(TRANSLATIONS['output']['title'], ': ', TRANSLATIONS['value']['title']),
    'library': None,
    'manufacturer': 'AoT',
    'application': ['functions'],

    'url_manufacturer': None,
    'url_datasheet': None,
    'url_product_purchase': None,
    'url_additional': None,

    'message': lazy_gettext('Send a value to the Output.'),

    'usage': 'Executing <strong>self.run_action("ACTION_ID")</strong> will actuate a value output. '
             'Executing <strong>self.run_action("ACTION_ID", value={"output_id": "959019d1-c1fa-41fe-a554-7be3366a9c5b", "channel": 0, "value": 42})</strong> will send a value to the output with the specified ID and channel. Don\'t forget to change the output_id value to an actual Output ID that exists in your system.',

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
            'id': 'value',
            'type': 'float',
            'default_value': 0.0,
            'required': True,
            'name': lazy_gettext('Value'),
            'phrase': 'The value to send to the output'
        }
    ]
}


class ActionModule(AbstractFunctionAction):
    """Send a numeric value to a value-type output channel.

    @phase active
    @stability stable
    @dependency AbstractFunctionAction
    """
    def __init__(self, action_dev, testing=False):
        super().__init__(action_dev, testing=testing, name=__name__)

        self.output_device_id = None
        self.output_channel_id = None
        self.value = None

        action = db_retrieve_table_daemon(
            Actions, unique_id=self.unique_id)
        self.setup_custom_options(
            ACTION_INFORMATION['custom_options'], action)

        if not testing:
            self.try_initialize()

    def initialize(self):
        self.action_setup = True

    def run_action(self, dict_vars):
        """Send the configured or provided value to the output channel."""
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
            value = dict_vars["value"]["value"]
        except Exception:
            value = self.value

        output = db_retrieve_table_daemon(
            Output, unique_id=output_id, entry='first')

        if not output:
            msg = f" Error: Output with ID '{output_id}' not found."
            dict_vars['message'] += msg
            self.logger.error(msg)
            return dict_vars

        dict_vars['message'] += f" Turn output {output_id} CH{channel} ({output.name}) with value of {value}."

        run_in_thread(
            self.control.output_on,
            args=(output_id,),
            kwargs={'output_type': 'value',
                    'amount': value,
                    'output_channel': channel})

        self.logger.debug(f"Message: {dict_vars['message']}")

        return dict_vars

    def is_setup(self):
        return self.action_setup
