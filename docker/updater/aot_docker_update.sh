#!/bin/sh
# =============================================================================
# AoT Docker updater
#
# Applies an AoT update on a Docker deployment: back up, pull, swap the image
# tag, recreate the containers, verify, and roll back if verification fails.
#
# Why this is a separate process at all: `docker compose up -d` recreates the
# container that ran it, so the app cannot update itself -- the command dies
# halfway through. This runs either
#
#   * in the opt-in updater sidecar (docker/docker-compose.updater.yml), or
#   * directly on the host  (./aot_docker_update.sh --project-dir /opt/AoT ...)
#
# and in both cases it is deliberately NOT part of the set of services it
# recreates, so it survives its own work.
#
# The request it acts on is data, not a command: it carries a version number
# and nothing else. The image repository is fixed below and never comes from
# the request, so write access to the state volume cannot turn into "run any
# image you like on this host".
#
# Two ways to see the checkout (docker/docker-compose.prod.yml and docker/.env):
#
#   * mount mode (the sidecar): the checkout is mounted at AOT_PROJECT_MOUNT
#     (/project). Its host path is read from this container's own mount table,
#     and compose is run with --project-directory <host path>, so the relative
#     bind mounts in the compose file resolve to host paths exactly as they do
#     when an admin runs compose on the host. Nobody has to type the path.
#   * path mode (host systemd timer, older sidecars): AOT_PROJECT_DIR is the
#     checkout, readable at the same path.
#
# On every update the stack files (the compose files) are copied from the
# image being installed over the checkout, so a release that changes them
# reaches installs updated from the web. The sidecar is the stock docker CLI
# image and loads this script out of the installed AoT image; after a
# successful update it reloads the new version's copy, and recreates its own
# container when its compose service changed (AOT_UPDATER_STACK).
# docs/design/docker-auto-update.md
#
# Exit codes (one-shot mode): 0 success, 1 failure, 2 bad invocation.
# =============================================================================
set -u

# The handshake version this script speaks, published in the heartbeat. The app
# uses it to tell a sidecar that predates stack-file sync and self-update (no
# protocol field, i.e. 1) from a current one, and to show the one-time switch.
UPDATER_PROTOCOL=2

# ---------------------------------------------------------------------------
# Configuration (env, all overridable; defaults match docker-compose.prod.yml)
# ---------------------------------------------------------------------------
PROJECT_MOUNT="${AOT_PROJECT_MOUNT:-}"
# Host path of the checkout. Discovered in mount mode; may be given explicitly.
HOST_PROJECT_DIR="${AOT_HOST_PROJECT_DIR:-}"
# Sidecar: the path this script runs from, loaded out of the installed AoT
# image. After a successful update it is replaced with the target image's copy
# and the loop restarts on it. Never a path in aot_data, which the app can
# write: a script there would let a compromised app run anything with the
# Docker socket.
SELF_SCRIPT="${AOT_UPDATER_SELF:-}"
# Version of the updater's own compose service this container was created from
# (docker-compose.updater.yml sets it). Empty outside the sidecar.
UPDATER_STACK="${AOT_UPDATER_STACK:-}"
PROJECT_DIR="${AOT_PROJECT_DIR:-/opt/AoT}"
COMPOSE_FILE="${AOT_COMPOSE_FILE:-docker/docker-compose.prod.yml}"
ENV_FILE="${AOT_ENV_FILE:-}"
STATE_DIR="${AOT_UPDATE_DIR:-/state/update}"
HEALTH_URL="${AOT_HEALTH_URL:-http://aot-app/health}"
HEALTH_KEY="${AOT_HEALTH_KEY:-}"
HEALTH_TIMEOUT="${AOT_HEALTH_TIMEOUT:-300}"
POLL_INTERVAL="${AOT_UPDATE_POLL:-15}"
APP_SERVICE="${AOT_APP_SERVICE:-aot-app}"
SERVICES="${AOT_UPDATE_SERVICES:-aot-app aot_daemon aot_mcp aot_twin}"
DAEMON_SERVICE="${AOT_DAEMON_SERVICE:-aot_daemon}"
PRUNE="${AOT_UPDATE_PRUNE:-0}"

# The image repository. Overridable by the operator (private mirrors, and the
# end-to-end tests), but NEVER by the request file -- that is the whole point.
# Whoever can set this env var can already start containers on this host; the
# property being protected is that write access to the shared state volume
# cannot be escalated into running an arbitrary image.
IMAGE_REPO="${AOT_IMAGE_REPO:-ghcr.io/aot-inc/aot}"

REQUEST_FILE="$STATE_DIR/request.json"
STATUS_FILE="$STATE_DIR/status.json"
HEARTBEAT_FILE="$STATE_DIR/heartbeat.json"
LOG_FILE="$STATE_DIR/update.log"
LOCK_DIR="$STATE_DIR/updater.lock"
# Written by the app on first use when AOT_HEALTH_KEY is not set, so the health
# gate works without anyone generating a secret by hand.
HEALTH_KEY_FILE="$STATE_DIR/health.key"

# Stack files that travel inside the release image (under /app) and are copied
# over the checkout on update. Paths are relative to the checkout root.
# docker/updater/* is only refreshed where the checkout already has it (a git
# clone using the host systemd timer); the sidecar loads it from the image.
STACK_FILES="docker/docker-compose.prod.yml docker/docker-compose.updater.yml docker/.env.prod.example docker/updater/aot_docker_update.sh docker/updater/aot_updater_switch.sh"
# Files this run replaced (for the rollback to put back).
STACK_CHANGED=""
STACK_TMP=""

MODE="loop"

# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
log() {
    _line="$(date '+%Y-%m-%d %H:%M:%S') $*"
    echo "$_line"
    [ -d "$STATE_DIR" ] && echo "$_line" >> "$LOG_FILE"
    return 0
}

json_escape() {
    # Escapes backslashes, quotes and newlines for embedding in JSON.
    printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' | tr '\n' ' '
}

# write_atomic <path>  (content on stdin)
write_atomic() {
    _dest="$1"
    _tmp="$_dest.partial"
    cat > "$_tmp" && mv -f "$_tmp" "$_dest"
}

# status <state> <message>
status() {
    _state="$1"
    _message="$(json_escape "${2:-}")"
    write_atomic "$STATUS_FILE" <<EOF
{
  "id": "$(json_escape "$REQUEST_ID")",
  "state": "$_state",
  "target": "$(json_escape "$TARGET")",
  "from_version": "$(json_escape "$FROM_VERSION")",
  "previous_tag": "$(json_escape "$PREVIOUS_TAG")",
  "backup": "$(json_escape "$BACKUP_DIR")",
  "message": "$_message",
  "updated_at": $(date +%s)
}
EOF
}

heartbeat() {
    write_atomic "$HEARTBEAT_FILE" <<EOF
{"timestamp": $(date +%s), "version": "$UPDATER_PROTOCOL", "stack": "$(json_escape "$UPDATER_STACK")"}
EOF
}

# Directory this process reads and writes the checkout through.
local_dir() {
    if [ -n "$PROJECT_MOUNT" ]; then echo "$PROJECT_MOUNT"; else echo "$PROJECT_DIR"; fi
}

# normalize_host_path <path>
# Docker Desktop for Windows reports bind sources as C:\path. A Linux compose
# client cannot join paths onto that, and the engine accepts the same location
# as /run/desktop/mnt/host/c/path. (Not yet tried on a Windows host.)
normalize_host_path() {
    case "$1" in
        [A-Za-z]:[\\/]*)
            _drive="$(printf '%s' "$1" | cut -c1 | tr 'A-Z' 'a-z')"
            _rest="$(printf '%s' "$1" | cut -c3- | tr '\\' '/')"
            echo "/run/desktop/mnt/host/$_drive$_rest"
            ;;
        *) echo "$1" ;;
    esac
}

# Mount mode: find the host path of $PROJECT_MOUNT in this container's own
# mount table. Compose resolved the `..` source on the host when it created the
# container, so the answer is already in Docker -- nobody has to type it.
discover_host_project_dir() {
    [ -n "$HOST_PROJECT_DIR" ] && return 0
    _src="$(docker inspect "$(hostname)" --format \
        '{{range .Mounts}}{{if eq .Destination "'"$PROJECT_MOUNT"'"}}{{.Source}}{{end}}{{end}}' 2>/dev/null)"
    [ -n "$_src" ] || return 1
    HOST_PROJECT_DIR="$(normalize_host_path "$_src")"
}

# Directory compose treats as the project directory: the host-side directory
# holding the compose file. Relative paths in the compose file resolve against
# it and are handed to the host daemon verbatim, so it must be the HOST path --
# in mount mode that is NOT the path this process reads the file through.
compose_project_dir() {
    _cdir="$(dirname "$COMPOSE_FILE")"
    if [ -n "$PROJECT_MOUNT" ]; then
        echo "${HOST_PROJECT_DIR%/}/$_cdir"
    else
        echo "${PROJECT_DIR%/}/$_cdir"
    fi
}

# compose_with <compose file as this process sees it> <args...>
compose_with() {
    _file="$1"
    shift
    _env="$(resolve_env_file)"
    if [ -f "$_env" ]; then
        docker compose --project-directory "$(compose_project_dir)" \
            --env-file "$_env" -f "$_file" "$@"
    else
        docker compose --project-directory "$(compose_project_dir)" -f "$_file" "$@"
    fi
}

compose() {
    # The base file only: the updater's own service lives in the overlay, so
    # recreating "the stack" never recreates the process doing it.
    compose_with "$(local_dir)/$COMPOSE_FILE" "$@"
}

app_container() {
    compose ps -q "$APP_SERVICE" 2>/dev/null | head -n 1
}

# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------
valid_target() {
    echo "$1" | grep -Eq '^[0-9]{2}\.[0-9]{2}\.[0-9]+$'
}

resolve_env_file() {
    if [ -n "$ENV_FILE" ]; then
        echo "$ENV_FILE"
        return
    fi
    # Compose reads .env from the project directory, which defaults to the
    # directory holding the compose file.
    echo "$(local_dir)/$(dirname "$COMPOSE_FILE")/.env"
}

current_tag() {
    _env="$(resolve_env_file)"
    if [ -f "$_env" ]; then
        _tag="$(grep -E '^AOT_IMAGE_TAG=' "$_env" | tail -n 1 | cut -d= -f2- | tr -d '\r')"
        [ -n "$_tag" ] && { echo "$_tag"; return; }
    fi
    echo "latest"
}

# set_tag <new_tag> <second_key> <second_value>
#
# AOT_IMAGE_TAG_PREV must always name a version that WORKED -- somebody reading
# it to roll back by hand has to land somewhere safe. So a rollback records the
# version it fled as AOT_IMAGE_TAG_FAILED instead, and leaves PREV alone.
set_tag() {
    _new="$1"
    _key="$2"
    _val="$3"
    _env="$(resolve_env_file)"
    touch "$_env" 2>/dev/null || {
        log "ERROR: cannot write $_env"
        return 1
    }
    # The tag is the only record of what to go back to, and it has to survive
    # this process dying, so it lives in .env rather than in memory.
    _tmp="$_env.aot-update"
    grep -vE "^(AOT_IMAGE_TAG|$_key)=" "$_env" > "$_tmp" 2>/dev/null || true
    echo "AOT_IMAGE_TAG=$_new" >> "$_tmp"
    echo "$_key=$_val" >> "$_tmp"
    mv -f "$_tmp" "$_env"
}

# health_field <json> <key>   -- values are strings or null; no jq in docker:cli
health_field() {
    # shellcheck disable=SC2020  # intentional 1:1 map: , { } all become newlines
    printf '%s' "$1" | tr ',{}' '\n\n\n' \
        | grep "\"$2\"" | head -n 1 \
        | sed -e 's/^[^:]*: *//' -e 's/^"//' -e 's/"$//' -e 's/ *$//'
}

health_key() {
    if [ -n "$HEALTH_KEY" ]; then
        echo "$HEALTH_KEY"
    elif [ -f "$HEALTH_KEY_FILE" ]; then
        head -n 1 "$HEALTH_KEY_FILE" 2>/dev/null | tr -d ' \r\n'
    fi
}

# http_get <url> [key]  -- curl where there is one (host), busybox wget in the
# stock docker CLI image. Both fail on HTTP errors.
http_get() {
    if command -v curl >/dev/null 2>&1; then
        if [ -n "${2:-}" ]; then
            curl -fsS --max-time 10 -H "X-AOT-HEALTH-KEY: $2" "$1" 2>/dev/null
        else
            curl -fsS --max-time 10 "$1" 2>/dev/null
        fi
    elif [ -n "${2:-}" ]; then
        wget -q -T 10 -O - --header "X-AOT-HEALTH-KEY: $2" "$1" 2>/dev/null
    else
        wget -q -T 10 -O - "$1" 2>/dev/null
    fi
}

fetch_health() {
    _key="$(health_key)"
    if [ -z "$_key" ]; then
        # The app writes the shared key the first time /health is asked, so an
        # anonymous probe is what creates it. Ask once, then use it.
        http_get "$HEALTH_URL" >/dev/null
        _key="$(health_key)"
    fi
    http_get "$HEALTH_URL" "$_key"
}

# wait_health <expected_version> <expected_alembic|"">
# Succeeds only when the app both serves AND reports the build we expect.
# "It answered 200" is not enough: during a rollback the old container answers
# 200 too, and during a failed migration the new one does.
wait_health() {
    _want_version="$1"
    _want_alembic="${2:-}"
    _deadline=$(( $(date +%s) + HEALTH_TIMEOUT ))
    _last=""

    while [ "$(date +%s)" -lt "$_deadline" ]; do
        _body="$(fetch_health)"
        if [ -n "$_body" ]; then
            _version="$(health_field "$_body" version)"
            _alembic="$(health_field "$_body" alembic_revision)"
            if [ -z "$_version" ]; then
                # Detail is gated; without it we cannot tell the new build from
                # the old one, so refusing here is the honest answer.
                _last="health responded but withheld version detail (set AOT_HEALTH_KEY)"
            elif [ "$_version" != "$_want_version" ]; then
                _last="serving $_version, waiting for $_want_version"
            elif [ -n "$_want_alembic" ] && [ "$_alembic" != "$_want_alembic" ]; then
                _last="schema at ${_alembic:-none}, expected $_want_alembic"
            else
                log "health OK: version=$_version schema=${_alembic:-unknown}"
                return 0
            fi
        else
            _last="no response yet"
        fi
        sleep 5
    done

    log "health gate FAILED after ${HEALTH_TIMEOUT}s: $_last"
    return 1
}

expected_alembic_for() {
    # Ask the new image what schema revision it targets, so a migration that
    # silently did not run is caught here instead of weeks later. Best effort:
    # a probe failure must not fail the update on its own.
    docker run --rm --entrypoint python \
        -e PYTHONPATH=/app -w /app "$IMAGE_REPO:$1" \
        -c 'from aot.config import ALEMBIC_VERSION; print(ALEMBIC_VERSION)' \
        2>/dev/null | tail -n 1
}

# ---------------------------------------------------------------------------
# The update itself
# ---------------------------------------------------------------------------
do_backup() {
    _cid="$(app_container)"
    if [ -z "$_cid" ]; then
        log "ERROR: could not find the $APP_SERVICE container; is the stack running?"
        return 1
    fi

    _space="$(docker exec "$_cid" python -m aot.utils.docker_backup_cli --estimate 2>/dev/null)"
    _ok="$(echo "$_space" | awk '{print $4}')"
    if [ "$_ok" = "0" ]; then
        log "ERROR: not enough free space for a pre-update backup ($_space)"
        return 1
    fi

    # docker_backup_cli.py's contract is one clean line on stdout, but this
    # value drives --restore during a rollback, so a stray line from anywhere
    # in that dependency chain must not become part of the path. Take the
    # last non-empty line rather than trusting the contract blindly.
    _backup_raw="$(docker exec "$_cid" python -m aot.utils.docker_backup_cli --create)"
    BACKUP_DIR="$(printf '%s\n' "$_backup_raw" | awk 'NF{line=$0} END{print line}')"
    if [ -z "$BACKUP_DIR" ]; then
        log "ERROR: backup failed"
        return 1
    fi
    log "backup created: $BACKUP_DIR"
}

restore_backup() {
    [ -n "$BACKUP_DIR" ] || return 1
    _cid="$(app_container)"
    [ -n "$_cid" ] || return 1
    log "restoring pre-update backup: $BACKUP_DIR"
    docker exec "$_cid" python -m aot.utils.docker_backup_cli --restore "$BACKUP_DIR"
}

recreate() {
    # Stop the daemon first and let it take its time: docker-compose.prod.yml
    # gives it stop_grace_period 180s so it can send Shutdown State to the
    # outputs and flush its audit trail. Killing that halfway is how a farm
    # ends up with a valve stuck open.
    log "stopping $DAEMON_SERVICE (graceful, may take up to 180s)"
    compose stop "$DAEMON_SERVICE" >/dev/null 2>&1 || true
    log "recreating: $SERVICES"
    # shellcheck disable=SC2086
    compose up -d $SERVICES
}

# ---------------------------------------------------------------------------
# Stack files: the compose file and the updater itself come from the image
# ---------------------------------------------------------------------------
# Without this an update swaps the image and nothing else: a release that adds
# a service or an env var to the compose file never reaches an install that is
# updated from the web (#822 had to work around exactly that for aot_twin).

# copy_preserving <src> <dest>
# Writes into the existing file when there is one, so the owner and mode of the
# user's checkout stay as they were (this process is root; a root-owned file in
# the checkout would break the user's own git pull). A new file takes the owner
# of its directory.
copy_preserving() {
    _src="$1"
    _dest="$2"
    if [ -f "$_dest" ]; then
        cat "$_src" > "$_dest" || return 1
    else
        mkdir -p "$(dirname "$_dest")" || return 1
        cp "$_src" "$_dest" || return 1
        _owner="$(stat -c '%u:%g' "$(dirname "$_dest")" 2>/dev/null)"
        [ -n "$_owner" ] && chown "$_owner" "$_dest" 2>/dev/null
        case "$_dest" in *.sh) chmod 755 "$_dest" 2>/dev/null ;; esac
    fi
    return 0
}

cleanup_stack_tmp() {
    [ -n "$STACK_TMP" ] && rm -rf "$STACK_TMP"
    STACK_TMP=""
}

# fetch_stack_files <tag>  -> STACK_TMP holds docker/... from that image
fetch_stack_files() {
    cleanup_stack_tmp
    STACK_TMP="$(mktemp -d "${TMPDIR:-/tmp}/aot-stack.XXXXXX")" || return 1
    docker run --rm --entrypoint tar "$IMAGE_REPO:$1" -C /app -cf - docker \
        2>/dev/null | tar -xf - -C "$STACK_TMP" 2>/dev/null
    [ -f "$STACK_TMP/$COMPOSE_FILE" ]
}

# sync_stack_files <tag>
# 0: files are now the target's (or the target carries none -- older images).
# 1: the target's compose file does not work with this install; nothing changed.
sync_stack_files() {
    STACK_CHANGED=""
    if ! fetch_stack_files "$1"; then
        log "target image carries no stack files; keeping the current compose file"
        cleanup_stack_tmp
        return 0
    fi
    # Same env file, same project directory, the target's compose file: if that
    # does not even parse here, recreating with it would leave nothing running.
    if ! compose_with "$STACK_TMP/$COMPOSE_FILE" config -q >/dev/null 2>&1; then
        log "ERROR: the compose file in $1 does not validate with this install's .env"
        compose_with "$STACK_TMP/$COMPOSE_FILE" config -q 2>&1 | head -n 5 \
            | while read -r _l; do log "       $_l"; done
        cleanup_stack_tmp
        return 1
    fi
    _dir="$(local_dir)"
    for _f in $STACK_FILES; do
        [ -f "$STACK_TMP/$_f" ] || continue
        case "$_f" in
            docker/updater/*) [ -f "$_dir/$_f" ] || continue ;;
        esac
        if [ -f "$_dir/$_f" ] && cmp -s "$STACK_TMP/$_f" "$_dir/$_f"; then
            continue
        fi
        if [ -f "$_dir/$_f" ]; then
            cp "$_dir/$_f" "$_dir/$_f.aot-prev" 2>/dev/null || {
                log "ERROR: cannot keep a copy of $_f; nothing changed"
                restore_stack_files
                cleanup_stack_tmp
                return 1
            }
        else
            rm -f "$_dir/$_f.aot-prev"
        fi
        if ! copy_preserving "$STACK_TMP/$_f" "$_dir/$_f"; then
            log "ERROR: cannot write $_f; putting the stack files back"
            restore_stack_files
            cleanup_stack_tmp
            return 1
        fi
        STACK_CHANGED="$STACK_CHANGED $_f"
        log "stack file updated: $_f"
    done
    [ -n "$STACK_CHANGED" ] || log "stack files already match $1"
    return 0
}

restore_stack_files() {
    [ -n "$STACK_CHANGED" ] || return 0
    _dir="$(local_dir)"
    for _f in $STACK_CHANGED; do
        if [ -f "$_dir/$_f.aot-prev" ]; then
            copy_preserving "$_dir/$_f.aot-prev" "$_dir/$_f" \
                && log "stack file restored: $_f"
        else
            rm -f "$_dir/$_f" && log "stack file removed (new in the failed version): $_f"
        fi
    done
    STACK_CHANGED=""
}

# After a successful update, continue as the target's copy of this script:
# the sidecar runs a copy loaded from the installed image, so it replaces that
# copy and the loop restarts on it (in loop mode, once the lock is released).
reload_self() {
    [ -n "$SELF_SCRIPT" ] || return 0
    [ -n "$STACK_TMP" ] && [ -f "$STACK_TMP/docker/updater/aot_docker_update.sh" ] || return 0
    _new="$STACK_TMP/docker/updater/aot_docker_update.sh"
    if [ -f "$SELF_SCRIPT" ] && cmp -s "$_new" "$SELF_SCRIPT"; then
        return 0
    fi
    if ! sh -n "$_new" 2>/dev/null || ! sh "$_new" --self-test >/dev/null 2>&1; then
        log "WARNING: the updater script in $TARGET failed its self-test; keeping this one"
        return 0
    fi
    cp "$_new" "$SELF_SCRIPT.partial" && mv -f "$SELF_SCRIPT.partial" "$SELF_SCRIPT" \
        && { log "updater script from $TARGET loaded"; SELF_REEXEC=1; }
    return 0
}

# stack_value <compose file> -> the AOT_UPDATER_STACK value it sets
stack_value() {
    grep -E 'AOT_UPDATER_STACK=' "$1" 2>/dev/null | head -n 1 \
        | sed -e 's/.*AOT_UPDATER_STACK=//' -e 's/[^0-9].*$//'
}

# When the release changed the updater's own service (mounts, env, its image),
# a new script is not enough: the container has to be recreated. It cannot do
# that itself -- `compose up` would stop the process running it halfway -- so a
# short-lived helper does it, with the checkout mounted at its host path so the
# build context and the relative mounts resolve as on the host.
recreate_self_if_needed() {
    [ -n "$PROJECT_MOUNT" ] && [ -n "$UPDATER_STACK" ] || return 0
    _overlay="$(dirname "$COMPOSE_FILE")/docker-compose.updater.yml"
    _want="$(stack_value "$(local_dir)/$_overlay")"
    [ -n "$_want" ] || return 0
    [ "$_want" -gt "$UPDATER_STACK" ] 2>/dev/null || return 0
    _img="$(docker inspect "$(hostname)" --format '{{.Image}}' 2>/dev/null)"
    [ -n "$_img" ] || { log "WARNING: cannot find my own image; updater not recreated"; return 0; }
    log "updater service changed (stack $UPDATER_STACK -> $_want); recreating the updater"
    docker rm -f aot-updater-recreate >/dev/null 2>&1 || true
    docker run -d --rm --name aot-updater-recreate \
        -v /var/run/docker.sock:/var/run/docker.sock \
        -v "$HOST_PROJECT_DIR:$HOST_PROJECT_DIR" -w "$HOST_PROJECT_DIR" \
        --entrypoint sh "$_img" -c \
        "sleep 3; docker compose -f '$COMPOSE_FILE' -f '$_overlay' up -d --no-deps aot_updater" \
        >/dev/null 2>&1 \
        || log "WARNING: could not start the helper that recreates the updater"
    return 0
}

rollback() {
    _reason="$1"
    log "ROLLBACK: $_reason"
    status "restarting" "Rolling back to $PREVIOUS_TAG"

    restore_stack_files
    set_tag "$PREVIOUS_TAG" AOT_IMAGE_TAG_FAILED "$TARGET" \
        || log "WARNING: could not rewrite the tag"
    recreate || log "WARNING: recreate during rollback reported an error"

    if wait_health "$FROM_VERSION" "$FROM_ALEMBIC"; then
        log "rolled back to $PREVIOUS_TAG"
        status "failed_rolled_back" "Update to $TARGET failed ($_reason). Rolled back to $PREVIOUS_TAG."
        return 0
    fi

    # The old image is back but the app still is not itself. The usual cause is
    # a migration that already ran: old code cannot read the new schema. The
    # image alone does not undo that -- the data has to go back too.
    log "old image is back but not healthy; restoring the pre-update database"
    if restore_backup; then
        recreate || true
        if wait_health "$FROM_VERSION" "$FROM_ALEMBIC"; then
            log "rolled back to $PREVIOUS_TAG with the pre-update database"
            status "failed_rolled_back" \
                "Update to $TARGET failed ($_reason). Rolled back to $PREVIOUS_TAG and restored the pre-update database."
            return 0
        fi
    fi

    log "ERROR: rollback did not restore a healthy system -- manual recovery needed"
    status "failed" \
        "Update to $TARGET failed ($_reason) AND rollback did not recover. Backup: ${BACKUP_DIR:-none}. Manual recovery required."
    return 1
}

prune_old_images() {
    [ "$PRUNE" = "1" ] || return 0
    _keep1="$TARGET"
    _keep2="$PREVIOUS_TAG"
    docker images --format '{{.Repository}}:{{.Tag}}' \
        | grep "^$IMAGE_REPO:" \
        | grep -v ":$_keep1\$" | grep -v ":$_keep2\$" \
        | while read -r _img; do
            log "pruning old image: $_img"
            docker image rm "$_img" >/dev/null 2>&1 || true
        done
}

run_update() {
    TARGET="$1"

    if ! valid_target "$TARGET"; then
        log "ERROR: refusing target '$TARGET' (expected YY.MM.P)"
        status "failed" "Refused target version '$TARGET'."
        return 1
    fi

    PREVIOUS_TAG="$(current_tag)"
    _health="$(fetch_health)"
    FROM_VERSION="$(health_field "$_health" version)"
    FROM_ALEMBIC="$(health_field "$_health" alembic_revision)"

    if [ -z "$FROM_VERSION" ]; then
        # Without a "before" we cannot tell a successful swap from a no-op, and
        # cannot verify a rollback either. Refuse rather than fly blind.
        log "ERROR: /health did not report a version. The app writes the shared key"
        log "       to $HEALTH_KEY_FILE on first use; if AOT_HEALTH_KEY is set, it must"
        log "       be the same for the app and this updater."
        status "failed" "Cannot read the running version from /health (health key missing or different)."
        return 1
    fi

    log "=== update $FROM_VERSION ($PREVIOUS_TAG) -> $TARGET ==="

    status "backing_up" "Creating a pre-update backup"
    if ! do_backup; then
        status "failed" "Pre-update backup failed; nothing was changed."
        return 1
    fi

    status "pulling" "Pulling $IMAGE_REPO:$TARGET"
    log "pulling $IMAGE_REPO:$TARGET"
    if ! docker pull "$IMAGE_REPO:$TARGET"; then
        log "ERROR: pull failed"
        status "failed" "Could not pull $IMAGE_REPO:$TARGET; nothing was changed."
        return 1
    fi

    EXPECTED_ALEMBIC="$(expected_alembic_for "$TARGET")"
    if [ -n "$EXPECTED_ALEMBIC" ]; then
        log "target schema revision: $EXPECTED_ALEMBIC"
    else
        log "WARNING: could not read the target's schema revision; will verify version only"
    fi

    status "pulling" "Taking the compose file from $TARGET"
    if ! sync_stack_files "$TARGET"; then
        status "failed" "The compose file in $TARGET does not work with this install's settings; nothing was changed."
        return 1
    fi

    status "restarting" "Recreating containers on $TARGET"
    if ! set_tag "$TARGET" AOT_IMAGE_TAG_PREV "$PREVIOUS_TAG"; then
        restore_stack_files
        cleanup_stack_tmp
        status "failed" "Could not write the image tag; nothing was changed."
        return 1
    fi
    if ! recreate; then
        rollback "containers failed to start"
        cleanup_stack_tmp
        return 1
    fi

    status "verifying" "Verifying $TARGET"
    if ! wait_health "$TARGET" "$EXPECTED_ALEMBIC"; then
        rollback "health gate failed"
        cleanup_stack_tmp
        return 1
    fi

    prune_old_images
    reload_self
    cleanup_stack_tmp
    log "=== update complete: now on $TARGET ==="
    status "done" "Updated to $TARGET."
    recreate_self_if_needed
    return 0
}

# ---------------------------------------------------------------------------
# Request handling
# ---------------------------------------------------------------------------
json_value() {
    # shellcheck disable=SC2020  # intentional 1:1 map: , { } all become newlines
    printf '%s' "$1" | tr ',{}' '\n\n\n' \
        | grep "\"$2\"" | head -n 1 \
        | sed -e 's/^[^:]*: *//' -e 's/^"//' -e 's/"$//' -e 's/ *$//'
}

process_request() {
    _body="$(cat "$REQUEST_FILE" 2>/dev/null)"
    [ -n "$_body" ] || return 0

    # The app publishes the request with write-then-rename, so a partial read
    # should be impossible -- but "should be" is not a guarantee about a file
    # another process owns, and a read truncated just after a complete target
    # would look entirely valid. Require the closing brace and wait for the
    # next poll otherwise. (Observed for real against a test harness that wrote
    # the file with a plain redirect: the poller read it mid-write.)
    case "$_body" in
        *'}') ;;
        *)
            log "request file looks incomplete; waiting for the next poll"
            return 0
            ;;
    esac

    _id="$(json_value "$_body" id)"
    _target="$(json_value "$_body" target)"
    _by="$(json_value "$_body" requested_by)"
    [ -n "$_id" ] || return 0

    # Already handled? status.json carries the id of the last request acted on.
    _done_id=""
    [ -f "$STATUS_FILE" ] && _done_id="$(json_value "$(cat "$STATUS_FILE")" id)"
    [ "$_id" = "$_done_id" ] && return 0

    REQUEST_ID="$_id"
    TARGET="$_target"
    STACK_CHANGED=""
    BACKUP_DIR=""
    PREVIOUS_TAG=""
    FROM_VERSION=""
    FROM_ALEMBIC=""

    log "request $_id from ${_by:-unknown}: install $_target"
    run_update "$_target"
    _rc=$?

    # Consume the request file once acted on, success or failure. Before this,
    # the ONLY thing stopping a request from being replayed was the id check
    # above (request.json's id vs. the last id status.json recorded) -- and
    # that check breaks the moment anything writes status.json with a
    # different id for the same underlying event. That is exactly what
    # happened 2026-09-16 on koat: a request last handled on 2026-09-13 was
    # never removed, an unrelated `--update` CLI run (which stamps status.json
    # with its own synthetic "cli-<timestamp>" id, see the oneshot branch)
    # left a status.json whose id no longer matched, and the next poll read
    # the same three-day-old request.json as new and replayed it -- silently
    # downgrading a server that had just been upgraded. Deleting the file here
    # makes "already handled" durable even if some future writer's id
    # bookkeeping drifts again.
    rm -f "$REQUEST_FILE"
    return "$_rc"
}

acquire_lock() {
    if mkdir "$LOCK_DIR" 2>/dev/null; then
        return 0
    fi
    return 1
}

release_lock() {
    rmdir "$LOCK_DIR" 2>/dev/null || true
}

usage() {
    cat <<'EOF'
Usage:
  aot_docker_update.sh [--loop]            poll the state dir for requests
  aot_docker_update.sh --once              one poll, then exit (systemd timer)
  aot_docker_update.sh --update <version>  apply one update now and exit
  aot_docker_update.sh --check             print what is running and configured
  aot_docker_update.sh --self-test         check this script can run here, then exit

Environment: AOT_PROJECT_MOUNT AOT_PROJECT_DIR AOT_HOST_PROJECT_DIR
             AOT_COMPOSE_FILE AOT_ENV_FILE AOT_UPDATE_DIR AOT_HEALTH_URL
             AOT_HEALTH_KEY AOT_HEALTH_TIMEOUT AOT_UPDATE_POLL
             AOT_UPDATE_SERVICES AOT_UPDATE_PRUNE AOT_UPDATER_SELF
             AOT_UPDATER_STACK
EOF
}

# ---------------------------------------------------------------------------
# Entry
# ---------------------------------------------------------------------------
ONESHOT_TARGET=""
while [ $# -gt 0 ]; do
    case "$1" in
        --loop) MODE="loop" ;;
        --once) MODE="once" ;;
        --update) MODE="oneshot"; ONESHOT_TARGET="${2:-}"; shift ;;
        --check) MODE="check" ;;
        --self-test) MODE="selftest" ;;
        --project-dir) PROJECT_DIR="${2:-}"; shift ;;
        --compose-file) COMPOSE_FILE="${2:-}"; shift ;;
        --state-dir) STATE_DIR="${2:-}"; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown argument: $1" >&2; usage; exit 2 ;;
    esac
    shift
done

REQUEST_FILE="$STATE_DIR/request.json"
STATUS_FILE="$STATE_DIR/status.json"
HEARTBEAT_FILE="$STATE_DIR/heartbeat.json"
LOG_FILE="$STATE_DIR/update.log"
LOCK_DIR="$STATE_DIR/updater.lock"

HEALTH_KEY_FILE="$STATE_DIR/health.key"

REQUEST_ID=""
TARGET=""
BACKUP_DIR=""
PREVIOUS_TAG=""
FROM_VERSION=""
FROM_ALEMBIC=""
SELF_REEXEC=0

if [ "$MODE" = "selftest" ]; then
    # Run before a copy of this script loaded from an image is trusted (the
    # sidecar's start and reload_self): no Docker, no files, just "does it
    # work here".
    valid_target "26.12.1" || exit 1
    valid_target "latest" && exit 1
    [ "$(json_value '{"id": "a1", "target": "26.12.1"}' target)" = "26.12.1" ] || exit 1
    [ "$(normalize_host_path 'C:\AoT')" = "/run/desktop/mnt/host/c/AoT" ] || exit 1
    echo "ok protocol $UPDATER_PROTOCOL"
    exit 0
fi

mkdir -p "$STATE_DIR" 2>/dev/null || true

if ! docker info >/dev/null 2>&1; then
    log "ERROR: no access to the Docker daemon (is /var/run/docker.sock mounted?)"
    exit 1
fi
if [ -n "$PROJECT_MOUNT" ]; then
    if [ ! -f "$PROJECT_MOUNT/$COMPOSE_FILE" ]; then
        log "ERROR: compose file not found: $PROJECT_MOUNT/$COMPOSE_FILE"
        log "       (the AoT folder should be mounted at $PROJECT_MOUNT)"
        exit 1
    fi
    if ! discover_host_project_dir; then
        log "ERROR: cannot tell the host path of $PROJECT_MOUNT from this container's"
        log "       mounts. Set AOT_HOST_PROJECT_DIR to the AoT folder's host path."
        exit 1
    fi
elif [ ! -f "$PROJECT_DIR/$COMPOSE_FILE" ]; then
    log "ERROR: compose file not found: $PROJECT_DIR/$COMPOSE_FILE"
    log "       The project directory must be mounted at the SAME absolute path"
    log "       it has on the host, or the relative bind mounts inside the"
    log "       compose file will resolve to the wrong host directories."
    exit 1
fi

case "$MODE" in
    check)
        if [ -n "$PROJECT_MOUNT" ]; then
            echo "project     : $PROJECT_MOUNT (host $HOST_PROJECT_DIR)"
        else
            echo "project dir : $PROJECT_DIR"
        fi
        echo "compose file: $COMPOSE_FILE"
        echo "protocol    : $UPDATER_PROTOCOL (stack ${UPDATER_STACK:-none})"
        echo "env file    : $(resolve_env_file)"
        echo "current tag : $(current_tag)"
        echo "state dir   : $STATE_DIR"
        echo "health url  : $HEALTH_URL (key $( [ -n "$(health_key)" ] && echo set || echo unset ))"
        _h="$(fetch_health)"
        echo "health      : ${_h:-<no response>}"
        ;;
    once)
        # One pass for a systemd timer: publish the heartbeat so the app knows
        # an updater exists, act on a pending request if there is one, exit.
        heartbeat
        if [ -f "$REQUEST_FILE" ]; then
            acquire_lock || { log "another updater run is in progress"; exit 1; }
            trap release_lock EXIT
            process_request
        fi
        exit $?
        ;;
    oneshot)
        acquire_lock || { log "another updater run is in progress"; exit 1; }
        trap release_lock EXIT
        # A leftover request.json here is USUALLY an already-handled one that
        # nobody deleted (process_request now deletes its own when it runs
        # one, so this is the residual case: something pre-dating that fix,
        # or a crash between run_update() finishing and that rm). Clearing it
        # closes the replay this loop hit on koat 2026-09-16 (see
        # process_request's own cleanup for the full account) -- but it can
        # ALSO be a request the app just wrote that the loop has not yet
        # picked up (request_update() -> process_request() has up to
        # POLL_INTERVAL seconds of latency, and this lock is free during all
        # of it). Deleting THAT one unconditionally would silently drop a
        # live user request instead of just delaying it. So only clear it
        # when it is confirmably already handled -- same id check
        # process_request uses -- and otherwise leave it for the loop.
        if [ -f "$REQUEST_FILE" ]; then
            _stale_body="$(cat "$REQUEST_FILE" 2>/dev/null)"
            _stale_id="$(json_value "$_stale_body" id)"
            _stale_done=""
            [ -f "$STATUS_FILE" ] && _stale_done="$(json_value "$(cat "$STATUS_FILE")" id)"
            if [ -n "$_stale_id" ] && [ "$_stale_id" = "$_stale_done" ]; then
                log "clearing already-handled request.json before manual update"
                rm -f "$REQUEST_FILE"
            else
                log "request.json present but not confirmed handled; leaving it for the queue"
            fi
        fi
        REQUEST_ID="cli-$(date +%s)"
        run_update "$ONESHOT_TARGET"
        exit $?
        ;;
    loop)
        if [ -n "$PROJECT_MOUNT" ]; then
            log "updater started (protocol $UPDATER_PROTOCOL, project $HOST_PROJECT_DIR, poll ${POLL_INTERVAL}s)"
        else
            log "updater started (protocol $UPDATER_PROTOCOL, project $PROJECT_DIR, poll ${POLL_INTERVAL}s)"
        fi
        # The lock lives in the volume, so one left by a container that was
        # stopped mid-update (host reboot, the updater being recreated) would
        # otherwise block every request from now on. A fresh loop is the only
        # runner there is.
        if [ -d "$LOCK_DIR" ]; then
            log "removing a lock left by a previous run"
            release_lock
        fi
        while true; do
            heartbeat
            if [ -f "$REQUEST_FILE" ]; then
                if acquire_lock; then
                    process_request
                    release_lock
                fi
            fi
            if [ "$SELF_REEXEC" = "1" ]; then
                # Continue as the script that came with the version just
                # installed (reload_self already checked it).
                log "restarting the updater loop on the new script"
                exec sh "$SELF_SCRIPT" --loop
            fi
            sleep "$POLL_INTERVAL"
        done
        ;;
esac
