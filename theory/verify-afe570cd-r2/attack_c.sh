#!/bin/sh
# shellcheck disable=SC2016 # backticks are the README's, not command substitution
# Attacks on theory/untested.sh's row check and document binding, round 2 of
# the verification of task afe570cd. Run on a COPY of theory/, core/tests and
# api/tests, never on the worktree a pytest run is reading:
#   attack_c.sh DIR   (DIR holds theory/, core/tests/, api/tests/)
# Each attack is undone from a backup before the next. The README line of the
# RES_KEEPS row is found by its text, not by number.
set -u
W=$1
cd "$W" || exit 2
B=$(mktemp -d)
cp theory/README.md core/tests/test_close_sequences.py core/tests/test_escalation.py "$B/"
restore() {
  cp "$B/README.md" theory/
  cp "$B/test_close_sequences.py" "$B/test_escalation.py" core/tests/
}
run() {
  out=$(sh theory/untested.sh 2>&1)
  rc=$?
  printf '%s\n' "$out" | tail -3
  echo "exit=$rc"
}
L=$(grep -n '`RES_KEEPS`' theory/README.md | head -n 1 | cut -d: -f1)
OK_TEST=test_the_count_starts_again_after_the_task_came_back
OTHER=test_a_task_whose_budget_is_spent_returns_to_a_person

echo "### C0 baseline (RES_KEEPS row at line $L)"
run
echo "### C1 the row's test renamed to one no file defines"
sed -i "${L}s/$OK_TEST/${OK_TEST}X/" theory/README.md
run
restore
echo "### C2 the row's test column emptied"
sed -i "${L}s/\`test_escalation.py::$OK_TEST\`//" theory/README.md
run
restore
echo "### C3 the row names an existing test that does not name RES_KEEPS"
sed -i "${L}s/$OK_TEST/$OTHER/" theory/README.md
run
restore
echo "### C4 the row removed"
sed -i "${L}d" theory/README.md
run
echo "RES_KEEPS still cited: $(grep -c '`RES_KEEPS`' theory/README.md)"
restore
echo "### C5 the step lemma moved out of its row into a sentence of prose"
sed -i "${L}s/\`RES_KEEPS\`/kept/" theory/README.md
echo 'Resolving a reason keeps the invariant (`RES_KEEPS`).' >> theory/README.md
run
restore
echo "### C6 the Close CREATE_OK test relabelled Workflow.sym"
sed -i 's/theory\/Close.sym, ``CREATE_OK``/theory\/Workflow.sym, ``CREATE_OK``/' core/tests/test_close_sequences.py
grep -n 'CREATE_OK' core/tests/test_close_sequences.py | head -n 3
run
restore
echo "### C7 the Close RUN_KEEPS test relabelled Workflow.sym"
sed -i 's/Close.sym, ``RUN_KEEPS``/Workflow.sym, ``RUN_KEEPS``/; s/Close.sym, ``CREATE_OK`` and ``RUN_KEEPS``/Workflow.sym, ``CREATE_OK`` and ``RUN_KEEPS``/' core/tests/test_close_sequences.py
grep -n 'RUN_KEEPS' core/tests/test_close_sequences.py | head -n 3
run
restore
echo "### after restore"
run
rm -rf "$B"
