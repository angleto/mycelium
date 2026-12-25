"""The check that a mail connection says which context verifies the server.

``scripts/lint_mail_tls.py`` runs in the blocking gate. Its red case is the
defect it was written for: the context is taken back out of the live files, and
it must report the three connections. Read against 983e654b, the revision that
had the defect, it printed the same three:

    email_connector.py:120: IMAP4_SSL() without verified_tls_context(...) ...
    email_connector.py:183: starttls() without verified_tls_context(...) ...
    mailer.py:105: starttls() without verified_tls_context(...) ...
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import ModuleType

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_LINT_PATH = _REPO_ROOT / "scripts" / "lint_mail_tls.py"
_CORE = _REPO_ROOT / "core" / "src" / "mycelium_core"
_FILES = ("mail_transport.py", "email_connector.py", "services/mailer.py")


def _load_linter() -> ModuleType:
    spec = importlib.util.spec_from_file_location("lint_mail_tls", _LINT_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_tree_is_clean() -> None:
    """The gate itself: this is what CI runs."""
    assert _load_linter().main([]) == 0


def test_the_check_reports_the_three_connections_it_was_written_for() -> None:
    sources = {
        name: re.sub(
            r"(ssl_)?context=verified_tls_context\([^()]*\),?", "", (_CORE / name).read_text()
        )
        for name in _FILES
    }
    findings, calls = _load_linter().check_sources(sources)
    assert calls == 3
    assert [f.split(":")[0] for f in findings] == [
        "email_connector.py",
        "email_connector.py",
        "services/mailer.py",
    ]


@pytest.mark.parametrize(
    "planted",
    [
        "imaplib.IMAP4_SSL(host)",
        "IMAP4_SSL(host, 993, ssl_context=None)",
        "smtplib.SMTP_SSL(host, context=ssl.create_default_context())",
        "smtp.starttls()",
        "smtp.starttls(context=ctx)",
        "imap.starttls(ctx)",
        "client = imaplib.IMAP4_SSL",
        "class Mine(imaplib.IMAP4_SSL): ...\nclass Again(Mine): ...\nAgain(host)",
        "ctx = verified_tls_context()\nctx.check_hostname = False",
        "ctx = verified_tls_context()\nctx.verify_mode = ssl.CERT_NONE",
    ],
)
def test_a_new_call_that_does_not_verify_is_refused(planted: str) -> None:
    findings, _ = _load_linter().check_sources({"new.py": planted})
    assert len(findings) == 1, findings


@pytest.mark.parametrize(
    "verified",
    [
        "imaplib.IMAP4_SSL(host, ssl_context=verified_tls_context())",
        "smtplib.SMTP_SSL(host, context=mail_transport.verified_tls_context(trusted_pem=p))",
        "smtp.starttls(context=verified_tls_context())",
        "imap.starttls(verified_tls_context())",
        "class Mine(imaplib.IMAP4_SSL): ...\nMine(host, ssl_context=verified_tls_context())",
    ],
)
def test_a_verified_call_passes(verified: str) -> None:
    assert _load_linter().check_sources({"new.py": verified}) == ([], 1)


def test_a_tree_where_it_finds_nothing_to_read_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    lint = _load_linter()
    monkeypatch.setattr(lint, "DEFAULT_TREES", ("sdi-inbound/src",))
    assert lint.main([]) == 1
