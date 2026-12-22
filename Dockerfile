# Django app (gunicorn). Build with `--target app`.
FROM python:3.15-slim AS app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Build date and time (UTC), shown as the version in the menu (.git is not in the image).
RUN date -u +"%Y-%m-%d %H:%M UTC" > VERSION

# Gather static assets into /app/staticfiles for the Caddy image below.
RUN python manage.py collectstatic --noinput

# Run as an unprivileged user: the app writes nothing at run time but the
# photos players upload (MEDIA_ROOT, a volume), so a compromised process
# cannot change its own code. Docker gives a new volume this folder's owner;
# rootless podman does not, so the media-permissions service sees to it.
RUN useradd --system --no-create-home app \
    && mkdir -p /app/media && chown app /app/media
USER app

EXPOSE 8000

CMD ["gunicorn", "claim_game.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "3", "--threads", "4", "--access-logfile", "-"]


# Caddy reverse proxy that also serves the static files collected above,
# so they always match the app image built from the same commit.
FROM caddy:2-alpine AS caddy

COPY --from=app /app/staticfiles /srv/static
COPY Caddyfile /etc/caddy/Caddyfile
