#!/usr/bin/env bash
# Build the three images from REF and from this tree with the same toolchain and require them to be
# byte-identical. Also require the opt-in flags to change the image, so that the check means something.
#   scripts/compare_images.sh [REF]      default: the validated release tag
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
REF=${1:-phase2-go-v1.0}
TMP=$(mktemp -d)
trap 'git -C "$ROOT" worktree remove --force "$TMP/ref" >/dev/null 2>&1 || true; rm -rf "$TMP"' EXIT
git -C "$ROOT" worktree add --detach -q "$TMP/ref" "$REF"
cp "$ROOT/scripts/check_image.py" "$TMP/ref/scripts/" # only this version finds a system toolchain
build() { make -C "$1" APP="$2" VARIANT="$3" EXTRA_CFLAGS="$4" GIT_ID=compare >"$TMP/log" 2>&1 ||
  { cat "$TMP/log"; exit 1; }; }
for app in benchmark phase2 inversion; do
  build "$TMP/ref" "$app" _cmp ""
  build "$ROOT" "$app" _cmp ""
  cmp "$TMP/ref/build/${app}_cmp/kestrel.bin" "$ROOT/build/${app}_cmp/kestrel.bin"
  echo "$app: identical to $REF"
  for flag in KESTREL_EXP_SINGLE_ALARM KESTREL_TIMING_PINS; do
    build "$ROOT" "$app" "_cmp_$flag" "-D$flag=1"
    if cmp -s "$ROOT/build/${app}_cmp/kestrel.bin" "$ROOT/build/${app}_cmp_$flag/kestrel.bin"; then
      echo "$app: $flag has no effect"; exit 1
    fi
  done
done
