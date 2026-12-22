"""Read-only HTTP API for the cpu-monitor database (FastAPI).

Run from the cpu-monitor directory:

    python3 -m uvicorn web.api:app --host 127.0.0.1 --port 8000

Endpoints (also documented at /docs):
    GET /             dashboard page (static/index.html)
    GET /api          service info
    GET /api/summary  dashboard payload: health + host + latest in one request
    GET /api/health   database status + sample freshness (stale detection)
    GET /api/host     hostname, boot time, live uptime
    GET /api/latest   latest CPU, memory, swap and disk snapshot
    GET /api/cpu      bucketed CPU usage history for charts (1h / 3h / 5h)
    GET /api/memory   bucketed RAM usage history for charts (1h / 3h / 5h)
    GET /api/logs     parsed tail of the monitor log file (read-only)

The API never writes to the database: connections are opened with mode=rw
(so a missing database is not silently created) and PRAGMA query_only = ON.
Each request opens and closes its own connection; SQLite WAL mode lets these
reads run while monitor.py is writing.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import database  # noqa: E402
import log_paths  # noqa: E402

# A sample every 5 s -> 15 s without a new one means three ticks are missing.
STALE_AFTER_SECONDS = 15.0

# Logs: only the tail of the file is read per request, and only an allowlisted
# set of sources/levels/date ranges can be requested.
LOG_SOURCE = "monitor"
LOG_READ_LIMIT_BYTES = 1_000_000
LOG_LINE_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),(\d{3})\s+"
    r"(DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+(.*)$"
)
LOG_SINCE_SECONDS: dict[str, int | None] = {
    "1h": 3600,
    "24h": 24 * 3600,
    "7d": 7 * 24 * 3600,
    "all": None,
}

# Metric history charts: range -> (window seconds, aggregation bucket seconds).
# Buckets keep chart payloads small while min/max preserve spike information.
HISTORY_RANGES: dict[str, tuple[int, int]] = {
    "1h": (60 * 60, 30),
    "3h": (3 * 60 * 60, 60),
    "5h": (5 * 60 * 60, 120),
}

STATIC_DIR = Path(__file__).resolve().parent / "static"

logger = logging.getLogger("cpu_monitor.api")

app = FastAPI(
    title="CPU Monitor API",
    description="Read-only API for the CPU / memory / disk monitor database.",
    version="0.7.0",
)

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


# ---------------------------------------------------------------------------
# Response models
# ---------------------------------------------------------------------------

class HealthResponse(BaseModel):
    ok: bool
    database: str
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
    # Load averages commented out pending decision:
    # load_1m: float | None = None
    # load_5m: float | None = None
    # load_15m: float | None = None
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


class SummaryResponse(BaseModel):
    """Single-call dashboard payload (one connection, one consistent snapshot)."""

    health: HealthResponse
    host: HostResponse | None = None
    latest: LatestResponse | None = None


class CpuHistoryPoint(BaseModel):
    timestamp: str
    cpu_usage: float
    min_usage: float
    max_usage: float
    samples: int


class CpuHistoryResponse(BaseModel):
    range: str
    start: str
    end: str
    bucket_seconds: int
    points: list[CpuHistoryPoint]
    point_count: int
    samples_read: int


class MemoryHistoryPoint(BaseModel):
    timestamp: str
    memory_usage: float
    min_usage: float
    max_usage: float
    samples: int


class MemoryHistoryResponse(BaseModel):
    range: str
    start: str
    end: str
    bucket_seconds: int
    points: list[MemoryHistoryPoint]
    point_count: int
    samples_read: int


class LogEntry(BaseModel):
    timestamp: str
    level: str
    source: str
    message: str


class LogsResponse(BaseModel):
    exists: bool
    generated_at: str
    total_matched: int
    returned: int
    truncated: bool
    page: int
    total_pages: int
    entries: list[LogEntry]


# ---------------------------------------------------------------------------
# Database access
# ---------------------------------------------------------------------------

class DatabaseUnavailable(RuntimeError):
    """The database cannot be opened / is temporarily unavailable (HTTP 503)."""


class DatabaseQueryError(RuntimeError):
    """A query failed after opening the DB; details stay in server logs (HTTP 500)."""


# SQLite OperationalError messages that mean "temporarily unavailable" rather
# than "the query/schema is broken".
_UNAVAILABLE_HINTS = (
    "unable to open database file",
    "database is locked",
    "disk i/o error",
    "readonly database",
)


@contextmanager
def _db():
    """Yield a SELECT-only connection and always close it.

    Connection/setup failures raise DatabaseUnavailable (generic 503).
    Query failures raise DatabaseQueryError (generic 500) so internal SQL
    error text is never sent to clients.
    """
    uri = f"{database.DB_PATH.resolve().as_uri()}?mode=rw"
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=5.0)
    except sqlite3.Error as exc:
        logger.warning("database unavailable: %s", exc)
        raise DatabaseUnavailable("database unavailable") from exc
    try:
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
        except sqlite3.Error as exc:
            logger.warning("database unavailable during setup: %s", exc)
            raise DatabaseUnavailable("database unavailable") from exc
        try:
            yield connection
        except sqlite3.OperationalError as exc:
            message = str(exc).lower()
            if any(hint in message for hint in _UNAVAILABLE_HINTS):
                logger.warning("database unavailable during query: %s", exc)
                raise DatabaseUnavailable("database unavailable") from exc
            raise DatabaseQueryError("database query failed") from exc
        except sqlite3.Error as exc:
            raise DatabaseQueryError("database query failed") from exc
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


def _build_health(latest: str | None) -> HealthResponse:
    """Health payload from the newest sample timestamp, guarding bad formats."""
    age: float | None = None
    if latest is not None:
        try:
            latest_dt = datetime.fromisoformat(latest)
            if latest_dt.tzinfo is None:
                raise ValueError("timestamp is missing a timezone offset")
            age = max(0.0, (datetime.now(timezone.utc) - latest_dt).total_seconds())
        except ValueError:
            return HealthResponse(
                ok=False,
                database="ok",
                latest_timestamp=None,
                stale=True,
                error="invalid latest timestamp",
            )
    return HealthResponse(
        ok=True,
        database="ok",
        latest_timestamp=latest,
        age_seconds=round(age, 1) if age is not None else None,
        stale=age is None or age > STALE_AFTER_SECONDS,
    )


def _health_error() -> HealthResponse:
    return HealthResponse(
        ok=False,
        database="error",
        stale=True,
        error="database unavailable",
    )


def _fetch_host(connection: sqlite3.Connection) -> HostResponse | None:
    row = connection.execute(
        """
        SELECT hostname, boot_time, booted_utc, uptime_seconds, updated_at
        FROM host_uptime
        LIMIT 1
        """
    ).fetchone()
    return HostResponse(**dict(row)) if row is not None else None


def _fetch_snapshot(connection: sqlite3.Connection) -> LatestResponse | None:
    """Latest CPU/memory/disk snapshot; None when no samples exist yet.

    The newest timestamp is derived from the fetched rows themselves, so no
    extra MAX() aggregate query is needed.
    """
    cpu_row = connection.execute(
        """
        SELECT timestamp, cpu_usage, cpu_count
        -- Load averages commented out pending decision:
        -- , load_1m, load_5m, load_15m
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

    timestamps = [row["timestamp"] for row in (cpu_row, mem_row) if row is not None]
    if disk_rows:
        timestamps.append(disk_rows[0]["timestamp"])
    if not timestamps:
        return None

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
        timestamp=max(timestamps), cpu=cpu, memory=memory, swap=swap, disk=disk
    )


def _history_buckets(
    connection: sqlite3.Connection, table: str, column: str, range_key: str
) -> tuple[datetime, datetime, int, int, list[tuple[int, float, float, float, int]]]:
    """Aggregate a metric column into fixed time buckets for the chart endpoints.

    ``table`` and ``column`` are internal constants, never user input.
    Returns (start_dt, end_dt, bucket_seconds, samples_read, buckets) where
    each bucket is (bucket_start_epoch, avg, min, max, samples), oldest first.
    """
    window_seconds, bucket_seconds = HISTORY_RANGES[range_key]
    end_dt = datetime.now(timezone.utc)
    start_dt = end_dt - timedelta(seconds=window_seconds)
    cutoff = start_dt.isoformat(timespec="milliseconds")
    rows = connection.execute(
        f"SELECT timestamp, {column} FROM {table} "
        "WHERE timestamp >= ? ORDER BY timestamp ASC",
        (cutoff,),
    ).fetchall()

    buckets: dict[int, dict[str, float | int]] = {}
    for row in rows:
        moment = datetime.fromisoformat(row["timestamp"])
        epoch = int(moment.timestamp())
        bucket_start = epoch - (epoch % bucket_seconds)
        bucket = buckets.setdefault(
            bucket_start,
            {"total": 0.0, "min": float("inf"), "max": float("-inf"), "samples": 0},
        )
        value = float(row[column])
        bucket["total"] += value
        bucket["min"] = min(bucket["min"], value)
        bucket["max"] = max(bucket["max"], value)
        bucket["samples"] += 1

    aggregated: list[tuple[int, float, float, float, int]] = []
    for bucket_start in sorted(buckets):
        bucket = buckets[bucket_start]
        samples = int(bucket["samples"])
        aggregated.append(
            (
                bucket_start,
                round(float(bucket["total"]) / samples, 1),
                round(float(bucket["min"]), 1),
                round(float(bucket["max"]), 1),
                samples,
            )
        )
    return start_dt, end_dt, bucket_seconds, len(rows), aggregated


def _fetch_cpu_history(
    connection: sqlite3.Connection, range_key: str
) -> CpuHistoryResponse:
    """Bucketed CPU usage series, oldest bucket first, for the chart endpoint."""
    start_dt, end_dt, bucket_seconds, samples_read, buckets = _history_buckets(
        connection, "cpu_metrics", "cpu_usage", range_key
    )
    points = [
        CpuHistoryPoint(
            timestamp=datetime.fromtimestamp(
                bucket_start, tz=timezone.utc
            ).isoformat(timespec="milliseconds"),
            cpu_usage=average,
            min_usage=minimum,
            max_usage=maximum,
            samples=samples,
        )
        for bucket_start, average, minimum, maximum, samples in buckets
    ]
    return CpuHistoryResponse(
        range=range_key,
        start=start_dt.isoformat(timespec="milliseconds"),
        end=end_dt.isoformat(timespec="milliseconds"),
        bucket_seconds=bucket_seconds,
        points=points,
        point_count=len(points),
        samples_read=samples_read,
    )


def _fetch_memory_history(
    connection: sqlite3.Connection, range_key: str
) -> MemoryHistoryResponse:
    """Bucketed RAM usage (percent) series, oldest bucket first."""
    start_dt, end_dt, bucket_seconds, samples_read, buckets = _history_buckets(
        connection, "memory_metrics", "percent", range_key
    )
    points = [
        MemoryHistoryPoint(
            timestamp=datetime.fromtimestamp(
                bucket_start, tz=timezone.utc
            ).isoformat(timespec="milliseconds"),
            memory_usage=average,
            min_usage=minimum,
            max_usage=maximum,
            samples=samples,
        )
        for bucket_start, average, minimum, maximum, samples in buckets
    ]
    return MemoryHistoryResponse(
        range=range_key,
        start=start_dt.isoformat(timespec="milliseconds"),
        end=end_dt.isoformat(timespec="milliseconds"),
        bucket_seconds=bucket_seconds,
        points=points,
        point_count=len(points),
        samples_read=samples_read,
    )


# ---------------------------------------------------------------------------
# Log file reading
# ---------------------------------------------------------------------------

def _parse_log_tail(path: Path) -> tuple[list[dict], bool]:
    """Parse monitor log lines from the tail of a file, oldest entry first.

    Returns (entries, tail_cut). Continuation lines (e.g. tracebacks) are
    appended to the previous entry's message. Lines before the read window
    that do not match the log format are skipped.
    """
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        tail_cut = size > LOG_READ_LIMIT_BYTES
        if tail_cut:
            handle.seek(size - LOG_READ_LIMIT_BYTES)
            handle.readline()  # discard the partial first line
        else:
            handle.seek(0)
        data = handle.read()

    text = data.decode("utf-8", errors="replace")
    entries: list[dict] = []
    for raw_line in text.splitlines():
        line = raw_line.rstrip("\r")
        match = LOG_LINE_RE.match(line)
        if match is not None:
            stamp, millis, level, message = match.groups()
            try:
                parsed = datetime.strptime(
                    f"{stamp}.{millis}", "%Y-%m-%d %H:%M:%S.%f"
                ).astimezone()
            except ValueError:
                continue
            entries.append(
                {
                    "dt": parsed,
                    "level": level,
                    "source": LOG_SOURCE,
                    "message": message,
                }
            )
        elif entries and line.strip():
            entries[-1]["message"] += "\n" + line
    return entries, tail_cut


def _filter_log_entries(
    entries: list[dict],
    *,
    level: str | None,
    source: str | None,
    search: str | None,
    since: str,
) -> list[dict]:
    """Apply the allowlisted filters and return matches newest-first."""
    seconds = LOG_SINCE_SECONDS[since]
    cutoff = (
        datetime.now(timezone.utc) - timedelta(seconds=seconds)
        if seconds is not None
        else None
    )
    needle = search.strip().casefold() if search else ""
    matched: list[dict] = []
    for entry in entries:
        if level is not None and entry["level"] != level:
            continue
        if source is not None and entry["source"] != source:
            continue
        if cutoff is not None and entry["dt"] < cutoff:
            continue
        if needle:
            haystack = f"{entry['message']}\n{entry['level']}\n{entry['source']}"
            if needle not in haystack.casefold():
                continue
        matched.append(entry)
    matched.reverse()
    return matched


@app.middleware("http")
async def no_store_responses(request: Request, call_next):
    """API data and dashboard assets change live; never cache them locally."""
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """Return a generic JSON 500; details go to the server log only."""
    logger.exception("unhandled error while serving %s %s", request.method,
                     request.url.path)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error"},
        headers={"Cache-Control": "no-store"},
    )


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
        "endpoints": [
            "/api/summary", "/api/health", "/api/host", "/api/latest",
            "/api/cpu", "/api/memory", "/api/logs",
        ],
    }


@app.get(
    "/api/summary",
    response_model=SummaryResponse,
    responses={503: {"model": SummaryResponse}},
    tags=["metrics"],
)
def summary():
    """Dashboard payload: health, host and latest from one connection.

    Unlike the granular endpoints, an empty database is not an error here:
    host and latest are returned as null with health.ok = true, so a fresh
    install renders as "waiting for data" instead of a failed request.
    """
    try:
        with _db() as connection:
            snapshot = _fetch_snapshot(connection)
            host_row = _fetch_host(connection)
    except DatabaseUnavailable:
        payload = SummaryResponse(health=_health_error())
        return JSONResponse(status_code=503, content=payload.model_dump())

    health_payload = _build_health(
        snapshot.timestamp if snapshot is not None else None
    )
    payload = SummaryResponse(
        health=health_payload, host=host_row, latest=snapshot
    )
    if not health_payload.ok:
        return JSONResponse(status_code=503, content=payload.model_dump())
    return payload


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
    except DatabaseUnavailable:
        payload = _health_error()
        return JSONResponse(status_code=503, content=payload.model_dump())

    payload = _build_health(latest)
    if not payload.ok:
        return JSONResponse(status_code=503, content=payload.model_dump())
    return payload


@app.get("/api/host", response_model=HostResponse, tags=["metrics"])
def host() -> HostResponse:
    """Host identity, boot time and live uptime."""
    try:
        with _db() as connection:
            result = _fetch_host(connection)
    except DatabaseUnavailable as exc:
        raise HTTPException(status_code=503, detail="database unavailable") from exc
    if result is None:
        raise HTTPException(status_code=404, detail="no host data recorded yet")
    return result


@app.get("/api/latest", response_model=LatestResponse, tags=["metrics"])
def latest() -> LatestResponse:
    """Most recent CPU, memory, swap and disk snapshot."""
    try:
        with _db() as connection:
            snapshot = _fetch_snapshot(connection)
    except DatabaseUnavailable as exc:
        raise HTTPException(status_code=503, detail="database unavailable") from exc
    if snapshot is None:
        raise HTTPException(status_code=404, detail="no samples recorded yet")
    return snapshot


@app.get("/api/cpu", response_model=CpuHistoryResponse, tags=["metrics"])
def cpu_history(range: Literal["1h", "3h", "5h"] = "1h") -> CpuHistoryResponse:
    """CPU usage history for charts, aggregated into fixed time buckets.

    An empty range or database returns 200 with points=[] so the dashboard can
    show a meaningful "no samples" state instead of an error.
    """
    try:
        with _db() as connection:
            return _fetch_cpu_history(connection, range)
    except DatabaseUnavailable as exc:
        raise HTTPException(status_code=503, detail="database unavailable") from exc


@app.get("/api/memory", response_model=MemoryHistoryResponse, tags=["metrics"])
def memory_history(range: Literal["1h", "3h", "5h"] = "1h") -> MemoryHistoryResponse:
    """RAM usage history for charts, aggregated into fixed time buckets.

    An empty range or database returns 200 with points=[] so the dashboard can
    show a meaningful "no samples" state instead of an error.
    """
    try:
        with _db() as connection:
            return _fetch_memory_history(connection, range)
    except DatabaseUnavailable as exc:
        raise HTTPException(status_code=503, detail="database unavailable") from exc


@app.get(
    "/api/logs",
    response_model=LogsResponse,
    responses={503: {"description": "log file cannot be read"}},
    tags=["logs"],
)
def logs(
    lines: int = Query(200, ge=1, le=1000),
    page: int = Query(1, ge=1),
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] | None = None,
    source: Literal["monitor"] | None = None,
    search: str | None = Query(None, max_length=200),
    since: Literal["1h", "24h", "7d", "all"] = "24h",
) -> LogsResponse:
    """Tail of the monitor log file, newest entries first, paginated.

    ``lines`` is the page size and ``page`` is 1-based. A page past the end is
    clamped to the last page and the effective page is returned in ``page``.
    A missing log file is not an error: exists=false with no entries lets the
    dashboard show a friendly empty state.
    """
    path = log_paths.resolve_log_path()
    now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    if not path.exists():
        return LogsResponse(
            exists=False,
            generated_at=now,
            total_matched=0,
            returned=0,
            truncated=False,
            page=1,
            total_pages=1,
            entries=[],
        )
    if not path.is_file():
        logger.warning("log path is not a regular file")
        raise HTTPException(status_code=503, detail="log file unavailable")
    try:
        parsed, tail_cut = _parse_log_tail(path)
    except OSError as exc:
        logger.warning("cannot read log file: %s", exc)
        raise HTTPException(status_code=503, detail="log file unavailable") from exc

    matched = _filter_log_entries(
        parsed, level=level, source=source, search=search, since=since
    )
    total_matched = len(matched)
    total_pages = max(1, -(-total_matched // lines))
    page = min(page, total_pages)
    start = (page - 1) * lines
    selected = matched[start:start + lines]
    entries = [
        LogEntry(
            timestamp=entry["dt"].isoformat(timespec="milliseconds"),
            level=entry["level"],
            source=entry["source"],
            message=entry["message"],
        )
        for entry in selected
    ]
    return LogsResponse(
        exists=True,
        generated_at=now,
        total_matched=total_matched,
        returned=len(entries),
        truncated=tail_cut or total_matched > len(entries),
        page=page,
        total_pages=total_pages,
        entries=entries,
    )
