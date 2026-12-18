"""CPU / memory / disk

Every INTERVAL seconds: take one sample, write it atomically, warn on
thresholds, and prune old rows once an hour.
"""

from __future__ import annotations

import logging
import os
import signal
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

import collectors
import database
import log_paths

LOG_FORMAT = "%(asctime)s %(levelname)-8s %(message)s"
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3

_running = True
# key -> monotonic time of the last warning, for cooldown + recovery logging
_alerts: dict[str, float] = {}

_identity: tuple[str, int] | None = None   # (hostname, boot_time) last written
log = logging.getLogger("monitor")


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    return int(_env_float(name, float(default)))


def _env_list(name: str, default: str) -> list[str]:
    raw = os.environ.get(name, default)
    return [item.strip() for item in raw.split(",") if item.strip()]


INTERVAL = _env_float("CPU_MONITOR_INTERVAL", 5.0)
SAMPLE_SECONDS = _env_float("CPU_MONITOR_SAMPLE", 1.0)

MEM_WARN_PERCENT = _env_float("MEM_WARN_PERCENT", 90.0)
SWAP_WARN_PERCENT = _env_float("SWAP_WARN_PERCENT", 50.0)
DISK_WARN_PERCENT = _env_float("DISK_WARN_PERCENT", 85.0)
WARN_COOLDOWN_SECONDS = _env_float("WARN_COOLDOWN_MIN", 15.0) * 60.0

RETENTION_DAYS = _env_int("RETENTION_DAYS", 30)
PRUNE_INTERVAL_SECONDS = _env_float("PRUNE_INTERVAL_MIN", 60.0) * 60.0
PRUNE_TABLES = _env_list(
    "PRUNE_TABLES", "cpu_metrics,memory_metrics,disk_metrics"
)


def _handle_stop(signum, _frame):
    global _running
    _running = False
    log.info("received signal %s, stopping after this tick", signum)


def _evaluate(key: str, value: float, limit: float, label: str) -> None:
    """Warn on the transition into trouble, then at most once per cooldown."""
    if value < limit:
        if _alerts.pop(key, None) is not None:
            log.info("%s back under %.0f%% (now %.1f%%)", label, limit, value)
        return
    now = time.monotonic()
    if now - _alerts.get(key, -WARN_COOLDOWN_SECONDS) >= WARN_COOLDOWN_SECONDS:
        log.warning("%s at %.1f%% (limit %.0f%%)", label, value, limit)
        _alerts[key] = now


def check_thresholds(memory: dict | None, disk_rows: list[dict] | None) -> None:
    if memory is not None:
        _evaluate("memory", memory["percent"], MEM_WARN_PERCENT, "RAM")
        if memory["swap_total_bytes"] > 0:
            _evaluate("swap", memory["swap_percent"], SWAP_WARN_PERCENT, "swap")
        else:
            _alerts.pop("swap", None)
    for row in disk_rows or []:
        _evaluate(f"disk:{row['mountpoint']}", row["percent"],
                  DISK_WARN_PERCENT, f"disk {row['mountpoint']}")


def _log_summary(cpu, memory, disk_rows) -> None:
    parts = []
    if cpu is not None:
        parts.append(f"cpu={cpu['cpu_usage']:.1f}%")
    if memory is not None:
        parts.append(f"mem={memory['percent']:.1f}%")
        parts.append(f"swap={memory['swap_percent']:.1f}%")
    if disk_rows:
        worst = max(disk_rows, key=lambda row: row["percent"])
        parts.append(
            f"disk={worst['percent']:.1f}% ({worst['mountpoint']}, "
            f"{len(disk_rows)} mounts)"
        )
    if parts:
        log.info(" | ".join(parts))


def _collect(cpu, memory, disk):
    try:
        cpu = collectors.collect_cpu_metrics(SAMPLE_SECONDS)
    except Exception:
        log.exception("cpu collection failed")
        cpu = None
    try:
        memory = collectors.collect_memory_metrics()
    except Exception:
        log.exception("memory collection failed")
        memory = None
    try:
        disk = collectors.collect_disk_metrics()
    except Exception:
        log.exception("disk collection failed")
        disk = None
    return cpu, memory, disk


def _configure_logging() -> Path | None:
    """Log to the console as before, plus a rotating file the dashboard tails.

    Returns the log file path, or None if the file could not be opened (the
    monitor still runs with console logging only).
    """
    formatter = logging.Formatter(LOG_FORMAT)
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    handlers[0].setFormatter(formatter)

    log_file = log_paths.resolve_log_path()
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_file,
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
    except OSError as exc:
        logging.basicConfig(level=logging.INFO, handlers=handlers)
        log.warning(
            "cannot open log file %s (%s); logging to console only",
            log_file, exc,
        )
        return None

    file_handler.setFormatter(formatter)
    handlers.append(file_handler)
    logging.basicConfig(level=logging.INFO, handlers=handlers)
    return log_file


def main() -> None:
    if not sys.platform.startswith("linux"):
        logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
        log.error(
            "monitor.py supports Linux only (WSL2 counts as Linux); "
            "detected platform %r",
            sys.platform,
        )
        raise SystemExit(2)
    log_file = _configure_logging()
    if log_file is not None:
        log.info("log file: %s", log_file)
    signal.signal(signal.SIGINT, _handle_stop)
    signal.signal(signal.SIGTERM, _handle_stop)

    if SAMPLE_SECONDS >= INTERVAL:
        log.warning(
            "sample window (%.1fs) >= interval (%.1fs); the loop will never "
            "sleep", SAMPLE_SECONDS, INTERVAL,
        )

    database.initialize_database()
    log.info(
        "monitor started: interval=%.0fs sample=%.1fs retention=%dd tables=%s",
        INTERVAL, SAMPLE_SECONDS, RETENTION_DAYS, ",".join(PRUNE_TABLES),
    )

    next_prune = 0.0  # prune on the first tick, catching up after downtime

    while _running:
        started = time.monotonic()

        cpu = memory = disk = None
        cpu, memory, disk = _collect(cpu, memory, disk)

        # Stamped after the blocking CPU sample: CPU's window ends here and
        # memory/disk are read at the same moment, so one timestamp fits all.
        timestamp = collectors.utc_stamp()

        sync_host_info(timestamp)

        try:
            saved = database.save_tick(timestamp, cpu, memory, disk)
            log.debug("saved tick %s: %s", timestamp, saved)
        except Exception:
            log.exception("failed to save tick %s", timestamp)

        if time.monotonic() >= next_prune:
            try:
                cutoff = collectors.utc_stamp(days_ago=RETENTION_DAYS)
                deleted = database.prune(cutoff, PRUNE_TABLES)
                if any(deleted.values()):
                    log.info("pruned rows older than %s: %s", cutoff, deleted)
            except Exception:
                log.exception("retention prune failed")
            # Set even on failure, so a broken prune logs once per interval
            # instead of every 5 seconds.
            next_prune = time.monotonic() + PRUNE_INTERVAL_SECONDS

        check_thresholds(memory, disk)
        _log_summary(cpu, memory, disk)

        deadline = started + INTERVAL
        while _running:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.5, remaining))

    log.info("monitor stopped")

#helper functions
def _format_uptime(seconds: int) -> str:
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    return f"{days}d {hours:02d}h {rest // 60:02d}m"


def sync_host_info(timestamp: str) -> None:
    """Record boot time only when it changes; uptime is computed on read."""
    global _identity
    try:
        info = collectors.collect_host_info()
    except Exception:
        log.exception("host info collection failed")
        return

    identity = (info["hostname"], info["boot_time"])
    if identity == _identity:
        return                      # unchanged: no DB write at all

    try:
        changed, previous = database.save_host_info(info, timestamp)
    except Exception:
        log.exception("failed to store host info")
        return

    _identity = identity
    uptime = _format_uptime(info["uptime_seconds"])
    if previous is None:
        log.info("host %s, up %s (first run)", info["hostname"], uptime)
    elif changed:
        log.warning("reboot detected on %s: up %s", info["hostname"], uptime)
    else:
        log.info("host %s, up %s", info["hostname"], uptime)

if __name__ == "__main__":
    main()
