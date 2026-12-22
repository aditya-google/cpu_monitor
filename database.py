"""SQLite storage.

One transaction per tick (CPU + per-core + memory + disk), plus retention
pruning. Timestamps are fixed-width ISO-8601 UTC text, so `<` comparisons
work lexicographically.
"""

from __future__ import annotations
import re
from collectors import utc_stamp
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

# 2026-12-15T10:00:00.123+00:00 - exactly 29 chars, milliseconds, explicit UTC.


SCHEMA = """
CREATE TABLE IF NOT EXISTS cpu_metrics (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp    TEXT NOT NULL,
    cpu_usage    REAL NOT NULL,
    -- Load averages commented out pending decision (existing DBs keep the columns):
    -- load_1m      REAL,
    -- load_5m      REAL,
    -- load_15m     REAL,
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

-- Single-row host metadata. Written only when boot_time changes, because
-- uptime is derived (now - boot_time) rather than sampled.
CREATE TABLE IF NOT EXISTS host_info (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    hostname   TEXT    NOT NULL,
    boot_time  INTEGER NOT NULL,   -- epoch seconds: stable across timezones/DST
    updated_at TEXT    NOT NULL
);

CREATE VIEW IF NOT EXISTS host_uptime AS
SELECT
    hostname,
    boot_time,
    datetime(boot_time, 'unixepoch')                    AS booted_utc,
    CAST(strftime('%s', 'now') AS INTEGER) - boot_time  AS uptime_seconds,
    updated_at
FROM host_info;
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
    """Derive the expected pattern from utc_stamp() itself, so the check can
    never disagree with the printer. Pruning compares timestamps as strings,
    which silently misbehaves if a row has a different shape."""
    pattern = re.sub(r"\d", "[0-9]", utc_stamp())
    with _db() as connection:
        for table in ("cpu_metrics", "memory_metrics", "disk_metrics"):
            bad = connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE timestamp NOT GLOB ?",
                (pattern,),
            ).fetchone()[0]
            if bad:
                log.warning(
                    "%d %s rows do not match the current timestamp format; "
                    "retention may delete the wrong rows", bad, table,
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
                    timestamp, cpu_usage, cpu_count
                    -- Load averages commented out pending decision:
                    -- load_1m, load_5m, load_15m
                )
                VALUES (?, ?, ?)
                """,
                (
                    timestamp,
                    cpu["cpu_usage"],
                    cpu["cpu_count"],
                    # Load averages commented out pending decision:
                    # cpu["load_1m"],
                    # cpu["load_5m"],
                    # cpu["load_15m"],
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

def save_host_info(info: dict, timestamp: str) -> tuple[bool, int | None]:
    """Upsert the single host row.

    Returns (boot_time_changed, previous_boot_time) so the caller can tell a
    first run from a reboot.
    """
    with _db() as connection:
        row = connection.execute(
            "SELECT boot_time FROM host_info WHERE id = 1"
        ).fetchone()
        previous = row["boot_time"] if row is not None else None

        connection.execute(
            """
            INSERT INTO host_info (id, hostname, boot_time, updated_at)
            VALUES (1, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                hostname   = excluded.hostname,
                boot_time  = excluded.boot_time,
                updated_at = excluded.updated_at
            """,
            (info["hostname"], info["boot_time"], timestamp),
        )

    return previous != info["boot_time"], previous


def fetch_uptime() -> sqlite3.Row | None:
    """What a future display module reads. Nothing else needs to exist."""
    with _db() as connection:
        return connection.execute(
            """
            SELECT hostname, boot_time, booted_utc, uptime_seconds, updated_at
            FROM host_uptime
            """
        ).fetchone()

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
