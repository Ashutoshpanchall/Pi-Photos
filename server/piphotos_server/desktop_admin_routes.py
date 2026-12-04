"""Desktop control routes for storage truth, cleanup, safe migration, and user/role governance."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import threading
from typing import Any, Callable, Optional

from fastapi import Depends, FastAPI, HTTPException, Query
from pydantic import BaseModel

from auth import generate_invite_code, hash_token
from database import Database
from storage import StorageManager, slugify
from tls_cert import get_cert_fingerprint, select_preferred_lan_ip

from .runtime import EmbeddedServerRuntime
from .storage_truth import (
    MigrationError,
    StorageMigrationManager,
    compute_storage_truth_summary,
)


DEFAULT_MEMBER_QUOTA_BYTES = 50 * 1024 * 1024 * 1024


class DesktopAllocationRequest(BaseModel):
    allocation_bytes: int
    force: bool = False


class CleanupPartialsRequest(BaseModel):
    max_age_seconds: float = 86400.0


class MigrationPreflightRequest(BaseModel):
    target_dir: str


class MigrationStartRequest(BaseModel):
    target_dir: str
    run_sync: bool = True


class DesktopCreateUserRequest(BaseModel):
    display_name: str
    role: str = "member"
    quota_bytes: Optional[int] = None
    unlimited: bool = False


class DesktopUpdateUserRequest(BaseModel):
    display_name: Optional[str] = None
    role: Optional[str] = None
    quota_bytes: Optional[int] = None
    unlimited: Optional[bool] = None
    status: Optional[str] = None
    organise_by_date: Optional[bool] = None
    force: bool = False


def register_desktop_admin_routes(
    app: FastAPI,
    runtime: EmbeddedServerRuntime,
    *,
    with_db: Callable[[Callable[[Database], Any]], Any],
    require_owner: Callable[..., Any],
    read_config: Callable[[Any], dict[str, Any]],
    save_config_updates: Callable[[Any, dict[str, Any]], dict[str, Any]],
    qr_svg_fn: Callable[[str], str],
    migration_manager: Optional[StorageMigrationManager] = None,
) -> StorageMigrationManager:
    """Register Phase 3 Storage Truth, Migration, and User Management routes on the loopback Desktop FastAPI app."""
    mig_mgr = migration_manager or StorageMigrationManager(runtime.paths.data_dir)
    app.state.migration_manager = mig_mgr
    bg_lock = threading.Lock()
    bg_thread: dict[str, Optional[threading.Thread]] = {"thread": None}

    def _storage_for_state() -> StorageManager:
        ctx = runtime.runtime_context
        if ctx is not None and ctx.storage is not None:
            return ctx.storage
        return StorageManager(runtime.paths.storage_dir, allow_missing=True)

    # -- Storage Truth & Allocation --

    @app.get("/desktop/api/storage/summary")
    async def desktop_storage_summary(
        check_writable: bool = True,
        sess: Any = Depends(require_owner),
    ) -> dict[str, Any]:
        cfg = read_config(runtime.paths)
        ctx = runtime.runtime_context
        storage_mgr = _storage_for_state()
        ledger = ctx.reservation_ledger if ctx is not None else None

        def _build(db: Database) -> dict[str, Any]:
            summary = compute_storage_truth_summary(
                db,
                storage_mgr,
                cfg,
                ledger=ledger,
                check_writable=check_writable,
            )
            summary["migration"] = mig_mgr.status()
            return summary

        return with_db(_build)

    @app.post("/desktop/api/storage/allocation")
    async def desktop_set_allocation(
        req: DesktopAllocationRequest,
        sess: Any = Depends(require_owner),
    ) -> dict[str, Any]:
        if req.allocation_bytes <= 0:
            raise HTTPException(status_code=400, detail={"error": "invalid_allocation", "message": "Allocation must be positive."})

        def _update(db: Database) -> dict[str, Any]:
            used = int(db.total_storage_used())
            if req.allocation_bytes < used and not req.force:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "error": "below_usage",
                        "message": f"Requested capacity ({req.allocation_bytes} B) is below committed usage ({used} B).",
                        "used_bytes": used,
                    },
                )
            cfg = save_config_updates(runtime.paths, {"node_allocation_bytes": int(req.allocation_bytes)})
            ctx = runtime.runtime_context
            if ctx is not None:
                ctx.config["node_allocation_bytes"] = int(req.allocation_bytes)
            db.audit(sess.user_id, "storage_allocation", str(req.allocation_bytes), f"Set vault capacity to {req.allocation_bytes} bytes")
            runtime.record_activity("storage", f"Updated vault allocation limit ({req.allocation_bytes} B)")
            storage_mgr = _storage_for_state()
            ledger = ctx.reservation_ledger if ctx is not None else None
            return compute_storage_truth_summary(db, storage_mgr, cfg, ledger=ledger, check_writable=False)

        return with_db(_update)

    @app.post("/desktop/api/storage/cleanup-partials")
    async def desktop_cleanup_partials(
        req: CleanupPartialsRequest,
        sess: Any = Depends(require_owner),
    ) -> dict[str, Any]:
        ctx = runtime.runtime_context
        storage_mgr = _storage_for_state()
        active_keys = set(ctx.active_uploads) if ctx is not None else set()
        result = storage_mgr.cleanup_stale_partials(
            max_age_seconds=max(0.0, float(req.max_age_seconds)),
            active_keys=active_keys,
        )

        removed_hashes = result.get("removed_hashes", [])
        if removed_hashes and runtime.is_configured:
            def _clean_db(db: Database) -> None:
                placeholders = ",".join("?" for _ in removed_hashes)
                with db._cursor() as cur:
                    cur.execute(f"DELETE FROM partial_uploads WHERE sha256 IN ({placeholders})", removed_hashes)
                db.audit(
                    sess.user_id,
                    "cleanup_partials",
                    None,
                    f"Removed {result['removed_count']} stale .part files ({result['reclaimed_bytes']} B)",
                )

            with_db(_clean_db)
        return result

    # -- Safe Storage Migration --

    @app.post("/desktop/api/storage/migrate/preflight")
    async def desktop_migrate_preflight(
        req: MigrationPreflightRequest,
        sess: Any = Depends(require_owner),
    ) -> dict[str, Any]:
        def _pf(db: Database) -> dict[str, Any]:
            return mig_mgr.preflight(runtime.paths.storage_dir, req.target_dir, db=db)

        try:
            return with_db(_pf) if runtime.is_configured else mig_mgr.preflight(runtime.paths.storage_dir, req.target_dir)
        except MigrationError as exc:
            raise HTTPException(
                status_code=400,
                detail={"error": exc.code, "message": exc.message, **exc.details},
            ) from exc

    @app.post("/desktop/api/storage/migrate/start")
    async def desktop_migrate_start(
        req: MigrationStartRequest,
        sess: Any = Depends(require_owner),
    ) -> dict[str, Any]:
        with bg_lock:
            existing = bg_thread["thread"]
            if existing is not None and existing.is_alive():
                raise HTTPException(
                    status_code=409,
                    detail={"error": "migration_in_progress", "message": "A storage migration is already running."},
                )
            if not req.run_sync:
                def _worker() -> None:
                    try:
                        mig_mgr.migrate(runtime, req.target_dir)
                    except Exception:
                        pass

                t = threading.Thread(target=_worker, name="piphotos-storage-migration", daemon=True)
                bg_thread["thread"] = t
                t.start()
                return {"started": True, "status": mig_mgr.status()}

        try:
            res = mig_mgr.migrate(runtime, req.target_dir)
            return {"started": True, "completed": True, "result": res, "status": mig_mgr.status()}
        except MigrationError as exc:
            raise HTTPException(
                status_code=409 if exc.code == "migration_in_progress" else 400,
                detail={"error": exc.code, "message": exc.message, "rolled_back": exc.rolled_back, **exc.details},
            ) from exc

    @app.get("/desktop/api/storage/migrate/status")
    async def desktop_migrate_status(sess: Any = Depends(require_owner)) -> dict[str, Any]:
        return mig_mgr.status()

    # -- Users, Roles, Invites & Privacy Isolation Admin --

    @app.get("/desktop/api/admin/users")
    async def desktop_list_users(sess: Any = Depends(require_owner)) -> dict[str, Any]:
        def _list(db: Database) -> dict[str, Any]:
            users = []
            for u in db.list_users():
                devs = db.list_user_devices(u.id)
                users.append({
                    "id": u.id,
                    "name": u.display_name or u.name,
                    "display_name": u.display_name or u.name,
                    "slug": u.slug,
                    "role": u.role,
                    "status": u.status,
                    "quota_bytes": int(u.quota_bytes),
                    "used_bytes": int(db.user_storage_used(u.id)),
                    "file_count": int(db.user_file_count(u.id)),
                    "device_count": len(devs),
                    "last_seen_at": db.get_user_last_seen(u.id),
                    "organise_by_date": bool(u.organise_by_date),
                    "scheduled_purge_at": u.scheduled_purge_at,
                    "created_at": u.created_at,
                    "devices": devs,
                })
            return {"users": users}

        return with_db(_list)

    @app.post("/desktop/api/admin/users")
    async def desktop_create_user(
        req: DesktopCreateUserRequest,
        sess: Any = Depends(require_owner),
    ) -> dict[str, Any]:
        clean_name = " ".join(req.display_name.strip().split())
        if not clean_name or len(clean_name) > 64:
            raise HTTPException(status_code=400, detail={"error": "invalid_name", "message": "Display name must be between 1 and 64 characters."})
        if req.role not in ("member", "owner"):
            raise HTTPException(status_code=400, detail={"error": "invalid_role", "message": "Role must be 'member' or 'owner'."})

        cfg = read_config(runtime.paths)
        if req.unlimited:
            effective_quota = 0
        elif req.quota_bytes is not None:
            effective_quota = max(0, int(req.quota_bytes))
        else:
            effective_quota = int(cfg.get("default_quota") or DEFAULT_MEMBER_QUOTA_BYTES)

        selected_ip, _ = select_preferred_lan_ip(cfg.get("preferred_lan_ip"))
        port = int(cfg.get("port") or runtime.status().port or 8443)
        fp = runtime.tls_fingerprint or (get_cert_fingerprint(runtime.paths.cert_path) if runtime.paths.cert_path.is_file() else "")

        def _create(db: Database) -> dict[str, Any]:
            base_slug = slugify(clean_name)
            slug = base_slug
            suffix = 2
            while db.get_user_by_slug(slug) is not None:
                slug = f"{base_slug}-{suffix}"
                suffix += 1
            new_user = db.create_user(
                name=clean_name,
                role=req.role,
                quota_bytes=effective_quota,
                display_name=clean_name,
                slug=slug,
                status="active",
            )
            code = generate_invite_code(8)
            expires_at = (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()
            db.create_invite(
                new_user.id,
                hash_token(code),
                created_by=sess.user_id,
                expires_at=expires_at,
                role=req.role,
                quota_bytes=effective_quota,
            )
            db.audit(sess.user_id, "create_user", new_user.id, f"Created user '{clean_name}' ({req.role})")
            runtime.record_activity("user", f"Added user '{clean_name}' ({req.role})")
            qr_payload = f"piphotos://pair?host={selected_ip}&port={port}&tls_fp={fp}&code={code}"
            return {
                "user": {
                    "id": new_user.id,
                    "display_name": new_user.display_name or new_user.name,
                    "slug": new_user.slug,
                    "role": new_user.role,
                    "status": new_user.status,
                    "quota_bytes": new_user.quota_bytes,
                },
                "invite_code": code,
                "expires_at": expires_at,
                "qr_payload": qr_payload,
                "qr_svg": qr_svg_fn(qr_payload),
            }

        return with_db(_create)

    @app.post("/desktop/api/admin/users/{user_id}/invite")
    async def desktop_reissue_invite(
        user_id: str,
        sess: Any = Depends(require_owner),
    ) -> dict[str, Any]:
        cfg = read_config(runtime.paths)
        selected_ip, _ = select_preferred_lan_ip(cfg.get("preferred_lan_ip"))
        port = int(cfg.get("port") or runtime.status().port or 8443)
        fp = runtime.tls_fingerprint or (get_cert_fingerprint(runtime.paths.cert_path) if runtime.paths.cert_path.is_file() else "")

        def _issue(db: Database) -> dict[str, Any]:
            target = db.get_user(user_id)
            if target is None:
                raise HTTPException(status_code=404, detail={"error": "not_found", "message": "User not found."})
            if not target.is_active or target.status in ("disabled", "pending_deletion"):
                raise HTTPException(status_code=400, detail={"error": "user_disabled", "message": "Cannot issue invite for disabled user."})
            db.invalidate_user_invites(user_id)
            code = generate_invite_code(8)
            expires_at = (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()
            db.create_invite(
                user_id,
                hash_token(code),
                created_by=sess.user_id,
                expires_at=expires_at,
                role=target.role,
                quota_bytes=target.quota_bytes,
            )
            db.audit(sess.user_id, "reissue_invite", user_id, f"Issued new 24h invite for '{target.display_name or target.name}'")
            qr_payload = f"piphotos://pair?host={selected_ip}&port={port}&tls_fp={fp}&code={code}"
            return {
                "invite_code": code,
                "expires_at": expires_at,
                "qr_payload": qr_payload,
                "qr_svg": qr_svg_fn(qr_payload),
            }

        return with_db(_issue)

    @app.patch("/desktop/api/admin/users/{user_id}")
    async def desktop_update_user(
        user_id: str,
        req: DesktopUpdateUserRequest,
        sess: Any = Depends(require_owner),
    ) -> dict[str, Any]:
        def _update(db: Database) -> dict[str, Any]:
            target = db.get_user(user_id)
            if target is None:
                raise HTTPException(status_code=404, detail={"error": "not_found", "message": "User not found."})

            active_owners = db.count_active_owners()
            if target.role == "owner" and target.status == "active" and active_owners <= 1:
                if req.status in ("disabled", "pending_deletion"):
                    raise HTTPException(status_code=400, detail={"error": "last_owner_protected", "message": "Cannot disable the last active owner."})
                if req.role is not None and req.role != "owner":
                    raise HTTPException(status_code=400, detail={"error": "last_owner_protected", "message": "Cannot demote the last active owner."})

            updates: dict[str, object] = {}
            if req.display_name is not None:
                clean = " ".join(req.display_name.strip().split())
                if not clean or len(clean) > 64:
                    raise HTTPException(status_code=400, detail={"error": "invalid_name", "message": "Display name must be between 1 and 64 characters."})
                updates["display_name"] = clean
            if req.role is not None:
                if req.role not in ("owner", "member"):
                    raise HTTPException(status_code=400, detail={"error": "invalid_role", "message": "Role must be 'owner' or 'member'."})
                updates["role"] = req.role
            if req.status is not None:
                if req.status not in ("active", "disabled"):
                    raise HTTPException(status_code=400, detail={"error": "invalid_status", "message": "Status must be 'active' or 'disabled'."})
                updates["status"] = req.status
            if req.organise_by_date is not None:
                updates["organise_by_date"] = req.organise_by_date

            next_quota: Optional[int] = None
            if req.unlimited is True:
                next_quota = 0
            elif req.quota_bytes is not None:
                next_quota = max(0, int(req.quota_bytes))
            if next_quota is not None:
                if next_quota > 0:
                    used = int(db.user_storage_used(user_id))
                    if next_quota < used and not req.force:
                        raise HTTPException(
                            status_code=400,
                            detail={
                                "error": "quota_below_usage",
                                "message": f"Quota ({next_quota} B) is below committed usage ({used} B).",
                                "used_bytes": used,
                            },
                        )
                updates["quota_bytes"] = next_quota

            if updates:
                db.update_user(user_id, **updates)
                db.audit(sess.user_id, "update_user", user_id, f"Updated user settings: {', '.join(updates.keys())}")
                runtime.record_activity("user", f"Updated user '{target.display_name or target.name}'")

            updated = db.get_user(user_id)
            assert updated is not None
            return {
                "user": {
                    "id": updated.id,
                    "display_name": updated.display_name or updated.name,
                    "slug": updated.slug,
                    "role": updated.role,
                    "status": updated.status,
                    "quota_bytes": int(updated.quota_bytes),
                    "used_bytes": int(db.user_storage_used(updated.id)),
                    "organise_by_date": bool(updated.organise_by_date),
                }
            }

        return with_db(_update)

    @app.delete("/desktop/api/admin/users/{user_id}")
    async def desktop_delete_user(
        user_id: str,
        grace_days: int = Query(7),
        sess: Any = Depends(require_owner),
    ) -> dict[str, Any]:
        def _delete(db: Database) -> dict[str, Any]:
            target = db.get_user(user_id)
            if target is None:
                raise HTTPException(status_code=404, detail={"error": "not_found", "message": "User not found."})
            if target.role == "owner" and target.status == "active" and db.count_active_owners() <= 1:
                raise HTTPException(status_code=400, detail={"error": "last_owner_protected", "message": "Cannot remove the last active owner."})

            updated = db.schedule_user_deletion(user_id, grace_days=max(1, min(int(grace_days), 90)))
            db.audit(sess.user_id, "schedule_user_deletion", user_id, f"Scheduled removal for '{target.display_name or target.name}' ({grace_days}d grace)")
            runtime.record_activity("user", f"Scheduled user removal '{target.display_name or target.name}'")
            return {
                "status": "pending_deletion",
                "user_id": user_id,
                "scheduled_purge_at": updated.scheduled_purge_at if updated else None,
                "files_preserved": True,
            }

        return with_db(_delete)

    @app.post("/desktop/api/admin/users/{user_id}/restore")
    async def desktop_restore_user(
        user_id: str,
        sess: Any = Depends(require_owner),
    ) -> dict[str, Any]:
        def _restore(db: Database) -> dict[str, Any]:
            target = db.get_user(user_id)
            if target is None:
                raise HTTPException(status_code=404, detail={"error": "not_found", "message": "User not found."})
            restored = db.restore_user(user_id)
            db.audit(sess.user_id, "restore_user", user_id, f"Restored user '{target.display_name or target.name}'")
            return {
                "status": restored.status if restored else "active",
                "user_id": user_id,
            }

        return with_db(_restore)

    return mig_mgr
