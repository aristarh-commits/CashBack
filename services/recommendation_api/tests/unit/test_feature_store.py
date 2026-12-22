"""FeatureStoreClient: Redis, запасной ClickHouse и их отказы."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest
from app.feature_store import FeatureStoreClient
from fakeredis import aioredis

ROW = {"user_id": "u1", "recency_days": 3}


class _ClickHouse:
    def __init__(self, row: dict | None = ROW, *, delay: float = 0, error: bool = False):
        self.row, self.delay, self.error, self.calls = row, delay, error, 0

    def query(self, sql, parameters):
        self.calls += 1
        time.sleep(self.delay)
        if self.error:
            raise ConnectionError("clickhouse is down")
        assert parameters == {"user_id": "u1"}
        rows = [tuple(self.row.values())] if self.row else []
        return SimpleNamespace(column_names=list(self.row or {}), result_rows=rows)


@pytest.fixture()
def redis():
    return aioredis.FakeRedis(decode_responses=True)


async def test_miss_reads_clickhouse_and_warms_redis(redis):
    ch = _ClickHouse()
    store = FeatureStoreClient(redis, ch, cache_ttl_seconds=60)
    assert await store.get("u1") == ROW
    assert json.loads(await redis.get("features:u1")) == ROW
    assert 0 < await redis.ttl("features:u1") <= 60
    assert await store.get("u1") == ROW and ch.calls == 1  # второй раз — из кэша


async def test_readonly_lookup_does_not_write(redis):
    assert await FeatureStoreClient(redis, _ClickHouse()).get("u1", warm_cache=False) == ROW
    assert await redis.keys("*") == []


async def test_corrupt_cache_falls_back_to_clickhouse(redis):
    await redis.set("features:u1", "{not json")
    assert await FeatureStoreClient(redis, _ClickHouse()).get("u1") == ROW
    assert json.loads(await redis.get("features:u1")) == ROW


@pytest.mark.parametrize(
    "ch",
    [
        None,
        _ClickHouse(row=None),
        _ClickHouse(error=True),
        _ClickHouse(delay=0.3),
    ],
    ids=["no-client", "no-row", "error", "timeout"],
)
async def test_no_features_is_none_not_an_error(redis, ch):
    store = FeatureStoreClient(redis, ch, timeout_ms=50)
    assert await store.get("u1") is None
    assert await redis.keys("*") == []  # отсутствие не кэшируется


async def test_redis_down_still_serves_from_clickhouse():
    class Down:
        async def get(self, key):
            raise ConnectionError("redis is down")

        setex = get

    assert await FeatureStoreClient(Down(), _ClickHouse()).get("u1", warm_cache=False) == ROW
    assert await FeatureStoreClient(Down(), _ClickHouse()).get("u1") == ROW
