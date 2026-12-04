"""Phase 3 storage truth: atomic multi-user reservation ledger, volume health, and verified migration."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import threading
import time
from typing import Any, Callable, Optional

from database import Database
from storage import StorageManager

from .backup import create_database_backup
from .setup_wizard import SetupError, list_available_drives, validate_storage_folder


class MigrationError(Exception):
    """Error raised during storage migration preflight, copy, verification, or cutover."""

    def __init__(self, code: str, message: str, *, rolled_back: bool = False, details: Optional[dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.rolled_back = rolled_back
        self.details = details or {}


@dataclass
class ReservationEntry:
    user_id: str
    sha256: str
    reserved_total_bytes: int
    pending_disk_bytes: int
    existing_part_bytes: int
    created_at: float


class UploadReservationLedger:
    """Thread-safe cross-user ledger preventing concurrent quota, node allocation, and disk-reserve races."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str], ReservationEntry] = {}

    def try_reserve_initial(
        self,
        user_id: str,
        sha256: str,
        *,
        db: Database,
        user_quota: int,
        node_alloc: int,
        disk_free: int,
        disk_reserve: int,
        content_length: int,
        existing_part_bytes: int,
    ) -> tuple[bool, str, str]:
        """Atomically verify and reserve capacity for an incoming or resumed upload."""
        key = (user_id, sha256)
        with self._lock:
            committed_user = int(db.user_storage_used(user_id))
            committed_node = int(db.total_storage_used())

            other_user_reserved = sum(
                e.reserved_total_bytes for k, e in self._entries.items() if k[0] == user_id and k != key
            )
            other_node_reserved = sum(
                e.reserved_total_bytes for k, e in self._entries.items() if k != key
            )
            other_disk_pending = sum(
                e.pending_disk_bytes for k, e in self._entries.items() if k != key
            )

            target_total = existing_part_bytes + content_length if content_length > 0 else existing_part_bytes
            pending_disk = content_length if content_length > 0 else 0

            if user_quota > 0 and content_length > 0:
                if committed_user + other_user_reserved + target_total > user_quota:
                    return (
                        False,
                        "quota_exceeded",
                        f"Upload would exceed your storage quota ({user_quota // (1024**3)} GB)",
                    )

            if node_alloc > 0 and content_length > 0:
                if committed_node + other_node_reserved + target_total > node_alloc:
                    return (
                        False,
                        "allocation_full",
                        f"Upload would exceed node storage allocation ({node_alloc // (1024**3)} GB)",
                    )

            if content_length > 0 and (disk_free - other_disk_pending - pending_disk) < disk_reserve:
                return (
                    False,
                    "disk_full",
                    "Upload would breach the disk reserve",
                )

            self._entries[key] = ReservationEntry(
                user_id=user_id,
                sha256=sha256,
                reserved_total_bytes=target_total,
                pending_disk_bytes=pending_disk,
                existing_part_bytes=existing_part_bytes,
                created_at=time.monotonic(),
            )
            return (True, "ok", "")

    def advance_chunk(
        self,
        user_id: str,
        sha256: str,
        chunk_len: int,
        *,
        db: Database,
        current_part_bytes: int,
        user_quota: int,
        node_alloc: int,
        disk_free: int,
        disk_reserve: int,
    ) -> tuple[bool, str, str]:
        """Atomically extend reservation by `chunk_len` for streams without known Content-Length."""
        key = (user_id, sha256)
        with self._lock:
            committed_user = int(db.user_storage_used(user_id))
            committed_node = int(db.total_storage_used())

            other_user_reserved = sum(
                e.reserved_total_bytes for k, e in self._entries.items() if k[0] == user_id and k != key
            )
            other_node_reserved = sum(
                e.reserved_total_bytes for k, e in self._entries.items() if k != key
            )
            other_disk_pending = sum(
                e.pending_disk_bytes for k, e in self._entries.items() if k != key
            )

            next_total = current_part_bytes + chunk_len
            if user_quota > 0 and (committed_user + other_user_reserved + next_total) > user_quota:
                return (
                    False,
                    "quota_exceeded",
                    f"Upload exceeded user storage quota ({user_quota // (1024**3)} GB)",
                )
            if node_alloc > 0 and (committed_node + other_node_reserved + next_total) > node_alloc:
                return (
                    False,
                    "allocation_full",
                    f"Upload exceeded node storage allocation ({node_alloc // (1024**3)} GB)",
                )
            existing_entry = self._entries.get(key)
            current_pending = existing_entry.pending_disk_bytes if existing_entry else 0
            # Note: disk_free passed by caller already omits bytes previously written to disk during this stream,
            # so only add chunk_len beyond other active uploads' unconsumed disk pending bytes.
            if (disk_free - other_disk_pending - chunk_len) < disk_reserve:
                return (
                    False,
                    "disk_full",
                    "Upload breached disk reserve",
                )

            if existing_entry is None:
                self._entries[key] = ReservationEntry(
                    user_id=user_id,
                    sha256=sha256,
                    reserved_total_bytes=next_total,
                    pending_disk_bytes=max(0, current_pending),
                    existing_part_bytes=current_part_bytes,
                    created_at=time.monotonic(),
                )
            else:
                if next_total > existing_entry.reserved_total_bytes:
                    existing_entry.reserved_total_bytes = next_total
                existing_entry.pending_disk_bytes = max(0, existing_entry.pending_disk_bytes - chunk_len)
            return (True, "ok", "")

    def release(self, user_id: str, sha256: str) -> None:
        key = (user_id, sha256)
        with self._lock:
            self._entries.pop(key, None)

    def user_reserved(self, user_id: str) -> int:
        with self._lock:
            return sum(e.reserved_total_bytes for k, e in self._entries.items() if k[0] == user_id)

    def total_reserved(self) -> int:
        with self._lock:
            return sum(e.reserved_total_bytes for e in self._entries.values())

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            by_user: dict[str, int] = {}
            for entry in self._entries.values():
                by_user[entry.user_id] = by_user.get(entry.user_id, 0) + entry.reserved_total_bytes
            return {
                "active_count": len(self._entries),
                "reserved_total_bytes": sum(e.reserved_total_bytes for e in self._entries.values()),
                "reserved_pending_disk_bytes": sum(e.pending_disk_bytes for e in self._entries.values()),
                "by_user": by_user,
            }


def compute_storage_truth_summary(
    db: Database,
    storage: StorageManager,
    config: dict[str, Any],
    *,
    ledger: Optional[UploadReservationLedger] = None,
    disk_reserve_fraction: float = 0.10,
    check_writable: bool = False,
) -> dict[str, Any]:
    """Compute complete truthful byte accounting across disk, allocation, reservations, partials, and users."""
    expected_sid = str(config.get("expected_storage_id") or "") or None
    mount_health = storage.inspect_mount_health(expected_storage_id=expected_sid, check_writable=check_writable)

    disk_total = 0
    disk_used = 0
    disk_free = 0
    if mount_health["exists"]:
        try:
            u = shutil.disk_usage(storage.root)
            disk_total = int(u.total)
            disk_used = int(u.used)
            disk_free = int(u.free)
        except OSError:
            pass

    reserved_headroom = int(disk_total * disk_reserve_fraction)
    committed_used = int(db.total_storage_used())
    configured_alloc = int(config.get("node_allocation_bytes") or 0)
    reserved_in_flight = int(ledger.total_reserved()) if ledger is not None else 0

    alloc_remaining = max(0, configured_alloc - committed_used - reserved_in_flight) if configured_alloc > 0 else 0
    disk_remaining = max(0, disk_free - reserved_headroom)
    if mount_health["mounted"]:
        effective_available = min(alloc_remaining, disk_remaining) if configured_alloc > 0 else disk_remaining
    else:
        effective_available = 0

    allocated_user_quotas = int(db.get_allocated_quota_total())
    unallocated_pool = max(0, configured_alloc - allocated_user_quotas) if configured_alloc > 0 else 0

    users_raw = db.list_users()
    users_usage: list[dict[str, Any]] = []
    for u in users_raw:
        u_used = int(db.user_storage_used(u.id))
        u_res = int(ledger.user_reserved(u.id)) if ledger is not None else 0
        users_usage.append({
            "id": u.id,
            "name": u.display_name or u.name,
            "slug": u.slug,
            "role": u.role,
            "status": u.status,
            "quota_bytes": int(u.quota_bytes),
            "used_bytes": u_used,
            "reserved_bytes": u_res,
            "file_count": int(db.user_file_count(u.id)),
            "device_count": int(db.get_user_device_count(u.id)),
        })

    warnings: list[str] = []
    if not mount_health["exists"]:
        warnings.append("Storage folder is missing or its drive is unplugged.")
    elif mount_health["volume_mismatch"]:
        warnings.append("Drive letter points to a different volume than expected (.piphotos-storage mismatch).")
    elif not mount_health["marker_valid"]:
        warnings.append("Storage mount marker (.piphotos-storage) is missing or invalid; uploads are blocked safely.")
    elif mount_health["writable"] is False:
        warnings.append("Storage volume is read-only; uploads are blocked cleanly without writing to C:.")

    over_allocated = False
    if configured_alloc > 0 and configured_alloc > (disk_free - reserved_headroom + committed_used):
        over_allocated = True
        warnings.append("Configured vault allocation exceeds current drive free space.")
    if configured_alloc > 0 and allocated_user_quotas > configured_alloc:
        over_allocated = True
        warnings.append("Combined fixed user quotas exceed vault allocation.")

    return {
        "storage_path": str(storage.root),
        "mount_health": mount_health,
        "disk_total_bytes": disk_total,
        "disk_used_bytes": disk_used,
        "disk_free_bytes": disk_free,
        "reserved_headroom_bytes": reserved_headroom,
        "configured_allocation_bytes": configured_alloc,
        "committed_used_bytes": committed_used,
        "reserved_in_flight_bytes": reserved_in_flight,
        "partial_uploads_bytes": int(mount_health["part_bytes"]),
        "partial_uploads_count": int(mount_health["part_count"]),
        "effective_available_bytes": effective_available,
        "allocated_user_quotas_bytes": allocated_user_quotas,
        "unallocated_pool_bytes": unallocated_pool,
        "over_allocated": over_allocated,
        "warnings": warnings,
        "users": users_usage,
        "drives": list_available_drives(),
    }


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            buf = f.read(65536)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def _copy_and_hash_file(src: Path, dst: Path) -> tuple[int, str]:
    dst.parent.mkdir(parents=True, exist_ok=True)
    h = hashlib.sha256()
    total = 0
    tmp = dst.with_name(f".{dst.name}.migrating.{os.getpid()}")
    with open(src, "rb") as rf, open(tmp, "wb") as wf:
        while True:
            buf = rf.read(65536)
            if not buf:
                break
            h.update(buf)
            wf.write(buf)
            total += len(buf)
        wf.flush()
        os.fsync(wf.fileno())
    shutil.copystat(src, tmp)
    os.replace(tmp, dst)
    return total, h.hexdigest()


@dataclass
class MigrationStatus:
    phase: str = "idle"  # idle | preflight | draining | copying | verifying | switching | completed | rolled_back | failed
    source_dir: str = ""
    target_dir: str = ""
    total_files: int = 0
    copied_files: int = 0
    total_bytes: int = 0
    copied_bytes: int = 0
    error: Optional[str] = None
    rolled_back: bool = False
    source_preserved: bool = True
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class StorageMigrationManager:
    """Journaled, verified storage relocation engine with rollback and source-preservation."""

    def __init__(self, data_dir: Path | str, *, disk_usage_fn: Callable[[Path | str], Any] = shutil.disk_usage) -> None:
        self._data_dir = Path(data_dir)
        self._disk_usage_fn = disk_usage_fn
        self._lock = threading.Lock()
        self._status = MigrationStatus()
        self._load_existing_journal()

    @property
    def journal_path(self) -> Path:
        return self._data_dir / "migration_journal.json"

    def _load_existing_journal(self) -> None:
        if not self.journal_path.is_file():
            return
        try:
            raw = json.loads(self.journal_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._status = MigrationStatus(**{
                    k: raw[k] for k in MigrationStatus.__dataclass_fields__ if k in raw
                })
        except Exception:
            pass

    def _save_journal(self) -> None:
        self._status.updated_at = datetime.now(timezone.utc).isoformat()
        self._data_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.journal_path.with_name(f".migration_journal.tmp.{os.getpid()}")
        tmp.write_text(json.dumps(self._status.to_dict(), indent=2), encoding="utf-8")
        os.replace(tmp, self.journal_path)

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._status.to_dict()

    def preflight(
        self,
        source_storage: Path | str,
        target_storage: Path | str,
        db: Optional[Database] = None,
    ) -> dict[str, Any]:
        src = Path(source_storage).expanduser()
        dst_raw = str(target_storage).strip()
        if not dst_raw:
            raise MigrationError("invalid_target", "Destination storage path cannot be empty.")
        dst = Path(dst_raw).expanduser()

        if not src.is_dir():
            raise MigrationError("source_missing", f"Source storage directory does not exist: {src}")

        src_resolved = src.resolve()
        try:
            dst_resolved = dst.resolve()
        except OSError:
            dst_resolved = dst

        if dst_resolved == src_resolved:
            raise MigrationError("same_directory", "Destination folder cannot be the same as the current storage folder.")
        if dst_resolved.is_relative_to(src_resolved) or src_resolved.is_relative_to(dst_resolved):
            raise MigrationError("nested_directory", "Destination folder cannot be nested inside or above the current storage folder.")

        try:
            folder_info = validate_storage_folder(dst)
        except SetupError as exc:
            raise MigrationError(exc.code, exc.message, details=exc.details) from exc

        # Enumerate regular files under <source>/users cleanly (excludes transient parts/_removed)
        files_to_copy: list[tuple[Path, Path, int]] = []
        users_root = src / "users"
        total_bytes = 0
        if users_root.is_dir():
            for p in users_root.rglob("*"):
                if p.is_file():
                    rel = p.relative_to(src)
                    sz = int(p.stat().st_size)
                    files_to_copy.append((p, rel, sz))
                    total_bytes += sz

        # Target free space via injected or real shutil.disk_usage
        probe = dst
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        usage = self._disk_usage_fn(probe)
        target_free = int(usage.free)
        headroom = max(4096, int(total_bytes * 0.02))
        required = total_bytes + headroom
        if target_free < required:
            raise MigrationError(
                "insufficient_target_space",
                f"Target volume has {target_free} bytes free, which is insufficient for {total_bytes} bytes plus safety headroom.",
                details={"target_free_bytes": target_free, "required_bytes": required},
            )

        db_file_count = 0
        if db is not None:
            for u in db.list_users():
                db_file_count += db.user_file_count(u.id)

        return {
            "ready": True,
            "source_dir": str(src_resolved),
            "target_dir": str(dst_resolved),
            "file_count": len(files_to_copy),
            "total_bytes": total_bytes,
            "target_free_bytes": target_free,
            "db_distinct_files": db_file_count,
            "filesystem": folder_info["filesystem"],
            "warnings": folder_info["warnings"],
        }

    def migrate(
        self,
        runtime: Any,  # EmbeddedServerRuntime
        target_storage: Path | str,
        *,
        verify_hook: Optional[Callable[[Path, Path], None]] = None,
        restart_runtime: Optional[bool] = None,
    ) -> dict[str, Any]:
        """Execute verified storage relocation with atomic cutover and automatic rollback on failure."""
        if not self._lock.acquire(blocking=False):
            raise MigrationError("migration_in_progress", "A storage migration is already in progress.")

        copied_targets: list[Path] = []
        target_marker_created = False
        was_running = runtime.status().state in ("online", "degraded")
        should_restart = was_running if restart_runtime is None else restart_runtime
        source_dir = runtime.paths.storage_dir
        target_dir = Path(str(target_storage)).expanduser()
        cfg_path = runtime.paths.config_path
        orig_cfg_text = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else "{}"

        try:
            self._status = MigrationStatus(
                phase="preflight",
                source_dir=str(source_dir),
                target_dir=str(target_dir),
                rolled_back=False,
                source_preserved=True,
            )
            self._save_journal()

            db_preflight: Optional[Database] = None
            if runtime.paths.db_path.is_file() and not was_running:
                db_preflight = Database(runtime.paths.db_path)
            elif runtime.runtime_context is not None:
                db_preflight = runtime.runtime_context.db
            try:
                pf = self.preflight(source_dir, target_dir, db=db_preflight)
            finally:
                if db_preflight is not None and runtime.runtime_context is None:
                    db_preflight.close_all()

            self._status.phase = "draining"
            self._save_journal()
            if was_running:
                runtime.stop(timeout=10.0)

            # Take consistent pre-migration DB snapshot via existing SQLite backup utility
            if runtime.paths.db_path.is_file():
                snap_dir = runtime.paths.data_dir / "backups"
                create_database_backup(runtime.paths.db_path, snap_dir)

            # Build file inventory and copy with SHA-256 verification
            src_resolved = Path(pf["source_dir"])
            dst_resolved = target_dir.resolve()
            dst_resolved.mkdir(parents=True, exist_ok=True)

            files_to_copy: list[tuple[Path, Path, int]] = []
            users_root = src_resolved / "users"
            if users_root.is_dir():
                for p in sorted(users_root.rglob("*")):
                    if p.is_file():
                        files_to_copy.append((p, p.relative_to(src_resolved), int(p.stat().st_size)))

            self._status.phase = "copying"
            self._status.total_files = len(files_to_copy)
            self._status.total_bytes = sum(item[2] for item in files_to_copy)
            self._status.copied_files = 0
            self._status.copied_bytes = 0
            self._save_journal()

            checksums: list[tuple[Path, int, str]] = []
            for src_file, rel_path, expected_size in files_to_copy:
                dst_file = dst_resolved / rel_path
                copied_len, sha_src = _copy_and_hash_file(src_file, dst_file)
                copied_targets.append(dst_file)
                if copied_len != expected_size:
                    raise MigrationError(
                        "copy_size_mismatch",
                        f"Copied file size mismatch for {rel_path}: {copied_len} != {expected_size}",
                    )
                checksums.append((dst_file, expected_size, sha_src))
                self._status.copied_files += 1
                self._status.copied_bytes += copied_len
                if self._status.copied_files % 25 == 0:
                    self._save_journal()

            self._status.phase = "verifying"
            self._save_journal()
            for dst_file, expected_size, sha_expected in checksums:
                if not dst_file.is_file() or dst_file.stat().st_size != expected_size:
                    raise MigrationError("verify_missing", f"Verified target file missing or wrong size: {dst_file.name}")
                actual_sha = _sha256_file(dst_file)
                if actual_sha != sha_expected:
                    raise MigrationError("verify_checksum_mismatch", f"Checksum verification failed for {dst_file.name}")

            # Verify every DB file record has a valid target file on disk
            if runtime.paths.db_path.is_file():
                db_check = Database(runtime.paths.db_path)
                try:
                    target_storage_mgr = StorageManager(dst_resolved, allow_missing=True)
                    for user in db_check.list_users():
                        for f in db_check.list_files_filtered(user.id, limit=50000):
                            dev = db_check.get_device(f.device_id, include_revoked=True)
                            dev_slug = dev.slug if dev else "unknown"
                            folder_dir = target_storage_mgr.folder_dir(
                                user.slug, dev_slug, f.folder,
                                date_taken=f.date_taken,
                                organise_by_date=user.organise_by_date,
                            )
                            candidate = folder_dir / f.relative_path
                            fallback = target_storage_mgr.device_dir(user.slug, dev_slug) / f.folder / f.relative_path
                            if not candidate.is_file() and not fallback.is_file():
                                raise MigrationError(
                                    "verify_db_file_missing",
                                    f"Database record file '{f.relative_path}' was not found in migrated storage.",
                                )
                finally:
                    db_check.close_all()

            if verify_hook is not None:
                verify_hook(src_resolved, dst_resolved)

            self._status.phase = "switching"
            self._save_journal()
            target_mgr = StorageManager(dst_resolved)
            had_marker = (dst_resolved / target_mgr.MOUNT_MARKER_FILENAME).is_file()
            new_sid = target_mgr.ensure_mount_marker(force_new_id=True)
            target_marker_created = not had_marker

            cfg = json.loads(orig_cfg_text) if orig_cfg_text.strip() else {}
            cfg["storage"] = str(dst_resolved)
            cfg["expected_storage_id"] = new_sid
            tmp_cfg = cfg_path.with_name(f".config.json.tmp.{os.getpid()}")
            tmp_cfg.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
            os.replace(tmp_cfg, cfg_path)

            runtime.refresh_paths()
            if should_restart:
                rt_st = runtime.start(enable_mdns=False, timeout=15.0)
                if rt_st.state != "online" or not rt_st.storage_mounted:
                    raise MigrationError(
                        "cutover_startup_failed",
                        f"Server failed to verify mounted new storage ({rt_st.state}: {rt_st.degraded_reason or rt_st.error_message})",
                    )

            self._status.phase = "completed"
            self._save_journal()
            if runtime.paths.db_path.is_file() and runtime.runtime_context is None:
                db_audit = Database(runtime.paths.db_path)
                try:
                    db_audit.audit("owner", "storage_migrated", str(dst_resolved), f"Migrated {len(checksums)} files to {dst_resolved}")
                finally:
                    db_audit.close_all()
            elif runtime.runtime_context is not None:
                runtime.runtime_context.db.audit("owner", "storage_migrated", str(dst_resolved), f"Migrated {len(checksums)} files to {dst_resolved}")

            return {
                **self._status.to_dict(),
                "verified_files": len(checksums),
                "verified_bytes": self._status.copied_bytes,
                "new_storage_id": new_sid,
            }

        except Exception as exc:
            # Rollback config and clean only artifacts created by this failed migration
            try:
                if orig_cfg_text:
                    tmp_cfg = cfg_path.with_name(f".config.json.rollback.{os.getpid()}")
                    tmp_cfg.write_text(orig_cfg_text, encoding="utf-8")
                    os.replace(tmp_cfg, cfg_path)
            except Exception:
                pass

            for copied_file in copied_targets:
                try:
                    copied_file.unlink(missing_ok=True)
                except OSError:
                    pass
            if target_marker_created:
                try:
                    (target_dir / StorageManager.MOUNT_MARKER_FILENAME).unlink(missing_ok=True)
                except OSError:
                    pass

            runtime.refresh_paths()
            if was_running:
                try:
                    if runtime.status().state in ("online", "degraded"):
                        runtime.stop(timeout=5.0)
                    runtime.start(enable_mdns=False, timeout=15.0)
                except Exception:
                    pass

            msg = exc.message if isinstance(exc, MigrationError) else str(exc)
            code = exc.code if isinstance(exc, MigrationError) else "migration_failed"
            self._status.phase = "rolled_back"
            self._status.rolled_back = True
            self._status.error = msg
            self._save_journal()
            raise MigrationError(code, msg, rolled_back=True) from exc
        finally:
            self._lock.release()
