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
  (``API_KEY=...``), an option or a query parameter (``--api-key=...``),
  JSON (``"password": "..."``), YAML, INI and TOML (``password: ...``,
  ``aws_secret_access_key = ...``, ``token = "..."``). The words that say
  so are one list, :data:`_SENSITIVE_NAME`, read by each of these rules;
- the credentials of HTTP basic authentication (``Authorization: Basic``),
  and the value of a header whose name says it is a key (``X-Api-Key: ...``);
- the password of a ``.netrc`` entry (``machine <host> login <user> password
  <secret>``, the login optional) that begins a line or a quote and whose
  value ends the line, the quote or comes before the next word of the file.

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

Its time grows with the length of the text, by construction: the server
runs it inside the request, on up to 16 000 characters, before it clips
them. Python's ``re`` backtracks, so each rule is written so that no
character is read more than a bounded number of times:

- a run of unbounded length (a name, a value, a token's body) is begun only
  where the run itself begins: after a character that cannot be in it (a
  lookbehind, ``\\b``) or after a literal that cannot occur inside it
  (``://``, ``-----BEGIN``, a prefix holding a character the body excludes);
- a run followed by something that can fail is possessive (``++``,
  ``{n,}+``) or atomic (``(?>...)``), so a failure is not retried at every
  shorter length. Each such run is followed by a character its class
  excludes, so the possessive form matches what the greedy one did;
- whether a name says it is a secret is asked by a lookahead that reads the
  name once, lazily, from its first character; the name is then taken whole.

The rules before this (verification of 2026-12-11) were tried from every
position of a run of name characters: 13 seconds on 1 000 characters of
``token_``, growing with the cube of the length. ``core/tests/test_redact.py``
measures the worst shape of each rule at 16 000 characters. Over the
repository's tracked files (1 959 files, 23.2 million characters) these
rules and those before them give the same text; a value whose letter or
digit lies past its end (``password: abcdefgh,1``) is no longer taken.
"""

from __future__ import annotations

import enum
import re
from typing import NamedTuple

#: What a redacted secret is replaced with.
MARK = "[redacted]"

#: The words that say a name holds a secret, written once for every rule that
#: reads a name (fifth verification of task 7150f74f: each rule spelled its
#: own list, and ``--api-key=v`` passed the shell rule while the
#: configuration rule took ``X-Api-Key: v``). A key's words take ``_``,
#: ``-`` or nothing between them, in every rule alike. Measured on 2026-12-12
#: against the rules before it, with the anchored ``.netrc`` rule below: over
#: the repository's tracked files (1 993 files, 23.6 million characters) it
#: changed 8, each a fixture under a key's name, a placeholder in a document,
#: a test's dictionary or a package whose name holds ``secret`` and its
#: version (as ``jsonwebtoken`` already was); over the text blocks of the
#: local transcripts (38 561 blocks, 157.2 million characters) it changed 7,
#: each quoting this task's own cases.
_SENSITIVE_NAME = r"(?:secret|token|password|passwd|api[_-]?key|private[_-]?key|access[_-]?key)"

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
    # A JSON Web Token: three runs joined by dots, the first two base64 of
    # ``{"``. Tried once per run of its characters, from the first ``eyJ``
    # that starts a word in it (the group is atomic): a later one in the same
    # run reaches the same end of the run, so it cannot match where the
    # first did not.
    (
        re.compile(
            r"(?<![A-Za-z0-9_-])(?>([A-Za-z0-9_-]*?)\beyJ)"
            r"[A-Za-z0-9_-]{8,}+\.eyJ[A-Za-z0-9_-]{8,}+\.[A-Za-z0-9_-]{8,}"
        ),
        rf"\1{MARK}",
    ),
    (re.compile(r"(?i)\b(bearer)\s++[A-Za-z0-9._~+/=-]{16,}"), rf"\1 {MARK}"),
    # The password in a URL (``scheme://user:password@host``); the user and
    # the host stay readable. Anchored on ``://`` rather than on the scheme,
    # whose characters run on through ``a.b.c`` and would be tried from
    # each of them.
    (re.compile(r"(?<=[a-z0-9+.-])://([^\s/:@]++):[^\s/@]++@"), rf"://\1:{MARK}@"),
    # NAME=value where the name says it is a secret, shell or dotenv style,
    # and an option or a query parameter (``--api-key=v``, ``?api-key=v``).
    # The name takes ``-``, so it begins where a run of name characters
    # begins: a ``\b`` would open it again after every hyphen of the run.
    (
        re.compile(
            r"(?i)(?<![A-Z0-9_-])(?=[A-Z0-9_-]*?" + _SENSITIVE_NAME + r")"
            r"([A-Z0-9_-]++)=(['\"]?)[^\s'\"]{6,}+\2"
        ),
        rf"\1={MARK}",
    ),
    # "name": "value" where the name says it is a secret, JSON or YAML style.
    (
        re.compile(
            r"(?i)([\"']?(?<![A-Za-z0-9_-])"
            r"(?=[A-Za-z0-9_-]*?" + _SENSITIVE_NAME + r")"
            r"[A-Za-z0-9_-]++[\"']?\s*+:\s*+)([\"'])[^\"'\s]{6,}+\2"
        ),
        rf"\1\2{MARK}\2",
    ),
    # The configuration files an agent quotes: YAML with the value unquoted
    # (``password: v``), INI and TOML with spaces around the sign
    # (``aws_secret_access_key = v``, ``token = "v"``), and HTTP headers,
    # whose names take a hyphen (``X-Api-Key: v``; fourth verification of
    # task 7150f74f, where ``api_?key`` let it through). Without quotes or a
    # shell's ``NAME=v`` there is less evidence, so the value must look like
    # one: at least 8 characters, a letter and a digit among them, no URL,
    # and it ends where a value ends, never before ``(``. Measured on
    # 2026-12-09 against the rules before it: over the repository's docs,
    # sources, tests and deploy files (1 400 files, 17.4 million characters)
    # it changed 2 files, both a test's fixture secret; over the text blocks
    # of 1 085 local Claude Code transcripts (29 156 blocks, 127.6 million
    # characters) it changed 3, two a password and one not a secret
    # (``secrets: HMAC-SHA256 ...``, a hash's name).
    (
        re.compile(
            r"(?im)(?<![A-Za-z0-9_.-])"
            r"(?=[A-Za-z0-9_.-]*?" + _SENSITIVE_NAME + r")"
            r"([A-Za-z0-9_.-]++[\"']?(?:[ \t]*+:[ \t]*+|[ \t]++=[ \t]*+|[ \t]*+=[ \t]++))"
            r"([\"']?)(?![a-z][a-z0-9+.-]*+://)"
            r"(?=[A-Za-z0-9_+/=.~!@#$%^&*-]*?[0-9])(?=[A-Za-z0-9_+/=.~!@#$%^&*-]*?[A-Za-z])"
            r"[A-Za-z0-9][A-Za-z0-9_+/=.~!@#$%^&*-]{7,}+\2(?=$|[\s,;'\"`)\]}])"
        ),
        rf"\1\2{MARK}\2",
    ),
    # A ``.netrc`` entry: ``machine <host> [login <user>] password <secret>``
    # (or ``default ...``), on one line or over several, with a space and no
    # sign before the value; the login may come before the password, after
    # it, or not at all. The grammar of the file is the evidence, at both
    # ends of the match, because its words are also English and Italian:
    #
    # - the entry begins a line (after its indentation) or a quote (``echo
    #   "machine ..." >> ~/.netrc``, a Markdown code span); ``default`` or
    #   ``machine <word>`` anywhere else is prose (fifth verification of task
    #   7150f74f: ``set the default password on the build machine``);
    # - the value is followed by the end of its line (``\r\n`` as well as
    #   ``\n``: a Windows ``_netrc``, sixth verification), by the quote that
    #   opened the entry (the same character) or by the next word of the
    #   grammar (``login``, ``account``, ``macdef``, ``machine``,
    #   ``default``), never by another word of a sentence (``machine
    #   learning password managers are ...``).
    #
    # ``login <word> password <word>`` alone matched Italian prose (``Il
    # login vuole password e TOTP``) in 1 of 46 579 transcript blocks measured
    # on 2026-12-12. Any value is taken, the grammar says it is one: a quoted
    # one whole, spaces and all, an unquoted one up to a space or a backtick,
    # and, in an entry opened by a quote, up to that quote: otherwise the
    # end of the line is tried first and the value takes the quote and what
    # follows it (``{"content": "machine h password v"}`` lost its ``"}``,
    # sixth verification). In an entry begun on a line the unquoted run is
    # the one run here that gives characters back, so a quote inside a
    # password stays in it; it is begun only after the words that open an
    # entry, so each run is given back at most once.
    (
        re.compile(
            r"(?im)((?:^[ \t]*+|(?<=([\"'`])))"
            r"(?:machine[ \t]++\S++|default)(?:\s++(?:login|account)\s++\S++)?"
            r"\s++passw(?:or)?d)[ \t]++(?:\"[^\"\n]*+\"|(?(2)(?:(?!\2)[^\s`])+|[^\s`]+))"
            r"(?=[ \t]*+(?:\r?$|(?(2)\2|(?!)))|\s++(?:login|account|macdef|machine|default)\b)"
        ),
        rf"\1 {MARK}",
    ),
    # HTTP basic credentials: base64 of user:password after the scheme.
    (
        re.compile(r"(?i)(authorization[\"']?\s*+[:=]\s*+[\"']?basic)\s++[A-Za-z0-9+/]{8,}={0,2}"),
        rf"\1 {MARK}",
    ),
)


def redact(text: str) -> str:
    """The text with every recognisable secret replaced by :data:`MARK`."""
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


class SecretKind(enum.StrEnum):
    """What a rule above recognises, for whoever is told where one was found."""

    private_key = "private_key"
    #: A credential with a published prefix.
    known_prefix = "known_prefix"
    signed_token = "signed_token"  # noqa: S105 (the name of a kind, not a secret)
    bearer = "bearer"
    url_credentials = "url_credentials"
    #: A value given to a name that says it is a secret.
    named_value = "named_value"
    netrc = "netrc"
    basic = "basic"


#: The kind of each rule of :data:`_PATTERNS`, in its order.
_KINDS: tuple[SecretKind, ...] = (
    SecretKind.private_key,
    *(SecretKind.known_prefix,) * 9,
    SecretKind.signed_token,
    SecretKind.bearer,
    SecretKind.url_credentials,
    *(SecretKind.named_value,) * 3,
    SecretKind.netrc,
    SecretKind.basic,
)


class Finding(NamedTuple):
    """A recognisable secret in a text: where it begins, what it is, and the
    piece around it with the secret taken out."""

    line: int
    kind: SecretKind
    masked: str


def findings(text: str) -> list[Finding]:
    """What :func:`redact` would take out of ``text``, in its order there. A
    value two rules match is told once, by the first."""
    taken: list[tuple[int, int, SecretKind, str]] = []
    for kind, (pattern, replacement) in zip(_KINDS, _PATTERNS, strict=True):
        for match in pattern.finditer(text):
            masked = match.expand(replacement)
            start, end = match.span()
            if masked == match.group() or any(a < end and start < b for a, b, _, _ in taken):
                continue
            taken.append((start, end, kind, masked))
    return [
        Finding(text.count("\n", 0, start) + 1, kind, redact(masked))
        for start, _, kind, masked in sorted(taken, key=lambda t: t[:2])
    ]
