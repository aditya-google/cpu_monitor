#!/usr/bin/env python3
"""Local retention test (SOP step 2). Run after scripts/reset_db.sh.

Seeds rows with known ages into the local database, calls database.prune()
for real, and checks what survived:

  1. memory-only prune (current default): rows older than the cutoff are
     deleted, the row exactly at the cutoff is kept, and cpu/disk rows are
     untouched;
  2. cpu prune: deleting a cpu row cascades to its cpu_core_metrics rows
     (proves PRAGMA foreign_keys=ON and the child index work, which matters
     if cpu_metrics is ever added to PRUNE_TABLES);
  3. guard rail: an unknown table name is refused.

Test rows remain in the database afterwards - run scripts/reset_db.sh before
the next test.
"""

import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import collectors  # noqa: E402
import database  # noqa: E402

RETENTION_DAYS = 30  # same default as monitor.py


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


def main() -> int:
    database.initialize_database()

    cutoff = collectors.utc_stamp(days_ago=RETENTION_DAYS)
    cutoff_dt = datetime.fromisoformat(cutoff)
    old_ts = (cutoff_dt - timedelta(days=10)).isoformat(timespec="milliseconds")
    just_old_ts = (cutoff_dt - timedelta(seconds=1)).isoformat(timespec="milliseconds")
    boundary_ts = cutoff
    recent_ts = collectors.utc_stamp()

    connection = sqlite3.connect(database.DB_PATH)
    connection.execute("PRAGMA foreign_keys = ON")
    with connection:
        for ts in (old_ts, just_old_ts, boundary_ts, recent_ts):
            _insert_memory(connection, ts)
        _insert_cpu(connection, old_ts, cores=2)
        _insert_disk(connection, old_ts)
    connection.close()

    failures: list[str] = []

    def check(name: str, condition: bool, detail: str = "") -> None:
        status = "PASS" if condition else "FAIL"
        suffix = f"  ({detail})" if detail else ""
        print(f"{status}  {name}{suffix}")
        if not condition:
            failures.append(name)

    def counts() -> dict[str, int]:
        with sqlite3.connect(database.DB_PATH) as c:
            return {
                "cpu": c.execute("SELECT COUNT(*) FROM cpu_metrics").fetchone()[0],
                "cores": c.execute("SELECT COUNT(*) FROM cpu_core_metrics").fetchone()[0],
                "disk": c.execute("SELECT COUNT(*) FROM disk_metrics").fetchone()[0],
            }

    print(f"cutoff = {cutoff}  (retention {RETENTION_DAYS} days)")
    print()

    # -- Stage 1: memory-only prune (current default) ------------------------
    print("Stage 1: prune memory_metrics only")
    deleted = database.prune(cutoff, ["memory_metrics"])
    with sqlite3.connect(database.DB_PATH) as c:
        remaining_mem = [row[0] for row in c.execute("SELECT timestamp FROM memory_metrics")]
    state = counts()

    check("rows older than cutoff are deleted", deleted == {"memory_metrics": 2}, f"deleted={deleted}")
    check("row exactly at cutoff is kept", boundary_ts in remaining_mem)
    check("row newer than cutoff is kept", recent_ts in remaining_mem)
    check("old memory rows are gone", old_ts not in remaining_mem and just_old_ts not in remaining_mem)
    check("cpu rows untouched by memory-only prune", state["cpu"] == 1, f"cpu={state['cpu']}")
    check("core rows untouched", state["cores"] == 2, f"cores={state['cores']}")
    check("disk rows untouched", state["disk"] == 1, f"disk={state['disk']}")
    print()

    # -- Stage 2: cpu prune cascades to cpu_core_metrics ---------------------
    print("Stage 2: prune cpu_metrics (cascade check)")
    deleted = database.prune(cutoff, ["cpu_metrics"])
    state = counts()

    check("old cpu row is deleted", deleted == {"cpu_metrics": 1}, f"deleted={deleted}")
    check("ON DELETE CASCADE removed its core rows", state["cores"] == 0, f"cores={state['cores']}")
    check("disk rows still untouched", state["disk"] == 1, f"disk={state['disk']}")
    print()

    # -- Stage 3: guard rail --------------------------------------------------
    print("Stage 3: guard rail")
    try:
        database.prune(cutoff, ["host_info"])
        check("unknown table is rejected", False, "no exception raised")
    except ValueError:
        check("unknown table is rejected (ValueError)", True)

    print()
    if failures:
        print(f"{len(failures)} check(s) FAILED: {', '.join(failures)}")
        return 1
    print("All retention checks passed. Test rows remain in the DB - run scripts/reset_db.sh before the next test.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
