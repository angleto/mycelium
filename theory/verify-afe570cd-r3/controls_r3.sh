#!/bin/sh
# Round 3 of the verification of task afe570cd: the three surviving mutants of
# mutants_r3.sh against (a) the tests the README row of the operation names
# and those that name ESC_STEP_KEEPS, (b) existing tests that name no theorem
# of the row, and (c) the attack tests *_attacks_r3.py. A survivor of (a)
# killed by (b) or (c) is a rule the code has and the named tests miss.
H=$(cd "$(dirname "$0")/../verify-afe570cd-r2" && pwd)
W=$(cd "$H/../.." && pwd)
SV=core/src/mycelium_core/services
T=core/tests
cd "$W" || exit 2
BAK=$(mktemp -d)
code() {
  id=$1 f=$2 old=$3 new=$4; shift 4
  echo "== $id ($f)"
  cp "$f" "$BAK/f" || return
  if python3 "$H/mut.py" "$f" "$old" "$new"; then sh "$H/t.sh" "$@"; fi
  cp "$BAK/f" "$f"
}
ROW="$T/test_escalation_sequences.py::test_a_rehome_out_of_no_station_keeps_the_count_and_takes_the_new_threshold $T/test_escalation.py::test_no_model_deletes_archives_or_rehomes_a_waiting_task $(python3 "$H/named.py" ESC_STEP_KEEPS | grep '::' | sed "s|^core/tests|$T|" | tr '\n' ' ')"
for set in row unnamed attack; do
  case $set in
    row) tests=$ROW ;;
    unnamed) tests="$T/test_verify_round9_attacks.py::test_a_loop_through_projects_of_different_thresholds_reaches_the_person $T/test_round8_corrections.py::test_leaving_a_station_by_a_change_of_workflow_is_a_send_back" ;;
    attack) tests=$T/test_escalation_attacks_r3.py ;;
  esac
  # shellcheck disable=SC2086
  code "R3-ESC-REALIGNED/$set" $SV/escalations.py \
    '                    Verification.outcome == VerificationOutcome.todo.value,\n' \
    '                    Verification.outcome == VerificationOutcome.todo.value,\n                    Verification.cause.is_distinct_from("realigned"),\n' $tests
  # shellcheck disable=SC2086
  code "R3-ESC-WF/$set" $SV/escalations.py \
    '        if workflow_id is not None\n' '        if False\n' $tests
done
for set in unnamed attack; do
  case $set in
    unnamed) tests=$T/test_readiness.py::test_start_to_start_waits_for_a_started_predecessor ;;
    attack) tests=$T/test_readiness_attacks_r3.py ;;
  esac
  # shellcheck disable=SC2086
  code "R3-SS-START/$set" $SV/readiness.py \
    '            predecessor.actual_start.is_(None),\n' '' $tests
done
echo "== unmutated: the attack tests"
sh "$H/t.sh" $T/test_escalation_attacks_r3.py $T/test_readiness_attacks_r3.py
rm -rf "$BAK"
