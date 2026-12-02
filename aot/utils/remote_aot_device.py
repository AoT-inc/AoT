# coding=utf-8
"""원격 AoT 복합장치의 동기 — 하위 서버의 장치 명세로 원격 Output 을 만든다.

복합장치 "Remote AoT Server"(`functions/custom_functions/device_remote_aot.py`)를
저장할 때 부른다. 하위 서버의 명세(`GET /api/device/manifest`, D2)를 읽어

- 하위 출력 채널 하나마다 원격 Output(`remote_output` / `remote_output_pwm`) 하나를
  이 장치 소유(`parent_device_id`)로 만든다. 이미 있는 것은 다시 만들지 않는다.
- 하위에서 사라진 채널의 Output 은 **지우지 않는다.** 이름·변환·참조(Function,
  지도 배치)가 걸려 있을 수 있다. 저장 알림으로 알리고, 실행 중에는 드라이버가
  그 채널을 "모름"(fault)으로 보고한다.
- 하위가 공유한 카메라(명세의 `cameras`, C3)마다 `library='remote_aot'` Camera 행을 이 장치
  소유로 만든다(`plan_cameras`). 사라진 카메라는 지우지 않고 "더는 공유되지 않음"으로 표시한다.
  연결 정보(하위 장치 ID·카메라 ID·능력·조작 가능)는 Camera.custom_options 의 JSON 에만
  적고, 호스트·API 키는 카메라 행에 두지 않는다 — 키는 이 장치의 옵션에만 있다.
- 하위의 설치 ID 를 장치에 적어 두고, 자기 자신이거나 다른 장치와 겹치면 알린다.
- 수집 Input 의 원격 측정 목록을 명세 한 번으로 채운다.

명세가 없는 옛 서버(404)는 `/api/outputs` 로 같은 목록을 만든다. 그 경우 채널이
받는 명령 종류는 **이 서버의** 드라이버 정의로 추정하고, 조작 가능 여부는 모른다
(조작할 때 403 으로 드러난다).

이 파일이 custom_functions/ 밖에 있는 이유는 device_blueprint.py 머리말과 같다
(스캐너가 헬퍼 모듈을 장치 모듈로 읽으려다 실패 로그를 남긴다).

**웹 요청 안에서만 부른다.** Output 생성(`output_add`)이 Flask 컨텍스트를 쓴다.
그래서 동기는 장치를 저장할 때만 일어난다 — 하위가 바뀌면 장치를 다시 저장해야 한다.

@phase active
@stability experimental
@dependency RemoteAoTClient, device_blueprint, device_manifest
"""
import json
import logging

logger = logging.getLogger(__name__)

#: 명령 종류 → 그 채널을 대리할 이 서버의 드라이버. 앞에 있는 종류가 우선한다.
#: position·value·volume 을 대리할 원격 드라이버는 아직 없다 — 그런 채널은 건너뛴다.
KIND_DRIVERS = (
    ('on_off', 'remote_output'),
    ('pwm', 'remote_output_pwm'),
)
REMOTE_OUTPUT_DRIVERS = tuple(d for _, d in KIND_DRIVERS)

#: 한 번 저장에 새로 만드는 Output 상한. 출력 생성은 데몬 등록까지 하는 무거운
#: 일이라 하위 채널 100개를 한 요청에서 만들면 저장이 수십 초 걸린다. 나머지는
#: 다시 저장하면 이어서 만든다. 하위에 줄 계정을 그룹으로 좁히면 애초에 줄어든다.
MAX_NEW_OUTPUTS_PER_SAVE = 20

#: 장치 custom_options 에 적는 값(폼에 없는 키 — 저장마다 이 모듈이 다시 채운다).
OPT_INSTANCE_ID = 'remote_instance_id'
OPT_INSTANCE_NAME = 'remote_instance_name'
OPT_MISSING = 'remote_missing_channels'

#: 원격 카메라 행의 custom_options JSON 키(카메라 행에는 호스트·API 키를 적지 않는다).
CAM_DEVICE = 'remote_device_id'      # 이 서버의 Remote AoT 장치(CustomController) unique_id
CAM_ID = 'remote_camera_id'          # 하위의 카메라 unique_id
CAM_INSTANCE = 'remote_instance_id'  # 하위의 설치 ID
CAM_CAPS = 'caps'
CAM_CONTROL = 'control'
CAM_STATE = 'remote_state'           # 'ok' | 'missing'(하위가 더는 공유하지 않음)
CAM_LIMITS = 'remote_limits'
CAM_LIBRARY = 'remote_aot'

#: 한 번 저장에 새로 만드는 원격 카메라 상한.
MAX_NEW_CAMERAS_PER_SAVE = 20

#: 상위로 알릴 원격 측정 출처 종류(remote_aot_client.MEASURE_TYPES 와 같은 어휘).
_MEASURE_TYPES = ('input', 'function', 'output', 'pid')


def link_value(output_id, channel_id):
    """원격 Output 채널 옵션 `remote_output` 의 값 형식("출력ID,채널ID")."""
    return '{o},{c}'.format(o=output_id, c=channel_id)


def driver_for_kinds(kinds):
    kinds = [str(k) for k in (kinds or [])]
    for kind, driver in KIND_DRIVERS:
        if kind in kinds:
            return driver
    return None


# --------------------------------------------------------------------- #
# 하위 서버의 채널 목록 (명세 / 옛 서버 폴백)
# --------------------------------------------------------------------- #

def channels_from_manifest(manifest):
    """명세 → [{output_id, output_name, output_type, channel_id, channel,
    channel_name, n_channels, kinds, operable}]."""
    result = []
    for out in (manifest or {}).get('outputs') or []:
        if not isinstance(out, dict) or not out.get('id'):
            continue
        chans = [c for c in out.get('channels') or [] if isinstance(c, dict) and c.get('id')]
        for ch in chans:
            result.append({
                'output_id': out['id'],
                'output_name': out.get('name') or '',
                'output_type': out.get('type') or '',
                'channel_id': ch['id'],
                'channel': ch.get('channel'),
                'channel_name': ch.get('name') or '',
                'n_channels': len(chans),
                'kinds': list(ch.get('kinds') or []),
                'operable': bool(ch.get('operable', True)),
            })
    return result


def channels_from_outputs(payload, output_info):
    """옛 서버의 `/api/outputs` 응답 → channels_from_manifest() 와 같은 모양.

    종류는 이 서버의 드라이버 정의로 추정한다(같은 이름의 드라이버면 같은 정의라고
    본다). 조작 가능 여부는 알 수 없어 True 로 둔다.
    """
    payload = payload or {}
    devices = {d.get('unique_id'): d for d in payload.get('output devices') or []
               if isinstance(d, dict) and d.get('unique_id')}
    by_output = {}
    for ch in payload.get('output channels') or []:
        if isinstance(ch, dict) and ch.get('output_id') in devices and ch.get('unique_id'):
            by_output.setdefault(ch['output_id'], []).append(ch)

    result = []
    for out_id, chans in by_output.items():
        dev = devices[out_id]
        info = (output_info or {}).get(dev.get('output_type')) or {}
        spec_by_ch = info.get('channels_dict') or {}
        for ch in sorted(chans, key=lambda c: (c.get('channel') is None, c.get('channel'))):
            spec = spec_by_ch.get(ch.get('channel')) or spec_by_ch.get(str(ch.get('channel'))) or {}
            kinds = spec.get('types') or info.get('output_types') or []
            result.append({
                'output_id': out_id,
                'output_name': dev.get('name') or '',
                'output_type': dev.get('output_type') or '',
                'channel_id': ch['unique_id'],
                'channel': ch.get('channel'),
                'channel_name': ch.get('name') or '',
                'n_channels': len(chans),
                'kinds': [str(k) for k in kinds],
                'operable': True,
            })
    return result


def measurement_choices_from_manifest(manifest):
    """명세의 측정 → 수집 Input 드롭다운 [(value, label)] (discover_measurements 와 같은 형식)."""
    choices = []
    for m in (manifest or {}).get('measurements') or []:
        if not isinstance(m, dict) or not m.get('id') or not m.get('device_id'):
            continue
        kind = m.get('device_type')
        if kind not in _MEASURE_TYPES:
            continue
        label = '{owner}: {meas} ({unit})'.format(
            owner=m.get('device_name') or kind,
            meas=m.get('measurement') or '?',
            unit=m.get('unit') or '?')
        if m.get('channel') is not None:
            label += ' CH{ch}'.format(ch=m['channel'])
        if m.get('name'):
            label += ' [{n}]'.format(n=m['name'])
        choices.append(('{d},{m},{t}'.format(d=m['device_id'], m=m['id'], t=kind), label))
    choices.sort(key=lambda pair: pair[1])
    return choices


# --------------------------------------------------------------------- #
# 계획 (DB 없이 계산 — 시험 대상)
# --------------------------------------------------------------------- #

def plan_outputs(remote_channels, existing_links):
    """무엇을 만들고 무엇이 사라졌는지 가른다.

    :param remote_channels: channels_from_manifest()/channels_from_outputs() 결과
    :param existing_links: 이 장치가 이미 가진 원격 Output 의 link_value 집합
    :return: dict(create=[채널], missing=[link], skipped={'not_operable','unsupported','proxy'})
    """
    existing_links = set(existing_links or ())
    create, seen = [], set()
    skipped = {'not_operable': 0, 'unsupported': 0, 'proxy': 0}
    for ch in remote_channels:
        link = link_value(ch['output_id'], ch['channel_id'])
        seen.add(link)
        if link in existing_links:
            continue
        # 하위가 다시 다른 서버를 대리하는 출력. 그대로 대리하면 A→B→A 같은 서버 간
        # 순환에서 명령이 돌고 돈다. 순환 판정(`via`, D6)이 생기기 전까지는 건너뛴다.
        if str(ch.get('output_type') or '').startswith('remote_output'):
            skipped['proxy'] += 1
            continue
        if not ch.get('operable'):
            skipped['not_operable'] += 1
            continue
        driver = driver_for_kinds(ch.get('kinds'))
        if driver is None:
            skipped['unsupported'] += 1
            continue
        create.append(dict(ch, driver=driver, link=link))
    missing = sorted(existing_links - seen)
    return {'create': create, 'missing': missing, 'skipped': skipped}


def cameras_from_manifest(manifest):
    """명세의 `cameras` 항목 목록. 키가 없으면(카메라 공유를 모르는 옛 하위) None — "모름"이지
    "하나도 없음"이 아니다(None 이면 기존 카메라를 사라진 것으로 표시하지 않는다)."""
    if not isinstance(manifest, dict) or 'cameras' not in manifest:
        return None
    out = []
    for item in manifest.get('cameras') or []:
        if isinstance(item, dict) and item.get('id'):
            out.append(item)
    return out


def plan_cameras(manifest_cameras, existing_links):
    """원격 카메라 행을 무엇을 만들고(create)·갱신하고(update)·사라진 것으로 표시할지(missing) 가른다.

    :param manifest_cameras: cameras_from_manifest() 결과(None 이면 모두 건드리지 않음)
    :param existing_links: 이 장치가 이미 가진 원격 카메라 ID 집합
    :return: dict(create=[item], update=[item], missing=[camera id], skipped={'proxy','not_viewable'})
    """
    existing = set(existing_links or ())
    skipped = {'proxy': 0, 'not_viewable': 0}
    if manifest_cameras is None:
        return {'create': [], 'update': [], 'missing': [], 'skipped': skipped}
    create, update, seen = [], [], set()
    for item in manifest_cameras:
        cid = str(item['id'])
        # 하위가 다시 다른 서버를 대리하는 카메라: A→B→A 순환을 막으려 건너뛴다(출력과 같은 규칙).
        if str(item.get('type') or '') == CAM_LIBRARY or str(item.get('library') or '') == CAM_LIBRARY:
            skipped['proxy'] += 1
            continue
        if item.get('view') is not True:
            skipped['not_viewable'] += 1
            continue
        seen.add(cid)
        (update if cid in existing else create).append(item)
    return {'create': create, 'update': update,
            'missing': sorted(existing - seen), 'skipped': skipped}


def camera_options(item, parent_id, instance_id):
    """새·갱신 원격 카메라의 custom_options dict. 호스트·키·URL 은 넣지 않는다."""
    return {
        CAM_DEVICE: parent_id,
        CAM_ID: str(item['id']),
        CAM_INSTANCE: instance_id or '',
        CAM_CAPS: [str(c) for c in (item.get('caps') or [])],
        CAM_CONTROL: bool(item.get('control')),
        CAM_LIMITS: item.get('limits') if isinstance(item.get('limits'), dict) else {},
        CAM_STATE: 'ok',
    }


def child_base_name(ch):
    """새 원격 Output 의 이름(호스트 괄호 전). 채널이 여럿인 출력만 채널을 붙인다."""
    name = (ch.get('output_name') or '').strip() or 'Remote output'
    if (ch.get('n_channels') or 1) > 1:
        name += ' CH{n}'.format(n=ch.get('channel'))
        if ch.get('channel_name'):
            name += ' ' + str(ch['channel_name']).strip()
    return name


def instance_warnings(remote_id, own_id, other_ids):
    """설치 ID 로 알 수 있는 문제. (자기 자신인가, 경고 목록)."""
    if not remote_id:
        return False, []
    if own_id and remote_id == own_id:
        return True, ["Remote AoT: that server is this server (same installation ID). "
                      "No outputs were created."]
    if remote_id in set(other_ids or ()):
        return False, ["Remote AoT: another Remote AoT device already points at a server "
                       "with the same installation ID — the same server added twice, or a "
                       "copy of its database. Two devices would command the same outputs."]
    return False, []


# --------------------------------------------------------------------- #
# DB 반영 (웹 요청 안에서만)
# --------------------------------------------------------------------- #

def _json(text):
    try:
        val = json.loads(text) if text else {}
        return val if isinstance(val, dict) else {}
    except Exception:
        return {}


def existing_links(parent_id):
    """이 장치 소유 원격 Output 들의 {link_value: output unique_id}."""
    from aot.databases.models import Output, OutputChannel

    links = {}
    for out in Output.query.filter(
            Output.parent_device_id == parent_id,
            Output.output_type.in_(REMOTE_OUTPUT_DRIVERS)).all():
        for ch in OutputChannel.query.filter_by(output_id=out.unique_id).all():
            link = _json(ch.custom_options).get('remote_output')
            if link and ',' in link:
                links[link] = out.unique_id
    return links


def _other_instance_ids(parent_id, device_module):
    from aot.databases.models import CustomController

    ids = []
    for row in CustomController.query.filter(
            CustomController.device == device_module,
            CustomController.unique_id != parent_id).all():
        rid = _json(row.custom_options).get(OPT_INSTANCE_ID)
        if rid:
            ids.append(rid)
    return ids


def _own_instance_id():
    from aot.databases.models import Misc

    misc = Misc.query.first()
    return getattr(misc, 'instance_id', None) if misc else None


def _create_owned_output(parent_device, options, ch, host, inherit_keys, error):
    from aot.aot_flask.utils.utils_output import manipulate_output
    from aot.databases.models import Output
    from aot.utils.device_blueprint import _create_output_member

    base = child_base_name(ch)
    spec = {
        'device': ch['driver'],
        'name': '{b} ({h})'.format(b=base, h=host) if host else base,
        'inherit_options': inherit_keys,
        'channels': [{'remote_output': ch['link']}],
    }
    # 이름 템플릿의 {device_name} 치환을 타지 않게 중괄호를 막는다(원격 이름에 { 가 있을 수 있다).
    spec['name'] = spec['name'].replace('{', '{{').replace('}', '}}')
    new_id = _create_output_member(spec, parent_device, options, error)
    if not new_id:
        return None
    row = Output.query.filter_by(unique_id=new_id).first()
    if row is not None:
        row.size_y = 2
        row.save()
    # output_add() 는 채널 옵션(remote_output)이 들어가기 전에 데몬에 등록했다 —
    # 데몬이 다시 읽어야 어느 원격 채널인지 안다(utils_matter._finish_outputs 와 같은 이유).
    for msg in manipulate_output('Modify', new_id).get('error') or []:
        error.append(str(msg))
    return new_id


def link_of(camera):
    """원격 카메라 행의 연결 정보 dict. 원격 카메라가 아니면 {}."""
    if getattr(camera, 'library', None) != CAM_LIBRARY:
        return {}
    return _json(getattr(camera, 'custom_options', ''))


def existing_camera_links(parent_id):
    """이 장치 소유 원격 카메라의 {하위 카메라 ID: Camera 행}."""
    from aot.databases.models import Camera

    links = {}
    for cam in Camera.query.filter(Camera.library == CAM_LIBRARY).all():
        opts = _json(cam.custom_options)
        if opts.get(CAM_DEVICE) == parent_id and opts.get(CAM_ID):
            links[opts[CAM_ID]] = cam
    return links


def client_for_camera(camera):
    """원격 카메라 행 → (RemoteAoTClient, 하위 카메라 ID). 장치가 없거나 접속정보가 비면 (None, None).

    호스트·API 키는 연결된 Remote AoT 장치의 옵션에서만 읽는다(카메라 행에는 없다).
    """
    from aot.databases.models import CustomController
    from aot.utils.database import db_retrieve_table_daemon
    from aot.utils.remote_aot_client import RemoteAoTClient

    link = link_of(camera)
    if not link.get(CAM_DEVICE) or not link.get(CAM_ID):
        return None, None
    device = db_retrieve_table_daemon(CustomController, unique_id=link[CAM_DEVICE])
    if device is None or isinstance(device, list):
        return None, None
    client = RemoteAoTClient.from_options(_json(device.custom_options), logger_=logger)
    if not client.configured:
        return None, None
    return client, link[CAM_ID]


def _unique_camera_name(base):
    from aot.databases.models import Camera

    name, n = base, 2
    while Camera.query.filter_by(name=name).first() is not None:
        name = '{b} {n}'.format(b=base, n=n)
        n += 1
    return name


def _create_owned_camera(parent_device, item, host, instance_id):
    """원격 카메라 행 하나. 하드웨어 필드는 비워 두고 데몬의 촬영·녹화 흐름에 걸리지 않게 한다
    (timelapse·record 플래그를 하위에서 복사하지 않는다 — 부모 데몬이 없는 카메라를 찍으려 든다)."""
    import uuid

    from aot.aot_flask.extensions import db
    from aot.databases.models import Camera
    from aot.utils.camera_retention import DEFAULTS

    base = (str(item.get('name') or '').strip() or 'Remote camera')
    if host:
        base = '{b} ({h})'.format(b=base, h=host)
    max_pos = db.session.query(db.func.max(Camera.position_y)).scalar()
    cam = Camera(
        unique_id=str(uuid.uuid4()),
        name=_unique_camera_name(base),
        camera_type=CAM_LIBRARY,
        library=CAM_LIBRARY,
        device='',
        is_activated=True,
        position_y=(max_pos or 0) + 1,
        capture_mode='snapshot',
        output_duration=0,
        capture_settings={'retention': dict(DEFAULTS)},
        custom_options=json.dumps(camera_options(item, parent_device.unique_id, instance_id)))
    db.session.add(cam)
    db.session.commit()
    return cam.unique_id


def _refresh_camera_row(cam, item, parent_id, instance_id):
    from aot.aot_flask.extensions import db

    cam.custom_options = json.dumps(camera_options(item, parent_id, instance_id))
    db.session.add(cam)


def _mark_camera_missing(cam):
    from aot.aot_flask.extensions import db

    opts = _json(cam.custom_options)
    opts[CAM_STATE] = 'missing'
    opts[CAM_CONTROL] = False
    cam.custom_options = json.dumps(opts)
    db.session.add(cam)


def sync_cameras(parent_device, manifest, host, instance_id, is_self=False):
    """명세의 공유 카메라로 원격 카메라 행을 만들고 갱신한다. 알림 문자열 목록을 돌려준다."""
    from aot.aot_flask.extensions import db

    notes = []
    items = cameras_from_manifest(manifest)
    if items is None or is_self:
        return notes
    links = existing_camera_links(parent_device.unique_id)
    plan = plan_cameras(items, links.keys())
    by_id = {str(i['id']): i for i in items}

    for cid in plan['missing']:
        _mark_camera_missing(links[cid])
    for item in plan['update']:
        _refresh_camera_row(links[str(item['id'])], item, parent_device.unique_id, instance_id)
    made = 0
    for item in plan['create'][:MAX_NEW_CAMERAS_PER_SAVE]:
        _create_owned_camera(parent_device, item, host, instance_id)
        made += 1
    db.session.commit()

    if made:
        notes.append("Remote AoT: created {n} camera(s) shared by {h}.".format(n=made, h=host))
    rest = len(plan['create']) - made
    if rest > 0:
        notes.append("Remote AoT: {n} more shared camera(s) will be added the next time this "
                     "device is saved (at most {m} per save).".format(
                         n=rest, m=MAX_NEW_CAMERAS_PER_SAVE))
    if plan['missing']:
        notes.append("Remote AoT: {n} camera(s) are no longer shared by {h}. They were kept and "
                     "marked as no longer shared.".format(n=len(plan['missing']), h=host))
    if plan['skipped']['proxy']:
        notes.append("Remote AoT: {n} camera(s) were skipped because they come from yet another "
                     "server.".format(n=plan['skipped']['proxy']))
    del by_id
    return notes


def sync_device(parent_device, options, client, inherit_keys, device_module):
    """명세를 읽어 원격 Output 을 만들고 알림 문자열 목록과 장치에 적을 값을 돌려준다.

    :return: (notes, stored, manifest) — stored 는 장치 custom_options 에 덧붙일 dict.
             원격에 닿지 못하면 stored 는 None(호출자가 이전 값을 유지한다).
             manifest 는 읽은 명세(옛 서버·실패면 None) — 측정 목록에 다시 쓴다.
    """
    from aot.utils.outputs import parse_output_information
    from aot.utils.remote_aot_client import DISCOVERY_READ_TIMEOUT_S, RemoteAoTError

    notes = []
    manifest = None
    try:
        manifest = client.device_manifest(read_timeout=DISCOVERY_READ_TIMEOUT_S)
        if manifest is None:
            remote = channels_from_outputs(
                client.outputs(read_timeout=DISCOVERY_READ_TIMEOUT_S),
                parse_output_information())
            notes.append("Remote AoT: {h} is an older AoT without a device manifest — "
                         "outputs were read from its output list.".format(h=client.host))
        else:
            remote = channels_from_manifest(manifest)
    except RemoteAoTError as err:
        return ["Remote AoT: saved, but could not read the outputs of {h} ({e})".format(
            h=client.host, e=err)], None, None

    instance = (manifest or {}).get('instance') or {}
    remote_id = instance.get('id')
    stored = {OPT_INSTANCE_ID: remote_id or '', OPT_INSTANCE_NAME: instance.get('name') or ''}

    is_self, warns = instance_warnings(
        remote_id, _own_instance_id(),
        _other_instance_ids(parent_device.unique_id, device_module))
    notes.extend(warns)

    links = existing_links(parent_device.unique_id)
    plan = plan_outputs(remote, links.keys())
    stored[OPT_MISSING] = plan['missing']

    if plan['missing']:
        notes.append("Remote AoT: {n} output channel(s) no longer exist on {h}. Their Outputs "
                     "were kept (they may be referenced elsewhere) and report an unknown "
                     "state; delete them yourself if they are no longer needed.".format(
                         n=len(plan['missing']), h=client.host))

    try:
        notes.extend(sync_cameras(parent_device, manifest, client.host, remote_id, is_self))
    except Exception:   # 카메라 동기 실패가 출력 동기·저장을 막지 않는다
        logger.exception("remote_aot_device: syncing shared cameras failed")
        notes.append("Remote AoT: saved, but creating the shared cameras failed.")

    if is_self:
        return notes, stored, manifest

    todo = plan['create'][:MAX_NEW_OUTPUTS_PER_SAVE]
    error, made = [], 0
    for ch in todo:
        if _create_owned_output(parent_device, options, ch, client.host, inherit_keys, error):
            made += 1
    if made:
        notes.append("Remote AoT: created {n} Output(s) for the output channels of {h}.".format(
            n=made, h=client.host))
    rest = len(plan['create']) - len(todo)
    if rest > 0:
        notes.append("Remote AoT: {n} more output channel(s) will be added the next time this "
                     "device is saved (at most {m} per save). To attach fewer, give the API "
                     "key's user a group that covers only the outputs you need.".format(
                         n=rest, m=MAX_NEW_OUTPUTS_PER_SAVE))
    sk = plan['skipped']
    if sk['not_operable']:
        notes.append("Remote AoT: {n} channel(s) were skipped because this API key may not "
                     "operate them.".format(n=sk['not_operable']))
    if sk['unsupported']:
        notes.append("Remote AoT: {n} channel(s) were skipped — only on/off and PWM channels "
                     "can be controlled remotely.".format(n=sk['unsupported']))
    if sk['proxy']:
        notes.append("Remote AoT: {n} channel(s) were skipped because they control yet another "
                     "server.".format(n=sk['proxy']))
    for msg in error:
        notes.append("Remote AoT: {m}".format(m=msg))
    return notes, stored, manifest
