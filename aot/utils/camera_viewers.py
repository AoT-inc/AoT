# coding=utf-8
"""Live-stream viewer slots shared by every gunicorn worker (and the daemon) on this host.

The cap in ``camera_capacity`` (``viewers`` in total, ``per_cam`` per camera) used to be counted from
an in-memory table, so each worker counted only its own viewers: with 4 workers a cap of 4 let 5+ in.
A viewer now holds a *lease*: one small file in a shared directory, refreshed while the viewer is
alive. Counting, the cap check and creating the lease happen under one file lock, so two workers cannot
both take the last slot.

- A lease not refreshed for ``STALE_S`` seconds is dead (viewer gone, worker killed) and is not counted.
- Every function fails open: a broken directory never refuses or ends a stream.
"""
import fcntl
import hashlib
import logging
import os
import tempfile
import time
from contextlib import contextmanager
from threading import get_ident

from aot.utils import camera_capacity

logger = logging.getLogger(__name__)

#: Seconds without a refresh after which a lease no longer counts.
STALE_S = 15.0
#: Seconds after which a dead lease file is deleted.
PURGE_S = 120.0
#: Minimum seconds between two refreshes of one lease.
TOUCH_EVERY_S = 1.0

#: Where leases live. ``None`` = derived from this install (see ``root``); tests and tools may set a path.
ROOT = None
ENV_DIR = 'AOT_VIEWER_DIR'
_SEP = '__'


def root():
    """The lease directory: ``ROOT`` if set, else ``$AOT_VIEWER_DIR``, else one directory per install
    (and per user) under shared memory or the temp dir. Two installs on one host never see each
    other's viewers."""
    if ROOT:
        return ROOT
    if os.environ.get(ENV_DIR):
        return os.environ[ENV_DIR]
    from aot.config import INSTALL_DIRECTORY
    key = hashlib.sha1(('%d:%s' % (os.getuid(), INSTALL_DIRECTORY)).encode()).hexdigest()[:12]
    base = '/dev/shm' if os.path.isdir('/dev/shm') and os.access('/dev/shm', os.W_OK) else tempfile.gettempdir()
    return os.path.join(base, 'aot-viewers-' + key)


def _pid_gone(name):
    """True when the process that took this lease (its pid is in the name) no longer exists."""
    try:
        pid = int(name.split(_SEP, 1)[1].split('_', 1)[0])
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except (ValueError, IndexError, PermissionError, OSError):
        return False
    return False


_default_root = root          # the functions below take a ``root`` argument that shadows the name


@contextmanager
def _locked(root):
    os.makedirs(root, exist_ok=True)
    fd = os.open(os.path.join(root, '.lock'), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)                    # closing releases the lock


def _live(root, now):
    """{camera_id: live lease count}. Removes long-dead leases on the way."""
    counts = {}
    try:
        names = os.listdir(root)
    except OSError:
        return counts
    for name in names:
        if _SEP not in name:
            continue
        path = os.path.join(root, name)
        try:
            age = now - os.stat(path).st_mtime
        except OSError:
            continue
        if age > PURGE_S or _pid_gone(name):
            try:
                os.unlink(path)
            except OSError:
                pass
        elif age <= STALE_S:
            cam = name.split(_SEP, 1)[0]
            counts[cam] = counts.get(cam, 0) + 1
    return counts


def _safe(camera_id):
    return ''.join(c for c in str(camera_id) if c.isalnum() or c in '-.') or 'x'


def acquire(camera_id, lim=None, now=None, root=None):
    """Take a viewer slot. Returns the lease path, or raises ``ViewerLimitExceeded``."""
    root = root or _default_root()
    now = time.time() if now is None else now
    cam = _safe(camera_id)
    with _locked(root):
        counts = _live(root, now)
        exc = camera_capacity.viewer_check(counts.get(cam, 0), sum(counts.values()), lim)
        if exc is not None:
            raise exc
        path = os.path.join(root, '%s%s%d_%d_%d' % (cam, _SEP, os.getpid(), get_ident(), time.time_ns()))
        with open(path, 'w'):
            pass
        os.utime(path, (now, now))
    return path


def touch(path, now=None):
    """Keep a lease alive."""
    now = time.time() if now is None else now
    try:
        os.utime(path, (now, now))
    except OSError:
        pass


def release(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def counts(now=None, root=None):
    """(total live viewers, {camera_id: n})."""
    c = _live(root or _default_root(), time.time() if now is None else now)
    return sum(c.values()), c


def left(camera_id, lim=None, now=None, root=None):
    """How many more viewers fit on this camera right now (never negative)."""
    lim = lim or camera_capacity.limits()
    total, per = counts(now, root)
    return max(0, min(lim['per_cam'] - per.get(_safe(camera_id), 0), lim['viewers'] - total))
