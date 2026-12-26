"""ClickHouse loader — pumps staged Parquet files into the buffer table."""

from __future__ import annotations

import os
import re
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any, Iterable, Optional

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
import structlog
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError

from app.jsonl import write_jsonl
from app.validator import REQUIRED_FIELDS

log = structlog.get_logger("etl.ch_loader")

# Server error codes meaning "this value cannot be converted to its column's
# type": the row is bad, not the server, the connection or the table.
# CANNOT_PARSE_TEXT, CANNOT_PARSE_INPUT_ASSERTION_FAILED, CANNOT_PARSE_DATE,
# CANNOT_PARSE_DATETIME, ARGUMENT_OUT_OF_BOUND, CANNOT_CONVERT_TYPE,
# CANNOT_PARSE_NUMBER, TOO_LARGE_STRING_SIZE, VALUE_IS_OUT_OF_RANGE_OF_DATA_TYPE,
# CANNOT_PARSE_UUID, DECIMAL_OVERFLOW, UNKNOWN_ELEMENT_OF_ENUM.
ROW_DATA_ERROR_CODES: frozenset[int] = frozenset(
    {6, 27, 38, 41, 69, 70, 72, 131, 321, 376, 407, 691}
)
_SERVER_CODE = re.compile(r"Code: (\d+)\. DB::Exception")

# Wrappers that do not change how a value travels over Arrow.
_CH_WRAPPER = re.compile(r"^(?:Nullable|LowCardinality)\((.*)\)$")
# ClickHouse types fed from Arrow strings (UUID / FixedString / Enum are parsed server-side).
_CH_STRING_PREFIXES: tuple[str, ...] = ("String", "UUID", "FixedString(", "Enum")
# Columns ClickHouse computes itself — they cannot appear in an INSERT.
_NON_INSERTABLE_KINDS: frozenset[str] = frozenset({"MATERIALIZED", "ALIAS"})


class SchemaMismatchError(ValueError):
    """A staged file cannot be mapped onto the target table."""


def row_data_error_code(exc: BaseException) -> Optional[int]:
    """ClickHouse error code if ``exc`` rejects a *value*; ``None`` otherwise.

    Connection problems (``OperationalError``) and every other server error
    (unknown table/column, memory, ...) are not row errors: the insert must
    fail and be retried as a whole.
    """
    if not isinstance(exc, DatabaseError) or isinstance(exc, OperationalError):
        return None
    match = _SERVER_CODE.search(str(exc))
    if match is None:
        return None
    code = int(match.group(1))
    return code if code in ROW_DATA_ERROR_CODES else None


def _ch_base_type(ch_type: str) -> str:
    while (m := _CH_WRAPPER.match(ch_type)) is not None:
        ch_type = m.group(1)
    return ch_type


def _to_utc_timestamp(column: pa.ChunkedArray, name: str) -> pa.ChunkedArray:
    """Normalise a column to ``timestamp[tz=UTC]`` (naive values count as UTC, like validator R4)."""
    t = column.type
    if pa.types.is_timestamp(t):
        return column.cast(pa.timestamp(t.unit, tz="UTC"))
    if pa.types.is_null(t) or pa.types.is_date(t):
        return column.cast(pa.timestamp("s", tz="UTC"))
    if pa.types.is_string(t) or pa.types.is_large_string(t):
        # ClickHouse rejects ISO-8601 strings for DateTime, so parse them here.
        try:
            return column.cast(pa.timestamp("ns", tz="UTC"))  # with offset / 'Z'
        except pa.ArrowInvalid:
            pass
        try:
            return column.cast(pa.timestamp("ns")).cast(pa.timestamp("ns", tz="UTC"))
        except pa.ArrowInvalid as exc:
            raise SchemaMismatchError(f"column {name!r}: unparseable timestamp ({exc})") from exc
    raise SchemaMismatchError(f"column {name!r}: {t} cannot be loaded as DateTime")


def _coerce(column: pa.ChunkedArray, ch_type: str, name: str) -> pa.ChunkedArray:
    """Give ``column`` an Arrow type ClickHouse accepts for ``ch_type``.

    Pandas round-trips produce ``large_string``, all-null ``null`` columns
    and similar drift between batches; pin those down per target column.
    Numeric/Decimal columns are left to ClickHouse's own conversion.
    """
    base = _ch_base_type(ch_type)
    if base.startswith(_CH_STRING_PREFIXES):
        return column.cast(pa.string())
    if base.startswith("DateTime"):
        return _to_utc_timestamp(column, name)
    return column


class ClickHouseLoader:
    """Inserts staged Parquet batches into ClickHouse via the buffer table.

    The buffer table created in migration 003 fronts the persistent
    ``transactions_raw`` MergeTree, providing micro-batching at the
    storage layer.

    Each staged file is

    * projected onto the buffer table's insertable columns (extra fields
      such as Avro ``metadata`` are dropped, required ones must be present);
    * filtered down to the customers whose consent we have (``consented_users``,
      kept by :mod:`app.personal_data`): other purchases are not stored at all;
    * de-duplicated by ``transaction_id`` against ``transactions_raw`` —
      ``MergeTree`` does not deduplicate, so a retried load (or Kafka
      redelivery after a failed offset commit) must not insert twice;
    * flushed from the buffer right after the insert: Buffer keeps rows in
      RAM only, and offsets are committed / RFM is computed after the load;
    * inserted around rows ClickHouse cannot parse: an insert that fails with
      a value error (:data:`ROW_DATA_ERROR_CODES`) is split in halves until
      the offending rows are isolated; those go to ``ch_rejected_*.jsonl``
      next to the file (:attr:`quarantine_files`) and the rest is loaded, so
      one bad row cannot block the pipeline. Other errors propagate.
    """

    BUFFER_TABLE: str = "transactions_buffer"
    TARGET_TABLE: str = "transactions_raw"
    CONSENTS_TABLE: str = "consented_users"
    # Every staged row must carry these (validator rule R1); the remaining
    # table columns (merchant_name, city, ...) fall back to their DEFAULTs.
    REQUIRED_COLUMNS: tuple[str, ...] = REQUIRED_FIELDS
    # transaction_ids per existence query (keeps the SQL below max_query_size).
    ID_CHUNK: int = 1000

    def __init__(self, ch_client: Any, *, buffer_table: str | None = None) -> None:
        self._client = ch_client
        if buffer_table:
            self.BUFFER_TABLE = buffer_table
        self._columns: dict[str, str] | None = None
        self.quarantined_rows: int = 0
        self.rows_without_consent: int = 0
        # transaction_ids the last file lost for the same reason
        self.ids_without_consent: set[str] = set()
        self.quarantine_files: list[str] = []

    # ------------------------------------------------------------------ schema
    def _target_columns(self) -> dict[str, str]:
        """Insertable columns of the buffer table (name -> ClickHouse type), queried once."""
        if self._columns is None:
            result = self._client.query(
                "SELECT name, type, default_kind FROM system.columns "
                "WHERE database = currentDatabase() AND table = %(table)s "
                "ORDER BY position",
                parameters={"table": self.BUFFER_TABLE},
            )
            columns = {
                name: ch_type
                for name, ch_type, kind in result.result_rows
                if kind not in _NON_INSERTABLE_KINDS
            }
            absent = [c for c in self.REQUIRED_COLUMNS if c not in columns]
            if absent:
                raise SchemaMismatchError(
                    f"table {self.BUFFER_TABLE!r} lacks required columns {absent}"
                )
            self._columns = columns
        return self._columns

    def _project(self, table: pa.Table, path: Path) -> pa.Table:
        target = self._target_columns()
        present = set(table.column_names)
        missing = [c for c in self.REQUIRED_COLUMNS if c not in present]
        if missing:
            raise SchemaMismatchError(f"{path}: required columns missing: {missing}")
        extra = [c for c in table.column_names if c not in target]
        if extra:
            log.info(
                "dropping_extra_columns", path=str(path), columns=extra, table=self.BUFFER_TABLE
            )
        names = [c for c in target if c in present]
        return pa.Table.from_arrays(
            [_coerce(table.column(c), target[c], c) for c in names], names=names
        )

    # ------------------------------------------------------------------ consent
    def _with_consent(self, table: pa.Table) -> pa.Table:
        """Rows of the customers in ``CONSENTS_TABLE``.

        A ``user_id`` that is not a UUID stays: ClickHouse rejects the row, and
        it is quarantined instead of disappearing."""
        column = table.column("user_id")
        parsed: dict[str, str] = {}
        for value in pc.unique(column).to_pylist():
            try:
                parsed[value] = str(uuid.UUID(value))
            except (ValueError, AttributeError, TypeError):
                continue
        ids = sorted(set(parsed.values()))
        consented: set[str] = set()
        for i in range(0, len(ids), self.ID_CHUNK):
            result = self._client.query(
                f"SELECT DISTINCT toString(user_id) FROM {self.CONSENTS_TABLE} "
                "WHERE user_id IN %(ids)s",
                parameters={"ids": tuple(ids[i : i + self.ID_CHUNK])},
            )
            consented.update(row[0] for row in result.result_rows)
        refused = [value for value, user_id in parsed.items() if user_id not in consented]
        if not refused:
            return table
        return table.filter(
            pc.invert(pc.is_in(column, value_set=pa.array(refused, type=pa.string())))
        )

    # ------------------------------------------------------------------ dedup
    def _existing_ids(self, table: pa.Table) -> set[str]:
        """transaction_ids of ``table`` that are already in ``TARGET_TABLE``."""
        bounds = pc.min_max(table.column("transaction_date")).as_py()
        if bounds["min"] is None:
            raise SchemaMismatchError("transaction_date is empty in every row")
        # One day of slack: the DateTime column is compared in the server time zone.
        lo = (bounds["min"] - timedelta(days=1)).date()
        hi = (bounds["max"] + timedelta(days=1)).date()
        ids = pc.unique(table.column("transaction_id")).to_pylist()
        existing: set[str] = set()
        for i in range(0, len(ids), self.ID_CHUNK):
            result = self._client.query(
                f"SELECT DISTINCT transaction_id FROM {self.TARGET_TABLE} "
                "WHERE toDate(transaction_date) BETWEEN %(lo)s AND %(hi)s "
                "AND transaction_id IN %(ids)s",
                parameters={"lo": lo, "hi": hi, "ids": tuple(ids[i : i + self.ID_CHUNK])},
            )
            existing.update(row[0] for row in result.result_rows)
        return existing

    # ------------------------------------------------------------------
    def load_parquet(self, path: str | os.PathLike) -> int:
        """Load one Parquet file. Returns number of rows inserted.

        Idempotent: rows whose ``transaction_id`` is already loaded are
        skipped, so re-running a failed load never duplicates data.
        """
        path = Path(path)
        if not path.exists():
            raise FileNotFoundError(path)

        self.ids_without_consent = set()
        # One file: `dt=…` in its path is not a partition column to merge with
        # the one inside (pyarrow 16+ refuses to).
        table = pq.read_table(path, partitioning=None)
        if table.num_rows == 0:
            log.info("skip_empty_parquet", path=str(path))
            return 0
        table = self._project(table, path)
        staged = table
        table = self._with_consent(staged)
        skipped = staged.num_rows - table.num_rows
        if skipped:
            self.rows_without_consent += skipped
            self.ids_without_consent = set(staged.column("transaction_id").to_pylist()) - set(
                table.column("transaction_id").to_pylist()
            )
            log.info("skip_without_consent", path=str(path), rows=skipped)
            if table.num_rows == 0:
                return 0

        # Rows from an earlier (failed) attempt may still sit in the buffer;
        # push them into TARGET_TABLE so the existence check sees them.
        self.flush()
        existing = self._existing_ids(table)
        if existing:
            keep = pc.invert(
                pc.is_in(
                    table.column("transaction_id"),
                    value_set=pa.array(sorted(existing), type=pa.string()),
                )
            )
            table = table.filter(keep)
            log.info("skip_already_loaded", path=str(path), rows=len(existing))
        rows = table.num_rows
        if rows == 0:
            return 0

        # One record batch = one block: a failed insert writes nothing.
        table = table.combine_chunks()
        rejected: list[dict] = []
        rows = self._insert(table, rejected)
        self.flush()
        if rejected:
            self._quarantine(path, rejected)
        log.info("loaded_parquet", path=str(path), rows=rows, table=self.BUFFER_TABLE)
        return rows

    def _insert(self, table: pa.Table, rejected: list[dict]) -> int:
        """Insert ``table``; on a value error bisect it, collecting bad rows."""
        try:
            # clickhouse-connect knows how to ingest a pyarrow Table directly.
            self._client.insert_arrow(self.BUFFER_TABLE, table)
            return table.num_rows
        except Exception as exc:
            code = row_data_error_code(exc)
            if code is None:
                raise
            if table.num_rows == 1:
                rejected.append({"record": table.to_pylist()[0], "code": code, "error": str(exc)})
                return 0
        half = table.num_rows // 2
        return self._insert(table.slice(0, half), rejected) + self._insert(
            table.slice(half), rejected
        )

    def _quarantine(self, path: Path, rejected: list[dict]) -> None:
        name = path.name.split(".", 1)[0].removeprefix("batch_")
        out = write_jsonl(path.with_name(f"ch_rejected_{name}.jsonl"), rejected)
        self.quarantined_rows += len(rejected)
        self.quarantine_files.append(str(out))
        log.error(
            "quarantined_rows",
            path=str(path),
            rows=len(rejected),
            file=str(out),
            codes=sorted({r["code"] for r in rejected}),
        )

    def load_paths(self, paths: Iterable[str | os.PathLike]) -> int:
        total = 0
        for p in paths:
            total += self.load_parquet(p)
        return total

    def flush(self) -> None:
        """Force the buffer table to flush to the underlying MergeTree."""
        self._client.command(f"OPTIMIZE TABLE {self.BUFFER_TABLE}")
