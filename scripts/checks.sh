#!/bin/sh
# Every check. Runs inside the dev image, with PostgreSQL and Redis available.
set -eu

ruff check --no-cache .
ruff format --no-cache --check .
mypy --cache-dir=/tmp/mypy
alembic upgrade head
alembic check
pytest -p no:cacheprovider "$@"
alembic downgrade base
