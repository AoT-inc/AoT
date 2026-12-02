# coding=utf-8
"""C3b S3a — remote camera rows made from the child's manifest (plan_cameras / sync_cameras)."""
import json

import pytest

from aot.tests.camera_share_support import share_app  # noqa: F401  (fixture)
from aot.utils import remote_aot_device as rad


def _item(cid='c1', name='Roof', view=True, control=True, caps=('still', 'ptz'), typ='vigi'):
    return {'id': cid, 'name': name, 'type': typ, 'view': view, 'control': control,
            'caps': list(caps), 'limits': {'tier': 'high', 'stream_fps_cap': 15, 'viewers_left': 8}}


# ---- plan (no DB) -------------------------------------------------------

def test_plan_creates_updates_and_marks_missing():
    plan = rad.plan_cameras([_item('a'), _item('b')], {'b', 'gone'})
    assert [i['id'] for i in plan['create']] == ['a']
    assert [i['id'] for i in plan['update']] == ['b']
    assert plan['missing'] == ['gone']


def test_plan_skips_proxy_and_unviewable():
    plan = rad.plan_cameras([_item('p', typ='remote_aot'), _item('v', view=False), _item('ok')], set())
    assert [i['id'] for i in plan['create']] == ['ok']
    assert plan['skipped'] == {'proxy': 1, 'not_viewable': 1}


def test_old_child_without_cameras_key_marks_nothing():
    assert rad.cameras_from_manifest({'contract_version': 1}) is None
    plan = rad.plan_cameras(None, {'a'})
    assert plan['missing'] == [] and plan['create'] == [] and plan['update'] == []


def test_empty_cameras_list_marks_all_missing():
    items = rad.cameras_from_manifest({'cameras': []})
    assert rad.plan_cameras(items, {'a'})['missing'] == ['a']


def test_options_carry_no_host_key_or_url():
    opts = rad.camera_options(_item(), 'dev-1', 'inst-9')
    text = json.dumps(opts).lower()
    for word in ('host', 'api_key', 'password', 'http', 'url'):
        assert word not in text
    assert opts['remote_device_id'] == 'dev-1' and opts['remote_camera_id'] == 'c1'
    assert opts['remote_instance_id'] == 'inst-9' and opts['control'] is True


# ---- DB -----------------------------------------------------------------

class _Dev:
    unique_id = 'dev-1'


def _rows(app):
    from aot.databases.models import Camera
    return Camera.query.filter_by(library='remote_aot').all()


def test_sync_creates_rows_once_without_daemon_flags(share_app):
    with share_app.app_context():
        notes = rad.sync_cameras(_Dev(), {'cameras': [_item('a'), _item('b')]}, '10.0.0.5', 'inst')
        assert any('created 2' in n for n in notes)
        rad.sync_cameras(_Dev(), {'cameras': [_item('a'), _item('b')]}, '10.0.0.5', 'inst')
        rows = _rows(share_app)
        assert len(rows) == 2
        for cam in rows:
            assert cam.library == 'remote_aot' and cam.camera_type == 'remote_aot'
            # the parent daemon must never try to capture these
            assert not cam.timelapse_started and not cam.timelapse_interval
            assert not cam.timelapse_next_capture and not cam.is_ai_view_enabled
            assert not (cam.capture_settings or {}).get('record')
            assert not cam.url_still and not cam.url_stream and not cam.auth_password
            assert '10.0.0.5' not in (cam.custom_options or '')
            assert '10.0.0.5' in cam.name


def test_sync_marks_unshared_camera_missing_but_keeps_row(share_app):
    with share_app.app_context():
        rad.sync_cameras(_Dev(), {'cameras': [_item('a'), _item('b')]}, 'h', 'i')
        rad.sync_cameras(_Dev(), {'cameras': [_item('a')]}, 'h', 'i')
        by = {json.loads(c.custom_options)['remote_camera_id']: json.loads(c.custom_options)
              for c in _rows(share_app)}
        assert by['a']['remote_state'] == 'ok'
        assert by['b']['remote_state'] == 'missing' and by['b']['control'] is False


def test_sync_refreshes_caps_and_control(share_app):
    with share_app.app_context():
        rad.sync_cameras(_Dev(), {'cameras': [_item('a', control=False, caps=('still',))]}, 'h', 'i')
        rad.sync_cameras(_Dev(), {'cameras': [_item('a', control=True, caps=('still', 'ptz'))]}, 'h', 'i')
        opts = json.loads(_rows(share_app)[0].custom_options)
        assert opts['control'] is True and 'ptz' in opts['caps']


def test_sync_skips_self_and_old_child(share_app):
    with share_app.app_context():
        assert rad.sync_cameras(_Dev(), {'cameras': [_item('a')]}, 'h', 'i', is_self=True) == []
        assert _rows(share_app) == []
        rad.sync_cameras(_Dev(), {'cameras': [_item('a')]}, 'h', 'i')
        rad.sync_cameras(_Dev(), {'contract_version': 1}, 'h', 'i')
        assert json.loads(_rows(share_app)[0].custom_options)['remote_state'] == 'ok'


def test_sync_caps_new_cameras_per_save(share_app, monkeypatch):
    monkeypatch.setattr(rad, 'MAX_NEW_CAMERAS_PER_SAVE', 2)
    with share_app.app_context():
        notes = rad.sync_cameras(_Dev(), {'cameras': [_item(str(n)) for n in range(5)]}, 'h', 'i')
        assert len(_rows(share_app)) == 2
        assert any('3 more' in n for n in notes)


def test_client_comes_from_the_device_options_only(share_app, monkeypatch):
    from aot.aot_flask.extensions import db
    from aot.databases.models import CustomController
    monkeypatch.setattr('aot.utils.database.db_retrieve_table_daemon',
                        lambda model, **kw: model.query.filter_by(**kw).first())
    with share_app.app_context():
        db.session.add(CustomController(
            unique_id='dev-1', device='device_remote_aot', name='Remote',
            custom_options=json.dumps({'host': '10.0.0.5:8084', 'api_key': 'k', 'scheme': 'http'})))
        db.session.commit()
        rad.sync_cameras(_Dev(), {'cameras': [_item('a')]}, '10.0.0.5', 'i')
        client, cid = rad.client_for_camera(_rows(share_app)[0])
        assert cid == 'a' and client.host == '10.0.0.5:8084' and client.api_key == 'k'
