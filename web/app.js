const STATUS_LABELS = {
  idle: "IDLE",
  initializing: "INITIALIZING",
  running: "LAUNCHING",
  sleeping: "RETRYING",
  rate_limited: "RATE LIMITED",
  stopped: "STOPPED",
  allotted: "SERVER ALLOTTED",
  error: "ERROR",
};

const CHECK_LABELS = {
  oci_config: "Local OCI Config (~/.oci/config)",
  oci_private_key: "OCI Private API Key (.pem)",
  ssh_public_key: "SSH Public Key (~/.ssh/*.pub)",
  github_workflow: "GitHub Actions Workflow (.github/workflows/oci-retry.yml)",
  gitignore_protected: "Public-Repo Secret Protection (.gitignore)",
  windows_autostart: "Windows Auto-Start Configured",
};

let nextAttemptIso = null;
let startedAtIso = null;
let workerActive = false;
let intervalSeconds = 120;
let lastSshCommand = "";
let cachedLines = [];
let latestAnalytics = null;

function formatClock(isoString, prefix) {
  if (!isoString) return `${prefix}: --`;
  const dt = new Date(isoString);
  if (Number.isNaN(dt.getTime())) return `${prefix}: --`;
  return `${prefix}: ${dt.toLocaleString([], {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  })}`;
}

function updateCountdown() {
  const el = document.getElementById("countdown");
  const bar = document.getElementById("countdown-bar");
  if (!nextAttemptIso) {
    el.textContent = "--:--";
    bar.style.width = "0%";
    return;
  }

  const remainingMs = new Date(nextAttemptIso).getTime() - Date.now();
  if (remainingMs <= 0) {
    el.textContent = "00:00";
    bar.style.width = "100%";
    return;
  }

  const totalSec = Math.ceil(remainingMs / 1000);
  const mins = String(Math.floor(totalSec / 60)).padStart(2, "0");
  const secs = String(totalSec % 60).padStart(2, "0");
  el.textContent = `${mins}:${secs}`;

  const elapsedPct = Math.min(
    100,
    Math.max(0, ((intervalSeconds - totalSec) / intervalSeconds) * 100)
  );
  bar.style.width = `${elapsedPct.toFixed(1)}%`;
}

function updateUptime() {
  const el = document.getElementById("session-uptime");
  if (!startedAtIso || !workerActive) {
    el.textContent = workerActive ? "00:00:00" : "IDLE";
    return;
  }
  const elapsedSec = Math.max(
    0,
    Math.floor((Date.now() - new Date(startedAtIso).getTime()) / 1000)
  );
  const hrs = String(Math.floor(elapsedSec / 3600)).padStart(2, "0");
  const mins = String(Math.floor((elapsedSec % 3600) / 60)).padStart(2, "0");
  const secs = String(elapsedSec % 60).padStart(2, "0");
  el.textContent = `${hrs}:${mins}:${secs}`;
}

function renderStatus(data) {
  const pill = document.getElementById("status-pill");
  const label = document.getElementById("status-label");
  const state = data.state || "idle";

  pill.className = `status-pill status-${state}`;
  label.textContent = STATUS_LABELS[state] || state.toUpperCase();

  document.getElementById("target-spec").textContent =
    `${data.region || "ap-singapore-2"} · ${data.shape || "VM.Standard.A1.Flex"}`;
  document.getElementById("attempt-count").textContent = String(data.attempt ?? 0);
  document.getElementById("started-at").textContent = formatClock(data.started_at, "Started");
  document.getElementById("last-attempt-at").textContent = formatClock(
    data.last_attempt_at,
    "Last attempt"
  );

  const lifetime = latestAnalytics?.total_attempts ?? 0;
  const ratePct = latestAnalytics?.rate_limit_pct ?? 0;
  const netErr = data.network_error_hits ?? 0;
  document.getElementById("hit-breakdown").textContent =
    `Lifetime: ${lifetime} · 429s: ${ratePct}% · Net err: ${netErr}`;

  document.getElementById("last-message").textContent = data.last_message || "Ready";
  document.getElementById("compute-spec").textContent =
    `${data.ocpus ?? 2} OCPU · ${data.memory_gb ?? 12} GB`;
  document.getElementById("storage-spec").textContent = data.image_name
    ? `50 GB Boot · ${data.image_name}`
    : "50 GB Boot · Canonical Ubuntu ARM64";
  document.getElementById("ad-spec").textContent = data.availability_domain
    ? `AD: ${data.availability_domain}`
    : "AD: Discovering...";

  const avgMs = latestAnalytics?.avg_latency_ms ?? data.last_latency_ms ?? "--";
  const pidText = data.worker_running && data.pid ? data.pid : "--";
  document.getElementById("latency-spec").textContent = `Avg Latency: ${avgMs} ms · PID: ${pidText}`;

  intervalSeconds = data.interval_seconds || 120;
  nextAttemptIso = data.next_attempt_at || null;
  startedAtIso = data.started_at || null;
  workerActive = Boolean(data.worker_running);
  updateCountdown();
  updateUptime();

  const running = Boolean(data.worker_running);
  const allotted = Boolean(data.allotted);
  document.getElementById("start-btn").disabled = running || allotted;
  document.getElementById("once-btn").disabled = running || allotted;
  document.getElementById("stop-btn").disabled = !running;

  const banner = document.getElementById("allotted-banner");
  if (allotted) {
    banner.classList.remove("hidden");
    document.getElementById("allotted-ip").textContent = data.public_ip || "Check OCI Console";
    lastSshCommand = data.ssh_command || "ssh ubuntu@<public-ip>";
    document.getElementById("allotted-ssh").textContent = lastSshCommand;
  } else {
    banner.classList.add("hidden");
  }
}

function renderAnalytics(analytics) {
  latestAnalytics = analytics;
  document.getElementById("stat-total-sessions").textContent =
    `Sessions: ${analytics.total_sessions ?? 0}`;
  document.getElementById("stat-avg-latency").textContent =
    `Avg: ${analytics.avg_latency_ms ?? 0} ms`;
  document.getElementById("stat-rate-pct").textContent =
    `429 Rate: ${analytics.rate_limit_pct ?? 0}%`;

  const svg = document.getElementById("latency-svg");
  svg.replaceChildren();
  const series = analytics.recent_latencies || [];
  if (series.length === 0) return;

  const width = 600;
  const height = 84;
  const pad = 10;
  const maxVal = Math.max(200, ...series.map((p) => p.latency_ms));

  const points = series.map((item, idx) => {
    const x =
      series.length === 1
        ? width / 2
        : pad + (idx / (series.length - 1)) * (width - pad * 2);
    const y = height - pad - (item.latency_ms / maxVal) * (height - pad * 2);
    return { x, y, outcome: item.outcome };
  });

  const ns = "http://www.w3.org/2000/svg";
  const polyline = document.createElementNS(ns, "polyline");
  polyline.setAttribute("fill", "none");
  polyline.setAttribute("stroke", "#38bdf8");
  polyline.setAttribute("stroke-width", "2");
  polyline.setAttribute("points", points.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" "));
  svg.appendChild(polyline);

  for (const pt of points) {
    const dot = document.createElementNS(ns, "circle");
    dot.setAttribute("cx", pt.x.toFixed(1));
    dot.setAttribute("cy", pt.y.toFixed(1));
    dot.setAttribute("r", "3.2");
    const color =
      pt.outcome === "allotted"
        ? "#22c55e"
        : pt.outcome === "rate_limited"
          ? "#f59e0b"
          : pt.outcome === "network_error"
            ? "#ef4444"
            : "#38bdf8";
    dot.setAttribute("fill", color);
    svg.appendChild(dot);
  }
}

function renderLogs(lines) {
  cachedLines = lines || [];
  const container = document.getElementById("log-terminal");
  const autoScroll = document.getElementById("autoscroll-toggle").checked;
  const levelFilter = document.getElementById("log-level").value;
  const query = document.getElementById("log-search").value.trim().toLowerCase();

  const filtered = cachedLines.filter((line) => {
    if (levelFilter === "WARNING" && !line.includes("| WARNING |") && !line.includes("| ERROR")) {
      return false;
    }
    if (levelFilter === "ERROR" && !line.includes("| ERROR")) {
      return false;
    }
    if (query && !line.toLowerCase().includes(query)) {
      return false;
    }
    return true;
  });

  container.replaceChildren();
  if (filtered.length === 0) {
    const empty = document.createElement("div");
    empty.className = "log-empty";
    empty.textContent = "No matching log entries.";
    container.appendChild(empty);
    return;
  }

  for (const line of filtered) {
    const row = document.createElement("div");
    row.className = "log-line";
    if (line.includes("| WARNING |")) row.classList.add("log-warn");
    else if (line.includes("| ERROR")) row.classList.add("log-err");
    else if (line.includes("SUCCESS!") || line.includes("server alloted")) row.classList.add("log-success");
    row.textContent = line;
    container.appendChild(row);
  }

  if (autoScroll) {
    container.scrollTop = container.scrollHeight;
  }
}

function renderPreflight(data) {
  const list = document.getElementById("preflight-list");
  list.replaceChildren();

  for (const [key, passed] of Object.entries(data.checks || {})) {
    const li = document.createElement("li");
    li.className = "check-item";
    const nameSpan = document.createElement("span");
    nameSpan.textContent = CHECK_LABELS[key] || key;
    const badge = document.createElement("span");
    badge.className = passed ? "badge-ok" : "badge-missing";
    badge.textContent = passed ? "READY" : "MISSING";
    li.append(nameSpan, badge);
    list.appendChild(li);
  }

  const secretsGrid = document.getElementById("secrets-grid");
  secretsGrid.replaceChildren();
  for (const secretName of data.required_github_secrets || []) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "secret-pill";
    btn.textContent = secretName;
    btn.addEventListener("click", async () => {
      await navigator.clipboard.writeText(secretName);
      btn.textContent = `${secretName} ✓`;
      setTimeout(() => {
        btn.textContent = secretName;
      }, 1200);
    });
    secretsGrid.appendChild(btn);
  }
}

async function loadSettings() {
  try {
    const res = await fetch("/api/settings");
    if (!res.ok) return;
    const s = await res.json();
    document.getElementById("cfg-shape").value = s.shape || "VM.Standard.A1.Flex";
    document.getElementById("cfg-os-version").value = s.os_version || "latest";
    document.getElementById("cfg-interval").value = s.interval_seconds;
    document.getElementById("cfg-ocpus").value = s.ocpus;
    document.getElementById("cfg-ram").value = s.memory_gb;
    document.getElementById("cfg-boot").value = s.boot_gb;
  } catch {
    // Ignore transient error
  }
}

async function refreshCloudStatus() {
  try {
    const res = await fetch("/api/cloud-status");
    if (!res.ok) return;
    const c = await res.json();
    document.getElementById("cloud-sync-chip").textContent = c.ok
      ? `Cloud: ${c.workflow_state.toUpperCase()} (${c.total_runs} runs)`
      : "Cloud: Offline";
  } catch {
    document.getElementById("cloud-sync-chip").textContent = "Cloud: Offline";
  }
}

async function refreshAll() {
  try {
    const [statusRes, analyticsRes, logsRes] = await Promise.all([
      fetch("/api/status"),
      fetch("/api/analytics"),
      fetch("/api/logs?lines=120"),
    ]);
    if (analyticsRes.ok) renderAnalytics(await analyticsRes.json());
    if (statusRes.ok) renderStatus(await statusRes.json());
    if (logsRes.ok) renderLogs((await logsRes.json()).lines);
  } catch {
    document.getElementById("control-feedback").textContent = "Dashboard API unreachable";
  }
}

async function refreshPreflight() {
  try {
    const res = await fetch("/api/preflight");
    if (res.ok) renderPreflight(await res.json());
  } catch {
    // Ignore
  }
}

async function sendControl(endpoint) {
  const feedback = document.getElementById("control-feedback");
  feedback.textContent = "Sending command...";
  try {
    const res = await fetch(endpoint, { method: "POST" });
    const data = await res.json();
    feedback.textContent = data.message || "Done";
    setTimeout(refreshAll, 800);
  } catch {
    feedback.textContent = "Failed to reach local control API";
  }
}

function connectStream() {
  const source = new EventSource("/api/stream");
  source.onmessage = (event) => {
    try {
      const payload = JSON.parse(event.data);
      if (payload.analytics) renderAnalytics(payload.analytics);
      if (payload.status) renderStatus(payload.status);
      if (payload.logs) renderLogs(payload.logs.lines);
      document.getElementById("control-feedback").textContent =
        "Live SSE connected (127.0.0.1:8765)";
    } catch {
      // Ignore malformed chunk
    }
  };
  source.onerror = () => {
    document.getElementById("control-feedback").textContent =
      "SSE reconnecting...";
  };
}

document.getElementById("settings-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const feedback = document.getElementById("settings-feedback");
  feedback.textContent = "Saving...";
  const body = {
    shape: document.getElementById("cfg-shape").value,
    os_version: document.getElementById("cfg-os-version").value,
    interval_seconds: Number(document.getElementById("cfg-interval").value),
    ocpus: Number(document.getElementById("cfg-ocpus").value),
    memory_gb: Number(document.getElementById("cfg-ram").value),
    boot_gb: Number(document.getElementById("cfg-boot").value),
  };
  try {
    const res = await fetch("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    feedback.textContent = res.ok ? "Saved! Restart worker to apply." : "Invalid settings";
  } catch {
    feedback.textContent = "Save failed";
  }
});

document.getElementById("log-search").addEventListener("input", () => renderLogs(cachedLines));
document.getElementById("log-level").addEventListener("change", () => renderLogs(cachedLines));
document.getElementById("start-btn").addEventListener("click", () => sendControl("/api/control/start"));
document.getElementById("stop-btn").addEventListener("click", () => sendControl("/api/control/stop"));
document.getElementById("once-btn").addEventListener("click", () => sendControl("/api/control/run-once"));
document.getElementById("refresh-btn").addEventListener("click", () => {
  refreshAll();
  refreshPreflight();
  refreshCloudStatus();
});
document.getElementById("copy-ssh-btn").addEventListener("click", async () => {
  if (!lastSshCommand) return;
  await navigator.clipboard.writeText(lastSshCommand);
  const btn = document.getElementById("copy-ssh-btn");
  btn.textContent = "Copied!";
  setTimeout(() => {
    btn.textContent = "Copy SSH";
  }, 1500);
});

loadSettings();
refreshPreflight();
refreshCloudStatus();
refreshAll();
connectStream();
setInterval(refreshCloudStatus, 45000);
setInterval(() => {
  updateCountdown();
  updateUptime();
}, 1000);
