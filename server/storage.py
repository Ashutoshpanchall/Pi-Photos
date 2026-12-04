"""File storage layer with path sanitisation and CAS deduplication."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import re
import shutil
import time
import unicodedata
import uuid
from pathlib import Path
from typing import Any, Optional


# Characters illegal on Windows (and generally unsafe in paths)
_ILLEGAL_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')

# Maximum length for a single path component
_MAX_COMPONENT_LENGTH = 200


def slugify(name: str) -> str:
    """Create a filesystem-safe slug from a human name.

    - Normalise Unicode to NFC
    - Lowercase
    - Replace whitespace and non-alphanumeric chars (except - and _) with hyphens
    - Collapse multiple hyphens
    - Strip leading/trailing hyphens
    - Cap length
    """
    name = unicodedata.normalize("NFC", name)
    name = name.lower()
    name = re.sub(r"[^a-z0-9_-]", "-", name)
    name = re.sub(r"-{2,}", "-", name)
    name = name.strip("-")
    if not name:
        name = "unnamed"
    return name[:_MAX_COMPONENT_LENGTH]


class InvalidPathError(ValueError):
    """A client-supplied folder or file name is not acceptable (maps to HTTP 400)."""


def sanitise_component(component: str) -> str:
    """Sanitise a single path component.

    Rejects '..' and empty strings. Strips illegal characters and caps length.
    """
    if not component or component in (".", ".."):
        raise InvalidPathError(f"Invalid path component: {component!r}")

    component = unicodedata.normalize("NFC", component)
    component = _ILLEGAL_CHARS.sub("_", component)
    component = component.strip(". ")

    if not component:
        raise InvalidPathError("Path component is empty after sanitisation")

    return component[:_MAX_COMPONENT_LENGTH]


def sanitise_filename(filename: str) -> str:
    """Sanitise a filename, preserving the extension."""
    if not filename:
        raise InvalidPathError("Filename cannot be empty")

    # Reject path separators in filenames
    if "/" in filename or "\\" in filename:
        raise InvalidPathError(f"Filename contains path separator: {filename!r}")

    name = unicodedata.normalize("NFC", filename)
    name = _ILLEGAL_CHARS.sub("_", name)
    name = name.strip(". ")

    if not name:
        name = "unnamed"

    return name[:_MAX_COMPONENT_LENGTH]


class StorageManager:
    """Manages the on-disk storage layout for PiPhotos.

    Layout::

        <root>/users/<user-slug>/devices/<device-slug>/<folder>/<filename>

    Optionally with date organisation::

        <root>/users/<user-slug>/devices/<device-slug>/<folder>/YYYY/MM/<filename>
    """

    MOUNT_MARKER_FILENAME = ".piphotos-storage"
    _LEGACY_MARKER_PREFIX = "PiPhotos storage root"

    def __init__(self, root: str | Path, ensure_marker: bool = False, allow_missing: bool = False) -> None:
        self._root = Path(root)
        if not allow_missing:
            self._root.mkdir(parents=True, exist_ok=True)
        if ensure_marker and (not allow_missing or self._root.is_dir()):
            self.ensure_mount_marker()

    def read_mount_marker(self) -> Optional[dict[str, Any]]:
        """Read `.piphotos-storage` metadata, supporting both v2 JSON and v1 legacy text markers."""
        marker = self._root / self.MOUNT_MARKER_FILENAME
        if not marker.is_file():
            return None
        try:
            raw = marker.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if not raw:
            return None
        if raw.startswith("{"):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and parsed.get("magic") == "piphotos-storage":
                    return parsed
            except Exception:
                return None
            return None
        if raw.startswith(self._LEGACY_MARKER_PREFIX):
            return {"magic": "piphotos-storage", "version": 1, "storage_id": None}
        return None

    def get_storage_id(self) -> Optional[str]:
        meta = self.read_mount_marker()
        if not meta:
            return None
        sid = meta.get("storage_id")
        return str(sid) if sid else None

    def ensure_mount_marker(self, *, force_new_id: bool = False) -> str:
        """Create or preserve `.piphotos-storage` mount marker and return its storage_id."""
        marker = self._root / self.MOUNT_MARKER_FILENAME
        existing = self.read_mount_marker()
        if existing and existing.get("storage_id") and not force_new_id:
            return str(existing["storage_id"])

        storage_id = str(uuid.uuid4())
        payload = {
            "magic": "piphotos-storage",
            "version": 2,
            "storage_id": storage_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            self._root.mkdir(parents=True, exist_ok=True)
            marker.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        except Exception:
            pass
        return storage_id

    def is_mounted(self, expected_storage_id: Optional[str] = None) -> bool:
        """Return True if storage root is accessible with a valid matching mount marker."""
        if not self._root.is_dir():
            return False
        meta = self.read_mount_marker()
        if meta is None:
            return False
        if expected_storage_id:
            actual_sid = meta.get("storage_id")
            if actual_sid and str(actual_sid) != expected_storage_id:
                return False
        return True

    def inspect_mount_health(
        self,
        *,
        expected_storage_id: Optional[str] = None,
        check_writable: bool = False,
    ) -> dict[str, Any]:
        """Inspect volume existence, marker validity, drive identity match, writability, and `.part` bytes."""
        exists = self._root.is_dir()
        marker_file = (self._root / self.MOUNT_MARKER_FILENAME).is_file() if exists else False
        meta = self.read_mount_marker() if exists else None
        actual_sid = str(meta["storage_id"]) if (meta and meta.get("storage_id")) else None
        volume_mismatch = bool(expected_storage_id and actual_sid and actual_sid != expected_storage_id)

        writable: Optional[bool] = None
        write_error: Optional[str] = None
        if check_writable and exists:
            probe = self._root / f".piphotos_ro_probe_{os.getpid()}_{uuid.uuid4().hex[:6]}"
            try:
                probe.write_text("ok", encoding="utf-8")
                probe.unlink(missing_ok=True)
                writable = True
            except OSError as exc:
                writable = False
                write_error = str(exc)
                try:
                    probe.unlink(missing_ok=True)
                except OSError:
                    pass

        part_bytes = 0
        part_count = 0
        parts_root = self._root / "parts"
        if exists and parts_root.is_dir():
            try:
                for p in parts_root.rglob("*.part"):
                    if p.is_file():
                        part_count += 1
                        part_bytes += int(p.stat().st_size)
            except OSError:
                pass

        mounted = bool(exists and meta is not None and not volume_mismatch and (writable is not False))
        return {
            "path": str(self._root),
            "exists": exists,
            "marker_present": marker_file,
            "marker_valid": meta is not None,
            "storage_id": actual_sid,
            "expected_storage_id": expected_storage_id,
            "volume_mismatch": volume_mismatch,
            "writable": writable,
            "write_error": write_error,
            "mounted": mounted,
            "part_count": part_count,
            "part_bytes": part_bytes,
        }

    def cleanup_stale_partials(
        self,
        *,
        max_age_seconds: float = 86400.0,
        active_keys: Optional[set[tuple[str, str]]] = None,
    ) -> dict[str, Any]:
        """Remove abandoned `.part` upload files older than `max_age_seconds`."""
        parts_root = self._root / "parts"
        if not parts_root.is_dir():
            return {"removed_count": 0, "reclaimed_bytes": 0, "removed_hashes": []}
        now = time.time()
        removed_count = 0
        reclaimed_bytes = 0
        removed_hashes: list[str] = []
        active_shas = {sha for _, sha in (active_keys or set())}

        for part_file in list(parts_root.rglob("*.part")):
            if not part_file.is_file():
                continue
            sha = part_file.stem
            if sha in active_shas:
                continue
            try:
                st = part_file.stat()
                if max_age_seconds > 0 and (now - st.st_mtime) < max_age_seconds:
                    continue
                sz = int(st.st_size)
                part_file.unlink(missing_ok=True)
                removed_count += 1
                reclaimed_bytes += sz
                removed_hashes.append(sha)
            except OSError:
                continue
        return {
            "removed_count": removed_count,
            "reclaimed_bytes": reclaimed_bytes,
            "removed_hashes": removed_hashes,
        }

    @property
    def root(self) -> Path:
        return self._root

    def user_dir(self, user_slug: str) -> Path:
        return self._root / "users" / slugify(user_slug)

    def device_dir(self, user_slug: str, device_slug: str) -> Path:
        return self.user_dir(user_slug) / "devices" / slugify(device_slug)

    def folder_dir(
        self,
        user_slug: str,
        device_slug: str,
        folder: str,
        date_taken: Optional[int] = None,
        organise_by_date: bool = False,
    ) -> Path:
        folder_name = sanitise_component(folder)
        base = self.device_dir(user_slug, device_slug) / folder_name
        if organise_by_date and date_taken is not None:
            from datetime import datetime, timezone
            dt = datetime.fromtimestamp(date_taken, tz=timezone.utc)
            base = base / f"{dt.year:04d}" / f"{dt.month:02d}"

        # Path traversal guard: verify resolved path is within user_dir using is_relative_to
        u_dir = self.user_dir(user_slug).resolve()
        resolved_base = base.resolve()
        if not resolved_base.is_relative_to(u_dir):
            raise InvalidPathError(f"Path traversal detected: {folder!r}")

        return base

    def resolve_filename(
        self,
        target_dir: Path,
        filename: str,
        sha256: str,
    ) -> str:
        """Resolve name collisions within a directory.

        - Same SHA-256 → reuse existing filename (dedup reference)
        - Different SHA-256, same name → append " (1)", " (2)", etc.
        """
        safe_name = sanitise_filename(filename)
        target = target_dir / safe_name

        if not target.exists():
            return safe_name

        # Check if the existing file has the same hash — dedup
        # We rely on the caller to verify this via DB lookup,
        # so here we just handle name collisions.
        stem = Path(safe_name).stem
        suffix = Path(safe_name).suffix

        for i in range(1, 10000):
            candidate = f"{stem} ({i}){suffix}"
            candidate_path = target_dir / candidate
            if not candidate_path.exists():
                return candidate

        raise ValueError(f"Too many name collisions for {safe_name}")

    def part_file_path(self, user_slug: str, sha256: str) -> Path:
        """Path for a partial upload (.part file)."""
        parts_dir = self._root / "parts" / slugify(user_slug)
        parts_dir.mkdir(parents=True, exist_ok=True)
        return parts_dir / f"{sha256}.part"

    def cleanup_part_file(self, user_slug: str, sha256: str) -> None:
        """Remove a partial upload file."""
        part = self.part_file_path(user_slug, sha256)
        if part.exists():
            part.unlink()

    def atomic_move(self, src: Path, dst: Path) -> None:
        """Move a file atomically (rename within same filesystem, else copy+delete)."""
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            src.rename(dst)
        except OSError:
            # Cross-filesystem: copy then delete
            shutil.copy2(str(src), str(dst))
            src.unlink()

    def set_mtime(self, file_path: Path, date_taken: Optional[int]) -> None:
        """Set the file's access and modification time to date_taken epoch seconds."""
        if date_taken is not None and date_taken > 0:
            try:
                os.utime(str(file_path), (date_taken, date_taken))
            except OSError:
                pass

    def delete_user_files(self, user_slug: str) -> None:
        """Remove all files for a user."""
        self.safe_delete_user_dir(user_slug)

    def safe_delete_user_dir(self, user_slug: str) -> None:
        """Safely delete a user's directory without following symlinks and ensuring containment."""
        raw_user_dir = self.user_dir(user_slug)
        users_root = (self._root / "users").resolve()

        # Check symlink on unresolved path before resolve
        if raw_user_dir.is_symlink() or os.path.islink(raw_user_dir):
            raise ValueError(f"Refusing to delete symlinked directory: {raw_user_dir}")

        resolved_user_dir = raw_user_dir.resolve()
        if not resolved_user_dir.is_relative_to(users_root) or resolved_user_dir == users_root:
            raise ValueError(f"Unsafe user directory deletion path: {resolved_user_dir}")

        if resolved_user_dir.is_symlink():
            raise ValueError(f"Refusing to delete symlinked directory: {resolved_user_dir}")

        if resolved_user_dir.exists():
            shutil.rmtree(resolved_user_dir)

        # Also clean up partial uploads
        raw_parts_dir = self._root / "parts" / slugify(user_slug)
        if raw_parts_dir.is_symlink() or os.path.islink(raw_parts_dir):
            raise ValueError(f"Refusing to delete symlinked parts directory: {raw_parts_dir}")
        resolved_parts = raw_parts_dir.resolve()
        if resolved_parts.exists() and not resolved_parts.is_symlink():
            shutil.rmtree(resolved_parts)

    def archive_user_dir(self, user_slug: str) -> Optional[Path]:
        """Move user directory to _removed/<slug>-<timestamp> (preserving files)."""
        import time
        raw_user_dir = self.user_dir(user_slug)
        users_root = (self._root / "users").resolve()

        # Check symlink on unresolved path before resolve
        if raw_user_dir.is_symlink() or os.path.islink(raw_user_dir):
            raise ValueError(f"Refusing to archive symlinked directory: {raw_user_dir}")

        resolved_user_dir = raw_user_dir.resolve()
        if not resolved_user_dir.is_relative_to(users_root) or resolved_user_dir == users_root:
            raise ValueError(f"Unsafe user directory archive path: {resolved_user_dir}")

        if resolved_user_dir.is_symlink():
            raise ValueError(f"Refusing to archive symlinked directory: {resolved_user_dir}")

        if not resolved_user_dir.exists():
            return None

        ts = int(time.time())
        removed_dir = self._root / "_removed"
        removed_dir.mkdir(parents=True, exist_ok=True)
        dest = removed_dir / f"{slugify(user_slug)}-{ts}"
        shutil.move(str(resolved_user_dir), str(dest))

        # Also handle parts directory in archive mode
        raw_parts_dir = self._root / "parts" / slugify(user_slug)
        if not (raw_parts_dir.is_symlink() or os.path.islink(raw_parts_dir)):
            resolved_parts = raw_parts_dir.resolve()
            if resolved_parts.exists() and not resolved_parts.is_symlink():
                dest_parts = dest / "_parts"
                shutil.move(str(resolved_parts), str(dest_parts))

        return dest
