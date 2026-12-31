"""Tests for ``mycelium methods connect`` and ``mycelium methods disconnect``."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from mycelium_cli import methods_store
from mycelium_cli.main import app


def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MYCELIUM_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("MYCELIUM_STATE_DIR", str(tmp_path / "state"))


def test_connect_polls_pending_writes_credential_and_syncs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _isolate(monkeypatch, tmp_path)
    calls: list[tuple[str, str]] = []
    poll_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count
        calls.append((request.method, request.url.path))
        if request.url.path == "/api/auth/device/authorize":
            body = json.loads(request.content.decode())
            assert body == {"client": "methods_kit"}
            return httpx.Response(
                200,
                json={
                    "device_code": "dev-123",
                    "user_code": "ABCD-1234",
                    "verification_path": "/settings/methods",
                    "interval": 1,
                },
            )
        if request.url.path == "/api/methods/machines":
            poll_count += 1
            if poll_count == 1:
                return httpx.Response(
                    400, json={"code": "auth.device_pending", "detail": "waiting"}
                )
            return httpx.Response(
                201,
                json={
                    "secret": "mmk_secret_test",
                    "machine_id": "11111111-1111-1111-1111-111111111111",
                    "expires_at": "2027-03-31T00:00:00+00:00",
                },
            )
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    real_client = httpx.Client

    def fake_client(*args: Any, **kwargs: Any) -> httpx.Client:
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", fake_client)
    monkeypatch.setattr(
        methods_store,
        "sync_from_hub",
        lambda: methods_store.SyncResult(methods_store.SyncOutcome.UNCHANGED, "a" * 64),
    )

    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "methods",
            "connect",
            "--base-url",
            "https://mycelium.example/api",
            "--machine",
            "mulo",
            "--no-browser",
        ],
    )
    assert res.exit_code == 0, res.output
    assert "ABCD-1234" in res.output
    assert "Connected 'mulo'" in res.output
    cred = methods_store.read_credential()
    assert cred is not None
    assert cred["secret"] == "mmk_secret_test"
    assert cred["machine"] == "mulo"
    assert cred["base_url"] == "https://mycelium.example/api"
    assert poll_count == 2


def test_connect_stops_on_denied(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/device/authorize":
            return httpx.Response(
                200,
                json={
                    "device_code": "dev-123",
                    "user_code": "WXYZ-9999",
                    "verification_path": "/settings/methods",
                    "interval": 1,
                },
            )
        return httpx.Response(400, json={"code": "auth.device_denied", "detail": "Request denied"})

    real_client = httpx.Client

    def fake_client(*args: Any, **kwargs: Any) -> httpx.Client:
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", fake_client)
    res = CliRunner().invoke(
        app,
        [
            "methods",
            "connect",
            "--base-url",
            "https://mycelium.example/api",
            "--machine",
            "mulo",
            "--no-browser",
        ],
    )
    assert res.exit_code == 1
    assert methods_store.read_credential() is None


def test_disconnect_removes_credential_and_clears_active(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _isolate(monkeypatch, tmp_path)
    methods_store.write_credential(
        secret="mmk_secret_test",
        base_url="https://mycelium.example/api",
        machine_id="11111111-1111-1111-1111-111111111111",
        machine="mulo",
        expires_at="2027-03-31T00:00:00+00:00",
    )
    assert os.path.isfile(methods_store.credential_path())
    res = CliRunner().invoke(app, ["methods", "disconnect"])
    assert res.exit_code == 0, res.output
    assert not os.path.isfile(methods_store.credential_path())
    assert methods_store.read_active().status == "none"
