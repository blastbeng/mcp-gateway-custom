#!/usr/bin/env python3
"""
MCP session-healing reverse proxy for the docker-mcp gateway.

Problem: the docker-mcp gateway (docker/mcp-gateway:2.0.1, streamable HTTP on
:8811) keeps MCP sessions in memory and evicts them (idle TTL) and drops them
on restart. A streamable-HTTP client (AiderDesk) caches its Mcp-Session-Id at
initialize time and keeps POSTing it after eviction -> permanent
"session not found" (HTTP 404) until the client itself re-initializes, which
it never does.

Fix: this proxy listens on :8812 and presents a STABLE, forever-valid session
to the client. It owns ONE upstream session against the gateway, lazily
(initialize + notifications/initialized), and transparently re-initializes
whenever the upstream answers 404 "session not found". Client-facing requests
that drive the session lifecycle are answered locally:

  initialize                -> canned result (cached from the real upstream
                               initialize: serverInfo + capabilities) +
                               stable Mcp-Session-Id: proxy-stable
  notifications/initialized -> 202 (consumed)
  notifications/*           -> forwarded best-effort, always 202
  HTTP DELETE (session end) -> consumed locally (204), upstream NOT touched
  everything else           -> forwarded over the proxy's upstream session,
                               auto re-init + single retry on 404

Idle release (MCP_PROXY_IDLE_TTL): the gateway caches one long-lived child
container per (server, session) for every `longLived: true` catalog entry and
keeps it until the session closes. When this proxy closes the upstream session
after N seconds without client traffic, the gateway stops those children
(clientpool.ReleaseClientsForSession -> ClientSession.Close -> docker run's
stdin closes -> --rm container exits). The next tool call re-initializes the
session and starts only the container it needs, so Chromium/Chrome and the
other long-lived MCP servers no longer sit in RAM while nobody is using them.

Stdlib only (no deps). Run: python3 proxy.py  (env overrides below)
"""
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM = os.environ.get("MCP_PROXY_UPSTREAM", "http://127.0.0.1:8811/mcp")
LISTEN_HOST = os.environ.get("MCP_PROXY_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("MCP_PROXY_PORT", "8812"))

# Upstream wait for forwarded POSTs (tool calls).  Long-running dark-web
# searches over Tor (12-engine fan-out, onion latency) routinely exceed a
# 120s window, so this must stay comfortably above the slowest legitimate
# tool call.  Override with MCP_PROXY_UPSTREAM_TIMEOUT.
UPSTREAM_TIMEOUT = int(os.environ.get("MCP_PROXY_UPSTREAM_TIMEOUT", "600"))

# Idle release: seconds of client silence after which the upstream session is
# closed, which makes the gateway stop the long-lived child containers it keeps
# for this session. 0 disables it (upstream session then lives until restart).
# The first tool call after a release pays a cold start (0.3-1s for the
# python/node servers, a few seconds for the browser ones) and the browser
# state (open page, cookies) is gone — keep the TTL above the longest pause
# inside a single agent task.
IDLE_TTL = int(os.environ.get("MCP_PROXY_IDLE_TTL", "0"))
IDLE_SWEEP = max(1.0, float(os.environ.get("MCP_PROXY_IDLE_SWEEP", "30")))

TOKEN = ""
_envpath = os.environ.get("MCP_PROXY_ENV", "/opt/docker/compose/mcp/.env")
try:
    with open(_envpath, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line.startswith("MCP_GATEWAY_AUTH_TOKEN="):
                TOKEN = line.split("=", 1)[1].strip()
                break
except OSError:
    pass

STABLE_SID = "proxy-stable"
CLIENT_HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}

# A gateway session also dies when one of its long-lived child containers dies:
# the gateway does not respawn a child inside a live session, so every later
# call answers with the Go SDK's `client is closing: EOF` / `connection closed`
# and a client that caches the session id is stuck forever. These are the words
# of that condition; deleting and re-initializing the session is the cure.
DEAD_SESSION_RE = re.compile(
    r"(client is closing|server is closing|connection closed|"
    r"session is closed|broken pipe|unexpected EOF|\bEOF\b)", re.I)
# Tools safe to run twice after a heal (the first attempt never reached a
# child's answer). Everything else gets "call again" instead of a duplicate.
HEAL_RETRY_TOOLS = {
    name.strip() for name in os.environ.get(
        "MCP_PROXY_HEAL_RETRY_TOOLS",
        "web_search,web_search_status,web_url_read,search_and_read,searxng_web_search,"
        "find_tool,tools_search,chroma_query_documents,chroma_list_collections,"
        "chroma_get_documents,read_image,browser_snapshot,browser_navigate,"
        "browser_find,navigate_page,take_screenshot,list_console_messages,"
        "list_network_requests,lighthouse_audit",
    ).split(",") if name.strip()
}
HEAL_MIN_GAP = float(os.environ.get("MCP_PROXY_HEAL_MIN_GAP", "30"))

_lock = threading.Lock()
_up_sid = None          # upstream Mcp-Session-Id
_init_result = None     # cached initialize result object (capabilities/serverInfo)
_inflight = 0           # forwarded POSTs currently waiting on the gateway
_last_activity = time.monotonic()   # last client traffic (monotonic clock)


def _upstream(headers, body=None, method="POST", timeout=UPSTREAM_TIMEOUT):
    req = urllib.request.Request(UPSTREAM, data=body, method=method)
    for k, v in headers.items():
        req.add_header(k, v)
    if TOKEN:
        req.add_header("Authorization", "Bearer " + TOKEN)
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
        return resp.status, dict(resp.headers), resp.read(), None
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read(), None
    except Exception as e:  # connection refused, timeout...
        return 502, {}, json.dumps({"jsonrpc": "2.0", "id": None,
                                    "error": {"code": -32603, "message": f"proxy upstream error: {e}"}}).encode(), e


def _init_upstream():
    """(Re-)initialize the upstream session. Returns (session_id, init_result)."""
    global _up_sid, _init_result
    body = json.dumps({"jsonrpc": "2.0", "id": 0, "method": "initialize",
                       "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                                  "clientInfo": {"name": "session-proxy", "version": "1.0"}}}).encode()
    status, hdrs, data, _ = _upstream(CLIENT_HEADERS, body)
    sid = None
    for k, v in hdrs.items():
        if k.lower() == "mcp-session-id":
            sid = v
            break
    result = None
    try:
        text = data.decode("utf-8", "replace").strip()
        # The gateway answers POSTs with SSE framing: "event: message\ndata: {...}".
        if text.startswith("event:") or "\ndata:" in text:
            for ln in text.splitlines():
                if ln.startswith("data:"):
                    text = ln[len("data:"):].strip()
                    break
        payload = json.loads(text)
        if isinstance(payload, dict) and "result" in payload:
            result = payload["result"]
    except Exception:
        pass
    if sid and status == 200:
        _up_sid = sid
        if result is not None:
            _init_result = result
        # complete the lifecycle so the session is usable
        nbody = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode()
        _upstream({**CLIENT_HEADERS, "Mcp-Session-Id": sid}, nbody)
        return sid, result
    return None, result


def _ensure_session(force=False):
    global _up_sid
    with _lock:
        if force and _up_sid is not None:
            # Release the session we are about to abandon instead of leaking
            # it: a live upstream session keeps the gateway's long-lived child
            # containers (chroma, telegram-notify, ...) alive, so healing
            # without this DELETE duplicates every one of them.
            _upstream({**CLIENT_HEADERS, "Mcp-Session-Id": _up_sid}, None,
                      method="DELETE", timeout=30)
        if force:
            _up_sid = None
        if _up_sid is None:
            sid, _ = _init_upstream()
            if sid is None:
                return None
        return _up_sid


_heal_lock = threading.Lock()
_last_heal = 0.0


def _payload(data):
    """The JSON-RPC object inside a gateway reply (SSE-framed or plain)."""
    try:
        text = data.decode("utf-8", "replace").strip()
    except Exception:
        return None
    if text.startswith("event:") or "\ndata:" in text:
        for line in text.splitlines():
            if line.startswith("data:"):
                text = line[len("data:"):].strip()
                break
    try:
        return json.loads(text)
    except Exception:
        return None


def _child_died(data):
    """The session-death message carried by the reply, or None.

    Only a JSON-RPC *error* counts: a tool that legitimately returns the words
    "connection closed" in its output must not trigger a heal.
    """
    obj = _payload(data)
    if not isinstance(obj, dict) or "error" not in obj:
        return None
    err = obj["error"]
    message = str(err.get("message") if isinstance(err, dict) else err)
    return message if DEAD_SESSION_RE.search(message) else None


def _heal_allowed():
    """Rate limit: one heal per window, whatever the trigger."""
    global _last_heal
    with _heal_lock:
        now = time.monotonic()
        if now - _last_heal < HEAL_MIN_GAP:
            return False
        _last_heal = now
        return True


def _touch():
    """Record client traffic. Callers must NOT hold _lock."""
    global _last_activity
    with _lock:
        _last_activity = time.monotonic()


def _begin_request():
    """Mark a forwarded request in flight so idle release never interrupts it."""
    global _inflight, _last_activity
    with _lock:
        _inflight += 1
        _last_activity = time.monotonic()


def _end_request():
    global _inflight, _last_activity
    with _lock:
        _inflight -= 1
        _last_activity = time.monotonic()


def _delete_upstream(sid, reason):
    """Close one upstream session; the gateway then stops its child containers."""
    status, _hdrs, _data, err = _upstream({**CLIENT_HEADERS, "Mcp-Session-Id": sid},
                                          None, method="DELETE", timeout=30)
    sys.stderr.write("[mcp-session-proxy] released upstream session %s (%s): HTTP %s%s\n"
                     % (sid, reason, status, " err=%s" % err if err else ""))


def _take_idle_session():
    """Atomically return (sid, idle_seconds) when the session is releasable.

    Clearing _up_sid under the same lock means a request that arrives right
    after this point initializes a NEW session, so the DELETE below can only
    ever hit the abandoned one.
    """
    global _up_sid
    if IDLE_TTL <= 0:
        return None
    with _lock:
        if _up_sid is None or _inflight > 0:
            return None
        idle = time.monotonic() - _last_activity
        if idle < IDLE_TTL:
            return None
        sid, _up_sid = _up_sid, None
        return sid, idle


def _idle_sweeper():
    """Release the upstream session after IDLE_TTL seconds without client traffic."""
    while True:
        time.sleep(IDLE_SWEEP)
        try:
            taken = _take_idle_session()
            if taken is None:
                continue
            sid, idle = taken
            _delete_upstream(sid, "idle %ds" % int(idle))
        except Exception as e:  # never let the sweeper die
            sys.stderr.write("[mcp-session-proxy] idle sweeper error: %s\n" % e)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # quiet, one-line on stderr
        sys.stderr.write("[mcp-session-proxy] %s\n" % (fmt % args))

    def _send(self, status, headers, body):
        self.send_response(status)
        seen_ct = False
        for k, v in headers.items():
            lk = k.lower()
            if lk in ("transfer-encoding", "connection", "content-length"):
                continue
            if lk == "content-type":
                seen_ct = True
            if lk == "mcp-session-id":
                v = STABLE_SID  # always hand the client a stable id
            self.send_header(k, v)
        self.send_header("Mcp-Session-Id", STABLE_SID)
        if not seen_ct and body:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body or b"")))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _forward_with_heal(self, body, msg=None):
        """POST body upstream over our session; heal + retry once.

        Two heal triggers: a 404 "session not found" (the gateway evicted the
        session) and a *dead child* (a long-lived server crashed; the gateway
        keeps believing in it and fails every later call with EOF). The second
        one is retried only for read-only tools; for the others the session is
        healed anyway, so the next call works, but the answer says to retry.
        """
        msg = msg or {}
        method = msg.get("method") or ""
        tool = ((msg.get("params") or {}).get("name") or "") if method == "tools/call" else ""
        for attempt in (1, 2):
            sid = _ensure_session(force=(attempt == 2))
            if sid is None:
                return 502, {"Content-Type": "application/json"}, json.dumps(
                    {"jsonrpc": "2.0", "id": msg.get("id"),
                     "error": {"code": -32603, "message": "proxy could not (re-)initialize upstream session"}}).encode()
            status, hdrs, data, _ = _upstream({**CLIENT_HEADERS, "Mcp-Session-Id": sid}, body)
            if status == 404 and b"session not found" in data.lower():
                continue  # healed; retry
            dead = _child_died(data) if attempt == 1 else None
            if dead and _heal_allowed():
                sys.stderr.write("[session-proxy] child died on %r: healing (%s)\n"
                                 % (tool or method, dead))
                sys.stderr.flush()
                if not tool or tool in HEAL_RETRY_TOOLS:
                    continue  # attempt 2 re-initializes the session
                # Not idempotent: heal now (so the next call works), answer now.
                if _ensure_session(force=True):
                    return 200, {"Content-Type": "application/json"}, json.dumps(
                        {"jsonrpc": "2.0", "id": msg.get("id"),
                         "error": {"code": -32603,
                                   "message": "upstream session died while running %r (%s); "
                                              "the session has been restarted, call the tool again"
                                              % (tool, dead)}}).encode()
            return status, hdrs, data
        return 502, {"Content-Type": "application/json"}, json.dumps(
            {"jsonrpc": "2.0", "id": msg.get("id"),
             "error": {"code": -32603, "message": "proxy upstream session failed after heal"}}).encode()

    def do_POST(self):
        global _init_result
        _touch()
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
        except Exception:
            raw = b""
        try:
            msg = json.loads(raw.decode("utf-8", "replace")) if raw else {}
        except Exception:
            msg = {}
        method = msg.get("method") or ""
        is_request = "id" in msg

        if method == "initialize":
            if _init_result is None:
                _ensure_session()  # fills the cache from the real gateway
            result = _init_result or {
                "capabilities": {"tools": {"listChanged": True}},
                "protocolVersion": "2025-03-26",
                "serverInfo": {"name": "mcp-session-proxy", "version": "1.0"}}
            body = json.dumps({"jsonrpc": "2.0", "id": msg.get("id"), "result": result}).encode()
            self._send(200, {"Content-Type": "application/json"}, body)
            return

        if method == "notifications/initialized":
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        _begin_request()
        try:
            status, hdrs, data = self._forward_with_heal(raw, msg)
        finally:
            _end_request()
        # notifications have no id -> gateway replies 202/empty; relay as-is
        self._send(status, hdrs, data)

    def do_DELETE(self):
        # client closing ITS (stable) session: consume locally, keep upstream alive
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        # streamable-HTTP GET opens the server->client SSE stream; open an
        # upstream stream over our session and relay it verbatim.
        # NOTE: the relay itself is not counted as in-flight: a client may keep
        # this stream open for hours, and it must not pin the session (and the
        # containers) alive. Releasing the session simply ends the stream.
        _touch()
        sid = _ensure_session()
        if sid is None:
            self._send(502, {"Content-Type": "text/plain"}, b"proxy upstream unavailable")
            return
        try:
            req = urllib.request.Request(UPSTREAM + ("?" + self.path.split("?", 1)[1] if "?" in self.path else ""),
                                         method="GET")
            req.add_header("Accept", "text/event-stream")
            req.add_header("Mcp-Session-Id", sid)
            if TOKEN:
                req.add_header("Authorization", "Bearer " + TOKEN)
            resp = urllib.request.urlopen(req, timeout=3600)
        except urllib.error.HTTPError as e:
            self._send(e.code, dict(e.headers), e.read())
            return
        except Exception as e:
            self._send(502, {"Content-Type": "text/plain"}, str(e).encode())
            return
        self.send_response(resp.status)
        for k, v in resp.headers.items():
            if k.lower() in ("transfer-encoding", "connection", "content-length"):
                continue
            self.send_header(k, STABLE_SID if k.lower() == "mcp-session-id" else v)
        self.send_header("Mcp-Session-Id", STABLE_SID)
        self.end_headers()
        try:
            while True:
                chunk = resp.read(4096)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except Exception:
            pass
        finally:
            try:
                resp.close()
            except Exception:
                pass


def main():
    # warm the upstream session at boot (also validates the gateway is up)
    _ensure_session()
    if IDLE_TTL > 0:
        threading.Thread(target=_idle_sweeper, name="idle-sweeper", daemon=True).start()
    srv = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler)
    srv.daemon_threads = True
    sys.stderr.write(f"[mcp-session-proxy] listening on {LISTEN_HOST}:{LISTEN_PORT} -> {UPSTREAM}\n")
    if IDLE_TTL > 0:
        sys.stderr.write(f"[mcp-session-proxy] idle release after {IDLE_TTL}s of client silence "
                         f"(sweep every {IDLE_SWEEP}s)\n")
    else:
        sys.stderr.write("[mcp-session-proxy] idle release disabled (MCP_PROXY_IDLE_TTL=0)\n")
    srv.serve_forever()


if __name__ == "__main__":
    main()