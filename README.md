# Claim Game

A live, location-based team game. Teams race across a real map (in practice:
a public transport network) and claim route points before the others do.
Every claim, bounty and team position shows up live on the map for all
players, while a helpdesk runs the game from behind the scenes.

[![CI](https://github.com/nanderv/claim-game/actions/workflows/ci.yml/badge.svg)](https://github.com/nanderv/claim-game/actions/workflows/ci.yml)

## What's in a game

- **Maps** of zones, lines, route points and landmarks (with a category),
  imported from JSON files (`maps/importing.py`). Route points also have
  properties of the map maker's choice, edited on the map or as a sheet
  (`maps/property_sheets.py`).
- **Games** played on a map by **teams**, with a start and end time and a
  choice of rules: claim modes (first come, first served, progressive price,
  winner takes all), coins, burning claims and more.
- **Claims** of route points, checked against the team's GPS trail
  (`game/claims.py`).
- **Bounties** that bounty drops make of landmarks (of the categories a drop
  names) at set times, and **challenges** that
  the helpdesk drops and awards, optionally synced with a Google Sheet.
- **Score**: the points that decide who wins, kept in a ledger
  (`game/score.py`). Points can be hidden from the other teams until the
  helpdesk reveals them. Two kinds of mechanic give points on what teams hold
  on the map (`game/holdings.py`):
  - **Goals** (`goals/`) are for every team at once and score by a
    *formula*: how well a team does, e.g. the size of its largest cluster of
    route points, times the goal's multiplier. Every team scores on a goal,
    more or less, and the score follows the map after every claim and
    unclaim.
    Goals and quests use the same measures (`game/measures.py`): clusters,
    zones, interchanges, different lines and route points, or how many of
    the lines, zones, properties or route points picked on the setup page a
    team holds.
  - **Quests** (`quests/`) are cards from the game's own deck, held by one
    team and *pass or fail*: the team plays one when it holds what the quest
    asks, and scores its points, or nothing. Several teams may hold the same
    quest, but a team gets each quest once. The helpdesk hands them out (a
    specific one, or a random draw x, keep y), and teams can buy a draw.
- **Live positions** from players' phones through a Telegram bot or
  OwnTracks, smoothed into a team position (`game/tracking.py`).
- **Roles**: player (per team), helpdesk and spectator.

## Architecture

| Part | What it does |
| --- | --- |
| Django app (`claim_game/`, `game/`, `maps/`, `accounts/`, `live_location/`, `telegram_bot/`) | Pages, admin, game rules. Server-rendered templates with Leaflet, Tailwind and daisyUI. |
| `eventer/` (Go) | Streams game events to browsers as server-sent events on `/events`, by listening to Postgres notifications. |
| `manage.py run_telegram_bot` | Takes in players' live locations from Telegram. |
| `manage.py run_due_work` | Spawns scheduled bounty drops and closes challenges whose time limit is hit, and resets or deletes live games some days after an organiser asked for it. |
| Postgres | The only data store. Plain Postgres works: geometry is done in Python. |
| Caddy | Reverse proxy in production; serves static files. |

`docker-compose.yaml` runs all of it; see [deploy/README.md](deploy/README.md)
for the auto-updating production setup.

## Running it locally

You need Python 3.12, Docker (for Postgres) and, if you change templates,
Node.js.

```bash
docker compose -f dev.docker-compose.yaml up -d   # Postgres on localhost:5432
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver
```

Then open <http://localhost:8000>, log in, import a map under **Maps** and
create a game in the admin or under the game setup pages.

Configuration comes from environment variables, then `.env`, then
[`default.env`](default.env), which holds development defaults and documents
every setting. Put your own values (and any secrets) in `.env`, which git ignores.

To run the whole stack as in production, including the eventer for live
updates: `docker compose up --build` and open <http://localhost:2020>.

## Running the tests

```bash
python manage.py test        # Django, needs the Postgres from above
(cd eventer && go test ./...)
ruff check .
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for more, including troubleshooting.

## Contributing

Contributions are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md) to get
started and the [Code of Conduct](CODE_OF_CONDUCT.md) before taking part.
Report security problems privately, as described in [SECURITY.md](SECURITY.md).

## License

[GNU Affero General Public License v3.0](LICENSE). If you run a modified
version of Claim Game for others to use over a network, you must offer them
its source code.

Vendored code in `static/vendor/` keeps its own license (see the `LICENSE`
and `VERSION.txt` in each folder): Leaflet (BSD-2-Clause), leaflet-semicircle
(ISC) and qrcodejs (MIT).
