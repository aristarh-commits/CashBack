"""Обезличивание и список согласий: порядок действий и что бывает при сбое.

На настоящих Postgres и ClickHouse — tests/integration/test_personal_data.py.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from app import personal_data, stages

REQUESTS = [("r1", "u1"), ("r2", "u2"), ("r3", "u3")]


class World:
    """ClickHouse и Postgres с общим журналом: важно, что было раньше."""

    def __init__(self, *, due=(), consented=(), features=0, raced=(), broken=None):
        self.due, self.consented, self.features = list(due), list(consented), features
        self.raced, self.broken = raced, broken
        self.log: list[tuple[str, str]] = []
        self.inserted: list[list[tuple]] = []
        self.parameters: list[dict] = []
        self.closed = False
        self.rowcount = 4
        self._answer: list[tuple] = []

    # -- ClickHouse ----------------------------------------------------------
    def command(self, sql, parameters=None, settings=None):
        if self.broken and self.broken in sql:
            raise RuntimeError("clickhouse is down")
        assert sql.startswith("OPTIMIZE") or settings == {"mutations_sync": 1}
        self.log.append(("ch", sql))
        if parameters:
            self.parameters.append(parameters)

    def query(self, sql):
        value = 7 if "max(sync_id)" in sql else self.features
        return SimpleNamespace(result_rows=[(value,)])

    def insert(self, table, rows, column_names):
        assert (table, column_names) == ("consented_users", ["user_id", "sync_id"])
        self.log.append(("ch", "INSERT"))
        self.inserted.append(rows)

    # -- Postgres: соединение и курсор — этот же объект -----------------------
    def cursor(self, name=None):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def close(self):
        self.closed = True

    def execute(self, sql, params=None):
        self.log.append(("pg", " ".join(sql.split())))
        if sql == personal_data.DUE_SQL:
            self._answer = self.due
        elif "anonymise_customer" in sql:
            self._answer = [(params[0] not in self.raced,)]
        elif "count(*) FROM users" in sql:
            self._answer = [(9,)]
        else:
            self._answer = [(user,) for user in self.consented]

    def fetchall(self):
        return self._answer

    def fetchmany(self, size):
        rows, self._answer = self._answer[:size], self._answer[size:]
        return rows


def test_nobody_asked_nothing_is_deleted():
    world = World()
    assert personal_data.erase_due(world, world) == 0
    assert [where for where, _sql in world.log] == ["pg"]


def test_clickhouse_is_cleared_before_postgres_forgets_the_customer():
    world = World(due=REQUESTS)
    assert personal_data.erase_due(world, world) == 3
    # Буфер — первым: строка из него вернулась бы после удаления.
    assert world.log[1] == ("ch", "OPTIMIZE TABLE transactions_buffer")
    assert [where for where, _sql in world.log] == ["pg"] + ["ch"] * 5 + ["pg"] * 3
    cleared = [sql.split()[2] for where, sql in world.log[2:] if where == "ch"]
    assert cleared == list(personal_data.CUSTOMER_TABLES)
    assert {p["ids"] for p in world.parameters} == {("u1", "u2", "u3")}


def test_failed_clickhouse_leaves_the_requests_open():
    world = World(due=REQUESTS, broken="user_rfm_features")
    with pytest.raises(RuntimeError):
        personal_data.erase_due(world, world)
    assert not [sql for _where, sql in world.log if "anonymise_customer" in sql]


def test_customer_with_fresh_cashback_waits_for_the_payout():
    world = World(due=REQUESTS, raced=("r2",))
    assert personal_data.erase_due(world, world) == 2


def test_many_customers_are_deleted_in_parts(monkeypatch):
    monkeypatch.setattr(personal_data, "IDS_PER_DELETE", 2)
    world = World(due=REQUESTS)
    personal_data.erase_due(world, world)
    tables = len(personal_data.CUSTOMER_TABLES)
    assert [p["ids"] for p in world.parameters] == [("u1", "u2")] * tables + [("u3",)] * tables


def test_new_list_is_complete_before_the_old_one_goes(monkeypatch):
    monkeypatch.setattr(personal_data, "ROWS_PER_INSERT", 2)
    world = World(consented=["u1", "u2", "u3"])
    summary = personal_data.sync_consents(world, world)
    assert world.inserted == [[("u1", 7), ("u2", 7)], [("u3", 7)]]
    clickhouse = [sql for where, sql in world.log if where == "ch"]
    assert clickhouse == [
        "INSERT",
        "INSERT",
        "ALTER TABLE consented_users DELETE WHERE sync_id < 7",
    ]
    assert summary == {
        "customers": 9,
        "consented": 3,
        "features_removed": 0,
        "scores_removed": 4,
    }


def test_features_without_consent_are_removed_after_the_list_is_new():
    world = World(consented=["u1"], features=5)
    assert personal_data.sync_consents(world, world)["features_removed"] == 5
    clickhouse = [sql for where, sql in world.log if where == "ch"]
    assert clickhouse[-1].startswith("ALTER TABLE user_rfm_features DELETE WHERE user_id NOT IN")


@pytest.mark.parametrize("broken", [None, "OPTIMIZE"])
def test_connection_is_closed_whatever_happens(monkeypatch, broken):
    world = World(due=REQUESTS, consented=["u1"], broken=broken)
    monkeypatch.setattr("psycopg2.connect", lambda dsn, connect_timeout: world)
    monkeypatch.setattr("psycopg2.extras.register_uuid", lambda conn_or_curs: None)
    if broken:
        with pytest.raises(RuntimeError):
            personal_data.update(world, "postgresql+asyncpg://db/cashback")
    else:
        summary = personal_data.update(world, "postgresql+asyncpg://db/cashback")
        assert (summary["anonymised"], summary["consented"]) == (3, 1)
    assert world.closed


def test_stage_mark_is_written_once_per_known_stage(monkeypatch):
    world = World()
    monkeypatch.setattr("psycopg2.connect", lambda dsn, connect_timeout: world)
    with pytest.raises(ValueError, match="unknown ETL stage"):
        stages.succeeded("persnal_data", "postgresql://db/cashback")
    assert world.log == []
    stages.succeeded("personal_data", "postgresql://db/cashback")
    assert len(world.log) == 1 and world.closed
