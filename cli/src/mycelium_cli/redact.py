# Generated from core/src/mycelium_core/redact.py by scripts/gen_cli_redact.py.
# Do not edit: change the core's file and run the script.

"""Take recognisable secrets out of a text: the redaction of a session's
last prompt and last answer (docs/adr/0079, amendment of 2026-12-08).

Every member of the workspace reads a session's row, and their agents read
it over MCP. A prompt is where a person pastes a command with its token in
it, and an answer is where an agent quotes the file it just read. So the
text is redacted twice, by this one function:

- on the server, in ``agent_sessions.record_turn``, the only path that
  writes ``agent_session_exchanges``. Whatever writes the row (the hook, the
  delivery of a message written on the page, a host that does not redact)
  passes through it, so what the page reads never depends on the host;
- on the machine, by the hook, before the text is sent: what never left
  the machine cannot leak from the server, nor from a log on the way.

This file is the one place the rules are written. The CLI ships a copy,
``cli/src/mycelium_cli/redact.py``, because it is installed on its own and
does not depend on the core; the copy is generated from this file by
``scripts/gen_cli_redact.py`` and a test fails when the two differ. So it is
standard library only.

What it recognises, each by its shape and never by guessing at entropy:

- private key blocks (PEM);
- credentials with a published prefix: Mycelium's own, Anthropic, OpenAI,
  GitHub, GitLab, Slack, Stripe, Google, AWS access key ids;
- JSON Web Tokens, and the value after ``Bearer``;
- the password in a URL (``scheme://user:password@host``);
- the value assigned to a name that says it is a secret: shell and dotenv
  (``API_KEY=...``), JSON (``"password": "..."``), YAML, INI and TOML
  (``password: ...``, ``aws_secret_access_key = ...``, ``token = "..."``);
- the credentials of HTTP basic authentication (``Authorization: Basic``).

What it does not: a secret with no recognisable shape (a bare random
string, a password typed as prose), or one split across lines; in the
configuration styles, an unquoted value made only of letters or only of
digits (``password: changeme``), and a quoted value with spaces in it (a
passphrase). Those two would also take the messages and the labels that
code assigns to such names: over the repository's files measured below,
quoted values with spaces after a secret's name are 99 matches, and the
60 inspected were all messages and labels of the interface. Those reach
the page; the row is in the workspace of the session, and that is the
boundary this does not move.

Applying it twice gives what applying it once gives (a test holds it): a
rule that matches the mark replaces it with the mark, so the server's pass
over a text the hook already redacted leaves it as it is.
"""

from __future__ import annotations

import re

#: What a redacted secret is replaced with.
MARK = "[redacted]"

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)",
            re.DOTALL,
        ),
        MARK,
    ),
    # Prefixed credentials. The prefix is the evidence; the body length keeps
    # a word that merely starts like one (``sk-learn``) out.
    (re.compile(r"\bmycelium_[a-z]{2,3}_[A-Za-z0-9_-]{16,}"), MARK),
    (re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}"), MARK),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}"), MARK),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}"), MARK),
    (re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}"), MARK),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"), MARK),
    (re.compile(r"\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{16,}"), MARK),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}"), MARK),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), MARK),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), MARK),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{16,}"), rf"\1 {MARK}"),
    # The password in a URL; the user and the host stay readable.
    (re.compile(r"\b([a-z][a-z0-9+.-]*://[^\s/:@]+):[^\s/@]+@"), rf"\1:{MARK}@"),
    # NAME=value where the name says it is a secret, shell or dotenv style.
    (
        re.compile(
            r"(?i)\b([A-Z0-9_]*(?:SECRET|TOKEN|PASSWORD|PASSWD|API_?KEY|PRIVATE_?KEY|ACCESS_?KEY)"
            r"[A-Z0-9_]*)=(['\"]?)[^\s'\"]{6,}\2"
        ),
        rf"\1={MARK}",
    ),
    # "name": "value" where the name says it is a secret, JSON or YAML style.
    (
        re.compile(
            r"(?i)([\"']?[A-Za-z0-9_]*(?:secret|token|password|passwd|api_?key|private_?key)"
            r"[A-Za-z0-9_]*[\"']?\s*:\s*)([\"'])[^\"'\s]{6,}\2"
        ),
        rf"\1\2{MARK}\2",
    ),
    # The configuration files an agent quotes: YAML with the value unquoted
    # (``password: v``), INI and TOML with spaces around the sign
    # (``aws_secret_access_key = v``, ``token = "v"``). Without quotes or a
    # shell's ``NAME=v`` there is less evidence, so the value must look like
    # one: at least 8 characters, a letter and a digit, no URL, and it ends
    # where a value ends, never before ``(``. Measured on 2026-12-09 against
    # the rules before it: over the repository's docs, sources, tests and
    # deploy files (1 400 files, 17.4 million characters) it changed 2
    # files, both a test's fixture secret; over the text blocks of 1 085
    # local Claude Code transcripts (29 156 blocks, 127.6 million
    # characters) it changed 3, two a password and one not a secret
    # (``secrets: HMAC-SHA256 ...``, a hash's name).
    (
        re.compile(
            r"(?im)(?<![A-Za-z0-9_.-])([A-Za-z0-9_.-]*"
            r"(?:secret|token|password|passwd|api_?key|private_?key|access_?key)"
            r"[A-Za-z0-9_.-]*[\"']?(?:[ \t]*:[ \t]*|[ \t]+=[ \t]*|[ \t]*=[ \t]+))"
            r"([\"']?)(?![a-z][a-z0-9+.-]*://)(?=[^\s'\"]*[0-9])(?=[^\s'\"]*[A-Za-z])"
            r"[A-Za-z0-9][A-Za-z0-9_+/=.~!@#$%^&*-]{7,}\2(?=$|[\s,;'\"`)\]}])"
        ),
        rf"\1\2{MARK}\2",
    ),
    # HTTP basic credentials: base64 of user:password after the scheme.
    (
        re.compile(r"(?i)(authorization[\"']?\s*[:=]\s*[\"']?basic)\s+[A-Za-z0-9+/]{8,}={0,2}"),
        rf"\1 {MARK}",
    ),
)


def redact(text: str) -> str:
    """The text with every recognisable secret replaced by :data:`MARK`."""
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text
