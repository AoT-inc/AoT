# coding=utf-8
"""P8 (plan A): convert a children-mode sub-AoT device to owned values, and back.

Only the values side changes. The child remote_output Outputs keep their rows, ids, channel
options and referrers (they own the lease, state poll and dispatch). The DB is a temp sqlite
file; the child AoT, daemon and input deletion are faked.
"""
import json
import os
import tempfile
import unittest
from unittest import mock

from aot.utils import remote_aot_convert as conv
from aot.utils import remote_aot_values as rav

KEY = 'dev-1,m-1,input'
MANIFEST = {'measurements': [
    {'id': 'm-1', 'device_id': 'dev-1', 'device_type': 'input', 'name': 'Temp',
     'measurement': 'temperature', 'unit': 'C'},
    {'id': 'm-2', 'device_id': 'dev-1', 'device_type': 'input', 'name': 'Hum',
     'measurement': 'humidity', 'unit': 'percent'}]}


class _Base(unittest.TestCase):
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
        from aot.databases.models import (
            CustomController, DeviceMeasurements, Input, InputChannel, Output, OutputChannel)
        self.device = CustomController(name='Sub', device=conv.MODULE, is_activated=False,
                                       custom_options=json.dumps({'host': 'h'}))
        self.inp = Input(name='Collect', device=conv.INPUT_DEVICE, is_activated=True)
        self.out = Output(name='Valve', output_type='remote_output')
        db.session.add_all([self.device, self.inp, self.out])
        db.session.commit()
        self.inp.parent_device_id = self.device.unique_id
        self.out.parent_device_id = self.device.unique_id
        db.session.add_all([
            InputChannel(input_id=self.inp.unique_id, channel=0,
                         custom_options=json.dumps({'remote_measurement': KEY})),
            DeviceMeasurements(device_id=self.inp.unique_id, channel=0, name='Temp',
                               measurement='temperature', unit='C'),
            OutputChannel(output_id=self.out.unique_id, channel=0,
                          custom_options=json.dumps({'remote_output': 'o1,c1'}))])
        db.session.commit()
        self.restart = mock.patch.object(conv, '_restart', return_value=[])
        self.restart.start()

    def tearDown(self):
        self.restart.stop()
        self.db.session.remove()
        self.ctx.pop()
        self._tmp.cleanup()

    def mode(self):
        self.db.session.refresh(self.device)
        return rav.values_mode(rav.load_options(self.device.custom_options))

    def snapshot(self):
        from aot.databases.models import Output, OutputChannel
        return ([(o.unique_id, o.output_type, o.parent_device_id) for o in Output.query.order_by(Output.id)],
                [(c.output_id, c.custom_options) for c in OutputChannel.query.order_by(OutputChannel.id)])


class PlanTest(_Base):
    def test_plan_lists_outputs_input_and_keys_and_changes_nothing(self):
        before = (self.snapshot(), self.device.custom_options)
        plan = conv.build_plan(self.device)
        self.assertTrue(plan['can_convert'])
        self.assertEqual([(o['id'], o['action'], o['link']) for o in plan['outputs']],
                         [(self.out.unique_id, 'keep', 'o1,c1')])
        self.assertEqual(plan['input']['keys'], [KEY])
        self.assertTrue(plan['input']['deletable'])
        self.assertEqual((self.snapshot(), self.device.custom_options), before)

    def test_plan_reports_referrers_and_blocks_deletable(self):
        from aot.databases.models import CustomController
        self.db.session.add(CustomController(
            name='Seq', device='x', custom_options=json.dumps({'o': self.out.unique_id,
                                                               'i': self.inp.unique_id})))
        self.db.session.commit()
        plan = conv.build_plan(self.device)
        self.assertTrue(plan['outputs'][0]['referrers'])
        self.assertTrue(plan['input']['referrers'])
        self.assertFalse(plan['input']['deletable'])

    def test_owned_and_foreign_devices_cannot_convert(self):
        self.device.custom_options = json.dumps({'values_mode': 'owned'})
        self.assertEqual(conv.build_plan(self.device)['reason'], 'already_owned')
        self.device.device = 'other'
        self.assertEqual(conv.build_plan(self.device)['reason'], 'not_sub_aot')


class ApplyTest(_Base):
    def test_apply_flips_mode_and_keeps_outputs_and_referrers(self):
        from aot.databases.models import CustomController, DeviceMeasurements
        from aot.services.device_references import find_device_referrers
        from aot.utils.device_panel.capabilities import _remote_links
        self.db.session.add(CustomController(
            name='Seq', device='x', custom_options=json.dumps({'o': self.out.unique_id})))
        self.db.session.commit()
        snap = self.snapshot()
        refs = find_device_referrers([self.out.unique_id])
        ok, res = conv.apply_conversion(self.device, manifest=MANIFEST)
        self.assertTrue(ok, res)
        self.assertEqual(self.mode(), rav.MODE_OWNED)
        self.assertTrue(rav.load_options(self.device.custom_options).get(conv.CONVERTED_KEY))
        self.assertEqual(self.snapshot(), snap)                       # ids, drivers, channels
        self.assertEqual(find_device_referrers([self.out.unique_id]), refs)
        self.assertIn('o1,c1', _remote_links(self.device))            # dispatch still binds it
        self.assertEqual(DeviceMeasurements.query.filter_by(device_id=self.device.unique_id).count(), 2)

    def test_no_delete_by_default(self):
        from aot.databases.models import Input
        with mock.patch('aot.aot_flask.utils.utils_input.input_del') as dele:
            ok, _r = conv.apply_conversion(self.device, manifest=MANIFEST)
        self.assertTrue(ok)
        dele.assert_not_called()
        self.assertIsNotNone(Input.query.filter_by(unique_id=self.inp.unique_id).first())

    def test_explicit_delete_runs_only_when_unreferenced(self):
        with mock.patch('aot.aot_flask.utils.utils_input.input_del',
                        return_value={'error': []}) as dele:
            ok, res = conv.apply_conversion(self.device, delete_input=True, manifest=MANIFEST)
        self.assertTrue(ok)
        dele.assert_called_once_with(self.inp.unique_id)
        self.assertTrue(res['deleted_input'])

    def test_referenced_input_is_never_deleted_even_when_asked(self):
        from aot.databases.models import CustomController
        self.db.session.add(CustomController(
            name='Seq', device='x', custom_options=json.dumps({'i': self.inp.unique_id})))
        self.db.session.commit()
        with mock.patch('aot.aot_flask.utils.utils_input.input_del') as dele:
            ok, _r = conv.apply_conversion(self.device, delete_input=True, manifest=MANIFEST)
        self.assertTrue(ok)
        dele.assert_not_called()

    def test_failure_while_defining_values_stays_children(self):
        original = self.device.custom_options
        with mock.patch.object(rav, 'sync_owned_values', side_effect=RuntimeError('boom')):
            ok, res = conv.apply_conversion(self.device, manifest=MANIFEST)
        self.assertFalse(ok)
        self.assertEqual(res['code'], 'failed')
        self.assertEqual(self.mode(), rav.MODE_CHILDREN)
        self.assertEqual(self.device.custom_options, original)

    def test_failure_at_the_flip_stays_children_with_outputs_untouched(self):
        snap = self.snapshot()
        with mock.patch.object(conv, '_save_options', side_effect=RuntimeError('boom')):
            ok, _r = conv.apply_conversion(self.device, manifest=MANIFEST)
        self.assertFalse(ok)
        self.assertEqual(self.mode(), rav.MODE_CHILDREN)
        self.assertNotIn(conv.CONVERTED_KEY, rav.load_options(self.device.custom_options))
        self.assertEqual(self.snapshot(), snap)

    def test_unreadable_manifest_changes_nothing(self):
        with mock.patch('aot.utils.device_panel.capabilities.manifest_for',
                        return_value=(None, False)):
            ok, res = conv.apply_conversion(self.device)
        self.assertFalse(ok)
        self.assertEqual(res['code'], 'manifest_unreadable')
        self.assertEqual(self.mode(), rav.MODE_CHILDREN)

    def test_rollback_restores_children_and_keeps_values(self):
        from aot.databases.models import DeviceMeasurements
        conv.apply_conversion(self.device, manifest=MANIFEST)
        ok, res = conv.rollback(self.device)
        self.assertTrue(ok)
        self.assertTrue(res['input_present'])
        self.assertEqual(self.mode(), rav.MODE_CHILDREN)
        self.assertEqual(DeviceMeasurements.query.filter_by(device_id=self.device.unique_id).count(), 2)

    def test_rollback_refused_for_a_natively_owned_device(self):
        self.device.custom_options = json.dumps({'values_mode': 'owned'})
        ok, res = conv.rollback(self.device)
        self.assertFalse(ok)
        self.assertEqual(res['code'], 'not_converted')


class SkipTest(_Base):
    def test_active_legacy_input_keys_are_collected_and_inactive_are_not(self):
        with mock.patch.object(conv, '_daemon_scope', side_effect=_scope):
            self.assertEqual(conv.active_input_keys(self.device.unique_id), {KEY})
            self.inp.is_activated = False
            self.db.session.commit()
            self.assertEqual(conv.active_input_keys(self.device.unique_id), set())

    def test_poller_skips_keys_the_legacy_input_still_collects(self):
        row = lambda uid, ch: mock.Mock(unique_id=uid, channel=ch, measurement='t', unit='C',
                                        removed_at=None)
        keys = {'a': KEY, 'b': 'dev-1,m-2,input'}
        client = mock.Mock()
        client.data_batch.return_value = [[(1700000000.0, 1.0)]]
        poller = rav.OwnedValuesPoller(
            'dev', {'value_map': keys}, client, lambda: [row('a', 0), row('b', 1)],
            skip_keys_loader=lambda: {KEY})
        with mock.patch.object(poller, 'write_values'):
            poller.step()
        items = client.data_batch.call_args[0][0]
        self.assertEqual([i['measurement_id'] for i in items], ['m-2'])


def _scope():
    import contextlib
    from aot.aot_flask.extensions import db
    return contextlib.nullcontext(db.session)


class FailClosedTest(_Base):
    def test_loader_error_writes_nothing_and_raises(self):
        client = mock.Mock()
        poller = rav.OwnedValuesPoller(
            'dev', {'value_map': {'a': KEY}}, client,
            lambda: [mock.Mock(unique_id='a', channel=0, measurement='t', unit='C', removed_at=None)],
            skip_keys_loader=mock.Mock(side_effect=RuntimeError('db locked')))
        with mock.patch.object(poller, 'write_values') as write:
            with self.assertRaises(RuntimeError):
                poller.step()
        write.assert_not_called()
        client.data_batch.assert_not_called()

    def test_module_loader_reraises_instead_of_returning_empty(self):
        from aot.functions.custom_functions import device_remote_aot as mod
        with mock.patch.object(conv, '_daemon_scope', side_effect=RuntimeError('db locked')):
            with self.assertRaises(RuntimeError):
                mod._legacy_keys('x')

    def test_cleanup_failure_still_answers_not_converted(self):
        with mock.patch.object(rav, 'sync_owned_values', side_effect=RuntimeError('boom')), \
                mock.patch.object(self.db.session, 'commit', side_effect=RuntimeError('db dead')):
            ok, res = conv.apply_conversion(self.device, manifest=MANIFEST)
        self.assertFalse(ok)
        self.assertEqual(res['code'], 'failed')


class RoutesTest(_Base):
    def setUp(self):
        super().setUp()
        from aot.aot_flask import routes_device
        self.app.register_blueprint(routes_device.blueprint)
        self.client = self.app.test_client()
        self.perm = mock.patch('aot.aot_flask.utils.utils_general.user_has_permission',
                               return_value=True)
        self.scope = mock.patch('aot.aot_flask.access.scope.can_operate_device',
                                return_value=True)
        self.names = mock.patch.object(routes_device, 'device_module_names',
                                       return_value=[conv.MODULE])
        self.perm_m, self.scope_m = self.perm.start(), self.scope.start()
        self.names.start()

    def tearDown(self):
        self.perm.stop(); self.scope.stop(); self.names.stop()
        super().tearDown()

    def url(self, tail):
        return '/device/%s/convert/%s' % (self.device.unique_id, tail)

    def test_plan_and_apply_and_rollback(self):
        r = self.client.get(self.url('plan'))
        self.assertTrue(r.get_json()['plan']['can_convert'])
        with mock.patch('aot.utils.device_panel.capabilities.manifest_for',
                        return_value=(MANIFEST, True)):
            r = self.client.post(self.url('apply'), json={})
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(self.client.post(self.url('rollback'), json={}).status_code, 200)

    def test_restart_failure_is_reported_as_partial(self):
        self.restart.stop()
        with mock.patch.object(conv, '_restart', return_value=['activation failed']), \
                mock.patch('aot.utils.device_panel.capabilities.manifest_for',
                           return_value=(MANIFEST, True)):
            r = self.client.post(self.url('apply'), json={})
        self.restart.start()
        body = r.get_json()
        self.assertTrue(body['ok'] and body['partial'])
        self.assertEqual(body['warnings'], ['activation failed'])

    def test_role_without_edit_controllers_is_denied(self):
        self.perm_m.return_value = False
        for method, tail in (('get', 'plan'), ('post', 'apply'), ('post', 'rollback')):
            r = getattr(self.client, method)(self.url(tail))
            self.assertEqual(r.status_code, 403, tail)
        self.assertEqual(self.mode(), rav.MODE_CHILDREN)

    def test_group_scope_denies(self):
        self.scope_m.return_value = False
        with mock.patch('aot.aot_flask.access.scope.deny_message', return_value='no'):
            r = self.client.post(self.url('apply'), json={})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.mode(), rav.MODE_CHILDREN)

    def test_only_true_deletes_input(self):
        with mock.patch('aot.utils.device_panel.capabilities.manifest_for',
                        return_value=(MANIFEST, True)), \
                mock.patch('aot.aot_flask.utils.utils_input.input_del') as dele:
            self.client.post(self.url('apply'), json={'delete_input': 'yes'})
        dele.assert_not_called()


if __name__ == '__main__':
    unittest.main()
