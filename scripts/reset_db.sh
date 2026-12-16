#!/usr/bin/env bash
# Local SOP step 1: wipe the monitor database before a test run.
#
# Why wipe instead of DELETE: SQLite returns deleted pages to its freelist for
# reuse but never shrinks the file. Removing the files is the only way to
# reclaim local disk space and to guarantee a clean state (no rows from
# earlier formats or test seeds).
set -euo pipefail

cd "$(dirname "$0")/.."

if pgrep -f "python3 monitor.py" >/dev/null 2>&1; then
    echo "monitor.py is running - stop it first (kill -TERM <pid>)" >&2
    exit 1
fi

removed=0
for f in data/cpu_monitor.db data/cpu_monitor.db-wal data/cpu_monitor.db-shm; do
    if [ -e "$f" ]; then
        rm -f -- "$f"
        echo "removed $f"
        removed=$((removed + 1))
    fi
done

if [ "$removed" -eq 0 ]; then
    echo "nothing to remove (database already clean)"
fi
echo "local database reset"
