# coding=utf-8
"""이 AoT 를 하위 장치로 붙이려는 다른 AoT 가 읽는 장치 명세.

문서 내용과 계약은 `aot/utils/device_manifest.py` 에 있다. 여기는 HTTP 껍데기다 —
권한은 `/api/outputs` 목록과 같은 `view_settings`, 메서드가 GET 이라 읽기 전용 키로도
읽힌다(`app.register_api_key_scope_guard`).
"""
import logging
import traceback

import flask_login
from flask_accept import accept
from flask_restx import Resource
from flask_restx import abort

from aot.aot_flask.api import api
from aot.aot_flask.api import default_responses
from aot.aot_flask.utils import utils_general
from aot.utils.device_manifest import build_manifest

logger = logging.getLogger(__name__)

ns_device = api.namespace('device', description='This AoT described as a device for another AoT')


@ns_device.route('/manifest')
@ns_device.doc(security='apikey', responses=default_responses)
class DeviceManifest(Resource):
    """Device manifest."""

    @accept('application/vnd.aot.v1+json')
    @flask_login.login_required
    def get(self):
        """Describe this AoT as a device: identity, outputs (with whether the caller may
        operate each) and measurement channels. Read-only."""
        if not utils_general.user_has_permission('view_settings'):
            abort(403)
        try:
            return build_manifest(), 200
        except Exception:
            logger.exception("Device manifest failed")
            abort(500, message='An exception occurred', error=traceback.format_exc())
