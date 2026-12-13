# Project Prompt: OCI Always Free Provisioner (Local-First + Self-Terminating GitHub Actions)

## 1. Objective
Build a local-first, dual-mode **Oracle Cloud Infrastructure (OCI) Always Free Compute Provisioner** targeting `VM.Standard.A1.Flex` (`2 OCPU`, `12 GB RAM`, `50 GB` boot volume, `Canonical Ubuntu` ARM64, `ap-singapore-2` home region) with:
1. **A sleek Local-First Web Dashboard (UI/UX)** to monitor live retries, inspect logs, manage local execution, check preflight readiness, and guide public GitHub deployment.
2. **A 120-second Auto-Retry Engine** that works identically both locally (`~/.oci/config`) and in GitHub Actions (via repository Secrets), cleanly handling `Out of host capacity` (`500`) and rate limiting (`429`).
3. **Public GitHub Repository Safety & Self-Termination**: When run on a public GitHub profile via GitHub Actions, zero secrets, OCIDs, SSH keys, or server IPs may ever be leaked in repo files, CI logs, or public issues. On successful server allocation, the workflow creates a GitHub Issue with the message `server alloted`, disables itself automatically, and brings the project lifecycle to a clean end.

---

## 2. Core Functional Requirements

### A. Retry Engine (`oci_retry.py`)
- **Target Specification:** `VM.Standard.A1.Flex`, `2.0` OCPUs, `12.0` GB RAM, `50` GB boot volume, latest `Canonical Ubuntu` ARM64 image, public subnet with public IPv4 assigned.
- **Retry Cadence:** **120 seconds** between rounds; on HTTP `429 Too Many Requests`, add an extra `60s` backoff (`180s` total) before the next attempt.
- **Dual Credential Modes:**
  - **Local Mode:** Reads `~/.oci/config` and `~/.ssh/id_ed25519.pub` (or `--ssh-key`).
  - **CI Mode (`--ci`):** Reads `OCI_USER_OCID`, `OCI_FINGERPRINT`, `OCI_TENANCY_OCID`, `OCI_REGION`, `OCI_PRIVATE_KEY`, and `OCI_SSH_PUBLIC_KEY` from environment variables (injected from GitHub Secrets).
- **Bounded Loop Support (`--max-minutes` / `--once`):**
  - Local daemon runs indefinitely until a server is allotted.
  - CI runs with `--max-minutes 12` (so each scheduled GitHub Actions run executes attempts every 120s within the cron window before exiting cleanly with code `0` if capacity is still unavailable).
- **Pre-Flight Existing Server Guard:**
  - Before clearing logs or launching, checks if an active `PROVISIONING` / `STARTING` / `RUNNING` instance of `VM.Standard.A1.Flex` already exists in OCI (or `server_info.txt` locally). If found, marks the mission complete immediately without creating duplicates.
- **Structured Telemetry (`status.json`):**
  - Atomically writes current state (`idle`, `running`, `rate_limited`, `allotted`, `error`), attempt count, last attempt timestamp, next retry ETA, last message, and configuration summary for the local dashboard.
- **Public-Safe Logging (`--ci`):**
  - In `--ci` mode, suppresses all OCIDs, subnet IDs, image IDs, SSH keys, and public IP addresses from stdout/logs so nothing sensitive appears in public GitHub Actions logs.

### B. Local-First Dashboard (`server.py` + `web/`)
- **Tech Stack:** Python `FastAPI` + `uvicorn` bound strictly to `127.0.0.1:8765`, serving a responsive dark-mode single-page dashboard (`web/index.html`, `web/styles.css`, `web/app.js`).
- **UI/UX Features:**
  - **Live Status Hero:** Current state badge (`Running` / `Stopped` / `Server Allotted`), target region & shape (`ap-singapore-2`, `2 OCPU · 12 GB RAM`), live countdown timer to the next 120s attempt, and total attempts counter.
  - **Local Controls:** Start Background Retry, Stop Retry, Run Single Check Now, and Open Logs / Refresh.
  - **Mission Complete State:** Prominent `"server alloted"` celebration banner when provisioned, displaying SSH command and instance status locally (never pushed to GitHub).
  - **Live Log Terminal:** Auto-refreshing tail of `oci_retry.log` with severity color coding (`INFO`, `WARNING`, `ERROR`).
  - **GitHub Public Repo Launch Checklist:** Interactive preflight checks + exact list of required GitHub Repository Secrets and workflow status (`ci-ready`, auto-issue alert `"server alloted"`, auto-disable on completion).
- **Security:**
  - Localhost-only binding (`127.0.0.1`), strict security headers (`X-Content-Type-Options`, `X-Frame-Options`, `Content-Security-Policy`), and API responses never expose private keys or OCI private key contents.

### C. GitHub Actions Automation (`.github/workflows/oci-retry.yml`)
- **Public Repository Safe:**
  - `.gitignore` strictly excludes `.venv/`, `*.log`, `server_info.txt`, `status.json`, `.env`, `*.pem`, `*.key`, `*.pub`, and `__pycache__/`.
- **Schedule & Concurrency:**
  - `cron: "*/15 * * * *"` + `workflow_dispatch` for manual runs.
  - `concurrency: { group: oci-always-free-retry, cancel-in-progress: false }` so only one runner operates at a time.
  - Runs `python oci_retry.py --ci --interval 120 --max-minutes 12` so retries happen every **120 seconds** continuously without burning overlapping runners.
- **End-of-Project Lifecycle on Success:**
  - When `oci_retry.py --ci` exits with `OCI_SERVER_ALLOTTED=true` (via `$GITHUB_OUTPUT`):
    1. Creates a GitHub Issue using `GITHUB_TOKEN` (`issues: write`) with title `server alloted` and body `server alloted`.
    2. Automatically disables the workflow (`gh workflow disable` with `actions: write`) so the GitHub project stops permanently once the server is allotted.

---

## 3. Verification & Quality Bar
- Strict Python 3.11+ type hints, dataclasses, `pathlib`, and structured error handling.
- Automated `pytest` suite mocking OCI SDK calls to verify:
  - 120s interval & 429 backoff behavior,
  - Existing-server detection & pre-clear log protection,
  - `--ci` mode secret/IP redaction,
  - FastAPI dashboard endpoints (`/api/status`, `/api/logs`, `/api/preflight`, `/api/control/*`),
  - Workflow YAML validity and `.gitignore` coverage.
