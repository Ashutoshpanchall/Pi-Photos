"""User-isolated gallery query, album, favourite, and server-bin repository operations."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
import uuid

from database import Database, FileRow, infer_media_type, infer_mime_type, normalize_sort_ts
from storage import StorageManager


def parse_cursor(raw_cursor: Optional[str]) -> Optional[tuple[int, int]]:
    """Decode keyset cursor formatted as '<sort_ts>:<id>'."""
    if not raw_cursor or ":" not in raw_cursor:
        return None
    ts_str, _, id_str = raw_cursor.partition(":")
    try:
        return (int(ts_str), int(id_str))
    except ValueError:
        return None


def encode_cursor(sort_ts: int, file_id: int) -> str:
    return f"{int(sort_ts)}:{int(file_id)}"


def resolve_user_file_path(
    db: Database,
    storage: StorageManager,
    user_id: str,
    file_row: FileRow,
) -> Optional[Path]:
    """Safely resolve a file's physical path inside `<storage_root>` preserving revoked-device paths."""
    user = db.get_user(user_id)
    if user is None or file_row.user_id != user_id:
        return None
    dev = db.get_device(file_row.device_id, include_revoked=True)
    dev_slug = dev.slug if dev else "unknown"
    folder_dir = storage.folder_dir(
        user.slug,
        dev_slug,
        file_row.folder,
        date_taken=file_row.date_taken,
        organise_by_date=user.organise_by_date,
    )
    candidate = folder_dir / file_row.relative_path
    if candidate.is_file():
        return candidate
    fallback = storage.device_dir(user.slug, dev_slug) / file_row.folder / file_row.relative_path
    if fallback.is_file():
        return fallback
    return None


def update_media_metadata(
    db: Database,
    file_id: int,
    *,
    width: Optional[int] = None,
    height: Optional[int] = None,
    duration_ms: Optional[int] = None,
    mime_type: Optional[str] = None,
    media_type: Optional[str] = None,
    thumb_ready: Optional[bool] = None,
) -> None:
    sets: list[str] = []
    vals: list[object] = []
    if width is not None:
        sets.append("width = ?")
        vals.append(int(width))
    if height is not None:
        sets.append("height = ?")
        vals.append(int(height))
    if duration_ms is not None:
        sets.append("duration_ms = ?")
        vals.append(int(duration_ms))
    if mime_type is not None:
        sets.append("mime_type = ?")
        vals.append(mime_type)
    if media_type is not None:
        sets.append("media_type = ?")
        vals.append(media_type)
    if thumb_ready is not None:
        sets.append("thumb_ready = ?")
        vals.append(1 if thumb_ready else 0)
    if not sets:
        return
    vals.append(int(file_id))
    with db._cursor() as cur:
        cur.execute(f"UPDATE files SET {', '.join(sets)} WHERE id = ?", vals)


def query_gallery_timeline(
    db: Database,
    user_id: str,
    *,
    cursor: Optional[str] = None,
    limit: int = 80,
    media_type: Optional[str] = None,
    filter_mode: str = "all",  # all | favorites | bin
    album_id: Optional[str] = None,
    device_id: Optional[str] = None,
    folder: Optional[str] = None,
    search: Optional[str] = None,
) -> dict[str, Any]:
    """Query strictly user-owned gallery items with keyset `(sort_ts, id)` cursor pagination."""
    clamped_limit = max(1, min(int(limit), 200))
    where: list[str] = ["f.user_id = ?"]
    params: list[object] = [user_id]
    joins: list[str] = [
        "LEFT JOIN devices d ON f.device_id = d.id",
        "LEFT JOIN favorites fav ON fav.user_id = f.user_id AND fav.file_id = f.id",
    ]

    if filter_mode == "bin":
        where.append("f.trashed_at IS NOT NULL")
    else:
        where.append("f.trashed_at IS NULL")
        if filter_mode == "favorites":
            where.append("fav.file_id IS NOT NULL")

    if media_type in ("photo", "video"):
        where.append("f.media_type = ?")
        params.append(media_type)

    if album_id:
        joins.append("JOIN album_items ai ON ai.file_id = f.id")
        where.append("ai.album_id = ?")
        params.append(album_id)
        joins.append("JOIN albums alb ON alb.id = ai.album_id AND alb.user_id = f.user_id")

    if device_id:
        where.append("f.device_id = ?")
        params.append(device_id)

    if folder:
        where.append("f.folder = ?")
        params.append(folder)

    if search and search.strip():
        like = f"%{search.strip()}%"
        where.append("(f.relative_path LIKE ? OR f.folder LIKE ? OR COALESCE(d.name, '') LIKE ?)")
        params.extend([like, like, like])

    count_sql = f"SELECT COUNT(*) FROM files f {' '.join(joins)} WHERE {' AND '.join(where)}"

    parsed_cursor = parse_cursor(cursor)
    page_where = list(where)
    page_params = list(params)
    if parsed_cursor is not None:
        c_ts, c_id = parsed_cursor
        page_where.append("(f.sort_ts < ? OR (f.sort_ts = ? AND f.id < ?))")
        page_params.extend([c_ts, c_ts, c_id])

    query_sql = f"""
        SELECT f.id, f.user_id, f.device_id, f.folder, f.relative_path, f.sha256,
               f.size, f.date_taken, f.uploaded_at, f.media_type, f.mime_type,
               f.width, f.height, f.duration_ms, f.sort_ts, f.thumb_ready,
               f.trashed_at, f.purge_after,
               COALESCE(d.name, 'Paired Device') AS device_name,
               CASE WHEN fav.file_id IS NOT NULL THEN 1 ELSE 0 END AS is_favorite
        FROM files f
        {' '.join(joins)}
        WHERE {' AND '.join(page_where)}
        ORDER BY f.sort_ts DESC, f.id DESC
        LIMIT ?
    """
    page_params.append(clamped_limit + 1)

    with db._cursor() as cur:
        total_count = int(cur.execute(count_sql, params).fetchone()[0])
        cur.execute(query_sql, page_params)
        rows = cur.fetchall()

    has_more = len(rows) > clamped_limit
    slice_rows = rows[:clamped_limit]
    items = [
        {
            "id": int(r["id"]),
            "device_id": str(r["device_id"]),
            "device_name": str(r["device_name"]),
            "folder": str(r["folder"]),
            "filename": str(r["relative_path"]),
            "sha256": str(r["sha256"]),
            "size": int(r["size"]),
            "date_taken": r["date_taken"],
            "uploaded_at": str(r["uploaded_at"]),
            "media_type": str(r["media_type"] or infer_media_type(r["relative_path"])),
            "mime_type": str(r["mime_type"] or infer_mime_type(r["relative_path"])),
            "width": r["width"],
            "height": r["height"],
            "duration_ms": r["duration_ms"],
            "sort_ts": int(r["sort_ts"] or normalize_sort_ts(r["date_taken"], r["uploaded_at"])),
            "thumb_ready": bool(r["thumb_ready"]),
            "trashed_at": r["trashed_at"],
            "purge_after": r["purge_after"],
            "is_favorite": bool(r["is_favorite"]),
        }
        for r in slice_rows
    ]
    next_cursor = encode_cursor(items[-1]["sort_ts"], items[-1]["id"]) if (items and has_more) else None
    return {
        "items": items,
        "next_cursor": next_cursor,
        "has_more": has_more,
        "total_count": total_count,
    }


def list_gallery_facets(db: Database, user_id: str) -> dict[str, Any]:
    with db._cursor() as cur:
        active_total = int(cur.execute("SELECT COUNT(*) FROM files WHERE user_id = ? AND trashed_at IS NULL", (user_id,)).fetchone()[0])
        video_total = int(cur.execute("SELECT COUNT(*) FROM files WHERE user_id = ? AND trashed_at IS NULL AND media_type = 'video'", (user_id,)).fetchone()[0])
        fav_total = int(cur.execute(
            "SELECT COUNT(*) FROM favorites fav JOIN files f ON f.id = fav.file_id "
            "WHERE fav.user_id = ? AND f.user_id = ? AND f.trashed_at IS NULL",
            (user_id, user_id),
        ).fetchone()[0])
        bin_total = int(cur.execute("SELECT COUNT(*) FROM files WHERE user_id = ? AND trashed_at IS NOT NULL", (user_id,)).fetchone()[0])

        folders = [
            str(r[0])
            for r in cur.execute(
                "SELECT DISTINCT folder FROM files WHERE user_id = ? AND trashed_at IS NULL ORDER BY folder",
                (user_id,),
            ).fetchall()
        ]
        devices = [
            {"id": str(r["id"]), "name": str(r["name"]), "revoked": bool(r["revoked_at"])}
            for r in cur.execute(
                "SELECT DISTINCT d.id, d.name, d.revoked_at FROM devices d "
                "JOIN files f ON f.device_id = d.id WHERE f.user_id = ? AND f.trashed_at IS NULL ORDER BY d.name",
                (user_id,),
            ).fetchall()
        ]
    return {
        "counts": {
            "all": active_total,
            "photos": active_total - video_total,
            "videos": video_total,
            "favorites": fav_total,
            "bin": bin_total,
        },
        "folders": folders,
        "devices": devices,
    }


def get_gallery_item_detail(db: Database, user_id: str, file_id: int) -> Optional[dict[str, Any]]:
    with db._cursor() as cur:
        r = cur.execute(
            """
            SELECT f.*, COALESCE(d.name, 'Paired Device') AS device_name,
                   CASE WHEN fav.file_id IS NOT NULL THEN 1 ELSE 0 END AS is_favorite
            FROM files f
            LEFT JOIN devices d ON f.device_id = d.id
            LEFT JOIN favorites fav ON fav.user_id = f.user_id AND fav.file_id = f.id
            WHERE f.id = ? AND f.user_id = ?
            """,
            (file_id, user_id),
        ).fetchone()
        if r is None:
            return None
        album_rows = cur.execute(
            """
            SELECT a.id, a.title FROM albums a
            JOIN album_items ai ON ai.album_id = a.id
            WHERE ai.file_id = ? AND a.user_id = ?
            ORDER BY a.title
            """,
            (file_id, user_id),
        ).fetchall()

    return {
        "id": int(r["id"]),
        "device_id": str(r["device_id"]),
        "device_name": str(r["device_name"]),
        "folder": str(r["folder"]),
        "filename": str(r["relative_path"]),
        "sha256": str(r["sha256"]),
        "size": int(r["size"]),
        "date_taken": r["date_taken"],
        "uploaded_at": str(r["uploaded_at"]),
        "media_type": str(r["media_type"] or infer_media_type(r["relative_path"])),
        "mime_type": str(r["mime_type"] or infer_mime_type(r["relative_path"])),
        "width": r["width"],
        "height": r["height"],
        "duration_ms": r["duration_ms"],
        "sort_ts": int(r["sort_ts"] or normalize_sort_ts(r["date_taken"], r["uploaded_at"])),
        "trashed_at": r["trashed_at"],
        "purge_after": r["purge_after"],
        "is_favorite": bool(r["is_favorite"]),
        "albums": [{"id": str(a["id"]), "title": str(a["title"])} for a in album_rows],
    }


def set_favorite(db: Database, user_id: str, file_id: int, is_fav: bool) -> bool:
    with db._cursor() as cur:
        owned = cur.execute("SELECT 1 FROM files WHERE id = ? AND user_id = ?", (file_id, user_id)).fetchone()
        if owned is None:
            return False
        if is_fav:
            cur.execute(
                "INSERT OR IGNORE INTO favorites (user_id, file_id, created_at) VALUES (?, ?, ?)",
                (user_id, file_id, datetime.now(timezone.utc).isoformat()),
            )
        else:
            cur.execute("DELETE FROM favorites WHERE user_id = ? AND file_id = ?", (user_id, file_id))
    return True


def list_albums(db: Database, user_id: str) -> list[dict[str, Any]]:
    with db._cursor() as cur:
        rows = cur.execute(
            """
            SELECT a.id, a.title, a.cover_file_id, a.created_at, a.updated_at,
                   COUNT(f.id) AS item_count,
                   (SELECT f2.id FROM album_items ai2
                    JOIN files f2 ON f2.id = ai2.file_id
                    WHERE ai2.album_id = a.id AND f2.trashed_at IS NULL
                    ORDER BY f2.sort_ts DESC, f2.id DESC LIMIT 1) AS latest_file_id
            FROM albums a
            LEFT JOIN album_items ai ON ai.album_id = a.id
            LEFT JOIN files f ON f.id = ai.file_id AND f.trashed_at IS NULL
            WHERE a.user_id = ?
            GROUP BY a.id, a.title, a.cover_file_id, a.created_at, a.updated_at
            ORDER BY a.updated_at DESC, a.title ASC
            """,
            (user_id,),
        ).fetchall()
    return [
        {
            "id": str(r["id"]),
            "title": str(r["title"]),
            "cover_file_id": r["cover_file_id"] or r["latest_file_id"],
            "item_count": int(r["item_count"] or 0),
            "created_at": str(r["created_at"]),
            "updated_at": str(r["updated_at"]),
        }
        for r in rows
    ]


def create_album(db: Database, user_id: str, title: str) -> dict[str, Any]:
    clean = " ".join(title.strip().split())
    if not clean or len(clean) > 80:
        raise ValueError("Album title must be between 1 and 80 characters.")
    aid = f"alb_{uuid.uuid4().hex[:12]}"
    now = datetime.now(timezone.utc).isoformat()
    with db._cursor() as cur:
        cur.execute(
            "INSERT INTO albums (id, user_id, title, cover_file_id, created_at, updated_at) VALUES (?, ?, ?, NULL, ?, ?)",
            (aid, user_id, clean, now, now),
        )
    return {"id": aid, "title": clean, "cover_file_id": None, "item_count": 0, "created_at": now, "updated_at": now}


def rename_album(db: Database, user_id: str, album_id: str, title: str) -> Optional[dict[str, Any]]:
    clean = " ".join(title.strip().split())
    if not clean or len(clean) > 80:
        raise ValueError("Album title must be between 1 and 80 characters.")
    now = datetime.now(timezone.utc).isoformat()
    with db._cursor() as cur:
        cur.execute(
            "UPDATE albums SET title = ?, updated_at = ? WHERE id = ? AND user_id = ?",
            (clean, now, album_id, user_id),
        )
        if cur.rowcount == 0:
            return None
    for a in list_albums(db, user_id):
        if a["id"] == album_id:
            return a
    return None


def delete_album(db: Database, user_id: str, album_id: str) -> bool:
    with db._cursor() as cur:
        cur.execute("DELETE FROM albums WHERE id = ? AND user_id = ?", (album_id, user_id))
        return cur.rowcount > 0


def add_album_items(db: Database, user_id: str, album_id: str, file_ids: list[int]) -> int:
    if not file_ids:
        return 0
    now = datetime.now(timezone.utc).isoformat()
    added = 0
    with db._cursor() as cur:
        alb = cur.execute("SELECT 1 FROM albums WHERE id = ? AND user_id = ?", (album_id, user_id)).fetchone()
        if alb is None:
            raise LookupError("Album not found.")
        for fid in file_ids:
            owned = cur.execute("SELECT 1 FROM files WHERE id = ? AND user_id = ? AND trashed_at IS NULL", (int(fid), user_id)).fetchone()
            if owned is None:
                continue
            cur.execute(
                "INSERT OR IGNORE INTO album_items (album_id, file_id, added_at) VALUES (?, ?, ?)",
                (album_id, int(fid), now),
            )
            added += cur.rowcount
        cur.execute("UPDATE albums SET updated_at = ? WHERE id = ?", (now, album_id))
    return added


def remove_album_item(db: Database, user_id: str, album_id: str, file_id: int) -> bool:
    now = datetime.now(timezone.utc).isoformat()
    with db._cursor() as cur:
        alb = cur.execute("SELECT 1 FROM albums WHERE id = ? AND user_id = ?", (album_id, user_id)).fetchone()
        if alb is None:
            return False
        cur.execute("DELETE FROM album_items WHERE album_id = ? AND file_id = ?", (album_id, int(file_id)))
        changed = cur.rowcount > 0
        if changed:
            cur.execute("UPDATE albums SET updated_at = ? WHERE id = ?", (now, album_id))
        return changed


def move_files_to_bin(db: Database, user_id: str, file_ids: list[int], retention_days: int = 30) -> int:
    if not file_ids:
        return 0
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    purge_iso = (now_dt + timedelta(days=max(1, retention_days))).isoformat()
    placeholders = ",".join("?" for _ in file_ids)
    with db._cursor() as cur:
        cur.execute(
            f"UPDATE files SET trashed_at = ?, purge_after = ? "
            f"WHERE user_id = ? AND trashed_at IS NULL AND id IN ({placeholders})",
            [now_iso, purge_iso, user_id, *[int(fid) for fid in file_ids]],
        )
        return cur.rowcount


def restore_files_from_bin(db: Database, user_id: str, file_ids: list[int]) -> int:
    if not file_ids:
        return 0
    placeholders = ",".join("?" for _ in file_ids)
    with db._cursor() as cur:
        cur.execute(
            f"UPDATE files SET trashed_at = NULL, purge_after = NULL "
            f"WHERE user_id = ? AND trashed_at IS NOT NULL AND id IN ({placeholders})",
            [user_id, *[int(fid) for fid in file_ids]],
        )
        return cur.rowcount


def purge_files_permanently(
    db: Database,
    storage: StorageManager,
    user_id: str,
    file_ids: list[int],
) -> dict[str, Any]:
    """Permanently delete user-owned server backup files from DB and disk (leaving phone originals untouched)."""
    if not file_ids:
        return {"deleted_count": 0, "reclaimed_bytes": 0}
    placeholders = ",".join("?" for _ in file_ids)
    storage_root = storage.root.resolve()
    removed_rows: list[FileRow] = []

    with db._cursor() as cur:
        rows = cur.execute(
            f"SELECT * FROM files WHERE user_id = ? AND id IN ({placeholders})",
            [user_id, *[int(fid) for fid in file_ids]],
        ).fetchall()
        for r in rows:
            removed_rows.append(
                FileRow(
                    r["id"], r["user_id"], r["device_id"], r["folder"],
                    r["relative_path"], r["sha256"], r["size"], r["date_taken"], r["uploaded_at"],
                )
            )
        if not removed_rows:
            return {"deleted_count": 0, "reclaimed_bytes": 0}

        del_ids = [row.id for row in removed_rows]
        del_ph = ",".join("?" for _ in del_ids)
        cur.execute(f"DELETE FROM favorites WHERE file_id IN ({del_ph})", del_ids)
        cur.execute(f"DELETE FROM album_items WHERE file_id IN ({del_ph})", del_ids)
        cur.execute(f"DELETE FROM files WHERE user_id = ? AND id IN ({del_ph})", [user_id, *del_ids])

    reclaimed = 0
    for frow in removed_rows:
        disk_path = resolve_user_file_path(db, storage, user_id, frow)
        if disk_path is None:
            continue
        try:
            resolved = disk_path.resolve()
            if not resolved.is_relative_to(storage_root):
                continue
            reclaimed += int(resolved.stat().st_size)
            resolved.unlink(missing_ok=True)
        except OSError:
            pass
        reclaimed = max(reclaimed, int(frow.size))

    return {"deleted_count": len(removed_rows), "reclaimed_bytes": reclaimed}
