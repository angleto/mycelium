"""Third verification of task afe570cd: the agents' step MHOME true of
Escalate.sym, which no test naming AGENT_LOOP_BOUNDED, HOME_KEEPS or
ESC_STEP_KEEPS exercises.

``MSTEP n (MHOME x t)`` with ``x`` (the task leaves a checking station
unclosed, README row "an agent moving the task to another project ... out of
a checking station unclosed, a send-back counted against the threshold it
leaves") counts one send-back (``BK (MHOME T t) = 1``) and compares it with
``TH a``, the threshold of the workflow the task leaves. In the code that is
``tasks.realign_state`` recording a check with cause ``realigned`` and
calling ``escalations.after_check`` with ``workflow_id`` of the workflow
left. Two mutants of ``escalations.py`` survive every test that names those
theorems (theory/verify-afe570cd-r3/mutants_r3.sh):

- R3-ESC-REALIGNED: ``failures_since_last`` skips cause ``realigned``;
- R3-ESC-WF: ``after_check`` ignores ``workflow_id`` and reads the threshold
  of the workflow the task arrives in.

Each case below is green on the code and red under one of them.
"""

from __future__ import annotations

from test_escalation import _open, _state  # type: ignore[import-not-found]
from test_escalation_sequences import _rehome, _to  # type: ignore[import-not-found]
from test_verification_record import (  # type: ignore[import-not-found]  # noqa: F401
    AGENT,
    _embedder,
    _org,
)
from test_verify_round9_attacks import _project_on  # type: ignore[import-not-found]


async def test_an_agent_taking_work_out_of_a_station_by_a_rehome_is_counted(
    _embedder: None,  # noqa: F811
) -> None:
    o = await _org()
    high = await _project_on(o, 4, stations=True)
    plain = await _project_on(o, 4, stations=False)
    task_id = await o.task()
    await _rehome(o, task_id, high)
    await _to(o, task_id, "working")
    await _to(o, task_id, "checking")
    await _to(o, task_id, "working")
    await _to(o, task_id, "checking")
    assert (await _state(o, task_id)).failures == 1
    await _rehome(o, task_id, plain, AGENT)
    after = await _state(o, task_id)
    assert (after.failures, await _open(o, task_id)) == (2, None)


async def test_a_rehome_out_of_a_station_is_measured_against_the_threshold_it_leaves(
    _embedder: None,  # noqa: F811
) -> None:
    o = await _org()
    low = await _project_on(o, 2, stations=True)
    plain = await _project_on(o, 4, stations=False)
    task_id = await o.task()
    await _rehome(o, task_id, low)
    await _to(o, task_id, "working")
    await _to(o, task_id, "checking")
    await _to(o, task_id, "working")
    await _to(o, task_id, "checking")
    assert (await _state(o, task_id)).failures == 1
    # TH a = 2 <= SUC (CT a) = 2: the task returns to a person, whatever the
    # threshold of the workflow it arrives in.
    await _rehome(o, task_id, plain, AGENT)
    assert await _open(o, task_id) is not None
