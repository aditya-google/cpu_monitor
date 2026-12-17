# Local Testing SOP

Phase 1 is local testing only. Running the monitor as a systemd service is Phase 2.

**Supported environment:** Linux only (WSL2 counts as Linux). `monitor.py` and
`project-agent` refuse to start on other platforms (Windows/macOS).

## Normal flow

1. **Run a test at any time.** Tests use their own throwaway database and
   never touch `data/cpu_monitor.db`:

   ```bash
   python3 scripts/test_retention.py
   ```

   It seeds rows with known ages into a temporary database, runs
   `database.prune()` for real with the monitor's default `PRUNE_TABLES`
   (`cpu_metrics,memory_metrics,disk_metrics`), prints PASS/FAIL per check,
   and deletes the scratch file afterwards. Exit code is non-zero if anything
   failed.

   The reset-script safety check has its own test:

   ```bash
   python3 scripts/test_reset_db.py
   ```

   It copies the project to a temp directory, starts `monitor.py` there with a
   full path and with a relative path, and checks that `reset_db.sh` refuses
   to delete the database until the monitor is stopped.

2. **Start the monitor** whenever you want (or leave it stopped while testing):

   ```bash
   python3 monitor.py
   ```

The local database is kept between runs: starting the monitor just keeps
appending to it. Retention (`PRUNE_TABLES`, default
`cpu_metrics,memory_metrics,disk_metrics`; `RETENTION_DAYS`, default 30)
prunes every metric table on a sliding cutoff; `cpu_core_metrics` rows follow
their parent `cpu_metrics` row through `ON DELETE CASCADE`.

## When to reset the local database

Only reach for `scripts/reset_db.sh` when the *shape* of the data changes,
not before every test:

- you changed a table's columns or definition (the code adds missing tables
  but never alters existing ones);
- the database file is corrupted;
- the timestamp format changed (rows written in the old format would trip
  the startup check).

```bash
./scripts/reset_db.sh
```

It refuses to run while this project's `monitor.py` is active — whether it was
started as `python3 monitor.py`, `python3 /full/path/monitor.py`, or through
`project-agent` (it resolves each python process's script argument to a real
path and compares it with this repository's `monitor.py`). It then removes
`data/cpu_monitor.db` and its `-wal` / `-shm` files. This is the only way to
actually reclaim the file's disk space: SQLite returns deleted pages to its
freelist for reuse but never shrinks the file, so wiping beats
`DELETE FROM ...` when a clean start is genuinely needed.

## On the real server (later)

Once the monitor runs under systemd (Phase 2), the database is live data,
not test data: do not wipe it. Use the built-in retention instead
(`PRUNE_TABLES`, `RETENTION_DAYS`, `PRUNE_INTERVAL_MIN`) and, if the file
size must actually shrink, a `VACUUM` during a maintenance window.
