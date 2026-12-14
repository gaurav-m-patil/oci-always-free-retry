"""Local-First Web Dashboard & Control API for OCI Always Free Retry."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, AsyncIterator, Literal

import httpx
import oci
import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from db import TelemetryDB
from oci_retry import (
    DEFAULT_BOOT_GB,
    DEFAULT_INTERVAL_SECONDS,
    DEFAULT_MEMORY_GB,
    DEFAULT_OCPUS,
    DEFAULT_SHAPE,
    LOG_FILE,
    SCRIPT_DIR,
    SERVER_INFO_FILE,
    SINGLE_INSTANCE_PORT,
    STATUS_FILE,
)

WEB_DIR = SCRIPT_DIR / "web"
WORKFLOW_FILE = SCRIPT_DIR / ".github" / "workflows" / "oci-retry.yml"
GITIGNORE_FILE = SCRIPT_DIR / ".gitignore"
TASK_NAME = "OCI-AlwaysFree-Retry"
ALLOWED_ORIGINS = {"http://127.0.0.1:8765", "http://localhost:8765"}
GITHUB_REPO = "gaurav-m-patil/oci-always-free-retry"

app = FastAPI(
    title="OCI Always Free Provisioner",
    version="2.0.0",
    docs_url="/api/docs",
)

_cloud_cache: dict[str, Any] = {"fetched_at": 0.0, "data": None}


@app.middleware("http")
async def security_and_csrf_middleware(request: Request, call_next: Any) -> Response:
    """Enforce localhost Origin check on mutating requests and attach security headers."""
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        origin = request.headers.get("origin")
        if origin and origin not in ALLOWED_ORIGINS:
            return JSONResponse(
                status_code=403,
                content={"detail": "Cross-origin mutating requests are forbidden."},
            )

    response: Response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; "
        "img-src 'self' data:; "
        "connect-src 'self'"
    )
    return response


if WEB_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


class ControlResponse(BaseModel):
    """Response model for start/stop/run-once control endpoints."""

    ok: bool
    message: str
    running: bool


class SettingsPayload(BaseModel):
    """Validated runtime settings persisted in SQLite."""

    interval_seconds: int = Field(ge=60, le=600)
    shape: Literal["VM.Standard.A1.Flex", "VM.Standard.E2.1.Micro"] = "VM.Standard.A1.Flex"
    os_version: Literal["latest", "24.04", "22.04"] = "latest"
    ocpus: float = Field(ge=1.0, le=4.0)
    memory_gb: float = Field(ge=1.0, le=24.0)
    boot_gb: int = Field(ge=47, le=200)


def is_worker_running() -> bool:
    """Check whether oci_retry.py currently holds the single-instance socket lock."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", SINGLE_INSTANCE_PORT))
        return False
    except OSError:
        return True
    finally:
        sock.close()


def read_status_file() -> dict[str, Any]:
    """Load status.json if present and valid, returning a normalized dict."""
    default: dict[str, Any] = {
        "state": "idle",
        "attempt": 0,
        "shape": DEFAULT_SHAPE,
        "ocpus": DEFAULT_OCPUS,
        "memory_gb": DEFAULT_MEMORY_GB,
        "boot_gb": DEFAULT_BOOT_GB,
        "region": "ap-singapore-2",
        "interval_seconds": DEFAULT_INTERVAL_SECONDS,
        "last_message": "Waiting to start",
        "last_attempt_at": None,
        "next_attempt_at": None,
        "started_at": None,
        "pid": None,
        "out_of_capacity_hits": 0,
        "rate_limit_hits": 0,
        "network_error_hits": 0,
        "last_latency_ms": None,
        "availability_domain": None,
        "image_name": None,
        "allotted": False,
        "public_ip": None,
        "instance_id": None,
        "ssh_command": None,
    }
    if STATUS_FILE.is_file():
        try:
            loaded = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                default.update(loaded)
        except (OSError, json.JSONDecodeError):
            pass

    if SERVER_INFO_FILE.is_file():
        default["allotted"] = True
        default["state"] = "allotted"
        info_text = SERVER_INFO_FILE.read_text(encoding="utf-8", errors="replace")
        for line in info_text.splitlines():
            if line.startswith("Public IP:"):
                default["public_ip"] = line.split(":", 1)[1].strip()
            elif line.startswith("SSH Command:"):
                default["ssh_command"] = line.split(":", 1)[1].strip()
            elif line.startswith("Instance OCID:"):
                default["instance_id"] = line.split(":", 1)[1].strip()

    running = is_worker_running()
    default["worker_running"] = running
    if not running and default["state"] in {"running", "sleeping", "initializing", "rate_limited"}:
        default["state"] = "stopped"
        default["next_attempt_at"] = None
    return default


def read_log_tail(lines: int = 120) -> dict[str, Any]:
    """Read the last N lines of oci_retry.log safely."""
    if not LOG_FILE.is_file():
        return {"lines": [], "total_lines": 0}
    content = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    return {"lines": content[-lines:], "total_lines": len(content)}


def _python_executable(windowless: bool = False) -> Path:
    """Return pythonw.exe or python.exe from the current interpreter directory."""
    exe = Path(sys.executable)
    if windowless and sys.platform == "win32":
        candidate = exe.with_name("pythonw.exe")
        if candidate.is_file():
            return candidate
    return exe


def _scheduled_task_exists() -> bool:
    """Check if the Windows Scheduled Task exists."""
    if sys.platform != "win32":
        return False
    res = subprocess.run(
        ["schtasks", "/Query", "/TN", TASK_NAME],
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return res.returncode == 0


@app.get("/")
async def index() -> FileResponse:
    """Serve the local-first dashboard UI."""
    index_path = WEB_DIR / "index.html"
    if not index_path.is_file():
        raise HTTPException(status_code=404, detail="Dashboard UI not found.")
    return FileResponse(str(index_path))


@app.get("/api/status")
async def get_status() -> JSONResponse:
    """Return live provisioner telemetry and server allotment state."""
    return JSONResponse(read_status_file())


@app.get("/api/analytics")
async def get_analytics() -> JSONResponse:
    """Return historical SQLite analytics, latency series, and outcome breakdown."""
    return JSONResponse(TelemetryDB().get_analytics(recent_limit=30))


@app.get("/api/logs")
async def get_logs(lines: int = Query(default=120, ge=10, le=500)) -> JSONResponse:
    """Return the most recent lines from oci_retry.log."""
    return JSONResponse(read_log_tail(lines))


@app.get("/api/settings")
async def get_settings() -> JSONResponse:
    """Return persisted local retry settings."""
    return JSONResponse(TelemetryDB().get_settings())


@app.post("/api/settings")
async def update_settings(payload: SettingsPayload) -> JSONResponse:
    """Validate and persist updated local retry settings."""
    saved = TelemetryDB().save_settings(payload.model_dump())
    return JSONResponse({"ok": True, "settings": saved})


@app.get("/api/cloud-status")
async def get_cloud_status() -> JSONResponse:
    """Fetch cached public GitHub Actions status for the unified local dashboard."""
    now = time.monotonic()
    if _cloud_cache["data"] is not None and (now - float(_cloud_cache["fetched_at"])) < 30.0:
        return JSONResponse(_cloud_cache["data"])

    base = f"https://api.github.com/repos/{GITHUB_REPO}"
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            wf_res, runs_res = await asyncio.gather(
                client.get(f"{base}/actions/workflows/oci-retry.yml"),
                client.get(f"{base}/actions/workflows/oci-retry.yml/runs?per_page=1"),
            )
        wf_state = wf_res.json().get("state", "unknown") if wf_res.status_code == 200 else "unavailable"
        runs_json = runs_res.json() if runs_res.status_code == 200 else {}
        total_runs = int(runs_json.get("total_count", 0))
        latest_list = runs_json.get("workflow_runs") or []
        latest_run = latest_list[0] if latest_list else None
        payload = {
            "ok": True,
            "repo": GITHUB_REPO,
            "workflow_state": wf_state,
            "total_runs": total_runs,
            "latest_run_number": latest_run.get("run_number") if latest_run else None,
            "latest_status": latest_run.get("conclusion") or latest_run.get("status") if latest_run else None,
            "latest_created_at": latest_run.get("created_at") if latest_run else None,
        }
    except Exception:
        payload = {
            "ok": False,
            "repo": GITHUB_REPO,
            "workflow_state": "offline",
            "total_runs": 0,
            "latest_run_number": None,
            "latest_status": None,
            "latest_created_at": None,
        }

    _cloud_cache["fetched_at"] = now
    _cloud_cache["data"] = payload
    return JSONResponse(payload)


@app.get("/api/stream")
async def stream_telemetry(request: Request) -> StreamingResponse:
    """Push live status, analytics, and logs over Server-Sent Events (SSE)."""

    async def event_generator() -> AsyncIterator[str]:
        last_digest = ""
        db = TelemetryDB()
        while not await request.is_disconnected():
            payload = {
                "status": read_status_file(),
                "analytics": db.get_analytics(recent_limit=30),
                "logs": read_log_tail(120),
            }
            encoded = json.dumps(payload)
            if encoded != last_digest:
                last_digest = encoded
                yield f"data: {encoded}\n\n"
            await asyncio.sleep(2.0)

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@app.get("/api/preflight")
async def get_preflight() -> JSONResponse:
    """Check local OCI, SSH, and GitHub Actions readiness without leaking secrets."""
    oci_cfg_path = Path.home() / ".oci" / "config"
    oci_configured = False
    key_file_exists = False
    region = None
    config_error = None

    if oci_cfg_path.is_file():
        try:
            cfg = oci.config.from_file(file_location=str(oci_cfg_path))
            oci_configured = True
            region = str(cfg.get("region", ""))
            key_path = Path(str(cfg.get("key_file", "")))
            key_file_exists = key_path.is_file()
            if not key_file_exists:
                config_error = f"Private key file not found at {key_path}"
        except Exception as exc:
            oci_configured = False
            config_error = str(exc)
    else:
        config_error = f"Missing OCI config file at {oci_cfg_path}"

    ssh_dir = Path.home() / ".ssh"
    ssh_key_exists = any(
        (ssh_dir / name).is_file()
        for name in ("id_ed25519.pub", "id_rsa.pub", "oci_id_rsa.pub")
    )

    return JSONResponse(
        {
            "checks": {
                "oci_config": oci_configured,
                "oci_private_key": key_file_exists,
                "ssh_public_key": ssh_key_exists,
                "github_workflow": WORKFLOW_FILE.is_file(),
                "gitignore_protected": GITIGNORE_FILE.is_file(),
                "windows_autostart": _scheduled_task_exists()
                or (
                    Path.home()
                    / "AppData"
                    / "Roaming"
                    / "Microsoft"
                    / "Windows"
                    / "Start Menu"
                    / "Programs"
                    / "Startup"
                    / "OCI-AlwaysFree-Retry.lnk"
                ).is_file(),
            },
            "region": region,
            "config_error": config_error,
            "required_github_secrets": [
                "OCI_USER_OCID",
                "OCI_FINGERPRINT",
                "OCI_TENANCY_OCID",
                "OCI_REGION",
                "OCI_PRIVATE_KEY",
                "OCI_SSH_PUBLIC_KEY",
            ],
        }
    )


@app.post("/api/control/start", response_model=ControlResponse)
async def start_worker() -> ControlResponse:
    """Start the local auto-retry worker in the background."""
    if SERVER_INFO_FILE.is_file():
        return ControlResponse(
            ok=False,
            message="Server is already allotted (see server_info.txt).",
            running=False,
        )
    if is_worker_running():
        return ControlResponse(
            ok=True,
            message="Retry worker is already running.",
            running=True,
        )

    if sys.platform == "win32" and _scheduled_task_exists():
        res = subprocess.run(
            ["schtasks", "/Run", "/TN", TASK_NAME],
            capture_output=True,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if res.returncode == 0:
            return ControlResponse(
                ok=True,
                message="Started background retry via Scheduled Task.",
                running=True,
            )

    py_exe = _python_executable(windowless=True)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
        subprocess, "DETACHED_PROCESS", 0
    )
    subprocess.Popen(
        [str(py_exe), str(SCRIPT_DIR / "oci_retry.py")],
        cwd=str(SCRIPT_DIR),
        creationflags=flags,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return ControlResponse(
        ok=True,
        message="Started background retry worker.",
        running=True,
    )


@app.post("/api/control/stop", response_model=ControlResponse)
async def stop_worker() -> ControlResponse:
    """Stop the running local retry worker."""
    status = read_status_file()
    pid = status.get("pid")
    stopped = False

    if sys.platform == "win32" and _scheduled_task_exists():
        res = subprocess.run(
            ["schtasks", "/End", "/TN", TASK_NAME],
            capture_output=True,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if res.returncode == 0:
            stopped = True

    if isinstance(pid, int) and pid > 0 and pid != os.getpid():
        try:
            if sys.platform == "win32":
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/F"],
                    capture_output=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            else:
                os.kill(pid, signal.SIGTERM)
            stopped = True
        except OSError:
            pass

    return ControlResponse(
        ok=True,
        message="Stopped retry worker." if stopped else "No active worker to stop.",
        running=is_worker_running(),
    )


@app.post("/api/control/run-once", response_model=ControlResponse)
async def run_once() -> ControlResponse:
    """Trigger a single immediate retry attempt if no background loop is active."""
    if is_worker_running():
        return ControlResponse(
            ok=False,
            message="Background retry loop is already running.",
            running=True,
        )
    if SERVER_INFO_FILE.is_file():
        return ControlResponse(
            ok=False,
            message="Server is already allotted.",
            running=False,
        )

    py_exe = _python_executable(windowless=True)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.Popen(
        [str(py_exe), str(SCRIPT_DIR / "oci_retry.py"), "--once"],
        cwd=str(SCRIPT_DIR),
        creationflags=flags,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return ControlResponse(
        ok=True,
        message="Triggered single retry check.",
        running=False,
    )


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8765, log_level="info")
