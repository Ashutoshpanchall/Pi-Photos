"""Windows OS lifecycle integration with safe cross-platform fallbacks.

Handles:
- Per-user single-instance locking + loopback focus activation signal
- Exclusive per-library file lock (prevents dual runtimes corrupting the same DB)
- Per-user HKCU Windows Registry Run autostart (non-elevated, properly quoted paths)
- Legacy Scheduled Task detection (read-only inspection without deleting user data)
- Per-thread Windows power execution state management via SetThreadExecutionState
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import queue
import secrets
import socket
import subprocess
import sys
import threading
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger("piphotos_server.windows")

# Windows SetThreadExecutionState flags
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002
ES_CONTINUOUS = 0x80000000

VALID_POWER_MODES = ("smart", "always", "follow_windows")
AUTOSTART_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_VALUE_NAME = "PiPhotosDesktop"
LEGACY_TASK_NAME = "PiPhotos Server"


def build_quoted_command(executable: str | Path, args: list[str] | tuple[str, ...] = ()) -> str:
    """Build a properly quoted Windows command string for registry / shortcuts."""
    parts = [f'"{str(executable)}"']
    for arg in args:
        s = str(arg)
        if not s:
            parts.append('""')
        elif any(c in s for c in (' ', '\t', '"')) or s.startswith("-") is False and ("\\" in s or "/" in s or ":" in s):
            escaped = s.replace('"', '\\"')
            parts.append(f'"{escaped}"')
        else:
            parts.append(s)
    return " ".join(parts)


class LibraryLockError(RuntimeError):
    """Raised when another PiPhotos runtime already holds an exclusive library lock."""


class LibraryLock:
    """Exclusive per-library file lock on <data_dir>/.piphotos.lock.

    Prevents two runtimes (for example legacy Scheduled Task + Desktop App)
    from opening the same SQLite database and storage directory simultaneously.
    """

    def __init__(self, data_dir: Path | str) -> None:
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.lock_path = self.data_dir / ".piphotos.lock"
        self._fd: Optional[int] = None
        self._acquired = False

    @property
    def is_acquired(self) -> bool:
        return self._acquired

    def acquire(self) -> None:
        if self._acquired:
            return
        self.data_dir.mkdir(parents=True, exist_ok=True)
        flags = os.O_RDWR | os.O_CREAT
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        fd = os.open(str(self.lock_path), flags, 0o600)
        try:
            # Ensure at least 1 byte exists for msvcrt.locking
            os.lseek(fd, 0, os.SEEK_END)
            if os.lseek(fd, 0, os.SEEK_CUR) == 0:
                os.write(fd, b" ")
            os.lseek(fd, 0, os.SEEK_SET)

            if sys.platform == "win32":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

            os.lseek(fd, 0, os.SEEK_SET)
            os.ftruncate(fd, 0)
            info = json.dumps({"pid": os.getpid()}).encode("utf-8")
            os.write(fd, info)
            os.lseek(fd, 0, os.SEEK_SET)
            self._fd = fd
            self._acquired = True
        except OSError as exc:
            try:
                os.close(fd)
            except OSError:
                pass
            existing_info = self.read_holder_info()
            holder_desc = f" (PID {existing_info['pid']})" if existing_info and "pid" in existing_info else ""
            raise LibraryLockError(
                f"Another PiPhotos runtime is already managing {self.data_dir}{holder_desc}."
            ) from exc

    def read_holder_info(self) -> Optional[dict]:
        try:
            if not self.lock_path.is_file():
                return None
            raw = self.lock_path.read_text(encoding="utf-8", errors="ignore").strip()
            if raw.startswith("{"):
                return json.loads(raw)
        except Exception:
            pass
        return None

    def release(self) -> None:
        if not self._acquired or self._fd is None:
            return
        fd = self._fd
        self._fd = None
        self._acquired = False
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            if sys.platform == "win32":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def __enter__(self) -> "LibraryLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


class SingleInstanceManager:
    """Per-user desktop application single-instance guard & window focus signaling.

    Uses Windows CreateMutexW (ERROR_ALREADY_EXISTS = 183) plus an authenticated
    loopback TCP focus socket. No reusable secret is passed on command line.
    """

    def __init__(
        self,
        runtime_dir: Path | str,
        app_id: str = "PiPhotosDesktop",
        on_focus: Optional[Callable[[], None]] = None,
    ) -> None:
        self.runtime_dir = Path(runtime_dir).expanduser().resolve()
        self.app_id = app_id
        self.on_focus = on_focus
        self.instance_file = self.runtime_dir / "desktop_instance.json"

        user_key = os.environ.get("USERNAME") or os.environ.get("USER") or str(Path.home())
        user_hash = hashlib.sha256(user_key.encode("utf-8")).hexdigest()[:16]
        self.mutex_name = f"Local\\{app_id}_{user_hash}"

        self._mutex_handle = None
        self._server_sock: Optional[socket.socket] = None
        self._accept_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._nonce = secrets.token_hex(16)
        self._is_primary = False
        self._fallback_lock: Optional[LibraryLock] = None

    @property
    def is_primary(self) -> bool:
        return self._is_primary

    def acquire_or_activate(self) -> bool:
        """Acquire primary single-instance ownership or signal the existing instance.

        Returns True if THIS process is the primary instance.
        Returns False if an existing instance is running and has been signaled to focus.
        """
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        already_exists = False

        if sys.platform == "win32":
            import ctypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.CreateMutexW(None, False, self.mutex_name)
            last_err = ctypes.get_last_error()
            if not handle:
                raise OSError(last_err, "Failed to create Windows single-instance mutex")
            if last_err == 183:  # ERROR_ALREADY_EXISTS
                already_exists = True
                kernel32.CloseHandle(handle)
            else:
                self._mutex_handle = handle
        else:
            fallback = LibraryLock(self.runtime_dir)
            fallback.lock_path = self.runtime_dir / f".{self.app_id}.instance.lock"
            try:
                fallback.acquire()
                self._fallback_lock = fallback
            except LibraryLockError:
                already_exists = True

        if already_exists:
            self._signal_existing_instance()
            self._is_primary = False
            return False

        self._is_primary = True
        self._start_focus_listener()
        return True

    def _start_focus_listener(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sock.listen(5)
        sock.settimeout(0.5)
        self._server_sock = sock
        port = sock.getsockname()[1]

        payload = json.dumps({
            "port": port,
            "nonce": self._nonce,
            "pid": os.getpid(),
        })
        if sys.platform != "win32":
            fd = os.open(str(self.instance_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with open(fd, "w", encoding="utf-8") as f:
                f.write(payload)
        else:
            self.instance_file.write_text(payload, encoding="utf-8")

        self._stop_event.clear()
        self._accept_thread = threading.Thread(
            target=self._accept_loop,
            name="piphotos-focus-ipc",
            daemon=True,
        )
        self._accept_thread.start()

    def _accept_loop(self) -> None:
        while not self._stop_event.is_set() and self._server_sock is not None:
            try:
                conn, addr = self._server_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                with conn:
                    conn.settimeout(1.0)
                    if addr[0] not in ("127.0.0.1", "::1"):
                        continue
                    data = conn.recv(256).decode("utf-8", errors="ignore").strip()
                    parts = data.split(":", 1)
                    if len(parts) == 2 and parts[1] == "FOCUS":
                        if hmac.compare_digest(parts[0], self._nonce):
                            conn.sendall(b"OK\n")
                            if self.on_focus is not None:
                                try:
                                    self.on_focus()
                                except Exception as exc:
                                    logger.warning("Focus callback error: %s", exc)
            except Exception:
                pass

    def _signal_existing_instance(self) -> bool:
        try:
            if not self.instance_file.is_file():
                return False
            data = json.loads(self.instance_file.read_text(encoding="utf-8"))
            port = int(data["port"])
            nonce = str(data["nonce"])
            with socket.create_connection(("127.0.0.1", port), timeout=1.5) as s:
                s.sendall(f"{nonce}:FOCUS\n".encode("utf-8"))
                resp = s.recv(32)
                return b"OK" in resp
        except Exception:
            return False

    def release(self) -> None:
        self._stop_event.set()
        if self._server_sock is not None:
            try:
                self._server_sock.close()
            except OSError:
                pass
            self._server_sock = None
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=1.5)
            self._accept_thread = None
        try:
            if self._is_primary and self.instance_file.is_file():
                self.instance_file.unlink()
        except OSError:
            pass
        if self._mutex_handle is not None and sys.platform == "win32":
            try:
                import ctypes
                ctypes.windll.kernel32.CloseHandle(self._mutex_handle)
            except Exception:
                pass
            self._mutex_handle = None
        if self._fallback_lock is not None:
            self._fallback_lock.release()
            self._fallback_lock = None
        self._is_primary = False


class _InMemoryRunStore:
    """Testable in-memory registry stub simulating HKCU Run values."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def get(self, name: str) -> Optional[str]:
        return self.values.get(name)

    def set(self, name: str, cmd: str) -> None:
        self.values[name] = cmd

    def delete(self, name: str) -> None:
        self.values.pop(name, None)


class _WinRegRunStore:
    """Real Windows HKCU Run registry store (no elevation needed)."""

    def get(self, name: str) -> Optional[str]:
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_RUN_KEY, 0, winreg.KEY_READ) as key:
                val, _ = winreg.QueryValueEx(key, name)
                return str(val)
        except FileNotFoundError:
            return None

    def set(self, name: str, cmd: str) -> None:
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, AUTOSTART_RUN_KEY) as key:
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, cmd)

    def delete(self, name: str) -> None:
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, name)
        except FileNotFoundError:
            pass


class AutostartManager:
    """Manages per-user Windows sign-in autostart idempotently without elevation."""

    def __init__(
        self,
        value_name: str = AUTOSTART_VALUE_NAME,
        store: Optional[object] = None,
    ) -> None:
        self.value_name = value_name
        if store is not None:
            self._store = store
        elif sys.platform == "win32":
            self._store = _WinRegRunStore()
        else:
            self._store = _InMemoryRunStore()

    @staticmethod
    def resolve_launch_target(
        data_dir: Optional[Path | str] = None,
        tray: bool = True,
    ) -> tuple[str, list[str]]:
        """Determine executable and args for silent Windows GUI startup."""
        if getattr(sys, "frozen", False):
            exe = sys.executable
            args: list[str] = []
        else:
            py = Path(sys.executable)
            pythonw = py.parent / "pythonw.exe"
            exe = str(pythonw if pythonw.is_file() else py)
            args = ["-m", "piphotos_server.cli", "app"]
        if tray:
            args.append("--tray")
        if data_dir is not None:
            args.extend(["--data-dir", str(Path(data_dir).expanduser().resolve())])
        return exe, args

    def get_command(
        self,
        executable: Optional[str | Path] = None,
        args: Optional[list[str]] = None,
        data_dir: Optional[Path | str] = None,
        tray: bool = True,
    ) -> str:
        if executable is None:
            exe, default_args = self.resolve_launch_target(data_dir=data_dir, tray=tray)
            return build_quoted_command(exe, args if args is not None else default_args)
        return build_quoted_command(executable, args or [])

    def is_enabled(self) -> bool:
        try:
            val = self._store.get(self.value_name)  # type: ignore[attr-defined]
            return bool(val and str(val).strip())
        except Exception:
            return False

    def get_registered_command(self) -> Optional[str]:
        try:
            return self._store.get(self.value_name)  # type: ignore[attr-defined]
        except Exception:
            return None

    def enable(
        self,
        executable: Optional[str | Path] = None,
        args: Optional[list[str]] = None,
        data_dir: Optional[Path | str] = None,
        tray: bool = True,
    ) -> dict:
        cmd = self.get_command(executable=executable, args=args, data_dir=data_dir, tray=tray)
        self._store.set(self.value_name, cmd)  # type: ignore[attr-defined]
        return self.status()

    def disable(self) -> dict:
        self._store.delete(self.value_name)  # type: ignore[attr-defined]
        return self.status()

    def status(self) -> dict:
        return {
            "enabled": self.is_enabled(),
            "command": self.get_registered_command(),
            "registry_path": f"HKCU\\{AUTOSTART_RUN_KEY}\\{self.value_name}",
            "runs_when": "after_windows_signin",
            "elevation_required": False,
            "note": (
                "Per-user autostart launches Pi Photos automatically after you sign in to Windows. "
                "The computer is not reachable while turned off, asleep, or before sign-in."
            ),
        }


def detect_legacy_scheduled_task(task_name: str = LEGACY_TASK_NAME) -> dict:
    """Inspect whether an older PiPhotos Windows Scheduled Task exists."""
    if sys.platform != "win32":
        return {"present": False, "running": False, "task_name": task_name, "command": None}
    try:
        res = subprocess.run(
            ["schtasks", "/Query", "/TN", task_name, "/FO", "LIST", "/V"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if res.returncode != 0:
            return {"present": False, "running": False, "task_name": task_name, "command": None}
        out = res.stdout
        running = "Running" in out
        task_to_run = None
        for line in out.splitlines():
            if "Task To Run:" in line:
                task_to_run = line.split("Task To Run:", 1)[1].strip()
                break
        return {
            "present": True,
            "running": running,
            "task_name": task_name,
            "command": task_to_run,
        }
    except Exception:
        return {"present": False, "running": False, "task_name": task_name, "command": None}


def disable_legacy_scheduled_task(task_name: str = LEGACY_TASK_NAME) -> tuple[bool, str]:
    """Stop and disable/remove the legacy Scheduled Task cleanly after new runtime handoff."""
    if sys.platform != "win32":
        return False, "Not on Windows"
    info = detect_legacy_scheduled_task(task_name)
    if not info["present"]:
        return True, f"No legacy task '{task_name}' found."
    try:
        _nw = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.run(["schtasks", "/End", "/TN", task_name], capture_output=True, text=True, timeout=5, creationflags=_nw)
        res = subprocess.run(
            ["schtasks", "/Delete", "/TN", task_name, "/F"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=_nw,
        )
        if res.returncode == 0:
            return True, f"Migrated and removed legacy task '{task_name}'."
        return False, f"Could not remove legacy task '{task_name}': {(res.stderr or res.stdout).strip()}"
    except Exception as exc:
        return False, f"Error removing legacy task '{task_name}': {exc}"


class PowerAssertionManager:
    """Thread-safe Windows idle-sleep controller backed by SetThreadExecutionState.

    All OS execution-state calls happen on ONE dedicated background thread so
    ES_CONTINUOUS is acquired and released cleanly on the owning thread.
    Display sleep is always preserved (ES_DISPLAY_REQUIRED is never set).
    """

    def __init__(
        self,
        mode: str = "smart",
        execution_state_fn: Optional[Callable[[int], int]] = None,
    ) -> None:
        self._mode = mode if mode in VALID_POWER_MODES else "smart"
        self._server_online = False
        self._active_operations: set[str] = set()
        self._current_flags: int = ES_CONTINUOUS
        self._lock = threading.Lock()
        self._queue: queue.Queue[Optional[int]] = queue.Queue()
        self._stop_event = threading.Event()
        self._exec_fn = execution_state_fn or self._default_exec_fn
        self._worker: Optional[threading.Thread] = threading.Thread(
            target=self._worker_loop,
            name="piphotos-power-state",
            daemon=True,
        )
        self._worker.start()

    @staticmethod
    def _default_exec_fn(flags: int) -> int:
        if sys.platform != "win32":
            return flags
        try:
            import ctypes
            return int(ctypes.windll.kernel32.SetThreadExecutionState(flags))
        except Exception:
            return 0

    @property
    def mode(self) -> str:
        with self._lock:
            return self._mode

    @property
    def current_flags(self) -> int:
        with self._lock:
            return self._current_flags

    @property
    def is_preventing_sleep(self) -> bool:
        with self._lock:
            return bool(self._current_flags & ES_SYSTEM_REQUIRED)

    def _compute_desired_flags_locked(self) -> int:
        if self._mode == "follow_windows" or not self._server_online:
            return ES_CONTINUOUS
        if self._mode == "always":
            return ES_CONTINUOUS | ES_SYSTEM_REQUIRED
        # smart (default): hold system wake only while uploads/critical work active
        if self._active_operations:
            return ES_CONTINUOUS | ES_SYSTEM_REQUIRED
        return ES_CONTINUOUS

    def _sync_locked(self) -> None:
        desired = self._compute_desired_flags_locked()
        if desired != self._current_flags:
            self._current_flags = desired
            if not self._stop_event.is_set():
                self._queue.put(desired)

    def _worker_loop(self) -> None:
        try:
            while True:
                flags = self._queue.get()
                if flags is None:
                    # Release any active assertion on this same owning thread before exit
                    try:
                        self._exec_fn(ES_CONTINUOUS)
                    except Exception:
                        pass
                    self._queue.task_done()
                    break
                try:
                    self._exec_fn(flags)
                except Exception as exc:
                    logger.debug("SetThreadExecutionState call failed: %s", exc)
                finally:
                    self._queue.task_done()
        except Exception:
            pass

    def set_mode(self, mode: str) -> str:
        if mode not in VALID_POWER_MODES:
            raise ValueError(f"Invalid power mode '{mode}'. Expected one of {VALID_POWER_MODES}")
        with self._lock:
            self._mode = mode
            self._sync_locked()
        self.flush()
        return mode

    def set_server_online(self, online: bool) -> None:
        with self._lock:
            self._server_online = online
            if not online:
                self._active_operations.clear()
            self._sync_locked()
        self.flush()

    def begin_operation(self, op_id: str) -> None:
        with self._lock:
            self._active_operations.add(op_id)
            self._sync_locked()
        self.flush()

    def end_operation(self, op_id: str) -> None:
        with self._lock:
            self._active_operations.discard(op_id)
            self._sync_locked()
        self.flush()

    def sync_busy(self, is_busy: bool, tag: str = "active_work") -> None:
        if is_busy:
            self.begin_operation(tag)
        else:
            self.end_operation(tag)

    def flush(self, timeout: float = 2.0) -> None:
        """Wait briefly for queued power state update to execute on owning worker thread."""
        if self._worker is None or not self._worker.is_alive():
            return
        sentinel_event = threading.Event()
        # Wait until queue empties safely
        self._queue.join()
        sentinel_event.set()

    def close(self) -> None:
        """Release system sleep assertion cleanly and shut down worker thread."""
        with self._lock:
            self._server_online = False
            self._active_operations.clear()
            self._current_flags = ES_CONTINUOUS
            if self._stop_event.is_set():
                return
            self._stop_event.set()
            self._queue.put(None)
        if self._worker is not None and self._worker.is_alive():
            self._worker.join(timeout=2.0)

    def status(self) -> dict:
        with self._lock:
            return {
                "mode": self._mode,
                "server_online": self._server_online,
                "active_operations": len(self._active_operations),
                "preventing_idle_sleep": bool(self._current_flags & ES_SYSTEM_REQUIRED),
                "display_sleep_preserved": True,
                "note": (
                    "Sleep prevention applies only to idle system sleep while the app runs. "
                    "It cannot prevent explicit user sleep, laptop lid closure, shutdown, or battery exhaustion."
                ),
            }
