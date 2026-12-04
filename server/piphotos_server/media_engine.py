"""Disk-backed bounded thumbnail engine with EXIF orientation, decompression bomb protection, and optional HEIF."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import logging
import os
from pathlib import Path
import threading
from typing import Optional
import warnings

from PIL import Image, ImageOps


logger = logging.getLogger("piphotos_server.media")

# Guard against huge decompression bombs (~100 MP limit)
MAX_IMAGE_PIXELS = 100_000_000
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS

SUPPORTED_THUMB_SIZES = (256, 1024)
ACTIVE_UNSAFE_EXTENSIONS = frozenset({
    ".svg", ".svgz", ".html", ".htm", ".xhtml", ".xml", ".js", ".mjs", ".swf", ".pdf",
})

_HEIF_REGISTERED = False
try:
    import pillow_heif  # type: ignore[import-not-found]
    pillow_heif.register_heif_opener()
    _HEIF_REGISTERED = True
except Exception:
    _HEIF_REGISTERED = False


def heif_supported() -> bool:
    return _HEIF_REGISTERED


def is_safe_inline_media(filename: str, mime_type: Optional[str] = None) -> bool:
    """Return False for active/scriptable content (e.g. SVG, HTML, XML, JS) that must never render inline."""
    ext = Path(filename).suffix.lower()
    if ext in ACTIVE_UNSAFE_EXTENSIONS:
        return False
    if mime_type:
        m = mime_type.lower().split(";", 1)[0].strip()
        if any(tok in m for tok in ("svg", "html", "xml", "javascript")):
            return False
    return True


def build_placeholder_svg(label: str = "MEDIA", *, is_video: bool = False) -> bytes:
    """Return a clean self-contained fallback SVG poster for video tiles or corrupt/unreadable media."""
    safe_label = "".join(c for c in label.upper()[:14] if c.isalnum() or c in " ._-") or "MEDIA"
    icon = (
        '<polygon points="108,88 108,168 172,128" fill="#ffffff" opacity="0.92"/>'
        '<circle cx="128" cy="128" r="52" fill="none" stroke="#ffffff" stroke-width="5" opacity="0.5"/>'
        if is_video
        else '<rect x="76" y="76" width="104" height="84" rx="10" fill="none" stroke="#8a94a6" stroke-width="5"/>'
             '<circle cx="106" cy="106" r="10" fill="#8a94a6"/>'
             '<polyline points="82,150 118,116 144,138 164,122 174,150" fill="none" stroke="#8a94a6" stroke-width="5" stroke-linejoin="round"/>'
    )
    bg = "#1e2430" if is_video else "#eef1f6"
    fg = "#d7deea" if is_video else "#526075"
    svg = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256" width="256" height="256">\n'
        f'  <rect width="256" height="256" rx="16" fill="{bg}"/>\n'
        f'  {icon}\n'
        f'  <text x="128" y="218" text-anchor="middle" font-family="system-ui,Segoe UI,sans-serif" '
        f'font-size="18" font-weight="600" fill="{fg}">{safe_label}</text>\n'
        "</svg>\n"
    )
    return svg.encode("utf-8")


class MediaEngine:
    """Bounded worker pool generating disk-backed WebP thumbnails with EXIF auto-rotation."""

    def __init__(self, cache_root: Path | str, *, max_workers: int = 2) -> None:
        self._cache_root = Path(cache_root) / "thumbs"
        self._cache_root.mkdir(parents=True, exist_ok=True)
        self._pool = ThreadPoolExecutor(max_workers=max(1, max_workers), thread_name_prefix="piphotos-thumb")
        self._inflight_lock = threading.Lock()
        self._inflight: dict[str, threading.Event] = {}

    def thumb_path(self, user_id: str, file_id: int, sha256: str, size: int) -> Path:
        bucket = 256 if int(size) <= 256 else 1024
        safe_uid = "".join(c for c in user_id if c.isalnum() or c in "-_") or "user"
        return self._cache_root / safe_uid / str(bucket) / f"{int(file_id)}_{sha256[:12]}.webp"

    def get_or_generate_thumbnail(
        self,
        *,
        user_id: str,
        file_id: int,
        sha256: str,
        source_path: Path,
        size: int = 256,
        media_type: str = "photo",
    ) -> tuple[Optional[Path], Optional[tuple[int, int]]]:
        """Return `(webp_path, (orig_w, orig_h))` or `(None, None)` when fallback poster should be returned."""
        target = self.thumb_path(user_id, file_id, sha256, size)
        if target.is_file() and target.stat().st_size > 0:
            return target, None

        if media_type == "video" or not is_safe_inline_media(source_path.name):
            return None, None

        key = f"{user_id}:{file_id}:{sha256[:12]}:{256 if size <= 256 else 1024}"
        owner = False
        with self._inflight_lock:
            evt = self._inflight.get(key)
            if evt is None:
                evt = threading.Event()
                self._inflight[key] = evt
                owner = True

        if not owner:
            evt.wait(timeout=15.0)
            if target.is_file():
                return target, None
            return None, None

        try:
            future = self._pool.submit(
                self._render_webp_worker,
                source_path,
                target,
                256 if int(size) <= 256 else 1024,
            )
            dims = future.result(timeout=20.0)
            if target.is_file():
                return target, dims
            return None, None
        except Exception as exc:
            logger.debug("Thumbnail fallback for %s (%s): %s", source_path.name, file_id, exc)
            return None, None
        finally:
            evt.set()
            with self._inflight_lock:
                self._inflight.pop(key, None)

    @staticmethod
    def _render_webp_worker(source_path: Path, target_path: Path, max_dim: int) -> Optional[tuple[int, int]]:
        if not source_path.is_file():
            return None
        target_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = target_path.with_name(f".{target_path.name}.tmp.{os.getpid()}")
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(source_path) as raw_img:
                transposed = ImageOps.exif_transpose(raw_img)
                if transposed is None:
                    transposed = raw_img
                orig_w, orig_h = transposed.size
                if transposed.mode not in ("RGB", "RGBA"):
                    transposed = transposed.convert("RGBA" if "A" in transposed.mode else "RGB")
                transposed.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
                transposed.save(tmp, format="WEBP", quality=82, method=4)
        os.replace(tmp, target_path)
        return (int(orig_w), int(orig_h))

    def invalidate_file(self, user_id: str, file_id: int, sha256: str) -> None:
        for sz in SUPPORTED_THUMB_SIZES:
            p = self.thumb_path(user_id, file_id, sha256, sz)
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)
