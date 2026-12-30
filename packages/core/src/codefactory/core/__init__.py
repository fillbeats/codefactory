"""Code Factory core: settings, logging, errors, ids and clock."""

from codefactory.core.clock import Clock, SystemClock
from codefactory.core.errors import (
    AgentError,
    CodeFactoryError,
    ConfigError,
    LimitError,
    RepoError,
    SandboxError,
)
from codefactory.core.files import write_all
from codefactory.core.ids import new_id
from codefactory.core.keys import keys_said, looks_like_key, looks_random, mask_keys, strong, text_in_base64
from codefactory.core.logging import (
    KEY_ACROSS_LINES,
    KEY_IN_BASE64,
    KEY_WORDS,
    REDACTED,
    configure_logging,
    get_logger,
    hidden_values,
    hide_values,
    is_key_line,
    log_context,
    redact_patch,
    redact_record,
    redact_text,
    redact_tokens,
    redact_value,
)
from codefactory.core.patches import AddedLine, added_lines, diff_path
from codefactory.core.settings import Settings, lookup_env, lookup_secret
from codefactory.core.text import printable, storable_json, storable_text
from codefactory.core.urls import SANDBOX_HOST_ALIAS, host_side_url, split_url

__all__ = [
    "KEY_ACROSS_LINES",
    "KEY_IN_BASE64",
    "KEY_WORDS",
    "REDACTED",
    "SANDBOX_HOST_ALIAS",
    "AddedLine",
    "AgentError",
    "Clock",
    "CodeFactoryError",
    "ConfigError",
    "LimitError",
    "RepoError",
    "SandboxError",
    "Settings",
    "SystemClock",
    "added_lines",
    "configure_logging",
    "diff_path",
    "get_logger",
    "hidden_values",
    "hide_values",
    "host_side_url",
    "is_key_line",
    "keys_said",
    "log_context",
    "looks_like_key",
    "looks_random",
    "lookup_env",
    "lookup_secret",
    "mask_keys",
    "new_id",
    "printable",
    "redact_patch",
    "redact_record",
    "redact_text",
    "redact_tokens",
    "redact_value",
    "split_url",
    "storable_json",
    "storable_text",
    "strong",
    "text_in_base64",
    "write_all",
]
