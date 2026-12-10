#!/usr/bin/env bash
set -euo pipefail
umask 077
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

fail() {
    printf '%s\n' "$*" >&2
    exit 1
}

service=${1:-}
case "$service" in
    frontend|backend) ;;
    *) fail "Usage: bash deploy.sh {frontend|backend} {IMAGE RUN_NUMBER|rollback}" ;;
esac
shift

registry_image="ghcr.io/khedamir/kit-app-$service"
image_variable="${service^^}_IMAGE"
rollback=false
registry_actor=
if [[ $# == 0 ]]; then
    read -r candidate run registry_actor extra <<< "${SSH_ORIGINAL_COMMAND:-}"
    [[ -z "$extra" && $registry_actor =~ ^[A-Za-z0-9][A-Za-z0-9-]{0,38}(\[bot\])?$ ]] ||
        fail "Invalid deploy command"
elif [[ $# == 2 ]]; then
    candidate=$1
    run=$2
elif [[ $# == 1 && $1 == rollback ]]; then
    rollback=true
else
    fail "Invalid deploy command"
fi

valid_image() {
    [[ ${1%@*} == "$registry_image" && ${1##*@} =~ ^sha256:[0-9a-f]{64}$ ]]
}

valid_saved_image() {
    [[ $1 == "$registry_image:bootstrap" ]] || valid_image "$1"
}

if ! $rollback; then
    valid_image "$candidate" || fail "Expected a digest from $registry_image"
    [[ $run =~ ^[1-9][0-9]{0,14}$ ]] || fail "Invalid GitHub Actions run number"
fi
if [[ -n $registry_actor ]]; then
    IFS= read -r registry_token && [[ -n $registry_token ]] || fail "Missing GitHub Packages token"
fi

command -v flock >/dev/null || fail "Install util-linux to use the deployment lock"
mkdir -p .state
exec 9>.state/deploy.lock
flock -w 300 9 || fail "Timed out waiting for another deploy"

state_file=".state/$service"
last_run=0
current_image=
previous_image=
if [[ -f $state_file ]]; then
    mapfile -t release < "$state_file"
    last_run=${release[0]:-}
    current_image=${release[1]:-}
    previous_image=${release[2]:-}
    [[ $last_run =~ ^(0|[1-9][0-9]{0,14})$ ]] && valid_saved_image "$current_image" ||
        fail "Invalid release state in $state_file"
fi

if $rollback; then
    valid_saved_image "$previous_image" || fail "No previous $service image recorded"
    candidate=$previous_image
    run=$last_run
elif (( run < last_run )); then
    printf 'Skipping run %s, already deployed run %s\n' "$run" "$last_run"
    exit 0
fi

pending_state=$(mktemp ".state/$service.XXXXXX")
pending_backup=
registry_config=
cleanup() {
    rm -f -- "$pending_state"
    if [[ -n $pending_backup ]]; then rm -f -- "$pending_backup"; fi
    if [[ -n $registry_config ]]; then rm -rf -- "$registry_config"; fi
}
trap cleanup EXIT
next_previous=$current_image
if [[ $candidate == "$current_image" ]]; then
    next_previous=$previous_image
fi
printf '%s\n' "$run" "$candidate" "$next_previous" > "$pending_state"

export "$image_variable=$candidate"
compose() {
    docker compose "$@"
}

revision() {
    compose run --rm --no-deps -T -e SCHEDULER_ENABLED=false \
        backend flask --app wsgi db "$1" | awk 'NF { print $1 }' | sort -u
}

start_service() {
    compose up -d --no-deps --wait --wait-timeout 75 "$service"
}

if [[ -n $registry_actor ]]; then
    registry_config=$(mktemp -d)
    export DOCKER_CONFIG="$registry_config"
    printf '%s\n' "$registry_token" | docker login ghcr.io -u "$registry_actor" --password-stdin
    unset registry_token
fi

if ! $rollback || ! docker image inspect "$candidate" >/dev/null 2>&1; then
    compose pull "$service"
fi
if [[ $service == backend ]]; then
    compose up -d --wait --wait-timeout 150 db
    database_revision=$(revision current)
    target_revision=$(revision heads)
    [[ -n $target_revision ]] || fail "The backend image has no migration head"
    if [[ $database_revision != "$target_revision" ]]; then
        $rollback && fail "Previous image targets a different database revision"
        mkdir -p backups
        pending_backup=$(mktemp backups/.postgres.XXXXXX)
        compose exec -T db pg_dump -Fc -U kit_app -d kit_app > "$pending_backup"
        backup="backups/postgres-before-run-$run-$(date -u +%Y%m%dT%H%M%SZ).dump"
        mv -- "$pending_backup" "$backup"
        pending_backup=
        printf 'Saved database backup to %s\n' "$backup"
        compose run --rm --no-deps -T -e SCHEDULER_ENABLED=false \
            backend flask --app wsgi db upgrade
        database_revision=$(revision current)
        [[ $database_revision == "$target_revision" ]] || fail "Database revision does not match the deployed image"
    fi
fi

if ! start_service; then
    compose ps "$service" >&2
    if [[ -n $current_image && $current_image != "$candidate" ]]; then
        export "$image_variable=$current_image"
        if [[ $service == frontend ]] || [[ $(revision heads) == "$database_revision" ]]; then
            start_service && fail "Deployment failed. Restored $current_image"
            fail "Deployment failed. The previous image also failed its readiness check"
        fi
    fi
    compose stop "$service"
    fail "Deployment failed. The failed service was stopped; inspect container logs and database revisions"
fi

mv -- "$pending_state" "$state_file"
printf 'Deployed %s at %s (run %s)\n' "$service" "$candidate" "$run"
