"""Command-line interface for the PiPhotos Storage Node server."""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import sys
from pathlib import Path
from typing import Optional

from .paths import resolve_paths, ServerPaths, write_pointer_file, remove_pointer_file
from .local_admin import ensure_local_admin_token, read_local_admin_token
from tls_cert import generate_self_signed_cert, get_cert_fingerprint, get_local_ipv4_addresses

VERSION = "1.0.0"


def _print_qr(port: int, fingerprint: str, code: str) -> None:
    """Print terminal QR code with pairing payload."""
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

        print("\n  Scan this QR code with the PiPhotos app:")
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
    except Exception:
        pass


def parse_size_to_bytes(size_str: str) -> int:
    """Parse human readable size string (e.g. 79GB, 500MB, 1.5TB, 1048576) into integer bytes."""
    s = size_str.strip().upper()
    units = {
        "TIB": 1024**4,
        "GIB": 1024**3,
        "MIB": 1024**2,
        "KIB": 1024,
        "TB": 1024**4,
        "T": 1024**4,
        "GB": 1024**3,
        "G": 1024**3,
        "MB": 1024**2,
        "M": 1024**2,
        "KB": 1024,
        "K": 1024,
        "B": 1,
    }
    for unit, factor in sorted(units.items(), key=lambda x: -len(x[0])):
        if s.endswith(unit):
            val_str = s[:-len(unit)].strip()
            return int(float(val_str) * factor)
    return int(float(s))


def cmd_set_capacity(args: argparse.Namespace) -> int:
    """Set the node storage allocation capacity."""
    from .control import ServerController, ControlError
    ctrl = ServerController(data_dir=args.data_dir)
    storage_info = ctrl.get_storage_summary()

    if args.size.strip().lower() in ("all", "default"):
        target_bytes = int(storage_info["disk_free_bytes"] * 0.90)
    else:
        try:
            target_bytes = parse_size_to_bytes(args.size)
        except Exception as e:
            print(f"Error: Invalid size format '{args.size}': {e}")
            return 1

    try:
        ctrl.set_storage_capacity(target_bytes, force=args.force)
    except ControlError as e:
        print(f"Error: {e.message}")
        return 1

    if target_bytes > storage_info["disk_free_bytes"]:
        print(f"Warning: Requested capacity ({target_bytes / (1024**3):.2f} GB) exceeds available free space on drive ({storage_info['disk_free_bytes'] / (1024**3):.2f} GB).")

    print(f"Node allocation capacity set to {target_bytes / (1024**3):.2f} GB ({target_bytes} bytes).")
    return 0


def cmd_version(args: argparse.Namespace) -> int:
    """Print package version."""
    print(f"piphotos-server {VERSION}")
    return 0


def cmd_setup(args: argparse.Namespace) -> int:
    """Initialize server data directory, config, certificates, database, and admin token."""
    paths: ServerPaths = resolve_paths(data_dir=args.data_dir, storage_dir=args.storage_dir)
    if getattr(args, "keep_storage", False) and paths.config_path.is_file():
        existing = resolve_paths(data_dir=paths.data_dir)
        if paths.storage_dir != existing.storage_dir:
            print("An existing vault uses a different backup directory. Keep the existing path during installation.",
                  file=sys.stderr)
            return 1
        marker = paths.storage_dir / ".piphotos-storage"
        if not marker.is_file():
            print(f"Existing backup drive is unavailable at {paths.storage_dir}. Reconnect it and rerun setup.",
                  file=sys.stderr)
            return 1
    paths.ensure_dirs()

    # 1. Config file
    cfg = {}
    if paths.config_path.is_file():
        try:
            with open(paths.config_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            cfg = {}

    server_name = args.name or cfg.get("name") or os.environ.get("PIPHOTOS_NAME") or "Home Vault"
    port = args.port or cfg.get("port") or int(os.environ.get("PIPHOTOS_PORT", "8443"))
    storage_path = str(paths.storage_dir)

    cfg["name"] = server_name
    cfg["port"] = port
    cfg["storage"] = storage_path
    cfg["database"] = str(paths.db_path)
    cfg["certs"] = str(paths.certs_dir)
    import shutil
    try:
        usage = shutil.disk_usage(paths.storage_dir)
        default_alloc = min(int(usage.free * 0.90), max(0, usage.free - usage.total // 10))
    except OSError as exc:
        print(f"Cannot measure storage at {paths.storage_dir}: {exc}", file=sys.stderr)
        return 1

    capacity = getattr(args, "capacity", None)
    if capacity:
        try:
            requested = parse_size_to_bytes(capacity)
        except (ValueError, OverflowError):
            print("Invalid storage limit. Use a size such as 4GiB.", file=sys.stderr)
            return 1
        from database import Database

        used = Database(paths.db_path).total_storage_used() if paths.db_path.is_file() else 0
        available = max(0, usage.free - usage.total // 10)
        if requested <= 0 or requested < used or requested > used + available:
            print("The storage limit must cover existing backups and fit the drive's usable space.", file=sys.stderr)
            return 1
        cfg["node_allocation_bytes"] = requested
    elif "node_allocation_bytes" not in cfg:
        cfg["node_allocation_bytes"] = default_alloc
    if "default_quota" not in cfg:
        cfg["default_quota"] = min(50 * 1024**3, cfg["node_allocation_bytes"])

    with open(paths.config_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)

    # 1b. Storage mount marker initialization (Improvement 5 / Mount Guard)
    from storage import StorageManager
    storage_mgr = StorageManager(paths.storage_dir)
    storage_mgr.ensure_mount_marker()

    # 2. TLS Certificates
    regen = getattr(args, "regen_cert", False)
    if regen:
        print("WARNING: Regenerating TLS certificate! All previously paired phones must re-pair.")
        fp = generate_self_signed_cert(paths.cert_path, paths.key_path)
    elif not paths.cert_path.is_file() or not paths.key_path.is_file():
        fp = generate_self_signed_cert(paths.cert_path, paths.key_path)
    else:
        fp = get_cert_fingerprint(paths.cert_path)

    # 3. Database initialization
    from database import Database
    db = Database(paths.db_path)
    users = db.list_users()
    if not users:
        # Owner quota defaults to 0 (unlimited inside node allocation)
        owner = db.create_user("Owner", "owner", 0)
        db.audit("system", "setup", owner.id, "Initialized owner user during setup")

    # 4. Local admin token
    token = ensure_local_admin_token(paths.local_admin_token_path)

    # 5. Server UUID
    if not paths.server_id_path.is_file():
        import uuid
        paths.server_id_path.write_text(str(uuid.uuid4()), encoding="utf-8")

    # 6. Persist chosen data directory and port in pointer file
    write_pointer_file(paths.data_dir, port)

    # Print setup summary
    ips = get_local_ipv4_addresses()
    print("=" * 60)
    print(f"  PiPhotos Storage Node Setup Complete — {server_name}")
    print(f"  Data Directory: {paths.data_dir}")
    print(f"  Storage Directory: {paths.storage_dir}")
    print(f"  Port: {port}")
    print(f"  TLS Fingerprint: {fp}")
    print(f"  Listening Addresses: {', '.join(ips) if ips else '127.0.0.1'}")
    print("=" * 60)
    print("\nRun 'piphotos-server run' to start the server.")
    return 0


def _setup_logging(paths: ServerPaths) -> None:
    """Configure rotating file logger in <data>/logs/server.log."""
    from logging.handlers import RotatingFileHandler

    paths.logs_dir.mkdir(parents=True, exist_ok=True)
    log_file = paths.logs_dir / "server.log"

    root_logger = logging.getLogger()
    for h in root_logger.handlers:
        if isinstance(h, RotatingFileHandler) and getattr(h, "baseFilename", None) == str(log_file):
            return

    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    formatter = logging.Formatter("[%(asctime)s] [%(levelname)s] [%(name)s]: %(message)s")
    file_handler.setFormatter(formatter)
    root_logger.addHandler(file_handler)

    for uvi in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logging.getLogger(uvi).addHandler(file_handler)


def cmd_run(args: argparse.Namespace) -> int:
    """Run the server in the foreground."""
    paths: ServerPaths = resolve_paths(data_dir=args.data_dir)
    paths.ensure_dirs()
    _setup_logging(paths)

    # Read config.json to pick up port and name if not overridden by CLI flags
    cfg = {}
    if paths.config_path.is_file():
        try:
            with open(paths.config_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            cfg = {}

    port = getattr(args, "port", None) or os.environ.get("PIPHOTOS_PORT") or cfg.get("port") or 8443
    name = getattr(args, "name", None) or os.environ.get("PIPHOTOS_NAME") or cfg.get("name") or "Home Vault"

    # Pass paths via environment so lifespan and endpoints pick them up seamlessly
    os.environ["PIPHOTOS_PORT"] = str(port)
    os.environ["PIPHOTOS_NAME"] = str(name)
    os.environ["PIPHOTOS_DATA_DIR"] = str(paths.data_dir)
    os.environ["PIPHOTOS_CONFIG"] = str(paths.config_path)
    os.environ["PIPHOTOS_STORAGE"] = str(paths.storage_dir)
    os.environ["PIPHOTOS_DB"] = str(paths.db_path)
    os.environ["PIPHOTOS_CERTS"] = str(paths.certs_dir)
    if getattr(args, "host", None):
        os.environ["PIPHOTOS_HOST"] = str(args.host)

    from main import main as server_main
    server_main()
    return 0


def cmd_pair(args: argparse.Namespace) -> int:
    """Open pairing window via loopback local-admin token without restarting server."""
    from .control import ServerController, ControlError
    ctrl = ServerController(data_dir=args.data_dir)
    token = ctrl.get_admin_token()
    if not token:
        print(f"Error: Local admin token not found at {ctrl.paths.local_admin_token_path}.")
        print("Ensure 'piphotos-server setup' has been run.")
        return 1

    try:
        pair_info = ctrl.open_pairing(duration_minutes=10)
    except ControlError as e:
        print(f"Error: {e.message}")
        if e.code in ("connection_refused", "server_stopped"):
            print("Is the server currently running? Start it with 'piphotos-server run' or 'piphotos-server start'.")
        return 1
    except Exception as e:
        print(f"Error connecting to server: {e}")
        return 1

    code = pair_info["code"]
    expires = pair_info["expires_in_seconds"]
    primary_ip = pair_info["host"]
    port = pair_info["port"]
    fp = pair_info["tls_fingerprint"]

    print("=" * 60)
    print("  PiPhotos Storage Node — Pairing Opened")
    print("=" * 60)
    print(f"\n  PAIRING CODE:  {code}\n")
    print(f"  Valid for {expires // 60} minutes (or until 1 successful pairing).")
    print(f"  Server URL:    https://{primary_ip}:{port}")
    if fp:
        print(f"  Fingerprint:   {fp}")
    print("=" * 60)

    if fp:
        _print_qr(port, fp, code)

    return 0


def cmd_status(args: argparse.Namespace) -> int:
    """Check running status, URL, users, and storage capacity."""
    from .control import ServerController
    ctrl = ServerController(data_dir=args.data_dir)
    status = ctrl.get_status()

    is_running = status["running"]
    name = status["name"]
    port = status["port"]
    storage = status["storage"]
    disk_free_gb = storage["disk_free_bytes"] / (1024 ** 3)
    disk_total_gb = storage["disk_total_bytes"] / (1024 ** 3)

    print("=" * 60)
    print(f"  PiPhotos Storage Node Status — {name}")
    print("=" * 60)
    print(f"  Status:          {'RUNNING' if is_running else 'STOPPED'}")
    print(f"  Version:         {status.get('version', VERSION)}")
    print(f"  Data Directory:  {status['data_dir']}")
    print(f"  Storage Root:    {status['storage_dir']}")
    print(f"  Port:            {port}")
    print(f"  Disk Capacity:   {disk_free_gb:.1f} GB free of {disk_total_gb:.1f} GB")
    alloc_gb = storage["allocation_bytes"] / (1024 ** 3)
    used_gb = storage["allocation_used_bytes"] / (1024 ** 3)
    print(f"  Node Allocation: {used_gb:.1f} GB of {alloc_gb:.1f} GB allocated")

    if is_running:
        urls = status["lan_urls"] or [f"https://127.0.0.1:{port}"]
        print(f"  LAN URLs:        {', '.join(urls)}")
        print(f"  Pairing Open:    {status.get('pairing_open', False)}")
    else:
        print("  Hint:            Start the server with 'piphotos-server run' or the installed service.")

    print("=" * 60)
    return 0 if is_running else 3


def cmd_info(args: argparse.Namespace) -> int:
    """Print server identification, URLs, TLS fingerprint, and terminal QR code."""
    paths: ServerPaths = resolve_paths(data_dir=args.data_dir)
    port = 8443
    name = "Home Vault"
    if paths.config_path.is_file():
        try:
            with open(paths.config_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
                port = int(cfg.get("port", 8443))
                name = cfg.get("name", "Home Vault")
        except Exception:
            pass

    fp = ""
    if paths.cert_path.is_file():
        fp = get_cert_fingerprint(paths.cert_path)

    ips = get_local_ipv4_addresses()
    urls = [f"https://{ip}:{port}" for ip in ips] or [f"https://127.0.0.1:{port}"]

    print("=" * 60)
    print(f"  PiPhotos Storage Node Info — {name}")
    print("=" * 60)
    print(f"  Port:            {port}")
    print(f"  TLS Fingerprint: {fp or '(certificate not generated)'}")
    print(f"  LAN URLs:        {', '.join(urls)}")
    print("=" * 60)

    if fp:
        _print_qr(port, fp, "")

    return 0


def cmd_install_service(args: argparse.Namespace) -> int:
    """Install auto-start background service and firewall rules."""
    from .service import install_service
    paths: ServerPaths = resolve_paths(data_dir=args.data_dir)
    success, msg = install_service(paths, is_system=getattr(args, "system", False), no_firewall=getattr(args, "no_firewall", False))
    print(msg)
    return 0 if success else 1


def cmd_uninstall_service(args: argparse.Namespace) -> int:
    """Uninstall auto-start background service and remove firewall rules."""
    from .service import uninstall_service
    paths: ServerPaths = resolve_paths(data_dir=args.data_dir)
    success, msg = uninstall_service(paths, is_system=getattr(args, "system", False), no_firewall=getattr(args, "no_firewall", False))
    print(msg)
    return 0 if success else 1


def cmd_start(args: argparse.Namespace) -> int:
    """Start registered service."""
    from .service import start_service
    success, msg = start_service(is_system=getattr(args, "system", False))
    print(msg)
    return 0 if success else 1


def cmd_stop(args: argparse.Namespace) -> int:
    """Stop registered service."""
    from .service import stop_service
    success, msg = stop_service(is_system=getattr(args, "system", False))
    print(msg)
    return 0 if success else 1


def cmd_restart(args: argparse.Namespace) -> int:
    """Restart registered service."""
    from .service import restart_service
    success, msg = restart_service(is_system=getattr(args, "system", False))
    print(msg)
    return 0 if success else 1


def _find_uv() -> Optional[str]:
    """Find Astral uv binary on PATH or standard user install locations."""
    found = shutil.which("uv")
    if found:
        return found
    candidates = [
        Path.home() / ".local" / "bin" / ("uv.exe" if sys.platform == "win32" else "uv"),
        Path.home() / ".cargo" / "bin" / ("uv.exe" if sys.platform == "win32" else "uv"),
    ]
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            candidates.append(Path(local_app_data) / "uv" / "bin" / "uv.exe")
    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def cmd_update(args: argparse.Namespace) -> int:
    """Update piphotos-server package and restart background service."""
    ref = getattr(args, "ref", None) or "main"
    git_url = f"git+https://github.com/Ashutoshpanchall/Pi-Photos@{ref}#subdirectory=server"
    print(f"Updating piphotos-server from {ref}...")

    import subprocess
    uv_bin = _find_uv()
    if uv_bin:
        cmd = [uv_bin, "tool", "install", "--force", git_url]
    else:
        cmd = [sys.executable, "-m", "pip", "install", "--upgrade", git_url]

    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        print(f"Update failed:\n{res.stderr or res.stdout}")
        return 1

    print("Package updated successfully.")

    # Restart service if installed
    from .service import restart_service
    success, msg = restart_service(is_system=getattr(args, "system", False))
    print(f"Service status: {msg}")
    return 0


def cmd_uninstall(args: argparse.Namespace) -> int:
    """Uninstall background service, firewall rules, and piphotos-server tool."""
    from .service import uninstall_service
    paths: ServerPaths = resolve_paths(data_dir=args.data_dir)

    print("Stopping and removing PiPhotos service and firewall rules...")
    success, msg = uninstall_service(paths, is_system=getattr(args, "system", False), no_firewall=getattr(args, "no_firewall", False))
    print(msg)

    # Uninstall tool from uv if uv is available
    import subprocess
    uv_bin = _find_uv()
    if uv_bin:
        subprocess.run([uv_bin, "tool", "uninstall", "piphotos-server"], capture_output=True, text=True)

    # Purge data only if explicitly requested
    if getattr(args, "purge_data", False):
        if paths.data_dir.exists():
            folder_name = paths.data_dir.name
            if not folder_name or paths.data_dir.parent == paths.data_dir:
                print(f"Error: Refusing to purge filesystem root: {paths.data_dir}")
                return 1

            print(f"\nWARNING: You requested --purge-data. This will permanently delete:")
            print(f"  - Database: {paths.db_path}")
            print(f"  - Certificates: {paths.certs_dir}")
            print(f"  - Entire data directory: {paths.data_dir}")
            try:
                paths.storage_dir.relative_to(paths.data_dir)
                print(f"  - Storage / photos: {paths.storage_dir}")
            except ValueError:
                print(f"  - Storage / photos: external ({paths.storage_dir}) - will be PRESERVED")

            confirm = input(f"\nType the folder name '{folder_name}' to permanently delete data: ").strip()
            if confirm == folder_name:
                shutil.rmtree(paths.data_dir)
                remove_pointer_file()
                print(f"Permanently purged data directory: {paths.data_dir}")
                try:
                    paths.storage_dir.relative_to(paths.data_dir)
                except ValueError:
                    print(f"Notice: External storage at {paths.storage_dir} was preserved.")
            else:
                print("Confirmation mismatch. Data directory was NOT deleted.")
    else:
        print(f"\nPiPhotos server uninstalled. Your photos and database remain safe at: {paths.data_dir}")
        print("To completely delete data, re-run with '--purge-data'.")

    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    """Run system, storage, network, and security diagnostics."""
    from .doctor import run_doctor
    paths: ServerPaths = resolve_paths(data_dir=args.data_dir)
    return run_doctor(paths, json_output=getattr(args, "json", False))


def cmd_logs(args: argparse.Namespace) -> int:
    """Display or tail server logs."""
    from .service import stream_logs
    paths: ServerPaths = resolve_paths(data_dir=args.data_dir)
    stream_logs(paths, follow=getattr(args, "follow", False), lines=getattr(args, "lines", 50))
    return 0


def cmd_backup(args: argparse.Namespace) -> int:
    """Create an online database backup snapshot."""
    from .control import ServerController
    ctrl = ServerController(data_dir=args.data_dir)
    try:
        bpath = ctrl.backup_database()
        print(f"Database backup created: {bpath}")
        backups = ctrl.list_backups()
        print(f"Total backups retained: {len(backups)} (max 14)")
        return 0
    except Exception as e:
        print(f"Error creating backup: {e}")
        return 1


def cmd_restore(args: argparse.Namespace) -> int:
    """Restore database from a backup file."""
    from .control import ServerController
    ctrl = ServerController(data_dir=args.data_dir)
    target_file = Path(args.file)
    if not target_file.is_file():
        print(f"Error: Backup file not found: {target_file}")
        return 1

    if ctrl.is_running():
        print("Notice: Server is currently running. Restoring database while online.")

    try:
        safety_copy = ctrl.restore_database(target_file)
        print(f"Database restored successfully from {target_file}")
        print(f"Safety snapshot created at: {safety_copy}")
        return 0
    except Exception as e:
        print(f"Error restoring database: {e}")
        return 1


def cmd_owner_devices(args: argparse.Namespace) -> int:
    """List owner devices or explicitly grant management to an existing pairing."""
    from .control import ControlError, ServerController

    controller = ServerController(data_dir=args.data_dir)
    owner = next((user for user in controller.list_users() if user["role"] == "owner"), None)
    if owner is None:
        raise ControlError("This vault has no owner account.")
    devices = controller.list_devices(owner["id"])
    if args.grant_manage:
        device = next((item for item in devices if item["id"] == args.grant_manage), None)
        if device is None:
            raise ControlError("That device is not paired with the owner account.")
        controller.set_device_role(owner["id"], device["id"], "manage")
        print(f"Management granted to {device['name']} ({device['id']}).")
    elif not devices:
        print("No owner devices are paired.")
    else:
        for device in devices:
            print(f"{device['id']}  {device['role']}  {device['name']}")
    return 0


def cmd_app(args: argparse.Namespace) -> int:
    """Launch the native desktop GUI."""
    from .gui import launch_gui
    return launch_gui(data_dir=args.data_dir, start_in_tray=getattr(args, "tray", False))


def cmd_import(args: argparse.Namespace) -> int:
    """Import media from a local folder."""
    try:
        from .control import ServerController
        ctrl = ServerController(data_dir=args.data_dir)
        res = ctrl.import_folder(args.folder, user_id=args.user)
        mb = res["total_bytes"] / (1024 * 1024)
        print(f"Import complete: {res['imported']} imported ({mb:.1f} MB), {res['skipped']} skipped.")
        return 0
    except Exception as e:
        print(f"Error during import: {e}")
        return 1


def cmd_rescan(args: argparse.Namespace) -> int:
    """Rescan on-disk storage directories to rebuild database index."""
    try:
        from .control import ServerController
        ctrl = ServerController(data_dir=args.data_dir)
        res = ctrl.rescan_storage()
        print(f"Rescan complete: {res['indexed']} newly indexed, {res['existing']} existing, {res['errors']} errors.")
        return 0
    except Exception as e:
        print(f"Error during rescan: {e}")
        return 1



def build_parser() -> argparse.ArgumentParser:
    """Build command-line parser with all subcommands."""
    parser = argparse.ArgumentParser(
        prog="piphotos-server",
        description="PiPhotos self-hosted photo backup server CLI",
    )
    parser.add_argument("--version", "-v", action="version", version=f"piphotos-server {VERSION}")
    subparsers = parser.add_subparsers(dest="subcommand", help="Available subcommands")

    # setup
    p_setup = subparsers.add_parser("setup", help="Initial setup or update of data directory and configuration")
    p_setup.add_argument("--yes", "-y", action="store_true", help="Accept default choices without prompts")
    p_setup.add_argument("--data-dir", type=str, default=None, help="Root directory for configs, database, and certs")
    p_setup.add_argument("--keep-storage", action="store_true", help="Protect an existing vault during installation")
    p_setup.add_argument("--capacity", help="Maximum backup storage (for example 4GiB)")
    p_setup.add_argument("--storage-dir", type=str, default=None, help="Root directory for photo storage files")
    p_setup.add_argument("--port", type=int, default=None, help="Port to listen on (default: 8443)")
    p_setup.add_argument("--name", type=str, default=None, help="Server display name")
    p_setup.add_argument("--regen-cert", action="store_true", help="Force regenerating TLS certificate (forces phones to re-pair)")

    # run
    p_run = subparsers.add_parser("run", help="Run the server in foreground")
    p_run.add_argument("--data-dir", type=str, default=None, help="Data directory")
    p_run.add_argument("--host", type=str, default="0.0.0.0", help="Host interface to bind to")
    p_run.add_argument("--port", type=int, default=None, help="Port to listen on")
    p_run.add_argument("--name", type=str, default=None, help="Server display name")

    # pair
    p_pair = subparsers.add_parser("pair", help="Open a 10-minute pairing window and display code + QR")
    p_pair.add_argument("--data-dir", type=str, default=None, help="Data directory")

    # status
    p_status = subparsers.add_parser("status", help="Show server running status, URLs, users, and disk space")
    p_status.add_argument("--data-dir", type=str, default=None, help="Data directory")

    # info
    p_info = subparsers.add_parser("info", help="Display server connection banner, fingerprint, and QR code")
    p_info.add_argument("--data-dir", type=str, default=None, help="Data directory")

    # install-service
    p_ins = subparsers.add_parser("install-service", help="Install auto-start background service and firewall rules")
    p_ins.add_argument("--system", action="store_true", help="Install system-level service rather than user-level")
    p_ins.add_argument("--no-firewall", action="store_true", help="Skip automatic firewall rule configuration")
    p_ins.add_argument("--data-dir", type=str, default=None, help="Data directory")

    # uninstall-service
    p_unins = subparsers.add_parser("uninstall-service", help="Uninstall background service and remove firewall rules")
    p_unins.add_argument("--system", action="store_true", help="Target system-level service")
    p_unins.add_argument("--no-firewall", action="store_true", help="Skip firewall rule removal")
    p_unins.add_argument("--data-dir", type=str, default=None, help="Data directory")

    # start, stop, restart
    p_start = subparsers.add_parser("start", help="Start background service")
    p_start.add_argument("--system", action="store_true", help="Target system-level service")

    p_stop = subparsers.add_parser("stop", help="Stop background service")
    p_stop.add_argument("--system", action="store_true", help="Target system-level service")

    p_restart = subparsers.add_parser("restart", help="Restart background service")
    p_restart.add_argument("--system", action="store_true", help="Target system-level service")

    # logs
    p_logs = subparsers.add_parser("logs", help="View server logs")
    p_logs.add_argument("-f", "--follow", action="store_true", help="Follow log output")
    p_logs.add_argument("-n", "--lines", type=int, default=50, help="Number of lines to show (default: 50)")
    p_logs.add_argument("--data-dir", type=str, default=None, help="Data directory")

    # update
    p_update = subparsers.add_parser("update", help="Update server software to latest release or specified git ref")
    p_update.add_argument("--ref", type=str, default="main", help="Git branch, tag, or commit to update to (default: main)")
    p_update.add_argument("--system", action="store_true", help="Restart system-level service")

    # uninstall
    p_uninstall = subparsers.add_parser("uninstall", help="Uninstall server service, firewall rules, and tool")
    p_uninstall.add_argument("--purge-data", action="store_true", help="Permanently delete all server data and photos (requires confirmation)")
    p_uninstall.add_argument("--system", action="store_true", help="Target system-level service")
    p_uninstall.add_argument("--no-firewall", action="store_true", help="Skip firewall rule removal")
    p_uninstall.add_argument("--data-dir", type=str, default=None, help="Data directory")

    # doctor
    p_doctor = subparsers.add_parser("doctor", help="Run system, storage, network, and security diagnostics")
    p_doctor.add_argument("--json", action="store_true", help="Output diagnostics report in JSON format")
    p_doctor.add_argument("--data-dir", type=str, default=None, help="Data directory")

    # set-capacity
    p_cap = subparsers.add_parser("set-capacity", help="Set node storage allocation capacity")
    p_cap.add_argument("size", help="Capacity (e.g. 79GB, 200GB, 1.5TB, all)")
    p_cap.add_argument("--force", action="store_true", help="Force setting capacity below current usage")
    p_cap.add_argument("--data-dir", type=str, default=None, help="Data directory")

    # backup
    p_backup = subparsers.add_parser("backup", help="Create an online database backup snapshot")
    p_backup.add_argument("--data-dir", type=str, default=None, help="Data directory")

    # restore
    p_restore = subparsers.add_parser("restore", help="Restore database from a backup file")
    p_restore.add_argument("file", help="Path to backup database file to restore")
    p_restore.add_argument("--data-dir", type=str, default=None, help="Data directory")

    # app (desktop GUI)
    p_devices = subparsers.add_parser("owner-devices", help="List paired owner devices or grant management")
    p_devices.add_argument("--data-dir", type=str, default=None)
    p_devices.add_argument("--grant-manage", metavar="DEVICE_ID", help="Grant management to this existing owner device")

    p_app = subparsers.add_parser("app", help="Launch native desktop GUI application")
    p_app.add_argument("--tray", action="store_true", help="Start minimized to system tray")
    p_app.add_argument("--data-dir", type=str, default=None, help="Data directory")

    # import
    p_import = subparsers.add_parser("import", help="Import photos and videos from a local folder")
    p_import.add_argument("folder", help="Path to folder containing photos/videos")
    p_import.add_argument("--user", type=str, default=None, help="Target user ID (defaults to owner)")
    p_import.add_argument("--data-dir", type=str, default=None, help="Data directory")

    # rescan
    p_rescan = subparsers.add_parser("rescan", help="Rebuild file index from on-disk storage folders")
    p_rescan.add_argument("--data-dir", type=str, default=None, help="Data directory")

    # version
    subparsers.add_parser("version", help="Show server software version")

    return parser


def main(args: Optional[list[str]] = None) -> int:
    """CLI entrypoint."""
    parser = build_parser()
    parsed = parser.parse_args(args)

    if not parsed.subcommand:
        parser.print_help()
        return 0

    handlers = {
        "setup": cmd_setup,
        "run": cmd_run,
        "pair": cmd_pair,
        "status": cmd_status,
        "info": cmd_info,
        "version": cmd_version,
        "install-service": cmd_install_service,
        "uninstall-service": cmd_uninstall_service,
        "start": cmd_start,
        "stop": cmd_stop,
        "restart": cmd_restart,
        "logs": cmd_logs,
        "update": cmd_update,
        "uninstall": cmd_uninstall,
        "doctor": cmd_doctor,
        "set-capacity": cmd_set_capacity,
        "backup": cmd_backup,
        "restore": cmd_restore,
        "owner-devices": cmd_owner_devices,
        "app": cmd_app,
        "import": cmd_import,
        "rescan": cmd_rescan,
    }

    handler = handlers.get(parsed.subcommand)
    if handler:
        from .control import ControlError
        try:
            return handler(parsed)
        except ControlError as exc:
            print(exc.message, file=sys.stderr)
            return 1

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())

