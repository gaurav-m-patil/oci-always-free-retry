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
  document.getElementById("hit-breakdown").textContent =
    `Capacity misses: ${data.out_of_capacity_hits ?? 0} · Rate limits: ${data.rate_limit_hits ?? 0}`;
  document.getElementById("last-message").textContent = data.last_message || "Ready";
  document.getElementById("compute-spec").textContent =
    `${data.ocpus ?? 2} OCPU · ${data.memory_gb ?? 12} GB`;
  document.getElementById("storage-spec").textContent = data.image_name
    ? `50 GB Boot · ${data.image_name}`
    : "50 GB Boot · Canonical Ubuntu ARM64";
  document.getElementById("ad-spec").textContent = data.availability_domain
    ? `AD: ${data.availability_domain}`
    : "AD: Discovering...";
  document.getElementById("pid-spec").textContent =
    data.worker_running && data.pid ? `Worker PID: ${data.pid}` : "Worker PID: --";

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
    document.getElementById("allotted-ip").textContent =
      data.public_ip || "Check OCI Console";
    lastSshCommand = data.ssh_command || "ssh ubuntu@<public-ip>";
    document.getElementById("allotted-ssh").textContent = lastSshCommand;
  } else {
    banner.classList.add("hidden");
  }
}

function renderLogs(lines) {
  const container = document.getElementById("log-terminal");
  const autoScroll = document.getElementById("autoscroll-toggle").checked;
  container.replaceChildren();

  if (!lines || lines.length === 0) {
    const empty = document.createElement("div");
    empty.className = "log-empty";
    empty.textContent = "No log entries yet.";
    container.appendChild(empty);
    return;
  }

  for (const line of lines) {
    const row = document.createElement("div");
    row.className = "log-line";
    if (line.includes("| WARNING |")) row.classList.add("log-warn");
    else if (line.includes("| ERROR   |") || line.includes("| ERROR |")) row.classList.add("log-err");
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
    btn.title = "Click to copy secret name";
    btn.addEventListener("click", async () => {
      await navigator.clipboard.writeText(secretName);
      const original = btn.textContent;
      btn.textContent = `${secretName} ✓`;
      setTimeout(() => {
        btn.textContent = original;
      }, 1200);
    });
    secretsGrid.appendChild(btn);
  }
}

async function refreshAll() {
  try {
    const [statusRes, logsRes] = await Promise.all([
      fetch("/api/status"),
      fetch("/api/logs?lines=120"),
    ]);
    if (statusRes.ok) renderStatus(await statusRes.json());
    if (logsRes.ok) {
      const logPayload = await logsRes.json();
      renderLogs(logPayload.lines);
    }
  } catch (err) {
    document.getElementById("control-feedback").textContent =
      "Dashboard API unreachable — check server.py";
  }
}

async function refreshPreflight() {
  try {
    const res = await fetch("/api/preflight");
    if (res.ok) renderPreflight(await res.json());
  } catch {
    // Ignore transient startup errors
  }
}

async function sendControl(endpoint) {
  const feedback = document.getElementById("control-feedback");
  feedback.textContent = "Sending command...";
  try {
    const res = await fetch(endpoint, { method: "POST" });
    const data = await res.json();
    feedback.textContent = data.message || "Done";
    setTimeout(refreshAll, 1000);
  } catch {
    feedback.textContent = "Failed to reach local control API";
  }
}

document.getElementById("start-btn").addEventListener("click", () => {
  sendControl("/api/control/start");
});
document.getElementById("stop-btn").addEventListener("click", () => {
  sendControl("/api/control/stop");
});
document.getElementById("once-btn").addEventListener("click", () => {
  sendControl("/api/control/run-once");
});
document.getElementById("refresh-btn").addEventListener("click", () => {
  refreshAll();
  refreshPreflight();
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

refreshAll();
refreshPreflight();
setInterval(refreshAll, 3000);
setInterval(() => {
  updateCountdown();
  updateUptime();
}, 1000);
