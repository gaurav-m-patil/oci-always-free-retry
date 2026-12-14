"""OCI Always Free Compute Instance Auto-Retry Launcher.

Supports two execution modes:
1. Local mode (default): Uses ~/.oci/config, writes live status to status.json
   for the local dashboard, pops a Windows toast notification on allocation,
   and removes the Windows Startup launcher once a server is allotted.
2. CI mode (--ci): Reads credentials from environment variables (GitHub
   Secrets), redacts all OCIDs/keys/IPs from stdout/logs for public-repo safety,
   writes `allotted=true|false` to GITHUB_OUTPUT, and exits 0 cleanly when the
   bounded --max-minutes window finishes without capacity.
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import random
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

import oci
from oci.core import ComputeClient, VirtualNetworkClient
from oci.core.models import (
    CreateInternetGatewayDetails,
    CreateSubnetDetails,
    CreateVcnDetails,
    CreateVnicDetails,
    InstanceSourceViaImageDetails,
    LaunchInstanceDetails,
    LaunchInstanceShapeConfigDetails,
    RouteRule,
    UpdateRouteTableDetails,
)
from oci.exceptions import ConfigFileNotFound, InvalidConfig, RequestException, ServiceError
from oci.identity import IdentityClient

from db import TelemetryDB

SCRIPT_DIR = Path(__file__).resolve().parent
LOG_FILE = SCRIPT_DIR / "oci_retry.log"
SERVER_INFO_FILE = SCRIPT_DIR / "server_info.txt"
STATUS_FILE = SCRIPT_DIR / "status.json"
STARTUP_SHORTCUT = (
    Path.home()
    / "AppData"
    / "Roaming"
    / "Microsoft"
    / "Windows"
    / "Start Menu"
    / "Programs"
    / "Startup"
    / "OCI-AlwaysFree-Retry.lnk"
)
SINGLE_INSTANCE_PORT = 49731

DEFAULT_SHAPE = "VM.Standard.A1.Flex"
DEFAULT_OCPUS = 2.0
DEFAULT_MEMORY_GB = 12.0
DEFAULT_BOOT_GB = 50
DEFAULT_INTERVAL_SECONDS = 120
DEFAULT_RATE_LIMIT_BACKOFF_SECONDS = 60
MAX_RATE_LIMIT_BACKOFF_SECONDS = 300
DEFAULT_OS = "Canonical Ubuntu"

logger = logging.getLogger("oci_retry")


def compute_rate_limit_backoff(consecutive_hits: int) -> int:
    """Compute bounded exponential backoff (60s -> 120s -> 240s -> 300s) for 429s."""
    hits = max(1, consecutive_hits)
    return min(
        MAX_RATE_LIMIT_BACKOFF_SECONDS,
        DEFAULT_RATE_LIMIT_BACKOFF_SECONDS * (2 ** (hits - 1)),
    )


@dataclass(frozen=True)
class LaunchConfig:
    """Configuration for launching an OCI Always Free instance."""

    config_path: Path
    profile: str
    display_name: str
    shape: str
    ocpus: float
    memory_gb: float
    boot_gb: int
    operating_system: str
    ssh_public_key_path: Path
    subnet_id: str | None
    interval_seconds: int
    os_version: str = "latest"
    ci_mode: bool = False
    once: bool = False
    max_minutes: float | None = None


@dataclass
class RetryStatus:
    """Structured runtime telemetry written to status.json for the local UI."""

    state: str
    attempt: int
    shape: str
    ocpus: float
    memory_gb: float
    region: str
    interval_seconds: int
    last_message: str
    last_attempt_at: str | None = None
    next_attempt_at: str | None = None
    started_at: str | None = None
    pid: int | None = None
    out_of_capacity_hits: int = 0
    rate_limit_hits: int = 0
    network_error_hits: int = 0
    last_latency_ms: float | None = None
    availability_domain: str | None = None
    image_name: str | None = None
    allotted: bool = False
    public_ip: str | None = None
    instance_id: str | None = None
    ssh_command: str | None = None


def now_iso() -> str:
    """Return the current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def future_iso(seconds: int) -> str:
    """Return an ISO-8601 UTC timestamp offset into the future."""
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


def write_status(status: RetryStatus, status_path: Path = STATUS_FILE) -> None:
    """Atomically persist runtime status JSON for the local dashboard."""
    try:
        payload = json.dumps(asdict(status), indent=2)
        tmp_path = status_path.with_suffix(".tmp")
        tmp_path.write_text(payload, encoding="utf-8")
        tmp_path.replace(status_path)
    except OSError:
        pass


def set_github_output(name: str, value: str) -> None:
    """Write a key=value pair to GITHUB_OUTPUT when running in GitHub Actions."""
    output_file = os.environ.get("GITHUB_OUTPUT")
    if not output_file:
        return
    try:
        with Path(output_file).open("a", encoding="utf-8") as fh:
            fh.write(f"{name}={value}\n")
    except OSError as exc:
        logger.warning("Failed to write GITHUB_OUTPUT: %s", exc)


def configure_logging(clear_existing: bool = False, ci_mode: bool = False) -> None:
    """Initialize logging to oci_retry.log (local) and stdout."""
    handlers: list[logging.Handler] = []
    if not ci_mode:
        if clear_existing and LOG_FILE.is_file():
            try:
                LOG_FILE.write_text("", encoding="utf-8")
            except OSError:
                pass
        handlers.append(
            RotatingFileHandler(
                LOG_FILE, maxBytes=1_000_000, backupCount=2, encoding="utf-8"
            )
        )
    if sys.stdout is not None:
        handlers.append(logging.StreamHandler(sys.stdout))

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
        force=True,
    )


def load_oci_config_and_key_file(
    cfg: LaunchConfig,
) -> tuple[dict[str, Any], Path | None]:
    """Load OCI SDK config from environment variables (CI) or local ~/.oci/config.

    Returns:
        A tuple of (oci_config_dict, temporary_key_path_to_cleanup_or_None).
    """
    if not cfg.ci_mode:
        loaded = oci.config.from_file(
            file_location=str(cfg.config_path),
            profile_name=cfg.profile,
        )
        return dict(loaded), None

    required_env = {
        "OCI_USER_OCID": os.environ.get("OCI_USER_OCID", "").strip(),
        "OCI_FINGERPRINT": os.environ.get("OCI_FINGERPRINT", "").strip(),
        "OCI_TENANCY_OCID": os.environ.get("OCI_TENANCY_OCID", "").strip(),
        "OCI_REGION": os.environ.get("OCI_REGION", "").strip(),
        "OCI_PRIVATE_KEY": os.environ.get("OCI_PRIVATE_KEY", "").strip(),
    }
    missing = [k for k, v in required_env.items() if not v]
    if missing:
        raise InvalidConfig(
            f"Missing required CI environment variables: {', '.join(missing)}"
        )

    pem_content = required_env["OCI_PRIVATE_KEY"].replace("\\n", "\n")
    if not pem_content.endswith("\n"):
        pem_content += "\n"

    fd, tmp_name = tempfile.mkstemp(prefix="oci_key_", suffix=".pem")
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_name, 0o600)
    except OSError:
        pass
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(pem_content)

    ci_config: dict[str, Any] = {
        "user": required_env["OCI_USER_OCID"],
        "fingerprint": required_env["OCI_FINGERPRINT"],
        "tenancy": required_env["OCI_TENANCY_OCID"],
        "region": required_env["OCI_REGION"],
        "key_file": str(tmp_path),
    }
    oci.config.validate_config(ci_config)
    return ci_config, tmp_path


def load_ssh_public_key(path: Path, ci_mode: bool = False) -> str:
    """Read an SSH public key from env (CI) or disk (~/.ssh)."""
    if ci_mode:
        env_key = os.environ.get("OCI_SSH_PUBLIC_KEY", "").strip()
        if not env_key:
            raise FileNotFoundError(
                "Missing required CI environment variable: OCI_SSH_PUBLIC_KEY"
            )
        return env_key

    candidates = [path]
    if path == Path("auto"):
        ssh_dir = Path.home() / ".ssh"
        candidates = [
            ssh_dir / "id_ed25519.pub",
            ssh_dir / "id_rsa.pub",
            ssh_dir / "oci_id_rsa.pub",
        ]

    for candidate in candidates:
        if candidate.is_file():
            content = candidate.read_text(encoding="utf-8").strip()
            if content:
                logger.info("Using SSH public key: %s", candidate)
                return content

    searched = ", ".join(str(c) for c in candidates)
    raise FileNotFoundError(
        f"No SSH public key found (checked: {searched}). "
        "Generate one with `ssh-keygen -t ed25519` or pass --ssh-key."
    )


def find_latest_image_id(
    compute: ComputeClient,
    compartment_id: str,
    operating_system: str,
    shape: str,
    os_version: str = "latest",
    ci_mode: bool = False,
) -> tuple[str, str]:
    """Find the newest compatible OS image OCID and display name for the given shape."""
    response = compute.list_images(
        compartment_id=compartment_id,
        operating_system=operating_system,
        shape=shape,
        sort_by="TIMECREATED",
        sort_order="DESC",
        limit=30,
    )
    images = response.data
    if os_version and os_version.lower() != "latest":
        filtered = [
            img
            for img in images
            if str(getattr(img, "operating_system_version", "")).startswith(os_version)
        ]
        if filtered:
            images = filtered
    if not images:
        raise RuntimeError(
            f"No images found for OS={operating_system!r}, version={os_version!r}, shape={shape!r}."
        )
    chosen = images[0]
    if ci_mode:
        logger.info("Selected image: %s", chosen.display_name)
    else:
        logger.info("Selected image: %s (%s)", chosen.display_name, chosen.id)
    return str(chosen.id), str(chosen.display_name)


def ensure_public_subnet(
    vnet: VirtualNetworkClient,
    compartment_id: str,
    subnet_id: str | None,
    ci_mode: bool = False,
) -> str:
    """Return the given subnet OCID, reuse an existing public subnet, or create one."""
    if subnet_id:
        logger.info("Using provided subnet.")
        return subnet_id

    vcns = vnet.list_vcns(compartment_id=compartment_id).data
    for vcn in vcns:
        subnets = vnet.list_subnets(compartment_id=compartment_id, vcn_id=vcn.id).data
        for subnet in subnets:
            if not subnet.prohibit_public_ip_on_vnic:
                if ci_mode:
                    logger.info("Reusing existing public subnet: %s", subnet.display_name)
                else:
                    logger.info(
                        "Reusing existing public subnet: %s (%s)",
                        subnet.display_name,
                        subnet.id,
                    )
                return str(subnet.id)

    logger.info("No public subnet found; creating VCN, Internet Gateway, and public subnet...")
    vcn_resp = vnet.create_vcn(
        CreateVcnDetails(
            compartment_id=compartment_id,
            cidr_block="10.0.0.0/16",
            display_name="free-tier-vcn",
            dns_label="freetiervcn",
        )
    )
    vcn = oci.wait_until(
        vnet,
        vnet.get_vcn(vcn_resp.data.id),
        "lifecycle_state",
        "AVAILABLE",
    ).data

    igw_resp = vnet.create_internet_gateway(
        CreateInternetGatewayDetails(
            compartment_id=compartment_id,
            vcn_id=vcn.id,
            display_name="free-tier-igw",
            is_enabled=True,
        )
    )
    igw = oci.wait_until(
        vnet,
        vnet.get_internet_gateway(igw_resp.data.id),
        "lifecycle_state",
        "AVAILABLE",
    ).data

    vnet.update_route_table(
        rt_id=vcn.default_route_table_id,
        update_route_table_details=UpdateRouteTableDetails(
            route_rules=[
                RouteRule(
                    destination="0.0.0.0/0",
                    destination_type="CIDR_BLOCK",
                    network_entity_id=igw.id,
                )
            ]
        ),
    )

    subnet_resp = vnet.create_subnet(
        CreateSubnetDetails(
            compartment_id=compartment_id,
            vcn_id=vcn.id,
            cidr_block="10.0.0.0/24",
            display_name="free-tier-public-subnet",
            dns_label="public",
            prohibit_public_ip_on_vnic=False,
        )
    )
    subnet = oci.wait_until(
        vnet,
        vnet.get_subnet(subnet_resp.data.id),
        "lifecycle_state",
        "AVAILABLE",
    ).data
    if ci_mode:
        logger.info("Created public subnet.")
    else:
        logger.info("Created public subnet: %s", subnet.id)
    return str(subnet.id)


def notify_windows(title: str, message: str) -> None:
    """Display a Windows 10/11 toast notification."""
    if sys.platform != "win32":
        return
    safe_title = xml_escape(title)
    safe_msg = xml_escape(message)
    ps_script = f"""
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$xml = [Windows.Data.Xml.Dom.XmlDocument]::new()
$xml.LoadXml('<toast duration="long"><visual><binding template="ToastGeneric"><text>{safe_title}</text><text>{safe_msg}</text></binding></visual><audio src="ms-winsoundevent:Notification.Default"/></toast>')
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}}\\WindowsPowerShell\\v1.0\\powershell.exe').Show($toast)
""".strip()
    encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-EncodedCommand", encoded],
            check=False,
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError as exc:
        logger.warning("Failed to show Windows notification: %s", exc)


def acquire_single_instance_lock() -> socket.socket | None:
    """Bind a local port to prevent multiple retry processes from running at once."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", SINGLE_INSTANCE_PORT))
        return sock
    except OSError:
        sock.close()
        return None


def disable_startup_launcher() -> None:
    """Remove the Windows Startup launcher once the server has been created."""
    if STARTUP_SHORTCUT.is_file():
        try:
            STARTUP_SHORTCUT.unlink()
            logger.info("Removed startup launcher: %s", STARTUP_SHORTCUT)
        except OSError as exc:
            logger.warning("Could not remove startup launcher: %s", exc)


def find_existing_instance(
    compute: ComputeClient,
    compartment_id: str,
    shape: str,
) -> str | None:
    """Return an active instance OCID for the target shape if one already exists."""
    active_states = {"PROVISIONING", "STARTING", "RUNNING"}
    instances = compute.list_instances(compartment_id=compartment_id).data
    for inst in instances:
        if inst.shape == shape and inst.lifecycle_state in active_states:
            return str(inst.id)
    return None


def finalize_allotted_instance(
    compute: ComputeClient,
    vnet: VirtualNetworkClient,
    compartment_id: str,
    instance_id: str,
    status: RetryStatus,
    ci_mode: bool = False,
) -> None:
    """Wait for RUNNING state, persist local info/status, notify, and mark CI output."""
    logger.info("Waiting for instance to reach RUNNING state...")
    oci.wait_until(
        compute,
        compute.get_instance(instance_id),
        "lifecycle_state",
        "RUNNING",
        max_wait_seconds=300,
    )

    set_github_output("allotted", "true")
    status.state = "allotted"
    status.allotted = True
    status.next_attempt_at = None
    status.last_message = "server alloted"

    if ci_mode:
        # Never expose public IP or OCIDs in public GitHub Actions logs.
        logger.info("server alloted! Check your Oracle Cloud Console for the instance IP.")
        return

    attachments = compute.list_vnic_attachments(
        compartment_id=compartment_id,
        instance_id=instance_id,
    ).data
    public_ip: str | None = None
    for att in attachments:
        if att.vnic_id:
            vnic = vnet.get_vnic(att.vnic_id).data
            if vnic.public_ip:
                public_ip = str(vnic.public_ip)
                break

    status.instance_id = instance_id
    status.public_ip = public_ip

    if public_ip:
        ssh_cmd = f"ssh -i {Path.home() / '.ssh' / 'id_ed25519'} ubuntu@{public_ip}"
        status.ssh_command = ssh_cmd
        info = (
            f"Instance OCID: {instance_id}\n"
            f"Public IP: {public_ip}\n"
            f"SSH Command: {ssh_cmd}\n"
        )
        SERVER_INFO_FILE.write_text(info, encoding="utf-8")
        logger.info("SUCCESS! Public IP: %s (saved to %s)", public_ip, SERVER_INFO_FILE)
        notify_windows(
            "Oracle Cloud Server Created!",
            f"Public IP: {public_ip} — Connect: ssh ubuntu@{public_ip}",
        )
    else:
        SERVER_INFO_FILE.write_text(f"Instance OCID: {instance_id}\n", encoding="utf-8")
        logger.info("Instance is RUNNING (check OCI Console for Public IP): %s", instance_id)
        notify_windows(
            "Oracle Cloud Server Created!",
            "Your Always Free ARM server is running. Check OCI Console for its IP.",
        )

    write_status(status)
    disable_startup_launcher()


def run_retry_loop(cfg: LaunchConfig) -> int:
    """Run the retry loop across all Availability Domains until launch succeeds."""
    set_github_output("allotted", "false")
    started_monotonic = time.monotonic()
    deadline_monotonic = (
        started_monotonic + cfg.max_minutes * 60.0
        if cfg.max_minutes is not None
        else None
    )

    if not cfg.ci_mode and SERVER_INFO_FILE.is_file():
        configure_logging(clear_existing=False, ci_mode=False)
        logger.info(
            "Server already created (see %s). Remove that file to launch another.",
            SERVER_INFO_FILE,
        )
        return 0

    lock_sock: socket.socket | None = None
    if not cfg.ci_mode:
        lock_sock = acquire_single_instance_lock()
        if lock_sock is None:
            configure_logging(clear_existing=False, ci_mode=False)
            logger.info("Another oci_retry instance is already running. Exiting.")
            return 0

    tmp_key_path: Path | None = None
    db: TelemetryDB | None = None
    session_id: int | None = None
    session_final_status = "stopped"
    try:
        if not cfg.ci_mode:
            db = TelemetryDB()
            saved = db.get_settings()
            if cfg.interval_seconds == DEFAULT_INTERVAL_SECONDS:
                cfg = replace(cfg, interval_seconds=int(saved["interval_seconds"]))
            if cfg.shape == DEFAULT_SHAPE:
                cfg = replace(cfg, shape=str(saved["shape"]))
            if cfg.os_version == "latest":
                cfg = replace(cfg, os_version=str(saved["os_version"]))
            if cfg.ocpus == DEFAULT_OCPUS:
                cfg = replace(cfg, ocpus=float(saved["ocpus"]))
            if cfg.memory_gb == DEFAULT_MEMORY_GB:
                cfg = replace(cfg, memory_gb=float(saved["memory_gb"]))
            if cfg.boot_gb == DEFAULT_BOOT_GB:
                cfg = replace(cfg, boot_gb=int(saved["boot_gb"]))

        try:
            oci_config, tmp_key_path = load_oci_config_and_key_file(cfg)
        except (ConfigFileNotFound, InvalidConfig) as exc:
            configure_logging(clear_existing=False, ci_mode=cfg.ci_mode)
            logger.error("OCI config error: %s", exc)
            session_final_status = "error"
            return 1

        region = str(oci_config.get("region", "unknown"))
        if db is not None:
            session_id = db.start_session(
                mode="local",
                region=region,
                shape=cfg.shape,
                ocpus=cfg.ocpus,
                memory_gb=cfg.memory_gb,
                interval_seconds=cfg.interval_seconds,
            )
        status = RetryStatus(
            state="initializing",
            attempt=0,
            shape=cfg.shape,
            ocpus=cfg.ocpus,
            memory_gb=cfg.memory_gb,
            region=region,
            interval_seconds=cfg.interval_seconds,
            last_message="Checking existing instances...",
            started_at=now_iso(),
            pid=os.getpid(),
        )

        compartment_id = str(oci_config["tenancy"])
        identity = IdentityClient(oci_config)
        compute = ComputeClient(oci_config)
        vnet = VirtualNetworkClient(oci_config)

        try:
            existing_id = find_existing_instance(compute, compartment_id, cfg.shape)
        except ServiceError:
            existing_id = None

        if existing_id:
            configure_logging(clear_existing=False, ci_mode=cfg.ci_mode)
            logger.info("Found existing active %s instance in OCI.", cfg.shape)
            finalize_allotted_instance(
                compute,
                vnet,
                compartment_id,
                existing_id,
                status,
                ci_mode=cfg.ci_mode,
            )
            return 0

        configure_logging(clear_existing=True, ci_mode=cfg.ci_mode)
        if not cfg.ci_mode:
            write_status(status)

        try:
            ssh_key = load_ssh_public_key(cfg.ssh_public_key_path, ci_mode=cfg.ci_mode)
        except FileNotFoundError as exc:
            logger.error("%s", exc)
            status.state = "error"
            status.last_message = str(exc)
            if not cfg.ci_mode:
                write_status(status)
            return 1

        try:
            ads = [ad.name for ad in identity.list_availability_domains(compartment_id).data]
            if not ads:
                logger.error("No Availability Domains found in tenancy.")
                return 1
            if cfg.ci_mode:
                logger.info("Discovered %d Availability Domain(s) in %s.", len(ads), region)
            else:
                logger.info("Availability Domains: %s", ", ".join(ads))
                status.availability_domain = ", ".join(ads)

            image_id, image_name = find_latest_image_id(
                compute,
                compartment_id,
                cfg.operating_system,
                cfg.shape,
                os_version=cfg.os_version,
                ci_mode=cfg.ci_mode,
            )
            status.image_name = image_name
            subnet_id = ensure_public_subnet(
                vnet, compartment_id, cfg.subnet_id, ci_mode=cfg.ci_mode
            )
        except ServiceError as exc:
            logger.error("OCI API error (%s - %s): %s", exc.status, exc.code, exc.message)
            status.state = "error"
            status.last_message = f"OCI API error ({exc.status} - {exc.code})"
            if not cfg.ci_mode:
                write_status(status)
            return 1

        shape_config = (
            LaunchInstanceShapeConfigDetails(
                ocpus=cfg.ocpus,
                memory_in_gbs=cfg.memory_gb,
            )
            if cfg.shape.endswith(".Flex")
            else None
        )

        attempt = 0
        consecutive_429 = 0
        while True:
            for idx, ad in enumerate(ads, start=1):
                attempt += 1
                ad_label = f"AD-{idx}" if cfg.ci_mode else ad
                logger.info(
                    "Attempt #%d | %s | shape=%s (%.0f OCPU, %.0f GB RAM)",
                    attempt,
                    ad_label,
                    cfg.shape,
                    cfg.ocpus,
                    cfg.memory_gb,
                )
                status.state = "running"
                status.attempt = attempt
                status.last_attempt_at = now_iso()
                status.next_attempt_at = None
                status.last_message = f"Attempting launch in {ad_label}..."
                if not cfg.ci_mode:
                    write_status(status)

                details = LaunchInstanceDetails(
                    availability_domain=ad,
                    compartment_id=compartment_id,
                    display_name=cfg.display_name,
                    shape=cfg.shape,
                    shape_config=shape_config,
                    create_vnic_details=CreateVnicDetails(
                        subnet_id=subnet_id,
                        assign_public_ip=True,
                    ),
                    source_details=InstanceSourceViaImageDetails(
                        image_id=image_id,
                        boot_volume_size_in_gbs=cfg.boot_gb,
                    ),
                    metadata={"ssh_authorized_keys": ssh_key},
                )
                t0 = time.perf_counter()
                try:
                    resp = compute.launch_instance(details)
                    latency_ms = (time.perf_counter() - t0) * 1000.0
                    status.last_latency_ms = round(latency_ms, 1)
                    consecutive_429 = 0
                    instance = resp.data
                    if db is not None and session_id is not None:
                        db.record_attempt(
                            session_id,
                            attempt,
                            ad_label,
                            "allotted",
                            200,
                            latency_ms,
                            "server alloted",
                        )
                    if cfg.ci_mode:
                        logger.info("Instance launch accepted!")
                    else:
                        logger.info("Instance launch accepted! OCID: %s", instance.id)
                    finalize_allotted_instance(
                        compute,
                        vnet,
                        compartment_id,
                        str(instance.id),
                        status,
                        ci_mode=cfg.ci_mode,
                    )
                    session_final_status = "allotted"
                    return 0
                except ServiceError as exc:
                    latency_ms = (time.perf_counter() - t0) * 1000.0
                    status.last_latency_ms = round(latency_ms, 1)
                    msg = (exc.message or "").lower()
                    if exc.status == 429 or "too many requests" in msg:
                        consecutive_429 += 1
                        backoff = compute_rate_limit_backoff(consecutive_429)
                        logger.warning(
                            "Rate limited (429, streak=%d). Backing off extra %ds...",
                            consecutive_429,
                            backoff,
                        )
                        status.state = "rate_limited"
                        status.rate_limit_hits += 1
                        status.last_message = f"Rate limited (429), backing off {backoff}s..."
                        if db is not None and session_id is not None:
                            db.record_attempt(
                                session_id,
                                attempt,
                                ad_label,
                                "rate_limited",
                                exc.status,
                                latency_ms,
                                f"429 TooManyRequests (backoff {backoff}s)",
                            )
                        if not cfg.ci_mode:
                            write_status(status)
                        time.sleep(backoff)
                    elif (
                        "out of host capacity" in msg
                        or "out of capacity" in msg
                        or exc.status == 500
                    ):
                        consecutive_429 = 0
                        logger.info("Out of capacity in %s (%.0fms).", ad_label, latency_ms)
                        status.out_of_capacity_hits += 1
                        status.last_message = f"Out of capacity in {ad_label}."
                        if db is not None and session_id is not None:
                            db.record_attempt(
                                session_id,
                                attempt,
                                ad_label,
                                "out_of_capacity",
                                exc.status,
                                latency_ms,
                                "Out of host capacity",
                            )
                    elif "limitexceeded" in msg.replace(" ", "") or "quota" in msg:
                        logger.error("Quota/Limit exceeded: %s", exc.message)
                        status.state = "error"
                        status.last_message = f"Quota exceeded: {exc.message}"
                        if db is not None and session_id is not None:
                            db.record_attempt(
                                session_id,
                                attempt,
                                ad_label,
                                "quota_exceeded",
                                exc.status,
                                latency_ms,
                                str(exc.message),
                            )
                        if not cfg.ci_mode:
                            write_status(status)
                        session_final_status = "error"
                        return 1
                    else:
                        logger.error("OCI API error (%s): %s", exc.status, exc.message)
                        status.state = "error"
                        status.last_message = f"OCI API error ({exc.status})"
                        if db is not None and session_id is not None:
                            db.record_attempt(
                                session_id,
                                attempt,
                                ad_label,
                                "api_error",
                                exc.status,
                                latency_ms,
                                str(exc.message),
                            )
                        if not cfg.ci_mode:
                            write_status(status)
                        session_final_status = "error"
                        return 1
                except (RequestException, OSError) as exc:
                    latency_ms = (time.perf_counter() - t0) * 1000.0
                    status.last_latency_ms = round(latency_ms, 1)
                    status.network_error_hits += 1
                    status.last_message = "Transient network error; retrying next round."
                    logger.warning("Transient network error during launch: %s", exc)
                    if db is not None and session_id is not None:
                        db.record_attempt(
                            session_id,
                            attempt,
                            ad_label,
                            "network_error",
                            None,
                            latency_ms,
                            str(exc),
                        )

            if cfg.once:
                logger.info("--once flag set; exiting after single round.")
                session_final_status = "completed_once"
                return 0 if cfg.ci_mode else 2

            if deadline_monotonic is not None:
                remaining = deadline_monotonic - time.monotonic()
                if remaining <= cfg.interval_seconds:
                    logger.info(
                        "Time window reached (%.1fm). Exiting cleanly until next scheduled run.",
                        cfg.max_minutes,
                    )
                    session_final_status = "completed_window"
                    return 0

            jitter = 0 if cfg.ci_mode else random.randint(-5, 5)
            sleep_seconds = max(30, cfg.interval_seconds + jitter)
            logger.info("Sleeping %ds before next round...", sleep_seconds)
            status.state = "sleeping"
            status.next_attempt_at = future_iso(sleep_seconds)
            if not cfg.ci_mode:
                write_status(status)
            time.sleep(sleep_seconds)
    finally:
        if db is not None and session_id is not None:
            db.end_session(session_id, session_final_status)
        if lock_sock is not None:
            lock_sock.close()
        if tmp_key_path is not None and tmp_key_path.is_file():
            try:
                tmp_key_path.unlink()
            except OSError:
                pass


def parse_args(argv: list[str] | None = None) -> LaunchConfig:
    """Parse command-line arguments into a LaunchConfig."""
    parser = argparse.ArgumentParser(
        description="Auto-retry launching an OCI Always Free compute instance."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path.home() / ".oci" / "config",
        help="Path to OCI config file (default: ~/.oci/config)",
    )
    parser.add_argument("--profile", default="DEFAULT", help="OCI config profile name")
    parser.add_argument("--name", default="free-arm-server", help="Instance display name")
    parser.add_argument("--shape", default=DEFAULT_SHAPE, help="Compute shape")
    parser.add_argument("--ocpus", type=float, default=DEFAULT_OCPUS, help="OCPUs (max 4)")
    parser.add_argument("--ram", type=float, default=DEFAULT_MEMORY_GB, help="RAM GB (max 24)")
    parser.add_argument("--boot-gb", type=int, default=DEFAULT_BOOT_GB, help="Boot volume GB")
    parser.add_argument("--os", default=DEFAULT_OS, help="Operating system name")
    parser.add_argument("--os-version", default="latest", help="OS version prefix (e.g. 24.04, 22.04, latest)")
    parser.add_argument(
        "--ssh-key",
        type=Path,
        default=Path("auto"),
        help="Path to SSH public key (.pub). Defaults to auto-detect in ~/.ssh/",
    )
    parser.add_argument("--subnet-id", default=None, help="Optional existing Subnet OCID")
    parser.add_argument(
        "--interval",
        type=int,
        default=DEFAULT_INTERVAL_SECONDS,
        help="Seconds to wait between full AD rounds (default: 120)",
    )
    parser.add_argument(
        "--ci",
        action="store_true",
        help="Run in public-safe CI mode reading credentials from environment variables",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single attempt round and exit",
    )
    parser.add_argument(
        "--max-minutes",
        type=float,
        default=None,
        help="Stop cleanly after N minutes (useful for scheduled GitHub Actions runs)",
    )
    args = parser.parse_args(argv)
    return LaunchConfig(
        config_path=args.config,
        profile=args.profile,
        display_name=args.name,
        shape=args.shape,
        ocpus=args.ocpus,
        memory_gb=args.memory_gb if hasattr(args, "memory_gb") else args.ram,
        boot_gb=args.boot_gb,
        operating_system=args.os,
        os_version=args.os_version,
        ssh_public_key_path=args.ssh_key,
        subnet_id=args.subnet_id,
        interval_seconds=args.interval,
        ci_mode=args.ci,
        once=args.once,
        max_minutes=args.max_minutes,
    )


if __name__ == "__main__":
    try:
        sys.exit(run_retry_loop(parse_args()))
    except Exception:
        logger.exception("Unhandled error in oci_retry")
        sys.exit(1)
