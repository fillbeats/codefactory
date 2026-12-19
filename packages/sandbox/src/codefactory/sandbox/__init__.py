"""Code Factory sandbox manager: the SandboxProvider protocol and its drivers (brief §4.2).

Only this package imports ``docker``. Test doubles live in ``codefactory.sandbox.testing``.
"""

from codefactory.sandbox.base import (
    LABEL_CREATED_AT,
    LABEL_EXPIRES_AT,
    LABEL_MANAGED,
    LABEL_OWNER,
    LABEL_TASK_ID,
    SandboxInfo,
    SandboxProvider,
)
from codefactory.sandbox.docker_provider import DockerSandboxProvider

__all__ = [
    "LABEL_CREATED_AT",
    "LABEL_EXPIRES_AT",
    "LABEL_MANAGED",
    "LABEL_OWNER",
    "LABEL_TASK_ID",
    "DockerSandboxProvider",
    "SandboxInfo",
    "SandboxProvider",
]
