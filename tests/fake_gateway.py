"""Scripted in-memory gateway for tests: no network, deterministic turns."""
import queue
import threading
import time


class FakeStream:
    def __init__(self, status=200):
        self.status = status
        self.headers = {}
        self._records = queue.Queue()
        self.closed = False

    def wait_status(self, timeout=None):
        return self.status

    def drain(self):
        return self

    def push(self, record):
        self._records.put(record)

    def json_records(self, **kw):
        while not self.closed:
            try:
                yield self._records.get(timeout=0.05)
            except queue.Empty:
                continue

    def close(self):
        self.closed = True


class FakeGateway:
    vm_id = "vm-test"
    closed = False

    def __init__(self):
        self.events = []
        self.seq = 0
        self.lock = threading.Lock()
        self.sends = []          # chat.stream bodies
        self.cancels = []
        self.decisions = []
        self.approvals_pending = []
        self.on_send = None      # callable(text, gateway) after each send
        self.subscribe_stream = FakeStream()
        self.history_calls = 0
        self.fail_history = False

    # -- transcript scripting -------------------------------------------------
    def _add(self, event_name, payload, reply_to=None):
        with self.lock:
            self.seq += 1
            ev = {"seq": self.seq, "event_name": event_name,
                  "payload": payload}
            if reply_to:
                ev["reply_to_message_id"] = reply_to
            self.events.append(ev)
            return ev

    def add_user(self, text):
        return self._add("message.user", {
            "role": "user", "display_text": text,
            "message_id": f"user-{self.seq + 1}"})

    def add_assistant(self, text, status="completed", push=False):
        mid = f"assistant-{self.seq + 1}"
        return self._add("message.assistant", {
            "role": "assistant", "display_text": text, "status": status,
            "message_id": mid}, reply_to=mid if push else None)

    def add_draft(self, text, seq=None):
        """A still-being-written assistant message (no status)."""
        if seq is not None:
            with self.lock:
                for ev in self.events:
                    if ev["seq"] == seq:
                        ev["payload"]["display_text"] = text
                        return ev
        return self._add("message.assistant", {
            "role": "assistant", "display_text": text,
            "message_id": f"assistant-{self.seq + 1}"})

    def finish_draft(self, seq, text=None):
        with self.lock:
            for ev in self.events:
                if ev["seq"] == seq:
                    if text is not None:
                        ev["payload"]["display_text"] = text
                    ev["payload"]["status"] = "completed"
                    return ev
        raise KeyError(seq)

    def add_presentation(self, kind="file", text="report.pdf"):
        return self._add("delta.presentation", {
            "kind": kind, "display_text": text,
            "data": {"file": {"path": "sandbox://workspace/report.pdf"}}})

    def later(self, delay, fn):
        threading.Timer(delay, fn).start()

    # -- gateway interface -------------------------------------------------------
    def call_json(self, method, path_params=None, body=None, query=None,
                  timeout=None):
        body = body or {}
        if method == "chat.history":
            self.history_calls += 1
            if self.fail_history:
                raise TimeoutError("history unavailable")
            limit = body.get("limit", 40)
            with self.lock:
                return {"chat_events": list(self.events[-limit:])}
        if method == "session.start":
            return {"session_id": "sess-1"}
        if method in ("session.rename", "session.archive", "session.pin",
                      "session.unpin", "session.unarchive", "session.delete"):
            return {"ok": True}
        if method == "sessions.list":
            return {"sessions": [
                {"session_id": "main-1", "title": "main", "is_thread": False},
                {"session_id": "sess-1", "title": "side", "is_thread": True},
            ]}
        if method == "chat.unread_count":
            return {"unread": 0}
        if method == "identity":
            return {"name": "Test Muse"}
        if method == "egress.approvals":
            return {"pending_approvals": list(self.approvals_pending)}
        if method == "egress.approval.decide":
            self.decisions.append(body)
            self.approvals_pending = [
                a for a in self.approvals_pending
                if a["approval_id"] != body["approval_id"]]
            return {"ok": True}
        if method == "chat.cancel":
            self.cancels.append(body)
            return {"ok": True}
        raise AssertionError(f"unexpected gateway method {method}")

    def open_stream(self, method, path_params=None, body=None, query=None,
                    route=None):
        if method == "chat.subscribe":
            return self.subscribe_stream
        if method == "chat.stream":
            self.sends.append(body)
            text = "\n".join(i.get("text", "") for i in body.get("items", [])
                             if i.get("type") == "text")
            self.add_user(text)
            if self.on_send:
                self.on_send(text, self)
            return FakeStream(status=200)
        raise AssertionError(f"unexpected stream method {method}")

    def close(self):
        self.closed = True
        self.subscribe_stream.close()
