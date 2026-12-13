# Enterprise Architecture & Upgrade Prompt (V2 — Local-First)

## 1. Comprehensive System Audit (Current State vs. Enterprise Target)

### A. Database & Persistence (`db.py` — New)
- **Current Flaw:** `status.json` is ephemeral (overwritten on each tick) and `oci_retry.log` is truncated on reboot, destroying all historical telemetry, latency trends, and lifetime attempt counts.
- **Upgrade:** Introduce an embedded, zero-config **SQLite database (`telemetry.db`)** in **WAL mode** (`PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;`) with indexed tables:
  - `sessions (id, started_at, ended_at, mode, region, shape, ocpus, memory_gb, interval_seconds, status)`
  - `attempts (id, session_id, attempt_num, created_at, availability_domain, outcome, http_status, latency_ms, message)`
  - `settings (key, value, updated_at)`
- **Benefit:** Survives reboots, enables lifetime attempt tracking, API latency monitoring, 429 rate-limit diagnostics, and time-of-day capacity analytics.

### B. Retry Engine Resilience (`oci_retry.py`)
- **Current Flaw:** Fixed 120s sleep, fixed 60s `429` backoff (does not escalate on consecutive `429`s), and no handling for transient network drops (`RequestException`, DNS/TLS timeouts).
- **Upgrade:**
  - **Transient Network Resilience:** Catch `oci.exceptions.RequestException` and `OSError` inside the launch loop so Wi-Fi hiccups or DNS blips log a warning, record `network_error` in SQLite, and retry cleanly instead of crashing.
  - **Jittered Exponential `429` Backoff:** Add `±5s` jitter on normal intervals and exponential `429` backoff (`60s → 120s → 240s`, capped at `300s`), resetting to `0` consecutive hits as soon as a non-429 response arrives.
  - **API Latency Measurement:** Measure `time.perf_counter()` around every `launch_instance` call and persist `latency_ms` to SQLite.

### C. Security & Control Plane Hardening (`server.py`)
- **Current Flaw:** `POST /api/control/*` endpoints on `127.0.0.1:8765` lack `Origin`/`Referer` verification, leaving them open to cross-site request triggers from other browser tabs.
- **Upgrade:**
  - Strict `Origin` / `Referer` validation on all mutating (`POST`/`PUT`) routes (allowing only `127.0.0.1:8765` / `localhost:8765` or empty same-origin curl/test clients).
  - Strict Pydantic V2 input validation on `/api/settings` (`interval`: 60–600s, `ocpus`: 1–4, `memory_gb`: 1–24, `boot_gb`: 47–200).
  - Real-time **Server-Sent Events (`/api/stream`)** pushing status/analytics deltas immediately without redundant polling.

### D. Local-First Pro UI/UX (`web/*`)
- **Upgrade:**
  - **Unified Local + Cloud Telemetry:** Show local worker metrics alongside a live GitHub Actions Cloud Sync status badge (`GET /api/cloud-status`).
  - **Analytics & Sparkline Panel:** Pure-SVG latency sparkline + outcome breakdown (`Out of Capacity` vs `429 Rate Limit` vs `Network Error`) + avg latency & attempts/hour—zero external CDN dependencies (strict CSP `script-src 'self'`).
  - **Interactive Settings Panel:** Adjust interval (`60–600s`), OCPUs, RAM, and boot GB directly from the local dashboard, persisted in SQLite.
  - **Keyboard-friendly Log Filter:** Filter live logs by `ALL`, `WARNING`, `ERROR`, or search text.

### E. Verification & Quality Bar (`tests/test_oci_retry.py`)
- Automated `pytest` coverage for SQLite WAL persistence, analytics queries, transient network recovery, exponential `429` backoff, Origin/CSRF protection, `/api/settings` validation, and `/api/analytics`.
