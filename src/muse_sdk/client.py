"""The SDK surface: client, thread, turn.

Shaped after the Codex SDK (Python flavour, the one with steering):

    from muse_sdk import MuseClient

    with MuseClient() as muse:
        thread = muse.start_thread(title="release notes")
        result = thread.run("Summarize my unread mail")
        print(result.final_response)

        turn = thread.turn("Refactor the parser and run the tests")
        for event in turn.stream():
            if needs_redirect(event):
                turn.steer("Actually, keep the old API surface.")
        print(turn.wait().final_response)

A *thread* is a Muse chat (the main chat, or a side chat). A *turn* is
one prompt plus everything the agent does until it settles. Steering sends
a follow-up message into the same thread while the turn is still running
-- the same thing typing in the app mid-turn does -- and the turn then
waits for the reply to that follow-up before completing. Interrupting
calls ``chat.cancel`` for the thread.

Completion is judged from ``chat.history`` (the source of truth), with the
live ``chat.subscribe`` delta stream used for low-latency text when it
speaks first. A turn completes when a genuine assistant reply has landed
after the last prompt/steer and the thread has then been quiet for
``quiet_seconds`` (presentations and generated media arrive as separate
events after the text reply, so first-reply alone is too early).
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import queue as queue_mod
import re
import threading
import time

from .auth import MuseConfig
from .errors import (ConnectionClosedError, GatewayError,
                     StructuredOutputError, TurnCompletedError, TurnError,
                     TurnTimeoutError)
from .events import (AgentStatus, ApprovalRequested, Message,
                     MessageCompleted, MessageDelta, Presentation, RawEvent,
                     SteerSent, ToolCallEvent, ToolResultEvent, TurnCompleted,
                     TurnFailed, TurnInterrupted, TurnResult, TurnStarted,
                     UserMessage)
from .images import normalize_image
from .tools import (normalize_tool_choice, normalize_tools, parse_tool_calls,
                    tool_results_prompt, tools_instruction)

CAPABILITIES = ["delta_stream", "chat_cancel"]
_SANDBOX_RE = re.compile(r"sandbox://[^\s)\]\"'>]+")
_WIDGET_RE = re.compile(r"\[?\[hatch_widget:[^\]]+\]\]?")
_UPLOAD_RE = re.compile(r"\[image:[^\]]+\]")


# -- history event mapping -----------------------------------------------------

def _payload(ev):
    p = ev.get("payload")
    return p if isinstance(p, dict) else {}


def _plain(s):
    return s.replace("\u2068", "").replace("\u2069", "") if isinstance(s, str) else s


def _reply_relation(ev, payload):
    target = ev.get("reply_to_message_id") or payload.get("reply_to_message_id") or None
    mid = payload.get("message_id") or ev.get("message_id")
    if target and target == mid:
        return None, True   # proactive push points at itself
    return target, False


def _event_resources(ev):
    p = _payload(ev)
    found = {}

    def add(item, kind):
        if isinstance(item, str):
            item = {"path": item}
        if not isinstance(item, dict):
            return
        path = item.get("path") or (item.get("variants") or {}).get("original")
        if not path or not (path.startswith("sandbox://") or "/media/raw/" in path):
            return
        if item.get("missing"):
            return
        r = found.setdefault(path, {"path": path})
        r.setdefault("kind", kind)
        for k in ("mime", "byte_len", "label", "variants"):
            if item.get(k) is not None:
                r[k] = item[k]

    data = p.get("data") if isinstance(p.get("data"), dict) else {}
    for key, val in data.items():
        if isinstance(val, list):
            for item in val:
                add(item, key.rstrip("s"))
        elif isinstance(val, dict) and val.get("path"):
            add(val, key)
    for src in (ev.get("resources"), p.get("resources")):
        for item in src or []:
            add(item, "resource")
    for text in (p.get("fallback_text"), data.get("fallback_text"),
                 p.get("display_text"), p.get("content")):
        if isinstance(text, str):
            for m in _SANDBOX_RE.findall(text):
                add(m, "link")
    return list(found.values())


def _choices(p):
    rows = []
    for w in p.get("widgets") or []:
        if not isinstance(w, dict) or w.get("kind") != "option":
            continue
        opts = [o for o in (w.get("data") or {}).get("options") or []
                if isinstance(o, str) and o]
        if opts:
            rows.append({"id": w.get("widget_id"), "options": opts})
    return rows


def _to_message(ev):
    name = ev.get("event_name")
    if name not in ("message.user", "message.assistant"):
        return None
    p = _payload(ev)
    text = _plain(p.get("display_text") or p.get("content") or ev.get("display_text") or "")
    files = _event_resources(ev)
    picks = _choices(p)
    if picks:
        text = _WIDGET_RE.sub("", text)
    if files:
        text = _UPLOAD_RE.sub("", text)
    text = text.strip()
    if not text and not files and not picks:
        return None
    _, self_reference = _reply_relation(ev, p)
    return Message(
        seq=ev.get("seq"),
        message_id=p.get("message_id") or ev.get("message_id"),
        role="assistant" if name == "message.assistant" else "user",
        text=text,
        status=p.get("status"),
        files=files,
        choices=picks,
        push=name == "message.assistant" and self_reference,
        raw=ev,
    )


def _is_reply(ev, baseline):
    """True for a genuine, finished assistant reply after ``baseline``."""
    if ev.get("event_name") != "message.assistant":
        return False
    if (ev.get("seq") or 0) <= baseline:
        return False
    p = _payload(ev)
    _, self_reference = _reply_relation(ev, p)
    if self_reference:
        return False
    if not (p.get("display_text") or p.get("content")):
        return False
    # Still being written: no status yet, text would be cut short.
    return bool(p.get("status"))


def _transcript_text(payload):
    tr = payload.get("transcript")
    msgs = tr.get("messages") if isinstance(tr, dict) else None
    if not isinstance(msgs, list) or not msgs:
        return "", False
    last = msgs[-1]
    if not isinstance(last, dict):
        return "", False
    parts, commentary_only, seen_text = [], True, False
    for c in last.get("content") or []:
        if isinstance(c, dict) and c.get("type") == "text" and c.get("text"):
            seen_text = True
            parts.append(c["text"])
            if str(c.get("recipient") or "").lower() != "commentary":
                commentary_only = False
    return "".join(parts), seen_text and commentary_only


def _approval_row(a):
    if not isinstance(a, dict) or not a.get("approval_id"):
        return None
    display = a.get("display") if isinstance(a.get("display"), dict) else {}

    def text(*vals):
        for v in vals:
            if isinstance(v, str) and v.strip():
                return _plain(v).strip()
        return ""

    options = []
    for o in a.get("decision_options") or []:
        if isinstance(o, str):
            options.append({"kind": o, "label": o.replace("_", " "), "scope": None})
        elif isinstance(o, dict) and o.get("kind"):
            lab = o.get("label") if isinstance(o.get("label"), dict) else {}
            options.append({
                "kind": o["kind"],
                "label": text(o.get("label_text"), lab.get("kind")) or o["kind"],
                "scope": o.get("scope") or lab.get("scope"),
            })
    return {
        "approval_id": a["approval_id"],
        "summary": text(display.get("short_explanation"),
                        display.get("purpose_summary"),
                        display.get("rich_explanation"),
                        a.get("purpose_summary"), a.get("short_explanation")),
        "action": text(display.get("action_description"),
                       display.get("action_label"),
                       display.get("display_name"), a.get("display_name"),
                       "Approval needed"),
        "options": options,
        "revision": a.get("message_revision"),
        "session_id": a.get("session_scope_id") or a.get("session_id"),
        "raw": a,
    }


# -- structured output ----------------------------------------------------------

def _schema_instruction(schema):
    return ("\n\nReply with ONLY a JSON value matching this JSON Schema. "
            "No prose, no markdown fences.\n"
            + json.dumps(schema, ensure_ascii=False))


def _parse_structured(text, schema):
    raw = (text or "").strip()
    candidate = raw
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", raw, re.S)
    if fence:
        candidate = fence.group(1)
    try:
        value = json.loads(candidate)
    except ValueError:
        # Last resort: the outermost {...} or [...] span.
        m = re.search(r"(\{.*\}|\[.*\])", candidate, re.S)
        if not m:
            raise StructuredOutputError(
                "final response is not JSON", raw_text=raw) from None
        try:
            value = json.loads(m.group(1))
        except ValueError:
            raise StructuredOutputError(
                "final response is not valid JSON", raw_text=raw) from None
    _validate_schema(value, schema, "$")
    return value


def _validate_schema(value, schema, path):
    """Small JSON-Schema subset: type, required, properties, items, enum."""
    if not isinstance(schema, dict):
        return
    if "enum" in schema and value not in schema["enum"]:
        raise StructuredOutputError(f"{path} not in enum {schema['enum']!r}")
    t = schema.get("type")
    types = t if isinstance(t, list) else [t] if t else []
    ok = True
    for one in types:
        ok = {
            "object": isinstance(value, dict),
            "array": isinstance(value, list),
            "string": isinstance(value, str),
            "number": isinstance(value, (int, float)) and not isinstance(value, bool),
            "integer": isinstance(value, int) and not isinstance(value, bool),
            "boolean": isinstance(value, bool),
            "null": value is None,
        }.get(one, True)
        if ok:
            break
    if types and not ok:
        raise StructuredOutputError(f"{path} should be {t}, got {type(value).__name__}")
    if isinstance(value, dict):
        for key in schema.get("required") or []:
            if key not in value:
                raise StructuredOutputError(f"{path} missing required {key!r}")
        for key, sub in (schema.get("properties") or {}).items():
            if key in value:
                _validate_schema(value[key], sub, f"{path}.{key}")
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for i, item in enumerate(value):
            _validate_schema(item, schema["items"], f"{path}[{i}]")


def _prompt_items(prompt, output_schema=None):
    if isinstance(prompt, str):
        text = prompt
        if output_schema is not None:
            text += _schema_instruction(output_schema)
        return [{"type": "text", "text": text}], prompt
    if isinstance(prompt, dict):
        return [prompt], str(prompt.get("text") or "")
    items = list(prompt)
    text = "\n".join(str(i.get("text")) for i in items
                     if isinstance(i, dict) and i.get("type") == "text")
    if output_schema is not None:
        items = items + [{"type": "text", "text": _schema_instruction(output_schema)}]
    return items, text


# -- client ---------------------------------------------------------------------

@dataclasses.dataclass
class ThreadInfo:
    session_id: str
    title: str = ""
    is_thread: bool = False
    pinned: bool = False
    archived: bool = False
    updated_at_ms: int = 0


class MuseClient:
    """Synchronous client. One gateway connection, shared by all threads.

    ``transport`` injects a pre-built gateway (tests, custom auth);
    otherwise the connection is made lazily from ``MuseConfig`` on first
    use. Safe to call from several threads at once: the transport
    multiplexes, and steering/interrupting/approving from another thread
    while a turn streams is the intended use.
    """

    def __init__(self, config=None, transport=None, **config_kwargs):
        self.config = config or MuseConfig(**config_kwargs)
        self._transport = transport
        self._lock = threading.Lock()
        self._main_session_id = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # -- connection ---------------------------------------------------------
    def gateway(self):
        with self._lock:
            if self._transport is None or getattr(self._transport, "closed", False):
                self._transport = self.config.connect_gateway()
            return self._transport

    def reconnect(self):
        with self._lock:
            old, self._transport = self._transport, None
            if old is not None:
                try:
                    old.close()
                except Exception:
                    pass
            self._transport = self.config.connect_gateway(fresh_tokens=True)
            return self._transport

    def close(self):
        with self._lock:
            gw, self._transport = self._transport, None
        if gw is not None:
            gw.close()

    @property
    def vm_id(self):
        return self.gateway().vm_id

    def _read_call(self, method, **kw):
        """Unary read with one reconnect-and-retry on a lost connection.

        Only for idempotent reads (history, lists). Sends are never
        retried automatically: a lost ack cannot tell whether the message
        landed, and a duplicate prompt is worse than an error.
        """
        try:
            return self.gateway().call_json(method, **kw)
        except (ConnectionClosedError, ConnectionError, TimeoutError):
            return self.reconnect().call_json(method, **kw)

    # -- raw / account --------------------------------------------------------
    def call_json(self, method, path_params=None, body=None, query=None, timeout=None):
        """Escape hatch: any of the gateway methods in routes.json."""
        return self.gateway().call_json(method, path_params=path_params,
                                        body=body, query=query, timeout=timeout)

    raw = call_json

    def status(self):
        sess = self._read_call("sessions.list")
        return {
            "vm_id": self.gateway().vm_id,
            "sessions": len(sess.get("sessions", [])),
            "unread": self._read_call("chat.unread_count"),
            "identity": self._read_call("identity"),
        }

    def download_file(self, ref, dest=None, timeout=300):
        data = self.gateway().download_file(ref, timeout=timeout)
        if dest:
            with open(dest, "wb") as fh:
                fh.write(data)
        return data

    def upload_image(self, image):
        """Normalize an image into a chat.stream image item dict.

        Images travel inline (base64) in the send items, exactly like
        the web client; the server persists them to the workspace.
        Prefer ``thread.run(..., images=[...])`` over using this raw.
        """
        import base64 as _b64
        normalized = normalize_image(image, fetch_url=self._fetch_image_url)
        return {"type": "image", "mime_type": normalized.mime,
                "data_base64": _b64.b64encode(normalized.data).decode(),
                "filename": normalized.filename}

    def _fetch_image_url(self, url):
        from curl_cffi import requests as rq
        kw = {"impersonate": "chrome", "timeout": 60}
        if self.config.proxy:
            kw["proxy"] = self.config.proxy
        if self.config.ca_bundle:
            kw["verify"] = self.config.ca_bundle
        resp = rq.get(url, **kw)
        resp.raise_for_status()
        mime = (resp.headers.get("content-type") or "").split(";")[0] or None
        return resp.content, mime

    # -- threads --------------------------------------------------------------
    def main_thread(self):
        """The main chat (no session id)."""
        return Thread(self, None, title="main chat")

    def resume_thread(self, session_id, title=None):
        if not session_id:
            return self.main_thread()
        return Thread(self, session_id, title=title)

    thread_resume = resume_thread

    def start_thread(self, title=None):
        """Create a new side chat and return its Thread."""
        res = self.gateway().call_json(
            "session.start",
            body={"method": "/api/session/start",
                  "params": {"origin": "fresh", "lifecycle": "persistent"}})
        sid = res.get("session_id") or res.get("id")
        if not sid:
            raise GatewayError(-1, f"session.start returned no session id: {res!r}")
        thread = Thread(self, sid, title=title)
        if title:
            try:
                thread.rename(title)
            except (GatewayError, TimeoutError):
                pass  # the chat exists; a failed rename must not hide its id
        return thread

    thread_start = start_thread

    def list_threads(self, include_archived=False):
        d = self._read_call("sessions.list")
        out = []
        for s in d.get("sessions", []):
            info = ThreadInfo(
                session_id=s.get("session_id"),
                title=s.get("title") or "",
                is_thread=bool(s.get("is_thread")),
                pinned=bool(s.get("pinned")),
                archived=bool(s.get("archived")),
                updated_at_ms=s.get("updated_at_ms") or 0,
            )
            if include_archived or not info.archived:
                out.append(info)
        return out

    def _resolve_main_session_id(self):
        if self._main_session_id:
            return self._main_session_id
        try:
            for info in self.list_threads(include_archived=True):
                if not info.is_thread and info.session_id:
                    self._main_session_id = info.session_id
                    break
        except Exception:
            pass
        return self._main_session_id

    # -- approvals --------------------------------------------------------------
    def approvals(self):
        """Pending human approvals, normalized. Empty when none wait."""
        d = self.gateway().call_json("egress.approvals", body={}, timeout=10)
        items = d.get("pending_approvals") or d.get("pending") or []
        rows = []
        now_ms = int(time.time() * 1000)
        for a in items:
            if isinstance(a, dict) and a.get("status") not in (None, "pending"):
                continue
            exp = a.get("request_expires_at_ms") or a.get("expires_at_ms") if isinstance(a, dict) else None
            if isinstance(exp, int) and 0 < exp <= now_ms:
                continue
            row = _approval_row(a)
            if row:
                rows.append(row)
        return rows

    def decide_approval(self, approval_id, decision, scope=None, revision=None):
        body = {"approval_id": approval_id, "decision": decision,
                "notification_channel": "ui"}
        if revision is not None:
            body["expected_message_revision"] = revision
        if scope:
            body["always_scope"] = scope
            if decision == "allow_always":
                body["allow_always_scope"] = scope
        return self.gateway().call_json(
            "egress.approval.decide",
            path_params={"approval_id": approval_id}, body=body)


class Thread:
    """One Muse chat. ``id`` is None for the main chat."""

    def __init__(self, client, session_id, title=None):
        self.client = client
        self.id = session_id
        self.title = title

    def __repr__(self):
        return f"Thread(id={self.id!r}, title={self.title!r})"

    @property
    def is_main(self):
        return self.id is None

    def _scope(self):
        return {"session_id": self.id} if self.id else {}

    def history(self, limit=40):
        d = self.client._read_call("chat.history",
                                   body={"limit": limit, **self._scope()})
        msgs = []
        for ev in sorted(d.get("chat_events", []), key=lambda e: e.get("seq") or 0):
            m = _to_message(ev)
            if m:
                msgs.append(m)
        return msgs

    def _baseline(self):
        d = self.client._read_call("chat.history",
                                   body={"limit": 1, **self._scope()})
        return max((e.get("seq") or 0 for e in d.get("chat_events", [])), default=0)

    def _send(self, items, in_reply_to=None):
        """Send one message; returns the chat.stream ack status (or None).

        The send stream itself only carries an echo and then ends; the
        reply is observed through history/live events by the turn watcher.
        """
        gw = self.client.gateway()
        body = {"items": items, "node_id": self.client.config.node_id,
                "capabilities": CAPABILITIES, **self._scope()}
        if in_reply_to:
            body["in_reply_to"] = in_reply_to
        stream = gw.open_stream("chat.stream", body=body)
        stream.drain()
        status = stream.wait_status(timeout=10)
        if status is not None and status >= 400:
            # Older gateways may want the dict-shaped capabilities muse-cli
            # sends. A non-2xx ack means the message was not accepted, so
            # one retry with the other shape cannot duplicate it.
            body = dict(body, capabilities={})
            stream = gw.open_stream("chat.stream", body=body)
            stream.drain()
            status = stream.wait_status(timeout=10)
            if status is not None and status >= 400:
                raise GatewayError(status, "chat.stream send was refused")
        return status

    def turn(self, prompt, **options):
        """Start a turn now and return its handle (stream/steer/interrupt)."""
        return TurnHandle(self, prompt, **options)

    run_streamed = turn

    def run(self, prompt, **options):
        """Run one turn to completion; returns TurnResult.

        Options: ``timeout`` (s, default 1800, None = no limit),
        ``quiet_seconds`` (default 2.5), ``poll_interval`` (default 1.0),
        ``wait_for`` (``"quiet"`` | ``"first_reply"``),
        ``output_schema`` (dict), ``in_reply_to`` (message id),
        ``on_approval`` (callable), ``include_raw_events`` (bool),
        ``tools`` (callables and/or tool dicts), ``tool_choice``
        (``"auto"`` | ``"none"`` | ``"required"`` | tool name),
        ``on_tool_call`` (executor ``(name, arguments) -> result``; with
        callable tools and no executor the callables run themselves;
        with dict tools and no executor the calls come back on
        ``result.tool_calls``), ``max_tool_rounds`` (default 8),
        ``images`` (paths / bytes / URLs / data URIs).
        """
        return self.turn(prompt, **options).wait()

    # -- session ops ---------------------------------------------------------
    def _session_op(self, kind, title=None):
        if self.is_main:
            raise TurnError(f"cannot {kind} the main chat")
        if kind == "rename":
            body = {"session_id": self.id, "title": title}
        else:
            body = {"method": f"/api/session/{kind}", "session_id": self.id}
        return self.client.gateway().call_json(f"session.{kind}", body=body)

    def rename(self, title):
        res = self._session_op("rename", title)
        self.title = title
        return res

    def archive(self):
        return self._session_op("archive")

    def unarchive(self):
        return self._session_op("unarchive")

    def pin(self):
        return self._session_op("pin")

    def unpin(self):
        return self._session_op("unpin")

    def delete(self):
        return self._session_op("delete")


class TurnHandle:
    """A running turn: stream its events, steer it, interrupt it, wait."""

    def __init__(self, thread, prompt, timeout=1800, quiet_seconds=2.5,
                 poll_interval=1.0, wait_for="quiet", output_schema=None,
                 in_reply_to=None, on_approval=None, include_raw_events=False,
                 approval_poll_interval=3.0, history_limit=50,
                 tools=None, tool_choice=None, on_tool_call=None,
                 max_tool_rounds=8, images=None):
        if wait_for not in ("quiet", "first_reply"):
            raise ValueError("wait_for must be 'quiet' or 'first_reply'")
        if tools and output_schema is not None:
            raise ValueError("tools and output_schema cannot be combined")
        self.thread = thread
        self.client = thread.client
        self.timeout = timeout
        self.quiet_seconds = quiet_seconds
        self.poll_interval = poll_interval
        self.wait_for = wait_for
        self.output_schema = output_schema
        self.on_approval = on_approval
        self.include_raw_events = include_raw_events
        self.approval_poll_interval = approval_poll_interval
        self.history_limit = history_limit
        self.tool_defs = normalize_tools(tools)
        self.tool_choice = normalize_tool_choice(tool_choice, self.tool_defs)
        self.on_tool_call = on_tool_call
        self.max_tool_rounds = max_tool_rounds
        self._tool_round = 0
        # Callable tools execute themselves when no executor is given.
        self._callable_tools = {t.name: t.fn for t in self.tool_defs if t.fn}

        items, prompt_text = _prompt_items(prompt, output_schema)
        if images:
            # The web client sends images inline in chat.stream items;
            # the server stores them under workspace/user/files/ and the
            # history payload gains metadata.attachments.
            import base64 as _b64
            image_items = []
            for image in images:
                normalized = normalize_image(
                    image, fetch_url=self.client._fetch_image_url)
                image_items.append({
                    "type": "image", "mime_type": normalized.mime,
                    "data_base64": _b64.b64encode(normalized.data).decode(),
                    "filename": normalized.filename})
            items = image_items + items
        if self.tool_defs and self.tool_choice != "none":
            instruction = tools_instruction(self.tool_defs, self.tool_choice)
            items = items + [{"type": "text", "text": instruction}]
        self.prompt = prompt_text
        self._events_q = queue_mod.Queue()
        self._lock = threading.Lock()
        self._done = threading.Event()
        self.result = TurnResult(thread_id=thread.id, status="running")
        self._terminal = False
        self._interrupt_requested = False
        self._interrupt_error = None
        self._started = time.monotonic()
        self._last_activity = self._started
        self._awaiting_baseline = None
        self._quiet_deadline = None
        self._max_seq = 0
        self._seen_user = set()
        self._seen_completed = set()
        self._seen_presentation = set()
        self._drafts = {}
        self._delta_source = None
        self._live_text = ""
        self._live_done = None      # (status, text, at_monotonic)
        self._seen_approvals = set()
        self._pending_steer_texts = []  # steers whose user echo is unseen
        self._pending_steer_at = 0.0
        self._last_status = None
        self._live_q = queue_mod.Queue()
        self._live_stream = None

        # Baseline first, before sending: counting an old reply as this
        # turn's answer is the one unforgivable failure here. If the
        # baseline read fails, nothing has been sent yet.
        baseline = thread._baseline()
        self._awaiting_baseline = baseline
        self._max_seq = baseline
        self._emit(TurnStarted(thread_id=thread.id, prompt=prompt_text,
                               baseline_seq=baseline))
        self._subscribe()
        try:
            thread._send(items, in_reply_to=in_reply_to)
        except BaseException:
            self._close_live()
            raise
        self._watcher = threading.Thread(target=self._watch, daemon=True,
                                         name="muse-turn-watcher")
        self._watcher.start()

    # -- public control ---------------------------------------------------------
    @property
    def done(self):
        return self._done.is_set()

    def stream(self):
        """Yield events until the turn reaches a terminal event."""
        while True:
            ev = self._events_q.get()
            yield ev
            if isinstance(ev, (TurnCompleted, TurnInterrupted, TurnFailed)):
                return

    def steer(self, prompt, in_reply_to=None):
        """Send a follow-up prompt into the running turn.

        The agent picks it up the way it picks up a message typed in the
        app mid-turn: running tools finish, the new instruction lands
        before the next model step where possible, and the turn now waits
        for the reply to this steer before completing. Best-effort by
        nature -- a reply already being written may land first; it does
        not satisfy the steer, the following reply does.
        """
        items, text = _prompt_items(prompt)
        with self._lock:
            if self._terminal:
                raise TurnCompletedError(
                    "turn already finished; start a new turn on the thread")
            # True baseline, not just what the watcher has seen: a reply
            # that landed a moment ago must not satisfy this steer.
            baseline = self.thread._baseline()
            self.thread._send(items, in_reply_to=in_reply_to)
            self._awaiting_baseline = max(baseline, self._max_seq)
            self._quiet_deadline = None
            self._last_activity = time.monotonic()
            self.result.steers.append(text)
            self._pending_steer_texts.append(text)
            self._pending_steer_at = time.monotonic()
            self._emit(SteerSent(thread_id=self.thread.id, text=text,
                                 baseline_seq=self._awaiting_baseline))
            return {"sent": True, "baseline_seq": self._awaiting_baseline}

    def interrupt(self):
        """Cancel the agent's current work in this thread (chat.cancel)."""
        with self._lock:
            if self._terminal:
                raise TurnCompletedError("turn already finished")
            self._interrupt_requested = True
            session_id = self.thread.id or self.client._resolve_main_session_id()
            try:
                self.client.gateway().call_json(
                    "chat.cancel",
                    body={"session_id": session_id} if session_id else {},
                    timeout=10)
            except Exception as e:  # noqa: BLE001 - reported on the result
                self._interrupt_error = str(e)
            return {"interrupted": True, "error": self._interrupt_error}

    def wait(self, timeout=None):
        """Block until the turn finishes; returns TurnResult.

        Raises TurnTimeoutError on timeout and TurnError on failure;
        an interrupted turn returns its result normally.
        """
        if not self._done.wait(timeout):
            raise TurnTimeoutError(
                f"turn still running after {timeout}s "
                f"(thread {self.thread.id or 'main'})")
        result = self.result
        if result.status == "timeout":
            raise TurnTimeoutError(result.error or "turn timed out")
        if result.status in ("failed", "tool_rounds_exceeded"):
            raise TurnError(result.error or "turn failed")
        if self.output_schema is not None and result.status == "completed":
            result.structured_output = _parse_structured(
                result.final_response, self.output_schema)
        return result

    # -- event plumbing -----------------------------------------------------------
    def _emit(self, ev):
        self.result.events.append(ev)
        self._events_q.put(ev)

    def _subscribe(self):
        try:
            body = {"capabilities": CAPABILITIES, **self.thread._scope()}
            self._live_stream = self.client.gateway().open_stream(
                "chat.subscribe", body=body)
        except Exception:
            self._live_stream = None
            return

        def drain():
            try:
                for rec in self._live_stream.json_records():
                    self._live_q.put(rec)
            except Exception:
                pass
        threading.Thread(target=drain, daemon=True,
                         name="muse-turn-live").start()

    def _close_live(self):
        if self._live_stream is not None:
            try:
                self._live_stream.close()
            except Exception:
                pass
            self._live_stream = None

    # -- watcher ---------------------------------------------------------------------
    def _watch(self):
        next_poll = 0.0
        next_approvals = time.monotonic() + 1.0
        try:
            while True:
                now = time.monotonic()
                self._drain_live()
                if now >= next_poll:
                    next_poll = now + self.poll_interval
                    self._poll_history()
                if self.approval_poll_interval and now >= next_approvals:
                    next_approvals = now + self.approval_poll_interval
                    self._poll_approvals()
                terminal = self._check_terminal(now)
                if terminal == "tool_round":
                    self._run_tool_round()
                    if self._terminal:
                        return
                elif terminal:
                    return
                time.sleep(0.05)
        except Exception as e:  # noqa: BLE001 - terminal failure, reported
            self._finish("failed", error=f"{type(e).__name__}: {e}")

    def _poll_history(self):
        try:
            d = self.client._read_call(
                "chat.history",
                body={"limit": self.history_limit, **self.thread._scope()})
        except Exception:
            return  # transient; the overall timeout still bounds the turn
        events = sorted(d.get("chat_events", []), key=lambda e: e.get("seq") or 0)
        for ev in events:
            seq = ev.get("seq") or 0
            if seq <= self._max_seq and ev.get("event_name") != "message.assistant":
                continue
            name = ev.get("event_name")
            if name == "message.user" and seq > self._max_seq:
                m = _to_message(ev)
                if m and seq not in self._seen_user:
                    self._seen_user.add(seq)
                    self.result.messages.append(m)
                    self._emit(UserMessage(thread_id=self.thread.id, seq=seq,
                                           message_id=m.message_id, text=m.text))
                    self._touch()
                    if m.text in self._pending_steer_texts:
                        # The steer is now in the transcript: only a reply
                        # after this seq can satisfy it. Re-check replies
                        # already seen (they may have been held back).
                        self._pending_steer_texts.remove(m.text)
                        if self._awaiting_baseline is not None:
                            self._awaiting_baseline = max(
                                self._awaiting_baseline, seq)
                            for prev in self.result.messages:
                                if (prev.role == "assistant" and prev.raw
                                        and _is_reply(prev.raw,
                                                      self._awaiting_baseline)):
                                    self._satisfy()
                                    break
            elif name == "message.assistant":
                self._handle_assistant(ev, seq)
            elif name == "delta.presentation" and seq > self._max_seq:
                if seq not in self._seen_presentation:
                    self._seen_presentation.add(seq)
                    p = _payload(ev)
                    self._emit(Presentation(
                        thread_id=self.thread.id, seq=seq,
                        kind=p.get("kind"),
                        text=_plain(p.get("display_text") or p.get("fallback_text") or ""),
                        data=p.get("data") if isinstance(p.get("data"), dict) else {},
                        files=_event_resources(ev)))
                    self._touch()
            elif self.include_raw_events and seq > self._max_seq:
                self._emit(RawEvent(thread_id=self.thread.id, name=name or "",
                                    payload=_payload(ev)))
            if seq > self._max_seq:
                self._max_seq = seq

    def _handle_assistant(self, ev, seq):
        p = _payload(ev)
        m = _to_message(ev)
        if m is None:
            return
        if not p.get("status"):
            # Draft still being written.
            if seq <= self._max_seq and self._drafts.get(seq) == m.text:
                return
            prev = self._drafts.get(seq, "")
            self._drafts[seq] = m.text
            if self._delta_source in (None, "history") and m.text != prev:
                self._delta_source = "history"
                delta = m.text[len(prev):] if m.text.startswith(prev) else m.text
                self._emit(MessageDelta(thread_id=self.thread.id, seq=seq,
                                        message_id=m.message_id, delta=delta,
                                        text=m.text, source="history"))
            self._touch()
            return
        if seq in self._seen_completed:
            return
        self._seen_completed.add(seq)
        self._drafts.pop(seq, None)
        self.result.messages.append(m)
        self._emit(MessageCompleted(
            thread_id=self.thread.id, seq=seq, message_id=m.message_id,
            text=m.text, status=m.status, files=m.files, choices=m.choices,
            push=m.push))
        self._touch()
        if (self._awaiting_baseline is not None
                and not self._pending_steer_texts
                and _is_reply(ev, self._awaiting_baseline)):
            self._satisfy()
        elif (self._awaiting_baseline is None and not m.push and m.text
                and p.get("status")):
            # Another genuine reply inside the quiet window (common after
            # a steer: the pre-steer reply lands, then the steered one).
            # Latest wins, and _touch above already extended the quiet.
            self.result.final_response = m.text

    def _satisfy(self):
        self._awaiting_baseline = None
        self.result.final_response = next(
            (m.text for m in reversed(self.result.messages)
             if m.role == "assistant" and not m.push and m.text), "")
        if self.wait_for == "first_reply":
            self._quiet_deadline = time.monotonic()
        else:
            self._quiet_deadline = time.monotonic() + self.quiet_seconds

    def _touch(self):
        self._last_activity = time.monotonic()
        if self._awaiting_baseline is None and self.wait_for == "quiet":
            self._quiet_deadline = self._last_activity + self.quiet_seconds

    def _drain_live(self):
        while True:
            try:
                rec = self._live_q.get_nowait()
            except queue_mod.Empty:
                return
            if not isinstance(rec, dict):
                continue
            name = rec.get("event") or rec.get("type")
            p = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
            sid = p.get("session_id") or (p.get("chat_context") or {}).get("chat_id")
            if self.thread.id and sid and sid != self.thread.id:
                continue
            if name == "delta.text_append" and p.get("text"):
                if self._delta_source in (None, "live"):
                    self._delta_source = "live"
                    self._live_text += p["text"]
                    self._emit(MessageDelta(
                        thread_id=self.thread.id,
                        seq=p.get("message_seq") or rec.get("seq"),
                        delta=p["text"], text=self._live_text, source="live"))
                self._touch()
            elif name == "delta.message_done":
                text, commentary = _transcript_text(p)
                if not commentary:
                    self._live_done = (p.get("status"), text, time.monotonic())
                    self._touch()
            elif name in ("task.status", "agent.status"):
                status = str(p.get("status") or "")
                if status and status != self._last_status:
                    self._last_status = status
                    self._emit(AgentStatus(thread_id=self.thread.id,
                                           status=status,
                                           detail=str(p.get("detail") or "")))
                    self._touch()
            elif self.include_raw_events and name not in (
                    "sessions.updated", "approvals.snapshot"):
                self._emit(RawEvent(thread_id=self.thread.id, name=name or "",
                                    payload=p))

    def _poll_approvals(self):
        try:
            rows = self.client.approvals()
        except Exception:
            return  # sentinel may be absent; never block the turn on it
        for row in rows:
            if row["approval_id"] in self._seen_approvals:
                continue
            if (self.thread.id and row.get("session_id")
                    and row["session_id"] != self.thread.id):
                continue
            self._seen_approvals.add(row["approval_id"])
            ev = ApprovalRequested(
                thread_id=self.thread.id, approval_id=row["approval_id"],
                summary=row["summary"], action=row["action"],
                options=row["options"], revision=row["revision"],
                raw=row["raw"])
            self._emit(ev)
            self._touch()
            if self.on_approval is not None:
                threading.Thread(target=self._decide, args=(ev,),
                                 daemon=True, name="muse-approval").start()

    def _decide(self, ev):
        try:
            decision = self.on_approval(ev)
            if decision is None:
                return
            if isinstance(decision, dict):
                self.client.decide_approval(
                    ev.approval_id, decision["decision"],
                    scope=decision.get("scope"),
                    revision=decision.get("revision", ev.revision))
            else:
                self.client.decide_approval(ev.approval_id, str(decision),
                                            revision=ev.revision)
        except Exception:
            pass  # the approval stays pending for a human; turn continues

    def _check_terminal(self, now):
        with self._lock:
            if self._terminal:
                return True
            if (self._pending_steer_texts
                    and now - self._pending_steer_at > 15):
                # Echo never matched (text transformed server-side); the
                # awaiting baseline already guards against old replies.
                self._pending_steer_texts.clear()
            if self._interrupt_requested:
                self._finish_locked("interrupted")
                return True
            if self.timeout is not None and now - self._started > self.timeout:
                self._finish_locked(
                    "timeout",
                    error=f"no completed reply within {self.timeout}s; "
                          "the agent may still be working in the thread")
                return True
            # Live message_done fallback: history is the source of truth,
            # but if it never shows the reply and the live stream already
            # delivered a finished transcript, do not hang the turn.
            if (self._awaiting_baseline is not None and self._live_done
                    and not self._pending_steer_texts):
                status, text, at = self._live_done
                if status == "failed" and now - at > self.quiet_seconds:
                    self._finish_locked("failed",
                                        error="agent reported the turn failed")
                    return True
                if status == "interrupted" and now - at > self.quiet_seconds:
                    self._finish_locked("interrupted")
                    return True
                if (status == "completed" and text
                        and now - at > max(self.quiet_seconds, 2.0)):
                    m = Message(seq=None, message_id=None, role="assistant",
                                text=text, status="completed")
                    self.result.messages.append(m)
                    self._emit(MessageCompleted(
                        thread_id=self.thread.id, text=text,
                        status="completed"))
                    self._satisfy()
            if (self._awaiting_baseline is None
                    and self._quiet_deadline is not None
                    and now >= self._quiet_deadline):
                if self.tool_defs and self.tool_choice != "none" \
                        and parse_tool_calls(self._latest_reply(),
                                             self.tool_defs):
                    # Handled by the watcher outside the lock: executing
                    # tools may block, and steer/interrupt must stay live.
                    self._quiet_deadline = None
                    return "tool_round"
                self._finish_locked("completed")
                return True
            return False

    def _latest_reply(self):
        return next((m.text for m in reversed(self.result.messages)
                     if m.role == "assistant" and not m.push and m.text), "")

    def _run_tool_round(self):
        calls = parse_tool_calls(self._latest_reply(), self.tool_defs) or []
        if not calls:
            self._finish("completed")
            return
        self._tool_round += 1
        self.result.tool_rounds = self._tool_round
        self.result.tool_calls = calls
        for call in calls:
            self._emit(ToolCallEvent(
                thread_id=self.thread.id, call_id=call.id, name=call.name,
                arguments=call.arguments, round=self._tool_round))
        executor = self.on_tool_call
        if executor is None and not self._callable_tools:
            # No executor: hand the calls to the caller, turn complete.
            self._finish("completed")
            return
        if self._tool_round > self.max_tool_rounds:
            self._finish(
                "tool_rounds_exceeded",
                error=f"tool loop exceeded max_tool_rounds="
                      f"{self.max_tool_rounds}")
            return
        results = []
        for call in calls:  # sequential: deterministic, side-effect safe
            if self._interrupt_requested:
                self._finish("interrupted")
                return
            try:
                if executor is not None:
                    value = executor(call.name, call.arguments)
                else:
                    value = self._callable_tools[call.name](**call.arguments)
                if asyncio.iscoroutine(value):
                    value = asyncio.run(value)
                text = value if isinstance(value, str) else json.dumps(
                    value, ensure_ascii=False, default=str)
                results.append((call, text, None))
                self._emit(ToolResultEvent(
                    thread_id=self.thread.id, call_id=call.id,
                    name=call.name, result=value, round=self._tool_round))
            except Exception as e:  # noqa: BLE001 - fed back to the model
                error = f"{type(e).__name__}: {e}"
                results.append((call, None, error))
                self._emit(ToolResultEvent(
                    thread_id=self.thread.id, call_id=call.id,
                    name=call.name, error=error, round=self._tool_round))
        if self._interrupt_requested:
            self._finish("interrupted")
            return
        prompt = tool_results_prompt(results, self.tool_defs)
        with self._lock:
            if self._terminal:
                return
            baseline = self.thread._baseline()
            self.thread._send([{"type": "text", "text": prompt}])
            self._awaiting_baseline = max(baseline, self._max_seq)
            self._quiet_deadline = None
            self._live_done = None
            self._live_text = ""
            self._delta_source = None
            self._last_activity = time.monotonic()

    def _finish(self, status, error=None):
        with self._lock:
            if not self._terminal:
                self._finish_locked(status, error=error)

    def _finish_locked(self, status, error=None):
        self._terminal = True
        result = self.result
        result.status = status
        result.error = error
        result.finished_at_ms = int(time.time() * 1000)
        if not result.final_response:
            result.final_response = next(
                (m.text for m in reversed(result.messages)
                 if m.role == "assistant" and not m.push and m.text), "")
        if status == "completed":
            ev = TurnCompleted(thread_id=self.thread.id, result=result)
        elif status == "interrupted":
            ev = TurnInterrupted(thread_id=self.thread.id, result=result,
                                 interrupt_error=self._interrupt_error)
        else:
            ev = TurnFailed(thread_id=self.thread.id,
                            error=error or status, result=result)
        self._emit(ev)
        self._close_live()
        self._done.set()


# -- async facade -----------------------------------------------------------------

class AsyncTurnHandle:
    def __init__(self, handle):
        self._handle = handle

    @property
    def result(self):
        return self._handle.result

    @property
    def done(self):
        return self._handle.done

    async def stream(self):
        loop = asyncio.get_running_loop()
        q = asyncio.Queue()

        def feed():
            try:
                for ev in self._handle.stream():
                    loop.call_soon_threadsafe(q.put_nowait, ev)
            finally:
                loop.call_soon_threadsafe(q.put_nowait, None)
        threading.Thread(target=feed, daemon=True,
                         name="muse-async-stream").start()
        while True:
            ev = await q.get()
            if ev is None:
                return
            yield ev

    async def steer(self, prompt, **kw):
        return await asyncio.to_thread(self._handle.steer, prompt, **kw)

    async def interrupt(self):
        return await asyncio.to_thread(self._handle.interrupt)

    async def wait(self, timeout=None):
        return await asyncio.to_thread(self._handle.wait, timeout)


class AsyncThread:
    def __init__(self, thread):
        self._thread = thread

    @property
    def id(self):
        return self._thread.id

    @property
    def title(self):
        return self._thread.title

    async def turn(self, prompt, **options):
        handle = await asyncio.to_thread(self._thread.turn, prompt, **options)
        return AsyncTurnHandle(handle)

    run_streamed = turn

    async def run(self, prompt, **options):
        return await asyncio.to_thread(self._thread.run, prompt, **options)

    async def history(self, limit=40):
        return await asyncio.to_thread(self._thread.history, limit)


class AsyncMuseClient:
    """Asyncio facade over MuseClient (the transport itself is threaded)."""

    def __init__(self, client=None, **kwargs):
        self._client = client or MuseClient(**kwargs)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.close()

    async def start_thread(self, title=None):
        return AsyncThread(await asyncio.to_thread(
            self._client.start_thread, title))

    thread_start = start_thread

    def resume_thread(self, session_id, title=None):
        return AsyncThread(self._client.resume_thread(session_id, title))

    thread_resume = resume_thread

    def main_thread(self):
        return AsyncThread(self._client.main_thread())

    async def list_threads(self, include_archived=False):
        return await asyncio.to_thread(
            self._client.list_threads, include_archived)

    async def status(self):
        return await asyncio.to_thread(self._client.status)

    async def approvals(self):
        return await asyncio.to_thread(self._client.approvals)

    async def decide_approval(self, *a, **kw):
        return await asyncio.to_thread(self._client.decide_approval, *a, **kw)

    async def call_json(self, *a, **kw):
        return await asyncio.to_thread(self._client.call_json, *a, **kw)

    raw = call_json

    async def close(self):
        await asyncio.to_thread(self._client.close)
