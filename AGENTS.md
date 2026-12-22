# Notes for AI coding agents

Read [CONTRIBUTING.md](CONTRIBUTING.md) first: everything there applies to you
too. This file adds what an agent tends to get wrong.

## Running things

- Python 3.12 and **Django 6.1** (`requirements.txt`). An older system Django
  will fail on imports such as `forms.ColorInput`: use a virtualenv.
- Tests need Postgres. Set `PGGSSENCMODE=disable`, or the connection may
  hang forever on macOS.
- When several agents or checkouts run tests on one machine, give each a
  unique `POSTGRES_DB` (e.g. `claim_game_<task>`), otherwise their
  `test_<db>` databases collide.
- The full suite takes a few minutes. Run the relevant modules while
  iterating (`python manage.py test game.test_claims`) and the full suite
  before you finish.
- If a test fails in parallel mode with `cannot pickle 'traceback' object`,
  rerun without `--parallel` (or `pip install tblib`) to see the real error.

## Before you finish

1. `ruff check .`
2. `python manage.py makemigrations --check --dry-run`: no missing migrations.
3. `python manage.py test`
4. If you touched templates, JavaScript or `forms.py` classes:
   `cd styles/config && npm run build`, and commit `static/css/tailwind.gen.css`.
5. If you touched `eventer/`: `gofmt -l .`, `go vet ./...`, `go test ./...`.

## Conventions

- Game events go through `game.GameAction`. The eventer streams them to
  browsers, and `visible_to_team` decides who sees them. A change that should
  update open maps live needs a `GameAction`.
- Live locations enter only through `game.live.record_fix`. Tracking maths
  stays in `game/tracking.py` without database access.
- Game URLs carry a role (helpdesk, team or spectator). In tests, build them
  with `game.testing.game_url`.
- Words players see may be renamed per game (`game/vocabulary.py`). Use the
  vocabulary in templates instead of hard-coding "route point" or "coin".
- `default.env` is public and holds development defaults only. Never put real
  secrets in it; they go in `.env`, which git ignores. With
  `DJANGO_DEBUG=False`, settings refuse to start while its dev secrets are in use.
- Don't edit existing migrations. Add a new one.
- Keep docstrings and comments in the existing style: plain sentences that
  explain why.
