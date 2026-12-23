"""muse_sdk: drive your personal muse.ai agent programmatically.

Threads, turns, streaming events, mid-turn steering, interrupts and
approval handling -- the Codex SDK shape, for Muse. See README.md.
"""
from .auth import MuseConfig
from .reasoning import ReasoningEffort, REASONING_EFFORTS
from .client import (AsyncMuseClient, AsyncThread, AsyncTurnHandle,
                     MuseClient, Thread, ThreadInfo, TurnHandle)
from .errors import (AuthError, ConnectionClosedError, GatewayError,
                     MuseError, StructuredOutputError, TurnCompletedError,
                     TurnError, TurnTimeoutError)
from .events import (AgentStatus, ApprovalRequested, Event, Message,
                     MessageCompleted, MessageDelta, Presentation, RawEvent,
                     SteerSent, ToolCallEvent, ToolResultEvent, TurnCompleted,
                     TurnFailed, TurnInterrupted, TurnResult, TurnStarted,
                     UserMessage)
from .images import ImageInput
from .tools import ToolCall, ToolDef

__version__ = "0.1.0"

__all__ = [
    "MuseClient", "AsyncMuseClient", "Thread", "AsyncThread",
    "TurnHandle", "AsyncTurnHandle", "ThreadInfo", "MuseConfig",
    "Event", "TurnStarted", "UserMessage", "SteerSent", "MessageDelta",
    "MessageCompleted", "Presentation", "AgentStatus", "ApprovalRequested",
    "ToolCallEvent", "ToolResultEvent",
    "RawEvent", "TurnCompleted", "TurnInterrupted", "TurnFailed",
    "Message", "TurnResult", "ToolCall", "ToolDef", "ImageInput",
    "MuseError", "AuthError", "GatewayError", "ConnectionClosedError",
    "TurnError", "TurnCompletedError", "TurnTimeoutError",
    "StructuredOutputError", "ReasoningEffort", "REASONING_EFFORTS",
    "__version__",
]
