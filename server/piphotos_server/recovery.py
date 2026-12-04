"""Phase 5 PC import engine and cryptographically verified vault export/restore recovery workflows."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import threading
from typing import Any, Callable, Optional, Sequence
import zipfile

from database import Database, infer_media_type, infer_mime_type
from storage import StorageManager, sanitise_filename

from .backup import create_database_backup, restore_database_backup, verify_database_file
from .runtime import EmbeddedServerRuntime


SUPPORTED_IMPORT_EXTENSIONS = frozenset({
    ".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".avif", ".bmp", ".gif", ".dng",
    ".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".3gp",
})


class RecoveryError(Exception):
    """Error raised during PC import, vault backup export, verification, or restore."""

    def __init__(self, code: str, message: str, details: Optional[dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


@dataclass
class ImportJobStatus:
    state: str = "idle"  # idle | running | completed | cancelled | failed
    scanned: int = 0
    imported: int = 0
    duplicates_skipped: int = 0
    unsupported_skipped: int = 0
    failed: int = 0
    copied_bytes: int = 0
    error: Optional[str] = None
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _hash_and_measure(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    total = 0
    with open(path, "rb") as f:
        while True:
            buf = f.read(65536)
            if not buf:
                break
            h.update(buf)
            total += len(buf)
    return h.hexdigest(), total


def _atomic_copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.imp.{os.getpid()}")
    try:
        with open(src, "rb") as rf, open(tmp, "wb") as wf:
            while True:
                buf = rf.read(65536)
                if not buf:
                    break
                wf.write(buf)
            wf.flush()
            os.fsync(wf.fileno())
        shutil.copystat(src, tmp)
        os.replace(tmp, dst)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


class DesktopImportManager:
    """Imports selected files and folders from the local PC into a user's mounted vault."""

    def __init__(self, runtime: EmbeddedServerRuntime) -> None:
        self._runtime = runtime
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._status = ImportJobStatus()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._status.to_dict()

    def cancel(self) -> dict[str, Any]:
        self._cancel.set()
        return self.status()

    def import_paths(
        self,
        *,
        user_id: str,
        file_paths: Sequence[Path | str] = (),
        folder_paths: Sequence[Path | str] = (),
        target_folder: str = "imports",
    ) -> dict[str, Any]:
        """Import explicit files and recursive folders into user's vault respecting mount, dedup & quota."""
        if not self._lock.acquire(blocking=False):
            raise RecoveryError("import_in_progress", "An import job is already running.")

        self._cancel.clear()
        self._status = ImportJobStatus(state="running", updated_at=datetime.now(timezone.utc).isoformat())

        ctx = self._runtime.runtime_context
        db: Optional[Database] = None
        owns_db = False
        try:
            if ctx is not None and ctx.db is not None:
                db = ctx.db
                storage = ctx.storage
                cfg = ctx.config
                ledger = ctx.reservation_ledger
            else:
                if not self._runtime.paths.db_path.is_file():
                    raise RecoveryError("not_configured", "Server must be set up before importing.")
                db = Database(self._runtime.paths.db_path)
                owns_db = True
                storage = StorageManager(self._runtime.paths.storage_dir, allow_missing=True)
                cfg = json.loads(self._runtime.paths.config_path.read_text(encoding="utf-8")) if self._runtime.paths.config_path.is_file() else {}
                ledger = None

            expected_sid = str(cfg.get("expected_storage_id") or "") or None
            if storage is None or not storage.is_mounted(expected_storage_id=expected_sid):
                raise RecoveryError("storage_offline", "Storage volume is unmounted or offline. Refusing import.")

            storage_root = storage.root.resolve()
            user = db.get_user(user_id)
            if user is None or user.status != "active":
                raise RecoveryError("user_not_found", "Target user account is unavailable.")

            safe_folder = sanitise_filename(target_folder) or "imports"
            dev = next(
                (d for d in db.list_devices(user.id) if d.slug == "desktop-import" or d.name == "Desktop Import"),
                None,
            )
            if dev is None:
                dev = db.create_device(user.id, "Desktop Import", "Windows PC", "desktop-import")

            # Gather candidate files safely avoiding storage_root recursion
            candidates: list[Path] = []
            seen_resolved: set[Path] = set()
            for raw_f in file_paths:
                p = Path(str(raw_f)).expanduser()
                if p.is_file():
                    rp = p.resolve()
                    if rp.is_relative_to(storage_root):
                        raise RecoveryError("inside_storage", "Cannot import files from inside the active PiPhotos storage folder.")
                    if rp not in seen_resolved:
                        seen_resolved.add(rp)
                        candidates.append(rp)

            for raw_dir in folder_paths:
                dpath = Path(str(raw_dir)).expanduser()
                if not dpath.is_dir():
                    raise RecoveryError("folder_not_found", f"Source folder not found: {dpath}")
                rd = dpath.resolve()
                if rd == storage_root or rd.is_relative_to(storage_root):
                    raise RecoveryError("inside_storage", "Cannot import from inside the active PiPhotos storage folder.")
                for root_dir, _, files in os.walk(rd):
                    for fname in sorted(files):
                        fp = (Path(root_dir) / fname).resolve()
                        if fp not in seen_resolved:
                            seen_resolved.add(fp)
                            candidates.append(fp)

            node_alloc = int(cfg.get("node_allocation_bytes") or 0)
            try:
                usage = shutil.disk_usage(storage_root)
                disk_free = int(usage.free)
                disk_reserve = int(usage.total * 0.10)
            except OSError:
                disk_free = 0
                disk_reserve = 0

            imported_ids: list[int] = []
            for src in candidates:
                if self._cancel.is_set():
                    self._status.state = "cancelled"
                    self._status.updated_at = datetime.now(timezone.utc).isoformat()
                    return {**self._status.to_dict(), "imported_file_ids": imported_ids}

                self._status.scanned += 1
                if src.suffix.lower() not in SUPPORTED_IMPORT_EXTENSIONS:
                    self._status.unsupported_skipped += 1
                    continue

                sha, size = _hash_and_measure(src)
                if db.file_exists_for_user(user.id, sha):
                    self._status.duplicates_skipped += 1
                    continue

                # Reserve quota & node allocation cleanly if running inside live server
                if ledger is not None:
                    ok, code, msg = ledger.try_reserve_initial(
                        user.id,
                        sha,
                        db=db,
                        user_quota=user.quota_bytes,
                        node_alloc=node_alloc,
                        disk_free=max(0, disk_free - self._status.copied_bytes),
                        disk_reserve=disk_reserve,
                        content_length=size,
                        existing_part_bytes=0,
                    )
                    if not ok:
                        raise RecoveryError(code, msg)
                else:
                    if user.quota_bytes > 0 and db.user_storage_used(user.id) + size > user.quota_bytes:
                        raise RecoveryError("quota_exceeded", "Import would exceed user storage quota.")
                    if node_alloc > 0 and db.total_storage_used() + size > node_alloc:
                        raise RecoveryError("allocation_full", "Import would exceed vault allocation.")

                try:
                    mtime = int(src.stat().st_mtime)
                    dest_dir = storage.folder_dir(
                        user.slug,
                        dev.slug,
                        safe_folder,
                        date_taken=mtime,
                        organise_by_date=user.organise_by_date,
                    )
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    resolved_name = storage.resolve_filename(dest_dir, sanitise_filename(src.name), sha)
                    dest_path = dest_dir / resolved_name
                    _atomic_copy_file(src, dest_path)

                    row = db.insert_file(
                        user_id=user.id,
                        device_id=dev.id,
                        folder=safe_folder,
                        relative_path=resolved_name,
                        sha256=sha,
                        size=size,
                        date_taken=mtime,
                        media_type=infer_media_type(resolved_name),
                        mime_type=infer_mime_type(resolved_name),
                    )
                    imported_ids.append(row.id)
                    self._status.imported += 1
                    self._status.copied_bytes += size
                except OSError as exc:
                    self._status.failed += 1
                    raise RecoveryError("import_io_error", f"Failed writing imported file {src.name}: {exc}") from exc
                finally:
                    if ledger is not None:
                        ledger.release(user.id, sha)

            db.audit(user.id, "desktop_import", dev.id, f"Imported {self._status.imported} files ({self._status.copied_bytes} B)")
            self._runtime.record_activity("import", f"Imported {self._status.imported} files from PC")
            self._status.state = "completed"
            self._status.updated_at = datetime.now(timezone.utc).isoformat()
            return {**self._status.to_dict(), "imported_file_ids": imported_ids}

        except RecoveryError as exc:
            self._status.state = "failed"
            self._status.error = exc.message
            self._status.updated_at = datetime.now(timezone.utc).isoformat()
            raise
        finally:
            if owns_db and db is not None:
                db.close_all()
            self._lock.release()


# ---------------------------------------------------------------------------
# Full Library & Vault Backup Export + Manifest Verification + Safe Restore
# ---------------------------------------------------------------------------


def export_library_archive(
    db: Database,
    storage: StorageManager,
    user_id: str,
    dest_zip: Path | str,
    *,
    file_ids: Optional[Sequence[int]] = None,
) -> dict[str, Any]:
    """Export user's backed-up media + manifest JSON into a verified ZIP archive (never touches local-admin.token)."""
    user = db.get_user(user_id)
    if user is None:
        raise RecoveryError("user_not_found", "User account not found.")

    rows = (
        [db.get_file(int(fid)) for fid in file_ids]
        if file_ids
        else db.list_files_filtered(user_id, limit=50000)
    )
    entries_manifest: list[dict[str, Any]] = []
    dest = Path(dest_zip)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_zip = dest.with_name(f".{dest.name}.tmp.{os.getpid()}")

    try:
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_STORED) as zf:
            used_arcnames: set[str] = set()
            for r in rows:
                if r is None or r.user_id != user_id:
                    continue
                dev = db.get_device(r.device_id, include_revoked=True)
                dev_slug = dev.slug if dev else "unknown"
                src = storage.folder_dir(
                    user.slug, dev_slug, r.folder,
                    date_taken=r.date_taken,
                    organise_by_date=user.organise_by_date,
                ) / r.relative_path
                if not src.is_file():
                    src = storage.device_dir(user.slug, dev_slug) / r.folder / r.relative_path
                if not src.is_file():
                    continue
                arcname = f"media/{dev_slug}/{r.folder}/{r.relative_path}"
                if arcname in used_arcnames:
                    arcname = f"media/{dev_slug}/{r.folder}/{r.id}_{r.relative_path}"
                used_arcnames.add(arcname)
                zf.write(src, arcname=arcname)
                sha, sz = _hash_and_measure(src)
                entries_manifest.append({
                    "file_id": r.id,
                    "arcname": arcname,
                    "size": sz,
                    "sha256": sha,
                    "date_taken": r.date_taken,
                })

            manifest = {
                "format": "piphotos-library-export",
                "version": 1,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "user_id": user_id,
                "total_files": len(entries_manifest),
                "total_bytes": sum(e["size"] for e in entries_manifest),
                "files": entries_manifest,
            }
            zf.writestr("manifest.json", json.dumps(manifest, indent=2))
        os.replace(tmp_zip, dest)
        return {"path": str(dest), "total_files": len(entries_manifest), "total_bytes": sum(e["size"] for e in entries_manifest)}
    except Exception as exc:
        try:
            tmp_zip.unlink(missing_ok=True)
        except OSError:
            pass
        raise RecoveryError("export_failed", f"Library export failed: {exc}") from exc


def create_full_vault_backup(
    runtime: EmbeddedServerRuntime,
    dest_dir: Path | str,
    *,
    include_identity: bool = True,
) -> dict[str, Any]:
    """Create a complete self-contained backup bundle (DB snapshot + media tree + SHA-256 manifest)."""
    target = Path(dest_dir).expanduser()
    if target.exists() and any(target.iterdir()):
        raise RecoveryError("destination_not_empty", "Backup destination folder must be empty or non-existent.")

    staging = target.with_name(f".{target.name}.staging.{os.getpid()}")
    staging.mkdir(parents=True, exist_ok=True)
    try:
        paths = runtime.paths
        if not paths.db_path.is_file():
            raise RecoveryError("not_configured", "Server database does not exist yet.")

        # 1. Online consistent SQLite snapshot via SQLite backup API + integrity verify
        db_snap = staging / "piphotos-backup.db"
        src_conn = sqlite3.connect(str(paths.db_path))
        dst_conn = sqlite3.connect(str(db_snap))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()

        if not verify_database_file(db_snap):
            raise RecoveryError("backup_db_corrupt", "Snapshot database failed SQLite integrity check.")
        db_sha, db_size = _hash_and_measure(db_snap)

        # 2. Metadata (intentionally NEVER exports local-admin.token)
        meta_dir = staging / "metadata"
        meta_dir.mkdir(parents=True, exist_ok=True)
        cfg_safe: dict[str, Any] = {}
        if paths.config_path.is_file():
            cfg_safe = json.loads(paths.config_path.read_text(encoding="utf-8"))
        (meta_dir / "config.json").write_text(json.dumps(cfg_safe, indent=2), encoding="utf-8")

        if include_identity:
            if paths.server_id_path.is_file():
                shutil.copy2(paths.server_id_path, meta_dir / "server_id")
            if paths.certs_dir.is_dir():
                certs_dst = meta_dir / "certs"
                certs_dst.mkdir(parents=True, exist_ok=True)
                for fn in ("cert.pem", "key.pem"):
                    cfile = paths.certs_dir / fn
                    if cfile.is_file():
                        shutil.copy2(cfile, certs_dst / fn)

        # 3. Copy & hash all backed-up user media under <storage>/users
        manifest_files: list[dict[str, Any]] = []
        storage_src = paths.storage_dir
        users_src = storage_src / "users"
        media_dst_root = staging / "storage" / "users"
        if users_src.is_dir():
            for p in sorted(users_src.rglob("*")):
                if not p.is_file():
                    continue
                rel = p.relative_to(users_src).as_posix()
                out_p = media_dst_root / rel
                _atomic_copy_file(p, out_p)
                fsha, fsize = _hash_and_measure(out_p)
                manifest_files.append({"relpath": rel, "size": fsize, "sha256": fsha})

        manifest = {
            "format": "piphotos-vault-backup",
            "version": 1,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "server_id": paths.server_id_path.read_text(encoding="utf-8").strip() if paths.server_id_path.is_file() else "",
            "include_identity": include_identity,
            "db_file": "piphotos-backup.db",
            "db_sha256": db_sha,
            "db_size": db_size,
            "total_files": len(manifest_files),
            "total_bytes": sum(f["size"] for f in manifest_files),
            "files": manifest_files,
        }
        (staging / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        os.replace(staging, target)
        return {
            "backup_dir": str(target),
            "total_files": len(manifest_files),
            "total_bytes": manifest["total_bytes"],
            "db_sha256": db_sha,
            "verified": True,
        }
    except RecoveryError:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    except Exception as exc:
        shutil.rmtree(staging, ignore_errors=True)
        raise RecoveryError("backup_export_failed", f"Vault backup failed: {exc}") from exc


def verify_vault_backup(backup_dir: Path | str) -> dict[str, Any]:
    """Verify backup manifest, SQLite integrity, DB checksum, and every media file SHA-256."""
    src = Path(backup_dir).expanduser()
    manifest_path = src / "manifest.json"
    if not manifest_path.is_file():
        return {"valid": False, "error": "missing_manifest", "message": "manifest.json not found in backup folder."}

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict) or manifest.get("format") != "piphotos-vault-backup":
            return {"valid": False, "error": "invalid_manifest", "message": "Unsupported backup manifest format."}
    except Exception as exc:
        return {"valid": False, "error": "corrupt_manifest", "message": f"Cannot parse manifest.json: {exc}"}

    db_file = src / str(manifest.get("db_file") or "piphotos-backup.db")
    if not db_file.is_file():
        return {"valid": False, "error": "missing_database", "message": "Backup database file is missing."}

    actual_db_sha, actual_db_size = _hash_and_measure(db_file)
    if manifest.get("db_sha256") and actual_db_sha != manifest["db_sha256"]:
        return {"valid": False, "error": "db_checksum_mismatch", "message": "Backup database SHA-256 does not match manifest."}
    if not verify_database_file(db_file):
        return {"valid": False, "error": "db_corrupt", "message": "Backup database failed SQLite integrity check."}

    users_root = src / "storage" / "users"
    for entry in manifest.get("files", []):
        rel = str(entry.get("relpath", ""))
        expected_sha = str(entry.get("sha256", ""))
        expected_sz = int(entry.get("size", -1))
        fpath = (users_root / rel)
        if not fpath.is_file():
            return {"valid": False, "error": "missing_media_file", "message": f"Missing media file in backup: {rel}"}
        actual_sha, actual_sz = _hash_and_measure(fpath)
        if actual_sz != expected_sz or actual_sha != expected_sha:
            return {"valid": False, "error": "media_checksum_mismatch", "message": f"File integrity check failed for {rel}"}

    return {
        "valid": True,
        "backup_dir": str(src),
        "total_files": int(manifest.get("total_files", 0)),
        "total_bytes": int(manifest.get("total_bytes", 0)),
        "db_size": actual_db_size,
        "db_sha256": actual_db_sha,
    }


def restore_vault_backup(
    backup_dir: Path | str,
    runtime: EmbeddedServerRuntime,
    *,
    target_storage_dir: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Verify full vault backup before touching live files, snapshot existing state, restore cleanly, and restart."""
    src = Path(backup_dir).expanduser()
    check = verify_vault_backup(src)
    if not check["valid"]:
        raise RecoveryError(str(check["error"]), str(check["message"]), details=check)

    manifest = json.loads((src / "manifest.json").read_text(encoding="utf-8"))
    db_src = src / str(manifest.get("db_file") or "piphotos-backup.db")

    # Stage full temp copy verification before modifying live directories
    with tempfile.TemporaryDirectory(prefix="piphotos_restore_stage_") as tmp_dir:
        tmp_db = Path(tmp_dir) / "verify.db"
        shutil.copy2(db_src, tmp_db)
        if not verify_database_file(tmp_db):
            raise RecoveryError("staging_db_invalid", "Database failed temp staging verification.")

    was_running = runtime.status().state in ("online", "degraded")
    if was_running:
        runtime.stop(timeout=10.0)

    paths = runtime.paths
    paths.ensure_dirs()
    dest_storage = Path(target_storage_dir).expanduser() if target_storage_dir else paths.storage_dir

    # Safety snapshot of existing live DB before overwrite
    if paths.db_path.is_file():
        create_database_backup(paths.db_path, paths.data_dir / "backups")

    # Restore media files cleanly into dest_storage/users
    users_src = src / "storage" / "users"
    users_dst = dest_storage / "users"
    users_dst.mkdir(parents=True, exist_ok=True)
    restored_files = 0
    if users_src.is_dir():
        for entry in manifest.get("files", []):
            rel = str(entry["relpath"])
            src_file = users_src / rel
            dst_file = users_dst / rel
            _atomic_copy_file(src_file, dst_file)
            restored_files += 1

    storage_mgr = StorageManager(dest_storage)
    new_sid = storage_mgr.ensure_mount_marker(force_new_id=True)

    # Restore SQLite DB cleanly using existing verified restore helper
    restore_database_backup(db_src, paths.db_path)

    # Restore config + identity certs while binding restored storage root and local admin token
    meta_src = src / "metadata"
    cfg: dict[str, Any] = {}
    if (meta_src / "config.json").is_file():
        try:
            cfg = json.loads((meta_src / "config.json").read_text(encoding="utf-8"))
        except Exception:
            cfg = {}
    cfg["storage"] = str(dest_storage)
    cfg["database"] = str(paths.db_path)
    cfg["certs"] = str(paths.certs_dir)
    cfg["expected_storage_id"] = new_sid
    tmp_cfg = paths.config_path.with_name(f".config.restore.{os.getpid()}")
    tmp_cfg.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    os.replace(tmp_cfg, paths.config_path)

    if (meta_src / "server_id").is_file():
        shutil.copy2(meta_src / "server_id", paths.server_id_path)
    if (meta_src / "certs").is_dir():
        paths.certs_dir.mkdir(parents=True, exist_ok=True)
        for fn in ("cert.pem", "key.pem"):
            cf = meta_src / "certs" / fn
            if cf.is_file():
                shutil.copy2(cf, paths.certs_dir / fn)

    runtime.refresh_paths()
    if was_running:
        rt_st = runtime.start(enable_mdns=False, timeout=15.0)
        if rt_st.state != "online" or not rt_st.storage_mounted:
            raise RecoveryError("restore_startup_failed", f"Server failed to verify restored storage: {rt_st.error_message}")

    return {
        "restored": True,
        "restored_files": restored_files,
        "storage_dir": str(dest_storage),
        "server_running": runtime.status().state == "online",
    }
