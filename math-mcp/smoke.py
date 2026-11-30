#!/usr/bin/env python3
"""Stdio smoke test for math-mcp.

Spawns the server exactly as the gateway does (no import shortcuts), performs
the MCP handshake, then checks that every tool is present and answers a known
input. Security cases assert that the parser rejects code execution.

Run after a build (or inside the image):

    python3 math-mcp/smoke.py
    docker run --rm --entrypoint python3 math-mcp:latest /app/smoke.py
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time

SERVER = os.environ.get("MATH_SMOKE_SERVER", "/app/server.py")
TIMEOUT = float(os.environ.get("MATH_SMOKE_TIMEOUT", "30"))

EXPECTED_TOOLS = {
    "math_eval",
    "math_algebra",
    "math_solve",
    "math_matrix",
    "math_stats",
}

# (tool, arguments, substrings the answer must contain)
CASES = [
    ("math_eval", {"expression": "2^10 + sqrt(2)"}, ["1024"]),
    ("math_eval", {"expression": "50% * 240"}, ["120"]),
    ("math_eval", {"expression": "sin(pi/6)"}, ["1/2"]),
    ("math_eval", {"expression": "10!"}, ["3628800"]),
    ("math_eval", {"expression": "120%"}, ["6/5"]),
    ("math_algebra", {"expression": "x^3 - 3*x + 2", "operation": "factor"}, ["x - 1"]),
    ("math_algebra", {"expression": "sin(x)", "operation": "derive"}, ["cos(x)"]),
    ("math_algebra", {"expression": "x^2", "operation": "integrate"}, ["x**3/3"]),
    ("math_solve", {"equations": "x^2 = 4"}, ["2", "-2"]),
    ("math_solve", {"equations": ["x + y = 3", "x - y = 1"]}, ["x = 2", "y = 1"]),
    ("math_matrix", {"operation": "determinant", "a": [[1, 2], [3, 4]]}, ["-2"]),
    ("math_matrix", {"operation": "inverse", "a": [[1, 2], [3, 4]]}, ["inverse"]),
    ("math_stats", {"values": [1, 2, 3, 4], "operation": "mean"}, ["2.5"]),
    ("math_stats", {"values": [1, 2, 3, 4], "operation": "median"}, ["2.5"]),
]

# Inputs that must be refused before SymPy sees them:
# (tool, arguments, substring the refusal must mention)
HOSTILE = [
    ("math_eval", {"expression": "__import__('os').system('id')"}, "dunder"),
    ("math_eval", {"expression": "open('/etc/passwd').read()"}, "not allowed"),
    ("math_eval", {"expression": "x.__class__"}, "dunder"),
    # `%` is a percentage here, so modulo must be refused instead of guessed.
    ("math_eval", {"expression": "7 % 3"}, "unsupported"),
    # Undefined results are reported, not printed as `zoo` / `nan`.
    ("math_eval", {"expression": "1/0"}, "division by zero"),
    # Factorials are bounded so a single call cannot exhaust the worker.
    ("math_eval", {"expression": "factorial(100000)"}, "too large"),
    # `!=` is not an equation; refusing beats silently reading it as `!` + `=`.
    ("math_solve", {"equations": "x != 1"}, "not supported"),
]


def fail(message: str) -> None:
    print("SMOKE FAIL: %s" % message, file=sys.stderr)
    raise SystemExit(1)


class Client:
    def __init__(self, proc: subprocess.Popen) -> None:
        self.proc = proc
        self.lines: queue.Queue = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()
        self.next_id = 0

    def _pump(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self.lines.put(line)

    def send(self, message: dict) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def request(self, method: str, params: dict | None = None) -> dict:
        self.next_id += 1
        request_id = self.next_id
        payload = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = params
        self.send(payload)
        deadline = time.time() + TIMEOUT
        while time.time() < deadline:
            remaining = max(0.05, deadline - time.time())
            try:
                line = self.lines.get(timeout=remaining)
            except queue.Empty:
                break
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if message.get("id") != request_id:
                continue
            if "error" in message:
                fail("%s returned a JSON-RPC error: %s" % (method, message["error"]))
            return message
        fail("%s timed out after %.0fs" % (method, TIMEOUT))
        raise AssertionError("unreachable")


def text_of(response: dict) -> str:
    result = response.get("result") or {}
    parts = []
    for block in result.get("content") or []:
        if block.get("type") == "text":
            parts.append(block.get("text") or "")
    if not parts and isinstance(result.get("structuredContent"), dict):
        parts.append(json.dumps(result["structuredContent"]))
    return "\n".join(parts)


def main() -> None:
    if not os.path.exists(SERVER):
        fail("server not found at %s (set MATH_SMOKE_SERVER)" % SERVER)

    proc = subprocess.Popen(
        [sys.executable, SERVER],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    client = Client(proc)

    def stderr_tail() -> str:
        try:
            if proc.poll() is not None and proc.stderr is not None:
                return proc.stderr.read()[-2000:]
        except Exception:  # noqa: BLE001 - diagnostics only
            pass
        return ""

    try:
        init = client.request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "math-smoke", "version": "0"},
            },
        )
        info = (init.get("result") or {}).get("serverInfo") or {}
        print("handshake ok: %s %s" % (info.get("name"), info.get("version")))

        client.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

        listed = client.request("tools/list", {})
        tools = (listed.get("result") or {}).get("tools") or []
        names = {tool.get("name") for tool in tools}
        if names != EXPECTED_TOOLS:
            fail("tools/list mismatch: got %s, want %s"
                 % (sorted(names), sorted(EXPECTED_TOOLS)))
        print("tools/list ok: %d tools" % len(names))

        for tool, arguments, needles in CASES:
            answer = text_of(client.request(
                "tools/call", {"name": tool, "arguments": arguments}))
            if answer.startswith("ERROR"):
                fail("%s(%r) failed: %s" % (tool, arguments, answer))
            missing = [n for n in needles if n not in answer]
            if missing:
                fail("%s(%r) answer %r lacks %s"
                     % (tool, arguments, answer[:300], missing))
            print("ok: %s(%s)" % (tool, ", ".join(sorted(arguments))))

        for tool, arguments, needle in HOSTILE:
            answer = text_of(client.request(
                "tools/call", {"name": tool, "arguments": arguments}))
            if not answer.startswith("ERROR"):
                fail("%s(%r) was not refused: %r" % (tool, arguments, answer[:300]))
            detail = arguments.get("expression") or arguments.get("equations")
            if needle and needle not in answer.lower():
                fail("%s(%r) refusal %r lacks %r"
                     % (tool, arguments, answer[:300], needle))
            print("refused ok: %s(%s)" % (tool, detail[:40]))

        print("SMOKE PASS: math-mcp")
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001 - best effort cleanup
            tail = stderr_tail()
            if tail:
                print(tail, file=sys.stderr)
            proc.kill()


if __name__ == "__main__":
    main()
