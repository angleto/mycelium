#!/bin/sh
# Second batch of round 2 (see mutants.sh): authorship, readiness, leases and
# realignment. Same conventions: one mutant at a time, restored from a copy,
# run without -n against the tests that name the theorem.
H=$(cd "$(dirname "$0")" && pwd)
W=$(cd "$H/../.." && pwd)
SV=core/src/mycelium_core/services
T=core/tests
cd "$W" || exit 2
BAK=$(mktemp -d)
ONLY="$*"
want() { for x in $ONLY; do [ "$x" = "$1" ] && return 0; done; return 1; }
code() {
  id=$1 f=$2 old=$3 new=$4; shift 4
  [ -n "$ONLY" ] && ! want "$id" && return
  echo "== $id ($f)"
  cp "$f" "$BAK/f" || return
  if python3 "$H/mut.py" "$f" "$old" "$new"; then sh "$H/t.sh" "$@"; fi
  cp "$BAK/f" "$f"
}

# A model's move no longer makes its worker an author.
code N-RECORDED_MOVE_KEEPS $SV/task_leases.py \
  '        held_in_this_round,\n        moved_in_this_round,\n    )' \
  '        held_in_this_round,\n    )' \
  $T/test_close_sequences.py::test_any_sequence_keeps_every_worker_that_worked_an_author \
  $T/test_task_close_check.py::test_a_move_a_model_made_holding_nothing_makes_its_principal_an_author
# A take no longer makes its worker an author.
code N-RW_KEEPS $SV/task_leases.py \
  '        handed_over_in_this_round.exists(),\n        held_in_this_round,\n' \
  '        handed_over_in_this_round.exists(),\n' \
  $T/test_round10_corrections.py::test_a_lease_gone_or_rewritten_leaves_its_holder_an_author \
  $T/test_close_sequences.py::test_any_sequence_keeps_every_worker_that_worked_an_author
# Work recorded for no principal makes every worker its author.
code N-RU_KEEPS $SV/task_leases.py \
  '        TaskMove.principal_identity_id == closer_identity,\n    )' \
  '        or_(TaskMove.principal_identity_id == closer_identity, TaskMove.principal_identity_id.is_(None)),\n    )' \
  $T/test_task_close_check.py::test_work_nobody_can_be_named_for_makes_no_worker_its_author
# A deleted predecessor holds its successor back. Round 3 of the task: this
# break leaves PROGRESS_KEEPS_READY true, since deleting a predecessor never
# turns a held edge into a holding one (it survives here on 68572e24 and
# after); it breaks the predicate NO_DEADLOCK states, so the next entry runs
# it against the tests that name NO_DEADLOCK and PROGRESS.
code N-PROGRESS_KEEPS_READY $SV/readiness.py \
  '            TaskDependency.successor_id == task_id,\n            pred.deleted_at.is_(None),\n' \
  '            TaskDependency.successor_id == task_id,\n' \
  $T/test_readiness.py::test_progress_of_a_predecessor_never_holds_a_ready_task_back
# shellcheck disable=SC2046 # one node id per line, each meant as its own pytest argument
code N-NO_DEADLOCK-DELETED $SV/readiness.py \
  '            TaskDependency.successor_id == task_id,\n            pred.deleted_at.is_(None),\n' \
  '            TaskDependency.successor_id == task_id,\n' \
  $(python3 "$H/named.py" NO_DEADLOCK | grep '::') \
  $(python3 "$H/named.py" PROGRESS | grep '::')
# A deadline one second past the TTL.
code N-TAKE_TTL $SV/task_leases.py \
  '    return now + dt.timedelta(seconds=ttl)\n' \
  '    return now + dt.timedelta(seconds=ttl + 1)\n' \
  $T/test_lease_theory.py::test_a_takes_deadline_is_its_ttl_from_the_recorded_start \
  $T/test_lease_theory.py::test_a_renewal_counts_its_ttl_from_the_renewal_and_keeps_the_start
# Two pulls at once may receive the same task.
code N-PULLS_DIFFER $SV/task_leases.py \
  '            .with_for_update(of=Task, skip_locked=True)' \
  '            .with_for_update(of=Task, skip_locked=False)' \
  $T/test_lease_theory.py::test_two_pulls_at_once_do_not_receive_the_same_task
# A change of workflow leaves the task in a state of the old workflow.
code N-FSTEP_KEEPS $SV/tasks.py \
  '    if await wf.state_in_workflow(session, workflow.id, state_id):\n        return False\n    old = await session.get' \
  '    if True:\n        return False\n    old = await session.get' \
  $T/test_task_workflow_realign.py::test_a_project_given_another_workflow_takes_its_tasks_along \
  $T/test_task_workflow_realign.py::test_a_task_moved_to_a_project_with_another_workflow_can_still_move \
  $T/test_task_workflow_realign.py::test_another_default_takes_along_the_tasks_of_projects_without_their_own
# The counterpart ignores the name: never the same station.
code N-REALIGN_IN $SV/workflow.py \
  '        if st.name == old.name and st.is_terminal == old.is_terminal and allowed(st):' \
  '        if False:' \
  $T/test_task_workflow_realign.py::test_the_same_station_and_finished_work_keep_their_meaning
# A model naming no worker closes with no further question (mutants.sh's
# N-NO_WORKER_NO_CLOSE broke the holder match instead, which another guard
# also refuses: it does not break this theorem).
code N-NO_WORKER_NO_CLOSE-2 $SV/task_leases.py \
  '    lease = await live_lease(session, task_id=task_id)\n    if (\n        worker_id is None' \
  '    if worker_id is None:\n        return None\n    lease = await live_lease(session, task_id=task_id)\n    if (\n        worker_id is None' \
  $T/test_task_close_check.py::test_a_model_carrying_a_persons_words_does_not_close_work \
  $T/test_task_close_check.py::test_closing_needs_the_task_held_by_the_worker_that_closes \
  $T/test_task_close_check.py::test_a_move_a_model_made_holding_nothing_makes_its_principal_an_author
rm -rf "$BAK"
