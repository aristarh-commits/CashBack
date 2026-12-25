"""app.dlq: what is asked for, what is done, what stays. The topic, the
registry and the ledger are real in tests/integration/test_listener_kafka.py."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from app import dlq
from app.config import Settings
from app.listener import PermanentMessageError

TS = 1_766_400_000_123
BY = "ivanov"


class FakeListener:
    """``results``: value → outcome, or the exception ``process`` raises."""

    def __init__(self, results: dict[bytes, Any]) -> None:
        self.results = results
        self.processed: list[bytes] = []
        self.topics: list[str] = []

    async def process(self, topic: str, value: bytes) -> str:
        self.processed.append(value)
        self.topics.append(topic)
        result = self.results[value]
        if isinstance(result, Exception):
            raise result
        return result

    async def decode(self, value: bytes) -> dict:
        result = self.results[value]
        if isinstance(result, Exception):
            raise result
        event = {"transaction_id": value.decode(), "amount": "10.00"}
        return event | ({"refund_id": "rf-1"} if value == b"tx-back" else {})


class Letters(dlq.DeadLetters):
    """Remembers what it would write to ``dead_letters_closed``."""

    def __init__(self, results: dict[bytes, Any]) -> None:
        self.fake = FakeListener(results)
        super().__init__(Settings(), None, self.fake)  # type: ignore[arg-type]
        self.closed: list[tuple] = []
        self.failed: list[tuple] = []

    async def _close(self, record: Any, outcome: str, reason: Any = None, by: Any = None) -> None:
        assert by == BY
        self.closed.append((dlq._id(record), outcome, reason))

    async def _failed(self, record: Any, by: str, error: str) -> None:
        assert by == BY
        self.failed.append((dlq.letter_id(record), error))


def record(offset: int, value: bytes, **headers: str) -> Any:
    return SimpleNamespace(
        partition=0,
        offset=offset,
        timestamp=TS,
        value=value,
        headers=[(k.replace("_", "."), v.encode()) for k, v in headers.items()],
    )


async def test_replay_closes_what_was_processed_and_leaves_what_failed(capsys):
    letters = Letters({b"a": "accrued", b"b": PermanentMessageError("bad date"), b"c": "no_offer"})
    records = [record(1, b"a"), record(2, b"b"), record(3, b"c")]

    assert await letters.replay(records, None, BY) == 1

    assert letters.closed == [("0:1", "accrued", None), ("0:3", "no_offer", None)]
    out = capsys.readouterr().out
    assert "0:2: не обработано — PermanentMessageError: bad date" in out
    assert "Обработано: 2, осталось отложенных: 1" in out


async def test_replay_tells_a_refund_from_a_purchase_by_its_topic(capsys):
    letters = Letters({b"tx-1": "accrued", b"tx-back": "refund_applied"})
    records = [
        record(1, b"tx-1", dlq_source_topic="transactions.raw"),
        record(2, b"tx-back", dlq_source_topic="transactions.refunds"),
    ]
    assert await letters.replay(records, None, BY) == 0
    assert letters.fake.topics == ["transactions.raw", "transactions.refunds"]
    await letters.show(records)
    out = capsys.readouterr().out
    assert "refund_id=rf-1  transaction_id=tx-back" in out
    assert "transaction_id=tx-1  user_id=" in out


async def test_replay_stops_at_an_outage(capsys):
    letters = Letters({b"a": "accrued", b"b": ConnectionError("registry down"), b"c": "accrued"})
    records = [record(1, b"a"), record(2, b"b"), record(3, b"c")]

    assert await letters.replay(records, None, BY) == 1

    assert letters.fake.processed == [b"a", b"b"]
    assert "временный сбой" in capsys.readouterr().out
    assert letters.failed == []  # not about the message: nothing to journal


async def test_replay_goes_on_after_an_unexpected_failure(capsys):
    """The bug is still there for one purchase; the others are fine."""
    letters = Letters({b"a": RuntimeError("bug"), b"b": "accrued"})

    assert await letters.replay([record(1, b"a"), record(2, b"b")], None, BY) == 1

    assert letters.closed == [("0:2", "accrued", None)]
    assert letters.failed == [(f"0:1@{TS}", "RuntimeError: bug")]
    out = capsys.readouterr().out
    assert "0:1: не обработано — RuntimeError: bug" in out and "временный сбой" not in out


async def test_replay_takes_only_the_chosen_ones_once(capsys):
    letters = Letters({b"a": "accrued", b"b": "accrued"})
    records = [record(1, b"a"), record(2, b"b")]

    assert await letters.replay(records, ["0:2", "0:2"], BY) == 0
    assert letters.closed == [("0:2", "accrued", None)]
    assert await letters.replay(records, ["0:9"], BY) == 1
    assert "0:9: нет среди отложенных" in capsys.readouterr().out
    assert letters.fake.processed == [b"b"]


async def test_close_records_the_reason_and_processes_nothing():
    letters = Letters({b"a": "accrued"})
    assert await letters.close([record(1, b"a")], ["0:1"], "мусор", BY) == 0
    assert letters.closed == [("0:1", "dismissed", "мусор")]
    assert letters.fake.processed == []


async def test_list_shows_the_cause_and_the_purchase_if_it_can_be_read(capsys):
    letters = Letters(
        {b"tx-1": "accrued", b"junk": PermanentMessageError("x"), b"down": ConnectionError("no")}
    )
    source = {"dlq_source_topic": "transactions.raw", "dlq_source_partition": "2"}
    records = [
        record(1, b"tx-1", dlq_error="DataError: 22003", dlq_source_offset="418", **source),
        record(2, b"junk", dlq_error="not in wire format"),
        record(3, b"down", dlq_error="e3"),
        record(4, b"down", dlq_error="e4"),
    ]
    assert await letters.show(records) == 0
    out = capsys.readouterr().out
    assert "transactions.raw[2]@418" in out and "DataError: 22003" in out
    assert "transaction_id=tx-1" in out
    assert "0:2  2025-12-22 10:40:00+0000  ?[?]@?" in out
    # The registry is down: said once, the rest is listed all the same.
    assert out.count("содержимое не прочитать") == 1 and "    e4" in out
    assert out.endswith("Отложенных сообщений: 4\n")


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["replay", "--by", BY],
        ["replay", "--all", "0:1", "--by", BY],
        ["replay", "--all"],
        ["close", "0:1", "--by", BY],
        ["close", "0:1", "--reason", " ", "--by", BY],
        ["close", "--reason", "r", "--by", BY],
        ["close", "0:1", "--reason", "r"],
    ],
)
def test_ambiguous_commands_are_refused(argv):
    with pytest.raises(SystemExit) as exc:
        dlq.parse_args(argv)
    assert exc.value.code == 2
