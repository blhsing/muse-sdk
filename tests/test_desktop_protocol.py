import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

from fake_gateway import FakeGateway  # noqa: E402
from muse_sdk import (AgentStatus, MuseClient, MuseConfig, ToolCallEvent,
                      ToolResultEvent, TurnCompleted, TurnInterrupted)
from muse_sdk.tools import desktop_device_commands, normalize_tools  # noqa: E402

FAST = dict(poll_interval=0.01, quiet_seconds=0.2, timeout=5,
            approval_poll_interval=0)

WEATHER = {
    "name": "get_weather",
    "description": "Look up a city's weather.",
    "parameters": {
        "type": "object",
        "properties": {
            "city": {"type": "string", "description": "City name."},
            "units": {"type": "string"},
        },
        "required": ["city"],
    },
}


def make_client(gateway):
    config = MuseConfig(cookies="hatch_sess=test",
                        config_dir=tempfile.mkdtemp())
    return MuseClient(config=config, transport=gateway)


def wait_until(predicate, timeout=2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class DesktopCommandSchemaTest(unittest.TestCase):
    def test_maps_function_schema_to_desktop_command(self):
        command = desktop_device_commands(normalize_tools([WEATHER]))[
            "get_weather"]
        self.assertEqual(command["required"], {
            "city": {"type": 1, "description": "City name."}})
        self.assertEqual(command["optional"], {
            "units": {"type": 1}})
        self.assertEqual(command["permissions"], [])

    def test_rejects_names_desktop_cannot_route(self):
        invalid = {"name": "Get Weather", "parameters": {}}
        with self.assertRaisesRegex(ValueError, "tool names"):
            desktop_device_commands(normalize_tools([invalid]))


class DesktopProtocolTest(unittest.TestCase):
    def setUp(self):
        self.gateway = FakeGateway(native_auth=True)
        self.client = make_client(self.gateway)
        self.thread = self.client.resume_thread("sess-1")

    def tearDown(self):
        self.client.close()

    def test_task_status_completes_turn_without_quiet_window(self):
        def on_send(_text, gateway):
            gateway.task_status("task-1", "running")
            gateway.later(0.03, lambda: gateway.add_assistant("finished"))
            gateway.later(0.08, lambda: gateway.task_status(
                "task-1", "completed"))

        self.gateway.on_send = on_send
        started = time.monotonic()
        result = self.thread.run(
            "question", **{**FAST, "quiet_seconds": 2.0})
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual(result.final_response, "finished")
        self.assertEqual(result.task_id, "task-1")
        self.assertIn({}, self.gateway.subscriptions)
        self.assertTrue(any(body.get("session_id") == "sess-1"
                            for body in self.gateway.subscriptions))
        statuses = [event for event in result.events
                    if isinstance(event, AgentStatus)]
        self.assertTrue(any(event.task_id == "task-1"
                            and event.status == "completed"
                            for event in statuses))

    def test_steer_ignores_reply_started_before_steer(self):
        draft = {}

        def on_send(text, gateway):
            if text == "first":
                gateway.task_status("task-1", "running")
                draft["seq"] = gateway.add_draft("old work")["seq"]
            else:
                def handoff():
                    gateway.finish_draft(draft["seq"], "pre-steer reply")
                    gateway.task_status("task-1", "completed")
                    gateway.task_status("task-2", "running")
                gateway.later(0.03, handoff)
                gateway.later(0.08, lambda: gateway.add_assistant(
                    "steered reply"))
                gateway.later(0.12, lambda: gateway.task_status(
                    "task-2", "completed"))

        self.gateway.on_send = on_send
        turn = self.thread.turn("first", **{**FAST, "quiet_seconds": 2.0})
        self.assertTrue(wait_until(
            lambda: "task-1" in turn._desktop_active_task_ids))
        turn.steer("redirect")
        events = list(turn.stream())
        result = turn.wait()
        self.assertIsInstance(events[-1], TurnCompleted)
        self.assertEqual(result.final_response, "steered reply")
        self.assertEqual(result.task_id, "task-2")

    def test_native_tool_invocation_registers_executes_and_returns_result(self):
        self.gateway.on_send = lambda _text, gateway: (
            gateway.task_status("task-1", "running"),
            gateway.later(0.04, lambda: gateway.invoke(
                "invoke-1", "get_weather", {"city": "Taipei"})),
            gateway.later(0.18, lambda: gateway.add_assistant("sunny")),
            gateway.later(0.22, lambda: gateway.task_status(
                "task-1", "completed")))
        turn = self.thread.turn(
            "weather?", tools=[WEATHER],
            on_tool_call=lambda name, args: {"forecast": "sunny"}, **FAST)
        events = list(turn.stream())
        result = turn.wait()

        register = self.gateway.capability_registrations[0]
        self.assertEqual(register["client_id"], self.client.config.node_id)
        command = register["capabilities"]["device_commands"]["get_weather"]
        self.assertEqual(command["required"]["city"]["type"], 1)
        self.assertNotIn("registered tools", self.gateway.sends[0]["items"][0]["text"])
        self.assertEqual(self.gateway.invoke_results, [{
            "client_id": self.client.config.node_id,
            "invoke_id": "invoke-1",
            "command": "get_weather",
            "ok": True,
            "payload_json": json.dumps({"forecast": "sunny"}),
        }])
        self.assertTrue(any(isinstance(event, ToolCallEvent) for event in events))
        self.assertTrue(any(isinstance(event, ToolResultEvent) for event in events))
        self.assertEqual(result.tool_calls[0].id, "invoke-1")
        self.assertEqual(result.final_response, "sunny")

    def test_native_tool_result_can_be_supplied_after_tool_call_event(self):
        self.gateway.on_send = lambda _text, gateway: (
            gateway.task_status("task-1", "running"),
            gateway.later(0.04, lambda: gateway.invoke(
                "invoke-manual", "get_weather", {"city": "Taipei"})))
        self.gateway.on_invoke_result = lambda _body, gateway: (
            gateway.add_assistant("sunny"),
            gateway.task_status("task-1", "completed"))
        turn = self.thread.turn("weather?", tools=[WEATHER], **FAST)
        calls = []
        for event in turn.stream():
            if isinstance(event, ToolCallEvent):
                calls.append(event)
                self.assertTrue(turn.submit_tool_result(
                    event.call_id, result={"forecast": "sunny"}))
        result = turn.wait()
        self.assertEqual([call.call_id for call in calls], ["invoke-manual"])
        self.assertEqual(result.tool_calls[0].name, "get_weather")
        self.assertEqual(json.loads(
            self.gateway.invoke_results[0]["payload_json"]),
            {"forecast": "sunny"})
        self.assertEqual(result.final_response, "sunny")

    def test_rejected_native_result_is_not_sent_twice(self):
        self.gateway.invoke_result_response = {"accepted": False}
        self.gateway.on_send = lambda _text, gateway: (
            gateway.task_status("task-1", "running"),
            gateway.later(0.04, lambda: gateway.invoke(
                "invoke-rejected", "get_weather", {"city": "Taipei"})),
            gateway.later(0.18, lambda: gateway.add_assistant("done")),
            gateway.later(0.22, lambda: gateway.task_status(
                "task-1", "completed")))
        turn = self.thread.turn(
            "weather?", tools=[WEATHER],
            on_tool_call=lambda _name, _args: {"forecast": "sunny"}, **FAST)
        events = list(turn.stream())
        turn.wait()
        self.assertEqual(len(self.gateway.invoke_results), 1)
        self.assertTrue(self.gateway.invoke_results[0]["ok"])
        self.assertTrue(any(isinstance(event, ToolResultEvent)
                           and event.error for event in events))

    def test_cancel_uses_desktop_chat_scope_and_waits_for_task_status(self):
        self.gateway.on_cancel = lambda _body, gateway: gateway.later(
            0.05, lambda: gateway.task_status("task-1", "interrupted"))
        turn = self.thread.turn("long task", **FAST)
        turn.interrupt()
        self.assertFalse(turn.done)
        events = list(turn.stream())
        result = turn.wait()
        self.assertIsInstance(events[-1], TurnInterrupted)
        self.assertEqual(result.status, "interrupted")
        self.assertEqual(self.gateway.cancels, [{"session_id": "sess-1"}])

    def test_main_chat_cancel_uses_empty_body(self):
        self.gateway.on_send = lambda _text, gateway: gateway.task_status(
            "task-main", "running", session_id=None)
        self.gateway.on_cancel = lambda _body, gateway: gateway.task_status(
            "task-main", "interrupted", session_id=None)
        turn = self.client.main_thread().turn("long task", **FAST)
        self.assertTrue(wait_until(
            lambda: "task-main" in turn._desktop_active_task_ids))
        turn.interrupt()
        list(turn.stream())
        turn.wait()
        self.assertEqual(self.gateway.cancels, [{}])

    def test_main_task_status_ignores_other_sessions(self):
        def on_send(_text, gateway):
            gateway.task_status("side-task", "running", session_id="sess-1")
            gateway.task_status("main-task", "running", session_id="main-1")
            gateway.add_assistant("main reply")
            gateway.task_status("side-task", "completed", session_id="sess-1")
            gateway.task_status("main-task", "completed", session_id="main-1")

        self.gateway.on_send = on_send
        result = self.client.main_thread().run("main question", **FAST)
        self.assertEqual(result.final_response, "main reply")
        self.assertEqual(result.task_id, "main-task")

    def test_task_status_fields_are_trimmed_like_desktop(self):
        self.gateway.on_send = lambda _text, gateway: (
            gateway.task_status(" task-1 ", " running ",
                                session_id=" sess-1 "),
            gateway.add_assistant("trimmed fields"),
            gateway.task_status(" task-1 ", " completed ",
                                session_id=" sess-1 "))
        result = self.thread.run("question", **FAST)
        self.assertEqual(result.task_id, "task-1")
        statuses = [event.status for event in result.events
                    if isinstance(event, AgentStatus)]
        self.assertIn("running", statuses)
        self.assertIn("completed", statuses)

    def test_malformed_task_status_is_ignored(self):
        self.gateway.on_send = lambda _text, gateway: (
            gateway.send_live("task.status", {
                "task_id": "x" * 257, "status": "completed",
                "session_id": "sess-1"}),
            gateway.add_assistant("valid task follows"),
            gateway.task_status("task-good", "completed"))
        result = self.thread.run("question", **FAST)
        self.assertEqual(result.task_id, "task-good")
        statuses = [event for event in result.events
                    if isinstance(event, AgentStatus)]
        self.assertEqual([event.task_id for event in statuses], ["task-good"])


if __name__ == "__main__":
    unittest.main()
