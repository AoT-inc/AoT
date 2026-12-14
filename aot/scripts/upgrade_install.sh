#!/bin/bash
# Upgrade from a previous release to this current release.
# Check currently-installed version for the ability to upgrade to this release version.

exec 2>&1

RELEASE_WIPE=$1

if [ "$EUID" -ne 0 ] ; then
  printf "Must be run as root.\n"
  exit 1
fi

# 웹 화면의 업그레이드 버튼은 이 스크립트를 aotflask 서비스의 자식으로 띄운다. 아래에서
# `systemctl stop aotflask` 를 하면 systemd 가 그 서비스의 cgroup 에 든 프로세스를 전부
# 죽여, 스크립트가 "Moving env directory...Done." 직후 스스로 사라진다(aot-005, 26.11.2
# 업그레이드: 서비스는 꺼지고 env 는 /tmp 에 남고 .upgrade=1 로 표시가 굳음).
# 그래서 서비스 밖의 독립 scope 로 한 번만 다시 실행한다. 출력은 서비스 안의 파이프(tee)로
# 보낼 수 없으므로(그 파이프도 함께 죽어 SIGPIPE) 로그 파일에 직접 쓴다 — 웹 화면은
# 이 파일들을 읽는다(config.UPGRADE_LOG_FILE·UPGRADE_TMP_LOG_FILE).
# 경로는 시험에서 바꿀 수 있게 환경변수로 열어 둔다(기본값이 실제 설치 경로).
AOT_ROOT_LINK="${AOT_ROOT_LINK:-/var/aot-root}"
AOT_OPT_DIR="${AOT_OPT_DIR:-/opt}"
AOT_BACKUP_ROOT="${AOT_BACKUP_ROOT:-/var/AoT-backups}"

if [ -z "$AOT_UPGRADE_DETACHED" ] ; then
  export AOT_UPGRADE_DETACHED=1
  # 배열은 자식 셸로 넘어가지 않으므로 공백으로 나눈 문자열로 export 한다(경로에 공백 없음).
  export UPGRADE_LOG_TARGETS="/tmp/aotupgrade.log"
  if [ -d /var/aot-root/logs ] ; then
    UPGRADE_LOG_TARGETS="${UPGRADE_LOG_TARGETS} /var/aot-root/logs/aotupgrade.log"
  fi
  # 안쪽 스크립트의 출력에 시각을 붙여 로그 파일에 직접 쓴다.
  DETACHED_RUNNER='set -o pipefail
      "$0" "$@" 2>&1 | while IFS= read -r line ; do
        printf "[%s] %s\n" "$(date +"%Y-%m-%d %H:%M:%S")" "$line"
      done | tee -a $UPGRADE_LOG_TARGETS >/dev/null'

  if command -v systemd-run >/dev/null 2>&1 && [ -d /run/systemd/system ] \
     && systemd-run --scope --quiet --collect true >/dev/null 2>&1 ; then
    printf "[upgrade] detach path: systemd-run scope\n" | tee -a $UPGRADE_LOG_TARGETS >/dev/null
    systemd-run --scope --quiet --collect --unit="aot-upgrade-$$" \
      /bin/bash -c "$DETACHED_RUNNER" "${BASH_SOURCE[0]}" "$@"
    exit $?
  fi

  # systemd-run 이 없거나 실패한 경우. 예전처럼 조용히 그대로 돌리지 않는다.
  # setsid 는 세션만 떼어 낼 뿐 cgroup 은 못 벗어나므로, 이 프로세스가 aotflask·aot·aotmcp
  # 서비스의 cgroup 안에 있으면 서비스를 멈추는 순간 함께 죽는다 — 그 경우는 아무것도 바꾸기
  # 전에 중단한다.
  if grep -qE '(aotflask|aotmcp|aot)\.service' /proc/self/cgroup 2>/dev/null ; then
    printf "[upgrade] ERROR: systemd-run is unavailable and this process is inside an AoT service cgroup; stopping the service would kill the upgrade. Nothing was changed.\n" | tee -a $UPGRADE_LOG_TARGETS >/dev/null
    echo '2' > "${AOT_OPT_DIR}/AoT/.upgrade" 2>/dev/null
    exit 1
  fi
  printf "[upgrade] detach path: setsid nohup (systemd-run unavailable)\n" | tee -a $UPGRADE_LOG_TARGETS >/dev/null
  if setsid --help 2>&1 | grep -q -- '--wait' ; then
    setsid -w nohup /bin/bash -c "$DETACHED_RUNNER" "${BASH_SOURCE[0]}" "$@" </dev/null >/dev/null 2>&1
  else
    setsid nohup /bin/bash -c "$DETACHED_RUNNER" "${BASH_SOURCE[0]}" "$@" </dev/null >/dev/null 2>&1
  fi
  exit $?
fi

runSelfUpgrade() {
  # ---- 되돌림 상태 -------------------------------------------------------------
  # 바꾼 것을 하나씩 기록해 두었다가, 어디서 실패하든 거꾸로 되돌린다(rollback_upgrade).
  #   SVC_STOPPED  서비스를 멈췄다            MOVED_ITEMS   옛 설치에서 새 디렉터리로 `mv` 한 것
  #   ENV_COPIED   env 를 복사했다(원본 유지)  SWAPPED_OLD   옛 설치를 백업 자리로 옮겼다
  #   SWAPPED_NEW  새 설치를 설치 자리로 옮겼다  UPGRADE_OK  끝까지 성공했다
  SVC_STOPPED=0; ENV_COPIED=0; SWAPPED_OLD=0; SWAPPED_NEW=0; UPGRADE_OK=0
  MOVED_ITEMS=""
  SITE_MODEL_REL="aot/databases/site_model"  # 3D 현장 모형: 사진·작업 파일·원격 서버 키
  SITE_MODEL_HOLD=""                         # 설치를 바꾸는 동안 잠시 두는 자리
  ROLLBACK_DONE=0
  NEW_INSTALL_DIR="${AOT_OPT_DIR}/AoT"
  FLAG_FILE="${NEW_INSTALL_DIR}/.upgrade"

  function error_found {
    printf "\n\n"
    printf "#### ERROR ####\n"
    printf "There was an error detected during the upgrade. Please review the log at /var/log/aot/aotupgrade.log\n"
    exit 1
  }

  # 시험용 고장 주입. AOT_UPGRADE_INJECT_FAIL=<단계> 이면 그 단계가 끝난 직후 실패한 것처럼 끝낸다.
  # 단계: after_stop, after_env_move, after_db_copy, after_swap. 운영에서는 설정하지 않는다.
  function inject_fail {
    if [ "$AOT_UPGRADE_INJECT_FAIL" = "$1" ] ; then
      printf "INJECTED FAILURE at %s (test only)\n" "$1"
      exit 97
    fi
  }

  function start_services {
    service aot start 2>/dev/null || true
    systemctl daemon-reload 2>/dev/null || true
    systemctl start aotflask aotmcp 2>/dev/null || service aotflask start 2>/dev/null || true
  }

  # 성공 이외의 모든 종료(오류·exit 1·신호)에서 호출된다.
  function rollback_upgrade {
    set +e
    [ "$ROLLBACK_DONE" = 1 ] && return
    ROLLBACK_DONE=1
    printf "\n#### Upgrade failed: restoring the previous version %s ####\n" "$CURRENT_VERSION"

    if [ "$SWAPPED_NEW" = 1 ] ; then NEW_LOC="$NEW_INSTALL_DIR" ; else NEW_LOC="$THIS_AOT_DIRECTORY" ; fi
    if [ "$SWAPPED_OLD" = 1 ] ; then OLD_LOC="$BACKUP_DIR" ; else OLD_LOC="$CURRENT_AOT_DIRECTORY" ; fi

    # 0) 새 설치가 이미 서비스를 켰을 수 있다. 디렉터리를 바꾸기 전에 다시 멈춘다.
    if [ "$SWAPPED_NEW" = 1 ] ; then
      service aot stop 2>/dev/null
      systemctl stop aotflask aotmcp 2>/dev/null
    fi

    # 1) 옛 설치에서 `mv` 로 가져온 것(env 등)을 옛 자리로 돌려놓는다.
    for ITEM in $MOVED_ITEMS ; do
      if [ -e "${NEW_LOC}/${ITEM}" ] && [ ! -e "${OLD_LOC}/${ITEM}" ] ; then
        printf "Restoring %s..." "$ITEM"
        if mv "${NEW_LOC}/${ITEM}" "${OLD_LOC}/${ITEM}" ; then printf "Done.\n" ; else printf "FAILED (manual: mv %s/%s %s/)\n" "$NEW_LOC" "$ITEM" "$OLD_LOC" ; fi
      fi
    done

    # 1-1) 3D 현장 모형 폴더는 임시 자리나 새 설치에 가 있을 수 있다. 옛 설치로 돌려놓는다.
    if [ -n "$SITE_MODEL_HOLD" ] && [ ! -e "${OLD_LOC}/${SITE_MODEL_REL}" ] ; then
      if [ -e "$SITE_MODEL_HOLD" ] || [ -L "$SITE_MODEL_HOLD" ] ; then FROM="$SITE_MODEL_HOLD" ; else FROM="${NEW_LOC}/${SITE_MODEL_REL}" ; fi
      if [ -e "$FROM" ] || [ -L "$FROM" ] ; then
        printf "Restoring %s..." "$SITE_MODEL_REL"
        if mv "$FROM" "${OLD_LOC}/${SITE_MODEL_REL}" ; then printf "Done.\n" ; else printf "FAILED (manual: mv %s %s/%s)\n" "$FROM" "$OLD_LOC" "$SITE_MODEL_REL" ; fi
      fi
    fi

    # 2) 새 설치가 설치 자리에 들어갔으면 치우고 옛 설치를 되돌린다(새 설치는 진단용으로 남긴다).
    if [ "$SWAPPED_NEW" = 1 ] && [ -d "$NEW_INSTALL_DIR" ] ; then
      FAILED_DIR="${AOT_BACKUP_ROOT}/AoT-failed-${NOW}"
      printf "Moving the failed new install to %s..." "$FAILED_DIR"
      if mv "$NEW_INSTALL_DIR" "$FAILED_DIR" ; then printf "Done.\n" ; else printf "FAILED\n" ; fi
    fi
    if [ "$SWAPPED_OLD" = 1 ] && [ -d "$BACKUP_DIR" ] && [ ! -e "$CURRENT_AOT_DIRECTORY" ] ; then
      printf "Moving the previous install back to %s..." "$CURRENT_AOT_DIRECTORY"
      if mv "$BACKUP_DIR" "$CURRENT_AOT_DIRECTORY" ; then printf "Done.\n" ; else printf "FAILED (manual: mv %s %s)\n" "$BACKUP_DIR" "$CURRENT_AOT_DIRECTORY" ; fi
    fi

    # 3) 멈춘 서비스를 다시 켠다.
    if [ "$SVC_STOPPED" = 1 ] ; then
      printf "Starting services again..."
      start_services
      printf "Done.\n"
    fi
  }

  # 종료할 때마다 실행된다. 성공이 아니면 되돌리고, 표시 파일이 1(진행 중)로 남지 않게 2(실패)로 바꾼다.
  function on_exit {
    RC=$?
    trap - EXIT
    if [ "$UPGRADE_OK" != 1 ] ; then
      rollback_upgrade
      if [ "$(cat "$FLAG_FILE" 2>/dev/null | head -c1)" = "1" ] ; then
        echo '2' > "$FLAG_FILE"
      fi
      printf "Upgrade failed (exit %s); the server was restored to version %s.\n" "$RC" "$CURRENT_VERSION"
    fi
    exit "$RC"
  }
  trap on_exit EXIT
  trap 'exit 143' TERM INT HUP

  printf "\n#### Beginning Upgrade Stage 2 of 3 ####\n\n"
  TIMER_START_stage_two=$SECONDS

  printf "RELEASE_WIPE = %s\n" "$RELEASE_WIPE"

  CURRENT_AOT_DIRECTORY=$( cd -P "${AOT_ROOT_LINK}" && pwd -P )
  CURRENT_AOT_INSTALL_DIRECTORY=$( cd -P "${AOT_ROOT_LINK}/.." && pwd -P )
  THIS_AOT_DIRECTORY=$( cd "$( dirname "${BASH_SOURCE[0]}" )/../.." && pwd -P )
  NOW=$(date +"%Y-%m-%d_%H-%M-%S")

  if [ "$CURRENT_AOT_DIRECTORY" == "$THIS_AOT_DIRECTORY" ] ; then
    printf "Cannot perform upgrade to the AoT instance already installed. Halting upgrade.\n"
    exit 1
  fi

  if [ -d "${CURRENT_AOT_DIRECTORY}" ] ; then
    printf "Found currently-installed version of AoT. Checking version...\n"
    CURRENT_VERSION=$("${CURRENT_AOT_INSTALL_DIRECTORY}"/AoT/env/bin/python3 "${CURRENT_AOT_INSTALL_DIRECTORY}"/AoT/aot/utils/github_release_info.py -c 2>/dev/null)
    MAJOR=$(echo "$CURRENT_VERSION" | cut -d. -f1)
    MINOR=$(echo "$CURRENT_VERSION" | cut -d. -f2)
    REVISION=$(echo "$CURRENT_VERSION" | cut -d. -f3)
    if [ -z "$MAJOR" ] || [ -z "$MINOR" ] || [ -z "$REVISION" ] ; then
      printf "Could not determine AoT version\n"
      exit 1
    else
      printf "AoT version found installed: %s.%s.%s\n" "${MAJOR}" "${MINOR}" "${REVISION}"
    fi
  else
    printf "Could not find a current version of AoT installed. Check the symlink /var/aot-root that is supposed to point to the install directory"
    exit 1
  fi

  ################################
  # Begin tests prior to upgrade #
  ################################

  printf "\n#### Beginning pre-upgrade checks ####\n\n"

  # --- GIS edition compatibility guard ---
  # The legacy 2D-map edition stores config as a single module (aot/config.py),
  # while this GIS edition uses a config package (aot/config/__init__.py). The two
  # editions have incompatible database schemas (separate alembic lineages), so an
  # in-place upgrade from 2D to GIS would corrupt the database. If the currently
  # installed version is the 2D edition, stop before anything is modified.
  if [ -f "${CURRENT_AOT_DIRECTORY}"/aot/config.py ] && [ ! -f "${CURRENT_AOT_DIRECTORY}"/aot/config/__init__.py ] ; then
    printf "\n\n#### UPGRADE BLOCKED: incompatible edition ####\n"
    printf "The installed version is the legacy 2D-map edition, but this release is the GIS\n"
    printf "edition, which uses a different and incompatible database schema. An in-place\n"
    printf "upgrade would corrupt your database, so it has been stopped before any change was\n"
    printf "made. Your current installation is untouched and still running.\n\n"
    printf "To move to the GIS edition, perform a FRESH INSTALL on a clean system and re-create\n"
    printf "your configuration. See: https://aot-inc.github.io/AoT/Upgrade-Backup-Restore/\n\n"
    echo '0' > "${CURRENT_AOT_DIRECTORY}"/.upgrade
    exit 1
  fi

  # Upgrade requires Python >= 3.8
  printf "Checking Python version...\n"
  if hash python3 2>/dev/null; then
    if ! python3 "${CURRENT_AOT_DIRECTORY}"/aot/scripts/upgrade_check.py --min_python_version "3.8"; then
      printf "Error: Incorrect Python version found. AoT requires Python >= 3.8.\n"
      echo '0' > "${CURRENT_AOT_DIRECTORY}"/.upgrade
      exit 1
    else
      printf "Python >= 3.8 found. Continuing with the upgrade.\n"
    fi
  else
    printf "\nError: python3 binary required in PATH to proceed with the upgrade.\n"
    echo '0' > "${CURRENT_AOT_DIRECTORY}"/.upgrade
    exit 1
  fi

  # If upgrading from version 7 and Python >= 3.6 found (from previous check), upgrade without wiping database
  if [[ "$MAJOR" == 7 ]] && [[ "$RELEASE_WIPE" = true ]]; then
    printf "Your system was found to have Python >= 3.6 installed. Proceeding with upgrade without wiping database.\n"
    RELEASE_WIPE=false
  fi

  printf "All pre-upgrade checks passed. Proceeding with upgrade.\n\n"

  ##############################
  # End tests prior to upgrade #
  ##############################

  THIS_VERSION=$("${CURRENT_AOT_DIRECTORY}"/env/bin/python3 "${THIS_AOT_DIRECTORY}"/aot/utils/github_release_info.py -c 2>/dev/null)
  printf "Upgrading AoT to version %s\n\n" "$THIS_VERSION"

  # 1) 서비스를 먼저 전부 멈춘다. env 를 옮긴 뒤에 멈추면 중간 실패 때 env 없이 서비스가
  #    반쯤 살아 있는 상태가 남는다. 데몬이 아니라 웹·MCP 서버도 WAL 모드로 DB 를 열고 있으므로
  #    복사 전에 함께 멈춘다(upgrade_post.sh 가 다시 켠다).
  SVC_STOPPED=1
  printf "Stopping the AoT daemon..."
  if ! service aot stop ; then
    printf "Error: Unable to stop the daemon. Continuing anyway...\n"
  fi
  printf "Done.\n"
  printf "Stopping the web and MCP servers..."
  systemctl stop aotflask aotmcp 2>/dev/null || service aotflask stop 2>/dev/null || true
  printf "Done.\n"
  inject_fail after_stop

  # 2) env 는 같은 파일시스템이면 이름만 바꾸는 `mv`(한 번에 일어나고 되돌리기 쉽다)로,
  #    다르면(예: /tmp 가 tmpfs) 복사한다. 다른 파일시스템 사이의 `mv` 는 888MB 를 복사한 뒤
  #    원본 삭제에 실패해 양쪽에 반쪽씩 남기는 일이 있었다. 복사하면 원본은 끝까지 그대로다.
  fs_id() { stat -c %d "$1" 2>/dev/null || stat -f %d "$1" 2>/dev/null ; }
  if [ -d "${CURRENT_AOT_DIRECTORY}"/env ] ; then
    # 초기화(wipe) 업그레이드는 뒤에서 새 env 를 지우므로 옮기지 않고 복사한다(되돌릴 원본을 남기려고).
    if [ "$RELEASE_WIPE" != true ] && [ -n "$(fs_id "${CURRENT_AOT_DIRECTORY}"/env)" ] && \
       [ "$(fs_id "${CURRENT_AOT_DIRECTORY}"/env)" = "$(fs_id "${THIS_AOT_DIRECTORY}")" ] ; then
      printf "Moving env directory (same filesystem, rename)..."
      MOVED_ITEMS="${MOVED_ITEMS} env"
      if ! mv "${CURRENT_AOT_DIRECTORY}"/env "${THIS_AOT_DIRECTORY}" ; then
        printf "Failed: Error while trying to move env directory.\n"
        error_found
      fi
    else
      printf "Copying env directory (different filesystem; the original stays in place)..."
      ENV_COPIED=1
      if ! cp -a "${CURRENT_AOT_DIRECTORY}"/env "${THIS_AOT_DIRECTORY}"/env ; then
        printf "Failed: Error while trying to copy env directory.\n"
        rm -rf "${THIS_AOT_DIRECTORY}"/env
        error_found
      fi
    fi
    if [ ! -d "${THIS_AOT_DIRECTORY}"/env ] ; then
      printf "Failed: env is missing from %s after the move.\n" "${THIS_AOT_DIRECTORY}"
      error_found
    fi
    printf "Done.\n"
  fi
  inject_fail after_env_move

  # Commits since the last checkpoint live only in aot.db-wal. A plain
  # `cp *.db` drops them silently (the 26.11.1 upgrade lost hours of edits on
  # two servers that way), so copy through the SQLite backup API instead.
  printf "Copying databases..."
  mkdir -p "${THIS_AOT_DIRECTORY}"/aot/databases
  if ! "${THIS_AOT_DIRECTORY}"/env/bin/python3 "${THIS_AOT_DIRECTORY}"/aot/scripts/copy_sqlite_dbs.py \
        "${CURRENT_AOT_DIRECTORY}"/aot/databases "${THIS_AOT_DIRECTORY}"/aot/databases ; then
    printf "Failed: Error while trying to copy databases."
    error_found
  fi
  printf "Done.\n"
  inject_fail after_db_copy

  if [ -f "${CURRENT_AOT_DIRECTORY}"/aot/config_override.py ] ; then
    printf "Copying config_override.py..."
    if ! cp "${CURRENT_AOT_DIRECTORY}"/aot/config_override.py "${THIS_AOT_DIRECTORY}"/aot/ ; then
      printf "Failed: Error while trying to copy config_override.py."
    fi
    printf "Done.\n"
  fi

  printf "Copying flask_secret_key..."
  if ! cp "${CURRENT_AOT_DIRECTORY}"/aot/databases/flask_secret_key "${THIS_AOT_DIRECTORY}"/aot/databases ; then
    printf "Failed: Error while trying to copy flask_secret_key."
  fi
  printf "Done.\n"

  # Copy SSL certificate files if they exist (not the directory to avoid nesting)
  if [ -f "${CURRENT_AOT_DIRECTORY}"/aot/aot_flask/ssl_certs/server.crt ] && \
     [ -f "${CURRENT_AOT_DIRECTORY}"/aot/aot_flask/ssl_certs/server.key ]; then
    printf "Copying SSL certificates..."
    mkdir -p "${THIS_AOT_DIRECTORY}"/aot/aot_flask/ssl_certs
    if ! cp -p "${CURRENT_AOT_DIRECTORY}"/aot/aot_flask/ssl_certs/server.* \
              "${THIS_AOT_DIRECTORY}"/aot/aot_flask/ssl_certs/ 2>/dev/null ; then
      printf "Warning: Error while trying to copy SSL certificates. New certificates will be generated.\n"
    else
      printf "Done.\n"
    fi
  else
    printf "No valid SSL certificates found in current install. New certificates will be generated after upgrade.\n"
  fi

  # TODO: Remove in next major release
  if [ -d "${CURRENT_AOT_DIRECTORY}"/aot/controllers/custom_controllers ] ; then
    printf "Copying aot/controllers/custom_controllers..."
    if ! cp "${CURRENT_AOT_DIRECTORY}"/aot/controllers/custom_controllers/*.py "${THIS_AOT_DIRECTORY}"/aot/functions/custom_functions/ ; then
      printf "Failed: Error while trying to copy aot/controllers/custom_controllers"
      error_found
    fi
    printf "Done.\n"
  fi

  if [ -d "${CURRENT_AOT_DIRECTORY}"/aot/functions/custom_functions ] ; then
    printf "Copying aot/functions/custom_functions..."
    if ! cp "${CURRENT_AOT_DIRECTORY}"/aot/functions/custom_functions/*.py "${THIS_AOT_DIRECTORY}"/aot/functions/custom_functions/ ; then
      printf "Failed: Error while trying to copy aot/functions/custom_functions"
      error_found
    fi
    printf "Done.\n"
  fi

  if [ -d "${CURRENT_AOT_DIRECTORY}"/aot/actions/custom_actions ] ; then
    printf "Copying aot/actions/custom_actions..."
    if ! cp "${CURRENT_AOT_DIRECTORY}"/aot/actions/custom_actions/*.py "${THIS_AOT_DIRECTORY}"/aot/actions/custom_actions/ ; then
      printf "Failed: Error while trying to copy aot/actions/custom_actions"
      error_found
    fi
    printf "Done.\n"
  fi

  if [ -d "${CURRENT_AOT_DIRECTORY}"/aot/inputs/custom_inputs ] ; then
    printf "Copying aot/inputs/custom_inputs..."
    if ! cp "${CURRENT_AOT_DIRECTORY}"/aot/inputs/custom_inputs/*.py "${THIS_AOT_DIRECTORY}"/aot/inputs/custom_inputs/ ; then
      printf "Failed: Error while trying to copy aot/inputs/custom_inputs"
      error_found
    fi
    printf "Done.\n"
  fi

  if [ -d "${CURRENT_AOT_DIRECTORY}"/aot/outputs/custom_outputs ] ; then
    printf "Copying aot/outputs/custom_outputs..."
    if ! cp "${CURRENT_AOT_DIRECTORY}"/aot/outputs/custom_outputs/*.py "${THIS_AOT_DIRECTORY}"/aot/outputs/custom_outputs/ ; then
      printf "Failed: Error while trying to copy aot/outputs/custom_outputs"
      error_found
    fi
    printf "Done.\n"
  fi

  if [ -d "${CURRENT_AOT_DIRECTORY}"/aot/widgets/custom_widgets ] ; then
    printf "Copying aot/widgets/custom_widgets..."
    if ! cp "${CURRENT_AOT_DIRECTORY}"/aot/widgets/custom_widgets/*.py "${THIS_AOT_DIRECTORY}"/aot/widgets/custom_widgets/ ; then
      printf "Failed: Error while trying to copy aot/widgets/custom_widgets"
      error_found
    fi
    printf "Done.\n"
  fi

  if [ -d "${CURRENT_AOT_DIRECTORY}"/aot/user_python_code ] ; then
    printf "Copying aot/user_python_code..."
    if ! cp "${CURRENT_AOT_DIRECTORY}"/aot/user_python_code/*.py "${THIS_AOT_DIRECTORY}"/aot/user_python_code/ ; then
      printf "Failed: Error while trying to copy aot/user_python_code"
      error_found
    fi
    printf "Done.\n"
  fi

  if [ -d "${CURRENT_AOT_DIRECTORY}"/aot/note_attachments ] ; then
    printf "Copying aot/note_attachments..."
    if ! cp -r "${CURRENT_AOT_DIRECTORY}"/aot/note_attachments "${THIS_AOT_DIRECTORY}"/aot/ ; then
      printf "Failed: Error while trying to copy aot/note_attachments"
      error_found
    fi
    printf "Done.\n"
  fi

  # Files that users upload at runtime. The release tarball ships none of them,
  # so anything not carried over here stays in the /var/AoT-backups copy and the
  # new install serves 404s for every note photo and map overlay image (native
  # installs lost them this way on every upgrade). Paths mirror aot/config
  # (PATH_NOTE_ATTACHMENTS, PATH_FACILITY_PHOTOS, PATH_GEO_ZONE_PHOTOS,
  # PATH_NOTICE_ATTACHMENTS -> uploads/*) and the Flask static uploads
  # (geo_overlays incl. tiles/, model_assets). note_attachments is the legacy
  # top-level folder that setup still creates.
  # "src/." + mkdir -p merges into the new tree, so a folder that already exists
  # there is not nested one level deeper the way `cp -r dir dest/` would do.
  for USER_DATA_DIR in uploads note_attachments aot/aot_flask/static/uploads ; do
    if [ -d "${CURRENT_AOT_DIRECTORY}"/"${USER_DATA_DIR}" ] ; then
      printf "Copying %s..." "${USER_DATA_DIR}"
      if ! mkdir -p "${THIS_AOT_DIRECTORY}"/"${USER_DATA_DIR}" || \
         ! cp -a "${CURRENT_AOT_DIRECTORY}"/"${USER_DATA_DIR}"/. "${THIS_AOT_DIRECTORY}"/"${USER_DATA_DIR}"/ ; then
        printf "Failed: Error while trying to copy %s" "${USER_DATA_DIR}"
        error_found
      fi
      printf "Done.\n"
    fi
  done

  if [ -d "${CURRENT_AOT_DIRECTORY}"/aot/aot_flask/static/js/user_js ] ; then
    printf "Copying aot/aot_flask/static/js/user_js..."
    if ! cp -r "${CURRENT_AOT_DIRECTORY}"/aot/aot_flask/static/js/user_js "${THIS_AOT_DIRECTORY}"/aot/aot_flask/static/js/ ; then
      printf "Failed: Error while trying to copy aot/aot_flask/static/js/user_js"
      error_found
    fi
    printf "Done.\n"
  fi

  if [ -d "${CURRENT_AOT_DIRECTORY}"/aot/aot_flask/static/css/user_css ] ; then
    printf "Copying aot/aot_flask/static/css/user_css..."
    if ! cp -r "${CURRENT_AOT_DIRECTORY}"/aot/aot_flask/static/css/user_css "${THIS_AOT_DIRECTORY}"/aot/aot_flask/static/css/ ; then
      printf "Failed: Error while trying to copy aot/aot_flask/static/css/user_css"
      error_found
    fi
    printf "Done.\n"
  fi

  if [ -d "${CURRENT_AOT_DIRECTORY}"/aot/aot_flask/static/fonts/user_fonts ] ; then
    printf "Copying aot/aot_flask/static/fonts/user_fonts..."
    if ! cp -r "${CURRENT_AOT_DIRECTORY}"/aot/aot_flask/static/fonts/user_fonts "${THIS_AOT_DIRECTORY}"/aot/aot_flask/static/fonts/ ; then
      printf "Failed: Error while trying to copy aot/aot_flask/static/fonts/user_fonts"
      error_found
    fi
    printf "Done.\n"
  fi

  if [ -d "${CURRENT_AOT_DIRECTORY}"/aot/user_scripts ] ; then
    printf "Copying aot/user_scripts..."
    if ! cp -r "${CURRENT_AOT_DIRECTORY}"/aot/user_scripts "${THIS_AOT_DIRECTORY}"/aot/ ; then
      printf "Failed: Error while trying to copy aot/user_scripts"
      error_found
    fi
    printf "Done.\n"
  fi

  if [ -d "${CURRENT_AOT_DIRECTORY}"/output_usage_reports ] ; then
    printf "Moving output_usage_reports directory..."
    MOVED_ITEMS="${MOVED_ITEMS} output_usage_reports"
    if ! mv "${CURRENT_AOT_DIRECTORY}"/output_usage_reports "${THIS_AOT_DIRECTORY}" ; then
      printf "Failed: Error while trying to move output_usage_reports directory.\n"
    fi
    printf "Done.\n"
  fi

  if [ -d "${CURRENT_AOT_DIRECTORY}"/cameras ] ; then
    printf "Moving cameras directory..."
    MOVED_ITEMS="${MOVED_ITEMS} cameras"
    if ! mv "${CURRENT_AOT_DIRECTORY}"/cameras "${THIS_AOT_DIRECTORY}" ; then
      printf "Failed: Error while trying to move cameras directory.\n"
    fi
    printf "Done.\n"
  fi

  if [ -d "${CURRENT_AOT_DIRECTORY}"/.upgrade ] ; then
    printf "Moving .upgrade file..."
    if ! mv "${CURRENT_AOT_DIRECTORY}"/.upgrade "${THIS_AOT_DIRECTORY}" ; then
      printf "Failed: Error while trying to move .upgrade file.\n"
    fi
    printf "Done.\n"
  fi

  # 3D 현장 모형(사진이 수 GB 가 될 수 있다)은 복사하지 않고 이름만 바꾼다. 새 설치는
  # 아직 /tmp(tmpfs 일 수 있다)에 있으므로, 설치 폴더 옆(같은 파일시스템)에 잠시 두었다가
  # 설치를 바꾼 뒤에 넣는다. 백업 자리로 따라가지 않아야 /var 로 수 GB 가 복사되지 않는다.
  # 초기화(wipe) 업그레이드는 지도 레이어가 없어지므로 옮기지 않고 백업에 남긴다.
  if [ "$RELEASE_WIPE" != true ] && [ -d "${CURRENT_AOT_DIRECTORY}/${SITE_MODEL_REL}" ] ; then
    SITE_MODEL_HOLD="${CURRENT_AOT_INSTALL_DIRECTORY}/.aot-site-model-${NOW}"
    printf "Moving 3D site model files..."
    if ! mv "${CURRENT_AOT_DIRECTORY}/${SITE_MODEL_REL}" "$SITE_MODEL_HOLD" ; then
      printf "Failed: Error while trying to move %s.\n" "$SITE_MODEL_REL"
      error_found
    fi
    printf "Done.\n"
  fi

  mkdir -p "${AOT_BACKUP_ROOT}"

  BACKUP_DIR="${AOT_BACKUP_ROOT}/AoT-backup-${NOW}-${CURRENT_VERSION}"

  printf "Moving current AoT install from %s to %s..." "${CURRENT_AOT_DIRECTORY}" "${BACKUP_DIR}"
  if ! mv "${CURRENT_AOT_DIRECTORY}" "${BACKUP_DIR}" ; then
    printf "Failed: Error while trying to move old AoT install from %s to %s.\n" "${CURRENT_AOT_DIRECTORY}" "${BACKUP_DIR}"
    error_found
  fi
  SWAPPED_OLD=1
  printf "Done.\n"

  mkdir -p "${AOT_OPT_DIR}"

  printf "Moving downloaded AoT version from %s to %s..." "${THIS_AOT_DIRECTORY}" "${NEW_INSTALL_DIR}"
  if ! mv "${THIS_AOT_DIRECTORY}" "${NEW_INSTALL_DIR}" ; then
    printf "Failed: Error while trying to move new AoT install from %s to %s.\n" "${THIS_AOT_DIRECTORY}" "${NEW_INSTALL_DIR}"
    error_found
  fi
  SWAPPED_NEW=1
  printf "Done.\n"

  if [ -n "$SITE_MODEL_HOLD" ] ; then
    printf "Placing 3D site model files in the new install..."
    if [ -e "${NEW_INSTALL_DIR}/${SITE_MODEL_REL}" ] || \
       ! mkdir -p "${NEW_INSTALL_DIR}/aot/databases" || \
       ! mv "$SITE_MODEL_HOLD" "${NEW_INSTALL_DIR}/${SITE_MODEL_REL}" ; then
      printf "Failed: Error while trying to place %s.\n" "$SITE_MODEL_REL"
      error_found
    fi
    printf "Done.\n"
  fi
  inject_fail after_swap

  sleep "${AOT_UPGRADE_SETTLE_SECS:-30}"

  cd "${NEW_INSTALL_DIR}" || error_found

  ############################################
  # Begin tests prior to post-upgrade script #
  ############################################

  if [ "$RELEASE_WIPE" = true ] ; then
    # Instructed to wipe configuration files (database, virtualenv)

    if [ -d "${NEW_INSTALL_DIR}/env" ] ; then
      printf "Removing virtualenv at %s/env..." "${NEW_INSTALL_DIR}"
      if ! rm -rf "${NEW_INSTALL_DIR}/env" ; then
        printf "Failed: Error while trying to delete virtualenv at %s/env.\n" "${NEW_INSTALL_DIR}"
      fi
      printf "Done.\n"
    fi

    if [ -f "${NEW_INSTALL_DIR}/aot/databases/aot.db" ] ; then
      printf "Removing database at %s/aot/databases/aot.db..." "${NEW_INSTALL_DIR}"
      if ! rm -f "${NEW_INSTALL_DIR}/aot/databases/aot.db" ; then
        printf "Failed: Error while trying to delete database at %s/aot/databases/aot.db.\n" "${NEW_INSTALL_DIR}"
      fi
      printf "Done.\n"
    fi

  fi

  printf "\n#### Completed Upgrade Stage 2 of 3 in %s seconds ####\n" "$((SECONDS - TIMER_START_stage_two))"

  ##########################################
  # End tests prior to post-upgrade script #
  ##########################################

  printf "\n#### Beginning Upgrade Stage 3 of 3 ####\n\n"
  TIMER_START_stage_three=$SECONDS

  printf "Running post-upgrade script...\n"
  if ! ${NEW_INSTALL_DIR}/aot/scripts/upgrade_post.sh ; then
    printf "Failed: Error while running post-upgrade script.\n"
    error_found
  fi

  printf "\n#### Completed Upgrade Stage 3 of 3 in %s seconds ####\n\n" "$((SECONDS - TIMER_START_stage_three))"

  printf "Upgrade completed. Review the log to ensure no critical errors were encountered\n"

  #############################
  # Begin tests after upgrade #
  #############################



  ###########################
  # End tests after upgrade #
  ###########################

  UPGRADE_OK=1
  # 업그레이드 백업에는 사진을 넣지 않지만, 원격 서버 설정(키)은 남긴다.
  if [ -f "${NEW_INSTALL_DIR}/${SITE_MODEL_REL}/remote.json" ] && [ -n "$SITE_MODEL_HOLD" ] ; then
    if ! mkdir -p -m 700 "${BACKUP_DIR}/${SITE_MODEL_REL}" || \
       ! cp -p "${NEW_INSTALL_DIR}/${SITE_MODEL_REL}/remote.json" "${BACKUP_DIR}/${SITE_MODEL_REL}/" ; then
      printf "Warning: could not copy the 3D site model server setting into the backup.\n"
    fi
  fi
  echo '0' > "${NEW_INSTALL_DIR}/.upgrade"

  exit 0
}

runSelfUpgrade
