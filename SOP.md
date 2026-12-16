# Local Testing SOP

Phase 1 is local testing only. Running the monitor as a systemd service is Phase 2.

## Normal flow

1. **Run a test at any time.** Tests use their own throwaway database and
   never touch `data/cpu_monitor.db`:

   ```bash
   python3 scripts/test_retention.py
   ```

   It seeds rows with known ages into a temporary database, runs
   `database.prune()` for real, prints PASS/FAIL per check, and deletes the
   scratch file afterwards. Exit code is non-zero if anything failed.

2. **Start the monitor** whenever you want (or leave it stopped while testing):

   ```bash
   python3 monitor.py
   ```

The local database is kept between runs: starting the monitor just keeps
appending to it. Retention (`PRUNE_TABLES`, `RETENTION_DAYS`) handles the
30-day memory window as usual.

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

It refuses to run while `monitor.py` is active, then removes
`data/cpu_monitor.db` and its `-wal` / `-shm` files. This is the only way to
actually reclaim the file's disk space: SQLite returns deleted pages to its
freelist for reuse but never shrinks the file, so wiping beats
`DELETE FROM ...` when a clean start is genuinely needed.

## On the real server (later)

Once the monitor runs under systemd (Phase 2), the database is live data,
not test data: do not wipe it. Use the built-in retention instead
(`PRUNE_TABLES`, `RETENTION_DAYS`, `PRUNE_INTERVAL_MIN`) and, if the file
size must actually shrink, a `VACUUM` during a maintenance window.
