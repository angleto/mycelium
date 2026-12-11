"""Adversarial checks on the redaction a session's prompt and answer go
through before they leave the machine (docs/adr/0079, amendment of
2026-12-08), written by a verifier who did not write it.

The module says it removes "the value assigned to a name that says it is a
secret", in shell, dotenv, JSON and YAML style. The values below are
fixtures, made up for this test, and authenticate nothing.
"""

from __future__ import annotations

import pytest

from mycelium_cli import redact

VALUE = "Zq7vR2mX" + "9kLp4TnW"  # built, so no line of this file holds it whole


@pytest.mark.parametrize(
    "text",
    [
        # YAML, the style the module names, with the value unquoted as YAML
        # writes it: a docker-compose or a CI file the agent just read.
        f"db:\n  password: {VALUE}\n",
        f"api_key: {VALUE}",
        # INI and TOML put spaces around the sign: ~/.aws/credentials, a
        # .pypirc, a pyproject, the files an agent quotes most.
        f"aws_secret_access_key = {VALUE}",
        f'token = "{VALUE}"',
    ],
)
def test_a_secret_assigned_in_a_config_file_shape_is_redacted(text: str) -> None:
    assert VALUE not in redact.redact(text)
