# -*- coding: utf-8 -*-
"""설정 모달 조각이 500 을 내던 두 자리.

  * 드라이버가 이 시스템에 없는 장치(트리에서 일부러 뺀 드라이버, 지운 드라이버):
    조각 템플릿이 드라이버 사전을 장치 이름으로 찾다가 렌더 중간에 500 이 났다.
    이제 없는 장치와 같은 404 와 이유를 적은 경고 로그. 화면은 기존 실패 처리
    ("설정을 불러오지 못했습니다", 다시 열면 재시도)를 그대로 쓴다. 카드 자체(entry)는
    그대로 그려진다.
  * 명령(custom_commands)이 있는 출력(예: python_pwm): 명령 구역이 앞 채널 구역의
    channel_options=true 를 물려받아 빈 값 표(none)를 채널로 찾다가 500 이 났다.
"""
import logging
import unittest
import uuid


class TestOptionFormFailures(unittest.TestCase):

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
        from aot.databases.models import (DisplayOrder, Input, Misc, Output, OutputChannel,
                                          Role, User)
        self.tag = 'zz_off_' + uuid.uuid4().hex[:6]
        role = Role(name=self.tag, edit_settings=True, edit_controllers=True,
                    view_settings=True, view_stats=True, view_logs=True, edit_users=False)
        db.session.add(role)
        db.session.commit()
        user = User(name=self.tag, role_id=role.id, is_enabled=True)
        db.session.add(user)
        self.unknown_input = self.tag + '-in'
        db.session.add(Input(unique_id=self.unknown_input, name=self.unknown_input,
                             device='ZZ_UNKNOWN_DRIVER', interface='IP',
                             custom_options='{"kept": 1}'))
        self.pwm = self.tag + '-pwm'
        db.session.add(Output(unique_id=self.pwm, name=self.pwm, output_type='python_pwm',
                              interface='PYTHON', custom_options='{"use_pylint": false}'))
        db.session.add(OutputChannel(
            unique_id=self.pwm + '-c0', output_id=self.pwm, channel=0, name='',
            custom_options='{"pwm_command": "self.logger.info(duty_cycle)", '
                           '"linux_command_user": "aot", "startup_value": 0.0}'))
        self.made = []
        for model in (DisplayOrder, Misc):      # singletons the render reads; the test DB may lack them
            if model.query.first() is None:
                row = model()
                db.session.add(row)
                self.made.append(row)
        db.session.commit()
        self.user_id = user.get_id()
        self.client = self.app.test_client()

    def tearDown(self):
        from aot.aot_flask.extensions import db
        from aot.databases.models import Input, Output, OutputChannel, Role, User
        db.session.rollback()
        like = self.tag + '%'
        OutputChannel.query.filter(OutputChannel.unique_id.like(like)).delete(synchronize_session=False)
        Output.query.filter(Output.unique_id.like(like)).delete(synchronize_session=False)
        Input.query.filter(Input.unique_id.like(like)).delete(synchronize_session=False)
        User.query.filter(User.name == self.tag).delete()
        Role.query.filter(Role.name == self.tag).delete()
        for row in self.made:
            type(row).query.filter(type(row).id == row.id).delete()
        db.session.commit()
        db.session.remove()

    def _get(self, url):
        from flask import g
        for name in ('_aot_scope_cache', '_login_user'):
            if hasattr(g, name):
                delattr(g, name)
        with self.client.session_transaction() as sess:
            sess['_user_id'] = self.user_id
            sess['_fresh'] = True
        return self.client.get(url)

    def test_input_without_an_installed_driver_answers_404_with_a_reason(self):
        with self.assertLogs('aot.aot_flask.routes_input', level=logging.WARNING) as logs:
            resp = self._get(f'/input?input_type=options&input_id={self.unknown_input}')
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.get_data(as_text=True), 'Input driver not installed')
        self.assertTrue(any(self.unknown_input in m and 'ZZ_UNKNOWN_DRIVER' in m and
                            'not installed' in m for m in logs.output), logs.output)
        from aot.databases.models import Input
        row = Input.query.filter(Input.unique_id == self.unknown_input).first()
        self.assertEqual((row.device, row.custom_options), ('ZZ_UNKNOWN_DRIVER', '{"kept": 1}'))

    def test_its_card_still_renders_with_the_delete_control(self):
        resp = self._get(f'/input?input_type=entry&input_id={self.unknown_input}')
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn('data-aot-lazy-id="%s"' % self.unknown_input, html)
        self.assertIn('data-aot-action="input_delete"', html)

    def test_output_with_commands_draws_its_form(self):
        resp = self._get(f'/output?output_type=options&output_id={self.pwm}')
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn('id="mod_output_form_%s"' % self.pwm, html)
        self.assertIn('custom_button_set_duty_cycle', html)        # the command section
        self.assertIn('self.logger.info(duty_cycle)', html)       # the saved channel option


if __name__ == '__main__':
    unittest.main()
