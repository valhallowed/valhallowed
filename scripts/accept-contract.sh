#!/usr/bin/env bash
# Acceptance helper, not a check: whether the JSON on standard input meets
# contracts/CONTRACT.schema.json, checked as scripts/check-schema.sh checks the
# contracts' examples. Prints why not, and exits non-zero, when it does not.
set -euo pipefail

[[ $# -eq 1 ]] || { echo "usage: $0 CONTRACT < DOCUMENT" >&2; exit 2; }
root=$(cd "$(dirname "$0")/.." && pwd)
docker run --rm -i -v "$root:/repo:ro" -w /repo "$("$root/scripts/tool-image.sh" python)" sh -c '
  pip install --quiet --disable-pip-version-check --root-user-action=ignore --no-deps -r scripts/requirements-check-schema.txt &&
  check-jsonschema --schemafile "contracts/$1.schema.json" -' sh "$1" 2>&1
