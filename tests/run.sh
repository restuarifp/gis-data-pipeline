#!/usr/bin/env bash
# Regression suite for scripts/ + the dbt project.
#
#   tests/run.sh                  # everything (unit + end-to-end with a throwaway DB)
#   tests/run.sh unit             # fast, no database
#   tests/run.sh integration      # loader -> Postgres -> dbt -> reports only
#   tests/run.sh all --update-golden   # accept INTENDED output changes, then
#                                      # review: git diff tests/golden
#   tests/run.sh unit -k rekap    # extra args go to unittest (-k pattern, -v, ...)
#
# Runs in Docker (Dockerfile.test, python 3.12 + dbt 1.10) on its own compose
# project "gdp-test" with a tmpfs PostGIS — the real stack is never touched.
set -euo pipefail
cd "$(dirname "$0")/.."

mode=all
upd=""
extra=()
for a in "$@"; do
  case "$a" in
    unit|integration|all) mode="$a" ;;
    --update-golden) upd=1 ;;
    *) extra+=("$a") ;;
  esac
done

export UPDATE_GOLDEN="$upd"
export TEST_UID_GID="$(id -u):$(id -g)"
compose=(docker compose -f tests/docker-compose.yml)
trap '"${compose[@]}" down -v --remove-orphans >/dev/null 2>&1 || true' EXIT

"${compose[@]}" build -q tests
case "$mode" in
  unit)
    "${compose[@]}" run --rm --no-deps -e TEST_DB_HOST= tests \
      python -m unittest discover -s tests -t tests "${extra[@]}" ;;
  integration)
    "${compose[@]}" run --rm tests \
      python -m unittest integration.test_pipeline "${extra[@]}" ;;
  all)
    "${compose[@]}" run --rm tests \
      python -m unittest discover -s tests -t tests "${extra[@]}" ;;
esac
