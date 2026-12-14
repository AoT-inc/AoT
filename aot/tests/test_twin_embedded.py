# coding=utf-8
"""Embedded twin fallback: starts only when nobody else is running, and never twice."""
import os
import tempfile
import unittest
from unittest import mock

from aot.utils import twin_embedded


class _Child:
    def __init__(self):
        self.code, self.terminated = None, False

    def poll(self):
        return self.code

    def terminate(self):
        self.terminated, self.code = True, -15


class SupervisorTest(unittest.TestCase):
    def setUp(self):
        self.enabled, self.stale, self.busy, self.now = True, True, False, 1000.0
        self.spawned = []

        def popen(cmd, env=None):
            self.spawned.append((cmd, env))
            return _Child()

        self.sup = twin_embedded.Supervisor(
            popen=popen, clock=lambda: self.now, enabled=lambda: self.enabled,
            stale=lambda: self.stale, busy=lambda: self.busy)

    def test_starts_when_switched_on_and_silent(self):
        self.sup.step()
        self.sup.step()                                   # still running: no second child
        self.assertEqual(len(self.spawned), 1)
        cmd, env = self.spawned[0]
        self.assertEqual(cmd[-3:], ['-m', 'aot.twin', '--embedded'])
        self.assertEqual(env['AOT_SKIP_SCHEDULER'], '1')

    def test_stays_out_of_the_way(self):
        for name, value in (('enabled', False), ('stale', False), ('busy', True)):
            with self.subTest(name):
                before = getattr(self, name)
                setattr(self, name, value)
                self.sup.step()
                self.assertEqual(self.spawned, [])
                setattr(self, name, before)

    def test_switching_off_stops_it_and_on_restarts_at_once(self):
        self.sup.step()
        child = self.sup.child
        self.enabled = False
        self.sup.step()
        self.assertTrue(child.terminated)
        self.enabled = True
        self.sup.step()
        self.assertEqual(len(self.spawned), 2)

    def test_crashing_child_is_not_restarted_in_a_loop(self):
        self.sup.step()
        self.sup.child.code = 1
        self.now += 60
        self.sup.step()
        self.assertEqual(len(self.spawned), 1)
        self.now += twin_embedded.RETRY_S
        self.sup.step()
        self.assertEqual(len(self.spawned), 2)

    def test_developer_config_is_not_inherited(self):
        with mock.patch.dict(os.environ, {'AOT_TWIN_CONFIG': '/tmp/x.json'}):
            self.assertNotIn('AOT_TWIN_CONFIG', twin_embedded.child_env())


class LockTest(unittest.TestCase):
    def test_second_holder_is_refused_until_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'twin.lock')
            first = twin_embedded.acquire_lock(path=path)
            self.assertIsNotNone(first)
            self.assertTrue(twin_embedded.lock_busy(path=path))
            self.assertIsNone(twin_embedded.acquire_lock(path=path))
            first.close()
            self.assertFalse(twin_embedded.lock_busy(path=path))

    def test_embedded_entry_point_exits_when_a_twin_already_runs(self):
        from aot.twin import __main__ as entry
        with mock.patch.object(twin_embedded, 'acquire_lock', return_value=None), \
                mock.patch.dict(os.environ, {'AOT_TWIN_CONFIG': ''}), \
                mock.patch('aot.twin.service.build_db_service') as build:
            self.assertEqual(entry.main(['--embedded']), 0)
        build.assert_not_called()

    def test_unopenable_lock_file_does_not_stop_the_separate_service(self):
        from aot.twin import __main__ as entry
        with mock.patch.object(twin_embedded, 'acquire_lock', side_effect=PermissionError), \
                mock.patch.dict(os.environ, {'AOT_TWIN_CONFIG': ''}), \
                mock.patch('aot.twin.service.build_db_service') as build, \
                mock.patch.object(entry, 'park_if_locked'):
            self.assertEqual(entry.main([]), 0)
        build.return_value.serve.assert_called_once()

    def test_direct_installs_do_not_start_a_supervisor(self):
        self.assertFalse(twin_embedded.start(docker=False))


if __name__ == '__main__':
    unittest.main()
