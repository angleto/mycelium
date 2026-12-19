"""The reset shadow (docs/adr/0081): the rule, the recorder in the hook, and
the summary. Offline: no server, no Claude Code."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from mycelium_cli import reset_shadow, session_hook
from mycelium_cli import session_sync as sync
from mycelium_cli.main import app
from mycelium_cli.reset_rule import (
    PARAMETERS,
    Action,
    Basis,
    Observation,
    Parameters,
    Quality,
    recommend,
)

runner = CliRunner()
OPUS = "claude-opus-5-5"


@pytest.fixture(autouse=True)
def _state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("MYCELIUM_STATE_DIR", str(tmp_path / "state"))
    # The attention report is not under test here and must not reach a server.
    monkeypatch.setattr(sync, "logged_in", lambda: False)
    return tmp_path / "state"


# ---------------------------------------------------------------------------
# The rule
# ---------------------------------------------------------------------------


def _obs(context: int, model: str | None = OPUS, failed: bool = False) -> Observation:
    return Observation(model=model, context=context, failed_since_last_prompt=failed)


def test_a_short_context_continues_and_a_long_one_compacts() -> None:
    short = recommend(_obs(60_000))
    long = recommend(_obs(300_000))
    assert short is not None and long is not None
    assert short.action is Action.CONTINUE and short.margin_usd == 0.0
    assert short.compact_margin_usd < 0
    assert long.action is Action.COMPACT and long.margin_usd > 0


def test_the_margin_is_the_cost_difference_computed_by_hand() -> None:
    # Opus 5.5: cache read 0.20, output 20, cache write 8 USD per million.
    # Continue: 124 * 300k * 0.20e-6 = 7.44.
    # Compact: 300k * 0.20e-6 + 17,720 * 20e-6 + 68,420 * 8e-6
    #   + 124 * 68,420 * 0.20e-6 = 0.06 + 0.3544 + 0.54736 + 1.696816 = 2.658576.
    rec = recommend(_obs(300_000))
    assert rec is not None
    assert rec.compact_margin_usd == pytest.approx(7.44 - 2.658576, abs=1e-4)


def test_the_break_even_sits_between_100k_and_110k_on_opus() -> None:
    # Where compacting starts to pay with the table of 2026-11-27; a change
    # of parameters that moves it shows here, with the version beside it.
    assert PARAMETERS.version == "2026-11-27.1"
    below = recommend(_obs(100_000))
    above = recommend(_obs(110_000))
    assert below is not None and above is not None
    assert below.action is Action.CONTINUE
    assert above.action is Action.COMPACT


def test_a_restart_and_a_delegation_are_never_recommended() -> None:
    actions = {r.action for c in range(0, 1_000_001, 10_000) if (r := recommend(_obs(c)))}
    assert actions <= {Action.CONTINUE, Action.COMPACT}


def test_the_basis_says_whether_quality_was_measured() -> None:
    opus = recommend(_obs(300_000))
    sonnet = recommend(_obs(300_000, model="claude-sonnet-5-5"))
    assert opus is not None and sonnet is not None
    assert opus.basis is Basis.COST_QUALITY_NULL
    assert sonnet.basis is Basis.COST_QUALITY_UNMEASURED


def test_a_model_without_a_price_gets_no_recommendation() -> None:
    assert recommend(_obs(300_000, model="some-other-model")) is None
    assert recommend(_obs(300_000, model=None)) is None


def test_measured_quality_terms_are_refused_rather_than_ignored() -> None:
    p = Parameters(
        version="t",
        fresh_context=PARAMETERS.fresh_context,
        compacted_context=PARAMETERS.compacted_context,
        summary_output=PARAMETERS.summary_output,
        remaining_calls=PARAMETERS.remaining_calls,
        prices=PARAMETERS.prices,
        quality={
            OPUS: Quality(null=False, anchoring_fail_upper=0.5, dilution_fail_upper=0.5, source="t")
        },
    )
    with pytest.raises(ValueError, match="no weighing"):
        recommend(_obs(300_000), p)


def test_a_failure_is_carried_into_the_recommendation() -> None:
    rec = recommend(_obs(60_000, failed=True))
    assert rec is not None and rec.after_failure


# ---------------------------------------------------------------------------
# The recorder
# ---------------------------------------------------------------------------


def _assistant(mid: str, context: int, model: str = OPUS, sidechain: bool = False) -> str:
    return json.dumps(
        {
            "type": "assistant",
            "isSidechain": sidechain,
            "message": {
                "id": mid,
                "model": model,
                "usage": {
                    "input_tokens": 2,
                    "cache_creation_input_tokens": 1000,
                    "cache_read_input_tokens": context - 1002,
                },
            },
        }
    )


def _hook(payload: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.setattr("sys.stdout", io.StringIO())
    return session_hook.main([])


def _records() -> list[dict[str, Any]]:
    return [json.loads(line) for line in reset_shadow.read_log()]


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)  # noqa: S603, S607  # a literal git argv against a temporary repository


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    _git(root, "init", "-q")
    _git(
        root,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "one",
    )
    return root


def _turn_on(root: Path) -> None:
    reset_shadow.allow(str(root))
    reset_shadow.set_enabled(True)


def _prompt(
    root: Path, transcript: Path, monkeypatch: pytest.MonkeyPatch, ref: str = "s-1"
) -> None:
    assert (
        _hook(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": ref,
                "cwd": str(root),
                "transcript_path": str(transcript),
            },
            monkeypatch,
        )
        == 0
    )


def test_nothing_is_recorded_for_a_project_not_allowed(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(_assistant("m1", 300_000) + "\n")
    _prompt(project, transcript, monkeypatch)
    assert not reset_shadow.log_path().exists()
    reset_shadow.allow(str(tmp_path / "elsewhere"))
    reset_shadow.set_enabled(True)
    _prompt(project, transcript, monkeypatch)
    assert not reset_shadow.log_path().exists()


def test_an_allowed_project_records_numbers_and_no_text(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _turn_on(project)
    transcript = tmp_path / "t.jsonl"
    secret = "the prompt text must never reach the log"
    transcript.write_text(
        json.dumps({"type": "user", "message": {"content": secret}})
        + "\n"
        + _assistant("m1", 120_000)
        + "\n"
        + _assistant("m1", 120_000)
        + "\n"  # a second content block of the same call
        + _assistant("m2", 300_000)
        + "\n"
        + _assistant("sub", 900_000, sidechain=True)
        + "\n"
    )
    (project / "sub").mkdir()
    _prompt(project / "sub", transcript, monkeypatch)  # a subdirectory of the allowed root
    (rec,) = _records()
    assert rec["event"] == "prompt"
    assert rec["calls"] == 2 and rec["context"] == 300_000 and rec["model"] == OPUS
    assert rec["recommended"] == "compact" and rec["basis"] == "cost_quality_null"
    assert rec["project"] == "proj"
    raw = reset_shadow.log_path().read_text()
    assert secret not in raw and str(project) not in raw


def test_the_transcript_is_read_from_where_the_last_prompt_left_it(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _turn_on(project)
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(_assistant("m1", 60_000) + "\n" + '{"type": "assistant", "mess')
    _prompt(project, transcript, monkeypatch)
    with transcript.open("a") as f:
        f.write('age": {}}\n' + _assistant("m2", 70_000) + "\n")
    _prompt(project, transcript, monkeypatch)
    _prompt(project, transcript, monkeypatch)  # nothing written since: nothing counted again
    first, second, third = _records()
    assert (first["calls"], first["context"]) == (1, 60_000)
    assert (second["calls"], second["context"], second["prompts"]) == (2, 70_000, 2)
    assert (third["calls"], third["context"], third["prompts"]) == (2, 70_000, 3)


def test_lines_before_the_offset_are_not_read_again(tmp_path: Path) -> None:
    # The counts alone cannot show a reread: a reader that starts from zero
    # every time finds the transcript "shorter than the offset" on the next
    # prompt, resets and counts the same total. What it costs is the reread,
    # so the test plants a call before the offset that must not be counted.
    transcript = tmp_path / "t.jsonl"
    before = _assistant("old", 500_000) + "\n"
    transcript.write_text(before + _assistant("new", 70_000) + "\n")
    progress = reset_shadow.Progress(offset=len(before.encode()))
    reset_shadow.read_transcript(str(transcript), progress)
    assert (progress.calls, progress.context) == (1, 70_000)
    assert progress.offset == transcript.stat().st_size


def test_a_commit_between_prompts_is_seen_as_head_moved(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _turn_on(project)
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(_assistant("m1", 60_000) + "\n")
    _prompt(project, transcript, monkeypatch)
    _prompt(project, transcript, monkeypatch)
    _git(
        project,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "two",
    )
    _prompt(project, transcript, monkeypatch)
    assert [r["head_moved"] for r in _records()] == [False, False, True]


def test_a_failure_marks_the_next_prompt_only(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _turn_on(project)
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(_assistant("m1", 60_000) + "\n")
    _hook(
        {"hook_event_name": "PostToolUseFailure", "session_id": "s-1", "cwd": str(project)},
        monkeypatch,
    )
    _prompt(project, transcript, monkeypatch)
    _prompt(project, transcript, monkeypatch)
    assert [r["after_failure"] for r in _records()] == [True, False]


def test_a_clear_through_the_hook_is_paired_as_a_clean_restart(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _turn_on(project)
    monkeypatch.setattr(sync, "logged_in", lambda: False)
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(_assistant("m1", 60_000) + "\n")
    _prompt(project, transcript, monkeypatch)
    _hook(
        {
            "hook_event_name": "SessionEnd",
            "session_id": "s-1",
            "cwd": str(project),
            "reason": "clear",
        },
        monkeypatch,
    )
    s = reset_shadow.summary(reset_shadow.read_log())
    assert [p["done"] for p in s["pairs"]] == ["restart_clean"]


def test_a_fault_in_the_shadow_does_not_stop_the_attention_report(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _turn_on(project)
    sent: list[str] = []

    def broken(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("shadow broken")

    monkeypatch.setattr(reset_shadow, "observe", broken)
    monkeypatch.setattr(sync, "logged_in", lambda: True)
    monkeypatch.setattr(sync, "report", lambda _r, _c, attention, _b, **_k: sent.append(attention))
    code = _hook(
        {"hook_event_name": "UserPromptSubmit", "session_id": "s-1", "cwd": str(project)},
        monkeypatch,
    )
    assert code == 0
    assert sent == ["working"]


def test_the_shadow_imports_neither_the_http_client_nor_typer(
    project: Path, tmp_path: Path
) -> None:
    # The fast path of docs/adr/0078 is the hook's business; what the shadow
    # must not do is add to it. So the shadow is run on its own, in a fresh
    # interpreter, and what it loaded is read afterwards. (The hook's first
    # `working` report imports the client by design, so running the whole
    # hook here would measure that, not the shadow.)
    state = tmp_path / "state2"
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(_assistant("m1", 60_000) + "\n")
    script = (
        "import json, sys\n"
        "from mycelium_cli import reset_shadow\n"
        f"reset_shadow.allow({str(project)!r})\n"
        "reset_shadow.set_enabled(True)\n"
        "reset_shadow.observe('UserPromptSubmit', {'session_id': 's', "
        f"'cwd': {str(project)!r}, 'transcript_path': {str(transcript)!r}}})\n"
        "print(json.dumps(['httpx' in sys.modules, 'typer' in sys.modules, "
        "reset_shadow.log_path().exists()]))\n"
    )
    r = subprocess.run(  # noqa: S603  # this interpreter, running a script the test wrote
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env={"MYCELIUM_STATE_DIR": str(state), "PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
        check=True,
    )
    httpx_loaded, typer_loaded, recorded = json.loads(r.stdout.strip().splitlines()[-1])
    assert recorded
    assert not typer_loaded
    assert not httpx_loaded


# ---------------------------------------------------------------------------
# The switches
# ---------------------------------------------------------------------------


def _one_prompt(project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> int:
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(_assistant("m1", 300_000) + "\n")
    _prompt(project, transcript, monkeypatch)
    return len(_records()) if reset_shadow.log_path().exists() else 0


def test_allowing_a_project_does_not_start_recording(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reset_shadow.allow(str(project))
    assert reset_shadow.settings().enabled is False
    assert _one_prompt(project, tmp_path, monkeypatch) == 0


def test_off_stops_everywhere_and_keeps_the_projects(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _turn_on(project)
    assert _one_prompt(project, tmp_path, monkeypatch) == 1
    reset_shadow.set_enabled(False)
    assert _one_prompt(project, tmp_path, monkeypatch) == 1
    assert reset_shadow.allowed_roots() == [str(project.resolve())]
    reset_shadow.set_enabled(True)
    assert _one_prompt(project, tmp_path, monkeypatch) == 2


def test_the_environment_turns_one_session_off(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _turn_on(project)
    monkeypatch.setenv(reset_shadow.ENV_SWITCH, "off")
    assert _one_prompt(project, tmp_path, monkeypatch) == 0
    monkeypatch.setenv(reset_shadow.ENV_SWITCH, "on")
    assert _one_prompt(project, tmp_path, monkeypatch) == 1


def test_a_mistyped_session_switch_records_nothing_and_says_why(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _turn_on(project)
    monkeypatch.setenv(reset_shadow.ENV_SWITCH, "of")
    assert _one_prompt(project, tmp_path, monkeypatch) == 0
    from mycelium_cli import agent_host

    assert "MYCELIUM_RESET_SHADOW='of'" in agent_host.log_path().read_text()


def test_the_cli_turns_it_on_and_off_and_reports_the_switches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "p"
    root.mkdir()
    runner.invoke(app, ["session", "reset-shadow", "allow", str(root)])
    status = json.loads(runner.invoke(app, ["--json", "session", "reset-shadow", "status"]).stdout)
    assert status["enabled"] is False and status["roots"] == [str(root.resolve())]
    assert runner.invoke(app, ["session", "reset-shadow", "on"]).exit_code == 0
    assert reset_shadow.settings().enabled is True
    assert runner.invoke(app, ["session", "reset-shadow", "off"]).exit_code == 0
    assert reset_shadow.settings() == reset_shadow.Settings(False, (str(root.resolve()),))
    monkeypatch.setenv(reset_shadow.ENV_SWITCH, "off")
    status = json.loads(runner.invoke(app, ["--json", "session", "reset-shadow", "status"]).stdout)
    assert status["session_switch"] == "off"


# ---------------------------------------------------------------------------
# The summary
# ---------------------------------------------------------------------------


def _line(**kw: Any) -> str:
    return json.dumps({"session": "s", **kw})


def test_the_summary_pairs_each_prompt_with_what_followed() -> None:
    lines = [
        _line(event="prompt", model="m", basis="cost_quality_null", recommended="compact"),
        _line(event="delegated"),
        _line(event="compact", trigger="manual"),
        _line(event="prompt", model="m", basis="cost_quality_null", recommended="compact"),
        _line(event="delegated"),
        _line(event="prompt", model="m", basis="cost_quality_null", recommended="continue"),
        _line(event="prompt", model="m", basis="cost_quality_null", recommended="continue"),
    ]
    s = reset_shadow.summary(lines)
    pairs = {(p["recommended"], p["done"]): p["count"] for p in s["pairs"]}
    assert pairs == {
        ("compact", "compact_manual"): 1,
        ("compact", "delegate"): 1,
        ("continue", "continue"): 1,
    }
    assert s["prompts"] == 4 and s["pending"] == 1


def test_the_last_prompt_of_an_ended_session_is_not_pending() -> None:
    lines = [
        _line(event="prompt", model="m", basis="b", recommended="continue"),
        _line(event="session_end"),
    ]
    s = reset_shadow.summary(lines)
    assert s["pending"] == 0
    assert s["pairs"] == [{"basis": "b", "recommended": "continue", "done": "ended", "count": 1}]


def test_a_clear_is_a_clean_restart_of_the_session_it_ends() -> None:
    # Claude Code 2.1.332, observed: /clear ends the session with reason
    # "clear" and starts the next under a new id with source "clear".
    lines = [
        _line(event="prompt", model="m", basis="b", recommended="continue"),
        _line(event="session_end", reason="clear"),
        json.dumps({"session": "t", "event": "session_start", "source": "clear"}),
    ]
    s = reset_shadow.summary(lines)
    assert s["pairs"] == [
        {"basis": "b", "recommended": "continue", "done": "restart_clean", "count": 1}
    ]


def test_a_prompt_before_any_model_call_is_unobserved_not_paired() -> None:
    lines = [
        _line(event="prompt", model=None, basis=None, recommended=None),
        _line(event="prompt", model="m", basis="b", recommended="continue"),
        _line(event="session_end", reason="prompt_input_exit"),
    ]
    s = reset_shadow.summary(lines)
    assert s["unobserved"] == 1 and s["prompts"] == 2 and s["pending"] == 0
    assert s["pairs"] == [{"basis": "b", "recommended": "continue", "done": "ended", "count": 1}]


def test_the_cli_allows_lists_and_denies(tmp_path: Path) -> None:
    root = tmp_path / "p"
    root.mkdir()
    assert runner.invoke(app, ["session", "reset-shadow", "allow", str(root)]).exit_code == 0
    listed = runner.invoke(app, ["--json", "session", "reset-shadow", "status"])
    assert str(root.resolve()) in json.loads(listed.stdout)["roots"]
    assert runner.invoke(app, ["session", "reset-shadow", "deny", str(root)]).exit_code == 0
    assert reset_shadow.allowed_roots() == []
    assert runner.invoke(app, ["session", "reset-shadow", "deny", str(root)]).exit_code != 0


def test_the_summary_help_names_every_basis() -> None:
    # The help is where a person reads what a row means; a basis added to the
    # rule and missing there is a row nobody can read.
    from mycelium_cli.cmds import session as session_cmd
    from mycelium_cli.reset_rule import Basis

    text = " ".join((session_cmd.shadow_summary.__doc__ or "").split())
    missing = [b.value for b in Basis if b.value not in text]
    assert not missing, missing


def _user(prompt_id: str, source: str) -> str:
    # The transcript shape of Claude Code 2.1.332: a prompt's entry carries
    # promptId (the hook payload's prompt_id) and promptSource.
    return json.dumps(
        {"type": "user", "isSidechain": False, "promptId": prompt_id, "promptSource": source}
    )


def test_a_prompt_s_origin_is_read_at_the_next_prompt_and_at_the_end(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _turn_on(project)
    monkeypatch.setattr(sync, "logged_in", lambda: False)
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("")

    def prompt(pid: str) -> None:
        payload = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "s-1",
            "cwd": str(project),
            "transcript_path": str(transcript),
            "prompt_id": pid,
        }
        assert _hook(payload, monkeypatch) == 0

    prompt("p1")  # its entry is not in the transcript yet, as measured
    with transcript.open("a") as f:
        f.write(_user("p1", "typed") + "\n" + _assistant("m1", 60_000) + "\n")
    prompt("p2")
    with transcript.open("a") as f:
        f.write(_user("p2", "system") + "\n" + _assistant("m2", 61_000) + "\n")
    _hook(
        {
            "hook_event_name": "SessionEnd",
            "session_id": "s-1",
            "cwd": str(project),
            "transcript_path": str(transcript),
            "reason": "other",
        },
        monkeypatch,
    )
    origins = [(r["prompt_id"], r["source"]) for r in _records() if r["event"] == "origin"]
    assert origins == [("p1", "typed"), ("p2", "system")]
    assert [r["prompt_id"] for r in _records() if r["event"] == "prompt"] == ["p1", "p2"]


def test_what_follows_an_injected_turn_belongs_to_the_person_s_prompt() -> None:
    lines = [
        _line(event="prompt", model="m", basis="b", recommended="compact", prompt_id="a"),
        _line(event="origin", prompt_id="a", source="typed"),
        _line(event="prompt", model="m", basis="b", recommended="continue", prompt_id="h"),
        _line(event="origin", prompt_id="h", source="system"),
        _line(event="compact", trigger="manual"),
        _line(event="prompt", model="m", basis="b", recommended="continue", prompt_id="c"),
        _line(event="session_end", reason="other"),
    ]
    s = reset_shadow.summary(lines)
    assert s["injected"] == 1 and s["origin_unknown"] == 1 and s["prompts"] == 2
    pairs = {(p["recommended"], p["done"]): p["count"] for p in s["pairs"]}
    assert pairs == {("compact", "compact_manual"): 1, ("continue", "ended"): 1}


def test_an_origin_not_yet_written_is_still_awaited_at_the_next_read(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _turn_on(project)
    monkeypatch.setattr(sync, "logged_in", lambda: False)
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("")
    base = {"session_id": "s-1", "cwd": str(project), "transcript_path": str(transcript)}
    for pid in ("p1", "p2"):
        assert (
            _hook({**base, "hook_event_name": "UserPromptSubmit", "prompt_id": pid}, monkeypatch)
            == 0
        )
    transcript.write_text(_user("p1", "typed") + "\n" + _user("p2", "typed") + "\n")
    _hook({**base, "hook_event_name": "SessionEnd", "reason": "other"}, monkeypatch)
    origins = [r["prompt_id"] for r in _records() if r["event"] == "origin"]
    assert origins == ["p1", "p2"]


# ---------------------------------------------------------------------------
# Guards found missing by the verification of 2.5.1 (task 329f54cb): each one
# below was observed failing against the mutation named in its comment.
# ---------------------------------------------------------------------------

SECRET = "SECRET-TEXT-that-must-never-reach-the-log"


def _claude_transcript(home: Path, project: Path) -> Path:
    # Where Claude Code keeps it: a directory named after the project's
    # absolute path. A transcript_path in the log is a project path in the log.
    d = home / ".claude" / "projects" / ("-" + str(project).strip("/").replace("/", "-"))
    d.mkdir(parents=True)
    return d / "0000aaaa-1111-2222-3333-444455556666.jsonl"


def test_no_text_and_no_path_reach_the_log_from_any_event(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Mutations: the payload's `prompt` written to the record, and
    # `transcript_path` written to the record. Every field of a real payload
    # that carries text holds the secret here, the transcript too.
    _turn_on(project)
    transcript = _claude_transcript(tmp_path / "home", project)
    transcript.write_text(
        json.dumps(
            {
                "type": "user",
                "promptId": "p1",
                "promptSource": "typed",
                "message": {"content": SECRET},
                "cwd": str(project),
            }
        )
        + "\n"
        + _assistant("m1", 120_000)
        + "\n"
    )
    base = {"session_id": "s-1", "cwd": str(project), "transcript_path": str(transcript)}
    for payload in (
        {"hook_event_name": "SessionStart", "source": "startup"},
        {"hook_event_name": "UserPromptSubmit", "prompt_id": "p1", "prompt": SECRET},
        {
            "hook_event_name": "PostToolUse",
            "tool_name": "Agent",
            "tool_input": {"prompt": SECRET, "file_path": str(project / "f")},
            "tool_response": SECRET,
        },
        {"hook_event_name": "PostToolUseFailure", "tool_name": "Bash", "error": SECRET},
        {"hook_event_name": "PreCompact", "trigger": "manual", "custom_instructions": SECRET},
        {"hook_event_name": "UserPromptSubmit", "prompt_id": "p2", "prompt": SECRET},
        {"hook_event_name": "SessionEnd", "reason": "clear"},
    ):
        assert _hook({**base, **payload}, monkeypatch) == 0
    records = _records()
    assert {r["event"] for r in records} >= {"prompt", "delegated", "compact", "session_end"}
    raw = reset_shadow.log_path().read_text()
    assert SECRET not in raw
    with_a_slash = [(k, v) for r in records for k, v in r.items() if "/" in str(v)]
    assert not with_a_slash, with_a_slash


def test_a_sibling_whose_name_starts_with_an_allowed_root_is_not_allowed(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Mutation: the allowlist matched by string prefix. A client's repository
    # beside one with a longer name is the case that matters.
    _turn_on(project)
    sibling = tmp_path / (project.name + "2")
    sibling.mkdir()
    _git(sibling, "init", "-q")
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(_assistant("m1", 60_000) + "\n")
    _prompt(sibling, transcript, monkeypatch)
    assert not reset_shadow.log_path().exists()
    assert not reset_shadow.is_allowed(str(sibling), [str(project.resolve())])


def test_a_settings_file_without_the_enabled_key_records_nothing(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Mutation: `enabled` defaulting to on. A file holding only roots (written
    # by hand, or by a version before the switch) must not start recording.
    path = reset_shadow.allow_path()
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"roots": [str(project.resolve())]}))
    assert reset_shadow.settings().enabled is False
    assert _one_prompt(project, tmp_path, monkeypatch) == 0


def test_a_call_whose_line_is_half_written_is_counted_once_it_is_complete(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Mutation: the half-written last line consumed instead of left for the
    # next read. Here the half line is a call with usage, so losing it shows.
    _turn_on(project)
    transcript = tmp_path / "t.jsonl"
    call = _assistant("m2", 300_000)
    transcript.write_text(_assistant("m1", 60_000) + "\n" + call[:50])
    _prompt(project, transcript, monkeypatch)
    with transcript.open("a") as f:
        f.write(call[50:] + "\n")
    _prompt(project, transcript, monkeypatch)
    first, second = _records()
    assert (first["calls"], first["context"]) == (1, 60_000)
    assert (second["calls"], second["context"]) == (2, 300_000)


def test_each_event_reaches_the_log_through_the_hook_as_what_it_means(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Mutations: delegation, compaction, its trigger and SessionStart not
    # recorded. The summary tests feed it synthetic lines; this goes through
    # mycelium-hook.
    _turn_on(project)
    base = {"session_id": "s-1", "cwd": str(project)}
    for payload in (
        {"hook_event_name": "SessionStart", "source": "startup"},
        {"hook_event_name": "PostToolUse", "tool_name": "Read"},
        {"hook_event_name": "PostToolUse", "tool_name": "Agent"},
        {"hook_event_name": "PostToolUse", "tool_name": "Task"},
        {"hook_event_name": "PreCompact", "trigger": "manual"},
        {"hook_event_name": "PreCompact", "trigger": "auto"},
    ):
        assert _hook({**base, **payload}, monkeypatch) == 0
    seen = [(r["event"], r.get("source") or r.get("trigger")) for r in _records()]
    assert seen == [
        ("session_start", "startup"),
        ("delegated", None),
        ("delegated", None),
        ("compact", "manual"),
        ("compact", "auto"),
    ]


def test_the_end_of_a_session_forgets_its_progress(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Mutation: the session's progress file kept after SessionEnd.
    _turn_on(project)
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(_assistant("m1", 60_000) + "\n")
    _prompt(project, transcript, monkeypatch)
    progress = reset_shadow._session_path("s-1")
    assert progress.exists()
    _hook(
        {"hook_event_name": "SessionEnd", "session_id": "s-1", "cwd": str(project)},
        monkeypatch,
    )
    assert not progress.exists()


def test_the_log_rotates_past_its_limit_and_is_read_back_whole(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Mutations: the log never rotated, and the rotated file not read back.
    _turn_on(project)
    monkeypatch.setattr(reset_shadow, "LOG_LIMIT_BYTES", 200)  # a prompt record is ~400
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(_assistant("m1", 60_000) + "\n")
    _prompt(project, transcript, monkeypatch)
    _prompt(project, transcript, monkeypatch)
    previous = reset_shadow.log_path().with_suffix(".jsonl.1")
    assert previous.exists()
    assert len(reset_shadow.log_path().read_text().splitlines()) == 1
    assert [r["prompts"] for r in _records()] == [1, 2]
    _prompt(project, transcript, monkeypatch)  # one previous file is kept, not more
    assert [r["prompts"] for r in _records()] == [2, 3]
