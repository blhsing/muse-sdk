import io
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

from fake_gateway import FakeGateway  # noqa: E402
from muse_sdk import MuseClient, MuseConfig  # noqa: E402
from muse_sdk.server import AppServer  # noqa: E402


class ServerTest(unittest.TestCase):
    def test_jsonl_turn_with_steer(self):
        gw = FakeGateway()

        def on_send(text, g):
            if text == "first":
                g.later(0.15, lambda: g.add_assistant("first reply"))
            else:
                g.later(0.35, lambda: g.add_assistant("steered reply"))
        gw.on_send = on_send
        cfg = MuseConfig(cookies="hatch_sess=test",
                         config_dir=tempfile.mkdtemp())
        client = MuseClient(config=cfg, transport=gw)
        out = io.StringIO()
        server = AppServer(client=client, stdin=io.StringIO(), stdout=out)

        server.handle({"id": 1, "method": "initialize", "params": {}})
        server.handle({"id": 2, "method": "thread/start",
                       "params": {"title": "ci"}})
        server.handle({"id": 3, "method": "turn/start", "params": {
            "thread_id": "sess-1", "prompt": "first",
            "poll_interval": 0.02, "quiet_seconds": 0.35, "timeout": 5}})
        server.handle({"id": 4, "method": "turn/steer", "params": {
            "turn_id": "turn-1", "prompt": "actually second"}})
        server.handle({"id": 5, "method": "turn/wait",
                       "params": {"turn_id": "turn-1"}})
        # Let the event pump flush the terminal event.
        deadline = time.time() + 3
        lines = []
        while time.time() < deadline:
            lines = [json.loads(ln) for ln in out.getvalue().splitlines()]
            if any(ln.get("method") == "event"
                   and ln["params"]["event"]["type"] == "turn.completed"
                   for ln in lines):
                break
            time.sleep(0.02)

        by_id = {ln["id"]: ln for ln in lines if "id" in ln}
        self.assertEqual(by_id[2]["result"]["thread_id"], "sess-1")
        self.assertEqual(by_id[3]["result"]["turn_id"], "turn-1")
        self.assertTrue(by_id[4]["result"]["sent"])
        self.assertEqual(by_id[5]["result"]["final_response"],
                         "steered reply")
        event_types = [ln["params"]["event"]["type"] for ln in lines
                       if ln.get("method") == "event"]
        self.assertIn("turn.steer_sent", event_types)
        self.assertEqual(event_types[-1], "turn.completed")

    def test_turn_start_tools_returns_calls(self):
        gw = FakeGateway()
        gw.on_send = lambda text, g: g.later(0.05, lambda: g.add_assistant(
            '{"tool_calls": [{"name": "get_weather",'
            ' "arguments": {"city": "Taipei"}}]}'))
        cfg = MuseConfig(cookies="hatch_sess=test",
                         config_dir=tempfile.mkdtemp())
        out = io.StringIO()
        server = AppServer(client=MuseClient(config=cfg, transport=gw),
                           stdin=io.StringIO(), stdout=out)
        server.handle({"id": 1, "method": "turn/start", "params": {
            "thread_id": "sess-1", "prompt": "weather?",
            "tools": [{"name": "get_weather"}],
            "poll_interval": 0.02, "quiet_seconds": 0.15, "timeout": 5}})
        server.handle({"id": 2, "method": "turn/wait",
                       "params": {"turn_id": "turn-1"}})
        lines = [json.loads(ln) for ln in out.getvalue().splitlines()]
        by_id = {ln["id"]: ln for ln in lines if "id" in ln}
        calls = by_id[2]["result"]["tool_calls"]
        self.assertEqual(calls[0]["function"]["name"], "get_weather")
        self.assertIn('"Taipei"', calls[0]["function"]["arguments"])

    def test_desktop_tool_result_over_jsonl(self):
        gw = FakeGateway(native_auth=True)
        gw.on_send = lambda _text, gateway: (
            gateway.task_status("task-1", "running"),
            gateway.later(0.04, lambda: gateway.invoke(
                "invoke-1", "get_weather", {"city": "Taipei"})))
        gw.on_invoke_result = lambda _body, gateway: (
            gateway.add_assistant("sunny"),
            gateway.task_status("task-1", "completed"))
        cfg = MuseConfig(cookies="hatch_sess=test",
                         config_dir=tempfile.mkdtemp())
        out = io.StringIO()
        server = AppServer(client=MuseClient(config=cfg, transport=gw),
                           stdin=io.StringIO(), stdout=out)
        server.handle({"id": 1, "method": "turn/start", "params": {
            "thread_id": "sess-1", "prompt": "weather?",
            "tools": [{"name": "get_weather", "parameters": {
                "type": "object", "properties": {
                    "city": {"type": "string"}},
                "required": ["city"]}}],
            "poll_interval": 0.02, "quiet_seconds": 0.15, "timeout": 5}})
        deadline = time.time() + 2
        tool_call = None
        while time.time() < deadline:
            lines = [json.loads(line) for line in out.getvalue().splitlines()]
            tool_call = next((line["params"]["event"] for line in lines
                              if line.get("method") == "event"
                              and line["params"]["event"]["type"] == "tool.call"),
                             None)
            if tool_call:
                break
            time.sleep(0.01)
        self.assertIsNotNone(tool_call)
        server.handle({"id": 2, "method": "turn/tool_result", "params": {
            "turn_id": "turn-1", "call_id": tool_call["call_id"],
            "result": {"forecast": "sunny"}}})
        server.handle({"id": 3, "method": "turn/wait", "params": {
            "turn_id": "turn-1"}})
        by_id = {line["id"]: line for line in
                 map(json.loads, out.getvalue().splitlines())
                 if "id" in line}
        self.assertEqual(by_id[2]["result"], {"submitted": True})
        self.assertEqual(by_id[3]["result"]["final_response"], "sunny")

    def test_unknown_method_is_protocol_error(self):
        gw = FakeGateway()
        cfg = MuseConfig(cookies="hatch_sess=test",
                         config_dir=tempfile.mkdtemp())
        out = io.StringIO()
        server = AppServer(client=MuseClient(config=cfg, transport=gw),
                           stdin=io.StringIO(), stdout=out)
        server.handle({"id": 9, "method": "nope", "params": {}})
        reply = json.loads(out.getvalue())
        self.assertEqual(reply["id"], 9)
        self.assertIn("unknown method", reply["error"]["message"])


if __name__ == "__main__":
    unittest.main()
