"""Phase 6 tests: Packaging layout, headless Linux dependency isolation, Inno Setup script sanity, and entrypoint smoke dispatch."""

from __future__ import annotations

import json
from pathlib import Path
import sys

SERVER_ROOT = Path(__file__).resolve().parent.parent
if str(SERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVER_ROOT))

import piphotos_desktop_entry


class TestPackagingAndIsolation:
    def test_pkg03_core_requirements_remain_linux_pi_compatible(self) -> None:
        core_reqs = (SERVER_ROOT / "requirements.txt").read_text(encoding="utf-8").lower()
        for win_pkg in ("pywebview", "pyinstaller", "pywin32", "clr_loader", "pythonnet"):
            assert win_pkg not in core_reqs, f"Windows-only dependency '{win_pkg}' leaked into core requirements.txt"

        desktop_reqs = (SERVER_ROOT / "requirements-desktop.txt").read_text(encoding="utf-8").lower()
        assert "pywebview" in desktop_reqs
        assert "pyinstaller" in desktop_reqs

    def test_pkg04_spec_and_inno_script_invariants(self) -> None:
        spec_txt = (SERVER_ROOT / "package" / "piphotos_server.spec").read_text(encoding="utf-8")
        assert 'exclude_binaries=True' in spec_txt
        assert 'name="PiPhotos"' in spec_txt
        assert 'console=False' in spec_txt
        assert 'piphotos_server/frontend' in spec_txt

        iss_txt = (SERVER_ROOT / "package" / "installer.iss").read_text(encoding="utf-8")
        assert "OutputBaseFilename=PiPhotos-Server-Setup" in iss_txt
        assert "PrivilegesRequired=lowest" in iss_txt
        assert "HasWebView2Runtime" in iss_txt
        assert "runasoriginaluser" in iss_txt
        assert "PiPhotos Server" in iss_txt  # Legacy scheduled task detection/disable when authorized
        assert "[UninstallDelete]" not in iss_txt  # Must never delete user data on uninstall

    def test_pkg05_desktop_entry_smoke_and_cli_dispatch(self, tmp_path: Path, monkeypatch) -> None:
        report = tmp_path / "entry_smoke.json"
        monkeypatch.setattr(sys, "argv", ["piphotos_desktop_entry.py", "--smoke-check", str(report)])
        rc = piphotos_desktop_entry.main()
        assert rc == 0
        data = json.loads(report.read_text(encoding="utf-8"))
        assert data["lan_state"] == "online"
        assert data["frontend_served"] is True
        assert data["lan_info_ok"] is True

        # CLI flags route cleanly to cli.main (e.g. `version`)
        monkeypatch.setattr(sys, "argv", ["piphotos_desktop_entry.py", "version"])
        assert piphotos_desktop_entry.main() == 0
