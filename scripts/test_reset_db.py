#!/usr/bin/env python3
"""Tests for scripts/reset_db.sh safety check.

Builds a throwaway copy of the project in a temp directory, starts monitor.py
there in the different launch forms, and checks that the reset script refuses
to delete the database until the monitor has stopped:

  1. `python3 /full/path/monitor.py` (also how project-agent launches it);
  2. `python3 monitor.py` from the project directory (relative path);
  3. monitor stopped -> reset succeeds;
  4. an unrelated python process does not block the reset.
"""

import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
failures: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    status = "PASS" if condition else "FAIL"
    suffix = f"  ({detail})" if detail else ""
    print(f"{status}  {name}{suffix}")
    if not condition:
        failures.append(name)


def make_project(tmp: Path) -> Path:
    project = tmp / "project"
    (project / "scripts").mkdir(parents=True)
    for name in ("monitor.py", "collectors.py", "database.py", "log_paths.py"):
        shutil.copy2(ROOT / name, project / name)
    shutil.copy2(ROOT / "scripts" / "reset_db.sh",
                 project / "scripts" / "reset_db.sh")
    return project


def run_reset(project: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(project / "scripts" / "reset_db.sh")],
        capture_output=True, text=True,
    )


def wait_for_db(project: Path, timeout: float = 8.0) -> bool:
    db = project / "data" / "cpu_monitor.db"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if db.exists():
            return True
        time.sleep(0.1)
    return False


def stop(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=8)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="reset_db_test_") as tmpdir:
        project = make_project(Path(tmpdir))
        db = project / "data" / "cpu_monitor.db"

        # 1. started as `python3 /full/path/monitor.py`
        proc = subprocess.Popen(
            [sys.executable, str(project / "monitor.py")],
            cwd=project, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            check("monitor started with full script path", wait_for_db(project))
            result = run_reset(project)
            check(
                "reset refuses while full-path monitor is running",
                result.returncode != 0
                and "monitor.py is running" in result.stderr,
                f"rc={result.returncode} stderr={result.stderr.strip()!r}",
            )
            check("database untouched when reset refused", db.exists())
        finally:
            stop(proc)

        # 2. started as `python3 monitor.py` from the project directory
        proc = subprocess.Popen(
            [sys.executable, "monitor.py"],
            cwd=project, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            check("monitor started with relative script path",
                  wait_for_db(project))
            result = run_reset(project)
            check(
                "reset refuses while relative-path monitor is running",
                result.returncode != 0
                and "monitor.py is running" in result.stderr,
                f"rc={result.returncode} stderr={result.stderr.strip()!r}",
            )
        finally:
            stop(proc)

        # 3. stopped -> reset succeeds and removes the database
        result = run_reset(project)
        check(
            "reset succeeds after monitor stopped",
            result.returncode == 0 and not db.exists(),
            f"rc={result.returncode} out={result.stdout.strip()!r} "
            f"err={result.stderr.strip()!r}",
        )

        # 4. an unrelated python process must not block the reset
        (project / "data").mkdir(exist_ok=True)
        db.write_bytes(b"placeholder")
        other = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cwd=project,
        )
        try:
            result = run_reset(project)
            check(
                "unrelated python process does not block reset",
                result.returncode == 0 and not db.exists(),
                f"rc={result.returncode} err={result.stderr.strip()!r}",
            )
        finally:
            other.terminate()
            other.wait(timeout=5)

    print()
    if failures:
        print(f"{len(failures)} check(s) FAILED: {', '.join(failures)}")
        return 1
    print("All reset_db.sh checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
