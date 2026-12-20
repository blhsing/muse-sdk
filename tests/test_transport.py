"""Multiplexing: concurrent unary + subscription, interleaved chunks."""
import json
import os
import queue
import sys
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from muse_sdk.transport import (Gateway, NoiseTransportFrame, ServiceFrame,  # noqa: E402
                                ServiceResponse)


class IdentityNoise:
    def encrypt(self, data):
        return data

    def decrypt(self, data):
        return data


class FakeWS:
    def __init__(self):
        self.inbound = queue.Queue()
        self.sent = []
        self.closed = False

    def send_bytes(self, data, timeout=None):
        self.sent.append(data)

    def recv(self, timeout=None):
        item = self.inbound.get()
        if isinstance(item, BaseException):
            raise item
        return item, 2

    def close(self):
        self.closed = True
        self.inbound.put(RuntimeError("closed"))


def frame_bytes(stream_id, status=None, body=b"", end=True, kind="response"):
    sf = ServiceFrame(stream_id=stream_id)
    if kind == "response":
        sf.response.status = status
        sf.response.body = body
        sf.response.end_body = end
    else:
        sf.body_chunk.data = body
        sf.body_chunk.end_body = end
    sr = ServiceResponse(payload=sf.SerializeToString())
    ntf = NoiseTransportFrame(chunk_id=stream_id * 1000, chunk_index=0,
                              total_chunks=1, payload=sr.SerializeToString())
    return ntf.SerializeToString()


def chunked_frame_bytes(stream_id, status, body, chunk_id):
    sf = ServiceFrame(stream_id=stream_id)
    sf.response.status = status
    sf.response.body = body
    sf.response.end_body = True
    sr = ServiceResponse(payload=sf.SerializeToString())
    payload = sr.SerializeToString()
    half = len(payload) // 2
    out = []
    for i, part in enumerate((payload[:half], payload[half:])):
        ntf = NoiseTransportFrame(chunk_id=chunk_id, chunk_index=i,
                                  total_chunks=2, payload=part)
        out.append(ntf.SerializeToString())
    return out


def make_gateway():
    gw = Gateway.__new__(Gateway)
    gw.vm_id = "vm-test"
    gw.ws = FakeWS()
    gw.noise = IdentityNoise()
    gw._init_dispatch()
    gw._reader = threading.Thread(target=gw._reader_loop, daemon=True)
    gw._reader.start()
    return gw


class MultiplexTest(unittest.TestCase):
    def test_large_outbound_request_is_chunked(self):
        gw = make_gateway()
        try:
            payload = bytes(range(251)) * 900
            gw._send_envelope(0, payload)
            frames = [NoiseTransportFrame.FromString(raw) for raw in gw.ws.sent]
            self.assertEqual(len(frames), 4)
            self.assertEqual([f.chunk_index for f in frames], list(range(4)))
            self.assertEqual({f.total_chunks for f in frames}, {4})
            self.assertEqual(len({f.chunk_id for f in frames}), 1)
            self.assertTrue(all(len(raw) + 16 <= 65535 for raw in gw.ws.sent))
            from muse_sdk.transport import ServiceRequest
            service = ServiceRequest.FromString(b"".join(f.payload for f in frames))
            self.assertEqual(service.payload, payload)
        finally:
            gw.close()

    def test_concurrent_requests_do_not_steal_frames(self):
        gw = make_gateway()
        results = {}

        def call(name, method):
            results[name] = gw.call_json(method, timeout=5)

        t1 = threading.Thread(target=call, args=("a", "identity"))
        t1.start()
        # Wait until request A is on the wire (stream 1), then start B.
        while len(gw.ws.sent) < 1:
            pass
        t2 = threading.Thread(target=call, args=("b", "chat.unread_count"))
        t2.start()
        while len(gw.ws.sent) < 2:
            pass
        # Answer B first, then A: each caller must get its own reply.
        gw.ws.inbound.put(frame_bytes(2, 200, json.dumps({"who": "b"}).encode()))
        gw.ws.inbound.put(frame_bytes(1, 200, json.dumps({"who": "a"}).encode()))
        t1.join(5)
        t2.join(5)
        self.assertEqual(results, {"a": {"who": "a"}, "b": {"who": "b"}})
        gw.close()

    def test_subscription_and_unary_coexist_with_interleaved_chunks(self):
        gw = make_gateway()
        stream = gw.open_stream("chat.subscribe", body={"capabilities": []})
        self.assertEqual(stream.stream_id, 1)
        result = {}
        t = threading.Thread(
            target=lambda: result.update(
                v=gw.call_json("identity", timeout=5)))
        t.start()
        while len(gw.ws.sent) < 2:
            pass
        # Subscription record, then a chunked unary reply split around
        # another subscription record.
        gw.ws.inbound.put(frame_bytes(
            1, 200, b'{"event":"delta.text_append","payload":{"text":"hi"}}\n',
            end=False))
        chunks = chunked_frame_bytes(
            2, 200, json.dumps({"name": "x" * 500}).encode(), chunk_id=99)
        gw.ws.inbound.put(chunks[0])
        gw.ws.inbound.put(frame_bytes(
            1, None, b'{"event":"delta.message_done","payload":{}}\n',
            end=False, kind="body_chunk"))
        gw.ws.inbound.put(chunks[1])
        t.join(5)
        self.assertEqual(result["v"]["name"], "x" * 500)
        records = []
        gen = stream.json_records(idle_timeout=0.3)
        for rec in gen:
            records.append(rec)
            if len(records) == 2:
                break
        self.assertEqual([r["event"] for r in records],
                         ["delta.text_append", "delta.message_done"])
        stream.close()
        gw.close()

    def test_multiple_subscriptions_share_reader_without_stealing_frames(self):
        gw = make_gateway()
        node_stream = gw.open_stream("chat.subscribe", body={})
        turn_stream = gw.open_stream(
            "chat.subscribe", body={"session_id": "sess-1"})
        self.assertNotEqual(node_stream.stream_id, turn_stream.stream_id)

        gw.ws.inbound.put(frame_bytes(
            node_stream.stream_id, 200,
            b'{"event":"task.status","payload":{"task_id":"t1"}}\n',
            end=False))
        gw.ws.inbound.put(frame_bytes(
            turn_stream.stream_id, 200,
            b'{"event":"delta.text_append","payload":{"text":"hi"}}\n',
            end=False))

        node_record = next(node_stream.json_records(idle_timeout=1))
        turn_record = next(turn_stream.json_records(idle_timeout=1))
        self.assertEqual(node_record["event"], "task.status")
        self.assertEqual(turn_record["event"], "delta.text_append")
        node_stream.close()
        turn_stream.close()
        gw.close()

    def test_error_status_raises_gateway_error(self):
        gw = make_gateway()
        result = {}

        def call():
            try:
                gw.call_json("identity", timeout=5)
            except Exception as e:  # noqa: BLE001
                result["error"] = e
        t = threading.Thread(target=call)
        t.start()
        while len(gw.ws.sent) < 1:
            pass
        gw.ws.inbound.put(frame_bytes(1, 403, b"nope"))
        t.join(5)
        self.assertEqual(result["error"].status, 403)
        gw.close()


if __name__ == "__main__":
    unittest.main()


class ProxyConfigTest(unittest.TestCase):
    def test_explicit_proxy_overrides_env(self):
        import os
        from unittest import mock
        from muse_sdk.auth import MuseConfig
        from muse_sdk.transport import _proxies
        self.assertIsNone(_proxies(None))
        self.assertEqual(_proxies("http://p:18080"),
                         {"http": "http://p:18080", "https": "http://p:18080"})
        with mock.patch.dict(os.environ, {"MUSE_SDK_PROXY": "http://env:1"}):
            self.assertEqual(MuseConfig(config_dir="/tmp/x").proxy,
                             "http://env:1")
            self.assertEqual(
                MuseConfig(config_dir="/tmp/x", proxy="http://arg:2").proxy,
                "http://arg:2")
