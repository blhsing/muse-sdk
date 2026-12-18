import asyncio
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

from fake_gateway import FakeGateway  # noqa: E402
from muse_sdk import (AsyncMuseClient, MuseClient, MuseConfig,  # noqa: E402
                      ToolCallEvent, ToolResultEvent, TurnError)
from muse_sdk.tools import normalize_tools, parse_tool_calls  # noqa: E402

FAST = dict(poll_interval=0.02, quiet_seconds=0.15, timeout=5,
            approval_poll_interval=0)

WEATHER = {"name": "get_weather", "description": "weather for a city",
           "parameters": {"type": "object",
                          "properties": {"city": {"type": "string"}},
                          "required": ["city"]}}


def make_client(gw):
    cfg = MuseConfig(cookies="hatch_sess=test",
                     config_dir=tempfile.mkdtemp())
    return MuseClient(config=cfg, transport=gw)


def call_reply(*calls):
    return json.dumps({"tool_calls": [
        {"name": n, "arguments": a} for n, a in calls]})


class ParseTest(unittest.TestCase):
    def test_parse_variants(self):
        defs = normalize_tools([WEATHER])
        self.assertEqual(
            parse_tool_calls(call_reply(("get_weather", {"city": "Taipei"})),
                             defs)[0].arguments, {"city": "Taipei"})
        self.assertIsNone(parse_tool_calls("just text", defs))
        self.assertIsNone(parse_tool_calls("{bad json", defs))
        self.assertIsNone(parse_tool_calls(
            call_reply(("unknown_tool", {})), defs))
        self.assertIsNone(parse_tool_calls(
            '{"tool_calls": [], "extra": 1}', defs))

    def test_callable_schema_inference(self):
        def add(a: int, b: int = 1) -> int:
            """Add two numbers."""
            return a + b
        defs = normalize_tools([add])
        self.assertEqual(defs[0].name, "add")
        self.assertEqual(defs[0].description, "Add two numbers.")
        self.assertEqual(
            defs[0].parameters["properties"]["a"], {"type": "integer"})
        self.assertEqual(defs[0].parameters["required"], ["a"])


class ToolLoopTest(unittest.TestCase):
    def setUp(self):
        self.gw = FakeGateway()
        self.muse = make_client(self.gw)
        self.thread = self.muse.resume_thread("sess-1")

    def test_executor_loop(self):
        def on_send(text, gw):
            if "Tool results:" in text:
                gw.later(0.05, lambda: gw.add_assistant("Sunny in Taipei"))
            else:
                gw.later(0.05, lambda: gw.add_assistant(
                    call_reply(("get_weather", {"city": "Taipei"}))))
        self.gw.on_send = on_send
        seen = []
        turn = self.thread.turn(
            "weather?", tools=[WEATHER],
            on_tool_call=lambda n, a: seen.append((n, a)) or "sunny 30C",
            **FAST)
        events = list(turn.stream())
        result = turn.wait()
        self.assertEqual(result.final_response, "Sunny in Taipei")
        self.assertEqual(seen, [("get_weather", {"city": "Taipei"})])
        self.assertEqual(result.tool_rounds, 1)
        self.assertTrue(any(isinstance(e, ToolCallEvent) for e in events))
        self.assertTrue(any(isinstance(e, ToolResultEvent) for e in events))
        # The tool instruction went into the first prompt.
        first = self.gw.sends[0]["items"][-1]["text"]
        self.assertIn("get_weather", first)
        self.assertIn('"tool_calls"', first)

    def test_no_executor_returns_calls(self):
        self.gw.on_send = lambda text, gw: gw.later(
            0.05, lambda: gw.add_assistant(
                call_reply(("get_weather", {"city": "Osaka"}))))
        result = self.thread.run("weather?", tools=[WEATHER], **FAST)
        self.assertEqual(result.status, "completed")
        self.assertEqual(len(result.tool_calls), 1)
        self.assertEqual(result.tool_calls[0].name, "get_weather")
        self.assertEqual(result.tool_calls[0].arguments, {"city": "Osaka"})
        self.assertEqual(len(self.gw.sends), 1)

    def test_callable_tools_execute_themselves(self):
        def add(a: int, b: int) -> int:
            """Add two numbers."""
            return a + b

        def on_send(text, gw):
            if "Tool results:" in text:
                assert '"result": "42"' in text
                gw.later(0.05, lambda: gw.add_assistant("The sum is 42"))
            else:
                gw.later(0.05, lambda: gw.add_assistant(
                    call_reply(("add", {"a": 40, "b": 2}))))
        self.gw.on_send = on_send
        result = self.thread.run("add 40 and 2", tools=[add], **FAST)
        self.assertEqual(result.final_response, "The sum is 42")

    def test_parallel_calls_and_executor_error_fed_back(self):
        def on_send(text, gw):
            if "Tool results:" in text:
                assert "boom" in text
                gw.later(0.05, lambda: gw.add_assistant("recovered"))
            else:
                gw.later(0.05, lambda: gw.add_assistant(call_reply(
                    ("get_weather", {"city": "A"}),
                    ("get_weather", {"city": "B"}))))
        self.gw.on_send = on_send

        def executor(name, args):
            if args["city"] == "B":
                raise RuntimeError("boom")
            return "fine"
        result = self.thread.run("weather?", tools=[WEATHER],
                                 on_tool_call=executor, **FAST)
        self.assertEqual(result.final_response, "recovered")
        self.assertEqual(len(result.tool_calls), 2)

    def test_max_tool_rounds(self):
        self.gw.on_send = lambda text, gw: gw.later(
            0.03, lambda: gw.add_assistant(
                call_reply(("get_weather", {"city": "X"}))))
        with self.assertRaises(TurnError):
            self.thread.run("loop", tools=[WEATHER],
                            on_tool_call=lambda n, a: "again",
                            max_tool_rounds=2, **FAST)

    def test_tool_choice_none_sends_no_instruction(self):
        self.gw.on_send = lambda text, gw: gw.later(
            0.05, lambda: gw.add_assistant("plain"))
        result = self.thread.run("hi", tools=[WEATHER],
                                 tool_choice="none", **FAST)
        self.assertEqual(result.final_response, "plain")
        self.assertEqual(len(self.gw.sends[0]["items"]), 1)

    def test_images_inline_item(self):
        self.gw.on_send = lambda text, gw: gw.later(
            0.05, lambda: gw.add_assistant("a red square"))
        png = bytes.fromhex(
            "89504e470d0a1a0a0000000d4948445200000001000000010802000000"
            "907753de0000000c49444154789c63f8cfc0000003010100c9fe92ef"
            "0000000049454e44ae426082")
        result = self.thread.run("what color?", images=[png], **FAST)
        self.assertEqual(result.final_response, "a red square")
        item = self.gw.sends[0]["items"][0]
        self.assertEqual(item["type"], "image")
        self.assertEqual(item["mime_type"], "image/png")
        self.assertTrue(item["data_base64"].startswith("iVBOR"))

    def test_async_executor(self):
        def on_send(text, gw):
            if "Tool results:" in text:
                gw.later(0.05, lambda: gw.add_assistant("async done"))
            else:
                gw.later(0.05, lambda: gw.add_assistant(
                    call_reply(("get_weather", {"city": "Taipei"}))))
        self.gw.on_send = on_send

        async def executor(name, args):
            return "sunny"

        async def main():
            client = AsyncMuseClient(client=self.muse)
            thread = client.resume_thread("sess-1")
            return await thread.run("weather?", tools=[WEATHER],
                                    on_tool_call=executor, **FAST)
        result = asyncio.run(main())
        self.assertEqual(result.final_response, "async done")


if __name__ == "__main__":
    unittest.main()
