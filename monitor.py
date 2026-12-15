
import psutil
import time
from datetime import datetime, timezone
from database import initialize_database, save_metrics

INTERVAL = 5

def collect_cpu_metrics():

    cpu_usage = psutil.cpu_percent(interval=1)

    per_core = psutil.cpu_percent(
        interval=None,
        percpu=True
    )

    load_average = psutil.getloadavg()

    timestamp = datetime.now(timezone.utc).isoformat(
        timespec="seconds"
    )

    metrics = {
        "timestamp": timestamp,
        "cpu_usage": cpu_usage,
        "per_core": per_core,
        "load_1m": load_average[0],
        "load_5m": load_average[1],
        "load_15m": load_average[2],
        "cpu_count": psutil.cpu_count()
    }

    return metrics


if __name__ == "__main__":

    initialize_database()

    print("CPU Monitor started...")

    while True:

        start_time = time.monotonic()

        data = collect_cpu_metrics()

        save_metrics(data)

        print("\nCPU Metrics")
        print("-------------------------")

        for key, value in data.items():
            print(f"{key}: {value}")

        elapsed = time.monotonic() - start_time

        sleep_time = max(0, INTERVAL - elapsed)

        time.sleep(sleep_time)
