# Auto-deploy

`update.sh` fetches the current branch's upstream and, when there are new
commits whose CI passed, fast-forwards, builds the images, migrates the
database and recreates the containers. A rootless systemd user timer runs it
every 5 minutes.

The unit assumes the repo is checked out at `~/claim-game`; edit
`ExecStart` in `systemd/claim-game-update.service` if it lives elsewhere.

## Install (as the deploy user, no sudo except where noted)

```bash
mkdir -p ~/.config/systemd/user
cp deploy/systemd/claim-game-update.* deploy/systemd/claim-game-start.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now claim-game-update.timer
systemctl --user enable claim-game-start.service  # start the game after a reboot
sudo loginctl enable-linger "$USER"               # keep user services running without a login
```

Don't use `podman-restart.service` for this (disable it if you enabled it
earlier: `systemctl --user disable podman-restart.service`). It restarts the
old containers, which fails for some of them after a reboot; see below.

Caddy binds 80/443, which rootless podman can't do by default:

```bash
echo 'net.ipv4.ip_unprivileged_port_start=80' | sudo tee /etc/sysctl.d/99-unprivileged-ports.conf
sudo sysctl --system
```

## After a reboot

`claim-game-start.service` runs `start.sh`, which starts what the last
deploy built: the database, then `migrate` and `media-permissions`, then the
other containers, all recreated with `--no-deps`. It builds and pulls nothing.
`journalctl --user -u claim-game-start` shows how it went. To bring the game
up by hand, run `deploy/start.sh`.

Don't use a plain `podman compose up -d` for this. Older podman-compose
versions (such as the server's) turn each `depends_on` into podman's `--requires`, so
`caddy` requires `app`, which requires the one-shot `media-permissions`
container. That one has exited by design, so podman then refuses to start
caddy ("dependencies ... are not running: ... container state improper").
The scripts here always pass `--no-deps` and start things in order instead.
Restarting the old containers fails the same way, and a container that was
only created, not started, when the server went down cannot start at all
(`cannot open .../exec.fifo`): its runtime state lived in `/run`. Recreating
them avoids both; the volumes, with the data, stay.

## Checking on it

```bash
systemctl --user list-timers
journalctl --user -u claim-game-update -f
systemctl --user start claim-game-update.service   # run now
```

The merge is `--ff-only`, so a run fails (and logs why) if the checkout has
local commits instead of silently merging.

The last successfully deployed commit is stored in `.git/deployed-commit`.
A run deploys whenever the checkout differs from it, so a failed build is
retried on the next run. Delete that file to force a redeploy.

### A run that waits for the deploy lock

`update.sh` and `start.sh` take `.git/deploy.lock`, so only one runs at a
time. A run that logs "Waiting for the deploy or start that holds" waits for
the other; after 20 minutes it gives up and the timer tries again. To see who
holds the lock:

```bash
fuser -v .git/deploy.lock
```

Besides a running `update.sh` or `start.sh` (and the `flock` they run under),
nothing should hold it. Before the scripts ran under `flock --close`, processes
they started (`conmon`, `podman`) inherited the lock and kept it after the
deploy finished; kill such a leftover (not the containers' own processes) to
free it.

### Waiting for CI

When `origin` is on GitHub, a commit is deployed only once all of its GitHub
checks passed. While CI still runs, the next run tries again; when a check
failed, the deployed commit keeps running until a newer commit passes. When
GitHub can't be asked, nothing is deployed.

A public repository needs no token. A private one (your own private fork, say)
does: a fine-grained token for just that repository with read-only access to
its checks (or a classic token with `repo`). Store it next to the deploy
state, outside the containers:

```bash
install -m 600 /dev/null ~/claim-game/.git/deploy-github-token
$EDITOR ~/claim-game/.git/deploy-github-token
```

When `origin` is not on GitHub, every run logs a warning and deploys without
waiting.

### Migrations and the database

The one-shot `migrate` service runs `manage.py migrate` and exits; the app,
the bot and the bounty drops start only after it succeeded. `update.sh` runs
it before replacing any container, so a failed migration leaves the old
version running.

The app containers are always recreated (`--force-recreate`): podman-compose
does not replace running containers when only their image changed. The
database is not: restarting it took the site down and dropped every open
map's live updates. After changing the `db` service (its image, say),
recreate it by hand, at a quiet moment:

```bash
podman compose -f docker-compose.yaml up -d --force-recreate --no-deps db
```

`update.sh` checks that the database accepts connections before migrating and
again after recreating the other containers. When it does not, the run fails
and is not recorded as deployed, so the next run starts the database and tries
again.

The recreate step does not pass `--remove-orphans`: podman-compose hands that
flag to the `down` it runs first, which then removes every container of the
project, the database included. After removing a service from
`docker-compose.yaml`, remove its container by hand with `podman rm -f`.

When run by the timer, `podman compose up` is started through
`systemd-run --user --scope`, and the service has `KillMode=process`. Without
these, the containers' conmon processes stay in the oneshot service's cgroup
and systemd kills them once `update.sh` exits (the run then fails with result
`timeout` and conmon dumps core), so the containers stop right after every
deploy. After changing the unit, copy it again and run
`systemctl --user daemon-reload`.

## Backups

`backup.sh` dumps the database (`pg_dump --format=custom`) into
`~/claim-game-backups` and keeps the newest 30 dumps; set `BACKUP_DIR` and
`BACKUP_KEEP` to change that. `update.sh` runs it before every deploy, and a
deploy stops when the dump fails. For a nightly dump as well:

```bash
cp deploy/systemd/claim-game-backup.* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now claim-game-backup.timer
```

The dumps sit on the same server as the database, so they help against a bad
migration or a mistaken delete, not a lost server: copy them elsewhere too.
To restore one (this replaces the current data):

```bash
podman compose -f docker-compose.yaml exec -T db \
  sh -c 'pg_restore --clean --if-exists -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
  < ~/claim-game-backups/<dump>
```

The photos players upload (bounty claims, `uploads/`) are not in the dump:
they are files in the `media` volume, which the app writes and Caddy reads,
and `purge_photos` deletes them 60 days after their game (see below).
A database restored without them shows their photos as missing. Copy the
volume as well if you need them kept.

## Location history

Players' own locations (each phone's fixes, last locations and position
events) are personal data that the game no longer needs once it is over: the
team positions, claims and events tell what happened. The game page stops
showing players' positions when tracking ends, and
`manage.py purge_location_history` deletes them for games that ended more
than 7 days ago (`--days`, `--dry-run`). Photos players uploaded (bounty
claims, `uploads/`) are kept longer, to settle disputes and look back on the
day: `manage.py purge_photos` deletes them, with their files, for games that
ended more than 60 days ago (`--days`, `--dry-run`). A bounty claim stays,
without its photo, as the record of who won what. The timer below runs both
every night:

```bash
cp deploy/systemd/claim-game-purge.* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now claim-game-purge.timer
```

## Telegram bot (live positions)

In live games, players share their live location with a Telegram bot, which
the `bot` service runs (`python manage.py run_telegram_bot`). It polls
Telegram for updates, so the server needs no public HTTPS endpoint for it.

1. In Telegram, talk to [@BotFather](https://t.me/BotFather): `/newbot`, pick
   a name and a username ending in `bot`. It replies with a token.
2. Put both in `.env` on the server (never in git):

   ```
   TELEGRAM_BOT_TOKEN=123456:ABC...
   TELEGRAM_BOT_USERNAME=my_claim_game_bot
   ```

3. Also set `DJANGO_PUBLIC_URL`, so the bot's messages link to the site.
4. Deploy. `podman compose logs bot` should say "Telegram bot running".

Use a different bot for development: only one process can poll a bot's
updates, so a dev machine polling the production bot takes updates away
from the server. Without a token the `bot` service just waits.

Players link their account on the site (menu → Telegram) and, during a
game, share their live location with the bot. The helpdesk switches live
tracking on and off on the game page.

## Bounty drops

Bounties spawn in a game through scheduled drops, set up in the Django admin
(by anyone who may change games):

- **Bounty drop templates** hold a set of rules: at most X bounties per drop,
  at most Y open bounties per big zone (a zone's `big_zone`), at most Z new
  bounties per big zone per drop. Empty Y or Z means no limit.
- **Bounty drops** give a game a time and rules. Pick a template to use its
  rules; until the drop has run it follows changes to the template.

A drop spawns bounties in rounds: each round every big zone that may still
get one gets one new bounty, picked at random from the bounties that have not
spawned in the game yet. When fewer than that are left to drop, the big zones
are picked at random. See `game/bounty_drops.py`.

The `drops` service (`python manage.py run_due_work`) runs drops when
their time comes, and closes challenges whose time limit is hit; `podman compose logs drops` shows what it spawned. The
admin's "Drop now" action runs selected drops right away. Games with bounties
switched off (the game's "Bounties enabled") show no bounties and their drops
spawn nothing.
