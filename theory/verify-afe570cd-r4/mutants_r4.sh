#!/bin/sh
# Round 4 of the verification of task afe570cd. Each mutant is run against the
# tests that name the theorem (named.py), without -n, on the verification
# database (PORT, t.sh). Every file is restored from a copy after its mutant.
#   mutants_r4.sh [GROUP ...]   groups: ff terminal rows esc fresh (default: all)
H=$(cd "$(dirname "$0")/../verify-afe570cd-r2" && pwd)
W=$(cd "$H/../.." && pwd)
SV=core/src/mycelium_core/services
T=core/tests
cd "$W" || exit 2
BAK=$(mktemp -d)
GROUPS_WANTED=${*:-ff terminal rows esc fresh}
want() { for g in $GROUPS_WANTED; do [ "$g" = "$1" ] && return 0; done; return 1; }
named() { for n in "$@"; do python3 "$H/named.py" "$n" | grep '::'; done | sort -u; }
# mutate ID FILE OLD NEW: replace OLD by NEW in FILE, keeping a copy to restore.
mutate() { cp "$2" "$BAK/$1" && python3 "$H/mut.py" "$2" "$3" "$4"; }
restore() { cp "$BAK/$1" "$2"; }
# code ID FILE OLD NEW TEST...: one mutant, the tests, the file restored.
code() {
  id=$1 f=$2 old=$3 new=$4; shift 4
  echo "== $id ($f)"
  if mutate one "$f" "$old" "$new"; then sh "$H/t.sh" "$@"; fi
  restore one "$f"
}
R=$(named PROGRESS NO_DEADLOCK PROGRESS_KEEPS_READY)
FF_OLD='            dependency.type == DependencyType.FS,\n            predecessor_state.is_terminal.is_(False),'
FF_NEW='            dependency.type.in_((DependencyType.FS, DependencyType.FF)),\n            predecessor_state.is_terminal.is_(False),'
SS_START='            predecessor.actual_start.is_(None),\n'

# b. R3-FF-HOLDS across ten seeds of the two graph tests: the seeds are
# widened in the test file for this run only.
if want ff; then
  echo "== R3-FF-HOLDS, seeds 1..10"
  mutate tr $T/test_readiness.py '@pytest.mark.parametrize("seed", [1, 2, 3])\nasync def test_every_open' \
    '@pytest.mark.parametrize("seed", range(1, 11))\nasync def test_every_open'
  python3 "$H/mut.py" $T/test_readiness.py '@pytest.mark.parametrize("seed", [1, 2, 3])\nasync def test_some_open' \
    '@pytest.mark.parametrize("seed", range(1, 11))\nasync def test_some_open'
  echo "-- unmutated, seeds 1..10"
  sh "$H/t.sh" $T/test_readiness.py -k "every_open or some_open"
  echo "-- mutated"
  mutate rd $SV/readiness.py "$FF_OLD" "$FF_NEW" && sh "$H/t.sh" $T/test_readiness.py -k "every_open or some_open"
  restore rd $SV/readiness.py
  echo "-- R4-SF-HOLDS (SF holds a start back like FS), seeds 1..10"
  mutate rd $SV/readiness.py "$FF_OLD" "$(echo "$FF_NEW" | sed 's/DependencyType.FF/DependencyType.SF/')" &&
    sh "$H/t.sh" $T/test_readiness.py -k "every_open or some_open"
  restore rd $SV/readiness.py
  restore tr $T/test_readiness.py
fi

# b. R3-SS-TERMINAL against the named tests and against the round-4 attack test.
if want terminal; then
  # shellcheck disable=SC2086
  code R3-SS-TERMINAL/named $SV/readiness.py \
    '            predecessor_state.is_initial.is_(True),\n            predecessor_state.is_terminal.is_(False),\n' \
    '            predecessor_state.is_initial.is_(True),\n' $R
  code R3-SS-TERMINAL/attack $SV/readiness.py \
    '            predecessor_state.is_initial.is_(True),\n            predecessor_state.is_terminal.is_(False),\n' \
    '            predecessor_state.is_initial.is_(True),\n' $T/test_readiness_attacks_r4.py
fi

# c. _Rows as the oracle. ROWS-ALONE: the transcription of Ready.sym loses
# ~st p, the code is untouched (the tests must fail: _Rows is load-bearing).
# BOTH: the same break in the code and in _Rows (what survives shows what the
# named tests pin only through _Rows).
if want rows; then
  ROWS_OLD='(kind == DependencyType.SS and not self.st[p] and self.iq[p] and not self.tm[p])'
  ROWS_NEW='(kind == DependencyType.SS and self.iq[p] and not self.tm[p])'
  # shellcheck disable=SC2086
  code C-ROWS-ALONE $T/test_readiness.py "$ROWS_OLD" "$ROWS_NEW" $R
  echo "== C-BOTH (readiness.py and test_readiness.py, ~st p dropped in both)"
  # shellcheck disable=SC2086
  mutate rd $SV/readiness.py "$SS_START" '' && mutate tr $T/test_readiness.py "$ROWS_OLD" "$ROWS_NEW" &&
    sh "$H/t.sh" $R
  restore rd $SV/readiness.py
  restore tr $T/test_readiness.py
fi

# d. The escalation threshold, against the tests that name AGENT_LOOP_BOUNDED
# and the ones that name ESC_STEP_KEEPS (the new rehome test among them).
if want esc; then
  E=$(named AGENT_LOOP_BOUNDED ESC_STEP_KEEPS MSTEP_BOUND)
  # shellcheck disable=SC2086
  code D-GT $SV/escalations.py '    elif failures >= threshold:' '    elif failures > threshold:' $E
  # shellcheck disable=SC2086
  code D-PLUS1 $SV/escalations.py \
    '    failures = await failures_since_last(session, task_id=task_id)\n' \
    '    failures = await failures_since_last(session, task_id=task_id) + 1\n' $E
  # shellcheck disable=SC2086
  code D-REHOME-UNCOUNTED $SV/tasks.py \
    '    if leaves_station:\n        sent_back = await _verifications.record(' \
    '    if False:\n        sent_back = await _verifications.record(' $E
  # shellcheck disable=SC2086
  code D-REHOME-NO-AFTER-CHECK $SV/tasks.py \
    '            verification=sent_back,\n            proposal=None,\n            workflow_id=old.workflow_id,\n        )\n' \
    '            verification=sent_back,\n            proposal=None,\n            workflow_id=old.workflow_id,\n        ) if False else None\n' $E
  # shellcheck disable=SC2086
  code D-RESOLVE-NO-RESTART $SV/escalations.py \
    'func.coalesce(TaskEscalation.resolved_at, TaskEscalation.raised_at)' 'TaskEscalation.raised_at' $E
fi

# e. Five theorems the earlier rounds did not mutate, one rule each.
if want fresh; then
  # shellcheck disable=SC2046
  code E-CREATE_OK $SV/tasks.py \
    '    workflow = await wf.resolve_effective_workflow(session, org_id, structural.project_tag_id)\n    initial = await wf.get_initial_state(session, workflow.id)\n' \
    '    workflow = await wf.resolve_effective_workflow(session, org_id, None)\n    initial = await wf.get_initial_state(session, workflow.id)\n' \
    $(named CREATE_OK)
  # shellcheck disable=SC2046
  code E-UNDER_OWN_ONLY $SV/task_leases.py \
    '            return self.worker_id is not None and lease.holder_worker_id == self.worker_id\n' \
    '            return self.worker_id is not None\n' \
    $(named UNDER_OWN_ONLY)
  # shellcheck disable=SC2046
  code E-RES_KEEPS $SV/escalations.py \
    'func.coalesce(TaskEscalation.resolved_at, TaskEscalation.raised_at)' 'TaskEscalation.raised_at' \
    $(named RES_KEEPS)
  # shellcheck disable=SC2046
  code E-WAIT_KEEPS $SV/escalations.py \
    '        if holder.holds(lease):\n            await leases_svc.release(' \
    '        if False:\n            await leases_svc.release(' \
    $(named WAIT_KEEPS)
  # shellcheck disable=SC2046
  code E-REOPEN_HOLDS_BACK $SV/tasks.py \
    '        values={"deleted_at": None},\n        action="restore",' \
    '        values={"deleted_at": dt.datetime.now(tz=dt.UTC)},\n        action="restore",' \
    $(named REOPEN_HOLDS_BACK)
fi
rm -rf "$BAK"
