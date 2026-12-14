# Docker 배포판 업데이트

네이티브 설치는 `aot_wrapper`(setuid) → `upgrade_commands.sh` 로 디스크의 설치본을
갈아치운다. Docker 배포판에는 `/opt/AoT` 도 systemd 도 없어서 그 경로가 통째로
없었고, 업그레이드 페이지는 "호스트에서 알아서 하라"는 안내문 하나였다.

이 문서는 그 자리를 메우는 구조를 기록한다. 관련 파일:

| 역할 | 파일 |
|---|---|
| 가용 버전 판정 | `aot/utils/registry_release_info.py`, `aot/utils/update_availability.py` |
| 앱↔업데이터 프로토콜 | `aot/utils/docker_update.py` |
| 헬스 게이트 | `GET /health` (`aot/aot_flask/routes_general.py`) |
| 실행 | `docker/updater/aot_docker_update.sh` |
| 사이드카 | `docker/docker-compose.updater.yml` (공식 `docker:28-cli` 이미지, 빌드 없음) |
| 기존 설치 전환 | `docker/updater/aot_updater_switch.sh` |
| 실제 시험 | `aot/scripts/dev/docker_update_e2e/run.sh` |
| 호스트 대안 | `install/aot-docker-update.service` / `.timer` |
| 백업 진입점 | `aot/utils/docker_backup_cli.py` |

관련 문서: 이미지를 **어떻게 발행하는가**는
[docker-image-publishing-pipeline.md](docker-image-publishing-pipeline.md),
사용자용 절차는 `docs/Upgrade-Backup-Restore.md` 의 Docker 절이다.

---

## 1. 왜 이런 모양인가

### 1-1. 앱은 자기 자신을 업데이트할 수 없다
`docker compose up -d` 는 그 명령을 실행한 컨테이너까지 교체한다. 앱이 직접
부르면 명령이 중간에 죽는다. 그래서 **교체 대상 밖의 행위자**가 필요하다.
업데이터는 `docker-compose.updater.yml` 이라는 별도 파일에 있고, 자신은
`docker-compose.prod.yml` 만으로 `up -d` 를 돌린다 — 자기 서비스가 그 파일에
없으므로 compose 가 건드리지 않고, 자기가 수행하는 교체에서 살아남는다.

> **업데이터를 기본 compose 로 옮기지 말 것.** 옮기는 순간 업데이트 도중
> 자기 자신을 재생성하고 업데이트가 반토막 난다.

### 1-2. git 태그는 이미지 존재를 보장하지 않는다
릴리스 태그를 밀면 GitHub 태그는 즉시 생기지만 멀티아치 이미지는 수 분 뒤에
발행된다. 그 구간에서 "업데이트 있음"을 띄우면 `docker pull` 이 404 다.
그래서 Docker 에서는 **GHCR 태그 목록이 정본**이다(`registry_release_info.py`).
움직이는 태그(`latest`, `YY.MM`, `sha-*`)는 릴리스로 세지 않는다 — 가리키는
대상이 조용히 바뀌는 값을 버전 비교에 넣을 수 없다.

### 1-3. 이미지만 되돌리는 롤백은 롤백이 아니다
새 컨테이너가 뜨는 순간 alembic 이 스키마를 올린다. downgrade 는 대체로
미구현이므로, 이미지만 이전 태그로 되돌리면 **미래 스키마 위에서 옛 코드가
돈다.** 롤백은 반드시 *이미지 태그 + DB 스냅샷* 쌍이다.

### 1-4. compose 의 상대 바인드 경로는 호스트 경로다
`docker-compose.prod.yml` 은 `../aot/inputs/custom_inputs` 같은 상대 바인드를
갖는다. compose 는 이를 **compose 파일이 있는 디렉터리 기준으로 해석해 호스트
데몬에 그대로 넘긴다.** 그래서 compose 가 보는 프로젝트 디렉터리는 반드시
**호스트 경로**여야 한다. 처음에는 사이드카가 체크아웃을 같은 절대 경로로
마운트했다(`AOT_PROJECT_DIR`, 사람이 경로를 적어야 했다). 지금은 아무 데나
마운트하고(`/project`) 자기 마운트 표에서 호스트 경로를 읽어
`--project-directory` 로 넘긴다(5-1). 둘 다 "compose 가 호스트 경로로 푼다"는
같은 조건을 지킨다.

### 1-5. 농장 제어기다
데몬을 먼저 `stop` 해서 `stop_grace_period: 180s` 를 온전히 쓰게 한다. 그 시간은
출력에 Shutdown State 를 보내고 감사 로그를 flush 하는 데 쓰인다. 이걸 중간에
자르면 밸브가 열린 채 남는다.

---

## 2. 프로토콜

공유 볼륨(`aot_data`)의 한 디렉터리로만 통신한다. 앱은 `/app/aot_local/update/`,
업데이터는 `/state/update/` 로 같은 곳을 본다.

| 파일 | 방향 | 내용 |
|---|---|---|
| `request.json` | 앱 → 업데이터 | `{id, action, target, requested_by, requested_at}` |
| `status.json` | 업데이터 → 앱 | `{id, state, target, from_version, previous_tag, backup, message, updated_at}` |
| `heartbeat.json` | 업데이터 → 앱 | `{timestamp, version, stack}` — 120초 넘으면 "없음"으로 본다. `version` 은 업데이터 프로토콜(2 = 스택 파일 동기화·자기 갱신, 없으면 1) |
| `health.key` | 앱 → 업데이터 | `AOT_HEALTH_KEY` 가 없을 때 앱이 처음 쓸 때 만드는 헬스 키(0600) |
| `update.log` | 업데이터 → 앱 | 업그레이드 페이지가 tail 하는 로그 |
| `updater.lock` | 업데이터 | 디렉터리 잠금(중복 실행 방지) |

**요청은 명령이 아니라 데이터다.** 버전 번호 하나만 담고, 이미지·레지스트리·
셸 명령을 담을 수 없다. 업데이터는 레포지토리를 하드코딩하고 태그를
`^[0-9]{2}\.[0-9]{2}\.[0-9]+$` 로 재검증한다. 볼륨에 쓸 수 있는 누군가가
"아무 이미지나 이 호스트에서 실행"으로 승격하지 못하게 하려는 것이다.
검증은 앱(`docker_update.valid_target`)과 업데이터(`valid_target`) 양쪽에 있다.

상태 기계: `requested → backing_up → pulling → restarting → verifying →
done | failed | failed_rolled_back`.
`status.json` 의 `id` 가 처리 완료 표식이다 — `request.json` 의 `id` 와 같으면
이미 처리한 요청이므로 다시 돌지 않는다.

---

## 3. 실행 순서

1. **선행 점검** — Docker 접근, compose 파일 존재, `/health` 로 현재 버전·스키마
   리비전 확보. **여기서 버전을 못 읽으면 업데이트를 거부한다.** "전"을 모르면
   교체 성공과 무변화를 구분할 수 없고 롤백 검증도 불가능하다.
2. **백업** — `docker exec <app> python -m aot.utils.docker_backup_cli --create`.
   여유 공간(50MB 하한)을 먼저 본다. 백업 경로를 `status.json` 에 기록한다.
3. **pull** — `docker pull ghcr.io/aot-inc/aot:<target>`.
4. **목표 스키마 확인** — 새 이미지에 `ALEMBIC_VERSION` 을 물어본다
   (`docker run --rm --entrypoint python …`). 실패해도 업데이트를 막지는 않고
   버전만 검증한다.
4-1. **스택 파일 동기화** — 새 이미지의 `/app/docker/` 에서 compose 파일을 꺼내
   지금 `.env` 로 `compose config -q` 검증 후 체크아웃에 덮어쓴다(옛 파일은
   `*.aot-prev`). 검증이 실패하면 아무것도 바꾸지 않고 `failed`. 6절 참고.
5. **태그 교체** — `docker/.env` 에 `AOT_IMAGE_TAG` 를 쓰고
   `AOT_IMAGE_TAG_PREV` 를 남긴다. 되돌아갈 곳의 유일한 기록이라 프로세스가
   죽어도 살아남아야 한다.
6. **재생성** — 데몬 먼저 graceful stop → `up -d aot-app aot_daemon aot_mcp aot_twin`.
7. **헬스 게이트** — `/health` 가 **목표 버전 + 목표 스키마 리비전**을 보고할
   때까지 최대 `AOT_HEALTH_TIMEOUT`(기본 300초). "200 응답"만으로는 안 된다 —
   롤백 중인 옛 컨테이너도, 마이그레이션이 실패한 새 컨테이너도 200 을 준다.
8. **실패 시 롤백** — compose 파일·태그 되돌리기 → 재생성 → 옛 버전으로 헬스 확인.
   그래도 안 뜨면 **DB 스냅샷까지 복원**하고 다시 확인한다. 그것도 실패하면
   `failed` 로 남기고 백업 경로를 적어 사람에게 넘긴다.
9. **정리** — `AOT_UPDATE_PRUNE=1` 일 때만 지난 이미지를 지운다. **기본은 끔**:
   직전 이미지는 롤백이 쓰는 물건이다.
10. **자기 갱신** — 새 이미지의 업데이터 스크립트로 바꿔 루프를 다시 시작하고,
   새 오버레이의 `AOT_UPDATER_STACK` 이 더 크면 도우미 컨테이너로 자기 서비스를
   재생성한다. 6절 참고.

---

## 4. 헬스 엔드포인트

`GET /health` 는 공개다(로그인 화면 이전에도 답해야 한다). 익명 응답은
`{"status":"ok","docker":true}` 뿐이고, **버전과 스키마 리비전은 로그인 세션
또는 `AOT_HEALTH_KEY` 헤더**를 요구한다. 농장 제어기의 정확한 빌드 식별자는
익명에게 줄 물건이 아니다.

그래서 업데이터는 키가 필요하다. `AOT_HEALTH_KEY` 가 있으면 그것을, 없으면
앱이 공유 볼륨에 만들어 두는 `update/health.key` 를 쓴다(앱은 `/health` 가 처음
불릴 때 `O_EXCL` 로 한 번만 만든다. 업데이터는 키가 없으면 익명으로 한 번 물어
만들게 한 뒤 읽는다). 그래도 버전을 못 읽으면 업데이터는 **업데이트를
거부한다** — 추측으로 진행하지 않는다.

`AOT_HEALTH_KEY` 는 `docker-compose.prod.yml`(기본 파일)에 선언돼 있다.
오버레이에만 두면 안 된다: 업데이터는 기본 파일만으로 `aot-app` 을 재생성하므로,
오버레이 전용 값은 **헬스 게이트가 필요한 바로 그 순간에 사라진다.**

---

## 5. 설치

### 5-1. 사이드카 — 표준 설치에 포함 (2026-12-11)

설치 안내(g03 2~3단계)가 처음부터 오버레이와 함께 띄운다. 설정할 것이 없다.
```bash
docker compose -f docker-compose.prod.yml -f docker-compose.updater.yml up -d
```

- **빌드 없음.** 서비스는 공식 `docker:28-cli` 이미지다. 시작할 때 `.env` 의
  태그로 설치된 AoT 이미지에서 `/app/docker/updater/aot_docker_update.sh` 를
  꺼내 `--self-test` 를 통과하면 실행한다. 스크립트의 출처는 운영자의
  `AOT_IMAGE_REPO` 하나다 — 요청 파일도, 앱이 쓸 수 있는 `aot_data` 도 아니다.
- **경로 입력 없음.** 체크아웃을 `..:/project` 로 아무 데나 마운트하고,
  자기 컨테이너의 마운트 표에서 호스트 경로를 읽어 `compose
  --project-directory <호스트 경로>/docker --env-file /project/docker/.env` 로
  돈다. 상대 바인드 경로가 호스트 경로로 풀린다(2026-12-11 실측).
  Windows 의 `C:\...` 는 `/run/desktop/mnt/host/c/...` 로 바꾼다(**미검증**).
- **키 입력 없음.** 4절의 `health.key`.

`/var/run/docker.sock` 은 호스트의 root 다. 웹에서 업데이트하는 대가로 이것을
표준에 넣었다(2026-12-11 사용자 결정). 원하지 않으면 오버레이 없이 띄우고
호스트에서 직접 업데이트하거나 5-2 를 쓴다.

### 5-2. 호스트 systemd 타이머 (특권 컨테이너 없이)

같은 스크립트를 호스트에서 돌린다(경로 모드: `AOT_PROJECT_DIR`). 앱 쪽 동작은
완전히 동일하다.
```bash
cp install/aot-docker-update.{service,timer} /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now aot-docker-update.timer
```
`AOT_UPDATE_DIR` 을 볼륨 실제 경로로 맞춰야 한다:
```bash
docker volume inspect aot_aot_data --format '{{.Mountpoint}}'
```
타이머 주기는 **120초 미만**이어야 한다(`DOCKER_UPDATE_HEARTBEAT_MAX_AGE`).
넘기면 앱 입장에서 하트비트가 낡아 "업데이터 없음"과 구분되지 않고, 실행 사이에
원클릭 버튼이 사라진다. 체크아웃의 `docker/updater/aot_docker_update.sh` 는
업데이트 때 새 이미지의 것으로 함께 바뀐다.

### 5-3. 업데이터가 없거나 옛 업데이터일 때 — 한 번 전환

업그레이드 페이지가 한 줄 명령을 보여 준다(이미지는 지금 도는 것):
```bash
docker run --rm --entrypoint cat <이미지> /app/docker/updater/aot_updater_switch.sh | sh -s <이미지>
```
호스트의 AoT 폴더에서, 또는 **이미 도는 옛 업데이터 컨테이너 안에서**(Docker
Desktop → Containers → aot_updater → Exec) 실행한다. 이미지의 compose 파일을
`docker/` 에 덮어쓰고 업데이터 서비스를 다시 만든다. 컨테이너 안에서 실행하면
자기 자신을 지우게 되므로 같은 경로 마운트를 가진 도우미 컨테이너가 한다.
앱·데몬·데이터는 건드리지 않는다.

옛 업데이터(프로토콜 1)는 계속 업데이트를 설치하지만 compose 파일·자기 자신은
바꾸지 못한다. **이 한 번의 전환은 피할 수 없다** — 옛 스크립트에는 새 파일을
받아 올 경로가 없고, 앱 컨테이너는 설계상 소켓이 없다. SSH 가 없는 koat 도
Exec 탭으로 한다(화면 접근 필요).

---

## 6. 수동 조작

```bash
# 사이드카 안에서 상태만 보기 (스크립트는 이미지에서 꺼낸 /tmp 의 사본)
docker exec aot-aot_updater-1 sh /tmp/aot_docker_update.sh --check

# 요청 파일 없이 특정 버전으로 즉시 업데이트
docker exec aot-aot_updater-1 sh /tmp/aot_docker_update.sh --update 26.09.0
# 호스트(경로 모드)
docker/updater/aot_docker_update.sh --project-dir /opt/AoT --update 26.09.0
```

---

## 7. 자동 실행 (토글 + 시각)

`설정 > 업그레이드` 에서 **업데이트 자동 설치** 를 켜고 **업데이트 시각**을
지정하면, 매일 그 시각에 데몬이 확인해 발행된 새 버전이 있으면 설치를
요청한다. 설치 자체는 버튼을 눌렀을 때와 완전히 같은 경로다 — 백업, 교체,
검증, 실패 시 복구.

**판단은 데몬, 실행은 업데이터.** 데몬은 DB 를 보고 "지금 할 때인가, 할 것이
있는가"만 정하고 요청 파일을 쓴다. 특권을 가진 쪽은 계속 요청만 실행한다.

| 설정 | 컬럼 | 기본값 |
|---|---|---|
| 자동 설치 | `Misc.docker_auto_update` | 꺼짐 |
| 실행 시각 | `Misc.docker_auto_update_time` (`'HH:MM'`) | `03:00` |

마이그레이션은 `p6_30_docker_auto_update_20260810` 이다.

### 함정 세 가지 (전부 조용히 틀리는 종류)

- **시간대.** `time_utils.get_timezone_name()` 은 Flask 앱 컨텍스트가 없으면
  **조용히 UTC 로 폴백**하는데 데몬에는 컨텍스트가 없다. 그대로 두면 KST
  사용자가 03:00 이라고 입력하고 정오에 업데이트를 맞는다. 그래서 데몬은
  이미 손에 든 `Misc.timezone` 을 `next_scheduled_run(tz_name=...)` 로 넘기고,
  그 함수는 이름이 주어지면 pytz 로 직접 푼다.
- **경계.** 지금이 정확히 예약 시각이면 다음 실행은 **내일**이다. `<=` 가
  아니라 `<` 로 두면 방금 끝난 업데이트가 같은 분에 다시 자격을 얻는다.
- **재무장 시점.** 다음 실행 시각은 **무슨 일이 있어도 먼저** 전진시킨다.
  성공했을 때만 전진하면 실패한 날에는 데몬 루프가 도는 내내 재시도한다.

`aot/tests/test_docker_auto_update_schedule.py` 가 이 셋을 고정한다.

### 시각이 오면 하는 일

1. 이미 진행 중이면 건너뛴다.
2. **업데이터가 없으면 경고를 남기고 아무것도 하지 않는다** — 설치할 수단이
   없는데 요청 파일만 쌓는 것은 아무 의미가 없다.
3. 레지스트리를 확인한다. 최신이면 그렇다고 **INFO 로 남긴다** — 침묵은
   "확인했고 할 일이 없었다" 와 "일정이 아예 안 돈다" 를 구분해 주지 못한다.
4. 새 버전이 있으면 요청을 쓰고 감사로그(`system.upgrade_request`,
   `username='auto-update'`)를 남긴다.

설정을 저장하면 앱이 `refresh_daemon_misc_settings()` RPC 로 데몬에 알린다.
데몬은 일정을 메모리에 들고 있으므로, 이 통지가 없으면 변경이 다음 데몬
재시작까지 반영되지 않는다.

### 아직 없는 것

**작동 중이면 연기하지 않는다.** 지정한 시각이 되면 출력이 켜져 있든 시퀀스가
돌고 있든 컨테이너를 교체한다(데몬은 Shutdown State 를 보낼 시간을 갖지만,
그 시각에 진행 중이던 관수·보광은 중단된다). 그래서 **사람도 장비도 쉬는
시각을 고르는 것이 전제**다. 작동 중 연기, 채널 제한(patch 만), 메이저 버전
수동 승인은 아직 없다.

---

## 8. 스택 파일 동기화와 자기 갱신 (2026-12-11)

**왜.** 업데이트가 이미지만 바꾸면, 새 버전이 compose 파일에 서비스나 환경
변수를 추가해도 웹으로 업데이트한 설치에는 영영 닿지 않는다(#822 는 `aot_twin`
때문에 앱이 트윈을 대신 띄우는 우회를 넣었다). 업데이터 자신을 고쳐도 마찬가지다.

**스택 파일.** 릴리스 이미지가 `/app/docker/` 에 compose 파일 둘과
`.env.prod.example`, 업데이터 스크립트를 싣는다(`.dockerignore` 화이트리스트).
업데이트 때 꺼내서(`docker run --entrypoint tar`) 검증 후 덮어쓴다. 기존 파일에는
내용만 써서 소유자·권한을 지킨다(root 소유 파일이 사용자의 `git pull` 을 막지
않게). `docker/updater/*` 는 체크아웃에 이미 있을 때만 갱신한다. 그래서
**`docker/` 의 compose 파일을 손으로 고치면 다음 업데이트에서 덮인다** —
설치별 설정은 `.env` 에 둔다(전부터 그랬다: 업데이터는 기본 파일만으로
재생성하므로 override 파일 설정은 원래 업데이트 때 사라졌다).

**스크립트 자기 갱신.** 성공한 뒤 대상 이미지의 스크립트가 자체 점검을 통과하면
`AOT_UPDATER_SELF`(`/tmp/aot_docker_update.sh`)를 바꾸고, 락을 푼 뒤 그것으로
루프를 다시 시작한다. 컨테이너가 다시 시작돼도 `.env` 태그의 이미지에서 다시
꺼내므로 같은 결과다.

**서비스 자기 재생성.** 오버레이(서비스 정의)가 바뀌면 새 스크립트만으로는 그
변경을 얻지 못한다. 오버레이의 `AOT_UPDATER_STACK` 이 지금 컨테이너의 값보다
크면, 업데이터는 체크아웃을 호스트 경로 그대로 마운트한 도우미 컨테이너로
`compose ... up -d --no-deps aot_updater` 를 돌린다(자기가 돌리면 중간에 죽는다).
**오버레이를 바꾸면 `AOT_UPDATER_STACK` 을 올릴 것** — 계약 시험이 서비스 정의의
지문으로 강제한다.

**루프 시작 시 낡은 락 제거.** 락이 볼륨에 있어서, 업데이트 도중 멈춘
컨테이너(재부팅, 자기 재생성)가 남긴 락이 이후 모든 요청을 막았다.

**실제 시험** (`aot/scripts/dev/docker_update_e2e/run.sh`, 맥미니): 로컬
레지스트리에 세 버전을 올리고 — 새 설치(설정 없음) → 웹 요청 업데이트(파일
동기화·헬스 키·스크립트 갱신·자기 재생성) / 버전을 거짓 보고하는 빌드 →
태그·compose 파일 롤백 / 옛 업데이터(프로토콜 1) 안에서 전환 명령 → 웹
업데이트. 라이브 스택(aot_local)은 건드리지 않는다.
