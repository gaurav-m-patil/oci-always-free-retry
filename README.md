# OCI Always Free Provisioner (Local-First + GitHub Actions)

Local-first dashboard and self-terminating GitHub Actions runner that retries provisioning an Oracle Cloud `VM.Standard.A1.Flex` (`2 OCPU`, `12 GB RAM`, `50 GB` boot volume) every **120 seconds**.

## 1. Local-First Web Dashboard

Launch the local web UI on `http://127.0.0.1:8765`:

```powershell
cd C:\Users\Gaurav\.gemini\antigravity\scratch\oci-retry
.\.venv\Scripts\python.exe server.py
```

The dashboard shows:
- Live retry status, attempt counter, and 120-second countdown timer
- Start / Stop / Run Once controls for the local worker
- Live tail of `oci_retry.log`
- Local preflight checklist & GitHub public-repo secrets guide
- `"server alloted"` completion banner with SSH command once provisioned

## 2. Public GitHub Repository Setup

Because this repository is designed to be **public**, **never commit** `.oci/`, `*.pem`, `*.pub`, `oci_retry.log`, or `server_info.txt` (all excluded in `.gitignore`).

1. Push this folder to a **public** GitHub repository (if you want unlimited free Actions minutes).
2. In your GitHub repository, go to **Settings → Secrets and variables → Actions → New repository secret** and add:
   - `OCI_USER_OCID` (from `C:\Users\Gaurav\.oci\config` → `user=...`)
   - `OCI_FINGERPRINT` (from `C:\Users\Gaurav\.oci\config` → `fingerprint=...`)
   - `OCI_TENANCY_OCID` (from `C:\Users\Gaurav\.oci\config` → `tenancy=...`)
   - `OCI_REGION` (e.g. `ap-singapore-2`)
   - `OCI_PRIVATE_KEY` (full contents of `C:\Users\Gaurav\.oci\oci_api_key.pem`)
   - `OCI_SSH_PUBLIC_KEY` (full contents of `C:\Users\Gaurav\.ssh\id_ed25519.pub`)
3. Set up an external cron trigger (e.g. `cron-job.org`) every **2 minutes** (`*/2 * * * *`, i.e. every 120 seconds) so each run makes one clean check without any GitHub cron queue delays:
   - Create a **Fine-grained Personal Access Token** in GitHub (**Settings → Developer settings → Personal access tokens → Fine-grained tokens**) scoped **only** to `oci-always-free-retry` with **only `Actions: Read and write`** permission.
   - Configure the cron job to send:
     - **Method:** `POST`
     - **URL:** `https://api.github.com/repos/<YOUR_GITHUB_USERNAME>/oci-always-free-retry/actions/workflows/oci-retry.yml/dispatches`
     - **Headers:**
       - `Accept: application/vnd.github+json`
       - `Authorization: Bearer <YOUR_FINE_GRAINED_TOKEN>`
       - `X-GitHub-Api-Version: 2022-11-28`
     - **Body:** `{"ref":"main"}`
   Each trigger runs `python oci_retry.py --ci --once` and exits cleanly.
4. **Auto-termination on success:** As soon as Oracle allocates the server, the workflow:
   - Opens a GitHub Issue with title & body **`server alloted`** (without leaking IPs/OCIDs in public logs)
   - Runs `gh workflow disable "oci-retry.yml"` to end the automation permanently (subsequent external cron pings will safely return `422` and do nothing).

## 3. Running Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```
