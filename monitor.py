
import logging
import os
import signal
import time
from datetime import datetime, timezone

import psutil

from database import initialize_database, save_metrics

INTERVAL = int(os.getenv("CPU_MONITOR_INTERVAL", "5"))
SAMPLE_SECONDS = float(os.getenv("CPU_MONITOR_SAMPLE", "1"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)

log = logging.getLogger("cpu-monitor")

_running = True


def handle_stop(signum, frame):
    global _running
    log.info("Received shutdown signal: %s", signum)
    _running = False


def collect_cpu_metrics(sample_seconds=SAMPLE_SECONDS):

    per_core = psutil.cpu_percent(
        interval=sample_seconds,
        percpu=True
    )

    cpu_usage = (
        round(sum(per_core) / len(per_core), 2)
        if per_core else 0.0
    )

    try:
        load_1m, load_5m, load_15m = os.getloadavg()
    except (OSError, AttributeError):
        load_1m = load_5m = load_15m = None

    metrics = {
        "timestamp": datetime.now(timezone.utc).isoformat(
            timespec="milliseconds"
        ),
        "cpu_usage": cpu_usage,
        "per_core": per_core,
        "load_1m": load_1m,
        "load_5m": load_5m,
        "load_15m": load_15m,
        "cpu_count": psutil.cpu_count(logical=True)
    }

    return metrics


def main():

    signal.signal(signal.SIGINT, handle_stop)
    signal.signal(signal.SIGTERM, handle_stop)

    initialize_database()

    log.info(
        "CPU monitor started: interval=%s seconds, sample=%s seconds",
        INTERVAL,
        SAMPLE_SECONDS
    )

    while _running:

        started = time.monotonic()

        try:
            metrics = collect_cpu_metrics()

            save_metrics(metrics)

            log.info(
                "CPU: %s%% | Load average (1m): %s",
                metrics["cpu_usage"],
                metrics["load_1m"]
            )

        except Exception:
            log.exception("Failed to collect or save CPU metrics")

        deadline = started + INTERVAL

        while _running:
            remaining = deadline - time.monotonic()

            if remaining <= 0:
                break

            time.sleep(min(0.5, remaining))

    log.info("CPU monitor stopped")


if __name__ == "__main__":
    main()
