"""_tail_jsonl splits transcript rows on "\\n" only (#151).

Rows are written with ``ensure_ascii=False``; ``str.splitlines()`` also breaks
on U+2028 / U+2029 / U+0085 etc., which cut such a row into two unparseable
fragments and dropped it (with its ``api_messages``) from replay.
"""

import json
import logging

import pytest

import services.session as session

_CH = 111111111111111  # obviously fake, inside the validated id range


@pytest.fixture
def history_path(tmp_state_dir):
    return session._history_file(_CH)


def _warnings(caplog):
    return [
        r for r in caplog.records
        if r.name == "services.session" and r.levelno >= logging.WARNING
        and "JSONL" in r.getMessage()
    ]


def test_row_with_unicode_line_separators_round_trips(history_path, caplog):
    tricky = "before\u2028line-sep\u2029para-sep\u0085next-line\x1cfile-sep after"
    api_messages = [
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "toolu_synthetic", "name": "Read", "input": {}},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_synthetic", "content": tricky},
        ]},
        {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
    ]
    session.append_jsonl(_CH, {"role": "user", "content": "question"})
    session.append_jsonl(
        _CH, {"role": "assistant", "content": "done", "api_messages": api_messages},
    )
    session.append_jsonl(_CH, {"role": "user", "content": "follow-up"})

    with caplog.at_level(logging.DEBUG, logger="services.session"):
        rows = session._tail_jsonl(history_path, 10)

    assert [r["content"] for r in rows] == ["question", "done", "follow-up"]
    assert rows[1]["api_messages"] == api_messages
    assert rows[1]["api_messages"][1]["content"][0]["content"] == tricky
    assert _warnings(caplog) == []


def test_torn_last_line_is_dropped_quietly(history_path, caplog):
    with open(history_path, "w", encoding="utf-8") as f:
        f.write(json.dumps({"role": "user", "content": "one"}) + "\n")
        f.write(json.dumps({"role": "assistant", "content": "two"}) + "\n")
        f.write('{"role": "user", "content": "still being wri')  # no newline yet

    with caplog.at_level(logging.DEBUG, logger="services.session"):
        rows = session._tail_jsonl(history_path, 10)

    assert [r["content"] for r in rows] == ["one", "two"]
    assert _warnings(caplog) == []
    assert any("incomplete last" in r.getMessage() for r in caplog.records)


def test_complete_last_line_without_newline_still_loads(history_path, caplog):
    with open(history_path, "w", encoding="utf-8") as f:
        f.write(json.dumps({"role": "user", "content": "one"}) + "\n")
        f.write(json.dumps({"role": "assistant", "content": "two"}))

    with caplog.at_level(logging.DEBUG, logger="services.session"):
        rows = session._tail_jsonl(history_path, 10)

    assert [r["content"] for r in rows] == ["one", "two"]
    assert _warnings(caplog) == []


def test_crlf_rows_still_load(history_path, caplog):
    with open(history_path, "w", encoding="utf-8", newline="") as f:
        f.write(json.dumps({"role": "user", "content": "one"}) + "\r\n")
        f.write(json.dumps({"role": "assistant", "content": "two"}) + "\r\n")

    with caplog.at_level(logging.DEBUG, logger="services.session"):
        rows = session._tail_jsonl(history_path, 10)

    assert [r["content"] for r in rows] == ["one", "two"]
    assert _warnings(caplog) == []


def test_corrupt_middle_line_still_warns(history_path, caplog):
    with open(history_path, "w", encoding="utf-8") as f:
        f.write(json.dumps({"role": "user", "content": "one"}) + "\n")
        f.write("NOT_VALID_JSON\n")
        f.write(json.dumps({"role": "assistant", "content": "two"}))  # no newline

    with caplog.at_level(logging.DEBUG, logger="services.session"):
        rows = session._tail_jsonl(history_path, 10)

    assert [r["content"] for r in rows] == ["one", "two"]
    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert "Skipping corrupted JSONL line" in warnings[0].getMessage()
