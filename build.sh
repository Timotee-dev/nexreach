#!/usr/bin/env bash
# Runs on the server each time you deploy.
set -o errexit
pip install -r requirements-server.txt
python manage.py collectstatic --noinput
python manage.py migrate --noinput
python manage.py setup_campaigns || true
# Creates your dashboard login the first time, from DJANGO_SUPERUSER_USERNAME / _EMAIL / _PASSWORD
if [ -n "$DJANGO_SUPERUSER_USERNAME" ] && [ -n "$DJANGO_SUPERUSER_PASSWORD" ]; then
  python manage.py createsuperuser --noinput || true
fi
