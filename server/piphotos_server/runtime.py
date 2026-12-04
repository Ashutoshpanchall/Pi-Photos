"""Embedded server lifecycle controller for PiPhotos Windows desktop & service runtimes."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import socket
import ssl
import sys
import threading
import time
import urllib.request
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Generator, Optional

import uvicorn

from tls_cert import generate_self_signed_cert, get_cert_fingerprint, get_local_ipv4_addresses

from .paths import ServerPaths, resolve_paths
from .windows_integration import LibraryLock, LibraryLockError, PowerAssertionManager

logger = logging.getLogger("piphotos_server.runtime")


class RuntimeState(str, Enum):
    NOT_CONFIGURED = "not_configured"
    STARTING = "starting"
    ONLINE = "online"
    DEGRADED = "degraded"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"


@dataclass(frozen=True)
class RuntimeStatus:
    state: str
    ready: bool
    port: int
    host: str
    server_id: str
    server_name: str
    storage_mounted: bool
    active_uploads: int
    started_at: Optional[float]
    uptime_seconds: float
    bind_address: str
    lan_urls: list[str]
    tls_fingerprint: str
    data_dir: str
    storage_dir: str
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    hint: Optional[str] = None
    degraded_reason: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class _EmbeddedUvicornServer(uvicorn.Server):
    """Uvicorn Server subclass safe for execution on controlled background threads."""

    @contextlib.contextmanager
    def capture_signals(self) -> Generator[None, None, None]:
        # Background threads cannot register OS signal handlers and we shut down via should_exit.
        yield


def _check_port_available(host: str, port: int) -> tuple[bool, Optional[str]]:
    """Test whether (host, port) can be bound exclusively without another listener."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        bind_host = "0.0.0.0" if host in ("0.0.0.0", "") else host
        sock.bind((bind_host, port))
        return True, None
    except OSError as exc:
        return False, str(exc)
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _probe_loopback_identity(port: int, timeout: float = 2.0) -> Optional[dict[str, Any]]:
    """Query local HTTPS /api/v1/info to confirm THIS server instance is responding."""
    ctx = ssl._create_unverified_context()
    url = f"https://127.0.0.1:{port}/api/v1/info"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "PiPhotos-RuntimeProbe"})
        with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    return None


def _validate_existing_tls_pair(cert_path: Path, key_path: Path) -> tuple[bool, str]:
    """Verify existing cert.pem / key.pem can be loaded safely without silent overwrite."""
    if cert_path.exists() != key_path.exists():
        return False, "Incomplete TLS files (cert.pem and key.pem must both exist together)."
    if not cert_path.exists():
        return True, ""
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization
        x509.load_pem_x509_certificate(cert_path.read_bytes())
        serialization.load_pem_private_key(key_path.read_bytes(), password=None)
        return True, ""
    except Exception as exc:
        return False, f"TLS certificate or private key is invalid/unreadable: {exc}"


class EmbeddedServerRuntime:
    """In-process lifecycle controller managing the PiPhotos FastAPI/Uvicorn server."""

    def __init__(
        self,
        data_dir: Optional[Path | str] = None,
        power_manager: Optional[PowerAssertionManager] = None,
    ) -> None:
        self._explicit_data_dir = Path(data_dir).expanduser().resolve() if data_dir is not None else None
        self.paths: ServerPaths = resolve_paths(data_dir=self._explicit_data_dir)
        self.power_manager = power_manager or PowerAssertionManager(mode="smart")

        self._op_lock = threading.RLock()
        self._state_lock = threading.Lock()
        self._state: RuntimeState = (
            RuntimeState.STOPPED
            if (self.paths.config_path.is_file() and self.paths.db_path.is_file())
            else RuntimeState.NOT_CONFIGURED
        )
        self._ready: bool = False
        self._error_code: Optional[str] = None
        self._error_message: Optional[str] = None
        self._hint: Optional[str] = None
        self._degraded_reason: Optional[str] = None

        self._port: int = 8443
        self._host: str = "0.0.0.0"
        self._server_name: str = "Home Vault"
        self._server_id: str = ""
        self._tls_fingerprint: str = ""
        self._started_at: Optional[float] = None
        self._storage_mounted: bool = False

        self._app = None
        self._uvicorn_server: Optional[_EmbeddedUvicornServer] = None
        self._thread: Optional[threading.Thread] = None
        self._ready_event = threading.Event()
        self._thread_done_event = threading.Event()
        self._thread_error: Optional[str] = None
        self._library_lock: Optional[LibraryLock] = None
        self._listeners: list[Callable[[RuntimeStatus], None]] = []
        self._activities: list[dict[str, Any]] = []

    def refresh_paths(self, data_dir: Optional[Path | str] = None) -> ServerPaths:
        if data_dir is not None:
            self._explicit_data_dir = Path(data_dir).expanduser().resolve()
        self.paths = resolve_paths(data_dir=self._explicit_data_dir)
        with self._state_lock:
            if self._state in (RuntimeState.NOT_CONFIGURED, RuntimeState.STOPPED, RuntimeState.FAILED):
                self._state = (
                    RuntimeState.STOPPED
                    if (self.paths.config_path.is_file() and self.paths.db_path.is_file())
                    else RuntimeState.NOT_CONFIGURED
                )
        return self.paths

    def add_listener(self, cb: Callable[[RuntimeStatus], None]) -> None:
        with self._state_lock:
            if cb not in self._listeners:
                self._listeners.append(cb)

    def remove_listener(self, cb: Callable[[RuntimeStatus], None]) -> None:
        with self._state_lock:
            if cb in self._listeners:
                self._listeners.remove(cb)

    def _emit_status(self) -> None:
        st = self.status()
        with self._state_lock:
            listeners = list(self._listeners)
        for cb in listeners:
            try:
                cb(st)
            except Exception:
                pass

    def _on_upload_activity(self, active_count: int) -> None:
        try:
            self.power_manager.sync_busy(active_count > 0, tag="uploads")
        except Exception:
            pass
        self.record_activity("upload", f"Active uploads changed ({active_count} running)")
        self._emit_status()

    def record_activity(self, kind: str, message: str, detail: Optional[dict[str, Any]] = None) -> None:
        """Append a bounded desktop-visible activity entry."""
        from datetime import datetime, timezone
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "kind": kind,
            "message": message,
            "detail": detail or {},
        }
        with self._state_lock:
            self._activities.insert(0, entry)
            if len(self._activities) > 200:
                del self._activities[200:]

    def recent_activities(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._state_lock:
            return list(self._activities[:max(1, min(limit, 200))])

    def status(self) -> RuntimeStatus:
        with self._state_lock:
            active_count = 0
            storage_mounted = self._storage_mounted
            server_id = self._server_id
            tls_fp = self._tls_fingerprint
            if self._app is not None and hasattr(self._app.state, "runtime_ctx"):
                ctx = self._app.state.runtime_ctx
                active_count = len(ctx.active_uploads)
                if ctx.server_id:
                    server_id = ctx.server_id
                if ctx.storage is not None:
                    storage_mounted = ctx.storage.is_mounted(
                        expected_storage_id=ctx.config.get("expected_storage_id") or None,
                    )
                tls_fp = getattr(self._app.state, "tls_fingerprint", tls_fp) or tls_fp
            started = self._started_at
            uptime = max(0.0, time.time() - started) if (started and self._state in (RuntimeState.ONLINE, RuntimeState.DEGRADED)) else 0.0
            ips = get_local_ipv4_addresses() if self._state in (RuntimeState.ONLINE, RuntimeState.DEGRADED) else []
            urls = [f"https://{ip}:{self._port}" for ip in ips if not ip.startswith("127.")]
            return RuntimeStatus(
                state=self._state.value,
                ready=self._ready,
                port=self._port,
                host=self._host,
                server_id=server_id,
                server_name=self._server_name,
                storage_mounted=storage_mounted,
                active_uploads=active_count,
                started_at=started,
                uptime_seconds=uptime,
                bind_address=f"{self._host}:{self._port}",
                lan_urls=urls,
                tls_fingerprint=tls_fp,
                data_dir=str(self.paths.data_dir),
                storage_dir=str(self.paths.storage_dir),
                error_code=self._error_code,
                error_message=self._error_message,
                hint=self._hint,
                degraded_reason=self._degraded_reason,
            )

    def _set_failed(self, code: str, message: str, hint: Optional[str] = None) -> RuntimeStatus:
        self._release_library_lock()
        self.power_manager.set_server_online(False)
        with self._state_lock:
            self._state = RuntimeState.FAILED
            self._ready = False
            self._error_code = code
            self._error_message = message
            self._hint = hint
            self._degraded_reason = None
        st = self.status()
        self._emit_status()
        return st

    def _release_library_lock(self) -> None:
        if self._library_lock is not None:
            try:
                self._library_lock.release()
            except Exception:
                pass
            self._library_lock = None

    def start(
        self,
        config_override: Optional[dict[str, Any]] = None,
        allow_unconfigured: bool = False,
        enable_mdns: bool = True,
        timeout: float = 15.0,
        drain_timeout: float = 5.0,
    ) -> RuntimeStatus:
        """Validate configuration and launch embedded FastAPI/Uvicorn server on a background thread."""
        with self._op_lock:
            if self._thread is not None and self._thread.is_alive():
                return self.wait_ready(timeout=timeout)

            self.refresh_paths()

            # Reset transient status
            with self._state_lock:
                self._error_code = None
                self._error_message = None
                self._hint = None
                self._degraded_reason = None
                self._ready = False
                self._started_at = None

            cfg: dict[str, Any] = {}
            if self.paths.config_path.is_file():
                try:
                    raw = self.paths.config_path.read_text(encoding="utf-8")
                    cfg = json.loads(raw)
                    if not isinstance(cfg, dict):
                        raise ValueError("config.json root must be a JSON object")
                except Exception as exc:
                    return self._set_failed(
                        "corrupt_config",
                        f"Configuration file at {self.paths.config_path.name} is invalid: {exc}",
                        hint="Fix or restore config.json before starting the server. Existing media files were not modified.",
                    )
            elif not allow_unconfigured and config_override is None:
                with self._state_lock:
                    self._state = RuntimeState.NOT_CONFIGURED
                    self._ready = False
                st = self.status()
                self._emit_status()
                return st

            if config_override:
                cfg.update(config_override)

            if not allow_unconfigured and not self.paths.db_path.is_file() and config_override is None:
                with self._state_lock:
                    self._state = RuntimeState.NOT_CONFIGURED
                    self._ready = False
                st = self.status()
                self._emit_status()
                return st

            port = int(cfg.get("port", 8443))
            if not (1 <= port <= 65535):
                return self._set_failed(
                    "invalid_port",
                    f"Configured port {port} is out of valid range (1-65535).",
                    hint="Choose a valid port such as 8443 in Settings.",
                )

            host = str(cfg.get("host", "0.0.0.0"))
            server_name = str(cfg.get("name", cfg.get("server_name", "Home Vault")))
            cfg_storage = cfg.get("storage")
            if isinstance(cfg_storage, dict):
                cfg_storage = cfg_storage.get("path")
            storage_root = Path(cfg_storage) if cfg_storage else self.paths.storage_dir
            if not storage_root.is_absolute():
                storage_root = (self.paths.data_dir / storage_root).resolve()

            # Check data_dir write permissions cleanly
            try:
                self.paths.data_dir.mkdir(parents=True, exist_ok=True)
                self.paths.certs_dir.mkdir(parents=True, exist_ok=True)
                self.paths.logs_dir.mkdir(parents=True, exist_ok=True)
                probe_f = self.paths.data_dir / f".write_probe_{os.getpid()}"
                probe_f.write_text("ok", encoding="utf-8")
                probe_f.unlink()
            except OSError as exc:
                return self._set_failed(
                    "permission_denied",
                    f"Cannot write to data directory: {exc}",
                    hint="Ensure your Windows account has write access to the data folder.",
                )

            if storage_root.exists() and storage_root.is_file():
                return self._set_failed(
                    "invalid_storage_path",
                    f"Storage path '{storage_root}' points to a file instead of a folder.",
                    hint="Select a valid folder for photo storage.",
                )

            # Acquire exclusive library lock BEFORE binding socket or opening DB
            lock = LibraryLock(self.paths.data_dir)
            try:
                lock.acquire()
            except LibraryLockError as exc:
                return self._set_failed(
                    "library_locked",
                    str(exc),
                    hint="Stop the other PiPhotos instance or legacy background service before starting.",
                )
            self._library_lock = lock

            # Validate TLS certificates cleanly (never silently regenerate over existing certs)
            tls_ok, tls_err = _validate_existing_tls_pair(self.paths.cert_path, self.paths.key_path)
            if not tls_ok:
                return self._set_failed(
                    "invalid_tls",
                    tls_err,
                    hint="Repair or regenerate the server TLS certificate from Diagnostics/Settings (phones will need to re-pair).",
                )
            if not self.paths.cert_path.exists():
                try:
                    fp = generate_self_signed_cert(self.paths.cert_path, self.paths.key_path)
                except Exception as exc:
                    return self._set_failed(
                        "tls_generation_failed",
                        f"Could not generate TLS certificate: {exc}",
                    )
            else:
                fp = get_cert_fingerprint(self.paths.cert_path)

            # Verify port is available cleanly without killing anything on conflict
            avail, bind_err = _check_port_available(host, port)
            if not avail:
                return self._set_failed(
                    "port_in_use",
                    f"Port {port} is already in use ({bind_err}).",
                    hint=f"Close the conflicting application using port {port} or change the PiPhotos port in Settings.",
                )

            # Determine expected server_id before spawning
            expected_sid = ""
            if self.paths.server_id_path.is_file():
                expected_sid = self.paths.server_id_path.read_text(encoding="utf-8").strip()

            with self._state_lock:
                self._port = port
                self._host = host
                self._server_name = server_name
                self._server_id = expected_sid
                self._tls_fingerprint = fp
                self._state = RuntimeState.STARTING

            self._emit_status()

            runtime_cfg = {
                "server_name": server_name,
                "port": port,
                "storage_root": str(storage_root),
                "db_path": str(self.paths.db_path),
                "cert_dir": str(self.paths.certs_dir),
                "default_quota": int(cfg.get("default_quota", 50 * 1024 * 1024 * 1024)),
                "node_allocation_bytes": cfg.get("node_allocation_bytes"),
                "expected_storage_id": cfg.get("expected_storage_id"),
                "config_path": str(self.paths.config_path),
                "local_admin_token_path": str(self.paths.local_admin_token_path),
            }

            from main import create_app

            self._ready_event.clear()
            self._thread_done_event.clear()
            self._thread_error = None

            allow_missing_storage = not allow_unconfigured
            app_inst = create_app(
                custom_config=runtime_cfg,
                enable_mdns=enable_mdns,
                enable_qr=False,
                ready_event=self._ready_event,
                on_activity=self._on_upload_activity,
                sync_globals=False,
                allow_missing_storage=allow_missing_storage,
                drain_timeout=drain_timeout,
            )
            self._app = app_inst

            uvi_cfg = uvicorn.Config(
                app_inst,
                host=host,
                port=port,
                ssl_certfile=str(self.paths.cert_path),
                ssl_keyfile=str(self.paths.key_path),
                access_log=False,
                log_level="warning",
            )
            uvi_server = _EmbeddedUvicornServer(uvi_cfg)
            self._uvicorn_server = uvi_server

            def _serve_worker() -> None:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                try:
                    loop.run_until_complete(uvi_server.serve())
                except SystemExit as exc:
                    if exc.code not in (0, None):
                        self._thread_error = f"Server exited during startup (code {exc.code})."
                except OSError as exc:
                    self._thread_error = f"Socket error: {exc}"
                except BaseException as exc:
                    self._thread_error = f"Server error: {exc}"
                finally:
                    try:
                        loop.run_until_complete(loop.shutdown_asyncgens())
                    except Exception:
                        pass
                    loop.close()
                    self._thread_done_event.set()

            self._thread = threading.Thread(target=_serve_worker, name="piphotos-embedded-uvicorn", daemon=True)
            self._thread.start()

            return self.wait_ready(timeout=timeout)

    def wait_ready(self, timeout: float = 15.0) -> RuntimeStatus:
        """Wait until lifespan initialized, listener is bound, and THIS instance answers /api/v1/info."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._thread_done_event.is_set():
                err = self._thread_error or "Server stopped unexpectedly during startup."
                code = "port_in_use" if ("10048" in err or "Address already in use" in err) else "startup_failed"
                return self._set_failed(code, err, hint="Check logs for details.")

            if (
                self._ready_event.is_set()
                and self._uvicorn_server is not None
                and getattr(self._uvicorn_server, "started", False)
            ):
                app_ref = self._app
                ctx = getattr(app_ref.state, "runtime_ctx", None) if app_ref is not None else None
                expected_sid = ctx.server_id if ctx else self._server_id
                probe = _probe_loopback_identity(self._port, timeout=1.5)
                if probe and (not expected_sid or probe.get("id") == expected_sid):
                    storage_ok = bool(probe.get("storage_mounted", True))
                    mdns_status = ctx.mdns_status if ctx else ""
                    degraded = (not storage_ok) or mdns_status.startswith("FAILED")
                    reasons = []
                    if not storage_ok:
                        reasons.append("Storage folder unavailable or missing mount marker")
                    if mdns_status.startswith("FAILED"):
                        reasons.append(f"mDNS discovery issue ({mdns_status})")

                    with self._state_lock:
                        self._server_id = expected_sid
                        self._started_at = self._started_at or time.time()
                        self._storage_mounted = storage_ok
                        self._degraded_reason = "; ".join(reasons) if reasons else None
                        self._state = RuntimeState.DEGRADED if degraded else RuntimeState.ONLINE
                        self._ready = True
                    self.power_manager.set_server_online(True)
                    st = self.status()
                    self._emit_status()
                    return st

            time.sleep(0.05)

        return self._set_failed(
            "startup_timeout",
            f"Server failed to become ready on port {self._port} within {timeout:.1f}s.",
            hint="Check firewall/port conflicts or inspect diagnostics.",
        )

    def stop(self, timeout: float = 10.0) -> RuntimeStatus:
        """Gracefully drain uploads, shut down Uvicorn, close DB, and release locks."""
        with self._op_lock:
            if self._thread is None and self._library_lock is None:
                with self._state_lock:
                    if self._state != RuntimeState.NOT_CONFIGURED:
                        self._state = RuntimeState.STOPPED
                    self._ready = False
                return self.status()

            with self._state_lock:
                self._state = RuntimeState.STOPPING
                self._ready = False
            self._emit_status()

            if self._app is not None and hasattr(self._app.state, "runtime_ctx"):
                ctx = self._app.state.runtime_ctx
                ctx.draining = True

            if self._uvicorn_server is not None:
                self._uvicorn_server.should_exit = True

            if self._thread is not None:
                self._thread.join(timeout=max(1.0, timeout * 0.7))
                if self._thread.is_alive() and self._uvicorn_server is not None:
                    self._uvicorn_server.force_exit = True
                    self._thread.join(timeout=max(0.5, timeout * 0.3))
                self._thread = None

            if self._app is not None and hasattr(self._app.state, "runtime_ctx"):
                ctx = self._app.state.runtime_ctx
                try:
                    if ctx.db:
                        ctx.db.close_all()
                except Exception:
                    pass

            self._uvicorn_server = None
            self._app = None
            self._release_library_lock()
            self.power_manager.set_server_online(False)

            with self._state_lock:
                self._state = RuntimeState.STOPPED
                self._ready = False
                self._started_at = None
                self._degraded_reason = None
            st = self.status()
            self._emit_status()
            return st

    def restart(
        self,
        config_override: Optional[dict[str, Any]] = None,
        allow_unconfigured: bool = False,
        enable_mdns: bool = True,
        timeout: float = 15.0,
    ) -> RuntimeStatus:
        with self._op_lock:
            self.stop(timeout=min(10.0, timeout))
            return self.start(
                config_override=config_override,
                allow_unconfigured=allow_unconfigured,
                enable_mdns=enable_mdns,
                timeout=timeout,
            )

    @property
    def is_configured(self) -> bool:
        return self.paths.config_path.is_file() and self.paths.db_path.is_file()

    @property
    def runtime_context(self) -> Any:
        """Return active RuntimeContext when running, else None."""
        app_ref = self._app
        if app_ref is None:
            return None
        return getattr(app_ref.state, "runtime_ctx", None)

    @property
    def tls_fingerprint(self) -> str:
        app_ref = self._app
        if app_ref is not None:
            fp = getattr(app_ref.state, "tls_fingerprint", None)
            if fp:
                return str(fp)
        return self._tls_fingerprint
