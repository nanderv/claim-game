# Steps shared by update.sh and start.sh. Source it from the repository root.

compose=(podman compose -f docker-compose.yaml)

# Under systemd, start the containers in their own transient scope. The
# scripts run as oneshot services, and when one exits systemd kills
# everything left in the service's cgroup, including the containers' conmon
# processes, so the freshly started containers would exit right away.
detach=()
if [ -n "${INVOCATION_ID:-}" ]; then
  detach=(systemd-run --user --scope --quiet --collect --)
fi

# One deploy or start at a time: at boot the update timer's first run can
# overlap the start service, and both recreate the same containers. Call it
# as `lock_deploy "$@"` before anything else.
#
# It runs the script again under flock(1), which holds the lock itself and
# closes it for the script (--close). The script must not hold the lock on
# one of its own file descriptors: every process it starts would inherit it,
# and some of those (conmon, podman's cleanup) outlive the script, so the
# lock stayed held after the deploy finished and every later run waited for
# it forever.
lock_deploy() {
  if [ -n "${CLAIM_GAME_DEPLOY_LOCKED:-}" ]; then
    return 0
  fi
  # An update.sh from before this change restarts into this one (update.sh
  # runs the version it just pulled) still holding the lock on fd 9. Let go
  # of it: nothing has inherited it yet, and it is taken again just below.
  exec 9>&-
  local lock script status=0
  lock="$(git rev-parse --git-dir)/deploy.lock"
  script="$PWD/deploy/$(basename "$0")"
  if ! flock --nonblock "$lock" true; then
    echo "Waiting for the deploy or start that holds $lock" >&2
  fi
  # Give up after 20 minutes rather than wait forever; the update timer tries again.
  CLAIM_GAME_DEPLOY_LOCKED=1 flock --close --wait 1200 --conflict-exit-code 75 "$lock" "$script" "$@" \
    || status=$?
  if [ "$status" = 75 ]; then
    echo "Gave up: something still holds $lock after 20 minutes (see deploy/README.md, \"Checking on it\")" >&2
  fi
  exit "$status"
}

# Whether the database accepts connections over TCP, as the other containers
# reach it. Checking TCP rather than the socket also skips the temporary
# server Postgres runs on a fresh volume while it initialises.
db_ready() {
  "${compose[@]}" exec -T db sh -c 'pg_isready -q -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
    >/dev/null 2>&1
}

# Wait up to five minutes: after an unclean shutdown, recovery can take a while.
wait_for_db() {
  for _ in $(seq 150); do
    if db_ready; then
      return 0
    fi
    sleep 2
  done
  echo "The database did not come up" >&2
  return 1
}

start_db() {
  if ! db_ready; then
    ${detach[@]+"${detach[@]}"} "${compose[@]}" up -d --no-deps db
    wait_for_db
  fi
}

# Migrate before any new code runs, so the bot and the bounty drops never
# start against tables that do not exist yet. A failed migration stops here,
# with the old containers still running.
#
# The app writes uploaded photos to the media volume as an unprivileged user;
# rootless podman creates that volume owned by root (see docker-compose.yaml).
run_one_shots() {
  "${compose[@]}" run --rm --no-deps migrate
  "${compose[@]}" run --rm --no-deps media-permissions
}

# Every `up` here passes --no-deps. Without it, older podman-compose
# turns each depends_on into podman's --requires, and podman then refuses to
# start caddy because the app requires media-permissions, which has exited by
# design ("container state improper"). The order of the steps above stands in
# for depends_on.
#
# podman-compose does not recreate running containers when their image
# changed, so force it; otherwise the old containers keep running.
#
# Never add --remove-orphans here: podman-compose passes it on to the `down`
# that --force-recreate runs, and that stops and removes every container of
# the project, the database included, which --no-deps then does not restart.
recreate_services() {
  ${detach[@]+"${detach[@]}"} "${compose[@]}" up -d --no-deps --force-recreate \
    app bot drops eventer caddy
}
