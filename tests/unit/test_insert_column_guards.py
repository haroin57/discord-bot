"""The INSERTs carrying ``# nosec B608`` build identifiers from a fixed tuple.

These guards are what makes the nosec honest: if a row ever grows a key that
is not in the module's column tuple (e.g. a future ``**kwargs`` leaking into
it), the write must fail instead of the key reaching the SQL text (#118).
"""
import sqlite3

import pytest

from services import memory_policy, observations
from services.memory_policy import MemoryPolicy
from services.observations import ObservationStore


@pytest.mark.parametrize(
    ("module", "columns_attr"),
    [(memory_policy, "_INSERT_COLUMNS"), (observations, "_COLUMNS")],
)
class TestBoundValues:
    def test_exact_key_set_returns_values_in_column_order(self, module, columns_attr):
        columns = getattr(module, columns_attr)
        row = {column: index for index, column in enumerate(reversed(columns))}
        assert module._bound_values(row) == tuple(row[column] for column in columns)

    def test_unexpected_key_is_rejected(self, module, columns_attr):
        row = dict.fromkeys(getattr(module, columns_attr))
        row["id) VALUES (1); DROP TABLE x; --"] = "evil"
        with pytest.raises(RuntimeError, match="unexpected="):
            module._bound_values(row)

    def test_missing_key_is_rejected(self, module, columns_attr):
        row = dict.fromkeys(getattr(module, columns_attr))
        del row["id"]
        with pytest.raises(RuntimeError, match=r"missing=\['id'\]"):
            module._bound_values(row)

    def test_insert_sql_names_exactly_the_tuple(self, module, columns_attr):
        columns = getattr(module, columns_attr)
        assert f"({', '.join(columns)})".replace(" ", "") in module._INSERT_SQL.replace(" ", "")
        assert module._INSERT_SQL.count("?") == len(columns)


def test_memory_policy_insert_rejects_row_not_matching_columns(tmp_path, monkeypatch):
    policy = MemoryPolicy(tmp_path / "policy.sqlite3")
    monkeypatch.setattr(
        memory_policy, "_INSERT_COLUMNS",
        tuple(c for c in memory_policy._INSERT_COLUMNS if c != "attribute_key"),
    )
    with pytest.raises(RuntimeError, match=r"unexpected=\['attribute_key'\]"):
        policy.remember("勤務先はA社です", "owner", source_timestamp=100)
    with sqlite3.connect(tmp_path / "policy.sqlite3") as db:
        assert db.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 0


def test_memory_policy_insert_round_trips_every_column(tmp_path):
    policy = MemoryPolicy(tmp_path / "policy.sqlite3")
    record_id = policy.remember("勤務先はA社です", "owner", source_timestamp=100,
                                attribute_key="employer").record_ids[0]
    row = policy.get("owner", record_id)
    assert row["attribute_key"] == "employer"
    assert row["source_quote"] == "勤務先はA社です"
    assert row["content_hash"] and row["quote_hash"]


def test_observation_log_rejects_row_not_matching_columns(tmp_path, monkeypatch):
    store = ObservationStore(tmp_path / "observations.sqlite3")
    monkeypatch.setattr(
        observations, "_COLUMNS",
        tuple(c for c in observations._COLUMNS if c != "created_at"),
    )
    with pytest.raises(RuntimeError, match=r"unexpected=\['created_at'\]"):
        store.log("user", metric="weight", value=60.5, source_msg_id="m1")
    with sqlite3.connect(tmp_path / "observations.sqlite3") as db:
        assert db.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 0


def test_observation_log_round_trips_every_column(tmp_path):
    store = ObservationStore(tmp_path / "observations.sqlite3")
    result = store.log("user", metric="weight", value=60.5, source_msg_id="m1")
    assert result.status == "inserted"
    with sqlite3.connect(tmp_path / "observations.sqlite3") as db:
        db.row_factory = sqlite3.Row
        stored = dict(db.execute("SELECT * FROM observations WHERE id=?", (result.row["id"],)).fetchone())
    assert stored == {column: result.row[column] for column in observations._COLUMNS}
