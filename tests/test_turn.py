import asyncio
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

from fake_gateway import FakeGateway  # noqa: E402
from muse_sdk import (AsyncMuseClient, MessageCompleted, MessageDelta,  # noqa: E402
                      MuseClient, MuseConfig, SteerSent, StructuredOutputError,
                      TurnCompleted, TurnCompletedError, TurnInterrupted)
from muse_sdk.client import _parse_structured  # noqa: E402

FAST = dict(poll_interval=0.02, quiet_seconds=0.15, timeout=5,
            approval_poll_interval=0)


def make_client(gw):
    cfg = MuseConfig(config_dir=tempfile.mkdtemp())
    return MuseClient(config=cfg, transport=gw)


class TurnTest(unittest.TestCase):
    def setUp(self):
        self.gw = FakeGateway()
        self.muse = make_client(self.gw)
        self.thread = self.muse.resume_thread("sess-1")

    def test_run_returns_final_response(self):
        self.gw.add_assistant("old reply")
        self.gw.on_send = lambda text, gw: gw.later(
            0.05, lambda: gw.add_assistant("the answer"))
        result = self.thread.run("question?", **FAST)
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.final_response, "the answer")
        self.assertEqual(self.gw.sends[0]["session_id"], "sess-1")

    def test_steer_mid_flight_waits_for_steer_reply(self):
        def on_send(text, gw):
            if text == "first":
                gw.later(0.15, lambda: gw.add_assistant("first reply"))
            elif text == "actually second":
                gw.later(0.35, lambda: gw.add_assistant("steered reply"))
        self.gw.on_send = on_send
        turn = self.thread.turn("first", **{**FAST, "quiet_seconds": 0.35})
        ack = turn.steer("actually second")
        self.assertTrue(ack["sent"])
        events = list(turn.stream())
        result = turn.wait()
        # The pre-steer reply lands but must not complete the turn.
        self.assertEqual(result.final_response, "steered reply")
        self.assertEqual(result.steers, ["actually second"])
        self.assertTrue(any(isinstance(e, SteerSent) for e in events))
        self.assertIsInstance(events[-1], TurnCompleted)
        texts = [m.text for m in result.messages if m.role == "assistant"]
        self.assertEqual(texts, ["first reply", "steered reply"])

    def test_steer_after_completion_raises(self):
        self.gw.on_send = lambda text, gw: gw.add_assistant("done")
        turn = self.thread.turn("hi", **FAST)
        turn.wait()
        with self.assertRaises(TurnCompletedError):
            turn.steer("too late")
        with self.assertRaises(TurnCompletedError):
            turn.interrupt()

    def test_interrupt_calls_chat_cancel(self):
        turn = self.thread.turn("long task", **FAST)  # never replies
        ack = turn.interrupt()
        self.assertTrue(ack["interrupted"])
        events = list(turn.stream())
        self.assertIsInstance(events[-1], TurnInterrupted)
        self.assertEqual(turn.result.status, "interrupted")
        self.assertEqual(self.gw.cancels, [{"session_id": "sess-1"}])

    def test_draft_deltas_stream_then_complete(self):
        draft = {}

        def on_send(text, gw):
            ev = gw.add_draft("Hel")
            draft["seq"] = ev["seq"]
            gw.later(0.06, lambda: gw.add_draft("Hello", seq=ev["seq"]))
            gw.later(0.12, lambda: gw.finish_draft(ev["seq"], "Hello!"))
        self.gw.on_send = on_send
        turn = self.thread.turn("greet", **FAST)
        events = list(turn.stream())
        deltas = [e for e in events if isinstance(e, MessageDelta)]
        self.assertEqual("".join(d.delta for d in deltas), "Hello")
        completed = [e for e in events if isinstance(e, MessageCompleted)]
        self.assertEqual(completed[-1].text, "Hello!")
        self.assertEqual(turn.result.final_response, "Hello!")

    def test_live_delta_wins_and_history_does_not_double(self):
        def on_send(text, gw):
            gw.subscribe_stream.push({
                "event": "delta.text_append",
                "payload": {"session_id": "sess-1", "text": "live "}})
            gw.subscribe_stream.push({
                "event": "delta.text_append",
                "payload": {"session_id": "sess-1", "text": "text"}})
            gw.later(0.08, lambda: gw.add_assistant("live text"))
        self.gw.on_send = on_send
        turn = self.thread.turn("hi", **FAST)
        events = list(turn.stream())
        deltas = [e for e in events if isinstance(e, MessageDelta)]
        self.assertEqual("".join(d.delta for d in deltas), "live text")
        self.assertTrue(all(d.source == "live" for d in deltas))

    def test_proactive_push_does_not_satisfy_turn(self):
        def on_send(text, gw):
            gw.later(0.03, lambda: gw.add_assistant("background update",
                                                    push=True))
            gw.later(0.15, lambda: gw.add_assistant("real reply"))
        self.gw.on_send = on_send
        result = self.thread.run("hi", **FAST)
        self.assertEqual(result.final_response, "real reply")

    def test_presentation_after_reply_is_collected(self):
        def on_send(text, gw):
            gw.later(0.03, lambda: gw.add_assistant("here it is"))
            gw.later(0.08, lambda: gw.add_presentation())
        self.gw.on_send = on_send
        result = self.thread.run("make a report", **FAST)
        kinds = [e.type for e in result.events]
        self.assertIn("presentation", kinds)

    def test_native_web_sources_after_reply(self):
        url = "https://example.com/release"
        def on_send(text, gw):
            gw.later(0.03, lambda: gw.add_assistant("Source:"))
            for link in (url, url, "sandbox://workspace/private"):
                gw.later(0.08, lambda link=link: gw._add("delta.presentation", {
                    "kind": "external_link", "data": {"url": link}}))
        self.gw.on_send = on_send
        result = self.thread.run("search the web", **FAST)
        self.assertEqual(result.web_sources, [url])
        self.assertEqual(result.to_dict()["web_sources"], [url])

    def test_reasoning_lease_tracks_active_turn(self):
        self.gw.on_send = lambda text, gw: gw.later(0.15, lambda: gw.add_assistant("done"))
        turn = self.thread.turn("work", reasoning_effort="low", **FAST)
        other = make_client(self.gw).reasoning
        matching = other.acquire("low", wait=False)
        self.assertIsNotNone(matching)
        try:
            self.assertIsNone(other.acquire("max", wait=False))
            self.assertEqual(self.gw.effort_updates, ["low"])
            turn.wait()
            self.assertIsNone(other.acquire("max", wait=False))
        finally:
            matching.release()
        with other.acquire("max"):
            self.assertEqual(self.gw.effort_updates, ["low", "max"])

    def test_baseline_failure_sends_nothing(self):
        self.gw.fail_history = True
        with self.assertRaises(Exception):
            self.thread.turn("hi", **FAST)
        self.assertEqual(self.gw.sends, [])

    def test_timeout(self):
        turn = self.thread.turn("never answered",
                                **{**FAST, "timeout": 0.3})
        with self.assertRaises(TimeoutError):
            turn.wait()
        self.assertEqual(turn.result.status, "timeout")

    def test_approval_callback_decides(self):
        self.gw.approvals_pending = [{
            "approval_id": "ap-1", "status": "pending",
            "message_revision": 3, "session_id": "sess-1",
            "display": {"action_description": "Send an email",
                        "short_explanation": "to the team"},
            "decision_options": [{"kind": "allow_once",
                                  "label_text": "Allow once"},
                                 {"kind": "deny", "label_text": "Deny"}],
        }]
        seen = []

        def on_approval(ev):
            seen.append(ev)
            return "allow_once"

        def on_send(text, gw):
            # Reply only after the approval is decided.
            def check():
                if gw.decisions:
                    gw.add_assistant("sent")
                else:
                    gw.later(0.05, check)
            gw.later(0.05, check)
        self.gw.on_send = on_send
        result = self.thread.run(
            "email the team", on_approval=on_approval,
            **{**FAST, "approval_poll_interval": 0.03})
        self.assertEqual(result.final_response, "sent")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].action, "Send an email")
        self.assertEqual(self.gw.decisions[0]["decision"], "allow_once")
        self.assertEqual(self.gw.decisions[0]["expected_message_revision"], 3)

    def test_structured_output(self):
        schema = {"type": "object", "required": ["answer"],
                  "properties": {"answer": {"type": "integer"}}}
        self.gw.on_send = lambda text, gw: gw.add_assistant('{"answer": 42}')
        result = self.thread.run("meaning?", output_schema=schema, **FAST)
        self.assertEqual(result.structured_output, {"answer": 42})
        self.assertIn("JSON Schema", self.gw.sends[0]["items"][0]["text"])

    def test_structured_output_parse(self):
        schema = {"type": "object", "required": ["a"]}
        self.assertEqual(_parse_structured('```json\n{"a": 1}\n```', schema),
                         {"a": 1})
        with self.assertRaises(StructuredOutputError):
            _parse_structured("no json here", schema)
        with self.assertRaises(StructuredOutputError):
            _parse_structured('{"b": 1}', schema)

    def test_main_thread_send_has_no_session_id(self):
        self.gw.on_send = lambda text, gw: gw.add_assistant("ok")
        result = self.muse.main_thread().run("hi", **FAST)
        self.assertEqual(result.final_response, "ok")
        self.assertNotIn("session_id", self.gw.sends[0])

    def test_start_thread_renames(self):
        self.gw.on_send = lambda text, gw: gw.add_assistant("ok")
        thread = self.muse.start_thread(title="new chat")
        self.assertEqual(thread.id, "sess-1")
        self.assertEqual(thread.title, "new chat")


class AsyncTest(unittest.TestCase):
    def test_async_steer(self):
        gw = FakeGateway()

        def on_send(text, g):
            if text == "first":
                g.later(0.25, lambda: g.add_assistant("first reply"))
            else:
                g.later(0.35, lambda: g.add_assistant("steered reply"))
        gw.on_send = on_send

        async def main():
            muse = AsyncMuseClient(client=make_client(gw))
            thread = muse.resume_thread("sess-1")
            turn = await thread.turn("first", **{**FAST, "quiet_seconds": 0.35})
            await turn.steer("actually second")
            seen = [ev.type async for ev in turn.stream()]
            result = await turn.wait()
            return seen, result

        seen, result = asyncio.run(main())
        self.assertEqual(result.final_response, "steered reply")
        self.assertIn("turn.steer_sent", seen)
        self.assertEqual(seen[-1], "turn.completed")


if __name__ == "__main__":
    unittest.main()
