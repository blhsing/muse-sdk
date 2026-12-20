"""Exception types for muse_sdk."""
from __future__ import annotations


class MuseError(RuntimeError):
    """Base class for every error this SDK raises on purpose."""


class AuthError(MuseError):
    """No usable muse.ai login (missing or expired credentials)."""


class GatewayError(MuseError):
    """The gateway answered with an error status, or a malformed payload."""

    def __init__(self, status, payload):
        super().__init__(f"gateway status={status} payload={payload!r}")
        self.status = status
        self.payload = payload


class ConnectionClosedError(MuseError):
    """The gateway WebSocket closed or was lost mid-request."""


class TurnError(MuseError):
    """A turn could not be started, steered or completed as asked."""


class TurnCompletedError(TurnError):
    """Steering/interrupting a turn that already finished.

    Start a new turn on the same thread instead; the conversation context
    carries over exactly as it would for a follow-up message in the app.
    """


class TurnTimeoutError(TurnError, TimeoutError):
    """The turn did not finish within its timeout.

    The agent may still be working in the thread; this only means the SDK
    stopped waiting. Check the thread history before sending more work.
    """


class StructuredOutputError(TurnError):
    """The final response was not JSON matching the requested schema."""

    def __init__(self, message, raw_text=""):
        super().__init__(message)
        self.raw_text = raw_text
