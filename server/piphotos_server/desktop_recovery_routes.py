"""Desktop loopback routes for PC media import, authorized library ZIP export, and full vault recovery."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import Depends, FastAPI, HTTPException, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from database import Database
from storage import StorageManager

from .backup import create_database_backup, verify_database_file
from .recovery import (
    DesktopImportManager,
    RecoveryError,
    create_full_vault_backup,
    export_library_archive,
    restore_vault_backup,
    verify_vault_backup,
)
from .runtime import EmbeddedServerRuntime


class ImportStartRequest(BaseModel):
    file_paths: list[str] = Field(default_factory=list)
    folder_paths: list[str] = Field(default_factory=list)
    target_folder: str = "imports"


class LibraryExportRequest(BaseModel):
    file_ids: Optional[list[int]] = None
    dest_zip: Optional[str] = None


class VaultExportRequest(BaseModel):
    dest_dir: str
    include_identity: bool = True


class VaultVerifyRestoreRequest(BaseModel):
    backup_dir: str
    target_storage_dir: Optional[str] = None


def register_desktop_recovery_routes(
    app: FastAPI,
    runtime: EmbeddedServerRuntime,
    *,
    with_db: Callable[[Callable[[Database], Any]], Any],
    require_session: Callable[..., Any],
    require_owner: Callable[..., Any],
) -> DesktopImportManager:
    """Register PC import, authorized ZIP export, and vault backup/restore routes."""
    import_mgr = DesktopImportManager(runtime)
    app.state.import_manager = import_mgr

    def _storage_for_state() -> StorageManager:
        ctx = runtime.runtime_context
        if ctx is not None and ctx.storage is not None:
            return ctx.storage
        return StorageManager(runtime.paths.storage_dir, allow_missing=True)

    # -- PC Import --

    @app.post("/desktop/api/import/start")
    async def desktop_import_start(
        req: ImportStartRequest,
        sess: Any = Depends(require_session),
    ) -> dict[str, Any]:
        if not req.file_paths and not req.folder_paths:
            raise HTTPException(status_code=400, detail={"error": "no_sources", "message": "Select at least one file or folder to import."})
        try:
            return import_mgr.import_paths(
                user_id=sess.user_id,
                file_paths=req.file_paths,
                folder_paths=req.folder_paths,
                target_folder=req.target_folder,
            )
        except RecoveryError as exc:
            status = 507 if exc.code in ("quota_exceeded", "allocation_full", "disk_full") else (503 if exc.code == "storage_offline" else 400)
            raise HTTPException(status_code=status, detail={"error": exc.code, "message": exc.message, **exc.details}) from exc

    @app.get("/desktop/api/import/status")
    async def desktop_import_status(sess: Any = Depends(require_session)) -> dict[str, Any]:
        return import_mgr.status()

    @app.post("/desktop/api/import/cancel")
    async def desktop_import_cancel(sess: Any = Depends(require_session)) -> dict[str, Any]:
        return import_mgr.cancel()

    # -- Authorized Library ZIP Export (User-Isolated) --

    @app.post("/desktop/api/export/library-zip")
    async def desktop_export_library_zip(
        req: LibraryExportRequest,
        sess: Any = Depends(require_session),
    ) -> Any:
        storage_mgr = _storage_for_state()
        out_path = (
            Path(req.dest_zip).expanduser()
            if req.dest_zip
            else runtime.paths.data_dir / "cache" / f"piphotos-library-{sess.user_id}.zip"
        )

        def _do(db: Database) -> dict[str, Any]:
            return export_library_archive(db, storage_mgr, sess.user_id, out_path, file_ids=req.file_ids)

        try:
            info = with_db(_do)
        except RecoveryError as exc:
            raise HTTPException(status_code=400, detail={"error": exc.code, "message": exc.message}) from exc

        if req.dest_zip:
            return info
        return FileResponse(
            path=str(out_path),
            media_type="application/zip",
            filename=out_path.name,
        )

    # -- Owner Vault Recovery (DB Snapshot, Full Vault Backup, Verify, Safe Restore) --

    @app.post("/desktop/api/recovery/db-backup")
    async def desktop_db_backup(sess: Any = Depends(require_owner)) -> dict[str, Any]:
        if not runtime.paths.db_path.is_file():
            raise HTTPException(status_code=409, detail={"error": "not_configured", "message": "Database does not exist yet."})
        snap = create_database_backup(runtime.paths.db_path, runtime.paths.data_dir / "backups")
        return {"backup_path": str(snap), "valid": verify_database_file(snap)}

    @app.post("/desktop/api/recovery/vault-export")
    async def desktop_vault_export(
        req: VaultExportRequest,
        sess: Any = Depends(require_owner),
    ) -> dict[str, Any]:
        try:
            return create_full_vault_backup(runtime, req.dest_dir, include_identity=req.include_identity)
        except RecoveryError as exc:
            raise HTTPException(status_code=400, detail={"error": exc.code, "message": exc.message, **exc.details}) from exc

    @app.post("/desktop/api/recovery/vault-verify")
    async def desktop_vault_verify(
        req: VaultVerifyRestoreRequest,
        sess: Any = Depends(require_owner),
    ) -> dict[str, Any]:
        res = verify_vault_backup(req.backup_dir)
        if not res.get("valid"):
            raise HTTPException(status_code=400, detail=res)
        return res

    @app.post("/desktop/api/recovery/vault-restore")
    async def desktop_vault_restore(
        req: VaultVerifyRestoreRequest,
        response: Response,
        sess: Any = Depends(require_owner),
    ) -> dict[str, Any]:
        try:
            res = restore_vault_backup(
                req.backup_dir,
                runtime,
                target_storage_dir=req.target_storage_dir,
            )
            runtime.record_activity("recovery", "Restored verified vault backup")

            # Rotate all sessions so restored DB owner_id takes effect immediately
            app.state.session_store.revoke_all()
            restored_uid = sess.user_id
            restored_name = sess.user_name

            def _owner_info(db: Database) -> tuple[str, str]:
                for u in db.list_users():
                    if u.role == "owner" and u.status == "active":
                        return (u.id, u.display_name or u.name)
                return (sess.user_id, sess.user_name)

            try:
                restored_uid, restored_name = with_db(_owner_info)
            except Exception:
                pass

            new_sess = app.state.session_store.create(
                user_id=restored_uid,
                role="owner",
                user_name=restored_name,
            )
            response.set_cookie(
                key="piphotos_desktop_session",
                value=new_sess.session_id,
                httponly=True,
                samesite="strict",
                secure=False,
                path="/",
                max_age=12 * 3600,
            )
            return {
                **res,
                "user_id": restored_uid,
                "csrf_token": new_sess.csrf_token,
            }
        except RecoveryError as exc:
            raise HTTPException(status_code=400, detail={"error": exc.code, "message": exc.message, **exc.details}) from exc

    return import_mgr
