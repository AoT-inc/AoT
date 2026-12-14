# coding=utf-8
"""
One build, in its own process group (``python -m aot.utils.site_model.runner <layer_id>``).

It only writes files under the layer's directory. Putting the result on the
layer (database, map cache) is the web app's job.

@phase active
@stability experimental
"""
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import time

from aot.utils.site_model import capability, jobs, paths, remote

logger = logging.getLogger('aot.site_model')


def _be_expendable():
    """A build must not starve or take down the control processes."""
    try:
        os.nice(10)
    except OSError:
        pass
    try:
        with open('/proc/self/oom_score_adj', 'w') as fh:
            fh.write('700')
    except OSError:
        pass


def engine_command(photos, out, quality, threads):
    cmd = [sys.executable, '-m', 'aot.utils.site_model.engine', photos, out,
           '--threads', str(threads)]
    if quality == 'preview':
        cmd.append('--no-dense')
    return cmd


def cameras_of(stats):
    """``[{file, kind, x, z}]`` from the engine's per-input positions."""
    out = []
    for cam in stats.get('cameras') or []:
        parts = str(cam.get('file', '')).split('/')
        out.append({'file': parts[-1], 'kind': parts[0] if len(parts) > 1 else '',
                    'x': cam.get('x'), 'z': cam.get('z')})
    return out


def placement_of(raw):
    if not raw:
        return None
    return {k: raw[k] for k in ('origin_lat', 'origin_lon', 'heading', 'scale') if k in raw}


def _follow_line(layer_id, line):
    """Apply one line of the engine's protocol; the result object, if it is one.
    A line we cannot read is skipped: it must not end a running build."""
    try:
        if line.startswith('@@PROGRESS '):
            msg = json.loads(line[len('@@PROGRESS '):])
            changes = {'stage': str(msg['stage']), 'pct': int(msg['pct'])}
            if msg['stage'] == 'sfm' and msg['state'] == 'done':
                changes['placed'] = {'used': int(msg['registered_inputs']),
                                     'total': int(msg['inputs'])}
            jobs.update_job(layer_id, changes)
        elif line.startswith('@@RESULT '):
            outcome = json.loads(line[len('@@RESULT '):])
            return outcome if isinstance(outcome, dict) else None
    except (ValueError, KeyError, TypeError, OverflowError):
        logger.warning('unreadable engine line: %s', line[:200].rstrip())
    return None


def _kill_leftovers():
    """Nothing of a broken build may keep running after the lock is gone. The
    runner leads its own process group, so this ends the runner too: call it
    last, with the job's state already written."""
    if os.getpgrp() != os.getpid():
        return
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    os.killpg(0, signal.SIGTERM)
    time.sleep(2)
    os.killpg(0, signal.SIGKILL)


def run_local(layer_id, job):
    """True when the engine ended without reporting: its helpers may live on."""
    folder = paths.layer_dir(layer_id)
    work = os.path.join(folder, 'work')
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    cmd = engine_command(os.path.join(folder, 'sources'), work, job['quality'],
                         capability.worker_threads())
    outcome = None
    with open(os.path.join(work, 'engine.log'), 'wb') as log:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=log)
        try:
            for raw in proc.stdout:
                outcome = _follow_line(layer_id, raw.decode('utf-8', 'replace')) or outcome
            proc.wait()
        finally:
            if proc.poll() is None:
                proc.kill()
    stats = jobs.read_json(os.path.join(work, 'stats.json')) or {}
    # Photos and intermediate files can be gigabytes; keep the model and the logs.
    shutil.rmtree(os.path.join(work, 'work'), ignore_errors=True)
    common = {'warnings': stats.get('warnings') or [], 'cameras': cameras_of(stats)}
    sfm = stats.get('sfm') or {}
    if sfm:
        common['placed'] = {'used': sfm.get('registered_inputs', 0), 'total': sfm.get('inputs', 0)}
    if outcome and outcome.get('result') == 'ok' and os.path.isfile(os.path.join(work, 'site.glb')):
        jobs.update_job(layer_id, dict(common, state='built', pct=99,
                                       placement=placement_of(stats.get('placement'))))
        return False
    if outcome:
        result = outcome.get('result') or 'tool_failed'
    else:
        result = 'out_of_memory' if proc.returncode == -9 else 'tool_failed'
    if result == 'ok':
        result = 'tool_failed'
    logger.error('build failed: %s %s', result, (outcome or {}).get('error'))
    jobs.update_job(layer_id, dict(common, state='failed', result=result))
    return outcome is None


def main(argv=None, own_group=False):
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(name)s: %(message)s')
    layer_id = (argv or sys.argv[1:])[0]
    _be_expendable()
    job = jobs.update_job(layer_id, {'state': 'running'})
    if job.get('state') != 'running':
        return 0
    broken = False
    try:
        if job.get('server') == 'remote':
            remote.run(layer_id, job)
        else:
            broken = run_local(layer_id, job)
    except remote.RemoteError as e:
        logger.error('remote build failed: %s', e.code)
        jobs.update_job(layer_id, {'state': 'failed', 'result': e.code})
    except Exception:
        broken = True
        logger.exception('build failed')
        jobs.update_job(layer_id, {'state': 'failed', 'result': 'tool_failed'})
    if broken and own_group:
        _kill_leftovers()
    return 0


if __name__ == '__main__':
    sys.exit(main(own_group=True))
