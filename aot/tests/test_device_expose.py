# coding=utf-8
"""Device design P4-P6: device page values, device_action driver, expose / unexpose routes.

Daemon, Influx and the child AoT are faked. The DB is a temp sqlite file.
"""
import ast
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

from aot.utils.device_panel import automation
from aot.utils.device_panel import capabilities as caps_mod

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _caps(with_off=True, source_ok=True, o1='out-1', o2='out-2'):
    on = caps_mod._action('on_c1', 'Turn on Valve', {}, 'normal', 'none', [], ['edit_controllers'])
    off = caps_mod._action('off_c1', 'Turn off Valve', {}, 'normal', 'none', [], ['edit_controllers'])
    duty = caps_mod._action('duty_c2', 'Set Fan duty', {}, 'normal', 'none', [], ['edit_controllers'])
    binds = {'on_c1': ('turn_on', o1, 0), 'duty_c2': ('set_duty', o2, 0)}
    actions = [on, duty]
    if with_off:
        actions.append(off)
        binds['off_c1'] = ('turn_off', o1, 0)
    return caps_mod.Capabilities(caps_mod.MODULE_REMOTE_AOT, [], actions,
                                 {'actions': binds}, source_ok=source_ok)


class _AppCase(unittest.TestCase):
    def setUp(self):
        from flask import Flask
        from flask_babel import Babel
        from aot.aot_flask.extensions import db
        import aot.databases.models  # noqa: F401
        self._tmp = tempfile.TemporaryDirectory()
        app = Flask(__name__)
        app.config.update(
            SQLALCHEMY_DATABASE_URI='sqlite:///' + os.path.join(self._tmp.name, 't.db'),
            SQLALCHEMY_TRACK_MODIFICATIONS=False, SECRET_KEY='s', TESTING=True,
            LOGIN_DISABLED=True, WTF_CSRF_ENABLED=False)
        db.init_app(app)
        Babel(app)
        self.app = app
        self.ctx = app.app_context()
        self.ctx.push()
        db.create_all()
        self.db = db
        from aot.databases.models import CustomController
        self.device = CustomController(name='Sub', device=caps_mod.MODULE_REMOTE_AOT,
                                       custom_options='{}')
        db.session.add(self.device)
        db.session.commit()

    def tearDown(self):
        self.db.session.remove()
        self.ctx.pop()
        self._tmp.cleanup()


class AutomationTest(_AppCase):
    def setUp(self):
        super().setUp()
        from aot.databases.models import Output
        self.o1 = Output(name='o1', output_type='remote_output')
        self.o2 = Output(name='o2', output_type='remote_output_pwm')
        self.db.session.add_all([self.o1, self.o2])
        self.db.session.commit()
        self._caps0 = _caps
        globals()['_caps'] = lambda **kw: self._caps0(o1=self.o1.unique_id, o2=self.o2.unique_id, **kw)

    def tearDown(self):
        globals()['_caps'] = self._caps0
        super().tearDown()

    def test_bound_output_that_is_device_action_refuses(self):
        self.o1.output_type = 'device_action'
        self.db.session.commit()
        self.assertEqual(self._resolve(_caps())[2]['code'], 'bad_bind')

    def test_missing_bound_output_refuses(self):
        self.db.session.delete(self.o1)
        self.db.session.commit()
        self.assertEqual(self._resolve(_caps())[2]['code'], 'bad_bind')

    def _resolve(self, caps, action='on_c1', kind='on_off'):
        with mock.patch.object(caps_mod, 'capabilities_for', return_value=caps):
            return automation.resolve(self.device.unique_id, action, kind)

    def test_exposable_lists_only_on_and_duty(self):
        ids = {a['action_id']: a['kind'] for a in automation.exposable_actions(_caps())}
        self.assertEqual(ids, {'on_c1': 'on_off', 'duty_c2': 'pwm'})

    def test_mavlink_upload_is_not_exposable(self):
        up = caps_mod._action('upload_mission', 'Upload', {}, 'high', 'two_step', [], ['edit_plots'])
        caps = caps_mod.Capabilities(caps_mod.MODULE_MAVLINK, [], [up], {'actions': {}})
        self.assertEqual(automation.exposable_actions(caps), [])

    def test_forbidden_action_ids_are_rejected_before_any_lookup(self):
        for bad in ('../x', 'on_c1; rm', '', None, 5, 'ON_C1', 'a' * 41):
            _c, _b, err = self._resolve(_caps(), action=bad)
            self.assertEqual(err['code'], 'bad_action', bad)
        # well-formed but not a capability of the device (flight commands stay unreachable)
        for absent in ('arm', 'takeoff', 'upload_mission', 'off_c1'):
            self.assertEqual(self._resolve(_caps(), action=absent)[2]['code'], 'action_gone', absent)

    def test_unknown_kind_rejected(self):
        self.assertEqual(self._resolve(_caps(), kind='takeoff')[2]['code'], 'bad_kind')

    def test_removed_capability_refuses(self):
        caps = _caps()
        caps.actions = [a for a in caps.actions if a['id'] != 'on_c1']
        self.assertEqual(self._resolve(caps)[2]['code'], 'action_gone')

    def test_kind_mismatch_refuses(self):
        # stored kind says pwm but the action is now an on/off action
        self.assertEqual(self._resolve(_caps(), kind='pwm')[2]['code'], 'action_gone')

    def test_unreadable_manifest_refuses_fail_closed(self):
        self.assertEqual(self._resolve(_caps(source_ok=False))[2]['code'], 'no_capabilities')

    def test_missing_device_refuses(self):
        with mock.patch.object(caps_mod, 'capabilities_for', return_value=_caps()):
            err = automation.resolve('nope', 'on_c1', 'on_off')[2]
        self.assertEqual(err['code'], 'no_device')

    def _run(self, state, action='on_c1', kind='on_off', amount=None, caps=None):
        ctl = mock.MagicMock()
        ctl.output_on_off.return_value = (0, 'ok')
        ctl.output_on.return_value = (0, 'ok')
        with mock.patch.object(caps_mod, 'capabilities_for', return_value=caps or _caps()), \
                mock.patch('aot.aot_client.DaemonControl', return_value=ctl), \
                mock.patch('aot.utils.audit.audit_log') as audit:
            res = automation.execute(self.device.unique_id, action, kind, state, amount, 'automation:t')
        return res, ctl, audit

    def test_on_calls_the_bound_output_with_duration(self):
        res, ctl, audit = self._run('on', amount=30)
        self.assertTrue(res['ok'])
        ctl.output_on_off.assert_called_once_with(self.o1.unique_id, True, output_channel=0,
                                                  output_type='sec', amount=30.0)
        self.assertIn('automation:t', audit.call_args.kwargs['detail'])

    def test_off_uses_the_partner_off_action(self):
        res, ctl, _a = self._run('off')
        self.assertTrue(res['ok'])
        ctl.output_on_off.assert_called_once_with(self.o1.unique_id, False, output_channel=0)

    def test_off_refused_when_partner_off_is_gone(self):
        res, ctl, _a = self._run('off', caps=_caps(with_off=False))
        self.assertEqual(res['code'], 'action_gone')
        ctl.output_on_off.assert_not_called()

    def test_pwm_sets_duty_and_range_checked(self):
        res, ctl, _a = self._run('on', action='duty_c2', kind='pwm', amount=40)
        self.assertTrue(res['ok'])
        ctl.output_on.assert_called_once_with(self.o2.unique_id, output_channel=0, output_type='pwm',
                                              amount=40.0)
        res, ctl, _a = self._run('on', action='duty_c2', kind='pwm', amount=140)
        self.assertEqual(res['code'], 'bad_args')
        ctl.output_on.assert_not_called()

    def test_failed_daemon_call_is_reported(self):
        ctl = mock.MagicMock()
        ctl.output_on_off.return_value = None
        with mock.patch.object(caps_mod, 'capabilities_for', return_value=_caps()), \
                mock.patch('aot.aot_client.DaemonControl', return_value=ctl):
            res = automation.execute(self.device.unique_id, 'on_c1', 'on_off', 'on')
        self.assertFalse(res['ok'])

    def test_no_dynamic_method_building_in_the_new_code(self):
        for rel in ('aot/utils/device_panel/automation.py', 'aot/outputs/device_action.py'):
            tree = ast.parse((ROOT / rel).read_text(encoding='utf-8'))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                    self.assertNotIn(node.func.id, ('getattr', 'eval', 'exec', '__import__'), rel)
                if isinstance(node, ast.Attribute):
                    self.assertNotEqual(node.attr, 'module_function', rel)


class DriverTest(unittest.TestCase):
    def _module(self, device_id='dev-1', parent='dev-1', kind='on_off', action='on_c1'):
        from aot.outputs import device_action
        mod = device_action.OutputModule.__new__(device_action.OutputModule)
        mod.logger = mock.MagicMock()
        mod.unique_id = 'out-x'
        mod.output = mock.MagicMock(parent_device_id=parent)
        mod.options_channels = {'device_id': [device_id], 'action_id': [action], 'kind': [kind]}
        mod.output_setup = True
        mod.output_states = {0: None}
        mod.last_known = None
        return mod

    def _switch(self, mod, *a, **kw):
        ctl = mock.MagicMock()
        ctl.device_action_run.return_value = {'ok': True}
        with mock.patch('aot.aot_client.DaemonControl', return_value=ctl):
            mod.output_switch(*a, **kw)
        return ctl

    def test_on_forwards_fixed_call_with_actor(self):
        mod = self._module()
        ctl = self._switch(mod, 'on', output_type='sec', amount=10)
        ctl.device_action_run.assert_called_once_with(
            'dev-1', 'on_c1', 'on_off', 'on', 10, 'automation:out-x')
        self.assertTrue(mod.is_on())

    def test_off_and_unknown_state(self):
        mod = self._module()
        self.assertIsNone(mod.is_on())
        self._switch(mod, 'off')
        self.assertFalse(mod.is_on())

    def test_pwm_forwards_duty(self):
        mod = self._module(kind='pwm', action='duty_c2')
        ctl = self._switch(mod, 'on', output_type='pwm', amount=55)
        ctl.device_action_run.assert_called_once_with(
            'dev-1', 'duty_c2', 'pwm', 'on', 55.0, 'automation:out-x')
        self.assertEqual(mod.is_on(), 55.0)

    def test_device_id_not_matching_parent_is_refused(self):
        mod = self._module(device_id='other-dev')
        ctl = self._switch(mod, 'on')
        ctl.device_action_run.assert_not_called()
        self.assertIsNone(mod.is_on())

    def test_bad_kind_refused(self):
        mod = self._module(kind='takeoff')
        ctl = self._switch(mod, 'on')
        ctl.device_action_run.assert_not_called()

    def test_invalid_duty_is_not_dispatched(self):
        mod = self._module(kind='pwm', action='duty_c2')
        ctl = self._switch(mod, 'on', output_type='pwm', amount='abc')
        ctl.device_action_run.assert_not_called()

    def test_refused_run_leaves_state_unknown(self):
        mod = self._module()
        ctl = mock.MagicMock()
        ctl.device_action_run.return_value = {'ok': False, 'code': 'action_gone'}
        with mock.patch('aot.aot_client.DaemonControl', return_value=ctl):
            mod.output_switch('on')
        self.assertIsNone(mod.is_on())


class RoutesTest(_AppCase):
    def setUp(self):
        super().setUp()
        from aot.aot_flask import routes_device
        self.rd = routes_device
        self.app.register_blueprint(routes_device.blueprint)
        self.client = self.app.test_client()
        self.perm = mock.patch('aot.aot_flask.utils.utils_general.user_has_permission',
                               return_value=True)
        self.scope = mock.patch('aot.aot_flask.access.scope.can_operate_device',
                                return_value=True)
        self.names = mock.patch.object(routes_device, 'device_module_names',
                                       return_value=[caps_mod.MODULE_REMOTE_AOT])
        self.caps = mock.patch.object(caps_mod, 'capabilities_for', return_value=_caps())
        for p in (self.perm, self.scope, self.names, self.caps):
            p.start()
            self.addCleanup(p.stop)

    def _fake_create(self, spec, parent, opts, error):
        from aot.databases.models import Output, OutputChannel
        out = Output(name=spec['name'], output_type='device_action',
                     parent_device_id=parent.unique_id)
        self.db.session.add(out)
        self.db.session.commit()
        self.db.session.add(OutputChannel(output_id=out.unique_id, channel=0,
                                          custom_options=json.dumps(spec['channels'][0])))
        self.db.session.commit()
        return out.unique_id

    def _expose(self, action='on_c1'):
        with mock.patch('aot.utils.device_blueprint._create_output_member',
                        side_effect=self._fake_create) as made, \
                mock.patch('aot.aot_flask.utils.utils_output.manipulate_output',
                           return_value={'error': []}):
            r = self.client.post('/device/%s/expose' % self.device.unique_id,
                                 json={'action_id': action})
        return r, made

    def test_expose_creates_one_output(self):
        r, made = self._expose()
        self.assertEqual(r.status_code, 200, r.data)
        self.assertTrue(r.get_json()['created'])
        spec = made.call_args.args[0]
        self.assertEqual(spec['device'], 'device_action')
        self.assertEqual(spec['channels'][0], {'device_id': self.device.unique_id,
                                               'action_id': 'on_c1', 'kind': 'on_off'})

    def test_expose_is_idempotent(self):
        first, _m = self._expose()
        second, made = self._expose()
        self.assertFalse(second.get_json()['created'])
        self.assertEqual(first.get_json()['output_id'], second.get_json()['output_id'])
        made.assert_not_called()
        from aot.databases.models import Output
        self.assertEqual(Output.query.filter_by(output_type='device_action').count(), 1)

    def test_expose_refuses_non_exposable_action(self):
        for bad in ('off_c1', 'arm', 'upload_mission', None, 3):
            r, made = self._expose(bad)
            self.assertEqual(r.status_code, 400, bad)
            made.assert_not_called()

    def test_permission_denied(self):
        with mock.patch('aot.aot_flask.utils.utils_general.user_has_permission',
                        return_value=False):
            r, made = self._expose()
        self.assertEqual(r.status_code, 403)
        made.assert_not_called()
        with mock.patch('aot.aot_flask.utils.utils_general.user_has_permission',
                        return_value=False):
            r = self.client.post('/device/%s/unexpose' % self.device.unique_id,
                                 json={'action_id': 'on_c1'})
        self.assertEqual(r.status_code, 403)

    def test_group_scope_denied(self):
        with mock.patch('aot.aot_flask.access.scope.can_operate_device', return_value=False), \
                mock.patch('aot.aot_flask.access.scope.deny_message', return_value='no'):
            r, made = self._expose()
        self.assertEqual(r.status_code, 403)
        made.assert_not_called()

    def test_unknown_or_non_device_row_is_404(self):
        r = self.client.post('/device/nope/expose', json={'action_id': 'on_c1'})
        self.assertEqual(r.status_code, 404)

    def test_unexpose_refused_with_referrers(self):
        self._expose()
        with mock.patch('aot.services.device_references.find_device_referrers',
                        return_value={'X': ['Sequence A']}) as find, \
                mock.patch('aot.aot_flask.utils.utils_output.output_del') as delete:
            find.side_effect = lambda ids, **kw: {ids[0]: ['Sequence A']}
            r = self.client.post('/device/%s/unexpose' % self.device.unique_id,
                                 json={'action_id': 'on_c1'})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.get_json()['referrers'], ['Sequence A'])
        delete.assert_not_called()

    def test_unexpose_deletes_when_unreferenced(self):
        self._expose()
        with mock.patch('aot.services.device_references.find_device_referrers', return_value={}), \
                mock.patch('aot.aot_flask.utils.utils_output.output_del',
                           return_value={'deleted': True, 'error': []}) as delete:
            r = self.client.post('/device/%s/unexpose' % self.device.unique_id,
                                 json={'action_id': 'on_c1'})
        self.assertEqual(r.status_code, 200)
        delete.assert_called_once()

    def test_unexpose_of_unexposed_action_is_404(self):
        r = self.client.post('/device/%s/unexpose' % self.device.unique_id,
                             json={'action_id': 'on_c1'})
        self.assertEqual(r.status_code, 404)

    def test_summary_carries_values_and_expose_state(self):
        self._expose()
        with mock.patch.object(self.rd, '_own_values', return_value=[
                {'measurement_id': 'm1', 'name': 'Temp', 'unit': 'C', 'value': 21.5,
                 'age_s': 5, 'max_age_s': 300, 'state': 'fresh'}]), \
                mock.patch.object(self.rd, 'parse_function_information', return_value={}):
            r = self.client.get('/device/%s/summary' % self.device.unique_id)
        body = r.get_json()
        self.assertEqual(body['own_values'][0]['state'], 'fresh')
        states = {a['action_id']: a['output_id'] is not None for a in body['expose']['actions']}
        self.assertEqual(states, {'on_c1': True, 'duty_c2': False})


class ValuesTest(_AppCase):
    def test_values_with_freshness(self):
        from aot.databases.models import DeviceMeasurements
        from aot.utils import device_page_values as dpv
        dm = DeviceMeasurements(device_id=self.device.unique_id, channel=0, name='Temp',
                                measurement='temperature', unit='C', is_enabled=True)
        gone = DeviceMeasurements(device_id=self.device.unique_id, channel=1, name='Old',
                                  measurement='humidity', unit='percent', is_enabled=True)
        gone.removed_at = dpv.utc_now().replace(tzinfo=None)
        self.db.session.add_all([dm, gone])
        self.db.session.commit()
        now = dpv.utc_now().timestamp()
        with mock.patch('aot.utils.influx.read_influxdb_single',
                        return_value=[now - 10, 21.5]):
            out = dpv.device_values(self.device)
        self.assertEqual([v['name'] for v in out], ['Temp'])
        self.assertEqual(out[0]['state'], 'fresh')
        self.assertEqual(out[0]['value'], 21.5)
        with mock.patch('aot.utils.influx.read_influxdb_single',
                        return_value=[now - 4000, 21.5]):
            self.assertEqual(dpv.device_values(self.device)[0]['state'], 'stale')
        with mock.patch('aot.utils.influx.read_influxdb_single', return_value=[None, None]):
            v = dpv.device_values(self.device)[0]
        self.assertEqual((v['state'], v['value']), ('none', None))

    def test_freshness_state(self):
        from aot.utils.device_page_values import freshness_state
        self.assertEqual(freshness_state(None, 300), 'none')
        self.assertEqual(freshness_state(300, 300), 'fresh')
        self.assertEqual(freshness_state(301, 300), 'stale')


class TemplateTest(unittest.TestCase):
    def test_page_has_values_and_expose_controls(self):
        html = (ROOT / 'aot/aot_flask/templates/pages/device.html').read_text(encoding='utf-8')
        for needle in ('own_values', 'device-expose-btn', '/unexpose', '/expose'):
            self.assertIn(needle, html)


if __name__ == '__main__':
    unittest.main()
