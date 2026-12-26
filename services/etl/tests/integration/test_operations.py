"""Страница «Операции»: просьбы о карантине ETL — на настоящих Postgres
(миграции до head) и ClickHouse, задачей DAG'а ``cashback_operations``."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app import operations, quarantine
from app import settings as settings_mod
from app.settings import Settings

from tests.dag_runner import load_dag, run
from tests.integration.test_real_pipeline import (  # noqa: F401
    CH_HOST,
    CH_PASSWORD,
    CH_PORT,
    CH_USER,
    CUSTOMERS,
    ch,
)
from tests.integration.test_reconcile import migrated_template, pytestmark, world  # noqa: F401

DAY = "dt=2026-12-20"


def _record(**overrides) -> dict:
    return {
        "transaction_id": f"tx-{uuid.uuid4()}",
        "user_id": CUSTOMERS[0],
        "mcc_code": "5411",
        "amount": "100.00",
        "currency": "RUB",
        "transaction_date": (datetime.now(UTC) - timedelta(days=3)).isoformat(),
        "channel": "POS",
        **overrides,
    }


class Desk:
    """Том ETL, очередь и то, что видит страница."""

    def __init__(self, world, cfg: Settings, tmp_path) -> None:  # noqa: F811
        self.world, self.cfg, self.staging = world, cfg, tmp_path

    def file(self, name: str, *records: dict) -> str:
        path = self.staging / DAY / name
        path.parent.mkdir(exist_ok=True)
        lines = [json.dumps({"rule": "R3", "reason": "нет", "record": r}) for r in records]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        quarantine.report(self.staging, self.world.dsn)
        return f"{DAY}/{name}"

    def ask(
        self,
        target: str,
        why: str | None = None,
        object_: str = "quarantine",
        action: str | None = None,
    ) -> str:
        [(request_id,)] = self.world.sql(
            "INSERT INTO operation_requests (object, action, target, reason, requested_by_email) "
            "VALUES (%s, %s, %s, %s, 'admin@example.com') RETURNING request_id::text",
            object_,
            action or ("close" if why else "retry"),
            target,
            why,
        )
        return request_id

    def answer(self, request_id: str) -> tuple[str, str | None]:
        [row] = self.world.sql(
            "SELECT status, result FROM operation_requests WHERE request_id = %s", request_id
        )
        return row

    def listed(self) -> list[str]:
        return [f for (f,) in self.world.sql("SELECT file FROM etl_quarantine_files ORDER BY 1")]

    def loaded(self) -> set[str]:
        rows = self.world.ch.query("SELECT transaction_id FROM transactions_raw").result_rows
        return {tx for (tx,) in rows}


@pytest.fixture
def desk(world, ch, tmp_path):  # noqa: F811
    cfg = Settings(
        clickhouse_host=CH_HOST,
        clickhouse_http_port=CH_PORT,
        clickhouse_user=CH_USER,
        clickhouse_password=CH_PASSWORD,
        clickhouse_db=ch.database,
        schema_registry_url="http://127.0.0.1:1",
        staging_dir=str(tmp_path),
        postgres_dsn=world.dsn,
    )
    return Desk(world, cfg, tmp_path)


def test_the_dag_executes_what_was_asked_for(desk, monkeypatch):
    fixed, bad, unwanted = _record(), _record(mcc_code="54111"), _record()
    foreign = desk.file("rejected_e.jsonl", _record(user_id=str(uuid.uuid4())))
    replayed = desk.file("rejected_a.jsonl", fixed)
    mixed = desk.file("rejected_b.jsonl", bad, fixed)
    closed = desk.file("rejected_c.jsonl", unwanted)
    left = desk.file("rejected_d.jsonl", _record())
    asked = [desk.ask(replayed), desk.ask(mixed), desk.ask(closed, "источник пришлёт заново")]
    asked.append(desk.ask(foreign))
    other = desk.ask("tx-1", object_="unpaid")

    monkeypatch.setattr(settings_mod, "get_settings", lambda: desk.cfg)
    results, failed = run(load_dag(monkeypatch, "cashback_operations"), {})

    assert not failed and results["execute_requests"] == {"DONE": 3, "FAILED": 1}
    assert [desk.answer(r) for r in asked] == [
        ("DONE", "загружено 1, уже были загружены 0"),
        ("FAILED", "загружено 0, уже были загружены 1, не прошли снова 1"),
        ("DONE", "закрыто записей: 1"),
        ("DONE", "загружено 0, уже были загружены 0, без согласия клиента 1"),
    ]
    assert desk.answer(other) == ("PENDING", None)
    assert desk.loaded() == {fixed["transaction_id"]}
    assert desk.listed() == [mixed, left]
    [entry] = quarantine.read(desk.staging / DAY / "resolved_rejected_c.jsonl")
    assert entry["resolution"] == "dismissed: источник пришлёт заново"
    assert operations.execute(desk.cfg) == {"DONE": 0, "FAILED": 0}


def test_a_closed_file_comes_back_as_it_was(desk):
    """Закрыли по ошибке: записи возвращаются, и их можно загрузить."""
    fixed, bad = _record(), _record(mcc_code="54111")
    name = desk.file("rejected_a.jsonl", fixed, bad)
    path = desk.staging / name
    desk.ask(name)
    operations.execute(desk.cfg)  # fixed загружена и остаётся в архиве
    before = path.read_text(encoding="utf-8")
    desk.ask(name, "не тот файл")
    assert operations.execute(desk.cfg) == {"DONE": 1, "FAILED": 0} and desk.listed() == []

    returned = desk.ask(name, action="reopen")
    assert operations.execute(desk.cfg) == {"DONE": 1, "FAILED": 0}
    assert desk.answer(returned) == ("DONE", "возвращено записей: 1")
    assert desk.listed() == [name] and path.read_text(encoding="utf-8") == before
    [archived] = quarantine.read(path.with_name(f"resolved_{path.name}"))
    assert archived["resolution"] == "loaded"

    # Повтор (прерванный запуск) ничего не удваивает.
    again = desk.ask(name, action="reopen")
    assert operations.execute(desk.cfg) == {"DONE": 1, "FAILED": 0}
    assert desk.answer(again) == ("DONE", "файл уже в карантине")
    assert path.read_text(encoding="utf-8") == before


def test_what_cannot_be_returned_is_said_so(desk):
    loaded = desk.file("rejected_a.jsonl", _record())
    desk.ask(loaded)
    operations.execute(desk.cfg)
    outside = desk.staging.parent / f"resolved_{desk.staging.name}.jsonl"
    outside.write_text('{"resolution": "dismissed: x"}\n', encoding="utf-8")
    answers = {
        loaded: "в файле нет записей, закрытых без загрузки",
        f"{DAY}/rejected_nope.jsonl": "файл уже удалён, вернуть нечего",
        f"{DAY}/../../{desk.staging.name}.jsonl": "файл уже удалён, вернуть нечего",
    }
    asked = {name: desk.ask(name, action="reopen") for name in answers}
    assert operations.execute(desk.cfg) == {"DONE": 0, "FAILED": 3}
    assert {name: desk.answer(r) for name, r in asked.items()} == {
        name: ("FAILED", answer) for name, answer in answers.items()
    }
    assert outside.exists() and desk.listed() == []


def test_a_target_is_a_quarantine_file_and_nothing_else(desk):
    desk.file("rejected_a.jsonl", _record())
    (desk.staging / DAY / "batch_a.parquet").touch()
    outside = desk.staging.parent / f"{desk.staging.name}-secret.jsonl"
    outside.write_text("{}\n", encoding="utf-8")
    targets = [
        f"{DAY}/batch_a.parquet",
        f"{DAY}/../../{outside.name}",
        str(outside),
        f"{DAY}/rejected_nope.jsonl",
    ]
    asked = [desk.ask(target, "убрать") for target in targets]
    assert operations.execute(desk.cfg) == {"DONE": 0, "FAILED": 4}
    assert {desk.answer(r) for r in asked} == {("FAILED", "файла нет в карантине")}
    assert outside.exists() and (desk.staging / DAY / "batch_a.parquet").exists()


def test_an_interrupted_run_is_repeated_and_finds_the_work_done(desk, monkeypatch):
    name = desk.file("rejected_a.jsonl", _record())
    request = desk.ask(name)
    report = quarantine.report

    def crash(*_args):
        raise ConnectionError("Postgres is down")

    monkeypatch.setattr(quarantine, "report", crash)
    with pytest.raises(ConnectionError):
        operations.execute(desk.cfg)
    assert desk.answer(request) == ("PENDING", None) and len(desk.loaded()) == 1

    monkeypatch.setattr(quarantine, "report", report)
    assert operations.execute(desk.cfg) == {"DONE": 1, "FAILED": 0}
    assert desk.answer(request) == ("DONE", "файл уже разобран")
    assert len(desk.loaded()) == 1 and desk.listed() == []


def test_a_broken_service_is_the_answer_and_the_file_stays(desk):
    name = desk.file("rejected_a.jsonl", _record())
    request = desk.ask(name)

    def no_clickhouse(_cfg):
        raise ConnectionError("ClickHouse \x00 is down")

    assert operations.execute(desk.cfg, no_clickhouse) == {"DONE": 0, "FAILED": 1}
    status, result = desk.answer(request)
    assert status == "FAILED" and result.startswith("не выполнено — ConnectionError: ClickHouse")
    assert desk.listed() == [name]
