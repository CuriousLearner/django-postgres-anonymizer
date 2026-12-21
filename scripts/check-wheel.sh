#!/bin/bash
# Build the wheel, install it alone in a fresh virtual environment and use it against a database.
# This fails when the commands, migrations or presets are missing from the package, or when the
# migrations no longer match the models.
# The database server comes from the libpq variables PGHOST, PGPORT, PGUSER and PGPASSWORD.
set -euo pipefail

cd "$(dirname "$0")/.."
work=$(mktemp -d)
trap 'rm -rf "$work"; dropdb --if-exists wheel_check' EXIT

python -m pip wheel --quiet --no-deps --wheel-dir "$work/dist" .
python -m venv "$work/venv"
"$work/venv/bin/pip" install --quiet "$work"/dist/*.whl "psycopg[binary]"

dropdb --if-exists wheel_check
createdb wheel_check

# Outside the repository, so the installed wheel is the only copy of the package
cd "$work"
cat > wheel_settings.py <<'SETTINGS'
SECRET_KEY = "wheel-check"
INSTALLED_APPS = ["django.contrib.auth", "django.contrib.contenttypes", "django_postgres_anon"]
DATABASES = {"default": {"ENGINE": "django.db.backends.postgresql", "NAME": "wheel_check"}}
SETTINGS
export DJANGO_SETTINGS_MODULE=wheel_settings

for command in "migrate" "makemigrations --check --dry-run" "anon_init" "anon_load_yaml django_auth" "anon_apply"; do
    # shellcheck disable=SC2086
    "$work/venv/bin/python" -m django $command
done
