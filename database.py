
import sqlite3
from pathlib import Path
from datetime import datetime, timezone

# Database location
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "cpu_monitor.db"


def initialize_database():

    DATA_DIR.mkdir(exist_ok=True)

    with sqlite3.connect(DB_PATH) as connection:

        connection.execute("""
            CREATE TABLE IF NOT EXISTS cpu_metrics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                cpu_usage REAL NOT NULL,
                load_1m REAL,
                load_5m REAL,
                load_15m REAL,
                cpu_count INTEGER
            )
        """)

        connection.execute("""
            CREATE TABLE IF NOT EXISTS cpu_core_metrics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sample_id INTEGER NOT NULL,
                core_number INTEGER NOT NULL,
                usage REAL NOT NULL,

                FOREIGN KEY (sample_id)
                REFERENCES cpu_metrics(id)
                ON DELETE CASCADE
            )
        """)

    print(f"Database initialized: {DB_PATH}")


def save_metrics(metrics):

    with sqlite3.connect(DB_PATH) as connection:

        cursor = connection.execute("""
            INSERT INTO cpu_metrics (
                timestamp,
                cpu_usage,
                load_1m,
                load_5m,
                load_15m,
                cpu_count
            )
            VALUES (?, ?, ?, ?, ?, ?)
        """, (
            metrics["timestamp"],
            metrics["cpu_usage"],
            metrics["load_1m"],
            metrics["load_5m"],
            metrics["load_15m"],
            metrics["cpu_count"]
        ))

        sample_id = cursor.lastrowid

        core_data = [
            (sample_id, index, usage)
            for index, usage in enumerate(metrics["per_core"])
        ]

        connection.executemany("""
            INSERT INTO cpu_core_metrics (
                sample_id,
                core_number,
                usage
            )
            VALUES (?, ?, ?)
        """, core_data)

    print(f"Saved CPU sample: {sample_id}")


if __name__ == "__main__":

    initialize_database()

    # Insert one test reading
    sample = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "cpu_usage": 24.5,
        "per_core": [20.0, 30.0, 25.0, 23.0],
        "load_1m": 0.85,
        "load_5m": 0.70,
        "load_15m": 0.60,
        "cpu_count": 4
    }

    save_metrics(sample)
