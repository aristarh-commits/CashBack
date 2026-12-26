"""POST /v1/mobile/recommendations/{id}/respond — переходы статуса (B13).

Отклик меняет статус одним условным UPDATE (только PENDING/SNOOZE, не
истёкший и только свой — B12). Тесты гоняют эндпоинт на фейках: in-memory
таблица ``recommendations`` с транзакциями (и сроком SNOOZE в строке —
B52), Redis и Kafka-продюсер; клиент — владелец офферов с настоящим customer-токеном.
Фейк БД исполняет SQL так, как его написал код: условия на
``response_status``, ``expires_at > now()`` и ``user_id = :uid`` применяются,
только если они есть в тексте запроса, — поэтому снятие guard'а из SQL
роняет тесты, а не проходит незамеченным. Фейк Redis моделирует сбои записи
ключа независимо от команды (SETEX или Lua-скрипт): запись не дошла, дошла
без ответа, «зависла» и дошла позже.
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from app.api import mobile
from app.config import Settings
from fastapi import FastAPI

from tests.conftest import bearer, make_token


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------
class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def first(self) -> Any:
        return self._rows[0] if self._rows else None


class FakeRecommendationsDB:
    """Таблица ``recommendations`` + ``begin()`` с откатом при исключении."""

    def __init__(self, now: datetime, owner: uuid.UUID) -> None:
        self.now = now  # now() «базы» — общий для всей транзакции
        self.owner = owner  # клиент, от имени которого идут запросы
        self.rows: dict[str, dict[str, Any]] = {}
        self.fail_commit = False

    def add(
        self,
        *,
        status: str = "PENDING",
        expires_in: timedelta | None = timedelta(hours=2),
        mcc_code: str = "5411",
        user_id: uuid.UUID | None = None,
    ) -> uuid.UUID:
        """``expires_in=None`` — строка с NULL в expires_at;
        ``user_id`` — владелец (по умолчанию — клиент из токена)."""
        rid = uuid.uuid4()
        self.rows[str(rid)] = {
            "user_id": str(user_id or self.owner),
            "campaign_id": str(uuid.uuid4()),
            "mcc_code": mcc_code,
            "expires_at": None if expires_in is None else self.now + expires_in,
            "response_status": status,
            "responded_at": None,
            "channel": None,
            "snoozed_until": None,
        }
        return rid

    def view(self, rid: str) -> SimpleNamespace:
        row = self.rows[rid]
        exp = row["expires_at"]
        return SimpleNamespace(
            rid=rid,
            **row,
            expired=exp is None or exp <= self.now,
        )

    def begin(self) -> _FakeTx:
        return _FakeTx(self)


class _FakeTx:
    def __init__(self, db: FakeRecommendationsDB) -> None:
        self._db = db

    async def __aenter__(self) -> _FakeConn:
        self._snapshot = copy.deepcopy(self._db.rows)
        return _FakeConn(self._db)

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        if exc_type is not None:
            self._db.rows = self._snapshot
            return False
        if self._db.fail_commit:
            self._db.rows = self._snapshot
            raise ConnectionError("connection lost during COMMIT")
        return False


class _FakeConn:
    def __init__(self, db: FakeRecommendationsDB) -> None:
        self._db = db

    async def execute(self, clause: Any, params: dict[str, Any]) -> _Result:
        sql = " ".join(str(clause).split())
        rid = str(params["rid"])
        row = self._db.rows.get(rid)
        if (
            row is not None
            and "user_id = :uid" in sql.split(" WHERE ", 1)[-1]
            and row["user_id"] != str(params["uid"])
        ):
            row = None  # чужая строка под фильтром владельца не видна
        if sql.startswith("SELECT"):
            return _Result([self._db.view(rid)] if row else [])
        if sql.startswith("INSERT INTO ab_events"):  # принятие — варианту эксперимента
            assert row is not None and row["response_status"] == "ACCEPTED"
            return _Result([])
        if not sql.startswith("UPDATE recommendations"):
            raise AssertionError(f"unexpected SQL: {sql}")

        set_part, where_part = sql.split(" WHERE ", 1)
        if row is None:
            return _Result([])
        in_list = re.search(r"response_status IN \(([^)]*)\)", where_part)
        equals = re.search(r"response_status = '(\w+)'", where_part)
        if in_list:
            allowed = re.findall(r"'(\w+)'", in_list.group(1))
        else:
            allowed = [equals.group(1)] if equals else None
        if allowed is not None and row["response_status"] not in allowed:
            return _Result([])
        if "expires_at > now()" in where_part and not (
            row["expires_at"] is not None and row["expires_at"] > self._db.now
        ):
            return _Result([])

        literal = re.search(r"SET response_status = '(\w+)'", set_part)
        row["response_status"] = literal.group(1) if literal else params["status"]
        if "responded_at = now()" in set_part:
            row["responded_at"] = self._db.now
        if "snoozed_until = CASE WHEN CAST(:snooze AS boolean)" in set_part:
            row["snoozed_until"] = (
                self._db.now + timedelta(days=params["snooze_days"]) if params["snooze"] else None
            )
        if "channel = :channel" in set_part:
            row["channel"] = params["channel"]
        elif "COALESCE(channel," in set_part:  # B29: канал показа не меняется
            row["channel"] = row["channel"] or params["channel"]
        return _Result([self._db.view(rid)] if "RETURNING" in sql else [])


class FakeRedis:
    """Redis с моделью сбоев записи ключа оффера.

    Код может писать ключ SETEX'ом или Lua-скриптом активации из ``mobile`` —
    сбои применяются к записи одинаково:

    * ``fail_write`` — запись не дошла до Redis (сервер недоступен);
    * ``lose_write_reply`` — Redis применил запись, ответ потерян (тайм-аут);
    * ``stall_write`` — запись «зависла» в сети/очереди Redis: клиент ждёт,
      а применить её можно позже через :meth:`deliver_stalled_writes`;
    * ``hang_after_write`` — запись применена, ответ не приходит (запрос
      висит, пока его не отменят).
    """

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.fail_write = False
        self.lose_write_reply = False
        self.stall_write = False
        self.hang_after_write = False
        self.fail_void = False
        self.writes = 0
        self.stalled: list[Any] = []

    def offer_keys(self) -> dict[str, str]:
        return {k: v for k, v in self.store.items() if k.startswith("accepted_offers:")}

    # ---- запись ключа: общая модель сбоев ----------------------------
    async def _write(self, apply) -> Any:
        self.writes += 1
        if self.fail_write:
            raise ConnectionError("redis unavailable")
        if self.stall_write:
            self.stalled.append(apply)
            await asyncio.sleep(3600)  # клиент сдаётся раньше
        result = apply()
        if self.lose_write_reply:
            raise TimeoutError("Timeout reading from redis")
        if self.hang_after_write:
            await asyncio.sleep(3600)
        return result

    def deliver_stalled_writes(self) -> list[Any]:
        """«Зависшие» записи всё-таки доходят до Redis."""
        out = [apply() for apply in self.stalled]
        self.stalled.clear()
        return out

    def _set(self, key: str, value: str, ttl: int) -> None:
        if int(ttl) <= 0:  # как настоящий Redis: ERR invalid expire time
            raise ValueError("invalid expire time")
        self.store[key] = value
        self.ttls[key] = int(ttl)

    async def setex(self, key: str, ttl: int, value: str) -> None:
        await self._write(lambda: self._set(key, value, ttl))

    async def eval(self, script: str, numkeys: int, *args: Any) -> int:
        keys, argv = args[:numkeys], args[numkeys:]
        if script == mobile._ACTIVATE_OFFER_LUA:
            return await self._write(lambda: self._activate(keys, argv))
        if script == mobile._VOID_ACTIVATION_LUA:
            if self.fail_void:
                raise ConnectionError("redis unavailable")
            return self._void(keys, argv)
        raise AssertionError(f"unexpected script: {script!r}")

    def _activate(self, keys, argv) -> int:
        key, void_key = keys
        body, ttl = argv
        if void_key in self.store:
            return 0
        self._set(key, body, ttl)
        return 1

    def _void(self, keys, argv) -> int:
        key, void_key = keys
        body, ttl = argv
        self._set(void_key, "1", ttl)
        if self.store.get(key) == body:
            del self.store[key]
            return 1
        return 0

    async def delete(self, *keys: str) -> int:
        return sum(self.store.pop(k, None) is not None for k in keys)


class FakeProducer:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send(self, topic: str, key: bytes, value: bytes) -> None:
        self.sent.append({"topic": topic, "key": key, "value": json.loads(value)})


# ---------------------------------------------------------------------------
@pytest.fixture
async def env():
    now = datetime.now(UTC)
    owner = uuid.uuid4()
    db = FakeRecommendationsDB(now, owner)
    redis = FakeRedis()
    producer = FakeProducer()

    app = FastAPI()
    app.include_router(mobile.router)
    app.state.settings = Settings(_env_file=None)
    app.state.db_engine = db
    app.state.redis = redis
    app.state.kafka_producer = producer

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        headers=bearer(make_token(sub=str(owner))),
    ) as client:
        yield SimpleNamespace(
            client=client,
            db=db,
            redis=redis,
            producer=producer,
            settings=app.state.settings,
            owner=owner,
        )


async def _respond(env, rid: uuid.UUID, action: str) -> httpx.Response:
    return await env.client.post(
        f"/v1/mobile/recommendations/{rid}/respond",
        json={"action": action},
    )


def _assert_no_side_effects(env) -> None:
    assert env.redis.store == {}
    assert env.producer.sent == []
    assert all(row["snoozed_until"] is None for row in env.db.rows.values())


# ---------------------------------------------------------------------------
# 200
# ---------------------------------------------------------------------------
async def test_accept_pending_offer_sets_key_with_ttl_from_expires_at(env):
    rid = env.db.add(expires_in=timedelta(hours=2))
    row = env.db.rows[str(rid)]

    resp = await _respond(env, rid, "ACCEPTED")

    assert resp.status_code == 200, resp.text
    key = f"accepted_offers:{row['user_id']}:5411"
    assert resp.json()["accepted_offer_key"] == key
    assert set(env.redis.store) == {key}  # успех не оставляет fence-ключей
    stored = json.loads(env.redis.store[key])
    assert re.fullmatch(r"[0-9a-f]{32}", stored.pop("activation_id"))
    assert stored == {
        "campaign_id": row["campaign_id"],
        "recommendation_id": str(rid),
        "accepted_at": env.db.now.isoformat(),
    }
    # TTL — остаток жизни оффера и запас: покупку, сделанную в последние
    # секунды срока, transaction_listener обрабатывает уже после него.
    grace = env.settings.accepted_offer_grace_s
    assert grace == 600
    assert 7190 <= env.redis.ttls[key] - grace <= 7200
    assert row["response_status"] == "ACCEPTED"
    assert row["channel"] == "IN_APP"
    assert row["responded_at"] == env.db.now

    [event] = env.producer.sent
    assert event["topic"] == env.settings.offer_accepted_topic
    assert event["key"] == row["user_id"].encode()
    assert event["value"]["recommendation_id"] == str(rid)
    assert event["value"]["ttl_seconds"] == env.redis.ttls[key] - grace  # срок оффера


async def test_decline_pending_offer_has_no_side_effects(env):
    rid = env.db.add()

    resp = await _respond(env, rid, "DECLINED")

    assert resp.status_code == 200, resp.text
    assert resp.json()["accepted_offer_key"] is None
    assert env.db.rows[str(rid)]["response_status"] == "DECLINED"
    _assert_no_side_effects(env)


# ---------------------------------------------------------------------------
# 404
# ---------------------------------------------------------------------------
async def test_unknown_recommendation_returns_404(env):
    resp = await _respond(env, uuid.uuid4(), "ACCEPTED")

    assert resp.status_code == 404
    assert resp.json()["detail"] == "recommendation not found"
    _assert_no_side_effects(env)


# ---------------------------------------------------------------------------
# Чужая рекомендация (B12): 404, как несуществующая, и ничего не меняется
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("action", ["ACCEPTED", "DECLINED", "SNOOZE"])
async def test_other_users_recommendation_is_404_like_unknown(env, action):
    victim = uuid.uuid4()
    rid = env.db.add(user_id=victim)
    before = copy.deepcopy(env.db.rows)

    resp = await _respond(env, rid, action)
    unknown = await _respond(env, uuid.uuid4(), action)

    assert resp.status_code == 404, resp.text
    # Тот же ответ, что у несуществующей: существование не раскрывается.
    assert (resp.status_code, resp.content) == (unknown.status_code, unknown.content)
    assert env.db.rows == before
    _assert_no_side_effects(env)


@pytest.mark.parametrize(
    ("status", "expires_in"),
    [
        ("ACCEPTED", timedelta(hours=2)),  # иначе было бы 409
        ("PENDING", timedelta(seconds=-1)),  # иначе было бы 410
    ],
)
async def test_other_users_answered_or_expired_offer_does_not_leak_state(env, status, expires_in):
    rid = env.db.add(user_id=uuid.uuid4(), status=status, expires_in=expires_in)

    resp = await _respond(env, rid, "ACCEPTED")

    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"] == "recommendation not found"


async def test_owner_still_responds_after_foreign_attempt(env):
    rid = env.db.add()
    foreign = await env.client.post(
        f"/v1/mobile/recommendations/{rid}/respond",
        json={"action": "DECLINED"},
        headers=bearer(make_token(sub=str(uuid.uuid4()))),
    )
    assert foreign.status_code == 404, foreign.text

    resp = await _respond(env, rid, "ACCEPTED")

    assert resp.status_code == 200, resp.text
    assert env.db.rows[str(rid)]["response_status"] == "ACCEPTED"
    assert resp.json()["accepted_offer_key"] == f"accepted_offers:{env.owner}:5411"


# ---------------------------------------------------------------------------
# 409 — решение уже принято
# ---------------------------------------------------------------------------
async def test_reaccepting_paid_out_offer_returns_409_and_no_new_key(env):
    """Главный денежный сценарий B13: принял → купил (listener начислил и
    удалил ключ) → «принял» ещё раз. Ключ не должен появиться снова."""
    rid = env.db.add()
    first = await _respond(env, rid, "ACCEPTED")
    assert first.status_code == 200, first.text
    env.redis.store.clear()  # listener: начисление прошло, DEL accepted_offers:*

    again = await _respond(env, rid, "ACCEPTED")

    assert again.status_code == 409, again.text
    assert again.json()["detail"] == "recommendation already responded (status=ACCEPTED)"
    assert env.redis.store == {}
    assert len(env.producer.sent) == 1  # только от первого принятия


async def test_accept_after_decline_returns_409(env):
    rid = env.db.add()
    assert (await _respond(env, rid, "DECLINED")).status_code == 200

    resp = await _respond(env, rid, "ACCEPTED")

    assert resp.status_code == 409, resp.text
    assert "status=DECLINED" in resp.json()["detail"]
    assert env.db.rows[str(rid)]["response_status"] == "DECLINED"
    _assert_no_side_effects(env)


async def test_decline_after_accept_returns_409_and_keeps_accepted(env):
    rid = env.db.add()
    assert (await _respond(env, rid, "ACCEPTED")).status_code == 200

    resp = await _respond(env, rid, "DECLINED")

    assert resp.status_code == 409, resp.text
    assert "status=ACCEPTED" in resp.json()["detail"]
    assert env.db.rows[str(rid)]["response_status"] == "ACCEPTED"


async def test_snoozed_offer_can_be_accepted_once_before_it_resurfaces(env):
    """SNOOZE не терминален: «отложенный» оффер принимается и до повторного
    показа — ровно один раз. Срок SNOOZE — в самой строке (B52): его пишет
    тот же UPDATE, принятие его снимает."""
    rid = env.db.add()
    snoozed = await _respond(env, rid, "SNOOZE")
    assert snoozed.status_code == 200, snoozed.text
    due = env.db.now + timedelta(days=env.settings.snooze_days)
    assert env.db.rows[str(rid)]["snoozed_until"] == due
    assert datetime.fromisoformat(snoozed.json()["snooze_until"]) == due

    accept = await _respond(env, rid, "ACCEPTED")
    assert accept.status_code == 200, accept.text
    assert accept.json()["accepted_offer_key"] in env.redis.store
    assert env.db.rows[str(rid)]["response_status"] == "ACCEPTED"
    assert env.db.rows[str(rid)]["snoozed_until"] is None  # больше не всплывёт

    env.redis.store.clear()  # listener начислил кэшбэк и удалил ключ

    for action in ("ACCEPTED", "SNOOZE", "DECLINED"):
        again = await _respond(env, rid, action)
        assert again.status_code == 409, again.text
        assert again.json()["detail"] == "recommendation already responded (status=ACCEPTED)"
    assert env.redis.store == {}
    assert len(env.producer.sent) == 1


async def test_snoozed_offer_can_be_declined_and_decline_is_final(env):
    rid = env.db.add()
    assert (await _respond(env, rid, "SNOOZE")).status_code == 200

    decline = await _respond(env, rid, "DECLINED")
    assert decline.status_code == 200, decline.text

    accept = await _respond(env, rid, "ACCEPTED")
    assert accept.status_code == 409, accept.text
    assert "status=DECLINED" in accept.json()["detail"]
    assert env.redis.store == {}
    assert env.producer.sent == []


async def test_snooze_survives_without_any_in_process_job(env):
    """Срок SNOOZE — только в строке: ни задач, ни состояния процесса. Повторный
    «отложить» переносит срок; после него оффер принимается как обычно."""
    rid = env.db.add()
    assert (await _respond(env, rid, "SNOOZE")).status_code == 200
    env.db.now += timedelta(hours=1)
    again = await _respond(env, rid, "SNOOZE")
    assert again.status_code == 200, again.text
    assert env.db.rows[str(rid)]["snoozed_until"] == (
        env.db.now + timedelta(days=env.settings.snooze_days)
    )

    later = await _respond(env, rid, "ACCEPTED")
    assert later.status_code == 200, later.text
    assert later.json()["accepted_offer_key"] in env.redis.store


async def test_snoozed_offer_that_expired_returns_410(env):
    rid = env.db.add(status="SNOOZE", expires_in=timedelta(seconds=-1))

    resp = await _respond(env, rid, "ACCEPTED")

    assert resp.status_code == 410, resp.text
    assert env.db.rows[str(rid)]["response_status"] == "SNOOZE"
    _assert_no_side_effects(env)


# ---------------------------------------------------------------------------
# 410 — оффер истёк
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("action", ["ACCEPTED", "DECLINED", "SNOOZE"])
async def test_expired_pending_offer_returns_410_without_side_effects(env, action):
    rid = env.db.add(expires_in=timedelta(seconds=-1))

    resp = await _respond(env, rid, action)

    assert resp.status_code == 410, resp.text
    assert resp.json()["detail"] == "recommendation expired"
    row = env.db.rows[str(rid)]
    assert row["response_status"] == "PENDING"
    assert row["responded_at"] is None
    _assert_no_side_effects(env)


async def test_offer_expiring_exactly_now_is_gone(env):
    rid = env.db.add(expires_in=timedelta(0))

    resp = await _respond(env, rid, "ACCEPTED")

    assert resp.status_code == 410, resp.text
    _assert_no_side_effects(env)


async def test_offer_marked_expired_returns_410(env):
    rid = env.db.add(status="EXPIRED", expires_in=timedelta(days=1))

    resp = await _respond(env, rid, "ACCEPTED")

    assert resp.status_code == 410, resp.text
    _assert_no_side_effects(env)


async def test_offer_without_expires_at_is_not_activated(env):
    """expires_at NOT NULL в схеме; если NULL всё же попал — fail-closed."""
    rid = env.db.add(expires_in=None)

    resp = await _respond(env, rid, "ACCEPTED")

    assert resp.status_code == 410, resp.text
    _assert_no_side_effects(env)


def _state(
    response_status: str,
    *,
    expired: bool,
    category_taken: bool = False,
    not_offered: bool = False,
):
    return SimpleNamespace(
        response_status=response_status,
        expired=expired,
        category_taken=category_taken,
        not_offered=not_offered,
    )


@pytest.mark.parametrize(
    ("current", "code", "detail"),
    [
        (
            _state("PENDING", expired=False, category_taken=True),
            409,
            "another accepted offer in this category is still active",
        ),
        # Бюджет дошёл до запаса, кампанию остановили — обещать уже нечего.
        (
            _state("PENDING", expired=False, not_offered=True),
            409,
            "the campaign of this offer is not available now",
        ),
        (None, 404, "recommendation not found"),
        (_state("PENDING", expired=True), 410, "recommendation expired"),
        (_state("EXPIRED", expired=False), 410, "recommendation expired"),
        # UPDATE не прошёл, а оффер открыт (PENDING/SNOOZE) и не истёк — строку
        # изменили между UPDATE и SELECT: конфликт, повтор получит итоговый ответ.
        (_state("PENDING", expired=False), 409, "recommendation changed concurrently, retry"),
        (_state("SNOOZE", expired=True), 410, "recommendation expired"),
        (_state("SNOOZE", expired=False), 409, "recommendation changed concurrently, retry"),
        (
            _state("ACCEPTED", expired=True),
            409,
            "recommendation already responded (status=ACCEPTED)",
        ),
        (
            _state("DECLINED", expired=False),
            409,
            "recommendation already responded (status=DECLINED)",
        ),
    ],
)
def test_rejection_maps_current_state_to_status_code(current, code, detail):
    exc = mobile._respond_rejection(current)
    assert (exc.status_code, exc.detail) == (code, detail)


# ---------------------------------------------------------------------------
# Сбои Redis / Kafka / COMMIT
# ---------------------------------------------------------------------------
async def test_kafka_failure_after_commit_keeps_accept(env):
    async def broken_send(*args, **kwargs):
        raise ConnectionError("kafka unavailable")

    env.producer.send = broken_send
    rid = env.db.add()

    resp = await _respond(env, rid, "ACCEPTED")

    assert resp.status_code == 200, resp.text
    assert resp.json()["accepted_offer_key"] in env.redis.store
    assert env.db.rows[str(rid)]["response_status"] == "ACCEPTED"


async def test_redis_unavailable_rolls_back_transition_so_retry_succeeds(env):
    rid = env.db.add()
    env.redis.fail_write = True

    resp = await _respond(env, rid, "ACCEPTED")

    assert resp.status_code == 503, resp.text
    assert env.db.rows[str(rid)]["response_status"] == "PENDING"
    assert env.redis.offer_keys() == {}
    assert env.producer.sent == []

    env.redis.fail_write = False
    retry = await _respond(env, rid, "ACCEPTED")
    assert retry.status_code == 200, retry.text
    assert retry.json()["accepted_offer_key"] in env.redis.store


async def test_lost_write_reply_leaves_no_key_and_retry_pays_once(env):
    """Redis применил запись, а ответ потерян (тайм-аут): 503 и откат.
    Ключ от этой попытки не должен пережить откат — иначе покупка оплачивается
    по непринятому офферу, а повтор после 503 создаёт второй ключ (две выплаты
    по одному офферу)."""
    rid = env.db.add()
    env.redis.lose_write_reply = True

    resp = await _respond(env, rid, "ACCEPTED")

    assert resp.status_code == 503, resp.text
    assert resp.json()["detail"] == "offer activation is temporarily unavailable, retry"
    assert env.db.rows[str(rid)]["response_status"] == "PENDING"
    assert env.redis.offer_keys() == {}  # покупке сейчас платить не за что
    assert env.producer.sent == []

    env.redis.lose_write_reply = False
    retry = await _respond(env, rid, "ACCEPTED")
    assert retry.status_code == 200, retry.text
    key = retry.json()["accepted_offer_key"]
    assert list(env.redis.offer_keys()) == [key]
    assert env.db.rows[str(rid)]["response_status"] == "ACCEPTED"
    assert len(env.producer.sent) == 1


async def test_failed_activation_keeps_other_offer_key_for_same_mcc(env):
    """Откат снимает только ключ своей попытки (compare-and-delete): ключ
    другого принятого оффера на тот же user×MCC не трогается."""
    rid = env.db.add()
    row = env.db.rows[str(rid)]
    key = f"accepted_offers:{row['user_id']}:5411"
    other = json.dumps({"campaign_id": str(uuid.uuid4()), "recommendation_id": str(uuid.uuid4())})
    env.redis.store[key] = other
    env.redis.fail_write = True

    resp = await _respond(env, rid, "ACCEPTED")

    assert resp.status_code == 503, resp.text
    assert env.redis.offer_keys() == {key: other}


async def test_stalled_write_is_time_bounded_and_late_arrival_is_fenced(env, monkeypatch):
    """Redis «тормозит»: запись висит, пока открыта транзакция под row-lock.
    Ожидание ограничено, клиент получает 503, а запись, дошедшая до Redis
    уже после отката, ключ не создаёт."""
    monkeypatch.setattr(mobile, "_REDIS_OP_TIMEOUT_S", 0.05, raising=False)
    rid = env.db.add()
    env.redis.stall_write = True

    started = time.monotonic()
    resp = await asyncio.wait_for(_respond(env, rid, "ACCEPTED"), timeout=5)
    elapsed = time.monotonic() - started

    assert resp.status_code == 503, resp.text
    assert elapsed < 2
    assert env.db.rows[str(rid)]["response_status"] == "PENDING"

    env.redis.stall_write = False
    env.redis.deliver_stalled_writes()  # запись всё-таки дошла до Redis
    assert env.redis.offer_keys() == {}


async def test_cancelled_request_after_write_removes_key(env):
    """Запрос отменён (клиент оборвал соединение, воркер остановился) после
    того, как Redis применил запись, но до COMMIT: переход откатится, ключ
    тоже должен быть снят."""
    rid = env.db.add()
    env.redis.hang_after_write = True

    task = asyncio.ensure_future(_respond(env, rid, "ACCEPTED"))
    for _ in range(200):
        if env.redis.offer_keys():
            break
        await asyncio.sleep(0.005)
    assert env.redis.offer_keys(), "запись ключа не началась"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)  # дать фоновому аннулированию завершиться

    assert env.db.rows[str(rid)]["response_status"] == "PENDING"
    assert env.redis.offer_keys() == {}


async def test_commit_failure_after_write_removes_key(env):
    rid = env.db.add()
    env.db.fail_commit = True

    resp = await _respond(env, rid, "ACCEPTED")

    assert resp.status_code == 500
    assert env.db.rows[str(rid)]["response_status"] == "PENDING"
    assert env.redis.offer_keys() == {}
    assert env.producer.sent == []
    assert all(row["snoozed_until"] is None for row in env.db.rows.values())


async def test_void_failure_is_logged_not_raised(env):
    """Аннулирование — best-effort: его сбой не меняет ответ клиенту (503)."""
    rid = env.db.add()
    env.redis.lose_write_reply = True
    env.redis.fail_void = True

    resp = await _respond(env, rid, "ACCEPTED")

    assert resp.status_code == 503, resp.text
    assert env.db.rows[str(rid)]["response_status"] == "PENDING"
