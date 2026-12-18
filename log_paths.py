"""Shared location of the monitor log file.

monitor.py writes its log here and the dashboard API (web/api.py) tails the
same file. Each checkout (production, test worktree) resolves its own
<project>/logs/monitor.log, so their dashboards read their own logs.

Set CPU_MONITOR_LOG to override the path (absolute paths recommended).
"""

from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_LOG_PATH = PROJECT_ROOT / "logs" / "monitor.log"


def resolve_log_path() -> Path:
    """Return the monitor log path, honouring CPU_MONITOR_LOG."""
    raw = os.environ.get("CPU_MONITOR_LOG", "").strip()
    if not raw:
        return DEFAULT_LOG_PATH
    return Path(raw).expanduser().resolve()
