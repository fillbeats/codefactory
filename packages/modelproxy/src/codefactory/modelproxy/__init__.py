"""Code Factory model proxy (step 5): sandboxes get a per-task token, so the real Vizhi key never enters a
sandbox (D-8, D-16).

``ModelProxy`` is the in-process service a worker runs (grants + server); it satisfies the runner's ``ModelAccess``
port. ``ModelProxyApp`` is the ASGI app on its own, ``ModelGrants`` the grant table.
"""

from codefactory.modelproxy.app import DEFAULT_MAX_REQUEST_BYTES, ModelProxyApp, merged_tags
from codefactory.modelproxy.claude import ClaudeAuth, ClaudeGrant, ClaudePassthrough
from codefactory.modelproxy.grants import TOKEN_PREFIX, Grant, GrantState, ModelGrants, UpstreamResolver
from codefactory.modelproxy.server import ModelProxy, ModelProxyServer, UserKey, parse_bind
from codefactory.modelproxy.upstream import Upstream, upstream_from_env, upstream_with_key

__all__ = [
    "DEFAULT_MAX_REQUEST_BYTES",
    "TOKEN_PREFIX",
    "ClaudeAuth",
    "ClaudeGrant",
    "ClaudePassthrough",
    "Grant",
    "GrantState",
    "ModelGrants",
    "ModelProxy",
    "ModelProxyApp",
    "ModelProxyServer",
    "Upstream",
    "UpstreamResolver",
    "UserKey",
    "merged_tags",
    "parse_bind",
    "upstream_from_env",
    "upstream_with_key",
]
