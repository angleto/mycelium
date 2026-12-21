#!/bin/sh
# Round 5 of the verification of task afe570cd. Each mutant is run without -n
# on the verification database (PORT, see ../verify-afe570cd-r2/t.sh), and
# every file is restored from a copy after its mutant.
#   mutants_r5.sh [GROUP ...]   groups: load fresh (default: both)
# load:  each fixed case of the round-5 delivery is cut from test_readiness.py
#        and the mutant it was added for is run again: if the named tests then
#        pass, the case is what kills it.
# fresh: four mutants of readiness.py no earlier round tried, against the
#        tests that name PROGRESS, NO_DEADLOCK, PROGRESS_KEEPS_READY and
#        REOPEN_HOLDS_BACK.
H=$(cd "$(dirname "$0")/../verify-afe570cd-r2" && pwd)
C=$(cd "$(dirname "$0")" && pwd)
W=$(cd "$H/../.." && pwd)
SV=core/src/mycelium_core/services
T=core/tests
cd "$W" || exit 2
BAK=$(mktemp -d)
GROUPS_WANTED=${*:-load fresh}
want() { for g in $GROUPS_WANTED; do [ "$g" = "$1" ] && return 0; done; return 1; }
named() { for n in "$@"; do python3 "$H/named.py" "$n" | grep '::'; done | sort -u; }
save() { cp "$2" "$BAK/$1"; }
restore() { cp "$BAK/$1" "$2"; }
mut() { python3 "$H/mut.py" "$@"; }
cut() { python3 "$C/cut.py" "$@"; }
R=$(named PROGRESS NO_DEADLOCK PROGRESS_KEEPS_READY)
RR=$(named PROGRESS NO_DEADLOCK PROGRESS_KEEPS_READY REOPEN_HOLDS_BACK)
TR=$T/test_readiness.py
RD=$SV/readiness.py
SS_TERM_OLD='            predecessor_state.is_initial.is_(True),\n            predecessor_state.is_terminal.is_(False),\n'
SS_TERM_NEW='            predecessor_state.is_initial.is_(True),\n'
FF_OLD='            dependency.type == DependencyType.FS,\n            predecessor_state.is_terminal.is_(False),'
FF_NEW='            dependency.type.in_((DependencyType.FS, DependencyType.FF)),\n            predecessor_state.is_terminal.is_(False),'
SF_NEW='            dependency.type.in_((DependencyType.FS, DependencyType.SF)),\n            predecessor_state.is_terminal.is_(False),'
SEEDS() {
  mut $TR '@pytest.mark.parametrize("seed", [1, 2, 3])\nasync def test_every_open' \
    '@pytest.mark.parametrize("seed", range(1, 11))\nasync def test_every_open' &&
    mut $TR '@pytest.mark.parametrize("seed", [1, 2, 3])\nasync def test_some_open' \
      '@pytest.mark.parametrize("seed", range(1, 11))\nasync def test_some_open'
}
CUT_GRAPH_BORN() { cut $TR '    born = (' '    # An FF pair and an SF pair'; }
CUT_PKR_BORN() { cut $TR '        project = await _born_finished(s, org, user)' \
  '        pred, succ = await _pair(s, org, user, DependencyType.FS)'; }
CUT_FF() { cut $TR '    await _pair(s, org, user, DependencyType.FF)' '    await _pair(s, org, user, DependencyType.SF)'; }
CUT_SF() { cut $TR '    await _pair(s, org, user, DependencyType.SF)' 'class _Rows:'; }

if want load; then
  save tr $TR
  save rd $RD
  echo "== control: all four fixed cases cut, code unmutated"
  CUT_GRAPH_BORN && CUT_PKR_BORN && CUT_FF && CUT_SF && sh "$H/t.sh" $TR
  restore tr $TR
  echo "== LB-SS-TERMINAL/graph: born cut from _graph, R3-SS-TERMINAL, named tests"
  # shellcheck disable=SC2086
  CUT_GRAPH_BORN && mut $RD "$SS_TERM_OLD" "$SS_TERM_NEW" && sh "$H/t.sh" $R
  restore tr $TR
  restore rd $RD
  echo "== LB-SS-TERMINAL/both: born cut from _graph and from PROGRESS_KEEPS_READY, R3-SS-TERMINAL"
  # shellcheck disable=SC2086
  CUT_GRAPH_BORN && CUT_PKR_BORN && mut $RD "$SS_TERM_OLD" "$SS_TERM_NEW" && sh "$H/t.sh" $R
  restore tr $TR
  restore rd $RD
  echo "== LB-FF: FF pair cut, R3-FF-HOLDS, graph tests seeds 1..10"
  SEEDS && CUT_FF && mut $RD "$FF_OLD" "$FF_NEW" && sh "$H/t.sh" $TR -k "every_open or some_open"
  restore tr $TR
  restore rd $RD
  echo "== LB-SF: SF pair cut, R4-SF-HOLDS, graph tests seeds 1..10"
  SEEDS && CUT_SF && mut $RD "$FF_OLD" "$SF_NEW" && sh "$H/t.sh" $TR -k "every_open or some_open"
  restore tr $TR
  restore rd $RD
fi

# shellcheck disable=SC2086
fresh() {
  id=$1
  shift
  echo "== $id"
  save rd $RD
  if "$@"; then sh "$H/t.sh" $RR; fi
  restore rd $RD
}
# F1: SS holds back while the predecessor has no actual_start OR is in its
# initial state (Ready.sym asks both, ~st p /\ iq p): a predecessor moved out
# of its initial state without tracked time holds back.
F1() {
  mut $RD '            predecessor.actual_start.is_(None),\n            predecessor_state.is_initial.is_(True),\n' \
    '            or_(predecessor.actual_start.is_(None), predecessor_state.is_initial.is_(True)),\n'
}
# F2: the FS and SS predicates swapped.
F2() {
  mut $RD 'dependency.type == DependencyType.FS,\n            predecessor_state.is_terminal.is_(False),\n        ),\n        and_(\n            dependency.type == DependencyType.SS,' \
    'dependency.type == DependencyType.SS,\n            predecessor_state.is_terminal.is_(False),\n        ),\n        and_(\n            dependency.type == DependencyType.FS,'
}
# F3: a deleted FS predecessor still holds back (~dl p dropped for FS only).
F3() {
  mut $RD '            pred.deleted_at.is_(None),\n' \
    '            or_(pred.deleted_at.is_(None), TaskDependency.type == DependencyType.FS),\n'
}
# F4: a predecessor carrying a project the successor does not carry holds
# nothing back (Ready.sym's rule has no project in it).
F4() {
  mut $RD 'from mycelium_core.models.workflow import WorkflowState\n' \
    'from mycelium_core.models.workflow import WorkflowState\nfrom mycelium_core.models.tag import Tag, TagKind\nfrom mycelium_core.models.task_tag import TaskTag\n_SuccTag = aliased(TaskTag)\n' &&
    mut $RD '            holds_back(TaskDependency, pred, pred_state),\n' \
      '            holds_back(TaskDependency, pred, pred_state),\n            ~exists(select(TaskTag.tag_id).join(Tag, Tag.id == TaskTag.tag_id).where(TaskTag.task_id == pred.id, Tag.kind == TagKind.project, TaskTag.tag_id.not_in(select(_SuccTag.tag_id).where(_SuccTag.task_id == task_id).correlate_except(_SuccTag)))),\n'
}
# F5: a predecessor whose state is in another workflow than the successor's
# holds nothing back.
F5() {
  mut $RD 'from mycelium_core.models.workflow import WorkflowState\n' \
    'from mycelium_core.models.workflow import WorkflowState\n_Succ = aliased(Task)\n_SuccState = aliased(WorkflowState)\n' &&
    mut $RD '            holds_back(TaskDependency, pred, pred_state),\n' \
      '            holds_back(TaskDependency, pred, pred_state),\n            pred_state.workflow_id == select(_SuccState.workflow_id).join(_Succ, _Succ.state_id == _SuccState.id).where(_Succ.id == task_id).correlate_except(_Succ, _SuccState).scalar_subquery(),\n'
}
if want fresh; then
  fresh F1-SS-OR F1
  fresh F2-SWAP-FS-SS F2
  fresh F3-FS-DELETED F3
  fresh F4-CROSS-PROJECT F4
  fresh F5-CROSS-WORKFLOW F5
fi
rm -rf "$BAK"
