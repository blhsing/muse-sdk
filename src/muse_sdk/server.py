"""JSONL app-server: drive Muse from any language, steer mid-turn.

``muse-sdk serve`` speaks newline-delimited JSON over stdin/stdout, in the
spirit of the Codex app-server. Requests carry an ``id``; turn events are
pushed as notifications while the turn runs, and ``turn/steer`` can be sent
at any moment before the terminal event -- that is the whole point.

    -> {"id":1,"method":"thread/start","params":{"title":"ci"}}
    <- {"id":1,"result":{"thread_id":"..."}}
    -> {"id":2,"method":"turn/start","params":{"thread_id":"...","prompt":"..."}}
    <- {"id":2,"result":{"turn_id":"turn-1"}}
    <- {"method":"event","params":{"turn_id":"turn-1","event":{"type":"message.delta",...}}}
    -> {"id":3,"method":"turn/steer","params":{"turn_id":"turn-1","prompt":"actually..."}}
    <- {"id":3,"result":{"sent":true,"baseline_seq":123}}
    <- {"method":"event","params":{"turn_id":"turn-1","event":{"type":"turn.completed",...}}}

Methods: initialize, status, thread/start, thread/resume, thread/main,
thread/list, thread/history, turn/start, turn/steer, turn/interrupt,
turn/wait, approvals/list, approvals/decide, raw/call, shutdown.
Stdout is protocol-only; diagnostics go to stderr.
"""
from __future__ import annotations

import itertools
import json
import sys
import threading

from .client import MuseClient
from .errors import MuseError


class AppServer:
    def __init__(self, client=None, stdin=None, stdout=None):
        self.client = client or MuseClient()
        self.stdin = stdin or sys.stdin
        self.stdout = stdout or sys.stdout
        self._write_lock = threading.Lock()
        self._threads = {}
        self._turns = {}
        self._turn_counter = itertools.count(1)
        self._shutdown = threading.Event()

    # -- plumbing -------------------------------------------------------------
    def _send(self, obj):
        line = json.dumps(obj, ensure_ascii=False, default=str)
        with self._write_lock:
            self.stdout.write(line + "\n")
            self.stdout.flush()

    def _result(self, req_id, result):
        self._send({"id": req_id, "result": result})

    def _error(self, req_id, exc):
        self._send({"id": req_id, "error": {
            "type": type(exc).__name__, "message": str(exc)}})

    def _thread(self, thread_id):
        if thread_id in (None, "", "main"):
            return self.client.main_thread()
        if thread_id not in self._threads:
            self._threads[thread_id] = self.client.resume_thread(thread_id)
        return self._threads[thread_id]

    # -- dispatch ---------------------------------------------------------------
    def handle(self, req):
        method = req.get("method")
        params = req.get("params") or {}
        req_id = req.get("id")
        try:
            result = self._dispatch(method, params)
        except Exception as e:  # noqa: BLE001 - protocol error reply
            if req_id is not None:
                self._error(req_id, e)
            return
        if req_id is not None:
            self._result(req_id, result)

    def _dispatch(self, method, p):
        if method == "initialize":
            return {"name": "muse-sdk", "protocol": "jsonl/1",
                    "capabilities": ["turn/steer", "turn/interrupt",
                                     "turn/tool_result", "approvals/decide",
                                     "raw/call"]}
        if method == "status":
            return self.client.status()
        if method == "thread/start":
            thread = self.client.start_thread(title=p.get("title"))
            self._threads[thread.id] = thread
            return {"thread_id": thread.id, "title": thread.title}
        if method == "thread/resume":
            thread = self._thread(p["thread_id"])
            return {"thread_id": thread.id, "title": thread.title}
        if method == "thread/main":
            return {"thread_id": None, "title": "main chat"}
        if method == "thread/list":
            return {"threads": [
                {"thread_id": t.session_id, "title": t.title,
                 "is_thread": t.is_thread, "pinned": t.pinned,
                 "archived": t.archived, "updated_at_ms": t.updated_at_ms}
                for t in self.client.list_threads(
                    include_archived=bool(p.get("include_archived")))]}
        if method == "thread/history":
            thread = self._thread(p.get("thread_id"))
            return {"messages": [m.to_dict() for m in
                                 thread.history(limit=p.get("limit", 40))]}
        if method == "turn/start":
            return self._turn_start(p)
        if method == "turn/steer":
            turn = self._turn(p["turn_id"])
            return turn.steer(p["prompt"], in_reply_to=p.get("in_reply_to"))
        if method == "turn/interrupt":
            return self._turn(p["turn_id"]).interrupt()
        if method == "turn/tool_result":
            submitted = self._turn(p["turn_id"]).submit_tool_result(
                p["call_id"], result=p.get("result"), error=p.get("error"))
            if not submitted:
                raise MuseError(
                    f"tool call {p['call_id']!r} is unknown or already resolved")
            return {"submitted": True}
        if method == "turn/wait":
            turn = self._turn(p["turn_id"])
            return turn.wait(timeout=p.get("timeout")).to_dict()
        if method == "approvals/list":
            return {"approvals": [
                {k: v for k, v in row.items() if k != "raw"}
                for row in self.client.approvals()]}
        if method == "approvals/decide":
            return self.client.decide_approval(
                p["approval_id"], p["decision"], scope=p.get("scope"),
                revision=p.get("revision"))
        if method == "raw/call":
            return self.client.call_json(
                p["method"], path_params=p.get("path_params"),
                body=p.get("body"), query=p.get("query"),
                timeout=p.get("timeout"))
        if method == "shutdown":
            self._shutdown.set()
            return {"shutdown": True}
        raise MuseError(f"unknown method {method!r}")

    def _turn(self, turn_id):
        turn = self._turns.get(turn_id)
        if turn is None:
            raise MuseError(f"unknown turn_id {turn_id!r}")
        return turn

    def _turn_start(self, p):
        thread = self._thread(p.get("thread_id"))
        # Cookie-authenticated tool calls remain prompt-emulated. With
        # Desktop auth, tool.call events are native client.invoke requests
        # and the JSONL peer can answer them with turn/tool_result.
        options = {k: p[k] for k in (
            "timeout", "quiet_seconds", "poll_interval", "wait_for",
            "output_schema", "in_reply_to", "include_raw_events",
            "tools", "tool_choice", "max_tool_rounds")
            if k in p}
        turn = thread.turn(p["prompt"], **options)
        turn_id = f"turn-{next(self._turn_counter)}"
        self._turns[turn_id] = turn

        def pump():
            try:
                for ev in turn.stream():
                    self._send({"method": "event", "params": {
                        "turn_id": turn_id, "event": ev.to_dict()}})
            except Exception as e:  # noqa: BLE001
                print(f"event pump failed: {e}", file=sys.stderr)
        threading.Thread(target=pump, daemon=True,
                         name=f"muse-server-{turn_id}").start()
        return {"turn_id": turn_id, "thread_id": thread.id}

    def serve_forever(self):
        for line in self.stdin:
            if self._shutdown.is_set():
                break
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except ValueError:
                self._error(None, MuseError("request is not JSON"))
                continue
            # Each request on its own thread: turn/wait may block while
            # turn/steer must still get through immediately.
            threading.Thread(target=self.handle, args=(req,), daemon=True).start()
        self.client.close()


def serve(client=None):
    AppServer(client=client).serve_forever()
