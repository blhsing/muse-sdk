"""Typed events and results yielded by a turn.

Event ``type`` strings are stable and mirror the Codex SDK's shape
(``turn.started``, ``message.delta``, ``turn.completed`` ...) so the same
vocabulary works in Python, in the JSONL app-server protocol, and in any
thin client built on top of it. Every event serializes with ``to_dict()``.
"""
from __future__ import annotations

import dataclasses
import time
from typing import Any, Optional
from urllib.parse import urlsplit


def _now_ms():
    return int(time.time() * 1000)


@dataclasses.dataclass
class Event:
    type: str
    thread_id: Optional[str] = None
    at_ms: int = dataclasses.field(default_factory=_now_ms)

    def to_dict(self):
        out = {}
        for f in dataclasses.fields(self):
            value = getattr(self, f.name)
            # TurnResult holds the event list (including the terminal
            # event itself); its own to_dict excludes events, so use it
            # instead of recursing through dataclasses.asdict.
            out[f.name] = value.to_dict() if isinstance(value, TurnResult) else value
        return out


@dataclasses.dataclass
class TurnStarted(Event):
    type: str = "turn.started"
    prompt: str = ""
    baseline_seq: int = 0


@dataclasses.dataclass
class UserMessage(Event):
    """A user message landed in the thread (the prompt, or a steer)."""
    type: str = "message.user"
    seq: Optional[int] = None
    message_id: Optional[str] = None
    text: str = ""


@dataclasses.dataclass
class SteerSent(Event):
    """A mid-turn follow-up was sent; the turn now waits for its reply."""
    type: str = "turn.steer_sent"
    text: str = ""
    baseline_seq: int = 0


@dataclasses.dataclass
class MessageDelta(Event):
    """Assistant text grew. ``delta`` is the new suffix, ``text`` the whole.

    ``source`` is ``live`` (delta.text_append from the subscription) or
    ``history`` (diffed from the still-being-written history message).
    One turn locks onto whichever source speaks first, so concatenating
    ``delta`` values never double-counts.
    """
    type: str = "message.delta"
    seq: Optional[int] = None
    message_id: Optional[str] = None
    delta: str = ""
    text: str = ""
    source: str = "history"


@dataclasses.dataclass
class MessageCompleted(Event):
    type: str = "message.completed"
    seq: Optional[int] = None
    message_id: Optional[str] = None
    text: str = ""
    status: Optional[str] = None
    files: list = dataclasses.field(default_factory=list)
    choices: list = dataclasses.field(default_factory=list)
    # Proactive pushes (background task updates etc.) point reply_to at
    # themselves; they are reported but never satisfy a turn.
    push: bool = False


@dataclasses.dataclass
class Presentation(Event):
    """A file/image/card the agent presented (delta.presentation)."""
    type: str = "presentation"
    seq: Optional[int] = None
    kind: Optional[str] = None
    text: str = ""
    data: dict = dataclasses.field(default_factory=dict)
    files: list = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class AgentStatus(Event):
    type: str = "agent.status"
    status: str = ""
    detail: str = ""
    task_id: Optional[str] = None


@dataclasses.dataclass
class ApprovalRequested(Event):
    """The agent is blocked on a human approval (sentinel service).

    Decide from any thread with ``client.decide_approval(...)``, or pass an
    ``on_approval`` callback to the turn to decide programmatically.
    """
    type: str = "approval.requested"
    approval_id: str = ""
    summary: str = ""
    action: str = ""
    options: list = dataclasses.field(default_factory=list)
    revision: Optional[int] = None
    raw: dict = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class ToolCallEvent(Event):
    """The model asked to call a client-side tool."""
    type: str = "tool.call"
    call_id: str = ""
    name: str = ""
    arguments: dict = dataclasses.field(default_factory=dict)
    round: int = 1


@dataclasses.dataclass
class ToolResultEvent(Event):
    """A client-side tool finished or returned an error."""
    type: str = "tool.result"
    call_id: str = ""
    name: str = ""
    result: object = None
    error: Optional[str] = None
    round: int = 1


@dataclasses.dataclass
class RawEvent(Event):
    """An unmapped history/live event (only with include_raw_events=True)."""
    type: str = "raw"
    name: str = ""
    payload: dict = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class TurnCompleted(Event):
    type: str = "turn.completed"
    result: Optional["TurnResult"] = None


@dataclasses.dataclass
class TurnInterrupted(Event):
    type: str = "turn.interrupted"
    result: Optional["TurnResult"] = None
    interrupt_error: Optional[str] = None


@dataclasses.dataclass
class TurnFailed(Event):
    type: str = "turn.failed"
    error: str = ""
    result: Optional["TurnResult"] = None


@dataclasses.dataclass
class Message:
    seq: Optional[int]
    message_id: Optional[str]
    role: str
    text: str
    status: Optional[str] = None
    files: list = dataclasses.field(default_factory=list)
    choices: list = dataclasses.field(default_factory=list)
    push: bool = False
    raw: dict = dataclasses.field(default_factory=dict)

    def to_dict(self):
        return dataclasses.asdict(self)


@dataclasses.dataclass
class TurnResult:
    """The collected outcome of one turn (Codex: TurnResult / RunResult)."""
    thread_id: Optional[str]
    status: str  # completed | interrupted | failed | timeout
    final_response: str = ""
    messages: list = dataclasses.field(default_factory=list)   # list[Message]
    events: list = dataclasses.field(default_factory=list)     # list[Event]
    steers: list = dataclasses.field(default_factory=list)     # list[str]
    structured_output: Any = None
    # Client-side tool calls the model requested. In executor mode these
    # were already run and the loop continued; without an executor they
    # are the caller's to run (status stays "completed").
    tool_calls: list = dataclasses.field(default_factory=list)  # list[ToolCall]
    tool_rounds: int = 0
    error: Optional[str] = None
    started_at_ms: int = dataclasses.field(default_factory=_now_ms)
    finished_at_ms: Optional[int] = None
    task_id: Optional[str] = None

    @property
    def items(self):
        """Codex-style alias: every message the turn produced."""
        return self.messages

    @property
    def web_sources(self):
        """URLs from the native agent's external_link presentations, in order."""
        sources = []
        for event in self.events:
            if not isinstance(event, Presentation) or event.kind != "external_link":
                continue
            url = event.data.get("url")
            if not isinstance(url, str) or any(c.isspace() for c in url):
                continue
            try:
                parsed = urlsplit(url)
                if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None:
                    continue
            except ValueError:
                continue
            if url not in sources:
                sources.append(url)
        return sources

    def to_dict(self):
        return {
            "thread_id": self.thread_id,
            "status": self.status,
            "web_sources": self.web_sources,
            "task_id": self.task_id,
            "final_response": self.final_response,
            "messages": [m.to_dict() for m in self.messages],
            "steers": list(self.steers),
            "structured_output": self.structured_output,
            "tool_calls": [c.to_dict() for c in self.tool_calls],
            "tool_rounds": self.tool_rounds,
            "error": self.error,
            "started_at_ms": self.started_at_ms,
            "finished_at_ms": self.finished_at_ms,
        }
