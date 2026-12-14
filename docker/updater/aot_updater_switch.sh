#!/bin/sh
# =============================================================================
# AoT updater: one-time switch for an existing Docker install
#
# For installs that have no updater yet, or one older than updater protocol 2
# (no stack-file sync, no self-update). After this, Settings > Upgrade installs
# new versions from the web, and later changes to the updater arrive with them.
#
# It ships inside the AoT image, so the command needs nothing but Docker. The
# upgrade page shows it with the image filled in:
#
#   docker run --rm --entrypoint cat <image> /app/docker/updater/aot_updater_switch.sh | sh -s <image>
#
# Run it EITHER on the host, in the AoT folder (the one holding docker/), OR in
# the shell of an existing aot_updater container (Docker Desktop: Containers >
# aot_updater > Exec), which needs no terminal on the host.
#
# What it does: copies the compose files from <image> over docker/ (keeping
# the old ones as *.aot-prev), then (re)creates the updater service from them.
# It does not touch aot-app, the daemon or any data.
# =============================================================================
set -u

IMAGE="${1:-}"
STACK_FILES="docker/docker-compose.prod.yml docker/docker-compose.updater.yml docker/.env.prod.example docker/updater/aot_docker_update.sh docker/updater/aot_updater_switch.sh"

die() {
    echo "aot_updater_switch: $*" >&2
    exit 1
}

[ -n "$IMAGE" ] || die "usage: ... | sh -s <AoT image, e.g. ghcr.io/aot-inc/aot:26.12.2>"
docker info >/dev/null 2>&1 || die "no access to Docker"

# The AoT folder: here (host) or the old updater's AOT_PROJECT_DIR (container).
if [ -f "$PWD/docker/docker-compose.prod.yml" ]; then
    PROJECT="$PWD"
elif [ -n "${AOT_PROJECT_DIR:-}" ] && [ -f "$AOT_PROJECT_DIR/docker/docker-compose.prod.yml" ]; then
    PROJECT="$AOT_PROJECT_DIR"
else
    die "run this in the AoT folder (the one holding docker/docker-compose.prod.yml)"
fi
echo "AoT folder: $PROJECT"

TMP="$(mktemp -d "${TMPDIR:-/tmp}/aot-switch.XXXXXX")" || die "mktemp failed"
trap 'rm -rf "$TMP"' EXIT

docker run --rm --entrypoint tar "$IMAGE" -C /app -cf - docker 2>/dev/null \
    | tar -xf - -C "$TMP" 2>/dev/null
[ -f "$TMP/docker/docker-compose.updater.yml" ] && [ -f "$TMP/docker/updater/aot_docker_update.sh" ] \
    || die "$IMAGE does not carry the updater files (needs a version with web-only updates)"

for f in $STACK_FILES; do
    [ -f "$TMP/$f" ] || continue
    # The updater script is loaded from the image; refresh a copy only where
    # the folder already has one (git clone, host systemd timer).
    case "$f" in docker/updater/*) [ -f "$PROJECT/$f" ] || continue ;; esac
    if [ -f "$PROJECT/$f" ]; then
        cmp -s "$TMP/$f" "$PROJECT/$f" && continue
        cp "$PROJECT/$f" "$PROJECT/$f.aot-prev" || die "cannot back up $f"
        # Write into the existing file: owner and mode of the checkout stay.
        cat "$TMP/$f" > "$PROJECT/$f" || die "cannot write $f"
    else
        mkdir -p "$(dirname "$PROJECT/$f")" || die "cannot create $(dirname "$f")"
        cp "$TMP/$f" "$PROJECT/$f" || die "cannot write $f"
        _owner="$(stat -c '%u:%g' "$(dirname "$PROJECT/$f")" 2>/dev/null)"
        [ -n "$_owner" ] && chown "$_owner" "$PROJECT/$f" 2>/dev/null
        case "$f" in *.sh) chmod 755 "$PROJECT/$f" ;; esac
    fi
    echo "updated: $f"
done

COMPOSE_ARGS="-f docker/docker-compose.prod.yml -f docker/docker-compose.updater.yml up -d --no-deps aot_updater"

if [ -f /.dockerenv ]; then
    # Inside the old updater: recreating it would stop this shell halfway, so a
    # short-lived helper does it, with the AoT folder at its host path.
    SELF_IMAGE="$(docker inspect "$(hostname)" --format '{{.Image}}' 2>/dev/null)"
    [ -n "$SELF_IMAGE" ] || die "cannot find this container's image"
    docker rm -f aot-updater-switch >/dev/null 2>&1 || true
    docker run -d --rm --name aot-updater-switch \
        -v /var/run/docker.sock:/var/run/docker.sock \
        -v "$PROJECT:$PROJECT" -w "$PROJECT" \
        --entrypoint sh "$SELF_IMAGE" -c "sleep 3; docker compose $COMPOSE_ARGS" \
        >/dev/null || die "could not start the helper"
    echo "The updater is being replaced (about a minute). This shell will close."
else
    # shellcheck disable=SC2086
    ( cd "$PROJECT" && docker compose $COMPOSE_ARGS ) || die "docker compose failed"
    echo "Done. Settings > Upgrade now updates from the web."
fi
