#!/bin/bash
#
# SPDX-License-Identifier: BSD-3-Clause
#
# Flush-skip mutation check, see README.md. For the unmodified tree and then
# for each mutant: copy the ocf tree, patch it with mutate.py, rebuild pyocf
# and run tests/flush_skip. The unmodified tree must pass; every mutant must
# make at least one test fail.
#
# usage: run_mutants.sh [mutant ...]     (default: all of mutate.py --list)
# env:   WORKDIR  scratch dir (default: a new mktemp dir, kept for the logs)
#        JOBS     make -j (default 4)      XDIST  pytest -n (default 3)

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
root=$(cd "$here/../../../../.." && pwd)    # ocf repo root
JOBS=${JOBS:-4}
XDIST=${XDIST:-3}
WORKDIR=${WORKDIR:-$(mktemp -d /tmp/flush-skip-mutants.XXXXXX)}
mutants=("$@")
[ ${#mutants[@]} -gt 0 ] || read -ra mutants <<< "$(python3 "$here/mutate.py" --list)"

summary=$WORKDIR/summary
mkdir -p "$WORKDIR"
: > "$summary"
echo "workdir: $WORKDIR"
bad=0
for m in baseline "${mutants[@]}"; do
  dir=$WORKDIR/$m
  rm -rf "$dir"; mkdir -p "$dir"
  (cd "$root" && tar --exclude=.git -cf - .) | tar -xf - -C "$dir"
  rm -rf "$dir/tests/functional/pyocf/ocf" "$dir/tests/functional/pyocf/libocf.so"
  find "$dir" -name '*.o' -delete
  if [ "$m" != baseline ] && ! python3 "$here/mutate.py" "$m" "$dir" > "$dir.mutlog" 2>&1; then
    echo "$m: MUTATE-FAILED $(tail -1 "$dir.mutlog")" >> "$summary"; bad=1; continue
  fi
  if ! make -C "$dir/tests/functional" -j"$JOBS" > "$dir.build" 2>&1; then
    echo "$m: BUILD-FAILED" >> "$summary"; bad=1; continue
  fi
  (cd "$dir/tests/functional" && timeout 1500 python3 -m pytest tests/flush_skip -q \
    -p no:cacheprovider --timeout=300 --tb=line --show-capture=no -n "$XDIST" -rf) \
    > "$dir.log" 2>&1
  res=$(grep -E ' passed| failed' "$dir.log" | tail -1)
  case $m:$res in
    baseline:*failed*|baseline:) echo "$m: FAILED $res" >> "$summary"; bad=1 ;;
    baseline:*) echo "$m: $res" >> "$summary" ;;
    *failed*) echo "$m: killed ($res)" >> "$summary" ;;
    *) echo "$m: SURVIVED ($res)" >> "$summary"; bad=1 ;;
  esac
  rm -rf "$dir"
done
cat "$summary"
[ $bad -eq 0 ] && echo "baseline passed, all ${#mutants[@]} mutants killed" || echo "FAILED: see $summary"
exit $bad
