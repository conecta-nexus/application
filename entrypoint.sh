#!/usr/bin/env bash
set -e

echo "[application-entrypoint] Applying Django database migrations..."
if python manage.py migrate --noinput; then
    echo "[application-entrypoint] Database migrations applied successfully."
else
    echo "[application-entrypoint] WARNING: Django migrations failed or database connection is pending. Continuing startup..."
fi

exec "$@"
