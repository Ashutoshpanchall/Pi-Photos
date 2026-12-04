"""First-run Windows setup wizard, drive/folder inspector, and safe vault import."""

from __future__ import annotations

import ctypes
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
from typing import Any, Callable, Optional, Sequence
import uuid

from database import Database
from storage import StorageManager
from tls_cert import generate_self_signed_cert, get_cert_fingerprint, select_preferred_lan_ip

from .local_admin import ensure_local_admin_token
from .paths import ServerPaths, read_pointer_file, resolve_paths, write_pointer_file
from .windows_integration import AutostartManager


DEFAULT_MEMBER_QUOTA_BYTES = 50 * 1024 * 1024 * 1024  # 50 GiB
_SYSTEM_FORBIDDEN_DIRS = (
    "windows",
    "program files",
    "program files (x86)",
    "programdata",
    "system32",
)


class SetupError(Exception):
    """Domain validation or persistence error raised by SetupWizardService."""

    def __init__(self, code: str, message: str, details: Optional[dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


@dataclass(frozen=True)
class SetupDraft:
    step: str = "welcome"
    mode: str = "fresh"  # "fresh" | "use_existing"
    server_name: str = "Home Vault"
    owner_name: str = "Owner"
    data_dir: str = ""
    storage_dir: str = ""
    port: int = 8443
    allocation_bytes: int = 0
    preferred_lan_ip: str = ""
    power_mode: str = "smart"
    autostart: bool = True
    completed: bool = False
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _get_filesystem_type(path: Path) -> str:
    """Return filesystem name (e.g. 'NTFS', 'exFAT', 'ext4') without raising."""
    if sys.platform != "win32":
        return "posix"
    try:
        resolved = path.resolve()
        root = resolved.drive + "\\" if resolved.drive else str(resolved)
        buf = ctypes.create_unicode_buffer(64)
        ok = ctypes.windll.kernel32.GetVolumeInformationW(
            ctypes.c_wchar_p(root),
            None,
            0,
            None,
            None,
            None,
            buf,
            len(buf),
        )
        if ok and buf.value:
            return str(buf.value)
    except Exception:
        pass
    return "unknown"


def _get_windows_volume_label_and_type(root: str) -> tuple[str, str, str]:
    """Return (label, filesystem, drive_type_label) for a Windows drive root."""
    if sys.platform != "win32":
        return ("", "posix", "fixed")
    drive_type_map = {
        0: "unknown",
        1: "invalid",
        2: "removable",
        3: "fixed",
        4: "network",
        5: "cdrom",
        6: "ramdisk",
    }
    try:
        dtype_id = int(ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(root)))
    except Exception:
        dtype_id = 3
    dtype = drive_type_map.get(dtype_id, "unknown")

    vol_name = ctypes.create_unicode_buffer(256)
    fs_name = ctypes.create_unicode_buffer(64)
    try:
        ok = ctypes.windll.kernel32.GetVolumeInformationW(
            ctypes.c_wchar_p(root),
            vol_name,
            len(vol_name),
            None,
            None,
            None,
            fs_name,
            len(fs_name),
        )
        label = str(vol_name.value) if ok else ""
        fs = str(fs_name.value) if ok and fs_name.value else "unknown"
    except Exception:
        label = ""
        fs = "unknown"
    return (label, fs, dtype)


def list_available_drives() -> list[dict[str, Any]]:
    """Enumerate mounted drives/volumes with real free space and filesystem truth."""
    drives: list[dict[str, Any]] = []
    sys_drive = Path(os.environ.get("SystemRoot", "C:\\Windows")).drive.upper() if sys.platform == "win32" else ""

    if sys.platform == "win32":
        try:
            bitmask = int(ctypes.windll.kernel32.GetLogicalDrives())
        except Exception:
            bitmask = 0
        for idx in range(26):
            if not (bitmask & (1 << idx)):
                continue
            letter = chr(ord("A") + idx)
            root = f"{letter}:\\"
            label, fs, dtype = _get_windows_volume_label_and_type(root)
            if dtype in ("invalid", "cdrom"):
                continue
            try:
                usage = shutil.disk_usage(root)
            except Exception:
                continue

            warnings: list[str] = []
            if fs.upper() == "FAT32":
                warnings.append("FAT32 limits individual files to 4 GB; large videos may fail. NTFS or exFAT is recommended.")
            if dtype == "removable":
                warnings.append("Removable drive detected. Unplugging this drive stops server uploads.")
            if dtype == "network":
                warnings.append("Network drive detected. Performance and offline durability may vary.")
            if usage.free < 2 * 1024**3:
                warnings.append("Very low free space (< 2 GB remaining on this drive).")

            rec = compute_recommended_allocation(root, used_bytes=0)
            suggested_folder = str(Path(root) / "PiPhotosVault")
            drives.append({
                "root": root,
                "letter": letter,
                "label": label or ("Windows" if f"{letter}:" == sys_drive else "Local Disk"),
                "filesystem": fs,
                "drive_type": dtype,
                "is_system_drive": (f"{letter}:" == sys_drive),
                "supports_hardlinks": fs.upper() in ("NTFS", "REFS"),
                "total_bytes": int(usage.total),
                "free_bytes": int(usage.free),
                "used_bytes": int(usage.used),
                "recommended_allocation_bytes": rec["recommended_bytes"],
                "suggested_storage_dir": suggested_folder,
                "warnings": warnings,
            })
        drives.sort(key=lambda d: (1 if d["is_system_drive"] else 0, 0 if d["drive_type"] == "fixed" else 1, -d["free_bytes"]))
        return drives

    # POSIX fallback for non-Windows hosts
    root_path = Path("/")
    try:
        posix_usage = shutil.disk_usage(root_path)
    except Exception:
        return []
    else:
        rec = compute_recommended_allocation(root_path, used_bytes=0)
        return [{
            "root": str(root_path),
            "letter": "/",
            "label": "Root Filesystem",
            "filesystem": "posix",
            "drive_type": "fixed",
            "is_system_drive": True,
            "supports_hardlinks": True,
            "total_bytes": int(posix_usage.total),
            "free_bytes": int(posix_usage.free),
            "used_bytes": int(posix_usage.used),
            "recommended_allocation_bytes": rec["recommended_bytes"],
            "suggested_storage_dir": str(resolve_paths().storage_dir),
            "warnings": [],
        }]


def compute_recommended_allocation(storage_path: Path | str, used_bytes: int = 0) -> dict[str, int]:
    """Compute recommended integer-byte vault allocation leaving safe OS headroom."""
    p = Path(storage_path).expanduser()
    probe = p
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    usage = shutil.disk_usage(probe)
    total = int(usage.total)
    free = int(usage.free)
    ten_pct = int(free * 0.10)
    # Keep at least 10% free (and >= 2 GiB on larger drives > 25 GiB free)
    min_reserve = 2 * 1024**3 if free > 25 * 1024**3 else 0
    reserved_headroom = max(ten_pct, min_reserve)
    max_safe = max(0, free - reserved_headroom)
    recommended = max(int(used_bytes), max_safe + int(used_bytes))
    return {
        "total_bytes": total,
        "free_bytes": free,
        "used_bytes": int(used_bytes),
        "reserved_headroom_bytes": reserved_headroom,
        "recommended_bytes": recommended,
        "max_safe_bytes": max(int(used_bytes), free + int(used_bytes)),
    }


def _is_forbidden_system_path(target: Path) -> bool:
    if sys.platform != "win32":
        return False
    resolved = str(target.resolve()).lower()
    sys_root = Path(os.environ.get("SystemRoot", "C:\\Windows")).resolve()
    try:
        if target.resolve() == sys_root or sys_root in target.resolve().parents:
            return True
    except Exception:
        pass
    parts = [part.lower() for part in target.parts]
    if len(parts) <= 2 and any(d in resolved for d in ("\\windows", "\\program files")):
        return True
    return len(parts) == 2 and parts[1] in _SYSTEM_FORBIDDEN_DIRS


def _probe_writable_directory(target: Path) -> tuple[bool, str]:
    """Check whether `target` (or nearest existing ancestor) allows creating and removing files."""
    if target.exists():
        if not target.is_dir():
            return (False, "Selected path exists and is a file, not a folder.")
        probe_dir = target
    else:
        ancestor = target.parent
        while not ancestor.exists() and ancestor != ancestor.parent:
            ancestor = ancestor.parent
        if not ancestor.exists() or not ancestor.is_dir():
            return (False, "Parent drive or folder does not exist.")
        probe_dir = ancestor

    probe_file = probe_dir / f".piphotos_probe_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    try:
        probe_file.write_text("ok", encoding="utf-8")
        probe_file.unlink(missing_ok=True)
        return (True, "")
    except OSError as exc:
        try:
            probe_file.unlink(missing_ok=True)
        except OSError:
            pass
        return (False, f"Folder is not writable: {exc}")


def validate_storage_folder(storage_path: Path | str, existing_used_bytes: int = 0) -> dict[str, Any]:
    """Validate candidate storage path and inspect capacity, filesystem, and warnings."""
    raw = str(storage_path).strip()
    if not raw:
        raise SetupError("invalid_storage_path", "Storage folder path cannot be empty.")

    target = Path(raw).expanduser()
    if _is_forbidden_system_path(target):
        raise SetupError(
            "forbidden_storage_path",
            "Do not store your photo vault inside Windows system or Program Files folders.",
        )

    writable, err = _probe_writable_directory(target)
    if not writable:
        raise SetupError("storage_not_writable", err, {"path": str(target)})

    probe = target
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    fs = _get_filesystem_type(probe)
    rec = compute_recommended_allocation(probe, used_bytes=existing_used_bytes)

    warnings: list[str] = []
    if fs.upper() == "FAT32":
        warnings.append("FAT32 volume cannot store videos larger than 4 GB and lacks NTFS hardlinks.")
    marker_exists = (target / ".piphotos-storage").is_file()
    existing_items = False
    if target.is_dir():
        try:
            existing_items = any(target.iterdir())
        except OSError:
            existing_items = False

    return {
        "valid": True,
        "path": str(target),
        "filesystem": fs,
        "supports_hardlinks": fs.upper() in ("NTFS", "REFS", "posix"),
        "existing_marker": marker_exists,
        "existing_non_empty": existing_items,
        "total_bytes": rec["total_bytes"],
        "free_bytes": rec["free_bytes"],
        "reserved_headroom_bytes": rec["reserved_headroom_bytes"],
        "recommended_allocation_bytes": rec["recommended_bytes"],
        "min_allocation_bytes": max(int(existing_used_bytes), 64 * 1024**2),
        "warnings": warnings,
    }


def _inspect_candidate_dir(candidate: Path) -> Optional[dict[str, Any]]:
    cfg_path = candidate / "config.json"
    db_path = candidate / "piphotos.db"
    cert_path = candidate / "certs" / "cert.pem"
    server_id_path = candidate / "server_id"
    if not (cfg_path.is_file() or db_path.is_file()):
        return None

    cfg: dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg = loaded
        except Exception:
            cfg = {}

    user_count = 0
    device_count = 0
    file_count = 0
    used_bytes = 0
    if db_path.is_file():
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
            try:
                user_count = int(conn.execute("SELECT COUNT(*) FROM users WHERE status = 'active'").fetchone()[0])
                device_count = int(conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0])
                row = conn.execute("SELECT COUNT(*), COALESCE(SUM(size), 0) FROM files").fetchone()
                file_count = int(row[0] or 0)
                used_bytes = int(row[1] or 0)
            finally:
                conn.close()
        except Exception:
            pass

    storage_val = cfg.get("storage") or str(candidate / "storage")
    return {
        "data_dir": str(candidate),
        "storage_dir": str(storage_val),
        "server_name": str(cfg.get("name") or "Home Vault"),
        "port": int(cfg.get("port") or 8443),
        "node_allocation_bytes": int(cfg.get("node_allocation_bytes") or 0),
        "has_config": cfg_path.is_file(),
        "has_db": db_path.is_file(),
        "has_certs": cert_path.is_file(),
        "has_server_id": server_id_path.is_file(),
        "user_count": user_count,
        "device_count": device_count,
        "file_count": file_count,
        "used_bytes": used_bytes,
        "usable": bool(cfg_path.is_file() and db_path.is_file()),
    }


def detect_existing_installations(
    candidate_dirs: Optional[Sequence[Path | str]] = None,
    pointer_reader: Callable[[], tuple[Optional[Path], Optional[int]]] = read_pointer_file,
) -> list[dict[str, Any]]:
    """Safely detect existing PiPhotos server directories without mutating any data."""
    candidates: list[Path] = []
    if candidate_dirs is not None:
        candidates = [Path(p) for p in candidate_dirs]
    else:
        ptr_dir, _ = pointer_reader()
        if ptr_dir is not None:
            candidates.append(ptr_dir)
        if sys.platform == "win32":
            local_app = os.environ.get("LOCALAPPDATA")
            prog_data = os.environ.get("PROGRAMDATA")
            if local_app:
                candidates.append(Path(local_app) / "PiPhotos")
            if prog_data:
                candidates.append(Path(prog_data) / "PiPhotos")
        else:
            candidates.append(resolve_paths().data_dir)

    seen: set[str] = set()
    found: list[dict[str, Any]] = []
    for raw_dir in candidates:
        try:
            key = str(raw_dir.resolve()).lower()
        except Exception:
            key = str(raw_dir).lower()
        if key in seen:
            continue
        seen.add(key)
        info = _inspect_candidate_dir(raw_dir)
        if info is not None:
            found.append(info)
    return found


class SetupWizardService:
    """Manages resumable setup state and non-destructive setup/import execution."""

    def __init__(
        self,
        data_dir: Optional[Path | str] = None,
        *,
        update_pointer: bool = True,
        pointer_writer: Callable[[Path | str, Optional[int]], None] = write_pointer_file,
        pointer_reader: Callable[[], tuple[Optional[Path], Optional[int]]] = read_pointer_file,
        autostart_manager: Optional[AutostartManager] = None,
    ) -> None:
        self._explicit_data_dir = Path(data_dir) if data_dir is not None else None
        self.paths: ServerPaths = resolve_paths(data_dir=self._explicit_data_dir)
        self._update_pointer = update_pointer
        self._pointer_writer = pointer_writer
        self._pointer_reader = pointer_reader
        self._autostart = autostart_manager

    @property
    def state_path(self) -> Path:
        return self.paths.data_dir / "setup_state.json"

    def is_configured(self) -> bool:
        return self.paths.config_path.is_file() and self.paths.db_path.is_file()

    def get_state(self) -> dict[str, Any]:
        """Return persisted setup draft or sensible Windows defaults."""
        if self.state_path.is_file():
            try:
                raw = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    merged = SetupDraft(
                        data_dir=str(self.paths.data_dir),
                        storage_dir=str(self.paths.storage_dir),
                    ).to_dict()
                    merged.update(raw)
                    return merged
            except Exception:
                pass

        preferred_ip, interfaces = select_preferred_lan_ip()
        rec_alloc = 0
        try:
            rec_alloc = compute_recommended_allocation(self.paths.storage_dir)["recommended_bytes"]
        except Exception:
            rec_alloc = 100 * 1024**3

        cfg: dict[str, Any] = {}
        if self.paths.config_path.is_file():
            try:
                cfg = json.loads(self.paths.config_path.read_text(encoding="utf-8"))
            except Exception:
                cfg = {}

        return SetupDraft(
            step="complete" if self.is_configured() else "welcome",
            mode="use_existing" if self.is_configured() else "fresh",
            server_name=str(cfg.get("name") or "Home Vault"),
            owner_name="Owner",
            data_dir=str(self.paths.data_dir),
            storage_dir=str(cfg.get("storage") or self.paths.storage_dir),
            port=int(cfg.get("port") or 8443),
            allocation_bytes=int(cfg.get("node_allocation_bytes") or rec_alloc),
            preferred_lan_ip=str(cfg.get("preferred_lan_ip") or preferred_ip),
            power_mode=str(cfg.get("power_mode") or "smart"),
            autostart=bool(cfg.get("autostart", True)),
            completed=self.is_configured(),
            updated_at=_utc_now(),
        ).to_dict() | {"interfaces": interfaces}

    def save_draft(self, updates: dict[str, Any]) -> dict[str, Any]:
        """Persist resumable wizard progress without overwriting server config/certs."""
        state = self.get_state()
        allowed = {
            "step", "mode", "server_name", "owner_name", "data_dir", "storage_dir",
            "port", "allocation_bytes", "preferred_lan_ip", "power_mode", "autostart",
        }
        for key in allowed:
            if key in updates and updates[key] is not None:
                state[key] = updates[key]
        state["updated_at"] = _utc_now()
        self.paths.data_dir.mkdir(parents=True, exist_ok=True)
        to_persist = {k: v for k, v in state.items() if k != "interfaces"}
        _atomic_write_json(self.state_path, to_persist)
        return state

    def apply_setup(
        self,
        params: dict[str, Any],
        *,
        confirm_use_existing: bool = False,
    ) -> dict[str, Any]:
        """Validate and apply first-run setup or non-destructive existing vault import."""
        mode = str(params.get("mode") or "fresh").strip()
        if mode not in ("fresh", "use_existing"):
            raise SetupError("invalid_mode", "Setup mode must be 'fresh' or 'use_existing'.")

        raw_data_dir = params.get("data_dir") or str(self.paths.data_dir)
        target_data_dir = Path(str(raw_data_dir)).expanduser()

        raw_storage_dir = params.get("storage_dir") or str(target_data_dir / "storage")
        target_storage_dir = Path(str(raw_storage_dir)).expanduser()

        # Check whether target already holds an installation
        existing_info = _inspect_candidate_dir(target_data_dir)
        if existing_info and mode == "fresh" and not confirm_use_existing:
            raise SetupError(
                "existing_installation_detected",
                "An existing PiPhotos installation already exists at this location. "
                "Confirm 'Use existing vault' to preserve photos, paired devices, certificates, and users.",
                {"existing": existing_info},
            )

        server_name = " ".join(str(params.get("server_name") or "").strip().split())
        if not server_name and existing_info:
            server_name = existing_info["server_name"]
        if not server_name or len(server_name) > 64:
            raise SetupError("invalid_server_name", "Server name must be between 1 and 64 characters.")

        owner_name = " ".join(str(params.get("owner_name") or "Owner").strip().split())
        if not owner_name or len(owner_name) > 64:
            raise SetupError("invalid_owner_name", "Owner name must be between 1 and 64 characters.")

        try:
            port = int(params.get("port") or (existing_info["port"] if existing_info else 8443))
        except (TypeError, ValueError) as exc:
            raise SetupError("invalid_port", "Port must be a valid integer between 1024 and 65535.") from exc
        if port < 1 or port > 65535:
            raise SetupError("invalid_port", "Port must be between 1 and 65535.")

        power_mode = str(params.get("power_mode") or "smart").strip().lower()
        if power_mode not in ("smart", "always", "follow_windows"):
            raise SetupError("invalid_power_mode", "Power mode must be smart, always, or follow_windows.")

        autostart = bool(params.get("autostart", True))

        # Re-resolve paths targeting target_data_dir and target_storage_dir
        resolved = resolve_paths(data_dir=target_data_dir, storage_dir=target_storage_dir)
        writable_data, data_err = _probe_writable_directory(resolved.data_dir)
        if not writable_data:
            raise SetupError("data_dir_not_writable", data_err, {"path": str(resolved.data_dir)})

        used_bytes = int(existing_info["used_bytes"]) if existing_info else 0
        storage_check = validate_storage_folder(resolved.storage_dir, existing_used_bytes=used_bytes)

        raw_alloc = params.get("allocation_bytes")
        if raw_alloc is None or int(raw_alloc) <= 0:
            allocation_bytes = int(storage_check["recommended_allocation_bytes"])
        else:
            try:
                allocation_bytes = int(raw_alloc)
            except (TypeError, ValueError) as exc:
                raise SetupError("invalid_allocation", "Storage allocation must be an integer number of bytes.") from exc
        if allocation_bytes < used_bytes:
            raise SetupError(
                "allocation_below_usage",
                f"Allocation ({allocation_bytes} B) cannot be smaller than existing usage ({used_bytes} B).",
                {"used_bytes": used_bytes},
            )

        preferred_ip = str(params.get("preferred_lan_ip") or "").strip() or None
        selected_ip, interfaces = select_preferred_lan_ip(preferred_ip)

        resolved.ensure_dirs()

        # Load existing config cleanly when present so extra settings are preserved
        cfg: dict[str, Any] = {}
        if resolved.config_path.is_file():
            try:
                loaded = json.loads(resolved.config_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cfg = loaded
            except Exception as exc:
                raise SetupError(
                    "corrupt_existing_config",
                    f"Existing config.json is unreadable and was not overwritten: {exc}",
                ) from exc

        cfg.update({
            "name": server_name,
            "port": port,
            "storage": str(resolved.storage_dir),
            "database": str(resolved.db_path),
            "certs": str(resolved.certs_dir),
            "node_allocation_bytes": allocation_bytes,
            "default_quota": int(cfg.get("default_quota") or DEFAULT_MEMBER_QUOTA_BYTES),
            "preferred_lan_ip": selected_ip,
            "power_mode": power_mode,
            "autostart": autostart,
            "setup_completed": True,
            "setup_completed_at": cfg.get("setup_completed_at") or _utc_now(),
        })
        _atomic_write_json(resolved.config_path, cfg)

        # Initialize mount marker without disturbing existing photos
        storage_mgr = StorageManager(resolved.storage_dir)
        storage_id = storage_mgr.ensure_mount_marker()
        cfg["expected_storage_id"] = storage_id
        _atomic_write_json(resolved.config_path, cfg)

        # Never overwrite existing TLS certs during import/re-setup
        if resolved.cert_path.is_file() and resolved.key_path.is_file():
            fp = get_cert_fingerprint(resolved.cert_path)
        else:
            fp = generate_self_signed_cert(resolved.cert_path, resolved.key_path)

        # Preserve server_id if present
        if resolved.server_id_path.is_file():
            server_id = resolved.server_id_path.read_text(encoding="utf-8").strip()
        else:
            server_id = str(uuid.uuid4())
            resolved.server_id_path.write_text(server_id, encoding="utf-8")

        ensure_local_admin_token(resolved.local_admin_token_path)

        # Initialize database and preserve existing owner / users
        db = Database(resolved.db_path)
        try:
            users = db.list_users()
            if not users:
                owner = db.create_user(owner_name, "owner", 0, display_name=owner_name)
                db.audit("system", "setup_wizard", owner.id, "Initialized owner during Windows setup")
            owner_count = db.count_active_owners()
            user_count = len(db.list_users())
            device_count = sum(len(db.list_devices(u.id)) for u in db.list_users())
        finally:
            db.close_all()

        if self._update_pointer:
            self._pointer_writer(resolved.data_dir, port)

        if self._autostart is not None:
            try:
                if autostart:
                    self._autostart.enable()
                else:
                    self._autostart.disable()
            except Exception:
                pass

        self.paths = resolved
        draft = SetupDraft(
            step="complete",
            mode="use_existing" if existing_info else mode,
            server_name=server_name,
            owner_name=owner_name,
            data_dir=str(resolved.data_dir),
            storage_dir=str(resolved.storage_dir),
            port=port,
            allocation_bytes=allocation_bytes,
            preferred_lan_ip=selected_ip,
            power_mode=power_mode,
            autostart=autostart,
            completed=True,
            updated_at=_utc_now(),
        )
        _atomic_write_json(self.state_path, draft.to_dict())

        return {
            "completed": True,
            "mode": draft.mode,
            "imported_existing": bool(existing_info),
            "server_id": server_id,
            "server_name": server_name,
            "port": port,
            "data_dir": str(resolved.data_dir),
            "storage_dir": str(resolved.storage_dir),
            "allocation_bytes": allocation_bytes,
            "preferred_lan_ip": selected_ip,
            "interfaces": interfaces,
            "tls_fingerprint": fp,
            "owner_count": owner_count,
            "user_count": user_count,
            "device_count": device_count,
            "storage_warnings": storage_check["warnings"],
        }
