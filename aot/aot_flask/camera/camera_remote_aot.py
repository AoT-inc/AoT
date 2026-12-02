# -*- coding: utf-8 -*-
"""하위 AoT 가 공유한 카메라의 중계(C3b) — `library='remote_aot'` 카메라 행의 런타임.

- **기본은 스냅샷 중계:** 상위의 시청자 모두가 하위의 `/snapshot` 한 장을 나눠 쓴다. 상위가 하위에
  묻는 횟수는 카메라당 초당 1회 이하(`If-None-Match` 로 같으면 304).
- **라이브는 요청했을 때만:** `/video_feed/<id>`(= BaseCamera 서브클래스)가 하위 `/stream` 연결을
  카메라당 하나만 열고, 상위 시청자 여럿이 그 프레임을 나눠 본다. 하위가 429(꽉 참·과부하)이면
  스냅샷 폴링으로 물러선다. 시청자가 없으면 IDLE_TIMEOUT 뒤에 끝난다.
- **하위가 죽어 있어도 Flask 스레드를 붙잡지 않는다:** 모든 호출에 짧은 읽기 시간 제한을 주고,
  실패하면 잠깐 다시 묻지 않는다(마지막 프레임 + 오프라인 시각을 돌려준다).
- 하위 미디어는 **복사해 저장하지 않는다**(통과만). 상위가 직접 시킨 촬영만 상위 폴더에 저장한다
  (`capture_into`, devices/camera.py 의 `camera_record` 가 부른다).
- 호스트·API 키는 카메라 행에 없다 — `remote_aot_device.client_for_camera` 가 연결된 장치의 옵션에서만 읽는다.

@phase active
@stability experimental
@dependency RemoteAoTClient, remote_aot_device, BaseCamera
"""
import json
import logging
import os
import threading
import time

from aot.aot_flask.camera import remote_shared as shared
from aot.aot_flask.camera.base_camera import BaseCamera, load_camera_settings

logger = logging.getLogger(__name__)

#: 스냅샷 중계의 하위 호출 간격 하한(초) — 카메라당, 모든 상위 시청자가 공유한다.
SNAPSHOT_MIN_INTERVAL_S = 1.0
#: 하위 호출 읽기 제한(초). 요청 스레드가 죽은 하위에 오래 묶이지 않게 짧게 둔다.
CALL_READ_TIMEOUT_S = 4
#: 실패 뒤 다시 묻기까지 쉬는 시간(초).
FAILURE_BACKOFF_S = 5.0
#: 상태 호출 캐시(초). 하위는 `/status` 를 초당 4회로 제한한다.
STATUS_TTL_S = 2.0
#: 라이브가 하위 429 로 거절됐을 때 스냅샷으로 버티는 기본 시간(초).
STREAM_RETRY_S = 15.0
#: 촬영이 5초를 넘겨 pending 일 때 결과를 기다리는 최대 시간(초).
CAPTURE_PENDING_WAIT_S = 20.0
#: 상위 사진으로 가져올 미디어 크기 상한.
MEDIA_MAX_BYTES = 30 * 1024 * 1024
_CACHE_MAX = 256

_lock = threading.Lock()
_refusals = {}      # uid -> dict(status, code, message, at)
#: 라이브 중계에서 낡은 프레임(스냅샷 대체)에 나이를 새겨 보이기 시작하는 나이(초).
STALE_FRAME_S = 5.0
#: 따라가는 워커가 "보고 있다"고 알리는 간격과, 쥔 워커가 그것을 믿는 시간(초).
WATCH_BEAT_S = 1.0
WATCH_FRESH_S = 4.0
#: 따라가는 워커가 쥔 워커의 잠금을 다시 잡아 보는 간격(초).
TAKEOVER_TRY_S = 2.0


# ----------------------------------------------------------------------------- helpers

def _opts(camera):
    try:
        data = json.loads(getattr(camera, 'custom_options', '') or '{}')
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


def link_info(camera):
    """(caps 집합, 조작 가능, 사라짐 여부). 연결 정보는 custom_options 의 JSON 에서만 읽는다."""
    o = _opts(camera)
    return (set(o.get('caps') or ()), bool(o.get('control')),
            o.get('remote_state') == 'missing')


def _client(camera):
    from aot.utils.remote_aot_device import client_for_camera
    return client_for_camera(camera)


def _prune(d):
    if len(d) > _CACHE_MAX:
        for key in list(d)[:len(d) - _CACHE_MAX]:
            d.pop(key, None)


def refusal(uid):
    """마지막 촬영 거절(하위의 409/429 이유) — 화면에 그대로 보인다. 자동 재시도하지 않는다."""
    return _refusals.get(uid)


def _remember_refusal(uid, err):
    with _lock:
        _prune(_refusals)
        _refusals[uid] = {
            'status': err.status or 502, 'code': err.code or '',
            'message': str((err.payload or {}).get('message') or err.code or 'refused'),
            'retry_after': err.retry_after, 'at': time.time()}


def reset_state_for_tests():
    with _lock:
        _refusals.clear()
    shared.reset_for_tests()


# ----------------------------------------------------------------------------- snapshot relay

_SNAP_DEFAULT = {'etag': None, 'at': None, 'fetched': -1e9, 'age': None,
                 'offline_since': None, 'fail_until': 0.0, 'error': None}


def _snap_load(uid):
    """모든 워커가 같은 마지막 상태·프레임을 본다(파일). data 는 마지막으로 받은 사진 바이트."""
    entry = dict(_SNAP_DEFAULT)
    entry.update(shared.read_json(uid, 'snap') or {})
    entry['data'] = shared.read_blob(uid, 'snap.jpg')[0]
    return entry


def _snap_save(uid, entry, data=None):
    shared.write_json(uid, 'snap', {k: entry[k] for k in _SNAP_DEFAULT})
    if data is not None:
        shared.write_blob(uid, 'snap.jpg', data)


def _mark_offline(uid, wall):
    """하위에 닿지 않는다는 사실을 모든 워커가 같게 본다 — 첫 시각을 고정해 둔다."""
    entry = _snap_load(uid)
    if entry['offline_since'] is None:
        entry['offline_since'] = wall
        _snap_save(uid, entry)
    return entry['offline_since']


def snapshot(camera, now=None):
    """하위의 최신 JPEG 를 시청자 모두가 나눠 쓰는 한 장으로. 한 번 묻고 1초는 캐시한다.

    캐시와 오프라인 시각은 **워커가 함께 쓰는 파일**이고, 하위에 묻는 워커는 잠금으로 한 번에 하나다
    (못 잡은 워커는 파일의 마지막 한 장을 돌려준다). `now` 는 시험용 시계(초).

    :return: dict(data, etag, age, offline_since, error) — data 가 None 이면 아직 한 장도 없다.
             error: None | 'offline' | 'not_shared' | 'auth' | 'no_image' | 'rate' | 'link'
    """
    from aot.utils.remote_aot_client import (
        RemoteAoTAuthError, RemoteAoTNotFound, RemoteAoTError)
    uid = camera.unique_id
    clock = time.time() if now is None else now
    entry = _snap_load(uid)
    if clock < entry['fail_until'] or clock - entry['fetched'] < SNAPSHOT_MIN_INTERVAL_S:
        return entry
    with shared.Lock(uid, 'snap') as lock:
        if not lock.held:
            return entry
        entry = _snap_load(uid)                         # 잠금을 기다리는 사이 다른 워커가 했을 수 있다
        if clock < entry['fail_until'] or clock - entry['fetched'] < SNAPSHOT_MIN_INTERVAL_S:
            return entry
        client, remote_id = _client(camera)
        if client is None:
            entry.update(error='link', fail_until=clock + FAILURE_BACKOFF_S)
            _snap_save(uid, entry)
            return entry
        data = None
        try:
            got = client.shared_snapshot(remote_id, etag=entry['etag'],
                                         read_timeout=CALL_READ_TIMEOUT_S)
        except RemoteAoTNotFound as err:
            entry.update(error='no_image' if err.code == 'no_image' else 'not_shared',
                         fail_until=clock + FAILURE_BACKOFF_S, fetched=clock)
        except RemoteAoTAuthError:
            entry.update(error='auth', fail_until=clock + FAILURE_BACKOFF_S)
        except RemoteAoTError as err:
            if getattr(err, 'status', None) == 429:
                entry.update(error='rate', fail_until=clock + (err.retry_after or FAILURE_BACKOFF_S))
            else:
                if entry['offline_since'] is None:
                    entry['offline_since'] = time.time()
                entry.update(error='offline', fail_until=clock + FAILURE_BACKOFF_S)
        else:
            entry.update(error=None, offline_since=None, fetched=clock, age=got['age'],
                         at=time.time())
            if got['status'] == 200:
                entry.update(etag=got['etag'])
                data = got['data']
        _snap_save(uid, entry, data)
        if data is not None:
            entry['data'] = data
        return entry


def snapshot_cached(uid):
    """공유 파일의 마지막 한 장(하위에 묻지 않는다) — 시험·표시용."""
    if shared.read_json(uid, 'snap') is None and shared.blob_token(uid, 'snap.jpg') is None:
        return None
    return _snap_load(uid)


# ----------------------------------------------------------------------------- status

def status(camera):
    """화면 상태: ok | offline | missing(더는 공유되지 않음) | auth | link, 나이·능력·조작.

    하위가 404 로 답하면 "더는 공유되지 않음"을 카메라 행에 적어 둔다(다음 폴링에 반영).
    결과는 워커가 함께 쓰는 파일에 2초 캐시한다 — 어느 워커가 답해도 같은 상태다.
    """
    from aot.utils.remote_aot_client import RemoteAoTAuthError, RemoteAoTNotFound, RemoteAoTError
    uid = camera.unique_id
    caps, control, missing = link_info(camera)
    base = {'state': 'missing' if missing else 'ok', 'caps': sorted(caps),
            'control': control and not missing, 'offline_since': None}
    hit = shared.read_json(uid, 'status')
    if hit and time.time() - hit.get('at', 0) < STATUS_TTL_S:
        return dict(hit.get('data') or base)
    with shared.Lock(uid, 'status') as lock:
        if not lock.held:                               # 다른 워커가 묻는 중 — 마지막 답을 쓴다
            return dict((hit or {}).get('data') or base)
        client, remote_id = _client(camera)
        if client is None:
            base['state'] = 'link'
        else:
            try:
                data = client.shared_status(remote_id, read_timeout=CALL_READ_TIMEOUT_S)
                base.update(state='ok', caps=sorted(data.get('caps') or caps),
                            control=bool(data.get('control')),
                            last_ts=data.get('last_ts'), limits=data.get('limits'),
                            timelapse=data.get('timelapse'), record=data.get('record'),
                            stream=data.get('stream'))
                if missing:
                    _write_state(camera, 'ok', data)
                entry = _snap_load(uid)
                if entry['offline_since'] is not None:      # 닿았다 — 오프라인 표시를 푼다
                    entry.update(offline_since=None, error=None, fail_until=0.0)
                    _snap_save(uid, entry)
            except RemoteAoTNotFound:
                base.update(state='missing', control=False)
                if not missing:
                    _write_state(camera, 'missing')
            except RemoteAoTAuthError:
                base['state'] = 'auth'
            except RemoteAoTError as err:
                if getattr(err, 'status', None) == 429:
                    if hit:
                        return dict(hit.get('data') or base)
                else:
                    base['state'] = 'offline'
                    base['offline_since'] = _mark_offline(uid, time.time())
        shared.write_json(uid, 'status', {'at': time.time(), 'data': base})
    return base


def _write_state(camera, state, data=None):
    """상태를 카메라 행에 적는다(요청 컨텍스트 안에서만 — 실패해도 표시는 계속)."""
    try:
        from aot.aot_flask.extensions import db
        opts = _opts(camera)
        opts['remote_state'] = state
        if data:
            opts['caps'] = [str(c) for c in data.get('caps') or opts.get('caps') or []]
            opts['control'] = bool(data.get('control'))
        camera.custom_options = json.dumps(opts)
        db.session.add(camera)
        db.session.commit()
    except Exception:                                           # noqa: BLE001
        logger.debug('remote camera state write failed', exc_info=True)


# ----------------------------------------------------------------------------- capture (parent-triggered)

def capture_into(camera, record_type, path_file, sleep=time.sleep):
    """하위에 촬영을 시키고 받은 사진을 `path_file`(상위 폴더)에 저장한다. 성공하면 True.

    사진만 지원한다 — 타임랩스 프레임은 하위가 찍고, 녹화는 거절한다. 하위의 거절(409 busy 등)은
    `refusal(uid)` 에 이유를 남기고 **다시 시도하지 않는다.**
    """
    from aot.utils.remote_aot_client import RemoteAoTError
    uid = camera.unique_id
    _refusals.pop(uid, None)
    if record_type != 'photo':
        logger.error("Remote camera %s: only photos can be taken from here (%s refused)",
                     camera.name, record_type)
        return False
    caps, control, missing = link_info(camera)
    if missing or not control or 'still' not in caps:
        logger.error("Remote camera %s: this server may not capture on it", camera.name)
        _refusals[uid] = {'status': 403, 'code': 'not_allowed', 'at': time.time(),
                          'message': 'Not allowed to control this camera', 'retry_after': None}
        return False
    client, remote_id = _client(camera)
    if client is None:
        return False
    started = time.time()
    try:
        result = client.shared_capture(remote_id, read_timeout=8)
        ref = result.get('ref')
        if not ref:
            ref = _wait_for_new_still(client, remote_id, started, sleep)
        if not ref:
            logger.error("Remote camera %s: capture did not finish in time", camera.name)
            return False
        data = client.shared_media_get(remote_id, ref, max_bytes=MEDIA_MAX_BYTES,
                                       read_timeout=CALL_READ_TIMEOUT_S * 3)
    except RemoteAoTError as err:
        if getattr(err, 'status', None):
            _remember_refusal(uid, err)
        logger.error("Remote camera %s: capture failed (%s)", camera.name, err)
        return False
    except ValueError as err:
        logger.error("Remote camera %s: %s", camera.name, err)
        return False
    with open(path_file, 'wb') as out:
        out.write(data)
    return True


def _wait_for_new_still(client, remote_id, started, sleep):
    from aot.utils.remote_aot_client import RemoteAoTError
    from aot.utils.timekit import parse_utc
    deadline = time.time() + CAPTURE_PENDING_WAIT_S
    while time.time() < deadline:
        sleep(2)
        try:
            rows = client.shared_media(remote_id, kind='still', limit=1,
                                       read_timeout=CALL_READ_TIMEOUT_S).get('media') or []
        except RemoteAoTError:
            continue
        if rows:
            try:
                if parse_utc(rows[0].get('ts')).timestamp() >= started - 1:
                    return rows[0].get('ref')
            except Exception:                                   # noqa: BLE001
                continue
    return None


# ----------------------------------------------------------------------------- control proxies

#: 상위 PTZ 작업 이름 → 하위 `/ptz/<op>`. 프리셋 저장·삭제와 주야·경보는 공유 범위 밖이다.
PTZ_OPS = {'ptz_move': 'move', 'ptz_keepalive': 'keepalive', 'ptz_stop': 'stop', 'ptz_goto': 'goto'}


def control_allowed(camera, cap):
    caps, control, missing = link_info(camera)
    return control and not missing and cap in caps


def ptz(camera, op, arg):
    """PTZ 한 번을 하위로 넘긴다 → 기존 PTZ 화면이 읽는 결과 dict(`ok`, `state`, `reason`).

    하위가 409 not_moving 이면 하위에서 누군가 이어받은 것이다("taken over"). 거절은 이유를 그대로
    보이고 다시 시도하지 않는다.
    """
    from aot.utils.remote_aot_client import RemoteAoTAuthError, RemoteAoTNotFound, RemoteAoTError
    if op not in PTZ_OPS:
        return {'ok': False, 'state': 'refused', 'reason': 'Not available for a shared camera'}
    if not control_allowed(camera, 'ptz'):
        return {'ok': False, 'state': 'refused', 'reason': 'Not allowed to control this camera'}
    client, remote_id = _client(camera)
    if client is None:
        return {'ok': False, 'state': 'unreachable'}
    body = {k: arg[k] for k in ('vector', 'speed', 'preset') if k in (arg or {})}
    try:
        data = client.shared_ptz(remote_id, PTZ_OPS[op], body, read_timeout=CALL_READ_TIMEOUT_S)
    except RemoteAoTAuthError:
        return {'ok': False, 'state': 'refused', 'reason': 'Not allowed on the child AoT'}
    except RemoteAoTNotFound:
        return {'ok': False, 'state': 'refused', 'reason': 'No longer shared'}
    except RemoteAoTError as err:
        status_code = getattr(err, 'status', None)
        inner = ((err.payload or {}).get('result') or {}) if status_code else {}
        if status_code == 409 and (inner.get('state') == 'not_moving'
                                   or inner.get('reason') == 'not_moving'):
            return {'ok': False, 'state': 'refused', 'reason': 'taken_over'}
        if status_code:
            return {'ok': False, 'state': 'refused',
                    'reason': str((err.payload or {}).get('message') or err.code or 'refused')}
        return {'ok': False, 'state': 'unreachable'}
    res = data.get('result') if isinstance(data.get('result'), dict) else {}
    return {'ok': bool(res.get('ok', True)), 'state': 'accepted' if res.get('ok', True) else
            str(res.get('state') or 'failed')}


def timelapse(camera, on, interval=None, duration=None):
    """하위 타임랩스 켜기·끄기. 조작·능력이 없으면 PermissionError, 거절은 RemoteAoTError 로 올라간다."""
    if not control_allowed(camera, 'timelapse'):
        raise PermissionError('timelapse')
    client, remote_id = _client(camera)
    if client is None:
        from aot.utils.remote_aot_client import RemoteAoTUnreachable
        raise RemoteAoTUnreachable('link missing')
    body = {'on': bool(on)}
    if on and interval not in (None, ''):
        body['interval'] = float(interval)
    if on and duration not in (None, ''):
        body['duration'] = float(duration)
    return client.shared_timelapse(remote_id, body, read_timeout=CALL_READ_TIMEOUT_S)


def record(camera, on):
    if not control_allowed(camera, 'record'):
        raise PermissionError('record')
    client, remote_id = _client(camera)
    if client is None:
        from aot.utils.remote_aot_client import RemoteAoTUnreachable
        raise RemoteAoTUnreachable('link missing')
    return client.shared_record(remote_id, on, read_timeout=CALL_READ_TIMEOUT_S)


# ----------------------------------------------------------------------------- media (MCP source, S4)

#: 하위 목록 호출이 429(초당 4회 제한)일 때 한 번 더 묻기 전에 쉬는 최대 시간(초).
LIST_RETRY_MAX_S = 1.5


def _list_once(client, remote_id, kind, start, end, limit, sleep):
    """한 번 묻고, 429 이면 Retry-After(최대 LIST_RETRY_MAX_S)만큼 쉰 뒤 딱 한 번 더 묻는다."""
    from aot.utils.remote_aot_client import RemoteAoTResponseError
    for attempt in (0, 1):
        try:
            data = client.shared_media(remote_id, kind=kind, start=start, end=end, limit=limit,
                                       read_timeout=CALL_READ_TIMEOUT_S)
            return data.get('media') or []
        except RemoteAoTResponseError as err:
            if attempt or getattr(err, 'status', None) != 429:
                raise
            sleep(min(float(err.retry_after or LIST_RETRY_MAX_S), LIST_RETRY_MAX_S))


def list_media(camera, kind=None, start=None, end=None, limit=100, sleep=time.sleep):
    """하위 `/media` 목록 → [{ref, ts, kind, bytes}] (최신순). 실패는 RemoteAoTError.

    `kind` 는 문자열이거나 여러 종류의 목록(("still", "timelapse")) — 목록은 **한 번의 요청**으로
    묻는다(`kind=still,timelapse`). 그 값을 모르는 옛 하위(400)면 종류마다 한 번씩 묻는다.
    """
    from aot.utils.remote_aot_client import RemoteAoTResponseError
    client, remote_id = _client(camera)
    if client is None:
        from aot.utils.remote_aot_client import RemoteAoTUnreachable
        raise RemoteAoTUnreachable('link missing')
    kinds = [kind] if isinstance(kind, str) or kind is None else list(kind)
    if len(kinds) <= 1:
        return _list_once(client, remote_id, kinds[0] if kinds else None, start, end, limit, sleep)
    try:
        return _list_once(client, remote_id, ','.join(kinds), start, end, limit, sleep)
    except RemoteAoTResponseError as err:
        if getattr(err, 'status', None) != 400:
            raise
    rows = []
    for each in kinds:                       # 옛 하위: 종류마다 — 429 면 위 재시도가 간격을 둔다
        rows += _list_once(client, remote_id, each, start, end, limit, sleep)
    return rows


def read_media(camera, ref, max_bytes=MEDIA_MAX_BYTES):
    client, remote_id = _client(camera)
    if client is None:
        from aot.utils.remote_aot_client import RemoteAoTUnreachable
        raise RemoteAoTUnreachable('link missing')
    return client.shared_media_get(remote_id, ref, max_bytes=max_bytes,
                                   read_timeout=CALL_READ_TIMEOUT_S * 3)


# ----------------------------------------------------------------------------- live relay (BaseCamera)

def iter_mjpeg(chunks):
    """multipart MJPEG 바이트 조각 → JPEG 프레임들. Content-Length 가 있으면 그것을 믿고,
    없으면 SOI/EOI 로 자른다."""
    buf = b''
    for chunk in chunks:
        if not chunk:
            continue
        buf += chunk
        while True:
            idx = buf.find(b'Content-Length:')
            if idx >= 0:
                end = buf.find(b'\r\n\r\n', idx)
                if end < 0:
                    break
                try:
                    n = int(buf[idx + 15:end].strip())
                except ValueError:
                    buf = buf[end + 4:]
                    continue
                start = end + 4
                if len(buf) < start + n:
                    break
                yield buf[start:start + n]
                buf = buf[start + n:]
                continue
            soi = buf.find(b'\xff\xd8')
            if soi < 0:
                buf = buf[-1:]
                break
            eoi = buf.find(b'\xff\xd9', soi + 2)
            if eoi < 0:
                buf = buf[soi:]
                break
            yield buf[soi:eoi + 2]
            buf = buf[eoi + 2:]
            continue
    return


def stamp_age(jpeg, seconds):
    """낡은 프레임이라는 것이 보이게 왼쪽 위에 "N s old" 를 새긴다. 실패하면 원본 그대로."""
    try:
        import io
        from PIL import Image, ImageDraw
        img = Image.open(io.BytesIO(jpeg)).convert('RGB')
        text = '%d s old' % int(seconds)
        draw = ImageDraw.Draw(img)
        box = draw.textbbox((6, 6), text)
        draw.rectangle((box[0] - 4, box[1] - 3, box[2] + 4, box[3] + 3), fill=(0, 0, 0))
        draw.text((6, 6), text, fill=(255, 255, 255))
        out = io.BytesIO()
        img.save(out, 'JPEG', quality=80)
        return out.getvalue()
    except Exception:                                           # noqa: BLE001
        return jpeg


_owned = set()      # 이 프로세스가 하위 연결을 쥐고 있는 카메라


def _followers_watching(uid):
    """다른 워커가 이 카메라를 따라 보고 있는가(워커마다 `watch.<pid>` 파일을 1초마다 만진다)."""
    return shared.fresh_peers(uid, 'watch', WATCH_FRESH_S) > 0


def _keep_alive(uid):
    """연결을 쥔 워커만: 다른 워커의 시청자가 보고 있으면 스레드를 끝내지 않는다. 따라가는 워커끼리는
    서로를 붙들지 않는다(그러면 아무도 끝내지 못한다)."""
    if uid in _owned and _followers_watching(uid):
        BaseCamera.last_access[uid] = time.time()


class Camera(BaseCamera):
    """카메라당 하위 연결은 **하나** — 워커가 여럿이어도(`remote_shared.Lock`) 잠금을 쥔 워커만
    하위 `/stream` 을 열고 프레임을 공유 파일에 쓴다. 나머지 워커는 그 파일을 읽어 자기
    시청자에게 낸다(`_follow`). 쥔 워커가 끝나면 2초 안에 다른 워커가 이어받는다."""

    camera_options = {}

    @staticmethod
    def set_camera_options(camera_options):
        Camera.camera_options[camera_options.unique_id] = camera_options

    @classmethod
    def should_stop(cls, unique_id):
        _keep_alive(unique_id)
        return BaseCamera.should_stop.__func__(cls, unique_id)

    @staticmethod
    def frames(unique_id):
        """잠금을 잡으면 하위를 읽는 쥔 워커, 못 잡으면 파일을 따라가는 워커."""
        while True:
            if Camera.should_stop(unique_id):
                return
            with shared.Lock(unique_id, 'live') as lock:
                if lock.held:
                    _owned.add(unique_id)
                    try:
                        for jpeg in Camera._own(unique_id):
                            yield jpeg
                    finally:
                        _owned.discard(unique_id)
                    return
            for jpeg in Camera._follow(unique_id):
                yield jpeg
            if Camera.should_stop(unique_id):
                return

    @staticmethod
    def _follow(unique_id):
        """쥔 워커가 쓰는 프레임 파일을 읽어 낸다. 쥔 워커가 사라지면(잠금이 풀리면) 돌아간다."""
        token = None
        last_beat = 0.0
        next_try = time.monotonic() + TAKEOVER_TRY_S
        while True:
            if Camera.should_stop(unique_id):
                return
            now = time.monotonic()
            if now - last_beat >= WATCH_BEAT_S:
                shared.touch(unique_id, 'watch.%d' % os.getpid())
                last_beat = now
            cur = shared.blob_token(unique_id, 'live.jpg')
            if cur is not None and cur != token:
                data, token = shared.read_blob(unique_id, 'live.jpg')
                if data:
                    yield data
                    continue
            if now >= next_try:
                probe = shared.Lock(unique_id, 'live')
                free = probe.held
                probe.release()
                if free:
                    return                       # 쥔 워커가 없다 — 위에서 잠금을 잡아 이어받는다
                next_try = now + TAKEOVER_TRY_S
            yield None
            time.sleep(0.02)

    @staticmethod
    def _publish(unique_id, jpeg):
        """따라가는 워커가 있을 때만 프레임을 공유 파일에 쓴다(메모리 폴더라도 쓸데없이 쓰지 않는다)."""
        if _followers_watching(unique_id):
            shared.write_blob(unique_id, 'live.jpg', jpeg)

    @staticmethod
    def _own(unique_id):
        """하위 `/stream` 연결 하나(카메라당)를 읽어 프레임을 낸다. 거절·오류면 스냅샷으로 물러선다."""
        from aot.utils.remote_aot_client import RemoteAoTError
        stream_blocked_until = 0.0
        while True:
            if Camera.should_stop(unique_id):
                return
            settings = load_camera_settings(unique_id, fallback=Camera.camera_options.get(unique_id))
            if settings is None or getattr(settings, 'is_activated', True) is False:
                return
            caps, _control, missing = link_info(settings)
            if missing:
                yield None
                if Camera.sleep_unless_stopped(unique_id, 2):
                    return
                continue
            if 'stream' in caps and time.monotonic() >= stream_blocked_until:
                client, remote_id = _client(settings)
                if client is not None:
                    response = None
                    try:
                        response = client.shared_stream(remote_id, read_timeout=CALL_READ_TIMEOUT_S * 3)
                        for jpeg in iter_mjpeg(response.iter_content(8192)):
                            Camera._publish(unique_id, jpeg)
                            yield jpeg
                            if Camera.should_stop(unique_id):
                                return
                    except RemoteAoTError as err:
                        wait = getattr(err, 'retry_after', None) or STREAM_RETRY_S
                        stream_blocked_until = time.monotonic() + max(wait, STREAM_RETRY_S)
                        logger.info('[%s] live relay refused/failed (%s): using snapshots',
                                    unique_id, err)
                    except Exception:                           # noqa: BLE001
                        stream_blocked_until = time.monotonic() + STREAM_RETRY_S
                        logger.exception('[%s] live relay failed', unique_id)
                    finally:
                        if response is not None:
                            try:
                                response.close()
                            except Exception:                   # noqa: BLE001
                                pass
                    if Camera.sleep_unless_stopped(unique_id, 1):
                        return
                    continue
            snap = snapshot(settings)
            jpeg = snap.get('data')
            if jpeg:
                old = (time.time() - snap['at']) + (snap.get('age') or 0) if snap.get('at') else 0
                if old > STALE_FRAME_S:
                    jpeg = stamp_age(jpeg, old)
                Camera._publish(unique_id, jpeg)
                yield jpeg
            else:
                yield None
            if Camera.sleep_unless_stopped(unique_id, SNAPSHOT_MIN_INTERVAL_S):
                return
