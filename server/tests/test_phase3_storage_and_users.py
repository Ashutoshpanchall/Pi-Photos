"""Phase 3 tests: Multi-user quota/reservation atomicity, volume mount/RO guards, verified migration + rollback, and user/role governance."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import errno
import hashlib
import json
import os
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from piphotos_server.desktop_server import DesktopServer
from piphotos_server.runtime import EmbeddedServerRuntime, RuntimeState
from piphotos_server.setup_wizard import SetupWizardService
from piphotos_server.storage_truth import MigrationError, StorageMigrationManager
from piphotos_server.windows_integration import PowerAssertionManager
from storage import StorageManager


def _setup_env(tmp_path: Path, *, port: int = 19550, alloc_bytes: int = 50 * 1024 * 1024) -> tuple[EmbeddedServerRuntime, DesktopServer, Path]:
    data_dir = tmp_path / "data"
    storage_dir = tmp_path / "storage"
    pm = PowerAssertionManager(mode="follow_windows")
    rt = EmbeddedServerRuntime(data_dir=data_dir, power_manager=pm)
    wizard = SetupWizardService(data_dir=data_dir, update_pointer=False)
    wizard.apply_setup({
        "mode": "fresh",
        "server_name": "Storage Test Vault",
        "owner_name": "Owner",
        "data_dir": str(data_dir),
        "storage_dir": str(storage_dir),
        "port": port,
        "allocation_bytes": alloc_bytes,
        "power_mode": "follow_windows",
        "autostart": False,
    })
    rt.refresh_paths()
    srv = DesktopServer(rt, existing_candidate_dirs=[data_dir], update_pointer=False)
    return rt, srv, storage_dir


def _auth(desktop: httpx.Client, srv: DesktopServer) -> dict[str, str]:
    tok = srv.issue_bootstrap_token()
    res = desktop.post("/desktop/api/auth/session", json={"bootstrap_token": tok})
    assert res.status_code == 200
    return {"x-piphotos-csrf": res.json()["csrf_token"]}


def _pair_device(lan_port: int, code: str, name: str) -> tuple[str, str]:
    res = httpx.post(
        f"https://127.0.0.1:{lan_port}/api/v1/pair",
        json={"code": code, "device_name": name, "device_model": "Pixel"},
        verify=False,
        timeout=5.0,
    )
    assert res.status_code == 200, res.text
    d = res.json()
    return d["token"], d["device_id"]


class TestReservationsAndStorageTruth:
    def test_sto01_02_concurrent_multi_user_reservation_prevents_oversubscription(self, tmp_path: Path) -> None:
        # 10 MB total node allocation; two different users try uploading 6 MB concurrently -> only 1 succeeds!
        alloc_limit = 10 * 1024 * 1024
        rt, srv, _ = _setup_env(tmp_path, port=19551, alloc_bytes=alloc_limit)
        try:
            desk_url = srv.start()
            st = rt.start(enable_mdns=False, timeout=10.0)
            assert st.state == RuntimeState.ONLINE.value

            with httpx.Client(base_url=desk_url, timeout=5.0) as desktop:
                hdrs = _auth(desktop, srv)
                # Pair owner phone
                open_res = desktop.post("/desktop/api/pairing/open", json={}, headers=hdrs).json()
                tok_owner, dev_owner = _pair_device(st.port, open_res["code"], "Owner Phone")

                # Create second user with generous quota (10 MB) -> still bounded by node allocation!
                u2 = desktop.post(
                    "/desktop/api/admin/users",
                    json={"display_name": "Member Two", "role": "member", "quota_bytes": 10 * 1024 * 1024},
                    headers=hdrs,
                ).json()
                tok_m2, dev_m2 = _pair_device(st.port, u2["invite_code"], "Member Phone")

                payload_a = b"A" * (6 * 1024 * 1024)
                sha_a = hashlib.sha256(payload_a).hexdigest()
                payload_b = b"B" * (6 * 1024 * 1024)
                sha_b = hashlib.sha256(payload_b).hexdigest()

                def _upload(token: str, dev_id: str, sha: str, data: bytes, fname: str) -> int:
                    r = httpx.put(
                        f"https://127.0.0.1:{st.port}/api/v1/upload/{sha}",
                        params={"device": dev_id, "folder": "Camera", "name": fname},
                        headers={"Authorization": f"Bearer {token}", "Content-Length": str(len(data))},
                        content=data,
                        verify=False,
                        timeout=15.0,
                    )
                    return r.status_code

                with ThreadPoolExecutor(max_workers=2) as pool:
                    f1 = pool.submit(_upload, tok_owner, dev_owner, sha_a, payload_a, "big_a.jpg")
                    f2 = pool.submit(_upload, tok_m2, dev_m2, sha_b, payload_b, "big_b.jpg")
                    codes = sorted([f1.result(), f2.result()])

                assert codes == [201, 507], f"Expected strict concurrency rejection [201, 507], got {codes}"

                summary = desktop.get("/desktop/api/storage/summary").json()
                assert summary["committed_used_bytes"] == 6 * 1024 * 1024
                assert summary["reserved_in_flight_bytes"] == 0
                assert summary["committed_used_bytes"] <= alloc_limit
        finally:
            srv.stop()
            rt.stop()

    def test_sto03_04_stale_partials_unmounted_swap_and_readonly_volume_protection(self, tmp_path: Path) -> None:
        rt, srv, storage_dir = _setup_env(tmp_path, port=19552, alloc_bytes=20 * 1024 * 1024)
        try:
            desk_url = srv.start()
            st = rt.start(enable_mdns=False, timeout=10.0)
            with httpx.Client(base_url=desk_url, timeout=5.0) as desktop:
                hdrs = _auth(desktop, srv)
                open_res = desktop.post("/desktop/api/pairing/open", json={}, headers=hdrs).json()
                tok, dev_id = _pair_device(st.port, open_res["code"], "Pixel")

                # Create stale orphan .part (> 48h old) and active/recent .part
                parts_dir = storage_dir / "parts" / "owner"
                parts_dir.mkdir(parents=True, exist_ok=True)
                stale_part = parts_dir / ("a" * 64 + ".part")
                stale_part.write_bytes(b"X" * 4096)
                old_t = time.time() - 172800
                os.utime(stale_part, (old_t, old_t))
                fresh_part = parts_dir / ("b" * 64 + ".part")
                fresh_part.write_bytes(b"Y" * 2048)

                summary = desktop.get("/desktop/api/storage/summary").json()
                assert summary["partial_uploads_count"] == 2
                assert summary["partial_uploads_bytes"] == 6144

                clean = desktop.post("/desktop/api/storage/cleanup-partials", json={"max_age_seconds": 86400}, headers=hdrs).json()
                assert clean["removed_count"] == 1
                assert clean["reclaimed_bytes"] == 4096
                assert not stale_part.exists()
                assert fresh_part.exists()

                # Read-only disk failure -> 503 storage_read_only (no fallback write)
                tiny = b"ROTEST"
                sha_ro = hashlib.sha256(tiny).hexdigest()
                real_open = open

                def _fail_part_open(file, mode="r", *args, **kwargs):
                    if str(file).endswith(".part") and "w" in str(mode):
                        raise OSError(errno.EROFS, "Read-only file system")
                    return real_open(file, mode, *args, **kwargs)

                with patch("builtins.open", side_effect=_fail_part_open):
                    ro_resp = httpx.put(
                        f"https://127.0.0.1:{st.port}/api/v1/upload/{sha_ro}",
                        params={"device": dev_id, "folder": "Camera", "name": "ro.jpg"},
                        headers={"Authorization": f"Bearer {tok}", "Content-Length": str(len(tiny))},
                        content=tiny,
                        verify=False,
                        timeout=5.0,
                    )
                assert ro_resp.status_code == 503
                assert ro_resp.json()["detail"]["error"] == "storage_read_only"

                # Simulate swapped drive letter (wrong storage_id inside .piphotos-storage)
                marker = storage_dir / ".piphotos-storage"
                marker.write_text(
                    json.dumps({"magic": "piphotos-storage", "version": 2, "storage_id": "wrong-drive-id"}),
                    encoding="utf-8",
                )
                swap_summary = desktop.get("/desktop/api/storage/summary").json()
                assert swap_summary["mount_health"]["volume_mismatch"] is True
                assert swap_summary["mount_health"]["mounted"] is False

                off_resp = httpx.put(
                    f"https://127.0.0.1:{st.port}/api/v1/upload/{sha_ro}",
                    params={"device": dev_id, "folder": "Camera", "name": "off.jpg"},
                    headers={"Authorization": f"Bearer {tok}", "Content-Length": str(len(tiny))},
                    content=tiny,
                    verify=False,
                    timeout=5.0,
                )
                assert off_resp.status_code == 503
                assert off_resp.json()["detail"]["error"] == "storage_offline"
        finally:
            srv.stop()
            rt.stop()


class TestStorageMigrationAndUsers:
    def test_sto05_06_07_preflight_verified_migration_and_rollback(self, tmp_path: Path) -> None:
        rt, srv, storage_dir = _setup_env(tmp_path, port=19553, alloc_bytes=20 * 1024 * 1024)
        try:
            desk_url = srv.start()
            st = rt.start(enable_mdns=False, timeout=10.0)
            with httpx.Client(base_url=desk_url, timeout=10.0) as desktop:
                hdrs = _auth(desktop, srv)
                open_res = desktop.post("/desktop/api/pairing/open", json={}, headers=hdrs).json()
                tok, dev_id = _pair_device(st.port, open_res["code"], "Pixel")

                photo = b"\xff\xd8\xff\xe0MIGRATION_VERIFIED_BYTES_" + os.urandom(512)
                sha = hashlib.sha256(photo).hexdigest()
                up = httpx.put(
                    f"https://127.0.0.1:{st.port}/api/v1/upload/{sha}",
                    params={"device": dev_id, "folder": "Camera", "name": "mig.jpg"},
                    headers={"Authorization": f"Bearer {tok}", "Content-Length": str(len(photo))},
                    content=photo,
                    verify=False,
                    timeout=5.0,
                )
                assert up.status_code == 201
                file_id = up.json()["file_id"]

                # Nested path rejected in preflight
                nested = desktop.post(
                    "/desktop/api/storage/migrate/preflight",
                    json={"target_dir": str(storage_dir / "nested")},
                    headers=hdrs,
                )
                assert nested.status_code == 400

                # Insufficient free space rejected cleanly
                small_mgr = StorageMigrationManager(
                    rt.paths.data_dir,
                    disk_usage_fn=lambda _: SimpleNamespace(total=1000, used=900, free=100),
                )
                tiny_target = tmp_path / "tiny_dest"
                tiny_target.mkdir()
                with pytest.raises(MigrationError) as space_err:
                    small_mgr.preflight(storage_dir, tiny_target)
                assert space_err.value.code == "insufficient_target_space"

                # STO-07: Injected verify error rolls back config cleanly without deleting source files
                bad_dest = tmp_path / "dest_rollback"
                mig_mgr = srv.app.state.migration_manager

                def _boom(src: Path, dst: Path) -> None:
                    raise MigrationError("verify_checksum_mismatch", "Simulated checksum mismatch")

                with pytest.raises(MigrationError) as rb_err:
                    mig_mgr.migrate(rt, bad_dest, verify_hook=_boom)
                assert rb_err.value.rolled_back is True
                assert rb_err.value.code == "verify_checksum_mismatch"
                assert rt.status().state == RuntimeState.ONLINE.value
                assert rt.paths.storage_dir.resolve() == storage_dir.resolve()
                assert not any(bad_dest.rglob("*.jpg"))
                assert len(list(storage_dir.rglob("mig.jpg"))) == 1

                # STO-06: Successful verified relocation over HTTP API
                new_dest = tmp_path / "dest_ok"
                pf_ok = desktop.post(
                    "/desktop/api/storage/migrate/preflight",
                    json={"target_dir": str(new_dest)},
                    headers=hdrs,
                )
                assert pf_ok.status_code == 200
                assert pf_ok.json()["file_count"] == 1

                mig_res = desktop.post(
                    "/desktop/api/storage/migrate/start",
                    json={"target_dir": str(new_dest), "run_sync": True},
                    headers=hdrs,
                )
                assert mig_res.status_code == 200, mig_res.text
                mdata = mig_res.json()
                assert mdata["completed"] is True
                assert mdata["result"]["verified_files"] == 1
                assert rt.paths.storage_dir.resolve() == new_dest.resolve()
                assert (new_dest / StorageManager.MOUNT_MARKER_FILENAME).is_file()

                # New runtime serves exact photo bytes from relocated vault!
                dl = httpx.get(
                    f"https://127.0.0.1:{st.port}/api/v1/files/{file_id}/content",
                    headers={"Authorization": f"Bearer {tok}"},
                    verify=False,
                    timeout=5.0,
                )
                assert dl.status_code == 200
                assert dl.content == photo
                # Original files are preserved intact until user chooses cleanup
                assert len(list(storage_dir.rglob("mig.jpg"))) == 1
        finally:
            srv.stop()
            rt.stop()

    def test_sto08_user_role_quota_protection_grace_delete_and_restore(self, tmp_path: Path) -> None:
        rt, srv, _ = _setup_env(tmp_path, port=19554, alloc_bytes=50 * 1024 * 1024)
        try:
            desk_url = srv.start()
            st = rt.start(enable_mdns=False, timeout=10.0)
            with httpx.Client(base_url=desk_url, timeout=5.0) as desktop:
                hdrs = _auth(desktop, srv)

                # Create member user and receive invite + SVG QR
                created = desktop.post(
                    "/desktop/api/admin/users",
                    json={"display_name": "Maya", "role": "member", "quota_bytes": 5 * 1024 * 1024},
                    headers=hdrs,
                ).json()
                maya_id = created["user"]["id"]
                assert "piphotos://pair?" in created["qr_payload"]
                assert "<svg" in created["qr_svg"]

                # Redeem invite on LAN phone API and upload 1 KB photo
                maya_tok, maya_dev = _pair_device(st.port, created["invite_code"], "Maya Pixel")
                img = b"MAYA_PHOTO_DATA" * 100
                sha = hashlib.sha256(img).hexdigest()
                up = httpx.put(
                    f"https://127.0.0.1:{st.port}/api/v1/upload/{sha}",
                    params={"device": maya_dev, "folder": "Camera", "name": "maya.jpg"},
                    headers={"Authorization": f"Bearer {maya_tok}", "Content-Length": str(len(img))},
                    content=img,
                    verify=False,
                    timeout=5.0,
                )
                assert up.status_code == 201

                # Last active owner cannot be disabled or demoted
                users = desktop.get("/desktop/api/admin/users").json()["users"]
                owner = next(u for u in users if u["role"] == "owner")
                assert desktop.patch(
                    f"/desktop/api/admin/users/{owner['id']}",
                    json={"status": "disabled"},
                    headers=hdrs,
                ).status_code == 400
                assert desktop.patch(
                    f"/desktop/api/admin/users/{owner['id']}",
                    json={"role": "member"},
                    headers=hdrs,
                ).status_code == 400

                # Quota below committed usage blocked unless force=True
                low_q = desktop.patch(
                    f"/desktop/api/admin/users/{maya_id}",
                    json={"quota_bytes": 100},
                    headers=hdrs,
                )
                assert low_q.status_code == 400
                assert low_q.json()["detail"]["error"] == "quota_below_usage"

                # Schedule deletion revokes token immediately but preserves files; restore re-activates
                rem = desktop.delete(f"/desktop/api/admin/users/{maya_id}", headers=hdrs)
                assert rem.status_code == 200
                assert rem.json()["files_preserved"] is True

                blocked = httpx.get(
                    f"https://127.0.0.1:{st.port}/api/v1/status",
                    headers={"Authorization": f"Bearer {maya_tok}"},
                    verify=False,
                    timeout=5.0,
                )
                assert blocked.status_code == 401

                restored = desktop.post(f"/desktop/api/admin/users/{maya_id}/restore", headers=hdrs)
                assert restored.status_code == 200
                assert restored.json()["status"] == "active"

                # Re-issuing invite works cleanly
                reinv = desktop.post(f"/desktop/api/admin/users/{maya_id}/invite", headers=hdrs)
                assert reinv.status_code == 200
                assert len(reinv.json()["invite_code"]) == 8
        finally:
            srv.stop()
            rt.stop()
