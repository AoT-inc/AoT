# coding=utf-8
"""Shared fixtures for the camera-sharing tests (S1/S2): a real app, a real DB,
real users with roles, and real API-key rows. No mocked caller."""
import base64
import os

import pytest

from aot.config import ProdConfig


def _import_all_api_modules():
    """Import every API module while the shared flask-restx `api` has no app yet.

    A module first imported inside create_app, after another test app registered the `api`
    blueprint and served a request, makes flask-restx add routes to that old app
    ("add_url_rule ... first request"). Doing it at collection time avoids the order dependence.
    """
    import importlib
    import re
    from aot.aot_flask import api as api_pkg
    with open(api_pkg.__file__) as fh:
        for name in re.findall(r'import (aot\.aot_flask\.api\.\w+)', fh.read()):
            importlib.import_module(name)


_import_all_api_modules()


@pytest.fixture
def share_app(tmp_path, monkeypatch):
    from aot.aot_flask.app import create_app
    from aot.aot_flask.extensions import db
    import aot.config as aot_config

    db_uri = 'sqlite:///{}'.format(tmp_path / 'share.db')

    class _Config(ProdConfig):
        SQLALCHEMY_DATABASE_URI = db_uri
        TESTING = True
        WTF_CSRF_ENABLED = False

    cams = tmp_path / 'cameras'
    cams.mkdir()
    for mod in ('aot.config', 'aot.aot_flask.api.camera', 'aot.aot_flask.routes_camera',
                'aot.aot_flask.routes_general', 'aot.tools.data_tools.camera_media'):
        try:
            module = __import__(mod, fromlist=['x'])
        except Exception:
            continue
        if hasattr(module, 'PATH_CAMERAS'):
            monkeypatch.setattr(module, 'PATH_CAMERAS', str(cams))
    application = create_app(config=_Config)
    with application.app_context():
        db.create_all()
    application.cams_dir = str(cams)
    yield application
    with application.app_context():
        db.session.remove()
    # Module-level state of the share gate must not leak into later tests/apps.
    try:
        from aot.aot_flask.access import camera_share
        for name in ('_rate_last', '_media_slots', '_scan_cache'):
            getattr(camera_share, name).clear()
    except Exception:
        pass


def make_world(app, scopes=('device', 'full', 'readonly'), view_camera=True,
               edit_controllers=True):
    """Role + one user per key scope + one key each. Returns {scope: header_value}."""
    from aot.aot_flask.extensions import db
    from aot.databases.models import Role, User

    keys = {}
    with app.app_context():
        role = Role(name='ShareRole', view_camera=view_camera, view_settings=True,
                    edit_controllers=edit_controllers, bypass_group_scope=True)
        db.session.add(role)
        db.session.commit()
        for scope in scopes:
            user = User(name='u_' + scope, email=scope + '@example.com', role_id=role.id)
            db.session.add(user)
            db.session.flush()
            keys[scope] = base64.b64encode(user.issue_api_key(scope, scope)).decode()
        from aot.databases.models import Misc
        if Misc.query.first() is None:
            db.session.add(Misc())
        db.session.commit()
    return keys


def add_camera(app, uid, **kw):
    from aot.aot_flask.extensions import db
    from aot.databases.models import Camera
    fields = dict(unique_id=uid, name='cam ' + uid, library='fswebcam', camera_type='usb',
                  share_view=False, share_control=False)
    fields.update(kw)
    with app.app_context():
        cam = Camera(**fields)
        db.session.add(cam)
        db.session.commit()
    return uid


def write_still(app, uid, name='a.jpg', data=b'\xff\xd8jpeg\xff\xd9', kind='still'):
    d = os.path.join(app.cams_dir, uid, kind)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, name)
    with open(path, 'wb') as fh:
        fh.write(data)
    return path


def hdr(key):
    return {'X-API-KEY': key, 'Accept': 'application/vnd.aot.v1+json'}
