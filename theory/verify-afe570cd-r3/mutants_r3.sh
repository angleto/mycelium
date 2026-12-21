#!/bin/sh
# Round 3 of the verification of task afe570cd: mutants not in the round 2
# harness, each run against the tests that name the theorem (named.py), without -n.
# PORT names the verification database (t.sh). Restores each file after.
H=$(cd "$(dirname "$0")/../verify-afe570cd-r2" && pwd)
W=$(cd "$H/../.." && pwd)
SV=core/src/mycelium_core/services
cd "$W" || exit 2
BAK=$(mktemp -d)
named() { for n in "$@"; do python3 "$H/named.py" "$n" | grep '::'; done | sort -u; }
code() {
  id=$1 f=$2 old=$3 new=$4; shift 4
  echo "== $id ($f)"
  cp "$f" "$BAK/f" || return
  if python3 "$H/mut.py" "$f" "$old" "$new"; then sh "$H/t.sh" "$@"; fi
  cp "$BAK/f" "$f"
}
R=$(named PROGRESS NO_DEADLOCK PROGRESS_KEEPS_READY)
# SS holds back even after the predecessor has started (actual_start ignored).
# shellcheck disable=SC2086
code R3-SS-START $SV/readiness.py \
  '            predecessor.actual_start.is_(None),\n' '' $R
# SS holds back even when the predecessor left its initial state.
# shellcheck disable=SC2086
code R3-SS-INITIAL $SV/readiness.py \
  '            predecessor_state.is_initial.is_(True),\n' '' $R
# SS holds back even when the predecessor is finished.
# shellcheck disable=SC2086
code R3-SS-TERMINAL $SV/readiness.py \
  '            predecessor_state.is_initial.is_(True),\n            predecessor_state.is_terminal.is_(False),\n' \
  '            predecessor_state.is_initial.is_(True),\n' $R
# FF holds a start back like FS.
# shellcheck disable=SC2086
code R3-FF-HOLDS $SV/readiness.py \
  '            dependency.type == DependencyType.FS,\n            predecessor_state.is_terminal.is_(False),' \
  '            dependency.type.in_((DependencyType.FS, DependencyType.FF)),\n            predecessor_state.is_terminal.is_(False),' $R
E=$(named AGENT_LOOP_BOUNDED HOME_KEEPS)
# The threshold of the workflow the work left is ignored after a realignment.
# shellcheck disable=SC2086
code R3-ESC-WF $SV/escalations.py \
  '        if workflow_id is not None\n' '        if False\n' $E
# A send-back caused by a realignment is not counted.
# shellcheck disable=SC2086
code R3-ESC-REALIGNED $SV/escalations.py \
  '                    Verification.outcome == VerificationOutcome.todo.value,\n' \
  '                    Verification.outcome == VerificationOutcome.todo.value,\n                    Verification.cause.is_distinct_from("realigned"),\n' $E
# Off by one on the count: the send-back just recorded is not counted.
# shellcheck disable=SC2086
code R3-ESC-MINUS1 $SV/escalations.py \
  '    failures = await failures_since_last(session, task_id=task_id)\n' \
  '    failures = await failures_since_last(session, task_id=task_id) - 1\n' $E
rm -rf "$BAK"
