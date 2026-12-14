# coding=utf-8
"""
Hand a build to another AoT server, which exposes the same routes.

Authentication is that server's API key (``X-API-KEY``, the base64 text shown
on its settings page). Its POST routes keep their CSRF protection, so the
client takes a token from ``/csrf-token`` and keeps the session cookie, as a
browser does. Nothing is loosened on the receiving side.

The address and key live in a server-side file; the key is never returned,
logged or put into a job file. Private (LAN) addresses are a normal target;
link-local, metadata, unspecified and multicast ones are refused in every
written form, and the check is made on the address actually connected to.

@phase active
@stability experimental
@dependency requests
"""
import contextlib
import ipaddress
import json
import logging
import math
import os
import signal
import socket
import threading
import time
import uuid
from urllib.parse import urlsplit, urlunsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

from aot.utils.site_model import capability, jobs, paths, sources

logger = logging.getLogger('aot.site_model')

BASE = '/api/geo/model3d/build/'
CONNECT_TIMEOUT = 10
READ_TIMEOUT = 300           # a 40 MB photo over a slow uplink
POLL_S = 5
LOST_AFTER_S = 300           # polling failures tolerated before giving up
MAX_JSON_BYTES = 1024 * 1024
TOTAL_DEADLINE_S = 12 * 3600     # upload, build and download together
DOWNLOAD_DEADLINE_S = 1800
FORGET_DEADLINE_S = 60
CANCEL_TIMEOUT = (5, 20)         # cancel runs inside a web request
_NAT64 = ipaddress.ip_network('64:ff9b::/96')
_NEVER = ('fd00:ec2::254', '100.100.100.200', '255.255.255.255')   # cloud metadata, broadcast


class RemoteError(Exception):
    """``code`` is a job result: remote_unreachable, remote_refused, busy, ..."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class Deadline(BaseException):
    """Not an Exception: nothing between the socket and ``run`` may swallow it."""


def _forbidden(text):
    """Is this literal address one we never connect to?"""
    address = ipaddress.ip_address(text.split('%')[0])
    if address.version == 6:
        inner = address.ipv4_mapped or address.sixtofour
        if inner is None and address in _NAT64:
            inner = ipaddress.ip_address(int(address) & 0xffffffff)
        if inner is not None and _forbidden(str(inner)):
            return True
    return (address.is_link_local or address.is_multicast or address.is_unspecified or
            str(address) in _NEVER or (address.version == 4 and str(address).startswith('0.')))


def allowed_addresses(host, port):
    """Every address ``host`` stands for (decimal, hex and names included), or
    None when any of them is forbidden. Raises OSError if it does not resolve."""
    found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = list(dict.fromkeys(item[4][0] for item in found))
    if any(_forbidden(a) for a in addresses):
        return None
    return addresses


class _Checked(object):
    """Connect only to an address that was just checked, so a name cannot answer
    one thing to the check and another to the connection."""

    def _new_conn(self):
        name = self._dns_host
        try:
            addresses = allowed_addresses(name, self.port)
        except OSError:
            return super()._new_conn()      # reports the resolution failure
        if addresses is None:
            logger.warning('build server address is not allowed')
            raise RemoteError('remote_refused')
        try:
            for i, address in enumerate(addresses):
                self._dns_host = address
                try:
                    return super()._new_conn()
                except Exception:
                    if i == len(addresses) - 1:
                        raise
        finally:
            self._dns_host = name           # certificate and Host use the name


class _HTTP(_Checked, HTTPConnection):
    pass


class _HTTPS(_Checked, HTTPSConnection):
    pass


class _HTTPPool(HTTPConnectionPool):
    ConnectionCls = _HTTP


class _HTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _HTTPS


class _CheckedAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {'http': _HTTPPool, 'https': _HTTPSPool}


def _new_session():
    session = requests.Session()
    session.trust_env = False        # a proxy would resolve the name itself
    session.mount('http://', _CheckedAdapter())
    session.mount('https://', _CheckedAdapter())
    return session


@contextlib.contextmanager
def hard_limit(seconds):
    """Interrupt whatever blocks inside after ``seconds`` (the runner only: a
    signal needs the main thread). Nests; an outer limit stays in force."""
    if threading.current_thread() is not threading.main_thread() or not hasattr(signal, 'SIGALRM'):
        yield
        return

    def fire(*_args):
        raise Deadline()

    old_handler = signal.signal(signal.SIGALRM, fire)
    outer = signal.getitimer(signal.ITIMER_REAL)[0]
    started = time.monotonic()
    # repeats, so a cleanup that hangs after the first interrupt is stopped too
    signal.setitimer(signal.ITIMER_REAL, min(seconds, outer) if outer else seconds, 60)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old_handler)
        if outer:
            left = max(outer - (time.monotonic() - started), 0.01)
            signal.setitimer(signal.ITIMER_REAL, left, 60)


def _config_file():
    return os.path.join(paths.root(), 'remote.json')


def load_config():
    return jobs.read_json(_config_file()) or {}


def public_config():
    cfg = load_config()
    return {'configured': bool(cfg.get('url') and cfg.get('api_key')), 'url': cfg.get('url', ''),
            'verify_tls': bool(cfg.get('verify_tls', True))}


def normalize_url(url):
    """``scheme://host[:port][/prefix]`` or None."""
    url = str(url or '').strip()
    if len(url) > 500 or any(c.isspace() or ord(c) < 32 for c in url):
        return None
    try:
        parts = urlsplit(url)
        parts.port  # raises on a bad port
    except ValueError:
        return None
    if parts.scheme not in ('http', 'https') or not parts.hostname:
        return None
    if parts.username or parts.password or parts.query or parts.fragment:
        return None
    try:
        if allowed_addresses(parts.hostname, parts.port or 80) is None:
            return None
    except (OSError, UnicodeError):
        pass                         # does not resolve now; checked again on connect
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip('/'), '', ''))


_PORTS = {'http': 80, 'https': 443}


def _same_server(old_url, new_url):
    """Same scheme (or http raised to https), host and effective port."""
    old, new = urlsplit(old_url or ''), urlsplit(new_url)
    if old.hostname != new.hostname or old.scheme not in _PORTS or new.scheme not in _PORTS:
        return False
    old_port, new_port = old.port or _PORTS[old.scheme], new.port or _PORTS[new.scheme]
    if old.scheme == new.scheme:
        return old_port == new_port
    return (old.scheme == 'http' and new.scheme == 'https' and
            (new_port == old_port or (old_port == 80 and new_port == 443)))


def save_config(url, api_key, verify_tls=None):
    """Store or remove (empty url) the build server. Returns an error code or ''."""
    url = str(url or '').strip()
    api_key = str(api_key or '').strip()
    if not url:
        try:
            os.remove(_config_file())
        except OSError:
            pass
        return ''
    if verify_tls is not None and not isinstance(verify_tls, bool):
        return 'invalid_verify_tls'
    clean = normalize_url(url)
    if not clean:
        return 'invalid_url'
    old = load_config()
    if verify_tls is None:
        verify_tls = old.get('verify_tls', True) if old.get('url') == clean else True
    if not api_key:
        # The stored key is kept only for the same server, checked no less than
        # before. Anywhere else, or unverified, it could be read by another.
        if not (old.get('api_key') and _same_server(old.get('url'), clean) and
                (verify_tls or not old.get('verify_tls', True))):
            return 'api_key_required'
        api_key = old['api_key']
    if not api_key.isascii() or any(c.isspace() for c in api_key) or len(api_key) > 1000:
        return 'invalid_api_key'
    jobs.write_json(_config_file(), {'url': clean, 'api_key': api_key, 'verify_tls': verify_tls})
    return ''


class Client(object):
    def __init__(self, config, session=None, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT)):
        self.timeout = timeout
        self.base = config['url']
        self.verify = config.get('verify_tls', True)
        self.session = session or _new_session()
        self.session.headers['X-API-KEY'] = config['api_key']
        self.token = None

    def _send(self, method, path, **kwargs):
        # Redirects are not followed: the key header would travel with them.
        try:
            return self.session.request(
                method, self.base + path, verify=self.verify, allow_redirects=False,
                stream=True, timeout=self.timeout, **kwargs)
        except requests.RequestException as e:
            logger.warning('build server %s %s: %s', method, path, type(e).__name__)
            raise RemoteError('remote_unreachable')

    def _chunks(self, response, limit, too_large, seconds):
        """The body in pieces, bounded in size and time."""
        size, until = 0, time.monotonic() + seconds
        try:
            for chunk in response.iter_content(1 << 16):
                size += len(chunk)
                if size > limit:
                    raise RemoteError(too_large)
                if time.monotonic() > until:
                    raise RemoteError('remote_unreachable')
                yield chunk
        except requests.RequestException:
            raise RemoteError('remote_unreachable')

    def _json(self, response):
        if response.status_code >= 500 and response.status_code != 503:
            raise RemoteError('remote_unreachable')
        raw = b''.join(self._chunks(response, MAX_JSON_BYTES, 'remote_refused', READ_TIMEOUT))
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):
            raise RemoteError('remote_refused')
        if response.status_code == 200 and isinstance(body, dict):
            return body
        error = body.get('error') if isinstance(body, dict) else None
        if error in ('busy', 'too_many_builds'):
            raise RemoteError('busy')
        if error == 'engine_missing':
            raise RemoteError(error)
        if error in ('low_memory', 'out_of_memory'):
            raise RemoteError('out_of_memory')
        raise RemoteError('remote_refused')

    def connect(self):
        """Token for the POSTs. An http address that only redirects to https
        on the same host is upgraded."""
        response = self._send('GET', '/csrf-token')
        if response.status_code in (301, 302, 307, 308):
            old = urlsplit(self.base)
            try:
                new = urlsplit(response.headers.get('Location', ''))
                upgrade = new.scheme == 'https' and old.scheme == 'http' and \
                    _same_server(self.base, response.headers.get('Location', ''))
            except ValueError:
                upgrade = False
            if not upgrade:
                raise RemoteError('remote_refused')
            self.base = urlunsplit(('https', new.netloc, old.path, '', ''))
            response = self._send('GET', '/csrf-token')
        self.token = self._json(response).get('csrf_token')
        if not (isinstance(self.token, str) and self.token.isascii() and len(self.token) < 1000):
            raise RemoteError('remote_refused')

    def get(self, name, layer_id):
        return self._json(self._send('GET', BASE + name, params={'layer_id': layer_id}))

    def post(self, name, **kwargs):
        headers = {'X-CSRFToken': self.token or '', 'Referer': self.base + '/'}
        return self._json(self._send('POST', BASE + name, headers=headers, **kwargs))

    def download(self, layer_id, target):
        with hard_limit(DOWNLOAD_DEADLINE_S):
            response = self._send('GET', BASE + 'result', params={'layer_id': layer_id})
            if response.status_code != 200:
                raise RemoteError('remote_refused')
            with open(target, 'wb') as out:
                for chunk in self._chunks(response, capability.MAX_MODEL_BYTES,
                                          'model_too_large', DOWNLOAD_DEADLINE_S):
                    out.write(chunk)
        with open(target, 'rb') as fh:
            if fh.read(4) != b'glTF':
                raise RemoteError('remote_refused')

    def forget(self, layer_id):
        """Best effort: take our photos and files off the other server."""
        for kind in sources.KINDS:
            try:
                self.post('source/clear', json={'layer_id': layer_id, 'kind': kind})
            except RemoteError:
                return


def cancel_remote(job, session=None):
    """Called by the web app before it stops the local runner."""
    config = load_config()
    remote_id = job.get('remote_id')
    if not (remote_id and config.get('url')):
        return
    try:
        client = Client(config, session, timeout=CANCEL_TIMEOUT)
        client.connect()
        client.post('cancel', json={'layer_id': remote_id})
        client.forget(remote_id)
    except RemoteError as e:
        logger.warning('remote cancel failed: %s', e.code)


# ---------------------------------------------- what the other server says ---

def _int(value, top):
    try:
        return min(max(int(value), 0), top)
    except (TypeError, ValueError, OverflowError):
        return 0


def _number(value, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not (math.isfinite(value) and low <= value <= high):
        return None
    return value


def _placed(value, total):
    if not isinstance(value, dict):
        return {'used': 0, 'total': total}
    return {'used': _int(value.get('used'), 100000), 'total': _int(value.get('total'), 100000)}


def _warnings(value):
    if not isinstance(value, list):
        return []
    return [code for code in jobs.WARNINGS if code in value]


def _cameras(value, names):
    """Positions of photos we sent, and only those, with finite numbers."""
    out = {}
    for item in value if isinstance(value, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get('file'), str):
            continue
        x, z = _number(item.get('x'), -1e7, 1e7), _number(item.get('z'), -1e7, 1e7)
        if item['file'] in names and x is not None and z is not None:
            out[item['file']] = {'file': item['file'], 'kind': names[item['file']], 'x': x, 'z': z}
    return list(out.values())


_PLACEMENT = {'origin_lat': (-90, 90), 'origin_lon': (-180, 180),
              'heading': (-360, 360), 'scale': (0.001, 1000)}


def _placement(value):
    if not isinstance(value, dict):
        return None
    out = {k: _number(value.get(k), *limits) for k, limits in _PLACEMENT.items()}
    out = {k: v for k, v in out.items() if v is not None}
    return out if 'origin_lat' in out and 'origin_lon' in out else None


def run(layer_id, job, client=None, sleep=time.sleep):
    """Runner side: upload, start, follow, download."""
    config = load_config()
    if client is None:
        if not (config.get('url') and config.get('api_key')):
            raise RemoteError('remote_refused')
        client = Client(config)
    try:
        with hard_limit(TOTAL_DEADLINE_S):
            _run(layer_id, job, client, sleep)
    except Deadline:
        logger.warning('build server took longer than allowed')
        raise RemoteError('remote_unreachable')


def _run(layer_id, job, client, sleep):
    until = time.monotonic() + TOTAL_DEADLINE_S
    remote_id = 'ext-' + uuid.uuid4().hex
    jobs.update_job(layer_id, {'stage': 'upload', 'pct': 0, 'remote_id': remote_id})
    client.connect()
    local = client.get('capability', remote_id).get('local')
    local = local if isinstance(local, dict) else {}
    if not local.get('available'):
        raise RemoteError('out_of_memory' if local.get('reason') == 'low_memory' else 'engine_missing')
    quality = 'preview' if local.get('preview_only') else job['quality']
    try:
        todo = [(kind, name, path) for kind in sources.KINDS
                for name, path, _size in sources.files(layer_id, kind)]
        for done, (kind, name, path) in enumerate(todo, 1):
            if time.monotonic() > until:
                raise RemoteError('remote_unreachable')
            with open(path, 'rb') as fh:
                client.post('source', data={'layer_id': remote_id, 'kind': kind},
                            files=[('file', (name, fh, 'application/octet-stream'))])
            jobs.update_job(layer_id, {'pct': int(10 * done / len(todo))})
        client.post('start', json={'layer_id': remote_id, 'quality': quality, 'server': 'local'})
        state = _follow(layer_id, client, remote_id, sleep, until)
        warnings = _warnings(state.get('warnings'))
        if quality != job['quality'] and 'preview_forced' not in warnings:
            warnings.append('preview_forced')
        names = {name: kind for kind, name, _path in todo}
        changes = {'warnings': warnings, 'cameras': _cameras(state.get('cameras'), names),
                   'placed': _placed(state.get('placed'), len(todo))}
        if state.get('state') != 'done':
            result = state.get('result')
            if result not in jobs.RESULTS or result in ('', 'ok'):
                result = 'tool_failed'
            jobs.update_job(layer_id, dict(changes, state='failed', result=result))
            return
        jobs.update_job(layer_id, {'stage': 'download', 'pct': 95})
        work = os.path.join(paths.layer_dir(layer_id), 'work')
        os.makedirs(work, exist_ok=True)
        client.download(remote_id, os.path.join(work, 'site.glb'))
        jobs.update_job(layer_id, dict(changes, state='built', pct=99,
                                       placement=_placement(state.get('placement'))))
    finally:
        try:
            with hard_limit(FORGET_DEADLINE_S):
                client.forget(remote_id)
        except Deadline:
            logger.warning('build server did not answer the clean-up')


def _follow(layer_id, client, remote_id, sleep, until):
    """Poll until the other server's job ends; mirror its progress."""
    lost_since = None
    while True:
        sleep(POLL_S)
        if time.monotonic() > until:
            raise RemoteError('remote_unreachable')
        try:
            state = client.get('status', remote_id).get('job')
        except RemoteError as e:
            if e.code != 'remote_unreachable':
                raise
            lost_since = lost_since or time.monotonic()
            if time.monotonic() - lost_since > LOST_AFTER_S:
                raise
            continue
        state = state if isinstance(state, dict) else {}
        lost_since = None
        if state.get('state') not in jobs.LIVE_STATES:
            return state
        stage = state.get('stage')
        changes = {'stage': stage if stage in jobs.STAGES else 'prepare',
                   'pct': 10 + int(0.85 * _int(state.get('pct'), 100))}
        if state.get('placed'):
            changes['placed'] = _placed(state['placed'], 0)
        jobs.update_job(layer_id, changes)
