"""scripts/mcp_http_probe.py response parsing (ADR-0065 runbook health checks)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "mcp_http_probe", Path(__file__).resolve().parents[2] / "scripts" / "mcp_http_probe.py"
)
assert _spec and _spec.loader
probe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probe)


def test_parses_json_body():
    assert probe.parse_body(b'{"jsonrpc":"2.0","id":1,"result":{}}', "application/json")["id"] == 1


def test_parses_event_stream_and_skips_notifications():
    body = (
        b'event: message\ndata: {"jsonrpc":"2.0","method":"notifications/progress"}\n\n'
        b'event: message\ndata: {"jsonrpc":"2.0","id":2,"result":{"tools":[]}}\n\n'
    )
    assert probe.parse_body(body, "text/event-stream")["result"] == {"tools": []}


def test_event_stream_without_response_is_an_error():
    with pytest.raises(ValueError):
        probe.parse_body(b"event: ping\n\n", "text/event-stream")


def test_usage_error_exit_code(capsys):
    assert probe.main([]) == 2
    assert probe.main(["http://x", "only-tool-name"]) == 2
