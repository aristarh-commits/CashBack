"""Подделки внешних клиентов recommendation_api для HTTP-тестов.

Маршруты, конвейер и BRE в тестах — настоящие; подменены только модель,
генератор кандидатов, Postgres и Kafka. Redis — fakeredis с журналом
команд: по нему тесты видят любую запись.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import numpy as np
from fakeredis import aioredis as fake_aioredis

USER_ID = "11111111-1111-1111-1111-111111111111"
CANDIDATES = ["5812", "5411", "5541"]
# Популярные MCC cold-start (B30) — нарочно не в порядке score FakeModel.
POPULAR = ["5541", "5812", "5411"]
FEATURE_COLUMNS = ["recency_days", "frequency_total", "mcc_code_int"]
FEATURES = {"recency_days": 3, "frequency_total": 42, "segment_id": 5}


def campaign_row(mcc: str, n: int, **overrides: Any) -> dict:
    """Строка кампании в форме ответа _fetch_campaigns_for_mccs
    (столбцы eligible_campaigns, миграция 009)."""
    row = {
        "mcc_code": mcc,
        "campaign_id": f"00000000-0000-0000-0000-00000000000{n}",
        "name": f"Кампания {mcc}",
        "cashback_rate": 5.0,
        "min_transaction_amount": 100.0,
        "allowed_channels": ["ONLINE", "POS", "MOBILE"],
        "budget_total": 100_000.0,
        "budget_spent": 0.0,
        "daily_limit": None,
        "spent_today": 0.0,
    }
    row.update(overrides)
    return row


class FakeModel:
    """Детерминированный score: чем меньше MCC, тем выше вероятность."""

    @property
    def booster_(self):
        return self

    def predict(self, X, **_params):
        return 1.0 / (1.0 + X[:, FEATURE_COLUMNS.index("mcc_code_int")] / 5000.0)


class FakeExplainer:
    expected_value = -1.5

    def __init__(self) -> None:
        self.calls: list[np.ndarray] = []  # матрица каждого расчёта SHAP

    def shap_values(self, X):
        self.calls.append(X)
        row = np.array([0.12, -0.04, 0.02])[: X.shape[1]]
        return np.tile(row, (len(X), 1))


class RecordingRedis(fake_aioredis.FakeRedis):
    """fakeredis, записывающий имя каждой выполненной команды."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.commands: list[str] = []

    async def execute_command(self, *args: Any, **options: Any):
        self.commands.append(str(args[0]).upper())
        return await super().execute_command(*args, **options)

    async def snapshot(self) -> dict[str, tuple[Any, int]]:
        """{ключ: (значение, pttl)} — для сравнения «до/после»."""
        out: dict[str, tuple[Any, int]] = {}
        for key in sorted(await self.keys("*")):
            out[key] = (await self.get(key), await self.pttl(key))
        return out


class _Result:
    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows

    def mappings(self):
        return self

    def all(self) -> list[dict]:
        return list(self._rows)

    def first(self):
        return SimpleNamespace(**self._rows[0]) if self._rows else None


@dataclass
class FakeEngine:
    """AsyncEngine-заглушка: журнал SQL, вставленные строки и положенные
    клиенту кампании по MCC — как их отдаёт запрос к eligible_campaigns
    (одна лучшая на MCC). ``lookups`` — параметры каждого такого запроса,
    ``lookup_error`` — исключение вместо ответа (сбой Postgres)."""

    campaigns: dict[str, dict]
    statements: list[str] = field(default_factory=list)
    inserted: list[dict] = field(default_factory=list)
    lookups: list[dict] = field(default_factory=list)
    lookup_error: Exception | None = None
    # users.segment_id клиента (B32) — столбец user_segment_id каждой строки.
    user_segment_id: int | None = None
    # Категории, от которых клиент отказался (R1) — столбец excluded_by_user.
    excluded_mccs: frozenset[str] = frozenset()
    # Варианты идущего A/B-эксперимента (app/experiments.py) или исключение.
    experiment: list[dict] | Exception = field(default_factory=list)
    ab_writes: list[tuple[str, dict]] = field(default_factory=list)

    def connect(self):
        return _FakeConn(self)

    def begin(self):
        return _FakeConn(self)


class _FakeConn:
    def __init__(self, engine: FakeEngine) -> None:
        self.engine = engine

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    async def execute(self, sql: Any, params: dict | None = None) -> _Result:
        query = " ".join(str(sql).split())
        self.engine.statements.append(query)
        rows = list(self.engine.campaigns.values())
        if "offerable_campaigns(" in query:
            self.engine.lookups.append(dict(params or {}))
            if self.engine.lookup_error is not None:
                raise self.engine.lookup_error
            return _Result(
                [
                    {
                        **r,
                        "user_segment_id": self.engine.user_segment_id,
                        "excluded_by_user": r["mcc_code"] in self.engine.excluded_mccs,
                    }
                    for r in rows
                    if r["mcc_code"] in params["mccs"]
                ]
            )
        if "FROM ab_experiments" in query:
            if isinstance(self.engine.experiment, Exception):
                raise self.engine.experiment
            return _Result(self.engine.experiment)
        if query.startswith("INSERT INTO ab_"):
            self.engine.ab_writes.append((query.split()[2], dict(params or {})))
        if query.startswith("INSERT INTO recommendations"):
            self.engine.inserted.append(dict(params or {}))
        return _Result([])


@dataclass
class FakeClickHouse:
    """clickhouse_connect-заглушка: строка user_rfm_features по user_id."""

    features: dict[str, dict]
    queries: list[str] = field(default_factory=list)

    def query(self, sql: str, parameters: dict | None = None):
        self.queries.append(sql)
        row = self.features.get((parameters or {}).get("user_id"))
        return SimpleNamespace(
            column_names=list(row) if row else [],
            result_rows=[list(row.values())] if row else [],
        )


@dataclass
class FakeProducer:
    sent: list[tuple[str, bytes, dict]] = field(default_factory=list)

    async def send(self, topic: str, key: bytes, value: bytes) -> None:
        self.sent.append((topic, key, json.loads(value)))


@dataclass
class RecApp:
    client: Any
    app: Any
    redis: RecordingRedis
    db: FakeEngine
    producer: FakeProducer
