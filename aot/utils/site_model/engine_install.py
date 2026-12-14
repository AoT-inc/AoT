# coding=utf-8
"""
Install the optional model engine on this server, on request of an administrator.

COLMAP comes from the system's package manager. OpenMVS (AGPL-3.0) has no Debian
package: a prebuilt archive made with ``install/site_model_engine/`` is fetched
from an AoT release and used only if its SHA-256 is the one written here.

The work runs in a detached process (``python -m
aot.utils.site_model.engine_install``) that holds ``<engine dir>/install.lock``
while it lives, the same way a build does. Nothing a user sends reaches it: the
package list, the file name and the address are constants.

In Docker the packages and binaries disappear when the container is recreated.
The archive and ``marker.json`` stay in the data volume, and the web app starts
the same steps again (:func:`resume`).

@phase active
@stability experimental
"""
import contextlib
import errno
import fcntl
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request

from aot.config import DOCKER_CONTAINER, INSTALL_DIRECTORY
from aot.utils.site_model import capability, jobs, paths

logger = logging.getLogger('aot.site_model')

ENGINE_VERSION = '2.4.0'
RELEASE = 1
TAG = 'engine-openmvs-%s-%d' % (ENGINE_VERSION, RELEASE)
BASE_URL = 'https://github.com/AoT-inc/AoT/releases/download/%s/' % TAG
#: Where the licence line in the UI points: binaries and their source.
SOURCE_URL = 'https://github.com/AoT-inc/AoT/releases/tag/%s' % TAG
#: For testing only; what it serves must still match the hash below.
URL_ENV = 'AOT_SITE_MODEL_ENGINE_URL'

#: (codename, dpkg architecture) -> SHA-256 of the release archive.
SHA256 = {
    ('trixie', 'arm64'): 'e611cc11cbd37e320ecf2af7286a71aef3199916cbbd8e069e47d75afec62658',
}
APT_PACKAGES = {
    'trixie': ('colmap', 'libopencv-calib3d410', 'libopencv-imgcodecs410',
               'libopencv-imgproc410', 'libboost-iostreams1.83.0',
               'libboost-program-options1.83.0', 'libboost-serialization1.83.0',
               'libjxl0.11'),
}
NOTICE_FILES = ('LICENSE', 'COPYRIGHT.md', 'LICENSE.vcglib.txt', 'LICENSE.CGAL.txt',
                'LICENSE.eigen.txt', 'LICENSE.nanoflann.txt', 'NOTICE')
MEMBERS = tuple('bin/' + tool for tool in capability.OPENMVS_TOOLS) + NOTICE_FILES

STAGES = ('download', 'packages', 'check')
MAX_ARCHIVE_BYTES = 100 * 1024 * 1024
#: Free space asked for before COLMAP and its libraries are added.
MIN_FREE_BYTES = 1536 * 1024 * 1024


class Failed(Exception):
    """``code`` is what the panel turns into a sentence."""

    def __init__(self, code, detail=''):
        super().__init__(detail or code)
        self.code = code


class Refused(Exception):
    """The installation cannot be started now; ``code`` says why."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


# ------------------------------------------------------------------ machine ---

def _os_release(path='/etc/os-release'):
    found = {}
    try:
        with open(path) as fh:
            for line in fh:
                key, sep, value = line.strip().partition('=')
                if sep:
                    found[key] = value.strip('"\'')
    except OSError:
        pass
    return found


def machine():
    """``(codename, architecture)`` of the user space, or None outside Debian."""
    release = _os_release()
    # A 64-bit kernel can run a 32-bit system: ask dpkg, not uname.
    if release.get('ID') not in ('debian', 'raspbian') or not shutil.which('dpkg'):
        return None
    try:
        arch = subprocess.run(['dpkg', '--print-architecture'], capture_output=True,
                              text=True, check=True, timeout=30).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return release.get('VERSION_CODENAME') or '', arch


def archive_name(target):
    return 'aot-openmvs-%s-%d-%s-%s.tar.gz' % ((ENGINE_VERSION, RELEASE) + tuple(target))


def package():
    """``(codename, arch)`` this machine has an engine package for, or None."""
    target = machine()
    if target and target in SHA256 and target[0] in APT_PACKAGES:
        return target
    return None


def bin_dir():
    return os.environ.get('OPENMVS_BIN', '/usr/local/bin/OpenMVS')


# ------------------------------------------------------------------- state ----

def _dir():
    return paths.engine_dir()


def _state_file():
    return os.path.join(_dir(), 'state.json')


def _marker_file():
    return os.path.join(_dir(), 'marker.json')


def _set_state(**changes):
    state = jobs.read_json(_state_file()) or {}
    state.update(changes)
    jobs.write_json(_state_file(), state)


def marker():
    """What this installer put on the server (survives a new container)."""
    return jobs.read_json(_marker_file())


def status():
    """The ``engine`` object of the API."""
    saved = jobs.read_json(_state_file()) or {}
    out = {'state': 'none', 'stage': '', 'error': '', 'managed': bool(marker()),
           'source_url': SOURCE_URL}
    if jobs.engine_busy():
        out['state'] = 'reinstalling' if saved.get('action') == 'reinstall' else 'installing'
        out['stage'] = saved.get('stage') or STAGES[0]
    elif capability.engine_installed():
        out['state'] = 'installed'
    elif saved.get('state') in ('running', 'failed'):
        # "running" with no process behind it: the server was restarted.
        out['state'] = 'failed'
        out['error'] = saved.get('error') or 'interrupted'
    out['supported'] = out['state'] != 'none' or package() is not None
    return out


# ------------------------------------------------------------------- start ----

def start(reinstall=False):
    """Start the installer. Returns its Popen; raises :class:`Refused`."""
    if not package():
        raise Refused('unsupported')
    try:
        with jobs.engine_lock() as lock_fd:
            jobs.write_json(_state_file(), {
                'action': 'reinstall' if reinstall else 'install',
                'state': 'running', 'stage': STAGES[0], 'error': ''})
            env = dict(os.environ)
            env['PYTHONPATH'] = os.pathsep.join(
                p for p in (INSTALL_DIRECTORY, env.get('PYTHONPATH')) if p)
            with open(os.path.join(_dir(), 'install.log'), 'wb') as log:
                try:
                    return subprocess.Popen(
                        [sys.executable, '-m', 'aot.utils.site_model.engine_install'],
                        cwd=INSTALL_DIRECTORY, env=env, stdin=subprocess.DEVNULL, stdout=log,
                        stderr=subprocess.STDOUT, start_new_session=True, pass_fds=(lock_fd,))
                except OSError:
                    _set_state(state='failed', error='failed')
                    raise
    except jobs.Busy as e:
        raise Refused(str(e) or 'installing')


def resume():
    """After a new Docker container: set the engine up again. Returns the Popen
    or None. Never raises: it runs while the web app starts."""
    try:
        if not (DOCKER_CONTAINER and marker()) or capability.engine_installed():
            return None
        return start(reinstall=True)
    except Refused:
        return None
    except Exception:
        logger.exception('could not set up the model engine again')
        return None


def remove():
    """Delete what the installer put here. System packages stay."""
    try:
        with jobs.engine_lock():
            if not marker():
                raise Refused('not_managed')
            folder = bin_dir()
            for member in MEMBERS:
                _unlink(os.path.join(folder, os.path.basename(member)))
            with contextlib.suppress(OSError):
                os.rmdir(folder)
            for name in os.listdir(_dir()):
                if name.endswith(('.tar.gz', '.part', '.json')):
                    _unlink(os.path.join(_dir(), name))
    except jobs.Busy as e:
        raise Refused(str(e) or 'installing')


def _unlink(path):
    with contextlib.suppress(FileNotFoundError):
        os.remove(path)


# -------------------------------------------------------------------- steps ---

def _sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b''):
            digest.update(chunk)
    return digest.hexdigest()


def download(target):
    """The verified archive in the data directory; fetched when not there."""
    name = archive_name(target)
    path = os.path.join(_dir(), name)
    wanted = SHA256[target]
    if os.path.isfile(path) and _sha256(path) == wanted:
        return path
    base = os.environ.get(URL_ENV) or BASE_URL
    if not base.startswith(('https://', 'http://')):
        raise Failed('failed', 'bad download address')
    url = base.rstrip('/') + '/' + name
    part = path + '.part'
    digest = hashlib.sha256()
    print('download %s' % url, flush=True)
    try:
        with urllib.request.urlopen(url, timeout=60) as response, open(part, 'wb') as fh:
            size = 0
            for chunk in iter(lambda: response.read(1 << 16), b''):
                size += len(chunk)
                if size > MAX_ARCHIVE_BYTES:
                    raise Failed('hash_mismatch', 'the file is too large')
                digest.update(chunk)
                fh.write(chunk)
    except urllib.error.HTTPError as e:
        raise Failed('not_published' if e.code == 404 else 'no_internet', str(e))
    except OSError as e:
        reason = getattr(e, 'reason', e)
        full = getattr(reason, 'errno', None) == errno.ENOSPC
        raise Failed('no_space' if full else 'no_internet', str(e))
    if digest.hexdigest() != wanted:
        _unlink(part)
        raise Failed('hash_mismatch', 'got %s, expected %s' % (digest.hexdigest(), wanted))
    os.replace(part, path)
    return path


def apt_error(output):
    """The code for what apt-get printed when it failed."""
    for code, signs in (
            ('package_busy', ('Could not get lock', 'Unable to acquire the dpkg',
                              'dpkg was interrupted')),
            ('no_space', ('No space left on device', "don't have enough free space")),
            ('no_internet', ('Temporary failure resolving', 'Could not resolve',
                             'Could not connect', 'Unable to connect', 'Failed to fetch'))):
        if any(sign in output for sign in signs):
            return code
    return 'package_failed'


def _apt(args):
    env = dict(os.environ, DEBIAN_FRONTEND='noninteractive', LC_ALL='C')
    cmd = ['apt-get', '-o', 'DPkg::Lock::Timeout=300', '-y', '-q'] + args
    print('$ ' + ' '.join(cmd), flush=True)
    done = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, errors='replace', timeout=3600)
    print(done.stdout, flush=True)
    return done


def packages(codename):
    update = _apt(['update'])
    # A broken third-party source must not stop an install that can succeed.
    done = _apt(['install', '--no-install-recommends'] + list(APT_PACKAGES[codename]))
    if done.returncode != 0:
        raise Failed(apt_error(update.stdout + done.stdout))


def unpack(archive, folder):
    """Write exactly the expected members into ``folder`` (flat); no paths, links
    or surprises from the archive are used."""
    with tarfile.open(archive, 'r:gz') as tar:
        found = {}
        for info in tar.getmembers():
            name = info.name[2:] if info.name.startswith('./') else info.name
            if info.isdir() and name in ('.', '', 'bin'):
                continue
            if name not in MEMBERS or name in found or not info.isreg() \
                    or info.size > MAX_ARCHIVE_BYTES:
                raise Failed('failed', 'unexpected file in the archive: %r' % info.name)
            found[name] = info
        if set(found) != set(MEMBERS):
            raise Failed('failed', 'files are missing in the archive')
        for name, info in found.items():
            target = os.path.join(folder, os.path.basename(name))
            with tar.extractfile(info) as source, open(target, 'wb') as fh:
                shutil.copyfileobj(source, fh)
            os.chmod(target, 0o755 if name.startswith('bin/') else 0o644)


def verify(folder):
    """Every binary finds its libraries and starts."""
    with tempfile.TemporaryDirectory() as scratch:      # the tools write logs where they run
        for tool in capability.OPENMVS_TOOLS:
            path = os.path.join(folder, tool)
            libs = subprocess.run(['ldd', path], capture_output=True, text=True, timeout=60)
            if libs.returncode != 0 or 'not found' in libs.stdout:
                raise Failed('failed', 'missing libraries for %s:\n%s' % (tool, libs.stdout))
            run = subprocess.run([path, '--help'], capture_output=True, text=True,
                                 errors='replace', cwd=scratch, timeout=120)
            # --help ends with 1 in OpenMVS; a loader error or a crash does not
            # print the option list.
            if run.returncode not in (0, 1) or '--input-file' not in run.stdout + run.stderr:
                raise Failed('failed', '%s does not start (%s)' % (tool, run.returncode))
    if not shutil.which('colmap'):
        raise Failed('failed', 'colmap is not there after the package install')


def install_binaries(archive):
    final = bin_dir()
    staging = final + '.new'
    shutil.rmtree(staging, ignore_errors=True)
    os.makedirs(staging, mode=0o755)
    try:
        unpack(archive, staging)
        verify(staging)
        os.makedirs(final, mode=0o755, exist_ok=True)
        for name in os.listdir(staging):
            os.replace(os.path.join(staging, name), os.path.join(final, name))
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def run():
    """The whole installation, in the detached process."""
    try:
        target = package()
        if not target:
            raise Failed('unsupported')
        if os.geteuid() != 0:
            raise Failed('not_permitted')
        if not shutil.which('colmap') and shutil.disk_usage('/usr').free < MIN_FREE_BYTES:
            raise Failed('no_space')
        archive = download(target)          # cheapest to fail, so first
        _set_state(stage='packages')
        packages(target[0])
        _set_state(stage='check')
        install_binaries(archive)
        jobs.write_json(_marker_file(), {'version': ENGINE_VERSION, 'release': RELEASE,
                                         'codename': target[0], 'arch': target[1]})
        _set_state(state='done', stage='done')
        return 0
    except Failed as e:
        print('failed: %s: %s' % (e.code, e), flush=True)
        _set_state(state='failed', error=e.code)
    except Exception as e:
        logger.exception('model engine install failed')
        full = isinstance(e, OSError) and e.errno == errno.ENOSPC
        _set_state(state='failed', error='no_space' if full else 'failed')
    return 1


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    sys.exit(run())
