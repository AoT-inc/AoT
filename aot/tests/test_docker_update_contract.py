# coding=utf-8
"""앱↔업데이터 계약 회귀 가드.

앱(`aot/utils/docker_update.py`)과 업데이터 셸 스크립트
(`docker/updater/aot_docker_update.sh`)는 공유 볼륨의 파일로만 통신한다.
두 구현이 서로를 import 하지 않으므로, 한쪽이 상태 이름이나 경로나 태그
규칙을 바꿔도 **아무 에러 없이** 통신이 끊긴다 — 버튼은 요청을 쓰고
업데이터는 영원히 안 읽는다. 그 드리프트를 여기서 잡는다.

핵심 가치는 **태그 검증**이다. 요청 파일은 데이터지 명령이 아니어야 한다:
버전 번호 하나만 담고 이미지·레지스트리·셸 명령을 담을 수 없어야, 볼륨에
쓸 수 있는 누군가가 "아무 이미지나 이 호스트에서 실행"으로 승격하지 못한다.
그래서 검증은 앱과 업데이터 양쪽에 있고, 둘 다 여기서 확인한다.

네트워크도 Docker 도 쓰지 않는다.
"""
import json
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "docker" / "updater" / "aot_docker_update.sh"
COMPOSE_PROD = REPO / "docker" / "docker-compose.prod.yml"
COMPOSE_UPDATER = REPO / "docker" / "docker-compose.updater.yml"

# 앱이 거부해야 하는 것들. 각각이 막는 사고가 다르다.
BAD_TARGETS = [
    "latest",              # 움직이는 태그 — 무엇이 설치될지 알 수 없다
    "26.08",               # 같은 이유
    "sha-a1b2c3d",
    "26.08.2; rm -rf /",   # 명령 주입
    "../../etc/passwd",    # 경로 탈출
    "evil.io/x/y:1.0.0",   # 타 레지스트리
    "sha256:deadbeef",
    "",
    "26.8.2",              # 0 패딩 없는 YY.MM (발행 태그 형식이 아니다)
]

GOOD_TARGETS = ["26.08.2", "26.09.0", "27.01.15"]


def test_app_rejects_everything_but_a_release_version():
    from aot.utils.docker_update import valid_target

    for target in GOOD_TARGETS:
        assert valid_target(target), target
    for target in BAD_TARGETS:
        assert not valid_target(target), f"허용되면 안 되는 값: {target!r}"


def _script_tag_regex():
    """업데이터 스크립트의 valid_target() 정규식을 뽑아낸다."""
    text = SCRIPT.read_text()
    match = re.search(r"valid_target\(\)\s*\{\s*\n\s*echo .*grep -Eq '([^']+)'",
                      text)
    assert match, "업데이터의 valid_target() 정규식을 찾지 못했다"
    return match.group(1)


def test_updater_applies_the_same_tag_rule():
    """같은 규칙이 업데이터에도 있어야 한다 — 앱만 막으면, 요청 파일에 직접
    쓰는 경로가 검증 없는 뒷문이 된다."""
    pattern = _script_tag_regex()
    compiled = re.compile(pattern)
    for target in GOOD_TARGETS:
        assert compiled.match(target), f"{pattern} 가 {target} 를 거부한다"
    for target in BAD_TARGETS:
        assert not compiled.match(target), f"{pattern} 가 {target} 를 통과시킨다"


def test_image_repository_never_comes_from_the_request():
    """레포지토리는 기본값이 AoT 로 못박혀 있고, 운영자 환경변수로만 바뀐다.
    요청 파일이 건드릴 수 있으면 볼륨 쓰기 권한이 '이 호스트에서 아무 이미지나
    실행'으로 승격된다."""
    text = SCRIPT.read_text()
    assert 'IMAGE_REPO="${AOT_IMAGE_REPO:-ghcr.io/aot-inc/aot}"' in text
    # 요청 파일에서 읽는 키는 id/target/requested_by 뿐이어야 한다.
    keys = set(re.findall(r'json_value "\$_body" (\w+)', text))
    assert keys <= {'id', 'target', 'requested_by'}, f"요청에서 읽는 키: {keys}"
    # 앱이 쓰는 요청에도 이미지/레지스트리 필드가 없어야 한다.
    from aot.utils import docker_update as du
    source = (REPO / 'aot' / 'utils' / 'docker_update.py').read_text()
    assert 'image' not in re.findall(r"'(\w+)':", source)
    assert du.TARGET_VERSION_RE.pattern == r'^\d{2}\.\d{2}\.\d+$'


def test_state_names_match_on_both_sides():
    """상태 이름이 어긋나면 진행 표시가 조용히 멈춘다."""
    from aot.utils import docker_update as du

    text = SCRIPT.read_text()
    script_states = set(re.findall(r'status "([a-z_]+)"', text))
    app_states = set(du.RUNNING_STATES) | set(du.TERMINAL_STATES)
    unknown = script_states - app_states
    assert not unknown, f"앱이 모르는 상태를 업데이터가 쓴다: {unknown}"
    # 종료 상태 3종은 반드시 업데이터가 실제로 쓴다(UI 가 이걸로 결과를 낸다)
    assert set(du.TERMINAL_STATES) <= script_states


def test_shared_paths_match_on_both_sides():
    """앱은 /app/aot_local/update, 업데이터는 /state/update 로 같은 곳을 본다.
    파일 이름이 어긋나면 요청이 영원히 안 읽힌다."""
    from aot.config import (DOCKER_UPDATE_HEALTH_KEY_FILE,
                            DOCKER_UPDATE_HEARTBEAT_FILE,
                            DOCKER_UPDATE_LOG_FILE, DOCKER_UPDATE_REQUEST_FILE,
                            DOCKER_UPDATE_STATUS_FILE)

    text = SCRIPT.read_text()
    for app_path, script_suffix in (
            (DOCKER_UPDATE_REQUEST_FILE, 'request.json'),
            (DOCKER_UPDATE_STATUS_FILE, 'status.json'),
            (DOCKER_UPDATE_HEARTBEAT_FILE, 'heartbeat.json'),
            (DOCKER_UPDATE_LOG_FILE, 'update.log'),
            (DOCKER_UPDATE_HEALTH_KEY_FILE, 'health.key')):
        assert app_path.endswith(script_suffix), app_path
        assert f'"$STATE_DIR/{script_suffix}"' in text, script_suffix

    # 업데이터가 마운트하는 지점과 앱의 볼륨 경로가 같은 디렉터리를 가리키는지
    updater_yml = COMPOSE_UPDATER.read_text()
    assert 'aot_data:/state' in updater_yml
    assert 'AOT_UPDATE_DIR=/state/update' in updater_yml


def test_updater_is_not_in_the_base_compose_file():
    """업데이터가 기본 compose 에 있으면 업데이트 도중 자기 자신을 재생성하고
    업데이트가 반토막 난다."""
    assert 'aot_updater' not in COMPOSE_PROD.read_text()
    assert 'aot_updater' in COMPOSE_UPDATER.read_text()


def _shell_function(text, name):
    """`name() {` 부터 맨 앞 `}` 까지 — 주석 줄은 뺀다."""
    m = re.search(rf'^{name}\(\) \{{\n(.*?)^\}}', text, re.S | re.M)
    assert m, f"{name}() 를 찾지 못했다"
    return '\n'.join(line for line in m.group(1).splitlines()
                     if not line.lstrip().startswith('#'))


def test_updater_recreates_with_the_base_file_only():
    """자기 자신을 교체 대상에서 빼는 유일한 장치다.

    오버레이 이름이 스크립트에 나오는 곳은 자기 재생성 도우미
    (recreate_self_if_needed) 뿐이어야 한다 — 업데이트 경로의 compose 호출이
    오버레이를 넘기면 업데이터가 업데이트 도중 자기 자신을 재생성한다."""
    text = SCRIPT.read_text()
    assert 'AOT_COMPOSE_FILE:-docker/docker-compose.prod.yml' in text
    for fn in ('compose', 'compose_with', 'recreate', 'run_update', 'rollback'):
        body = _shell_function(text, fn)
        assert 'docker-compose.updater.yml' not in body, fn
        assert '_overlay' not in body, fn
    assert 'aot_updater' in _shell_function(text, 'recreate_self_if_needed')


def test_health_key_lives_in_the_base_compose_file():
    """오버레이에만 두면, 업데이터가 기본 파일로 aot-app 을 재생성하는 순간
    사라진다 — 헬스 게이트가 필요한 바로 그 순간에."""
    assert 'AOT_HEALTH_KEY=${AOT_HEALTH_KEY:-}' in COMPOSE_PROD.read_text()


def test_request_write_is_atomic_and_readable(tmp_path, monkeypatch):
    """요청은 rename 으로 게시된다 — 업데이터가 반쯤 쓰인 버전 문자열을 읽고
    행동하면 안 된다."""
    import importlib

    from aot import config
    update_dir = tmp_path / 'update'
    monkeypatch.setattr(config, 'DOCKER_UPDATE_PATH', str(update_dir))
    monkeypatch.setattr(config, 'DOCKER_UPDATE_REQUEST_FILE',
                        str(update_dir / 'request.json'))
    monkeypatch.setattr(config, 'DOCKER_UPDATE_STATUS_FILE',
                        str(update_dir / 'status.json'))
    monkeypatch.setattr(config, 'DOCKER_UPDATE_HEARTBEAT_FILE',
                        str(update_dir / 'heartbeat.json'))
    monkeypatch.setattr(config, 'DOCKER_UPDATE_LOG_FILE',
                        str(update_dir / 'update.log'))
    du = importlib.reload(importlib.import_module('aot.utils.docker_update'))

    ok, request_id = du.request_update('26.09.0', requested_by='tester')
    assert ok, request_id

    written = json.loads((update_dir / 'request.json').read_text())
    assert written['target'] == '26.09.0'
    assert written['id'] == request_id
    assert written['requested_by'] == 'tester'
    assert not (update_dir / 'request.json.partial').exists()

    # 처리 전에는 진행 중으로 보인다 (버튼이 두 번 눌리면 안 된다)
    assert du.update_in_progress() is True
    ok, message = du.request_update('26.09.1')
    assert not ok and 'in progress' in message

    # 업데이터가 같은 id 로 종료 상태를 쓰면 진행 중이 아니다
    (update_dir / 'status.json').write_text(json.dumps({
        'id': request_id, 'state': 'done', 'updated_at': time.time()}))
    assert du.update_in_progress() is False

    # 잘못된 타깃은 파일을 만들지 않는다
    (update_dir / 'request.json').unlink()
    ok, message = du.request_update('latest')
    assert not ok
    assert not (update_dir / 'request.json').exists()

    importlib.reload(du)


def test_script_passes_shell_syntax_check():
    result = subprocess.run(['sh', '-n', str(SCRIPT)],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_compose_image_lines_honor_aot_image_repo():
    """실측(2026-08-10, 실제 GHCR 26.08.2->26.08.3->로컬 레지스트리 26.08.4)에서
    발견: 업데이터는 AOT_IMAGE_REPO 로 사설 미러를 지원한다고 스스로 문서화하고
    `docker pull` 은 실제로 그렇게 하는데, compose 파일의 `image:` 세 줄이
    `ghcr.io/aot-inc/aot` 로 못박혀 있어 recreate 단계에서만 무시됐다. pull 은
    미러에서 성공하고 컨테이너 기동은 GHCR 존재하지 않는 태그를 찾다 실패 →
    "containers failed to start" 로 오판되어 불필요한 롤백이 발생했다.

    기본값(레지스트리 미설정 시 ghcr.io/aot-inc/aot)은 실사용자에게 그대로다 —
    이 테스트는 오버라이드 가능 여부만 고정한다."""
    text = COMPOSE_PROD.read_text()
    image_lines = re.findall(r'^\s*image:\s*(.+)$', text, re.MULTILINE)
    # 제3자 사이드카는 AoT 이미지가 아니다 — 제외. influxdb, 그리고 Matter
    # 컨트롤러와 그 소켓 중계(matter_server·matter_socket, profile "matter").
    # 모두 updater 의 재생성 대상(AOT_UPDATE_SERVICES)이 아니라 자기 태그로
    # 따로 올린다.
    third_party = ('influxdb', 'matterjs-server', 'alpine/socat')
    aot_image_lines = [l for l in image_lines
                       if not any(name in l for name in third_party)]
    # aot-app, aot_daemon, aot_mcp + aot_twin(디지털트윈 노드, profile "twin" — 기본 꺼짐, 실험 브랜치)
    assert len(aot_image_lines) == 4, aot_image_lines
    for line in aot_image_lines:
        assert line == '${AOT_IMAGE_REPO:-ghcr.io/aot-inc/aot}:${AOT_IMAGE_TAG:-latest}', line


def test_backup_cli_forces_logging_off_stdout():
    """실측에서 발견: docker_backup_cli.py 의 stdout(백업 경로 한 줄이어야 함)에
    `aot.docker_backup` 의 INFO 로그 줄이 섞여 나왔다. aot_client.py 가 import
    시점에 `logging.basicConfig(stream=sys.stdout, ...)` 를 실행하고,
    docker_backup 이 service_control 을 거쳐 그걸 끌어오기 때문이다(앱 자체에는
    맞는 설정 — 컨테이너 로그는 stdout 이어야 한다 — 이 CLI 에만 안 맞을 뿐).

    실제 결과: status.json 의 backup 필드에 로그 줄이 끼어들었다. 롤백 시
    docker_backup_restore(BACKUP_DIR) 에 이 값이 그대로 들어가면 존재하지 않는
    경로가 된다. 여기서는 소스에 되돌림 코드가 있는지만 정적으로 고정하고,
    실제 stdout 정결성은 실측(2026-08-10, 컨테이너 내 --create 직접 실행)으로
    이미 확인했다 — 매 테스트마다 컨테이너를 띄우진 않는다."""
    text = (REPO / "aot" / "utils" / "docker_backup_cli.py").read_text()
    assert "stream=sys.stderr" in text
    assert "force=True" in text


def test_updater_takes_the_last_line_of_backup_output():
    """방어 두 번째 겹 — 위 항목이 다시 깨지거나, 이 CLI 를 부르는 경로가
    또 생겨도 셸 쪽에서 한 번 더 막는다. 마지막 비어있지 않은 줄만 취한다."""
    text = SCRIPT.read_text()
    assert "awk 'NF{line=$0} END{print line}'" in text


if __name__ == '__main__':
    sys.exit(pytest.main([__file__, '-v']))


# --------------------------------------------------------------------------
# 웹만으로 업데이트 (2026-12-11): 기본 포함·설정 없음·스택 파일 동기화·자기 갱신
# --------------------------------------------------------------------------
SWITCH = REPO / "docker" / "updater" / "aot_updater_switch.sh"
DOCKERIGNORE = REPO / ".dockerignore"


def _stack_files(path):
    m = re.search(r'^STACK_FILES="([^"]+)"', path.read_text(), re.M)
    assert m, path
    return m.group(1).split()


def test_overlay_needs_no_settings():
    """설치하는 사람이 .env 에 아무것도 넣지 않아도 떠야 한다.
    `${X:?...}` 하나만 있어도 compose 가 기동을 거부한다."""
    text = COMPOSE_UPDATER.read_text()
    assert ':?' not in text
    assert 'AOT_PROJECT_DIR' not in text.split('services:', 1)[1]


def test_overlay_mounts_the_checkout_anywhere_and_finds_its_host_path():
    """같은 경로 마운트(AOT_PROJECT_DIR)는 사람이 경로를 적어야 했다.
    이제 `..` 을 아무 데나 마운트하고, 스크립트가 자기 마운트 표에서
    호스트 경로를 읽어 --project-directory 로 넘긴다."""
    yml = COMPOSE_UPDATER.read_text()
    assert '- ..:/project' in yml
    assert 'AOT_PROJECT_MOUNT=/project' in yml
    text = SCRIPT.read_text()
    assert '--project-directory' in _shell_function(text, 'compose_with')
    assert '.Mounts' in _shell_function(text, 'discover_host_project_dir')


def test_updater_runs_only_the_script_from_the_installed_image():
    """업데이터는 아무것도 빌드하지 않는다. 공식 docker CLI 이미지가 설치된 AoT
    이미지에서 스크립트를 꺼내 자체 점검 후 실행한다. 스크립트의 출처는 운영자의
    AOT_IMAGE_REPO 하나뿐이어야 한다 — aot_data(앱이 쓸 수 있는 볼륨)에서
    실행하면 앱 탈취가 곧 Docker 소켓(호스트 root) 탈취가 된다."""
    yml = COMPOSE_UPDATER.read_text()
    assert 'build:' not in yml.split('services:', 1)[1]
    assert re.search(r'^    image: docker:\d+(\.\d+)*-cli$', yml, re.M)
    assert '$${AOT_IMAGE_REPO}:' in yml
    assert '/app/docker/updater/aot_docker_update.sh' in yml
    assert '--self-test' in yml
    m = re.search(r'AOT_UPDATER_SELF=(\S+)', yml)
    assert m and not m.group(1).startswith('/state')
    assert 'script=' + m.group(1) in yml
    # 업데이트 뒤 다시 읽는 것도 대상 이미지에서 꺼낸 사본뿐이다
    body = _shell_function(SCRIPT.read_text(), 'reload_self')
    assert '$STACK_TMP/docker/updater/aot_docker_update.sh' in body
    assert '--self-test' in body


def test_stack_files_travel_in_the_image():
    """업데이터가 이미지에서 꺼내는 파일은 이미지에 실려 있어야 한다.
    .dockerignore 는 화이트리스트라 빠지면 조용히 '동기화할 것 없음' 이 된다."""
    ignore = DOCKERIGNORE.read_text()
    files = _stack_files(SCRIPT)
    assert files == _stack_files(SWITCH), "업데이터와 전환 스크립트의 목록이 다르다"
    for f in files:
        rel = f
        allowed = (f'!{rel}' in ignore or
                   any(f'!{d}/' in ignore
                       for d in ('docker/updater',) if rel.startswith(d + '/')))
        assert allowed, f"{rel} 이 이미지에 실리지 않는다(.dockerignore)"
        assert (REPO / rel).is_file(), rel


# 업데이터 서비스 정의의 지문 -> AOT_UPDATER_STACK.
# 서비스가 바뀌면 설치된 업데이터는 새 스크립트만으로는 그 변경을 얻지
# 못한다(컨테이너를 다시 만들어야 한다). AOT_UPDATER_STACK 을 올려야 업데이터가
# 업데이트 직후 자기 자신을 재생성한다. 아래 지문이 어긋나면:
#   1) docker-compose.updater.yml 의 AOT_UPDATER_STACK 을 1 올리고
#   2) 여기 표에 새 번호와 새 지문을 추가한다.
UPDATER_STACK_FINGERPRINTS = {
    2: '5d3b775e5be2a4da',
}


def _updater_fingerprint():
    import hashlib
    h = hashlib.sha256()
    yml = COMPOSE_UPDATER.read_text()
    # 주석은 지문에서 뺀다 — 설명을 고치는 것은 재생성 사유가 아니다.
    service = yml.split('services:', 1)[1]
    service = '\n'.join(l for l in service.splitlines()
                        if l.strip() and not l.lstrip().startswith('#'))
    # AOT_UPDATER_STACK 줄 자체는 뺀다 — 번호를 올리는 것이 지문을 바꾸면
    # 표를 채울 수가 없다.
    service = '\n'.join(l for l in service.splitlines()
                        if 'AOT_UPDATER_STACK=' not in l)
    h.update(service.encode())
    return h.hexdigest()[:16]


def test_updater_stack_is_raised_when_the_updater_service_changes():
    m = re.search(r'AOT_UPDATER_STACK=(\d+)', COMPOSE_UPDATER.read_text())
    assert m
    stack = int(m.group(1))
    assert stack in UPDATER_STACK_FINGERPRINTS, (
        f"AOT_UPDATER_STACK={stack} 의 지문이 표에 없다: {_updater_fingerprint()}")
    want = UPDATER_STACK_FINGERPRINTS[stack]
    assert want == _updater_fingerprint(), (
        "업데이터 서비스 정의(docker-compose.updater.yml)가 바뀌었다. "
        "AOT_UPDATER_STACK 을 올리고 새 지문을 표에 넣을 것: "
        f"{stack + 1}: '{_updater_fingerprint()}'")


def test_updater_protocol_matches_on_both_sides():
    from aot.config import DOCKER_UPDATER_PROTOCOL
    m = re.search(r'^UPDATER_PROTOCOL=(\d+)', SCRIPT.read_text(), re.M)
    assert m and int(m.group(1)) == DOCKER_UPDATER_PROTOCOL


def test_new_scripts_pass_self_test_and_syntax():
    r = subprocess.run(['sh', '-n', str(SWITCH)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    r = subprocess.run(['sh', str(SCRIPT), '--self-test'],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and r.stdout.startswith('ok protocol'), r.stdout + r.stderr


def test_health_key_is_created_once_and_reused(tmp_path, monkeypatch):
    from aot.utils import update_availability as ua
    monkeypatch.delenv('AOT_HEALTH_KEY', raising=False)
    monkeypatch.setattr(ua, 'DOCKER_CONTAINER', True)
    path = tmp_path / 'update' / 'health.key'
    monkeypatch.setattr(ua, 'DOCKER_UPDATE_HEALTH_KEY_FILE', str(path))

    first = ua.health_detail_key()
    assert first and len(first) == 48
    assert path.read_text().strip() == first
    assert (path.stat().st_mode & 0o777) == 0o600
    assert ua.health_detail_key() == first

    monkeypatch.setenv('AOT_HEALTH_KEY', 'operator-chosen')
    assert ua.health_detail_key() == 'operator-chosen'


def test_health_key_is_not_invented_outside_docker(tmp_path, monkeypatch):
    from aot.utils import update_availability as ua
    monkeypatch.delenv('AOT_HEALTH_KEY', raising=False)
    monkeypatch.setattr(ua, 'DOCKER_CONTAINER', False)
    path = tmp_path / 'health.key'
    monkeypatch.setattr(ua, 'DOCKER_UPDATE_HEALTH_KEY_FILE', str(path))
    assert ua.health_detail_key() is None
    assert not path.exists()


@pytest.mark.parametrize('heartbeat,protocol,current', [
    ({'version': '1'}, 1, False),
    ({}, 1, False),
    ({'version': '2'}, 2, True),
])
def test_updater_status_reports_the_protocol(tmp_path, monkeypatch,
                                             heartbeat, protocol, current):
    from aot.utils import update_availability as ua
    hb = tmp_path / 'heartbeat.json'
    hb.write_text(json.dumps(dict(heartbeat, timestamp=time.time())))
    monkeypatch.setattr(ua, 'DOCKER_CONTAINER', True)
    monkeypatch.setattr(ua, 'DOCKER_UPDATE_HEARTBEAT_FILE', str(hb))
    monkeypatch.setattr(ua, 'DOCKER_UPDATE_STATUS_FILE', str(tmp_path / 'none'))
    st = ua.updater_status()
    assert st['present'] and st['protocol'] == protocol and st['current'] is current


def test_switch_command_copies_from_the_running_image(monkeypatch):
    from aot.aot_flask import routes_admin
    monkeypatch.setattr(routes_admin, 'switch_image_reference',
                        lambda: 'ghcr.io/aot-inc/aot:26.12.3')
    cmd = routes_admin._updater_switch_command()
    assert cmd == ('docker run --rm --entrypoint cat ghcr.io/aot-inc/aot:26.12.3 '
                   '/app/docker/updater/aot_updater_switch.sh | sh -s ghcr.io/aot-inc/aot:26.12.3')
