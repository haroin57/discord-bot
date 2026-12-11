#!/usr/bin/env python3
"""Health probe for the shared streamable-HTTP MCP daemons (ADR-0065 runbook).

    mcp_http_probe.py http://127.0.0.1:8013/mcp                  # initialize + tools/list
    mcp_http_probe.py http://127.0.0.1:8013/mcp search '{"query": "猫", "limit": 2}'

Exit 0 when the server answers (and the tool call is not an MCP error), 1
otherwise. Standard library only; it prints tool names or the tool's text.
"""

from __future__ import annotations

import json
import sys
import urllib.request

PROTOCOL = "2025-03-26"


def parse_body(raw: bytes, content_type: str) -> dict:
    """A JSON-RPC response from a JSON or text/event-stream body."""
    text = raw.decode("utf-8", "replace")
    if "text/event-stream" in content_type:
        for line in text.splitlines():
            if line.startswith("data:"):
                payload = json.loads(line[5:].strip())
                if "id" in payload:
                    return payload
        raise ValueError("no JSON-RPC response in the event stream")
    return json.loads(text)


class Session:
    def __init__(self, url: str, timeout: float = 60):
        self.url = url
        self.timeout = timeout
        self.session_id: str | None = None
        self.next_id = 1

    def _post(self, message: dict) -> dict | None:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        request = urllib.request.Request(self.url, data=json.dumps(message).encode(), headers=headers)
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            self.session_id = response.headers.get("Mcp-Session-Id") or self.session_id
            raw = response.read()
            if "id" not in message or not raw:
                return None
            return parse_body(raw, response.headers.get("Content-Type", ""))

    def call(self, method: str, params: dict) -> dict:
        message = {"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params}
        self.next_id += 1
        reply = self._post(message)
        if reply is None or "error" in reply:
            raise RuntimeError(f"{method} failed: {reply}")
        return reply["result"]

    def initialize(self) -> dict:
        result = self.call("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                          "clientInfo": {"name": "kanae-probe", "version": "1"}})
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return result


def main(argv: list[str]) -> int:
    if not argv or len(argv) not in (1, 3):
        print(__doc__, file=sys.stderr)
        return 2
    session = Session(argv[0])
    try:
        info = session.initialize()
        print(f"server: {info.get('serverInfo', {}).get('name', '?')}")
        if len(argv) == 1:
            tools = session.call("tools/list", {})
            print("tools:", ", ".join(t["name"] for t in tools.get("tools", [])))
            return 0
        result = session.call("tools/call", {"name": argv[1], "arguments": json.loads(argv[2])})
    except Exception as exc:  # noqa: BLE001 - a probe reports, it does not crash
        print(f"probe failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    for item in result.get("content", []):
        if item.get("type") == "text":
            print(item["text"])
    return 1 if result.get("isError") else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
