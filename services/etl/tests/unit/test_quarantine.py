"""Карантин ETL: что возвращается в загрузку, что остаётся и с какой причиной."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import structlog
from app import operations, quarantine
from app.jsonl import write_jsonl
from app.kafka_consumer import UndecodableMessageError
from app.quarantine import Replayer

from tests.unit.fakes import FakeClickHouse

DAY = "dt=2026-12-20"
BY = ("--by", "ivanov")


def _record(**overrides) -> dict:
    return {
        "transaction_id": f"tx-{uuid.uuid4()}",
        "user_id": str(uuid.uuid4()),
        "mcc_code": "5411",
        "amount": "1234.56",
        "currency": "RUB",
        "transaction_date": (datetime.now(UTC) - timedelta(days=3)).isoformat(),
        "channel": "POS",
        **overrides,
    }


def _rejected(record: dict, rule: str = "R3_mcc_iso18245") -> dict:
    return {"rule": rule, "reason": "не прошла", "record": record}


def _file(staging: Path, name: str, *entries: dict, day: str = DAY) -> Path:
    (staging / day).mkdir(parents=True, exist_ok=True)
    return write_jsonl(staging / day / name, list(entries))


def _resolutions(path: Path) -> list[str]:
    return [e["resolution"] for e in quarantine.read(path.with_name(f"resolved_{path.name}"))]


def _no_decode(_entry: dict) -> dict:
    raise AssertionError("в файле нет сообщений Kafka")


def _without_recent_ids(query):
    def wrapped(sql: str, parameters=None):
        return SimpleNamespace(result_rows=[]) if "inserted_at" in sql else query(sql, parameters)

    return wrapped


class Journal(list):
    """Что команда записала бы в журнал «Операций»."""

    def __call__(self, *row) -> None:
        self.append(row)


@pytest.fixture
def journal() -> Journal:
    return Journal()


@pytest.fixture(autouse=True)
def _restore_logging():
    yield
    structlog.reset_defaults()  # main() направляет журнал в stderr


@pytest.fixture
def ch() -> FakeClickHouse:
    return FakeClickHouse()


def test_valid_again_records_are_loaded_and_the_rest_stays_with_a_new_reason(ch, tmp_path):
    good, bad = _record(), _record(amount="1,500.00")
    path = _file(tmp_path, "rejected_a.jsonl", _rejected(good), _rejected(bad))

    assert Replayer(ch, _no_decode).replay(path) == {
        "loaded": 1,
        "known": 0,
        "no_consent": 0,
        "kept": 1,
    }

    assert ch.raw_ids() == [good["transaction_id"]]
    [left] = quarantine.read(path)
    assert left["record"] == bad
    assert left["rule"] == "R2_amount_range" and "1,500.00" in left["reason"]
    assert _resolutions(path) == ["loaded"]


def test_purchase_already_loaded_is_not_inserted_again(ch, tmp_path, monkeypatch):
    record = _record()
    first = _file(tmp_path, "rejected_a.jsonl", _rejected(record))
    second = _file(tmp_path, "rejected_b.jsonl", _rejected(record))
    third = _file(tmp_path, "rejected_c.jsonl", _rejected(record))

    replayer = Replayer(ch, _no_decode)
    assert replayer.replay(first) == {"loaded": 1, "known": 0, "no_consent": 0, "kept": 0}
    assert replayer.replay(second) == {"loaded": 0, "known": 1, "no_consent": 0, "kept": 0}
    # Другой запуск команды: проверка «за 24 часа» покупку уже не помнит, и
    # вторую вставку предотвращает загрузчик.
    monkeypatch.setattr(ch, "query", _without_recent_ids(ch.query))
    assert Replayer(ch, _no_decode).replay(third) == {
        "loaded": 0,
        "known": 1,
        "no_consent": 0,
        "kept": 0,
    }
    assert ch.raw_ids() == [record["transaction_id"]]
    assert not list(tmp_path.glob("dt=*/rejected_*"))


def test_purchase_without_consent_is_settled_but_not_stored(ch, tmp_path):
    ours, foreign, broken = _record(), _record(), _record(amount="1,500.00")
    ch.consented = {ours["user_id"]}
    path = _file(tmp_path, "rejected_a.jsonl", *map(_rejected, (ours, foreign)))
    result = Replayer(ch, _no_decode).replay(path)
    assert result == {"loaded": 1, "known": 0, "no_consent": 1, "kept": 0}
    assert quarantine.replayed(result) == (
        "DONE",
        "загружено 1, уже были загружены 0, без согласия клиента 1",
    )
    assert ch.raw_ids() == [ours["transaction_id"]]
    assert _resolutions(path) == ["loaded", "no_consent"]

    # Ни одной годной записи: прошлый файл на итог не влияет.
    second = _file(tmp_path, "rejected_b.jsonl", _rejected(broken))
    assert Replayer(ch, _no_decode).replay(second)["no_consent"] == 0


def test_dead_letters_are_decoded_again(ch, tmp_path):
    record, incomplete = _record(), _record(channel=None)
    known = {"good": record, "incomplete": incomplete}

    def decode(entry: dict) -> dict:
        if entry["value"] not in known:
            raise UndecodableMessageError("unknown schema id: 42")
        return known[entry["value"]]

    path = _file(
        tmp_path,
        "dead_letter_a.jsonl",
        *(
            {"offset": i, "value": v, "error": "old"}
            for i, v in enumerate(["good", "junk", *known])
        ),
    )
    # Второй "good" — то же сообщение, перечитанное после сбоя загрузки.
    assert Replayer(ch, decode).replay(path) == {
        "loaded": 1,
        "known": 1,
        "no_consent": 0,
        "kept": 2,
    }

    assert ch.raw_ids() == [record["transaction_id"]]
    left = {e["offset"]: e["error"] for e in quarantine.read(path)}
    assert left == {
        1: "UndecodableMessageError: unknown schema id: 42",
        3: "R1_not_null: required field 'channel' is null/empty",
    }


def test_rows_clickhouse_refuses_again_stay(ch, tmp_path, monkeypatch):
    # Проверки пропускают, ClickHouse — нет: сюда и попадают такие строки.
    monkeypatch.setattr("app.validator.DataValidator._check_mcc", staticmethod(lambda _r: None))
    good, bad = _record(), _record(mcc_code="54111")
    path = _file(
        tmp_path,
        "ch_rejected_a.jsonl",
        {"record": bad, "code": 1, "error": "старая причина"},
        {"record": good, "code": 1, "error": "старая причина"},
    )
    assert Replayer(ch, _no_decode).replay(path) == {
        "loaded": 1,
        "known": 0,
        "no_consent": 0,
        "kept": 1,
    }

    assert ch.raw_ids() == [good["transaction_id"]]
    [left] = quarantine.read(path)
    assert left["record"] == bad and left["code"] != 1 and left["error"] != "старая причина"


def test_records_of_different_schema_versions_load_from_one_file(ch, tmp_path):
    old, new = _record(), _record(merchant_id="M-1")
    path = _file(tmp_path, "rejected_a.jsonl", _rejected(old), _rejected(new))
    Replayer(ch, _no_decode).replay(path)
    assert {r["transaction_id"]: r.get("merchant_id") for r in ch.raw} == {
        old["transaction_id"]: None,
        new["transaction_id"]: "M-1",
    }


def test_outage_leaves_the_file_as_it_was(ch, tmp_path, journal, capsys):
    path = _file(tmp_path, "rejected_a.jsonl", _rejected(_record()))
    untouched = _file(tmp_path, "rejected_b.jsonl", _rejected(_record()))
    before = path.read_bytes()
    ch.fail_next_inserts = 1

    assert quarantine.replay(tmp_path, None, Replayer(ch, _no_decode), journal) == 1

    assert path.read_bytes() == before and untouched.exists()
    assert not list(tmp_path.glob("dt=*/resolved_*"))
    assert "файл не изменён" in capsys.readouterr().out
    [(action, file, status, result, _why)] = journal
    assert (action, file, status) == ("retry", f"{DAY}/rejected_a.jsonl", "FAILED")
    assert result.startswith("не выполнено — ")
    # Сбой прошёл — те же файлы загружаются.
    assert quarantine.replay(tmp_path, None, Replayer(ch, _no_decode), journal) == 0
    assert len(ch.raw_ids()) == 2 and quarantine.files(tmp_path) == []


def test_replay_takes_only_the_chosen_files(ch, tmp_path, journal, capsys):
    chosen, other = _record(), _record()
    _file(tmp_path, "rejected_a.jsonl", _rejected(chosen))
    left = _file(tmp_path, "rejected_b.jsonl", _rejected(other))

    names = [f"{DAY}/rejected_a.jsonl", f"{DAY}/rejected_x.jsonl"]
    assert quarantine.replay(tmp_path, names, Replayer(ch, _no_decode), journal) == 1

    assert ch.raw_ids() == [chosen["transaction_id"]] and left.exists()
    assert "rejected_x.jsonl: нет в карантине" in capsys.readouterr().out
    assert journal == [("retry", names[0], "DONE", "загружено 1, уже были загружены 0", None)]


def test_close_keeps_the_records_with_the_reason(tmp_path, journal, capsys):
    path = _file(tmp_path, "rejected_a.jsonl", _rejected(_record()), _rejected(_record()))
    # Прерванная раньше команда уже перенесла одну запись.
    _file(tmp_path, "resolved_rejected_a.jsonl", {"resolution": "loaded"})

    assert (
        quarantine.close(tmp_path, [f"{DAY}/rejected_a.jsonl"], "источник пришлёт заново", journal)
        == 0
    )

    assert not path.exists()
    assert _resolutions(path) == ["loaded", *["dismissed: источник пришлёт заново"] * 2]
    name, why = f"{DAY}/rejected_a.jsonl", "источник пришлёт заново"
    assert journal == [("close", name, "DONE", "закрыто записей: 2", why)]
    quarantine.show(tmp_path)
    assert "Записей в карантине: 0" in capsys.readouterr().out


def test_a_mistaken_close_is_undone_and_an_interrupted_one_repeats_safely(tmp_path):
    entries = [_rejected(_record()), _rejected(_record())]
    path = _file(tmp_path, "rejected_a.jsonl", *entries)
    archive = _file(tmp_path, "resolved_rejected_a.jsonl", {"resolution": "loaded"})
    name = f"{DAY}/{path.name}"

    assert operations._close(path, "не тот файл") == ("DONE", "закрыто записей: 2")
    assert operations._gone(tmp_path, name) == ("DONE", "файл уже разобран")
    closed = archive.read_text(encoding="utf-8")
    assert operations._reopen(tmp_path, name) == ("DONE", "возвращено записей: 2")
    assert quarantine.read(path) == entries  # без пометок архива
    assert _resolutions(path) == ["loaded"]

    # Запуск прервался: записи уже вернулись, а архив ещё прежний.
    archive.write_text(closed, encoding="utf-8")
    assert operations._reopen(tmp_path, name) == ("DONE", "возвращено записей: 2")
    assert quarantine.read(path) == entries and _resolutions(path) == ["loaded"]
    assert operations._reopen(tmp_path, name) == ("DONE", "файл уже в карантине")


def test_nothing_to_undo_is_a_failure_with_the_reason(tmp_path):
    archive = _file(tmp_path, "resolved_rejected_a.jsonl", {"resolution": "duplicate"})
    name = f"{DAY}/rejected_a.jsonl"
    status, why = operations._reopen(tmp_path, name)
    assert status == "FAILED" and "закрытых без загрузки" in why and archive.exists()
    # Записи только закрытые: после возврата архива не остаётся.
    only = _file(tmp_path, "resolved_rejected_b.jsonl", {"resolution": "dismissed: x", "rule": "R"})
    assert quarantine.reopen(only) == 1 and not only.exists()
    # Архив старше срока хранения удаляет очистка staging.
    assert operations._reopen(tmp_path, f"{DAY}/rejected_c.jsonl") == (
        "FAILED",
        "файл уже удалён, вернуть нечего",
    )
    assert operations._gone(tmp_path, f"{DAY}/rejected_c.jsonl")[0] == "FAILED"


def test_list_groups_reasons_oldest_file_first(tmp_path, capsys):
    _file(tmp_path, "rejected_b.jsonl", _rejected(_record()), day="dt=2026-12-21")
    _file(
        tmp_path,
        "rejected_a.jsonl",
        _rejected(_record()),
        *(
            {"rule": quarantine.DUPLICATE_RULE, "reason": f"duplicate {i}", "record": _record()}
            for i in range(3)
        ),
    )
    _file(tmp_path, "dead_letter_a.jsonl", *({"error": f"e{i}\nстек"} for i in range(7)))
    (tmp_path / DAY / "batch_a.parquet").touch()
    (tmp_path / DAY / "manifest_a.json").touch()

    assert quarantine.show(tmp_path) == 0
    out = capsys.readouterr().out.splitlines()
    assert [line for line in out if line.startswith("dt=")] == [
        f"{DAY}/dead_letter_a.jsonl  записей: 7",
        f"{DAY}/rejected_a.jsonl  записей: 4",
        "dt=2026-12-21/rejected_b.jsonl  записей: 1",
    ]
    assert "    1 × e0" in out and "    … и ещё причин: 2" in out
    assert "    3 × R5_deduplication: повторная доставка, replay её закроет" in out
    assert out[-1] == "Записей в карантине: 12"


def test_repeated_deliveries_do_not_count_as_open(tmp_path):
    duplicate = {"rule": quarantine.DUPLICATE_RULE, "reason": "duplicate", "record": _record()}
    _file(tmp_path, "rejected_a.jsonl", _rejected(_record()), duplicate, duplicate)
    _file(tmp_path, "rejected_b.jsonl", _rejected(_record()), day="dt=2026-12-21")
    _file(tmp_path, "ch_rejected_a.jsonl", {"code": 6, "error": "e", "record": _record()})
    _file(tmp_path, "resolved_rejected_a.jsonl", _rejected(_record()))

    found = quarantine.open_files(tmp_path)
    assert [(f["file"], f["kind"], f["entries"]) for f in found] == [
        (f"{DAY}/ch_rejected_a.jsonl", "ch_rejected", 1),
        (f"{DAY}/rejected_a.jsonl", "rejected", 1),
        ("dt=2026-12-21/rejected_b.jsonl", "rejected", 1),
    ]
    assert found[1]["reasons"] == [{"text": "R3_mcc_iso18245: не прошла", "count": 1}]
    counts = quarantine.count_by_kind(found)
    assert counts == {"dead_letter": 0, "rejected": 2, "ch_rejected": 1}


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["replay", *BY],
        ["replay", "--all", "f", *BY],
        ["replay", "--all"],
        ["close", "f", *BY],
        ["close", "f", "--reason", " ", *BY],
        ["close", "--reason", "r", *BY],
        ["close", "f", "--reason", "r"],
        ["close", "f", "--reason", "r", "--by", " "],
        ["close", "f", "--reason", "r", "--by", "x" * 201],
    ],
)
def test_ambiguous_commands_are_refused(argv):
    with pytest.raises(SystemExit) as exc:
        quarantine.parse_args(argv)
    assert exc.value.code == 2


def test_main_lists_and_closes_without_any_service(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("STAGING_DIR", str(tmp_path))
    monkeypatch.setenv("POSTGRES_DSN", "postgresql://cashback@127.0.0.1:1/cashback")
    path = _file(tmp_path, "rejected_a.jsonl", _rejected(_record()))
    assert quarantine.main(["list"]) == 0
    assert quarantine.main(["close", f"{DAY}/{path.name}", "--reason", "мусор", *BY]) == 0
    assert quarantine.main(["close", f"{DAY}/{path.name}", "--reason", "мусор", *BY]) == 1
    assert json.loads(path.with_name(f"resolved_{path.name}").read_text())["resolved_at"]
    out = capsys.readouterr().out
    assert "Записей в карантине: 1" in out
    # Записи разобраны, хотя Postgres недоступен: отстал только алерт.
    assert "Алерт обновит следующий запуск DAG'а: OperationalError" in out
    assert "в журнал «Операций» не записано — OperationalError" in out
