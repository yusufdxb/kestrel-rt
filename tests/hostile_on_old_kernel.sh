#!/usr/bin/env bash
# Show that test_hostile_task detects the defects: build it against the kernel before the fix and
# report each case. Exits 0 only if every attack case fails there.
#   tests/hostile_on_old_kernel.sh [COMMIT]     default 906c49c
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
REF=${1:-906c49c}
TMP=$(mktemp -d)
trap 'git -C "$ROOT" worktree remove --force "$TMP/old" >/dev/null 2>&1 || true; rm -rf "$TMP"' EXIT
git -C "$ROOT" worktree add --detach -q "$TMP/old" "$REF"
cp -r "$ROOT/tests/." "$TMP/old/tests/"
rm -rf "$TMP/old/tests/build"
make -s -C "$TMP/old/tests" build/test_hostile_task WERROR=
bad=0
for c in ceiling_beyond_the_table ceiling_above_control forged_owner wrapping_address random_calls \
  damaged_adc_queue; do
  if (cd "$TMP/old/tests" && timeout 60 build/test_hostile_task "$c") >"$TMP/log" 2>&1; then
    echo "NOT DETECTED  $c"; bad=1
  else
    echo "fails on $REF  $c: $(grep -m1 -oE "CHECK failed.*|runtime error.*|AddressSanitizer: .*" "$TMP/log" || echo "timeout")"
  fi
done
exit $bad
