#!/bin/sh
# Mutants for pairs 4-8; each restored from a backup copy.
W=/home/angelo/data/WORK/mycelium/.claude/worktrees/agent-af7f8ec109da38a4e
S=/tmp/claude-1000/s/855234271768/scratchpad/afe
cd $W
M="python3 $S/mut.py"
T="sh $S/t.sh"
P="docker exec myc-verify-afe psql -U mycelium -d mycelium -q -c"

echo "== M4 WAITING_STOPS_AGENTS: only trg_task_tags_waiting_guard disabled"
$P "alter table task_tags disable trigger trg_task_tags_waiting_guard"
$T core/tests/test_escalation.py::test_the_database_refuses_a_model_what_a_waiting_task_forbids
$P "alter table task_tags enable trigger trg_task_tags_waiting_guard"

echo "== M5 HOME_KEEPS: a change of workflow into a non-station counted as a send-back"
F=core/src/mycelium_core/services/tasks.py; cp $F $S/tasks.bak
$M $F '    leaves_station = old.checks_work and not target.checks_work' '    leaves_station = not target.checks_work'
$T core/tests/test_escalation_sequences.py::test_a_rehome_out_of_no_station_keeps_the_count_and_takes_the_new_threshold
cp $S/tasks.bak $F

echo "== M6 SETSTATE_KEEPS: both guards of set_state removed"
$M $F '    if not await wf.state_in_workflow(session, workflow.id, state_id):\n        raise DomainError(MessageCode.TRANSITION_NOT_ALLOWED)\n    old_state_id = task.state_id\n    if old_state_id != state_id:\n        await wf.assert_transition' '    old_state_id = task.state_id\n    if False:\n        await wf.assert_transition'
$T core/tests/test_task_workflow_realign.py::test_set_state_refuses_a_state_of_another_workflow
cp $S/tasks.bak $F

echo "== M7 DEL_KEEPS: a removal that adds the reversed edge (H not within E)"
F=core/src/mycelium_core/services/dependencies.py; cp $F $S/deps.bak
$M $F '    await session.delete(dep)\n    await session.flush()\n' '    await session.delete(dep)\n    await session.flush()\n    session.add(TaskDependency(org_id=org_id, predecessor_id=dep.successor_id, successor_id=dep.predecessor_id, type=dep.type))\n    await session.flush()\n'
$T core/tests/test_dependency_sequences.py::test_removing_a_dependency_keeps_the_graph_acyclic_and_frees_its_walk
cp $S/deps.bak $F

echo "== M8 RU_KEEPS: round_author makes every worker an author of work recorded for nobody"
grep -n "def round_author" -A40 core/src/mycelium_core/services/task_leases.py | head -60 > $S/round_author.txt
echo "(see round_author.txt)"
