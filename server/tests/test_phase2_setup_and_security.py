"""Phase 2 tests: First-run setup wizard, loopback session security, DNS-rebinding/CSRF defense, QR pairing, and device management."""

from __future__ import annotations

import json
from pathlib import Path
import time
import urllib.request

from fastapi.testclient import TestClient
import httpx
import pytest

from auth import hash_token
from piphotos_server.desktop_server import DesktopServer, create_desktop_app, generate_qr_svg
from piphotos_server.runtime import EmbeddedServerRuntime, RuntimeState
from piphotos_server.setup_wizard import (
    SetupError,
    SetupWizardService,
    compute_recommended_allocation,
    detect_existing_installations,
    list_available_drives,
    validate_storage_folder,
)
from piphotos_server.windows_integration import AutostartManager, PowerAssertionManager
from tls_cert import _parse_windows_ipconfig


class _FakeAutostartStore:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def get(self, name: str) -> str | None:
        return self.values.get(name)

    def set(self, name: str, value: str) -> None:
        self.values[name] = value

    def delete(self, name: str) -> None:
        self.values.pop(name, None)


def _make_runtime(tmp_path: Path, name: str = "inst") -> EmbeddedServerRuntime:
    data_dir = tmp_path / name
    data_dir.mkdir(parents=True, exist_ok=True)
    pm = PowerAssertionManager(mode="follow_windows")
    return EmbeddedServerRuntime(data_dir=data_dir, power_manager=pm)


def _auth_session(client: TestClient | httpx.Client, app_or_srv, *, user_id: str = "local-owner", role: str = "owner", user_name: str = "Owner") -> dict[str, str]:
    if isinstance(app_or_srv, DesktopServer):
        tok = app_or_srv.issue_bootstrap_token(user_id=user_id, role=role, user_name=user_name)
    else:
        tok = app_or_srv.state.bootstrap_store.issue(user_id=user_id, role=role, user_name=user_name)
    res = client.post("/desktop/api/auth/session", json={"bootstrap_token": tok})
    assert res.status_code == 200, res.text
    body = res.json()
    return {"x-piphotos-csrf": body["csrf_token"]}


def _setup_params(tmp_path: Path, data_dir: Path, storage_dir: Path | None = None, *, port: int = 19450) -> dict:
    st_dir = storage_dir or (tmp_path / "vault_storage")
    return {
        "mode": "fresh",
        "server_name": "Family Vault",
        "owner_name": "Alex",
        "data_dir": str(data_dir),
        "storage_dir": str(st_dir),
        "port": port,
        "allocation_bytes": 5 * 1024 * 1024 * 1024,
        "power_mode": "follow_windows",
        "autostart": False,
    }


class TestSetupWizard:
    def test_set01_drive_and_folder_validation_plus_fresh_setup(self, tmp_path: Path) -> None:
        drives = list_available_drives()
        assert len(drives) >= 1
        assert all(d["free_bytes"] >= 0 and d["total_bytes"] >= d["free_bytes"] for d in drives)

        rec = compute_recommended_allocation(tmp_path, used_bytes=1024)
        assert rec["recommended_bytes"] >= 1024
        assert rec["total_bytes"] >= rec["free_bytes"]

        valid = validate_storage_folder(tmp_path / "clean_vault")
        assert valid["valid"] is True
        assert valid["recommended_allocation_bytes"] >= 64 * 1024 * 1024

        with pytest.raises(SetupError) as empty_exc:
            validate_storage_folder("   ")
        assert empty_exc.value.code == "invalid_storage_path"

        data_dir = tmp_path / "node_a"
        wizard = SetupWizardService(data_dir=data_dir, update_pointer=False)
        assert wizard.is_configured() is False

        draft = wizard.save_draft({"step": "storage", "server_name": "Home Node"})
        assert draft["step"] == "storage"
        assert wizard.get_state()["server_name"] == "Home Node"

        res = wizard.apply_setup(_setup_params(tmp_path, data_dir))
        assert res["completed"] is True
        assert res["owner_count"] == 1
        assert (data_dir / "config.json").is_file()
        assert (data_dir / "piphotos.db").is_file()
        assert (data_dir / "certs" / "cert.pem").is_file()
        assert (data_dir / "server_id").is_file()
        assert (data_dir / "local-admin.token").is_file()
        assert (tmp_path / "vault_storage" / ".piphotos-storage").is_file()

    def test_set02_existing_installation_requires_confirmation_and_preserves_identity(self, tmp_path: Path) -> None:
        data_dir = tmp_path / "existing_node"
        wizard = SetupWizardService(data_dir=data_dir, update_pointer=False)
        first = wizard.apply_setup(_setup_params(tmp_path, data_dir, port=19451))
        orig_fp = first["tls_fingerprint"]
        orig_sid = first["server_id"]
        orig_cert = (data_dir / "certs" / "cert.pem").read_bytes()
        orig_admin = (data_dir / "local-admin.token").read_text(encoding="utf-8")

        detected = detect_existing_installations(candidate_dirs=[data_dir, tmp_path / "missing"])
        assert len(detected) == 1
        assert detected[0]["server_name"] == "Family Vault"
        assert detected[0]["usable"] is True

        # Re-running in fresh mode without confirmation must NOT overwrite certs/db
        with pytest.raises(SetupError) as exc_info:
            wizard.apply_setup(_setup_params(tmp_path, data_dir, port=19452), confirm_use_existing=False)
        assert exc_info.value.code == "existing_installation_detected"

        # Confirmed import/use existing preserves certs, server_id, admin token, and single owner
        imported = wizard.apply_setup(
            {
                **_setup_params(tmp_path, data_dir, port=19452),
                "mode": "use_existing",
                "server_name": "Family Vault Updated",
            },
            confirm_use_existing=True,
        )
        assert imported["imported_existing"] is True
        assert imported["tls_fingerprint"] == orig_fp
        assert imported["server_id"] == orig_sid
        assert imported["owner_count"] == 1
        assert (data_dir / "certs" / "cert.pem").read_bytes() == orig_cert
        assert (data_dir / "local-admin.token").read_text(encoding="utf-8") == orig_admin

    def test_set03_windows_ipconfig_adapter_classification(self) -> None:
        sample = """
Windows IP Configuration

Ethernet adapter vEthernet (Default Switch):

   Connection-specific DNS Suffix  . :
   IPv4 Address. . . . . . . . . . . : 172.24.16.1
   Subnet Mask . . . . . . . . . . . : 255.255.240.0
   Default Gateway . . . . . . . . . :

Wireless LAN adapter Wi-Fi:

   Connection-specific DNS Suffix  . : home
   IPv4 Address. . . . . . . . . . . : 192.168.1.44(Preferred)
   Subnet Mask . . . . . . . . . . . : 255.255.255.0
   Default Gateway . . . . . . . . . : 192.168.1.1

Ethernet adapter Tailscale:

   IPv4 Address. . . . . . . . . . . : 100.88.12.3
"""
        parsed = _parse_windows_ipconfig(sample)
        by_ip = {item["ip"]: item for item in parsed}
        assert by_ip["172.24.16.1"]["is_virtual"] is True
        assert by_ip["100.88.12.3"]["is_virtual"] is True
        assert by_ip["192.168.1.44"]["is_virtual"] is False
        assert by_ip["192.168.1.44"]["kind"] == "wifi"
        assert by_ip["192.168.1.44"]["has_gateway"] is True


class TestDesktopLoopbackSecurity:
    def test_sec01_sec04_auth_csrf_dns_rebinding_origin_and_logout(self, tmp_path: Path) -> None:
        rt = _make_runtime(tmp_path)
        wizard = SetupWizardService(data_dir=rt.paths.data_dir, update_pointer=False)
        wizard.apply_setup(_setup_params(tmp_path, rt.paths.data_dir, port=19453))
        rt.refresh_paths()

        store = _FakeAutostartStore()
        autostart = AutostartManager(store=store)
        app = create_desktop_app(
            rt,
            existing_candidate_dirs=[rt.paths.data_dir],
            update_pointer=False,
            autostart_manager=autostart,
            allow_testclient=True,
            bootstrap_ttl_seconds=2.0,
        )
        client = TestClient(app)

        # Unauthenticated requests must be rejected
        assert client.get("/desktop/api/runtime/status").status_code == 401
        assert client.get("/desktop/api/pairing/status").status_code == 401
        assert client.get("/desktop/api/admin/devices").status_code == 401

        # DNS rebinding Host rejection
        bad_host = client.get("/desktop/api/auth/me", headers={"Host": "evil.com"})
        assert bad_host.status_code == 403
        assert client.get("/desktop/api/auth/me", headers={"Host": "127.0.0.1.nip.io"}).status_code == 403

        # External Origin / Sec-Fetch-Site rejection
        assert client.post(
            "/desktop/api/auth/session",
            json={"bootstrap_token": "anything"},
            headers={"Origin": "https://evil.example"},
        ).status_code == 403
        assert client.get(
            "/desktop/api/auth/me",
            headers={"Origin": "null"},
        ).status_code == 403
        assert client.get(
            "/desktop/api/auth/me",
            headers={"Sec-Fetch-Site": "cross-site"},
        ).status_code == 403

        # Bootstrap token is single-use and short-lived
        bootstrap = app.state.bootstrap_store.issue()
        login_res = client.post("/desktop/api/auth/session", json={"bootstrap_token": bootstrap})
        assert login_res.status_code == 200
        assert "no-store" in login_res.headers.get("cache-control", "")
        assert "nosniff" == login_res.headers.get("x-content-type-options")
        csrf = login_res.json()["csrf_token"]

        # Replaying consumed bootstrap token fails
        replay_res = client.post("/desktop/api/auth/session", json={"bootstrap_token": bootstrap})
        assert replay_res.status_code == 401

        # Expired bootstrap token fails
        short_tok = app.state.bootstrap_store.issue(ttl_seconds=0.05)
        time.sleep(0.08)
        assert client.post("/desktop/api/auth/session", json={"bootstrap_token": short_tok}).status_code == 401

        # Missing or mismatched CSRF fails on mutating requests
        assert client.post("/desktop/api/settings/power-mode", json={"mode": "always"}).status_code == 403
        assert client.post(
            "/desktop/api/settings/power-mode",
            json={"mode": "always"},
            headers={"x-piphotos-csrf": "wrong"},
        ).status_code == 403

        # Valid CSRF succeeds
        ok_res = client.post(
            "/desktop/api/settings/power-mode",
            json={"mode": "always"},
            headers={"x-piphotos-csrf": csrf},
        )
        assert ok_res.status_code == 200
        assert ok_res.json()["power_mode"]["mode"] == "always"

        # Logout invalidates session cookie
        assert client.post("/desktop/api/auth/logout", headers={"x-piphotos-csrf": csrf}).status_code == 200
        assert client.get("/desktop/api/auth/me").status_code == 401

    def test_sec05_real_loopback_socket_port_isolation_and_sec07_member_role(self, tmp_path: Path) -> None:
        rt = _make_runtime(tmp_path)
        wizard = SetupWizardService(data_dir=rt.paths.data_dir, update_pointer=False)
        wizard.apply_setup(_setup_params(tmp_path, rt.paths.data_dir, port=19454))
        rt.refresh_paths()

        srv = DesktopServer(rt, existing_candidate_dirs=[rt.paths.data_dir], update_pointer=False)
        try:
            base_url = srv.start(timeout=8.0)
            assert base_url.startswith("http://127.0.0.1:")

            with httpx.Client(base_url=base_url, timeout=5.0) as client:
                # Wrong Host port rejected by real loopback server
                req = urllib.request.Request(base_url + "/desktop/api/auth/me", headers={"Host": "evil.local:9999"})
                with pytest.raises(urllib.error.HTTPError) as http_err:
                    urllib.request.urlopen(req, timeout=2.0)
                assert http_err.value.code == 403

                # Add a member user and verify member session cannot access owner routes
                from database import Database
                db = Database(rt.paths.db_path)
                try:
                    member = db.create_user("Sam", role="member", quota_bytes=1024 * 1024 * 1024)
                finally:
                    db.close_all()

                member_hdrs = _auth_session(client, srv, user_id=member.id, role="member", user_name="Sam")
                me = client.get("/desktop/api/auth/me")
                assert me.status_code == 200
                assert me.json()["role"] == "member"

                # Owner endpoints forbidden for member session
                assert client.get("/desktop/api/runtime/status").status_code == 403
                assert client.get("/desktop/api/pairing/status").status_code == 403
                assert client.get("/desktop/api/admin/devices").status_code == 403
                assert client.post("/desktop/api/setup/apply", json={}, headers=member_hdrs).status_code == 403

                # Cannot escalate back to owner without local_admin_token
                db2 = Database(rt.paths.db_path)
                try:
                    owner_id = [u.id for u in db2.list_users() if u.role == "owner"][0]
                finally:
                    db2.close_all()
                esc = client.post(
                    "/desktop/api/auth/switch-user",
                    json={"user_id": owner_id, "local_admin_token": "bad"},
                    headers=member_hdrs,
                )
                assert esc.status_code == 403

                # Valid local_admin_token restores owner session and allows redacted diagnostics export
                real_tok = rt.paths.local_admin_token_path.read_text(encoding="utf-8").strip()
                esc_ok = client.post(
                    "/desktop/api/auth/switch-user",
                    json={"user_id": owner_id, "local_admin_token": real_tok},
                    headers=member_hdrs,
                )
                assert esc_ok.status_code == 200
                owner_hdrs = {"x-piphotos-csrf": esc_ok.json()["csrf_token"]}
                diag = client.post("/desktop/api/diagnostics/export", json={}, headers=owner_hdrs)
                assert diag.status_code == 200
                assert real_tok not in Path(diag.json()["path"]).read_text(encoding="utf-8")
        finally:
            srv.stop()
            rt.stop()


class TestPairingQrAndDeviceManagement:
    def test_pair01_03_04_05_06_live_pairing_qr_leading_zeros_and_device_ops(self, tmp_path: Path) -> None:
        rt = _make_runtime(tmp_path)
        wizard = SetupWizardService(data_dir=rt.paths.data_dir, update_pointer=False)
        storage_dir = tmp_path / "vault_pair"
        setup_res = wizard.apply_setup(_setup_params(tmp_path, rt.paths.data_dir, storage_dir, port=19455))
        rt.refresh_paths()

        srv = DesktopServer(rt, existing_candidate_dirs=[rt.paths.data_dir], update_pointer=False)
        try:
            base_url = srv.start(timeout=8.0)
            st = rt.start(enable_mdns=False, timeout=10.0)
            assert st.state == RuntimeState.ONLINE.value

            # Verify LAN listener has zero desktop endpoints exposed
            lan_probe = httpx.get(f"https://127.0.0.1:{st.port}/desktop/api/runtime/status", verify=False, timeout=3.0)
            assert lan_probe.status_code == 404

            with httpx.Client(base_url=base_url, timeout=5.0) as desktop:
                hdrs = _auth_session(desktop, srv)

                # PAIR-01: Reading status NEVER auto-opens pairing
                s0 = desktop.get("/desktop/api/pairing/status")
                assert s0.status_code == 200
                assert s0.json()["active"] is False
                assert s0.json()["code"] is None
                assert desktop.get("/desktop/api/pairing/qr.svg").status_code == 409

                # Open pairing explicitly
                opened = desktop.post("/desktop/api/pairing/open", json={}, headers=hdrs)
                assert opened.status_code == 200
                pdata = opened.json()
                assert pdata["active"] is True
                assert isinstance(pdata["code"], str) and len(pdata["code"]) == 6
                qr_obj = json.loads(pdata["qr_payload"])
                assert set(qr_obj.keys()) == {"host", "port", "tls_fp", "code"}
                assert qr_obj["port"] == 19455
                assert qr_obj["tls_fp"] == setup_res["tls_fingerprint"]

                # Test leading-zero preservation verbatim
                ctx = rt.runtime_context
                assert ctx is not None
                with ctx.pairing._lock:
                    ctx.pairing._code = "004219"
                lz_status = desktop.get("/desktop/api/pairing/status").json()
                assert lz_status["code"] == "004219"
                assert json.loads(lz_status["qr_payload"])["code"] == "004219"

                # PAIR-03: SVG renders high-contrast crisp black on white
                svg_res = desktop.get("/desktop/api/pairing/qr.svg")
                assert svg_res.status_code == 200
                assert svg_res.headers["content-type"].startswith("image/svg+xml")
                assert 'fill="#ffffff"' in svg_res.text
                assert 'fill="#000000"' in svg_res.text

                # PAIR-04: Select interface updates QR IP cleanly without closing active code
                iface_res = desktop.post("/desktop/api/pairing/interface", json={"ip": "192.168.55.10"}, headers=hdrs)
                assert iface_res.status_code == 200
                assert iface_res.json()["selected_ip"] == "192.168.55.10"
                assert iface_res.json()["code"] == "004219"

                # Real phone pairs against LAN server using displayed leading-zero code
                pair_resp = httpx.post(
                    f"https://127.0.0.1:{st.port}/api/v1/pair",
                    json={"code": "004219", "device_name": "Pixel 9 Pro", "device_model": "Pixel 9 Pro"},
                    verify=False,
                    timeout=5.0,
                )
                assert pair_resp.status_code == 200, pair_resp.text
                phone_token = pair_resp.json()["token"]
                device_id = pair_resp.json()["device_id"]

                # Upload a real photo before rename & revoke to verify preservation
                photo_bytes = b"\xff\xd8\xff\xe0MOCKJPEGDATA123456"
                import hashlib
                sha = hashlib.sha256(photo_bytes).hexdigest()
                up = httpx.put(
                    f"https://127.0.0.1:{st.port}/api/v1/upload/{sha}",
                    params={"device": device_id, "folder": "Camera", "name": "IMG_001.jpg"},
                    headers={
                        "Authorization": f"Bearer {phone_token}",
                        "Content-Length": str(len(photo_bytes)),
                    },
                    content=photo_bytes,
                    verify=False,
                    timeout=5.0,
                )
                assert up.status_code == 201, up.text

                # PAIR-05: Rename device preserves slug & stored files
                devs_before = desktop.get("/desktop/api/admin/devices").json()["devices"]
                assert len(devs_before) == 1
                orig_slug = devs_before[0]["slug"]
                assert devs_before[0]["file_count"] == 1

                ren = desktop.patch(
                    f"/desktop/api/admin/devices/{device_id}",
                    json={"name": "Work Phone", "role": "manage"},
                    headers=hdrs,
                )
                assert ren.status_code == 200
                assert ren.json()["device"]["name"] == "Work Phone"
                assert ren.json()["device"]["slug"] == orig_slug
                assert ren.json()["device"]["role"] == "manage"

                # Cancel works cleanly
                assert desktop.post("/desktop/api/pairing/open", json={}, headers=hdrs).json()["active"] is True
                assert desktop.post("/desktop/api/pairing/cancel", headers=hdrs).json()["active"] is False

                # PAIR-06: Revoking device blocks future API calls but keeps backed-up files intact
                rev = desktop.delete(f"/desktop/api/admin/devices/{device_id}", headers=hdrs)
                assert rev.status_code == 200
                assert rev.json()["files_preserved"] is True

                blocked_phone = httpx.get(
                    f"https://127.0.0.1:{st.port}/api/v1/status",
                    headers={"Authorization": f"Bearer {phone_token}"},
                    verify=False,
                    timeout=5.0,
                )
                assert blocked_phone.status_code == 401
                assert len(list(storage_dir.rglob("IMG_001.jpg"))) == 1

                # Verify audit/activity feed includes device rename/revoke cleanly
                act = desktop.get("/desktop/api/activity")
                assert act.status_code == 200
                msgs = [ev["message"] for ev in act.json()["events"]]
                assert any("Revoked device" in m for m in msgs)
        finally:
            srv.stop()
            rt.stop()
