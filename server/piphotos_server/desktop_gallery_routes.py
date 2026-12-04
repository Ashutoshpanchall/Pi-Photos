"""User-isolated gallery timeline, thumbnail, streaming media viewer, albums, favourites, and server-bin routes."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from database import Database, infer_media_type, infer_mime_type
from storage import StorageManager

from .gallery_store import (
    add_album_items,
    create_album,
    delete_album,
    get_gallery_item_detail,
    list_albums,
    list_gallery_facets,
    move_files_to_bin,
    purge_files_permanently,
    query_gallery_timeline,
    remove_album_item,
    rename_album,
    resolve_user_file_path,
    restore_files_from_bin,
    set_favorite,
    update_media_metadata,
)
from .media_engine import MediaEngine, build_placeholder_svg, is_safe_inline_media
from .runtime import EmbeddedServerRuntime


STREAM_CHUNK_BYTES = 65536


class AlbumCreateRequest(BaseModel):
    title: str


class AlbumUpdateRequest(BaseModel):
    title: str


class AlbumItemsRequest(BaseModel):
    file_ids: list[int] = Field(default_factory=list)


class FileBatchRequest(BaseModel):
    file_ids: list[int] = Field(default_factory=list)


def _iter_file_range(path: Path, start: int, length: int):
    remaining = length
    with open(path, "rb") as f:
        f.seek(start)
        while remaining > 0:
            chunk = f.read(min(STREAM_CHUNK_BYTES, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


def register_desktop_gallery_routes(
    app: FastAPI,
    runtime: EmbeddedServerRuntime,
    *,
    with_db: Callable[[Callable[[Database], Any]], Any],
    require_session: Callable[..., Any],
) -> MediaEngine:
    """Register user-isolated desktop gallery, media, album, favourite, and bin routes."""
    media_engine = MediaEngine(runtime.paths.data_dir / "cache")
    app.state.media_engine = media_engine

    def _storage_for_state() -> StorageManager:
        ctx = runtime.runtime_context
        if ctx is not None and ctx.storage is not None:
            return ctx.storage
        return StorageManager(runtime.paths.storage_dir, allow_missing=True)

    # -- Gallery Timeline & Facets --

    @app.get("/desktop/api/gallery/timeline")
    async def gallery_timeline(
        cursor: Optional[str] = None,
        limit: int = Query(80, ge=1, le=200),
        media_type: Optional[str] = None,
        filter: str = Query("all"),
        album_id: Optional[str] = None,
        device_id: Optional[str] = None,
        folder: Optional[str] = None,
        q: Optional[str] = None,
        sess: Any = Depends(require_session),
    ) -> dict[str, Any]:
        filter_mode = filter if filter in ("all", "favorites", "bin") else "all"

        def _query(db: Database) -> dict[str, Any]:
            result = query_gallery_timeline(
                db,
                sess.user_id,
                cursor=cursor,
                limit=limit,
                media_type=media_type if media_type in ("photo", "video") else None,
                filter_mode=filter_mode,
                album_id=album_id or None,
                device_id=device_id or None,
                folder=folder or None,
                search=q or None,
            )
            result["facets"] = list_gallery_facets(db, sess.user_id)
            return result

        return with_db(_query)

    @app.get("/desktop/api/gallery/media/{file_id}")
    async def gallery_item_detail(
        file_id: int,
        sess: Any = Depends(require_session),
    ) -> dict[str, Any]:
        def _fetch(db: Database) -> dict[str, Any]:
            detail = get_gallery_item_detail(db, sess.user_id, file_id)
            if detail is None:
                raise HTTPException(status_code=404, detail={"error": "not_found", "message": "Media item not found."})
            return detail

        return with_db(_fetch)

    @app.get("/desktop/api/gallery/media/{file_id}/thumb")
    async def gallery_media_thumb(
        file_id: int,
        size: int = Query(256),
        sess: Any = Depends(require_session),
    ) -> Response:
        target_size = 256 if size <= 256 else 1024
        storage_mgr = _storage_for_state()

        def _lookup(db: Database) -> tuple[Any, Optional[Path]]:
            row = db.get_file(file_id)
            if row is None or row.user_id != sess.user_id:
                raise HTTPException(status_code=404, detail={"error": "not_found", "message": "Media item not found."})
            fpath = resolve_user_file_path(db, storage_mgr, sess.user_id, row)
            return row, fpath

        file_row, source_path = with_db(_lookup)
        mtype = infer_media_type(file_row.relative_path)
        if source_path is None:
            svg = build_placeholder_svg("OFFLINE", is_video=(mtype == "video"))
            return Response(content=svg, media_type="image/svg+xml", headers={"X-Thumb-Fallback": "1"})

        thumb_path, dims = await run_in_threadpool(
            media_engine.get_or_generate_thumbnail,
            user_id=sess.user_id,
            file_id=file_row.id,
            sha256=file_row.sha256,
            source_path=source_path,
            size=target_size,
            media_type=mtype,
        )
        if dims is not None:
            w, h = dims
            try:
                with_db(lambda db: update_media_metadata(db, file_row.id, width=w, height=h, thumb_ready=True))
            except Exception:
                pass

        if thumb_path is not None and thumb_path.is_file():
            return FileResponse(path=str(thumb_path), media_type="image/webp")

        ext_label = Path(file_row.relative_path).suffix.lstrip(".") or ("VIDEO" if mtype == "video" else "FILE")
        svg = build_placeholder_svg(ext_label, is_video=(mtype == "video"))
        return Response(content=svg, media_type="image/svg+xml", headers={"X-Thumb-Fallback": "1"})

    @app.get("/desktop/api/gallery/media/{file_id}/content")
    async def gallery_media_content(
        file_id: int,
        request: Request,
        download: bool = Query(False),
        sess: Any = Depends(require_session),
    ) -> Response:
        storage_mgr = _storage_for_state()

        def _lookup(db: Database) -> tuple[Any, Optional[Path]]:
            row = db.get_file(file_id)
            if row is None or row.user_id != sess.user_id:
                raise HTTPException(status_code=404, detail={"error": "not_found", "message": "Media item not found."})
            fpath = resolve_user_file_path(db, storage_mgr, sess.user_id, row)
            return row, fpath

        file_row, file_path = with_db(_lookup)
        if file_path is None or not file_path.is_file():
            raise HTTPException(status_code=404, detail={"error": "file_missing", "message": "Media file missing or storage volume offline."})

        mime = infer_mime_type(file_row.relative_path)
        safe_inline = is_safe_inline_media(file_row.relative_path, mime)
        safe_name = file_row.relative_path.replace('"', "").replace("\r", "").replace("\n", "")

        headers: dict[str, str] = {"Accept-Ranges": "bytes"}
        if download or not safe_inline:
            media_type = "application/octet-stream" if not safe_inline else mime
            headers["Content-Disposition"] = f'attachment; filename="{safe_name}"'
        else:
            media_type = mime

        file_size = int(file_path.stat().st_size)
        range_header = request.headers.get("Range")
        if range_header and range_header.startswith("bytes="):
            byte_range = range_header.split("bytes=", 1)[1].strip()
            start_s, _, end_s = byte_range.partition("-")
            try:
                start = int(start_s) if start_s else 0
                end = int(end_s) if end_s else file_size - 1
            except ValueError as exc:
                raise HTTPException(status_code=416, detail={"error": "invalid_range"}) from exc
            if file_size == 0 or start < 0 or end >= file_size or start > end:
                return Response(status_code=416, headers={"Content-Range": f"bytes */{file_size}"})
            length = end - start + 1
            headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
            headers["Content-Length"] = str(length)
            return StreamingResponse(
                _iter_file_range(file_path, start, length),
                status_code=206,
                media_type=media_type,
                headers=headers,
            )

        headers["Content-Length"] = str(file_size)
        return StreamingResponse(
            _iter_file_range(file_path, 0, file_size),
            status_code=200,
            media_type=media_type,
            headers=headers,
        )

    # -- Favourites (Server-backed, per-user) --

    @app.post("/desktop/api/gallery/favorites/{file_id}")
    async def add_favorite(file_id: int, sess: Any = Depends(require_session)) -> dict[str, Any]:
        ok = with_db(lambda db: set_favorite(db, sess.user_id, file_id, True))
        if not ok:
            raise HTTPException(status_code=404, detail={"error": "not_found", "message": "Media item not found."})
        return {"file_id": file_id, "is_favorite": True}

    @app.delete("/desktop/api/gallery/favorites/{file_id}")
    async def remove_favorite(file_id: int, sess: Any = Depends(require_session)) -> dict[str, Any]:
        ok = with_db(lambda db: set_favorite(db, sess.user_id, file_id, False))
        if not ok:
            raise HTTPException(status_code=404, detail={"error": "not_found", "message": "Media item not found."})
        return {"file_id": file_id, "is_favorite": False}

    # -- Albums (Server-backed, per-user) --

    @app.get("/desktop/api/gallery/albums")
    async def get_albums(sess: Any = Depends(require_session)) -> dict[str, Any]:
        return {"albums": with_db(lambda db: list_albums(db, sess.user_id))}

    @app.post("/desktop/api/gallery/albums")
    async def post_album(req: AlbumCreateRequest, sess: Any = Depends(require_session)) -> dict[str, Any]:
        try:
            album = with_db(lambda db: create_album(db, sess.user_id, req.title))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"error": "invalid_title", "message": str(exc)}) from exc
        return {"album": album}

    @app.patch("/desktop/api/gallery/albums/{album_id}")
    async def patch_album(album_id: str, req: AlbumUpdateRequest, sess: Any = Depends(require_session)) -> dict[str, Any]:
        try:
            album = with_db(lambda db: rename_album(db, sess.user_id, album_id, req.title))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"error": "invalid_title", "message": str(exc)}) from exc
        if album is None:
            raise HTTPException(status_code=404, detail={"error": "not_found", "message": "Album not found."})
        return {"album": album}

    @app.delete("/desktop/api/gallery/albums/{album_id}")
    async def del_album(album_id: str, sess: Any = Depends(require_session)) -> dict[str, Any]:
        deleted = with_db(lambda db: delete_album(db, sess.user_id, album_id))
        if not deleted:
            raise HTTPException(status_code=404, detail={"error": "not_found", "message": "Album not found."})
        return {"deleted": True, "album_id": album_id}

    @app.post("/desktop/api/gallery/albums/{album_id}/items")
    async def post_album_items(album_id: str, req: AlbumItemsRequest, sess: Any = Depends(require_session)) -> dict[str, Any]:
        try:
            added = with_db(lambda db: add_album_items(db, sess.user_id, album_id, req.file_ids))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail={"error": "not_found", "message": str(exc)}) from exc
        return {"album_id": album_id, "added_count": added}

    @app.delete("/desktop/api/gallery/albums/{album_id}/items/{file_id}")
    async def del_album_item(album_id: str, file_id: int, sess: Any = Depends(require_session)) -> dict[str, Any]:
        removed = with_db(lambda db: remove_album_item(db, sess.user_id, album_id, file_id))
        if not removed:
            raise HTTPException(status_code=404, detail={"error": "not_found", "message": "Album item not found."})
        return {"removed": True, "album_id": album_id, "file_id": file_id}

    # -- Server Bin (Soft Delete / Restore / Permanent Server Delete — phone originals untouched) --

    @app.post("/desktop/api/gallery/bin/move")
    async def bin_move(req: FileBatchRequest, sess: Any = Depends(require_session)) -> dict[str, Any]:
        count = with_db(lambda db: move_files_to_bin(db, sess.user_id, req.file_ids))
        return {"moved_count": count, "server_only": True}

    @app.post("/desktop/api/gallery/bin/restore")
    async def bin_restore(req: FileBatchRequest, sess: Any = Depends(require_session)) -> dict[str, Any]:
        count = with_db(lambda db: restore_files_from_bin(db, sess.user_id, req.file_ids))
        return {"restored_count": count}

    @app.post("/desktop/api/gallery/bin/purge")
    async def bin_purge(req: FileBatchRequest, sess: Any = Depends(require_session)) -> dict[str, Any]:
        storage_mgr = _storage_for_state()

        def _purge(db: Database) -> dict[str, Any]:
            rows = [db.get_file(int(fid)) for fid in req.file_ids]
            res = purge_files_permanently(db, storage_mgr, sess.user_id, req.file_ids)
            for row in rows:
                if row is not None and row.user_id == sess.user_id:
                    media_engine.invalidate_file(sess.user_id, row.id, row.sha256)
            return res

        return with_db(_purge)

    return media_engine
