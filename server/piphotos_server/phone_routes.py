"""Shared runtime context and FastAPI phone/backup v1 route registration."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import logging
import os
import secrets
import shutil
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from auth import (
    AuthIdentity,
    GlobalPairingLimiter,
    IpRateLimiter,
    PairingManager,
    create_bearer_token,
    generate_invite_code,
    hash_token,
    resolve_bearer,
)
from database import Database, UserRow
from models import (
    AdminOverviewResponse,
    AdminUserSummary,
    AllocationResponse,
    CheckUploadRequest,
    CheckUploadResponse,
    CreateUserRequest,
    CreateUserResponse,
    DeviceFoldersResponse,
    DeviceSummary,
    DiskInfo,
    FileHashItem,
    FileHashesResponse,
    FileInfo,
    FolderInfo,
    InviteResponse,
    MeResponse,
    OpenPairingResponse,
    PairRequest,
    PairResponse,
    ServerInfo,
    SetAllocationRequest,
    StatusResponse,
    UpdateDeviceRequest,
    UpdateUserRequest,
    UploadResult,
    UserOverview,
    UserQuota,
    UserRole,
)
from storage import InvalidPathError, StorageManager
from tls_cert import get_local_ipv4_addresses

from .storage_truth import UploadReservationLedger

logger = logging.getLogger("piphotos")

SERVER_VERSION = "1.0.0"
PROTOCOL_VERSION = 1
CHUNK_SIZE = 65536
DEFAULT_QUOTA_BYTES = 100 * 1024 * 1024 * 1024  # 100 GB
LAST_SEEN_THROTTLE_SECONDS = 60.0


def _disk_reserve_fraction() -> float:
    return float(os.environ.get("PIPHOTOS_DISK_RESERVE_FRACTION", "0.10"))


class RuntimeContext:
    """Mutable per-app runtime state container for the phone/backup FastAPI app.

    When module_ns is supplied (module-level default app), attributes proxy transparently
    to module globals so legacy unit tests mutating `main.db`, `main.pairing`, etc.
    keep working without entering lifespan. When module_ns is None (embedded runtime),
    all state stays isolated inside this instance.
    """

    def __init__(self, module_ns: Optional[dict[str, Any]] = None) -> None:
        self._ns = module_ns
        self._db: Optional[Database] = None
        self._storage: Optional[StorageManager] = None
        self._pairing: Optional[PairingManager] = None
        self._advertiser: Any = None
        self._server_id: str = ""
        self._config: dict[str, Any] = {}
        self.app_ref: Optional[FastAPI] = None
        self.draining: bool = False
        self.mdns_status: str = "DISABLED"
        self.on_activity: Optional[Callable[[int], None]] = None
        self.reservation_ledger = UploadReservationLedger()

        if module_ns is not None:
            self.ip_limiter: IpRateLimiter = module_ns["ip_limiter"]
            self.global_pairing_limiter: GlobalPairingLimiter = module_ns["global_pairing_limiter"]
            self.user_locks: dict[str, asyncio.Lock] = module_ns["user_locks"]
            self.active_uploads: set[tuple[str, str]] = module_ns["active_uploads"]
            self.active_uploads_lock: asyncio.Lock = module_ns["active_uploads_lock"]
            self._device_last_seen_cache: dict[str, float] = module_ns["_device_last_seen_cache"]
        else:
            self.ip_limiter = IpRateLimiter(max_requests=10, window_seconds=60.0)
            self.global_pairing_limiter = GlobalPairingLimiter()
            self.user_locks = defaultdict(asyncio.Lock)
            self.active_uploads = set()
            self.active_uploads_lock = asyncio.Lock()
            self._device_last_seen_cache = {}

    @property
    def db(self) -> Database:
        if self._ns is not None and "db" in self._ns:
            return self._ns["db"]
        return self._db  # type: ignore[return-value]

    @db.setter
    def db(self, value: Database) -> None:
        self._db = value
        if self._ns is not None:
            self._ns["db"] = value

    @property
    def storage(self) -> StorageManager:
        if self._ns is not None and "storage" in self._ns:
            return self._ns["storage"]
        return self._storage  # type: ignore[return-value]

    @storage.setter
    def storage(self, value: StorageManager) -> None:
        self._storage = value
        if self._ns is not None:
            self._ns["storage"] = value

    @property
    def pairing(self) -> PairingManager:
        if self._ns is not None and "pairing" in self._ns:
            return self._ns["pairing"]
        return self._pairing  # type: ignore[return-value]

    @pairing.setter
    def pairing(self, value: PairingManager) -> None:
        self._pairing = value
        if self._ns is not None:
            self._ns["pairing"] = value

    @property
    def advertiser(self) -> Any:
        if self._ns is not None and "advertiser" in self._ns:
            return self._ns["advertiser"]
        return self._advertiser

    @advertiser.setter
    def advertiser(self, value: Any) -> None:
        self._advertiser = value
        if self._ns is not None:
            self._ns["advertiser"] = value

    @property
    def server_id(self) -> str:
        if self._ns is not None and "server_id" in self._ns:
            return self._ns["server_id"]
        return self._server_id

    @server_id.setter
    def server_id(self, value: str) -> None:
        self._server_id = value
        if self._ns is not None:
            self._ns["server_id"] = value

    @property
    def config(self) -> dict[str, Any]:
        if self._ns is not None and "config" in self._ns:
            return self._ns["config"]
        return self._config

    @config.setter
    def config(self, value: dict[str, Any]) -> None:
        self._config = value
        if self._ns is not None:
            self._ns["config"] = value

    def notify_activity(self) -> None:
        cb = self.on_activity
        if cb is not None:
            try:
                cb(len(self.active_uploads))
            except Exception:
                pass

    def throttled_update_device_last_seen(self, device_id: str) -> bool:
        now = time.time()
        last = self._device_last_seen_cache.get(device_id, 0.0)
        if now - last >= LAST_SEEN_THROTTLE_SECONDS:
            self._device_last_seen_cache[device_id] = now
            self.db.update_device_last_seen(device_id)
            return True
        return False

    def get_node_allocation_bytes(self) -> int:
        env_alloc = os.environ.get("PIPHOTOS_NODE_ALLOCATION_BYTES")
        if self._ns is not None and env_alloc:
            return int(env_alloc)
        cfg = self.config or {}
        if "node_allocation_bytes" in cfg and cfg["node_allocation_bytes"] is not None:
            return int(cfg["node_allocation_bytes"])
        if self._ns is not None and "get_node_allocation_bytes" in self._ns:
            return int(self._ns["get_node_allocation_bytes"]())
        try:
            usage = shutil.disk_usage(self.storage.root if self.storage else ".")
            return int(usage.free * 0.90)
        except Exception:
            return DEFAULT_QUOTA_BYTES

    def safe_disk_usage(self) -> tuple[int, int, int]:
        """Return (total, used, free) safely even when an external drive is unmounted."""
        try:
            if self.storage and self.storage.root.exists():
                usage = shutil.disk_usage(self.storage.root)
                return usage.total, usage.used, usage.free
        except OSError:
            pass
        if self._ns is not None:
            # Allow test mocks on shutil.disk_usage even if dummy storage root isn't present
            try:
                usage = shutil.disk_usage(self.storage.root if self.storage else ".")
                return usage.total, usage.used, usage.free
            except OSError:
                pass
        return 0, 0, 0


def _hash_and_append_chunk(file_handle, hasher, chunk: bytes) -> None:
    file_handle.write(chunk)
    hasher.update(chunk)


def _read_and_hash_file(path: Path) -> tuple[int, Any]:
    """Read an existing partial file and return its size and initialized SHA-256 hasher."""
    h = hashlib.sha256()
    size = 0
    with open(path, "rb") as f:
        while True:
            chunk = f.read(CHUNK_SIZE)
            if not chunk:
                break
            h.update(chunk)
            size += len(chunk)
    return size, h


def register_phone_routes(app: FastAPI, ctx: RuntimeContext) -> None:
    """Register all v1 phone/backup & admin routes onto app bound to ctx."""
    ctx.app_ref = app

    def _require_auth(authorization: Optional[str], request: Optional[Request] = None) -> AuthIdentity:
        local_tok = getattr(app.state, "local_admin_token", None)
        if request is not None and authorization and local_tok:
            client_host = request.client.host if request.client else ""
            if client_host in ("127.0.0.1", "::1", "localhost", "testclient"):
                raw_token = authorization.strip()
                if raw_token.lower().startswith("bearer "):
                    raw_token = raw_token[7:].strip()
                if secrets.compare_digest(raw_token, local_tok):
                    users = ctx.db.list_users()
                    owner = next((u for u in users if u.role == "owner" and u.status == "active"), None)
                    if owner is None:
                        owner = next((u for u in users if u.role == "owner"), None)
                    if owner:
                        return AuthIdentity(user_id=owner.id, device_id="local-admin", role="manage")

        identity = resolve_bearer(ctx.db, authorization)
        if identity is None:
            raise HTTPException(status_code=401, detail={
                "error": "unauthorized",
                "message": "Missing or invalid authentication token",
            })
        if identity.device_id:
            ctx.throttled_update_device_last_seen(identity.device_id)

        user = ctx.db.get_user(identity.user_id)
        if user is None:
            raise HTTPException(status_code=401, detail={
                "error": "unauthorized",
                "message": "User not found",
            })
        if user.status == "disabled" or not user.is_active:
            raise HTTPException(status_code=403, detail={
                "error": "user_disabled",
                "message": "User account is disabled",
            })
        return identity

    def _require_owner(authorization: Optional[str], request: Optional[Request] = None) -> AuthIdentity:
        identity = _require_auth(authorization, request=request)
        if identity.user_id == "local-admin" or identity.device_id == "local-admin":
            return identity
        if identity.role != "manage":
            raise HTTPException(status_code=403, detail={
                "error": "insufficient_device_role",
                "message": "Device role 'backup' cannot perform management operations",
            })
        user = ctx.db.get_user(identity.user_id)
        if user is None or user.role != UserRole.OWNER:
            raise HTTPException(status_code=403, detail={
                "error": "forbidden",
                "message": "Owner privileges required",
            })
        return identity

    def _user_to_admin_summary(u: UserRow) -> AdminUserSummary:
        return AdminUserSummary(
            id=u.id,
            name=u.display_name or u.name,
            display_name=u.display_name or u.name,
            slug=u.slug,
            role=u.role,
            status=u.status,
            quota_bytes=u.quota_bytes,
            used_bytes=ctx.db.user_storage_used(u.id),
            file_count=ctx.db.user_file_count(u.id),
            devices_count=ctx.db.get_user_device_count(u.id),
            last_seen_at=ctx.db.get_user_last_seen(u.id),
            disabled_at=u.disabled_at,
            scheduled_purge_at=u.scheduled_purge_at,
        )

    @app.exception_handler(InvalidPathError)
    async def _invalid_path_handler(request: Request, exc: InvalidPathError):
        return JSONResponse(status_code=400, content={"detail": {
            "error": "bad_request", "message": "Invalid folder or file name",
        }})

    @app.get("/api/v1/info")
    async def get_info() -> ServerInfo:
        expected_sid = str(ctx.config.get("expected_storage_id") or "") or None
        return ServerInfo(
            id=ctx.server_id,
            name=ctx.config["server_name"],
            version=SERVER_VERSION,
            protocol_version=PROTOCOL_VERSION,
            pairing_open=ctx.pairing.is_open,
            storage_mounted=ctx.storage.is_mounted(expected_storage_id=expected_sid) if ctx.storage else False,
        )

    @app.post("/api/v1/pair")
    async def pair_device(req: PairRequest, request: Request) -> PairResponse:
        is_locked, remaining = ctx.global_pairing_limiter.is_locked()
        if is_locked:
            logger.warning("Pairing rejected: global limiter active (%d s remaining)", int(remaining))
            raise HTTPException(status_code=429, detail={
                "error": "pairing_locked",
                "message": f"Pairing is temporarily locked across all IPs due to excessive failed attempts. Try again in {int(remaining)} seconds.",
            })

        client_ip = request.headers.get("x-forwarded-for") or (request.client.host if request.client else "unknown")
        if not ctx.ip_limiter.is_allowed(client_ip):
            raise HTTPException(status_code=429, detail={
                "error": "rate_limited",
                "message": "Too many pairing attempts from this IP. Please wait before retrying.",
            })

        def _fail_attempt(error_code: str, message: str, status_code: int = 401):
            ctx.pairing.record_failed_attempt()
            if ctx.global_pairing_limiter.record_failure():
                logger.warning("Global pairing limiter locked pairing for 10 minutes after 20 failures")
            raise HTTPException(status_code=status_code, detail={
                "error": error_code,
                "message": message,
            })

        code_raw = req.code.strip()
        code_upper = code_raw.upper()
        code_h = hash_token(code_upper)

        invite = ctx.db.get_invite_by_hash(code_h)
        if invite is None and code_raw != code_upper:
            invite = ctx.db.get_invite_by_hash(hash_token(code_raw))

        if invite is not None:
            if invite.used_at is not None:
                _fail_attempt("invite_used", "Invite code has already been used")
            now_iso = datetime.now(timezone.utc).isoformat()
            if invite.expires_at < now_iso:
                _fail_attempt("invite_expired", "Invite code has expired")

            user = ctx.db.get_user(invite.user_id)
            if user is None or user.status == "disabled" or not user.is_active:
                raise HTTPException(status_code=403, detail={
                    "error": "user_disabled",
                    "message": "User account is disabled",
                })

            ctx.db.mark_invite_used(invite.id)
            ctx.pairing.reset_attempts()

            from storage import slugify
            device_slug = slugify(f"{req.device_name}")
            device = ctx.db.create_device(user.id, req.device_name, req.device_model, device_slug)
            token = create_bearer_token()
            ctx.db.store_token(hash_token(token), user.id, device.id, role="backup")
            ctx.db.audit(user.id, "pair_device_invite", device.id,
                         f"Paired device ({req.device_model}) via invite")

            return PairResponse(
                token=token,
                user_id=user.id,
                device_id=device.id,
            )

        if not ctx.pairing.is_open:
            _fail_attempt("pairing_closed", "Pairing is not currently available. Please request pairing from the server owner.", status_code=409)

        valid, reason = ctx.pairing.validate_code(code_raw)
        if not valid:
            if ctx.global_pairing_limiter.record_failure():
                logger.warning("Global pairing limiter locked pairing for 10 minutes after 20 failures")
            if reason == "too_many_attempts":
                raise HTTPException(status_code=401, detail={
                    "error": "code_invalidated",
                    "message": "Too many failed attempts. Pairing code has been invalidated.",
                })
            elif reason == "pairing_closed":
                raise HTTPException(status_code=409, detail={
                    "error": "pairing_closed",
                    "message": "Pairing is closed.",
                })
            raise HTTPException(status_code=401, detail={
                "error": "invalid_code",
                "message": "Pairing code is invalid or has expired",
            })

        users = ctx.db.list_users()
        owner = next((u for u in users if u.role == "owner" and u.status == "active"), None)
        if owner is None:
            owner = next((u for u in users if u.role == "owner"), None)
        if owner is None:
            raise HTTPException(status_code=500, detail={
                "error": "internal_error",
                "message": "No owner user configured",
            })

        owner_device_count = ctx.db.get_user_device_count(owner.id)
        from storage import slugify
        device_slug = slugify(f"{req.device_name}")
        device = ctx.db.create_device(owner.id, req.device_name, req.device_model, device_slug)

        token_role = "manage" if owner_device_count == 0 else "backup"
        token = create_bearer_token()
        ctx.db.store_token(hash_token(token), owner.id, device.id, role=token_role)
        ctx.db.audit(owner.id, "pair_device", device.id,
                     f"Paired device ({req.device_model})")

        logger.info("Pairing completed for device %s; pairing window closed", device.id)

        return PairResponse(
            token=token,
            user_id=owner.id,
            device_id=device.id,
        )

    @app.get("/api/v1/status")
    async def get_status(authorization: Optional[str] = Header(None)) -> StatusResponse:
        identity = _require_auth(authorization)

        disk_total, _, disk_free = ctx.safe_disk_usage()
        reserved = int(disk_total * _disk_reserve_fraction())

        user = ctx.db.get_user(identity.user_id)
        if user is None:
            raise HTTPException(status_code=401, detail={
                "error": "unauthorized", "message": "User not found",
            })

        used = ctx.db.user_storage_used(identity.user_id)
        file_count = ctx.db.user_file_count(identity.user_id)

        node_alloc = ctx.get_node_allocation_bytes()
        node_used = ctx.db.total_storage_used()
        res_snap = ctx.reservation_ledger.snapshot()
        user_reserved = int(res_snap["by_user"].get(identity.user_id, 0))
        node_reserved = int(res_snap["reserved_total_bytes"])
        disk_reserved_pending = int(res_snap["reserved_pending_disk_bytes"])

        alloc_left = max(0, node_alloc - node_used - node_reserved)
        disk_left = max(0, disk_free - reserved - disk_reserved_pending)

        if user.quota_bytes > 0:
            quota_left = max(0, user.quota_bytes - used - user_reserved)
            available = min(quota_left, alloc_left, disk_left)
            usage_pct = ((used + user_reserved) / user.quota_bytes * 100)
        else:
            available = min(alloc_left, disk_left)
            usage_pct = ((used + user_reserved) / node_alloc * 100) if node_alloc > 0 else 0

        warning = None
        if user.quota_bytes > 0:
            if usage_pct >= 90:
                warning = "90%"
            elif usage_pct >= 80:
                warning = "80%"

        return StatusResponse(
            disk=DiskInfo(
                total_bytes=disk_total,
                free_bytes=disk_free,
                reserved_bytes=reserved,
            ),
            user=UserQuota(
                user_id=identity.user_id,
                quota_bytes=user.quota_bytes,
                used_bytes=used,
                free_bytes=available,
                file_count=file_count,
                soft_quota_warning=warning,
                organise_by_date=user.organise_by_date,
                available_bytes=available,
                allocation_bytes=node_alloc,
                allocation_used_bytes=node_used,
            ),
        )

    @app.post("/api/v1/upload/check")
    async def check_uploads_bulk(
        req: CheckUploadRequest,
        authorization: Optional[str] = Header(None),
    ) -> CheckUploadResponse:
        """Batch check for existing files and resumable partial upload offsets."""
        identity = _require_auth(authorization)

        existing = ctx.db.check_hashes_exist(identity.user_id, req.hashes)
        partials = ctx.db.get_partial_offsets(identity.user_id, req.hashes)

        existing_set = set(existing)
        active_partials = {
            h: offset for h, offset in partials.items()
            if h not in existing_set
        }

        return CheckUploadResponse(
            existing=existing,
            partial=active_partials,
        )

    @app.head("/api/v1/upload/{sha256}")
    async def check_upload(
        sha256: str,
        authorization: Optional[str] = Header(None),
    ) -> Response:
        identity = _require_auth(authorization)

        if len(sha256) != 64 or not all(c in "0123456789abcdef" for c in sha256):
            raise HTTPException(status_code=400, detail={
                "error": "bad_request", "message": "Invalid SHA-256 hash format",
            })

        expected_sid = str(ctx.config.get("expected_storage_id") or "") or None
        if ctx.storage and not ctx.storage.is_mounted(expected_storage_id=expected_sid):
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "storage_offline",
                    "message": "Storage volume is unmounted or disconnected. Refusing uploads to protect host storage.",
                },
            )

        if ctx.db.file_exists_for_user(identity.user_id, sha256):
            return Response(status_code=200)

        partial = ctx.db.get_partial_upload(identity.user_id, sha256)
        if partial is not None:
            offset, part_path = partial
            if Path(part_path).exists():
                return Response(
                    status_code=404,
                    headers={"Upload-Offset": str(offset)},
                )

        return Response(status_code=404)

    @app.put("/api/v1/upload/{sha256}", response_model=UploadResult, status_code=201)
    async def upload_file(
        sha256: str,
        request: Request,
        device: str = Query(...),
        folder: str = Query(...),
        name: str = Query(...),
        taken: Optional[int] = Query(None),
        authorization: Optional[str] = Header(None),
        upload_offset: int = Header(0, alias="Upload-Offset"),
        content_length: int = Header(0, alias="Content-Length"),
    ) -> Response:
        identity = _require_auth(authorization)

        if ctx.draining:
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "server_stopping",
                    "message": "Server is shutting down cleanly; retry after restart",
                },
            )

        if len(sha256) != 64 or not all(c in "0123456789abcdef" for c in sha256):
            raise HTTPException(status_code=400, detail={
                "error": "bad_request", "message": "Invalid SHA-256 hash format",
            })

        expected_sid = str(ctx.config.get("expected_storage_id") or "") or None
        if ctx.storage and not ctx.storage.is_mounted(expected_storage_id=expected_sid):
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "storage_offline",
                    "message": "Storage volume is unmounted or disconnected. Refusing uploads to protect host storage.",
                },
            )

        if ".." in folder or "/" in folder or "\\" in folder:
            raise HTTPException(status_code=400, detail={
                "error": "bad_request", "message": "Invalid folder name: path traversal characters are not allowed",
            })
        if ".." in name or "/" in name or "\\" in name:
            raise HTTPException(status_code=400, detail={
                "error": "bad_request", "message": "Invalid filename: path traversal characters are not allowed",
            })

        dev = ctx.db.get_device(device)
        if dev is None or dev.user_id != identity.user_id:
            raise HTTPException(status_code=403, detail={
                "error": "forbidden", "message": "Device does not belong to this user",
            })

        user = ctx.db.get_user(identity.user_id)
        if user is None:
            raise HTTPException(status_code=401)
        user_slug = user.slug

        existing_file = ctx.db.get_first_file_by_hash(identity.user_id, sha256)
        if existing_file:
            logger.info("Duplicate upload for sha %s, returning existing file_id %s", sha256, existing_file.id)
            existing_dev = ctx.db.get_device(existing_file.device_id, include_revoked=True)
            existing_dir = ctx.storage.folder_dir(
                user_slug, existing_dev.slug if existing_dev else "unknown", existing_file.folder,
                date_taken=existing_file.date_taken,
                organise_by_date=user.organise_by_date,
            )
            existing_path = existing_dir / existing_file.relative_path

            target_dir = ctx.storage.folder_dir(
                user_slug, dev.slug, folder,
                date_taken=taken,
                organise_by_date=user.organise_by_date,
            )
            target_dir.mkdir(parents=True, exist_ok=True)
            resolved_name = ctx.storage.resolve_filename(target_dir, name, sha256)
            target_path = target_dir / resolved_name

            if target_path != existing_path and not target_path.exists():
                try:
                    os.link(str(existing_path), str(target_path))
                except OSError:
                    try:
                        shutil.copy2(str(existing_path), str(target_path))
                    except Exception:
                        pass

                if not ctx.db.file_exists_at_path(identity.user_id, device, folder, resolved_name):
                    ctx.db.insert_file(
                        user_id=identity.user_id,
                        device_id=device,
                        folder=folder,
                        relative_path=resolved_name,
                        sha256=sha256,
                        size=existing_file.size,
                        date_taken=taken or existing_file.date_taken,
                    )

            return JSONResponse(
                status_code=200,
                content={
                    "status": "duplicate",
                    "file_id": existing_file.id,
                    "sha256": sha256,
                    "size": existing_file.size,
                    "path": f"{folder}/{resolved_name}",
                },
            )

        upload_key = (identity.user_id, sha256)
        async with ctx.active_uploads_lock:
            if upload_key in ctx.active_uploads:
                raise HTTPException(status_code=409, detail={
                    "error": "upload_in_progress",
                    "message": "Upload for this hash is already in progress",
                })
            ctx.active_uploads.add(upload_key)
        ctx.notify_activity()

        try:
            async with ctx.user_locks[identity.user_id]:
                used = ctx.db.user_storage_used(identity.user_id)
                node_alloc = ctx.get_node_allocation_bytes()
                disk_total, _, disk_free = ctx.safe_disk_usage()
                reserved = int(disk_total * _disk_reserve_fraction())

                part_path = ctx.storage.part_file_path(user_slug, sha256)
                actual_size = part_path.stat().st_size if part_path.exists() else 0

                if upload_offset != actual_size:
                    raise HTTPException(status_code=409, detail={
                        "error": "offset_mismatch",
                        "message": f"Upload-Offset {upload_offset} does not match server partial file size {actual_size}",
                        "offset": actual_size,
                    })

                ok_res, res_err_code, res_err_msg = ctx.reservation_ledger.try_reserve_initial(
                    identity.user_id,
                    sha256,
                    db=ctx.db,
                    user_quota=user.quota_bytes,
                    node_alloc=node_alloc,
                    disk_free=disk_free,
                    disk_reserve=reserved,
                    content_length=content_length,
                    existing_part_bytes=actual_size,
                )
                if not ok_res:
                    raise HTTPException(status_code=507, detail={
                        "error": res_err_code,
                        "message": res_err_msg,
                    })

                if upload_offset > 0 and part_path.exists():
                    mode = "ab"
                    total_bytes, hasher = await run_in_threadpool(_read_and_hash_file, part_path)
                else:
                    mode = "wb"
                    total_bytes = 0
                    hasher = hashlib.sha256()

                chunk_timeout = float(os.environ.get("PIPHOTOS_CHUNK_TIMEOUT", "30.0"))
                try:
                    part_file = open(part_path, mode)
                except OSError as exc:
                    if isinstance(exc, PermissionError) or exc.errno in (errno.EROFS, errno.EACCES):
                        raise HTTPException(status_code=503, detail={
                            "error": "storage_read_only",
                            "message": "Storage volume is read-only or denies write access. Refusing write to protect data.",
                        }) from exc
                    raise
                bytes_written_this_request = 0
                stream_iter = request.stream().__aiter__()
                try:
                    while True:
                        if ctx.draining:
                            raise HTTPException(
                                status_code=503,
                                detail={
                                    "error": "server_stopping",
                                    "message": "Server stopping cleanly; resume from partial offset on next connect",
                                },
                            )
                        try:
                            chunk = await asyncio.wait_for(stream_iter.__anext__(), timeout=chunk_timeout)
                        except StopAsyncIteration:
                            break
                        except (asyncio.TimeoutError, TimeoutError):
                            logger.warning("Upload chunk read timed out after %s s", chunk_timeout)
                            raise HTTPException(status_code=408, detail={
                                "error": "timeout",
                                "message": "Upload stream chunk read timed out",
                            })

                        if not chunk:
                            continue
                        chunk_len = len(chunk)

                        ok_chunk, c_err_code, c_err_msg = ctx.reservation_ledger.advance_chunk(
                            identity.user_id,
                            sha256,
                            chunk_len,
                            db=ctx.db,
                            current_part_bytes=total_bytes,
                            user_quota=user.quota_bytes,
                            node_alloc=node_alloc,
                            disk_free=max(0, disk_free - bytes_written_this_request),
                            disk_reserve=reserved,
                        )
                        if not ok_chunk:
                            raise HTTPException(status_code=507, detail={
                                "error": c_err_code,
                                "message": c_err_msg,
                            })

                        try:
                            await run_in_threadpool(_hash_and_append_chunk, part_file, hasher, chunk)
                        except OSError as exc:
                            if isinstance(exc, PermissionError) or exc.errno in (errno.EROFS, errno.EACCES):
                                raise HTTPException(status_code=503, detail={
                                    "error": "storage_read_only",
                                    "message": "Storage volume is read-only or denies write access.",
                                }) from exc
                            raise
                        bytes_written_this_request += chunk_len
                        total_bytes += chunk_len

                finally:
                    part_file.close()
                    if total_bytes > 0:
                        ctx.db.upsert_partial_upload(identity.user_id, sha256, total_bytes, str(part_path))

                computed_hash = hasher.hexdigest()
                if computed_hash != sha256:
                    ctx.storage.cleanup_part_file(user_slug, sha256)
                    ctx.db.delete_partial_upload(identity.user_id, sha256)
                    raise HTTPException(status_code=409, detail={
                        "error": "hash_mismatch",
                        "message": "SHA-256 of uploaded data does not match the URL",
                    })

                target_dir = ctx.storage.folder_dir(
                    user_slug, dev.slug, folder,
                    date_taken=taken,
                    organise_by_date=user.organise_by_date,
                )
                try:
                    target_dir.mkdir(parents=True, exist_ok=True)
                    resolved_name = ctx.storage.resolve_filename(target_dir, name, sha256)
                    target_path = target_dir / resolved_name
                    await run_in_threadpool(ctx.storage.atomic_move, part_path, target_path)
                    await run_in_threadpool(ctx.storage.set_mtime, target_path, taken)
                except OSError as exc:
                    if isinstance(exc, PermissionError) or exc.errno in (errno.EROFS, errno.EACCES):
                        raise HTTPException(status_code=503, detail={
                            "error": "storage_read_only",
                            "message": "Storage volume became read-only before file commit.",
                        }) from exc
                    raise

                new_file = ctx.db.insert_file(
                    user_id=identity.user_id,
                    device_id=device,
                    folder=folder,
                    relative_path=resolved_name,
                    sha256=sha256,
                    size=total_bytes,
                    date_taken=taken,
                )

                ctx.db.delete_partial_upload(identity.user_id, sha256)

                return JSONResponse(
                    status_code=201,
                    content={
                        "status": "created",
                        "file_id": new_file.id,
                        "sha256": sha256,
                        "size": total_bytes,
                        "path": f"{folder}/{resolved_name}",
                    },
                )

        finally:
            ctx.reservation_ledger.release(identity.user_id, sha256)
            async with ctx.active_uploads_lock:
                ctx.active_uploads.discard(upload_key)
            ctx.notify_activity()

    @app.get("/api/v1/devices/{device_id}/folders")
    async def get_device_folders(
        device_id: str,
        authorization: Optional[str] = Header(None),
    ) -> DeviceFoldersResponse:
        identity = _require_auth(authorization)

        dev = ctx.db.get_device(device_id)
        if dev is None or dev.user_id != identity.user_id:
            raise HTTPException(status_code=404, detail={
                "error": "not_found", "message": "Device not found",
            })

        stats = ctx.db.device_folder_stats(identity.user_id, device_id)
        folders = [
            FolderInfo(name=s.folder, item_count=s.item_count, total_bytes=s.total_bytes)
            for s in stats
        ]

        return DeviceFoldersResponse(
            device_id=device_id,
            device_name=dev.name,
            folders=folders,
        )

    @app.get("/api/v1/me")
    async def get_me(authorization: Optional[str] = Header(None)) -> MeResponse:
        identity = _require_auth(authorization)
        user = ctx.db.get_user(identity.user_id)
        if user is None:
            raise HTTPException(status_code=401, detail={"error": "unauthorized", "message": "User not found"})
        dev = ctx.db.get_device(identity.device_id)
        used = ctx.db.user_storage_used(identity.user_id)

        disk_total, _, disk_free = ctx.safe_disk_usage()
        reserved = int(disk_total * _disk_reserve_fraction())
        node_alloc = ctx.get_node_allocation_bytes()
        node_used = ctx.db.total_storage_used()
        alloc_left = max(0, node_alloc - node_used)
        disk_left = max(0, disk_free - reserved)

        if user.quota_bytes > 0:
            quota_left = max(0, user.quota_bytes - used)
            available = min(quota_left, alloc_left, disk_left)
        else:
            available = min(alloc_left, disk_left)

        return MeResponse(
            user_id=user.id,
            display_name=user.display_name or user.name,
            role=user.role,
            quota_bytes=user.quota_bytes,
            used_bytes=used,
            device_id=dev.id if dev else "",
            device_name=dev.name if dev else "",
            device_role=identity.role,
            available_bytes=available,
            allocation_bytes=node_alloc,
            allocation_used_bytes=node_used,
        )

    @app.get("/api/v1/files/hashes", response_model=FileHashesResponse)
    async def get_file_hashes(
        cursor: int = Query(0, ge=0),
        limit: int = Query(1000, ge=1, le=5000),
        authorization: Optional[str] = Header(None),
    ) -> FileHashesResponse:
        identity = _require_auth(authorization)
        items, next_cursor, has_more = ctx.db.get_file_hashes_paginated(
            user_id=identity.user_id, cursor=cursor, limit=limit
        )
        return FileHashesResponse(
            items=[FileHashItem(**item) for item in items],
            next_cursor=next_cursor,
            has_more=has_more,
        )

    @app.get("/api/v1/files")
    async def list_files(
        device_id: Optional[str] = Query(None),
        folder: Optional[str] = Query(None),
        limit: int = Query(100, ge=1, le=1000),
        offset: int = Query(0, ge=0),
        authorization: Optional[str] = Header(None),
    ) -> list[FileInfo]:
        identity = _require_auth(authorization)
        files = ctx.db.list_files_filtered(identity.user_id, device_id=device_id, folder=folder, limit=limit, offset=offset)
        return [
            FileInfo(
                id=f.id,
                name=f.relative_path,
                size=f.size,
                sha256=f.sha256,
                date_taken=f.date_taken,
                device_id=f.device_id,
                folder=f.folder,
            )
            for f in files
        ]

    @app.get("/api/v1/files/{file_id}/content")
    async def get_file_content(
        file_id: int,
        request: Request,
        authorization: Optional[str] = Header(None),
    ) -> Response:
        identity = _require_auth(authorization)
        file_row = ctx.db.get_file(file_id)
        if file_row is None or file_row.user_id != identity.user_id:
            raise HTTPException(status_code=404, detail={"error": "not_found", "message": "File not found"})

        user = ctx.db.get_user(identity.user_id)
        if user is None:
            raise HTTPException(status_code=401)
        dev = ctx.db.get_device(file_row.device_id, include_revoked=True)
        folder_dir = ctx.storage.folder_dir(
            user.slug, dev.slug if dev else "unknown", file_row.folder,
            date_taken=file_row.date_taken,
            organise_by_date=user.organise_by_date,
        )
        file_path = folder_dir / file_row.relative_path

        if not file_path.exists():
            fallback_path = ctx.storage.device_dir(user.slug, dev.slug if dev else "unknown") / file_row.folder / file_row.relative_path
            if fallback_path.exists():
                file_path = fallback_path
            else:
                raise HTTPException(status_code=404, detail={"error": "not_found", "message": "File content not found on disk"})

        file_size = file_path.stat().st_size
        range_header = request.headers.get("Range")

        if range_header and range_header.startswith("bytes="):
            try:
                byte_range = range_header.split("bytes=", 1)[1].strip()
                parts = byte_range.split("-")
                start = int(parts[0]) if parts[0] else 0
                end = int(parts[1]) if len(parts) > 1 and parts[1] else file_size - 1
                if start >= file_size or end >= file_size or start > end:
                    return Response(
                        status_code=416,
                        headers={"Content-Range": f"bytes */{file_size}"},
                    )
                length = end - start + 1

                def iter_range():
                    with open(file_path, "rb") as f:
                        f.seek(start)
                        remaining = length
                        while remaining > 0:
                            chunk_to_read = min(CHUNK_SIZE, remaining)
                            data = f.read(chunk_to_read)
                            if not data:
                                break
                            remaining -= len(data)
                            yield data

                return StreamingResponse(
                    iter_range(),
                    status_code=206,
                    headers={
                        "Content-Range": f"bytes {start}-{end}/{file_size}",
                        "Accept-Ranges": "bytes",
                        "Content-Length": str(length),
                        "Content-Type": "application/octet-stream",
                    },
                )
            except Exception:
                pass

        def iter_full():
            with open(file_path, "rb") as f:
                while True:
                    data = f.read(CHUNK_SIZE)
                    if not data:
                        break
                    yield data

        return StreamingResponse(
            iter_full(),
            status_code=200,
            headers={
                "Content-Length": str(file_size),
                "Accept-Ranges": "bytes",
                "Content-Type": "application/octet-stream",
            },
        )

    @app.get("/api/v1/admin/users")
    async def list_admin_users(
        request: Request,
        authorization: Optional[str] = Header(None),
    ) -> list[AdminUserSummary]:
        _require_owner(authorization, request=request)
        users = ctx.db.list_users()
        return [_user_to_admin_summary(u) for u in users]

    @app.post("/api/v1/admin/users")
    async def create_admin_user(
        req: CreateUserRequest,
        request: Request,
        authorization: Optional[str] = Header(None),
    ) -> CreateUserResponse:
        from storage import slugify
        identity = _require_owner(authorization, request=request)
        display_name = req.display_name.strip()
        if not display_name:
            raise HTTPException(status_code=400, detail={
                "error": "bad_request",
                "message": "Display name is required",
            })

        base_slug = slugify(display_name)
        slug = base_slug
        existing = ctx.db.get_user_by_slug(slug)
        suffix = 2
        while existing is not None:
            slug = f"{base_slug}-{suffix}"
            existing = ctx.db.get_user_by_slug(slug)
            suffix += 1

        if req.unlimited:
            effective_quota = 0
        elif req.quota_bytes is not None:
            effective_quota = req.quota_bytes
        else:
            effective_quota = ctx.config.get("default_quota", DEFAULT_QUOTA_BYTES)

        new_user = ctx.db.create_user(
            name=display_name,
            role="member",
            quota_bytes=effective_quota,
            display_name=display_name,
            slug=slug,
            status="active",
        )

        code = generate_invite_code(8)
        code_h = hash_token(code)
        expires_dt = datetime.now(timezone.utc) + timedelta(hours=24)
        expires_at = expires_dt.isoformat()
        ctx.db.create_invite(new_user.id, code_h, created_by=identity.user_id, expires_at=expires_at, quota_bytes=effective_quota)

        ips = get_local_ipv4_addresses()
        local_ip = ips[0] if ips else "127.0.0.1"
        port = ctx.config["port"]
        tls_fp = getattr(app.state, "tls_fingerprint", "")
        qr_payload = f"piphotos://pair?host={local_ip}&port={port}&tls_fp={tls_fp}&code={code}"

        return CreateUserResponse(
            user=_user_to_admin_summary(new_user),
            invite_code=code,
            expires_at=expires_at,
            qr_payload=qr_payload,
        )

    @app.patch("/api/v1/admin/users/{user_id}")
    async def update_admin_user(
        user_id: str,
        req: UpdateUserRequest,
        request: Request,
        force: bool = Query(False),
        authorization: Optional[str] = Header(None),
    ) -> AdminUserSummary:
        _require_owner(authorization, request=request)
        target = ctx.db.get_user(user_id)
        if target is None:
            raise HTTPException(status_code=404, detail={"error": "not_found", "message": "User not found"})

        active_owners = ctx.db.count_active_owners()
        if target.role == "owner" and target.status == "active" and active_owners <= 1:
            if req.status in ("disabled", "pending_deletion"):
                raise HTTPException(status_code=400, detail={
                    "error": "last_owner_protected",
                    "message": "Cannot disable the last active owner",
                })
            if req.role is not None and req.role != "owner":
                raise HTTPException(status_code=400, detail={
                    "error": "last_owner_protected",
                    "message": "Cannot demote the last active owner",
                })

        if req.quota_bytes is not None and req.quota_bytes > 0:
            used = ctx.db.user_storage_used(user_id)
            if req.quota_bytes < used and not force:
                raise HTTPException(status_code=400, detail={
                    "error": "quota_below_usage",
                    "message": f"Quota ({req.quota_bytes} bytes) cannot be set below current storage usage ({used} bytes). Pass force=true to override.",
                })

        kwargs: dict[str, object] = {}
        if req.display_name is not None:
            kwargs["display_name"] = req.display_name.strip()
        if req.quota_bytes is not None:
            kwargs["quota_bytes"] = req.quota_bytes
        if req.status is not None:
            kwargs["status"] = req.status
        if req.role is not None:
            kwargs["role"] = req.role

        if kwargs:
            ctx.db.update_user(user_id, **kwargs)

        updated = ctx.db.get_user(user_id)
        assert updated is not None
        return _user_to_admin_summary(updated)

    @app.post("/api/v1/admin/users/{user_id}/invite")
    async def reissue_admin_user_invite(
        user_id: str,
        request: Request,
        authorization: Optional[str] = Header(None),
    ) -> InviteResponse:
        identity = _require_owner(authorization, request=request)
        target = ctx.db.get_user(user_id)
        if target is None:
            raise HTTPException(status_code=404, detail={"error": "not_found", "message": "User not found"})
        if not target.is_active or target.status in ("disabled", "pending_deletion"):
            raise HTTPException(status_code=400, detail={"error": "user_disabled", "message": "Cannot issue invite for disabled or pending deletion user"})

        ctx.db.invalidate_user_invites(user_id)

        code = generate_invite_code(8)
        code_h = hash_token(code)
        expires_dt = datetime.now(timezone.utc) + timedelta(hours=24)
        expires_at = expires_dt.isoformat()
        ctx.db.create_invite(user_id, code_h, created_by=identity.user_id, expires_at=expires_at, quota_bytes=target.quota_bytes)

        ips = get_local_ipv4_addresses()
        local_ip = ips[0] if ips else "127.0.0.1"
        port = ctx.config["port"]
        tls_fp = getattr(app.state, "tls_fingerprint", "")
        qr_payload = f"piphotos://pair?host={local_ip}&port={port}&tls_fp={tls_fp}&code={code}"

        return InviteResponse(
            invite_code=code,
            expires_at=expires_at,
            qr_payload=qr_payload,
        )

    @app.delete("/api/v1/admin/users/{user_id}")
    async def delete_admin_user(
        user_id: str,
        request: Request,
        delete_files: bool = Query(False),
        delete_now: bool = Query(False),
        grace_days: int = Query(7),
        authorization: Optional[str] = Header(None),
    ) -> dict:
        identity = _require_owner(authorization, request=request)
        target = ctx.db.get_user(user_id)
        if target is None:
            raise HTTPException(status_code=404, detail={"error": "not_found", "message": "User not found"})

        if target.role == "owner" and target.status == "active" and ctx.db.count_active_owners() <= 1:
            raise HTTPException(status_code=400, detail={
                "error": "last_owner_protected",
                "message": "Cannot delete the last active owner",
            })

        user_slug = target.slug

        if not delete_now:
            updated = ctx.db.schedule_user_deletion(user_id, grace_days=grace_days)
            ctx.db.audit(identity.user_id, "schedule_deletion", user_id, f"User scheduled for deletion in {grace_days} days")
            return {
                "status": "pending_deletion",
                "user_id": user_id,
                "scheduled_purge_at": updated.scheduled_purge_at if updated else None,
                "grace_days": grace_days,
                "message": f"User disabled and scheduled for deletion in {grace_days} days. Owner can cancel during the wait.",
            }

        ctx.db.delete_user(user_id)

        file_warning = None
        try:
            if delete_files:
                ctx.storage.safe_delete_user_dir(user_slug)
            else:
                ctx.storage.archive_user_dir(user_slug)
        except Exception as e:
            logger.error("Failed to delete/archive files for user %s (%s): %s", user_id, user_slug, e, exc_info=True)
            file_warning = str(e)

        res: dict[str, Any] = {"status": "deleted", "user_id": user_id, "files_deleted": delete_files}
        if file_warning:
            res["file_warning"] = file_warning
        return res

    @app.post("/api/v1/admin/users/{user_id}/restore")
    async def restore_admin_user(
        user_id: str,
        request: Request,
        authorization: Optional[str] = Header(None),
    ) -> dict:
        identity = _require_owner(authorization, request=request)
        target = ctx.db.get_user(user_id)
        if target is None:
            raise HTTPException(status_code=404, detail={"error": "not_found", "message": "User not found"})

        restored = ctx.db.restore_user(user_id)
        ctx.db.audit(identity.user_id, "restore_user", user_id, "User account restored from pending deletion")
        return {
            "status": "restored",
            "user_id": user_id,
            "user": {
                "id": restored.id,
                "name": restored.name,
                "status": restored.status,
                "role": restored.role,
            } if restored else None,
        }

    @app.get("/api/v1/admin/users/{user_id}/devices")
    async def list_admin_user_devices(
        user_id: str,
        request: Request,
        authorization: Optional[str] = Header(None),
    ) -> list[DeviceSummary]:
        _require_owner(authorization, request=request)
        target = ctx.db.get_user(user_id)
        if target is None:
            raise HTTPException(status_code=404, detail={"error": "not_found", "message": "User not found"})
        devs = ctx.db.list_user_devices(user_id)
        return [
            DeviceSummary(
                id=d["id"],
                name=d["name"],
                model=d["model"],
                slug=d["slug"],
                created_at=d["created_at"],
                last_seen_at=d["last_seen_at"],
                role=d.get("role", "backup"),
            )
            for d in devs
        ]

    @app.patch("/api/v1/admin/users/{user_id}/devices/{device_id}")
    async def update_admin_device(
        user_id: str,
        device_id: str,
        req: UpdateDeviceRequest,
        request: Request,
        authorization: Optional[str] = Header(None),
    ) -> DeviceSummary:
        _require_owner(authorization, request=request)
        target = ctx.db.get_user(user_id)
        if target is None:
            raise HTTPException(status_code=404, detail={"error": "not_found", "message": "User not found"})
        dev = ctx.db.get_device(device_id)
        if dev is None or dev.user_id != user_id:
            raise HTTPException(status_code=404, detail={"error": "not_found", "message": "Device not found"})

        if req.role:
            current_role = ctx.db.get_device_token_role(device_id) or "backup"
            if req.role == "backup" and current_role == "manage" and target.role == UserRole.OWNER:
                manage_count = ctx.db.count_user_manage_devices(user_id)
                if manage_count <= 1:
                    raise HTTPException(status_code=400, detail={
                        "error": "cannot_demote_last_manage_device",
                        "message": "Cannot demote the owner's last manage-capable device",
                    })
            ctx.db.set_device_token_role(device_id, req.role)

        new_role = ctx.db.get_device_token_role(device_id) or "backup"
        return DeviceSummary(
            id=dev.id,
            name=dev.name,
            model=dev.model,
            slug=dev.slug,
            created_at=dev.created_at,
            last_seen_at=dev.last_seen_at,
            role=new_role,
        )

    @app.delete("/api/v1/admin/users/{user_id}/devices/{device_id}")
    async def delete_admin_user_device(
        user_id: str,
        device_id: str,
        request: Request,
        authorization: Optional[str] = Header(None),
    ) -> dict:
        _require_owner(authorization, request=request)
        dev = ctx.db.get_device(device_id)
        if dev is None or dev.user_id != user_id:
            raise HTTPException(status_code=404, detail={"error": "not_found", "message": "Device not found"})
        ctx.db.delete_device(device_id)
        return {"status": "revoked", "device_id": device_id}

    @app.delete("/api/v1/admin/devices/{device_id}")
    async def delete_admin_device(
        device_id: str,
        request: Request,
        authorization: Optional[str] = Header(None),
    ) -> dict:
        _require_owner(authorization, request=request)
        dev = ctx.db.get_device(device_id)
        if dev is None:
            raise HTTPException(status_code=404, detail={"error": "not_found", "message": "Device not found"})
        ctx.db.delete_device(device_id)
        return {"status": "revoked", "device_id": device_id}

    @app.post("/api/v1/admin/pairing/open")
    async def open_admin_pairing(
        request: Request,
        authorization: Optional[str] = Header(None),
    ) -> OpenPairingResponse:
        _require_owner(authorization, request=request)
        code = ctx.pairing.open_pairing(duration_minutes=10)
        return OpenPairingResponse(code=code, expires_in_seconds=600)

    @app.get("/api/v1/admin/overview")
    async def get_admin_overview(
        request: Request,
        authorization: Optional[str] = Header(None),
    ) -> AdminOverviewResponse:
        _require_owner(authorization, request=request)
        disk_total, _, disk_free = ctx.safe_disk_usage()
        reserved = int(disk_total * _disk_reserve_fraction())

        node_alloc = ctx.get_node_allocation_bytes()
        node_used = ctx.db.total_storage_used()
        users = ctx.db.list_users()
        allocated = ctx.db.get_allocated_quota_total()
        over_allocated = allocated > node_alloc

        user_overviews = [
            UserOverview(
                id=u.id,
                name=u.display_name or u.name,
                role=u.role,
                quota_bytes=u.quota_bytes,
                used_bytes=ctx.db.user_storage_used(u.id),
                file_count=ctx.db.user_file_count(u.id),
            )
            for u in users
        ]

        return AdminOverviewResponse(
            disk=DiskInfo(
                total_bytes=disk_total,
                free_bytes=disk_free,
                reserved_bytes=reserved,
            ),
            allocated_quota_total=allocated,
            over_allocated=over_allocated,
            allocation_bytes=node_alloc,
            allocation_used_bytes=node_used,
            users=user_overviews,
        )

    @app.post("/api/v1/admin/storage/allocation")
    async def set_storage_allocation(
        req: SetAllocationRequest,
        request: Request,
        authorization: Optional[str] = Header(None),
    ) -> AllocationResponse:
        _require_owner(authorization, request=request)
        disk_total, _, disk_free = ctx.safe_disk_usage()
        used_bytes = ctx.db.total_storage_used()

        if req.allocation_bytes < used_bytes and not req.force:
            raise HTTPException(status_code=400, detail={
                "error": "below_usage",
                "message": f"Requested allocation ({req.allocation_bytes} bytes) is below current storage usage ({used_bytes} bytes).",
                "used_bytes": used_bytes,
            })

        warning = None
        if req.allocation_bytes > disk_free:
            warning = f"Requested allocation ({req.allocation_bytes / (1024**3):.2f} GB) exceeds available free space on drive ({disk_free / (1024**3):.2f} GB)."

        ctx.config["node_allocation_bytes"] = req.allocation_bytes
        config_path_val = ctx.config.get("config_path") or os.environ.get("PIPHOTOS_CONFIG")
        if config_path_val:
            config_path = Path(config_path_val)
        else:
            config_path = Path("config.json")
        cfg: dict[str, Any] = {}
        if config_path.is_file():
            try:
                with open(config_path, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
            except Exception:
                cfg = {}
        cfg["node_allocation_bytes"] = req.allocation_bytes
        config_path.parent.mkdir(parents=True, exist_ok=True)
        with open(config_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)

        return AllocationResponse(
            allocation_bytes=req.allocation_bytes,
            used_bytes=used_bytes,
            drive_free_bytes=disk_free,
            drive_total_bytes=disk_total,
            warning=warning,
        )
