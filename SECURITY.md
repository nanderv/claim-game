# Security policy

## Reporting a vulnerability

Please **do not open a public issue** for security problems. Report them
privately through GitHub instead:
[Report a vulnerability](https://github.com/nanderv/claim-game/security/advisories/new).

Include what you found, how to reproduce it and what an attacker could do with
it. You can expect a first reply within a week. Once a fix is out, we're happy
to credit you in the advisory.

## Supported versions

Only the latest `main` is supported; there are no released versions.

## Running your own instance

- Set your own `DJANGO_SECRET_KEY` and `EVENTER_SECRET` in `.env`. The values
  in `default.env` are public, and the app refuses to start with them unless
  `DJANGO_DEBUG=True`.
- Never run with `DJANGO_DEBUG=True` on a server others can reach.
- Players' live locations are personal data. Only give helpdesk and admin
  rights to people who need them, and remove old location history you no
  longer need.
