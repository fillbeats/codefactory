"""D-3: the SDK packages and the sandbox image come from one beats commit and version."""

import tomllib
from importlib.metadata import version
from pathlib import Path

import pytest

BEATS_PACKAGES = ("openhands-sdk", "openhands-tools", "openhands-workspace", "openhands-agent-server")
AGENT_PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"
VERSION_FILE = Path(__file__).resolve().parents[3] / "sandbox-image" / "VERSION"


def _read_version_file() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in VERSION_FILE.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    return values


def test_version_file_has_both_keys() -> None:
    values = _read_version_file()
    assert len(values["BEATS_COMMIT"]) == 40
    assert values["AGENT_SERVER_VERSION"]


@pytest.mark.parametrize("package", BEATS_PACKAGES)
def test_installed_sdk_matches_agent_server_version(package: str) -> None:
    assert version(package) == _read_version_file()["AGENT_SERVER_VERSION"]


@pytest.mark.parametrize("package", BEATS_PACKAGES)
def test_pyproject_rev_matches_beats_commit(package: str) -> None:
    sources = tomllib.loads(AGENT_PYPROJECT.read_text())["tool"]["uv"]["sources"]
    assert sources[package]["rev"] == _read_version_file()["BEATS_COMMIT"]
