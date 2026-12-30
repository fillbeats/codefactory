"""Process settings from ``CF_*`` environment variables and a local ``.env`` (D-9)."""

import os
from pathlib import Path
from typing import Literal

from dotenv import dotenv_values
from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from codefactory.core.errors import ConfigError
from codefactory.core.urls import split_url

DEFAULT_ENV_FILE = Path(".env")


class Settings(BaseSettings):
    """Settings for one Code Factory process. Agent behaviour lives in profiles, not here."""

    model_config = SettingsConfigDict(
        env_prefix="CF_", env_file=DEFAULT_ENV_FILE, env_file_encoding="utf-8", extra="ignore", frozen=True
    )

    vizhi_base_url: str | None = Field(default=None, description="Vizhi API host, e.g. https://api.vizhiops.gtools.in.")
    vizhi_api_key: SecretStr | None = Field(default=None, description="A dedicated Code Factory Vizhi token (D-8).")
    sandbox_image: str = Field(default="codefactory-sandbox:local", description="Image sandboxes are created from.")
    artifacts_dir: Path = Field(default=Path(".cf/runs"), description="Where run artifacts are written.")
    profiles_dir: Path = Field(default=Path("profiles"), description="Where agent profiles (YAML) are read from.")
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = Field(default="INFO", description="Lowest level logged.")
    log_format: Literal["console", "json"] = Field(
        default="console", description="console for people, json for services."
    )
    allow_version_mismatch: bool = Field(
        default=False, description="Run even if the agent-server version differs from the SDK (D-3). Debugging only."
    )

    # --- step 2: GitHub through Superfill's broker ----------------------------------------------------------------
    superfill_url: str | None = Field(default=None, description="Superfill base URL, e.g. https://superfill.example.")
    internal_service_token: SecretStr | None = Field(
        default=None, description="Superfill's INTERNAL_SERVICE_TOKEN, for POST /api/internal/github/token."
    )
    github_api_url: str = Field(default="https://api.github.com", description="GitHub REST API base URL.")
    github_git_url: str = Field(default="https://github.com", description="Base URL repositories are cloned from.")

    # --- step 3: API, store, queue, worker ---------------------------------------------------------------------------
    database_url: SecretStr | None = Field(
        default=None, description="Postgres URL, e.g. postgresql+asyncpg://user:pass@host:5432/codefactory."
    )
    live_database_url: SecretStr | None = Field(
        default=None,
        description="The same database for the live gateway, with a user of its own that the migrations make and give "
        "only the rights it needs (D-51). Without it the live gateway uses database_url.",
    )
    superfill_secret: SecretStr | None = Field(
        default=None,
        description="Shared HMAC secret for Superfill's signed tool calls (Superfill: CODE_FACTORY_SECRET).",
    )
    default_profile: str = Field(
        default="default", min_length=1, description="Agent profile for tasks created through Superfill."
    )
    answer_max_iterations: int = Field(
        default=25,
        ge=3,
        le=500,
        description="Step limit for questions about the code (explain_code); lower than a coding task's. At the "
        "limit the agent is told to answer with what it has read.",
    )
    native_answer_max_iterations: int = Field(
        default=60,
        ge=3,
        le=500,
        description="Step limit for questions and live runs on a native CLI (D-42): it works in many small commands "
        "(each counts), and its steps do not re-send a growing history to a paid model.",
    )
    native_change_max_iterations: int = Field(
        default=200, ge=5, le=1000, description="Step limit for coding tasks on a native CLI (a profile's lower wins)."
    )
    change_max_iterations: int = Field(
        default=80,
        ge=5,
        le=1000,
        description="Step limit for coding tasks (a profile's lower limit wins). At the limit the agent is told to "
        "stop and report, so the work done so far is kept.",
    )
    worker_slots: int = Field(default=2, ge=1, le=64, description="Tasks one worker runs at the same time.")
    per_user_running: int = Field(default=1, ge=1, le=64, description="Running tasks per user across all workers.")
    worker_finish_s: int = Field(
        default=2700,
        ge=0,
        description="On the first SIGTERM the worker starts no new task and lets running ones finish, at most "
        "this long.",
    )
    # Live apps (1.9.0): the web app the agent built stays running in its sandbox, at a link of its own.
    user_profiles: list[str] = Field(
        default_factory=lambda: [],
        description="The profiles users may choose in their settings (CF_USER_PROFILES, a JSON list such as "
        '["claude-acp","claude-acp-fast"]). Empty: every profile that is not a placeholder or a test double.',
    )
    package_cache: bool = Field(
        default=True,
        description="Keep each user's package downloads (npm, pnpm, yarn, pip) between their tasks, in a volume of "
        "their own, so installs do not start from nothing (GitHub tasks; Docker sandboxes).",
    )
    live_enabled: bool = Field(
        default=True, description="Keep a task's sandbox running when the agent left a live app."
    )
    live_idle_s: int = Field(default=1800, ge=60, description="A live app stops this long after it was last used.")
    live_max_s: int = Field(
        default=3 * 3600, ge=60, description="A live app stops this long after it started, whatever."
    )
    live_per_user: int = Field(
        default=2, ge=1, le=20, description="Live apps per user; starting another stops the oldest."
    )
    user_max_budget_usd: float = Field(
        default=25.0, gt=0, description="The highest budget per task a user may choose on the plugin page (D-38)."
    )
    live_url_template: str = Field(
        default="http://{token}.live.localhost:8781/",
        pattern=r"^https?://\{token\}\.[a-z0-9.-]+(:[0-9]{1,5})?/$",
        description="The link a live app gets. Production: https://{token}.<wildcard domain>/ behind TLS (Caddy, "
        "Cloudflare); the live gateway (python -m codefactory.live) answers every host under that domain.",
    )
    # --- machines (1.10.0, D-44): users' own computers run their tasks ------------------------------------------
    cloud_tasks: bool = Field(
        default=True,
        description="Whether this server runs tasks itself. false: only users' own computers do (D-85). The worker "
        "then needs no Docker and only pushes what users approved.",
    )
    machine_public_url: str | None = Field(
        default=None,
        pattern=r"^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?$",
        description="The machine gateway's public base URL, e.g. https://machines.codefactory.example (TLS in "
        "production; machines refuse plain http except to this computer). Unset: no machines.",
    )
    machine_bind: str = Field(
        default="127.0.0.1:8782", description="host:port the machine gateway listens on (behind the TLS proxy)."
    )
    machine_image: str = Field(
        default="ghcr.io/fillbeats/codefactory-machine:latest",
        description="The Code Factory machine image shown to users who run a machine in Docker.",
    )
    machine_sandbox_image: str | None = Field(
        default=None,
        description="The sandbox image users' own machines download (docker mode), as they can reach it. Unset: "
        "CF_SANDBOX_IMAGE. Each machine downloads it once, about 2 GB.",
    )
    machine_max_slots: int = Field(default=4, ge=1, le=8, description="Tasks at once one machine may take.")
    machine_heartbeat_s: float = Field(
        default=20.0, ge=1, le=120, description="Ping interval on machine connections; two missed pongs close one."
    )
    machine_trust_forwarded: bool = Field(
        default=False,
        description="Take a machine's address from X-Forwarded-For (only behind a proxy that sets it), for the "
        "limit on failed connects.",
    )
    machine_dist_dir: Path | None = Field(
        default=None,
        description="Folder of the codefactory command's wheels, served at /dist/ with /install.sh (deploy/"
        "build_machine_dist.sh fills it). Unset: the gateway serves no installer.",
    )
    approval_ttl_hours: int = Field(
        default=72,
        ge=1,
        description="A task waiting for approval longer than this is cancelled and its bundle dropped.",
    )

    # --- step 5: safety ------------------------------------------------------------------------------------------
    model_proxy: bool = Field(
        default=False, description="Give sandboxes a per-task model token through Code Factory's model proxy (D-8)."
    )
    model_proxy_bind: str | None = Field(
        default=None,
        description="host:port the model proxy listens on. Not set: port 8790 on the one address of this host that "
        "sandboxes use (127.0.0.1 with Docker Desktop, Docker's bridge on Linux), so nobody on the network reaches it; "
        "on Kubernetes every address of the pod, which a NetworkPolicy closes (D-50).",
    )
    model_proxy_url: str = Field(
        default="http://host.docker.internal:8790", description="The model proxy's base URL as sandboxes reach it."
    )
    sandbox_network: Literal["open", "allowlist"] = Field(
        default="open", description="open, or allowlist: sandboxes reach only network_allowlist via the egress proxy."
    )
    sandbox_private_network: Literal["blocked", "open"] = Field(
        default="blocked",
        description="Whether sandboxes may reach private addresses: this host, its network, a cloud's metadata service "
        "(D-45). blocked: only the model endpoint and sandbox_private_allow. Docker sandboxes in open network mode; on "
        "Kubernetes they are always blocked, by a NetworkPolicy.",
    )
    sandbox_private_allow: list[str] = Field(
        default_factory=lambda: [],
        description='host:port pairs on private addresses sandboxes may reach, e.g. ["npm.internal.example:443"].',
    )
    sandbox_block: list[str] = Field(
        default_factory=lambda: [],
        description="Further addresses or networks sandboxes may not reach: public addresses of your own servers, for "
        "example. The Docker host's own addresses are blocked by themselves when the worker can see them.",
    )
    sandbox_cpus: float = Field(default=2.0, gt=0, le=64, description="CPU cores one sandbox may use.")
    sandbox_memory_mb: int = Field(
        default=4096,
        ge=512,
        description="Memory one sandbox may use, in MiB. On Kubernetes it is reserved for it, and one command over it "
        "ends the whole sandbox; on Docker only that command.",
    )
    sandbox_disk_mb: int = Field(
        default=20480,
        ge=1024,
        description="Disk one sandbox may write, in MiB, with its package cache (D-46). One over it is removed and its "
        "task fails; without a limit one task could fill the disk every task, and Docker itself, needs.",
    )
    network_allowlist: list[str] = Field(
        default_factory=lambda: [
            "github.com",
            "*.github.com",
            "*.githubusercontent.com",
            "registry.npmjs.org",
            "pypi.org",
            "files.pythonhosted.org",
        ],
        description="Hosts sandboxes may reach in allowlist mode (plus the model proxy): a name for ports 80 and 443 "
        "on public addresses, host:port for another port or a private address.",
    )
    native_logins: bool = Field(
        default=False,
        description="Let native CLI profiles (engine: native, D-42) run: the CLI login of this machine (the Codex "
        "CLI's ~/.codex/auth.json) is copied into the task's sandbox for the run, without its refresh token, and "
        "deleted when the agent stops. Every user of this server then uses this machine's login.",
    )
    codex_home: str = Field(
        default="", description="Where the Codex CLI login is (CODEX_HOME); empty: $CODEX_HOME, else ~/.codex."
    )
    vault_key: SecretStr | None = Field(
        default=None, description="Key that encrypts workspace secrets at rest (Fernet, urlsafe base64, 32 bytes)."
    )

    user_tokens_public_key: str | None = Field(
        default=None,
        description="Lets users save their own Vizhi token (D-101): seals it. All the API gets of the pair that "
        "cf secrets keygen --user-tokens makes.",
    )
    user_tokens_key: SecretStr | None = Field(
        default=None, description="Opens users' Vizhi tokens (D-101): for the worker and the machine gateway only."
    )

    # --- step 6: scale -------------------------------------------------------------------------------------------
    sandbox_provider: Literal["docker", "kubernetes"] = Field(default="docker", description="Where sandboxes run.")
    k8s_namespace: str = Field(default="codefactory-sandboxes", description="Namespace sandbox pods are created in.")
    k8s_runtime_class: str | None = Field(
        default=None, description="Pod runtimeClassName, e.g. gvisor; None uses the cluster default."
    )
    warm_pool_size: int = Field(default=0, ge=0, le=100, description="Ready sandboxes kept waiting for tasks.")

    @field_validator("vizhi_base_url", "superfill_url")
    @classmethod
    def _strip_trailing_slash(cls, value: str | None) -> str | None:
        return value.rstrip("/") if value else None

    @field_validator("user_tokens_key", "user_tokens_public_key", mode="before")
    @classmethod
    def _empty_is_unset(cls, value: object) -> object:
        """Compose keeps a secret from a process by giving it an empty one."""
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_level(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value

    def live_off_reason(self) -> str | None:
        """Why no app may be shared (D-36, D-47), or None when live apps work here. A deployment whose links would lead
        to ``localhost`` gives users links into their own computer: better none."""
        if not self.live_enabled:
            return "Live apps are turned off (CF_LIVE_ENABLED)."
        if _is_local(_host(self.live_url_template)) and not _is_local(_host(self.superfill_url or "")):
            return (
                "Live apps have no address here: set CF_LIVE_URL_TEMPLATE to https://{token}.<a domain of their own>/."
            )
        return None

    def live_shares_a_site(self) -> bool:
        """Whether live apps are served below Superfill's own domain (``x.live.acme.com`` and ``superfill.acme.com``).
        Browsers treat such pages as one site: code an agent wrote could then set cookies for Superfill and send
        requests that carry the user's session. Judged by the last two labels, which is right for most domains."""
        ours, theirs = _host(self.superfill_url or ""), _host(self.live_url_template)
        return not _is_local(ours) and ours.split(".")[-2:] == theirs.split(".")[-2:]

    def require_vizhi(self) -> tuple[str, SecretStr]:
        """Return the Vizhi base URL and key, or raise ``ConfigError`` naming what is missing."""
        missing = [
            name
            for name, value in (("CF_VIZHI_BASE_URL", self.vizhi_base_url), ("CF_VIZHI_API_KEY", self.vizhi_api_key))
            if not value
        ]
        if missing or self.vizhi_base_url is None or self.vizhi_api_key is None:
            raise ConfigError(
                "vizhi_not_configured",
                f"Set {' and '.join(missing)} in the environment or in .env (see README, Setup).",
            )
        return self.vizhi_base_url, self.vizhi_api_key


def _host(url: str) -> str:
    return (split_url(url.replace("{token}", "token")).hostname or "").lower()


def _is_local(host: str) -> bool:
    return host in ("", "localhost", "::1", "host.docker.internal") or host.endswith(".localhost") or host[:4] == "127."


def lookup_env(name: str, *, env_file: Path | None = DEFAULT_ENV_FILE) -> str | None:
    """Read an environment variable by name, falling back to ``env_file``.

    Profiles name the variables that hold their model's URL and key (``ModelRef.base_url_env``, ``api_key_env``).
    Values in ``.env`` are not in ``os.environ``, so read them through this function. Empty values count as unset.
    """
    value = os.environ.get(name)
    if not value and env_file is not None and env_file.is_file():
        value = dotenv_values(env_file).get(name)
    return value or None


def lookup_secret(name: str, *, env_file: Path | None = DEFAULT_ENV_FILE) -> SecretStr | None:
    """Like ``lookup_env``, wrapped in ``SecretStr`` so it is not printed by accident."""
    value = lookup_env(name, env_file=env_file)
    return SecretStr(value) if value else None
