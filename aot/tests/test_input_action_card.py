# coding=utf-8
"""Adding or deleting an action in a settings modal updates its card list at once.

The page asks `/input?input_type=actions` for one card and appends it to the
action grid. Two ways this broke silently: the page looked up a container id that
does not exist, and the server answered with the pre-grid card, which the grid
ignores and which carried no input id (its Save could not find the input).
"""
import os
import re
import unittest
import uuid

_PAGES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      'aot_flask', 'templates', 'pages')


def _read(*parts):
    with open(os.path.join(_PAGES, *parts), encoding='utf-8') as fh:
        return fh.read()


class TestContainerId(unittest.TestCase):

    def test_page_appends_to_the_grid_the_settings_form_renders(self):
        looked_up = re.findall(r"getElementById\('(mod_\w*actions_)'", _read('input.html'))
        self.assertTrue(looked_up)
        for prefix in looked_up:
            self.assertIn('id="%s{{each_input.unique_id}}"' % prefix,
                          _read('data_options', 'input_options.html'))


class TestDeletedCard(unittest.TestCase):

    def test_grid_forgets_a_deleted_card(self):
        helper = _read('function_options', 'gridstack_helper.html')
        self.assertIn('mutation.removedNodes', helper)
        self.assertIn('grid.removeWidget(n, false)', helper)

    def test_delete_reports_once(self):
        """The shared tail of the handler already reports; a second call doubled the toast."""
        for page, count in (('input.html', 1), ('function.html', 2)):
            branches = re.findall(
                r"if \(action === 'delete_(?:action|condition)' && [^{]*\{(.*?)\n            \}",
                _read(page), re.S)
            self.assertEqual(count, len(branches), page)
            for branch in branches:
                self.assertIn('.remove();', branch)
                self.assertNotIn('popup_response', branch, page)


class TestActionFragment(unittest.TestCase):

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
        from aot.databases.models import Actions, DisplayOrder, Input, Misc, Role, User
        self.tag = 'zz_ia_' + uuid.uuid4().hex[:6]
        role = Role(name=self.tag, edit_settings=True, edit_controllers=True,
                    view_settings=True, view_stats=True, view_logs=True, edit_users=False)
        db.session.add(role)
        db.session.commit()
        user = User(name=self.tag, role_id=role.id, is_enabled=True)
        db.session.add(user)
        self.inp, self.act = self.tag + '-in', self.tag + '-act'
        db.session.add(Input(unique_id=self.inp, name='ia-in', device='TEST_SAVE_VALUE',
                             interface='AoT', custom_options='{}'))
        db.session.add(Actions(unique_id=self.act, function_id=self.inp, function_type='input',
                               action_type='input_action_equation',
                               custom_options='{"equation": "x*2", "gridstack_y": 0}'))
        self.made = []
        for model in (DisplayOrder, Misc):      # singletons the page reads
            if model.query.first() is None:
                row = model()
                db.session.add(row)
                self.made.append(row)
        db.session.commit()
        self.client = self.app.test_client()
        with self.client.session_transaction() as sess:
            sess['_user_id'] = str(user.get_id())
            sess['_fresh'] = True

    def tearDown(self):
        from aot.aot_flask.extensions import db
        from aot.databases.models import Actions, Input, Role, User
        db.session.rollback()
        Actions.query.filter(Actions.unique_id == self.act).delete()
        Input.query.filter(Input.unique_id == self.inp).delete()
        User.query.filter(User.name == self.tag).delete()
        Role.query.filter(Role.name == self.tag).delete()
        for row in self.made:
            type(row).query.filter(type(row).id == row.id).delete()
        db.session.commit()

    def _get(self, action_id):
        return self.client.get(
            f'/input?input_type=actions&input_id={self.inp}&action_id={action_id}')

    def test_fragment_is_one_grid_card_bound_to_the_input(self):
        resp = self._get(self.act)
        self.assertEqual(200, resp.status_code)
        html = resp.get_data(as_text=True)
        self.assertEqual(1, len(re.findall(r'class="grid-stack-item"', html)))
        self.assertIn(f'id="mod_action_{self.act}"', html)
        device = re.search(r'<input[^>]*name="device_id"[^>]*>', html).group(0)
        self.assertIn(f'value="{self.inp}"', device)

    def test_unknown_action_is_404(self):
        self.assertEqual(404, self._get(self.tag + '-none').status_code)


if __name__ == '__main__':
    unittest.main()
