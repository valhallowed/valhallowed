#!/usr/bin/env bash
# Fail unless the images CI builds (docker-bake.hcl's default group) are exactly
# the images a release ships (install/compose.yaml's x-vhd block). Promotion
# tags only what the install lists, so an image in one list and not the other
# leaves every candidate unpromotable, or ships an image no install runs. Also
# fail unless Dependabot's docker updates watch every images/ directory with a
# Dockerfile, unless each image's NOTICE names the versions its Dockerfile pins
# as ARGs, and each source it links at a tag (tree/v<version>) is of a version
# its Dockerfile pins and its entry names, unless the checks run the Python
# minor version the images install, and unless every child's image runs as the
# game runtime's user id.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

rendered=$(mktemp --suffix=.yaml)
scripts/render-install.sh check "$rendered"

errors=$(mktemp)
trap 'rm -f "$rendered" "$errors"' EXIT
if ! printed=$(TAGS=check docker buildx bake --print 2>"$errors"); then
  echo "check-images: docker buildx bake --print failed:" >&2
  cat "$errors" >&2
  exit 1
fi
built=$(jq -r '.target[] | .tags // [] | .[]' <<< "$printed" | sort)
listed=$(scripts/install-images.sh "$rendered" | sort)
if [[ -z $built || $built != "$listed" ]]; then
  echo "check-images: CI builds and the install lists different images:" >&2
  diff <(echo "$built") <(echo "$listed") | sed -n 's/^</  built, not listed:/p; s/^>/  listed, not built:/p' >&2 || true
  exit 1
fi

images=$(find images -mindepth 2 -maxdepth 2 -name Dockerfile -printf '/%h\n' | sort)
# The docker entries' directory or directories, whichever key each uses.
watched=$(awk '/^  - package-ecosystem:/ { docker = ($3 == "docker") }
  docker && /^ +(directory: |- )\/images\// { print $NF }' .github/dependabot.yml | sort)
if [[ $images != "$watched" ]]; then
  echo "check-images: Dependabot watches different images/ directories than have a Dockerfile:" >&2
  diff <(echo "$images") <(echo "$watched") | sed -n 's/^</  not watched:/p; s/^>/  no Dockerfile:/p' >&2 || true
  exit 1
fi
for dockerfile in images/*/Dockerfile; do
  notice=${dockerfile%Dockerfile}NOTICE
  [[ -f $notice ]] || continue
  pinned=$(sed -n 's/^ARG [A-Z_]*_VERSION=//p' "$dockerfile")
  while IFS= read -r version; do
    [[ -n $version ]] || continue
    if ! grep -qF " $version" "$notice"; then
      echo "check-images: $notice does not name $version, which $dockerfile pins" >&2
      exit 1
    fi
  done <<< "$pinned"
  # A pin move that renames the version and leaves its source link behind: each
  # entry is a paragraph whose first line names its version.
  while IFS=$'\t' read -r linked entry; do
    if ! grep -qxF "$linked" <<< "$pinned" || [[ " $entry " != *" $linked "* ]]; then
      echo "check-images: $notice links the source of $linked under '$entry', which pins or names another version" >&2
      exit 1
    fi
  done < <(awk 'BEGIN { RS = "" } {
    entry = $0; sub(/\n.*/, "", entry); rest = $0
    while (match(rest, /tree\/v[0-9]+(\.[0-9]+)*/)) {
      print substr(rest, RSTART + 6, RLENGTH - 6) "\t" entry
      rest = substr(rest, RSTART + RLENGTH)
    }
  }' "$notice")
done
# Dependabot takes only patch releases of the checks' Python; a new minor version
# moves with the Debian base, by hand.
checks=$(sed -n 's/^FROM python:\([0-9]*\.[0-9]*\)\..*/\1/p' images/tools/Dockerfile)
shipped=$(sed -n 's/^ *python3=\([0-9]*\.[0-9]*\)\..*/\1/p' images/*/Dockerfile | sort -u)
if [[ -z $checks || $shipped != "$checks" ]]; then
  echo "check-images: the checks run Python ${checks:-none}; the images install ${shipped//$'\n'/, }" >&2
  exit 1
fi
# vhd apply makes every child's log folder as the game runtime's user, so each
# child's image must run as that user id to write its own (docs/architecture.md
# § Logs): the user each creates, and the last USER line names.
runtime_uid=
for image in game-runtime data-layer web-map; do
  dockerfile=images/$image/Dockerfile
  uid=$(sed -n 's/.*useradd .*--uid \([0-9][0-9]*\) .* vhd \\$/\1/p' "$dockerfile")
  user=$(sed -n 's/^USER //p' "$dockerfile" | tail -n1)
  if [[ -z $uid || $uid == *$'\n'* || $user != vhd ]]; then
    echo "check-images: $dockerfile does not run as its one user vhd, created with a --uid" >&2
    exit 1
  fi
  runtime_uid=${runtime_uid:-$uid}
  if [[ $uid != "$runtime_uid" ]]; then
    echo "check-images: $dockerfile runs as uid $uid, not the game runtime's $runtime_uid" >&2
    exit 1
  fi
done
echo "check-images: CI builds exactly the images the install lists, Dependabot watches every Dockerfile, every NOTICE names its pinned versions and links only their tags, the checks run the images' Python, and every child's image runs as the game runtime's user id"
