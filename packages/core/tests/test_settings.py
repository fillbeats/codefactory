from pathlib import Path

import pytest

from codefactory.core import ConfigError, Settings, lookup_env, lookup_secret

ENV_NAMES = [
    "CF_VIZHI_BASE_URL",
    "CF_VIZHI_API_KEY",
    "CF_SANDBOX_IMAGE",
    "CF_ARTIFACTS_DIR",
    "CF_PROFILES_DIR",
    "CF_LOG_LEVEL",
    "CF_LOG_FORMAT",
    "CF_ALLOW_VERSION_MISMATCH",
]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)  # no stray .env from the developer's checkout


def test_defaults() -> None:
    settings = Settings()
    assert settings.vizhi_base_url is None
    assert settings.vizhi_api_key is None
    assert settings.sandbox_image == "codefactory-sandbox:local"
    assert settings.artifacts_dir == Path(".cf/runs")
    assert settings.profiles_dir == Path("profiles")
    assert settings.log_level == "INFO"
    assert settings.log_format == "console"
    assert settings.allow_version_mismatch is False


def test_reads_cf_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CF_VIZHI_BASE_URL", "https://vizhi.example/")
    monkeypatch.setenv("CF_VIZHI_API_KEY", "cf-key-123")
    monkeypatch.setenv("CF_LOG_LEVEL", "debug")
    monkeypatch.setenv("CF_LOG_FORMAT", "json")
    monkeypatch.setenv("CF_ALLOW_VERSION_MISMATCH", "true")
    settings = Settings()
    assert settings.vizhi_base_url == "https://vizhi.example"
    assert settings.vizhi_api_key is not None
    assert settings.vizhi_api_key.get_secret_value() == "cf-key-123"
    assert (settings.log_level, settings.log_format, settings.allow_version_mismatch) == ("DEBUG", "json", True)


def test_reads_local_env_file(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("CF_VIZHI_BASE_URL=https://from-file\nCF_VIZHI_API_KEY=file-key\nOTHER=1\n")
    settings = Settings()
    assert settings.vizhi_base_url == "https://from-file"
    assert settings.vizhi_api_key is not None


def test_environment_wins_over_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_text("CF_SANDBOX_IMAGE=from-file\n")
    monkeypatch.setenv("CF_SANDBOX_IMAGE", "from-env")
    assert Settings().sandbox_image == "from-env"


def test_key_never_appears_in_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CF_VIZHI_API_KEY", "cf-key-123")
    settings = Settings()
    assert "cf-key-123" not in repr(settings)
    assert "cf-key-123" not in settings.model_dump_json()


def test_invalid_log_format_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CF_LOG_FORMAT", "xml")
    with pytest.raises(ValueError, match="log_format"):
        Settings()


def test_require_vizhi_names_what_is_missing_without_leaking(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CF_VIZHI_API_KEY", "cf-key-123")
    with pytest.raises(ConfigError) as excinfo:
        Settings().require_vizhi()
    assert excinfo.value.code == "vizhi_not_configured"
    assert "CF_VIZHI_BASE_URL" in excinfo.value.message
    assert "CF_VIZHI_API_KEY" not in excinfo.value.message
    assert "cf-key-123" not in excinfo.value.message


def test_require_vizhi_returns_both(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CF_VIZHI_BASE_URL", "https://v")
    monkeypatch.setenv("CF_VIZHI_API_KEY", "k")
    url, key = Settings().require_vizhi()
    assert (url, key.get_secret_value()) == ("https://v", "k")


def test_lookup_env_prefers_environment_then_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_text("CF_A=file\nCF_B=file\nCF_EMPTY=\n")
    monkeypatch.setenv("CF_A", "env")
    assert lookup_env("CF_A") == "env"
    assert lookup_env("CF_B") == "file"
    assert lookup_env("CF_EMPTY") is None
    assert lookup_env("CF_MISSING") is None
    assert lookup_env("CF_B", env_file=None) is None


def test_lookup_secret_wraps_value(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("CF_VIZHI_API_KEY=file-key\n")
    secret = lookup_secret("CF_VIZHI_API_KEY")
    assert secret is not None
    assert secret.get_secret_value() == "file-key"
    assert lookup_secret("CF_MISSING") is None


@pytest.mark.parametrize(
    ("superfill", "live", "on", "one_site"),
    [
        ("http://localhost:3000", None, True, False),  # a developer's computer
        (None, None, True, False),
        ("https://superfill.acme.com", None, False, False),  # the links would lead to the visitor's own computer
        ("https://superfill.acme.com", "https://{token}.acme-apps.dev/", True, False),
        ("https://superfill.acme.com", "https://{token}.live.acme.com/", True, True),
        ("https://acme.com", "https://{token}.acme.com/", True, True),
    ],
)
def test_live_apps_need_an_address_and_better_a_site_of_their_own(
    superfill: str | None, live: str | None, on: bool, one_site: bool
) -> None:
    template = live or str(Settings.model_fields["live_url_template"].default)
    settings = Settings(superfill_url=superfill, live_url_template=template)
    assert (settings.live_off_reason() is None) is on
    assert settings.live_shares_a_site() is one_site
    off = Settings(superfill_url=superfill, live_url_template=template, live_enabled=False)
    assert off.live_off_reason() is not None
