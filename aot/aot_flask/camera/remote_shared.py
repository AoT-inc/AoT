# -*- coding: utf-8 -*-
"""워커(프로세스) 사이에서 나눠 쓰는 원격 카메라 중계 상태 — 파일 몇 개.

gunicorn 워커는 서로 메모리를 나누지 않는다. 중계 상태를 프로세스 안 딕셔너리에 두면 워커마다
하위에 따로 묻고(상위→하위 연결이 워커 수만큼 늘고, 하위 카메라 세션도 따라 늘어난다) 오프라인
시각·마지막 프레임이 워커마다 달라진다(2026-11-29 실험). 그래서:

- **상태 JSON·프레임 파일**은 한 폴더에 원자적으로(임시 파일 → os.replace) 쓴다.
- **누가 하위에 묻는가**는 `fcntl.flock` 비차단 잠금 하나로 정한다 — 잠금을 쥔 워커만 묻고, 나머지는
  파일을 읽는다. 쥔 프로세스가 죽으면 커널이 잠금을 풀어 준다.
- 폴더는 가능하면 `/dev/shm`(메모리) — 라이브 프레임을 초당 수십 번 쓰므로 SD 카드에 두지 않는다.

여기에 호스트·API 키·사진 외의 비밀은 쓰지 않는다.
"""
import json
import os
import shutil
import tempfile
import time

try:
    import fcntl
except ImportError:                                             # pragma: no cover - Windows
    fcntl = None

ENV_DIR = 'AOT_REMOTE_CAM_DIR'
_root_override = None


def root():
    if _root_override:
        path = _root_override
    elif os.environ.get(ENV_DIR):
        path = os.environ[ENV_DIR]
    else:
        base = '/dev/shm' if os.path.isdir('/dev/shm') and os.access('/dev/shm', os.W_OK) \
            else tempfile.gettempdir()
        path = os.path.join(base, 'aot-remote-cam')
    os.makedirs(path, exist_ok=True)
    return path


def _path(uid, name):
    safe = ''.join(c if (c.isalnum() or c in '-_') else '_' for c in str(uid))
    return os.path.join(root(), '%s.%s' % (safe, name))


def _atomic_write(path, data):
    tmp = '%s.%d.tmp' % (path, os.getpid())
    with open(tmp, 'wb') as fh:
        fh.write(data)
    os.replace(tmp, path)


def read_json(uid, name):
    try:
        with open(_path(uid, name) + '.json', 'rb') as fh:
            data = json.loads(fh.read().decode('utf-8'))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def write_json(uid, name, data):
    try:
        _atomic_write(_path(uid, name) + '.json', json.dumps(data).encode('utf-8'))
    except OSError:
        pass


def read_blob(uid, name):
    """(bytes, 식별자) — 식별자는 파일이 바뀌면 달라진다. 없으면 (None, None)."""
    path = _path(uid, name)
    try:
        st = os.stat(path)
        with open(path, 'rb') as fh:
            return fh.read(), (st.st_mtime_ns, st.st_ino, st.st_size)
    except OSError:
        return None, None


def blob_token(uid, name):
    try:
        st = os.stat(_path(uid, name))
        return (st.st_mtime_ns, st.st_ino, st.st_size)
    except OSError:
        return None


def write_blob(uid, name, data):
    try:
        _atomic_write(_path(uid, name), data)
    except OSError:
        pass


def touch(uid, name):
    try:
        with open(_path(uid, name), 'a'):
            os.utime(_path(uid, name), None)
    except OSError:
        pass


def fresh_peers(uid, prefix, within, now=None):
    """`<prefix>.<pid>` 파일 가운데 `within` 초 안에 바뀌었고 이 프로세스의 것이 아닌 개수."""
    base = os.path.basename(_path(uid, prefix)) + '.'
    mine = base + str(os.getpid())
    clock = time.time() if now is None else now
    n = 0
    try:
        for name in os.listdir(root()):
            if name.startswith(base) and name != mine and not name.endswith(('.tmp', '.lock', '.json')):
                try:
                    if clock - os.stat(os.path.join(root(), name)).st_mtime < within:
                        n += 1
                except OSError:
                    pass
    except OSError:
        pass
    return n


def age_of(uid, name, now=None):
    """파일이 마지막으로 바뀐 뒤 흐른 초. 없으면 None."""
    try:
        return (time.time() if now is None else now) - os.stat(_path(uid, name)).st_mtime
    except OSError:
        return None


class Lock(object):
    """`with Lock(uid, name) as lk: if lk.held: ...` — 비차단. 못 잡으면 held=False."""

    def __init__(self, uid, name):
        self._fh = None
        self.held = False
        if fcntl is None:
            self.held = True                     # 잠금을 못 쓰는 곳: 프로세스 하나라고 본다
            return
        try:
            self._fh = open(_path(uid, name) + '.lock', 'a')
            fcntl.flock(self._fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.held = True
        except OSError:
            self.release()

    def release(self):
        fh, self._fh = self._fh, None
        if fh is not None:
            try:
                if self.held and fcntl is not None:
                    fcntl.flock(fh, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                fh.close()
            except OSError:
                pass
        self.held = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()


def reset_for_tests():
    """시험용: 새 빈 폴더로 바꾸고 이전 것을 지운다."""
    global _root_override
    old = _root_override
    _root_override = tempfile.mkdtemp(prefix='aot-remote-cam-test-')
    if old:
        shutil.rmtree(old, ignore_errors=True)
    return _root_override
