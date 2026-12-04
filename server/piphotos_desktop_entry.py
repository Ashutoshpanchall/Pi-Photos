"""Windows frozen & desktop entrypoint for PiPhotos (WebView2 shell + CLI dispatch)."""

from __future__ import annotations

import json
import multiprocessing
from pathlib import Path
import sys
import tempfile


def _ensure_std_streams() -> None:
    """Guard against None stdout/stderr under windowed console=False PyInstaller executables."""
    import os
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _run_frozen_smoke_check(report_path: str) -> int:
    """Verify frozen bundle can import all runtime/media engines and serve loopback + LAN APIs cleanly."""
    from piphotos_server.desktop_server import DesktopServer
    from piphotos_server.media_engine import heif_supported
    from piphotos_server.runtime import EmbeddedServerRuntime
    from piphotos_server.setup_wizard import SetupWizardService
    from piphotos_server.windows_integration import PowerAssertionManager
    import httpx

    with tempfile.TemporaryDirectory(prefix="piphotos_frozen_smoke_") as tmp:
        root = Path(tmp)
        data_dir = root / "data"
        storage_dir = root / "storage"
        rt = EmbeddedServerRuntime(data_dir=data_dir, power_manager=PowerAssertionManager(mode="follow_windows"))
        wiz = SetupWizardService(data_dir=data_dir, update_pointer=False)
        setup_res = wiz.apply_setup({
            "mode": "fresh",
            "server_name": "Frozen Smoke Vault",
            "owner_name": "Owner",
            "data_dir": str(data_dir),
            "storage_dir": str(storage_dir),
            "port": 19888,
            "allocation_bytes": 100 * 1024 * 1024,
            "power_mode": "follow_windows",
            "autostart": False,
        })
        rt.refresh_paths()
        srv = DesktopServer(rt, existing_candidate_dirs=[data_dir], update_pointer=False)
        try:
            url = srv.start(timeout=10.0)
            st = rt.start(enable_mdns=False, timeout=12.0)
            with httpx.Client(base_url=url, timeout=5.0) as client:
                idx = client.get("/")
                tok = srv.issue_bootstrap_token()
                sess = client.post("/desktop/api/auth/session", json={"bootstrap_token": tok})
                assert idx.status_code == 200 and sess.status_code == 200
            lan = httpx.get(f"https://127.0.0.1:{st.port}/api/v1/info", verify=False, timeout=5.0)
            assert lan.status_code == 200
            out = {
                "frozen": bool(getattr(sys, "frozen", False)),
                "lan_state": st.state,
                "lan_port": st.port,
                "server_id": setup_res["server_id"],
                "heif_supported": heif_supported(),
                "frontend_served": idx.status_code == 200,
                "lan_info_ok": lan.status_code == 200,
            }
            Path(report_path).write_text(json.dumps(out, indent=2), encoding="utf-8")
        finally:
            srv.stop()
            rt.stop()
    return 0


def main() -> int:
    multiprocessing.freeze_support()
    _ensure_std_streams()

    argv = sys.argv[1:]
    if len(argv) >= 2 and argv[0] == "--smoke-check":
        return _run_frozen_smoke_check(argv[1])

    # Route bare launch or `--tray` directly to the WebView2 desktop shell
    if not argv or argv[0] in ("--tray", "--data-dir", "app"):
        from piphotos_server.desktop_shell import launch_desktop_app
        start_in_tray = "--tray" in argv
        data_dir = None
        if "--data-dir" in argv:
            idx = argv.index("--data-dir")
            if idx + 1 < len(argv):
                data_dir = argv[idx + 1]
        return launch_desktop_app(data_dir=data_dir, start_in_tray=start_in_tray)

    from piphotos_server.cli import main as cli_main
    return cli_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
