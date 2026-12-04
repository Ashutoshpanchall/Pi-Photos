"""Native Windows WebView2 + system tray shell hosting the loopback Desktop UI."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import sys
import threading
from typing import Any, Optional
from urllib.parse import urlsplit

from .desktop_server import DesktopServer
from .diagnostics import configure_rotating_logging
from .paths import ServerPaths, resolve_paths
from .runtime import EmbeddedServerRuntime
from .windows_integration import (
    AutostartManager,
    PowerAssertionManager,
    SingleInstanceManager,
)


logger = logging.getLogger("piphotos_server.shell")


def is_allowed_webview_url(target_url: str, base_url: str) -> bool:
    """Strictly allow only loopback URLs matching the DesktopServer origin (plus about:blank)."""
    raw = str(target_url or "").strip()
    if not raw or raw == "about:blank":
        return True
    target = urlsplit(raw)
    base = urlsplit(base_url)
    return (
        target.scheme == "http"
        and (target.hostname or "").lower() in ("127.0.0.1", "localhost")
        and target.port == base.port
    )


class DesktopJsBridge:
    """Narrow, explicitly allowlisted bridge exposed to the loopback WebView2 frame."""

    def __init__(
        self,
        desktop_server: DesktopServer,
        runtime: EmbeddedServerRuntime,
    ) -> None:
        self._desktop = desktop_server
        self._runtime = runtime
        self._window: Any = None
        self._initial_consumed = False
        self._lock = threading.Lock()

    def attach_window(self, window: Any) -> None:
        self._window = window

    def consume_bootstrap(self) -> dict[str, Any]:
        """Issue one initial short-lived single-use bootstrap token for first UI load."""
        with self._lock:
            if self._initial_consumed:
                return {"bootstrap_token": None}
            self._initial_consumed = True
        tok = self._desktop.issue_bootstrap_token(ttl_seconds=15.0)
        return {"bootstrap_token": tok}

    def unlock_local_owner(self) -> dict[str, Any]:
        """Issue a fresh 15s single-use owner bootstrap token on explicit desktop user unlock."""
        tok = self._desktop.issue_bootstrap_token(ttl_seconds=15.0)
        return {"bootstrap_token": tok}

    def pick_folder(self, title: str = "Select Folder") -> Optional[str]:
        if self._window is None:
            return None
        import webview  # type: ignore[import-not-found]
        result = self._window.create_file_dialog(webview.FileDialog.FOLDER)
        if result and len(result) > 0:
            return str(result[0])
        return None

    def pick_files(self, title: str = "Select Photos or Videos", allow_multiple: bool = True) -> list[str]:
        if self._window is None:
            return []
        import webview  # type: ignore[import-not-found]
        result = self._window.create_file_dialog(
            webview.FileDialog.OPEN,
            allow_multiple=bool(allow_multiple),
        )
        return [str(p) for p in result] if result else []

    def pick_save_file(self, default_name: str = "piphotos-backup.zip") -> Optional[str]:
        if self._window is None:
            return None
        import webview  # type: ignore[import-not-found]
        result = self._window.create_file_dialog(
            webview.FileDialog.SAVE,
            save_filename=default_name,
        )
        if isinstance(result, (list, tuple)):
            return str(result[0]) if result else None
        return str(result) if result else None

    def open_data_folder(self) -> bool:
        try:
            target = self._runtime.paths.data_dir
            target.mkdir(parents=True, exist_ok=True)
            if sys.platform == "win32":
                os.startfile(str(target))  # type: ignore[attr-defined]
            return True
        except Exception:
            return False


def _create_tray_icon_image() -> Any:
    """Draw crisp green/white PiPhotos badge icon in memory with Pillow."""
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((4, 4, 60, 60), radius=14, fill=(45, 106, 79, 255))
    draw.rounded_rectangle((14, 18, 50, 46), radius=6, outline=(255, 255, 255, 255), width=4)
    draw.ellipse((20, 23, 28, 31), fill=(255, 255, 255, 255))
    draw.polygon([(16, 44), (29, 32), (38, 40), (43, 35), (48, 44)], fill=(216, 243, 220, 255))
    return img


class DesktopShellController:
    """Coordinates embedded LAN runtime, loopback DesktopServer, tray icon, and WebView2 window."""

    def __init__(
        self,
        data_dir: Optional[Path | str] = None,
        *,
        start_in_tray: bool = False,
    ) -> None:
        self.paths: ServerPaths = resolve_paths(data_dir=data_dir)
        self.paths.ensure_dirs()
        configure_rotating_logging(self.paths.logs_dir)

        self.start_in_tray = start_in_tray
        self._quitting = threading.Event()
        self._window: Any = None
        self._tray: Any = None

        power_mode = "smart"
        if self.paths.config_path.is_file():
            try:
                import json
                cfg = json.loads(self.paths.config_path.read_text(encoding="utf-8"))
                power_mode = str(cfg.get("power_mode") or "smart")
            except Exception:
                pass

        self.power_manager = PowerAssertionManager(mode=power_mode)
        self.runtime = EmbeddedServerRuntime(data_dir=self.paths.data_dir, power_manager=self.power_manager)
        self.autostart = AutostartManager()
        self.desktop_server = DesktopServer(self.runtime, autostart_manager=self.autostart)
        self.bridge = DesktopJsBridge(self.desktop_server, self.runtime)
        self.single_instance = SingleInstanceManager(
            self.paths.data_dir / "runtime",
            app_id="PiPhotosDesktop",
            on_focus=self.show_window,
        )

    def show_window(self) -> None:
        win = self._window
        if win is not None:
            try:
                win.show()
                win.restore()
            except Exception:
                pass

    def hide_window(self) -> None:
        win = self._window
        if win is not None:
            try:
                win.hide()
            except Exception:
                pass

    def _toggle_server(self) -> None:
        st = self.runtime.status()
        if st.state in ("online", "degraded"):
            self.runtime.stop()
        elif self.runtime.is_configured:
            self.runtime.start()

    def shutdown(self) -> None:
        if self._quitting.is_set():
            return
        self._quitting.set()
        if self._tray is not None:
            try:
                self._tray.stop()
            except Exception:
                pass
        try:
            self.desktop_server.stop(timeout=5.0)
        except Exception:
            pass
        try:
            self.runtime.stop(timeout=8.0)
        except Exception:
            pass
        try:
            self.power_manager.close()
        except Exception:
            pass
        try:
            self.single_instance.release()
        except Exception:
            pass
        win = self._window
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass

    def _start_tray(self) -> None:
        try:
            import pystray  # type: ignore[import-not-found]
            menu = pystray.Menu(
                pystray.MenuItem("Open PiPhotos", lambda _icon, _item: self.show_window(), default=True),
                pystray.MenuItem(
                    "Start / Stop Server",
                    lambda _icon, _item: self._toggle_server(),
                ),
                pystray.MenuItem(
                    "Open Data Folder",
                    lambda _icon, _item: self.bridge.open_data_folder(),
                ),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Quit PiPhotos", lambda _icon, _item: self.shutdown()),
            )
            icon = pystray.Icon(
                "PiPhotos",
                _create_tray_icon_image(),
                "PiPhotos Server & Gallery",
                menu,
            )
            self._tray = icon
            t = threading.Thread(target=icon.run, name="piphotos-tray", daemon=True)
            t.start()
        except Exception as exc:
            logger.warning("System tray icon unavailable: %s", exc)

    def run(self) -> int:
        if not self.single_instance.acquire_or_activate():
            logger.info("Existing PiPhotos Desktop instance focused; exiting secondary process.")
            return 0

        try:
            import webview  # type: ignore[import-not-found]
        except ImportError:
            logger.warning("pywebview unavailable; falling back to classic desktop GUI.")
            self.single_instance.release()
            from .gui import launch_gui
            return launch_gui(data_dir=self.paths.data_dir, start_in_tray=self.start_in_tray)

        try:
            base_url = self.desktop_server.start(timeout=10.0)
            if self.runtime.is_configured:
                self.runtime.start(timeout=12.0)

            window = webview.create_window(
                "PiPhotos",
                url=base_url + "/",
                js_api=self.bridge,
                width=1240,
                height=820,
                min_size=(920, 620),
                hidden=self.start_in_tray,
                text_select=True,
                zoomable=False,
                background_color="#F6F5F0",
            )
            self._window = window
            self.bridge.attach_window(window)

            if window is not None:
                def _on_before_load(args: Any = None, *_rest: Any) -> bool:
                    url = getattr(args, "url", None) if args is not None else None
                    if url and not is_allowed_webview_url(str(url), base_url):
                        logger.warning("Blocked external WebView2 navigation: %s", url)
                        return False
                    return True

                def _on_closing() -> bool:
                    if not self._quitting.is_set() and self._tray is not None:
                        self.hide_window()
                        return False
                    return True

                window.events.before_load += _on_before_load
                window.events.closing += _on_closing

            self._start_tray()
            gui_backend = "edgechromium" if sys.platform == "win32" else None
            webview.start(gui=gui_backend, private_mode=True, debug=False)
            return 0
        finally:
            self.shutdown()


def launch_desktop_app(
    data_dir: Optional[Path | str] = None,
    *,
    start_in_tray: bool = False,
) -> int:
    """Entrypoint for the unified Windows WebView2 PiPhotos desktop application."""
    ctrl = DesktopShellController(data_dir=data_dir, start_in_tray=start_in_tray)
    return ctrl.run()
