#!/usr/bin/env bash
# Local SOP step 1: wipe the monitor database before a test run.
#
# Refuses to run while THIS project's monitor.py is running - however it was
# started: `python3 monitor.py` from the project directory,
# `python3 /full/path/monitor.py`, or via project-agent (which also launches
# the absolute script path). Detection resolves each python process's script
# argument against its /proc/<pid>/cwd to an absolute real path and compares
# it with this repository's monitor.py; a plain `pgrep -f "python3 monitor.py"`
# would miss the absolute-path and agent-launched forms.
#
# Why wipe instead of DELETE: SQLite returns deleted pages to its freelist for
# reuse but never shrinks the file. Removing the files is the only way to
# reclaim local disk space and to guarantee a clean state (no rows from
# earlier formats or test seeds).
set -euo pipefail

cd "$(dirname "$0")/.."
REPO_DIR="$(pwd -P)"
MONITOR_SCRIPT="$REPO_DIR/monitor.py"

if pids="$(python3 - "$MONITOR_SCRIPT" <<'PY'
import os
import sys

target = os.path.realpath(sys.argv[1])
me, parent = os.getpid(), os.getppid()
found = []

for entry in os.listdir("/proc"):
    if not entry.isdigit():
        continue
    pid = int(entry)
    if pid in (me, parent):
        continue
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as handle:
            raw = handle.read()
    except OSError:
        continue
    if not raw:
        continue
    args = [
        part.decode("utf-8", "replace")
        for part in raw.rstrip(b"\0").split(b"\0")
    ]
    if not args or "python" not in os.path.basename(args[0]):
        continue
    try:
        cwd = os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        cwd = "/"
    for arg in args[1:]:
        if arg.startswith("-") or not arg.endswith(".py"):
            continue
        candidate = arg if os.path.isabs(arg) else os.path.join(cwd, arg)
        if os.path.realpath(candidate) == target:
            found.append(str(pid))
            break

if found:
    print(" ".join(found))
    raise SystemExit(0)
raise SystemExit(1)
PY
)"; then
    echo "monitor.py is running (pid $pids) - stop it first (kill -TERM $pids)" >&2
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
