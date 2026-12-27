# coding=utf-8
"""Device panel AI path (S4 + P7): draft, approval-only activation, preview/execute operate."""
import unittest
from unittest import mock

from aot.tests.test_device_panel import MAV_SPEC, _Fixture
from aot.tools import tool_registry as R
from aot.tools.aot_data_tool_service import AoTDataToolService as S


class _Base(_Fixture):
    def setUp(self):
        super().setUp()
        from aot.aot_flask.extensions import db
        from aot.databases.models import Role, User
        p = mock.patch('aot.utils.device_panel.store.audit_log', lambda *a, **k: None)
        p.start()
        self.addCleanup(p.stop)
        self.role = Role(name='AiCtl', edit_controllers=True)
        self.weak = Role(name='AiWeak', edit_controllers=False)
        db.session.add_all([self.role, self.weak])
        db.session.commit()
        self.boss = User(name='boss', role_id=self.role.id, is_enabled=True)
        self.guest = User(name='viewer', role_id=self.weak.id, is_enabled=True)
        db.session.add_all([self.boss, self.guest])
        db.session.commit()

    def tearDown(self):
        from aot.aot_flask.extensions import db
        from aot.databases.models import Role, User
        db.session.rollback()
        User.query.delete()
        Role.query.filter(Role.name.in_(['AiCtl', 'AiWeak'])).delete(synchronize_session=False)
        db.session.commit()

    def as_user(self, user):
        from aot.aot_flask.access import write_scope
        return write_scope.acting_as(user.unique_id)

    def rows(self, status):
        from aot.databases.models import DevicePanel
        return DevicePanel.query.filter_by(device_id=self.device.unique_id, status=status).all()

    def draft(self, **kw):
        return S.save_device_panel_draft(device_id=self.device.unique_id, params=MAV_SPEC, **kw)


class DraftAndActivateTest(_Base):
    def test_draft_is_an_ai_draft_never_active(self):
        out = self.draft(agent_id='a1')
        self.assertEqual((out['status'], out['panel_status']), ('success', 'draft'))
        self.assertEqual([(r.created_via, r.created_by) for r in self.rows('draft')],
                         [('ai', 'ai:a1')])
        self.assertEqual(self.rows('active'), [])

    def test_invalid_spec_uses_the_web_validator(self):
        bad = dict(MAV_SPEC, sections=[{'id': 's', 'span': 4, 'components': [
            {'type': 'number', 'value': 'nope'}]}])
        out = S.save_device_panel_draft(device_id=self.device.unique_id, params=bad)
        self.assertEqual((out['status'], out['code']), ('error', 'invalid_spec'))
        self.assertEqual(self.rows('draft'), [])

    def test_a_persons_draft_is_not_overwritten(self):
        from aot.aot_flask.extensions import db
        uid = self.draft()['panel_uid']
        mine = self.rows('draft')[0]
        mine.created_via = 'user'
        db.session.commit()
        out = self.draft(panel_uid=uid)
        self.assertEqual(out['version'], 2)
        self.assertEqual(sorted((r.version, r.created_via) for r in self.rows('draft')),
                         [(1, 'user'), (2, 'ai')])

    def test_activate_needs_the_panel_and_a_person_with_control(self):
        uid = self.draft()['panel_uid']
        dev = self.device.unique_id
        self.assertEqual(S.activate_device_panel(device_id=dev)['code'], 'panel_required')
        self.assertEqual(S.activate_device_panel(device_id=dev, panel_uid=uid)['code'],
                         'no_approver')
        with self.as_user(self.guest):
            self.assertEqual(S.activate_device_panel(device_id=dev, panel_uid=uid)['code'],
                             'role')
        self.assertEqual(self.rows('active'), [])

    def test_activate_records_the_human_as_approver(self):
        uid = self.draft(agent_id='a1')['panel_uid']
        with self.as_user(self.boss):
            out = S.activate_device_panel(device_id=self.device.unique_id, panel_uid=uid)
        self.assertEqual(out['panel_status'], 'active')
        row = self.rows('active')[0]
        self.assertEqual((row.approved_by, row.created_by), ('boss', 'ai:a1'))

    def test_activate_names_only_the_asked_panel(self):
        a = self.draft()['panel_uid']
        self.draft()
        with self.as_user(self.boss):
            S.activate_device_panel(device_id=self.device.unique_id, panel_uid=a)
        self.assertEqual([r.panel_uid for r in self.rows('active')], [a])
        self.assertEqual(len(self.rows('draft')), 1)

    def test_tool_classes_put_a_person_between_the_ai_and_every_effect(self):
        for name in ('save_device_panel_draft', 'activate_device_panel'):
            self.assertIn(name, R.write_tools())
            self.assertNotIn(name, R.config_only_tools())
        from aot.tools.mcp_safety_gate import PHYSICAL_TOOLS
        self.assertIn('operate_device_action', PHYSICAL_TOOLS)
        self.assertIn('operate_device_action', R.approval_required_tools())


class OperateTest(_Base):
    def setUp(self):
        super().setUp()
        self.draft()
        with self.as_user(self.boss):
            S.activate_device_panel(device_id=self.device.unique_id,
                                    panel_uid=self.rows('draft')[0].panel_uid)
        from aot.utils.device_panel import actions
        self.spy = mock.Mock(side_effect=lambda ctx: (
            {'ok': True, 'token': 'SVC', 'confirm': {'title': 'Upload', 'lines': ['3 points']}}
            if ctx['dry_run'] else {'ok': True}, 200))
        key = (actions.caps_mod.MODULE_MAVLINK, actions.caps_mod.MAV_UPLOAD_ACTION)
        for p in (mock.patch.dict(actions.ACTIONS, {key: self.spy}),
                  mock.patch('aot.tools.data_tools.device_panel._ai_role_ok', lambda a: True)):
            p.start()
            self.addCleanup(p.stop)
        self.call = dict(device_id=self.device.unique_id, action='upload_mission',
                         params={'path_uuid': 'x'}, agent_id='ag9')

    def preview(self):
        return S.operate_device_action(**self.call)

    def test_without_a_token_it_only_previews_and_sends_nothing(self):
        out = self.preview()
        self.assertEqual((out['status'], out['dispatched']), ('preview', False))
        self.assertEqual(out['lines'], ['3 points'])
        self.assertTrue(all(c.args[0]['dry_run'] for c in self.spy.call_args_list))

    def test_a_run_needs_the_token_and_a_person_with_control(self):
        token = self.preview()['confirm_token']
        self.assertEqual(S.operate_device_action(confirm_token=token, **self.call)['code'],
                         'no_approver')
        with self.as_user(self.guest):
            self.assertEqual(S.operate_device_action(confirm_token=token, **self.call)['code'],
                             'role')
        self.assertTrue(all(c.args[0]['dry_run'] for c in self.spy.call_args_list))

    def test_run_passes_the_service_token_and_an_ai_audit_source(self):
        token = self.preview()['confirm_token']
        with self.as_user(self.boss):
            out = S.operate_device_action(confirm_token=token, **self.call)
        self.assertEqual((out['status'], out['approved_by']), ('success', 'boss'))
        last = self.spy.call_args_list[-1].args[0]
        self.assertEqual((last['dry_run'], last['token'], last['source']),
                         (False, 'SVC', 'ai:ag9'))

    def test_token_does_not_fit_other_arguments_or_a_forged_token(self):
        token = self.preview()['confirm_token']
        with self.as_user(self.boss):
            other = dict(self.call, params={'path_uuid': 'y'})
            self.assertEqual(S.operate_device_action(confirm_token=token, **other)['code'],
                             'bad_token')
            self.assertEqual(S.operate_device_action(confirm_token='forged', **self.call)['code'],
                             'bad_token')
        self.assertTrue(all(c.args[0]['dry_run'] for c in self.spy.call_args_list))

    def test_approval_text_carries_the_signed_preview(self):
        from aot.tools import mcp_safety_gate as gate
        token = self.preview()['confirm_token']
        text = gate.read_back_text('operate_device_action', dict(self.call, confirm_token=token))
        self.assertIn('Upload', text)
        self.assertIn('3 points', text)

    def test_gate_lets_only_the_tokenless_preview_pass_unapproved(self):
        from aot.tools import mcp_safety_gate as gate
        role = mock.Mock()
        with mock.patch.object(gate, 'role_refusal', return_value=None):
            self.assertIsNone(gate.gate('operate_device_action', {'device_id': 'd'}, role=role))

    def test_unknown_action_name_is_never_used_as_a_method(self):
        out = S.operate_device_action(device_id=self.device.unique_id, action='arm_vehicle')
        self.assertEqual(out['code'], 'unknown_action')

    def test_without_an_active_screen_nothing_runs(self):
        from aot.aot_flask.extensions import db
        for r in self.rows('active'):
            r.status = 'archived'
        db.session.commit()
        self.assertEqual(self.preview()['code'], 'unknown_action')


class DomainWiringTest(unittest.TestCase):
    def test_ops_map_to_the_inner_tools(self):
        from aot.tools.domain import contract, registry_data
        ops = {(o.tool, o.op): o for o in registry_data.OPS}
        self.assertEqual(ops[('control', 'device_action')].inner,
                         {'device': 'operate_device_action'})
        self.assertEqual(ops[('configure', 'activate')].inner['device'], 'activate_device_panel')
        self.assertEqual(ops[('configure', 'edit')].inner['device'], 'save_device_panel_draft')
        self.assertEqual(contract.problems(), [])


if __name__ == '__main__':
    unittest.main()
