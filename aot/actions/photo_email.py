# coding=utf-8
import os
import time

from flask_babel import lazy_gettext

from aot.databases.models import Actions
from aot.databases.models import Camera
from aot.databases.models import SMTP
from aot.devices.camera import camera_record
from aot.actions.base_action import AbstractFunctionAction
from aot.utils.database import db_retrieve_table_daemon
from aot.utils.actions import check_allowed_to_email
from aot.utils.send_data import send_email

ACTION_INFORMATION = {
    'name_unique': 'photo_email',
    'name': lazy_gettext('Send Email with Photo'),
    'library': None,
    'manufacturer': 'AoT',
    'application': ['functions'],

    'url_manufacturer': None,
    'url_datasheet': None,
    'url_product_purchase': None,
    'url_additional': None,

    'message': 'Take a photo and send an email with it attached.',

    'usage': 'Executing <strong>self.run_action("ACTION_ID")</strong> will take a photo and email it to the specified recipient(s) using the SMTP credentials in the system configuration. Separate multiple recipients with commas. The body of the email will be the self-generated message. Executing <strong>self.run_action("ACTION_ID", value={"camera_id": "959019d1-c1fa-41fe-a554-7be3366a9c5b", "email_address": ["email1@email.com", "email2@email.com"], "message": "My message"})</strong> will capture a photo using the camera with the specified ID and send an email to the specified email(s) with message and attached photo. Don\'t forget to change the camera_id value to an actual Camera ID that exists in your system.',

    'custom_options': [
        {
            'id': 'controller',
            'type': 'select_device',
            'default_value': '',
            'options_select': [
                'Camera'
            ],
            'name': lazy_gettext('Camera'),
            'phrase': lazy_gettext('Select the Camera to take a photo with')
        },
        {
            'id': 'email',
            'type': 'text',
            'default_value': 'email@domain.com',
            'required': True,
            'name': lazy_gettext('E-Mail Address'),
            'phrase': lazy_gettext('E-mail recipient(s). Separate multiple with commas.')
        }
    ]
}


class ActionModule(AbstractFunctionAction):
    """Capture a photo and send it as an email attachment.

    @phase active
    @stability stable
    @dependency AbstractFunctionAction
    """
    def __init__(self, action_dev, testing=False):
        super().__init__(action_dev, testing=testing, name=__name__)

        self.controller_id = None
        self.email = None

        action = db_retrieve_table_daemon(
            Actions, unique_id=self.unique_id)
        self.setup_custom_options(
            ACTION_INFORMATION['custom_options'], action)

        if not testing:
            self.try_initialize()

    def initialize(self):
        self.action_setup = True

    def run_action(self, dict_vars):
        """Capture a photo and email it to the configured recipients via SMTP."""
        try:
            controller_id = dict_vars["value"]["camera_id"]
        except Exception:
            controller_id = self.controller_id

        try:
            email_recipients = dict_vars["value"]["email_address"]
        except Exception:
            if "," in self.email:
                email_recipients = self.email.split(",")
            else:
                email_recipients = [self.email]

        if not email_recipients:
            msg = f" Error: No recipients specified."
            self.logger.error(msg)
            dict_vars['message'] += msg
            return dict_vars

        try:
            message_send = dict_vars["value"]["message"]
        except Exception:
            message_send = None

        this_camera = db_retrieve_table_daemon(
            Camera, unique_id=controller_id, entry='first')

        if not this_camera:
            msg = f" Error: Camera with ID '{controller_id}' not found."
            dict_vars['message'] += msg
            self.logger.error(msg)
            return dict_vars

        path, filename = camera_record('photo', this_camera.unique_id)
        if path and filename:
            attachment_file = os.path.join(path, filename)
            # If the emails per hour limit has not been exceeded
            smtp_wait_timer, allowed_to_send_notice = check_allowed_to_email()
            if allowed_to_send_notice:
                if not message_send:
                    message_send = dict_vars['message']
                smtp = db_retrieve_table_daemon(SMTP, entry='first')
                if smtp is None:
                    msg = " Error: Email not sent (SMTP settings could not be read)."
                    self.logger.error(msg)
                    dict_vars['message'] += msg
                    return dict_vars
                rc = send_email(smtp.host, smtp.protocol, smtp.port,
                                smtp.user, smtp.passw, smtp.email_from,
                                email_recipients, message_send,
                                attachment_file=attachment_file,
                                attachment_type="still",
                                logger=self.logger)
                if rc == 0:
                    dict_vars['message'] += f" Email '{','.join(email_recipients)}' with photo attached."
                else:
                    msg = (f" Error: Email to '{','.join(email_recipients)}' failed to send "
                           "(check SMTP settings and the daemon log).")
                    self.logger.error(msg)
                    dict_vars['message'] += msg
            else:
                msg = (f" Error: Email not sent (hourly limit reached); wait "
                       f"{max(smtp_wait_timer - time.time(), 0):.0f} seconds to email again.")
                self.logger.error(msg)
                dict_vars['message'] += msg
        else:
            dict_vars['message'] += " An image could not be acquired. Not sending email."

        self.logger.debug(f"Message: {dict_vars['message']}")

        return dict_vars

    def is_setup(self):
        return self.action_setup
