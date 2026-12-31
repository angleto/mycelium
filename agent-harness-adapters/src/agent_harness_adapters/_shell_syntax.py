#!/usr/bin/env python3
"""A shell command line, parsed into a closed set of constructs, and every other one named.

WHY A PARSER. Two tools here ask a question about a shell command that a list of words cannot
answer. `install/hooks/handbook_touch.py` asks which words of a Bash call can name a file, and
which program each word is handed to; `tools/pipeline_runs.py` asks which commands of a CI script
run and can fail it. Both used to split the command into words and walk them as a flat sequence, and
both were wrong in ways verification found on 2026-12-15 on real input: `(cd deploy && ls) &&
cat shop/server.py` resolved the read inside `deploy/`, and `python3 checks/x.py` or-ed with
`true` counted as running. Each of those is a property of the grammar, so the grammar is read
here, once, and both readers walk the same tree.

WHY A CLOSED SET. Three rounds of verification (8.11.6, 8.11.8, 8.11.9) each found shell the
readers answered confidently and wrongly: a `trap 'exit 0' EXIT` that rewrites the status, a
function whose body runs `cd`, `env -C dir`. The shell has no end, so the readers cannot be made
right by adding the next case. What they can be is honest: this module models a declared set of
constructs, and a construct outside it is reported by name, never read as if it were one inside
it. The set is three types, so a value nobody classified fails rather than defaulting:

  the grammar     the node classes below (`Simple`, `Subshell`, `Group`, `If`, `Loop`, `Case`,
                  `FuncDef`, pipelines, and-or lists, lists with `;` and `&`), redirections,
                  heredocs (the body is kept on the delimiter word), assignments, arrays,
                  `[[ ]]` and `(( ))` as one command each, and the words: quotes, `$'...'`
                  decoded as bash decodes it (`ansi_c`), backslashes, parameter expansion, globs
                  (each word also carries the pattern the shell matches, `Word.pattern`), and
                  command and process substitution, whose contents are parsed as scripts of
                  their own (`substitutions`).
  `Unread`        grammar this module recognises and does not read: `select`, `coproc`,
                  extended globs, brace expansion, `$"..."` quoting, a case arm that falls
                  through, a substitution it cannot parse. A node or a word carries
                  it, and a reader that meets it reports it.
  `Builtin`       every builtin and keyword a command can start with in bash or a POSIX shell.
                  Each reader maps every member to what it does with it, and refuses to load
                  when its map misses one, so a builtin cannot fall into "some program" by
                  omission. A command that is not a builtin and not a function is a program,
                  and what a program means is the reader's to declare.

What a construct MEANS is the reader's: `trap` is modelled by the pipeline reader and is
unmodelled for the touch hook, `python3` is a program with an exit status for the first and a
program that reads files nobody named for the second. Each reader's docstring says its set.

WHY THE WALK IS A MAY ANALYSIS. Verification of 8.11.10 found the walk taking a possible
directory for the certain one: `if false; then cd deploy; fi; cat Dockerfile` read
`deploy/Dockerfile`, and `cd nope; cat x` read `nope/x` where the `cd` failed. A directory is a
fact about one path through the script, so `walk` gives each command the SET of states the
shell may be in when it runs it, forking wherever the text does not decide the outcome and
merging at every join (its docstring lists the rules). The pipeline reader asks a MUST question
of that set: a check is wired only if every state runs that same file and every path lets its
failure fail the step; one directory unknown, two possible, or a status not modelled, and it is
not. The touch hook does not walk: since 8.11.17 it matches every word by path suffix wherever the
shell is, because five rounds of verification each found a directory the walk got wrong.

A syntax error raises `ShellSyntax`; each caller reports it as unmodelled.

    python3 tools/shell_syntax.py 'COMMAND'     prints the tree, for reading a case by hand
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import PurePosixPath
from typing import Any

# Longest first where one is a prefix of another.
OPERATORS = (
    ";;&",
    "&&",
    "||",
    ";;",
    ";&",
    "|&",
    "<<-",
    "<<<",
    "<<",
    ">>",
    "<&",
    ">&",
    "<>",
    ">|",
    "&>>",
    "&>",
    ";",
    "&",
    "|",
    "(",
    ")",
    "<",
    ">",
    "\n",
)
REDIRECTS = {"<", ">", ">>", ">|", "<<", "<<-", "<<<", "<&", ">&", "<>", "&>", "&>>"}
WRITES = {">", ">>", ">|", "&>", "&>>", "<>"}
CLOSERS = {"then", "elif", "else", "fi", "do", "done", "esac", "}"}
SHELLS = {"sh", "bash", "dash", "zsh", "ksh", "ash"}
# A token after which `((` opens an arithmetic command rather than two subshells.
_COMMAND_START = {";", "&", "&&", "||", "|", "|&", "(", "\n", ";;", ";&", ";;&"}


class ShellSyntax(ValueError):
    """The text is not a command line this parser can read."""


class Unread(Enum):
    """Grammar this module recognises and does not read; a reader reports it by this name."""

    SELECT = "select loop"
    COPROC = "coproc"
    EXTGLOB = "extended glob"
    BRACE_EXPANSION = "brace expansion"
    LOCALE_QUOTING = '$"..." quoting'
    CASE_FALLTHROUGH = "case arm falling through (;& or ;;&)"
    SUBSTITUTION = "command substitution this parser cannot read"


class Builtin(Enum):
    """Every builtin and keyword a command can start with, in bash and in a POSIX shell."""

    ALIAS = "alias"
    ARITHMETIC = "(("
    BG = "bg"
    BIND = "bind"
    BRACKET = "["
    BREAK = "break"
    BUILTIN = "builtin"
    CALLER = "caller"
    CD = "cd"
    COLON = ":"
    COMMAND = "command"
    COMPGEN = "compgen"
    COMPLETE = "complete"
    COMPOPT = "compopt"
    CONTINUE = "continue"
    DECLARE = "declare"
    DIRS = "dirs"
    DISOWN = "disown"
    DOT = "."
    DOUBLE_BRACKET = "[["
    ECHO = "echo"
    ENABLE = "enable"
    EVAL = "eval"
    EXEC = "exec"
    EXIT = "exit"
    EXPORT = "export"
    FALSE = "false"
    FC = "fc"
    FG = "fg"
    GETOPTS = "getopts"
    HASH = "hash"
    HELP = "help"
    HISTORY = "history"
    JOBS = "jobs"
    KILL = "kill"
    LET = "let"
    LOCAL = "local"
    LOGOUT = "logout"
    MAPFILE = "mapfile"
    POPD = "popd"
    PRINTF = "printf"
    PUSHD = "pushd"
    PWD = "pwd"  # noqa: S105 -- why: the name of a shell builtin, not a password
    READ = "read"
    READARRAY = "readarray"
    READONLY = "readonly"
    RETURN = "return"
    SET = "set"
    SHIFT = "shift"
    SHOPT = "shopt"
    SOURCE = "source"
    SUSPEND = "suspend"
    TEST = "test"
    TIME = "time"
    TIMES = "times"
    TRAP = "trap"
    TRUE = "true"
    TYPE = "type"
    TYPESET = "typeset"
    ULIMIT = "ulimit"
    UMASK = "umask"
    UNALIAS = "unalias"
    UNSET = "unset"
    WAIT = "wait"


# Keywords are recognised only unquoted; a builtin is found whatever the quoting.
_KEYWORDS = {Builtin.DOUBLE_BRACKET, Builtin.TIME}
_BUILTINS = {b.value: b for b in Builtin}


def check_total(table: dict[Any, Any], members: type[Enum], owner: str) -> None:
    """Refuse to load a reader whose map leaves a member of a closed set unclassified."""
    missing = sorted(m.value for m in members if m not in table)
    if missing:
        raise ImportError(f"{owner} does not say what it does with {', '.join(missing)}")


@dataclass(frozen=True)
class Word:
    value: str  # quotes and backslashes removed, expansions left as written
    raw: str
    quoted: bool = False
    expands: bool = False
    glob: bool = False
    arith: bool = False  # a whole `(( ... ))` command
    unread: Unread | None = None
    body: str | None = None  # the heredoc body, on the delimiter word
    # The word as the shell matches it as a pattern: every quoted or escaped character that a
    # pattern or an expansion would treat specially is behind a backslash, expansions are left
    # as written. `"app/(auth)/"*.tsx` is `app/(auth)/*.tsx`, `'*'.py` is `\*.py`.
    pattern: str = ""

    def __str__(self) -> str:
        return self.value


def builtin_of(word: Word) -> Builtin | None:
    """The builtin or keyword WORD names as a command word, or None for a program or function."""
    if word.arith:
        return Builtin.ARITHMETIC
    found = _BUILTINS.get(word.value)
    if found is None or word.expands or (found in _KEYWORDS and word.quoted):
        return None
    return found


@dataclass(frozen=True)
class Op:
    value: str


@dataclass(eq=False)
class Redir:
    op: str
    target: Word | None
    fd: str | None = None


@dataclass(eq=False)
class Simple:
    assigns: list[Word]
    words: list[Word]
    redirs: list[Redir]

    @property
    def argv(self) -> list[str]:
        return [w.value for w in self.words]


@dataclass(eq=False)
class Subshell:
    body: CommandList
    redirs: list[Redir] = field(default_factory=list)


@dataclass(eq=False)
class Group:
    body: CommandList
    redirs: list[Redir] = field(default_factory=list)


@dataclass(eq=False)
class If:
    clauses: list[tuple[CommandList, CommandList]]
    orelse: CommandList | None
    redirs: list[Redir] = field(default_factory=list)


@dataclass(eq=False)
class Loop:
    kind: str  # while, until, for
    cond: CommandList | None  # None for `for`
    body: CommandList
    items: list[Word] = field(default_factory=list)
    redirs: list[Redir] = field(default_factory=list)
    var: str = ""  # the variable a `for` sets


@dataclass(eq=False)
class Case:
    subject: Word
    arms: list[CommandList]
    redirs: list[Redir] = field(default_factory=list)
    fallthrough: bool = False


@dataclass(eq=False)
class FuncDef:
    name: str
    body: Command


@dataclass(eq=False)
class UnreadCommand:
    """A command in grammar this module does not read (`select`, `coproc`), kept for its words."""

    construct: Unread
    words: list[Word]
    body: Command | CommandList | None = None
    redirs: list[Redir] = field(default_factory=list)


Command = Simple | Subshell | Group | If | Loop | Case | FuncDef | UnreadCommand


@dataclass(eq=False)
class Pipeline:
    bang: bool
    commands: list[Command]


@dataclass(eq=False)
class AndOr:
    pipelines: list[Pipeline]
    ops: list[str]  # len(pipelines) - 1 of "&&" and "||"


@dataclass(eq=False)
class CommandList:
    items: list[tuple[AndOr, str]]  # the and-or list and what ended it: ";", "&" or "\n"


# ---------------------------------------------------------------------------------------------
# Lexer


def _scan_balanced(text: str, i: int, open_: str, close: str) -> int:
    """Index just past the `close` matching the `open_` at text[i], skipping quotes."""
    depth, j = 0, i
    while j < len(text):
        c = text[j]
        if c == "\\":
            j += 2
            continue
        if c == "'" and open_ != "{":
            k = text.find("'", j + 1)
            if k < 0:
                raise ShellSyntax("unterminated single quote")
            j = k + 1
            continue
        if c == '"':
            j = _scan_double(text, j)[0]
            continue
        if c == open_:
            depth += 1
        elif c == close:
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    raise ShellSyntax(f"unterminated {open_}")


def _scan_dollar(text: str, i: int) -> int:
    """Index just past an expansion starting with `$` at text[i]."""
    nxt = text[i + 1 : i + 2]
    if nxt == "(":
        return _scan_balanced(text, i + 1, "(", ")")
    if nxt == "{":
        return _scan_balanced(text, i + 1, "{", "}")
    j = i + 1
    if j < len(text) and (text[j].isalnum() or text[j] in "_"):
        while j < len(text) and (text[j].isalnum() or text[j] == "_"):
            j += 1
        return j
    if j < len(text) and text[j] in "?$!#*@-0123456789":
        return j + 1
    return j


def _scan_double(text: str, i: int) -> tuple[int, str, bool, str]:
    """(index past the closing quote, literal value, expands, pattern) of a double-quoted
    string; the pattern is the value with its literal characters escaped (`Word.pattern`)."""
    j = i + 1
    out: list[str] = []
    pat: list[str] = []
    expands = False
    while j < len(text):
        c = text[j]
        if c == '"':
            return j + 1, "".join(out), expands, "".join(pat)
        if c == "\\" and j + 1 < len(text) and text[j + 1] in '$`"\\\n':
            if text[j + 1] != "\n":
                out.append(text[j + 1])
                pat.append(_escaped(text[j + 1]))
            j += 2
            continue
        if c == "$":
            k = _scan_dollar(text, j)
            out.append(text[j:k])
            pat.append(text[j:k] if k > j + 1 else _escaped("$"))
            expands = expands or k > j + 1
            j = k
            continue
        if c == "`":
            k = _backquote_end(text, j)
            out.append(text[j:k])
            pat.append(text[j:k])
            expands, j = True, k
            continue
        out.append(c)
        pat.append(_escaped(c))
        j += 1
    raise ShellSyntax("unterminated double quote")


# What a pattern or an expansion reads specially, escaped in `Word.pattern` when quoted.
_PATTERN_SPECIAL = frozenset("\\*?[]$`")


def _escaped(literal: str) -> str:
    return "".join("\\" + c if c in _PATTERN_SPECIAL else c for c in literal)


# `$'...'` escapes and the byte or character each stands for, as bash reads them.
_ANSI_SIMPLE = {
    "a": 7,
    "b": 8,
    "e": 27,
    "E": 27,
    "f": 12,
    "n": 10,
    "r": 13,
    "t": 9,
    "v": 11,
    "\\": 92,
    "'": 39,
    '"': 34,
    "?": 63,
}
_ANSI_DIGITS = {"x": (16, 2, True), "u": (16, 4, False), "U": (16, 8, False)}


def ansi_c(body: str) -> str:
    """The text `$'BODY'` stands for: bash's escapes decoded, `\\xHH` and octal as bytes, which
    together may spell UTF-8 (`\\xc3\\xa9` is one accented letter), `\\uHHHH` as a character."""
    out = bytearray()
    i, n = 0, len(body)
    while i < n:
        c = body[i]
        if c != "\\" or i + 1 >= n:
            out += c.encode("utf-8", "surrogateescape")
            i += 1
            continue
        e = body[i + 1]
        if e in _ANSI_SIMPLE:
            out.append(_ANSI_SIMPLE[e])
            i += 2
        elif e in _ANSI_DIGITS:
            base, most, raw = _ANSI_DIGITS[e]
            j = i + 2
            while j < n and j - i - 2 < most and body[j] in "0123456789abcdefABCDEF":
                j += 1
            if j == i + 2:
                out += body[i : i + 2].encode("utf-8", "surrogateescape")
            elif raw:
                out.append(int(body[i + 2 : j], base))
            else:
                code = int(body[i + 2 : j], base)
                out += (chr(code) if code < 0x110000 else "\ufffd").encode("utf-8", "surrogatepass")
            i = j
        elif e in "01234567":
            j = i + 1
            while j < n and j - i - 1 < 3 and body[j] in "01234567":
                j += 1
            out.append(int(body[i + 1 : j], 8) & 0xFF)
            i = j
        elif e == "c" and i + 2 < n:
            out.append(ord(body[i + 2]) & 0x1F)
            i += 3
        else:
            out += body[i : i + 2].encode("utf-8", "surrogateescape")
            i += 2
    return out.decode("utf-8", "surrogateescape")


def _backquote_end(text: str, i: int) -> int:
    j = i + 1
    while j < len(text):
        if text[j] == "\\":
            j += 2
            continue
        if text[j] == "`":
            return j + 1
        j += 1
    raise ShellSyntax("unterminated backquote")


def tokens(text: str) -> list[Word | Op]:
    """Words and operators, comments dropped, each heredoc body kept on its delimiter word."""
    out: list[Word | Op] = []
    i, n = 0, len(text)
    pending_heredocs: list[tuple[str, bool, int]] = []
    while i < n:
        c = text[i]
        if c == "\\" and text[i + 1 : i + 2] == "\n":
            i += 2
            continue
        if c in " \t\r":
            i += 1
            continue
        if c == "#":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if c == "\n":
            out.append(Op("\n"))
            i += 1
            for delim, strip, at in pending_heredocs:
                lines = []
                while i < n:
                    end = text.find("\n", i)
                    line = text[i:] if end < 0 else text[i:end]
                    i = n if end < 0 else end + 1
                    if (line.lstrip("\t") if strip else line) == delim:
                        break
                    lines.append(line + "\n")
                word = out[at]
                if isinstance(word, Word):
                    out[at] = replace(word, body="".join(lines))
            pending_heredocs = []
            continue
        if text.startswith("((", i) and _at_command_start(out):
            try:
                j = _scan_balanced(text, i, "(", ")")
            # why: an unbalanced `((` is two subshells to the shell too; the parser decides.
            except ShellSyntax:
                j = -1
            if j > 0 and text[j - 2 : j] == "))":
                out.append(Word(text[i:j], text[i:j], expands="$" in text[i:j], arith=True))
                i = j
                continue
        if c in "<>" and text[i + 1 : i + 2] == "(":
            j = _scan_balanced(text, i + 1, "(", ")")
            out.append(Word(text[i:j], text[i:j], expands=True))
            i = j
            continue
        op = next((o for o in OPERATORS if o != "\n" and text.startswith(o, i)), None)
        if op is not None:
            out.append(Op(op))
            i += len(op)
            if op in ("<<", "<<-"):
                while i < n and text[i] in " \t":
                    i += 1
                j, heredoc_delim = _word(text, i)
                if heredoc_delim is None:
                    raise ShellSyntax("heredoc without a delimiter")
                out.append(heredoc_delim)
                pending_heredocs.append((heredoc_delim.value, op == "<<-", len(out) - 1))
                i = j
            continue
        j, tok_word = _word(text, i)
        if tok_word is None:  # pragma: no cover - _word always consumes at least one character here
            raise ShellSyntax(f"cannot read at {i}")
        # A word of digits written against a redirection is the descriptor it redirects.
        if tok_word.value.isdigit() and not tok_word.quoted and text[j : j + 1] in ("<", ">"):
            out.append(Op("fd:" + tok_word.value))
        else:
            out.append(tok_word)
        i = j
    return out


def _at_command_start(out: list[Word | Op]) -> bool:
    if not out:
        return True
    last = out[-1]
    if isinstance(last, Op):
        return last.value in _COMMAND_START
    return not last.quoted and last.value in {
        "do",
        "then",
        "else",
        "elif",
        "if",
        "while",
        "until",
        "!",
        "{",
        "for",
    }


ASSIGNMENT_HEAD = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\[[^]]*\])?\+?=$")
BRACE = re.compile(r"\{[^{}]*(,|\.\.)[^{}]*\}")


def _word(text: str, i: int) -> tuple[int, Word | None]:
    start = i
    out: list[str] = []
    # The word with every quoted or expanded character blanked: what brace expansion sees.
    skeleton: list[str] = []
    pat: list[str] = []
    quoted = expands = glob = False
    unread: Unread | None = None
    n = len(text)
    while i < n:
        c = text[i]
        if c in " \t\r\n":
            break
        if c == "(" and out and skeleton and skeleton[-1] in "?*+@!":
            # `@(a|b)`, `!(x)`: an extended glob, which the shell matches as one pattern.
            k = _scan_balanced(text, i, "(", ")")
            out.append(text[i:k])
            pat.append(text[i:k])
            skeleton.append("\0" * (k - i))
            glob, unread, i = True, unread or Unread.EXTGLOB, k
            continue
        if c == "(" and ASSIGNMENT_HEAD.match(text[start:i]):
            # `name=(a b c)`: an array, one word whose value the readers treat as expanded.
            k = _scan_balanced(text, i, "(", ")")
            out.append(text[i:k])
            pat.append(text[i:k])
            skeleton.append("\0" * (k - i))
            expands, i = True, k
            continue
        if c in ";&|()<>":
            break
        if c == "\\":
            if text[i + 1 : i + 2] == "\n":
                i += 2
                continue
            if i + 1 < n:
                out.append(text[i + 1])
                pat.append(_escaped(text[i + 1]))
                skeleton.append("\0")
                quoted = True
            i += 2
            continue
        if c == "'":
            k = text.find("'", i + 1)
            if k < 0:
                raise ShellSyntax("unterminated single quote")
            out.append(text[i + 1 : k])
            pat.append(_escaped(text[i + 1 : k]))
            skeleton.append("\0" * (k - i + 1))
            quoted, i = True, k + 1
            continue
        if c == '"':
            j, value, exp, vpat = _scan_double(text, i)
            out.append(value)
            pat.append(vpat)
            skeleton.append("\0" * (j - i))
            quoted, expands, i = True, expands or exp, j
            continue
        if c == "$" and text[i + 1 : i + 2] == "'":
            k = i + 2
            while k < n and text[k] != "'":
                k += 2 if text[k] == "\\" else 1
            if k >= n:
                raise ShellSyntax("unterminated $' quote")
            decoded = ansi_c(text[i + 2 : k])
            out.append(decoded)
            pat.append(_escaped(decoded))
            skeleton.append("\0" * (k - i + 1))
            quoted, i = True, k + 1
            continue
        if c == "$" and text[i + 1 : i + 2] == '"':
            j, value, exp, vpat = _scan_double(text, i + 1)
            out.append(value)
            pat.append(vpat)
            skeleton.append("\0" * (j - i))
            quoted, expands, unread = True, expands or exp, unread or Unread.LOCALE_QUOTING
            i = j
            continue
        if c == "$":
            k = _scan_dollar(text, i)
            out.append(text[i:k])
            pat.append(text[i:k] if k > i + 1 else _escaped("$"))
            skeleton.append("\0" * (k - i))
            expands = expands or k > i + 1
            i = k
            continue
        if c == "`":
            k = _backquote_end(text, i)
            out.append(text[i:k])
            pat.append(text[i:k])
            skeleton.append("\0" * (k - i))
            expands, i = True, k
            continue
        if c in "*?[":
            glob = True
        out.append(c)
        pat.append(c)
        skeleton.append(c)
        i += 1
    if i == start:
        return i, None
    if unread is None and BRACE.search("".join(skeleton)):
        unread = Unread.BRACE_EXPANSION
    return i, Word(
        "".join(out), text[start:i], quoted, expands, glob, unread=unread, pattern="".join(pat)
    )


# ---------------------------------------------------------------------------------------------
# Parser


class _Parser:
    def __init__(self, toks: list[Word | Op]) -> None:
        self.t = toks
        self.i = 0

    def peek(self) -> Word | Op | None:
        return self.t[self.i] if self.i < len(self.t) else None

    def take(self) -> Word | Op:
        tok = self.t[self.i]
        self.i += 1
        return tok

    def at_word(self, *values: str) -> bool:
        tok = self.peek()
        return isinstance(tok, Word) and not tok.quoted and tok.value in values

    def at_op(self, *values: str) -> bool:
        tok = self.peek()
        return isinstance(tok, Op) and tok.value in values

    def skip_newlines(self) -> None:
        while self.at_op("\n"):
            self.i += 1

    def expect_word(self, value: str) -> None:
        self.skip_newlines()
        if not self.at_word(value):
            raise ShellSyntax(f"expected {value!r}, found {self.peek()!r}")
        self.i += 1

    def command_list(self) -> CommandList:
        items: list[tuple[AndOr, str]] = []
        while True:
            self.skip_newlines()
            tok = self.peek()
            if tok is None or self.at_op(")", ";;", ";&", ";;&") or self.at_word(*CLOSERS):
                return CommandList(items)
            andor = self.and_or()
            sep = ";"
            if self.at_op(";", "&", "\n"):
                sep = self.take().value
            items.append((andor, sep))

    def and_or(self) -> AndOr:
        pipelines, ops = [self.pipeline()], []
        while self.at_op("&&", "||"):
            ops.append(self.take().value)
            self.skip_newlines()
            pipelines.append(self.pipeline())
        return AndOr(pipelines, ops)

    def pipeline(self) -> Pipeline:
        bang = False
        while self.at_word("!"):
            self.i += 1
            bang = not bang
        commands = [self.command()]
        while self.at_op("|", "|&"):
            self.i += 1
            self.skip_newlines()
            commands.append(self.command())
        return Pipeline(bang, commands)

    def redirs(self) -> list[Redir]:
        out = []
        while True:
            tok = self.peek()
            if isinstance(tok, Op) and (tok.value in REDIRECTS or tok.value.startswith("fd:")):
                out.append(self.redir())
            else:
                return out

    def redir(self) -> Redir:
        tok = self.take()
        fd = None
        if isinstance(tok, Op) and tok.value.startswith("fd:"):
            fd = tok.value[3:]
            tok = self.take()
        assert isinstance(tok, Op)  # noqa: S101 -- why: redirs() only calls this on an operator
        target = self.peek()
        if not isinstance(target, Word):
            raise ShellSyntax(f"redirection {tok.value} without a target")
        self.i += 1
        return Redir(tok.value, target, fd)

    def command(self) -> Command:
        tok = self.peek()
        if tok is None:
            raise ShellSyntax("a command was expected")
        if isinstance(tok, Op) and tok.value == "(":
            self.i += 1
            body = self.command_list()
            if not self.at_op(")"):
                raise ShellSyntax("unclosed (")
            self.i += 1
            return Subshell(body, self.redirs())
        if self.at_word("{"):
            self.i += 1
            body = self.command_list()
            self.expect_word("}")
            return Group(body, self.redirs())
        if self.at_word("if"):
            return self.if_clause()
        if self.at_word("while", "until"):
            kind = self.take().value
            cond = self.command_list()
            self.expect_word("do")
            body = self.command_list()
            self.expect_word("done")
            return Loop(kind, cond, body, redirs=self.redirs())
        if self.at_word("for"):
            return self.for_clause()
        if self.at_word("select"):
            loop = self.for_clause()
            return UnreadCommand(Unread.SELECT, loop.items, loop.body, loop.redirs)
        if self.at_word("coproc"):
            self.i += 1
            nxt = self.t[self.i + 1] if self.i + 1 < len(self.t) else None
            if isinstance(self.peek(), Word) and (
                (isinstance(nxt, Word) and nxt.value == "{" and not nxt.quoted)
                or (isinstance(nxt, Op) and nxt.value == "(")
            ):
                self.i += 1  # the coprocess's name
            inner = self.command()
            words = inner.words if isinstance(inner, Simple) else []
            return UnreadCommand(Unread.COPROC, words, inner)
        if self.at_word("case"):
            return self.case_clause()
        if self.at_word("function"):
            self.i += 1
            name = self.take()
            if self.at_op("("):
                self.i += 1
                if not self.at_op(")"):
                    raise ShellSyntax("function ( without )")
                self.i += 1
            self.skip_newlines()
            return FuncDef(str(name), self.command())
        return self.simple()

    def if_clause(self) -> If:
        self.i += 1
        clauses = []
        cond = self.command_list()
        self.expect_word("then")
        clauses.append((cond, self.command_list()))
        orelse = None
        while True:
            self.skip_newlines()
            if self.at_word("elif"):
                self.i += 1
                cond = self.command_list()
                self.expect_word("then")
                clauses.append((cond, self.command_list()))
            elif self.at_word("else"):
                self.i += 1
                orelse = self.command_list()
            else:
                break
        self.expect_word("fi")
        return If(clauses, orelse, self.redirs())

    def for_clause(self) -> Loop:
        self.i += 1
        head = self.take()  # the variable, or a C-style `(( ... ))` header
        items: list[Word] = []
        self.skip_newlines()
        if self.at_word("in"):
            self.i += 1
            while isinstance(self.peek(), Word):
                items.append(self.take())  # type: ignore[arg-type]
        if self.at_op(";"):
            self.i += 1
        self.expect_word("do")
        body = self.command_list()
        self.expect_word("done")
        return Loop(
            "for", None, body, items, self.redirs(), head.value if isinstance(head, Word) else ""
        )

    def case_clause(self) -> Case:
        self.i += 1
        subject = self.take()
        if not isinstance(subject, Word):
            raise ShellSyntax("case without a subject")
        self.expect_word("in")
        arms: list[CommandList] = []
        fallthrough = False
        while True:
            self.skip_newlines()
            if self.at_word("esac"):
                self.i += 1
                return Case(subject, arms, self.redirs(), fallthrough)
            if self.at_op("("):
                self.i += 1
            while not self.at_op(")"):
                if self.peek() is None:
                    raise ShellSyntax("unterminated case pattern")
                self.i += 1
            self.i += 1
            arms.append(self.command_list())
            if self.at_op(";&", ";;&"):
                fallthrough = True
                self.i += 1
            elif self.at_op(";;"):
                self.i += 1

    def simple(self) -> Command:
        assigns: list[Word] = []
        words: list[Word] = []
        redirs: list[Redir] = []
        while True:
            tok = self.peek()
            if isinstance(tok, Op):
                if tok.value in REDIRECTS or tok.value.startswith("fd:"):
                    redirs.append(self.redir())
                    continue
                break
            if tok is None:
                break
            if not words and _is_assignment(tok):
                assigns.append(tok)
                self.i += 1
                continue
            if words and words[0].value == "[[" and tok.value == "]]":
                words.append(tok)
                self.i += 1
                continue
            words.append(tok)
            self.i += 1
            if words[0].value == "[[" and not words[0].quoted:
                # `[[ a && b ]]` is one command: its operators are its own.
                while self.peek() is not None and not self.at_word("]]"):
                    nxt = self.take()
                    words.append(nxt if isinstance(nxt, Word) else Word(nxt.value, nxt.value))
        if not words and not assigns and not redirs:
            raise ShellSyntax(f"a command was expected, found {self.peek()!r}")
        if len(words) == 1 and not assigns and self.at_op("("):
            after = self.t[self.i + 1] if self.i + 1 < len(self.t) else None
            if isinstance(after, Op) and after.value == ")":
                self.i += 2
                self.skip_newlines()
                return FuncDef(words[0].value, self.command())
        return Simple(assigns, words, redirs)


def _is_assignment(tok: Word) -> bool:
    name, eq, _ = tok.raw.partition("=")
    name = name.rstrip("+")
    name = name.split("[", 1)[0] if name.endswith("]") else name
    return (
        bool(eq)
        and bool(name)
        and (name[0].isalpha() or name[0] == "_")
        and all(ch.isalnum() or ch == "_" for ch in name)
    )


def parse(text: str) -> CommandList:
    """The command list TEXT is, or ShellSyntax."""
    p = _Parser(tokens(text))
    tree = p.command_list()
    if p.peek() is not None:
        raise ShellSyntax(f"unexpected {p.peek()!r}")
    return tree


# ---------------------------------------------------------------------------------------------
# Shared readings


def inner_command(argv: list[str]) -> tuple[str, str] | None:
    """(the flags, the script) when ARGV runs a string as commands: `sh -c SCRIPT` or a shell
    like it, or `env -S STRING` (whose string is split into a command line, read here as one)."""
    found = shell_c_script(argv)
    if found is not None or not argv or PurePosixPath(argv[0]).name != "env":
        return found
    for i, arg in enumerate(argv[1:], 1):
        if arg in ("-S", "--split-string") and i + 1 < len(argv):
            return "", " ".join(argv[i + 1 :])
        if arg.startswith("--split-string="):
            return "", " ".join([arg.partition("=")[2], *argv[i + 1 :]])
        if arg.startswith("-S") and len(arg) > 2:
            return "", " ".join([arg[2:], *argv[i + 1 :]])
        if not arg.startswith("-") and "=" not in arg:
            return None
    return None


def inner_flags(argv: list[str]) -> str:
    found = inner_command(argv)
    return found[0] if found is not None else ""


def shell_c_script(argv: list[str]) -> tuple[str, str] | None:
    """(the flags, the script) when ARGV is `sh -c SCRIPT` or a shell like it, else None."""
    if not argv or PurePosixPath(argv[0]).name not in SHELLS:
        return None
    flags = ""
    for i, arg in enumerate(argv[1:], 1):
        if arg.startswith("-") and arg not in ("-", "--") and not arg.startswith("--"):
            flags += arg[1:]
            if "c" in arg[1:]:
                return (flags.replace("c", ""), argv[i + 1]) if i + 1 < len(argv) else None
            continue
        if arg.startswith("+") or arg == "-o" or (i > 1 and argv[i - 1] == "-o"):
            continue
        return None
    return None


# Wrappers that run the rest of the line as a command, with the options that take a value. One
# table for both readers: verification of 8.11.9 found `env -C` followed by the pipeline reader
# and not by the touch hook, because each had its own.
WRAPPERS: dict[tuple[str, ...], set[str]] = {
    ("env",): {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"},
    ("time",): {"-f", "--format", "-o", "--output"},
    ("nohup",): set(),
    ("exec",): {"-a"},
    ("command",): set(),
    ("builtin",): set(),
    ("nice",): {"-n", "--adjustment"},
    ("timeout",): {"-s", "--signal", "-k", "--kill-after"},
    ("sudo",): {"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U"},
    ("xvfb-run",): {"-s", "--server-args", "-n", "--server-num", "-f", "--auth-file", "-e"},
    ("stdbuf",): {"-i", "-o", "-e"},
    ("uv", "run"): {
        "--with",
        "--with-editable",
        "--with-requirements",
        "--project",
        "--directory",
        "--package",
        "--extra",
        "--group",
        "--python",
        "-p",
        "--env-file",
        "--index",
        "--index-url",
        "--only-group",
        "--no-group",
    },
    ("poetry", "run"): {"-C", "--directory", "-P", "--project"},
    ("pipenv", "run"): set(),
    ("pdm", "run"): {"-p", "--project"},
    ("hatch", "run"): set(),
    ("rye", "run"): set(),
    ("pnpm", "exec"): {"-C", "--dir", "--filter", "-F"},
    ("pnpm", "dlx"): set(),
    ("npm", "exec"): {"-w", "--workspace", "--prefix"},
    ("npx",): {"-p", "--package"},
    ("yarn", "exec"): set(),
    ("yarn", "dlx"): set(),
    ("bunx",): set(),
    ("bun", "x"): set(),
}
CHDIR_OPTIONS = {"-C", "--chdir", "--directory", "--dir", "--project", "--cwd", "--prefix"}


def unwrap_at(argv: list[str], cwd: PurePosixPath | None) -> tuple[int, PurePosixPath | None]:
    """(where the command a wrapper line really runs starts in ARGV, the directory it runs in).

    `command -v x` looks x up and runs nothing, so its start is past the end. A directory option
    whose value expands, or an absolute one under a relative CWD, leaves the directory unknown.
    """
    at = 0
    while at < len(argv):
        name = PurePosixPath(argv[at]).name
        key = next((k for k in WRAPPERS if (name, *argv[at + 1 : at + len(k)]) == k), None)
        if key is None:
            return at, cwd
        takes = WRAPPERS[key]
        i = at + len(key)
        while i < len(argv):
            arg = argv[i]
            if name == "command" and arg in ("-v", "-V"):
                return len(argv), cwd
            if name == "env" and "=" in arg and not arg.startswith("-"):
                i += 1
                continue
            if arg.startswith("-") and arg != "-":
                opt, eq, val = arg.partition("=")
                if opt in takes:
                    value = val if eq else (argv[i + 1] if i + 1 < len(argv) else "")
                    if opt in CHDIR_OPTIONS and cwd is not None:
                        cwd = _chdir(cwd, value)
                    i += 1 if eq else 2
                    continue
                i += 1
                continue
            break
        if name == "timeout" and i < len(argv):
            i += 1  # the duration
        at = i
    return at, cwd


def _chdir(cwd: PurePosixPath, value: str) -> PurePosixPath | None:
    if "$" in value or "`" in value:
        return None
    if value.startswith("/"):
        return _norm(PurePosixPath(value)) if cwd.is_absolute() else None
    return _norm(cwd / value)


def unwrap(argv: list[str], cwd: PurePosixPath | None) -> tuple[list[str], PurePosixPath | None]:
    """The command a wrapper line really runs, and the directory it runs in."""
    at, cwd = unwrap_at(argv, cwd)
    return argv[at:], cwd


@dataclass(frozen=True)
class Dirs:
    """One state of the shell the walk follows: the directory, the previous one for `cd -`, the
    pushd stack, whether errexit is on, and whether the script set CDPATH.

    A directory is a PurePosixPath, or None once a `cd` went somewhere the text does not say
    (`cd "$DIR"`), which is not the same as staying put. States are values: every move returns
    a new one, so a set of them is the set of shells the script may be in.
    """

    here: PurePosixPath | None
    previous: PurePosixPath | None = None
    stack: tuple[PurePosixPath | None, ...] = ()
    errexit: bool = False
    cdpath: bool = False

    def copy(self) -> Dirs:
        return self

    def _to(self, arg: Word | None) -> PurePosixPath | None:
        if arg is None or arg.expands:
            return None  # `$HOME`, or a directory the text does not name
        value = arg.value
        if value.startswith("~") and not arg.quoted:
            return None
        if value.startswith("/"):
            return _norm(PurePosixPath(value))
        if self.here is None:
            return None
        return _norm(self.here / value)

    def moves(self, words: list[Word]) -> list[Dirs] | None:
        """Where `cd`, `pushd` or `popd` in WORDS may take the shell when it succeeds; None when
        WORDS is none of them. A relative `cd` after the script set CDPATH, and a `cd` to a
        glob, are unknown.
        """
        if not words:
            return None
        name = words[0].value
        # Options are dropped; `-` (the previous directory) and `+N`/`-N` (a stack entry) are not
        # options.
        args = [
            w
            for w in words[1:]
            if w.value == "-" or not w.value.startswith("-") or w.value[1:].isdigit()
        ]
        if name == "cd":
            if args and args[0].value == "-":
                return [replace(self, here=self.previous, previous=self.here)]
            return [
                replace(self, here=t, previous=self.here)
                for t in self._targets(args[0] if args else None)
            ]
        if name == "pushd":
            if not args:
                if not self.stack:
                    return [self]
                return [
                    replace(
                        self,
                        here=self.stack[-1],
                        previous=self.here,
                        stack=(*self.stack[:-1], self.here),
                    )
                ]
            if args[0].value[:1] in "+-" and args[0].value[1:].isdigit():
                return [replace(self, here=None, previous=self.here)]
            return [
                replace(self, here=t, previous=self.here, stack=(*self.stack, self.here))
                for t in self._targets(args[0])
            ]
        if name == "popd":
            if not self.stack:
                return [self]
            return [replace(self, here=self.stack[-1], previous=self.here, stack=self.stack[:-1])]
        return None

    def _targets(self, arg: Word | None) -> list[PurePosixPath | None]:
        to = self._to(arg)
        if arg is not None and arg.glob and not arg.expands:
            return [None]  # `cd mig*`: only the filesystem knows
        if arg is None or arg.expands or to is None:
            return [to]
        value = arg.value
        if value.startswith(("/", "./", "../", "~")) or value in (".", ".."):
            return [to]
        return [to, None] if self.cdpath else [to]


def _norm(path: PurePosixPath) -> PurePosixPath:
    parts: list[str] = []
    for part in path.parts:
        if part == "..":
            if parts and parts[-1] not in ("/", ".."):
                parts.pop()
            elif not parts:
                parts.append("..")
        elif part != ".":
            parts.append(part)
    return PurePosixPath(*parts) if parts else PurePosixPath(".")


def strip_prefixes(words: list[Word]) -> list[Word]:
    """WORDS without a leading `command` or `builtin`, which run the builtin they name."""
    while (
        len(words) > 1
        and words[0].value in ("command", "builtin")
        and not words[0].expands
        and not words[1].value.startswith("-")
    ):
        words = words[1:]
    return words


def inner_script(cmd: Simple, cache: dict[Any, Any]) -> CommandList | None:
    """The parsed script of `sh -c SCRIPT` or `env -S STRING`, once per command, or None.

    Cached by the command's identity, so every reader of one tree sees the same inner commands:
    `tools/pipeline_runs.py` asks whether a given command is the one that failed, and a second
    parse would hand it a twin that never is.
    """
    key = ("c", id(cmd))
    if key not in cache:
        argv = [w.value for w in strip_prefixes(cmd.words)] if cmd.words else []
        inner = inner_command(argv) or inner_command(unwrap(argv, None)[0]) if argv else None
        try:
            cache[key] = (cmd, parse(inner[1]) if inner is not None else None)
        # why: a script handed to `sh -c` that does not parse runs nothing this can name.
        except ShellSyntax:
            cache[key] = (cmd, None)
    parsed: CommandList | None = cache[key][1]
    return parsed


def trap_handler(word: Word, cache: dict[Any, Any]) -> CommandList | None:
    """The parsed handler of `trap WORD SIG`, once per word, or None when it does not parse.

    Cached by the word's identity for the reason `inner_script` is."""
    key = ("t", id(word))
    if key not in cache:
        try:
            cache[key] = (word, parse(word.value))
        # why: a handler that does not parse runs nothing this can name; callers say so.
        except ShellSyntax:
            cache[key] = (word, None)
    parsed: CommandList | None = cache[key][1]
    return parsed


def trap_handlers(words: list[Word], cache: dict[Any, Any]) -> list[CommandList]:
    """The parsed handlers `trap` sets in WORDS (its argv, prefixes stripped), literal ones only:
    a handler from an expansion is a word nobody can read here."""
    words = strip_prefixes(words)
    if not words or words[0].value != "trap" or words[0].expands:
        return []
    args = words[1:]
    if args[:1] and args[0].value == "--":
        args = args[1:]
    if len(args) < 2 or args[0].expands or args[0].value in ("-", "-p", "-l", "-P", ""):
        return []
    tree = trap_handler(args[0], cache)
    return [tree] if tree is not None else []


def _substitution_texts(raw: str, double: bool = False) -> list[str]:
    """The scripts of the command substitutions in RAW, a word as written or a heredoc body.

    DOUBLE reads RAW as the inside of double quotes, where a single quote is a character.
    `$((` opens an arithmetic expansion, whose own substitutions are found inside it.
    """
    if raw[:2] in ("<(", ">(") and raw.endswith(")"):
        return [raw[2:-1]]
    out: list[str] = []
    i, n, in_double = 0, len(raw), double
    while i < n:
        c = raw[i]
        if c == "\\":
            i += 2
            continue
        if c == "'" and not in_double:
            k = raw.find("'", i + 1)
            i = n if k < 0 else k + 1
            continue
        if c == '"' and not double:
            in_double = not in_double
            i += 1
            continue
        if raw.startswith("$((", i):
            i += 3
            continue
        if raw.startswith("$(", i):
            k = _scan_balanced(raw, i + 1, "(", ")")
            out.append(raw[i + 2 : k - 1])
            i = k
            continue
        if c == "`":
            k = _backquote_end(raw, i)
            out.append(re.sub(r"\\([`$\\])", r"\1", raw[i + 1 : k - 1]))
            i = k
            continue
        i += 1
    return out


def substitutions(
    word: Word, cache: dict[Any, Any], body: bool = False
) -> list[CommandList | None]:
    """The parsed command substitutions of WORD (or of its heredoc BODY), once per word.

    None stands for one that does not parse, which a reader reports as `Unread.SUBSTITUTION`.
    """
    key = ("s", id(word), body)
    if key not in cache:
        if body:
            texts = _substitution_texts(word.body or "", True) if not word.quoted else []
        else:
            texts = _substitution_texts(word.raw) if word.expands else []
        trees: list[CommandList | None] = []
        for text in texts:
            try:
                trees.append(parse(text))
            # why: reported by the reader as unread, by name, rather than guessed.
            except ShellSyntax:
                trees.append(None)
        cache[key] = (word, trees)
    cached: list[CommandList | None] = cache[key][1]
    return cached


MAX_EXPANSION = 256
_PIECE_SPLIT = re.compile(r"""[\s'"`;|&<>(){}=:,$\\]+""")


def brace_expand(text: str) -> list[str]:
    """TEXT with its brace expansions written out, `a{b,c}d` as `abd acd` and `{1..3}` as
    `1 2 3`, up to MAX_EXPANSION results; a brace that expands nothing stays as written."""
    m = re.search(r"\{([^{}]*)\}", text)
    if m is None:
        return [text]
    inner = m.group(1)
    seq = re.fullmatch(r"(-?\d+)\.\.(-?\d+)", inner) or re.fullmatch(
        r"([a-zA-Z])\.\.([a-zA-Z])", inner
    )
    if seq:
        a, b = seq.group(1), seq.group(2)
        if a.lstrip("-").isdigit():
            lo, hi = int(a), int(b)
            step = 1 if hi >= lo else -1
            options = [str(k) for k in range(lo, hi + step, step)][:MAX_EXPANSION]
        else:
            step = 1 if ord(b) >= ord(a) else -1
            options = [chr(k) for k in range(ord(a), ord(b) + step, step)]
    elif "," in inner:
        options = inner.split(",")
    else:
        head = text[: m.end()]
        return [head + rest for rest in brace_expand(text[m.end() :])][:MAX_EXPANSION]
    out: list[str] = []
    for option in options:
        for done in brace_expand(text[: m.start()] + option + text[m.end() :]):
            out.append(done)
            if len(out) >= MAX_EXPANSION:
                return out
    return out


def pieces(text: str) -> list[str]:
    """Every run of characters in TEXT that could be a path, braces expanded, for a reader that
    over-approximates what an unmodelled command names: split at quotes, operators, `=`, `:`
    (`git show HEAD:path`), `,` and `$`, and each path also from each of its `/` onwards."""
    out: dict[str, None] = {}
    for token in text.split():
        for expanded in brace_expand(token):
            for piece in _PIECE_SPLIT.split(expanded):
                piece = piece.strip()
                while piece:
                    out[piece] = None
                    cut = piece.find("/", 1)
                    piece = piece[cut + 1 :] if cut > 0 else ""
    return list(out)


def words_of(cmd: Command) -> list[Word]:
    """Every word of CMD itself, not of the commands inside it: what substitutions hang on."""
    out: list[Word] = []
    if isinstance(cmd, Simple):
        out += cmd.assigns + cmd.words
    elif isinstance(cmd, Loop):
        out += cmd.items
    elif isinstance(cmd, Case):
        out.append(cmd.subject)
    elif isinstance(cmd, UnreadCommand):
        out += cmd.words
    out += [r.target for r in getattr(cmd, "redirs", []) if r.target is not None]
    return out


def unread_in(cmd: Command) -> list[Unread]:
    """The unread grammar CMD itself carries, in its words or its own shape."""
    out = [w.unread for w in words_of(cmd) if w.unread is not None]
    if isinstance(cmd, UnreadCommand):
        out.insert(0, cmd.construct)
    if isinstance(cmd, Case) and cmd.fallthrough:
        out.append(Unread.CASE_FALLTHROUGH)
    return out


class Role(Enum):
    """What a command visited by `walk` is to the shell."""

    COMMAND = "command"
    CALL = "call of a function the script defines"
    COMPOUND = "compound command, yielded for its own words and redirections before its body"


Visited = Simple | UnreadCommand | Subshell | Group | If | Loop | Case
States = frozenset[Dirs]
# Past this many states, the walk forgets `cd -` and the pushd stack rather than grow: each
# `cd` that may fail doubles the states by their previous directory, and 64 is far past any
# command a session or a CI step writes (measured: the largest in the 8.11.10 attack had 8).
MAX_STATES = 64
# A loop whose states still grow after this many passes is left with its directory unknown.
LOOP_PASSES = 8
NO_STATES: States = frozenset()


class _Walker:
    """A MAY walk over every state the shell may be in (see `walk`)."""

    def __init__(self, cache: dict[Any, Any]) -> None:
        self.cache = cache
        self.funcs: dict[str, Command] = {}
        self.active: set[str] = set()
        self.visits: dict[int, tuple[Visited, set[Dirs], Role]] = {}
        self.returns: list[set[Dirs]] = []
        self.loops: list[tuple[set[Dirs], set[Dirs]]] = []

    def visit(self, node: Visited, states: States, role: Role) -> None:
        entry = self.visits.setdefault(id(node), (node, set(), role))
        entry[1].update(states)

    @staticmethod
    def bound(states: set[Dirs] | frozenset[Dirs]) -> States:
        if len(states) <= MAX_STATES:
            return frozenset(states)
        return frozenset(
            replace(s, previous=None, stack=tuple(None for _ in s.stack)) for s in states
        )

    def list(self, tree: CommandList, states: States, checked: bool) -> tuple[States, States]:
        """(the states the list may succeed in, those it may fail in). CHECKED: a condition,
        or a command whose failure errexit ignores."""
        last: tuple[States, States] = (states, NO_STATES)
        for andor, sep in tree.items:
            if sep == "&":
                self.andor(andor, states, True)  # a job: its own shell, status 0
                last = (states, NO_STATES)
                continue
            succ, fail_exempt, fail_last = self.andor(andor, states, checked)
            kept = fail_last if checked else frozenset(s for s in fail_last if not s.errexit)
            last = (succ, fail_exempt | kept)
            states = self.bound(succ | fail_exempt | kept)
        return last

    def andor(self, andor: AndOr, states: States, checked: bool) -> tuple[States, States, States]:
        """(may succeed, may fail where errexit does not act, may fail where it does)."""
        n = len(andor.pipelines)
        succ, fail = self.pipeline(andor.pipelines[0], states, checked or n > 1)
        exempt: States = NO_STATES
        for k, op in enumerate(andor.ops, 1):
            inner = checked or k < n - 1
            if op == "&&":
                exempt |= fail
                succ, fail = self.pipeline(andor.pipelines[k], succ, inner)
            else:
                skipped = succ
                succ, fail = self.pipeline(andor.pipelines[k], fail, inner)
                succ = succ | skipped
        if andor.pipelines[-1].bang:
            return succ, exempt | fail, NO_STATES
        return succ, exempt, fail

    def pipeline(self, p: Pipeline, states: States, checked: bool) -> tuple[States, States]:
        if len(p.commands) == 1:
            succ, fail = self.command(p.commands[0], states, checked or p.bang)
        else:
            for cmd in p.commands:  # each member is a subshell
                self.command(cmd, states, True)
            succ = fail = states
        return (fail, succ) if p.bang else (succ, fail)

    def subs(self, cmd: Command, states: States) -> None:
        """The commands of CMD's substitutions, each in a subshell, before CMD runs."""
        for word in words_of(cmd):
            pairs = [(t, word) for t in substitutions(word, self.cache)]
            if word.body is not None:
                pairs += [(t, word) for t in substitutions(word, self.cache, body=True)]
            for tree, owner in pairs:
                if tree is None:
                    self.visit(UnreadCommand(Unread.SUBSTITUTION, [owner]), states, Role.COMMAND)
                else:
                    self.list(tree, states, True)

    def command(self, cmd: Command, states: States, checked: bool) -> tuple[States, States]:
        self.subs(cmd, states)
        if isinstance(cmd, Simple):
            return self.simple(cmd, states, checked)
        if isinstance(cmd, FuncDef):
            if states:  # a path that reaches the definition
                self.funcs[cmd.name] = cmd.body
            return states, NO_STATES
        if isinstance(cmd, UnreadCommand):
            self.visit(cmd, states, Role.COMMAND)
            if isinstance(cmd.body, CommandList):
                self.list(cmd.body, states, True)
            elif cmd.body is not None:
                self.command(cmd.body, states, True)
            return states, states
        # `while read l; do ...; done < f` reads f: the redirection is the compound's.
        self.visit(cmd, states, Role.COMPOUND)
        if isinstance(cmd, Subshell):
            self.list(cmd.body, states, checked)
            return states, states
        if isinstance(cmd, Group):
            return self.list(cmd.body, states, checked)
        if isinstance(cmd, If):
            return self.if_(cmd, states, checked)
        if isinstance(cmd, Loop):
            return self.loop(cmd, states, checked)
        if isinstance(cmd, Case):
            succ: set[Dirs] = set(states)
            fail: set[Dirs] = set()  # no arm matched: status 0
            for arm in cmd.arms:
                s, f = self.list(arm, states, checked)
                succ |= s
                fail |= f
            return self.bound(succ), self.bound(fail)
        raise ShellSyntax(f"a command the walk does not know: {type(cmd).__name__}")

    def if_(self, cmd: If, states: States, checked: bool) -> tuple[States, States]:
        succ: set[Dirs] = set()
        fail: set[Dirs] = set()
        rest = states
        for cond, body in cmd.clauses:
            yes, no = self.list(cond, rest, True)
            s, f = self.list(body, yes, checked)
            succ |= s
            fail |= f
            rest = no
        if cmd.orelse is not None:
            s, f = self.list(cmd.orelse, rest, checked)
            succ |= s
            fail |= f
        else:
            succ |= rest  # no branch taken: status 0
        return self.bound(succ), self.bound(fail)

    def loop(self, cmd: Loop, states: States, checked: bool) -> tuple[States, States]:
        head: set[Dirs] = set(states)
        out: set[Dirs] = set()
        breaks: set[Dirs] = set()
        continues: set[Dirs] = set()
        self.loops.append((breaks, continues))
        try:
            for _ in range(LOOP_PASSES):
                if cmd.cond is not None:
                    yes, no = self.list(cmd.cond, frozenset(head), True)
                    into, leave = (yes, no) if cmd.kind == "while" else (no, yes)
                else:
                    into = leave = frozenset(head)
                out |= leave
                s, f = self.list(cmd.body, into, checked)
                grown = head | s | f | continues
                if grown == head:
                    break
                head = set(self.bound(grown))
            else:
                out |= {replace(s, here=None) for s in head}
        finally:
            self.loops.pop()
        out |= breaks
        return self.bound(out), self.bound(out)

    def simple(self, cmd: Simple, states: States, checked: bool) -> tuple[States, States]:
        name = cmd.words[0].value if cmd.words and not cmd.words[0].expands else None
        if name is not None and name in self.funcs:
            self.visit(cmd, states, Role.CALL)
            if name in self.active:
                return states, states
            self.active.add(name)
            self.returns.append(set())
            try:
                succ, fail = self.command(self.funcs[name], states, checked)
            finally:
                self.active.discard(name)
                returned = self.returns.pop()
            return self.bound(succ | returned), self.bound(fail | returned)
        self.visit(cmd, states, Role.COMMAND)
        if any(a.value.startswith("CDPATH=") for a in cmd.assigns) or (
            name in ("export", "declare", "typeset", "local", "readonly")
            and any(w.value.startswith("CDPATH=") for w in cmd.words[1:])
        ):
            states = frozenset(replace(s, cdpath=True) for s in states)
        words = strip_prefixes(cmd.words)
        argv = [w.value for w in words]
        for handler in trap_handlers(cmd.words, self.cache):
            self.list(handler, states, True)  # runs later; its commands are the script's
        sub = inner_script(cmd, self.cache) if cmd.words else None
        if sub is not None:
            inner = inner_flags(unwrap(cmd.argv, None)[0])
            self.list(sub, frozenset(replace(s, errexit="e" in inner) for s in states), False)
            return states, states
        if not words or words[0].expands:
            return (states, NO_STATES) if not words else (states, states)
        moved = [s.moves(words) for s in states]
        if moved and moved[0] is not None:
            return self.bound({m for ms in moved if ms is not None for m in ms}), states
        builtin = builtin_of(words[0])
        if builtin in (Builtin.TRUE, Builtin.COLON):
            return states, NO_STATES
        if builtin is Builtin.FALSE:
            return NO_STATES, states
        if builtin is Builtin.EXIT:
            return NO_STATES, NO_STATES
        if builtin is Builtin.EXEC:
            rest = [a for a in argv[1:] if not a.startswith("-")]
            return (NO_STATES, NO_STATES) if rest else (states, states)
        if builtin is Builtin.RETURN and self.returns:
            self.returns[-1].update(states)
            return NO_STATES, NO_STATES
        if builtin in (Builtin.BREAK, Builtin.CONTINUE) and self.loops:
            self.loops[-1][0 if builtin is Builtin.BREAK else 1].update(states)
            return NO_STATES, NO_STATES
        if builtin is Builtin.SET:
            errexit = _errexit_after(argv[1:])
            if errexit is not None:
                states = frozenset(replace(s, errexit=errexit) for s in states)
            return states, NO_STATES
        return states, states


def _errexit_after(args: list[str]) -> bool | None:
    """What `set ARGS` leaves errexit at, or None when it does not touch it."""
    out = None
    for i, arg in enumerate(args):
        if arg in ("-", "--") or arg[:1] not in "-+":
            break
        if arg[1:] == "o" and i + 1 < len(args) and args[i + 1] == "errexit":
            out = arg[0] == "-"
        elif "o" not in arg[1:] and "e" in arg[1:]:
            out = arg[0] == "-"
    return out


def walk(
    tree: CommandList,
    start: Dirs | set[Dirs] | frozenset[Dirs],
    cache: dict[Any, Any] | None = None,
) -> list[tuple[Visited, States, Role]]:
    """Every command the script may run, in the order first met, with EVERY state the shell may
    be in when it runs it, and what it is. A MAY analysis: sound for "which directories may this
    command run in", never a claim that it runs.

    START is a `Dirs` or a set of them. The walk forks the states where the outcome is not
    known statically: a `cd`, `pushd` or `popd` may succeed (the shell moves) or fail (it stays);
    `&&` and `||` take each side's states; an `if`, `case` or loop merges the states of every
    branch, including none taken; a loop runs to a fixpoint; a function's body runs where it is
    called, with `return` leaving it in the states where it ran; `exit`, `exec CMD`, `break` and
    `continue` end their path. errexit is part of the state, turned by `set -e` and `set +e`
    with literal flags, and drops a path that failed where bash would exit; a condition, a
    command before `&&` or `||` and a negated pipeline do not exit, as in bash. A subshell, a
    member of a pipeline of more than one, a job, a substitution, a trap handler and a `sh -c`
    or `env -S` script run in their own shell: their moves stay inside them. A relative `cd`
    after the script sets CDPATH has an unknown target, and so has `cd` with no operand or to
    `~`: the walk does not know `$HOME`.

    What it does not follow: a status the text does not decide (it takes both), a directory from
    an expansion (None), a glob in a `cd` argument, and `cd -P`/`-L` symlink resolution (paths
    are normalised as text, as bash does by default).
    """
    states = frozenset(start) if isinstance(start, (set, frozenset)) else frozenset([start])
    walker = _Walker({} if cache is None else cache)
    walker.list(tree, states, False)
    return [(node, frozenset(seen), role) for node, seen, role in walker.visits.values()]


def _show(tree: object, depth: int = 0) -> None:
    pad = "  " * depth
    if isinstance(tree, CommandList):
        for andor, sep in tree.items:
            print(f"{pad}and-or (ends {sep!r})")
            _show(andor, depth + 1)
    elif isinstance(tree, AndOr):
        for i, p in enumerate(tree.pipelines):
            if i:
                print(f"{pad}{tree.ops[i - 1]}")
            _show(p, depth)
    elif isinstance(tree, Pipeline):
        print(f"{pad}pipeline{' !' if tree.bang else ''}")
        for c in tree.commands:
            _show(c, depth + 1)
    elif isinstance(tree, Simple):
        print(
            f"{pad}simple {tree.argv} redirs={[(r.op, str(r.target)) for r in tree.redirs]}"
            + "".join(f" UNREAD({u.value})" for u in unread_in(tree))
        )
    else:
        extra = f" UNREAD({tree.construct.value})" if isinstance(tree, UnreadCommand) else ""
        print(f"{pad}{type(tree).__name__}{extra}")
        for name in ("body", "orelse", "cond"):
            sub = getattr(tree, name, None)
            if sub is not None:
                _show(sub, depth + 1)
        for cond, body in getattr(tree, "clauses", []):
            _show(cond, depth + 1)
            _show(body, depth + 1)
        for arm in getattr(tree, "arms", []):
            _show(arm, depth + 1)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print((__doc__ or "").split("\n\n")[-1].strip(), file=sys.stderr)
        sys.exit(2)
    _show(parse(sys.argv[1]))
