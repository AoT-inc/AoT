# coding=utf-8
"""PID settings: every field shows the column that saving writes back.

The integrator limits used to be shown crossed (max showed min and the reverse), so
opening the modal and pressing Save stored min=100, max=-100.
"""
import os
import re
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_FLASK = os.path.join(_ROOT, 'aot', 'aot_flask')


def _read(*parts):
    with open(os.path.join(_FLASK, *parts), encoding='utf-8') as fh:
        return fh.read()


class TestPidOptionValues(unittest.TestCase):

    def test_shown_column_is_the_saved_column(self):
        saved = dict(re.findall(
            r'mod_pid\.(\w+) = form_mod_pid_base\.(\w+)\.data', _read('utils', 'utils_pid.py')))
        column_of = {field: column for column, field in saved.items()}
        shown = re.findall(
            r'form_mod_pid_base\.(\w+)\(class_=[^\n]*?value=each_function\.(\w+)',
            _read('templates', 'pages', 'function_options', 'pid_options.html'))
        checked = [(f, c) for f, c in shown if f in column_of]
        self.assertIn('integrator_min', dict(checked))
        self.assertIn('integrator_max', dict(checked))
        for field, column in checked:
            self.assertEqual(column_of[field], column, field)


if __name__ == '__main__':
    unittest.main()
