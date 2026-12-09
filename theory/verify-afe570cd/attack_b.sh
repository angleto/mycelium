#!/bin/sh
# Script attacks on theory/untested.sh. Each mutant is restored from a backup copy.
W=/home/angelo/data/WORK/mycelium/.claude/worktrees/agent-af7f8ec109da38a4e
B=/tmp/claude-1000/s/855234271768/scratchpad/afe/bak
mkdir -p $B
cd $W
for f in theory/README.md theory/Close.sym core/tests/test_task_possession.py core/tests/test_close_sequences.py core/tests/test_escalation.py core/tests/test_verify_round3_attacks.py core/tests/test_escalation_sequences.py; do
  mkdir -p "$B/$(dirname $f)"; cp "$f" "$B/$f"
done
restore() { for f in $(cd $B && find . -type f); do cp "$B/$f" "$W/$f"; done; }
run() { out=$(theory/untested.sh 2>&1); rc=$?; printf '%s\n' "$out" | tail -4; echo "exit=$rc"; }

echo "### 0 baseline"; run
echo "### 1a rename in README and Close.sym (UNDER_OWN_ONLY -> UNDER_OWN_ONLY_X)"
sed -i 's/UNDER_OWN_ONLY/UNDER_OWN_ONLY_X/g' theory/README.md theory/Close.sym; run; restore
echo "### 1b rename in README only"
sed -i 's/UNDER_OWN_ONLY/UNDER_OWN_ONLY_X/g' theory/README.md; run; restore
echo "### 2 remove the test mentions of UNDER_OWN_ONLY"
sed -i 's/``UNDER_OWN_ONLY``/the theorem/' core/tests/test_task_possession.py; grep -c UNDER_OWN_ONLY core/tests/test_task_possession.py; run; restore
echo "### 3 README citation of an uncited theorem (ECREATE_OK) with no test"
echo 'Base case: `ECREATE_OK`.' >> theory/README.md; run; restore
echo "### 4a Close CREATE_OK test relabelled Escalate.sym"
sed -i '141s/theory\/Close.sym, ``CREATE_OK``/theory\/Escalate.sym, ``CREATE_OK``/' core/tests/test_close_sequences.py; sed -n 141p core/tests/test_close_sequences.py; run; restore
echo "### 4b Escalate STEP_KEEPS lines relabelled Close.sym"
sed -i 's/Escalate.sym, ``STEP_KEEPS``/Close.sym, ``STEP_KEEPS``/' core/tests/test_escalation.py core/tests/test_verify_round3_attacks.py; run; restore
echo "### 4c Escalate RUN_KEEPS relabelled Close.sym"
sed -i 's/Escalate.sym, ``RUN_KEEPS``/Close.sym, ``RUN_KEEPS``/' core/tests/test_escalation_sequences.py; grep -n 'RUN_KEEPS' core/tests/test_escalation_sequences.py; run; restore
echo "### 4d wrong-doc evasion: Escalate CREATE_OK tests removed, a Close test line says 'not the one in Escalate.sym'"
sed -i 's/Escalate.sym, ``CREATE_OK``/the creation lemma/' core/tests/test_escalation_sequences.py
sed -i '141s/theory\/Close.sym, ``CREATE_OK``/theory\/Close.sym, ``CREATE_OK`` (not Escalate.sym)/' core/tests/test_close_sequences.py
grep -n 'CREATE_OK' core/tests/test_escalation_sequences.py core/tests/test_close_sequences.py; run; restore
echo "### 5 name in an unrelated .py under tests only as a word (non-docstring): remove UNDER_OWN_ONLY test mentions, put it in a string in conftest"
sed -i 's/``UNDER_OWN_ONLY``/the theorem/' core/tests/test_task_possession.py
echo '# UNDER_OWN_ONLY' >> core/tests/test_close_sequences.py
run; restore
echo "### after restore"; run
