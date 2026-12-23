"""Scripted in-memory gateway for tests: no network, deterministic turns."""
import json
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

    def __init__(self, native_auth=False):
        self.native_auth = native_auth
        self.events = []
        self.seq = 0
        self.lock = threading.Lock()
        self.sends = []          # chat.stream bodies
        self.cancels = []
        self.capability_registrations = []
        self.invoke_results = []
        self.decisions = []
        self.approvals_pending = []
        self.on_send = None      # callable(text, gateway) after each send
        self.on_cancel = None
        self.on_invoke_result = None
        self.invoke_result_response = {"accepted": True}
        self.subscribe_stream = FakeStream()
        self.node_subscribe_stream = FakeStream()
        self.subscriptions = []
        self.history_calls = 0
        self.fail_history = False
        self.effort = "high"
        self.effort_updates = []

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
        if method == "config.update":
            self.effort = body["llm"]["reasoning"]["root_agent"]["effort"]
            self.effort_updates.append(self.effort)
        if method in ("config.get", "config.update"):
            return {"llm": {"reasoning": {agent: {"effort": self.effort}
                    for agent in ("root_agent", "subagent")}}}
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
            if self.on_cancel:
                self.on_cancel(body, self)
            return {"ok": True}
        if method == "client.register_capabilities":
            self.capability_registrations.append(body)
            return {"rejected_ids": []}
        if method == "client.invoke.result":
            self.invoke_results.append(body)
            if self.on_invoke_result:
                self.on_invoke_result(body, self)
            return self.invoke_result_response
        raise AssertionError(f"unexpected gateway method {method}")

    def open_stream(self, method, path_params=None, body=None, query=None,
                    route=None):
        if method == "chat.subscribe":
            body = body or {}
            self.subscriptions.append(dict(body))
            if self.native_auth and not body:
                return self.node_subscribe_stream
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

    def send_live(self, name, payload):
        stream = (self.node_subscribe_stream
                  if self.native_auth
                  and name in ("task.status", "client.invoke")
                  else self.subscribe_stream)
        stream.push({"type": "event", "event": name, "payload": payload})

    def task_status(self, task_id, status, session_id="sess-1"):
        payload = {"task_id": task_id, "status": status}
        if session_id is not None:
            payload["session_id"] = session_id
        self.send_live("task.status", payload)

    def invoke(self, invoke_id, command, arguments):
        self.send_live("client.invoke", {
            "invoke_id": invoke_id,
            "command_id": command,
            "params_json": json.dumps(arguments),
        })

    def close(self):
        self.closed = True
        self.subscribe_stream.close()
        self.node_subscribe_stream.close()
