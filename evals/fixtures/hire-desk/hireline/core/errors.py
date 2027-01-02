"""Errors the API turns into status codes."""

from __future__ import annotations


class HireError(Exception):
    status = 500
    code = "internal"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class ValidationError(HireError):
    status = 400
    code = "invalid"


class NotFoundError(HireError):
    status = 404
    code = "not_found"


class ConflictError(HireError):
    status = 409
    code = "conflict"


class StateError(HireError):
    status = 422
    code = "not_allowed"
