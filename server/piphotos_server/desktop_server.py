"""Loopback-only desktop control server with bootstrap auth, CSRF/Host/Origin defense, QR pairing, and setup APIs."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
import hmac
import io
import ipaddress
import json
import logging
import os
from pathlib import Path
import secrets
import socket
import threading
import time
from typing import Any, Optional, Sequence
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
import qrcode
import uvicorn

from database import Database
from tls_cert import get_cert_fingerprint, select_preferred_lan_ip

from .diagnostics import export_diagnostics_file
from .desktop_admin_routes import register_desktop_admin_routes
from .desktop_gallery_routes import register_desktop_gallery_routes
from .desktop_recovery_routes import register_desktop_recovery_routes
from .local_admin import verify_local_admin_token
from .paths import ServerPaths
from .runtime import EmbeddedServerRuntime, RuntimeState
from .setup_wizard import (
    SetupError,
    SetupWizardService,
    detect_existing_installations,
    list_available_drives,
    validate_storage_folder,
)
from .windows_integration import AutostartManager


logger = logging.getLogger("piphotos_server.desktop")

SESSION_COOKIE_NAME = "piphotos_desktop_session"
CSRF_HEADER_NAME = "x-piphotos-csrf"
MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


# ---------------------------------------------------------------------------
# QR SVG generation (always black modules on solid white quiet zone)
# ---------------------------------------------------------------------------


def generate_qr_svg(payload: str, *, box_size: int = 8, border: int = 4) -> str:
    """Render a scannable black-on-white SVG QR code with an enforced quiet zone."""
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=box_size,
        border=border,
    )
    qr.add_data(payload)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    size = len(matrix)
    total_px = size * box_size

    parts = [f"M{c * box_size},{r * box_size}h{box_size}v{box_size}h-{box_size}z"
             for r, row in enumerate(matrix) for c, val in enumerate(row) if val]
    path_d = "".join(parts)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total_px} {total_px}" '
        f'width="{total_px}" height="{total_px}" shape-rendering="crispEdges" '
        'role="img" aria-label="PiPhotos Pairing QR Code">\n'
        f'  <rect width="{total_px}" height="{total_px}" fill="#ffffff"/>\n'
        f'  <path d="{path_d}" fill="#000000"/>\n'
        "</svg>\n"
    )


# ---------------------------------------------------------------------------
# Bootstrap ticket & in-memory authenticated loopback session stores
# ---------------------------------------------------------------------------


@dataclass
class _BootstrapTicket:
    token_hash: str
    user_id: str
    role: str
    user_name: str
    expires_at: float


@dataclass
class DesktopSession:
    session_id: str
    user_id: str
    role: str  # "owner" | "member"
    user_name: str
    csrf_token: str
    created_at: float
    expires_at: float


class _BootstrapStore:
    def __init__(self, default_ttl: float = 15.0) -> None:
        self._lock = threading.Lock()
        self._default_ttl = float(default_ttl)
        self._tickets: dict[str, _BootstrapTicket] = {}

    def issue(
        self,
        *,
        user_id: str = "local-owner",
        role: str = "owner",
        user_name: str = "Owner",
        ttl_seconds: Optional[float] = None,
    ) -> str:
        raw = secrets.token_urlsafe(32)
        ttl = self._default_ttl if ttl_seconds is None else float(ttl_seconds)
        ticket = _BootstrapTicket(
            token_hash=raw,
            user_id=user_id,
            role=role,
            user_name=user_name,
            expires_at=time.monotonic() + ttl,
        )
        with self._lock:
            now = time.monotonic()
            expired = [k for k, v in self._tickets.items() if v.expires_at <= now]
            for k in expired:
                self._tickets.pop(k, None)
            self._tickets[raw] = ticket
        return raw

    def consume(self, raw_token: str) -> Optional[_BootstrapTicket]:
        if not raw_token:
            return None
        with self._lock:
            ticket = self._tickets.pop(raw_token, None)
            if ticket is None:
                return None
            if time.monotonic() > ticket.expires_at:
                return None
            return ticket


class _SessionStore:
    SESSION_TTL_SECONDS = 12 * 3600.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, DesktopSession] = {}

    def create(self, *, user_id: str, role: str, user_name: str) -> DesktopSession:
        now = time.monotonic()
        sess = DesktopSession(
            session_id=secrets.token_urlsafe(32),
            user_id=user_id,
            role=role,
            user_name=user_name,
            csrf_token=secrets.token_urlsafe(32),
            created_at=now,
            expires_at=now + self.SESSION_TTL_SECONDS,
        )
        with self._lock:
            expired = [k for k, v in self._sessions.items() if v.expires_at <= now]
            for k in expired:
                self._sessions.pop(k, None)
            self._sessions[sess.session_id] = sess
        return sess

    def get(self, session_id: Optional[str]) -> Optional[DesktopSession]:
        if not session_id:
            return None
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess is None:
                return None
            if time.monotonic() > sess.expires_at:
                self._sessions.pop(session_id, None)
                return None
            sess.expires_at = time.monotonic() + self.SESSION_TTL_SECONDS
            return sess

    def revoke(self, session_id: Optional[str]) -> None:
        if not session_id:
            return
        with self._lock:
            self._sessions.pop(session_id, None)

    def revoke_all(self) -> None:
        with self._lock:
            self._sessions.clear()


# ---------------------------------------------------------------------------
# Pure ASGI Loopback, Host, Origin, Sec-Fetch-Site, and Security-Header Defense
# ---------------------------------------------------------------------------


def _parse_authority(raw_host: str) -> tuple[str, Optional[int]]:
    val = raw_host.strip().lower()
    if val.startswith("["):
        end = val.find("]")
        if end == -1:
            return ("", None)
        host = val[1:end]
        rest = val[end + 1:]
        if rest.startswith(":") and rest[1:].isdigit():
            return (host, int(rest[1:]))
        return (host, None)
    if ":" in val:
        host, _, port_str = val.partition(":")
        if port_str.isdigit():
            return (host, int(port_str))
        return ("", None)
    return (val, None)


class _LoopbackSecurityMiddleware:
    """Rejects DNS rebinding, external origins, non-loopback peers, and injects hard security headers."""

    def __init__(self, app: Any, *, allow_testclient: bool = False) -> None:
        self.app = app
        self.allow_testclient = allow_testclient

    async def __call__(self, scope: dict[str, Any], receive: Callable[[], Awaitable[dict[str, Any]]], send: Callable[[dict[str, Any]], Awaitable[None]]) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        client = scope.get("client")
        client_host = str(client[0]) if client else ""
        allowed_clients = {"127.0.0.1", "::1"}
        if self.allow_testclient:
            allowed_clients.add("testclient")
        if client_host not in allowed_clients:
            await self._deny(send, 403, "loopback_only", "Desktop server accepts loopback connections only.")
            return

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        fast_app = scope.get("app")
        bound_port: Optional[int] = getattr(getattr(fast_app, "state", None), "bound_port", None)

        allowed_hostnames = {"127.0.0.1", "localhost", "::1"}
        if self.allow_testclient:
            allowed_hostnames.add("testserver")

        raw_host = headers.get("host", "")
        host_name, host_port = _parse_authority(raw_host)
        if host_name not in allowed_hostnames:
            await self._deny(send, 403, "forbidden_host", "Untrusted Host header rejected.")
            return
        if bound_port is not None and host_port != bound_port:
            await self._deny(send, 403, "forbidden_host_port", "Host port mismatch rejected.")
            return

        origin = headers.get("origin")
        if origin is not None:
            if not self._is_allowed_origin(origin, allowed_hostnames, bound_port):
                await self._deny(send, 403, "forbidden_origin", "Cross-origin desktop request blocked.")
                return

        method = str(scope.get("method", "GET")).upper()
        if origin is None and method in MUTATING_METHODS:
            referer = headers.get("referer")
            if referer is not None and not self._is_allowed_origin(referer, allowed_hostnames, bound_port):
                await self._deny(send, 403, "forbidden_referer", "Cross-site referer blocked.")
                return

        sec_fetch_site = headers.get("sec-fetch-site", "").strip().lower()
        if sec_fetch_site and sec_fetch_site not in ("same-origin", "same-site", "none"):
            await self._deny(send, 403, "cross_site_blocked", "Cross-site fetch metadata rejected.")
            return

        path = str(scope.get("path", "/"))
        is_api = path.startswith("/desktop/api/")

        async def send_with_headers(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                hdrs = list(message.get("headers", []))
                extra: list[tuple[bytes, bytes]] = [
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"DENY"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"cross-origin-resource-policy", b"same-origin"),
                    (
                        b"content-security-policy",
                        b"default-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; "
                        b"style-src 'self' 'unsafe-inline'; script-src 'self'; "
                        b"object-src 'none'; frame-ancestors 'none'; base-uri 'self'",
                    ),
                ]
                if is_api:
                    extra.extend([
                        (b"cache-control", b"no-store, private"),
                        (b"pragma", b"no-cache"),
                    ])
                hdrs.extend(extra)
                message["headers"] = hdrs
            await send(message)

        await self.app(scope, receive, send_with_headers)

    @staticmethod
    def _is_allowed_origin(raw_url: str, allowed_hosts: set[str], bound_port: Optional[int]) -> bool:
        val = raw_url.strip()
        if not val or val.lower() == "null":
            return False
        parsed = urlsplit(val)
        if parsed.scheme != "http":
            return False
        hostname = (parsed.hostname or "").lower()
        if hostname not in allowed_hosts:
            return False
        if bound_port is not None and parsed.port != bound_port:
            return False
        return True

    @staticmethod
    async def _deny(send: Callable[[dict[str, Any]], Awaitable[None]], status: int, error: str, message: str) -> None:
        body = json.dumps({"error": error, "message": message}).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"cache-control", b"no-store, private"),
                (b"x-content-type-options", b"nosniff"),
            ],
        })
        await send({"type": "http.response.body", "body": body, "more_body": False})


# ---------------------------------------------------------------------------
# Request schemas
# ---------------------------------------------------------------------------


class SessionExchangeRequest(BaseModel):
    bootstrap_token: Optional[str] = None
    local_admin_token: Optional[str] = None
    user_id: Optional[str] = None


class SwitchUserRequest(BaseModel):
    user_id: str
    local_admin_token: Optional[str] = None


class SetupDraftRequest(BaseModel):
    updates: dict[str, Any] = Field(default_factory=dict)


class ValidateFolderRequest(BaseModel):
    storage_dir: str
    existing_used_bytes: int = 0


class SetupApplyRequest(BaseModel):
    mode: str = "fresh"
    server_name: Optional[str] = None
    owner_name: Optional[str] = "Owner"
    data_dir: Optional[str] = None
    storage_dir: Optional[str] = None
    port: int = 8443
    allocation_bytes: Optional[int] = None
    preferred_lan_ip: Optional[str] = None
    power_mode: str = "smart"
    autostart: bool = True
    confirm_use_existing: bool = False
    auto_start: bool = True


class OpenPairingRequest(BaseModel):
    duration_minutes: int = 10
    rotate: bool = False
    selected_ip: Optional[str] = None


class SelectInterfaceRequest(BaseModel):
    ip: str


class UpdateDeviceRequest(BaseModel):
    name: Optional[str] = None
    role: Optional[str] = None


class PowerModeRequest(BaseModel):
    mode: str


class AutostartRequest(BaseModel):
    enabled: bool


class ExportDiagnosticsRequest(BaseModel):
    destination: Optional[str] = None


# ---------------------------------------------------------------------------
# FastAPI Desktop Application Factory
# ---------------------------------------------------------------------------


def _read_config(paths: ServerPaths) -> dict[str, Any]:
    if not paths.config_path.is_file():
        return {}
    try:
        loaded = json.loads(paths.config_path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def _save_config_updates(paths: ServerPaths, updates: dict[str, Any]) -> dict[str, Any]:
    cfg = _read_config(paths)
    cfg.update(updates)
    paths.config_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = paths.config_path.with_name(f".{paths.config_path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    os.replace(tmp, paths.config_path)
    return cfg


def _get_owner_identity(runtime: EmbeddedServerRuntime) -> tuple[str, str]:
    """Return (user_id, display_name) for the primary active owner if present."""
    ctx = runtime.runtime_context
    if ctx is not None and ctx.db is not None:
        users = ctx.db.list_users()
        for u in users:
            if u.role == "owner" and u.status == "active":
                return (u.id, u.display_name or u.name)
    if runtime.paths.db_path.is_file():
        db = Database(runtime.paths.db_path)
        try:
            for u in db.list_users():
                if u.role == "owner" and u.status == "active":
                    return (u.id, u.display_name or u.name)
        finally:
            db.close_all()
    return ("local-owner", "Owner")


def create_desktop_app(
    runtime: EmbeddedServerRuntime,
    *,
    existing_candidate_dirs: Optional[Sequence[Path | str]] = None,
    update_pointer: bool = True,
    autostart_manager: Optional[AutostartManager] = None,
    allow_testclient: bool = False,
    bootstrap_ttl_seconds: float = 15.0,
) -> FastAPI:
    """Create the loopback-only desktop API + frontend FastAPI app."""
    app = FastAPI(title="PiPhotos Desktop Control", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.allow_testclient = allow_testclient
    app.state.bound_port = None
    app.state.runtime = runtime
    app.state.bootstrap_store = _BootstrapStore(default_ttl=bootstrap_ttl_seconds)
    app.state.session_store = _SessionStore()
    app.state.autostart_manager = autostart_manager

    wizard = SetupWizardService(
        data_dir=runtime.paths.data_dir,
        update_pointer=update_pointer,
        autostart_manager=autostart_manager,
    )
    app.state.wizard = wizard

    app.add_middleware(_LoopbackSecurityMiddleware, allow_testclient=allow_testclient)

    frontend_dir = Path(__file__).resolve().parent / "frontend"
    if (frontend_dir / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=str(frontend_dir / "assets")), name="desktop-assets")

    def _with_db(fn: Callable[[Database], Any]) -> Any:
        ctx = runtime.runtime_context
        if ctx is not None and ctx.db is not None:
            return fn(ctx.db)
        if not runtime.paths.db_path.is_file():
            raise HTTPException(status_code=409, detail={"error": "not_configured", "message": "Server database is not initialized yet."})
        db = Database(runtime.paths.db_path)
        try:
            return fn(db)
        finally:
            db.close_all()

    def _require_session(request: Request) -> DesktopSession:
        sess_id = request.cookies.get(SESSION_COOKIE_NAME)
        sess = app.state.session_store.get(sess_id)
        if sess is None:
            raise HTTPException(status_code=401, detail={"error": "unauthenticated", "message": "Desktop session required."})
        if request.method.upper() in MUTATING_METHODS:
            supplied_csrf = request.headers.get(CSRF_HEADER_NAME, "")
            if not supplied_csrf or not hmac.compare_digest(supplied_csrf, sess.csrf_token):
                raise HTTPException(status_code=403, detail={"error": "csrf_invalid", "message": "Missing or invalid CSRF token."})
        return sess

    def _require_owner(sess: DesktopSession = Depends(_require_session)) -> DesktopSession:
        if sess.role != "owner":
            raise HTTPException(status_code=403, detail={"error": "owner_required", "message": "Owner privilege is required for server management."})
        return sess

    def _pairing_snapshot(selected_ip_override: Optional[str] = None) -> dict[str, Any]:
        cfg = _read_config(runtime.paths)
        pref_ip = selected_ip_override or cfg.get("preferred_lan_ip") or None
        chosen_ip, interfaces = select_preferred_lan_ip(pref_ip)
        st = runtime.status()
        fp = runtime.tls_fingerprint or (get_cert_fingerprint(runtime.paths.cert_path) if runtime.paths.cert_path.is_file() else "")
        ctx = runtime.runtime_context
        p_state: dict[str, Any] = {
            "active": False,
            "code": None,
            "remaining_seconds": 0,
            "failed_attempts": 0,
            "max_failed_attempts": 5,
        }
        if ctx is not None and ctx.pairing is not None:
            p_state = ctx.pairing.get_status()

        qr_payload: Optional[str] = None
        if p_state["active"] and p_state["code"] is not None:
            qr_payload = json.dumps(
                {
                    "host": chosen_ip,
                    "port": int(st.port or cfg.get("port") or 8443),
                    "tls_fp": fp,
                    "code": str(p_state["code"]),
                },
                separators=(",", ":"),
            )

        return {
            "server_running": st.state in (RuntimeState.ONLINE.value, RuntimeState.DEGRADED.value),
            "runtime_state": st.state,
            "active": bool(p_state["active"]),
            "code": str(p_state["code"]) if p_state["code"] is not None else None,
            "remaining_seconds": int(p_state["remaining_seconds"]),
            "failed_attempts": int(p_state["failed_attempts"]),
            "max_failed_attempts": int(p_state["max_failed_attempts"]),
            "selected_ip": chosen_ip,
            "port": int(st.port or cfg.get("port") or 8443),
            "server_id": st.server_id,
            "server_name": st.server_name,
            "tls_fingerprint": fp,
            "interfaces": interfaces,
            "qr_payload": qr_payload,
        }

    # -- Shell HTML --

    @app.get("/", response_class=HTMLResponse)
    async def desktop_index() -> HTMLResponse:
        index_file = frontend_dir / "index.html"
        if index_file.is_file():
            return HTMLResponse(index_file.read_text(encoding="utf-8"))
        return HTMLResponse(
            "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<title>PiPhotos Desktop</title></head>"
            "<body><main id='app'><h1>PiPhotos Desktop Server</h1></main></body></html>"
        )

    # -- Session Auth Endpoints --

    @app.exception_handler(Exception)
    async def unhandled_desktop_error(_request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled error on desktop endpoint")
        return JSONResponse(
            status_code=500,
            content={"detail": {"error": "internal_error", "message": f"Internal desktop error: {type(exc).__name__}"}},
        )

    @app.post("/desktop/api/auth/session")
    async def exchange_session(req: SessionExchangeRequest, response: Response) -> dict[str, Any]:
        store: _BootstrapStore = app.state.bootstrap_store
        sessions: _SessionStore = app.state.session_store

        user_id = "local-owner"
        role = "owner"
        user_name = "Owner"

        if req.bootstrap_token:
            ticket = store.consume(req.bootstrap_token)
            if ticket is None:
                raise HTTPException(status_code=401, detail={"error": "invalid_bootstrap", "message": "Bootstrap token is invalid, expired, or already used."})
            if ticket.user_id == "local-owner":
                user_id, user_name = _get_owner_identity(runtime)
            else:
                user_id = ticket.user_id
                user_name = ticket.user_name
            role = ticket.role
        elif req.local_admin_token:
            tok_path = runtime.paths.local_admin_token_path
            if not tok_path.is_file() or not verify_local_admin_token(req.local_admin_token, tok_path):
                raise HTTPException(status_code=401, detail={"error": "invalid_credentials", "message": "Invalid local admin token."})
            user_id, user_name = _get_owner_identity(runtime)
            if req.user_id and req.user_id != user_id:
                def _lookup(db: Database) -> Any:
                    return db.get_user(str(req.user_id))
                target = _with_db(_lookup)
                if target is None or target.status != "active":
                    raise HTTPException(status_code=404, detail={"error": "user_not_found", "message": "Requested user not found."})
                user_id = target.id
                role = target.role
                user_name = target.display_name or target.name
        else:
            raise HTTPException(status_code=401, detail={"error": "missing_credentials", "message": "Bootstrap token or local admin token is required."})

        sess = sessions.create(user_id=user_id, role=role, user_name=user_name)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=sess.session_id,
            httponly=True,
            samesite="strict",
            secure=False,
            path="/",
            max_age=int(_SessionStore.SESSION_TTL_SECONDS),
        )
        return {
            "authenticated": True,
            "user_id": sess.user_id,
            "role": sess.role,
            "user_name": sess.user_name,
            "csrf_token": sess.csrf_token,
        }

    @app.get("/desktop/api/auth/me")
    async def auth_me(sess: DesktopSession = Depends(_require_session)) -> dict[str, Any]:
        return {
            "authenticated": True,
            "user_id": sess.user_id,
            "role": sess.role,
            "user_name": sess.user_name,
            "csrf_token": sess.csrf_token,
        }

    @app.post("/desktop/api/auth/logout")
    async def auth_logout(request: Request, response: Response, sess: DesktopSession = Depends(_require_session)) -> dict[str, Any]:
        app.state.session_store.revoke(sess.session_id)
        response.delete_cookie(SESSION_COOKIE_NAME, path="/", httponly=True, samesite="strict")
        return {"authenticated": False}

    @app.post("/desktop/api/auth/switch-user")
    async def switch_user(
        req: SwitchUserRequest,
        response: Response,
        sess: DesktopSession = Depends(_require_session),
    ) -> dict[str, Any]:
        # Switching INTO owner from a member session requires verified local_admin_token.
        def _lookup(db: Database) -> Any:
            return db.get_user(req.user_id)

        target = _with_db(_lookup)
        if target is None or target.status != "active":
            raise HTTPException(status_code=404, detail={"error": "user_not_found", "message": "User not found."})
        if target.role == "owner" and sess.role != "owner":
            tok_path = runtime.paths.local_admin_token_path
            if not req.local_admin_token or not tok_path.is_file() or not verify_local_admin_token(req.local_admin_token, tok_path):
                raise HTTPException(status_code=403, detail={"error": "owner_reauth_required", "message": "Local admin verification required to switch back to owner."})

        app.state.session_store.revoke(sess.session_id)
        new_sess = app.state.session_store.create(
            user_id=target.id,
            role=target.role,
            user_name=target.display_name or target.name,
        )
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=new_sess.session_id,
            httponly=True,
            samesite="strict",
            secure=False,
            path="/",
            max_age=int(_SessionStore.SESSION_TTL_SECONDS),
        )
        return {
            "authenticated": True,
            "user_id": new_sess.user_id,
            "role": new_sess.role,
            "user_name": new_sess.user_name,
            "csrf_token": new_sess.csrf_token,
        }

    # -- Setup Wizard Endpoints --

    @app.get("/desktop/api/setup/status")
    async def setup_status(sess: DesktopSession = Depends(_require_owner)) -> dict[str, Any]:
        existing = detect_existing_installations(candidate_dirs=existing_candidate_dirs)
        drives = list_available_drives()
        draft = wizard.get_state()
        return {
            "is_configured": wizard.is_configured(),
            "draft": draft,
            "existing_installations": existing,
            "drives": drives,
        }

    @app.post("/desktop/api/setup/draft")
    async def setup_save_draft(req: SetupDraftRequest, sess: DesktopSession = Depends(_require_owner)) -> dict[str, Any]:
        return wizard.save_draft(req.updates)

    @app.post("/desktop/api/setup/validate-folder")
    async def setup_validate_folder(req: ValidateFolderRequest, sess: DesktopSession = Depends(_require_owner)) -> dict[str, Any]:
        try:
            return validate_storage_folder(req.storage_dir, existing_used_bytes=req.existing_used_bytes)
        except SetupError as exc:
            raise HTTPException(status_code=400, detail={"error": exc.code, "message": exc.message, **exc.details}) from exc

    @app.post("/desktop/api/setup/apply")
    async def setup_apply(req: SetupApplyRequest, sess: DesktopSession = Depends(_require_owner)) -> dict[str, Any]:
        try:
            result = wizard.apply_setup(
                req.model_dump(exclude={"confirm_use_existing", "auto_start"}),
                confirm_use_existing=req.confirm_use_existing,
            )
        except SetupError as exc:
            status = 409 if exc.code == "existing_installation_detected" else 400
            raise HTTPException(status_code=status, detail={"error": exc.code, "message": exc.message, **exc.details}) from exc

        runtime.refresh_paths(wizard.paths.data_dir)
        runtime.power_manager.set_mode(req.power_mode)
        rt_status = runtime.status()
        if req.auto_start:
            rt_status = runtime.restart() if rt_status.state in (RuntimeState.ONLINE.value, RuntimeState.DEGRADED.value) else runtime.start()

        return {
            "setup": result,
            "runtime": rt_status.to_dict(),
        }

    # -- Runtime & Server Control Endpoints --

    @app.get("/desktop/api/runtime/status")
    async def get_runtime_status(sess: DesktopSession = Depends(_require_owner)) -> dict[str, Any]:
        st = runtime.status()
        cfg = _read_config(runtime.paths)
        pref_ip, interfaces = select_preferred_lan_ip(cfg.get("preferred_lan_ip"))
        stats = {
            "file_count": 0,
            "used_bytes": 0,
            "user_count": 0,
            "device_count": 0,
            "allocation_bytes": int(cfg.get("node_allocation_bytes") or 0),
        }
        if runtime.is_configured:
            def _load_stats(db: Database) -> dict[str, int]:
                users = db.list_users()
                active_users = [u for u in users if u.status == "active"]
                dev_count = sum(len(db.list_devices(u.id)) for u in active_users)
                fcount = sum(db.user_file_count(u.id) for u in active_users)
                return {
                    "file_count": fcount,
                    "used_bytes": db.total_storage_used(),
                    "user_count": len(active_users),
                    "device_count": dev_count,
                    "allocation_bytes": int(cfg.get("node_allocation_bytes") or 0),
                }
            stats = _with_db(_load_stats)

        auto_status = app.state.autostart_manager.status() if app.state.autostart_manager is not None else {"supported": False, "enabled": bool(cfg.get("autostart", False))}
        return {
            **st.to_dict(),
            "is_configured": runtime.is_configured,
            "preferred_lan_ip": pref_ip,
            "interfaces": interfaces,
            "power_mode": runtime.power_manager.status(),
            "autostart": auto_status,
            "stats": stats,
        }

    @app.post("/desktop/api/runtime/start")
    async def runtime_start(sess: DesktopSession = Depends(_require_owner)) -> dict[str, Any]:
        return runtime.start().to_dict()

    @app.post("/desktop/api/runtime/stop")
    async def runtime_stop(sess: DesktopSession = Depends(_require_owner)) -> dict[str, Any]:
        return runtime.stop().to_dict()

    @app.post("/desktop/api/runtime/restart")
    async def runtime_restart(sess: DesktopSession = Depends(_require_owner)) -> dict[str, Any]:
        return runtime.restart().to_dict()

    # -- Pairing & QR Endpoints --

    @app.get("/desktop/api/pairing/status")
    async def pairing_status(ip: Optional[str] = None, sess: DesktopSession = Depends(_require_owner)) -> dict[str, Any]:
        return _pairing_snapshot(selected_ip_override=ip)

    @app.post("/desktop/api/pairing/open")
    async def pairing_open(req: OpenPairingRequest, sess: DesktopSession = Depends(_require_owner)) -> dict[str, Any]:
        ctx = runtime.runtime_context
        if ctx is None or ctx.pairing is None:
            raise HTTPException(status_code=409, detail={"error": "server_offline", "message": "Start the PiPhotos server before opening phone pairing."})
        if req.selected_ip:
            _save_config_updates(runtime.paths, {"preferred_lan_ip": req.selected_ip})
        current = ctx.pairing.get_status()
        if req.rotate or not current["active"]:
            ctx.pairing.open_pairing(duration_minutes=max(1, min(req.duration_minutes, 60)))
            runtime.record_activity("pairing", "Opened 10-minute phone pairing window")
        return _pairing_snapshot(selected_ip_override=req.selected_ip)

    @app.post("/desktop/api/pairing/cancel")
    async def pairing_cancel(sess: DesktopSession = Depends(_require_owner)) -> dict[str, Any]:
        ctx = runtime.runtime_context
        if ctx is not None and ctx.pairing is not None:
            ctx.pairing.close()
            runtime.record_activity("pairing", "Cancelled active pairing window")
        return _pairing_snapshot()

    @app.post("/desktop/api/pairing/interface")
    async def pairing_select_interface(req: SelectInterfaceRequest, sess: DesktopSession = Depends(_require_owner)) -> dict[str, Any]:
        try:
            addr = ipaddress.IPv4Address(req.ip.strip())
            if addr.is_loopback:
                raise ValueError("Loopback address cannot be paired from a phone.")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"error": "invalid_ip", "message": f"Invalid LAN IPv4 address: {exc}"}) from exc

        clean_ip = str(addr)
        _save_config_updates(runtime.paths, {"preferred_lan_ip": clean_ip})
        return _pairing_snapshot(selected_ip_override=clean_ip)

    @app.get("/desktop/api/pairing/qr.svg")
    async def pairing_qr_svg(
        ip: Optional[str] = None,
        mode: str = "pair",
        sess: DesktopSession = Depends(_require_owner),
    ) -> Response:
        snap = _pairing_snapshot(selected_ip_override=ip)
        if mode == "server":
            payload = json.dumps(
                {
                    "host": snap["selected_ip"],
                    "port": snap["port"],
                    "tls_fp": snap["tls_fingerprint"],
                },
                separators=(",", ":"),
            )
        else:
            if not snap["qr_payload"]:
                raise HTTPException(status_code=409, detail={"error": "pairing_not_active", "message": "Open pairing first to generate a pairing QR code."})
            payload = str(snap["qr_payload"])

        svg = generate_qr_svg(payload)
        return Response(content=svg, media_type="image/svg+xml")

    # -- Device Management Endpoints (files always preserved on revoke/rename) --

    @app.get("/desktop/api/admin/devices")
    async def list_devices(sess: DesktopSession = Depends(_require_owner)) -> dict[str, Any]:
        def _query(db: Database) -> dict[str, Any]:
            devices = db.list_all_devices()
            users = [
                {
                    "id": u.id,
                    "name": u.display_name or u.name,
                    "role": u.role,
                    "status": u.status,
                }
                for u in db.list_users()
            ]
            return {"devices": devices, "users": users}
        return _with_db(_query)

    @app.patch("/desktop/api/admin/devices/{device_id}")
    async def update_device(device_id: str, req: UpdateDeviceRequest, sess: DesktopSession = Depends(_require_owner)) -> dict[str, Any]:
        def _apply(db: Database) -> dict[str, Any]:
            dev = db.get_device(device_id)
            if dev is None:
                raise HTTPException(status_code=404, detail={"error": "device_not_found", "message": "Device not found."})

            if req.name is not None:
                try:
                    updated = db.rename_device(device_id, req.name)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail={"error": "invalid_device_name", "message": str(exc)}) from exc
                if updated is not None:
                    dev = updated
                    db.audit(sess.user_id, "device_rename", device_id, f"Renamed device to '{updated.name}'")
                    runtime.record_activity("device", f"Renamed device '{updated.name}'")

            if req.role is not None:
                if req.role not in ("manage", "backup"):
                    raise HTTPException(status_code=400, detail={"error": "invalid_role", "message": "Device role must be 'manage' or 'backup'."})
                current_role = db.get_device_token_role(device_id) or "backup"
                if current_role == "manage" and req.role == "backup":
                    user = db.get_user(dev.user_id)
                    if user and user.role == "owner" and db.count_user_manage_devices(dev.user_id) <= 1:
                        # Owner still manages via desktop UI; warn/allow or protect last mobile manager?
                        pass
                db.set_device_token_role(device_id, req.role)
                db.audit(sess.user_id, "device_role", device_id, f"Set device role to '{req.role}'")

            matching = [d for d in db.list_all_devices() if d["id"] == device_id]
            return {"device": matching[0] if matching else {"id": device_id, "name": dev.name}}

        return _with_db(_apply)

    @app.delete("/desktop/api/admin/devices/{device_id}")
    async def revoke_device(device_id: str, sess: DesktopSession = Depends(_require_owner)) -> dict[str, Any]:
        def _apply(db: Database) -> dict[str, Any]:
            dev = db.get_device(device_id)
            if dev is None:
                raise HTTPException(status_code=404, detail={"error": "device_not_found", "message": "Device not found."})
            dev_name = dev.name
            db.delete_device(device_id)
            db.audit(sess.user_id, "device_revoke", device_id, f"Revoked device '{dev_name}' (files preserved)")
            runtime.record_activity("device", f"Revoked device '{dev_name}' (backed-up photos kept)")
            return {"deleted": True, "device_id": device_id, "files_preserved": True}

        return _with_db(_apply)

    # -- Settings, Activity & Diagnostics --

    @app.post("/desktop/api/settings/power-mode")
    async def set_power_mode(req: PowerModeRequest, sess: DesktopSession = Depends(_require_owner)) -> dict[str, Any]:
        try:
            mode = runtime.power_manager.set_mode(req.mode)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"error": "invalid_power_mode", "message": str(exc)}) from exc
        if runtime.is_configured:
            _save_config_updates(runtime.paths, {"power_mode": mode})
        return {"power_mode": runtime.power_manager.status()}

    @app.post("/desktop/api/settings/autostart")
    async def set_autostart(req: AutostartRequest, sess: DesktopSession = Depends(_require_owner)) -> dict[str, Any]:
        mgr: Optional[AutostartManager] = app.state.autostart_manager
        if mgr is not None:
            if req.enabled:
                mgr.enable()
            else:
                mgr.disable()
            status = mgr.status()
        else:
            status = {"supported": False, "enabled": req.enabled}
        if runtime.is_configured:
            _save_config_updates(runtime.paths, {"autostart": req.enabled})
        return {"autostart": status}

    @app.get("/desktop/api/activity")
    async def get_activity(limit: int = 50, sess: DesktopSession = Depends(_require_owner)) -> dict[str, Any]:
        events = list(runtime.recent_activities(limit=limit))
        if runtime.is_configured:
            def _audit(db: Database) -> list[dict[str, Any]]:
                with db._cursor() as cur:
                    cur.execute(
                        "SELECT created_at, actor_id, action, target_id, detail FROM audit_log ORDER BY id DESC LIMIT ?",
                        (max(1, min(int(limit), 200)),),
                    )
                    return [
                        {
                            "timestamp": r["created_at"],
                            "kind": str(r["action"]),
                            "message": str(r["detail"] or f"{r['action']} ({r['target_id']})"),
                            "actor": str(r["actor_id"]),
                        }
                        for r in cur.fetchall()
                    ]
            try:
                events.extend(_with_db(_audit))
            except Exception:
                pass
        events.sort(key=lambda e: str(e.get("timestamp", "")), reverse=True)
        return {"events": events[:max(1, min(limit, 200))]}

    @app.post("/desktop/api/diagnostics/export")
    async def export_diagnostics(req: ExportDiagnosticsRequest, sess: DesktopSession = Depends(_require_owner)) -> dict[str, Any]:
        st_dict = runtime.status().to_dict()
        pwr_dict = runtime.power_manager.status()
        dest = (
            Path(req.destination)
            if req.destination
            else runtime.paths.logs_dir / f"piphotos-diagnostics-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}.json"
        )
        out = export_diagnostics_file(
            dest,
            runtime.paths,
            runtime_status=st_dict,
            power_status=pwr_dict,
        )
        report = json.loads(out.read_text(encoding="utf-8"))
        return {"path": str(out), "report": report}

    register_desktop_admin_routes(
        app,
        runtime,
        with_db=_with_db,
        require_owner=_require_owner,
        read_config=_read_config,
        save_config_updates=_save_config_updates,
        qr_svg_fn=generate_qr_svg,
    )

    register_desktop_gallery_routes(
        app,
        runtime,
        with_db=_with_db,
        require_session=_require_session,
    )

    register_desktop_recovery_routes(
        app,
        runtime,
        with_db=_with_db,
        require_session=_require_session,
        require_owner=_require_owner,
    )

    return app


# ---------------------------------------------------------------------------
# Threaded Loopback Uvicorn Wrapper for Embedded Desktop Shell
# ---------------------------------------------------------------------------


class _EmbeddedDesktopUvicorn(uvicorn.Server):
    def install_signal_handlers(self) -> None:
        return


class DesktopServer:
    """Runs the loopback-only Desktop FastAPI app on 127.0.0.1:<ephemeral_port>."""

    def __init__(
        self,
        runtime: EmbeddedServerRuntime,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        existing_candidate_dirs: Optional[Sequence[Path | str]] = None,
        update_pointer: bool = True,
        autostart_manager: Optional[AutostartManager] = None,
        bootstrap_ttl_seconds: float = 15.0,
    ) -> None:
        self.host = host
        self._requested_port = port
        self.runtime = runtime
        self.app = create_desktop_app(
            runtime,
            existing_candidate_dirs=existing_candidate_dirs,
            update_pointer=update_pointer,
            autostart_manager=autostart_manager,
            allow_testclient=False,
            bootstrap_ttl_seconds=bootstrap_ttl_seconds,
        )
        self._server: Optional[_EmbeddedDesktopUvicorn] = None
        self._thread: Optional[threading.Thread] = None
        self._port: int = 0
        self._sock: Optional[socket.socket] = None

    @property
    def port(self) -> int:
        return self._port

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self._port}"

    def issue_bootstrap_token(
        self,
        *,
        user_id: str = "local-owner",
        role: str = "owner",
        user_name: str = "Owner",
        ttl_seconds: Optional[float] = None,
    ) -> str:
        store: _BootstrapStore = self.app.state.bootstrap_store
        return store.issue(user_id=user_id, role=role, user_name=user_name, ttl_seconds=ttl_seconds)

    def start(self, timeout: float = 10.0) -> str:
        if self._thread is not None and self._thread.is_alive():
            return self.base_url

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        sock.bind((self.host, self._requested_port))
        sock.listen(64)
        self._sock = sock
        self._port = int(sock.getsockname()[1])
        self.app.state.bound_port = self._port

        uv_cfg = uvicorn.Config(
            app=self.app,
            host=self.host,
            port=self._port,
            log_level="warning",
            access_log=False,
            loop="asyncio",
        )
        server = _EmbeddedDesktopUvicorn(uv_cfg)
        self._server = server

        def _worker() -> None:
            try:
                server.run(sockets=[sock])
            except SystemExit:
                pass
            except Exception as exc:
                logger.warning("Desktop loopback server exited unexpectedly: %s", exc)

        t = threading.Thread(target=_worker, name="piphotos-desktop-http", daemon=True)
        self._thread = t
        t.start()

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if getattr(server, "started", False):
                return self.base_url
            if not t.is_alive():
                break
            time.sleep(0.02)

        raise RuntimeError("Desktop loopback server failed to become ready within timeout.")

    def stop(self, timeout: float = 5.0) -> None:
        self.app.state.session_store.revoke_all()
        media_engine = getattr(self.app.state, "media_engine", None)
        if media_engine is not None:
            try:
                media_engine.close()
            except Exception:
                pass
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self._server = None
