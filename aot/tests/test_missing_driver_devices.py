# -*- coding: utf-8 -*-
"""드라이버가 이 시스템에 없는 장치 — 모든 화면이 견디는 상태다.

드라이버를 트리에서 일부러 뺀 설치(비공개 드라이버), 드라이버를 지운 설치가 있다.
그런 출력이 하나만 있어도 출력 선택지를 만드는 화면(출력·입력·함수·그래프·내보내기·
에너지·대시보드)과 출력 설정 조각이 모두 500 이었다(드라이버 사전을 바로 찾았다).
이제:
  * 목록에는 저장된 이름·채널로 그대로 보인다(저장된 참조가 선택지에서 사라지면
    그 폼을 저장할 때 참조가 덮어써지므로 빼지 않는다).
  * 카드는 드라이버 이름을 보이고, 켜기 단추가 없고 끄기 단추는 disabled 다.
  * 설정 조각은 없는 장치와 같은 404 + 이유를 적은 경고 로그.
  * 조작은 데몬이 거절한다(데몬은 그런 출력을 올리지 않는다).
  * 카드의 삭제는 설정 조각 없이도 된다 — 카드 자신의 폼을 보낸다.
"""
import logging
import types
import unittest
import uuid
from unittest import mock

UNKNOWN_OUT = 'zz_unknown_driver'
UNKNOWN_IN = 'ZZ_UNKNOWN_DRIVER'


class TestMissingDriverDevices(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from aot.tests._live_db_guard import refuse_live_db
        refuse_live_db()
        from aot.aot_flask.app import create_app
        cls.app = create_app()
        cls.app.config['TESTING'] = True
        cls.ctx = cls.app.app_context()
        cls.ctx.push()

    @classmethod
    def tearDownClass(cls):
        cls.ctx.pop()

    def setUp(self):
        from aot.aot_flask.extensions import db
        from aot.databases.models import (DeviceMeasurements, DisplayOrder, Input, Misc,
                                          Output, OutputChannel, Role, User)
        self.tag = 'zz_md_' + uuid.uuid4().hex[:6]
        role = Role(name=self.tag, edit_settings=True, edit_controllers=True,
                    view_settings=True, view_stats=True, view_logs=True, edit_users=False)
        db.session.add(role)
        db.session.commit()
        user = User(name=self.tag, role_id=role.id, is_enabled=True)
        db.session.add(user)
        self.out = self.tag + '-out'
        db.session.add(Output(unique_id=self.out, name='md-out', output_type=UNKNOWN_OUT,
                              interface='IP', custom_options='{"kept": 1}'))
        db.session.add(OutputChannel(unique_id=self.out + '-c0', output_id=self.out, channel=0,
                                     name='ch0', custom_options='{"amps": 1.0}'))
        db.session.add(DeviceMeasurements(unique_id=self.out + '-m0', device_id=self.out,
                                          channel=0, unit='s', measurement='duration_time'))
        self.known = self.tag + '-known'
        db.session.add(Output(unique_id=self.known, name='md-known',
                              output_type='virtual_on_off_single', interface='IP'))
        db.session.add(OutputChannel(unique_id=self.known + '-c0', output_id=self.known,
                                     channel=0, name=''))
        self.inp = self.tag + '-in'
        db.session.add(Input(unique_id=self.inp, name='md-in', device=UNKNOWN_IN,
                             interface='IP', custom_options='{"kept": 1}'))
        db.session.add(DeviceMeasurements(unique_id=self.inp + '-m0', device_id=self.inp,
                                          channel=0, unit='C', measurement='temperature'))
        self.made = []
        for model in (DisplayOrder, Misc):      # singletons the pages read; the test DB may lack them
            if model.query.first() is None:
                row = model()
                db.session.add(row)
                self.made.append(row)
        db.session.commit()
        self.user_id = user.get_id()
        self.client = self.app.test_client()

    def tearDown(self):
        from aot.aot_flask.extensions import db
        from aot.databases.models import (DeviceMeasurements, Input, Output, OutputChannel,
                                          Role, User)
        db.session.rollback()
        like = self.tag + '%'
        for model in (DeviceMeasurements, OutputChannel, Output, Input):
            model.query.filter(model.unique_id.like(like)).delete(synchronize_session=False)
        User.query.filter(User.name == self.tag).delete()
        Role.query.filter(Role.name == self.tag).delete()
        for row in self.made:
            type(row).query.filter(type(row).id == row.id).delete()
        db.session.commit()
        db.session.remove()

    def _login(self):
        from flask import g
        for name in ('_aot_scope_cache', '_login_user'):
            if hasattr(g, name):
                delattr(g, name)
        with self.client.session_transaction() as sess:
            sess['_user_id'] = self.user_id
            sess['_fresh'] = True

    def _get(self, url):
        self._login()
        return self.client.get(url)

    # ------------------------------------------------------------ 화면이 견딘다
    def test_pages_that_list_outputs_still_render(self):
        for url in ('/output', '/input', '/function', '/graph-async', '/export',
                    '/energy_usage_outputs', '/live'):
            resp = self._get(url)
            self.assertEqual(resp.status_code, 200, url)

    def test_pid_whose_output_has_no_driver_still_opens(self):
        from aot.aot_flask.extensions import db
        from aot.databases.models import PID
        pid = PID(unique_id=self.tag + '-pid', name='md-pid',
                  raise_output_id=f'{self.out},{self.out}-c0',
                  lower_output_id=f'{self.out},{self.out}-c0')
        db.session.add(pid)
        db.session.commit()
        try:
            resp = self._get(f'/function?function_type=options&function_id={pid.unique_id}')
            self.assertEqual(resp.status_code, 200)
            html = resp.get_data(as_text=True)
            self.assertIn(f'value="{UNKNOWN_OUT}" type="text"', html)      # names the missing driver
        finally:
            PID.query.filter(PID.unique_id == self.tag + '-pid').delete()
            db.session.commit()

    def test_output_choices_keep_the_device(self):
        from aot.aot_flask.utils import utils_general
        from aot.databases.models import Output, OutputChannel
        from aot.utils.outputs import parse_output_information
        outs = Output.query.filter(Output.unique_id.in_([self.out, self.known])).all()
        choices = utils_general.choices_outputs(outs, OutputChannel, parse_output_information(),
                                                {}, {})
        self.assertTrue(any(c['value'].startswith(self.out) for c in choices), choices)
        pwm = utils_general.choices_outputs_pwm(outs, OutputChannel, parse_output_information(),
                                                {}, {})
        self.assertFalse(any(c['value'].startswith(self.out) for c in pwm))

    def test_output_card_is_listed_but_not_operable(self):
        resp = self._get(f'/output?output_type=entry&output_id={self.out}')
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn('md-out', html)
        self.assertIn(f'value="[IP] {UNKNOWN_OUT}"', html)                  # says which driver
        self.assertNotIn(f'{self.out}/0/on/sec/0', html)                    # no On
        self.assertRegex(html, rf'name="{self.out}/0/off/sec/0" type="button" disabled value=')
        self.assertIn('data-aot-action="output_delete"', html)

    def test_known_output_card_keeps_its_buttons(self):
        html = self._get(f'/output?output_type=entry&output_id={self.known}').get_data(as_text=True)
        self.assertIn(f'name="{self.known}/0/on/sec/0"', html)
        self.assertRegex(html, rf'name="{self.known}/0/off/sec/0" type="button" value=')

    def test_option_forms_answer_404_with_a_reason(self):
        for url, logger_name, body, uid, driver in (
                (f'/output?output_type=options&output_id={self.out}', 'aot.aot_flask.routes_output',
                 'Output driver not installed', self.out, UNKNOWN_OUT),
                (f'/input?input_type=options&input_id={self.inp}', 'aot.aot_flask.routes_input',
                 'Input driver not installed', self.inp, UNKNOWN_IN)):
            with self.assertLogs(logger_name, level=logging.WARNING) as logs:
                resp = self._get(url)
            self.assertEqual((resp.status_code, resp.get_data(as_text=True)), (404, body))
            self.assertTrue(any(uid in m and driver in m for m in logs.output), logs.output)

    # ------------------------------------------------------------ 조작은 거절
    def test_the_daemon_refuses_to_operate_it(self):
        from aot.controllers.controller_output import OutputController
        ctl = OutputController.__new__(OutputController)
        ctl.output = {}
        ctl.logger = logging.getLogger('test.md')
        ctl._audit_command = lambda *a, **k: None
        status, msg = ctl.output_on_off(self.out, 'on', output_channel=0)
        self.assertEqual(status, 1)
        self.assertIn('not found', msg)
        self.assertIsNone(OutputController.output_state(ctl, self.out, 0))

    # ------------------------------------------------------------ 카드에서 지운다
    def _post(self, url, data):
        self._login()
        self.app.config['WTF_CSRF_ENABLED'] = False
        try:
            return self.client.post(url, data=data)
        finally:
            self.app.config['WTF_CSRF_ENABLED'] = True

    def test_output_is_deleted_from_its_card_form(self):
        from aot.databases.models import DeviceMeasurements, Output, OutputChannel
        # exactly what the card's own <form> carries (output_entry.html)
        resp = self._post('/output_submit', {'output_id': self.out, 'output_pin': '',
                                             'output_delete': '1'})
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(Output.query.filter(Output.unique_id == self.out).first())
        self.assertEqual(OutputChannel.query.filter(OutputChannel.output_id == self.out).count(), 0)
        self.assertEqual(DeviceMeasurements.query.filter(
            DeviceMeasurements.device_id == self.out).count(), 0)

    def test_input_is_deleted_from_its_card_form(self):
        from aot.databases.models import DeviceMeasurements, Input
        with mock.patch('aot.aot_flask.utils.utils_input.DaemonControl', create=True):
            resp = self._post('/input_submit', {'input_id': self.inp, 'input_delete': '1'})
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(Input.query.filter(Input.unique_id == self.inp).first())
        self.assertEqual(DeviceMeasurements.query.filter(
            DeviceMeasurements.device_id == self.inp).count(), 0)

    def test_delete_buttons_fall_back_to_the_card_form(self):
        out_page = self._get('/output').get_data(as_text=True)
        self.assertIn("action === 'output_delete'", out_page)
        self.assertIn("document.getElementById('output_status_' + delMatch[1])", out_page)
        in_page = self._get('/input').get_data(as_text=True)
        self.assertIn("action === 'input_delete'", in_page)
        self.assertIn("document.getElementById('form_input_' + delMatch[1])", in_page)


if __name__ == '__main__':
    unittest.main()
