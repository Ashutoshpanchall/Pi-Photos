"""Phase 5 tests: PC file/folder import, user-isolated library ZIP export, full vault backup manifest verify, corrupt rejection, and round-trip restore."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import zipfile

import httpx

from piphotos_server.desktop_server import DesktopServer
from piphotos_server.recovery import verify_vault_backup
from piphotos_server.runtime import EmbeddedServerRuntime, RuntimeState
from piphotos_server.setup_wizard import SetupWizardService
from piphotos_server.windows_integration import PowerAssertionManager


def _make_vault(tmp_path: Path, name: str, *, port: int, alloc_bytes: int = 100 * 1024 * 1024) -> tuple[EmbeddedServerRuntime, DesktopServer, Path, Path]:
    data_dir = tmp_path / name / "data"
    storage_dir = tmp_path / name / "storage"
    rt = EmbeddedServerRuntime(data_dir=data_dir, power_manager=PowerAssertionManager(mode="follow_windows"))
    wizard = SetupWizardService(data_dir=data_dir, update_pointer=False)
    wizard.apply_setup({
        "mode": "fresh",
        "server_name": f"Vault {name}",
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
    return rt, srv, data_dir, storage_dir


def _auth(desktop: httpx.Client, srv: DesktopServer) -> dict[str, str]:
    tok = srv.issue_bootstrap_token()
    res = desktop.post("/desktop/api/auth/session", json={"bootstrap_token": tok})
    assert res.status_code == 200
    return {"x-piphotos-csrf": res.json()["csrf_token"]}


class TestPcImportWorkflow:
    def test_pc_folder_and_file_import_dedup_limits_and_isolation(self, tmp_path: Path) -> None:
        rt, srv, _, storage_dir = _make_vault(tmp_path, "imp", port=19750, alloc_bytes=10 * 1024 * 1024)
        src_folder = tmp_path / "pc_photos"
        nested_dir = src_folder / "Trip"
        nested_dir.mkdir(parents=True, exist_ok=True)

        img1 = b"\xff\xd8\xff\xe0PHOTO_ONE_" + b"1" * 2048
        img2 = b"\xff\xd8\xff\xe0PHOTO_TWO_" + b"2" * 2048
        (src_folder / "vacation.jpg").write_bytes(img1)
        (src_folder / "notes.txt").write_text("ignore non-media", encoding="utf-8")
        (nested_dir / "dup_of_one.jpg").write_bytes(img1)  # duplicate sha256!
        (nested_dir / "video.mp4").write_bytes(img2)

        try:
            url = srv.start()
            st = rt.start(enable_mdns=False, timeout=10.0)
            assert st.state == RuntimeState.ONLINE.value

            with httpx.Client(base_url=url, timeout=10.0) as desktop:
                hdrs = _auth(desktop, srv)

                # Guard against importing from inside storage_dir
                inside = desktop.post(
                    "/desktop/api/import/start",
                    json={"folder_paths": [str(storage_dir)]},
                    headers=hdrs,
                )
                assert inside.status_code == 400
                assert inside.json()["detail"]["error"] == "inside_storage"

                # Run real recursive folder import
                imp = desktop.post(
                    "/desktop/api/import/start",
                    json={"folder_paths": [str(src_folder)]},
                    headers=hdrs,
                )
                assert imp.status_code == 200, imp.text
                idata = imp.json()
                assert idata["state"] == "completed"
                assert idata["imported"] == 2
                assert idata["duplicates_skipped"] == 1
                assert idata["unsupported_skipped"] == 1

                # Imported media appears cleanly in timeline
                tl = desktop.get("/desktop/api/gallery/timeline").json()
                assert tl["total_count"] == 2
                names = {it["filename"] for it in tl["items"]}
                assert names == {"vacation.jpg", "video.mp4"}

                # Unmounted storage refuses import safely
                marker = storage_dir / ".piphotos-storage"
                marker.unlink()
                off = desktop.post(
                    "/desktop/api/import/start",
                    json={"folder_paths": [str(src_folder)]},
                    headers=hdrs,
                )
                assert off.status_code == 503
        finally:
            srv.stop()
            rt.stop()


class TestVaultExportVerifyAndRestore:
    def test_bak01_02_03_04_zip_export_full_backup_tamper_reject_and_restore_roundtrip(self, tmp_path: Path) -> None:
        rt_src, srv_src, data_src, storage_src = _make_vault(tmp_path, "source", port=19751)
        import_src = tmp_path / "source_pics"
        import_src.mkdir()
        pic_a = b"\xff\xd8\xff\xe0ORIGINAL_ALPHA_IMAGE_" + b"A" * 4096
        pic_b = b"\xff\xd8\xff\xe0ORIGINAL_BETA_IMAGE_" + b"B" * 4096
        (import_src / "alpha.jpg").write_bytes(pic_a)
        (import_src / "beta.jpg").write_bytes(pic_b)

        backup_bundle = tmp_path / "vault_backup_bundle"
        orig_server_id = ""
        orig_fp = ""

        try:
            url = srv_src.start()
            st = rt_src.start(enable_mdns=False, timeout=10.0)
            orig_server_id = st.server_id
            orig_fp = st.tls_fingerprint

            with httpx.Client(base_url=url, timeout=10.0) as desktop:
                hdrs = _auth(desktop, srv_src)
                imp = desktop.post(
                    "/desktop/api/import/start",
                    json={"folder_paths": [str(import_src)]},
                    headers=hdrs,
                ).json()
                fid_a = imp["imported_file_ids"][0]
                assert desktop.post(f"/desktop/api/gallery/favorites/{fid_a}", headers=hdrs).status_code == 200
                alb = desktop.post("/desktop/api/gallery/albums", json={"title": "Keepers"}, headers=hdrs).json()["album"]
                desktop.post(f"/desktop/api/gallery/albums/{alb['id']}/items", json={"file_ids": imp["imported_file_ids"]}, headers=hdrs)

                # BAK-01: User library ZIP export contains media + verified manifest, NEVER local-admin.token
                zip_out = tmp_path / "owner_library.zip"
                zres = desktop.post(
                    "/desktop/api/export/library-zip",
                    json={"dest_zip": str(zip_out)},
                    headers=hdrs,
                )
                assert zres.status_code == 200
                assert zres.json()["total_files"] == 2
                with zipfile.ZipFile(zip_out, "r") as zf:
                    names = zf.namelist()
                    assert "manifest.json" in names
                    assert all("local-admin.token" not in n for n in names)
                    manifest = json.loads(zf.read("manifest.json"))
                    assert len(manifest["files"]) == 2
                    for ent in manifest["files"]:
                        assert hashlib.sha256(zf.read(ent["arcname"])).hexdigest() == ent["sha256"]

                # DB snapshot backup
                dbb = desktop.post("/desktop/api/recovery/db-backup", headers=hdrs)
                assert dbb.status_code == 200 and dbb.json()["valid"] is True

                # Full Vault Export over API
                exp = desktop.post(
                    "/desktop/api/recovery/vault-export",
                    json={"dest_dir": str(backup_bundle)},
                    headers=hdrs,
                )
                assert exp.status_code == 200
                assert exp.json()["total_files"] == 2
                assert not any(backup_bundle.rglob("local-admin.token"))

                # Valid verification check
                v_ok = desktop.post(
                    "/desktop/api/recovery/vault-verify",
                    json={"backup_dir": str(backup_bundle)},
                    headers=hdrs,
                )
                assert v_ok.status_code == 200 and v_ok.json()["valid"] is True
        finally:
            srv_src.stop()
            rt_src.stop()

        # BAK-04: Corrupt backup bundle must be rejected cleanly without altering target DB/storage
        tampered_dir = tmp_path / "vault_backup_tampered"
        shutil.copytree(backup_bundle, tampered_dir)
        media_files = list((tampered_dir / "storage" / "users").rglob("*.jpg"))
        assert len(media_files) == 2
        media_files[0].write_bytes(b"CORRUPTED_BYTES")

        bad_check = verify_vault_backup(tampered_dir)
        assert bad_check["valid"] is False
        assert bad_check["error"] == "media_checksum_mismatch"

        # Verify corrupt SQLite snapshot is also rejected
        tampered_db_dir = tmp_path / "vault_backup_bad_db"
        shutil.copytree(backup_bundle, tampered_db_dir)
        (tampered_db_dir / "piphotos-backup.db").write_bytes(b"NOT_SQLITE")
        assert verify_vault_backup(tampered_db_dir)["valid"] is False

        # Target clean machine/vault refuses tampered restore BEFORE mutating live files
        rt_dst, srv_dst, data_dst, storage_dst = _make_vault(tmp_path, "target", port=19752)
        try:
            dst_url = srv_dst.start()
            rt_dst.start(enable_mdns=False, timeout=10.0)
            pre_restore_sid = rt_dst.paths.server_id_path.read_text(encoding="utf-8").strip()

            with httpx.Client(base_url=dst_url, timeout=10.0) as desktop_dst:
                hdrs_dst = _auth(desktop_dst, srv_dst)
                bad_restore = desktop_dst.post(
                    "/desktop/api/recovery/vault-restore",
                    json={"backup_dir": str(tampered_dir)},
                    headers=hdrs_dst,
                )
                assert bad_restore.status_code == 400
                # Confirm untouched target identity after rejected corrupt restore
                assert rt_dst.paths.server_id_path.read_text(encoding="utf-8").strip() == pre_restore_sid

                # BAK-02 & BAK-03: Full valid restore round-trip restores files, DB, favourites, albums & identity
                ok_restore = desktop_dst.post(
                    "/desktop/api/recovery/vault-restore",
                    json={"backup_dir": str(backup_bundle)},
                    headers=hdrs_dst,
                )
                assert ok_restore.status_code == 200, ok_restore.text
                rdata = ok_restore.json()
                assert rdata["restored"] is True
                assert rdata["restored_files"] == 2
                assert rdata["server_running"] is True

                # Verify restored identity matches original vault!
                assert rt_dst.paths.server_id_path.read_text(encoding="utf-8").strip() == orig_server_id
                assert rt_dst.status().tls_fingerprint == orig_fp

                # Verify restored gallery items, favourites, albums, and exact content bytes
                tl_restored = desktop_dst.get("/desktop/api/gallery/timeline").json()
                assert tl_restored["total_count"] == 2
                fav_restored = desktop_dst.get("/desktop/api/gallery/timeline", params={"filter": "favorites"}).json()
                assert fav_restored["total_count"] == 1
                albs = desktop_dst.get("/desktop/api/gallery/albums").json()["albums"]
                assert len(albs) == 1 and albs[0]["title"] == "Keepers" and albs[0]["item_count"] == 2

                for it in tl_restored["items"]:
                    dl = desktop_dst.get(f"/desktop/api/gallery/media/{it['id']}/content")
                    assert dl.status_code == 200
                    expected = pic_a if it["filename"] == "alpha.jpg" else pic_b
                    assert dl.content == expected
        finally:
            srv_dst.stop()
            rt_dst.stop()
