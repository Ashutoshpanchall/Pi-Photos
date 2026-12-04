"""PiPhotos storage-node server — FastAPI application & factory.

Designed for LAN use on low-resource devices (Pi Zero 2 W, 512 MB RAM) and
for clean in-process embedding inside the Windows desktop shell.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import sys
import threading
import time
import uuid
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable, Optional

import uvicorn
from fastapi import FastAPI

from auth import GlobalPairingLimiter, IpRateLimiter, PairingManager
from database import Database
from discovery import PiPhotosAdvertiser
from piphotos_server.phone_routes import (
    CHUNK_SIZE,
    DEFAULT_QUOTA_BYTES,
    LAST_SEEN_THROTTLE_SECONDS,
    PROTOCOL_VERSION,
    RuntimeContext,
    SERVER_VERSION,
    register_phone_routes,
)
from storage import StorageManager
from tls_cert import generate_self_signed_cert, get_cert_fingerprint, get_local_ipv4_addresses

try:
    from piphotos_server.paths import resolve_paths
    from piphotos_server.local_admin import ensure_local_admin_token
except ImportError:
    pass

logger = logging.getLogger("piphotos")


def get_disk_reserve_fraction() -> float:
    return float(os.environ.get("PIPHOTOS_DISK_RESERVE_FRACTION", "0.10"))


def get_node_allocation_bytes() -> int:
    """Return node allocation capacity in bytes, defaulting to 90% of free space."""
    env_alloc = os.environ.get("PIPHOTOS_NODE_ALLOCATION_BYTES")
    if env_alloc:
        return int(env_alloc)
    cfg = _config()
    if "node_allocation_bytes" in cfg and cfg["node_allocation_bytes"] is not None:
        return int(cfg["node_allocation_bytes"])
    try:
        usage = shutil.disk_usage(storage.root if "storage" in globals() and storage else ".")
        return int(usage.free * 0.90)
    except Exception:
        return DEFAULT_QUOTA_BYTES


def _config() -> dict:
    """Read configuration from environment / config file."""
    config_path = Path(os.environ.get("PIPHOTOS_CONFIG", "config.json"))
    cfg: dict[str, Any] = {}
    resolved_cfg_path: Optional[Path] = None
    if config_path.exists():
        resolved_cfg_path = config_path
        with open(config_path, encoding="utf-8") as f:
            cfg = json.load(f)
    elif "resolve_paths" in globals() and (os.environ.get("PIPHOTOS_DATA_DIR") or not Path("config.json").exists()):
        try:
            paths = resolve_paths()
            if paths.config_path.exists():
                resolved_cfg_path = paths.config_path
                with open(paths.config_path, encoding="utf-8") as f:
                    cfg = json.load(f)
        except Exception:
            pass

    default_storage = "./data/storage"
    default_db = "./data/piphotos.db"
    default_certs = "./data/certs"
    if "resolve_paths" in globals() and os.environ.get("PIPHOTOS_DATA_DIR"):
        paths = resolve_paths()
        default_storage = str(paths.storage_dir)
        default_db = str(paths.db_path)
        default_certs = str(paths.certs_dir)

    cfg_storage = cfg.get("storage")
    if isinstance(cfg_storage, dict):
        cfg_storage = cfg_storage.get("path")
    cfg_db = cfg.get("database")
    if isinstance(cfg_db, dict):
        cfg_db = cfg_db.get("path")
    cfg_certs = cfg.get("certs")
    if isinstance(cfg_certs, dict):
        cfg_certs = cfg_certs.get("path")

    return {
        "server_name": os.environ.get("PIPHOTOS_NAME", cfg.get("name", cfg.get("server_name", "Home Vault"))),
        "port": int(os.environ.get("PIPHOTOS_PORT", cfg.get("port", 8443))),
        "storage_root": os.environ.get("PIPHOTOS_STORAGE", cfg_storage or default_storage),
        "db_path": os.environ.get("PIPHOTOS_DB", cfg_db or default_db),
        "cert_dir": os.environ.get("PIPHOTOS_CERTS", cfg_certs or default_certs),
        "default_quota": int(os.environ.get(
            "PIPHOTOS_DEFAULT_QUOTA", cfg.get("default_quota", str(DEFAULT_QUOTA_BYTES)))),
        "node_allocation_bytes": cfg.get("node_allocation_bytes"),
        "config_path": str(resolved_cfg_path) if resolved_cfg_path else os.environ.get("PIPHOTOS_CONFIG", ""),
    }


# ---------------------------------------------------------------------------
# Module-level default state (used by CLI & existing unit tests)
# ---------------------------------------------------------------------------

db: Database
storage: StorageManager
pairing: PairingManager
advertiser: Optional[PiPhotosAdvertiser] = None
server_id: str = ""
config: dict = {}
ip_limiter = IpRateLimiter(max_requests=10, window_seconds=60.0)
global_pairing_limiter = GlobalPairingLimiter()
_device_last_seen_cache: dict[str, float] = {}
_LAST_SEEN_THROTTLE_SECONDS = LAST_SEEN_THROTTLE_SECONDS
user_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
active_uploads_lock = asyncio.Lock()
active_uploads: set[tuple[str, str]] = set()


def _throttled_update_device_last_seen(device_id: str) -> bool:
    """Update device last_seen_at in DB if at least 60 seconds have passed."""
    now = time.time()
    last = _device_last_seen_cache.get(device_id, 0.0)
    if now - last >= LAST_SEEN_THROTTLE_SECONDS:
        _device_last_seen_cache[device_id] = now
        db.update_device_last_seen(device_id)
        return True
    return False


def _load_or_create_server_id(data_dir: Path) -> str:
    id_file = data_dir / "server_id"
    if id_file.exists():
        return id_file.read_text(encoding="utf-8").strip()
    sid = str(uuid.uuid4())
    data_dir.mkdir(parents=True, exist_ok=True)
    id_file.write_text(sid, encoding="utf-8")
    return sid


def _print_qr(port: int, fingerprint: str, code: str) -> None:
    """Print a QR code with connection info to the console."""
    try:
        import qrcode  # type: ignore

        ips = get_local_ipv4_addresses()
        local_ip = ips[0] if ips else "127.0.0.1"

        payload = json.dumps({
            "host": local_ip,
            "port": port,
            "tls_fp": fingerprint,
            "code": code,
        }, separators=(",", ":"))

        qr = qrcode.QRCode(border=1)
        qr.add_data(payload)
        qr.make(fit=True)

        print("\n  Scan this QR code with PiPhotos app:")
        matrix = qr.get_matrix()
        for y in range(0, len(matrix), 2):
            line = "  "
            for x in range(len(matrix[y])):
                top = matrix[y][x]
                bot = matrix[y + 1][x] if y + 1 < len(matrix) else False
                if top and bot:
                    line += "█"
                elif top:
                    line += "▀"
                elif bot:
                    line += "▄"
                else:
                    line += " "
            print(line)
        print()
    except ImportError:
        print("  (Install 'qrcode' package for QR code display)")
    except Exception as e:
        logger.debug("QR code generation failed: %s", e)


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------

def create_app(
    custom_config: Optional[dict[str, Any]] = None,
    enable_mdns: Optional[bool] = None,
    enable_qr: Optional[bool] = None,
    ready_event: Optional[threading.Event] = None,
    on_activity: Optional[Callable[[int], None]] = None,
    sync_globals: Optional[bool] = None,
    allow_missing_storage: bool = False,
    drain_timeout: float = 5.0,
) -> FastAPI:
    """Construct a FastAPI PiPhotos server instance.

    - Default module-level `app` uses `sync_globals=True` for backward compatibility.
    - Embedded desktop runtime uses `custom_config=...` and `sync_globals=False`
      so lifespans stay completely isolated from module globals and env vars.
    """
    use_globals = (custom_config is None) if sync_globals is None else sync_globals
    ctx = RuntimeContext(module_ns=globals() if use_globals else None)
    ctx.on_activity = on_activity

    @asynccontextmanager
    async def lifespan(fastapi_app: FastAPI):
        ctx.draining = False
        resolved_cfg = dict(custom_config) if custom_config is not None else _config()
        ctx.config = resolved_cfg

        data_dir = Path(resolved_cfg["db_path"]).parent
        data_dir.mkdir(parents=True, exist_ok=True)

        # Database
        db_inst = Database(resolved_cfg["db_path"])
        ctx.db = db_inst

        # Storage (allow_missing=True when embedded or existing library so offline drive degrades gracefully)
        storage_inst = StorageManager(resolved_cfg["storage_root"], allow_missing=allow_missing_storage)
        ctx.storage = storage_inst

        # Server identity
        sid = _load_or_create_server_id(data_dir)
        ctx.server_id = sid

        # Local admin token for loopback CLI commands
        token_path_str = resolved_cfg.get("local_admin_token_path")
        if token_path_str:
            token_path = Path(token_path_str)
        elif "resolve_paths" in globals() and custom_config is None:
            token_path = resolve_paths().local_admin_token_path
        else:
            token_path = data_dir / "local-admin.token"

        if "ensure_local_admin_token" in globals():
            fastapi_app.state.local_admin_token = ensure_local_admin_token(token_path)

        # TLS certificate
        cert_dir = Path(resolved_cfg["cert_dir"])
        cert_path = cert_dir / "cert.pem"
        key_path = cert_dir / "key.pem"
        if not cert_path.exists() or not key_path.exists():
            fp = generate_self_signed_cert(cert_path, key_path)
            logger.info("Generated TLS certificate")
        else:
            fp = get_cert_fingerprint(cert_path)
        fastapi_app.state.tls_fingerprint = fp

        # Pairing manager: desktop embedded mode keeps pairing closed until explicit owner action;
        # CLI/headless mode opens an initial terminal pairing window as documented.
        pairing_inst = PairingManager()
        ctx.pairing = pairing_inst
        code = "" if enable_qr is False else pairing_inst.generate_code()

        # Ensure owner user exists
        users = db_inst.list_users()
        if not users:
            owner = db_inst.create_user("Owner", "owner", 0)
            db_inst.audit("system", "create_owner", owner.id, "Created initial owner user")
            logger.info("Created owner user: %s", owner.id)
            if storage_inst:
                storage_inst.ensure_mount_marker()

        # Purge users whose grace period has expired (Improvement 5)
        try:
            expired_users = db_inst.get_users_pending_purge()
            for exp in expired_users:
                logger.info("Purging expired user %s", exp.id)
                db_inst.delete_user(exp.id)
                try:
                    storage_inst.archive_user_dir(exp.slug)
                except Exception as e:
                    logger.warning("Could not archive files for expired user %s: %s", exp.id, e)
        except Exception as e:
            logger.warning("Error running expired user purge check: %s", e)

        # mDNS advertisement via AsyncZeroconf
        should_mdns = (not os.environ.get("PIPHOTOS_NO_MDNS")) if enable_mdns is None else enable_mdns
        adv = None
        mdns_status = "DISABLED"
        if should_mdns:
            adv = PiPhotosAdvertiser(
                server_id=sid,
                server_name=resolved_cfg["server_name"],
                port=int(resolved_cfg["port"]),
                tls_fingerprint=fp,
                protocol_version=PROTOCOL_VERSION,
            )
            try:
                ips = await adv.async_start()
                mdns_status = f"ACTIVE ({', '.join(ips)})"
            except Exception as e:
                mdns_status = f"FAILED ({e})"
                logger.error("mDNS registration FAILED: %s", e, exc_info=True)
        ctx.advertiser = adv
        ctx.mdns_status = mdns_status

        should_qr = (not os.environ.get("PIPHOTOS_NO_QR")) if enable_qr is None else enable_qr
        port = int(resolved_cfg["port"])
        if enable_qr is False:
            logger.info("PiPhotos runtime initialized on port %s (server_id=%s, mDNS=%s)", port, sid, mdns_status)
        else:
            print("\n" + "=" * 60, flush=True)
            print(f"  PiPhotos Storage Node — {resolved_cfg['server_name']}", flush=True)
            print(f"  Server ID: {sid}", flush=True)
            print(f"  Listening: https://0.0.0.0:{port}", flush=True)
            print(f"  TLS fingerprint: {fp}", flush=True)
            print(f"  mDNS: {mdns_status}", flush=True)
            print(f"  Pairing code: {code}  (expires in 10 minutes or 5 failed attempts)", flush=True)
            print("=" * 60, flush=True)
            if should_qr:
                _print_qr(port, fp, code)
            print("[SERVER_READY]", flush=True)

        if ready_event is not None:
            ready_event.set()

        yield

        # Graceful shutdown: stop accepting new uploads, wait briefly for in-flight streams, flush DB
        ctx.draining = True
        deadline = time.monotonic() + max(0.0, drain_timeout)
        while ctx.active_uploads and time.monotonic() < deadline:
            await asyncio.sleep(0.05)

        if ctx.advertiser:
            await ctx.advertiser.async_stop()
            ctx.advertiser = None

        try:
            if ctx.db:
                ctx.db.close_all()
        except Exception as exc:
            logger.warning("Database shutdown checkpoint warning: %s", exc)

        logger.info("Server shutting down cleanly")

    fastapi_app = FastAPI(
        title="PiPhotos Storage Node",
        version=SERVER_VERSION,
        lifespan=lifespan,
    )
    fastapi_app.state.runtime_ctx = ctx
    register_phone_routes(fastapi_app, ctx)
    return fastapi_app


# Default module-level application (used by `uvicorn main:app` & tests)
app = create_app(sync_globals=True)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    cfg = _config()
    port = cfg["port"]
    cert_dir = Path(cfg["cert_dir"])
    cert_path = cert_dir / "cert.pem"
    key_path = cert_dir / "key.pem"

    if not cert_path.exists() or not key_path.exists():
        generate_self_signed_cert(cert_path, key_path)

    ssl_config = {
        "ssl_certfile": str(cert_path),
        "ssl_keyfile": str(key_path),
    }

    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=port,
        log_level="info",
        **ssl_config,
    )


if __name__ == "__main__":
    main()
