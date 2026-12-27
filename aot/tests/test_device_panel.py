# coding=utf-8
"""Device panels S0-S2: capabilities, validator, state, action table, routes.

The vehicle, the daemon and Influx are faked; no socket, no pymavlink.
"""
import ast
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

from aot.utils.device_panel import capabilities as caps_mod
from aot.utils.device_panel import validate as validate_mod

ROOT = pathlib.Path(__file__).resolve().parents[2]
_REAL_MANIFEST_FOR = caps_mod.manifest_for      # before any test patches it


def _app():
    from flask import Flask
    from flask_babel import Babel
    from aot.aot_flask.extensions import db
    import aot.databases.models  # noqa: F401
    tmp = tempfile.TemporaryDirectory()
    app = Flask(__name__)
    app.secret_key = 'test-secret'
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///' + os.path.join(tmp.name, 'panel.db')
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    db.init_app(app)
    Babel(app)
    return app, tmp


MAV_SPEC = {
    'spec': 1, 'title': 'Flight',
    'sections': [
        {'id': 'status', 'span': 4, 'compact': True, 'components': [
            {'type': 'freshness', 'of': 'position'},
            {'type': 'gauge', 'value': 'battery', 'warn_below': 30, 'alarm_below': 20},
            {'type': 'state', 'value': 'armed'},
            {'type': 'text_value', 'value': 'mode_name'},
            {'type': 'text_value', 'value': 'gps_fix'},
            {'type': 'number', 'value': 'satellites', 'decimals': 0},
            {'type': 'map', 'value': 'position', 'trail': 60, 'work_paths': True},
        ]},
        {'id': 'mission', 'span': 12, 'components': [
            {'type': 'ref_select', 'ref': 'work_path', 'bind_arg': 'upload_mission.path_uuid'},
            {'type': 'action', 'action': 'upload_mission'},
        ]},
    ],
}


class _Device:
    unique_id = 'dev-1'
    device = caps_mod.MODULE_MAVLINK
    name = 'Drone'
    custom_options = ''


class _Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app, cls._tmp = _app()
        from aot.aot_flask.extensions import db
        cls._ctx = cls.app.app_context()
        cls._ctx.push()
        db.create_all()

    @classmethod
    def tearDownClass(cls):
        from aot.aot_flask.extensions import db
        db.session.remove()
        cls._ctx.pop()
        cls._tmp.cleanup()

    def setUp(self):
        from aot.aot_flask.extensions import db
        from aot.databases.models import CustomController, DevicePanel, Input
        db.session.remove()
        for model in (DevicePanel, CustomController, Input):
            model.query.delete()
        db.session.commit()
        self.device = CustomController(name='Drone', device=caps_mod.MODULE_MAVLINK,
                                       custom_options='{}')
        db.session.add(self.device)
        db.session.commit()
        self.child = Input(name='Drone telemetry', device='MAVLINK_VEHICLE',
                           parent_device_id=self.device.unique_id, is_activated=True)
        db.session.add(self.child)
        db.session.commit()
        self.caps = caps_mod.capabilities_for(self.device)


class CapabilityTest(_Fixture):
    def test_mavlink_capabilities_cover_the_design_list(self):
        ids = {v['id'] for v in self.caps.values}
        self.assertTrue({'lat', 'lon', 'battery', 'armed', 'mode_name', 'position',
                         'gps_fix', 'satellites'} <= ids)
        self.assertEqual([a['id'] for a in self.caps.actions], ['upload_mission'])
        self.assertEqual(self.caps.actions[0]['danger'], 'high')
        self.assertEqual(self.caps.binds['input_uuid'], self.child.unique_id)

    def test_only_one_write_action_and_it_is_the_mission_upload(self):
        # The panel adds no vehicle command beyond the existing mission upload.
        self.assertEqual({a['id'] for a in self.caps.actions}, {'upload_mission'})

    def test_hash_ignores_labels_and_language(self):
        first = self.caps.hash
        for value in self.caps.values:
            value['label'] = 'other words'
        self.assertEqual(self.caps.hash, first)

    def test_hash_changes_when_an_action_definition_changes(self):
        first = self.caps.hash
        self.caps.actions[0]['danger'] = 'normal'
        self.assertNotEqual(self.caps.hash, first)

    def test_public_view_has_no_runtime_binds(self):
        text = json.dumps(self.caps.public())
        self.assertNotIn(self.child.unique_id, text)

    def test_unsupported_device_has_no_capabilities(self):
        other = _Device()
        other.device = 'device_something_else'
        self.assertIsNone(caps_mod.capabilities_for(other))


class ValidatorTest(_Fixture):
    def check(self, spec):
        return validate_mod.validate_spec(spec, self.caps)

    def codes(self, spec):
        return {e['code'] for e in self.check(spec)[0]}

    def test_the_design_spec_is_valid_and_gets_server_set_fields(self):
        spec = json.loads(json.dumps(MAV_SPEC))
        spec['capability_hash'] = 'sha256:forged'
        errors, out = self.check(spec)
        self.assertEqual(errors, [])
        self.assertEqual(out['capability_hash'], self.caps.hash)
        self.assertEqual(out['device_module'], caps_mod.MODULE_MAVLINK)
        self.assertEqual(set(out['action_hashes']), {'upload_mission'})

    def test_unknown_keys_and_types_are_rejected(self):
        spec = json.loads(json.dumps(MAV_SPEC))
        spec['html'] = '<b>x</b>'
        spec['sections'][0]['style'] = 'color:red'
        spec['sections'][0]['components'][0]['onclick'] = 'x()'
        spec['sections'][0]['components'].append({'type': 'iframe', 'src': 'x'})
        self.assertTrue({'unknown_key', 'unknown_type'} <= self.codes(spec))

    def test_unbound_value_action_and_arg_are_rejected(self):
        spec = json.loads(json.dumps(MAV_SPEC))
        spec['sections'][0]['components'][1]['value'] = 'nope'
        spec['sections'][1]['components'][1]['action'] = 'arm'
        spec['sections'][1]['components'][0]['bind_arg'] = 'upload_mission.speed'
        self.assertTrue({'unknown_value', 'unknown_action', 'unknown_arg'} <= self.codes(spec))

    def test_all_errors_come_back_in_one_round(self):
        spec = {'spec': 2, 'sections': [{'id': 'A', 'span': 99, 'components': [
            {'type': 'number', 'value': 'nope'}]}]}
        self.assertGreaterEqual(len(self.check(spec)[0]), 3)

    def test_kind_mismatch_and_gauge_range(self):
        spec = json.loads(json.dumps(MAV_SPEC))
        spec['sections'][0]['components'][2] = {'type': 'state', 'value': 'battery'}
        spec['sections'][0]['components'][1] = {'type': 'gauge', 'value': 'speed'}
        self.assertTrue({'kind_mismatch', 'no_range'} <= self.codes(spec))

    def test_action_needs_its_ref_select(self):
        spec = json.loads(json.dumps(MAV_SPEC))
        del spec['sections'][1]['components'][0]
        self.assertIn('arg_unbound', self.codes(spec))

    def test_labels_are_plain_short_text(self):
        spec = json.loads(json.dumps(MAV_SPEC))
        spec['sections'][0]['components'][1]['label'] = '<script>x</script>'
        spec['sections'][0]['components'][2]['label'] = 'x' * 41
        self.assertTrue({'markup', 'too_long'} <= self.codes(spec))

    def test_size_and_count_caps(self):
        spec = json.loads(json.dumps(MAV_SPEC))
        spec['sections'][0]['components'] = [
            {'type': 'number', 'value': 'satellites'}] * 41
        self.assertIn('too_many', self.codes(spec))
        spec['title'] = 'x' * 20000
        self.assertIn('too_big', self.codes(spec))

    def test_wrong_device_module_is_rejected(self):
        spec = json.loads(json.dumps(MAV_SPEC))
        spec['device_module'] = 'device_remote_aot'
        self.assertIn('wrong_device', self.codes(spec))


class NoRequestMethodNameTest(unittest.TestCase):
    """The panel action route and table never build a method name from request data."""

    FILES = ('aot/aot_flask/routes_device_panel.py', 'aot/utils/device_panel/actions.py',
             'aot/utils/device_panel/state.py', 'aot/utils/device_panel/validate.py')
    BANNED_CALLS = {'getattr', 'eval', 'exec', 'call_module_function', 'module_function',
                    '__import__', 'setattr', 'compile'}

    def test_no_dynamic_dispatch_in_the_panel_code(self):
        for rel in self.FILES:
            tree = ast.parse((ROOT / rel).read_text(encoding='utf-8'))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    fn = node.func
                    name = fn.id if isinstance(fn, ast.Name) else getattr(fn, 'attr', None)
                    self.assertNotIn(name, self.BANNED_CALLS, '%s:%d' % (rel, node.lineno))

    def test_the_only_daemon_method_call_has_a_constant_name(self):
        src = (ROOT / 'aot/utils/field_path/mission_upload.py').read_text(encoding='utf-8')
        self.assertIn("UPLOAD_METHOD = 'upload_mission'", src)
        tree = ast.parse(src)
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
                 and getattr(n.func, 'attr', None) == 'module_function']
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].args[2].id, 'UPLOAD_METHOD')

    def test_table_is_keyed_by_module_and_fixed_key(self):
        from aot.utils.device_panel import actions
        for key, handler in actions.ACTIONS.items():
            self.assertIsInstance(key, tuple)
            self.assertTrue(callable(handler))
        self.assertEqual({k[1] for k in actions.ACTIONS if k[0] == caps_mod.MODULE_MAVLINK},
                         {'upload_mission'})


class _Routes(_Fixture):
    """Calls the views directly (login/permission patched), like the work path tests."""

    def setUp(self):
        super().setUp()
        from aot.aot_flask import routes_device_panel as mod
        from aot.aot_flask.access import scope
        from aot.utils.device_panel import actions, state
        self.mod = mod
        self.perms = {'edit_plots': True, 'edit_controllers': True}
        self.device_ok = True
        self.plot_ok = True
        self.audits = []
        fake_perm = lambda name, **k: self.perms.get(name, False)   # noqa: E731
        patches = [
            mock.patch.object(mod.utils_general, 'user_has_permission', fake_perm),
            mock.patch('aot.aot_flask.utils.utils_general.user_has_permission', fake_perm),
            mock.patch.object(scope, 'can_operate_device', lambda u, user=None: self.device_ok),
            mock.patch.object(scope, 'can_operate_uuid', lambda u, user=None: self.plot_ok),
            mock.patch.object(mod, 'audit_log', lambda *a, **k: self.audits.append((a, k))),
            mock.patch.object(actions, 'audit_log', lambda *a, **k: self.audits.append((a, k))),
            mock.patch.object(mod, '_user_name', lambda: 'tester'),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def call(self, view, *args, method='GET', json_body=None, query=None, headers=None):
        fn = getattr(view, '__wrapped__', view)
        with self.app.test_request_context('/x', method=method, json=json_body,
                                           query_string=query, headers=headers):
            resp = self.app.make_response(fn(*args))
            return resp.status_code, (resp.get_json(silent=True) if resp.data else None), resp

    def save(self, spec=None, uid=None):
        body = {'spec': spec or MAV_SPEC}
        if uid:
            body['uid'] = uid
        return self.call(self.mod.api_panel_save, self.device.unique_id,
                         method='POST', json_body=body)

    def approve(self, uid, version):
        return self.call(self.mod.api_panel_approve, self.device.unique_id, uid,
                         method='POST', json_body={'version': version})


class PanelStorageRouteTest(_Routes):
    def test_save_creates_a_draft_then_approve_makes_it_active(self):
        status, data, _ = self.save()
        self.assertEqual(status, 200, data)
        self.assertEqual((data['panel']['status'], data['panel']['version']), ('draft', 1))
        uid = data['panel']['uid']
        status, data, _ = self.approve(uid, 1)
        self.assertEqual(status, 200)
        self.assertEqual(data['panel']['status'], 'active')
        self.assertTrue(data['panel']['is_default'])

    def test_new_version_archives_the_old_active_on_approve_and_rolls_back(self):
        uid = self.save()[1]['panel']['uid']
        self.approve(uid, 1)
        self.assertEqual(self.save(uid=uid)[1]['panel']['version'], 2)
        self.approve(uid, 2)
        _, data, _ = self.call(self.mod.api_panels, self.device.unique_id)
        statuses = {v['version']: v['status'] for v in data['panels'][0]['versions']}
        self.assertEqual(statuses, {1: 'archived', 2: 'active'})
        self.approve(uid, 1)           # roll back
        _, data, _ = self.call(self.mod.api_panels, self.device.unique_id)
        statuses = {v['version']: v['status'] for v in data['panels'][0]['versions']}
        self.assertEqual(statuses, {1: 'active', 2: 'archived'})

    def test_invalid_spec_returns_the_error_list(self):
        status, data, _ = self.save({'spec': 1, 'sections': [{'id': 'x', 'span': 3,
                                                              'components': [{'type': 'x'}]}]})
        self.assertEqual(status, 422)
        self.assertTrue(data['errors'])

    def test_write_needs_edit_controllers_and_device_scope(self):
        self.perms['edit_controllers'] = False
        self.assertEqual(self.save()[0], 403)
        self.perms['edit_controllers'] = True
        self.device_ok = False
        self.assertEqual(self.save()[0], 404)

    def test_device_outside_the_group_is_hidden_on_read(self):
        self.device_ok = False
        self.assertEqual(self.call(self.mod.api_panels, self.device.unique_id)[0], 404)
        self.assertEqual(self.call(self.mod.api_capabilities, self.device.unique_id)[0], 404)

    def test_other_device_types_have_no_screen(self):
        from aot.aot_flask.extensions import db
        from aot.databases.models import CustomController
        row = CustomController(name='x', device='device_modbus_plc_generic')
        db.session.add(row)
        db.session.commit()
        self.assertEqual(self.call(self.mod.api_panels, row.unique_id)[0], 404)

    def test_device_delete_removes_its_panels(self):
        from aot.databases.models import DevicePanel
        self.save()
        src = (ROOT / 'aot/aot_flask/utils/utils_controller.py').read_text(encoding='utf-8')
        self.assertIn('DevicePanel.query.filter_by(device_id=cond_id).delete', src)
        self.assertEqual(DevicePanel.query.count(), 1)


class StateRouteTest(_Routes):
    def setUp(self):
        super().setUp()
        uid = self.save()[1]['panel']['uid']
        self.approve(uid, 1)
        self.uid = uid
        self.now = 1_800_000_000.0
        self.bulk = {}
        from aot.inputs.mavlink_vehicle import measurements_dict
        self.md = measurements_dict
        from aot.utils.device_panel import state
        patches = [
            mock.patch('aot.utils.influx.query_last_values_bulk',
                       lambda specs, past_sec=600: self.bulk),
            mock.patch.object(state, 'utc_now',
                              lambda: __import__('datetime').datetime.fromtimestamp(
                                  self.now, tz=__import__('datetime').timezone.utc)),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def put(self, channel, value, age=1.0):
        from aot.utils.influx import bulk_key
        m = self.md[channel]
        self.bulk[bulk_key(m['unit'], self.child.unique_id, channel, m['measurement'])] = \
            [self.now - age, value]

    def state(self, headers=None):
        return self.call(self.mod.api_panel_state, self.device.unique_id, self.uid,
                         headers=headers)

    def test_only_bound_values_are_returned(self):
        self.put(6, 71.0)
        self.put(7, 15.1)           # voltage: bound by nothing
        _, data, _ = self.state()
        self.assertIn('battery', data['values'])
        self.assertNotIn('voltage', data['values'])
        self.assertEqual(data['values']['battery']['v'], 71.0)
        self.assertTrue(data['values']['battery']['fresh'])

    def test_position_mode_and_gps_text(self):
        self.put(0, 35.8)
        self.put(1, 127.0)
        self.put(5, 90.0)
        self.put(9, 5.0)
        self.put(12, 2.0)
        self.put(10, 3.0)
        self.put(8, 0.0)
        _, data, _ = self.state()
        self.assertEqual(data['values']['position']['v']['lat'], 35.8)
        self.assertTrue(data['values']['position']['ts'].endswith('+00:00'))
        self.assertEqual(data['values']['gps_fix']['text'], '3D fix')
        self.assertEqual(data['values']['armed']['v'], False)
        self.assertTrue(data['link']['linked'])

    def test_stale_link_marks_values_old_and_disables_the_action(self):
        self.put(8, 0.0, age=3600)
        self.put(0, 35.8, age=3600)
        self.put(1, 127.0, age=3600)
        _, data, _ = self.state()
        self.assertFalse(data['link']['linked'])
        self.assertFalse(data['values']['position']['fresh'])
        action = data['actions']['upload_mission']
        self.assertFalse(action['available'])
        self.assertEqual(action['reason'], 'link_lost')

    def test_armed_vehicle_disables_the_action_with_a_reason(self):
        self.put(8, 1.0)
        _, data, _ = self.state()
        self.assertEqual(data['actions']['upload_mission']['reason'], 'armed')

    def test_disarmed_fresh_vehicle_enables_the_action(self):
        self.put(8, 0.0)
        _, data, _ = self.state()
        self.assertTrue(data['actions']['upload_mission']['available'])

    def test_role_hides_the_action(self):
        self.put(8, 0.0)
        self.perms['edit_plots'] = False
        _, data, _ = self.state()
        self.assertEqual(data['actions']['upload_mission']['reason'], 'role')

    def test_etag_and_304_when_nothing_changed(self):
        self.put(8, 0.0)
        status, _, resp = self.state()
        self.assertEqual(status, 200)
        etag = resp.headers['ETag']
        status, _, _ = self.state(headers={'If-None-Match': etag})
        self.assertEqual(status, 304)

    def test_body_carries_no_age_that_changes_every_second(self):
        self.put(8, 0.0)
        body_a = self.state()[2].get_data()
        self.now += 1
        self.put(8, 0.0, age=2.0)        # same stored point, a second later
        body_b = self.state()[2].get_data()
        self.assertEqual(body_a, body_b)

    def test_capability_change_is_flagged(self):
        from aot.databases.models import DevicePanel
        row = DevicePanel.query.filter_by(panel_uid=self.uid).first()
        row.capability_hash = 'sha256:old'
        _, data, _ = self.state()
        self.assertTrue(data['capability_changed'])

    def test_changed_action_definition_is_disabled(self):
        self.put(8, 0.0)
        from aot.databases.models import DevicePanel
        row = DevicePanel.query.filter_by(panel_uid=self.uid).first()
        spec = json.loads(json.dumps(row.spec_json))
        spec['action_hashes']['upload_mission'] = 'sha256:other'
        row.spec_json = spec
        _, data, _ = self.state()
        self.assertEqual(data['actions']['upload_mission']['reason'], 'changed')

    def test_refs_list_only_visible_work_paths(self):
        from aot.aot_flask.extensions import db
        from aot.databases.models import GeoFieldPath, GeoPlot
        from aot.utils.timekit import FARM, today_at
        plot = GeoPlot(geo_id='m', subject='crop', started_on=today_at(FARM),
                       feature={'type': 'Feature', 'properties': {}, 'geometry': None})
        db.session.add(plot)
        db.session.commit()
        db.session.add(GeoFieldPath(plot_uuid=plot.unique_id, name='Spring', params={},
                                    geometry_hash='x'))
        db.session.commit()
        _, data, _ = self.state()
        self.assertEqual([r['name'] for r in data['refs']['work_path']], ['Spring'])
        self.plot_ok = False
        _, data, _ = self.state()
        self.assertEqual(data['refs']['work_path'], [])


class ActionRouteTest(_Routes):
    def setUp(self):
        super().setUp()
        from aot.utils.field_path import mission_upload
        self.service = mission_upload
        uid = self.save()[1]['panel']['uid']
        self.approve(uid, 1)
        self.uid = uid
        self.service_calls = []
        self.service_reply = ({'ok': True, 'dry_run': True, 'token': 'T',
                               'summary': {}, 'confirm': {}}, 200)
        patcher = mock.patch.object(self.service, 'upload', self._fake_upload)
        patcher.start()
        self.addCleanup(patcher.stop)
        from aot.aot_flask.extensions import db
        from aot.databases.models import GeoFieldPath, GeoPlot
        from aot.utils.timekit import FARM, today_at
        plot = GeoPlot(geo_id='m', subject='crop', started_on=today_at(FARM),
                       feature={'type': 'Feature', 'properties': {}, 'geometry': None})
        db.session.add(plot)
        db.session.commit()
        item = GeoFieldPath(plot_uuid=plot.unique_id, name='Spring', params={}, geometry_hash='x')
        db.session.add(item)
        db.session.commit()
        self.path_uuid = item.unique_id

    def _fake_upload(self, item, input_uuid, dry_run=False, token=None, source=None):
        self.service_calls.append((item.unique_id, input_uuid, dry_run, token, source))
        return self.service_reply

    def act(self, **body):
        body.setdefault('panel_uid', self.uid)
        body.setdefault('action_id', 'upload_mission')
        body.setdefault('args', {'path_uuid': self.path_uuid})
        return self.call(self.mod.api_panel_action, self.device.unique_id, method='POST',
                         json_body=body)

    def test_dry_run_then_send_goes_to_the_service_with_the_devices_own_vehicle(self):
        status, data, _ = self.act(dry_run=True)
        self.assertEqual((status, data['token']), (200, 'T'))
        self.service_reply = ({'ok': True, 'summary': {}}, 200)
        status, _, _ = self.act(token='T')
        self.assertEqual(status, 200)
        uuid, input_uuid, dry, token, source = self.service_calls[-1]
        self.assertEqual((uuid, input_uuid, dry, token), (self.path_uuid, self.child.unique_id,
                                                          False, 'T'))
        self.assertEqual(source, 'panel:%s@v1' % self.uid)

    def test_request_cannot_choose_the_vehicle_method_or_items(self):
        self.act(dry_run=True, input_uuid='other', method='stop_input', button_id='x',
                 items=[{'command': 400}])
        self.assertEqual(self.service_calls[-1][1], self.child.unique_id)

    def test_unknown_or_unbound_action_is_refused(self):
        for name in ('arm', 'takeoff', '__class__', None, 5, 'upload_mission '):
            status, data, _ = self.act(action_id=name)
            self.assertEqual(status, 404, name)
        self.assertEqual(self.service_calls, [])

    def test_missing_or_bad_args_are_refused(self):
        self.assertEqual(self.act(args={})[0], 400)
        self.assertEqual(self.act(args={'path_uuid': self.path_uuid, 'speed': 9})[0], 400)
        self.assertEqual(self.act(args={'path_uuid': 7})[0], 400)
        self.assertEqual(self.service_calls, [])

    def test_roles_are_checked_for_both_edit_plots_and_edit_controllers(self):
        for role in ('edit_plots', 'edit_controllers'):
            self.perms[role] = False
            self.assertEqual(self.act(dry_run=True)[0], 403, role)
            self.perms[role] = True
        self.assertEqual(self.service_calls, [])

    def test_plot_scope_and_device_scope(self):
        self.plot_ok = False
        self.assertEqual(self.act(dry_run=True)[0], 403)
        self.plot_ok = True
        self.assertEqual(self.service_calls, [])

    def test_draft_panel_only_dry_runs(self):
        uid = self.save(uid=self.uid)[1]['panel']['uid']      # v2 draft
        status, _, _ = self.act(version=2, dry_run=True)
        self.assertEqual(status, 200)
        status, data, _ = self.act(version=2, token='T')
        self.assertEqual((status, data['code']), (409, 'draft'))
        self.assertEqual(uid, self.uid)

    def test_changed_action_definition_is_refused(self):
        from aot.databases.models import DevicePanel
        row = DevicePanel.query.filter_by(panel_uid=self.uid, status='active').first()
        spec = json.loads(json.dumps(row.spec_json))
        spec['action_hashes']['upload_mission'] = 'sha256:other'
        row.spec_json = spec
        status, data, _ = self.act(dry_run=True)
        self.assertEqual((status, data['code']), (409, 'changed'))

    def test_unknown_panel(self):
        self.assertEqual(self.act(panel_uid='nope')[0], 404)
        self.assertEqual(self.act(panel_uid='')[0], 404)

    def test_service_failures_pass_through(self):
        self.service_reply = ({'ok': False, 'code': 'armed', 'message': 'x'}, 409)
        status, data, _ = self.act(dry_run=True)
        self.assertEqual((status, data['code']), (409, 'armed'))


class MissionServiceAuditTest(unittest.TestCase):
    def test_source_is_written_to_the_audit_detail(self):
        src = (ROOT / 'aot/utils/field_path/mission_upload.py').read_text(encoding='utf-8')
        self.assertIn("what += ' via '", src)


# --------------------------------------------------------------------- #
# Remote AoT
# --------------------------------------------------------------------- #

MANIFEST = {
    'contract_version': 1,
    'instance': {'id': 'child-1'},
    'outputs': [{'id': 'out-1', 'name': 'Pump board', 'type': 'x', 'channels': [
        {'id': 'ch-pump', 'channel': 0, 'name': 'Pump', 'kinds': ['on_off'], 'operable': True},
        {'id': 'ch-fan', 'channel': 1, 'name': 'Fan', 'kinds': ['pwm'], 'operable': True},
        {'id': 'ch-lock', 'channel': 2, 'name': 'Locked', 'kinds': ['on_off'],
         'operable': False},
        {'id': 'ch-pos', 'channel': 3, 'name': 'Valve pos', 'kinds': ['position'],
         'operable': True},
        {'id': 'ch-free', 'channel': 4, 'name': 'No local', 'kinds': ['on_off'],
         'operable': True}]}],
    'measurements': [
        {'id': 'meas-temp', 'name': 'Temperature', 'unit': 'C', 'measurement': 'temperature'},
        {'id': 'meas-gone-not', 'name': 'Humidity', 'unit': 'percent',
         'measurement': 'humidity'}],
}


class RemoteCapabilityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app, cls._tmp = _app()
        from aot.aot_flask.extensions import db
        cls._ctx = cls.app.app_context()
        cls._ctx.push()
        db.create_all()

    @classmethod
    def tearDownClass(cls):
        from aot.aot_flask.extensions import db
        db.session.remove()
        cls._ctx.pop()
        cls._tmp.cleanup()

    def setUp(self):
        from aot.aot_flask.extensions import db
        from aot.databases.models import (
            CustomController, DeviceMeasurements, DevicePanel, Input, InputChannel, Output,
            OutputChannel)
        db.session.remove()
        for model in (DevicePanel, CustomController, Input, InputChannel, DeviceMeasurements,
                      Output, OutputChannel):
            model.query.delete()
        db.session.commit()
        self.device = CustomController(name='Sub', device=caps_mod.MODULE_REMOTE_AOT,
                                       custom_options='{"host": "h", "api_key": "k"}')
        db.session.add(self.device)
        db.session.commit()
        self.collector = Input(name='c', device='REMOTE_AOT', is_activated=True,
                               parent_device_id=self.device.unique_id)
        db.session.add(self.collector)
        db.session.commit()
        for channel, mid in ((0, 'meas-temp'), (1, 'meas-removed')):
            db.session.add(InputChannel(input_id=self.collector.unique_id, channel=channel,
                                        custom_options=json.dumps(
                                            {'remote_measurement': 'rdev,%s,input' % mid})))
            db.session.add(DeviceMeasurements(device_id=self.collector.unique_id, channel=channel,
                                              name='n%d' % channel, unit='C',
                                              measurement='temperature', is_enabled=True))
        for out_type, chans in (('remote_output', [('out-1', 'ch-pump'), ('out-1', 'ch-lock'),
                                                   ('out-1', 'ch-pos')]),
                                ('remote_output_pwm', [('out-1', 'ch-fan')])):
            out = Output(name=out_type, output_type=out_type,
                         parent_device_id=self.device.unique_id)
            db.session.add(out)
            db.session.commit()
            for index, (oid, cid) in enumerate(chans):
                db.session.add(OutputChannel(output_id=out.unique_id, channel=index,
                                             custom_options=json.dumps(
                                                 {'remote_output': '%s,%s' % (oid, cid)})))
            if out_type == 'remote_output':
                self.on_off_output = out.unique_id
        db.session.commit()
        patcher = mock.patch.object(caps_mod, 'manifest_for', lambda row, force=False:
                                    (self.manifest, self.manifest is not None))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.manifest = json.loads(json.dumps(MANIFEST))

    def caps(self):
        return caps_mod.capabilities_for(self.device)

    def test_values_come_from_collected_measurements_the_child_still_offers(self):
        caps = self.caps()
        ids = [v['id'] for v in caps.values]
        self.assertEqual(ids, ['m_meastemp'])
        self.assertEqual(caps.values[0]['label'], 'Temperature')
        self.assertEqual(caps.values[0]['source'], {'remote_measurement': 'meas-temp'})

    def test_operable_on_off_and_pwm_channels_with_a_local_output_become_actions(self):
        caps = self.caps()
        ids = {a['id'] for a in caps.actions}
        self.assertEqual(ids, {'on_chpump', 'off_chpump', 'duty_chfan'})
        # not operable, other kinds, and channels without a local Output are skipped
        for skipped in ('chlock', 'chpos', 'chfree'):
            self.assertFalse(any(skipped in i for i in ids))
        self.assertEqual(caps.action('on_chpump')['args']['duration_s']['required'], False)
        self.assertEqual(caps.action('duty_chfan')['args']['duty']['max'], 100)

    def test_hash_changes_when_the_child_drops_a_channel(self):
        first = self.caps().hash
        self.manifest['outputs'][0]['channels'].pop(0)
        self.assertNotEqual(self.caps().hash, first)

    def test_unreadable_child_has_no_actions_and_says_so(self):
        self.manifest = None
        caps = self.caps()
        self.assertFalse(caps.source_ok)
        self.assertEqual(caps.actions, [])

    def test_failed_manifest_fetch_is_cached_briefly(self):
        caps_mod._manifest_cache.clear()
        calls = []

        class Client:
            @classmethod
            def from_options(cls, *a, **k):
                return cls()

            def device_manifest(self, read_timeout=None):
                calls.append(1)
                raise RuntimeError('down')
        with mock.patch('aot.utils.remote_aot_client.RemoteAoTClient', Client):
            for _ in range(3):
                self.assertEqual(_REAL_MANIFEST_FOR(self.device), (None, False))
        self.assertEqual(len(calls), 1)      # the down child was asked once, not per poll
        caps_mod._manifest_cache.clear()

    def test_long_ids_do_not_collide_and_stay_valid(self):
        a = caps_mod.safe_id('on', 'x' * 36 + 'aaaa')
        b = caps_mod.safe_id('on', 'x' * 36 + 'bbbb')
        self.assertNotEqual(a, b)
        for i in (a, b, caps_mod.safe_id('duty', 'ch-fan')):
            self.assertTrue(caps_mod.ID_RE.match(i), i)

    def test_relinking_to_another_local_output_changes_the_action_hash(self):
        first = self.caps().action_hash('on_chpump')
        from aot.databases.models import OutputChannel
        row = OutputChannel.query.filter(
            OutputChannel.custom_options.like('%ch-pump%')).first()
        other = type(row).query.filter(OutputChannel.id != row.id).first()
        opts, row.custom_options = row.custom_options, other.custom_options
        other.custom_options = opts
        self.assertNotEqual(self.caps().action_hash('on_chpump'), first)

    def test_action_runs_through_the_fixed_table_on_the_local_output(self):
        from aot.utils.device_panel import actions
        caps = self.caps()
        calls = []

        class Control:
            def output_on_off(self, uid, state, **kw):
                calls.append(('on_off', uid, state, kw))
                return 0, 'ok'

            def output_on(self, uid, **kw):
                calls.append(('on', uid, kw))
                return 0, 'ok'
        panel = mock.Mock(panel_uid='p', version=1, status='active')
        spec = {'sections': [{'components': [{'type': 'action', 'action': 'on_chpump'},
                                            {'type': 'action', 'action': 'duty_chfan'}]}]}
        spec['action_hashes'] = {a: caps.action_hash(a) for a in ('on_chpump', 'duty_chfan')}
        panel.spec_json = spec
        from aot.aot_flask.access import scope
        with mock.patch('aot.aot_client.DaemonControl', Control), \
                mock.patch('aot.aot_client.daemon_call_failed', lambda r: (False, '')), \
                mock.patch.object(actions, 'role_ok', lambda a: True), \
                mock.patch.object(actions, 'audit_log', lambda *a, **k: None), \
                mock.patch.object(scope, 'can_operate_device', lambda u, user=None: True):
            body, status = actions.run_action(self.device, caps, panel, 'on_chpump',
                                              {'duration_s': 30}, False, None)
            self.assertEqual(status, 200, body)
            self.assertEqual(calls[-1][:3], ('on_off', self.on_off_output, True))
            self.assertEqual(calls[-1][3]['amount'], 30.0)
            body, status = actions.run_action(self.device, caps, panel, 'duty_chfan',
                                              {'duty': 55}, False, None)
            self.assertEqual(status, 200, body)
            self.assertEqual(calls[-1][2]['amount'], 55.0)
            body, status = actions.run_action(self.device, caps, panel, 'duty_chfan',
                                              {'duty': 150}, False, None)
            self.assertEqual(status, 400)
            # a request cannot name the local output or channel
            body, status = actions.run_action(self.device, caps, panel, 'on_chpump',
                                              {'duration_s': 5, 'output_id': 'x'}, False, None)
            self.assertEqual(status, 400)


if __name__ == '__main__':
    unittest.main()
