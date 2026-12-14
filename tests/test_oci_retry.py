"""Unit and integration tests for OCI Always Free Provisioner."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml
from fastapi.testclient import TestClient
from oci.exceptions import InvalidConfig, RequestException, ServiceError

from db import TelemetryDB
import oci_retry
import server


def make_service_error(status: int, code: str, message: str) -> ServiceError:
    """Create a realistic OCI ServiceError for mocked API responses."""
    return ServiceError(
        status=status,
        code=code,
        headers={},
        message=message,
    )


def test_parse_args_defaults() -> None:
    cfg = oci_retry.parse_args([])
    assert cfg.shape == "VM.Standard.A1.Flex"
    assert cfg.ocpus == 2.0
    assert cfg.memory_gb == 12.0
    assert cfg.interval_seconds == 120
    assert cfg.ci_mode is False
    assert cfg.once is False
    assert cfg.max_minutes is None


def test_parse_args_ci_flags() -> None:
    cfg = oci_retry.parse_args(["--ci", "--once", "--max-minutes", "12", "--interval", "120"])
    assert cfg.ci_mode is True
    assert cfg.once is True
    assert cfg.max_minutes == 12.0
    assert cfg.interval_seconds == 120


def test_ci_config_missing_env_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "OCI_USER_OCID",
        "OCI_FINGERPRINT",
        "OCI_TENANCY_OCID",
        "OCI_REGION",
        "OCI_PRIVATE_KEY",
    ):
        monkeypatch.delenv(key, raising=False)

    cfg = oci_retry.parse_args(["--ci"])
    with pytest.raises(InvalidConfig, match="Missing required CI environment variables"):
        oci_retry.load_oci_config_and_key_file(cfg)


def test_ci_config_creates_and_loads_temp_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OCI_USER_OCID", "ocid1.user.oc1..fake")
    monkeypatch.setenv("OCI_FINGERPRINT", "aa:bb:cc")
    monkeypatch.setenv("OCI_TENANCY_OCID", "ocid1.tenancy.oc1..fake")
    monkeypatch.setenv("OCI_REGION", "ap-singapore-2")
    monkeypatch.setenv("OCI_PRIVATE_KEY", "-----BEGIN KEY-----\\nabc\\n-----END KEY-----")

    cfg = oci_retry.parse_args(["--ci"])
    with patch("oci.config.validate_config") as mock_validate:
        loaded, tmp_path = oci_retry.load_oci_config_and_key_file(cfg)

    try:
        mock_validate.assert_called_once()
        assert tmp_path is not None
        assert tmp_path.is_file()
        assert "-----BEGIN KEY-----\nabc\n-----END KEY-----" in tmp_path.read_text(encoding="utf-8")
        assert loaded["region"] == "ap-singapore-2"
    finally:
        if tmp_path and tmp_path.is_file():
            tmp_path.unlink()


def test_ci_mode_out_of_capacity_exits_zero_and_redacts_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    gh_output = tmp_path / "github_output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_output))
    monkeypatch.setenv("OCI_USER_OCID", "ocid1.user.oc1..secretuser")
    monkeypatch.setenv("OCI_FINGERPRINT", "11:22:33")
    monkeypatch.setenv("OCI_TENANCY_OCID", "ocid1.tenancy.oc1..secrettenancy")
    monkeypatch.setenv("OCI_REGION", "ap-singapore-2")
    monkeypatch.setenv("OCI_PRIVATE_KEY", "FAKE-PEM")
    monkeypatch.setenv("OCI_SSH_PUBLIC_KEY", "ssh-ed25519 AAAAsecretkey")

    mock_identity = MagicMock()
    mock_identity.list_availability_domains.return_value = SimpleNamespace(
        data=[SimpleNamespace(name="SECRET:AP-SINGAPORE-2-AD-1")]
    )
    mock_compute = MagicMock()
    mock_compute.list_instances.return_value = SimpleNamespace(data=[])
    mock_compute.list_images.return_value = SimpleNamespace(
        data=[SimpleNamespace(id="ocid1.image.oc1..secretimg", display_name="Ubuntu-24.04-ARM")]
    )
    mock_compute.launch_instance.side_effect = make_service_error(
        500, "InternalError", "Out of host capacity."
    )
    mock_vnet = MagicMock()
    mock_vnet.list_vcns.return_value = SimpleNamespace(
        data=[SimpleNamespace(id="ocid1.vcn.oc1..secretvcn")]
    )
    mock_vnet.list_subnets.return_value = SimpleNamespace(
        data=[
            SimpleNamespace(
                id="ocid1.subnet.oc1..secretsubnet",
                display_name="public-subnet",
                prohibit_public_ip_on_vnic=False,
            )
        ]
    )

    cfg = oci_retry.parse_args(["--ci", "--once"])
    with (
        patch("oci.config.validate_config"),
        patch("oci_retry.IdentityClient", return_value=mock_identity),
        patch("oci_retry.ComputeClient", return_value=mock_compute),
        patch("oci_retry.VirtualNetworkClient", return_value=mock_vnet),
    ):
        rc = oci_retry.run_retry_loop(cfg)

    assert rc == 0
    assert "allotted=false" in gh_output.read_text(encoding="utf-8")
    joined_logs = capsys.readouterr().out
    assert "Attempt #1" in joined_logs
    assert "secretimg" not in joined_logs
    assert "secretsubnet" not in joined_logs
    assert "secretuser" not in joined_logs
    assert "AAAAsecretkey" not in joined_logs


def test_ci_mode_launch_success_sets_allotted_true_without_leaking_ip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    gh_output = tmp_path / "github_output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_output))
    monkeypatch.setenv("OCI_USER_OCID", "ocid1.user.oc1..secretuser")
    monkeypatch.setenv("OCI_FINGERPRINT", "11:22:33")
    monkeypatch.setenv("OCI_TENANCY_OCID", "ocid1.tenancy.oc1..secrettenancy")
    monkeypatch.setenv("OCI_REGION", "ap-singapore-2")
    monkeypatch.setenv("OCI_PRIVATE_KEY", "FAKE-PEM")
    monkeypatch.setenv("OCI_SSH_PUBLIC_KEY", "ssh-ed25519 AAAAsecretkey")

    mock_identity = MagicMock()
    mock_identity.list_availability_domains.return_value = SimpleNamespace(
        data=[SimpleNamespace(name="AD-1")]
    )
    mock_compute = MagicMock()
    mock_compute.list_instances.return_value = SimpleNamespace(data=[])
    mock_compute.list_images.return_value = SimpleNamespace(
        data=[SimpleNamespace(id="ocid1.image.oc1..secretimg", display_name="Ubuntu-24.04-ARM")]
    )
    mock_compute.launch_instance.return_value = SimpleNamespace(
        data=SimpleNamespace(id="ocid1.instance.oc1..secretinst")
    )
    mock_vnet = MagicMock()
    mock_vnet.list_vcns.return_value = SimpleNamespace(
        data=[SimpleNamespace(id="ocid1.vcn.oc1..secretvcn")]
    )
    mock_vnet.list_subnets.return_value = SimpleNamespace(
        data=[
            SimpleNamespace(
                id="ocid1.subnet.oc1..secretsubnet",
                display_name="public-subnet",
                prohibit_public_ip_on_vnic=False,
            )
        ]
    )

    cfg = oci_retry.parse_args(["--ci", "--once"])
    with (
        patch("oci.config.validate_config"),
        patch("oci.wait_until"),
        patch("oci_retry.IdentityClient", return_value=mock_identity),
        patch("oci_retry.ComputeClient", return_value=mock_compute),
        patch("oci_retry.VirtualNetworkClient", return_value=mock_vnet),
    ):
        rc = oci_retry.run_retry_loop(cfg)

    assert rc == 0
    assert "allotted=true" in gh_output.read_text(encoding="utf-8")
    out = capsys.readouterr().out
    assert "secretinst" not in out
    assert "server alloted!" in out


def test_rate_limit_triggers_backoff_and_succeeds_next_round(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gh_output = tmp_path / "github_output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_output))
    monkeypatch.setenv("OCI_USER_OCID", "ocid1.user.oc1..u")
    monkeypatch.setenv("OCI_FINGERPRINT", "11:22")
    monkeypatch.setenv("OCI_TENANCY_OCID", "ocid1.tenancy.oc1..t")
    monkeypatch.setenv("OCI_REGION", "ap-singapore-2")
    monkeypatch.setenv("OCI_PRIVATE_KEY", "FAKE-PEM")
    monkeypatch.setenv("OCI_SSH_PUBLIC_KEY", "ssh-ed25519 AAAAkey")

    mock_identity = MagicMock()
    mock_identity.list_availability_domains.return_value = SimpleNamespace(
        data=[SimpleNamespace(name="AD-1")]
    )
    mock_compute = MagicMock()
    mock_compute.list_instances.return_value = SimpleNamespace(data=[])
    mock_compute.list_images.return_value = SimpleNamespace(
        data=[SimpleNamespace(id="img1", display_name="Ubuntu")]
    )
    mock_compute.launch_instance.side_effect = [
        make_service_error(429, "TooManyRequests", "Too many requests"),
        SimpleNamespace(data=SimpleNamespace(id="inst1")),
    ]
    mock_vnet = MagicMock()
    mock_vnet.list_vcns.return_value = SimpleNamespace(data=[SimpleNamespace(id="vcn1")])
    mock_vnet.list_subnets.return_value = SimpleNamespace(
        data=[SimpleNamespace(id="sub1", display_name="pub", prohibit_public_ip_on_vnic=False)]
    )

    cfg = oci_retry.parse_args(["--ci", "--interval", "120"])
    with (
        patch("oci.config.validate_config"),
        patch("oci.wait_until"),
        patch("oci_retry.IdentityClient", return_value=mock_identity),
        patch("oci_retry.ComputeClient", return_value=mock_compute),
        patch("oci_retry.VirtualNetworkClient", return_value=mock_vnet),
        patch("oci_retry.time.sleep") as mock_sleep,
    ):
        rc = oci_retry.run_retry_loop(cfg)

    assert rc == 0
    assert mock_sleep.call_args_list[0].args[0] == 60
    assert mock_sleep.call_args_list[1].args[0] == 120
    assert "allotted=true" in gh_output.read_text(encoding="utf-8")


def test_dashboard_endpoints_and_security_headers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_status = tmp_path / "status.json"
    fake_log = tmp_path / "oci_retry.log"
    fake_server_info = tmp_path / "server_info.txt"

    fake_status.write_text(
        json.dumps({"state": "sleeping", "attempt": 5, "region": "ap-singapore-2"}),
        encoding="utf-8",
    )
    fake_log.write_text("2026-12-13 | INFO | Attempt #5\n", encoding="utf-8")

    monkeypatch.setattr(server, "STATUS_FILE", fake_status)
    monkeypatch.setattr(server, "LOG_FILE", fake_log)
    monkeypatch.setattr(server, "SERVER_INFO_FILE", fake_server_info)
    monkeypatch.setattr(server, "is_worker_running", lambda: True)

    client = TestClient(server.app)

    home = client.get("/")
    assert home.status_code == 200
    assert "Always Free Provisioner" in home.text
    assert home.headers["X-Content-Type-Options"] == "nosniff"
    assert home.headers["X-Frame-Options"] == "DENY"

    st = client.get("/api/status")
    assert st.status_code == 200
    assert st.json()["attempt"] == 5
    assert st.json()["worker_running"] is True

    logs = client.get("/api/logs?lines=50")
    assert logs.status_code == 200
    assert logs.json()["lines"] == ["2026-12-13 | INFO | Attempt #5"]

    bad_logs = client.get("/api/logs?lines=9999")
    assert bad_logs.status_code == 422

    # Simulate server allotted state via server_info.txt
    fake_server_info.write_text(
        "Instance OCID: ocid1.instance.oc1..test\n"
        "Public IP: 129.150.1.2\n"
        "SSH Command: ssh ubuntu@129.150.1.2\n",
        encoding="utf-8",
    )
    st2 = client.get("/api/status")
    assert st2.json()["allotted"] is True
    assert st2.json()["state"] == "allotted"
    assert st2.json()["public_ip"] == "129.150.1.2"


def test_workflow_yaml_and_gitignore_are_valid() -> None:
    root = Path(__file__).resolve().parent.parent
    workflow_path = root / ".github" / "workflows" / "oci-retry.yml"
    gitignore_path = root / ".gitignore"

    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    assert workflow["name"] == "OCI Always Free Retry"
    on_section = workflow.get(True) or workflow.get("on", {})
    assert "workflow_dispatch" in on_section
    assert "schedule" not in on_section
    steps = workflow["jobs"]["retry-launch"]["steps"]
    commands = "\n".join(str(s.get("run", "")) for s in steps)
    assert "--ci --once" in commands
    assert 'gh issue create' in commands
    assert 'server alloted' in commands
    assert 'gh workflow disable' in commands

    gitignore = gitignore_path.read_text(encoding="utf-8")
    for pattern in ("*.pem", "*.log", "server_info.txt", "status.json", ".oci/", ".venv/"):
        assert pattern in gitignore

    assert (root / ".nojekyll").is_file()
    pages_html = (root / "index.html").read_text(encoding="utf-8")
    pages_js = (root / "pages" / "app.js").read_text(encoding="utf-8")
    assert "Cloud Monitor" in pages_html
    assert "github_pat_" not in pages_js
    assert "ocid1." not in pages_js
    assert "ocid1." not in pages_html


def test_rate_limit_exponential_backoff_and_network_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert oci_retry.compute_rate_limit_backoff(1) == 60
    assert oci_retry.compute_rate_limit_backoff(2) == 120
    assert oci_retry.compute_rate_limit_backoff(3) == 240
    assert oci_retry.compute_rate_limit_backoff(4) == 300

    gh_output = tmp_path / "github_output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_output))
    monkeypatch.setenv("OCI_USER_OCID", "ocid1.user.oc1..u")
    monkeypatch.setenv("OCI_FINGERPRINT", "11:22")
    monkeypatch.setenv("OCI_TENANCY_OCID", "ocid1.tenancy.oc1..t")
    monkeypatch.setenv("OCI_REGION", "ap-singapore-2")
    monkeypatch.setenv("OCI_PRIVATE_KEY", "FAKE-PEM")
    monkeypatch.setenv("OCI_SSH_PUBLIC_KEY", "ssh-ed25519 AAAAkey")

    mock_identity = MagicMock()
    mock_identity.list_availability_domains.return_value = SimpleNamespace(
        data=[SimpleNamespace(name="AD-1")]
    )
    mock_compute = MagicMock()
    mock_compute.list_instances.return_value = SimpleNamespace(data=[])
    mock_compute.list_images.return_value = SimpleNamespace(
        data=[SimpleNamespace(id="img1", display_name="Ubuntu")]
    )
    mock_compute.launch_instance.side_effect = [
        RequestException("Temporary DNS timeout"),
        SimpleNamespace(data=SimpleNamespace(id="inst1")),
    ]
    mock_vnet = MagicMock()
    mock_vnet.list_vcns.return_value = SimpleNamespace(data=[SimpleNamespace(id="vcn1")])
    mock_vnet.list_subnets.return_value = SimpleNamespace(
        data=[SimpleNamespace(id="sub1", display_name="pub", prohibit_public_ip_on_vnic=False)]
    )

    cfg = oci_retry.parse_args(["--ci", "--interval", "120"])
    with (
        patch("oci.config.validate_config"),
        patch("oci.wait_until"),
        patch("oci_retry.IdentityClient", return_value=mock_identity),
        patch("oci_retry.ComputeClient", return_value=mock_compute),
        patch("oci_retry.VirtualNetworkClient", return_value=mock_vnet),
        patch("oci_retry.time.sleep"),
    ):
        rc = oci_retry.run_retry_loop(cfg)

    assert rc == 0
    assert "allotted=true" in gh_output.read_text(encoding="utf-8")


def test_sqlite_telemetry_settings_and_csrf_protection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = TelemetryDB(tmp_path / "telemetry.db")
    sid = db.start_session("local", "ap-singapore-2", "VM.Standard.A1.Flex", 2.0, 12.0, 120)
    db.record_attempt(sid, 1, "AD-1", "out_of_capacity", 500, 180.5, "Out of capacity")
    db.record_attempt(sid, 2, "AD-1", "rate_limited", 429, 95.0, "429 TooManyRequests")
    db.end_session(sid, "stopped")

    analytics = db.get_analytics()
    assert analytics["total_attempts"] == 2
    assert analytics["total_sessions"] == 1
    assert analytics["rate_limit_pct"] == 50.0
    assert analytics["outcomes"]["out_of_capacity"] == 1
    assert len(analytics["recent_latencies"]) == 2

    monkeypatch.setattr(server, "TelemetryDB", lambda: db)
    client = TestClient(server.app)

    res_analytics = client.get("/api/analytics")
    assert res_analytics.status_code == 200
    assert res_analytics.json()["total_attempts"] == 2

    # Cross-origin POST must be blocked
    csrf_res = client.post(
        "/api/settings",
        headers={"Origin": "https://evil.example"},
        json={"interval_seconds": 120, "ocpus": 2, "memory_gb": 12, "boot_gb": 50},
    )
    assert csrf_res.status_code == 403

    # Valid same-origin POST updates SQLite settings
    ok_res = client.post(
        "/api/settings",
        headers={"Origin": "http://127.0.0.1:8765"},
        json={"interval_seconds": 150, "ocpus": 2, "memory_gb": 12, "boot_gb": 60},
    )
    assert ok_res.status_code == 200
    assert ok_res.json()["settings"]["interval_seconds"] == 150

    # Invalid bounds rejected
    bad_res = client.post(
        "/api/settings",
        headers={"Origin": "http://127.0.0.1:8765"},
        json={"interval_seconds": 5, "ocpus": 99, "memory_gb": 12, "boot_gb": 10},
    )
    assert bad_res.status_code == 422


def test_os_version_filter_and_shape_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_compute = MagicMock()
    mock_compute.list_images.return_value = SimpleNamespace(
        data=[
            SimpleNamespace(id="img24", display_name="Ubuntu-24.04", operating_system_version="24.04"),
            SimpleNamespace(id="img22", display_name="Ubuntu-22.04", operating_system_version="22.04"),
        ]
    )
    img_id, img_name = oci_retry.find_latest_image_id(
        mock_compute, "comp1", "Canonical Ubuntu", "VM.Standard.A1.Flex", os_version="22.04", ci_mode=True
    )
    assert img_id == "img22"
    assert img_name == "Ubuntu-22.04"

    db = TelemetryDB(tmp_path / "telemetry.db")
    monkeypatch.setattr(server, "TelemetryDB", lambda: db)
    client = TestClient(server.app)

    res = client.post(
        "/api/settings",
        headers={"Origin": "http://127.0.0.1:8765"},
        json={
            "interval_seconds": 120,
            "shape": "VM.Standard.E2.1.Micro",
            "os_version": "22.04",
            "ocpus": 1,
            "memory_gb": 1,
            "boot_gb": 50,
        },
    )
    assert res.status_code == 200
    body = res.json()["settings"]
    assert body["shape"] == "VM.Standard.E2.1.Micro"
    assert body["os_version"] == "22.04"
