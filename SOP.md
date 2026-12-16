# Local Testing SOP

Phase 1 is local testing only. Running the monitor as a systemd service is Phase 2.

## Before every test run

1. **Stop the monitor** if it is running: `Ctrl-C`, or `kill -TERM <pid>`.

2. **Delete the old rows / database files:**

   ```bash
   ./scripts/reset_db.sh
   ```

   Removes `data/cpu_monitor.db` and its `-wal` / `-shm` files.

   Why wipe instead of `DELETE FROM ...`: SQLite returns deleted pages to its
   freelist for reuse but never shrinks the file. Deleting rows therefore
   does not reclaim local disk space, and leftovers from earlier tests (or
   older timestamp formats) would pollute the next run. Removing the files
   is the only reset that is both space-efficient and clean.

3. **Run the test** you need, for example the retention test:

   ```bash
   python3 scripts/test_retention.py
   ```

   It seeds rows with known ages, runs `database.prune()` for real, and
   prints PASS/FAIL per check. Exit code is non-zero if anything failed.
   The seeded rows stay in the database afterwards, so reset again before
   the next run.

4. **Start the monitor:**

   ```bash
   python3 monitor.py
   ```

## On the real server (later)

Once the monitor runs under systemd (Phase 2), the database is live data,
not test data: do not wipe it. Use the built-in retention instead
(`PRUNE_TABLES`, `RETENTION_DAYS`, `PRUNE_INTERVAL_MIN`) and, if the file
size must actually shrink, a `VACUUM` during a maintenance window.
