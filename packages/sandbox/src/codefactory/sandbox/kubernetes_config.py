"""How ``KubernetesSandboxProvider`` finds and authenticates to the Kubernetes API (no Kubernetes client library).

Two sources, tried in this order by ``load_kube_config``:

1. **In-cluster**: ``KUBERNETES_SERVICE_HOST``/``_PORT`` plus the mounted service-account token and CA. The token file
   is re-read on every request, because bound service-account tokens rotate.
2. **kubeconfig**: the first file in ``KUBECONFIG``, else ``~/.kube/config``; its current context (or ``context``).
   Supported user credentials: ``token``, ``tokenFile``, client certificates (file or ``-data``) and ``exec`` plugins
   that return a token (EKS, GKE, AKS, kind). The legacy ``auth-provider`` block is not supported.

Nothing here logs or returns a credential; tokens live in ``SecretStr`` or are read at request time.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import ssl
import subprocess
import tempfile
from collections.abc import AsyncGenerator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import httpx
import yaml
from pydantic import SecretStr

from codefactory.core import SandboxError

SERVICE_ACCOUNT_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
EXEC_TIMEOUT_S = 30.0
EXEC_REFRESH_MARGIN = timedelta(seconds=60)


def _unavailable(message: str) -> SandboxError:
    return SandboxError("kubernetes_unavailable", message, retryable=False)


@dataclass(frozen=True)
class ExecPlugin:
    """A kubeconfig ``exec`` credential plugin. Its output token is cached until shortly before it expires."""

    command: str
    args: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict[str, str])


@dataclass(frozen=True)
class KubeConfig:
    """Where the API server is and how to authenticate. Holds no secret in plain text."""

    server: str
    token: SecretStr | None = None
    token_file: Path | None = None
    exec_plugin: ExecPlugin | None = None
    ca_file: Path | None = None
    ca_data: str | None = None
    """PEM text of the cluster CA."""
    client_cert_data: SecretStr | None = None
    client_key_data: SecretStr | None = None
    insecure_skip_tls_verify: bool = False
    namespace: str | None = None
    """The context's (or service account's) namespace; informational, the provider has its own."""
    source: str = "kubeconfig"

    def ssl_context(self) -> ssl.SSLContext | bool:
        """TLS settings for httpx: the cluster CA and, when configured, the client certificate."""
        if self.insecure_skip_tls_verify:
            return False
        if self.ca_file is not None or self.ca_data is not None:
            context = ssl.create_default_context(
                cafile=str(self.ca_file) if self.ca_file else None, cadata=self.ca_data
            )
        else:
            context = ssl.create_default_context()
        if self.client_cert_data is not None and self.client_key_data is not None:
            _load_client_cert(context, self.client_cert_data, self.client_key_data)
        return context

    def auth(self) -> httpx.Auth | None:
        if self.token is not None or self.token_file is not None or self.exec_plugin is not None:
            return KubeTokenAuth(token=self.token, token_file=self.token_file, exec_plugin=self.exec_plugin)
        return None

    def client(
        self, *, transport: httpx.AsyncBaseTransport | None = None, timeout_s: float = 30.0
    ) -> httpx.AsyncClient:
        """An ``httpx.AsyncClient`` bound to the API server. ``transport`` replaces the network (tests)."""
        return httpx.AsyncClient(
            base_url=self.server.rstrip("/"),
            verify=self.ssl_context() if transport is None else True,
            auth=self.auth(),
            timeout=timeout_s,
            transport=transport,
            headers={"Accept": "application/json", "User-Agent": "codefactory-sandbox"},
        )


def _load_client_cert(context: ssl.SSLContext, cert: SecretStr, key: SecretStr) -> None:
    """``load_cert_chain`` only takes paths: write both PEMs to a private temp dir, load, and delete at once."""
    with tempfile.TemporaryDirectory(prefix="cf-kube-") as directory:
        cert_path = Path(directory) / "client.crt"
        key_path = Path(directory) / "client.key"
        for path, value in ((cert_path, cert), (key_path, key)):
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(value.get_secret_value())
        try:
            context.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
        except (ssl.SSLError, OSError) as error:
            raise _unavailable("The kubeconfig's client certificate or key could not be loaded.") from error


class KubeTokenAuth(httpx.Auth):
    """Bearer token from a static value, a file read per request (rotating tokens) or an ``exec`` plugin."""

    def __init__(
        self, *, token: SecretStr | None, token_file: Path | None, exec_plugin: ExecPlugin | None = None
    ) -> None:
        self._token = token
        self._token_file = token_file
        self._exec = exec_plugin
        self._exec_token: SecretStr | None = None
        self._exec_expires: datetime | None = None
        self._lock = asyncio.Lock()

    async def _current(self) -> str:
        if self._exec is not None:
            async with self._lock:
                now = datetime.now(UTC)
                if self._exec_token is None or (
                    self._exec_expires is not None and self._exec_expires - EXEC_REFRESH_MARGIN <= now
                ):
                    self._exec_token, self._exec_expires = await asyncio.to_thread(run_exec_plugin, self._exec)
                return self._exec_token.get_secret_value()
        if self._token_file is not None:
            path = self._token_file
            try:
                return (await asyncio.to_thread(path.read_text, encoding="utf-8")).strip()
            except OSError as error:
                raise _unavailable(f"Cannot read the Kubernetes token file {path}.") from error
        return self._token.get_secret_value() if self._token is not None else ""

    async def async_auth_flow(self, request: httpx.Request) -> AsyncGenerator[httpx.Request, httpx.Response]:
        token = await self._current()
        if token:
            request.headers["Authorization"] = f"Bearer {token}"
        yield request


def run_exec_plugin(plugin: ExecPlugin) -> tuple[SecretStr, datetime | None]:
    """Run a kubeconfig ``exec`` plugin and return its token and expiry. Its output is never logged."""
    env = {**os.environ, **plugin.env}
    try:
        completed = subprocess.run(  # noqa: S603 - the command comes from the operator's kubeconfig
            [plugin.command, *plugin.args],
            capture_output=True,
            text=True,
            env=env,
            timeout=EXEC_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise _unavailable(f"The kubeconfig credential plugin {plugin.command!r} could not run.") from error
    if completed.returncode != 0:
        raise _unavailable(
            f"The kubeconfig credential plugin {plugin.command!r} failed with exit code {completed.returncode}."
        )
    try:
        status = cast(dict[str, Any], json.loads(completed.stdout)).get("status") or {}
        token = str(status["token"])
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise _unavailable(
            f"The kubeconfig credential plugin {plugin.command!r} returned no token (client certificates from "
            "exec plugins are not supported)."
        ) from error
    expires: datetime | None = None
    raw_expiry = status.get("expirationTimestamp")
    if isinstance(raw_expiry, str):
        try:
            expires = datetime.fromisoformat(raw_expiry.replace("Z", "+00:00"))
        except ValueError:
            expires = None
    return SecretStr(token), expires


# ----------------------------------------------------------------------------------------------------------- loading


def in_cluster_config(
    *, env: Mapping[str, str] | None = None, service_account_dir: Path = SERVICE_ACCOUNT_DIR
) -> KubeConfig | None:
    """The in-cluster configuration, or None when not running in a pod with a service-account token."""
    env = os.environ if env is None else env
    host = env.get("KUBERNETES_SERVICE_HOST")
    port = env.get("KUBERNETES_SERVICE_PORT", "443")
    token_file = service_account_dir / "token"
    if not host or not token_file.is_file():
        return None
    if ":" in host and not host.startswith("["):  # IPv6 literal
        host = f"[{host}]"
    ca_file = service_account_dir / "ca.crt"
    namespace_file = service_account_dir / "namespace"
    namespace = namespace_file.read_text(encoding="utf-8").strip() if namespace_file.is_file() else None
    return KubeConfig(
        server=f"https://{host}:{port}",
        token_file=token_file,
        ca_file=ca_file if ca_file.is_file() else None,
        namespace=namespace,
        source="in-cluster",
    )


def _named(entries: object, name: str, kind: str, path: Path) -> dict[str, Any]:
    for entry in cast(list[dict[str, Any]], entries or []):
        if entry.get("name") == name:
            return cast(dict[str, Any], entry.get(kind) or {})
    raise _unavailable(f"The kubeconfig {path} has no {kind} named {name!r}.")


def _relative(base: Path, value: object) -> Path | None:
    if not value:
        return None
    candidate = Path(str(value)).expanduser()
    return candidate if candidate.is_absolute() else base.parent / candidate


def _decode(value: object) -> str | None:
    if not value:
        return None
    try:
        return base64.b64decode(str(value)).decode("utf-8")
    except (ValueError, UnicodeDecodeError) as error:
        raise _unavailable("The kubeconfig holds base64 data that does not decode.") from error


def kubeconfig_from_file(path: Path, *, context: str | None = None) -> KubeConfig:
    """Parse one kubeconfig file. Relative file paths in it are relative to the file, as kubectl does."""
    try:
        document = cast(dict[str, Any], yaml.safe_load(path.read_text(encoding="utf-8")) or {})
    except (OSError, yaml.YAMLError) as error:
        raise _unavailable(f"Cannot read the kubeconfig {path}.") from error
    context_name = context or document.get("current-context")
    if not context_name:
        raise _unavailable(f"The kubeconfig {path} has no current context. Run: kubectl config use-context <name>")
    ctx = _named(document.get("contexts"), str(context_name), "context", path)
    cluster = _named(document.get("clusters"), str(ctx.get("cluster", "")), "cluster", path)
    user: dict[str, Any] = _named(document.get("users"), str(ctx["user"]), "user", path) if ctx.get("user") else {}

    server = cluster.get("server")
    if not server:
        raise _unavailable(f"The kubeconfig {path} names no API server for context {context_name!r}.")
    if user.get("auth-provider"):
        raise _unavailable("kubeconfig auth-provider entries are not supported; use an exec plugin or a token.")

    exec_plugin: ExecPlugin | None = None
    exec_spec = cast(dict[str, Any] | None, user.get("exec"))
    if exec_spec:
        env_entries = cast(list[dict[str, Any]], exec_spec.get("env") or [])
        exec_plugin = ExecPlugin(
            command=str(exec_spec.get("command", "")),
            args=tuple(str(arg) for arg in cast(list[object], exec_spec.get("args") or [])),
            env={str(item.get("name")): str(item.get("value", "")) for item in env_entries},
        )

    cert = _decode(user.get("client-certificate-data"))
    key = _decode(user.get("client-key-data"))
    cert_file = _relative(path, user.get("client-certificate"))
    key_file = _relative(path, user.get("client-key"))
    try:
        if cert is None and cert_file is not None:
            cert = cert_file.read_text(encoding="utf-8")
        if key is None and key_file is not None:
            key = key_file.read_text(encoding="utf-8")
    except OSError as error:
        raise _unavailable("Cannot read the kubeconfig's client certificate or key file.") from error

    token = user.get("token")
    return KubeConfig(
        server=str(server),
        token=SecretStr(str(token)) if token else None,
        token_file=_relative(path, user.get("tokenFile")),
        exec_plugin=exec_plugin,
        ca_file=_relative(path, cluster.get("certificate-authority")),
        ca_data=_decode(cluster.get("certificate-authority-data")),
        client_cert_data=SecretStr(cert) if cert else None,
        client_key_data=SecretStr(key) if key else None,
        insecure_skip_tls_verify=bool(cluster.get("insecure-skip-tls-verify", False)),
        namespace=str(ctx["namespace"]) if ctx.get("namespace") else None,
        source=f"kubeconfig {path}",
    )


def load_kube_config(
    *,
    env: Mapping[str, str] | None = None,
    service_account_dir: Path = SERVICE_ACCOUNT_DIR,
    context: str | None = None,
) -> KubeConfig:
    """In-cluster first, then ``KUBECONFIG`` / ``~/.kube/config``. Raises ``kubernetes_unavailable`` saying what was
    tried when neither exists."""
    env = os.environ if env is None else env
    found = in_cluster_config(env=env, service_account_dir=service_account_dir)
    if found is not None:
        return found
    configured = env.get("KUBECONFIG", "")
    candidates = [Path(item).expanduser() for item in configured.split(os.pathsep) if item]
    if not candidates:
        candidates = [Path(env.get("HOME", str(Path.home()))) / ".kube" / "config"]
    for candidate in candidates:
        if candidate.is_file():
            return kubeconfig_from_file(candidate, context=context)
    tried = ", ".join(str(path) for path in candidates)
    raise _unavailable(
        f"No Kubernetes configuration: not running in a cluster, and no kubeconfig at {tried}. "
        "Run the worker in the cluster with its service account, or set KUBECONFIG."
    )
