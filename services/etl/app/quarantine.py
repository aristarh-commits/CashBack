"""Карантин ETL: показать отложенное, загрузить повторно, закрыть.

    python -m app.quarantine list
    python -m app.quarantine replay FILE [FILE ...] --by NAME
    python -m app.quarantine replay --all --by NAME
    python -m app.quarantine close FILE [FILE ...] --reason TEXT --by NAME

DAG ``cashback_daily_etl`` не останавливается из-за отдельных записей, а
откладывает их в staging:

* ``dead_letter_*.jsonl`` — сообщения Kafka, которые не удалось декодировать;
* ``rejected_*.jsonl`` — записи, не прошедшие ``DataValidator``;
* ``ch_rejected_*.jsonl`` — строки, которые не принял ClickHouse.

``replay`` ведёт их тем же путём, что и DAG: декодирование, проверка,
загрузка. Это помогает, когда причина устранена: схема снова зарегистрирована,
MCC добавлен в справочник, ошибка в коде исправлена. Уже загруженную покупку
загрузчик второй раз не вставит. Что не прошло снова, остаётся в файле с новой
причиной; если испорчена сама запись, её закрывают командой ``close``, а
источник присылает исправленную.

Разобранные записи переезжают в ``resolved_*.jsonl`` рядом; их удаляет очистка
staging (``app.staging_cleanup``) через ``STAGING_RETENTION_DAYS``.
Признаки RFM и ночная сверка увидят загруженное в следующем запуске DAG'а.

То же делает страница «Операции» админки: см. ``app.operations``. Что сделано
командой, видно в её журнале; имя из ``--by`` никто не проверял, поэтому оно
записывается с пометкой «командой».

Код возврата: 0 — всё, о чём просили, сделано; 1 — что-то осталось.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable, Iterable, Optional, Sequence

import pyarrow as pa
import pyarrow.parquet as pq
import structlog

from app import clickhouse
from app.ch_loader import ClickHouseLoader
from app.jsonl import write_jsonl
from app.kafka_consumer import StagingWriter, TransactionConsumer, UndecodableMessageError
from app.rfm_score import libpq_dsn
from app.settings import Settings, get_settings
from app.validator import DataValidator, cleanse

KINDS = ("dead_letter", "rejected", "ch_rejected")
PREFIXES = tuple(f"{kind}_" for kind in KINDS)
DUPLICATE_RULE = "R5_deduplication"
ARCHIVE = "resolved_"
DISMISSED = "dismissed: "
REASONS_SHOWN = 5
DONE, FAILED = "DONE", "FAILED"
BY_LENGTH = 200

REPORT_SQL = """
INSERT INTO etl_quarantine_open (kind, entries) VALUES %s
ON CONFLICT (kind) DO UPDATE SET entries = EXCLUDED.entries, updated_at = now()
"""
FILES_SQL = "INSERT INTO etl_quarantine_files (file, kind, entries, reasons) VALUES %s"

# Сделанное командой — сразу законченная строка журнала страницы «Операции».
JOURNAL_SQL = """
INSERT INTO operation_requests
       (object, action, target, reason, requested_by_email, status, result, finished_at)
VALUES ('quarantine', %s, %s, %s, %s, %s, %s, now())
"""

Decode = Callable[[dict], dict]
# (действие, файл, статус, итог, причина закрытия)
Journal = Callable[[str, str, str, str, Optional[str]], None]


def files(staging_dir: Path) -> list[Path]:
    """Файлы карантина, старые первыми."""
    found = [p for p in staging_dir.glob("dt=*/*.jsonl") if p.name.startswith(PREFIXES)]
    return sorted(found, key=lambda p: (p.parent.name, p.name))


def read(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def is_duplicate(entry: dict) -> bool:
    """Повторная доставка: сама покупка уже загружена, разбирать нечего."""
    return entry.get("rule") == DUPLICATE_RULE


def open_files(staging_dir: Path) -> list[dict[str, Any]]:
    """Файлы, которые ждут разбора, и их причины; повторы не в счёт."""
    found = []
    for path in files(staging_dir):
        entries = [entry for entry in read(path) if not is_duplicate(entry)]
        if entries:
            found.append(
                {
                    "file": str(path.relative_to(staging_dir)),
                    "kind": next(k for k in KINDS if path.name.startswith(f"{k}_")),
                    "entries": len(entries),
                    "reasons": [
                        {"text": text, "count": count}
                        for text, count in Counter(map(reason, entries)).most_common(REASONS_SHOWN)
                    ],
                }
            )
    return found


def count_by_kind(found: Iterable[dict[str, Any]]) -> dict[str, int]:
    """Сколько записей ждут разбора, по видам файлов."""
    counts = dict.fromkeys(KINDS, 0)
    for file in found:
        counts[file["kind"]] += file["entries"]
    return counts


def report(staging_dir: Path, postgres_dsn: str) -> dict[str, int]:
    """Записать в Postgres, что ждёт разбора: числа — для алерта (миграция 017),
    список файлов — для страницы «Операции» (023)."""
    import psycopg2
    from psycopg2.extras import Json, execute_values

    found = open_files(staging_dir)
    counts = count_by_kind(found)
    rows = [(f["file"], f["kind"], f["entries"], Json(f["reasons"])) for f in found]
    conn = psycopg2.connect(libpq_dsn(postgres_dsn), connect_timeout=10)
    try:
        with conn, conn.cursor() as cur:
            # Блокирует строки видов: одновременный отчёт дождётся этого.
            execute_values(cur, REPORT_SQL, list(counts.items()))
            cur.execute("DELETE FROM etl_quarantine_files")
            if rows:
                execute_values(cur, FILES_SQL, rows)
    finally:
        conn.close()
    return counts


def replayed(result: dict[str, int]) -> tuple[str, str]:
    """Статус и итог повторной загрузки файла для журнала."""
    done = f"загружено {result['loaded']}, уже были загружены {result['known']}"
    if result["no_consent"]:
        done += f", без согласия клиента {result['no_consent']}"
    if result["kept"]:
        return FAILED, f"{done}, не прошли снова {result['kept']}"
    return DONE, done


def journal_of(postgres_dsn: str, by: str) -> Journal:
    """Журнал «Операций» от имени ``by``. Без Postgres команда работает: файлы
    на томе, а о пропавшей записи она скажет."""
    import psycopg2

    def write(action: str, file: str, status: str, result: str, why: Optional[str]) -> None:
        try:
            conn = psycopg2.connect(libpq_dsn(postgres_dsn), connect_timeout=10)
            try:
                with conn, conn.cursor() as cur:
                    row = (action, file, why, f"{by} (командой)", status, printable(result))
                    cur.execute(JOURNAL_SQL, row)
            finally:
                conn.close()
        except psycopg2.Error as exc:
            print(f"{file}: в журнал «Операций» не записано — {type(exc).__name__}: {exc}")

    return write


def printable(value: str) -> str:
    """NUL бывает в битых сообщениях, а Postgres его не хранит."""
    return value.replace("\x00", "\ufffd")


def archives(staging_dir: Path) -> dict[str, Path]:
    """Имя файла карантина → ``resolved_*`` с тем, что из него уже разобрали."""
    return {
        str(path.with_name(path.name.removeprefix(ARCHIVE)).relative_to(staging_dir)): path
        for path in staging_dir.glob(f"dt=*/{ARCHIVE}*.jsonl")
    }


def reason(entry: dict) -> str:
    if is_duplicate(entry):
        # Причина содержит transaction_id — у каждой записи своя.
        return f"{DUPLICATE_RULE}: повторная доставка, replay её закроет"
    text = f"{entry['rule']}: {entry['reason']}" if "rule" in entry else str(entry.get("error"))
    return printable(text).splitlines()[0][:200]


def resolve(path: Path, resolved: Sequence[dict], keep: Sequence[dict]) -> None:
    """Перенести ``resolved`` в ``resolved_*``, в ``path`` оставить ``keep``.

    Сначала перенос: прерванная на середине команда не теряет записей, а при
    повторе они окажутся уже загруженными.
    """
    if resolved:
        archive = path.with_name(f"{ARCHIVE}{path.name}")
        now = datetime.now(UTC).isoformat(timespec="seconds")
        done = read(archive) if archive.exists() else []
        write_jsonl(archive, [*done, *({**entry, "resolved_at": now} for entry in resolved)])
    if keep:
        write_jsonl(path, list(keep))
    else:
        path.unlink()


def dismiss(path: Path, why: str) -> int:
    """Закрыть все записи файла без загрузки → сколько."""
    entries = read(path)
    resolve(path, [{**entry, "resolution": f"{DISMISSED}{why}"} for entry in entries], [])
    return len(entries)


def reopen(archive: Path) -> int:
    """Вернуть в карантин записи, закрытые без загрузки → сколько.

    Как и в ``resolve``, сначала перенос: прерванный запуск повторится и не
    запишет второй раз то, что уже вернулось.
    """
    done = read(archive)
    closed = [e for e in done if str(e.get("resolution", "")).startswith(DISMISSED)]
    if not closed:
        return 0
    path = archive.with_name(archive.name.removeprefix(ARCHIVE))
    waiting = read(path) if path.exists() else []
    returned = [
        {key: value for key, value in entry.items() if key not in ("resolution", "resolved_at")}
        for entry in closed
    ]
    write_jsonl(path, [*waiting, *(entry for entry in returned if entry not in waiting)])
    kept = [entry for entry in done if entry not in closed]
    if kept:
        write_jsonl(archive, kept)
    else:
        archive.unlink()
    return len(closed)


class Replayer:
    def __init__(self, ch_client: Any, decode: Decode) -> None:
        self._decode = decode
        # Один на весь запуск: повтор покупки в другом файле — тоже повтор.
        self._validator = DataValidator(ch_client=ch_client)
        self._loader = ClickHouseLoader(ch_client)

    def replay(self, path: Path) -> dict[str, int]:
        """Загрузить файл повторно → сколько загружено, уже было, не положено
        хранить (клиент не давал согласия) и осталось."""
        keep: list[dict] = []
        resolved: list[dict] = []
        entry_of: dict[int, dict] = {}  # id(record) → запись карантина
        records: list[dict] = []
        for entry in read(path):
            if "record" in entry:
                record = entry["record"]
            else:
                try:
                    record = self._decode(entry)
                except UndecodableMessageError as exc:
                    keep.append({**entry, "error": f"{type(exc).__name__}: {exc}"})
                    continue
            entry_of[id(record)] = entry
            records.append(record)

        report = asyncio.run(self._validator.validate_batch(records))
        for error in report.errors:
            entry = entry_of[id(error.record)]
            if error.rule == DUPLICATE_RULE:
                resolved.append({**entry, "resolution": "duplicate"})
            elif "record" in entry:
                failed = {k: v for k, v in entry.items() if k not in ("code", "error")}
                keep.append({**failed, "rule": error.rule, "reason": error.reason})
            else:
                keep.append({**entry, "error": f"{error.rule}: {error.reason}"})

        loaded, refused = self._load([cleanse(record) for record in report.valid])
        no_consent = 0
        for record in report.valid:
            entry = entry_of[id(record)]
            refusal = refused.get(record["transaction_id"])
            if record["transaction_id"] in self._loader.ids_without_consent:
                no_consent += 1
                resolved.append({**entry, "resolution": "no_consent"})
            elif refusal is None:
                resolved.append({**entry, "resolution": "loaded"})
            else:
                failed = {k: v for k, v in entry.items() if k not in ("rule", "reason")}
                keep.append({**failed, "code": refusal["code"], "error": refusal["error"]})

        resolve(path, resolved, keep)
        return {
            "loaded": loaded,
            "known": len(resolved) - loaded - no_consent,
            "no_consent": no_consent,
            "kept": len(keep),
        }

    def _load(self, records: list[dict]) -> tuple[int, dict[str, dict]]:
        """Строк вставлено и отказы ClickHouse по transaction_id."""
        if not records:
            self._loader.ids_without_consent = set()
            return 0, {}
        # from_pylist берёт столбцы первой строки, а записи одного файла могли
        # быть декодированы разными версиями схемы.
        columns = dict.fromkeys(key for record in records for key in record)
        table = pa.Table.from_pylist([{c: r.get(c) for c in columns} for r in records])
        quarantined = len(self._loader.quarantine_files)
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "replay.clean.parquet"
            pq.write_table(table, path)
            loaded = self._loader.load_parquet(path)
            refused = {
                row["record"]["transaction_id"]: row
                for file in self._loader.quarantine_files[quarantined:]
                for row in read(Path(file))
            }
        return loaded, refused


# --------------------------------------------------------------------------
def show(staging_dir: Path) -> int:
    total = 0
    for path in files(staging_dir):
        entries = read(path)
        total += len(entries)
        print(f"{path.relative_to(staging_dir)}  записей: {len(entries)}")
        reasons = Counter(reason(entry) for entry in entries)
        for text, count in reasons.most_common(REASONS_SHOWN):
            print(f"    {count} × {text}")
        if len(reasons) > REASONS_SHOWN:
            print(f"    … и ещё причин: {len(reasons) - REASONS_SHOWN}")
    print(f"Записей в карантине: {total}")
    return 0


def choose(staging_dir: Path, wanted: Iterable[str]) -> tuple[list[Path], int]:
    """Выбранные файлы и сколько имён среди карантина не нашлось."""
    by_name = {str(path.relative_to(staging_dir)): path for path in files(staging_dir)}
    chosen, unknown = [], 0
    for name in dict.fromkeys(wanted):
        if name in by_name:
            chosen.append(by_name[name])
        else:
            unknown += 1
            print(f"{name}: нет в карантине (разобран или не было)")
    return chosen, unknown


def replay(
    staging_dir: Path, wanted: Optional[Sequence[str]], replayer: Replayer, journal: Journal
) -> int:
    """``wanted=None`` — все файлы."""
    chosen, unknown = (files(staging_dir), 0) if wanted is None else choose(staging_dir, wanted)
    total: Counter[str] = Counter()
    failed = False
    for path in chosen:
        name = str(path.relative_to(staging_dir))
        try:
            result = replayer.replay(path)
        except Exception as exc:  # noqa: BLE001 — Registry или ClickHouse недоступны
            failed = True
            print(f"{name}: не обработан, файл не изменён — {type(exc).__name__}: {exc}")
            print("Остальные не трогаю. Повторите, когда сбой будет устранён.")
            journal("retry", name, FAILED, f"не выполнено — {type(exc).__name__}: {exc}", None)
            break
        total.update(result)
        print(
            f"{name}: загружено {result['loaded']}, уже были загружены {result['known']}, "
            f"без согласия клиента {result['no_consent']}, осталось в карантине {result['kept']}"
        )
        journal("retry", name, *replayed(result), None)
    print(
        f"Загружено: {total['loaded']}, уже были загружены: {total['known']}, "
        f"без согласия клиента: {total['no_consent']}, не прошли снова: {total['kept']}"
    )
    return 1 if failed or unknown or total["kept"] else 0


def close(staging_dir: Path, wanted: Sequence[str], why: str, journal: Journal) -> int:
    chosen, unknown = choose(staging_dir, wanted)
    for path in chosen:
        name, count = str(path.relative_to(staging_dir)), dismiss(path, why)
        print(f"{name}: закрыто записей {count}")
        journal("close", name, DONE, f"закрыто записей: {count}", why)
    return 1 if unknown else 0


def build_replayer(cfg: Settings) -> Replayer:
    ch = clickhouse.connect(cfg)
    consumer = TransactionConsumer(
        kafka=cfg.kafka_options(),  # не подключается: только декодер
        registry=cfg.registry_options(),
        topic=cfg.kafka_topic_transactions,
        staging=StagingWriter(cfg.staging_dir),
    )

    def decode(entry: dict) -> dict:
        value = entry["value"]
        return consumer.decode(None if value is None else base64.b64decode(value))

    return Replayer(ch, decode)


def _name(value: str) -> str:
    name = value.strip()
    if not name or len(name) > BY_LENGTH:
        raise argparse.ArgumentTypeError(f"от 1 до {BY_LENGTH} знаков")
    return name


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m app.quarantine",
        description="Записи, отложенные ETL: показать, загрузить повторно, закрыть.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="файлы карантина и причины")
    again = commands.add_parser("replay", help="загрузить повторно")
    again.add_argument("files", nargs="*", metavar="FILE", help="имя, как его печатает list")
    again.add_argument("--all", action="store_true", help="все файлы")
    put_away = commands.add_parser("close", help="закрыть без загрузки")
    put_away.add_argument("files", nargs="+", metavar="FILE")
    put_away.add_argument("--reason", required=True, help="почему загружать не нужно")
    for command in (again, put_away):
        command.add_argument(
            "--by", required=True, type=_name, help="кто это делает: попадёт в журнал «Операций»"
        )
    args = parser.parse_args(argv)
    if args.command == "replay" and bool(args.files) == args.all:
        again.error("укажите FILE или --all")
    if args.command == "close" and not args.reason.strip():
        put_away.error("причина не может быть пустой")
    return args


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    # stdout — ответ команды, журнал — в stderr.
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    structlog.configure(logger_factory=structlog.PrintLoggerFactory(sys.stderr))
    cfg = get_settings()
    staging_dir = Path(cfg.staging_dir)
    if args.command == "list":
        return show(staging_dir)
    journal = journal_of(cfg.postgres_dsn, args.by)
    if args.command == "close":
        code = close(staging_dir, args.files, args.reason, journal)
    else:
        wanted = None if args.all else args.files
        code = replay(staging_dir, wanted, build_replayer(cfg), journal)
    try:
        report(staging_dir, cfg.postgres_dsn)
    except Exception as exc:  # noqa: BLE001 — записи разобраны, отстал только алерт
        print(f"Алерт обновит следующий запуск DAG'а: {type(exc).__name__}: {exc}")
    return code


if __name__ == "__main__":
    sys.exit(main())
