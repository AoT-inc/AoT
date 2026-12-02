# coding=utf-8
from flask_babel import lazy_gettext

from aot.actions.base_action import AbstractFunctionAction
from aot.databases.models import Actions
from aot.databases.models import Camera
from aot.utils.database import db_retrieve_table_daemon


ACTION_INFORMATION = {
    'name_unique': 'camera_ptz_preset',
    'name': lazy_gettext('Camera: Go to a PTZ preset'),
    'library': None,
    'manufacturer': 'AoT',
    'application': ['functions'],

    'url_manufacturer': None,
    'url_datasheet': None,
    'url_product_purchase': None,
    'url_additional': None,

    'message': 'Move a PTZ camera to a saved preset (driver cameras and cameras shared by a child AoT)',

    'usage': 'Executing <strong>self.run_action("ACTION_ID")</strong> will move the selected Camera to the preset. '
             'Executing <strong>self.run_action("ACTION_ID", value={"camera_id": "959019d1-c1fa-41fe-a554-7be3366a9c5b"})</strong> '
             'will move the Camera with the specified ID to the preset; pass "preset" in value to override the preset '
             'and "wait_s" to override the wait.',

    'custom_options': [
        {
            'id': 'controller',
            'type': 'select_device',
            'default_value': '',
            'options_select': [
                'Camera'
            ],
            'name': lazy_gettext('Camera'),
            'phrase': 'Select the Camera to move'
        },
        {
            'id': 'preset',
            'type': 'text',
            'default_value': '',
            'required': True,
            'name': lazy_gettext('Preset'),
            'phrase': lazy_gettext('The preset to go to (as listed in the camera settings)')
        },
        {
            'id': 'wait_s',
            'type': 'float',
            'default_value': 0.0,
            'required': False,
            'name': lazy_gettext('Wait for arrival (seconds)'),
            'phrase': lazy_gettext('The longest time to wait for the camera to stop before the next action runs. '
                                   'It ends sooner when the camera reports that it has arrived. 0 = do not wait.')
        }
    ]
}


class ActionModule(AbstractFunctionAction):
    """Move a PTZ camera to a saved preset. The camera's own safety rules apply (refusals are logged).

    A Function acts on behalf of the person who built it, so there is no per-user group check here; the
    camera is chosen when the action is set up.

    @phase active
    @stability stable
    @dependency AbstractFunctionAction, DaemonControl
    """
    def __init__(self, action_dev, testing=False):
        super().__init__(action_dev, testing=testing, name=__name__)

        self.controller_id = None
        self.preset = ''
        self.wait_s = 0.0

        action = db_retrieve_table_daemon(
            Actions, unique_id=self.unique_id)
        self.setup_custom_options(
            ACTION_INFORMATION['custom_options'], action)

        if not testing:
            self.try_initialize()

    def initialize(self):
        self.action_setup = True

    def run_action(self, dict_vars):
        value = dict_vars.get('value') if isinstance(dict_vars.get('value'), dict) else {}
        controller_id = value.get('camera_id') or self.controller_id
        preset = str(value.get('preset') or self.preset or '').strip()

        this_camera = db_retrieve_table_daemon(
            Camera, unique_id=controller_id, entry='first')
        if not this_camera:
            msg = f" Error: Camera with ID '{controller_id}' not found."
            dict_vars['message'] += msg
            self.logger.error(msg)
            return dict_vars
        if not preset:
            msg = f" Error: no preset given for Camera {controller_id} ({this_camera.name})."
            dict_vars['message'] += msg
            self.logger.error(msg)
            return dict_vars

        try:
            if this_camera.library == 'remote_aot':
                from aot.devices.camera import remote_camera_ptz
                result = remote_camera_ptz(this_camera, 'ptz_goto', {'preset': preset})
            else:
                from aot.aot_client import DaemonControl
                result = DaemonControl().camera_control_call('ptz_goto', controller_id, {'preset': preset})
        except Exception as err:                                # noqa: BLE001 — must not stop the Function
            result = {'ok': False, 'reason': str(err)}
        if result.get('ok'):
            dict_vars['message'] += f" Camera {controller_id} ({this_camera.name}) goes to preset {preset}."
            try:
                wait_s = float(value.get('wait_s', getattr(self, 'wait_s', 0)) or 0)
            except (TypeError, ValueError):
                wait_s = 0.0
            if wait_s > 0:
                from aot.devices.camera import camera_wait_arrival
                camera_wait_arrival(this_camera, wait_s)
        else:
            msg = (f" Camera {controller_id} ({this_camera.name}) did not go to preset {preset}: "
                   f"{result.get('reason') or result.get('state')}.")
            dict_vars['message'] += msg
            self.logger.error(msg)
        self.logger.debug(f"Message: {dict_vars['message']}")
        return dict_vars

    def is_setup(self):
        return self.action_setup
