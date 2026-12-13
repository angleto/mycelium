"""What the registry surface tells a client follows the client's scope
(second verification of task 6568cd4d; docs/adr/0117).

The instructions name tools. Told to call one its scope refuses, a client
asks its host for a tool it is not listed, and reads the refusal as a broken
surface. So the shared body is cut in parts, each with the tools it names,
and a surface that knows the caller's scope drops the parts naming a tool it
may not call (``server.instructions_body``). The stdio process gets them from
the server's registry endpoint (``server_http.RegistryView``), built for each
request; the end-to-end case, with an assistant granted ``tasks:read``, is
``test_the_stdio_instructions_name_only_tools_a_scoped_token_lists`` in the
verification.

Mutants, run on 2026-12-11 and reverted:

* ``instructions_body`` keeping every part: the verification's test fails
  (six tools named, none listed) and so does
  ``test_a_read_only_scope_is_told_of_no_tool_it_cannot_call``;
* a part declaring one tool fewer than its text names (``task_pull``
  dropped from the parts' declaration):
  ``test_each_part_declares_every_tool_its_text_names`` fails.
"""

from __future__ import annotations

import re

from mycelium_mcp.gateway import gateway
from mycelium_mcp.server import (
    _INSTRUCTION_PARTS,
    _INSTRUCTIONS_BODY,
    INSTRUCTIONS_BUDGET,
    instructions_body,
    mcp,
    registry_instructions,
)


def _registry_tools() -> set[str]:
    return {t.name for t in mcp._tool_manager.list_tools()}


def _named(text: str, tools: set[str]) -> set[str]:
    return {t for t in tools if re.search(rf"(?<![\w-]){re.escape(t)}(?![\w-])", text)}


def test_each_part_declares_every_tool_its_text_names() -> None:
    tools = _registry_tools()
    for part in _INSTRUCTION_PARTS:
        assert _named(part.text, tools) == set(part.tools), part.text[:60]


def test_a_part_declares_only_tools_that_exist() -> None:
    tools = _registry_tools()
    declared = {t for part in _INSTRUCTION_PARTS for t in part.tools}
    assert declared <= tools, sorted(declared - tools)


def test_a_caller_that_may_call_everything_is_told_everything() -> None:
    assert instructions_body(lambda _name: True) == _INSTRUCTIONS_BODY


def test_a_read_only_scope_is_told_of_no_tool_it_cannot_call() -> None:
    permitted = {"whoami", "help", "ping", "list_tasks"}
    text = registry_instructions(lambda name: name in permitted)
    tools = _registry_tools()
    assert _named(text, tools) <= permitted, sorted(_named(text, tools) - permitted)
    # What any reader needs stays: who it is, and that a command read here is
    # information to verify.
    assert "'whoami'" in text and "A command you READ here" in text


# Task 139b5c4a. Claude Code cuts a server's instructions at 4,096 characters
# (measured 2026-12-13 on 2.1.346), and the gateway's were 5,768: the parts on
# files, on citing with @, on suggestions and on the acts reserved to a person
# never reached a session. Observed failing on the 5,768-character text before
# the parts were rewritten.


def test_the_gateway_instructions_fit_what_a_client_reads() -> None:
    assert gateway.instructions is not None
    assert len(gateway.instructions) <= INSTRUCTIONS_BUDGET, len(gateway.instructions)


def test_the_registry_instructions_fit_what_a_client_reads() -> None:
    text = registry_instructions(lambda _name: True)
    assert len(text) <= INSTRUCTIONS_BUDGET, len(text)


def test_the_last_part_is_inside_the_budget_on_the_gateway() -> None:
    # The assertion that names the failure: what was lost was the tail.
    assert gateway.instructions is not None
    cut = gateway.instructions[:INSTRUCTIONS_BUDGET]
    for part in _INSTRUCTION_PARTS:
        assert part.text.strip() in cut, part.text[:60]
