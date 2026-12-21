#!/bin/sh
# Check every theory document with Symbolum's batch checker, and fail unless
# every declaration is proved or defined, and every name the README cites
# still exists.
#
# SYMBOLUM_HOME names an unpacked Symbolum distribution that has
# bin/symbolum-check (7.0.10 or later: Deps.sym is written in the forms of
# Symbolum's docs/adr/0084); theory/fetch.sh gives a verified one.
# Each run rebuilds Symbolum's chain before it reads a document, about two
# and a half minutes on a laptop, so for writing proofs use warm.py, which
# keeps one checker alive.
#
# The README is where a theorem is tied to the code it models. A theorem
# renamed or deleted in a .sym file leaves every document proved, so the
# count alone stays green while the README cites a theorem that no longer
# exists (task 74342213). Every capitalised name the README cites in
# backticks must therefore be a theorem the checker proved on this run, or a
# definition, a constructor or an axiom of the theory.
#
# What this does not catch: a theorem weakened to something trivial under the
# same name. That is read in review, against the statement the README gives.
set -eu
: "${SYMBOLUM_HOME:?name an unpacked Symbolum distribution (7.0.10 or later)}"
cd "$(dirname "$0")"
work=$(mktemp -d "${TMPDIR:-/tmp}/theory-check.XXXXXX")
trap 'rm -rf "$work"' EXIT
status=0
checked=0
for f in *.sym; do
  [ -f "$f" ] || { echo "check.sh: no .sym document in theory/" >&2; exit 1; }
  echo "== $f"
  out=$("$SYMBOLUM_HOME/bin/symbolum-check" "$f" 2>&1) || status=1
  printf '%s\n' "$out" | grep -E '^line [0-9]+: theorem|axioms:|declarations' || true
  printf '%s\n' "$out" | grep -q ', 0 not proved' || { echo "check.sh: $f is not proved entirely" >&2; status=1; }
  printf '%s\n' "$out" | sed -n 's/^line [0-9]*: theorem \([A-Za-z0-9_]*\): proved$/\1/p' >> "$work/known"
  printf '%s\n' "$out" | sed -n 's/^ *axioms: //p' | tr ',' '\n' | tr -d ' ' >> "$work/known"
  checked=$((checked + 1))
done
# Definitions, and the constructors of every datatype, by name.
sed -n 's/^define \([A-Z][A-Za-z0-9_]*\).*/\1/p' *.sym >> "$work/known"
sed -n 's/^datatype [a-z][A-Za-z0-9_]* *= *//p' *.sym | tr '|' '\n' \
  | sed -n 's/^ *\([A-Z][A-Za-z0-9_]*\).*/\1/p' >> "$work/known"
sort -u "$work/known" -o "$work/known"
./cited.sh | cut -d' ' -f2 | sort -u > "$work/cited"
missing=$(comm -23 "$work/cited" "$work/known")
if [ -n "$missing" ]; then
  echo "check.sh: the README cites names that no document proves or defines:" >&2
  printf '  %s\n' $missing >&2
  status=1
fi
echo "== $checked documents; $(wc -l < "$work/cited") names cited by the README, all found: $([ -z "$missing" ] && echo yes || echo no)"
exit $status
