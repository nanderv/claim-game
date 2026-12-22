#!/usr/bin/env bash
# Pull the latest commits for the current branch and redeploy if anything changed.
# Run periodically by deploy/systemd/claim-game-update.timer.
set -euo pipefail

cd "$(dirname "$0")/.."
. deploy/common.sh
lock_deploy "$@"

git fetch --quiet
git merge --ff-only --quiet '@{u}'

# Bash keeps reading the copy of this script it started with, so a merge that
# changed it would deploy with the old steps (such as a missing
# media-permissions step). Start again once, as the version just pulled.
if [ -z "${CLAIM_GAME_UPDATE_RESTARTED:-}" ]; then
  CLAIM_GAME_UPDATE_RESTARTED=1 exec "$PWD/deploy/update.sh" "$@"
fi

# Compare against the last commit that deployed successfully, not against the
# previous checkout, so a failed build is retried on the next run.
git_dir="$(git rev-parse --git-dir)"
state="$git_dir/deployed-commit"
current="$(git rev-parse HEAD)"
deployed="$(cat "$state" 2>/dev/null || true)"
if [ "$current" = "$deployed" ]; then
  exit 0
fi

# Only deploy a commit whose GitHub checks (CI) all passed. While a check still
# runs, wait for the next run; when one failed, keep the deployed commit running
# until a newer commit passes. A public repository needs no token; a token in
# .git/deploy-github-token is used when present (see deploy/README.md), which
# a private fork needs.
remote="$(git remote get-url origin)"
if ! printf '%s' "$remote" | grep -qE '^(git@|ssh://git@|https://)github\.com[:/]'; then
  echo "Warning: origin is not on GitHub, so ${current:0:7} is deployed without waiting for CI" >&2
else
  repo="$(printf '%s' "$remote" | sed -E 's#^(git@|ssh://git@|https://)github\.com[:/]##; s#\.git$##')"
  token_file="$git_dir/deploy-github-token"
  auth=()
  if [ -s "$token_file" ]; then
    auth=(-H "Authorization: Bearer $(cat "$token_file")")
  fi
  if ! checks="$(curl --silent --show-error --fail --max-time 30 \
      ${auth[@]+"${auth[@]}"} \
      -H "Accept: application/vnd.github+json" \
      "https://api.github.com/repos/$repo/commits/$current/check-runs?per_page=100")"; then
    echo "Not deploying ${current:0:7}: could not ask GitHub for its CI results" >&2
    exit 1
  fi
  verdict="$(printf '%s' "$checks" | python3 -c '
import json, sys
runs = json.load(sys.stdin)["check_runs"]
if not runs or any(r["status"] != "completed" for r in runs):
    print("pending")
elif all(r["conclusion"] in ("success", "neutral", "skipped") for r in runs):
    print("passed")
else:
    print("failed: " + ", ".join(r["name"] for r in runs if r["conclusion"] not in ("success", "neutral", "skipped")))
')"
  case "$verdict" in
    passed) ;;
    pending) echo "Waiting for CI on ${current:0:7}"; exit 0 ;;
    *) echo "Not deploying ${current:0:7}: CI $verdict" >&2; exit 1 ;;
  esac
fi

echo "Deploying ${deployed:0:7}${deployed:+ }-> ${current:0:7}"
"${compose[@]}" build

# The database keeps running across deploys: restarting it took the whole
# site down for a while and dropped every open map's live updates. Leave it
# alone when it is up; podman-compose may recreate it on `up` whenever the
# compose file changed. After changing its image or settings, recreate it by
# hand (see deploy/README.md).
start_db

# A dump of the database as it was before this deploy, so a migration that
# goes wrong can be undone (deploy/backup.sh says how to restore). A failed
# dump stops the deploy.
deploy/backup.sh "before-${current:0:7}"

run_one_shots
recreate_services

# Only record the deploy once the database is still up, so a run that took it
# down is retried (and brings it back) five minutes later.
wait_for_db
echo "$current" > "$state"
