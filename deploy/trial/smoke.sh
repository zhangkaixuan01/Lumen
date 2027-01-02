#!/bin/sh
# Exercise a disposable Docker project and a real browser. Never reuse an existing instance.
set -eu
umask 077
cd "$(dirname "$0")/../.."
tmp=$(mktemp -d)
name=smoke-$(openssl rand -hex 8)
project=lumen-trial-$name
port=${TRIAL_TEST_PORT:-55311}
export TRIAL_PROJECT=$project TRIAL_PORT=$port
export TRIAL_ID
compose() {
    docker compose --env-file /dev/null -f deploy/trial/compose.yml -p "$project" "$@"
}
owned_volume() {
    [ "$(docker volume inspect -f '{{index .Labels "io.lumen.trial.id"}}' "${project}_$1" 2>/dev/null)" = "$TRIAL_ID" ]
}
cleanup() {
    rm -f "$tmp/password"
    if [ -n "${TRIAL_ID:-}" ]; then
        compose down --timeout 15
        for role in config pg redis media; do
            if owned_volume "$role"; then
                docker volume rm "${project}_$role"
            fi
        done
        docker image rm "$project-backend:$TRIAL_ID" "$project-web:$TRIAL_ID"
    fi
    rm -rf "$tmp"
}
TRIAL_ID=
trap cleanup EXIT
trap 'exit 1' HUP TERM INT
openssl rand -hex 24 > "$tmp/password"
./lumen-trial init "$name" "$port" --password-stdin < "$tmp/password"
TRIAL_ID=$(docker volume inspect -f '{{index .Labels "io.lumen.trial.id"}}' "${project}_config")
[ -n "$TRIAL_ID" ]
if ./lumen-trial init "$name" "$port" --password-stdin < "$tmp/password"; then exit 1; fi
./lumen-trial check "$name"
node frontend/trial/verify.mjs "$port" "$tmp/first.json" < "$tmp/password"
./lumen-trial stop "$name"
# The checkout can move. Restart must work with cached images, the launcher and Compose spec alone.
mkdir -p "$tmp/new path/deploy/trial"
cp lumen-trial "$tmp/new path/"
cp deploy/trial/compose.yml "$tmp/new path/deploy/trial/"
"$tmp/new path/lumen-trial" up "$name"
node frontend/trial/verify.mjs "$port" "$tmp/first.json" < "$tmp/password"
# The API returning an image does not prove the Worker has the same media volume.
compose exec -T worker python -c '
import hashlib, json, sys
from pathlib import Path
from urllib.parse import unquote
root = Path("/media/lumen")
samples = json.load(sys.stdin)["media"]
assert len(samples) == 2
for url, digest, *_ in samples:
    assert url.startswith("/static/storage/")
    path = (root / unquote(url.removeprefix("/static/storage/"))).resolve()
    assert root in path.parents and hashlib.sha256(path.read_bytes()).hexdigest() == digest
print("Worker media OK")
' < "$tmp/first.json"
compose logs api web > "$tmp/logs"
if grep -Eq '[?&]token=|eyJ[A-Za-z0-9._-]{24}' "$tmp/logs"; then
    echo 'Session material found in trial logs.' >&2
    exit 1
fi
./lumen-trial stop "$name"
# Deliberately break only this disposable test. Reopening must not replace a missing volume.
compose down
owned_volume media
docker volume rm "${project}_media"
if ./lumen-trial up "$name" > "$tmp/missing" 2>&1; then exit 1; fi
grep -F "Missing ${project}_media" "$tmp/missing"
if docker volume inspect "${project}_media" >/dev/null 2>&1; then exit 1; fi
