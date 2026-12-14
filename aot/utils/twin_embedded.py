# coding=utf-8
"""Run the Digital Twin service inside the web container when no separate service exists (Docker only).

A one-click Docker update swaps the image but never the host's compose file, so installations older than the
`aot_twin` service never get that container. The web app therefore watches the heartbeat and, when the twin is
switched on and nobody answers, starts `python -m aot.twin --embedded` as a child process.

Only one twin may run: both the separate service and the embedded child hold `lock_path()` (flock on the
shared data volume) for their whole life. The embedded child gives up when the lock is taken; the separate
service waits for it.

@phase active
@stability experimental
"""
import fcntl
import logging
import os
import shutil
import subprocess
import sys
import threading
import time

from aot.utils import twin_gate

logger = logging.getLogger("aot.twin_embedded")

# A separate `aot_twin` container writes its first heartbeat well inside this after a stack restart.
GRACE_S = 240
CHECK_S = 60
RETRY_S = 600          # minimum gap between two starts, so a crashing child does not loop

_started = False


def lock_path():
    from aot.config import DATABASE_PATH
    return os.path.join(DATABASE_PATH, 'twin.lock')


def acquire_lock(blocking=False, path=None):
    """Return the open lock file (keep it referenced while running), or None when another twin holds it."""
    handle = open(path or lock_path(), 'a')
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
    except BlockingIOError:
        handle.close()
        return None
    return handle


def lock_busy(path=None):
    handle = acquire_lock(path=path)
    if handle is None:
        return True
    handle.close()
    return False


def child_command():
    cmd = [sys.executable, '-m', 'aot.twin', '--embedded']
    nice = shutil.which('nice')
    return [nice, '-n', '10'] + cmd if nice else cmd      # the web UI goes first


def child_env():
    env = dict(os.environ, AOT_SKIP_SCHEDULER='1')
    env.pop('AOT_TWIN_CONFIG', None)                      # developer node mode must not be inherited
    return env


class Supervisor:
    def __init__(self, popen=subprocess.Popen, clock=time.monotonic, enabled=twin_gate.twin_enabled,
                 stale=twin_gate.heartbeat_stale, busy=lock_busy):
        self._popen, self._clock = popen, clock
        self._enabled, self._stale, self._busy = enabled, stale, busy
        self.child = None
        self._spawned_at = None

    def step(self):
        enabled = self._enabled()
        if self.child is not None:
            code = self.child.poll()
            if code is None:
                if not enabled:                           # switched off: give the memory back
                    logger.info("twin switched off: stopping the embedded service")
                    self.child.terminate()
                    self._spawned_at = None               # a deliberate stop does not delay the next start
                return
            if code:
                logger.warning("embedded twin service exited with code %s", code)
            self.child = None
        if not enabled or not self._stale() or self._busy():
            return
        now = self._clock()
        if self._spawned_at is not None and now - self._spawned_at < RETRY_S:
            return
        logger.info("no twin service is answering: starting it inside this container")
        self._spawned_at = now
        self.child = self._popen(child_command(), env=child_env())

    def run(self):
        time.sleep(GRACE_S)
        while True:
            try:
                self.step()
            except Exception:                             # the web app must never suffer from this
                logger.exception("embedded twin supervisor step failed")
            time.sleep(CHECK_S)


def start(docker=None):
    """Called once per web process. Does nothing outside Docker (direct installs have `aottwin.service`)."""
    global _started
    if docker is None:
        from aot.utils.system_environment import is_docker
        docker = is_docker()
    if not docker or _started:
        return False
    _started = True
    threading.Thread(target=Supervisor().run, name='twin-embedded', daemon=True).start()
    return True
