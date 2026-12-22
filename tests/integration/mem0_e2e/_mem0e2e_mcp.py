"""MCP clients for the Mem0 E2E lane (ADR-0068).

Two independent clients on purpose:

* ``RawHttpMcp`` speaks JSON-RPC 2.0 over streamable HTTP by hand (POST, an
  ``mcp-session-id`` header and ``text/event-stream`` replies parsed line by
  line). It can send malformed frames the official client never would.
* stdio goes through the bot's own spawn path
  (``services.claude_api.mcp_client._spawn_one`` -> official ``mcp``
  ``ClientSession``), see ``conftest.stdio_mcp``.
"""

from __future__ import annotations

import itertools
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx

from _mem0e2e_support import REPO_ROOT, free_port, subprocess_env

PROTOCOL_VERSION = "2025-06-18"


class McpError(RuntimeError):
    def __init__(self, payload):
        super().__init__(json.dumps(payload, ensure_ascii=False)[:500])
        self.payload = payload


def parse_sse(body: str) -> list[dict]:
    """Return the JSON payload of every ``data:`` event in an SSE body."""
    events: list[dict] = []
    data_lines: list[str] = []
    for line in body.splitlines() + [""]:
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
        elif line == "" and data_lines:
            events.append(json.loads("\n".join(data_lines)))
            data_lines = []
    return events


class RawHttpMcp:
    def __init__(self, url: str, *, timeout: float = 60.0, headers: dict | None = None):
        self.url = url
        self.session_id: str | None = None
        self._ids = itertools.count(1)
        self.http = httpx.Client(timeout=timeout)
        self.extra_headers = headers or {}

    def close(self) -> None:
        self.http.close()

    def _headers(self) -> dict:
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": PROTOCOL_VERSION,
            **self.extra_headers,
        }
        if self.session_id:
            headers["mcp-session-id"] = self.session_id
        return headers

    def post_raw(self, body: bytes | str, *, headers: dict | None = None) -> httpx.Response:
        merged = self._headers()
        if headers:
            merged.update(headers)
        return self.http.post(self.url, content=body, headers=merged)

    def request(self, method: str, params: dict | None = None) -> dict:
        frame = {"jsonrpc": "2.0", "id": next(self._ids), "method": method}
        if params is not None:
            frame["params"] = params
        response = self.post_raw(json.dumps(frame, ensure_ascii=False).encode("utf-8"))
        if response.headers.get("mcp-session-id"):
            self.session_id = response.headers["mcp-session-id"]
        payload = self.decode(response)
        if "error" in payload:
            raise McpError(payload)
        return payload["result"]

    @staticmethod
    def decode(response: httpx.Response) -> dict:
        kind = response.headers.get("content-type", "")
        if "text/event-stream" in kind:
            events = [e for e in parse_sse(response.text) if "id" in e]
            assert events, f"no JSON-RPC response in SSE body: {response.text[:300]!r}"
            return events[-1]
        return response.json()

    def notify(self, method: str, params: dict | None = None) -> httpx.Response:
        frame = {"jsonrpc": "2.0", "method": method, **({"params": params} if params else {})}
        return self.post_raw(json.dumps(frame).encode())

    def initialize(self) -> dict:
        result = self.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "mem0-e2e-raw", "version": "1"},
        })
        self.notify("notifications/initialized")
        return result

    def list_tools(self) -> list[str]:
        return [tool["name"] for tool in self.request("tools/list", {})["tools"]]

    def call(self, name: str, **arguments) -> str:
        result = self.call_result(name, arguments)
        return "".join(part.get("text", "") for part in result.get("content", []))

    def call_result(self, name: str, arguments: dict) -> dict:
        return self.request("tools/call", {"name": name, "arguments": arguments})


class McpHttpServer:
    """``mcp_mem0_server.py`` as a real streamable-HTTP subprocess."""

    def __init__(self, world_env: dict[str, str], log_dir: Path, **extra_env: str):
        self.world_env = world_env
        self.extra_env = extra_env
        self.log_path = Path(log_dir) / f"mcp-{os.getpid()}-{time.monotonic_ns()}.log"
        self.port = 0
        self.process: subprocess.Popen | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    def start(self, *, timeout: float = 60.0) -> "McpHttpServer":
        self.port = free_port()
        env = subprocess_env(self.world_env, MCP_HTTP_PORT=str(self.port), **self.extra_env)
        self._log = open(self.log_path, "ab")  # noqa: SIM115 - closed in stop()
        self.process = subprocess.Popen(  # noqa: S603 - repo script, fixed interpreter
            [sys.executable, str(REPO_ROOT / "mcp_mem0_server.py")],
            cwd=str(REPO_ROOT), env=env, stdout=self._log, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError(f"mcp server exited {self.process.returncode}: {self.log()[-2000:]}")
            try:
                httpx.get(f"http://127.0.0.1:{self.port}/mcp", timeout=0.5)
                return self
            except httpx.HTTPError:
                time.sleep(0.05)
        self.stop()
        raise RuntimeError(f"mcp server did not listen: {self.log()[-2000:]}")

    def client(self) -> RawHttpMcp:
        raw = RawHttpMcp(self.url)
        raw.initialize()
        return raw

    def log(self) -> str:
        try:
            return self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def alive(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def stop(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=10)
        log = getattr(self, "_log", None)
        if log is not None:
            log.close()
            self._log = None
