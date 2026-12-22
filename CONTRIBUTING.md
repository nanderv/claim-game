# Contributing to Claim Game

Thanks for helping out! This guide covers how to get set up, how the code is
organised and what we look for in a pull request.

## Getting started

Follow "Running it locally" in the [README](README.md). In short: Postgres
from `dev.docker-compose.yaml`, a Python 3.12 virtualenv with
`requirements.txt`, then `migrate`, `createsuperuser` and `runserver`.

Optionally, install the pre-commit hook so lint problems are fixed before
you commit:

```bash
pip install pre-commit
pre-commit install
```

### Troubleshooting

- **Tests or `migrate` hang when connecting to Postgres** (seen on macOS):
  libpq tries Kerberos/GSS first. Set `PGGSSENCMODE=disable`.
- **A database volume made by an older `dev.docker-compose.yaml`** comes from
  the `postgis/postgis` image, which created PostGIS extensions the plain
  `postgres:18` image cannot load. Nothing uses them; drop them with
  `DROP EXTENSION postgis_tiger_geocoder, postgis_topology, postgis, fuzzystrmatch CASCADE;`
  or start over with `docker compose -f dev.docker-compose.yaml down -v`.
- **Running several checkouts at once**: give each its own database with
  `POSTGRES_DB=claim_game_<something>` so their test databases don't clash.

## Where things live

| Path | What |
| --- | --- |
| `game/` | Games, teams, claims, coins, live tracking, setup pages. Most of the logic. |
| `game/features.py` | How parts like bounties and challenges plug into a game. The core asks them; it never imports them. |
| `bounties/` | Bounties and the drops that make them. Depends on `game`, never the other way round. |
| `challenges/` | Challenges, and keeping them in a Google Sheet. Depends on `game` in the same way. |
| `photobook/` | Each team's photo book: photos the helpdesk approves, paying more as the book fills. Depends on `game` too. |
| `game/tracking.py` | Turning GPS fixes into team positions. Pure functions, no database. |
| `game/live.py` | The single entry point for live locations (`record_fix`). |
| `maps/` | Maps: zones, lines, route points, landmarks; importing them from JSON. |
| `accounts/` | Invites, sign-up, Discord login. |
| `telegram_bot/`, `live_location/` | Ways for phones to report locations (Telegram, OwnTracks). |
| `eventer/` | Go service that streams `GameAction` rows to browsers via server-sent events. |
| `templates/`, `*/templates/` | Django templates. Forms render with the templates in `templates/django/forms/`. |
| `static/js/` | Plain JavaScript for the map and the game view (no build step). |
| `styles/config/` | Tailwind and daisyUI build for `static/css/tailwind.gen.css`. |

Game events are `game.GameAction` rows. A database trigger notifies the
eventer, which forwards each event to the browsers allowed to see it. Most
features that change the map live therefore create a `GameAction`.

## Making changes

- **Branch** off `main` and open a pull request against it. Keep a pull
  request to one change; small ones get reviewed faster.
- **Tests**: add or update tests with every change in behaviour. Tests sit
  next to the code as `test_<topic>.py` (or the app's `tests.py`) and run
  against Postgres:

  ```bash
  python manage.py test                 # everything
  python manage.py test game.test_coins # one module
  (cd eventer && go test ./...)
  ```

- **Lint**: `ruff check .` must pass (`ruff check --fix .` fixes most
  problems). Go code must be `gofmt`ed.
- **Models**: run `python manage.py makemigrations` and commit the
  migration. CI fails when a model change has no migration.
- **CSS**: `static/css/tailwind.gen.css` is generated and committed. After
  adding or changing Tailwind/daisyUI classes in templates, JavaScript or
  `forms.py`, rebuild it:

  ```bash
  cd styles/config && npm ci && npm run build
  ```

  CI fails when the committed file is out of date.
- **Commit messages**: say what changes for players, organisers or the
  helpdesk, and why, rather than listing files.

## Code style

- Write for the next reader. Docstrings say what something is for and why;
  comments explain what the code alone cannot.
- Use the game's own words (route point, bounty, claim, helpdesk). A game
  can rename some of them for players (`game/vocabulary.py`), so templates
  use the game's vocabulary rather than hard-coding the words.
- One name per thing. The project is "Claim Game" in text, `claim-game` for
  the repository and services, and `claim_game` for the Python package. A
  map's stops are route points (`RoutePoint`), never stations or stops; the
  group a zone belongs to is its big zone (`Zone.big_zone`). Sheets may still
  call that column "Stadsdeel" or "big_area" (`challenges/sheets.py`
  accepts both), but code does not.
- The map knows places, the game knows what is played there. A map's
  points of interest are landmarks (`maps.Landmark`, with a `category`); a
  bounty (`bounties.Bounty`) is a game's, made from a landmark when a drop picks
  it, and has its own id. Bounties are not challenges, though both pay coins.
- The maps app's package is `maps` (so it does not shadow `map()`), while its
  Django app label stays `map`.
- Keep logic out of views where you can: pure functions (like
  `game/tracking.py`) are easy to test.
- Times are stored in UTC and shown in the game map's time zone
  (`game/local_time.py`).

## Pull request checklist

CI runs all of this on every pull request:

- [ ] `python manage.py test` passes
- [ ] `ruff check .` passes
- [ ] Migrations are committed
- [ ] `tailwind.gen.css` is rebuilt if classes changed
- [ ] UI changes come with a screenshot in the pull request

## License

By contributing you agree that your contributions are licensed under the
project's [AGPL-3.0 license](LICENSE).
