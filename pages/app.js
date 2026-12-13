const DEFAULT_OWNER = "gaurav-m-patil";
const DEFAULT_REPO = "oci-always-free-retry";
const INTERVAL_SECONDS = 120;

function detectRepo() {
  const host = window.location.hostname;
  const parts = window.location.pathname.split("/").filter(Boolean);
  if (host.endsWith(".github.io") && parts.length >= 1) {
    return { owner: host.replace(".github.io", ""), repo: parts[0] };
  }
  return { owner: DEFAULT_OWNER, repo: DEFAULT_REPO };
}

const { owner, repo } = detectRepo();
const slug = `${owner}/${repo}`;
const apiBase = `https://api.github.com/repos/${owner}/${repo}`;

document.getElementById("repo-slug").textContent = slug;
document.getElementById("actions-link").href = `https://github.com/${slug}/actions`;
document.getElementById("issues-link").href = `https://github.com/${slug}/issues`;

let lastRunCreatedIso = null;

function formatShortTime(iso) {
  if (!iso) return "--";
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return "--";
  return dt.toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

function updateCountdown() {
  const el = document.getElementById("countdown");
  const bar = document.getElementById("countdown-bar");
  if (!lastRunCreatedIso) {
    el.textContent = "--:--";
    bar.style.width = "0%";
    return;
  }

  const nextMs = new Date(lastRunCreatedIso).getTime() + INTERVAL_SECONDS * 1000;
  const remainingMs = nextMs - Date.now();
  if (remainingMs <= 0) {
    el.textContent = "DUE";
    bar.style.width = "100%";
    return;
  }

  const totalSec = Math.ceil(remainingMs / 1000);
  const mins = String(Math.floor(totalSec / 60)).padStart(2, "0");
  const secs = String(totalSec % 60).padStart(2, "0");
  el.textContent = `${mins}:${secs}`;

  const pct = Math.min(100, Math.max(0, ((INTERVAL_SECONDS - totalSec) / INTERVAL_SECONDS) * 100));
  bar.style.width = `${pct.toFixed(1)}%`;
}

function renderRuns(runsPayload) {
  const runs = runsPayload.workflow_runs || [];
  document.getElementById("total-runs").textContent = String(runsPayload.total_count ?? runs.length);

  const list = document.getElementById("runs-list");
  list.replaceChildren();

  if (runs.length === 0) {
    document.getElementById("last-run").textContent = "Latest: None";
    document.getElementById("latest-outcome").textContent = "Waiting for run";
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = "No workflow runs yet.";
    list.appendChild(empty);
    return;
  }

  const latest = runs[0];
  lastRunCreatedIso = latest.created_at;
  updateCountdown();

  document.getElementById("last-run").textContent = `Latest: ${formatShortTime(latest.created_at)}`;
  document.getElementById("latest-outcome").textContent =
    `#${latest.run_number} · ${latest.conclusion || latest.status}`;

  for (const run of runs) {
    const link = document.createElement("a");
    link.className = "run-row";
    link.href = run.html_url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";

    const left = document.createElement("div");
    left.className = "run-left";
    const title = document.createElement("div");
    title.className = "run-title";
    title.textContent = `Run #${run.run_number} · ${run.event}`;

    const meta = document.createElement("div");
    meta.className = "run-meta";
    meta.textContent = `${formatShortTime(run.created_at)} → ${formatShortTime(run.updated_at)}`;
    left.append(title, meta);

    const badge = document.createElement("span");
    badge.className = "run-badge";
    if (run.status !== "completed") {
      badge.classList.add("badge-running");
      badge.textContent = run.status.toUpperCase();
    } else if (run.conclusion === "success") {
      badge.classList.add("badge-success");
      badge.textContent = "OK";
    } else {
      badge.classList.add("badge-failure");
      badge.textContent = (run.conclusion || "ERR").toUpperCase();
    }

    link.append(left, badge);
    list.appendChild(link);
  }
}

function renderIssues(issues) {
  const realIssues = (issues || []).filter((item) => !item.pull_request);
  const container = document.getElementById("issues-list");
  container.replaceChildren();

  const allottedIssue = realIssues.find((item) =>
    `${item.title} ${item.body || ""}`.toLowerCase().includes("server alloted")
  );

  const banner = document.getElementById("allotted-banner");
  const pill = document.getElementById("status-pill");
  const label = document.getElementById("status-label");

  if (allottedIssue) {
    banner.classList.remove("hidden");
    document.getElementById("issue-link").href = allottedIssue.html_url;
    pill.className = "status-pill status-allotted";
    label.textContent = "ALLOTTED";
    lastRunCreatedIso = null;
    updateCountdown();
  }

  if (realIssues.length === 0) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = "No issues yet — 'server alloted' will appear here once allocated.";
    container.appendChild(empty);
    return false;
  }

  for (const issue of realIssues) {
    const row = document.createElement("a");
    row.className = "issue-row";
    row.href = issue.html_url;
    row.target = "_blank";
    row.rel = "noopener noreferrer";

    const left = document.createElement("div");
    left.className = "run-left";
    const title = document.createElement("div");
    title.className = "run-title";
    title.textContent = `#${issue.number} · ${issue.title}`;
    const meta = document.createElement("div");
    meta.className = "run-meta";
    meta.textContent = `Opened ${formatShortTime(issue.created_at)}`;
    left.append(title, meta);

    const badge = document.createElement("span");
    badge.className = "run-badge badge-success";
    badge.textContent = issue.state.toUpperCase();

    row.append(left, badge);
    container.appendChild(row);
  }

  return Boolean(allottedIssue);
}

function renderWorkflow(wf, allotted) {
  const stateEl = document.getElementById("workflow-state");
  const pill = document.getElementById("status-pill");
  const label = document.getElementById("status-label");

  const state = wf?.state || "unknown";
  stateEl.textContent = state === "disabled_manually" ? "ENDED" : state.toUpperCase();

  if (allotted) return;

  if (state === "active") {
    pill.className = "status-pill status-active";
    label.textContent = "ACTIVE";
  } else {
    pill.className = "status-pill status-disabled";
    label.textContent = state === "disabled_manually" ? "ENDED" : state.toUpperCase();
  }
}

const CACHE_KEY = `oci_monitor_cache_${slug}`;

function loadCachedPayload() {
  try {
    const raw = localStorage.getItem(CACHE_KEY);
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}

function saveCachedPayload(payload) {
  try {
    localStorage.setItem(CACHE_KEY, JSON.stringify(payload));
  } catch {
    // Ignore storage quota errors
  }
}

function showRateLimitState(statusCode) {
  const pill = document.getElementById("status-pill");
  const label = document.getElementById("status-label");
  const cached = loadCachedPayload();

  if (cached) {
    if (cached.runs) renderRuns(cached.runs);
    let allotted = false;
    if (cached.issues) allotted = renderIssues(cached.issues);
    if (cached.wf) renderWorkflow(cached.wf, allotted);
    document.getElementById("api-foot").textContent =
      `GitHub API ${statusCode} (showing cached)`;
    return;
  }

  pill.className = "status-pill status-disabled";
  label.textContent = `API ${statusCode}`;
  document.getElementById("workflow-state").textContent = "RATE LIMIT";
  document.getElementById("latest-outcome").textContent = "Open Actions tab directly";
  document.getElementById("api-foot").textContent =
    `GitHub API ${statusCode} rate limit — retry in a few mins`;

  const runsList = document.getElementById("runs-list");
  runsList.replaceChildren();
  const runMsg = document.createElement("div");
  runMsg.className = "empty-state";
  runMsg.textContent = `GitHub public API rate-limited (HTTP ${statusCode}). Tap 'Actions' above to view runs.`;
  runsList.appendChild(runMsg);

  const issuesList = document.getElementById("issues-list");
  issuesList.replaceChildren();
  const issueMsg = document.createElement("div");
  issueMsg.className = "empty-state";
  issueMsg.textContent = `GitHub public API rate-limited (HTTP ${statusCode}). Tap 'Issues' above to check alerts.`;
  issuesList.appendChild(issueMsg);
}

async function syncGitHub() {
  const snapshotUrl = `https://raw.githubusercontent.com/${owner}/${repo}/status/cloud_status.json?t=${Date.now()}`;
  try {
    const snapRes = await fetch(snapshotUrl, { cache: "no-store" });
    if (snapRes.ok) {
      const snap = await snapRes.json();
      if (snap.runs) renderRuns(snap.runs);
      let allotted = Boolean(snap.allotted);
      if (snap.issues) allotted = renderIssues(snap.issues) || allotted;
      if (snap.wf) renderWorkflow(snap.wf, allotted);
      saveCachedPayload({ wf: snap.wf, runs: snap.runs, issues: snap.issues });
      document.getElementById("last-sync").textContent =
        `Synced: ${new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`;
      document.getElementById("api-foot").textContent = "Live snapshot · 120s";
      return;
    }

    const [wfRes, runsRes, issuesRes] = await Promise.all([
      fetch(`${apiBase}/actions/workflows/oci-retry.yml`),
      fetch(`${apiBase}/actions/workflows/oci-retry.yml/runs?per_page=15`),
      fetch(`${apiBase}/issues?state=all&per_page=10`),
    ]);

    if (wfRes.status === 403 || runsRes.status === 403 || wfRes.status === 429 || runsRes.status === 429) {
      const code = runsRes.status === 403 || runsRes.status === 429 ? runsRes.status : wfRes.status;
      showRateLimitState(code);
      return;
    }

    const wfData = wfRes.ok ? await wfRes.json() : null;
    const runsData = runsRes.ok ? await runsRes.json() : null;
    const issuesData = issuesRes.ok ? await issuesRes.json() : null;

    if (runsData) renderRuns(runsData);
    let allotted = false;
    if (issuesData) allotted = renderIssues(issuesData);
    if (wfData) renderWorkflow(wfData, allotted);

    if (wfData || runsData || issuesData) {
      saveCachedPayload({ wf: wfData, runs: runsData, issues: issuesData });
    }

    document.getElementById("last-sync").textContent =
      `Synced: ${new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`;
    document.getElementById("api-foot").textContent = "Auto-refresh 120s";
  } catch {
    showRateLimitState("ERR");
  }
}

const panelCard = document.getElementById("panel-card");
const togglePanelBtn = document.getElementById("toggle-panel-btn");

function setPanelExpanded(expanded) {
  if (!panelCard || !togglePanelBtn) return;
  panelCard.classList.toggle("collapsed", !expanded);
  togglePanelBtn.setAttribute("aria-expanded", String(expanded));
  togglePanelBtn.textContent = expanded ? "▾" : "▸";
}

if (togglePanelBtn && panelCard) {
  togglePanelBtn.addEventListener("click", () => {
    const isCollapsed = panelCard.classList.contains("collapsed");
    setPanelExpanded(isCollapsed);
  });
}

for (const btn of document.querySelectorAll(".tab")) {
  btn.addEventListener("click", () => {
    const wasActive = btn.classList.contains("active");
    const isCollapsed = panelCard ? panelCard.classList.contains("collapsed") : false;
    if (panelCard && wasActive && !isCollapsed) {
      setPanelExpanded(false);
      return;
    }
    setPanelExpanded(true);
    for (const t of document.querySelectorAll(".tab")) {
      t.classList.remove("active");
      t.setAttribute("aria-selected", "false");
    }
    for (const p of document.querySelectorAll(".tab-pane")) {
      p.classList.remove("active");
    }
    btn.classList.add("active");
    btn.setAttribute("aria-selected", "true");
    document.getElementById(`tab-${btn.dataset.tab}`).classList.add("active");
  });
}

document.getElementById("refresh-btn").addEventListener("click", syncGitHub);

syncGitHub();
setInterval(syncGitHub, 120000);
setInterval(updateCountdown, 1000);
