"""Shell command and git working-tree file analysis for ``files.of_command``
and ``files.tree``.

Standard library only. Imported lazily by :mod:`agent_harness_adapters.files`
so non-shell hook calls do not pay its import cost.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import unicodedata
from collections.abc import Callable
from enum import Enum, auto
from pathlib import Path, PurePosixPath
from typing import Any

from agent_harness_adapters import _shell_syntax as sh

WRITES_ALL = frozenset({"tee", "touch"})
WRITES_LAST = frozenset({"cp", "mv", "install"})
GIT_TIMEOUT = 3


class Effect(Enum):
    """What a command does to the files this analyzer follows."""

    DIRECTORY = auto()
    PREFIX = auto()
    OPERANDS = auto()
    NOTHING = auto()
    UNMODELLED = auto()


def _effects() -> dict[sh.Builtin, Effect]:
    """What each builtin does to the files this analyzer follows."""
    builtin_cls = sh.Builtin
    table: dict[sh.Builtin, Effect] = {
        builtin_cls.CD: Effect.DIRECTORY,
        builtin_cls.PUSHD: Effect.DIRECTORY,
        builtin_cls.POPD: Effect.DIRECTORY,
        builtin_cls.COMMAND: Effect.PREFIX,
        builtin_cls.BUILTIN: Effect.PREFIX,
        builtin_cls.EXEC: Effect.PREFIX,
        builtin_cls.TIME: Effect.PREFIX,
        **{
            b: Effect.UNMODELLED
            for b in (
                builtin_cls.SOURCE,
                builtin_cls.DOT,
                builtin_cls.EVAL,
                builtin_cls.TRAP,
                builtin_cls.ALIAS,
                builtin_cls.ENABLE,
                builtin_cls.SHOPT,
                builtin_cls.FC,
            )
        },
        **{
            b: Effect.OPERANDS
            for b in (
                builtin_cls.READ,
                builtin_cls.MAPFILE,
                builtin_cls.READARRAY,
                builtin_cls.HISTORY,
                builtin_cls.BIND,
            )
        },
        **{
            b: Effect.NOTHING
            for b in (
                builtin_cls.ARITHMETIC,
                builtin_cls.BG,
                builtin_cls.BRACKET,
                builtin_cls.BREAK,
                builtin_cls.CALLER,
                builtin_cls.COLON,
                builtin_cls.COMPGEN,
                builtin_cls.COMPLETE,
                builtin_cls.COMPOPT,
                builtin_cls.CONTINUE,
                builtin_cls.DECLARE,
                builtin_cls.DIRS,
                builtin_cls.DISOWN,
                builtin_cls.DOUBLE_BRACKET,
                builtin_cls.ECHO,
                builtin_cls.EXIT,
                builtin_cls.EXPORT,
                builtin_cls.FALSE,
                builtin_cls.FG,
                builtin_cls.GETOPTS,
                builtin_cls.HASH,
                builtin_cls.HELP,
                builtin_cls.JOBS,
                builtin_cls.KILL,
                builtin_cls.LET,
                builtin_cls.LOCAL,
                builtin_cls.LOGOUT,
                builtin_cls.PRINTF,
                builtin_cls.PWD,
                builtin_cls.READONLY,
                builtin_cls.RETURN,
                builtin_cls.SET,
                builtin_cls.SHIFT,
                builtin_cls.SUSPEND,
                builtin_cls.TEST,
                builtin_cls.TIMES,
                builtin_cls.TRUE,
                builtin_cls.TYPE,
                builtin_cls.TYPESET,
                builtin_cls.ULIMIT,
                builtin_cls.UMASK,
                builtin_cls.UNALIAS,
                builtin_cls.UNSET,
                builtin_cls.WAIT,
            )
        },
    }
    sh.check_total(table, builtin_cls, "agent_harness_adapters._shell_files")
    return table


_EFFECTS = _effects()

FILE_OPERANDS = frozenset(
    {
        "cat",
        "tac",
        "head",
        "tail",
        "less",
        "more",
        "nl",
        "wc",
        "sort",
        "uniq",
        "cut",
        "paste",
        "join",
        "comm",
        "cmp",
        "diff",
        "diff3",
        "sdiff",
        "od",
        "xxd",
        "hexdump",
        "strings",
        "file",
        "stat",
        "du",
        "ls",
        "tree",
        "grep",
        "egrep",
        "fgrep",
        "rg",
        "ag",
        "jq",
        "yq",
        "column",
        "fold",
        "fmt",
        "expand",
        "unexpand",
        "iconv",
        "base64",
        "sha1sum",
        "sha256sum",
        "sha512sum",
        "md5sum",
        "cksum",
        "b2sum",
        "cp",
        "mv",
        "install",
        "ln",
        "rm",
        "rmdir",
        "mkdir",
        "touch",
        "tee",
        "chmod",
        "chown",
        "chgrp",
        "truncate",
        "readlink",
        "realpath",
        "basename",
        "dirname",
        "echo",
        "printf",
        "find",
        "bat",
        "batcat",
        "shuf",
        "rev",
        "split",
        "csplit",
        "true",
        "false",
        "test",
        "[",
        "sleep",
        "date",
        "pwd",
        "whoami",
        "uname",
        "env",
        "which",
        "seq",
        "yes",
        "tr",
        "clear",
        "mktemp",
        "ack",
    }
)

LISTERS = frozenset(
    {
        "ls",
        "tree",
        "du",
        "stat",
        "file",
        "find",
        "mkdir",
        "rmdir",
        "touch",
        "chmod",
        "chown",
        "chgrp",
        "readlink",
        "realpath",
        "basename",
        "dirname",
        "test",
        "[",
        "rm",
        "ln",
        "pwd",
        "true",
        "false",
        "sleep",
        "date",
        "whoami",
        "uname",
        "which",
        "echo",
        "printf",
        "mktemp",
        "seq",
        "yes",
        "clear",
    }
)

NAMES_FROM_INPUT = frozenset({"xargs", "parallel"})
RECURSIVE_ALWAYS = frozenset({"rg", "ag", "ack"})
RECURSIVE_WITH = frozenset({"grep", "egrep", "fgrep"})
FILE_LISTS = frozenset({"--files0-from", "--files-from", "--file-list"})
FILE_LIST_BYTES = 1_000_000
MAGIC = re.compile(r"^/+(proc/+[^/]+/+(cwd|root)|proc/+[^/]+/+fd/+\d+|dev/+fd/+\d+)(/+|$|(?=\*\*))")
FIND_ACTIONS = frozenset(
    {
        "-exec",
        "-execdir",
        "-ok",
        "-okdir",
        "-delete",
        "-fprint",
        "-fprint0",
        "-fprintf",
        "-fls",
    }
)
PIECE_SPLIT = re.compile(r"""[\s'"`;|&<>(){}=:,$\\]+""")
LISTING_BOUND = 200_000
POSIX_CLASSES = {
    "alpha": r"[^\W\d_]",
    "alnum": r"[^\W_]",
    "digit": r"[0-9]",
    "xdigit": r"[0-9A-Fa-f]",
    "upper": r"(?-i:[^\W\d_a-zß-ÿ])",
    "lower": r"(?-i:[^\W\d_A-ZÀ-Þ])",
    "space": r"\s",
    "blank": r"[ \t]",
    "punct": r"[!-/:-@\[-`{-~]",
    "cntrl": r"[\x00-\x1f\x7f]",
    "print": r"[^\x00-\x1f\x7f]",
    "graph": r"[^\x00-\x20\x7f]",
    "word": r"\w",
}
STDIN_PATHS = frozenset({"/dev/stdin", "/dev/fd/0", "/proc/self/fd/0", "-"})
EXPANSION = "**"


def glob_regex(pattern: str, folded: bool = False) -> str:
    """The regular expression bash matches ``pattern`` with, unanchored."""
    out: list[str] = []
    i, n = 0, len(pattern)
    while i < n:
        c = pattern[i]
        if c == "\\":
            out.append(re.escape(pattern[i + 1 : i + 2]))
            i += 2
        elif c == "*":
            j = i
            while j < n and pattern[j] == "*":
                j += 1
            out.append(".*" if j - i > 1 else "[^/]*")
            i = j
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "[":
            found = _bracket(pattern, i, folded)
            if found is None:
                out.append(re.escape(c))
                i += 1
            else:
                out.append(found[0])
                i = found[1]
        else:
            out.append(re.escape(c))
            i += 1
    return "".join(out)


def _bracket(pattern: str, i: int, folded: bool = False) -> tuple[str, int] | None:
    j = i + 1
    negate = j < len(pattern) and pattern[j] in "!^"
    j += negate
    items: list[str] = []
    first = True
    while j < len(pattern):
        c = pattern[j]
        if c == "]" and not first:
            alternatives = "|".join(items) or "(?!)"
            regex = f"(?!{alternatives})[^/]" if negate else f"(?:{alternatives})"
            return regex, j + 1
        first = False
        if c == "[" and pattern[j + 1 : j + 2] in (":", "=", "."):
            kind = pattern[j + 1]
            end = pattern.find(kind + "]", j + 2)
            if end < 0:
                return None
            name = pattern[j + 2 : end]
            if kind == ":":
                if folded and name in ("upper", "lower"):
                    name = "alpha"
                items.append(POSIX_CLASSES.get(name, "(?!)"))
            else:
                items.append(re.escape(name))
            j = end + 2
            continue
        if c == "\\" and j + 1 < len(pattern):
            c = pattern[j + 1]
            j += 1
        if pattern[j + 1 : j + 2] == "-" and pattern[j + 2 : j + 3] not in ("", "]"):
            hi = pattern[j + 2]
            k = j + 2
            if hi == "\\" and j + 3 < len(pattern):
                hi, k = pattern[j + 3], j + 3
            if c <= hi:
                items.append(f"[{re.escape(c)}-{re.escape(hi)}]")
            j = k + 1
            continue
        if c != "/":
            items.append(re.escape(c))
        j += 1
    return None


class Tree:
    """Files of the repository/directory tree matched by path suffix."""

    def __init__(self, root: Path, folded: bool | None = None, above: Path | None = None) -> None:
        self.root = root.resolve()
        files, self.complete = _listing(self.root)
        self.folded = _folds_case(self.root, files) if folded is None else folded
        self.norm: Callable[[str], str] = (
            (lambda text: unicodedata.normalize("NFC", text))
            if self.folded
            else (lambda text: text)
        )
        self.fold: Callable[[str], str] = (
            (lambda text: self.norm(text).casefold()) if self.folded else (lambda text: text)
        )
        self.above = [[self.fold(part) for part in self.root.parts[1:]]]
        written = Path(os.path.abspath(above if above is not None else root))
        if written != self.root:
            self.above.append([self.fold(part) for part in written.parts[1:]])
        self.opens: dict[str, str] = {f: f for f in files}
        self.links: set[str] = set()
        for f in files:
            link = self.root / f
            if not link.is_symlink():
                continue
            try:
                target = link.resolve()
                rel = target.relative_to(self.root).as_posix()
            except (OSError, ValueError, RuntimeError):
                continue
            if target.is_dir():
                self.links.add(self.fold(f.rsplit("/", 1)[-1]))
                inside = "" if rel == "." else rel + "/"
                self.opens.update(
                    {f + "/" + g[len(inside) :]: g for g in files if g.startswith(inside)}
                )
            else:
                self.opens[f] = rel
        self.by_name: dict[str, list[str]] = {}
        directories: set[str] = set()
        for name in self.opens:
            parts = name.split("/")
            self.by_name.setdefault(self.fold(parts[-1]), []).append(name)
            directories.update("/".join(parts[:k]) for k in range(1, len(parts)))
        self.dirs: dict[str, list[str]] = {}
        for d in sorted(directories):
            self.dirs.setdefault(self.fold(d.rsplit("/", 1)[-1]), []).append(d)

    def everything(self) -> set[str]:
        return set(self.opens.values())

    def under(self, directory: str) -> set[str]:
        prefix = self.fold(directory) + "/"
        return {f for n, f in self.opens.items() if self.fold(n).startswith(prefix)}

    def inside(self, path: str) -> str | None:
        parts = PurePosixPath(os.path.realpath(path)).parts[1:]
        mine = self.root.parts[1:]
        if len(parts) < len(mine) or any(
            self.fold(a) != self.fold(b) for a, b in zip(parts, mine, strict=False)
        ):
            return None
        return "/".join(parts[len(mine) :]) or "."

    def suffix(self, word: str) -> str | None:
        if word.startswith("/"):
            return None
        parts = word.split("/")
        if ".." in parts:
            parts = parts[len(parts) - parts[::-1].index("..") :]
        return "/".join(p for p in parts if p not in ("", "."))

    def tails(self, tail: str, same: Callable[[str, str], bool]) -> tuple[set[str], set[str]]:
        parts = tail.split("/")
        suffixes, anchored = {tail}, set()
        for above in self.above:
            for k in range(1, min(len(above), len(parts)) + 1):
                if all(same(part, name) for part, name in zip(parts[:k], above[-k:], strict=True)):
                    anchored.add("/".join(parts[k:]))
        for t in list(suffixes | anchored):
            pieces = t.split("/")
            cut = [i for i, part in enumerate(pieces[:-1]) if self.fold(part) in self.links]
            if cut:
                suffixes.add("/".join(pieces[cut[-1] + 1 :]))
        return suffixes, anchored

    def named(self, word: str, directories: bool, operand: bool = False) -> set[str]:
        if not word or "\0" in word:
            return set()
        tail = self.suffix(word)
        if tail is None:
            rel = self.inside(word)
            if rel is None:
                return set()
            if rel == ".":
                return self.everything() if directories else set()
            key = self.fold(rel)
            out = {f for n, f in self.opens.items() if self.fold(n) == key}
            return out | (self.under(rel) if directories else set())
        if not tail:
            return self.everything() if directories else set()
        suffixes, anchored = self.tails(tail, lambda a, b: self.fold(a) == b)
        if "" in anchored:
            if directories and (operand or "/" in word.strip("/")):
                return self.everything()
            anchored.discard("")
        matched: set[str] = set()
        for t in suffixes | anchored:
            key = self.fold(t)
            last = key.rsplit("/", 1)[-1]
            exact = t in anchored and t not in suffixes

            def _fits(n: str, *, _key: str = key, _exact: bool = exact) -> bool:
                folded = self.fold(n)
                return folded == _key if _exact else (folded == _key or folded.endswith("/" + _key))

            matched |= {self.opens[n] for n in self.by_name.get(last, ()) if _fits(n)}
            if directories:
                for d in self.dirs.get(last, ()):
                    if _fits(d):
                        matched |= self.under(d)
        return matched

    def matching(self, pattern: str, directories: bool, operand: bool = False) -> set[str]:
        if not pattern.strip("*/"):
            return self.everything() if directories else set()
        flags = re.IGNORECASE if self.folded else 0
        pattern = self.norm(pattern)
        if pattern.startswith("/"):
            parts = pattern.split("/")
            k = next((i for i, part in enumerate(parts) if wildcard(part)), len(parts))
            rel = self.inside("/".join(parts[:k]) or "/")
            if rel is None:
                return set()
            rest = "/".join(parts[k:])
            suffixes: set[str] = set()
            anchored: set[str] = {rest if rel == "." else f"{_escaped(rel)}/{rest}"}
        else:
            tail = re.sub(r"^(\*+/+)+", "", self.suffix(pattern) or "")
            if not tail.strip("*/"):
                return self.everything() if directories else set()
            suffixes, anchored = self.tails(
                tail, lambda a, b: re.fullmatch(glob_regex(a, self.folded), b, flags) is not None
            )
            if "" in anchored:
                if directories and (operand or "/" in pattern.strip("/")):
                    return self.everything()
                anchored.discard("")
        compiled = [
            re.compile("(?:.*/)?" + glob_regex(p, self.folded) + r"\Z", flags) for p in suffixes
        ]
        compiled += [re.compile(glob_regex(p, self.folded) + r"\Z", flags) for p in anchored]
        names = [n for n in self.opens if any(c.match(self.norm(n)) for c in compiled)]
        matched = {self.opens[n] for n in names}
        if directories:
            dirs = [
                d
                for ds in self.dirs.values()
                for d in ds
                if any(c.match(self.norm(d)) for c in compiled)
            ]
            for d in dirs:
                matched |= self.under(d)
        return matched

    def word(self, text: str, glob: bool, directories: bool, operand: bool = False) -> set[str]:
        out: set[str] = set()
        variants = sorted(set(readings(text))) if glob else [text]
        for t0 in (b for v in variants for b in sh.brace_expand(v)):
            texts = [t0]
            if t0.startswith("~"):
                texts = [os.path.expanduser(t0), t0.partition("/")[2]]
            elif MAGIC.match(t0):
                texts = [MAGIC.sub("", t0)]
            for t in texts:
                if glob and wildcard(t):
                    out |= self.matching(t, directories, operand)
                elif t:
                    out |= self.named(_unescaped(t) if glob else t, directories, operand)
        return out

    def of(self, word: sh.Word, directories: bool, operand: bool = False) -> set[str]:
        return self.word(
            _pattern(word) if word.glob else word.value, word.glob, directories, operand
        )


def _pattern(word: sh.Word) -> str:
    return word.pattern or word.value


def _escaped(literal: str) -> str:
    return "".join("\\" + c if c in "\\*?[]" else c for c in literal)


def _unescaped(pattern: str) -> str:
    return re.sub(r"\\(.)", r"\1", pattern)


def _folds_case(root: Path, files: list[str]) -> bool:
    listed = set(files)
    for f in files:
        swapped = f.swapcase()
        if swapped == f or swapped in listed:
            continue
        try:
            mine, other = os.lstat(root / f), os.lstat(root / swapped)
        except OSError:
            return False
        return (mine.st_dev, mine.st_ino) == (other.st_dev, other.st_ino)
    return False


def _pieces(text: str) -> list[str]:
    out: dict[str, None] = {}
    for token in text.split():
        for expanded in sh.brace_expand(token):
            for piece in PIECE_SPLIT.split(expanded):
                if piece:
                    out[piece] = None
    return list(out)


def _commands(tree: Any, cache: dict[str, Any], out: list[Any]) -> list[Any]:
    if tree is None:
        return out
    if isinstance(tree, sh.CommandList):
        for andor, _ in tree.items:
            _commands(andor, cache, out)
    elif isinstance(tree, sh.AndOr):
        for pipeline in tree.pipelines:
            _commands(pipeline, cache, out)
    elif isinstance(tree, sh.Pipeline):
        before = None
        for command in tree.commands:
            _commands(command, cache, out)
            for script in _stdin_scripts(command, before):
                try:
                    _commands(sh.parse(script), cache, out)
                except sh.ShellSyntax:
                    out.append(sh.Word(script, script))
            before = command
    elif isinstance(tree, sh.FuncDef):
        _commands(tree.body, cache, out)
    else:
        out.append(tree)
        for word in sh.words_of(tree):
            for sub in sh.substitutions(word, cache):
                _commands(sub if sub is not None else word, cache, out)
            if word.body is not None:
                for sub in sh.substitutions(word, cache, body=True):
                    _commands(sub if sub is not None else word, cache, out)
        if isinstance(tree, sh.Simple) and tree.words:
            _commands(sh.inner_script(tree, cache), cache, out)
            for handler in sh.trap_handlers(tree.words, cache):
                _commands(handler, cache, out)
        for child in (
            getattr(tree, "body", None),
            getattr(tree, "cond", None),
            getattr(tree, "orelse", None),
        ):
            _commands(child, cache, out)
        for cond, body in getattr(tree, "clauses", []):
            _commands(cond, cache, out)
            _commands(body, cache, out)
        for arm in getattr(tree, "arms", []):
            _commands(arm, cache, out)
    return out


def _stdin_scripts(command: Any, before: Any) -> list[str]:
    if not isinstance(command, sh.Simple) or not command.words:
        return []
    argv = sh.unwrap([w.value for w in command.words], None)[0]
    if not argv:
        return []
    name = PurePosixPath(argv[0]).name
    if name in sh.SHELLS:
        operands = [a for a in argv[1:] if not a.startswith(("-", "+"))]
        if sh.inner_command(argv) is not None or (operands and "-s" not in argv[1:]):
            return []
    elif not (argv[0] in (".", "source") and len(argv) > 1 and argv[1] in STDIN_PATHS):
        return []
    texts = _fed(command)
    if isinstance(before, sh.Simple) and before.words:
        fed = sh.unwrap([w.value for w in before.words], None)[0]
        if fed and PurePosixPath(fed[0]).name == "echo":
            args = fed[1:]
            while args and re.fullmatch(r"-[neE]+", args[0]):
                args = args[1:]
            texts += [" ".join(args), sh.ansi_c(" ".join(args))]
        elif fed and PurePosixPath(fed[0]).name == "printf" and len(fed) > 1:
            texts.append(_printf(fed[1:]))
        else:
            texts += _fed(before)
    return [t for t in texts if t.strip()]


def _printf(args: list[str]) -> str:
    rest = list(args[1:])

    def conversion(m: re.Match[str]) -> str:
        if m.group(0) == "%%":
            return "%"
        value = rest.pop(0) if rest else ""
        return sh.ansi_c(value) if m.group(0).endswith("b") else value

    text = re.sub(r"%%|%[-#0 +]*\d*(?:\.\d+)?[a-zA-Z]", conversion, sh.ansi_c(args[0]))
    return "\n".join([text, *rest])


def _fed(command: Any) -> list[str]:
    out: list[str] = []
    for r in command.redirs:
        if r.target is None:
            continue
        if r.op in ("<<", "<<-") and r.target.body:
            out.append(r.target.body)
        elif r.op == "<<<":
            out.append(r.target.value)
    return out


def shell_files(command: str, root: Path) -> tuple[list[tuple[Path, bool]], list[str]]:
    """Return files under ``root`` that ``command`` may touch, plus unmodelled notes."""
    unmodelled: list[str] = []
    found: dict[str, bool] = {}
    cache: dict[str, Any] = {}
    tree_files: list[Tree] = []

    def files() -> Tree:
        if not tree_files:
            tree_files.append(Tree(root))
            if not tree_files[0].complete:
                unmodelled.append(
                    f"the tree has more than {LISTING_BOUND} files; words matched the first ones"
                )
        return tree_files[0]

    def add(names: set[str], written: bool) -> None:
        for name in names:
            found[name] = found.get(name, False) or written

    def pieces_of(text: str, written: bool, directories: bool) -> None:
        for piece in _pieces(text):
            add(files().word(piece, True, directories), written)

    try:
        tree = sh.parse(command)
    except sh.ShellSyntax as exc:
        unmodelled.append(f"shell syntax the parser cannot read ({exc})")
        pieces_of(command, True, True)
        return _rooted(root, found), list(dict.fromkeys(unmodelled))

    nodes = _commands(tree, cache, [])
    funcs = {n.name for n in _funcdefs(tree)}
    loops: dict[str, list[sh.Word]] = {}
    for n in nodes:
        if isinstance(n, sh.Loop) and n.kind == "for" and n.var:
            loops.setdefault(n.var, []).extend(n.items or [])
    assigned: dict[str, list[str]] = {}
    for n in nodes:
        for a in getattr(n, "assigns", []):
            var, _, value = a.value.partition("=")
            assigned.setdefault(var.rstrip("+"), []).append(value)

    def assigned_pieces(word: sh.Word) -> None:
        for var in re.findall(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)", word.value):
            for value in assigned.get(var, ()):
                pieces_of(value, True, True)

    def proc(pattern: str) -> None:
        if re.match(r"^/+(proc|dev/+fd)(/|$)", pattern) and not MAGIC.match(pattern):
            unmodelled.append("a path into /proc or /dev/fd built from an expansion")

    def expansion(
        word: sh.Word,
        written: bool,
        reads: bool,
        directories: bool = False,
        operand: bool = False,
    ) -> None:
        if any(g.strip("*/") for g in readings(_pattern(word))):
            proc(readings(_pattern(word))[0])
            add(files().word(_pattern(word), True, directories, operand), written)
            return
        m = re.fullmatch(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?", word.value)
        items = loops.get(m.group(1)) if m else None
        if items:
            for item in items:
                if item.expands:
                    expansion(item, written, reads, directories, operand)
                else:
                    add(files().of(item, directories, operand), written)
        elif reads:
            unmodelled.append("an operand whose value the text does not bound: every file")
            add(files().everything(), written)

    unread = False
    for node in nodes:
        if isinstance(node, sh.Word):
            unmodelled.append(sh.Unread.SUBSTITUTION.value)
            pieces_of(node.body if node.body is not None else node.raw, True, False)
            continue
        constructs = [u.value for u in sh.unread_in(node)]
        unmodelled += constructs
        unread = unread or bool(constructs)
        for r in getattr(node, "redirs", []):
            if (
                r.target is None
                or r.op in ("<<", "<<-", "<<<")
                or (r.op in ("<&", ">&") and (r.target.value.isdigit() or r.target.value == "-"))
            ):
                continue
            if r.target.expands:
                expansion(r.target, r.op in sh.WRITES, True)
            else:
                add(files().of(r.target, False), r.op in sh.WRITES)
        if not isinstance(node, sh.Simple):
            continue
        for a in node.assigns:
            _, _, value = a.value.partition("=")
            if value and not a.expands:
                add(files().named(value, False), False)
        if not node.words:
            continue
        argv = [w.value for w in node.words]
        at, _ = sh.unwrap_at(argv, None)
        if at >= len(node.words):
            continue
        words = node.words[at:]
        first = words[0]
        if first.expands and not first.arith:
            unmodelled.append("a command word from an expansion")
            _program_words(files, add, pieces_of, words, written=True)
            assigned_pieces(first)
            continue
        builtin = sh.builtin_of(first)
        name = PurePosixPath(first.value).name
        effect = _EFFECTS[builtin] if builtin is not None else None
        if effect in (Effect.DIRECTORY, Effect.PREFIX):
            continue
        if effect is Effect.NOTHING:
            for w in words[1:]:
                if "=" in w.value and not w.expands and not w.value.startswith("-"):
                    add(files().named(w.value.partition("=")[2], False), False)
            continue
        if builtin in (sh.Builtin.SOURCE, sh.Builtin.DOT) and len(words) > 1:
            add(files().word(_pattern(words[1]), True, False), False)
        if effect is Effect.UNMODELLED:
            unmodelled.append(f"builtin {first.value}")
            for w in words[1:]:
                pieces_of(w.value, True, True)
                assigned_pieces(w)
            continue
        if effect is None and first.value in funcs:
            _program_words(files, add, pieces_of, words, written=True)
            continue
        if effect is None and sh.inner_command([w.value for w in words]) is not None:
            if sh.inner_script(node, cache) is None:
                unmodelled.append(f"a script handed to {name} that does not parse")
                _program_words(files, add, pieces_of, words, written=True)
            continue
        if effect is None and name not in FILE_OPERANDS:
            unmodelled.append(f"program {name}")
            if name in NAMES_FROM_INPUT:
                unmodelled.append("an operand whose value the text does not bound: every file")
                add(files().everything(), True)
            _program_words(files, add, pieces_of, words, written=True)
            for r in node.redirs:
                if r.op in ("<<", "<<-") and r.target is not None and r.target.body:
                    pieces_of(r.target.body, True, False)
            continue
        if name == "find" and any(w.value in FIND_ACTIONS for w in words):
            unmodelled.append("find running a program on what it finds")
            _program_words(files, add, pieces_of, words, written=True)
            continue
        directories = name not in LISTERS
        for w in words[1:]:
            if w.expands:
                expansion(w, name in WRITES_ALL, directories, directories, True)
        touched_words, lists = _operand_words(name, words[1:])
        for word, written, parsed in touched_words:
            if not parsed:
                add(files().word(str(word), True, directories), written)
            elif isinstance(word, sh.Word) and not word.expands:
                add(files().of(word, directories, operand=True), written)
        for listed in lists:
            names = _file_list(listed, files())
            if names is None:
                unmodelled.append(f"a list of files {name} reads from {listed}")
                continue
            for n in names:
                add(files().named(n, False), False)
    if unread:
        pieces_of(command, True, True)
    return _rooted(root, found), list(dict.fromkeys(unmodelled))


def _funcdefs(tree: Any) -> list[Any]:
    out: list[Any] = []

    def visit(x: Any) -> None:
        if isinstance(x, sh.FuncDef):
            out.append(x)
            visit(x.body)
        elif isinstance(x, sh.CommandList):
            for andor, _ in x.items:
                visit(andor)
        elif isinstance(x, sh.AndOr):
            for p in x.pipelines:
                visit(p)
        elif isinstance(x, sh.Pipeline):
            for c in x.commands:
                visit(c)
        else:
            for child in (
                getattr(x, "body", None),
                getattr(x, "cond", None),
                getattr(x, "orelse", None),
            ):
                if child is not None:
                    visit(child)
            for cond, body in getattr(x, "clauses", []):
                visit(cond)
                visit(body)
            for arm in getattr(x, "arms", []):
                visit(arm)

    visit(tree)
    return out


def _program_words(
    files: Callable[[], Tree],
    add: Callable[[set[str], bool], None],
    pieces_of: Callable[[str, bool, bool], None],
    words: list[sh.Word],
    written: bool,
) -> None:
    skip = False
    for i, w in enumerate(words):
        if skip:
            skip = False
            continue
        if w.expands:
            if any(g.strip("*/") for g in readings(_pattern(w))):
                add(files().word(_pattern(w), True, False), written)
            pieces_of(w.value, written, False)
            continue
        value = _pattern(w) if w.glob else w.value
        if i == 0:
            if "/" in value:
                add(files().word(value, w.glob, False), written)
            continue
        opt, eq, val = value.partition("=")
        if value.startswith("-") and opt in sh.CHDIR_OPTIONS:
            skip = not eq
            continue
        add(files().word(value, w.glob, True), written)
        if value.startswith("--") and eq:
            add(files().word(val, w.glob, True), written)
        elif value.startswith("-") and not value.startswith("--") and len(value) > 2:
            add(files().word(value[2:], w.glob, False), written)
        pieces_of(value, written, False)


def _rooted(root: Path, found: dict[str, bool]) -> list[tuple[Path, bool]]:
    base = root.resolve()
    return [(base / rel, written) for rel, written in sorted(found.items())]


def _operand_words(
    name: str, words: list[sh.Word]
) -> tuple[list[tuple[sh.Word | str, bool, bool]], list[str]]:
    out: list[tuple[sh.Word | str, bool, bool]] = []
    lists: list[str] = []
    plain = [w for w in words if not w.value.startswith("-") or w.value == "-"]
    for i, w in enumerate(words):
        value, pattern = w.value, _pattern(w)
        if value.startswith("--") and "=" in value:
            opt, _, val = pattern.partition("=")
            if opt in FILE_LISTS:
                lists.append(val)
            elif val:
                out.append((readings(val)[1], False, False))
            continue
        if value.startswith("-") and value != "-":
            if value in FILE_LISTS and i + 1 < len(words):
                lists.append(_pattern(words[i + 1]))
            elif not value.startswith("--") and len(value) > 2:
                out.append((readings(pattern[2:])[1], False, False))
            continue
        out.append((w, name in WRITES_ALL, True))
    if name in WRITES_LAST and len(plain) > 1:
        out = [(w, True if w is plain[-1] else x, p) for w, x, p in out]
    flags = {w.value for w in words if w.value.startswith("-")}
    recursive = name in RECURSIVE_ALWAYS or (
        name in RECURSIVE_WITH
        and (
            bool(flags & {"--recursive", "--dereference-recursive"})
            or any(not f.startswith("--") and ("r" in f[1:] or "R" in f[1:]) for f in flags)
        )
    )
    if recursive and len(plain) <= 1:
        out.append((".", False, False))
    return out, lists


def _file_list(listed: str, files: Tree) -> list[str] | None:
    if not any(r.strip("*/") for r in readings(listed)):
        return None
    expanded = os.path.expanduser(_unescaped(listed))
    candidates = [files.root / rel for rel in sorted(files.word(listed, True, False))]
    if os.path.isabs(expanded) and not wildcard(readings(listed)[0]):
        candidates.append(Path(expanded))
    names: list[str] = []
    read = False
    for path in candidates:
        try:
            with path.open("rb") as f:
                data = f.read(FILE_LIST_BYTES)
        except OSError:
            continue
        read = True
        sep = b"\0" if b"\0" in data else b"\n"
        names += [n.decode("utf-8", "surrogateescape") for n in data.split(sep) if n.strip()]
    return names if read else None


def _expansion_end(pattern: str, i: int) -> int:
    ch = pattern[i]
    if ch == "`":
        end = pattern.find("`", i + 1)
        return len(pattern) if end < 0 else end + 1
    if ch != "$" or i + 1 >= len(pattern):
        return i
    nxt = pattern[i + 1]
    if nxt in "({":
        close = ")" if nxt == "(" else "}"
        depth, j = 0, i + 1
        while j < len(pattern):
            if pattern[j] == nxt:
                depth += 1
            elif pattern[j] == close:
                depth -= 1
                if depth == 0:
                    break
            j += 1
        return j + 1
    if nxt.isalpha() or nxt == "_":
        j = i + 1
        while j < len(pattern) and (pattern[j].isalnum() or pattern[j] == "_"):
            j += 1
        return j
    if nxt.isdigit() or nxt in "@*#?!$-":
        return i + 2
    return i


def _bracket_end(pattern: str, i: int) -> int:
    j = i + 1
    if j < len(pattern) and pattern[j] in "!^":
        j += 1
    if j < len(pattern) and pattern[j] == "]":
        j += 1
    while j < len(pattern):
        if pattern[j] == "\\":
            j += 2
            continue
        k = _expansion_end(pattern, j)
        if k > j:
            j = k
            continue
        if pattern[j] == "[" and pattern[j + 1 : j + 2] in (":", "=", "."):
            close = pattern.find(pattern[j + 1] + "]", j + 2)
            if close > 0:
                j = close + 2
                continue
        if pattern[j] == "]":
            return j + 1
        j += 1
    return i


def readings(pattern: str) -> tuple[str, str]:
    glob: list[str] = []
    literal: list[str] = []
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "\\":
            glob.append(pattern[i : i + 2])
            literal.append(pattern[i : i + 2])
            i += 2
            continue
        k = _expansion_end(pattern, i)
        if k > i:
            glob.append(EXPANSION)
            literal.append(EXPANSION)
            i = k
            continue
        if ch == "[":
            k = _bracket_end(pattern, i)
            if k > i:
                inner = pattern[i + 1 : k - 1]
                expands = any(_expansion_end(inner, j) > j for j in range(len(inner)))
                glob.append("?" if expands else pattern[i:k])
                literal.append("\\[" + readings(inner)[1] + "\\]")
                i = k
                continue
        glob.append(ch)
        literal.append("\\" + ch if ch in "*?[]" else ch)
        i += 1
    return "".join(glob), "".join(literal)


def wildcard(pattern: str) -> bool:
    return re.search(r"(?<!\\)(?:\\\\)*[*?\[]", pattern) is not None


def _listing(root: Path) -> tuple[list[str], bool]:
    files: list[str] = []
    if _git_listing(root, "", files, set()):
        return files[:LISTING_BOUND], len(files) <= LISTING_BOUND
    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        for f in filenames:
            files.append(os.path.relpath(os.path.join(dirpath, f), root))
            if len(files) >= LISTING_BOUND:
                return files, False
    return files, True


def _git_listing(directory: Path, prefix: str, files: list[str], seen: set[str]) -> bool:
    real = os.path.realpath(directory)
    if real in seen or len(files) > LISTING_BOUND:
        return True
    seen.add(real)
    git = shutil.which("git")
    if git is None:
        return False
    try:
        out = subprocess.run(  # noqa: S603 - argv list, no shell; directory is caller cwd
            [
                git,
                "-C",
                str(directory),
                "ls-files",
                "-co",
                "--exclude-standard",
                "-z",
            ],
            capture_output=True,
            timeout=GIT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if out.returncode != 0:
        return False
    for f in out.stdout.decode("utf-8", "surrogateescape").split("\0"):
        if not f:
            continue
        inner = directory / f.rstrip("/")
        if (f.endswith("/") or inner.is_dir()) and not inner.is_symlink():
            if (inner / ".git").exists():
                _git_listing(inner, prefix + f.rstrip("/") + "/", files, seen)
            continue
        files.append(prefix + f)
    return True


def repo_root(cwd: Path) -> Path | None:
    """Return the resolved git working-tree root containing ``cwd``, or ``None``."""
    git = shutil.which("git")
    if git is None:
        return None
    try:
        top = subprocess.run(  # noqa: S603 - argv list, no shell; cwd is caller directory
            [git, "-C", str(cwd), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if top.returncode != 0:
        return None
    raw = top.stdout.strip()
    return Path(raw).resolve() if raw else None


def tree_state(root: Path) -> dict[str, list[Any]] | None:
    """Snapshot changed files under the git repository containing ``root``."""
    git = shutil.which("git")
    if git is None:
        return None
    base = repo_root(root)
    if base is None:
        return None
    try:
        out = subprocess.run(  # noqa: S603 - argv list, no shell; base is resolved repo root
            [
                git,
                "--no-optional-locks",
                "-C",
                str(base),
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=all",
                "--",
                ".",
            ],
            capture_output=True,
            timeout=GIT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    state: dict[str, list[Any]] = {}
    fields = out.stdout.decode("utf-8", "surrogateescape").split("\0")
    i = 0
    while i < len(fields):
        entry = fields[i]
        i += 1
        if len(entry) < 4:
            continue
        code, rel = entry[:2], entry[3:]
        if code[0] in "RC":
            i += 1
        path = base / rel
        try:
            st = path.stat()
            state[str(path)] = [code, st.st_size, st.st_mtime_ns]
        except OSError:
            state[str(path)] = [code, None, None]
    return state


def tree_writes(before: dict[str, list[Any]], after: dict[str, list[Any]]) -> list[Path]:
    """Files present in ``after`` with a new status/size/mtime compared to ``before``."""
    return [
        Path(p) for p, entry in after.items() if before.get(p) != entry and entry[1] is not None
    ]
