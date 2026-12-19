"""Multiplexed Muse gateway transport.

HTTPS auth (browser cookies -> access token -> hatch token), then an
encrypted Noise-XX WebSocket to the user's personal VM carrying protobuf
envelopes. The wire protocol, route table (``routes.json``) and protobuf
descriptors (``desc0.bin`` / ``desc1.bin``) come from the muse-cli project
(MIT, see NOTICE); this module is a from-scratch client built for SDK use.

The one structural difference from muse-cli's ``Gateway`` is multiplexing:
exactly one reader thread owns the WebSocket and the Noise decrypt state,
and dispatches every inbound frame to a per-stream queue by ``stream_id``.
Unary requests, long-lived subscriptions and several concurrent sends can
therefore share one connection. That is what makes mid-turn steering
possible: a follow-up ``chat.stream`` send can go out while a turn watcher
is still polling history and consuming the live event subscription on the
same connection, with no frame ever being consumed by the wrong caller.
"""
from __future__ import annotations

import json
import os
import queue as queue_mod
import re
import struct
import threading
import time
import urllib.parse
import uuid

from curl_cffi import CurlECode, CurlOpt, requests as rq
from curl_cffi.requests import WebSocket
from curl_cffi.requests.exceptions import CurlError
from curl_cffi.requests.websockets import WebSocketTimeout
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
from noise.connection import Keypair, NoiseConnection

from .errors import AuthError, ConnectionClosedError, GatewayError

_HERE = os.path.dirname(os.path.abspath(__file__))
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36")
GATEWAY_HOST = "hatch.metaaivm.com"
RETRYABLE_UPGRADE_STATUS = (502, 503, 504)
HATCH_APP_ID = "hatch-web"
DEFAULT_TIMEOUT = 30
SERVICE_IDS = {"daemon": 0, "sentinel": 1, "vault": 2, "authd": 3,
               "ssh_access": 4, "yolk": 5}

_pool = descriptor_pool.DescriptorPool()
for _i in (0, 1):
    _fd = descriptor_pb2.FileDescriptorProto()
    with open(os.path.join(_HERE, f"desc{_i}.bin"), "rb") as fh:
        _fd.ParseFromString(fh.read())
    _pool.Add(_fd)


def _msg(name):
    return message_factory.GetMessageClass(_pool.FindMessageTypeByName(name))


NoiseTransportFrame = _msg("ingress_rev_proxy.NoiseTransportFrame")
ServiceRequest = _msg("hatch.noise.ServiceRequest")
ServiceResponse = _msg("hatch.noise.ServiceResponse")
ServiceFrame = _msg("hatch.noise.ServiceFrame")
ApplicationRequest = _msg("hatch.noise.ApplicationRequest")

with open(os.path.join(_HERE, "routes.json")) as fh:
    ROUTES = {e["method"]: e for e in json.load(fh)}


def media_path(ref):
    """Map a sandbox path / media URL / resource dict to a /media/raw/... path."""
    if isinstance(ref, dict):
        ref = (ref.get("variants") or {}).get("original") or ref.get("path") or ref.get("url")
        if not ref:
            raise ValueError("resource has no path or variants.original")
    ref = str(ref)
    if ref.startswith("sandbox://"):
        rel = ref[len("sandbox://"):]
    elif ref.startswith(("https://", "http://")):
        rel = urllib.parse.urlsplit(ref).path
    else:
        rel = ref
    rel = rel.lstrip("/")
    if rel.startswith("media/raw/"):
        rel = rel[len("media/raw/"):]
    rel = urllib.parse.unquote(rel)
    if not rel or ".." in rel.split("/"):
        raise ValueError(f"bad sandbox path: {ref!r}")
    return "/media/raw/" + urllib.parse.quote(rel, safe="/")


def _hatch_headers(cookies, access_token=None):
    h = {
        "User-Agent": UA,
        "Referer": "https://muse.ai/",
        "Origin": "https://muse.ai",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    if cookies:
        h["Cookie"] = cookies
    if access_token:
        h["Authorization"] = f"Bearer {access_token}"
    return h


def _proxies(proxy):
    """Explicit proxy dict, or None to inherit the environment.

    Corporate machines often carry several proxy variables at once
    (HTTP_PROXY, ALL_PROXY, ...); an explicit proxy must win over all
    of them, for the HTTPS auth calls and the WebSocket alike.
    """
    return {"http": proxy, "https": proxy} if proxy else None


def _verify(ca_bundle):
    """TLS verification: system/public roots, or a caller-supplied bundle.

    Behind a corporate MITM proxy the gateway presents a leaf signed by
    the proxy's local CA, which public bundles do not trust; point
    ca_bundle at a PEM containing the public roots plus that CA.
    Never disable verification instead.
    """
    return ca_bundle if ca_bundle else True


def _post_hatch_token(url, cookies, key, label, proxy=None, ca_bundle=None):
    r = rq.post(url, headers=_hatch_headers(cookies), data=b"",
                impersonate="chrome", timeout=20, proxies=_proxies(proxy),
                verify=_verify(ca_bundle))
    if r.status_code != 200:
        raise AuthError(f"{label} -> {r.status_code} {r.text[:120]} "
                        "(cookies expired? re-export)")
    try:
        token = r.json()[key]
    except (ValueError, KeyError, TypeError):
        token = None
    if not isinstance(token, str) or not token:
        raise AuthError(f"{label} returned no {key}")
    return token


def fetch_access_token(cookies, proxy=None, ca_bundle=None):
    return _post_hatch_token("https://muse.ai/api/auth/check", cookies,
                             "access_token", "auth/check", proxy=proxy, ca_bundle=ca_bundle)


def fetch_hatch_token(cookies, access_token, vm_id, proxy=None, ca_bundle=None):
    r = rq.post(
        "https://muse.ai/api/hatch/token",
        headers=_hatch_headers(cookies, access_token),
        json={"vmAddress": f"wss://{vm_id}.metaaivm.com/", "vmName": vm_id},
        impersonate="chrome", timeout=20, proxies=_proxies(proxy),
        verify=_verify(ca_bundle),
    )
    if r.status_code != 200:
        raise AuthError(f"hatch/token -> {r.status_code} {r.text[:160]}")
    return r.json()["token"]


def load_cookies(path):
    """Accept an 'a=b; c=d' line, {"cookies": {...}} JSON, or a Netscape jar."""
    with open(path) as fh:
        text = fh.read()
    raw = text.strip()
    if raw.startswith("{"):
        try:
            d = json.loads(raw)
            if isinstance(d, dict) and "cookies" in d and isinstance(d["cookies"], dict):
                return "; ".join(f"{k}={v}" for k, v in d["cookies"].items())
            if isinstance(d, dict):
                return "; ".join(f"{k}={v}" for k, v in d.items())
        except json.JSONDecodeError:
            pass
    parts, jar_rows = [], False
    for line in text.splitlines():
        line = line.removeprefix("#HttpOnly_")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        cols = line.split("\t")
        if len(cols) >= 7:
            jar_rows = True
            if cols[0].lower() in ("muse.ai", ".muse.ai"):
                parts.append(f"{cols[5]}={cols[6]}")
    if parts:
        return "; ".join(parts)
    if not jar_rows and ("hatch_sess=" in raw or "datr=" in raw):
        for line in raw.splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line and ";" in line:
                return line
        return " ".join(raw.split())
    raise AuthError(f"could not parse cookies file {path}")


def fetch_session_info(cookies, proxy=None, ca_bundle=None):
    """Discover the user's assigned personal VM (id + gateway URL)."""
    r = rq.get("https://muse.ai/api/session", headers=_hatch_headers(cookies),
               impersonate="chrome", timeout=20, proxies=_proxies(proxy),
               verify=_verify(ca_bundle))
    if r.status_code != 200:
        raise AuthError(f"api/session -> {r.status_code} (cookies expired? re-export)")
    try:
        info = r.json()
    except ValueError:
        raise AuthError(f"api/session returned non-JSON ({r.text[:80]!r})")
    if "vm_id" not in info:
        raise GatewayError(-1, f"VM unavailable ({info!r}); retry shortly")
    return info


def wake_vm(cookies, access_token, vm_id, retry_count=0, proxy=None,
            ca_bundle=None, native_auth=False):
    """Ask Muse to wake a sleeping personal VM."""
    if native_auth:
        url = "https://hatch-api.meta.ai/hatch/vm/wake"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-API-Version": "1.0.0",
        }
        body = {
            "vm_id": vm_id,
            "retry_count": retry_count,
            "wake_trigger": "native_ladder",
            "start_source": "request_dispatch",
            "client_app_session_id": str(uuid.uuid4()).upper(),
            "app_state": "active",
        }
    else:
        url = "https://muse.ai/api/hatch/vm/wake"
        headers = _hatch_headers(cookies, access_token)
        body = {"vm_id": vm_id, "retry_count": retry_count}
    r = rq.post(url, headers=headers, json=body,
                impersonate="chrome", timeout=15, proxies=_proxies(proxy),
                verify=_verify(ca_bundle))
    return r.status_code, (r.json() if r.text else None)


def _connect_websocket(url, timeout, curl_options=None, ca_bundle=None):
    """Open a WebSocket with TLS verification on; curl_cffi defaults it off."""
    ws = WebSocket()
    kwargs = {"impersonate": "chrome", "timeout": timeout,
              "verify": _verify(ca_bundle)}
    if curl_options:
        kwargs["curl_options"] = curl_options
    ws.connect(url, **kwargs)
    return ws


def _open_websocket(url, on_retry=None, proxy=None, ca_bundle=None):
    deadline = time.monotonic() + 20
    woke = False
    for delay in (2, 3, None):
        status = None

        def response_header(line):
            nonlocal status
            match = re.match(rb"HTTP/\S+ (\d{3})(?:\s|$)", line)
            if match:
                status = int(match[1])
            return len(line)

        try:
            curl_options = {CurlOpt.HEADERFUNCTION: response_header}
            if proxy:
                curl_options[CurlOpt.PROXY] = proxy
            return _connect_websocket(
                url, deadline - time.monotonic(), curl_options,
                ca_bundle=ca_bundle)
        except CurlError as e:
            if isinstance(e, rq.exceptions.Timeout) or e.code == CurlECode.OPERATION_TIMEDOUT:
                raise TimeoutError("gateway connect timed out") from None
            if status in RETRYABLE_UPGRADE_STATUS:
                if delay is not None and time.monotonic() + delay < deadline:
                    if not woke and on_retry is not None:
                        woke = True
                        try:
                            on_retry(status)
                        except Exception:
                            pass
                    if time.monotonic() + delay < deadline:
                        time.sleep(delay)
                    if time.monotonic() < deadline:
                        continue
                message = (f"Muse's gateway is temporarily unavailable "
                           f"(HTTP {status}). Retry in a moment.")
            elif status is not None and status >= 300:
                message = f"Muse's gateway refused the WebSocket connection (HTTP {status})."
            else:
                message = f"Could not open a WebSocket to Muse's gateway (curl error {e.code})."
            # Never echo the curl error: the connection URL carries the token.
            raise GatewayError(status if status is not None and status >= 300 else -1,
                               {"error": message}) from None


_CLOSED = object()


class Stream:
    """One open gateway stream (a subscription or a streaming send).

    Iterating yields raw NDJSON record bytes as they arrive. ``status`` and
    ``headers`` fill in when the response frame lands; ``wait_status``
    blocks for that first frame, which is how a ``chat.stream`` send is
    acknowledged. Closing unregisters the stream locally; frames that
    arrive afterwards for it are dropped by the dispatcher (the protocol
    has no client-side stream-cancel frame that we know of).
    """

    def __init__(self, gateway, stream_id, frames):
        self._gateway = gateway
        self.stream_id = stream_id
        self._frames = frames
        self.status = None
        self.headers = {}
        self._status_event = threading.Event()
        self._buf = b""
        self._ended = False
        self._error = None

    def wait_status(self, timeout=None):
        """Wait for the response frame; returns the HTTP status or None."""
        if self._status_event.wait(timeout):
            return self.status
        return None

    def _next_frame(self, timeout):
        if self._error is not None:
            raise self._error
        try:
            item = self._frames.get(timeout=timeout)
        except queue_mod.Empty:
            raise TimeoutError("stream read timed out") from None
        if item is _CLOSED:
            self._ended = True
            return None
        if isinstance(item, BaseException):
            self._error = item
            raise item
        return item

    def records(self, idle_timeout=None, overall_timeout=None):
        """Yield NDJSON record bytes until the stream ends or times out."""
        deadline = None if overall_timeout is None else time.monotonic() + overall_timeout
        while not self._ended:
            wait = idle_timeout
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                wait = remaining if wait is None else min(wait, remaining)
            try:
                sf = self._next_frame(wait)
            except TimeoutError:
                return
            if sf is None:
                break
            kind = sf.WhichOneof("kind")
            if kind == "response":
                self.status = sf.response.status
                self.headers = {h.key.lower(): h.value for h in sf.response.headers}
                self._status_event.set()
                if sf.response.body:
                    self._buf += bytes(sf.response.body)
                if sf.response.end_body:
                    self._ended = True
            elif kind == "body_chunk":
                self._buf += bytes(sf.body_chunk.data)
                if sf.body_chunk.end_body:
                    self._ended = True
            elif kind == "reset":
                self._ended = True
            while b"\n" in self._buf:
                line, self._buf = self._buf.split(b"\n", 1)
                if line.strip():
                    yield line
        if self._buf.strip():
            buf, self._buf = self._buf, b""
            yield buf

    def json_records(self, **kw):
        for line in self.records(**kw):
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue

    def drain(self):
        """Consume and discard records in a background thread (send echo)."""
        def run():
            try:
                for _ in self.records():
                    pass
            except Exception:
                pass
            finally:
                self.close()
        threading.Thread(target=run, daemon=True,
                         name=f"muse-stream-drain-{self.stream_id}").start()
        return self

    def close(self):
        self._gateway._unregister(self.stream_id)
        self._ended = True
        self._status_event.set()


class Gateway:
    """One authenticated, multiplexed connection to the personal VM gateway."""

    def __init__(self, cookies, vm_id=None, access_token=None, hatch_token=None,
                 proxy=None, ca_bundle=None, native_auth=False):
        if vm_id is None:
            vm_id = fetch_session_info(cookies, proxy=proxy, ca_bundle=ca_bundle)["vm_id"]
        self.vm_id = vm_id
        self.native_auth = bool(native_auth)
        access_token = access_token or fetch_access_token(cookies, proxy=proxy, ca_bundle=ca_bundle)
        self._account_token = access_token
        hatch_token = hatch_token or fetch_hatch_token(cookies, access_token, vm_id, proxy=proxy, ca_bundle=ca_bundle)
        url = (f"wss://{GATEWAY_HOST}/v1/noise?vm_id={vm_id}"
               f"&auth_token={urllib.parse.quote(hatch_token, safe='')}"
               f"&app_id={HATCH_APP_ID}")
        # A sleeping VM often answers HTTP 502 until /api/hatch/vm/wake.
        self.ws = _open_websocket(
            url, proxy=proxy, ca_bundle=ca_bundle,
            on_retry=lambda _st: wake_vm(cookies, access_token, vm_id,
                                         proxy=proxy, ca_bundle=ca_bundle,
                                         native_auth=native_auth))
        try:
            noise = NoiseConnection.from_name(b"Noise_XX_25519_AESGCM_SHA256")
            noise.set_as_initiator()
            noise.set_keypair_from_private_bytes(Keypair.STATIC, os.urandom(32))
            noise.start_handshake()
            self.ws.send_bytes(bytes(noise.write_message(b"")), timeout=20)
            m2, _ = self.ws.recv(timeout=20)
            noise.read_message(bytes(m2))
            self.ws.send_bytes(bytes(noise.write_message(b"")), timeout=20)
            assert noise.handshake_finished
        except (WebSocketTimeout, rq.exceptions.Timeout):
            self.close()
            raise TimeoutError("gateway handshake timed out") from None
        except BaseException:
            self.close()
            raise
        self.noise = noise
        self._init_dispatch()
        self._reader = threading.Thread(target=self._reader_loop, daemon=True,
                                        name="muse-gateway-reader")
        self._reader.start()

    def _init_dispatch(self):
        self._next_stream = 1
        self._streams = {}          # stream_id -> queue of ServiceFrame
        self._streams_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._chunks = {}           # chunk_id -> {chunk_index: payload}
        self._closed = False
        self._reader_error = None

    # -- reader thread: the only WebSocket / Noise consumer ----------------
    def _reader_loop(self):
        try:
            while not self._closed:
                sf = self._read_frame()
                with self._streams_lock:
                    q = self._streams.get(sf.stream_id)
                if q is not None:
                    q.put(sf)
                # Frames for unregistered streams are dropped on purpose:
                # a locally closed subscription may keep streaming briefly.
        except BaseException as e:  # noqa: BLE001 - fanned out to waiters
            if not self._closed:
                self._reader_error = e
        finally:
            with self._streams_lock:
                queues = list(self._streams.values())
                self._streams.clear()
            for q in queues:
                q.put(self._reader_error or _CLOSED)

    def _read_frame(self):
        # A reply bigger than one Noise message (65535 bytes) arrives as
        # several transport frames sharing a chunk_id; only the joined
        # payload is a ServiceResponse. Frames of different chunk_ids can
        # interleave, so buffer per id.
        while True:
            data, _flags = self.ws.recv()
            pt = bytes(self.noise.decrypt(bytes(data)))
            ntf = NoiseTransportFrame()
            ntf.ParseFromString(pt)
            payload = bytes(ntf.payload)
            total = ntf.total_chunks or 1
            if total == 1:
                break
            parts = self._chunks.setdefault(ntf.chunk_id, {})
            parts[ntf.chunk_index] = payload
            if all(i in parts for i in range(total)):
                del self._chunks[ntf.chunk_id]
                payload = b"".join(parts[i] for i in range(total))
                break
        sr = ServiceResponse()
        sr.ParseFromString(payload)
        sf = ServiceFrame()
        sf.ParseFromString(sr.payload)
        return sf

    # -- sending ------------------------------------------------------------
    def _send_envelope(self, service_id, frame_bytes):
        outer = ServiceRequest(service=service_id, payload=frame_bytes)
        chunk_id = struct.unpack("<q", os.urandom(8))[0]
        fr = NoiseTransportFrame(chunk_id=chunk_id, chunk_index=0, total_chunks=1,
                                 payload=outer.SerializeToString())
        with self._send_lock:
            if self._closed:
                raise ConnectionClosedError("gateway connection is closed")
            self.ws.send_bytes(bytes(self.noise.encrypt(fr.SerializeToString())))

    def _register(self):
        with self._streams_lock:
            if self._closed:
                raise ConnectionClosedError("gateway connection is closed")
            sid = self._next_stream
            self._next_stream += 1
            q = queue_mod.Queue()
            self._streams[sid] = q
            return sid, q

    def _unregister(self, sid):
        with self._streams_lock:
            self._streams.pop(sid, None)

    def _open(self, method, path_params=None, body=None, query=None, route=None):
        """Register a stream queue, then send the request on it.

        Registering before sending is the whole trick: the response can
        never arrive before its queue exists, so concurrent callers cannot
        steal each other's frames.
        """
        route = route or ROUTES[method]
        path = route["path"]
        for k, v in (path_params or {}).items():
            if "{*" + k + "}" in path:
                path = path.replace("{*" + k + "}",
                                    urllib.parse.quote(str(v).lstrip("/"), safe="/"))
            else:
                safe = "/" if k.startswith("*") else ""
                path = path.replace("{" + k + "}", urllib.parse.quote(str(v), safe=safe))
        missing = re.findall(r"\{([^{}]+)\}", path)
        if missing:
            raise ValueError(f"missing path parameter(s) for {method}: {', '.join(missing)}")
        if query:
            qs = urllib.parse.urlencode(
                {k: v for k, v in query.items() if v is not None}, doseq=True)
            if qs:
                path = path + ("&" if "?" in path else "?") + qs
        if route.get("requestBody") == "empty":
            body = None
        raw = b"" if body is None else (
            body if isinstance(body, bytes) else json.dumps(body).encode())
        req = ApplicationRequest(verb=route["http"], path=path, body=raw, end_body=True)
        h = req.headers.add()
        h.key = "x-request-id"
        h.value = str(uuid.uuid4())
        if raw:
            h2 = req.headers.add()
            h2.key = "content-type"
            h2.value = "application/json"
        sid, q = self._register()
        frame = ServiceFrame(stream_id=sid)
        frame.request.CopyFrom(req)
        try:
            self._send_envelope(SERVICE_IDS.get(route.get("service", "daemon"), 0),
                                frame.SerializeToString())
        except BaseException:
            self._unregister(sid)
            raise
        return sid, q

    # -- unary request/response ---------------------------------------------
    def _exchange(self, method, path_params, body, query, timeout, route, sink):
        route = route or ROUTES[method]
        if timeout is None:
            timeout = route.get("requestTimeoutMs", DEFAULT_TIMEOUT * 1000) / 1000
        if route["http"] == "GET" and body is not None:
            if isinstance(body, dict):
                merged = dict(body)
                if query:
                    merged.update(query)
                query = merged
            body = None
        sid, q = self._open(method, path_params, body, query, route=route)
        status, headers, err, done = None, {}, [], False
        deadline = time.monotonic() + timeout

        def feed(data):
            if data:
                (sink if 200 <= status < 300 else err.append)(data)

        try:
            while not done:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"{method} response did not finish "
                                       f"within {timeout:.0f}s")
                try:
                    item = q.get(timeout=remaining)
                except queue_mod.Empty:
                    raise TimeoutError(f"{method} response did not finish "
                                       f"within {timeout:.0f}s") from None
                if item is _CLOSED:
                    raise ConnectionClosedError(
                        f"gateway connection closed during {method}")
                if isinstance(item, BaseException):
                    raise ConnectionClosedError(
                        f"gateway connection lost during {method}: {item}") from item
                kind = item.WhichOneof("kind")
                if kind == "response":
                    status = item.response.status
                    headers = {h.key.lower(): h.value for h in item.response.headers}
                    feed(bytes(item.response.body))
                    done = item.response.end_body
                elif kind == "body_chunk" and status is not None:
                    feed(bytes(item.body_chunk.data))
                    done = item.body_chunk.end_body
                elif kind == "reset":
                    raise GatewayError(
                        -1, f"stream reset {item.reset.code}: {item.reset.reason}")
        finally:
            self._unregister(sid)
        if status is None:
            raise TimeoutError(f"no response for {method}")
        if status < 200 or status >= 300:
            raise GatewayError(status, b"".join(err)[:500].decode("utf-8", "replace"))
        return headers

    def request(self, method, path_params=None, body=None, query=None,
                timeout=None, route=None):
        chunks = []
        self._exchange(method, path_params, body, query, timeout, route, chunks.append)
        return b"".join(chunks)

    def request_to(self, fh, method, path_params=None, body=None, query=None,
                   timeout=None, route=None, on_progress=None):
        written = [0]

        def sink(data):
            fh.write(data)
            written[0] += len(data)
            if on_progress:
                on_progress(written[0])
        return self._exchange(method, path_params, body, query, timeout, route, sink)

    def call_json(self, method, path_params=None, body=None, query=None, timeout=None):
        raw = self.request(method, path_params, body, query, timeout)
        try:
            d = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            raise GatewayError(-1, f"non-JSON response: {raw[:200]!r}")
        if isinstance(d, dict) and d.get("ok") is False:
            raise GatewayError(-1, f"api error: {d.get('error')}")
        return d.get("result", d) if isinstance(d, dict) else d

    # -- subscriptions / streaming sends -------------------------------------
    def open_stream(self, method, path_params=None, body=None, query=None, route=None):
        sid, q = self._open(method, path_params, body, query, route=route)
        return Stream(self, sid, q)

    def subscribe_raw(self, method, path_params=None, body=None, query=None,
                      max_records=100, idle_timeout=10, overall_timeout=120,
                      on_record=None):
        stream = self.open_stream(method, path_params, body, query)
        records = []
        try:
            for line in stream.records(idle_timeout=idle_timeout,
                                       overall_timeout=overall_timeout):
                records.append(line)
                if on_record:
                    on_record(line)
                if len(records) >= max_records:
                    break
        finally:
            stream.close()
        return records

    def subscribe_json(self, *a, **kw):
        out = []
        for line in self.subscribe_raw(*a, **kw):
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out

    def download_file(self, ref, timeout=300):
        """Bytes of a file in the agent's sandbox (sandbox://workspace/...)."""
        path = media_path(ref)
        route = {"method": "media.raw", "http": "GET", "path": path}
        return self.request("media.raw", timeout=timeout, route=route)

    @property
    def closed(self):
        return self._closed

    def close(self):
        self._closed = True
        try:
            self.ws.close()
        except Exception:  # noqa: BLE001
            pass
        # Wake every waiter even if the reader thread is stuck in recv.
        with self._streams_lock:
            queues = list(self._streams.values())
            self._streams.clear()
        for q in queues:
            q.put(_CLOSED)
