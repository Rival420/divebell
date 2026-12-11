"""
Divebell: a console for probing JSON-RPC and MCP servers.

Lower it into an unknown endpoint and read what surfaces.

Divebell originates every request it makes; it is not an intercepting proxy
and does not stand in the path of another client's traffic. The browser never
talks to the target directly. This Flask app forwards on Divebell's behalf,
which lets it:
  * sidestep CORS, which is why the proxy exists at all,
  * negotiates both `application/json` and `text/event-stream` responses,
  * parses SSE-framed JSON-RPC replies back into plain objects, reading
    long-lived streams under a wall-clock and byte budget so a listening
    stream returns what it has instead of hanging,
  * speak either protocol era, the `initialize` handshake of 2024-11-05
    through 2025-11-25 or the stateless per-request metadata of 2026-07-28,
    and work out on its own which one a target answers to,
  * record the full wire exchange: the exact request line, headers and body
    that went out, and the exact status, headers and body that came back, so
    the operator can see what was sent rather than a summary of it.

Endpoints:
  POST /api/detect  run the era-detection ladder against a target
  POST /api/rpc     one JSON-RPC call in a chosen (or detected) dialect
  POST /api/replay  one request with a verbatim body and any HTTP method
                    (repeater / intruder path, and how GET/DELETE are reached)
  POST /api/probe   full enumerate in whichever era the target speaks
"""

from __future__ import annotations

import base64
import codecs
import hashlib
import json
import os
import re
import secrets
import threading
import time
import uuid
from typing import Any, Iterable, Iterator
from urllib.parse import quote, urlencode, urlsplit

import requests
from flask import Flask, Response, jsonify, render_template, request

import checks

app = Flask(__name__)

# --------------------------------------------------------------------------- #
# protocol constants
# --------------------------------------------------------------------------- #
# Newest first. The split is the thing that matters: everything from 2025-11-25
# back opens with an `initialize` handshake and carries a session; 2026-07-28
# deleted the handshake, the session and the GET stream, and puts the protocol
# version, client identity and capabilities in every single request instead.
MODERN_VERSIONS = ("2026-07-28",)
LEGACY_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
PROTOCOL_VERSIONS = MODERN_VERSIONS + LEGACY_VERSIONS
PROTOCOL_VERSION = "2025-06-18"

CLIENT_INFO = {"name": "Divebell", "version": "1.0"}

META_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CLIENT_INFO = "io.modelcontextprotocol/clientInfo"
META_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"

# Error codes the specification reserves for itself. Seeing any of these proves
# the responder speaks a modern revision, which is what makes era detection work.
ERR_HEADER_MISMATCH = -32020
ERR_MISSING_CAPABILITY = -32021
ERR_UNSUPPORTED_VERSION = -32022
MODERN_ERRORS = {ERR_HEADER_MISMATCH, ERR_MISSING_CAPABILITY, ERR_UNSUPPORTED_VERSION}
ERR_METHOD_NOT_FOUND = -32601

ERROR_NAMES = {
    -32700: "Parse error",
    -32600: "Invalid request",
    -32601: "Method not found",
    -32602: "Invalid params",
    -32603: "Internal error",
    -32002: "Resource not found (pre-2026-07-28)",
    ERR_HEADER_MISMATCH: "HeaderMismatch",
    ERR_MISSING_CAPABILITY: "MissingRequiredClientCapability",
    ERR_UNSUPPORTED_VERSION: "UnsupportedProtocolVersion",
}

DEFAULT_TIMEOUT = 30
MAX_TIMEOUT = 120
STREAM_SECONDS = 10        # how long a buffered read will sit on an open stream
LIVE_SECONDS = 900         # hard ceiling on a live stream the operator opened
LIVE_SLOTS = 4             # concurrent live streams; each one parks a worker thread
MAX_BODY_BYTES = 4_000_000
MAX_PAGES = 25             # guard against a server that cursors forever
USER_AGENT = "Divebell/1.0 (+jsonrpc-mcp-probe)"

ALLOWED_METHODS = {"POST", "GET", "DELETE", "OPTIONS", "HEAD", "PUT", "PATCH"}
BODYLESS_METHODS = {"GET", "HEAD", "DELETE", "OPTIONS"}

# RFC 9110 field-value: visible ASCII plus space/htab, no leading or trailing
# whitespace. Anything else has to travel base64 in the sentinel wrapper.
SAFE_HEADER = re.compile(r"^[\x21-\x7e](?:[\x20\x09\x21-\x7e]*[\x21-\x7e])?$")
B64_OPEN, B64_CLOSE = "=?base64?", "?="


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def parse_header_lines(raw: str) -> dict[str, str]:
    """Turn a 'Key: value' per-line blob into a header dict. Blank/`#` skipped."""
    headers: dict[str, str] = {}
    for line in (raw or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        value = value.strip()
        if key:
            headers[key] = value
    return headers


def header_value(value: Any) -> str:
    """
    Encode a value for an `Mcp-Name` / `Mcp-Param-*` header.

    Plain ASCII travels as-is. Anything else goes base64 inside
    `=?base64?…?=`: non-ASCII, control characters, padding whitespace, or a
    literal that would be mistaken for the sentinel itself.
    """
    text = "true" if value is True else "false" if value is False else str(value)
    looks_like_sentinel = text.startswith(B64_OPEN) and text.endswith(B64_CLOSE)
    if text and SAFE_HEADER.match(text) and not looks_like_sentinel:
        return text
    return B64_OPEN + base64.b64encode(text.encode("utf-8")).decode("ascii") + B64_CLOSE


class SSEParser:
    """
    Incremental Server-Sent Events parser.

    The same parser serves both paths: fed a whole body it yields every frame
    at once, fed socket chunks it yields each frame the moment its terminating
    blank line arrives. Comment lines are surfaced rather than dropped. On a
    long-lived stream they are the keep-alive, and seeing them is the only way
    to tell a quiet channel from a dead one.
    """

    def __init__(self) -> None:
        self.buffer = ""
        self.data: list[str] = []
        self.event: str | None = None

    def feed(self, text: str) -> Iterator[dict]:
        self.buffer += text
        while "\n" in self.buffer:
            line, _, self.buffer = self.buffer.partition("\n")
            yield from self._line(line.rstrip("\r"))

    def close(self) -> Iterator[dict]:
        if self.buffer:
            leftover, self.buffer = self.buffer, ""
            yield from self._line(leftover.rstrip("\r"))
        if self.data:
            yield self._flush()

    def _line(self, line: str) -> Iterator[dict]:
        if line == "":
            if self.data:
                yield self._flush()
            return
        if line.startswith(":"):
            yield {"kind": "comment", "raw": line}
            return
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "data":
            self.data.append(value)
        elif field == "event":
            self.event = value
        # `id` and `retry` belong to resumability, which 2026-07-28 removed.

    def _flush(self) -> dict:
        chunk = "\n".join(self.data)
        self.data = []
        event, self.event = self.event, None
        try:
            payload = json.loads(chunk)
        except ValueError:
            payload = None
        return {"kind": "frame", "event": event, "raw": chunk, "payload": payload}


def classify(payload: Any) -> str:
    """What kind of JSON-RPC message is this?"""
    if not isinstance(payload, dict):
        return "other"
    if payload.get("method") and "id" not in payload:
        return "notification"
    if "result" in payload or "error" in payload:
        return "response"
    if payload.get("method"):
        return "request"          # server-initiated; only legal pre-2026-07-28
    return "other"


def sse_frames(text: str) -> list[dict]:
    parser = SSEParser()
    frames = list(parser.feed(text)) + list(parser.close())
    for i, frame in enumerate(frames, 1):
        frame["seq"] = i
        if frame["kind"] == "frame":
            frame["type"] = classify(frame.get("payload"))
            if isinstance(frame.get("payload"), dict):
                frame["method"] = frame["payload"].get("method")
    return frames


def decode_payload(text: str, ctype: str) -> Any:
    """
    Pick the JSON-RPC payload out of a response body, whether it arrived as
    plain JSON or an SSE stream. For SSE the answer is the last frame that
    looks like a response. A server may emit progress notifications first, and
    those are kept separately rather than thrown away.
    """
    if "text/event-stream" not in ctype:
        try:
            return json.loads(text)
        except ValueError:
            return {"_raw": text} if text else None

    payloads = [f["payload"] for f in sse_frames(text)
                if f["kind"] == "frame" and f.get("payload") is not None]
    if not payloads:
        return {"_raw": text} if text else None
    for payload in reversed(payloads):
        if isinstance(payload, dict) and ("result" in payload or "error" in payload):
            return payload
    return payloads[-1]


def read_body(resp: requests.Response, stream_seconds: int) -> tuple[str, int, bool]:
    """
    Drain a response under a time and size budget.

    A handshake-era server's GET stream stays open indefinitely by design, so
    reading it to completion is not an option. We take what arrives inside the
    budget and say so. Returns (text, byte count, truncated).
    """
    chunks: list[bytes] = []
    total = 0
    truncated = False
    deadline = time.monotonic() + max(1, stream_seconds)
    try:
        for chunk in resp.iter_content(chunk_size=8192):
            if chunk:
                chunks.append(chunk)
                total += len(chunk)
            if total >= MAX_BODY_BYTES or time.monotonic() >= deadline:
                truncated = True
                break
    except requests.exceptions.RequestException:
        truncated = True
    finally:
        resp.close()

    raw = b"".join(chunks)
    # `apparent_encoding` would re-read resp.content, which no longer exists
    # once the body has been streamed. Fall straight back to UTF-8 instead.
    try:
        text = raw.decode(resp.encoding or "utf-8", "replace")
    except LookupError:
        text = raw.decode("utf-8", "replace")
    return text, total, truncated


def _as_text(body: Any) -> str:
    if body is None:
        return ""
    if isinstance(body, bytes):
        return body.decode("utf-8", "replace")
    return str(body)


def clamp(value: Any, lo: int, hi: int, default: int) -> int:
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return default


def rpc_error(envelope: dict) -> dict | None:
    body = envelope.get("response")
    err = body.get("error") if isinstance(body, dict) else None
    return err if isinstance(err, dict) else None


def rpc_result(envelope: dict) -> Any:
    body = envelope.get("response")
    return body.get("result") if isinstance(body, dict) else None


def best_common(offered: Iterable[str]) -> str | None:
    """Pick the newest revision both sides know, preferring ours in order."""
    known = {str(v) for v in offered or ()}
    for version in PROTOCOL_VERSIONS:
        if version in known:
            return version
    return None


# --------------------------------------------------------------------------- #
# the transport primitive
# --------------------------------------------------------------------------- #
def exchange(
    session: requests.Session,
    url: str,
    body: str,
    headers: dict[str, str],
    *,
    method: str = "POST",
    protocol: str | None = PROTOCOL_VERSION,
    verify: bool = True,
    timeout: int = DEFAULT_TIMEOUT,
    stream_seconds: int = STREAM_SECONDS,
) -> dict[str, Any]:
    """
    One HTTP request to the target, with both halves of the conversation
    recorded.

    `wire` holds exactly what crossed the socket in each direction, so nothing
    the proxy does is hidden from the operator. The rest of the envelope is
    convenience laid on top of it. A transport failure still
    returns the request half, because you want to see what was attempted.

    The body goes out verbatim. Malformed JSON is a legitimate thing to send.
    Operator-supplied headers win over every default, including the protocol
    header, so any of them can be overridden or tested by omission.
    """
    method = method.upper()
    if method not in ALLOWED_METHODS:
        return _err({"method": method, "url": url, "headers": {}, "body": body},
                    f"Method {method} is not forwarded by this proxy")

    send_body = "" if method in BODYLESS_METHODS else body
    defaults = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/event-stream",
    }
    if send_body:
        defaults["Content-Type"] = "application/json"
    if protocol:
        defaults["MCP-Protocol-Version"] = protocol
    merged = {**defaults, **headers}

    try:
        prep = session.prepare_request(requests.Request(
            method, url,
            data=send_body.encode("utf-8") if send_body else None,
            headers=merged,
        ))
    except requests.exceptions.RequestException as exc:
        return _err({"method": method, "url": url, "headers": merged, "body": send_body},
                    f"Could not build request: {exc}")

    wire_request = {
        "method": prep.method,
        "url": prep.url,
        "headers": dict(prep.headers),
        "body": _as_text(prep.body),
    }

    started = time.perf_counter()
    try:
        # Do not follow redirects. A console that quietly chases a
        # 302 hides the hop, and the hop is often the interesting part: an
        # http to https upgrade, a path rewrite, or an OAuth callback.
        resp = session.send(prep, verify=verify, timeout=timeout, stream=True,
                            allow_redirects=False)
    except requests.exceptions.SSLError as exc:
        return _err(wire_request, f"TLS error: {exc}. Try disabling verify.")
    except requests.exceptions.ConnectionError as exc:
        return _err(wire_request, f"Connection failed: {exc}")
    except requests.exceptions.Timeout:
        return _err(wire_request, f"Timed out after {timeout}s")
    except requests.exceptions.RequestException as exc:
        return _err(wire_request, f"Request error: {exc}")

    text, nbytes, truncated = read_body(resp, stream_seconds)
    elapsed = round((time.perf_counter() - started) * 1000, 1)
    ctype = resp.headers.get("Content-Type", "")

    # Everything that arrived, not just the frame we answer with: a tool call
    # that reported progress before finishing said more than its result.
    frames = sse_frames(text) if "text/event-stream" in ctype else []

    return {
        "ok": resp.ok,
        "status": resp.status_code,
        "elapsed_ms": elapsed,
        "wire": {
            "request": wire_request,
            "response": {
                "status": resp.status_code,
                "reason": resp.reason or "",
                "headers": dict(resp.headers),
                "body": text,
                "bytes": nbytes,
                "truncated": truncated,
            },
        },
        "response": decode_payload(text, ctype),
        "frames": frames,
        "headers": dict(resp.headers),
        "session_id": resp.headers.get("Mcp-Session-Id"),
        "stream_truncated": truncated,
        "error": None,
    }


def _err(wire_request: dict, message: str) -> dict[str, Any]:
    return {
        "ok": False,
        "status": 0,
        "elapsed_ms": 0,
        "wire": {"request": wire_request, "response": None},
        "response": None,
        "frames": [],
        "headers": {},
        "session_id": None,
        "stream_truncated": False,
        "error": message,
    }


# --------------------------------------------------------------------------- #
# dialects: the one place the two protocol eras differ
# --------------------------------------------------------------------------- #
KEEP = object()          # "use the dialect's version", distinct from "send none"


class Dialect:
    """
    How a request is shaped for one protocol era.

    Everything above this layer talks about methods and params; everything
    below it moves bytes. The era differences live here and nowhere else:
    whether a handshake happens, whether a session is carried, what decorates
    the params, and which HTTP headers mirror the body.
    """

    era = "?"
    opens_with_handshake = False
    carries_session = False

    def __init__(self, version: str, capabilities: dict | None = None):
        self.version = version
        self.capabilities = capabilities if capabilities is not None else {}

    def params_for(self, method: str, params: dict | None) -> dict | None:
        return params

    def headers_for(self, method: str, params: dict | None) -> dict[str, str]:
        return {}

    def enumerate_plan(self) -> tuple[tuple[str, str, str], ...]:
        return (
            ("tools/list", "tools", "tools"),
            ("resources/list", "resources", "resources"),
            ("resources/templates/list", "resources", "resourceTemplates"),
            ("prompts/list", "prompts", "prompts"),
        )

    def describe(self) -> dict[str, Any]:
        return {"era": self.era, "version": self.version}


class LegacyDialect(Dialect):
    """
    2024-11-05 … 2025-11-25. Opens with `initialize`, follows with
    `notifications/initialized`, and carries the server's `Mcp-Session-Id` on
    every later request. Params travel plain.
    """

    era = "legacy"
    opens_with_handshake = True
    carries_session = True


class ModernDialect(Dialect):
    """
    2026-07-28. No handshake and no session: each request declares its own
    protocol version, client identity and capabilities in `_meta`, and mirrors
    `method` and the call's subject into `Mcp-Method` / `Mcp-Name` headers. A
    server that processes the body MUST reject any mismatch with -32020, so the
    headers are derived from the decorated params rather than assembled twice.
    """

    era = "modern"

    #  method -> the params field `Mcp-Name` mirrors
    NAME_FIELD = {
        "tools/call": "name",
        "prompts/get": "name",
        "resources/read": "uri",
    }

    def params_for(self, method: str, params: dict | None) -> dict | None:
        decorated = dict(params or {})
        meta = dict(decorated.get("_meta") or {})
        meta.setdefault(META_VERSION, self.version)
        meta.setdefault(META_CLIENT_INFO, CLIENT_INFO)
        meta.setdefault(META_CAPABILITIES, self.capabilities)
        decorated["_meta"] = meta
        return decorated

    def headers_for(self, method: str, params: dict | None) -> dict[str, str]:
        headers = {"Mcp-Method": method}
        field = self.NAME_FIELD.get(method)
        if field and isinstance(params, dict):
            value = params.get(field)
            if value is not None:
                headers["Mcp-Name"] = header_value(value)
        return headers

    def enumerate_plan(self):
        # `server/discover` is mandatory here and hands back capabilities and
        # identity in one call, so it stands in for the whole handshake.
        return (("server/discover", None, None),) + super().enumerate_plan()


def make_dialect(era: str, version: str | None, capabilities: dict | None) -> Dialect:
    if era == "modern":
        return ModernDialect(version or MODERN_VERSIONS[0], capabilities)
    return LegacyDialect(version or PROTOCOL_VERSION, capabilities)


def era_of(version: str | None) -> str:
    return "modern" if version in MODERN_VERSIONS else "legacy"


# --------------------------------------------------------------------------- #
# a conversation with one target
# --------------------------------------------------------------------------- #
class Conversation:
    """
    Transport plus dialect plus whatever state the era needs.

    For the legacy era that state is the session id; for the modern era there
    is none, which is the entire point of the revision.
    """

    def __init__(
        self,
        session: requests.Session,
        url: str,
        dialect: Dialect,
        base_headers: dict[str, str],
        *,
        verify: bool = True,
        timeout: int = DEFAULT_TIMEOUT,
    ):
        self.session = session
        self.url = url
        self.dialect = dialect
        self.base_headers = dict(base_headers)
        self.verify = verify
        self.timeout = timeout
        self.session_id: str | None = self.base_headers.get("Mcp-Session-Id")

    def call(
        self,
        method: str,
        params: dict | None = None,
        *,
        notification: bool = False,
        extra_headers: dict[str, str] | None = None,
        protocol: Any = KEEP,
    ) -> dict[str, Any]:
        shaped = self.dialect.params_for(method, params)

        headers = dict(self.base_headers)
        if self.dialect.carries_session and self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        headers.update(self.dialect.headers_for(method, shaped))
        if extra_headers:
            headers.update(extra_headers)

        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if shaped is not None:
            payload["params"] = shaped
        if not notification:
            payload["id"] = str(uuid.uuid4())

        env = exchange(
            self.session, self.url, json.dumps(payload), headers,
            protocol=self.dialect.version if protocol is KEEP else protocol,
            verify=self.verify, timeout=self.timeout,
        )
        env["request"] = payload
        env["method"] = method
        env["era"] = self.dialect.era
        if env.get("session_id"):
            self.session_id = env["session_id"]
        return env


# --------------------------------------------------------------------------- #
# era detection
# --------------------------------------------------------------------------- #
def looks_like_sse_endpoint(envelope: dict) -> bool:
    """The deprecated 2024-11-05 transport opens with an `endpoint` SSE event."""
    wire = (envelope.get("wire") or {}).get("response") or {}
    return "event: endpoint" in (wire.get("body") or "")


def detect_era(
    session: requests.Session,
    url: str,
    base_headers: dict[str, str],
    *,
    capabilities: dict | None = None,
    verify: bool = True,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """
    Work out which protocol era a target answers to, following the ladder the
    specification lays down for dual-era clients.

    Try a modern request first. A recognised modern error (-32020/-32021/-32022)
    proves the server is modern even though this particular request failed, so
    correct and retry rather than falling back. Anything else means drop to the
    `initialize` handshake, and failing that, to the deprecated HTTP+SSE
    transport, which announces itself with an `endpoint` event on GET.

    Returns the determination plus every exchange it took to reach it, so the
    reasoning is auditable rather than asserted.
    """
    trail: list[dict[str, Any]] = []
    notes: list[str] = []

    # ---- rung 1: modern. server/discover is mandatory in 2026-07-28. ----
    version = MODERN_VERSIONS[0]
    conv = Conversation(session, url, ModernDialect(version, capabilities),
                        base_headers, verify=verify, timeout=timeout)
    env = conv.call("server/discover")
    trail.append(env)

    if rpc_result(env) is not None:
        notes.append(f"server/discover answered at {version}")
        return _verdict("modern", version, notes, trail, rpc_result(env))

    err = rpc_error(env)
    code = err.get("code") if err else None

    if code == ERR_UNSUPPORTED_VERSION:
        offered = (err.get("data") or {}).get("supported") or []
        notes.append(f"-32022 names supported versions: {', '.join(map(str, offered)) or 'none'}")
        pick = best_common(offered)
        if pick and era_of(pick) == "modern" and pick != version:
            retry = Conversation(session, url, ModernDialect(pick, capabilities),
                                 base_headers, verify=verify, timeout=timeout)
            env2 = retry.call("server/discover")
            trail.append(env2)
            if rpc_result(env2) is not None:
                notes.append(f"retried at {pick} and it answered")
                return _verdict("modern", pick, notes, trail, rpc_result(env2))
        if pick and era_of(pick) == "legacy":
            notes.append(f"server is modern-aware but offers only {pick}")
            return _verdict("legacy", pick, notes, trail, None)
        return _verdict("modern", pick or version, notes, trail, None)

    if code in MODERN_ERRORS:
        notes.append(f"{ERROR_NAMES.get(code, code)} ({code}) is a specification-reserved "
                     f"code, so the server is modern")
        return _verdict("modern", version, notes, trail, None)

    if code == ERR_METHOD_NOT_FOUND:
        notes.append("server/discover is not implemented, though it is mandatory "
                     "from 2026-07-28")
    elif err:
        notes.append(f"server/discover failed with {code}")
    elif env.get("error"):
        notes.append(f"server/discover: {env['error']}")
    else:
        notes.append(f"server/discover returned HTTP {env.get('status')} with no JSON-RPC error")

    # ---- rung 2: legacy handshake ----
    for candidate in ("2025-11-25", PROTOCOL_VERSION):
        legacy = Conversation(session, url, LegacyDialect(candidate, capabilities),
                              base_headers, verify=verify, timeout=timeout)
        env = legacy.call("initialize", {
            "protocolVersion": candidate,
            "capabilities": capabilities or {},
            "clientInfo": CLIENT_INFO,
        })
        trail.append(env)
        result = rpc_result(env)
        if isinstance(result, dict) and result.get("protocolVersion"):
            spoken = str(result["protocolVersion"])
            notes.append(f"initialize at {candidate} answered with {spoken}")
            if spoken != candidate:
                notes.append("server answered a different revision than it was asked for")
            return _verdict("legacy", spoken, notes, trail, result)
        if rpc_result(env) is not None:
            notes.append(f"initialize at {candidate} answered without a protocolVersion")
            return _verdict("legacy", candidate, notes, trail, result)
        break  # one refusal is enough; a second version rarely changes it

    notes.append("initialize did not produce a usable result")

    # ---- rung 3: the deprecated 2024-11-05 HTTP+SSE transport ----
    env = exchange(session, url, "", base_headers, method="GET",
                   protocol=None, verify=verify, timeout=timeout, stream_seconds=3)
    env["method"] = "GET"
    trail.append(env)
    if looks_like_sse_endpoint(env):
        notes.append("GET produced an SSE `endpoint` event: deprecated HTTP+SSE transport")
        return _verdict("http+sse", "2024-11-05", notes, trail, None)

    notes.append("GET produced no `endpoint` event either")
    return _verdict("unknown", None, notes, trail, None)


def _verdict(era, version, notes, trail, payload) -> dict[str, Any]:
    return {
        "era": era,
        "version": version,
        "notes": notes,
        "exchanges": trail,
        "discovery": payload,
    }


# --------------------------------------------------------------------------- #
# enumeration
# --------------------------------------------------------------------------- #
def _extract(envelope: dict, path: list[str]) -> Any:
    node: Any = envelope
    for key in path:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def _has_cap(capabilities: Any, name: str | None) -> bool | None:
    if name is None or not isinstance(capabilities, dict):
        return None
    return name in capabilities


def _page_items(envelope: dict, key: str) -> list | None:
    items = _extract(envelope, ["response", "result", key])
    return items if isinstance(items, list) else None


def paginate(conv: Conversation, method: str, key: str) -> dict[str, Any]:
    """
    Run a `*/list` method to exhaustion, following `nextCursor`.

    Every MCP listing is paginated, so reading only the first page silently
    under-reports the server, which is the one thing an enumeration tool must
    not do.
    Returns one envelope whose result[key] is every page concatenated, plus the
    per-page envelopes so each round trip is still inspectable on its own.
    """
    first = conv.call(method, {})
    items = _page_items(first, key)
    if not first.get("ok") or first.get("error") or items is None:
        return {**first, "pages": 1, "page_exchanges": [first]}

    merged = list(items)
    exchanges = [first]
    cursor = _extract(first, ["response", "result", "nextCursor"])
    while cursor and len(exchanges) < MAX_PAGES:
        nxt = conv.call(method, {"cursor": cursor})
        exchanges.append(nxt)
        more = _page_items(nxt, key)
        if not nxt.get("ok") or more is None:
            break
        merged.extend(more)
        cursor = _extract(nxt, ["response", "result", "nextCursor"])

    out = json.loads(json.dumps(first))  # payload is plain JSON; safe to clone
    out["response"]["result"][key] = merged
    out["response"]["result"].pop("nextCursor", None)
    out["pages"] = len(exchanges)
    out["page_exchanges"] = exchanges
    if cursor and len(exchanges) >= MAX_PAGES:
        out["truncated"] = f"stopped after {MAX_PAGES} pages; more remain"
    return out


def run_enumeration(conv: Conversation, capabilities_hint: Any = None) -> dict[str, Any]:
    """Walk a target's whole published surface in whichever era it speaks."""
    steps: list[dict[str, Any]] = []
    server_info = None
    server_caps = capabilities_hint
    instructions = None

    if conv.dialect.opens_with_handshake:
        init = conv.call("initialize", {
            "protocolVersion": conv.dialect.version,
            "capabilities": conv.dialect.capabilities,
            "clientInfo": CLIENT_INFO,
        })
        steps.append({"step": "initialize", **init})
        result = rpc_result(init)
        if isinstance(result, dict):
            server_info = result.get("serverInfo")
            server_caps = result.get("capabilities")
            instructions = result.get("instructions")
        if not init.get("ok") or result is None:
            return _enumeration(conv, steps, server_info, server_caps, instructions)

        note = conv.call("notifications/initialized", {}, notification=True)
        steps.append({"step": "notifications/initialized", **note})

    for method, cap, key in conv.dialect.enumerate_plan():
        if key is None:                      # server/discover: a single call
            env = conv.call(method)
            steps.append({"step": method, "advertised": None, **env})
            result = rpc_result(env)
            if isinstance(result, dict):
                server_caps = result.get("capabilities", server_caps)
                instructions = result.get("instructions", instructions)
                meta = result.get("_meta") or {}
                server_info = meta.get("io.modelcontextprotocol/serverInfo", server_info)
            continue
        res = paginate(conv, method, key)
        steps.append({"step": method, "advertised": _has_cap(server_caps, cap), **res})

    return _enumeration(conv, steps, server_info, server_caps, instructions)


def _enumeration(conv, steps, server_info, server_caps, instructions):
    return {
        "url": conv.url,
        "era": conv.dialect.era,
        "protocol": conv.dialect.version,
        "session_id": conv.session_id,
        "server_info": server_info,
        "capabilities": server_caps,
        "instructions": instructions,
        "claimed_capabilities": conv.dialect.capabilities,
        "steps": steps,
    }


# --------------------------------------------------------------------------- #
# request plumbing shared by the routes
# --------------------------------------------------------------------------- #
def claimed_capabilities(data: dict) -> dict:
    # Only claim `roots` and `sampling` when the operator asks for it. Claiming
    # them by default is a lie: Divebell has no way to answer a server that
    # takes it up on the offer, and the server then blocks until it times out.
    if data.get("claim_capabilities"):
        return {"roots": {"listChanged": True}, "sampling": {}}
    return {}


def resolve_dialect(
    session: requests.Session,
    url: str,
    headers: dict[str, str],
    data: dict,
    *,
    verify: bool,
    timeout: int,
) -> tuple[Dialect, dict | None]:
    """
    Settle on a dialect: the operator's explicit choice, or the detection
    ladder when they asked for `auto`. Returns the dialect and, when detection
    ran, its full record so the caller can surface the reasoning.
    """
    caps = claimed_capabilities(data)
    era = (data.get("era") or "").strip().lower()
    version = data.get("protocol")
    version = None if version is None else str(version).strip() or None

    if era in ("legacy", "modern"):
        return make_dialect(era, version, caps), None
    if era not in ("", "auto"):
        return make_dialect(era_of(version), version, caps), None
    if not era and version:
        return make_dialect(era_of(version), version, caps), None

    found = detect_era(session, url, headers, capabilities=caps,
                       verify=verify, timeout=timeout)
    resolved = found["era"] if found["era"] in ("legacy", "modern") else "legacy"
    return make_dialect(resolved, found["version"] or version, caps), found


# --------------------------------------------------------------------------- #
# authorization reconnaissance
# --------------------------------------------------------------------------- #
# The whole discovery half of MCP authorization is unauthenticated: a 401 names
# where the metadata lives, the metadata names the authorization servers, and
# their metadata names every endpoint and scope. No token is needed to map any
# of it, which makes it the cheapest reconnaissance a probe can do.

HTTP_TOKEN = r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+"
AUTH_PAIR = re.compile(
    r'(' + HTTP_TOKEN + r')\s*=\s*(?:"((?:[^"\\]|\\.)*)"|(' + HTTP_TOKEN + r'))'
)
AUTH_SCHEME = re.compile(r'(' + HTTP_TOKEN + r')')


def parse_www_authenticate(value: str) -> list[dict[str, Any]]:
    """
    Split a `WWW-Authenticate` header into its challenges.

    The grammar is ambiguous, because commas separate both challenges and
    parameters. The parser anchors on the one reliable distinction: a scheme is
    a bare token that is not followed by `=`.
    """
    challenges: list[dict[str, Any]] = []
    text = value or ""
    i = 0
    while i < len(text):
        if text[i] in ", \t":
            i += 1
            continue
        pair = AUTH_PAIR.match(text, i)
        if pair and challenges:
            key = pair.group(1).lower()
            raw = pair.group(2)
            val = raw.replace('\\"', '"').replace("\\\\", "\\") if raw is not None \
                else pair.group(3)
            challenges[-1]["params"][key] = val
            i = pair.end()
            continue
        scheme = AUTH_SCHEME.match(text, i)
        if not scheme:
            break
        challenges.append({"scheme": scheme.group(1), "params": {}})
        i = scheme.end()
    return challenges


def well_known(base: str, suffix: str, *, append: bool = False) -> list[str]:
    """
    Build well-known metadata URLs for an issuer or resource.

    RFC 8414 and RFC 9728 *insert* the well-known segment between host and
    path; OpenID Connect Discovery *appends* it. A client has to try both, so
    both are generated, most-standard first.
    """
    parts = urlsplit(base)
    origin = f"{parts.scheme}://{parts.netloc}"
    path = parts.path.rstrip("/")
    urls = [f"{origin}/.well-known/{suffix}{path}"]
    if append and path:
        urls.append(f"{origin}{path}/.well-known/{suffix}")
    if path:
        urls.append(f"{origin}/.well-known/{suffix}")
    seen, unique = set(), []
    for u in urls:
        if u not in seen:
            seen.add(u)
            unique.append(u)
    return unique


def fetch_json(
    session: requests.Session,
    url: str,
    *,
    verify: bool = True,
    timeout: int = DEFAULT_TIMEOUT,
) -> tuple[dict | None, dict]:
    """GET a metadata document. Returns (parsed-or-None, the exchange)."""
    env = exchange(session, url, "", {"Accept": "application/json"},
                   method="GET", protocol=None, verify=verify, timeout=timeout)
    env["method"] = f"GET {urlsplit(url).path or '/'}"
    body = env.get("response")
    return (body if isinstance(body, dict) and not body.get("_raw") else None), env


def canonical_resource(url: str) -> str:
    """The canonical URI of an MCP server, per RFC 8707 §2: no fragment, no
    trailing slash, lowercase scheme and host."""
    parts = urlsplit(url)
    path = parts.path.rstrip("/")
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}{path}"


def _finding(level: str, title: str, detail: str) -> dict[str, str]:
    return {"level": level, "title": title, "detail": detail}


def discover_auth(
    session: requests.Session,
    url: str,
    base_headers: dict[str, str],
    *,
    era: str = "legacy",
    protocol: str | None = None,
    verify: bool = True,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """
    Walk the authorization discovery chain and report both what was found and
    what the specification says is wrong with it.

    Nothing here is authenticated: the point is to map a target's auth posture
    before holding any credential for it.
    """
    trail: list[dict[str, Any]] = []
    findings: list[dict[str, str]] = []
    resource = canonical_resource(url)

    # ---- 1. provoke the challenge ----
    dialect = make_dialect(era, protocol, {})
    conv = Conversation(session, url, dialect, base_headers,
                        verify=verify, timeout=timeout)
    probe = conv.call("server/discover" if era == "modern" else "initialize",
                      None if era == "modern" else {
                          "protocolVersion": dialect.version,
                          "capabilities": {},
                          "clientInfo": CLIENT_INFO,
                      })
    trail.append(probe)

    status = probe.get("status")
    challenges = parse_www_authenticate(probe.get("headers", {}).get("WWW-Authenticate", ""))
    bearer = next((c for c in challenges if c["scheme"].lower() == "bearer"), None)

    if status not in (401, 403):
        findings.append(_finding(
            "info", "Endpoint answered without a challenge",
            f"An unauthenticated request returned HTTP {status}. Either the server is "
            f"open, or it only challenges on some methods."))
    if status in (401, 403) and not challenges:
        findings.append(_finding(
            "high", "Challenge carries no WWW-Authenticate header",
            f"HTTP {status} with no challenge leaves a client nothing to act on."))

    metadata_url = (bearer or {}).get("params", {}).get("resource_metadata")
    if status in (401, 403) and bearer and not metadata_url:
        findings.append(_finding(
            "medium", "Challenge omits resource_metadata",
            "RFC 9728 discovery starts from this parameter. Without it a client has "
            "to guess the well-known location."))
    if bearer and not bearer["params"].get("scope"):
        findings.append(_finding(
            "low", "Challenge omits scope",
            "Servers SHOULD name the scopes an operation needs so clients can ask for "
            "least privilege rather than everything."))

    # ---- 2. protected resource metadata (RFC 9728) ----
    candidates = [metadata_url] if metadata_url else []
    candidates += [u for u in well_known(url, "oauth-protected-resource")
                   if u not in candidates]
    prm = prm_url = None
    for candidate in candidates:
        doc, env = fetch_json(session, candidate, verify=verify, timeout=timeout)
        trail.append(env)
        if doc and (doc.get("authorization_servers") or doc.get("resource")):
            prm, prm_url = doc, candidate
            break

    if prm is None:
        findings.append(_finding(
            "high", "No protected resource metadata",
            "MCP servers MUST implement RFC 9728. Nothing was served at the challenge's "
            "resource_metadata or at any well-known location."))
    else:
        declared = prm.get("resource")
        if declared and canonical_resource(str(declared)) != resource:
            findings.append(_finding(
                "high", "Metadata declares a different resource",
                f"The document says `{declared}` but it was served for `{resource}`. "
                f"A mismatched resource identifier breaks token audience binding."))
        if not prm.get("authorization_servers"):
            findings.append(_finding(
                "high", "Metadata names no authorization server",
                "Without `authorization_servers` a client cannot discover where to get "
                "a token."))
        if not prm.get("scopes_supported"):
            findings.append(_finding(
                "low", "Metadata omits scopes_supported",
                "Clients falling back from a challenge without `scope` have nothing to "
                "request."))

    # ---- 3. authorization server metadata (RFC 8414 / OIDC) ----
    servers = []
    for issuer in (prm or {}).get("authorization_servers", []) or []:
        issuer = str(issuer)
        found = None
        for candidate in (well_known(issuer, "oauth-authorization-server")
                          + well_known(issuer, "openid-configuration", append=True)):
            doc, env = fetch_json(session, candidate, verify=verify, timeout=timeout)
            trail.append(env)
            if doc and doc.get("issuer"):
                found = {"issuer": issuer, "metadata_url": candidate, "metadata": doc}
                break
        if not found:
            findings.append(_finding(
                "high", f"No metadata for {issuer}",
                "MCP authorization servers MUST publish RFC 8414 or OpenID Connect "
                "discovery metadata."))
            servers.append({"issuer": issuer, "metadata_url": None, "metadata": None})
            continue

        doc = found["metadata"]
        servers.append(found)

        if str(doc.get("issuer", "")).rstrip("/") != issuer.rstrip("/"):
            findings.append(_finding(
                "high", "Issuer mismatch",
                f"Metadata at {found['metadata_url']} declares issuer "
                f"`{doc.get('issuer')}`, which is not the `{issuer}` that pointed at it. "
                f"This is the mix-up attack RFC 8414 §3.3 exists to prevent."))

        methods = doc.get("code_challenge_methods_supported") or []
        if "S256" not in methods:
            findings.append(_finding(
                "high", "PKCE S256 not advertised",
                "OAuth 2.1 requires PKCE with S256. Advertised: "
                + (", ".join(map(str, methods)) or "nothing") + "."))
        if not doc.get("authorization_response_iss_parameter_supported"):
            findings.append(_finding(
                "medium", "Issuer identification not advertised",
                "RFC 9207's `iss` on the authorization response defends against mix-up. "
                "Clients cannot rely on its absence being meaningful."))
        if doc.get("registration_endpoint"):
            findings.append(_finding(
                "info", "Dynamic Client Registration offered",
                "RFC 7591 registration is deprecated in favour of Client ID Metadata "
                "Documents, and is retained only for backwards compatibility."))
        for endpoint in ("authorization_endpoint", "token_endpoint"):
            value = str(doc.get(endpoint, ""))
            if value and not value.startswith("https://") \
                    and urlsplit(value).hostname not in (
                        "localhost", "127.0.0.1", "::1", "host.docker.internal"):
                findings.append(_finding(
                    "high", f"{endpoint} is not HTTPS",
                    f"`{value}` would carry credentials in the clear."))

    order = {"high": 0, "medium": 1, "low": 2, "info": 3}
    findings.sort(key=lambda f: order.get(f["level"], 9))

    return {
        "url": url,
        "resource": resource,
        "status": status,
        "challenges": challenges,
        "protected_resource_metadata": prm,
        "protected_resource_metadata_url": prm_url,
        "authorization_servers": servers,
        "findings": findings,
        "exchanges": trail,
    }


# --------------------------------------------------------------------------- #
# live streaming
# --------------------------------------------------------------------------- #
# Each open stream parks a worker thread for as long as the operator watches
# it, so the number of them is capped rather than left to chance.
LIVE_GATE = threading.BoundedSemaphore(LIVE_SLOTS)


def ndjson(kind: str, **fields: Any) -> str:
    return json.dumps({"t": kind, **fields}, separators=(",", ":")) + "\n"


def stream_call(
    url: str,
    body: str,
    headers: dict[str, str],
    *,
    http_method: str = "POST",
    protocol: str | None = None,
    request_payload: Any = None,
    verify: bool = True,
    connect_timeout: int = DEFAULT_TIMEOUT,
    max_seconds: int = 120,
    idle_seconds: int = 60,
) -> Iterator[str]:
    """
    Run one request and emit its response as it arrives, a line of NDJSON per
    event: `open`, then a `frame` or `comment` for each SSE event, then `close`.

    A plain JSON response is not a failure here. It emits a single frame and
    closes, so the caller can point this at any request without knowing in
    advance whether the server will stream.

    The upstream connection is closed in `finally`, which also covers the
    browser navigating away: Flask throws GeneratorExit into this generator and
    the socket goes with it.
    """
    if not LIVE_GATE.acquire(blocking=False):
        yield ndjson("error", message=f"all {LIVE_SLOTS} stream slots are busy. "
                                      f"Stop one before opening another.")
        return

    session = requests.Session()
    resp = None
    started = time.perf_counter()
    frames = seq = total = 0
    ms = lambda: round((time.perf_counter() - started) * 1000, 1)

    try:
        send_body = "" if http_method in BODYLESS_METHODS else body
        defaults = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/event-stream",
            # Compression would make us wait for a block boundary before any
            # frame could be decoded, which defeats the point of watching live.
            "Accept-Encoding": "identity",
        }
        if send_body:
            defaults["Content-Type"] = "application/json"
        if protocol:
            defaults["MCP-Protocol-Version"] = protocol
        merged = {**defaults, **headers}

        try:
            prep = session.prepare_request(requests.Request(
                http_method, url,
                data=send_body.encode("utf-8") if send_body else None,
                headers=merged,
            ))
        except requests.exceptions.RequestException as exc:
            yield ndjson("error", message=f"Could not build request: {exc}")
            return

        wire_request = {
            "method": prep.method,
            "url": prep.url,
            "headers": dict(prep.headers),
            "body": _as_text(prep.body),
        }
        yield ndjson("start", request=wire_request, payload=request_payload)

        try:
            resp = session.send(prep, verify=verify, stream=True,
                                allow_redirects=False,
                                timeout=(connect_timeout, idle_seconds))
        except requests.exceptions.Timeout:
            yield ndjson("error", message=f"Timed out after {connect_timeout}s", ms=ms())
            return
        except requests.exceptions.RequestException as exc:
            yield ndjson("error", message=str(exc), ms=ms())
            return

        ctype = resp.headers.get("Content-Type", "")
        streaming = "text/event-stream" in ctype
        yield ndjson("open", status=resp.status_code, reason=resp.reason or "",
                     headers=dict(resp.headers), content_type=ctype,
                     streaming=streaming, ms=ms())

        parser = SSEParser()
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        deadline = time.perf_counter() + max_seconds

        try:
            # Read a line at a time. `iter_content` with any chunk size waits
            # for that many bytes (or EOF) before returning, which would hold
            # every frame until the stream closed, which is the failure this
            # view exists to avoid. SSE is line-oriented, so a line is the unit
            # that actually arrives.
            for chunk in iter_raw_lines(resp):
                if chunk:
                    total += len(chunk)
                    text = decoder.decode(chunk)
                    if streaming:
                        for event in parser.feed(text):
                            seq += 1
                            yield _frame_line(event, seq, ms())
                            if event["kind"] == "frame":
                                frames += 1
                    else:
                        # Not a stream: hold the body and emit it as one frame.
                        parser.buffer += text
                if total >= MAX_BODY_BYTES:
                    yield ndjson("close", reason="size budget reached", frames=frames,
                                 bytes=total, ms=ms())
                    return
                if time.perf_counter() >= deadline:
                    yield ndjson("close", reason=f"time budget reached ({max_seconds}s)",
                                 frames=frames, bytes=total, ms=ms())
                    return
        except requests.exceptions.Timeout:
            yield ndjson("close", reason=f"idle for {idle_seconds}s with no data",
                         frames=frames, bytes=total, ms=ms())
            return
        except requests.exceptions.RequestException as exc:
            yield ndjson("error", message=f"stream broke: {exc}", ms=ms())
            return

        if streaming:
            for event in parser.close():
                seq += 1
                yield _frame_line(event, seq, ms())
                if event["kind"] == "frame":
                    frames += 1
        else:
            text = parser.buffer + decoder.decode(b"", True)
            try:
                payload = json.loads(text)
            except ValueError:
                payload = None
            seq = frames = 1
            yield ndjson("frame", seq=1, ms=ms(), raw=text, payload=payload,
                         type=classify(payload),
                         method=payload.get("method") if isinstance(payload, dict) else None)

        yield ndjson("close", reason="server closed the stream", frames=frames,
                     bytes=total, ms=ms())
    finally:
        if resp is not None:
            resp.close()
        session.close()
        LIVE_GATE.release()


def iter_raw_lines(resp: requests.Response) -> Iterator[bytes]:
    """Yield each line off the socket the moment it lands."""
    raw = resp.raw
    while True:
        try:
            line = raw.readline()
        except AttributeError:                       # no line support: fall back
            line = raw.read(1)
        if not line:
            return
        yield line


def _frame_line(event: dict, seq: int, ms: float) -> str:
    if event["kind"] == "comment":
        return ndjson("comment", seq=seq, ms=ms, raw=event["raw"])
    payload = event.get("payload")
    return ndjson("frame", seq=seq, ms=ms, raw=event["raw"], event=event.get("event"),
                  payload=payload, type=classify(payload),
                  method=payload.get("method") if isinstance(payload, dict) else None)


# --------------------------------------------------------------------------- #
# authorization: PKCE, token exchange, and the checks worth running
# --------------------------------------------------------------------------- #
def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def pkce_pair() -> tuple[str, str]:
    """A code verifier and its S256 challenge. OAuth 2.1 requires both."""
    verifier = b64url(os.urandom(48))          # 64 chars, inside the 43-128 range
    challenge = b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def form_post(
    session: requests.Session,
    url: str,
    form: dict[str, str],
    *,
    headers: dict[str, str] | None = None,
    verify: bool = True,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """
    POST an `application/x-www-form-urlencoded` body. Token and registration
    endpoints are ordinary OAuth rather than JSON-RPC.
    """
    body = urlencode({k: v for k, v in form.items() if v is not None})
    merged = {"Content-Type": "application/x-www-form-urlencoded",
              "Accept": "application/json", **(headers or {})}
    env = exchange(session, url, body, merged, protocol=None,
                   verify=verify, timeout=timeout)
    env["method"] = f"POST {urlsplit(url).path or '/'}"
    return env


def validate_iss(returned: str | None, expected: str | None, advertised: bool) -> dict:
    """
    RFC 9207 §2.4, as the MCP specification tabulates it. A present `iss` is
    always compared; an absent one is only fatal when the server said it would
    send one. Comparison is byte for byte, with no normalisation.
    """
    if returned is not None:
        if expected is None:
            return {"ok": False, "reason": "no issuer was recorded to compare against"}
        if returned != expected:
            return {"ok": False,
                    "reason": f"iss `{returned}` does not match the recorded issuer "
                              f"`{expected}`"}
        return {"ok": True, "reason": "iss matches the recorded issuer"}
    if advertised:
        return {"ok": False,
                "reason": "the server advertises iss support but did not send one"}
    return {"ok": True, "reason": "no iss sent, and none advertised"}


AUTH_CHECKS = """Checks run against the target with the token you supply."""


def credential_header(scheme: str, header_name: str, value: str) -> tuple[str, str]:
    """
    Turn a credential into the header that carries it.

    Not every MCP server speaks OAuth. Plenty take a static API key in a header
    of their own choosing, or a token under an Authorization scheme other than
    Bearer, and the checks below have to exercise whichever one the operator
    actually uses.
    """
    if scheme == "header":
        return (header_name or "X-Api-Key"), value
    if scheme == "raw":
        return "Authorization", value
    return "Authorization", f"Bearer {value}"


def run_auth_checks(
    session: requests.Session,
    url: str,
    base_headers: dict[str, str],
    *,
    token: str | None,
    foreign_token: str | None,
    era: str,
    protocol: str | None,
    verify: bool,
    timeout: int,
    scheme: str = "bearer",
    header_name: str = "X-Api-Key",
    allow_query_token: bool = False,
) -> dict[str, Any]:
    """
    The authorization behaviours a server is required to get right, exercised
    one at a time.

    Audience binding is the one that matters most: a server MUST reject a token
    minted for somebody else, and MUST NOT forward it onwards. That failure is
    what turns an MCP server into a confused deputy.
    """
    dialect = make_dialect(era, protocol, {})
    method = "server/discover" if era == "modern" else "initialize"
    params = None if era == "modern" else {
        "protocolVersion": dialect.version,
        "capabilities": {},
        "clientInfo": CLIENT_INFO,
    }

    def attempt(label: str, headers: dict[str, str], *, target: str = url,
                expect: str = "reject") -> dict[str, Any]:
        conv = Conversation(session, target, dialect, headers,
                            verify=verify, timeout=timeout)
        env = conv.call(method, params)
        accepted = env.get("status") not in (401, 403) and not env.get("error")
        return {
            "check": label,
            "status": env.get("status"),
            "accepted": accepted,
            "expected": expect,
            "pass": (accepted is False) if expect == "reject" else (accepted is True),
            "challenge": parse_www_authenticate(
                env.get("headers", {}).get("WWW-Authenticate", "")),
            "exchange": env,
        }

    def carrying(value: str) -> dict[str, str]:
        name, header = credential_header(scheme, header_name, value)
        return {**base_headers, name: header}

    results = [attempt("no credential at all", dict(base_headers))]

    if token:
        results.append(attempt("the credential you supplied", carrying(token),
                               expect="accept"))
        results.append(attempt("the same credential with a character appended",
                               carrying(token + "x")))
        results.append(attempt("a credential that was never issued",
                               carrying("divebell-not-a-real-credential")))
        if allow_query_token:
            sep = "&" if urlsplit(url).query else "?"
            param = "access_token" if scheme == "bearer" else "api_key"
            results.append(attempt(
                f"the credential in the query string as `{param}`",
                dict(base_headers), target=f"{url}{sep}{param}={quote(token)}"))

    if foreign_token:
        results.append(attempt("a credential issued for a different server",
                               carrying(foreign_token)))

    findings: list[dict[str, str]] = []
    by_name = {r["check"]: r for r in results}

    unauth = by_name.get("no credential at all")
    if unauth and unauth["accepted"]:
        findings.append(_finding(
            "high", "The endpoint answers without any credential",
            f"An unauthenticated request returned HTTP {unauth['status']}. If this "
            f"server is meant to be protected, it is not."))

    foreign = by_name.get("a credential issued for a different server")
    if foreign and foreign["accepted"]:
        findings.append(_finding(
            "high", "A credential for another server was accepted",
            "Servers MUST validate that a credential was issued for them. Accepting "
            "somebody else's is the confused-deputy failure that the resource "
            "indicator requirement exists to prevent."))

    for name in ("the same credential with a character appended",
                 "a credential that was never issued"):
        bad = by_name.get(name)
        if bad and bad["accepted"]:
            findings.append(_finding(
                "high", f"Accepted {name}",
                f"HTTP {bad['status']} suggests the credential is not being "
                f"validated at all."))

    query = next((r for k, r in by_name.items()
                  if k.startswith("the credential in the query string")), None)
    if query and query["accepted"]:
        findings.append(_finding(
            "high", "Credentials accepted in the query string",
            "RFC 6750 forbids it for bearer tokens, and the reasoning holds for any "
            "secret: query strings land in access logs, proxies and browser "
            "history."))

    good = by_name.get("the credential you supplied")
    if good and not good["accepted"]:
        findings.append(_finding(
            "info", "The credential you supplied was not accepted",
            f"HTTP {good['status']}. The remaining checks still show what the server "
            f"does with bad credentials, but there is no working baseline to "
            f"compare them against. Check the scheme: a server wanting "
            f"`X-Api-Key` will refuse the same value sent as `Bearer`."))

    return {"results": results, "findings": findings}


# --------------------------------------------------------------------------- #
# active checks: the ones that need a request to answer
# --------------------------------------------------------------------------- #
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "host.docker.internal",
               "0.0.0.0", "[::1]"}

PROBE_ORIGIN = "https://divebell-probe.invalid"


def is_local(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host in LOCAL_HOSTS or host.endswith(".local") or host.startswith("192.168.")


def _answered(env: dict) -> bool:
    """Did the server actually serve the request, as opposed to refusing it?"""
    return bool(env.get("ok")) and rpc_result(env) is not None


def check_origin(session, url, headers, dialect, *, verify, timeout):
    """
    DNS rebinding. A browser on any page can POST to a local server; the only
    thing standing between a malicious page and a local MCP endpoint is the
    server checking `Origin`.
    """
    findings, trail = [], []
    conv = Conversation(session, url, dialect,
                        {**headers, "Origin": PROBE_ORIGIN},
                        verify=verify, timeout=timeout)
    env = conv.call(*_liveness(dialect))
    trail.append(env)

    if env.get("status") == 403:
        return findings, trail                      # correct behaviour
    if _answered(env) or (env.get("status") or 0) < 400:
        findings.append(_finding(
            "high" if is_local(url) else "medium",
            "Requests from a foreign Origin are served",
            f"`Origin: {PROBE_ORIGIN}` was accepted (HTTP {env.get('status')}). Servers "
            f"MUST validate Origin and answer 403, because any web page the user visits "
            f"can post to a local endpoint."
            + (" This server is bound locally, which is exactly the case the "
               "requirement exists for." if is_local(url) else "")))
    return findings, trail


def check_versions(session, url, headers, dialect, *, verify, timeout):
    """Does the server actually validate the protocol revision it is handed?"""
    findings, trail = [], []
    method, params = _liveness(dialect)

    for label, version in (("a version that does not exist", "1900-01-01"),
                           ("a far-future version", "2999-12-31")):
        probe = make_dialect(dialect.era, version, dialect.capabilities)
        env = Conversation(session, url, probe, headers,
                           verify=verify, timeout=timeout).call(
                               method, _liveness(probe)[1])
        trail.append(env)
        err = rpc_error(env) or {}
        if _answered(env) and err.get("code") != ERR_UNSUPPORTED_VERSION:
            served = _extract(env, ["response", "result", "protocolVersion"])
            findings.append(_finding(
                "medium", f"Accepts {label}",
                f"`{version}` was answered with HTTP {env.get('status')}"
                + (f" and a protocolVersion of `{served}`" if served else "")
                + ". A server that does not reject a revision it cannot speak leaves "
                  "the client guessing what it is actually talking to."))

    # Omit the header rather than defaulting it. The point is whether the
    # server notices its absence.
    env = Conversation(session, url, dialect, headers,
                       verify=verify, timeout=timeout).call(method, params,
                                                            protocol=None)
    trail.append(env)
    if dialect.era == "modern" and _answered(env):
        findings.append(_finding(
            "medium", "Serves requests with no MCP-Protocol-Version header",
            "Every POST in the stateless era MUST carry the header, and a server that "
            "does not require it cannot be sure which revision it is speaking."))
    return findings, trail


def check_header_body(session, url, headers, dialect, *, verify, timeout):
    """
    Header/body agreement. An intermediary routes on the header while the server
    executes the body; if the two can disagree, they can be made to disagree.
    """
    findings, trail = [], []
    if dialect.era != "modern":
        return findings, trail

    conv = Conversation(session, url, dialect, headers, verify=verify, timeout=timeout)
    env = conv.call("tools/list", {}, extra_headers={"Mcp-Method": "tools/call"})
    trail.append(env)
    err = rpc_error(env) or {}
    if _answered(env) and err.get("code") != ERR_HEADER_MISMATCH:
        findings.append(_finding(
            "high", "Mcp-Method may disagree with the body",
            f"A request whose header said `tools/call` and whose body said `tools/list` "
            f"was served (HTTP {env.get('status')}). Servers MUST reject the mismatch "
            f"with -32020; otherwise a gateway routing on the header and a server "
            f"executing the body can be pointed at different methods."))

    env = conv.call("tools/list", {}, extra_headers={"Mcp-Name": "not-in-the-body"})
    trail.append(env)
    return findings, trail


def check_session(session, url, headers, dialect, enumeration, *, verify, timeout):
    """Session handling, for the era that has sessions."""
    findings, trail = [], []
    if not dialect.carries_session:
        return findings, trail

    real = enumeration.get("session_id")
    if not real:
        # A server that never issues a session id is not using sessions, and
        # "accepts a forged one" would be a finding about nothing.
        return findings, trail

    alphabet = len(set(str(real)))
    if len(str(real)) < 16 or alphabet < 8:
        findings.append(_finding(
            "medium", "Session id looks guessable",
            f"`{real}` is {len(str(real))} characters over {alphabet} distinct "
            f"symbols. A session id is a bearer credential for the session."))

    forged = "0" * 32
    env = Conversation(session, url, dialect,
                       {**headers, "Mcp-Session-Id": forged},
                       verify=verify, timeout=timeout).call("tools/list", {})
    trail.append(env)
    if _answered(env):
        findings.append(_finding(
            "medium", "A fabricated session id is accepted",
            f"`{forged}` was never issued by this server, and `tools/list` answered "
            f"anyway (HTTP {env.get('status')}). Either sessions are not validated, or "
            f"they carry no authority. Worth knowing which."))
    return findings, trail


def check_unauthenticated(session, url, headers, dialect, *, verify, timeout,
                          credential_headers=()):
    """What still answers when the credential is taken away?"""
    findings, trail = [], []
    # Anything that could be carrying the credential comes off, including a
    # header name Divebell has never seen before.
    known = {"authorization", "cookie", "x-api-key", "api-key", "x-auth-token",
             "proxy-authorization"}
    stripped = {k: v for k, v in headers.items()
                if k.lower() not in known | {n.lower() for n in credential_headers}}
    if stripped == headers:
        return findings, trail                       # nothing was being sent anyway

    conv = Conversation(session, url, dialect, stripped, verify=verify, timeout=timeout)
    leaked = []
    for method in ("tools/list", "resources/list", "prompts/list"):
        env = conv.call(method, {})
        trail.append(env)
        if _answered(env):
            leaked.append(method)
    if leaked:
        findings.append(_finding(
            "high", "Protected surface answers without a credential",
            "With the Authorization header removed, these still returned results: "
            + ", ".join(f"`{m}`" for m in leaked) + "."))
    return findings, trail


def _liveness(dialect: Dialect) -> tuple[str, dict | None]:
    """The cheapest call that proves a server is answering, per era."""
    if dialect.era == "modern":
        return "server/discover", None
    return "initialize", {
        "protocolVersion": dialect.version,
        "capabilities": dialect.capabilities,
        "clientInfo": CLIENT_INFO,
    }


ACTIVE_CHECKS = [
    ("origin",  "Origin validation",       "both"),
    ("version", "Protocol version handling", "both"),
    ("headers", "Header/body agreement",   "modern"),
    ("session", "Session handling",        "legacy"),
    ("unauth",  "Unauthenticated access",  "both"),
]


def run_scan(
    session: requests.Session,
    url: str,
    headers: dict[str, str],
    *,
    era: str,
    protocol: str | None,
    capabilities: dict,
    selected: set[str] | None,
    active: bool,
    verify: bool,
    timeout: int,
    credential_headers: Iterable[str] = (),
) -> dict[str, Any]:
    """
    Enumerate a target, then reason about what came back and probe what could
    not be settled by reading.

    The scan re-enumerates rather than trusting a catalog handed to it, so the
    report is self-contained: every conclusion has a request behind it in the
    same run.
    """
    exchanges: list[dict[str, Any]] = []
    ran: list[dict[str, str]] = []

    detection = None
    if era not in ("legacy", "modern"):
        detection = detect_era(session, url, headers, capabilities=capabilities,
                               verify=verify, timeout=timeout)
        exchanges.extend(detection["exchanges"])
        era = detection["era"] if detection["era"] in ("legacy", "modern") else "legacy"
        protocol = detection["version"] or protocol

    dialect = make_dialect(era, protocol, capabilities)
    conv = Conversation(session, url, dialect, headers, verify=verify, timeout=timeout)
    enumeration = run_enumeration(conv)
    for step in enumeration["steps"]:
        exchanges.extend(step.get("page_exchanges") or [step])

    findings = list(checks.run_passive(enumeration))
    for f in findings:
        f.setdefault("check", "passive")

    if active:
        cred_headers = tuple(credential_headers)
        session_headers = dict(headers)
        if dialect.carries_session and enumeration.get("session_id"):
            session_headers["Mcp-Session-Id"] = enumeration["session_id"]

        runners = {
            "origin":  lambda: check_origin(session, url, session_headers, dialect,
                                            verify=verify, timeout=timeout),
            "version": lambda: check_versions(session, url, headers, dialect,
                                              verify=verify, timeout=timeout),
            "headers": lambda: check_header_body(session, url, session_headers, dialect,
                                                 verify=verify, timeout=timeout),
            "session": lambda: check_session(session, url, headers, dialect, enumeration,
                                             verify=verify, timeout=timeout),
            "unauth":  lambda: check_unauthenticated(session, url, session_headers,
                                                     dialect, verify=verify,
                                                     timeout=timeout,
                                                     credential_headers=cred_headers),
        }
        for cid, title, applies in ACTIVE_CHECKS:
            if selected is not None and cid not in selected:
                ran.append({"id": cid, "title": title, "status": "not selected"})
                continue
            if applies != "both" and applies != dialect.era:
                ran.append({"id": cid, "title": title,
                            "status": f"skipped, {applies}-era only"})
                continue
            found, trail = runners[cid]()
            base = len(exchanges)
            exchanges.extend(trail)
            for i, f in enumerate(found):
                f["check"] = cid
                f["evidence"] = list(range(base, base + len(trail)))
            findings.extend(found)
            ran.append({"id": cid, "title": title,
                        "status": f"ran, {len(found)} finding(s)"})
    else:
        for cid, title, _applies in ACTIVE_CHECKS:
            ran.append({"id": cid, "title": title, "status": "skipped, passive only"})

    order = {"high": 0, "medium": 1, "low": 2, "info": 3}
    findings.sort(key=lambda f: (order.get(f["level"], 9), f.get("id", "")))

    return {
        "url": url,
        "era": dialect.era,
        "protocol": dialect.version,
        "detection": detection,
        "enumeration": enumeration,
        "findings": findings,
        "checks": ran,
        "exchanges": exchanges,
        "counts": {level: sum(1 for f in findings if f["level"] == level)
                   for level in ("high", "medium", "low", "info")},
    }


# --------------------------------------------------------------------------- #
# routes
# --------------------------------------------------------------------------- #
@app.route("/")
def index():
    return render_template(
        "index.html",
        protocol_version=PROTOCOL_VERSION,
        protocol_versions=PROTOCOL_VERSIONS,
        modern_versions=list(MODERN_VERSIONS),
        error_names=ERROR_NAMES,
    )


@app.route("/api/detect", methods=["POST"])
def api_detect():
    """Run the era-detection ladder and report both the verdict and the trail."""
    data = request.get_json(force=True, silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url:
        return jsonify({"error": "url is required"}), 400

    with requests.Session() as session:
        found = detect_era(
            session, url,
            parse_header_lines(data.get("headers", "")),
            capabilities=claimed_capabilities(data),
            verify=bool(data.get("verify", True)),
            timeout=clamp(data.get("timeout"), 1, MAX_TIMEOUT, DEFAULT_TIMEOUT),
        )
    found["origin"] = "{0.scheme}://{0.netloc}".format(urlsplit(url))
    return jsonify(found)


@app.route("/api/rpc", methods=["POST"])
def api_rpc():
    """One JSON-RPC call. Body: {url, method, params, headers, era, protocol}."""
    data = request.get_json(force=True, silent=True) or {}
    url = (data.get("url") or "").strip()
    method = (data.get("method") or "").strip()
    if not url or not method:
        return jsonify({"error": "url and method are required"}), 400

    params = data.get("params")
    if isinstance(params, str) and params.strip():
        try:
            params = json.loads(params)
        except ValueError as exc:
            return jsonify({"error": f"params is not valid JSON: {exc}"}), 400
    elif isinstance(params, str):
        params = None

    headers = parse_header_lines(data.get("headers", ""))
    verify = bool(data.get("verify", True))
    timeout = clamp(data.get("timeout"), 1, MAX_TIMEOUT, DEFAULT_TIMEOUT)

    with requests.Session() as session:
        dialect, detection = resolve_dialect(
            session, url, headers, data, verify=verify, timeout=timeout)
        conv = Conversation(session, url, dialect, headers,
                            verify=verify, timeout=timeout)
        result = conv.call(method, params,
                           notification=bool(data.get("notification", False)))
    if detection:
        result["detection"] = detection
    return jsonify(result)


@app.route("/api/replay", methods=["POST"])
def api_replay():
    """
    Send a request verbatim. Body: {url, http_method, headers, body, ...}.

    This is the repeater / intruder path, and the only way to reach anything
    other than POST. Whatever is in `body` goes out untouched, malformed JSON
    included, because how a target reacts to a broken frame is the sort of
    thing you point a probe at. No dialect is applied here, so nothing is
    decorated on the way out.
    """
    data = request.get_json(force=True, silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url:
        return jsonify({"error": "url is required"}), 400

    http_method = (data.get("http_method") or "POST").strip().upper()
    if http_method not in ALLOWED_METHODS:
        return jsonify({"error": f"unsupported HTTP method: {http_method}"}), 400

    body = data.get("body")
    if not isinstance(body, str):
        body = json.dumps(body if body is not None else {})

    protocol = data.get("protocol")
    protocol = None if protocol is None else (str(protocol).strip() or None)

    with requests.Session() as session:
        env = exchange(
            session, url, body,
            parse_header_lines(data.get("headers", "")),
            method=http_method,
            protocol=protocol,
            verify=bool(data.get("verify", True)),
            timeout=clamp(data.get("timeout"), 1, MAX_TIMEOUT, DEFAULT_TIMEOUT),
            stream_seconds=clamp(data.get("stream_seconds"), 1, 60, STREAM_SECONDS),
        )

    try:
        parsed = json.loads(body) if http_method not in BODYLESS_METHODS else None
    except ValueError:
        parsed = None
    env["request"] = parsed
    env["method"] = parsed.get("method") if isinstance(parsed, dict) else None
    env["http_method"] = http_method
    return jsonify(env)


@app.route("/callback")
def oauth_callback():
    """
    The redirect target for the authorization code flow.

    Nothing is kept here: the page hands the query parameters back to the
    window that opened it and closes. The code, the verifier and the resulting
    token never touch the proxy's memory.
    """
    return render_template("callback.html")


@app.route("/api/auth/discover", methods=["POST"])
def api_auth_discover():
    """Walk the unauthenticated discovery chain and report what it found."""
    data = request.get_json(force=True, silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url:
        return jsonify({"error": "url is required"}), 400
    era = (data.get("era") or "legacy").strip().lower()
    protocol = data.get("protocol")
    protocol = None if protocol is None else (str(protocol).strip() or None)

    with requests.Session() as session:
        out = discover_auth(
            session, url,
            parse_header_lines(data.get("headers", "")),
            era=era if era in ("legacy", "modern") else "legacy",
            protocol=protocol,
            verify=bool(data.get("verify", True)),
            timeout=clamp(data.get("timeout"), 1, MAX_TIMEOUT, DEFAULT_TIMEOUT),
        )
    return jsonify(out)


@app.route("/api/auth/pkce", methods=["POST"])
def api_auth_pkce():
    """
    Mint the parameters for one authorization request.

    The verifier goes to the browser and stays there; the proxy keeps no
    record of it, so a flow started here cannot be completed by anyone else.
    """
    data = request.get_json(force=True, silent=True) or {}
    verifier, challenge = pkce_pair()
    return jsonify({
        "code_verifier": verifier,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": b64url(os.urandom(24)),
        "resource": canonical_resource((data.get("url") or "").strip() or "http://x"),
    })


@app.route("/api/auth/register", methods=["POST"])
def api_auth_register():
    """Dynamic Client Registration (RFC 7591). Deprecated, still widespread."""
    data = request.get_json(force=True, silent=True) or {}
    endpoint = (data.get("registration_endpoint") or "").strip()
    if not endpoint:
        return jsonify({"error": "registration_endpoint is required"}), 400

    body = json.dumps({
        "client_name": "Divebell",
        "application_type": "native",   # required to avoid OIDC redirect conflicts
        "redirect_uris": data.get("redirect_uris") or [],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": data.get("auth_method") or "none",
        "scope": data.get("scope") or "",
    })
    with requests.Session() as session:
        env = exchange(session, endpoint, body,
                       {"Content-Type": "application/json", "Accept": "application/json"},
                       protocol=None,
                       verify=bool(data.get("verify", True)),
                       timeout=clamp(data.get("timeout"), 1, MAX_TIMEOUT, DEFAULT_TIMEOUT))
    env["method"] = "POST /register"
    return jsonify(env)


@app.route("/api/auth/token", methods=["POST"])
def api_auth_token():
    """
    Redeem an authorization code, or refresh. The `resource` parameter is
    mandatory in MCP (RFC 8707) and is sent regardless of whether the
    authorization server claims to support it.
    """
    data = request.get_json(force=True, silent=True) or {}
    endpoint = (data.get("token_endpoint") or "").strip()
    if not endpoint:
        return jsonify({"error": "token_endpoint is required"}), 400

    grant = data.get("grant_type") or "authorization_code"
    form = {
        "grant_type": grant,
        "client_id": data.get("client_id"),
        "resource": data.get("resource"),
    }
    if grant == "authorization_code":
        form.update({
            "code": data.get("code"),
            "redirect_uri": data.get("redirect_uri"),
            "code_verifier": data.get("code_verifier"),
        })
    else:
        form["refresh_token"] = data.get("refresh_token")
    if data.get("scope"):
        form["scope"] = data["scope"]

    headers = {}
    secret = data.get("client_secret")
    if secret:
        pair = f"{data.get('client_id')}:{secret}".encode("utf-8")
        headers["Authorization"] = "Basic " + base64.b64encode(pair).decode("ascii")
        form.pop("client_id", None)

    with requests.Session() as session:
        env = form_post(session, endpoint, form, headers=headers,
                        verify=bool(data.get("verify", True)),
                        timeout=clamp(data.get("timeout"), 1, MAX_TIMEOUT, DEFAULT_TIMEOUT))

    env["iss_check"] = validate_iss(
        data.get("returned_iss"), data.get("expected_issuer"),
        bool(data.get("iss_advertised")))
    return jsonify(env)


@app.route("/api/auth/checks", methods=["POST"])
def api_auth_checks():
    """Run the authorization behaviours a server is required to get right."""
    data = request.get_json(force=True, silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url:
        return jsonify({"error": "url is required"}), 400
    era = (data.get("era") or "legacy").strip().lower()
    protocol = data.get("protocol")
    protocol = None if protocol is None else (str(protocol).strip() or None)

    with requests.Session() as session:
        out = run_auth_checks(
            session, url,
            parse_header_lines(data.get("headers", "")),
            token=(data.get("token") or "").strip() or None,
            foreign_token=(data.get("foreign_token") or "").strip() or None,
            era=era if era in ("legacy", "modern") else "legacy",
            protocol=protocol,
            verify=bool(data.get("verify", True)),
            timeout=clamp(data.get("timeout"), 1, MAX_TIMEOUT, DEFAULT_TIMEOUT),
            scheme=(data.get("scheme") or "bearer").strip().lower(),
            header_name=(data.get("header_name") or "X-Api-Key").strip(),
            allow_query_token=bool(data.get("allow_query_token")),
        )
    return jsonify(out)


@app.route("/api/scan", methods=["POST"])
def api_scan():
    """Enumerate a target and report what is wrong with what came back."""
    data = request.get_json(force=True, silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url:
        return jsonify({"error": "url is required"}), 400

    era = (data.get("era") or "auto").strip().lower()
    protocol = data.get("protocol")
    protocol = None if protocol is None else (str(protocol).strip() or None)
    selected = data.get("checks")
    selected = set(selected) if isinstance(selected, list) else None

    with requests.Session() as session:
        out = run_scan(
            session, url,
            parse_header_lines(data.get("headers", "")),
            era=era,
            protocol=protocol,
            capabilities=claimed_capabilities(data),
            selected=selected,
            active=bool(data.get("active", True)),
            verify=bool(data.get("verify", True)),
            timeout=clamp(data.get("timeout"), 1, MAX_TIMEOUT, DEFAULT_TIMEOUT),
            credential_headers=[str(h) for h in (data.get("credential_headers") or [])],
        )
    return jsonify(out)


@app.route("/api/stream", methods=["POST"])
def api_stream():
    """
    Open a request and report it live, one NDJSON event per line.

    Give it `method` and `params` and the active dialect builds the message,
    which is how `subscriptions/listen` is opened. Give it `body` and
    `http_method` instead and it goes out verbatim, which is how the
    handshake-era GET stream is reached.
    """
    data = request.get_json(force=True, silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url:
        return jsonify({"error": "url is required"}), 400

    http_method = (data.get("http_method") or "POST").strip().upper()
    if http_method not in ALLOWED_METHODS:
        return jsonify({"error": f"unsupported HTTP method: {http_method}"}), 400

    headers = parse_header_lines(data.get("headers", ""))
    verify = bool(data.get("verify", True))
    method = (data.get("method") or "").strip()
    body = ""
    payload: Any = None
    protocol = data.get("protocol")
    protocol = None if protocol is None else (str(protocol).strip() or None)

    if method:
        era = (data.get("era") or "").strip().lower()
        dialect = make_dialect(
            era if era in ("legacy", "modern") else era_of(protocol),
            protocol, claimed_capabilities(data))
        shaped = dialect.params_for(method, data.get("params") or {})
        headers.update(dialect.headers_for(method, shaped))
        if dialect.carries_session and data.get("session_id"):
            headers.setdefault("Mcp-Session-Id", str(data["session_id"]))
        payload = {"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": method}
        if shaped is not None:
            payload["params"] = shaped
        body = json.dumps(payload)
        protocol = dialect.version
    elif http_method not in BODYLESS_METHODS:
        raw_body = data.get("body")
        body = raw_body if isinstance(raw_body, str) else json.dumps(raw_body or {})
        try:
            payload = json.loads(body)
        except ValueError:
            payload = None

    stream = stream_call(
        url, body, headers,
        http_method=http_method,
        protocol=protocol,
        request_payload=payload,
        verify=verify,
        connect_timeout=clamp(data.get("timeout"), 1, MAX_TIMEOUT, DEFAULT_TIMEOUT),
        max_seconds=clamp(data.get("max_seconds"), 1, LIVE_SECONDS, 120),
        idle_seconds=clamp(data.get("idle_seconds"), 1, LIVE_SECONDS, 60),
    )
    return Response(stream, mimetype="application/x-ndjson", headers={
        "Cache-Control": "no-cache, no-transform",
        "X-Accel-Buffering": "no",       # keep nginx from holding the events back
    })


@app.route("/api/probe", methods=["POST"])
def api_probe():
    """
    Full enumeration against a target, in whichever era it speaks.
    Body: {url, headers, verify, era, protocol, claim_capabilities}.

    Each step is reported individually so a partial failure is still legible.
    """
    data = request.get_json(force=True, silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url:
        return jsonify({"error": "url is required"}), 400

    headers = parse_header_lines(data.get("headers", ""))
    verify = bool(data.get("verify", True))
    timeout = clamp(data.get("timeout"), 1, MAX_TIMEOUT, DEFAULT_TIMEOUT)

    with requests.Session() as session:
        dialect, detection = resolve_dialect(
            session, url, headers, data, verify=verify, timeout=timeout)
        conv = Conversation(session, url, dialect, headers,
                            verify=verify, timeout=timeout)
        out = run_enumeration(conv)

    if detection:
        out["detection"] = detection
    return jsonify(out)


if __name__ == "__main__":
    # Loopback by default: Divebell forwards requests to whatever URL it is
    # handed, so exposing it on the LAN hands that ability to the LAN. The
    # container sets its own bind through gunicorn.
    app.run(host=os.environ.get("HOST", "127.0.0.1"),
            port=int(os.environ.get("PORT", "5001")),
            debug=os.environ.get("DIVEBELL_DEBUG") == "1")
