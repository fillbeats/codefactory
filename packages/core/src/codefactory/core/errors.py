"""Code Factory's error types. ``message`` is always safe to show a user; ``code`` is stable for machines."""

from codefactory.contracts import ErrorInfo


class CodeFactoryError(Exception):
    """Base error. Never put secrets, tokens or environment values in ``message``."""

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable

    def to_info(self) -> ErrorInfo:
        return ErrorInfo(code=self.code, message=self.message)

    def __repr__(self) -> str:
        return f"{type(self).__name__}(code={self.code!r}, message={self.message!r}, retryable={self.retryable})"


class ConfigError(CodeFactoryError):
    """Missing or invalid configuration: settings, profiles, command-line options."""


class SandboxError(CodeFactoryError):
    """A sandbox could not be created, reached or destroyed."""


class RepoError(CodeFactoryError):
    """The repository could not be read, copied in or diffed."""


class AgentError(CodeFactoryError):
    """The agent or its model failed."""


class LimitError(CodeFactoryError):
    """A limit was reached: time, budget or iterations."""
