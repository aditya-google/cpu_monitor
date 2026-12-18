"""Read-only HTTP API for the cpu-monitor database (FastAPI).

Run from the cpu-monitor directory:

    python3 -m uvicorn web.api:app --host 127.0.0.1 --port 8000

Endpoints (also documented at /docs):
    GET /             dashboard page (static/index.html)
    GET /api          service info
    GET /api/health   database status + sample freshness (stale detection)
    GET /api/host     hostname, boot time, live uptime
    GET /api/latest   latest CPU, memory, swap and disk snapshot

The API never writes to the database: connections are opened with mode=rw
(so a missing database is not silently created) and PRAGMA query_only = ON.
Each request opens and closes its own connection; SQLite WAL mode lets these
reads run while monitor.py is writing.
"""

from __future__ import annotations

import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import database  # noqa: E402

# A sample every 5 s -> 15 s without a new one means three ticks are missing.
STALE_AFTER_SECONDS = 15.0

STATIC_DIR = Path(__file__).resolve().parent / "static"

app = FastAPI(
    title="CPU Monitor API",
    description="Read-only API for the CPU / memory / disk monitor database.",
    version="0.1.0",
)

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


# ---------------------------------------------------------------------------
# Response models
# ---------------------------------------------------------------------------

class HealthResponse(BaseModel):
    ok: bool
    database: str
    db_path: str
    latest_timestamp: str | None = None
    age_seconds: float | None = None
    stale: bool = True
    stale_after_seconds: float = STALE_AFTER_SECONDS
    error: str | None = None


class HostResponse(BaseModel):
    hostname: str
    boot_time: int
    booted_utc: str
    uptime_seconds: int
    updated_at: str


class CpuSnapshot(BaseModel):
    timestamp: str
    cpu_usage: float
    load_1m: float | None = None
    load_5m: float | None = None
    load_15m: float | None = None
    cpu_count: int | None = None


class MemorySnapshot(BaseModel):
    timestamp: str
    total_bytes: int
    used_bytes: int
    available_bytes: int
    percent: float


class SwapSnapshot(BaseModel):
    total_bytes: int
    used_bytes: int
    percent: float


class DiskMount(BaseModel):
    mountpoint: str
    device: str
    fstype: str
    total_bytes: int
    used_bytes: int
    free_bytes: int
    percent: float


class DiskSnapshot(BaseModel):
    timestamp: str
    mounts: list[DiskMount]
    worst: DiskMount


class LatestResponse(BaseModel):
    timestamp: str
    cpu: CpuSnapshot | None = None
    memory: MemorySnapshot | None = None
    swap: SwapSnapshot | None = None
    disk: DiskSnapshot | None = None


# ---------------------------------------------------------------------------
# Database access
# ---------------------------------------------------------------------------

class DatabaseUnavailable(RuntimeError):
    """The database cannot be opened or queried."""


@contextmanager
def _db():
    """Yield a SELECT-only connection and always close it."""
    uri = f"{database.DB_PATH.resolve().as_uri()}?mode=rw"
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=5.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
    except sqlite3.Error as exc:
        raise DatabaseUnavailable(f"cannot open database: {exc}") from exc
    try:
        yield connection
    except sqlite3.Error as exc:
        raise DatabaseUnavailable(str(exc)) from exc
    finally:
        connection.close()


def _latest_timestamp(connection: sqlite3.Connection) -> str | None:
    row = connection.execute(
        """
        SELECT MAX(timestamp) FROM (
            SELECT MAX(timestamp) AS timestamp FROM cpu_metrics
            UNION ALL
            SELECT MAX(timestamp) FROM memory_metrics
            UNION ALL
            SELECT MAX(timestamp) FROM disk_metrics
        )
        """
    ).fetchone()
    return row[0] if row is not None else None


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    """Serve the dashboard page."""
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api", tags=["meta"])
def api_info() -> dict:
    return {
        "service": "CPU Monitor API",
        "version": app.version,
        "docs": "/docs",
        "dashboard": "/",
        "endpoints": ["/api/health", "/api/host", "/api/latest"],
    }


@app.get(
    "/api/health",
    response_model=HealthResponse,
    responses={503: {"model": HealthResponse}},
    tags=["meta"],
)
def health():
    """Database status and freshness of the newest sample."""
    try:
        with _db() as connection:
            latest = _latest_timestamp(connection)
    except DatabaseUnavailable as exc:
        payload = HealthResponse(
            ok=False,
            database="error",
            db_path=str(database.DB_PATH),
            stale=True,
            error=str(exc),
        )
        return JSONResponse(status_code=503, content=payload.model_dump())

    age: float | None = None
    if latest is not None:
        latest_dt = datetime.fromisoformat(latest)
        age = max(0.0, (datetime.now(timezone.utc) - latest_dt).total_seconds())

    return HealthResponse(
        ok=True,
        database="ok",
        db_path=str(database.DB_PATH),
        latest_timestamp=latest,
        age_seconds=round(age, 1) if age is not None else None,
        stale=age is None or age > STALE_AFTER_SECONDS,
    )


@app.get("/api/host", response_model=HostResponse, tags=["metrics"])
def host() -> HostResponse:
    """Host identity, boot time and live uptime."""
    try:
        with _db() as connection:
            row = connection.execute(
                """
                SELECT hostname, boot_time, booted_utc, uptime_seconds, updated_at
                FROM host_uptime
                LIMIT 1
                """
            ).fetchone()
    except DatabaseUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if row is None:
        raise HTTPException(status_code=404, detail="no host data recorded yet")
    return HostResponse(**dict(row))


@app.get("/api/latest", response_model=LatestResponse, tags=["metrics"])
def latest() -> LatestResponse:
    """Most recent CPU, memory, swap and disk snapshot."""
    try:
        with _db() as connection:
            cpu_row = connection.execute(
                """
                SELECT timestamp, cpu_usage, load_1m, load_5m, load_15m, cpu_count
                FROM cpu_metrics
                ORDER BY timestamp DESC, id DESC
                LIMIT 1
                """
            ).fetchone()
            mem_row = connection.execute(
                """
                SELECT timestamp, total_bytes, used_bytes, available_bytes,
                       percent, swap_total_bytes, swap_used_bytes, swap_percent
                FROM memory_metrics
                ORDER BY timestamp DESC, id DESC
                LIMIT 1
                """
            ).fetchone()
            disk_rows = connection.execute(
                """
                SELECT timestamp, mountpoint, device, fstype,
                       total_bytes, used_bytes, free_bytes, percent
                FROM disk_metrics
                WHERE timestamp = (SELECT MAX(timestamp) FROM disk_metrics)
                ORDER BY mountpoint
                """
            ).fetchall()
            latest_ts = _latest_timestamp(connection)
    except DatabaseUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    if latest_ts is None:
        raise HTTPException(status_code=404, detail="no samples recorded yet")

    cpu = CpuSnapshot(**dict(cpu_row)) if cpu_row is not None else None

    memory: MemorySnapshot | None = None
    swap: SwapSnapshot | None = None
    if mem_row is not None:
        memory = MemorySnapshot(
            timestamp=mem_row["timestamp"],
            total_bytes=mem_row["total_bytes"],
            used_bytes=mem_row["used_bytes"],
            available_bytes=mem_row["available_bytes"],
            percent=mem_row["percent"],
        )
        swap = SwapSnapshot(
            total_bytes=mem_row["swap_total_bytes"],
            used_bytes=mem_row["swap_used_bytes"],
            percent=mem_row["swap_percent"],
        )

    disk: DiskSnapshot | None = None
    if disk_rows:
        mounts = [
            DiskMount(
                mountpoint=row["mountpoint"],
                device=row["device"],
                fstype=row["fstype"],
                total_bytes=row["total_bytes"],
                used_bytes=row["used_bytes"],
                free_bytes=row["free_bytes"],
                percent=row["percent"],
            )
            for row in disk_rows
        ]
        worst = max(mounts, key=lambda mount: mount.percent)
        disk = DiskSnapshot(
            timestamp=disk_rows[0]["timestamp"], mounts=mounts, worst=worst
        )

    return LatestResponse(
        timestamp=latest_ts, cpu=cpu, memory=memory, swap=swap, disk=disk
    )
