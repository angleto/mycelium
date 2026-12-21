#!/bin/sh
# Round 2 of the verification of task afe570cd: one mutant per code rule a
# cited theorem models, each run against the tests that name the theorem
# (named.py), without -n. A mutant is restored from a copy before the next.
#   mutants.sh [ID ...]   run only the listed mutants (default: all)
# PORT and CONTAINER name the verification database (t.sh).
H=$(cd "$(dirname "$0")" && pwd)
W=$(cd "$H/../.." && pwd)
CONTAINER=${CONTAINER:-myc-verify-afer2}
SV=core/src/mycelium_core/services
cd "$W" || exit 2
BAK=$(mktemp -d)
want() { [ $# -eq 0 ] && return 0; for x in $ONLY; do [ "$x" = "$1" ] && return 0; done; return 1; }
ONLY="$*"
# code ID FILE OLD NEW TEST...: replace OLD by NEW in FILE, run the tests.
code() {
  id=$1 f=$2 old=$3 new=$4; shift 4
  [ -n "$ONLY" ] && ! want "$id" && return
  echo "== $id ($f)"
  cp "$f" "$BAK/f" || return
  if python3 "$H/mut.py" "$f" "$old" "$new"; then sh "$H/t.sh" "$@"; fi
  cp "$BAK/f" "$f"
}
# db ID SQL-OFF SQL-ON TEST...: run SQL-OFF, the tests, then SQL-ON.
db() {
  id=$1 off=$2 on=$3; shift 3
  [ -n "$ONLY" ] && ! want "$id" && return
  echo "== $id (database: $off)"
  docker exec "$CONTAINER" psql -U mycelium -d mycelium -q -c "$off"
  sh "$H/t.sh" "$@"
  docker exec "$CONTAINER" psql -U mycelium -d mycelium -q -c "$on"
}
T=core/tests
# The test functions that name a theorem at this revision (named.py), not a
# list frozen when the harness was written: a mention outside every test
# function (a module docstring) names no test and is left out. Round 3 of the
# task turned the three survivors' entries to this.
named() { python3 "$H/named.py" "$1" | grep '::'; }

# --- The four mutants that survived round 1 (comment of 2026-12-08 on afe570cd).
code R1-EX $SV/person_decisions.py \
  '    if listed is None:\n        raise refuse("decision_not_about_the_task")\n    decided_in, now_in = listed' \
  '    if listed is None:\n        return dec\n    decided_in, now_in = listed' \
  $T/test_decision_sequences.py \
  $T/test_round9_corrections.py::test_a_decision_of_an_earlier_round_closes_nothing
code R1-STATION $SV/task_leases.py \
  '    if not at_station:\n        raise' '    if False:\n        raise' \
  $T/test_task_close_check.py::test_a_checker_closes_nothing_from_a_state_that_is_no_longer_a_station \
  $T/test_task_close_check.py::test_a_person_as_verifier_keeps_the_close_for_the_person \
  $T/test_task_close_check.py::test_a_worker_pulling_its_work_into_checking_is_its_own_handover \
  $T/test_task_close_check.py::test_the_author_cannot_take_its_work_back_and_close_it \
  $T/test_task_close_check.py::test_the_task_records_who_handed_it_over_even_without_a_lease_row \
  $T/test_task_close_check.py::test_work_without_a_worker_binds_its_principal
code R1-PERSONVERIFIER $SV/task_leases.py \
  '    if verifier_kind == IdentityKind.user:\n        raise' '    if False:\n        raise' \
  $T/test_task_close_check.py::test_a_checker_closes_nothing_from_a_state_that_is_no_longer_a_station \
  $T/test_task_close_check.py::test_a_person_as_verifier_keeps_the_close_for_the_person \
  $T/test_task_close_check.py::test_a_worker_pulling_its_work_into_checking_is_its_own_handover \
  $T/test_task_close_check.py::test_the_author_cannot_take_its_work_back_and_close_it \
  $T/test_task_close_check.py::test_the_task_records_who_handed_it_over_even_without_a_lease_row \
  $T/test_task_close_check.py::test_work_without_a_worker_binds_its_principal
code R1-AUTHOR $SV/task_leases.py \
  '    if is_author:\n        raise' '    if False:\n        raise' \
  $T/test_task_close_check.py::test_a_checker_closes_nothing_from_a_state_that_is_no_longer_a_station \
  $T/test_task_close_check.py::test_a_person_as_verifier_keeps_the_close_for_the_person \
  $T/test_task_close_check.py::test_a_worker_pulling_its_work_into_checking_is_its_own_handover \
  $T/test_task_close_check.py::test_the_author_cannot_take_its_work_back_and_close_it \
  $T/test_task_close_check.py::test_the_task_records_who_handed_it_over_even_without_a_lease_row \
  $T/test_task_close_check.py::test_work_without_a_worker_binds_its_principal
code R1-RENEW $SV/task_leases.py \
  '    if lease is None or not holder.holds(lease):\n        raise ConflictError(MessageCode.LEASE_NOT_HELD)\n    if fence is not None' \
  '    if lease is None:\n        raise ConflictError(MessageCode.LEASE_NOT_HELD)\n    if fence is not None' \
  $T/test_task_possession.py::test_a_second_worker_cannot_renew_what_another_holds \
  $T/test_task_possession.py::test_a_second_worker_cannot_take_what_is_already_held \
  $T/test_task_possession.py::test_an_agent_credential_cannot_move_a_task_another_worker_holds \
  $T/test_verify_round4_attacks.py::test_work_a_model_did_under_a_persons_lease_makes_it_an_author

# --- The round-1 harness, mutants2.sh M4-M7 (M8 only printed a listing).
db H-M4-WAITING_STOPS_AGENTS \
  'alter table task_tags disable trigger trg_task_tags_waiting_guard' \
  'alter table task_tags enable trigger trg_task_tags_waiting_guard' \
  $T/test_escalation.py::test_the_database_refuses_a_model_what_a_waiting_task_forbids
code H-M5-HOME_KEEPS $SV/tasks.py \
  '    leaves_station = old.checks_work and not target.checks_work' \
  '    leaves_station = not target.checks_work' \
  $T/test_escalation_sequences.py::test_a_rehome_out_of_no_station_keeps_the_count_and_takes_the_new_threshold
code H-M6-SETSTATE_KEEPS $SV/tasks.py \
  '    if not await wf.state_in_workflow(session, workflow.id, state_id):\n        raise DomainError(MessageCode.TRANSITION_NOT_ALLOWED)\n    old_state_id = task.state_id\n    if old_state_id != state_id:\n        await wf.assert_transition' \
  '    old_state_id = task.state_id\n    if False:\n        await wf.assert_transition' \
  $T/test_task_workflow_realign.py::test_set_state_refuses_a_state_of_another_workflow
code H-M7-DEL_KEEPS $SV/dependencies.py \
  '    await session.delete(dep)\n    await session.flush()\n' \
  '    await session.delete(dep)\n    await session.flush()\n    session.add(TaskDependency(org_id=org_id, predecessor_id=dep.successor_id, successor_id=dep.predecessor_id, type=dep.type))\n    await session.flush()\n' \
  $T/test_dependency_sequences.py::test_removing_a_dependency_keeps_the_graph_acyclic_and_frees_its_walk

# --- New in round 2: other cited theorems, one rule each.
# shellcheck disable=SC2046 # one node id per line, each meant as its own pytest argument
code N-NO_DEADLOCK $SV/readiness.py \
  '            dependency.type == DependencyType.FS,\n            predecessor_state.is_terminal.is_(False),' \
  '            dependency.type == DependencyType.FS,' \
  $(named NO_DEADLOCK)
# shellcheck disable=SC2046 # one node id per line, each meant as its own pytest argument
code N-PROGRESS $SV/readiness.py \
  '            dependency.type == DependencyType.FS,\n            predecessor_state.is_terminal.is_(False),' \
  '            dependency.type == DependencyType.FS,' \
  $(named PROGRESS)
# Control: the same readiness break, against tests that do not name PROGRESS
# or NO_DEADLOCK, to show the break is observable at all.
code C-PROGRESS-UNNAMED $SV/readiness.py \
  '            dependency.type == DependencyType.FS,\n            predecessor_state.is_terminal.is_(False),' \
  '            dependency.type == DependencyType.FS,' \
  $T/test_readiness.py::test_finish_to_start_waits_for_a_terminal_predecessor \
  $T/test_readiness.py::test_a_reopened_or_restored_predecessor_holds_its_successor_back_again
# shellcheck disable=SC2046 # one node id per line, each meant as its own pytest argument
code N-AGENT_LOOP_BOUNDED $SV/escalations.py \
  '    elif failures >= threshold:' '    elif failures > threshold:' \
  $(named AGENT_LOOP_BOUNDED)
# Control: the same threshold break, against the sequence test of ESC_RUN_KEEPS,
# which does not name AGENT_LOOP_BOUNDED.
code C-AGENT_LOOP-UNNAMED $SV/escalations.py \
  '    elif failures >= threshold:' '    elif failures > threshold:' \
  $T/test_escalation_sequences.py::test_any_sequence_keeps_a_task_that_does_not_wait_below_the_highest_threshold
code N-BACK_KEEPS $SV/escalations.py \
  '    elif failures >= threshold:' '    elif failures > threshold:' \
  $T/test_escalation.py::test_the_send_back_that_reaches_the_threshold_returns_the_task
code N-SPEND_KEEPS $SV/escalations.py \
  '    if task.budget_tokens is not None and spend.tokens >= task.budget_tokens:' \
  '    if task.budget_tokens is not None and spend.tokens > task.budget_tokens:' \
  $T/test_escalation.py::test_a_task_whose_budget_is_spent_returns_to_a_person
code N-REVOKED_CLOSES_NOTHING $SV/person_decisions.py \
  '    if dec.revoked_at is not None:\n        raise refuse("decision_revoked")' \
  '    if False:\n        raise refuse("decision_revoked")' \
  $T/test_decision_sequences.py::test_any_sequence_keeps_every_decision_within_its_round \
  $T/test_round9_corrections.py::test_a_revoked_decision_closes_nothing
code N-REOPEN_RETIRES_THE_DECISIONS $SV/person_decisions.py \
  '    if decided_in != now_in:' '    if False:' \
  $T/test_decision_sequences.py::test_any_sequence_keeps_every_decision_within_its_round \
  $T/test_round9_corrections.py::test_a_decision_of_an_earlier_round_closes_nothing \
  $T/test_verify_round9_attacks.py::test_a_person_who_reopens_a_task_is_not_overruled_by_their_old_decision
code N-NO_WORKER_NO_CLOSE $SV/task_leases.py \
  '        or not lease.is_live(await _now(session))\n        or lease.holder_worker_id != worker_id\n    ):' \
  '        or not lease.is_live(await _now(session))\n    ):' \
  $T/test_task_close_check.py::test_a_model_carrying_a_persons_words_does_not_close_work \
  $T/test_task_close_check.py::test_closing_needs_the_task_held_by_the_worker_that_closes
code N-REALIGN_NEVER_CLOSES $SV/workflow.py \
  '        return old.closes_work or not st.closes_work' '        return True' \
  $T/test_task_close_check.py::test_a_change_of_workflow_never_puts_a_task_into_a_state_that_closes_work \
  $T/test_close_sequences.py::test_a_run_nobody_can_name_never_realigns_a_task_into_a_state_that_closes_work
code N-RES_LEAVES_THE_OTHERS $SV/escalations.py \
  '    esc = found[0]\n    return await _close(' \
  '    esc = found[0]\n    for other in await open_all(session, task_id=task_id):\n        if other.id != esc.id:\n            await _close(session, org_id=org_id, actor_id=actor_id, esc=other, resolution=text, caller=caller)\n    return await _close(' \
  $T/test_task_close_check.py::test_each_reason_waits_on_its_own
code N-ADD_KEEPS $SV/dependencies.py \
  '    if _reachable(adj, successor_id, predecessor_id):\n        raise DomainError(MessageCode.DEPENDENCY_CYCLE)' \
  '    if False:\n        raise DomainError(MessageCode.DEPENDENCY_CYCLE)' \
  $T/test_dependency_sequences.py::test_any_sequence_of_additions_and_removals_stays_acyclic
code N-STALE_FENCE_REFUSED $SV/task_leases.py \
  '    if fence is not None and int(fence) != int(lease.fence):' '    if False:' \
  $T/test_lease_theory.py::test_a_renewal_with_an_earlier_possessions_fence_is_refused
code N-TAKE_WITHIN_BUDGET $SV/task_leases.py \
  '                expires_at = min(expires_at, now + dt.timedelta(seconds=left))' \
  '                pass' \
  $T/test_lease_theory.py::test_a_models_take_records_a_deadline_within_the_budget \
  $T/test_escalation.py::test_a_take_is_granted_no_more_than_the_budget_leaves
db N-HIDDEN_ONLY_BY_A_PERSON \
  'alter table tasks disable trigger trg_tasks_waiting_guard' \
  'alter table tasks enable trigger trg_tasks_waiting_guard' \
  $T/test_verify_round9_attacks.py::test_a_model_does_not_take_a_round_only_a_person_closes_out_of_sight \
  $T/test_round8_corrections.py::test_a_model_does_not_purge_a_round_only_a_person_closes \
  $T/test_round8_corrections.py::test_a_round_out_of_the_station_is_still_no_model_s_to_archive \
  $T/test_verify_round8_attacks.py::test_a_model_does_not_hide_a_round_only_a_person_closes
rm -rf "$BAK"
