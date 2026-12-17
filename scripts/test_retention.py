#!/usr/bin/env python3
"""Local retention test (SOP step 1).

Runs against a throwaway database in a temporary directory, so the real
data/cpu_monitor.db is never touched and the test can be re-run at any time
without cleanup.

Seeds rows with known ages into every metric table and runs database.prune()
with monitor.py's default PRUNE_TABLES (cpu_metrics, memory_metrics,
disk_metrics), then checks:

  1. the default configuration prunes CPU, memory and disk data: every row
     older than the cutoff is gone and nothing older survives anywhere;
  2. cpu_core_metrics rows disappear through ON DELETE CASCADE together with
     their parent sample, while core rows of kept samples remain;
  3. the row exactly at the cutoff is kept in every table;
  4. tables outside the retention scope (host_info) are untouched;
  5. guard rail: an unknown table name is refused.

Every sqlite3 connection is closed explicitly (contextlib.closing): the
connection context manager only commits/rolls back, it does not close, which
leaves the temp database locked on Windows (WinError 32 during cleanup).
"""

import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import collectors  # noqa: E402
import database  # noqa: E402
import monitor  # noqa: E402  # RETENTION_DAYS and default PRUNE_TABLES

RETENTION_DAYS = monitor.RETENTION_DAYS
PRUNE_TABLES = monitor.PRUNE_TABLES


def _insert_memory(connection, ts: str) -> None:
    connection.execute(
        """
        INSERT INTO memory_metrics (
            timestamp, total_bytes, used_bytes, available_bytes, percent,
            swap_total_bytes, swap_used_bytes, swap_percent
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (ts, 1000, 250, 750, 25.0, 0, 0, 0.0),
    )


def _insert_cpu(connection, ts: str, cores: int = 2) -> int:
    cursor = connection.execute(
        "INSERT INTO cpu_metrics (timestamp, cpu_usage, cpu_count) VALUES (?, ?, ?)",
        (ts, 1.0, cores),
    )
    sample_id = cursor.lastrowid
    connection.executemany(
        "INSERT INTO cpu_core_metrics (sample_id, core_number, usage) VALUES (?, ?, ?)",
        [(sample_id, index, 1.0) for index in range(cores)],
    )
    return sample_id


def _insert_disk(connection, ts: str, mountpoint: str = "/test") -> None:
    connection.execute(
        """
        INSERT INTO disk_metrics (
            timestamp, mountpoint, device, fstype,
            total_bytes, used_bytes, free_bytes, percent
        ) VALUES (?, ?, '/dev/test', 'ext4', 1000, 250, 750, 25.0)
        """,
        (ts, mountpoint),
    )


def _insert_host(connection) -> None:
    connection.execute(
        """
        INSERT INTO host_info (id, hostname, boot_time, updated_at)
        VALUES (1, ?, ?, ?)
        """,
        ("test-host", 1_700_000_000, "2026-01-01T00:00:00.000+00:00"),
    )


def _read_state() -> dict:
    with closing(sqlite3.connect(database.DB_PATH)) as connection:
        return {
            "cpu": [row[0] for row in connection.execute(
                "SELECT timestamp FROM cpu_metrics"
            )],
            "cores": [row[0] for row in connection.execute(
                "SELECT p.timestamp FROM cpu_core_metrics k "
                "JOIN cpu_metrics p ON p.id = k.sample_id"
            )],
            "orphan_cores": connection.execute(
                "SELECT COUNT(*) FROM cpu_core_metrics k "
                "LEFT JOIN cpu_metrics p ON p.id = k.sample_id "
                "WHERE p.id IS NULL"
            ).fetchone()[0],
            "memory": [row[0] for row in connection.execute(
                "SELECT timestamp FROM memory_metrics"
            )],
            "disk": [row[0] for row in connection.execute(
                "SELECT timestamp FROM disk_metrics"
            )],
            "host": connection.execute(
                "SELECT COUNT(*) FROM host_info"
            ).fetchone()[0],
        }


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="cpu_monitor_retention_") as tmp:
        scratch = Path(tmp)
        database.DATA_DIR = scratch
        database.DB_PATH = scratch / "retention_test.db"
        print(f"scratch database: {database.DB_PATH}")
        print()
        return _run_checks()


def _run_checks() -> int:
    database.initialize_database()

    cutoff = collectors.utc_stamp(days_ago=RETENTION_DAYS)
    cutoff_dt = datetime.fromisoformat(cutoff)
    old_ts = (cutoff_dt - timedelta(days=10)).isoformat(timespec="milliseconds")
    just_old_ts = (cutoff_dt - timedelta(seconds=1)).isoformat(timespec="milliseconds")
    boundary_ts = cutoff
    recent_ts = collectors.utc_stamp()

    with closing(sqlite3.connect(database.DB_PATH)) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        with connection:
            for ts in (old_ts, just_old_ts, boundary_ts, recent_ts):
                _insert_memory(connection, ts)
                _insert_cpu(connection, ts, cores=2)
                _insert_disk(connection, ts)
            _insert_host(connection)

    failures: list[str] = []

    def check(name: str, condition: bool, detail: str = "") -> None:
        status = "PASS" if condition else "FAIL"
        suffix = f"  ({detail})" if detail else ""
        print(f"{status}  {name}{suffix}")
        if not condition:
            failures.append(name)

    print(f"RETENTION_DAYS = {RETENTION_DAYS}   PRUNE_TABLES = {PRUNE_TABLES}")
    print(f"cutoff = {cutoff}")
    print()

    check(
        "default PRUNE_TABLES covers cpu, memory and disk",
        set(PRUNE_TABLES) == {"cpu_metrics", "memory_metrics", "disk_metrics"},
        str(PRUNE_TABLES),
    )

    before = _read_state()
    check(
        "seeded 4 rows per metric table and 8 core rows",
        len(before["cpu"]) == 4 and len(before["memory"]) == 4
        and len(before["disk"]) == 4 and len(before["cores"]) == 8,
        f"cpu={len(before['cpu'])} cores={len(before['cores'])} "
        f"memory={len(before['memory'])} disk={len(before['disk'])}",
    )

    deleted = database.prune(cutoff, PRUNE_TABLES)
    after = _read_state()
    expected_kept = {boundary_ts, recent_ts}

    # -- default configuration prunes every metric table ---------------------
    check("prune deleted 2 rows from cpu_metrics",
          deleted.get("cpu_metrics") == 2, str(deleted))
    check("prune deleted 2 rows from memory_metrics",
          deleted.get("memory_metrics") == 2, str(deleted))
    check("prune deleted 2 rows from disk_metrics",
          deleted.get("disk_metrics") == 2, str(deleted))

    check("cpu keeps only cutoff-and-newer rows",
          set(after["cpu"]) == expected_kept, str(sorted(after["cpu"])))
    check("memory keeps only cutoff-and-newer rows",
          set(after["memory"]) == expected_kept, str(sorted(after["memory"])))
    check("disk keeps only cutoff-and-newer rows",
          set(after["disk"]) == expected_kept, str(sorted(after["disk"])))

    check(
        "row exactly at cutoff survives in every table",
        boundary_ts in after["cpu"]
        and boundary_ts in after["memory"]
        and boundary_ts in after["disk"],
    )

    older = [
        f"{key}:{ts}"
        for key in ("cpu", "memory", "disk", "cores")
        for ts in after[key]
        if ts < cutoff
    ]
    check("nothing older than cutoff survives in any table", not older,
          ", ".join(older[:4]))

    # -- cpu_core_metrics cleaned by ON DELETE CASCADE -----------------------
    check(
        "core rows of old cpu samples removed by cascade",
        len(after["cores"]) == 4 and set(after["cores"]) == expected_kept,
        f"cores={len(after['cores'])} timestamps={sorted(set(after['cores']))}",
    )
    check("no orphaned cpu_core_metrics rows",
          after["orphan_cores"] == 0, f"orphans={after['orphan_cores']}")
    check("host_info untouched by retention",
          after["host"] == 1, f"host={after['host']}")

    # -- guard rail -----------------------------------------------------------
    try:
        database.prune(cutoff, ["host_info"])
        check("unknown table is rejected", False, "no exception raised")
    except ValueError:
        check("unknown table is rejected (ValueError)", True)

    print()
    if failures:
        print(f"{len(failures)} check(s) FAILED: {', '.join(failures)}")
        return 1
    print("All retention checks passed (scratch database discarded; real DB untouched).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
