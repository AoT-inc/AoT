# coding=utf-8
"""S1: camera share switches and the device-link gate on existing camera reads.

Real app, real routes, real key rows. A device-link key reads only cameras with
share_view; session users and full/readonly keys behave as before."""
import re

import pytest

from aot.tests.camera_share_support import (add_camera, hdr, make_world, share_app,  # noqa: F401
                                            write_still)

READS = (
    '/video_feed/{uid}',
    '/camera/last_image/{uid}',
    '/api/cameras/last_image/{uid}/still',
    '/api/cameras/info/{uid}',
    '/camera/driver/{uid}/status',
    '/camera/{uid}/still/a.jpg',
)


@pytest.fixture
def world(share_app):
    keys = make_world(share_app)
    add_camera(share_app, 'cam-shared', share_view=True, library='vigi')
    add_camera(share_app, 'cam-private', library='vigi')
    for uid in ('cam-shared', 'cam-private'):
        write_still(share_app, uid)
    return share_app.test_client(), keys


@pytest.mark.parametrize('tpl', READS)
def test_device_key_refused_on_unshared_camera_like_a_missing_one(world, tpl):
    client, keys = world
    private = client.get(tpl.format(uid='cam-private'), headers=hdr(keys['device']))
    missing = client.get(tpl.format(uid='cam-nope'), headers=hdr(keys['device']))
    assert private.status_code == 404
    assert missing.status_code == 404


@pytest.mark.parametrize('tpl', READS)
def test_device_key_allowed_on_shared_camera(world, tpl):
    client, keys = world
    if tpl.startswith('/video_feed'):
        pytest.skip('stream needs a camera backend; covered by the gate-order test below')
    resp = client.get(tpl.format(uid='cam-shared'), headers=hdr(keys['device']))
    assert resp.status_code != 404, resp.data[:200]


@pytest.mark.parametrize('scope', ['full', 'readonly'])
@pytest.mark.parametrize('tpl', [t for t in READS if not t.startswith('/video_feed')])
def test_other_key_scopes_unchanged_on_unshared_camera(world, scope, tpl):
    client, keys = world
    resp = client.get(tpl.format(uid='cam-private'), headers=hdr(keys[scope]))
    assert resp.status_code != 404 or tpl.endswith('status')  # the unshared flag plays no role


def test_session_user_unchanged(world, share_app):
    """A browser session (no key header) reads an unshared camera as before."""
    client, _keys = world
    from aot.aot_flask.extensions import db
    from aot.databases.models import User
    with share_app.app_context():
        uid = User.query.filter_by(name='u_full').first().get_id()
    with client.session_transaction() as sess:
        sess['_user_id'] = uid
        sess['_fresh'] = True
    resp = client.get('/camera/last_image/cam-private')
    assert resp.status_code == 200


def test_video_feed_gate_runs_before_backend(world):
    client, keys = world
    resp = client.get('/video_feed/cam-private', headers=hdr(keys['device']))
    assert resp.status_code == 404 and b'not found' in resp.data.lower()


def test_camera_page_and_detect_refuse_device_key(world):
    client, keys = world
    for path in ('/camera', '/camera/detect'):
        assert client.get(path, headers=hdr(keys['device'])).status_code == 403
    assert client.get('/camera', headers=hdr(keys['readonly'])).status_code == 200


def test_capture_image_get_refused_for_device_key(world):
    client, keys = world
    resp = client.get('/api/cameras/capture_image/cam-shared', headers=hdr(keys['device']))
    assert resp.status_code == 404


def test_key_row_looked_up_once_per_request(world, share_app):
    from aot.databases.models import user_api_key
    client, keys = world
    calls = []
    real = user_api_key.UserAPIKey.find_active.__func__

    def counting(cls, raw):
        calls.append(1)
        return real(cls, raw)
    user_api_key.UserAPIKey.find_active = classmethod(counting)
    try:
        client.get('/camera/last_image/cam-shared', headers=hdr(keys['device']))
    finally:
        user_api_key.UserAPIKey.find_active = classmethod(real)
    # login loader + our single memoised lookup; never one per gate call
    assert len(calls) <= 2


# ------------------------------------------------------------- switches / form

def test_share_columns_default_off_and_roundtrip(share_app):
    from aot.aot_flask.extensions import db
    from aot.databases.models import Camera
    add_camera(share_app, 'c1')
    with share_app.app_context():
        cam = Camera.query.filter_by(unique_id='c1').first()
        assert cam.share_view is False and cam.share_control is False


def test_control_requires_view_in_camera_save(share_app):
    from aot.aot_flask.extensions import db
    from aot.aot_flask.utils import utils_camera
    from aot.aot_flask.forms import forms_camera
    from aot.databases.models import Camera
    from types import SimpleNamespace
    add_camera(share_app, 'c2')

    def run(formdata):
        with share_app.test_request_context('/camera', method='POST', data=formdata):
            form = SimpleNamespace(
                name=SimpleNamespace(data='n'), width=SimpleNamespace(data=640),
                height=SimpleNamespace(data=480), fps=SimpleNamespace(data=5),
                path_still=SimpleNamespace(data=''), path_timelapse=SimpleNamespace(data=''),
                path_video=SimpleNamespace(data=''), hide_still=SimpleNamespace(data=False),
                hide_timelapse=SimpleNamespace(data=False),
                show_preview=SimpleNamespace(data=False),
                output_format=SimpleNamespace(data=''), cmd_pre_camera=SimpleNamespace(data=''),
                cmd_post_camera=SimpleNamespace(data=''), device_id=SimpleNamespace(data=0))
            from unittest.mock import patch
            with patch.object(utils_camera, '_denied', return_value=False), \
                    patch.object(utils_camera, '_stop_stream'), \
                    patch.object(utils_camera, 'flash'):
                return utils_camera.camera_mod(form, 'c2')

    with share_app.app_context():
        assert run({'share_control': 'y'}) is True
        cam = Camera.query.filter_by(unique_id='c2').first()
        assert (cam.share_view, cam.share_control) == (False, False)   # control alone is dropped
        assert run({'share_view': 'y', 'share_control': 'y'}) is True
        db.session.expire_all()
        cam = Camera.query.filter_by(unique_id='c2').first()
        assert (cam.share_view, cam.share_control) == (True, True)
        assert run({'share_view': 'y'}) is True
        db.session.expire_all()
        cam = Camera.query.filter_by(unique_id='c2').first()
        assert (cam.share_view, cam.share_control) == (True, False)


def test_template_has_both_toggles():
    src = open('aot/aot_flask/templates/pages/data_options/camera_options.html').read()
    assert 'name="share_view"' in src and 'name="share_control"' in src
    assert re.search(r"_\('Share with parent AoT'\)", src)


# ------------------------------------------------------------- migration

def test_migration_up_and_down(tmp_path):
    import importlib.util
    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    path = 'alembic_db/alembic/versions/p7_17_camera_share_20261129.py'
    spec = importlib.util.spec_from_file_location('p7_17', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.down_revision == 'p7_16_camera_ai_view_20261128'

    engine = sa.create_engine('sqlite:///{}'.format(tmp_path / 'm.db'))
    with engine.begin() as conn:
        conn.execute(sa.text('CREATE TABLE camera (id INTEGER PRIMARY KEY, unique_id TEXT)'))
        conn.execute(sa.text("INSERT INTO camera (unique_id) VALUES ('a')"))
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mod.upgrade()
            mod.upgrade()      # re-runnable
            cols = {c['name'] for c in sa.inspect(conn).get_columns('camera')}
            assert {'share_view', 'share_control'} <= cols
            row = conn.execute(sa.text('SELECT share_view, share_control FROM camera')).one()
            assert not row[0] and not row[1]
            mod.downgrade()
            mod.downgrade()
            cols = {c['name'] for c in sa.inspect(conn).get_columns('camera')}
            assert not ({'share_view', 'share_control'} & cols)


@pytest.mark.parametrize('query, want', [('', 'multipart/x-mixed-replace'),
                                         ('?raw=1', 'application/octet-stream')])
def test_video_feed_raw_type_for_fetch_readers(world, query, want):
    """Safari fails a fetch() of multipart/x-mixed-replace ("Load failed", 2026-11-30),
    so the dashboard widget asks with ?raw=1 for the same bytes under a plain type.
    <img> viewers (no query) keep the multipart type."""
    from unittest import mock
    client, keys = world

    class One(object):
        @classmethod
        def set_camera_options(cls, cam):
            pass

        def __init__(self, unique_id=None):
            pass

    with mock.patch('aot.aot_flask.camera.camera_vigi.Camera', One), \
            mock.patch('aot.aot_flask.routes_general.gen', lambda v: iter([b'--frame\r\n'])):
        resp = client.get('/video_feed/cam-shared' + query, headers=hdr(keys['device']))
        assert resp.status_code == 200
        assert want in resp.mimetype
        assert resp.data == b'--frame\r\n'
        resp.close()
