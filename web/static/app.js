"use strict";

const POLL_MS = 5000;

const TABS = {
  monitor: { title: "monitor-test" },
  logs: { title: "Logs" },
  settings: { title: "Settings" },
};

const $ = (id) => document.getElementById(id);

const LOGS_PAGE_SIZE = 10;
const MONTHS = [
  "Jan", "Feb", "Mar", "Apr", "May", "Jun",
  "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
];

let busy = false;
let activeTab = "monitor";
let logsBusy = false;
let logsQueued = false;

const logsState = {
  source: "",
  level: "",
  since: "24h",
  search: "",
  page: 1,
  entries: [],
  meta: null,
  error: null,
};

// -- Formatting helpers ----------------------------------------------------

function fmtBytes(bytes) {
  if (bytes === null || bytes === undefined || Number.isNaN(Number(bytes))) return "—";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let value = Number(bytes);
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(unit === 0 ? 0 : 2)} ${units[unit]}`;
}

function fmtPercent(value) {
  return value === null || value === undefined ? "—" : `${Number(value).toFixed(1)}%`;
}

function fmtNumber(value, digits = 2) {
  return value === null || value === undefined ? "—" : Number(value).toFixed(digits);
}

function fmtUptime(totalSeconds) {
  if (totalSeconds === null || totalSeconds === undefined) return "—";
  const seconds = Math.max(0, Math.floor(Number(totalSeconds)));
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor((seconds % 86400) / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  return `${days}d ${String(hours).padStart(2, "0")}h ${String(minutes).padStart(2, "0")}m`;
}

function parseUtc(text) {
  if (!text) return null;
  // SQLite datetime('...') yields "YYYY-MM-DD HH:MM:SS" in UTC without a zone marker.
  const iso = text.includes("T") ? text : `${text.replace(" ", "T")}Z`;
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? null : date;
}

function fmtDateTime(text) {
  const date = parseUtc(text);
  return date ? date.toLocaleString() : "—";
}

function pad2(value) {
  return String(value).padStart(2, "0");
}

function fmtLogTimestamp(text) {
  const date = parseUtc(text);
  if (!date) return "—";
  return `${MONTHS[date.getMonth()]} ${date.getDate()}, ${date.getFullYear()} ` +
    `${pad2(date.getHours())}:${pad2(date.getMinutes())}:${pad2(date.getSeconds())}`;
}

function rawLogLine(entry) {
  const date = parseUtc(entry.timestamp);
  const level = String(entry.level || "INFO");
  if (!date) return `${entry.timestamp} ${level} ${entry.message}`;
  const stamp = `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())} ` +
    `${pad2(date.getHours())}:${pad2(date.getMinutes())}:${pad2(date.getSeconds())},` +
    String(date.getMilliseconds()).padStart(3, "0");
  return `${stamp} ${level.padEnd(8)} ${entry.message}`;
}

// -- DOM helpers -----------------------------------------------------------

async function getJSON(url) {
  const response = await fetch(url, { cache: "no-store" });
  let body = null;
  try {
    body = await response.json();
  } catch (_) {
    /* non-JSON error body */
  }
  if (!response.ok) {
    const detail =
      (body && (body.error || body.detail || (body.health && body.health.error))) ||
      `HTTP ${response.status}`;
    const error = new Error(detail);
    error.status = response.status;
    throw error;
  }
  return body;
}

function setStatus(kind, label) {
  const el = $("status");
  el.className = `status ${kind}`;
  el.textContent = label;
}

function setText(id, value) {
  $(id).textContent = value;
}

function showMessage(text) {
  const el = $("message");
  if (!text) {
    el.textContent = "";
    el.classList.add("hidden");
    return;
  }
  el.textContent = text;
  el.classList.remove("hidden");
}

// -- Tabs ------------------------------------------------------------------

function activateTab(name) {
  if (!(name in TABS)) name = "monitor";
  activeTab = name;

  for (const button of document.querySelectorAll(".nav-item[data-tab]")) {
    const active = button.dataset.tab === name;
    button.classList.toggle("active", active);
    if (active) {
      button.setAttribute("aria-current", "page");
    } else {
      button.removeAttribute("aria-current");
    }
  }
  for (const key of Object.keys(TABS)) {
    const view = $(`view-${key}`);
    if (view) view.classList.toggle("hidden", key !== name);
  }
  setText("page-title", TABS[name].title);
  if (name === "logs") refreshLogs();
}

// -- Rendering -------------------------------------------------------------

function renderSettings(health) {
  setText("refresh-interval", `Every ${POLL_MS / 1000} seconds (paused while this tab is hidden)`);
  if (health && health.stale_after_seconds !== null && health.stale_after_seconds !== undefined) {
    setText("stale-after", `After ${health.stale_after_seconds} seconds without a new sample`);
  }
}

function renderLatest(latest) {
  if (!latest) {
    setText("cpu-value", "—");
    setText("cpu-detail", "—");
    setText("mem-value", "—");
    setText("mem-detail", "—");
    setText("swap-value", "—");
    setText("swap-detail", "—");
    setText("disk-value", "—");
    setText("disk-worst", "");
    setText("disk-detail", "—");
    $("disk-mounts").querySelector("tbody").replaceChildren();
    return;
  }

  const cpu = latest.cpu;
  if (cpu) {
    setText("cpu-value", fmtPercent(cpu.cpu_usage));
    setText(
      "cpu-detail",
      `Load ${fmtNumber(cpu.load_1m)} / ${fmtNumber(cpu.load_5m)} / ${fmtNumber(cpu.load_15m)} · ${cpu.cpu_count ?? "—"} CPUs`
    );
  } else {
    setText("cpu-value", "—");
    setText("cpu-detail", "no CPU data");
  }

  const memory = latest.memory;
  if (memory) {
    setText("mem-value", fmtPercent(memory.percent));
    setText(
      "mem-detail",
      `Used ${fmtBytes(memory.used_bytes)} of ${fmtBytes(memory.total_bytes)} · ${fmtBytes(memory.available_bytes)} available`
    );
  } else {
    setText("mem-value", "—");
    setText("mem-detail", "no memory data");
  }

  const swap = latest.swap;
  if (swap) {
    setText("swap-value", fmtPercent(swap.percent));
    setText("swap-detail", `Used ${fmtBytes(swap.used_bytes)} of ${fmtBytes(swap.total_bytes)}`);
  } else {
    setText("swap-value", "—");
    setText("swap-detail", "no swap data");
  }

  const disk = latest.disk;
  const tbody = $("disk-mounts").querySelector("tbody");
  tbody.replaceChildren();
  if (disk) {
    setText("disk-value", fmtPercent(disk.worst.percent));
    setText("disk-worst", disk.worst.mountpoint);
    setText(
      "disk-detail",
      `${disk.mounts.length} mount${disk.mounts.length === 1 ? "" : "s"} monitored`
    );
    for (const mount of disk.mounts) {
      const row = document.createElement("tr");
      const name = document.createElement("td");
      name.textContent = mount.mountpoint;
      const usage = document.createElement("td");
      usage.textContent = `${fmtBytes(mount.used_bytes)} / ${fmtBytes(mount.total_bytes)}`;
      const percent = document.createElement("td");
      percent.className = "num";
      percent.textContent = fmtPercent(mount.percent);
      row.append(name, usage, percent);
      tbody.append(row);
    }
  } else {
    setText("disk-value", "—");
    setText("disk-worst", "");
    setText("disk-detail", "no disk data");
  }
}

function renderHost(host) {
  if (!host) {
    setText("uptime-value", "—");
    setText("uptime-detail", "—");
    return;
  }
  setText("uptime-value", fmtUptime(host.uptime_seconds));
  setText("uptime-detail", `Booted ${fmtDateTime(host.booted_utc)}`);
}

// -- Logs ------------------------------------------------------------------

function levelClass(level) {
  switch (level) {
    case "WARNING":
    case "WARN":
      return "warn";
    case "ERROR":
    case "CRITICAL":
      return "error";
    case "DEBUG":
      return "debug";
    default:
      return "info";
  }
}

function levelLabel(level) {
  return level === "WARNING" ? "WARN" : String(level || "INFO");
}

function renderLogs() {
  const tbody = $("logs-tbody");
  tbody.replaceChildren();

  const errorEl = $("logs-error");
  if (logsState.error) {
    errorEl.textContent = logsState.error;
    errorEl.classList.remove("hidden");
  } else {
    errorEl.textContent = "";
    errorEl.classList.add("hidden");
  }

  const meta = logsState.meta;
  renderLogsPagination(meta);
  if (!meta) return;

  const emptyRow = (text) => {
    const row = document.createElement("tr");
    const cell = document.createElement("td");
    cell.colSpan = 4;
    cell.className = "logs-empty-cell";
    cell.textContent = text;
    row.append(cell);
    tbody.append(row);
  };

  if (!meta.exists) {
    emptyRow(`No log file yet at ${meta.log_path}. It will appear once the monitor starts.`);
    return;
  }
  if (logsState.entries.length === 0) {
    emptyRow("No log entries match the current filters.");
    return;
  }

  for (const entry of logsState.entries) {
    const row = document.createElement("tr");

    const time = document.createElement("td");
    time.className = "logs-time";
    time.textContent = fmtLogTimestamp(entry.timestamp);

    const level = document.createElement("td");
    const pill = document.createElement("span");
    pill.className = `level-pill level-${levelClass(entry.level)}`;
    pill.textContent = levelLabel(entry.level);
    level.append(pill);

    const source = document.createElement("td");
    source.className = "logs-source";
    source.textContent = entry.source || "monitor";

    const message = document.createElement("td");
    message.className = "logs-message";
    message.textContent = entry.message || "";

    row.append(time, level, source, message);
    tbody.append(row);
  }
}

function renderLogsPagination(meta) {
  const pagination = $("logs-pagination");
  if (!meta || !meta.exists || !meta.total_matched || !meta.returned) {
    pagination.classList.add("hidden");
    return;
  }
  const page = meta.page || 1;
  const totalPages = meta.total_pages || 1;
  const start = (page - 1) * LOGS_PAGE_SIZE + 1;
  const end = start + meta.returned - 1;
  $("logs-range").textContent = `Showing ${start}–${end} of ${meta.total_matched}`;
  $("logs-page-info").textContent = `Page ${page} of ${totalPages}`;
  $("logs-prev").disabled = page <= 1;
  $("logs-next").disabled = page >= totalPages;
  pagination.classList.remove("hidden");
}

function logsQueryParams(overrides = {}) {
  const params = new URLSearchParams();
  params.set("lines", String(overrides.lines ?? LOGS_PAGE_SIZE));
  params.set("page", String(overrides.page ?? logsState.page));
  params.set("since", logsState.since);
  if (logsState.level) params.set("level", logsState.level);
  if (logsState.source) params.set("source", logsState.source);
  const search = logsState.search.trim();
  if (search) params.set("search", search);
  return params;
}

async function refreshLogs() {
  if (logsBusy) {
    logsQueued = true;
    return;
  }
  logsBusy = true;
  const requestedPage = logsState.page;
  try {
    const data = await getJSON(`/api/logs?${logsQueryParams().toString()}`);
    logsState.error = null;
    logsState.meta = data;
    logsState.entries = Array.isArray(data.entries) ? data.entries : [];
    // The API clamps a page past the end to the last page; only adopt that
    // clamp if the user has not already moved to another page meanwhile.
    if (logsState.page === requestedPage && typeof data.page === "number") {
      logsState.page = data.page;
    }
  } catch (error) {
    logsState.error = error.message;
    logsState.meta = null;
    logsState.entries = [];
  } finally {
    setText("last-updated", `Last fetch: ${new Date().toLocaleTimeString()}`);
    renderLogs();
    logsBusy = false;
    if (logsQueued) {
      logsQueued = false;
      refreshLogs();
    }
  }
}

function syncSearchToggle() {
  const open = !$("logs-search-row").classList.contains("hidden");
  const hasSearch = $("logs-search").value.trim() !== "";
  $("logs-search-toggle").setAttribute("aria-expanded", String(open));
  $("logs-search-toggle").classList.toggle("active", open || hasSearch);
}

function initLogsControls() {
  $("logs-source").addEventListener("change", (event) => {
    logsState.source = event.target.value;
    logsState.page = 1;
    refreshLogs();
  });
  $("logs-level").addEventListener("change", (event) => {
    logsState.level = event.target.value;
    logsState.page = 1;
    refreshLogs();
  });
  $("logs-since").addEventListener("change", (event) => {
    logsState.since = event.target.value;
    logsState.page = 1;
    refreshLogs();
  });

  let searchTimer = null;
  const applySearch = () => {
    const value = $("logs-search").value.trim();
    if (value === logsState.search) return;
    logsState.search = value;
    logsState.page = 1;
    refreshLogs();
  };

  $("logs-search").addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(applySearch, 250);
    syncSearchToggle();
  });
  $("logs-search").addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      clearTimeout(searchTimer);
      applySearch();
    } else if (event.key === "Escape") {
      $("logs-search").value = "";
      clearTimeout(searchTimer);
      applySearch();
      syncSearchToggle();
    }
  });

  $("logs-search-toggle").addEventListener("click", () => {
    const row = $("logs-search-row");
    const open = row.classList.contains("hidden");
    row.classList.toggle("hidden", !open);
    syncSearchToggle();
    if (open) $("logs-search").focus();
  });

  $("logs-search-clear").addEventListener("click", () => {
    clearTimeout(searchTimer);
    $("logs-search").value = "";
    logsState.search = "";
    logsState.page = 1;
    syncSearchToggle();
    refreshLogs();
    $("logs-search").focus();
  });

  $("logs-refresh").addEventListener("click", () => {
    refreshLogs();
  });

  $("logs-prev").addEventListener("click", () => {
    if (logsState.page <= 1) return;
    logsState.page -= 1;
    refreshLogs();
  });

  $("logs-next").addEventListener("click", () => {
    const totalPages = logsState.meta?.total_pages || 1;
    if (logsState.page >= totalPages) return;
    logsState.page += 1;
    refreshLogs();
  });

  $("logs-download").addEventListener("click", async () => {
    let entries = logsState.entries;
    try {
      // Export the whole filtered result (up to the API's 1000-line cap),
      // not just the page currently on screen.
      const params = logsQueryParams({ lines: 1000, page: 1 });
      const data = await getJSON(`/api/logs?${params.toString()}`);
      if (Array.isArray(data.entries)) entries = data.entries;
    } catch (_) {
      /* fall back to the entries currently on screen */
    }
    if (!entries.length) return;
    const text = [...entries].reverse().map(rawLogLine).join("\n") + "\n";
    const blob = new Blob([text], { type: "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = "monitor-logs.log";
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  });
}

// -- Data refresh ----------------------------------------------------------

async function refresh() {
  if (busy) return; // never overlap two refreshes
  busy = true;
  try {
    const summary = await getJSON("/api/summary");
    const health = summary.health || {};
    renderSettings(health);
    renderLatest(summary.latest);
    renderHost(summary.host);

    if (!health.ok) {
      setStatus("error", "Database error");
      showMessage(health.error || "Database unavailable");
    } else if (!summary.latest) {
      setStatus("stale", "Waiting for data");
      showMessage("No samples recorded yet.");
    } else if (health.stale) {
      const age =
        health.age_seconds === null || health.age_seconds === undefined
          ? "no samples yet"
          : `last sample ${Math.round(health.age_seconds)} s ago`;
      setStatus("stale", "Stale");
      showMessage(`Monitor is not writing new data (${age}).`);
    } else if (!summary.host) {
      setStatus("stale", "Waiting for data");
      showMessage("No host information recorded yet.");
    } else {
      setStatus("live", "Live");
      showMessage("");
    }
  } catch (error) {
    setStatus("error", error.status === 503 ? "Database error" : "Unavailable");
    showMessage(error.message);
  } finally {
    setText("last-updated", `Last fetch: ${new Date().toLocaleTimeString()}`);
    busy = false;
  }
}

// Poll after each refresh completes (no setInterval pile-up) and pause while
// the tab is hidden; becoming visible again triggers an immediate refresh.
async function pollLoop() {
  if (!document.hidden) {
    await refresh();
    if (activeTab === "logs") await refreshLogs();
  }
  setTimeout(pollLoop, POLL_MS);
}

for (const button of document.querySelectorAll(".nav-item[data-tab]")) {
  button.addEventListener("click", () => {
    const tab = button.dataset.tab;
    if (location.hash.slice(1) === tab) {
      activateTab(tab);
    } else {
      location.hash = tab; // hashchange handler activates the tab
    }
  });
}
window.addEventListener("hashchange", () => activateTab(location.hash.slice(1)));
initLogsControls();
activateTab(location.hash.slice(1) || "monitor");

renderSettings(null);
pollLoop();
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) {
    refresh();
    if (activeTab === "logs") refreshLogs();
  }
});
