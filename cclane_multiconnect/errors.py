"""Errors. Fail ends a command with its message; the subclasses name why, so the hub can map
them to HTTP answers and the client can map those answers back to the same classes."""
from __future__ import annotations


class Fail(Exception):
    """A command fails with this message and exit code (1 = usage or state, 2 = no cclane)."""

    def __init__(self, message: str, code: int = 1):
        super().__init__(message)
        self.code = code


class BadRequest(Fail):
    """The request breaks a rule (a name, an id, the body)."""


class TooLarge(Fail):
    """The message or the request is over its size limit."""


class NotFound(Fail):
    """No such message or machine, as far as the caller may know."""


class Forbidden(Fail):
    """The caller may not do this (another machine's message, an unknown or unapproved device)."""


class Conflict(Fail):
    """The thing is not in a state that allows this (id reused, not delivered yet...)."""


class MethodNotAllowed(Fail):
    """The path exists, the method does not."""


HTTP_STATUS = {BadRequest: 400, Forbidden: 403, NotFound: 404, MethodNotAllowed: 405,
               Conflict: 409, TooLarge: 413}
