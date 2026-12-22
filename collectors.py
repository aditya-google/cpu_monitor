"""Pure metric collectors.

Read the system, return plain dicts. No database, no logging, no config -
which is what makes each one testable on its own:

    python -c "import collectors; print(collectors.collect_disk_metrics())"
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import socket
import time
import psutil

SAMPLE_SECONDS = 1.0

# Pseudo / in-memory filesystems that say nothing about storage capacity.
_PSEUDO_FS = frozenset({
    "tmpfs", "devtmpfs", "devfs", "squashfs", "overlay", "aufs",
    "proc", "sysfs", "cgroup", "cgroup2", "pstore", "debugfs",
    "tracefs", "securityfs", "configfs", "ramfs", "autofs", "nsfs",
    "binfmt_misc", "mqueue", "hugetlbfs", "fusectl", "rpc_pipefs",
    "selinuxfs", "bpf", "efivarfs",
})


def utc_stamp(*, days_ago: int = 0) -> str:
    """Single source of truth for the timestamp format stored in SQLite.

    Fixed-width ISO-8601 UTC with milliseconds, e.g.
    2026-12-16T10:00:00.123+00:00. Uniform width keeps lexicographic
    comparison valid for range queries and retention cutoffs.
    """
    moment = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return moment.isoformat(timespec="milliseconds")

# CPU load averages are commented out pending a decision on whether to keep
# them (they were only displayed in the CPU card detail line):
# def _load_average() -> tuple[float | None, float | None, float | None]:
#     try:
#         return psutil.getloadavg()
#     except (AttributeError, NotImplementedError, OSError):
#         return (None, None, None)


def collect_cpu_metrics(sample_seconds: float = SAMPLE_SECONDS) -> dict:
    """One blocking per-core sample; overall usage is the mean of the same
    window, so both numbers describe the same 1 second."""
    per_core = psutil.cpu_percent(interval=sample_seconds, percpu=True)
    cpu_usage = round(sum(per_core) / len(per_core), 1) if per_core else 0.0
    # load_1m, load_5m, load_15m = _load_average()

    return {
        "cpu_usage": cpu_usage,
        "per_core": per_core,
        # Load averages commented out pending decision:
        # "load_1m": load_1m,
        # "load_5m": load_5m,
        # "load_15m": load_15m,
        "cpu_count": psutil.cpu_count(logical=True),
    }


def collect_memory_metrics() -> dict:
    """Bytes only; GiB is a display choice and can be derived at read time."""
    vm = psutil.virtual_memory()
    swap = psutil.swap_memory()

    return {
        "total_bytes": int(vm.total),
        "used_bytes": int(vm.used),
        "available_bytes": int(vm.available),
        "percent": round(float(vm.percent), 1),
        "swap_total_bytes": int(swap.total),
        "swap_used_bytes": int(swap.used),
        "swap_percent": round(float(swap.percent), 1),
    }


def collect_disk_metrics() -> list[dict]:
    """One row per distinct, writable filesystem.

    Skipped, in order:
      - pseudo / in-memory filesystems (by fstype);
      - read-only mounts: they cannot fill up, and read-only images report
        100% permanently, which is pure noise;
      - duplicate mounts of the same device (bind mounts, WSLg): the shortest
        mountpoint wins, so ``/`` is reported instead of ``/mnt/wslg/distro``.

    A mount that cannot be read (stale NFS, root-only directories) is skipped
    rather than raising, so one bad mount cannot cost the whole tick.
    """
    rows: dict[str, dict] = {}

    for part in psutil.disk_partitions(all=False):
        if part.fstype in _PSEUDO_FS or part.fstype.startswith("fuse."):
            continue
        if "ro" in part.opts.split(","):
            continue

        try:
            usage = psutil.disk_usage(part.mountpoint)
        except OSError:
            continue
        if usage.total <= 0:
            continue

        row = {
            "mountpoint": part.mountpoint,
            "device": part.device,
            "fstype": part.fstype,
            "total_bytes": int(usage.total),
            "used_bytes": int(usage.used),
            "free_bytes": int(usage.free),
            "percent": round(usage.used * 100.0 / usage.total, 1),
        }

        # Dedupe by device; mounts with no device (rare) keep their own key.
        key = part.device or part.mountpoint
        current = rows.get(key)
        if current is None or len(part.mountpoint) < len(current["mountpoint"]):
            rows[key] = row

    return list(rows.values())

def collect_host_info() -> dict:
    """Boot time and identity.

    Uptime is returned for logging convenience but is never stored: it is
    derived from boot_time at read time, so storing it per tick would write
    the same fact thousands of times a day.
    """
    boot_time = psutil.boot_time()  # epoch seconds; /proc/stat btime on Linux
    return {
        "hostname": socket.gethostname(),
        "boot_time": int(boot_time),
        "uptime_seconds": max(0, int(time.time() - boot_time)),
    }
