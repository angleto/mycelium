#!/bin/sh
# List the theorems the README cites that no test names, and exit 1 if there
# is any.
#
# check.sh proves that the theory holds. It says nothing about the code,
# because a theorem holds of the model, and the README's tables only claim
# that the code does what the model says. This script ties every cited
# theorem to a test that names it (task afe570cd). The naming is a promise
# that the test exercises both the operation and the property; review keeps
# that promise, and this script only catches a theorem nobody promised for.
#
# The names come from cited.sh, the same reader check.sh uses. A theorem
# counts as named when a line under core/tests or api/tests contains it as a
# word. Several documents declare a theorem under the same name (CREATE_OK,
# for one), and a test of one of them says nothing about the others. For such
# a name the line must also contain the document, for example
# "Close.sym, ``CREATE_OK``".
#
# A theorem can be a contract for code not yet written, and then no test can
# name it until that code exists. Such a theorem is declared in the list
# below, with the task that will bring the code and its test, and the README
# cites it like any other. The list fails the run in three cases: a name that
# no document declares as a theorem, because a contract for nothing hides a
# typo; a name some test already names, because the entry has done its work
# and is to be removed; and an entry without a task id, because a contract
# nobody is to fulfil is a theorem left untested.
#
# A step lemma (a theorem whose name ends in _KEEPS or _GROWS) is covered by
# the test of the operation whose step it proves, and the README's row of
# that operation says which test that is, as `test_file.py::test_name`. The
# run fails when such a row names no test, when a test it names does not
# exist, and when none of the tests it names names the lemma in its own
# text (its definition, docstring and body), with the document for a name
# several documents declare. It also fails when the README cites a step
# lemma only outside its tables, since the row is where the test is named.
#
# What this does not catch: a test that names a theorem but exercises
# something else, and a theorem cited under the wrong slice. Both are read in
# review.
set -eu
cd "$(dirname "$0")"
tests="../core/tests ../api/tests"
# The contracts: a theorem, then the task whose code will carry its test.
contracts='
SCOPE_CONFLICT_FLAGGED c2404273
LOCK_ORDER_NO_CYCLE d997654d
OPPOSITE_ORDER_DEADLOCKS d997654d
RESERVED_ACT_COVERED cfde7634
AGENT_GRANT_COVERS_NOTHING cfde7634
DELEGATED_ACT_LANDS cfde7634
'
missing=0
cited=0
pairs=$(./cited.sh)
# Every theorem a document declares, as "<document> <NAME>".
declared=$(for f in *.sym; do
  sed -n "s/^theorem \([A-Z][A-Za-z0-9_]*\).*/$f \1/p" "$f"
done | sort -u)
# Resolve each citation to the document that declares the theorem: the
# slice's own when it declares it, otherwise the only document that does.
# A name that is not a theorem (a definition, a constructor, an axiom) is
# left out, because there is nothing to test about it.
resolve() {
  while read -r doc name; do
    if printf '%s\n' "$declared" | grep -qxF -e "$doc $name"; then
      echo "$doc $name"
    else
      owners=$(printf '%s\n' "$declared" | awk -v n="$name" '$2 == n')
      case $(printf '%s' "$owners" | grep -c .) in
        0) ;;
        1) echo "$owners" ;;
        # Cited outside every slice that declares it, and declared by several:
        # no test could say which one it covers, so it is reported unresolved.
        *) echo "UNRESOLVED $name" ;;
      esac
    fi
  done | sort -u
}
resolved=$(printf '%s\n' "$pairs" | resolve)
for_name() { printf '%s\n' "$declared" | awk -v n="$1" '$2 == n' | grep -c .; }
# shellcheck disable=SC2086 # $tests is a list of directories
named() { grep -rqw "$1" $tests --include='*.py' --include='*.ts'; }
bad=0
listed=$(printf '%s\n' "$contracts" | while read -r name task rest; do
  [ -n "$name" ] || continue
  if [ "$(for_name "$name")" = 0 ]; then
    echo "contract: $name is not a theorem of any document" >&2
    echo BAD
  elif named "$name"; then
    echo "contract: $name is named by a test, remove it from the contracts" >&2
    echo BAD
  elif ! printf '%s' "$task" | grep -qxE '[0-9a-f]{8}' || [ -n "$rest" ]; then
    echo "contract: $name names no task id, as in '$name c2404273'" >&2
    echo BAD
  fi
  echo "$name"
done)
printf '%s\n' "$listed" | grep -qx BAD && bad=1
# The text of one test function, from its def to the next statement at the
# top level of its file; fails when no file under the tests defines it.
body() {
  # shellcheck disable=SC2086 # $tests is a list of directories
  file=$(find $tests -name "${1%%::*}" -type f | head -n 1)
  [ -n "$file" ] || return 1
  awk -v t="${1#*::}" '
    $0 ~ "^(async )?def " t "\\(" { on = 1; found = 1; print; next }
    on && /^[^ \t#)]/ { exit }
    on { print }
    END { exit !found }
  ' "$file"
}
# Each (row, step lemma) the README cites, and those a test on the row names.
rows=$(./cited.sh --rows)
needed=$(printf '%s\n' "$rows" | while read -r line doc name test; do
  case $name in *_KEEPS | *_GROWS) ;; *) continue ;; esac
  [ "$(for_name "$name")" -gt 0 ] && echo "$line $name"
done | sort -u)
covered=$(printf '%s\n' "$rows" | while read -r line doc name test; do
  [ "$test" = - ] && continue
  case $name in *_KEEPS | *_GROWS) ;; *) continue ;; esac
  text=$(body "$test") || continue
  if [ "$(for_name "$name")" -gt 1 ]; then
    printf '%s\n' "$text" | grep -w -e "$name" | grep -qF -e "$doc" || continue
  else
    printf '%s\n' "$text" | grep -qw -e "$name" || continue
  fi
  echo "$line $name"
done | sort -u)
for test in $(printf '%s\n' "$rows" | awk '$4 != "-" { print $4 }' | sort -u); do
  if ! body "$test" > /dev/null; then
    echo "README names a test no file defines: $test"
    bad=1
  fi
done
uncovered=$(printf '%s\n' "$needed" | grep -vxF -e "$covered" -e '' || true)
# A step lemma the README cites only in prose has no row, so the checks above
# never see it: moving it out of its row, or deleting the row, would pass.
# Every cited step lemma is to sit in a row, resolved to its document the
# same way as the citations.
inrows=$(printf '%s\n' "$rows" | awk '{ print $2, $3 }' | resolve)
rowless=$(printf '%s\n' "$resolved" | while read -r doc name; do
  case $name in *_KEEPS | *_GROWS) ;; *) continue ;; esac
  printf '%s\n' "$inrows" | grep -qxF -e "$doc $name" || echo "$doc $name"
done)
if [ -n "$rowless" ]; then
  printf '%s\n' "$rowless" | while read -r doc name; do
    echo "README cites the step lemma $doc $name in no table row"
  done
  bad=1
fi
if [ -n "$uncovered" ]; then
  printf '%s\n' "$uncovered" | while read -r line name; do
    echo "README line $line: no test on the row names the step lemma $name"
  done
  bad=1
fi
echo "== $(printf '%s\n' "$needed" | grep -c . || true) step lemmas cited in table rows; with no test on the row that names them: $(printf '%s\n' "$uncovered" | grep -c . || true)"
printf '%s\n' "$resolved" | {
  while read -r doc name; do
    [ -n "$name" ] || continue
    cited=$((cited + 1))
    printf '%s\n' "$listed" | grep -qxF -e "$name" && continue
    if [ "$(for_name "$name")" -gt 1 ]; then
      # shellcheck disable=SC2086 # $tests is a list of directories
      grep -rhw "$name" $tests --include='*.py' --include='*.ts' | grep -qF -e "$doc" && continue
    else
      # shellcheck disable=SC2086 # $tests is a list of directories
      grep -rqw "$name" $tests --include='*.py' --include='*.ts' && continue
    fi
    echo "untested: $doc $name"
    missing=$((missing + 1))
  done
  echo "== $cited theorems cited by the README; named by no test: $missing; contracts: $(printf '%s\n' "$listed" | grep -vcx -e BAD -e '' || true)"
  [ "$missing" = 0 ] && [ "$bad" = 0 ]
}
