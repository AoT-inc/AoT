# coding=utf-8
"""RTSP 경로의 인증 허가 — OpenAPI 와 같은 래치·임대를 쓴다. 설계 §6.1-4·5.

- 검증 안 된 자격 증명(FIRST_TRY): 탐침(DESCRIBE)이 자격 증명을 한 번 제시해 결과를 직접 확인한다.
  401/403 이면 즉시 래치(양쪽 인터페이스). 성공하면 verified_fp 를 기록한다.
- 검증된 자격 증명(REAUTH): 탐침 없이 바로 열게 한다. 열기에 실패하면 `diagnose` 로 **한 번만** 이유를 본다.
"""
import time

from aot.camera_drivers.auth_guard import FIRST_TRY, REAUTH, Permit, credential_fp
from aot.camera_drivers.driver import ErrorClass
from aot.camera_drivers.vigi import rtsp_probe, streams


#: 검증된 자격 증명이 열기에 실패한 뒤 진단 DESCRIBE 가 401 이면, 카메라가 RTSP 세션 한도에 닿아
#: 있어도(PLAY 429 "Stream Up To Limit" 다음 DESCRIBE 가 401 로 온다, 2026-11-29 실측) 같은 모양이다.
#: 그래서 첫 401 은 래치하지 않고 "카메라가 바쁘다"(재시도 가능)로 두며, 이 시간이 지난 뒤에도 같은
#: 401 이면 그때 래치한다. 기다리는 동안은 자격 증명을 다시 내밀지 않는다.
BUSY_RECHECK_S = 30.0
_busy = {}          # camera_id -> 첫 401 을 본 시각(monotonic)


def busy_since(camera_id):
    """카메라가 세션 한도로 바쁜 것으로 보는 동안 그 시작 시각(monotonic), 아니면 None."""
    return _busy.get(camera_id)


def clear_busy(camera_id):
    _busy.pop(camera_id, None)


class RtspDenied(Exception):
    """열면 안 된다/열 수 없다. `fatal` 이면 재시도하지 않는다(래치·거부)."""

    def __init__(self, reason, fatal):
        super().__init__(reason)
        self.reason = reason
        self.fatal = fatal


def authorize(guard, camera_id, credential, host, port, fp_key, profile='sub', timeout=5.0):
    """열어도 되는지 판정한다. 허가면 반환, 아니면 RtspDenied. 카메라 접촉은 탐침 한 번뿐이다."""
    fp = credential_fp(credential.username, credential.password, fp_key)
    permit = guard.begin(camera_id, fp, 'rtsp')
    if not isinstance(permit, Permit):
        raise RtspDenied(permit.reason, True)
    if permit.kind != FIRST_TRY:
        return permit
    result, status = rtsp_probe.describe(host, port, streams.PATHS[profile],
                                         credential.username, credential.password, timeout)
    if result == 'ok':
        guard.report_success(permit)
        return permit
    if result == 'auth_failed':
        guard.report_failure(permit, ErrorClass.AUTH_FAILED, status)
        raise RtspDenied('auth_failed', True)
    guard.report_failure(permit, ErrorClass.NETWORK)
    raise RtspDenied(result, False)


def diagnose(guard, camera_id, credential, host, port, fp_key, profile='sub', timeout=5.0,
             clock=time.monotonic):
    """검증된 자격 증명으로 연 스트림이 실패한 뒤 이유를 본다.

    - 첫 401: 래치하지 않는다 → `RtspDenied('camera_busy', fatal=False)`(허브가 늦춰서 다시 연다).
    - `BUSY_RECHECK_S` 안에는 카메라에 아무것도 보내지 않는다.
    - 그 뒤 한 번 더 보고 또 401 이면 진짜 인증 실패로 래치한다(잠금 보호는 유지).
    """
    first = _busy.get(camera_id)
    if first is not None and clock() - first < BUSY_RECHECK_S:
        raise RtspDenied('camera_busy', False)
    fp = credential_fp(credential.username, credential.password, fp_key)
    permit = guard.begin(camera_id, fp, 'rtsp', reauth=True)
    if not isinstance(permit, Permit):
        raise RtspDenied(permit.reason, True)
    result, status = rtsp_probe.describe(host, port, streams.PATHS[profile],
                                         credential.username, credential.password, timeout)
    if result == 'auth_failed':
        if first is None and permit.kind == REAUTH:
            _busy[camera_id] = clock()
            raise RtspDenied('camera_busy', False)
        _busy.pop(camera_id, None)
        guard.report_failure(permit, ErrorClass.AUTH_FAILED, status)
        raise RtspDenied('auth_failed', True)
    _busy.pop(camera_id, None)
    return result
