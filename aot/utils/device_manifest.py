# coding=utf-8
"""장치 명세 — 이 AoT 가 "하위 장치" 로서 자기를 소개하는 문서.

다른 AoT(상위)가 이 서버를 하위 장치로 붙일 때 읽는다(`GET /api/device/manifest`).
상위는 이 문서 하나로 다음을 안다.

- **누구인가**: `instance.id`(설치 고유 ID, `misc.instance_id`), 이름, 버전, 시계.
  같은 서버를 두 번 붙였는지, 서버끼리 서로를 하위로 붙여 순환이 생겼는지를 이 ID 로 가린다.
- **무엇을 조작할 수 있나**: 출력·채널과 채널마다 받는 명령 종류(`kinds`), 그리고
  **이 요청을 보낸 키로** 그 출력을 조작할 수 있는지(`operable`). 조작 가능 여부는
  따로 설정을 두지 않고 그룹 범위(`access.scope.can_operate_device`)를 그대로 쓴다 —
  상위에 줄 계정을 그룹으로 좁히면 명세도 그만큼 좁아진다.
- **어떤 카메라를 내놓았나**: 사람이 공유를 켠 카메라만(`cameras`). 조작 가능 여부는 공유의
  '제어' 스위치와 그룹 범위가 함께 정한다. 접속 정보·경로는 싣지 않는다.
- **무엇을 측정하나**: 측정 채널(`measurements`). id 는 원격 수집 Input 이 쓰는
  `measurement_id` 와 같다.

**문서 계약.** `contract_version` 은 키를 빼거나 뜻을 바꿀 때만 올린다. 키를 더하는 것은
올리지 않는다 — 상위는 모르는 키를 무시해야 한다. 명세가 없는 옛 서버(404)는 상위가
`/api/outputs` 경로로 폴백한다(장치화 계획 D4).

**읽기만 한다.** 이 함수는 DB 에 아무것도 쓰지 않는다. 읽기 전용 키로도 부를 수 있는
GET 의 전제다. `instance_id` 가 비어 있으면(마이그레이션 전) 채우지 않고 None 을 낸다.

이 문서에 넣지 않는 것: 접속 정보·키·사용자·설정값. 명세는 조작·수집에 필요한 이름표만 싣는다.

@phase active
@stability experimental
@dependency Misc, Output, OutputChannel, DeviceMeasurements, access.scope
"""
import socket

#: 키를 빼거나 뜻을 바꿀 때만 올린다(모듈 docstring 「문서 계약」).
CONTRACT_VERSION = 1

#: 측정 채널의 출처 종류. `remote_aot_client.MEASURE_TYPES` 와 같은 어휘다 —
#: 원격 수집 Input 이 `/data_batch` 에 그대로 넘긴다.
_MEASURE_SOURCES = ('input', 'function', 'output', 'pid')


def _instance(misc):
    from aot.config import AOT_VERSION
    from aot.utils.timekit import FARM, tz_of

    name = (getattr(misc, 'hostname_override', '') or '').strip() if misc else ''
    if not name:
        try:
            name = socket.gethostname()
        except Exception:
            name = ''
    try:
        tz_name = tz_of(FARM).zone
    except Exception:
        tz_name = 'UTC'
    return {
        'id': (getattr(misc, 'instance_id', None) or None) if misc else None,
        'name': name,
        'aot_version': AOT_VERSION,
        'timezone': tz_name,
    }


def _channel_kinds(output_info, output_type, channel):
    """채널이 받는 명령 종류(on_off·pwm·value·volume …). 모르면 빈 목록."""
    info = (output_info or {}).get(output_type) or {}
    chans = info.get('channels_dict') or {}
    spec = chans.get(channel)
    if spec is None:
        spec = chans.get(str(channel))
    kinds = (spec or {}).get('types')
    if not kinds:
        kinds = info.get('output_types') or []
    return [str(k) for k in kinds]


def _outputs(output_info, can_operate):
    from aot.databases.models import Output, OutputChannel

    channels_by_output = {}
    for ch in OutputChannel.query.order_by(OutputChannel.channel).all():
        channels_by_output.setdefault(ch.output_id, []).append(ch)

    result = []
    for out in Output.query.order_by(Output.id).all():
        operable = bool(can_operate(out.unique_id))
        result.append({
            'id': out.unique_id,
            'name': out.name or '',
            'type': out.output_type or '',
            'channels': [{
                'id': ch.unique_id,
                'channel': ch.channel,
                'name': ch.name or '',
                'kinds': _channel_kinds(output_info, out.output_type, ch.channel),
                'operable': operable,
            } for ch in channels_by_output.get(out.unique_id, [])],
        })
    return result


def _measurement_sources():
    """device_id → (출처 종류, 이름). `DeviceMeasurements.device_type` 은 믿지 않는다
    (값을 넣는 코드가 없어 늘 NULL — `remote_aot_client.discover_measurements` 참조)."""
    from aot.databases.models import PID, CustomController, Input, Output

    sources = {}
    for kind, model in (('input', Input), ('function', CustomController),
                        ('output', Output), ('pid', PID)):
        for row in model.query.all():
            sources.setdefault(row.unique_id, (kind, getattr(row, 'name', '') or ''))
    return sources


def _measurements():
    from aot.databases.models import DeviceMeasurements

    sources = _measurement_sources()
    result = []
    for m in DeviceMeasurements.query.order_by(DeviceMeasurements.id).all():
        if getattr(m, 'removed_at', None) is not None:
            continue
        src = sources.get(m.device_id)
        if src is None:          # 주인이 없는 측정(지워진 장치의 잔재) — 수집할 수 없다
            continue
        kind, device_name = src
        result.append({
            'id': m.unique_id,
            'device_id': m.device_id,
            'device_type': kind,
            'device_name': device_name,
            'channel': m.channel,
            'name': m.name or '',
            'measurement': m.measurement or '',
            'unit': m.unit or '',
        })
    return result


def _cameras(can_operate):
    """Cameras someone chose to share (`share_view`). Cameras that are themselves proxies of a
    child (`remote_aot`) are left out so a chain cannot loop. No paths, URLs or credentials."""
    from aot.aot_flask.access import camera_share
    return camera_share.shared_items(can_operate)


def build_manifest(can_operate=None, output_info=None):
    """장치 명세 dict 를 만든다. DB 에 쓰지 않는다.

    :param can_operate: 출력 unique_id → bool. 기본은 현재 요청 사용자의 그룹 범위
                        (`access.scope.can_operate_device`).
    :param output_info: `parse_output_information()` 결과(시험에서 주입).
    """
    from aot.databases.models import Misc

    if can_operate is None:
        from aot.aot_flask.access import scope
        can_operate = scope.can_operate_device
    if output_info is None:
        from aot.utils.outputs import parse_output_information
        output_info = parse_output_information()

    return {
        'contract_version': CONTRACT_VERSION,
        'instance': _instance(Misc.query.first()),
        'outputs': _outputs(output_info, can_operate),
        'measurements': _measurements(),
        # Added without bumping CONTRACT_VERSION: a parent that does not know the key ignores it,
        # and a parent reading an older child sees no `cameras` key.
        'cameras': _cameras(can_operate),
    }
