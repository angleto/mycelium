#!/bin/sh
# Check every theory document with Symbolum's batch checker, and fail unless
# every declaration is proved or defined.
#
# SYMBOLUM_HOME names an unpacked Symbolum distribution that has
# bin/symbolum-check (7.0.9 or later). Each run rebuilds Symbolum's chain
# before it reads a document, about two and a half minutes on a laptop, so
# for writing proofs use warm.py, which keeps one checker alive.
set -eu
: "${SYMBOLUM_HOME:?name an unpacked Symbolum distribution (7.0.9 or later)}"
cd "$(dirname "$0")"
status=0
for f in *.sym; do
  out=$("$SYMBOLUM_HOME/bin/symbolum-check" "$f" 2>&1) || status=1
  printf '%s\n' "$out" | grep -E '^line [0-9]+: theorem|axioms:|declarations' || true
  printf '%s\n' "$out" | grep -q ', 0 not proved' || status=1
done
exit $status
