"use strict";

const POLL_MS = 5000;

const $ = (id) => document.getElementById(id);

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
      body && (body.error || body.detail)
        ? body.error || body.detail
        : `HTTP ${response.status}`;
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

function setText(id, value) {
  $(id).textContent = value;
}

function renderLatest(latest) {
  setText("sample-time", `Sample: ${fmtDateTime(latest.timestamp)}`);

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
  setText("hostname", host.hostname || "—");
  setText("uptime-value", fmtUptime(host.uptime_seconds));
  setText("uptime-detail", `Booted ${fmtDateTime(host.booted_utc)}`);
}

async function refresh() {
  let health;
  try {
    health = await getJSON("/api/health");
  } catch (error) {
    setStatus("error", "Database error");
    showMessage(`Database unavailable: ${error.message}`);
    setText("last-updated", `Last fetch: ${new Date().toLocaleTimeString()}`);
    return;
  }

  const [latestResult, hostResult] = await Promise.allSettled([
    getJSON("/api/latest"),
    getJSON("/api/host"),
  ]);
  const errors = [];
  if (latestResult.status === "fulfilled") {
    renderLatest(latestResult.value);
  } else {
    errors.push(`metrics: ${latestResult.reason.message}`);
  }
  if (hostResult.status === "fulfilled") {
    renderHost(hostResult.value);
  } else {
    errors.push(`host: ${hostResult.reason.message}`);
  }

  if (errors.length) {
    setStatus("error", "Unavailable");
    showMessage(errors.join(" · "));
  } else if (health.stale) {
    setStatus("stale", "Stale");
    const age =
      health.age_seconds === null
        ? "no samples yet"
        : `last sample ${Math.round(health.age_seconds)} s ago`;
    showMessage(`Monitor is not writing new data (${age}).`);
  } else {
    setStatus("live", "Live");
    showMessage("");
  }
  setText("last-updated", `Last fetch: ${new Date().toLocaleTimeString()}`);
}

refresh();
setInterval(refresh, POLL_MS);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refresh();
});
