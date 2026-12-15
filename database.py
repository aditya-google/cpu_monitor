"""SQLite storage.

One transaction per tick (CPU + per-core + memory + disk), plus retention
pruning. Timestamps are fixed-width ISO-8601 UTC text, so `<` comparisons
work lexicographically.
"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import contextmanager
from pathlib import Path

log = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "cpu_monitor.db"

# Table names are interpolated into SQL, so anything user-supplied must be
# validated against this set first.
PRUNABLE_TABLES = frozenset({"cpu_metrics", "memory_metrics", "disk_metrics"})

SCHEMA = """
CREATE TABLE IF NOT EXISTS cpu_metrics (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp    TEXT NOT NULL,
    cpu_usage    REAL NOT NULL,
    load_1m      REAL,
    load_5m      REAL,
    load_15m     REAL,
    cpu_count    INTEGER
);

CREATE TABLE IF NOT EXISTS cpu_core_metrics (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    sample_id    INTEGER NOT NULL,
    core_number  INTEGER NOT NULL,
    usage        REAL NOT NULL,

    FOREIGN KEY (sample_id)
    REFERENCES cpu_metrics(id)
    ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS memory_metrics (
    id                INTEGER PRIMARY KEY,
    timestamp         TEXT    NOT NULL UNIQUE,
    total_bytes       INTEGER NOT NULL,
    used_bytes        INTEGER NOT NULL,
    available_bytes   INTEGER NOT NULL,
    percent           REAL    NOT NULL,
    swap_total_bytes  INTEGER NOT NULL,
    swap_used_bytes   INTEGER NOT NULL,
    swap_percent      REAL    NOT NULL
);

CREATE TABLE IF NOT EXISTS disk_metrics (
    id           INTEGER PRIMARY KEY,
    timestamp    TEXT    NOT NULL,
    mountpoint   TEXT    NOT NULL,
    device       TEXT    NOT NULL,
    fstype       TEXT    NOT NULL,
    total_bytes  INTEGER NOT NULL,
    used_bytes   INTEGER NOT NULL,
    free_bytes   INTEGER NOT NULL,
    percent      REAL    NOT NULL,

    UNIQUE (timestamp, mountpoint)
);

-- Needed for retention queries and for the ON DELETE CASCADE to be O(log n)
-- instead of a full child-table scan per deleted parent row.
CREATE INDEX IF NOT EXISTS ix_cpu_ts      ON cpu_metrics(timestamp);
CREATE INDEX IF NOT EXISTS ix_core_sample ON cpu_core_metrics(sample_id);
"""


def connect() -> sqlite3.Connection:
    """One place that defines pragmas, so every connection behaves the same."""
    connection = sqlite3.connect(DB_PATH, timeout=5.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode = WAL")   # persistent in the file
    connection.execute("PRAGMA foreign_keys = ON")    # per connection
    connection.execute("PRAGMA busy_timeout = 5000")  # ms
    return connection


@contextmanager
def _db():
    """Commit on success, roll back on exception, always close."""
    connection = connect()
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def initialize_database() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with _db() as connection:
        connection.executescript(SCHEMA)
    _check_timestamp_format()
    log.info("database ready: %s", DB_PATH)


def _check_timestamp_format() -> None:
    """Pruning compares timestamps as strings, which silently misbehaves if a
    row was written with different precision (e.g. microseconds)."""
    with _db() as connection:
        bad = connection.execute(
            "SELECT COUNT(*) FROM cpu_metrics WHERE length(timestamp) <> 32"
        ).fetchone()[0]
    if bad:
        log.warning(
            "%d cpu_metrics rows have a non-uniform timestamp; "
            "retention may delete the wrong rows", bad,
        )


def save_tick(
    timestamp: str,
    cpu: dict | None = None,
    memory: dict | None = None,
    disk_rows: list[dict] | None = None,
) -> dict:
    """Write one whole tick in a single transaction.

    Any collector that failed is passed as None and simply skipped: the
    remaining metrics still land, and a missing row honestly means
    "not measured".
    """
    disk_rows = disk_rows or []
    saved = {"cpu_id": None, "memory_id": None, "disk_rows": 0}
    if cpu is None and memory is None and not disk_rows:
        return saved

    with _db() as connection:
        if cpu is not None:
            cursor = connection.execute(
                """
                INSERT INTO cpu_metrics (
                    timestamp, cpu_usage, load_1m, load_5m, load_15m, cpu_count
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    timestamp,
                    cpu["cpu_usage"],
                    cpu["load_1m"],
                    cpu["load_5m"],
                    cpu["load_15m"],
                    cpu["cpu_count"],
                ),
            )
            sample_id = cursor.lastrowid
            saved["cpu_id"] = sample_id
            connection.executemany(
                """
                INSERT INTO cpu_core_metrics (sample_id, core_number, usage)
                VALUES (?, ?, ?)
                """,
                [(sample_id, index, usage)
                 for index, usage in enumerate(cpu["per_core"])],
            )

        if memory is not None:
            cursor = connection.execute(
                """
                INSERT INTO memory_metrics (
                    timestamp, total_bytes, used_bytes, available_bytes,
                    percent, swap_total_bytes, swap_used_bytes, swap_percent
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    timestamp,
                    memory["total_bytes"],
                    memory["used_bytes"],
                    memory["available_bytes"],
                    memory["percent"],
                    memory["swap_total_bytes"],
                    memory["swap_used_bytes"],
                    memory["swap_percent"],
                ),
            )
            saved["memory_id"] = cursor.lastrowid

        if disk_rows:
            connection.executemany(
                """
                INSERT INTO disk_metrics (
                    timestamp, mountpoint, device, fstype,
                    total_bytes, used_bytes, free_bytes, percent
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        timestamp,
                        row["mountpoint"],
                        row["device"],
                        row["fstype"],
                        row["total_bytes"],
                        row["used_bytes"],
                        row["free_bytes"],
                        row["percent"],
                    )
                    for row in disk_rows
                ],
            )
            saved["disk_rows"] = len(disk_rows)

    return saved


def prune(cutoff: str, tables: list[str]) -> dict[str, int]:
    """Delete rows strictly older than `cutoff`.

    Called hourly with a sliding cutoff, so each run removes roughly one
    hour of rows (~720 per table) instead of a day's worth. Deleting frees
    pages for reuse; it does not shrink the file.
    """
    unknown = [table for table in tables if table not in PRUNABLE_TABLES]
    if unknown:
        raise ValueError(f"refusing to prune unknown tables: {unknown}")

    deleted: dict[str, int] = {}
    with _db() as connection:
        for table in tables:
            cursor = connection.execute(
                f"DELETE FROM {table} WHERE timestamp < ?", (cutoff,)
            )
            deleted[table] = cursor.rowcount
    return deleted


if __name__ == "__main__":
    # Schema check, no writes - the old demo inserted a test row into the
    # real database, which is where the mixed timestamp precision came from.
    logging.basicConfig(level=logging.INFO, format="%(levelname)-8s %(message)s")
    initialize_database()
    with _db() as connection:
        for name in ("cpu_metrics", "cpu_core_metrics",
                     "memory_metrics", "disk_metrics"):
            count = connection.execute(
                f"SELECT COUNT(*) FROM {name}"
            ).fetchone()[0]
            log.info("%-16s %d rows", name, count)
