#!/usr/bin/env bash
# Bring the deployed version back up, for example after the server restarted.
# Run at boot by deploy/systemd/claim-game-start.service.
#
# It builds nothing and pulls nothing: it starts the images the last deploy
# built. The containers from before the restart are recreated rather than
# restarted. Restarting them fails when podman-compose linked them with
# --requires (see recreate_services in common.sh), and a container that was
# only created when the server went down cannot be started at all: its
# runtime state lived in /run, which is gone ("cannot open exec.fifo").
set -euo pipefail

cd "$(dirname "$0")/.."
. deploy/common.sh
lock_deploy "$@"

# The one-shot containers that a plain `podman compose up` leaves behind
# (exited, or stuck in "created") are what the others' --requires point at;
# remove them so nothing can trip over them again. `run --rm` below makes
# fresh ones and removes those itself.
project="$(basename "$PWD")"
podman rm --force --ignore "${project}_migrate_1" "${project}_media-permissions_1" >/dev/null

# Recreate the database too: its container may be one that can no longer
# start. Its data is in the postgres_data volume, which stays.
${detach[@]+"${detach[@]}"} "${compose[@]}" up -d --no-deps --force-recreate db
wait_for_db

run_one_shots
recreate_services
wait_for_db
