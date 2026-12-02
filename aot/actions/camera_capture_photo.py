# coding=utf-8
from flask_babel import lazy_gettext

from aot.actions.base_action import AbstractFunctionAction
from aot.databases.models import Actions
from aot.databases.models import Camera
from aot.utils.database import db_retrieve_table_daemon


ACTION_INFORMATION = {
    'name_unique': 'camera_capture_photo',
    'name': lazy_gettext('Camera: Take a photo'),
    'library': None,
    'manufacturer': 'AoT',
    'application': ['functions'],

    'url_manufacturer': None,
    'url_datasheet': None,
    'url_product_purchase': None,
    'url_additional': None,

    'message': 'Take a photo with a camera (any camera type, including a camera shared by a child AoT)',

    'usage': 'Executing <strong>self.run_action("ACTION_ID")</strong> will take a photo with the selected Camera. '
             'Executing <strong>self.run_action("ACTION_ID", value={"camera_id": "959019d1-c1fa-41fe-a554-7be3366a9c5b"})</strong> '
             'will take a photo with the Camera with the specified ID.',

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
        }
    ]
}


class ActionModule(AbstractFunctionAction):
    """Take a photo with a camera. The photo is saved like a scheduled photo.

    @phase active
    @stability stable
    @dependency AbstractFunctionAction, camera_record
    """
    def __init__(self, action_dev, testing=False):
        super().__init__(action_dev, testing=testing, name=__name__)

        self.controller_id = None

        action = db_retrieve_table_daemon(
            Actions, unique_id=self.unique_id)
        self.setup_custom_options(
            ACTION_INFORMATION['custom_options'], action)

        if not testing:
            self.try_initialize()

    def initialize(self):
        self.action_setup = True

    def run_action(self, dict_vars):
        try:
            controller_id = dict_vars["value"]["camera_id"]
        except (KeyError, TypeError):
            controller_id = self.controller_id

        this_camera = db_retrieve_table_daemon(
            Camera, unique_id=controller_id, entry='first')
        if not this_camera:
            msg = f" Error: Camera with ID '{controller_id}' not found."
            dict_vars['message'] += msg
            self.logger.error(msg)
            return dict_vars

        from aot.devices.camera import camera_record
        try:
            path, name = camera_record('photo', controller_id)
        except Exception as err:                                # noqa: BLE001 — a failed photo must not stop the Function
            msg = f" Error: photo with Camera {controller_id} ({this_camera.name}) failed: {err}"
            dict_vars['message'] += msg
            self.logger.error(msg)
            return dict_vars
        if name:
            dict_vars['message'] += f" Took a photo with Camera {controller_id} ({this_camera.name}): {name}."
        else:
            dict_vars['message'] += f" No photo was saved by Camera {controller_id} ({this_camera.name})."
        self.logger.debug(f"Message: {dict_vars['message']}")
        return dict_vars

    def is_setup(self):
        return self.action_setup
