# coding=utf-8
"""Where approvals count, per API key (`user_api_key.approval_channel`, 2026-12-25).

Contract:
  1. Voice and chat approval keep working wherever nobody chose otherwise: keys with no value,
     legacy keys without a row, and every signed-in (OAuth) connection.
  2. A limited key cannot approve what its setting covers; nothing runs and the request stays pending.
  3. The connection that sends the approval decides, so a request filed with a limited key can be
     approved by voice from another connection, or on the web.
  4. The AI on a limited key is not told to ask for a yes it cannot use.
"""
import importlib
import json
import unittest
from unittest import mock

from aot.aot_flask.extensions import db
from aot.databases.models import MCPConfirmation, UserAPIKey
from aot.databases.models import user_api_key as K
from aot.tests.test_mcp_central_auth import _access_token, _Base as _CentralBase
from aot.tests.test_mcp_record_write_guard import _Fixture
from aot.tools import mcp_auth
from aot.tools import mcp_safety_gate as gate
from aot.tools import tool_execution as te
from aot.tools import tool_registry as R
from aot.tools.domain import act_say, dispatch


def _role(channel):
    return mcp_auth.RoleInfo('Admin', True, 'u', approval_channel=channel)


class RuleTest(unittest.TestCase):

    def test_unset_means_chat_and_voice_for_every_approval_tool(self):
        for role in (None, _role(None), _role(''), _role(K.APPROVAL_CHAT)):
            for tool in R.approval_required_tools():
                self.assertFalse(gate.approval_needs_web(role, tool), (role, tool))

    def test_device_control_covers_everything_that_moves_equipment(self):
        role = _role(K.APPROVAL_WEB_PHYSICAL)
        for tool in set(gate.PHYSICAL_TOOLS) | {'activate_function', 'deactivate_function',
                                                'edit_schedule', 'delete_schedule'}:
            self.assertTrue(gate.approval_needs_web(role, tool), tool)
        for tool in ('create_widget', 'modify_input', 'delete_note'):
            self.assertFalse(gate.approval_needs_web(role, tool), tool)
        self.assertTrue(gate.approval_needs_web(role, None))      # unreadable request: closed

    def test_everything_covers_everything(self):
        for tool in R.approval_required_tools():
            self.assertTrue(gate.approval_needs_web(_role(K.APPROVAL_WEB), tool), tool)

    def test_key_value_reading(self):
        self.assertEqual(K.APPROVAL_CHAT, UserAPIKey().effective_approval_channel)
        self.assertEqual(K.APPROVAL_WEB, UserAPIKey(approval_channel='later').effective_approval_channel)

    def test_form_choices_match_the_model_and_default_to_voice(self):
        from aot.aot_flask.forms.forms_settings import API_KEY_APPROVAL_CHOICES
        self.assertEqual(K.APPROVAL_CHANNELS, tuple(v for v, _l in API_KEY_APPROVAL_CHOICES))
        self.assertEqual(K.APPROVAL_CHAT, API_KEY_APPROVAL_CHOICES[0][0])


class SignedInAppsAlwaysTakeVoice(_CentralBase):
    """claude.ai and other voice apps sign in (OAuth): there is no setting that could switch voice off."""

    def test_token_connection_has_no_limit(self):
        self._enable()
        self._link(self.boss_id)
        ok, _agent, role, _err = self._auth(_access_token(scope='aot.read aot.control aot.config'))
        self.assertTrue(ok)
        for tool in R.approval_required_tools():
            self.assertFalse(gate.approval_needs_web(role, tool), tool)

    def test_a_limited_key_of_the_same_user_does_not_leak_into_it(self):
        from aot.databases.models import User
        self._enable()
        self._link(self.boss_id)
        with self.app.app_context():
            User.query.get(self.boss_id).issue_api_key('code', approval_channel=K.APPROVAL_WEB)
            self.db.session.commit()
        _ok, _agent, role, _err = self._auth(_access_token(scope='aot.read aot.control'))
        self.assertFalse(gate.approval_needs_web(role, 'operate_device'))

    def test_own_key_route_saves_and_leaves_unsent_values_alone(self):
        from aot.databases.models import User
        with self.app.app_context():
            User.query.get(self.boss_id).issue_api_key('code')
            self.db.session.commit()
            uid = UserAPIKey.query.one().unique_id
        client = self._client(self.boss_id)

        def post(**form):
            client.post('/settings/mcp_key_profile', data=dict(api_key_id=uid, tool_profile='operations', **form))
            with self.app.app_context():
                return UserAPIKey.query.one().effective_approval_channel
        with mock.patch('aot.aot_flask.routes_mcp_auth.audit_log'):
            self.assertEqual(K.APPROVAL_CHAT, post())
            self.assertEqual(K.APPROVAL_WEB_PHYSICAL, post(approval_channel='web_physical'))
            self.assertEqual(K.APPROVAL_WEB_PHYSICAL, post())
            self.assertEqual(K.APPROVAL_WEB_PHYSICAL, post(approval_channel='bogus'))
            self.assertEqual(K.APPROVAL_CHAT, post(approval_channel='chat'))


class ApprovalFlow(_Fixture):

    def setUp(self):
        super().setUp()
        self.runs = []

        def run(*a, **k):
            self.runs.append(a)
            return {'status': 'success'}
        for p in (mock.patch.object(te, '_dispatch_virtual_tool', run),
                  mock.patch('aot.tools.aot_native_tool_engine.AoTNativeToolEngine.execute', run)):
            p.start()
            self.addCleanup(p.stop)

    def _as(self, channel):
        return self._role('Admin')._replace(approval_channel=channel)

    def _ask(self, channel, state='on'):
        body = self._call('operate_device', {'device_id': self.output_id, 'state': state}, self._as(channel))
        self.assertEqual('pending_approval', body['status'], body)
        return body

    def _confirm(self, cid, channel, decision='approve', ids=None):
        args = {'confirmation_ids': ids} if ids else {'confirmation_id': cid}
        return self._call('respond_to_confirmation', dict(args, decision=decision), self._as(channel))

    def _status(self, cid):
        db.session.expire_all()
        return MCPConfirmation.query.filter_by(unique_id=cid).first().status

    def test_voice_yes_runs_in_one_call_by_default(self):
        body = self._ask(None)
        self.assertNotIn('approve_on', body)
        out = self._confirm(body['confirmation_id'], None)
        self.assertTrue(out['executed'], out)
        self.assertEqual(1, len(self.runs))

    def test_limited_key_cannot_approve_and_the_request_waits(self):
        for channel in (K.APPROVAL_WEB_PHYSICAL, K.APPROVAL_WEB):
            with self.subTest(channel=channel):
                body = self._ask(channel, 'on' if channel == K.APPROVAL_WEB else 'off')
                cid = body['confirmation_id']
                self.assertEqual('web', body['approve_on'])
                out = self._confirm(cid, channel)
                self.assertEqual(('refused', 'approval_channel'), (out['status'], out['reason_code']))
                self.assertEqual([], self.runs)
                self.assertEqual('pending', self._status(cid))

    def test_limited_key_cannot_slip_through_a_batch(self):
        cid = self._ask(K.APPROVAL_WEB)['confirmation_id']
        out = self._confirm(cid, K.APPROVAL_WEB, ids=[cid, 'nope'])
        self.assertEqual(0, out['succeeded'])
        self.assertEqual([], self.runs)

    def test_a_fully_refused_batch_is_not_reported_as_executed(self):
        ids = [self._ask(K.APPROVAL_WEB, s)['confirmation_id'] for s in ('on', 'off')]
        out = self._confirm(None, K.APPROVAL_WEB, ids=ids)
        self.assertEqual(('refused', 'approval_channel', 'refused'),
                         (out['status'], out['reason_code'], out['call_state']))
        self.assertEqual([], self.runs)
        self.assertEqual({'pending'}, {self._status(c) for c in ids})

    def test_voice_from_another_connection_approves_a_limited_keys_request(self):
        cid = self._ask(K.APPROVAL_WEB)['confirmation_id']
        self._confirm(cid, K.APPROVAL_WEB)
        self.assertTrue(self._confirm(cid, None)['executed'])
        self.assertEqual(1, len(self.runs))

    def test_a_request_decided_on_the_web_is_not_called_waiting(self):
        cid = self._ask(K.APPROVAL_WEB)['confirmation_id']
        gate.reject(cid, user_id=self.user_uuids['Admin'])
        out = self._confirm(cid, K.APPROVAL_WEB)
        self.assertEqual('already_decided', out['reason_code'], out)
        self.assertNotIn('waiting', self._confirm('nope', K.APPROVAL_WEB)['message'])
        self.assertEqual([], self.runs)

    def test_web_approves_and_limited_key_may_reject(self):
        cid = self._ask(K.APPROVAL_WEB)['confirmation_id']
        self.assertEqual('success', gate.approve(cid, user_id=self.user_uuids['Admin'])['status'])
        cid = self._ask(K.APPROVAL_WEB, 'off')['confirmation_id']
        self.assertEqual('success', self._confirm(cid, K.APPROVAL_WEB, 'reject')['status'])

    def test_asking_again_keeps_the_same_answer(self):
        first = self._ask(K.APPROVAL_WEB)
        again = self._ask(K.APPROVAL_WEB)
        self.assertEqual(first['confirmation_id'], again['confirmation_id'])
        self.assertEqual('web', again['approve_on'])
        self.assertNotIn('call respond_to_confirmation', again['message'])


class AdminScreen(_Fixture):

    def test_issue_and_change(self):
        from types import SimpleNamespace as NS
        from aot.aot_flask.utils import utils_settings
        user = self._user('Editor')

        def form(**kw):
            return NS(**{k: NS(data=v) for k, v in kw.items()})
        with self.app.test_request_context(), mock.patch.object(utils_settings, 'audit_log') as log:
            for given, want in ((None, 'chat'), ('chat', 'chat'), ('web', 'web'), ('bogus', 'web')):
                utils_settings.generate_api_key(form(
                    user_id=user.unique_id, api_key_name='c', api_key_scope='full',
                    api_key_tool_profile='operations', api_key_approval=given))
                row = UserAPIKey.query.filter_by(user_id=user.id).order_by(UserAPIKey.id.desc()).first()
                self.addCleanup(lambda i=row.id: (UserAPIKey.query.filter_by(id=i).delete(), db.session.commit()))
                self.assertEqual(want, row.effective_approval_channel, given)

            def change(value):
                out = utils_settings.change_api_key_profile(form(
                    api_key_id=row.unique_id, api_key_profile_value='operations', api_key_approval_value=value))
                db.session.refresh(row)
                return out['error'], row.effective_approval_channel
            self.assertEqual(([], 'web_physical'), change('web_physical'))
            self.assertEqual('web', log.call_args.kwargs['before']['approval_channel'])
            self.assertEqual('web_physical', log.call_args.kwargs['after']['approval_channel'])
            self.assertEqual(([], 'web_physical'), change(''))
            self.assertNotIn('approval_channel', log.call_args.kwargs['after'])
            err, now = change('bogus')
            self.assertTrue(err)
            self.assertEqual('web_physical', now)
            self.assertEqual(([], 'chat'), change('chat'))


class WordingTest(unittest.TestCase):

    def _shape(self, body):
        out = [{'type': 'text', 'text': json.dumps(body)}]
        out = dispatch._approval_next(out, 'control', {'op': 'device_set', 'state': 'on'})
        return json.loads(act_say.shape(out, 'control', 'device_set')[0]['text'])

    def test_single_request(self):
        base = {'status': 'pending_approval', 'confirmation_id': 'c1', 'confirm_with_user': '환풍기 켜기'}
        chat = self._shape(dict(base))
        self.assertIn('승인해 주세요', chat['say']['ask'])
        self.assertIn("decision='approve'", chat['next']['after_user'])
        web = self._shape(dict(base, approve_on='web'))
        self.assertNotIn('ask', web['say'])
        self.assertIn('AoT 화면', web['say']['tell'])
        self.assertNotIn("decision='approve'", json.dumps(web))
        self.assertIn("decision='reject'", web['next']['if_no'])

    def test_several_targets(self):
        asked = [{'name': n, 'confirmation_id': n, 'read_back': n + ' on'} for n in ('Fan 1', 'Fan 2')]
        chat = json.loads(act_say.batch_pending([dict(a) for a in asked], [])[0]['text'])
        self.assertIn('after_user', chat['next'])
        web = json.loads(act_say.batch_pending([dict(a, approve_on='web') for a in asked], [
            {'name': 'Fan 3', 'message': 'no'}])[0]['text'])
        self.assertNotIn('ask', web['say'])
        self.assertIn('AoT screen', web['say']['tell'])
        self.assertIn('Not asked for Fan 3', web['say']['tell'])
        self.assertNotIn("'approve'", json.dumps(web))


class MigrationTest(unittest.TestCase):

    def test_adds_an_empty_column_and_reruns(self):
        import sqlalchemy as sa
        from alembic.migration import MigrationContext
        from alembic.operations import Operations
        mod = importlib.import_module(
            'alembic_db.alembic.versions.p7_25_api_key_approval_channel_20261225')
        engine = sa.create_engine('sqlite://')
        with engine.connect() as c:
            c.execute(sa.text('create table user_api_key (id integer primary key, name varchar(64))'))
            c.execute(sa.text("insert into user_api_key (name) values ('old')"))
            with mock.patch.object(mod, 'op', Operations(MigrationContext.configure(c))):
                mod.upgrade()
                mod.upgrade()
                self.assertIsNone(c.execute(sa.text('select approval_channel from user_api_key')).scalar())
                mod.downgrade()
                self.assertEqual('old', c.execute(sa.text('select name from user_api_key')).scalar())
                self.assertNotIn('approval_channel', {x['name'] for x in sa.inspect(c).get_columns('user_api_key')})


if __name__ == '__main__':
    unittest.main()
