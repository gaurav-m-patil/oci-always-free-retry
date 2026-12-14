# V3 Upgrade Prompt: Borrowing Best Ideas from `mohankumarpaluru/oracle-freetier-instance-creation` (Local-First)

## 1. Honest Feature Comparison
| Capability | `mohankumarpaluru/oracle-freetier-instance-creation` | Our App (Current V2) | V3 Action |
| :--- | :--- | :--- | :--- |
| **Execution Mode** | Local CLI/script (`setup_init.sh` + `main.py`) | Local-first FastAPI + SQLite + Windows Startup + GitHub Actions | Keep our superior dual-mode architecture |
| **Dashboard & Telemetry** | `tail -f launch_instance.log` | Real-time SSE UI (`127.0.0.1:8765`), SQLite WAL, SVG latency sparkline, GitHub Pages mobile monitor | Keep & enrich |
| **Networking / Public IP** | Manual public IP setup required | Auto-creates VCN, IGW, Route Table, Public Subnet & assigns Public IPv4 | Keep our automation |
| **Rate Limit & Network Recovery** | Fixed sleep | Exponential `429` backoff (`60s→300s`), `±5s` jitter, `RequestException` recovery | Keep our resilience |
| **Compute Shape & OS Flexibility** | Supports `VM.Standard.A1.Flex` & `VM.Standard.E2.1.Micro`, plus OS version filter | Hardcoded `VM.Standard.A1.Flex` + latest Ubuntu in UI | **Add Shape & OS Version selector to SQLite + Local UI** |
| **External Push Alerts** | Gmail SMTP + Discord Webhook | Windows Toast (local) + GitHub Issue `server alloted` (CI) | **Add optional Discord Webhook alert (local + CI)** |
| **Config Diagnostics** | Explicit `[DEFAULT]` / key / whitespace validation | Basic `InvalidConfig` catch | **Add detailed preflight diagnostics in `/api/preflight`** |

## 2. V3 Implementation Plan (Local-First)
1. **Settings & DB (`db.py`):**
   - Extend `settings` defaults with `shape` (`VM.Standard.A1.Flex` | `VM.Standard.E2.1.Micro`), `os_version` (`latest` | `24.04` | `22.04`), and `discord_webhook` (optional URL).
2. **Engine (`oci_retry.py`):**
   - Support `--os-version` filtering in `find_latest_image_id` (matching `operating_system_version` prefix when not `"latest"`).
   - Handle `VM.Standard.E2.1.Micro` cleanly (`shape_config=None`, `1/8 OCPU / 1 GB`).
   - Send an optional Discord Webhook notification (`send_discord_notification`) on `"server alloted"` (both local & CI if `DISCORD_WEBHOOK` secret/setting is provided, never logging the webhook URL).
3. **API & Local UI (`server.py` + `web/*`):**
   - Update `SettingsPayload` to validate `shape` (allowlist), `os_version`, and optional `discord_webhook` (`https://discord.com/api/webhooks/...` or `https://discordapp.com/api/webhooks/...`, masked in `GET /api/settings`).
   - Add Shape, OS Version, and Discord Webhook fields to the Local Dashboard **Worker Settings** card.
   - Enrich `/api/preflight` with actionable error messages if `~/.oci/config` has missing fields or whitespace issues.
4. **Testing & Verification:**
   - Add `pytest` cases for `E2.1.Micro`, `os_version` filtering, Discord webhook notification (mocked `httpx`), and masked webhook settings validation.
