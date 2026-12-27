# coding=utf-8
"""S2: shared camera REST API (/api/cameras/shared) and the manifest `cameras` block.

Real app, real routes, real key rows, scoped users. Only the camera hardware is stubbed."""
import base64
import os
import time
from unittest import mock

import pytest

from aot.aot_flask.access import camera_share
from aot.databases.models.user_api_key import device_scope_allows
from aot.tests.camera_share_support import (add_camera, hdr, make_world, share_app,  # noqa: F401
                                            write_still)

BASE = '/api/cameras/shared'


@pytest.fixture(autouse=True)
def _fresh_limits():
    camera_share._reset_for_tests()
    yield
    camera_share._reset_for_tests()


@pytest.fixture
def world(share_app):
    keys = make_world(share_app)
    add_camera(share_app, 'cam-view', share_view=True, library='opencv')
    add_camera(share_app, 'cam-ctl', share_view=True, share_control=True, library='vigi')
    add_camera(share_app, 'cam-off', library='opencv')
    add_camera(share_app, 'cam-ctl-only', share_control=True, library='opencv')   # control without view
    add_camera(share_app, 'cam-proxy', share_view=True, library='remote_aot')
    for uid in ('cam-view', 'cam-ctl', 'cam-off'):
        write_still(share_app, uid)
    return share_app.test_client(), keys, share_app


def get(client, key, path, **kw):
    return client.get(BASE + path, headers=dict(hdr(key), **kw.pop('headers', {})), **kw)


def post(client, key, path, body=None, headers=None):
    return client.post(BASE + path, json=body or {}, headers=dict(hdr(key), **(headers or {})))


# ---------------------------------------------------------------- list / hide

def test_list_has_only_shared_cameras_without_secrets(world):
    client, keys, _ = world
    resp = get(client, keys['device'], '')
    assert resp.status_code == 200
    items = resp.get_json()['cameras']
    assert {i['id'] for i in items} == {'cam-view', 'cam-ctl'}      # not off, not control-only, not proxy
    ctl = next(i for i in items if i['id'] == 'cam-ctl')
    assert ctl['control'] is True and ctl['view'] is True
    assert next(i for i in items if i['id'] == 'cam-view')['control'] is False
    assert {'tier', 'stream_fps_cap', 'viewers_left'} <= set(ctl['limits'])
    text = resp.get_data(as_text=True).lower()
    for banned in ('password', 'url_stream', 'path_still', 'custom_options', 'auth_'):
        assert banned not in text


@pytest.mark.parametrize('uid', ['cam-off', 'cam-ctl-only', 'cam-proxy', 'cam-missing'])
@pytest.mark.parametrize('path', ['/{}/status', '/{}/snapshot', '/{}/stream', '/{}/media',
                                  '/{}/media/a.jpg', '/{}/events'])
def test_unshared_missing_and_proxy_cameras_are_the_same_404(world, uid, path):
    client, keys, _ = world
    assert get(client, keys['device'], path.format(uid)).status_code == 404


def test_role_without_view_camera_is_403(share_app):
    keys = make_world(share_app, view_camera=False)
    add_camera(share_app, 'c', share_view=True)
    assert get(share_app.test_client(), keys['device'], '').status_code == 403


# ---------------------------------------------------------------- snapshot

def test_snapshot_etag_304_and_never_captures(world):
    client, keys, app = world
    with mock.patch('aot.devices.camera.camera_record', side_effect=AssertionError('captured')):
        first = get(client, keys['device'], '/cam-view/snapshot')
        assert first.status_code == 200 and first.mimetype == 'image/jpeg'
        etag = first.headers['ETag']
        assert etag.startswith('"') and '-' in etag
        assert 'X-Frame-Age' in first.headers
        camera_share._reset_for_tests()
        again = get(client, keys['device'], '/cam-view/snapshot', headers={'If-None-Match': etag})
        assert again.status_code == 304 and again.headers['ETag'] == etag
        # a changed file changes the tag
        path = write_still(app, 'cam-view', 'b.jpg', data=b'\xff\xd8other-bytes\xff\xd9')
        os.utime(path, (time.time() + 5, time.time() + 5))
        camera_share._reset_for_tests()
        changed = get(client, keys['device'], '/cam-view/snapshot', headers={'If-None-Match': etag})
        assert changed.status_code == 200 and changed.headers['ETag'] != etag


def test_snapshot_without_any_picture_is_404_not_a_capture(world):
    client, keys, app = world
    add_camera(app, 'cam-empty', share_view=True)
    with mock.patch('aot.devices.camera.camera_record', side_effect=AssertionError('captured')):
        assert get(client, keys['device'], '/cam-empty/snapshot').status_code == 404


def test_snapshot_rate_limit_per_key_and_camera(world):
    client, keys, _ = world
    assert get(client, keys['device'], '/cam-view/snapshot').status_code == 200
    resp = get(client, keys['device'], '/cam-view/snapshot')
    assert resp.status_code == 429 and 'Retry-After' in resp.headers
    assert get(client, keys['device'], '/cam-ctl/snapshot').status_code == 200   # other camera


# ---------------------------------------------------------------- media

def _touch(app, uid, name, instant_utc, kind='still', data=b'\xff\xd8x\xff\xd9'):
    path = write_still(app, uid, name, data=data, kind=kind)
    os.utime(path, (instant_utc, instant_utc))
    return path


@pytest.mark.parametrize('farm', [
    # New York: Nov 1 is a 25 h day (DST ends 06:00Z). Local day = 04:00Z .. 05:00Z next day.
    'America/New_York',
    # Seoul (UTC+9, no DST): Nov 1 = Oct 31 15:00Z .. Nov 1 15:00Z.
    'Asia/Seoul',
])
def test_media_window_across_dst_in_two_timezones(world, farm):
    from datetime import datetime, timezone
    from aot.tools.data_tools import camera_media
    client, keys, app = world

    def at(text):
        return datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp()
    add_camera(app, 'cam-dst', share_view=True)
    _touch(app, 'cam-dst', 'Still-9-a.jpg', at('2026-11-01T03:59:00'))   # before NY midnight, in Seoul day
    _touch(app, 'cam-dst', 'edge_before_ny.jpg', at('2026-11-01T03:59:30'))
    _touch(app, 'cam-dst', 'in1.jpg', at('2026-11-01T04:30:00'))
    _touch(app, 'cam-dst', 'in2.jpg', at('2026-11-02T04:30:00'))         # NY 23:30 EST on Nov 1
    _touch(app, 'cam-dst', 'out.jpg', at('2026-11-02T05:30:00'))         # NY Nov 2
    _touch(app, 'cam-dst', 'seoul_out.jpg', at('2026-11-01T15:30:00'))   # Seoul Nov 2
    with mock.patch.object(camera_media, 'FARM', farm):
        resp = get(client, keys['device'], '/cam-dst/media',
                   query_string={'from': '2026-11-01', 'to': '2026-11-01', 'kind': 'still'})
    assert resp.status_code == 200
    got = {os.path.basename(i['ref']).replace('.jpg', '') for i in resp.get_json()['media']}
    if farm == 'America/New_York':
        assert got == {'in1', 'in2', 'seoul_out'}
    else:
        assert got == {'Still-9-a', 'edge_before_ny', 'in1'}


def test_media_offset_instant_and_bad_input(world):
    client, keys, app = world
    camera_share._reset_for_tests()
    ok = get(client, keys['device'], '/cam-view/media',
             query_string={'from': '2020-01-01T00:00:00+00:00'})
    assert ok.status_code == 200 and ok.get_json()['media']
    row = ok.get_json()['media'][0]
    assert set(row) == {'ref', 'ts', 'kind', 'bytes'} and row['ref'].startswith('camera:cam-view/')
    assert row['ts'].endswith('+00:00')
    camera_share._reset_for_tests()
    assert get(client, keys['device'], '/cam-view/media',
               query_string={'kind': 'sheet'}).status_code == 400
    camera_share._reset_for_tests()
    assert get(client, keys['device'], '/cam-view/media',
               query_string={'from': 'garbage'}).status_code == 400
    camera_share._reset_for_tests()
    assert get(client, keys['device'], '/cam-view/media',
               query_string={'limit': 'x'}).status_code == 400


def test_media_video_kind_and_range(world):
    client, keys, app = world
    from aot.databases.models import Camera
    with app.app_context():
        cid = Camera.query.filter_by(unique_id='cam-view').first().id
    name = 'Video-%d-cam_view-20261101-00001.mp4' % cid
    write_name = write_still(app, 'cam-view', name, data=b'0123456789' * 10, kind='video')
    assert os.path.isfile(write_name)
    listing = get(client, keys['device'], '/cam-view/media', query_string={'kind': 'video'})
    assert [m['kind'] for m in listing.get_json()['media']] == ['video']
    camera_share._reset_for_tests()
    full = get(client, keys['device'], '/cam-view/media/' + name)
    assert full.status_code == 200 and len(full.data) == 100
    full.close()
    ranged = get(client, keys['device'], '/cam-view/media/' + name, headers={'Range': 'bytes=0-9'})
    assert ranged.status_code == 206 and ranged.data == b'0123456789'
    ranged.close()


def test_media_ref_traversal_and_symlink_are_404(world, tmp_path):
    client, keys, app = world
    secret = tmp_path / 'secret.jpg'
    secret.write_bytes(b'\xff\xd8secret\xff\xd9')
    still_dir = os.path.join(app.cams_dir, 'cam-view', 'still')
    os.symlink(str(secret), os.path.join(still_dir, 'link.jpg'))
    for ref in ('../../../etc/passwd', '..', '%2e%2e/%2e%2e/x.jpg', 'camera:cam-off/a.jpg',
                'camera:cam-view/../cam-off/still/a.jpg', 'a%5Cb.jpg', 'link.jpg',
                'camera:cam-view/link.jpg', 'missing.jpg', 'camera:cam-view/'):
        resp = get(client, keys['device'], '/cam-view/media/' + ref)
        assert resp.status_code == 404, ref
    ok = get(client, keys['device'], '/cam-view/media/camera:cam-view/a.jpg')
    assert ok.status_code == 200
    ok.close()


def test_media_download_is_one_at_a_time_per_key(world):
    client, keys, _ = world
    with mock.patch.object(camera_share, '_key_id', return_value='k1'):
        sem, taken = camera_share.media_slot_acquire()
        assert taken
        try:
            resp = get(client, keys['device'], '/cam-view/media/a.jpg')
            assert resp.status_code == 429
        finally:
            sem.release()
        ok = get(client, keys['device'], '/cam-view/media/a.jpg')
        assert ok.status_code == 200
        ok.close()


# ---------------------------------------------------------------- events

def test_events_cursor_paging_and_non_driver_empty(world):
    from datetime import datetime
    from aot.aot_flask.extensions import db
    from aot.databases.models import CameraEvent
    client, keys, app = world
    with app.app_context():
        for i in range(5):
            db.session.add(CameraEvent(camera_id='cam-ctl', kind='motion',
                                       received_at_utc=datetime(2026, 11, 1, 0, i),
                                       camera_time_utc=datetime(2026, 11, 1, 0, i) if i == 0 else None))
        db.session.commit()
    camera_share._reset_for_tests()
    first = get(client, keys['device'], '/cam-ctl/events', query_string={'limit': 2}).get_json()
    assert len(first['events']) == 2 and first['next'] == first['events'][-1]['id']
    assert first['events'][0]['camera_time'].endswith('+00:00')
    assert first['events'][1]['camera_time'] is None
    camera_share._reset_for_tests()
    second = get(client, keys['device'], '/cam-ctl/events',
                 query_string={'after': first['next'], 'limit': 10}).get_json()
    assert len(second['events']) == 3
    assert min(e['id'] for e in second['events']) > first['next']
    camera_share._reset_for_tests()
    done = get(client, keys['device'], '/cam-ctl/events',
               query_string={'after': second['next']}).get_json()
    assert done == {'events': [], 'next': second['next']}
    camera_share._reset_for_tests()
    other = get(client, keys['device'], '/cam-view/events').get_json()
    assert other == {'events': [], 'next': 0}


# ---------------------------------------------------------------- stream + capacity

def _limits(stage, **kw):
    from aot.utils import camera_capacity
    return dict(camera_capacity.LIMITS['high'][stage], tier='high', stage=stage, **kw)


def test_stream_capacity_429s_and_one_viewer_per_connection(world):
    from aot.utils import camera_capacity
    client, keys, _ = world

    class Full(object):
        @classmethod
        def set_camera_options(cls, cam):
            pass

        def __init__(self, unique_id=None):
            raise camera_capacity.ViewerLimitExceeded('camera', 1)

    with mock.patch('aot.aot_flask.camera.camera_opencv.Camera', Full):
        assert get(client, keys['device'], '/cam-view/stream').status_code == 429

    made = []

    class One(object):
        @classmethod
        def set_camera_options(cls, cam):
            pass

        def __init__(self, unique_id=None):
            made.append(unique_id)

    with mock.patch('aot.aot_flask.camera.camera_opencv.Camera', One), \
            mock.patch('aot.aot_flask.routes_general.gen', lambda v: iter([b'--frame\r\n'])):
        resp = get(client, keys['device'], '/cam-view/stream')
        assert resp.status_code == 200
        assert 'multipart/x-mixed-replace' in resp.mimetype
        resp.close()
    assert made == ['cam-view']                       # exactly one viewer object per connection


# ---------------------------------------------------------------- control

def test_control_needs_control_share_for_device_key(world):
    client, keys, _ = world
    assert post(client, keys['device'], '/cam-view/capture').status_code == 404      # view only
    assert post(client, keys['device'], '/cam-ctl-only/capture').status_code == 404  # control w/o view
    assert post(client, keys['device'], '/cam-off/timelapse', {'on': True}).status_code == 404
    assert post(client, keys['device'], '/cam-view/ptz/move').status_code == 404


def test_capture_busy_pending_done_and_audit_origin(world):
    from aot.aot_flask.extensions import db
    from aot.databases.models import AuditLog
    client, keys, app = world
    target = 'aot.aot_flask.routes_camera._run_capture'
    parent = {'X-AoT-Parent-Instance': 'parent-instance-0001'}
    with mock.patch(target, return_value=('busy', None)):
        assert post(client, keys['device'], '/cam-ctl/capture', headers=parent).status_code == 409
    with mock.patch(target, return_value=('pending', None)):
        resp = post(client, keys['device'], '/cam-ctl/capture', headers=parent)
        assert resp.status_code == 200 and resp.get_json()['pending'] is True
    with mock.patch(target, return_value=('done', ('/x', 'Still-1-20261101.jpg'))):
        resp = post(client, keys['device'], '/cam-ctl/capture', headers=parent)
        body = resp.get_json()
        assert resp.status_code == 200 and body['ref'] == 'camera:cam-ctl/Still-1-20261101.jpg'
        assert 'path' not in str(body).lower()
    with app.app_context():
        rows = AuditLog.query.filter_by(action='camera_capture', target_id='cam-ctl').all()
        assert len(rows) == 3
        assert all('"type": "parent"' in r.detail and 'parent-instance-0001' in r.detail for r in rows)


def test_ptz_ops_and_preset_set_is_refused(world):
    client, keys, app = world
    from aot.aot_flask.extensions import db
    from aot.databases.models import CameraDriver
    with app.app_context():
        db.session.add(CameraDriver(camera_id='cam-ctl', capabilities={
            'features': ['ptz.pan_tilt', 'ptz.preset', 'events.push'], 'attrs': {}}))
        db.session.commit()
    calls = []

    def fake(self, op, cid, arg=None):
        calls.append((op, cid, arg))
        return {'ok': op != 'ptz_keepalive', 'state': 'moving' if op != 'ptz_keepalive' else 'not_moving'}
    with mock.patch('aot.aot_client.DaemonControl.camera_control_call', fake):
        assert post(client, keys['device'], '/cam-ctl/ptz/move',
                    {'vector': [1, 0], 'speed': 0.5, 'evil': 1}).status_code == 200
        assert post(client, keys['device'], '/cam-ctl/ptz/goto', {'preset': '3'}).status_code == 200
        assert post(client, keys['device'], '/cam-ctl/ptz/stop').status_code == 200
        keep = post(client, keys['device'], '/cam-ctl/ptz/keepalive')
        assert keep.status_code == 409 and keep.get_json()['result']['state'] == 'not_moving'
        for refused in ('set_preset', 'remove_preset', 'day_night_set', 'alarm'):
            assert post(client, keys['device'], '/cam-ctl/ptz/' + refused).status_code in (403, 404)
    assert calls[0] == ('ptz_move', 'cam-ctl', {'vector': [1, 0], 'speed': 0.5})
    assert [c[0] for c in calls] == ['ptz_move', 'ptz_goto', 'ptz_stop', 'ptz_keepalive']
    # the request guard itself (method + path) never lets preset writes through for a device key
    assert not device_scope_allows('POST', '/api/cameras/shared/x/ptz/set_preset')
    assert post(client, keys['device'], '/cam-ctl/ptz/set_preset').status_code == 403


def test_ptz_not_available_without_ptz_capability(world):
    client, keys, _ = world
    assert post(client, keys['device'], '/cam-ctl/ptz/move').status_code == 404


def test_timelapse_and_record_switches(world):
    from aot.aot_flask.extensions import db
    from aot.databases.models import Camera
    client, keys, app = world
    assert post(client, keys['device'], '/cam-ctl/timelapse', {'on': 'yes'}).status_code == 400
    on = post(client, keys['device'], '/cam-ctl/timelapse', {'on': True, 'interval': 30, 'duration': 600})
    assert on.status_code == 200 and on.get_json()['interval'] == 30
    with app.app_context():
        cam = Camera.query.filter_by(unique_id='cam-ctl').first()
        assert cam.timelapse_started and cam.timelapse_interval == 30
        assert cam.timelapse_end_time - cam.timelapse_start_time == pytest.approx(600)
    assert post(client, keys['device'], '/cam-ctl/timelapse', {'on': False}).status_code == 200
    with app.app_context():
        assert not Camera.query.filter_by(unique_id='cam-ctl').first().timelapse_started
    assert post(client, keys['device'], '/cam-ctl/record', {'on': True}).status_code == 200
    with app.app_context():
        assert Camera.query.filter_by(unique_id='cam-ctl').first().capture_settings['record']['on'] is True
    status = get(client, keys['device'], '/cam-ctl/status').get_json()
    assert status['record']['on'] is True and status['timelapse']['on'] is False
    # a camera type that cannot record is refused, not silently switched
    add_camera(app, 'cam-usb', share_view=True, share_control=True)
    assert post(client, keys['device'], '/cam-usb/record', {'on': True}).status_code == 409


def test_other_key_scopes_are_not_narrowed_by_share_flags(world):
    client, keys, _ = world
    assert get(client, keys['full'], '/cam-off/status').status_code == 200
    assert post(client, keys['full'], '/cam-off/timelapse', {'on': False}).status_code == 200
    # a read-only key cannot write at all (the request guard)
    assert post(client, keys['readonly'], '/cam-off/timelapse', {'on': False}).status_code == 403
    assert get(client, keys['readonly'], '/cam-off/status').status_code == 200


def test_group_scope_hides_camera_from_scoped_device_key(share_app):
    from aot.aot_flask.extensions import db
    from aot.databases.models import GroupGrant, Role, Tab, User, UserGroup
    from aot.databases.models.user_group import RESOURCE_TAB
    with share_app.app_context():
        role = Role(name='Scoped', view_camera=True, edit_controllers=True, bypass_group_scope=False)
        db.session.add(role)
        db.session.add(Tab(unique_id='tab-x', name='T', page_type='input', position=0))
        db.session.commit()
        user = User(name='scoped', email='s@example.com', role_id=role.id)
        db.session.add(user)
        db.session.flush()
        key = base64.b64encode(user.issue_api_key('d', 'device')).decode()
        group = UserGroup(name='other')
        db.session.add(group)
        db.session.flush()
        db.session.add(GroupGrant(group_uuid=group.unique_id, resource_type=RESOURCE_TAB,
                                  resource_uuid='tab-x', level='operate'))
        db.session.commit()
    add_camera(share_app, 'cam-hidden', share_view=True, tab_id='tab-x', library='opencv')
    add_camera(share_app, 'cam-open', share_view=True, library='opencv')
    for uid in ('cam-hidden', 'cam-open'):
        write_still(share_app, uid)
    client = share_app.test_client()
    assert get(client, key, '/cam-hidden/status').status_code == 404
    assert get(client, key, '/cam-open/status').status_code == 200
    ids = {i['id'] for i in get(client, key, '').get_json()['cameras']}
    assert ids == {'cam-open'}


# ---------------------------------------------------------------- scope regexes

@pytest.mark.parametrize('path, allowed', [
    ('/api/cameras/shared/abc-1/capture', True),
    ('/api/cameras/shared/abc-1/timelapse/', True),
    ('/api/cameras/shared/abc-1/record', True),
    ('/api/cameras/shared/abc-1/ptz/move', True),
    ('/api/cameras/shared/abc-1/ptz/keepalive', True),
    ('/api/cameras/shared/abc-1/ptz/stop', True),
    ('/api/cameras/shared/abc-1/ptz/goto', True),
    ('/api/cameras/shared/abc-1/ptz/set_preset', False),
    ('/api/cameras/shared/abc-1/ptz/remove_preset', False),
    ('/api/cameras/shared/abc-1/ptz/', False),
    ('/api/cameras/shared/abc-1/status', False),
    ('/api/cameras/shared/abc-1/media', False),
    ('/api/cameras/shared/../outputs/x', False),
    ('/api/cameras/shared/a/b/capture', False),
    ('/api/cameras/capture_image/abc', False),
    ('/camera/capture/abc', False),
])
def test_scope_regex_allows_only_the_shared_control_posts(path, allowed):
    assert device_scope_allows('POST', path) is allowed
    assert device_scope_allows('PUT', path) is False


# ---------------------------------------------------------------- manifest

def test_manifest_cameras_block_and_contract(world):
    client, keys, _ = world
    resp = client.get('/api/device/manifest', headers=hdr(keys['device']))
    assert resp.status_code == 200
    doc = resp.get_json()
    assert doc['contract_version'] == 1
    assert {c['id'] for c in doc['cameras']} == {'cam-view', 'cam-ctl'}
    assert not any(c['id'] == 'cam-proxy' for c in doc['cameras'])
    text = resp.get_data(as_text=True).lower()
    for banned in ('password', 'rtsp', 'path_', 'custom_options', 'url_'):
        assert banned not in text
    # an old-style parent that only knows the original keys still parses it
    old_keys = {'contract_version', 'instance', 'outputs', 'measurements'}
    old_view = {k: doc[k] for k in old_keys}
    assert set(old_view) == old_keys and isinstance(old_view['outputs'], list)
    for item in doc['cameras']:
        assert {'id', 'name', 'type', 'view', 'control', 'caps', 'limits'} <= set(item)


def test_manifest_without_shared_cameras_has_empty_list(share_app):
    keys = make_world(share_app)
    add_camera(share_app, 'only-private')
    doc = share_app.test_client().get('/api/device/manifest', headers=hdr(keys['device'])).get_json()
    assert doc['cameras'] == [] and doc['contract_version'] == 1


def test_manifest_control_follows_group_scope(share_app):
    keys = make_world(share_app)
    add_camera(share_app, 'c', share_view=True, share_control=True)
    from aot.utils.device_manifest import build_manifest
    with share_app.app_context():
        hidden = build_manifest(can_operate=lambda uid: False, output_info={})
        shown = build_manifest(can_operate=lambda uid: True, output_info={})
    assert hidden['cameras'] == []                     # out of scope: not listed at all
    assert shown['cameras'][0]['control'] is True and shown['cameras'][0]['view'] is True


def test_csi_libcamera_streamer_works_like_the_others(share_app):
    """C2's camera_libcamera.Camera: stream cap, viewer counting and still fallback."""
    from aot.aot_flask.camera import camera_libcamera
    from aot.aot_flask.camera.base_camera import BaseCamera
    from aot.utils import camera_capacity
    keys = make_world(share_app)
    add_camera(share_app, 'cam-csi', share_view=True, library='libcamera', camera_type='csi')
    write_still(share_app, 'cam-csi')
    client = share_app.test_client()
    assert issubclass(camera_libcamera.Camera, BaseCamera)       # inherits viewer counting
    caps = get(client, keys['device'], '/cam-csi/status').get_json()['caps']
    assert 'stream' in caps
    # no stream thread running: snapshot is the last still, nothing is started
    with mock.patch.object(BaseCamera, '_ensure_thread', side_effect=AssertionError('started')):
        snap = get(client, keys['device'], '/cam-csi/snapshot')
    assert snap.status_code == 200 and snap.headers['X-Frame-Source'] == 'still'
    # capacity applies through BaseCamera._check_viewer_limit
    with mock.patch.object(camera_capacity, 'viewer_check',
                           return_value=camera_capacity.ViewerLimitExceeded('camera', 1)):
        resp = get(client, keys['device'], '/cam-csi/stream')
    assert resp.status_code == 429


# ---------------------------------------------------------------- review findings (R1..R6)

def test_info_for_device_key_has_no_urls_or_credentials(world):
    client, keys, app = world
    add_camera(app, 'cam-rtsp', share_view=True, library='ip_camera', camera_type='ip',
               url_stream='rtsp://admin:s3cret@10.0.0.9:554/s1', auth_username='admin')
    resp = client.get('/api/cameras/info/cam-rtsp', headers=hdr(keys['device']))
    assert resp.status_code == 200
    text = resp.get_data(as_text=True)
    assert 's3cret' not in text and 'rtsp://' not in text and 'admin' not in text
    assert set(resp.get_json()) == {'unique_id', 'name', 'width', 'height', 'library'}


def test_info_masks_credentials_for_users_who_cannot_edit(share_app):
    keys = make_world(share_app, edit_controllers=False)
    add_camera(share_app, 'cam-rtsp', library='ip_camera', camera_type='ip',
               url_stream='rtsp://admin:s3cret@10.0.0.9:554/s1', url_still='http://u:p@h/x.jpg')
    body = share_app.test_client().get('/api/cameras/info/cam-rtsp', headers=hdr(keys['full'])).get_json()
    assert body['url_stream'] == 'rtsp://10.0.0.9:554/s1' and body['url_still'] == 'http://h/x.jpg'
    assert 'auth_username' not in body


def test_info_unchanged_for_users_who_can_edit(world):
    client, keys, app = world
    add_camera(app, 'cam-rtsp2', library='ip_camera', camera_type='ip',
               url_stream='rtsp://admin:s3cret@10.0.0.9/s1', auth_username='admin')
    body = client.get('/api/cameras/info/cam-rtsp2', headers=hdr(keys['full'])).get_json()
    assert body['url_stream'] == 'rtsp://admin:s3cret@10.0.0.9/s1' and body['auth_username'] == 'admin'


@pytest.mark.parametrize('url, expected', [
    ('rtsp://u:p@h:554/a@b', 'rtsp://h:554/a@b'), ('rtsp://h/x', 'rtsp://h/x'),
    ('rtsp://u:p@h', 'rtsp://h'), ('', ''), (None, None), ('/dev/video0', '/dev/video0')])
def test_mask_userinfo(url, expected):
    assert camera_share.mask_userinfo(url) == expected


@pytest.mark.parametrize('path', ['/camera/scan/defaults', '/camera/scan/abc123'])
def test_scan_routes_are_404_for_device_key(world, path):
    client, keys, _ = world
    from aot.aot_client import DaemonControl
    with mock.patch.object(DaemonControl, 'camera_scan_result', side_effect=AssertionError('reached')):
        assert client.get(path, headers=hdr(keys['device'])).status_code == 404
    assert client.get(path, headers=hdr(keys['full'])).status_code != 404 or path.endswith('abc123')


def test_tmp_fallback_not_reachable_by_device_key(world):
    client, keys, app = world
    name = 'aot-share-test-secret.jpg'
    with open('/tmp/' + name, 'wb') as fh:
        fh.write(b'\xff\xd8tmp\xff\xd9')
    try:
        url = '/camera/cam-view/still/' + name
        assert client.get(url, headers=hdr(keys['device'])).data == b'Image not found'
        assert client.get(url, headers=hdr(keys['full'])).data == b'\xff\xd8tmp\xff\xd9'  # unchanged
    finally:
        os.remove('/tmp/' + name)


@pytest.mark.parametrize('path', ['/cam-view/status', '/cam-view/media', '/cam-view/events'])
def test_read_endpoints_are_rate_limited(world, path, monkeypatch):
    # A window far longer than any request, so a slow runner cannot let the second read slip past it.
    monkeypatch.setattr(camera_share, 'READ_MIN_INTERVAL_S', 60.0)
    client, keys, _ = world
    assert get(client, keys['device'], path).status_code == 200
    resp = get(client, keys['device'], path)
    assert resp.status_code == 429 and resp.headers['Retry-After']


def test_folder_scan_is_cached_briefly_and_state_is_bounded(world):
    from aot.tools.data_tools import camera_media
    client, keys, app = world
    with app.app_context():
        from aot.databases.models import Camera
        cam = Camera.query.filter_by(unique_id='cam-view').first()
        with mock.patch.object(camera_media, 'list_files', wraps=camera_media.list_files) as scan:
            for _ in range(5):
                camera_share.cached_files(cam, ('still',))
            assert scan.call_count == 1
        for i in range(camera_share._MAX_ENTRIES + 50):
            camera_share._scan_cache[('u%d' % i, ('still',))] = (time.monotonic(), [])
        camera_share.cached_files(cam, ('timelapse',))
        assert len(camera_share._scan_cache) <= camera_share._MAX_ENTRIES
    for i in range(camera_share._MAX_ENTRIES + 20):
        camera_share._rate_last[(('key', i), 'c')] = time.monotonic()
    camera_share.rate_allows('c', 0.1)
    assert len(camera_share._rate_last) <= camera_share._MAX_ENTRIES
    for i in range(camera_share._MAX_ENTRIES + 20):
        camera_share._media_slots[('key', i)] = __import__('threading').BoundedSemaphore(1)
    camera_share.media_slot_acquire()
    assert len(camera_share._media_slots) <= 2        # idle semaphores dropped, the live one kept


def test_session_users_get_separate_rate_buckets(world, share_app):
    from aot.databases.models import User
    client, keys, app = world
    with app.app_context():
        ids = {n: User.query.filter_by(name='u_' + n).first().get_id() for n in ('full', 'readonly')}
    codes = []
    for name in ('full', 'readonly', 'full'):
        c = app.test_client()
        with c.session_transaction() as sess:
            sess['_user_id'] = ids[name]
            sess['_fresh'] = True
        codes.append(c.get(BASE + '/cam-view/snapshot', headers={'Accept': 'application/vnd.aot.v1+json'}).status_code)
    assert codes == [200, 200, 429]          # users do not share one bucket; the same user does


def test_trailing_newline_does_not_pass_the_scope_regex():
    assert device_scope_allows('POST', '/api/cameras/shared/abc/capture')
    assert not device_scope_allows('POST', '/api/cameras/shared/abc/capture\n')
    assert not device_scope_allows('POST', '/api/cameras/shared/abc/ptz/move\n')
    assert not device_scope_allows('POST', '/api/outputs/abc\n')
