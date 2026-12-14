# coding=utf-8
"""
State of a build, shared by every web worker through files.

One build at a time per server. The runner holds an exclusive lock on
``<root>/runner.lock`` for as long as it lives (the descriptor is handed to it
at start), so "is it still running" needs no process ids and survives a web
restart, a container restart and a reused pid. ``active.json`` names the layer
that lock belongs to.

States on disk: queued, running, built (files ready, the web app still has to
put them on the layer), done, failed, cancelled.

@phase active
@stability experimental
"""
import contextlib
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import time

from aot.config import INSTALL_DIRECTORY
from aot.utils.site_model import paths, sources
from aot.utils.timekit import iso_utc, parse_utc, utc_now

LIVE_STATES = ('queued', 'running')
STAGES = ('prepare', 'upload', 'features', 'match', 'sfm', 'undistort', 'densify', 'mesh',
          'texture', 'export', 'download')
RESULTS = ('', 'ok', 'no_images', 'too_few_images', 'sfm_failed', 'mesh_failed',
           'texture_failed', 'tool_failed', 'out_of_memory', 'engine_missing',
           'remote_unreachable', 'remote_refused', 'busy', 'model_too_large')
WARNINGS = ('unreadable_skipped', 'group_dropped', 'few_placed', 'gps_rejected',
            'scale_guessed', 'model_large', 'preview_forced')
#: Leftovers of another server's build; longer than any remote build may run.
STALE_EXTERNAL_S = 2 * 86400


class Busy(Exception):
    pass


@contextlib.contextmanager
def locked(path):
    with open(path, 'a') as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def write_json(path, data):
    tmp = '%s.%d.tmp' % (path, os.getpid())
    with open(tmp, 'w') as fh:
        os.chmod(tmp, 0o600)
        json.dump(data, fh)
    os.replace(tmp, path)


def read_json(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def job_path(layer_id):
    return os.path.join(paths.layer_dir(layer_id), 'job.json')


def read_job(layer_id):
    return read_json(job_path(layer_id))


def update_job(layer_id, changes, only_from=LIVE_STATES):
    """Merge ``changes`` if the stored state is one of ``only_from``; a late
    progress line must not revive a cancelled job. Returns the stored job."""
    if not os.path.isdir(paths.layer_dir(layer_id)):
        return {}                  # discarded: a late update must not bring it back
    with locked(os.path.join(paths.layer_dir(layer_id), 'state.lock')):
        job = read_json(job_path(layer_id)) or {}
        if job.get('state') in only_from:
            job.update(changes)
            if changes.get('state') not in (None,) + LIVE_STATES + ('built',):
                job['finished_at'] = iso_utc(utc_now())
            write_json(job_path(layer_id), job)
        return job


def _lock_file():
    return os.path.join(paths.root(), 'runner.lock')


def _active_file():
    return os.path.join(paths.root(), 'active.json')


def _try_lock():
    """An open, locked descriptor, or None while a runner holds it."""
    fd = os.open(_lock_file(), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _engine_lock_fd():
    """Descriptor holding the engine install lock, or None while an installer has
    it. Call under ``start.lock``."""
    fd = os.open(os.path.join(paths.engine_dir(), 'install.lock'), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def engine_busy():
    """Is the optional engine being installed or removed?"""
    with locked(os.path.join(paths.root(), 'start.lock')):
        fd = _engine_lock_fd()
        if fd is None:
            return True
        os.close(fd)
        return False


@contextlib.contextmanager
def engine_lock():
    """Exclusive right to change the engine; builds cannot start meanwhile.
    Yields the descriptor, for a process that inherits it. Raises
    ``Busy('installing')`` or ``Busy('build_running')``."""
    with locked(os.path.join(paths.root(), 'start.lock')):
        build = _try_lock()
        if build is None:
            raise Busy('build_running')
        os.close(build)
        fd = _engine_lock_fd()
        if fd is None:
            raise Busy('installing')
        try:
            yield fd
        finally:
            os.close(fd)        # a spawned installer keeps its own copy


def running_layer():
    """Layer id of the build in progress, or None."""
    # Under start.lock: a probe must not collide with a start (a false "busy"),
    # nor read active.json while it is being replaced.
    with locked(os.path.join(paths.root(), 'start.lock')):
        fd = _try_lock()
        if fd is not None:
            os.close(fd)
            return None
        return (read_json(_active_file()) or {}).get('layer_id')


def is_running(layer_id):
    return running_layer() == layer_id


@contextlib.contextmanager
def idle(layer_id):
    """Hold off every start while the layer's photos are changed; raises Busy
    when its build already runs."""
    with locked(os.path.join(paths.root(), 'start.lock')):
        fd = _try_lock()
        if fd is not None:
            os.close(fd)
        elif (read_json(_active_file()) or {}).get('layer_id') == layer_id:
            raise Busy()
        yield


def spawn(layer_id, lock_fd):
    """Start the detached runner, which inherits the lock."""
    env = dict(os.environ)
    env['PYTHONPATH'] = os.pathsep.join(p for p in (INSTALL_DIRECTORY, env.get('PYTHONPATH')) if p)
    with open(os.path.join(paths.layer_dir(layer_id), 'runner.log'), 'wb') as log:
        return subprocess.Popen(
            [sys.executable, '-m', 'aot.utils.site_model.runner', layer_id],
            cwd=INSTALL_DIRECTORY, env=env, stdin=subprocess.DEVNULL, stdout=log,
            stderr=subprocess.STDOUT, start_new_session=True, pass_fds=(lock_fd,))


def start(layer_id, quality, server):
    """Create the job and its runner. Returns the Popen; raises Busy."""
    with locked(os.path.join(paths.root(), 'start.lock')):
        if server == 'local':
            engine = _engine_lock_fd()
            if engine is None:
                raise Busy('installing')
            os.close(engine)
        fd = _try_lock()
        if fd is None:
            raise Busy()
        try:
            folder = paths.layer_dir(layer_id, create=True)
            shutil.rmtree(os.path.join(folder, 'work'), ignore_errors=True)
            counts = sources.summary(layer_id)
            job = {'state': 'queued', 'stage': 'prepare', 'pct': 0, 'quality': quality,
                   'server': server, 'result': '', 'warnings': [], 'cameras': [],
                   'placed': {'used': 0, 'total': sum(c['count'] for c in counts.values())},
                   'model_url': '', 'placement': None, 'started_at': iso_utc(utc_now())}
            write_json(_active_file(), {'layer_id': layer_id})
            write_json(job_path(layer_id), job)
            try:
                proc = spawn(layer_id, fd)
            except Exception:
                update_job(layer_id, {'state': 'failed', 'result': 'tool_failed'})
                raise
            update_job(layer_id, {'pid': proc.pid})
            return proc
        finally:
            os.close(fd)


def kill_group(pid, grace=5.0):
    """Stop the runner and everything it started."""
    try:
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        time.sleep(0.2)
        if running_layer() is None:
            break
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass


def cancel(layer_id):
    alive = is_running(layer_id)
    job = update_job(layer_id, {'state': 'cancelled', 'result': ''}, only_from=LIVE_STATES + ('built',))
    if alive and job.get('pid'):
        kill_group(job['pid'])
    shutil.rmtree(os.path.join(paths.layer_dir(layer_id), 'work'), ignore_errors=True)
    return job


def current(layer_id):
    """The stored job, with a runner that is gone turned into a failure."""
    job = read_job(layer_id)
    if job and job.get('state') in LIVE_STATES and not is_running(layer_id):
        job = update_job(layer_id, {'state': 'failed', 'result': 'tool_failed'})
    return job


def public(job):
    """The ``job`` object of the API."""
    job = job or {}
    state = job.get('state') or 'idle'
    stage = job.get('stage') or 'prepare'
    if state == 'built':           # the files are ready, the layer is not yet updated
        state, stage = 'running', 'export'
    elapsed = 0
    start_at = parse_utc(job['started_at']) if job.get('started_at') else None
    if start_at:
        end_at = parse_utc(job['finished_at']) if job.get('finished_at') else utc_now()
        elapsed = max(0, int((end_at - start_at).total_seconds()))
    return {
        'state': state, 'stage': stage, 'pct': int(job.get('pct') or 0), 'elapsed_s': elapsed,
        'server': job.get('server') or 'local', 'quality': job.get('quality') or 'standard',
        'result': job.get('result') or '', 'placed': job.get('placed') or {'used': 0, 'total': 0},
        'warnings': job.get('warnings') or [], 'model_url': job.get('model_url') or '',
        'placement': job.get('placement'), 'cameras': job.get('cameras') or [],
    }


def discard(layer_id):
    """Remove everything kept for a layer (layer deleted)."""
    if not paths.valid_layer_id(layer_id):
        return
    folder = paths.layer_dir(layer_id)
    if not os.path.isdir(folder):
        return
    if is_running(layer_id):
        cancel(layer_id)
    shutil.rmtree(folder, ignore_errors=True)


def sweep_external(max_age_s=STALE_EXTERNAL_S):
    """Drop leftovers of builds another server handed us and never collected."""
    base = os.path.join(paths.root(), 'layers')
    if not os.path.isdir(base):
        return
    for entry in os.scandir(base):
        if paths.is_external(entry.name) and time.time() - entry.stat().st_mtime > max_age_s:
            if not is_running(entry.name):
                shutil.rmtree(entry.path, ignore_errors=True)
