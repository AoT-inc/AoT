# coding=utf-8
"""OnvifDriver — 범용 ONVIF(Profile S) 드라이버. 범위 문서 O1: 연결 확인·능력 협상·기기 정보·스트림 목록.
O3 중 PTZ(연속 이동·정지·프리셋·상태 읽기)를 채웠다.

주야 전환(O3 나머지)과 이벤트 스트림(O4)은 아직이다. 그때까지 베이스의 unsupported /
NotImplementedError 를 그대로 둔다. 요청은 전부 `OnvifSoap` 을 거친다(래치·재인증·비노출은 거기서).
`camera_driver.openapi_port` 칸은 ONVIF 서비스 포트로 재사용한다(D6a).
"""
from urllib.parse import urlsplit

from aot.camera_drivers import capabilities as C
from aot.camera_drivers import register_driver
from aot.camera_drivers.driver import CameraDriver, CamResult, Credential, StreamProfile
from aot.camera_drivers.onvif import capability_map
from aot.camera_drivers.onvif import soap as S
from aot.camera_drivers.onvif.soap import DEFAULT_PORT, OnvifSoap


def _rtsp_url_for(host, uri):
    """카메라가 준 스트림 URI 에서 자격 증명을 지우고 host 를 설정값으로 바꾼다(포트·경로는 유지)."""
    try:
        u = urlsplit(uri)
        port = u.port
    except ValueError:
        return ''
    if u.scheme not in ('rtsp', 'rtsps', 'http', 'https') or not u.hostname:
        return ''
    h = '[%s]' % host if ':' in host and not host.startswith('[') else host
    netloc = '%s:%d' % (h, port) if port else h
    return '%s://%s%s%s' % (u.scheme, netloc, u.path or '', ('?' + u.query) if u.query else '')


class OnvifDriver(CameraDriver):
    vendor = 'onvif'

    def __init__(self, host, credential: Credential, *, camera_id, guard, fp_key,
                 openapi_port=DEFAULT_PORT, rtsp_port=554, tls_pin=None, transport=None, timeout=5.0):
        self.host = host
        self.rtsp_port = rtsp_port      # 호환용 — 실제 RTSP 포트는 스트림 URI 가 정한다
        kw = {'transport': transport} if transport else {}
        self.api = OnvifSoap(host, credential, camera_id=camera_id, guard=guard, fp_key=fp_key,
                             port=openapi_port, timeout=timeout, **kw)
        self._caps = None
        self._profiles = []
        self._ptz_token = ''
        self.last_negotiation = None
        self.observed_pin = None        # 평문 HTTP — TLS 핀 없음

    def verify(self, credential=None, reuse=False) -> CamResult:
        """ONVIF 는 무상태라 세션이 없다. reuse 여도 연결 확인은 한 번의 인증 시도다."""
        return self.api.connect()

    def device_info(self) -> CamResult:
        r = self.api.call('device', 'GetDeviceInformation')
        if not r.accepted:
            return r
        keys = ('Manufacturer', 'Model', 'FirmwareVersion', 'SerialNumber', 'HardwareId')
        data = {k: S.text_of(r.data, k) for k in keys}
        # 화면(status.build_status)이 읽는 공통 키 — 제조사 중립 이름으로도 싣는다
        data.update(model=data['Model'], swVer=data['FirmwareVersion'], type=data['Manufacturer'])
        return CamResult.ok(data, 0, S.IFACE)

    def capabilities(self, refresh=False):
        if self._caps is None or refresh:
            r, profiles = capability_map.negotiate_full(self.api.call, self.api.set_service_path)
            self.last_negotiation = r
            self._caps = r.data if r.accepted else None
            self._profiles = profiles if r.accepted else []
        return self._caps

    def stream_profiles(self):
        """프로필마다 GetStreamUri 를 불러 StreamProfile 목록을 만든다. 못 얻으면 빈 목록."""
        if self.capabilities() is None:
            return []
        ranked = sorted(self._profiles, key=lambda p: -(p['width'] * p['height']))
        out = []
        for i, p in enumerate(ranked):
            inner = ('<x:StreamSetup><t:Stream xmlns:t="%s">RTP-Unicast</t:Stream>'
                     '<t:Transport xmlns:t="%s"><t:Protocol>RTSP</t:Protocol></t:Transport>'
                     '</x:StreamSetup><x:ProfileToken>%s</x:ProfileToken>'
                     % (S.NS_SCHEMA, S.NS_SCHEMA, S.q(p['token'])))
            r = self.api.call('media', 'GetStreamUri', inner)
            if not r.accepted:
                if r.error_class.value in ('auth_failed', 'locked', 'cert_changed', 'client_limit'):
                    break
                continue
            url = _rtsp_url_for(self.host, S.text_of(r.data, 'Uri'))
            if not url:
                continue
            name = 'main' if i == 0 else ('sub' if i == 1 else p['name'])
            out.append(StreamProfile(name, url, p['codec'], p['width'], p['height']))
        return out

    def snapshot_uri(self):
        """GetSnapshotUri(가장 큰 프로필). 지원하지 않거나 못 얻으면 ''. 자격 증명은 지워진 주소."""
        if self.capabilities() is None or not self._profiles:
            return ''
        p = max(self._profiles, key=lambda q: q['width'] * q['height'])
        r = self.api.call('media', 'GetSnapshotUri', '<x:ProfileToken>%s</x:ProfileToken>' % S.q(p['token']))
        if not r.accepted:
            return ''
        url = _rtsp_url_for(self.host, S.text_of(r.data, 'Uri'))
        return url if url.startswith('http://') else ''

    # -- PTZ (O3) ---------------------------------------------------------
    def _need(self, *features):
        """능력이 없으면 unsupported CamResult, 있으면 None. 능력을 모르면(None) 시도하지 않는다."""
        caps = self.capabilities()
        if caps is None:
            return CamResult.unverified('capabilities unknown; run capability read first', S.IFACE)
        for f in features:
            if not caps.has(f):
                return CamResult.unsupported(f)
        return None

    def _ptz_profile(self):
        """(PTZ 가 붙은 프로필 토큰, None) 또는 ('', 실패 결과).

        제어용 드라이버는 저장된 능력만 받고 협상을 다시 하지 않으므로(service._ctl_driver),
        처음 한 번 서비스 경로와 프로필을 읽어 둔다."""
        if getattr(self, '_ptz_token', ''):
            return self._ptz_token, None
        if not self._profiles:
            r, profiles = capability_map.read_profiles(self.api.call, self.api.set_service_path)
            if not r.accepted:
                return '', r
            self._profiles = profiles
        tok = next((p['token'] for p in self._profiles if p['ptz']), '')
        if not tok:
            return '', CamResult.unsupported('no ptz profile')
        self._ptz_token = tok
        return tok, None

    def _ptz_call(self, op, inner=''):
        tok, bad = self._ptz_profile()
        if bad:
            return bad
        r = self.api.call('ptz', op, '<x:ProfileToken>%s</x:ProfileToken>%s' % (S.q(tok), inner))
        return CamResult.ok(None, 0, S.IFACE) if r.accepted and op not in _PTZ_READS else r

    def ptz_move(self, vector, speed=None) -> CamResult:
        """연속 이동(ContinuousMove). vector=(pan, tilt, zoom) 각 -1/0/1, 한 번에 한 축만. 멈추려면 ptz_stop.

        속도는 ONVIF 일반 공간(-1..1)의 크기다. 주지 않으면 0.5."""
        try:
            vals = [int(v) for v in vector]
            if len(vals) != 3:
                raise ValueError
        except (TypeError, ValueError):
            return CamResult.refused('bad vector', interface=S.IFACE)
        if any(v not in (-1, 0, 1) for v in vals) or sum(1 for v in vals if v) != 1:
            return CamResult.refused('bad vector', interface=S.IFACE)
        sp = 0.5
        if speed is not None:
            try:
                sp = float(speed)
            except (TypeError, ValueError):
                return CamResult.refused('bad speed', interface=S.IFACE)
            if not 0 < sp <= 1:
                sp = 1.0 if sp > 1 else 0.5
        bad = self._need(C.PTZ_ZOOM if vals[2] else C.PTZ_PAN_TILT)
        if bad:
            return bad
        if vals[2]:
            vel = '<t:Zoom xmlns:t="%s" x="%.3f"/>' % (S.NS_SCHEMA, vals[2] * sp)
        else:
            vel = '<t:PanTilt xmlns:t="%s" x="%.3f" y="%.3f"/>' % (S.NS_SCHEMA, vals[0] * sp, vals[1] * sp)
        return self._ptz_call('ContinuousMove', '<x:Velocity>%s</x:Velocity>' % vel)

    def ptz_stop(self) -> CamResult:
        """정지는 능력 확인에 막히지 않는다(멈추는 것은 항상 시도)."""
        return self._ptz_call('Stop', '<x:PanTilt>true</x:PanTilt><x:Zoom>true</x:Zoom>')

    def ptz_presets(self) -> CamResult:
        """저장된 프리셋 목록. data = {'presets': [{token, name}]}."""
        bad = self._need(C.PTZ_PRESET)
        if bad:
            return bad
        r = self._ptz_call('GetPresets')
        if not r.accepted:
            return r
        return CamResult.ok({'presets': capability_map.parse_presets(r.data)}, 0, S.IFACE)

    def _preset_token(self, preset):
        """(토큰, None) 또는 ('', 실패 결과). 토큰이 같은 것을 먼저, 없으면 이름이 같은 것을 찾는다.

        ONVIF 프리셋 토큰은 카메라가 정한다. 화면은 번호(1~8)를 보내므로, 토큰이 번호인 카메라는 토큰으로,
        토큰을 제멋대로 주는 카메라는 저장할 때 붙인 이름(번호)으로 같은 프리셋을 가리킨다."""
        want = str(preset if preset is not None else '').strip()
        if not want or len(want) > 64:
            return '', CamResult.refused('bad preset', interface=S.IFACE)
        r = self.ptz_presets()
        if not r.accepted:
            return '', r
        items = r.data['presets']
        for key in ('token', 'name'):
            for p in items:
                if p[key] == want:
                    return p['token'], None
        return '', CamResult.refused('unknown preset', interface=S.IFACE)

    def ptz_goto(self, preset) -> CamResult:
        tok, bad = self._preset_token(preset)
        if bad:
            return bad
        return self._ptz_call('GotoPreset', '<x:PresetToken>%s</x:PresetToken>' % S.q(tok))

    def ptz_set_preset(self, preset, name='') -> CamResult:
        """지금 위치를 프리셋으로 저장한다. 있는 프리셋이면 덮어쓰고, 없으면 그 번호를 토큰으로 만들어 본다.
        카메라가 그 토큰을 받지 않으면 토큰 없이 만들고 이름에 번호를 남긴다(_preset_token 이 이름으로 찾는다)."""
        want = str(preset if preset is not None else '').strip()
        tok, bad = self._preset_token(preset)
        if bad and not (bad.state.value == 'refused' and bad.message == 'unknown preset'):
            return bad
        label = '<x:PresetName>%s</x:PresetName>' % S.q(str(name or want)[:32])
        if tok:
            return self._ptz_call('SetPreset', label + '<x:PresetToken>%s</x:PresetToken>' % S.q(tok))
        r = self._ptz_call('SetPreset', label + '<x:PresetToken>%s</x:PresetToken>' % S.q(want))
        if r.accepted or r.error_class.value != 'device':
            return r
        return self._ptz_call('SetPreset', '<x:PresetName>%s</x:PresetName>' % S.q(want[:32]))

    def ptz_remove_preset(self, preset) -> CamResult:
        tok, bad = self._preset_token(preset)
        if bad:
            return bad
        return self._ptz_call('RemovePreset', '<x:PresetToken>%s</x:PresetToken>' % S.q(tok))

    def ptz_status(self) -> CamResult:
        """지금 움직이는 중인지. data = {'moving': True|False|None, 'zoom': float|None} (None = 카메라가 알려 주지 않음)."""
        r = self._ptz_call('GetStatus')
        if not r.accepted:
            return r
        return CamResult.ok(capability_map.parse_ptz_status(r.data), 0, S.IFACE)

    def close(self):
        self.api.close()


#: 응답 본문을 호출자가 읽는 PTZ 작업. 그 밖의 작업은 data 를 비워 돌려준다(XML 요소를 밖으로 내지 않는다).
_PTZ_READS = ('GetPresets', 'GetStatus')


register_driver('onvif', OnvifDriver)
