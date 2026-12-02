#!/usr/bin/env bash
set -e

echo "[application-entrypoint] Applying Django database migrations..."
attempt=1
until python manage.py migrate --noinput; do
    if [ "$attempt" -ge 3 ]; then
        echo "[application-entrypoint] ERROR: Django migrations failed after $attempt attempts." >&2
        exit 1
    fi
    echo "[application-entrypoint] Migration attempt $attempt failed; retrying in 2s..." >&2
    attempt=$((attempt + 1))
    sleep 2
done
echo "[application-entrypoint] Database migrations applied successfully."

exec "$@"
