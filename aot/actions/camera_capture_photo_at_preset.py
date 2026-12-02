# coding=utf-8
from flask_babel import lazy_gettext

from aot.actions.base_action import AbstractFunctionAction
from aot.databases.models import Actions
from aot.databases.models import Camera
from aot.utils.database import db_retrieve_table_daemon


ACTION_INFORMATION = {
    'name_unique': 'camera_capture_photo_at_preset',
    'name': lazy_gettext('Camera: Take a photo at a PTZ preset'),
    'library': None,
    'manufacturer': 'AoT',
    'application': ['functions'],

    'url_manufacturer': None,
    'url_datasheet': None,
    'url_product_purchase': None,
    'url_additional': None,

    'message': 'Move a PTZ camera to a saved preset, wait for it to stop, take a photo, and optionally go back '
               'to another preset (driver cameras and cameras shared by a child AoT)',

    'usage': 'Executing <strong>self.run_action("ACTION_ID")</strong> will move the selected Camera to the preset '
             'and take a photo there. Executing <strong>self.run_action("ACTION_ID", value={"camera_id": '
             '"959019d1-c1fa-41fe-a554-7be3366a9c5b", "preset": "2"})</strong> will do so with the specified '
             'Camera and preset; "wait_s" and "return_preset" in value override those options too.',

    'custom_options': [
        {
            'id': 'controller',
            'type': 'select_device',
            'default_value': '',
            'options_select': [
                'Camera'
            ],
            'name': lazy_gettext('Camera'),
            'phrase': 'Select the Camera that takes the photo'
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
            'default_value': 5.0,
            'required': False,
            'name': lazy_gettext('Wait for arrival (seconds)'),
            'phrase': lazy_gettext('The longest time to wait for the camera to stop before the photo is taken. '
                                   'It ends sooner when the camera reports that it has arrived.')
        },
        {
            'id': 'return_preset',
            'type': 'text',
            'default_value': '',
            'required': False,
            'name': lazy_gettext('Preset to go back to'),
            'phrase': lazy_gettext('After the photo the camera goes to this preset. Leave empty to stay.')
        }
    ]
}


class ActionModule(AbstractFunctionAction):
    """Go to a PTZ preset, wait until the camera stops, take a photo, optionally go back.

    The photo is saved like a scheduled photo. No photo is taken when the camera refuses the move:
    a photo of the wrong view would be filed as if it were the preset. The camera's own safety rules
    apply (refusals are logged). A Function acts on behalf of the person who built it, so there is
    no per-user group check here; the camera is chosen when the action is set up.

    @phase active
    @stability stable
    @dependency AbstractFunctionAction, camera_record, DaemonControl
    """
    def __init__(self, action_dev, testing=False):
        super().__init__(action_dev, testing=testing, name=__name__)

        self.controller_id = None
        self.preset = ''
        self.wait_s = 5.0
        self.return_preset = ''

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
        return_preset = str(value.get('return_preset', self.return_preset) or '').strip()
        try:
            wait_s = float(value.get('wait_s', self.wait_s) or 0)
        except (TypeError, ValueError):
            wait_s = 0.0

        this_camera = db_retrieve_table_daemon(
            Camera, unique_id=controller_id, entry='first')
        if not this_camera:
            return self._fail(dict_vars, f" Error: Camera with ID '{controller_id}' not found.")
        who = f"Camera {controller_id} ({this_camera.name})"
        if not preset:
            return self._fail(dict_vars, f" Error: no preset given for {who}.")

        from aot.devices.camera import camera_ptz, camera_record, camera_wait_arrival
        result = camera_ptz(this_camera, 'ptz_goto', {'preset': preset})
        if not result.get('ok'):
            return self._fail(dict_vars, f" {who} did not go to preset {preset}: "
                                         f"{result.get('reason') or result.get('state')}. No photo was taken.")
        if wait_s > 0:
            camera_wait_arrival(this_camera, wait_s)

        try:
            _, name = camera_record('photo', controller_id)
            if name:
                dict_vars['message'] += f" Took a photo with {who} at preset {preset}: {name}."
            else:
                dict_vars['message'] += f" No photo was saved by {who} at preset {preset}."
        except Exception as err:                                # noqa: BLE001 — a failed photo must not stop the Function
            msg = f" Error: photo with {who} at preset {preset} failed: {err}"
            dict_vars['message'] += msg
            self.logger.error(msg)

        if return_preset:           # also after a failed photo: the camera should not stay turned away
            back = camera_ptz(this_camera, 'ptz_goto', {'preset': return_preset})
            if not back.get('ok'):
                self._fail(dict_vars, f" {who} did not go back to preset {return_preset}: "
                                      f"{back.get('reason') or back.get('state')}.")
        self.logger.debug(f"Message: {dict_vars['message']}")
        return dict_vars

    def _fail(self, dict_vars, msg):
        dict_vars['message'] += msg
        self.logger.error(msg)
        return dict_vars

    def is_setup(self):
        return self.action_setup
