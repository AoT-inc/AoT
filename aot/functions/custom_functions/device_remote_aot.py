# coding=utf-8
"""AoT 복합장치: 원격 AoT 서버.

다른 AoT 인스턴스 하나를 장치 한 대로 다룬다. 접속정보(호스트·API 키·프로토콜)
를 여기 한 번만 넣으면 수집용 Input(`REMOTE_AOT`)이 함께 생기고, 저장할 때마다
그 값을 하위로 다시 전파한다.

**출력은 하위 서버의 장치 명세로 만든다(장치화 계획 D4).** 저장할 때 하위의
`GET /api/device/manifest` 를 읽어 on/off 채널마다 `remote_output`, PWM 채널마다
`remote_output_pwm` 을 이 장치 소유로 하나씩 만든다. 하위에서 사라진 채널의 Output 은
지우지 않는다. 실제 동기는 `aot/utils/remote_aot_device.py` 가 한다.

예전에는 청사진이 채널을 고르지 않은 제어 Output 을 하나 만들었다. 그 Output 은 이미
만들어진 장치에 그대로 남고(채널을 골라 두었으면 그대로 동작), 새 장치에는 만들지 않는다.

**이 모듈이 없으면 같은 접속정보를 두 번 이상 입력해야 한다.** 원격 수집과
원격 제어는 서로 다른 드라이버이고 각자 host/api_key 옵션을 갖고 있어서,
서버 한 대를 붙일 때마다 같은 키를 여러 화면에 복사해 넣게 된다. 키가 바뀌면
바뀐 곳을 사람이 기억해서 전부 고쳐야 한다.

@phase active
@stability experimental
@dependency device_blueprint, RemoteAoTClient
"""
import logging
import re

from flask_babel import lazy_gettext

logger = logging.getLogger(__name__)

#: 하위 Input/Output 에 그대로 복사되는 접속정보 키. 세 드라이버
#: (`remote_aot_input`, `remote_output_on_off`, `remote_output_pwm`)와
#: `RemoteAoTClient.from_options()` 가 같은 이름을 쓰기로 한 계약이다 —
#: 한쪽만 바꾸면 전파가 조용히 끊긴다(inherit_options 는 이름이 같은 키만
#: 복사한다).
_CONNECTION_KEYS = ['host', 'api_key', 'scheme', 'verify_tls', 'request_timeout']

#: 원격 Output 에만 더 넘기는 키. 수집 Input 에는 같은 이름의 옵션이 없어 넣지 않는다.
#: 조회 주기는 끊겼을 때 하위가 끄는 기한(주기의 3배)도 정한다 — 30초면 약 90초.
#: 출력 드라이버 자체 기본값(120초)은 직접 만든 원격 출력용이라 그대로 둔다(D5 결정).
_OUTPUT_KEYS = _CONNECTION_KEYS + ['state_query_period']

#: 이 장치가 만드는 원격 Output 의 상태 조회 주기 기본값(초). 하위가 조건부
#: 응답(304)을 주므로 바뀐 것이 없는 조회는 본문 없이 끝난다(장치화 계획 D5).
DEFAULT_STATE_QUERY_PERIOD_S = 30

FUNCTION_INFORMATION = {
    'function_name_unique': 'device_remote_aot',
    # "장치: " 접두어를 여기 넣지 않는 이유는 device_modbus_plc_generic.py 의
    # 동일 주석 참조 — 접두어는 routes_device.py 의 choices_devices 에서만 붙인다.
    'function_name': lazy_gettext('Remote AoT Server'),
    'function_name_short': lazy_gettext('Remote AoT'),

    'is_device': True,
    'device_category': 'controller',

    # 장치 자신은 측정 채널을 갖지 않는다(측정은 하위 Input 이 한다) —
    # device_modbus_plc_generic.py 와 같은 이유로 끈다.
    'options_disabled': [
        'measurements_select',
        'measurements_configure',
    ],

    'message': lazy_gettext(
        'Another AoT server as a single manageable unit. Enter the connection details '
        'once here and they are copied to the collection Input created alongside this '
        'device. Each time you save, one Output is created for every on/off or PWM output '
        'channel that server lets this key operate (outputs that disappeared there are kept '
        'and shown as unknown). The Input\'s Remote Measurement dropdowns are filled with '
        'the channels found on that server — set the number of measurements on the Input '
        'and pick one for each. '
        'SECURITY: an AoT API key carries the permissions of the user it belongs to. To '
        'collect data only, use a "Read only" key; to also control outputs, use a '
        '"Device connection" key, never a full key.'),

    'options_enabled': ['custom_options'],

    'custom_options': [
        {
            'id': 'host',
            'type': 'text',
            'default_value': '',
            'required': True,
            'name': lazy_gettext('Remote AoT Host'),
            'phrase': lazy_gettext('The host or IP address of the remote AoT (a port may be included, e.g. 192.168.0.9:8084)')
        },
        {
            'id': 'api_key',
            'type': 'text',
            'default_value': '',
            'required': True,
            'name': lazy_gettext('Remote AoT API Key'),
            'phrase': lazy_gettext('The API key of the remote AoT, exactly as shown on that server')
        },
        {
            'id': 'scheme',
            'type': 'select',
            'default_value': 'https',
            'options_select': [
                ('https', 'HTTPS'),
                ('http', 'HTTP')
            ],
            'name': lazy_gettext('Protocol'),
            'phrase': lazy_gettext('Use HTTPS unless the remote AoT is only reachable over plain HTTP on a trusted network')
        },
        {
            'id': 'verify_tls',
            'type': 'bool',
            'default_value': True,
            'name': lazy_gettext('Verify TLS Certificate'),
            'phrase': lazy_gettext('Verify the remote server certificate. Turn this off only for a self-signed certificate on a trusted network — while off, the API key can be read by a man in the middle')
        },
        {
            'id': 'request_timeout',
            'type': 'integer',
            'default_value': 30,
            'name': lazy_gettext('Request Timeout (Seconds)'),
            'phrase': lazy_gettext('HTTP read timeout for requests to the remote server')
        },
        {
            'id': 'values_period',
            'type': 'integer',
            'default_value': 30,
            'name': lazy_gettext('Value Poll Period (Seconds)'),
            'phrase': lazy_gettext('How often this device reads its values from the remote server. Used only by devices that keep their own values (not by the collection Input)')
        },
        {
            'id': 'state_query_period',
            'type': 'integer',
            'default_value': DEFAULT_STATE_QUERY_PERIOD_S,
            'name': lazy_gettext('State Query Period (Seconds)'),
            'phrase': lazy_gettext('How often the Outputs of this device read their state from the remote server. If the connection is lost, an output turned on from here is turned off by the remote server after about three periods (unless the output is set to keep its state)')
        }
    ],

    # 채널 스펙('channels')은 생략한다. 원격이 몇 개의 측정을 갖고 있는지는
    # 접속하기 전에 알 수 없고, 장치를 만드는 시점에는 접속정보가 아직 드라이버
    # 기본값(빈 문자열)이기 때문이다(device_blueprint.py 상단 docstring).
    # Input 은 measurements_variable_amount 라 빈 채널 하나가 자동 생성되고,
    # 실제 채널 수는 사용자가 Input 페이지에서 정한다.
    'device_blueprint': {
        'inputs': [
            {
                'device': 'REMOTE_AOT',
                'name': '{device_name} 수집',
                'inherit_options': _CONNECTION_KEYS,
            },
        ],
        # 출력은 만들지 않는다 — 하위 명세로 채널마다 만든다(모듈 docstring).
        'outputs': [],
    },
}

#: 접속정보 재전파용 청사진. 생성용(`device_blueprint`)과 따로 두는 이유: 출력은
#: 청사진으로 만들지 않지만, 명세로 만든 원격 Output 과 옛 장치의 제어 Output 에도
#: 키·호스트가 바뀌면 전파돼야 한다.
_SYNC_BLUEPRINT = {
    'inputs': FUNCTION_INFORMATION['device_blueprint']['inputs'],
    'outputs': [
        {'device': 'remote_output', 'inherit_options': _OUTPUT_KEYS},
        {'device': 'remote_output_pwm', 'inherit_options': _OUTPUT_KEYS},
    ],
}


#: 하위 항목 이름의 기본형. 접속정보가 채워지면 뒤에 " (host)" 가 붙는다.
#: 청사진의 name 템플릿과 같은 문자열이어야 한다(위 device_blueprint 참조).
_INPUT_NAME_BASE = '{device_name} 수집'
_OUTPUT_NAME_BASE = '{device_name} 제어'

#: 이름 규칙: **앞부분은 사용자 것, 괄호 안 호스트는 우리 것.**
#:
#: "사용자가 고쳤는지" 를 이름 전체로 판정하려 했더니 장치 이름을 바꾸는 저장에서
#: 곧바로 깨졌다 — 그 한 번의 저장에서 장치는 새 이름이 되는데 하위 Input 은 아직
#: 옛 이름을 갖고 있어, 어느 쪽과 비교해도 "사용자가 고친 것" 으로 보였다.
#: 그래서 이름 전체를 관리하지 않고 **끝의 괄호 부분만** 관리한다. 사용자가 지은
#: 이름은 그대로 두고 출처만 덧붙이므로 무엇을 덮어쓸 걱정이 없다.
#:
#: 괄호를 떼어낼 때는 호스트처럼 생긴 것만 뗀다(영숫자·점·하이픈·콜론·대괄호).
#: "센서 (외부)" 처럼 사람이 쓴 괄호는 남는다 — 지우는 것보다 덧붙이는 쪽이 안전하다.
_HOSTLIKE_SUFFIX = re.compile(r'\s*\(([A-Za-z0-9._\-:\[\]]+)\)\s*$')


def _strip_host_suffix(name):
    return _HOSTLIKE_SUFFIX.sub('', name or '').strip()


def _auto_child_name(base_template, device_name, host, current_name=None):
    base = _strip_host_suffix(current_name) if current_name else ''
    if not base:
        base = base_template.format(device_name=device_name or 'Remote AoT')
    return '{b} ({h})'.format(b=base, h=host) if host else base


def execute_at_creation(error, new_func, dict_functions=None):
    """New devices keep their own values (values_mode=owned): no collection Input.
    Devices created before keep ``children`` (no key) and are untouched."""
    import json

    from aot.utils.remote_aot_values import MODE_OWNED, VALUES_MODE_KEY, load_options
    opts = load_options(new_func.custom_options)
    opts[VALUES_MODE_KEY] = MODE_OWNED
    new_func.custom_options = json.dumps(opts)
    return error, new_func


FUNCTION_INFORMATION['execute_at_creation'] = execute_at_creation


def _refresh_child_input_choices(parent_device, options, choices=None):
    """하위 REMOTE_AOT Input 의 원격 측정 목록을 미리 채워 둔다.

    이 단계가 없으면 사용자는 장치에 접속정보를 넣어 저장한 뒤, 다시 Input
    페이지로 가서 한 번 더 저장해야 드롭다운이 채워진다(디스커버리가 Input 의
    execute_at_modification 에서만 돌기 때문). 접속정보를 한 번만 넣게 하려고
    만든 장치에서 그 왕복이 남으면 의미가 없다.

    조회 실패는 저장을 막지 않는다 — 원격이 잠깐 닿지 않아도 접속정보 저장
    자체는 성립해야 하고, Input 쪽에서 다시 시도할 수 있다.

    :return: 사용자에게 보여줄 알림 문자열, 또는 None
    """
    import json

    from aot.databases.models import Input, InputChannel
    from aot.utils.remote_aot_client import (
        RemoteAoTClient, RemoteAoTError, discover_measurements)

    client = RemoteAoTClient.from_options(options, logger_=logger)
    if not client.configured:
        return None

    children = Input.query.filter_by(
        parent_device_id=parent_device.unique_id, device='REMOTE_AOT').all()
    if not children:
        return None

    try:
        if choices is None:
            choices = discover_measurements(client)
    except RemoteAoTError as err:
        return "Remote AoT: saved, but could not read the measurement list from {host} ({err})".format(
            host=client.host, err=err)

    if not choices:
        return ("Remote AoT: connected to {host} but it reported no measurements. "
                "If that server does have Inputs, the API key's user may lack "
                "'View Settings'.".format(host=client.host))

    for child in children:
        for channel in InputChannel.query.filter_by(input_id=child.unique_id).all():
            try:
                opts = json.loads(channel.custom_options) if channel.custom_options else {}
                if not isinstance(opts, dict):
                    opts = {}
            except Exception:
                opts = {}
            opts['remote_measurement_choices'] = choices
            channel.custom_options = json.dumps(opts)
            channel.save()

    return "Remote AoT: {n} measurement(s) available on {host}.".format(
        n=len(choices), host=client.host)


def _rename_children(parent_device, options):
    """수집 Input·제어 Output 이름에 원격 호스트를 드러낸다.

    이름만 보고는 어느 서버를 가리키는지 알 수 없었다. 원격 서버를 여러 대
    붙이면 "Remote AoT 수집"·"Remote AoT 제어" 가 여러 개 생기고, 그래프·리포트
    ·출력 목록에서 서로 구별되지 않는다. 특히 제어 Output 은 잘못 고르면 남의
    농장 밸브를 여닫는 것이라 출처가 이름에 보이는 편이 안전하다.

    사용자가 지은 이름은 유지하고 **끝의 "(호스트)" 만** 우리가 관리한다
    (`_HOSTLIKE_SUFFIX` 주석 참조). 그래서 "온실 A 외부기상" 은
    "온실 A 외부기상 (10.0.0.5:9000)" 이 되고, 호스트를 바꾸면 괄호 안만 바뀐다.

    호스트만 넣고 API 키는 넣지 않는다 — 이름은 목록·그래프·로그에 그대로
    노출되는 문자열이다.

    청사진이 만든 항목만 대상으로 한다(`sync_inherited_options` 와 같은 범위) —
    사용자가 나중에 손수 연결한 Input/Output 은 이 장치 소유가 아니므로 이름을
    건드리지 않는다.

    :return: 바꾼 이름 목록
    """
    from aot.databases.models import Input, Output

    host = (options.get('host') or '').strip()
    if not host:
        return []

    # (모델, 드라이버컬럼, 드라이버값, 이름템플릿)
    # Input 은 `device`, Output 은 `output_type` 으로 드라이버를 갖는다 — 컬럼
    # 이름이 다르다(device_blueprint.sync_inherited_options 의 동일 주석 참조).
    targets = (
        (Input, 'device', 'REMOTE_AOT', _INPUT_NAME_BASE),
        (Output, 'output_type', 'remote_output', _OUTPUT_NAME_BASE),
        (Output, 'output_type', 'remote_output_pwm', _OUTPUT_NAME_BASE),
    )

    renamed = []
    for model, column, driver, template in targets:
        rows = model.query.filter_by(**{
            'parent_device_id': parent_device.unique_id, column: driver}).all()
        for child in rows:
            current = (child.name or '').strip()
            new_name = _auto_child_name(
                template, parent_device.name, host, current_name=current)
            if current == new_name:
                continue
            child.name = new_name
            child.save()
            renamed.append(new_name)
    return renamed


def _keep_stored(presave, postsave):
    """원격에 닿지 못한 저장에서 지난번에 적어 둔 하위 ID·사라진 채널을 잃지 않게 한다
    (폼에 없는 키라 저장마다 새 dict 에서 빠진다)."""
    from aot.utils import remote_aot_device as rad
    # values_mode / value_map are not form fields either: a save must not drop them.
    for key in (rad.OPT_INSTANCE_ID, rad.OPT_INSTANCE_NAME, rad.OPT_MISSING,
                'values_mode', 'value_map'):
        if key in (presave or {}) and key not in postsave:
            postsave[key] = presave[key]


def _sync_remote_outputs(messages, parent_device, presave, postsave):
    """하위 명세로 원격 Output 을 만들고, 명세에서 얻은 측정 목록을 돌려준다(없으면 None)."""
    from aot.utils import remote_aot_device as rad
    from aot.utils.remote_aot_client import RemoteAoTClient

    client = RemoteAoTClient.from_options(postsave, logger_=logger)
    if not client.configured:
        _keep_stored(presave, postsave)
        return None
    notes, stored, manifest = rad.sync_device(
        parent_device, postsave, client, _OUTPUT_KEYS,
        FUNCTION_INFORMATION['function_name_unique'])
    messages["info"].extend(notes)
    if stored is None:
        _keep_stored(presave, postsave)
    else:
        postsave.update(stored)
    _sync_owned_values(messages, parent_device, postsave, manifest)
    if manifest is None:
        return None
    return rad.measurement_choices_from_manifest(manifest)


def _sync_owned_values(messages, parent_device, postsave, manifest):
    """values_mode=owned: define the device's own values from the manifest.

    ``ensure_device_values`` keeps its value_map in device.custom_options, but this save is
    about to overwrite custom_options with ``postsave`` -- so the map goes in and comes back
    through ``postsave``.
    """
    import json

    from aot.utils import remote_aot_values as rav
    if rav.values_mode(postsave) != rav.MODE_OWNED:
        return
    try:
        parent_device.custom_options = json.dumps(postsave)
        counts = rav.sync_owned_values(parent_device, manifest)
        if counts is None:
            return
        postsave['value_map'] = rav.load_options(parent_device.custom_options).get('value_map', {})
        messages["info"].append(
            "Remote AoT: values {c} created, {u} updated, {r} retired.".format(
                c=counts['created'], u=counts['updated'], r=counts['retired']))
        if counts['skipped']:
            messages["info"].append(
                "Remote AoT: {n} value(s) skipped (limit reached).".format(n=counts['skipped']))
    except Exception:
        logger.exception("device_remote_aot: defining device values failed")
        messages["info"].append("Remote AoT: saved, but defining the device values failed.")


def execute_at_modification(
        messages,
        mod_controller,
        request_form,
        custom_options_dict_presave,
        custom_options_channels_dict_presave,
        custom_options_dict_postsave,
        custom_options_channels_dict_postsave):
    """접속정보를 하위 Input/Output 에 재전파하고, 하위 명세로 원격 Output 을 만들고,
    원격 측정 목록을 새로 읽는다."""
    import json

    from aot.utils.device_blueprint import sync_inherited_options

    # mod_controller 는 아직 커밋되지 않았다(controller_mod() 가 이 함수의
    # 반환값으로 custom_options 를 다시 덮어써 최종 저장한다) — sync 는 이번에
    # 저장될 postsave 값을 기준으로 해야 하므로 여기서 임시로 반영해 둔다.
    mod_controller.custom_options = json.dumps(custom_options_dict_postsave)
    sync_inherited_options(mod_controller, _SYNC_BLUEPRINT)

    # 이름에 원격 호스트를 드러낸다. 실패해도 저장 자체는 통과시킨다 — 이름은
    # 표시용이고, 여기서 예외가 올라가면 접속정보 저장이 통째로 실패한다.
    try:
        _rename_children(mod_controller, custom_options_dict_postsave)
    except Exception:
        logger.exception("device_remote_aot: renaming child Input/Output failed")

    choices = None
    try:
        choices = _sync_remote_outputs(
            messages, mod_controller, custom_options_dict_presave, custom_options_dict_postsave)
    except Exception:
        # 출력 동기도 편의 기능이다 — 접속정보 저장까지 실패시키지 않는다.
        logger.exception("device_remote_aot: syncing remote outputs failed")
        messages["info"].append("Remote AoT: saved, but creating the remote outputs failed.")
        _keep_stored(custom_options_dict_presave, custom_options_dict_postsave)

    try:
        note = _refresh_child_input_choices(
            mod_controller, custom_options_dict_postsave, choices=choices)
    except Exception:
        # 디스커버리는 편의 기능이다. 여기서 예외가 올라가면 접속정보 저장
        # 자체가 실패하므로, 실패해도 저장은 통과시킨다.
        logger.exception("device_remote_aot: refreshing remote measurements failed")
        note = "Remote AoT: saved, but refreshing the remote measurement list failed."

    if note:
        messages["info"].append(note)

    return (
        messages,
        mod_controller,
        custom_options_dict_postsave,
        custom_options_channels_dict_postsave,
        False,
    )


FUNCTION_INFORMATION['execute_at_modification'] = execute_at_modification


class _ChildrenModule:
    """children mode: a container. No loop()/listener(), so controller_function.py reads
    has_loop=False; collection and control run in the child Input/Output controllers."""

    def __init__(self, function, testing=False):
        pass


def _legacy_keys(device_id):
    """Keys an active legacy collection Input still collects (P8).

    Fails closed: on error this raises, the poll step fails (nothing is written this cycle) and
    the runner records the fault. Returning "no keys" would write every point twice."""
    from aot.utils.remote_aot_convert import active_input_keys
    try:
        return active_input_keys(device_id)
    except Exception:
        logger.exception("device_remote_aot: reading legacy collected keys failed; skipping poll")
        raise


class _OwnedModule:
    """owned mode: polls the child and writes its values as this device's own measurements."""

    def __init__(self, function, testing=False):
        from aot.databases.models import DeviceMeasurements
        from aot.utils.database import db_retrieve_table_daemon
        from aot.utils.remote_aot_client import RemoteAoTClient
        from aot.utils.remote_aot_values import OwnedValuesPoller, load_options

        options = load_options(function.custom_options)
        uid = function.unique_id
        self._poller = OwnedValuesPoller(
            uid, options, RemoteAoTClient.from_options(options, logger_=logger),
            lambda: db_retrieve_table_daemon(DeviceMeasurements).filter(
                DeviceMeasurements.device_id == uid).all(),
            skip_keys_loader=lambda: _legacy_keys(uid))

    def listener(self):
        self._poller.listener()

    def stop_function(self):
        self._poller.stop_function()

    def function_status(self):
        return self._poller.function_status()


class CustomModule:
    """Picks the implementation by ``custom_options['values_mode']`` (see remote_aot_values).

    ``children`` (default for every existing device) returns the old container; ``owned``
    returns the poller. A factory is used because the controller decides ``has_loop`` /
    ``has_listener`` with ``hasattr`` right after construction.
    """

    def __new__(cls, function, testing=False):
        from aot.utils.remote_aot_values import MODE_OWNED, load_options, values_mode
        if values_mode(load_options(getattr(function, 'custom_options', None))) == MODE_OWNED:
            return _OwnedModule(function, testing)
        return _ChildrenModule(function, testing)
