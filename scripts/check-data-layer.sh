#!/usr/bin/env bash
# Run the data layer's tests inside the data-layer image's test stage, against
# the PostgreSQL and psycopg the image ships, so Docker is the only dependency.
# scripts/check-python.sh data runs the same tests where PostgreSQL is absent,
# and skips those that need it.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

docker buildx bake data-layer-test
# Here a test that skips itself for want of PostgreSQL fails the check: the image's PostgreSQL is
# where the data layer's code expects it, or nothing here tested the database.
if ! output=$(docker run --rm --network none vhd-data-layer-test:local -rs); then
  echo "$output"
  exit 1
fi
echo "$output"
if [[ $(tail -n 1 <<< "$output") =~ [0-9]+\ skipped ]]; then
  echo "check-data-layer: tests were skipped against the image's own PostgreSQL" >&2
  exit 1
fi
echo "check-data-layer: the data layer passes against its own PostgreSQL"
