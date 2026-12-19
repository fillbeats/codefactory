from __future__ import annotations

import pytest
from typer.testing import CliRunner

from codefactory.cli import main as cli_main


def test_keygen_prints_a_usable_vault_key() -> None:
    from pydantic import SecretStr

    from codefactory.store.vault import Vault

    result = CliRunner().invoke(cli_main.app, ["secrets", "keygen"])
    assert result.exit_code == 0
    vault = Vault(SecretStr(result.stdout.strip()))
    assert vault.decrypt(vault.encrypt("x")) == "x"


def test_set_needs_a_database(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CF_DATABASE_URL", raising=False)
    result = CliRunner().invoke(cli_main.app, ["secrets", "ls", "--owner", "u", "--repo", "a/b"])
    assert result.exit_code == 2
    assert "CF_DATABASE_URL" in result.stderr


def test_set_refuses_reserved_names() -> None:
    result = CliRunner().invoke(cli_main.app, ["secrets", "set", "PATH", "--owner", "u", "--repo", "a/b"], input="v\n")
    assert result.exit_code != 0
