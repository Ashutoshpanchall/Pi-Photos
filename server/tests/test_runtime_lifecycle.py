"""Phase 1 tests: Embedded Server Runtime, Single Instance, Library Lock, Autostart, Power, Redacted Diagnostics."""

from __future__ import annotations

import json
import logging
import socket
import ssl
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from piphotos_server.diagnostics import RedactingFilter, collect_redacted_diagnostics, redact_text
from piphotos_server.paths import resolve_paths
from piphotos_server.runtime import EmbeddedServerRuntime, RuntimeState
from piphotos_server.windows_integration import (
    ES_CONTINUOUS,
    ES_DISPLAY_REQUIRED,
    ES_SYSTEM_REQUIRED,
    AutostartManager,
    LibraryLock,
    LibraryLockError,
    SingleInstanceManager,
    PowerAssertionManager,
    _InMemoryRunStore,
    build_quoted_command,
)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _write_basic_config(data_dir: Path, port: int, name: str = "Phase1 Vault") -> dict:
    paths = resolve_paths(data_dir=data_dir)
    paths.ensure_dirs()
    cfg = {
        "name": name,
        "port": port,
        "storage": str(paths.storage_dir),
        "database": str(paths.db_path),
        "certs": str(paths.certs_dir),
    }
    paths.config_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return cfg


class TestEmbeddedRuntimeLifecycle:
    """RUN-01, RUN-02, RUN-03: In-process runtime lifecycle & failure isolation."""

    def test_unconfigured_library_reports_not_configured(self, tmp_path):
        data_dir = tmp_path / "fresh_data"
        rt = EmbeddedServerRuntime(data_dir=data_dir)
        try:
            st = rt.start(allow_unconfigured=False, enable_mdns=False)
            assert st.state == RuntimeState.NOT_CONFIGURED.value
            assert st.ready is False
            assert not (data_dir / "piphotos.db").exists()
        finally:
            rt.stop()
            rt.power_manager.close()

    def test_start_ready_stop_restart_preserves_identity(self, tmp_path):
        data_dir = tmp_path / "vault"
        port = _find_free_port()
        _write_basic_config(data_dir, port=port, name="Home Vault Test")

        rt = EmbeddedServerRuntime(data_dir=data_dir)
        try:
            st1 = rt.start(allow_unconfigured=True, enable_mdns=False, timeout=15.0)
            assert st1.state == RuntimeState.ONLINE.value
            assert st1.ready is True
            assert st1.port == port
            assert st1.storage_mounted is True
            assert st1.server_id
            assert st1.tls_fingerprint

            # Confirm live HTTPS /api/v1/info matches runtime identity
            ctx = ssl._create_unverified_context()
            with urllib.request.urlopen(f"https://127.0.0.1:{port}/api/v1/info", context=ctx, timeout=2.0) as resp:
                assert resp.status == 200
                info = json.loads(resp.read().decode("utf-8"))
            assert info["id"] == st1.server_id
            assert info["name"] == "Home Vault Test"

            # Stop and restart repeatedly on the SAME port (RUN-02)
            st_stop = rt.stop(timeout=8.0)
            assert st_stop.state == RuntimeState.STOPPED.value
            assert st_stop.ready is False

            # Library lock must be released cleanly so re-start succeeds immediately
            st2 = rt.restart(allow_unconfigured=False, enable_mdns=False, timeout=15.0)
            assert st2.state == RuntimeState.ONLINE.value
            assert st2.ready is True
            assert st2.server_id == st1.server_id
            assert st2.tls_fingerprint == st1.tls_fingerprint
        finally:
            rt.stop(timeout=8.0)
            rt.power_manager.close()

    def test_port_conflict_fails_cleanly_without_killing_owner(self, tmp_path):
        data_dir = tmp_path / "conflict_vault"
        port = _find_free_port()
        _write_basic_config(data_dir, port=port)

        # Occupy port with an unrelated listener
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", port))
        blocker.listen(1)
        rt = EmbeddedServerRuntime(data_dir=data_dir)
        try:
            st = rt.start(allow_unconfigured=True, enable_mdns=False, timeout=5.0)
            assert st.state == RuntimeState.FAILED.value
            assert st.ready is False
            assert st.error_code == "port_in_use"
            # Verify unrelated blocker socket is STILL alive and listening
            assert blocker.fileno() != -1
        finally:
            rt.stop()
            rt.power_manager.close()
            blocker.close()

    def test_corrupt_config_reports_error_and_never_overwrites(self, tmp_path):
        data_dir = tmp_path / "corrupt_vault"
        data_dir.mkdir(parents=True)
        cfg_path = data_dir / "config.json"
        corrupt_text = "{ bad json !!!"
        cfg_path.write_text(corrupt_text, encoding="utf-8")

        rt = EmbeddedServerRuntime(data_dir=data_dir)
        try:
            st = rt.start(allow_unconfigured=True, enable_mdns=False)
            assert st.state == RuntimeState.FAILED.value
            assert st.error_code == "corrupt_config"
            assert cfg_path.read_text(encoding="utf-8") == corrupt_text
        finally:
            rt.stop()
            rt.power_manager.close()

    def test_incomplete_tls_fails_instead_of_clobbering_cert(self, tmp_path):
        data_dir = tmp_path / "bad_tls"
        port = _find_free_port()
        _write_basic_config(data_dir, port=port)
        cert_file = data_dir / "certs" / "cert.pem"
        cert_file.write_text("KEEP-ORIGINAL-CERT", encoding="utf-8")

        rt = EmbeddedServerRuntime(data_dir=data_dir)
        try:
            st = rt.start(allow_unconfigured=True, enable_mdns=False)
            assert st.state == RuntimeState.FAILED.value
            assert st.error_code == "invalid_tls"
            assert cert_file.read_text(encoding="utf-8") == "KEEP-ORIGINAL-CERT"
        finally:
            rt.stop()
            rt.power_manager.close()

    def test_duplicate_library_lock_prevents_concurrent_runtime(self, tmp_path):
        data_dir = tmp_path / "locked_vault"
        port1 = _find_free_port()
        _write_basic_config(data_dir, port=port1)

        rt1 = EmbeddedServerRuntime(data_dir=data_dir)
        rt2 = EmbeddedServerRuntime(data_dir=data_dir)
        try:
            st1 = rt1.start(allow_unconfigured=True, enable_mdns=False, timeout=15.0)
            assert st1.state == RuntimeState.ONLINE.value

            st2 = rt2.start(
                config_override={"port": _find_free_port()},
                allow_unconfigured=True,
                enable_mdns=False,
                timeout=5.0,
            )
            assert st2.state == RuntimeState.FAILED.value
            assert st2.error_code == "library_locked"
        finally:
            rt2.stop()
            rt2.power_manager.close()
            rt1.stop()
            rt1.power_manager.close()

    def test_unmounted_storage_starts_degraded_and_rejects_uploads(self, tmp_path):
        data_dir = tmp_path / "degraded_vault"
        port = _find_free_port()
        _write_basic_config(data_dir, port=port)

        # First initialize normally so owner + .piphotos-storage exist
        rt = EmbeddedServerRuntime(data_dir=data_dir)
        try:
            st1 = rt.start(allow_unconfigured=True, enable_mdns=False, timeout=15.0)
            assert st1.state == RuntimeState.ONLINE.value
            rt.stop()

            # Simulate unplugged drive by removing mount marker
            marker = data_dir / "storage" / ".piphotos-storage"
            assert marker.is_file()
            marker.unlink()

            st2 = rt.start(allow_unconfigured=False, enable_mdns=False, timeout=15.0)
            assert st2.state == RuntimeState.DEGRADED.value
            assert st2.ready is True
            assert st2.storage_mounted is False
        finally:
            rt.stop()
            rt.power_manager.close()


class TestWindowsIntegration:
    """RUN-04, RUN-06, RUN-07: Single instance, library lock, autostart quoting, power modes."""

    def test_single_instance_signals_focus_to_primary(self, tmp_path):
        focused = threading.Event()
        inst1 = SingleInstanceManager(tmp_path, app_id=f"PiPhotosTest_{tmp_path.name}", on_focus=focused.set)
        inst2 = SingleInstanceManager(tmp_path, app_id=f"PiPhotosTest_{tmp_path.name}")
        try:
            assert inst1.acquire_or_activate() is True
            assert inst2.acquire_or_activate() is False
            assert focused.wait(timeout=3.0) is True
        finally:
            inst2.release()
            inst1.release()

    def test_library_lock_exclusive(self, tmp_path):
        lock1 = LibraryLock(tmp_path)
        lock2 = LibraryLock(tmp_path)
        lock1.acquire()
        try:
            with pytest.raises(LibraryLockError):
                lock2.acquire()
        finally:
            lock1.release()
        # Re-acquirable after release
        lock2.acquire()
        lock2.release()

    def test_autostart_quotes_paths_with_spaces_idempotently(self):
        store = _InMemoryRunStore()
        mgr = AutostartManager(value_name="PiPhotosTest", store=store)
        assert mgr.is_enabled() is False

        st = mgr.enable(
            executable=r"C:\Program Files\PiPhotos Server\PiPhotos.exe",
            args=["--tray", "--data-dir", r"D:\My Family Photos\Library"],
        )
        assert st["enabled"] is True
        cmd = st["command"]
        assert cmd == '"C:\\Program Files\\PiPhotos Server\\PiPhotos.exe" --tray --data-dir "D:\\My Family Photos\\Library"'
        assert st["runs_when"] == "after_windows_signin"
        assert st["elevation_required"] is False

        # Re-enabling stays idempotent (single value)
        mgr.enable(
            executable=r"C:\Program Files\PiPhotos Server\PiPhotos.exe",
            args=["--tray", "--data-dir", r"D:\My Family Photos\Library"],
        )
        assert len(store.values) == 1

        st_off = mgr.disable()
        assert st_off["enabled"] is False
        assert mgr.get_registered_command() is None

    def test_power_assertion_modes_and_release_on_same_thread(self):
        calls: list[tuple[int, int]] = []

        def fake_exec(flags: int) -> int:
            calls.append((threading.get_ident(), flags))
            return flags

        pm = PowerAssertionManager(mode="smart", execution_state_fn=fake_exec)
        try:
            pm.set_server_online(True)
            assert pm.is_preventing_sleep is False

            # Busy in smart mode acquires ES_CONTINUOUS | ES_SYSTEM_REQUIRED (never ES_DISPLAY_REQUIRED)
            pm.begin_operation("upload-1")
            assert pm.is_preventing_sleep is True
            assert pm.current_flags == (ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
            assert not (pm.current_flags & ES_DISPLAY_REQUIRED)

            # Ending operation releases sleep prevention
            pm.end_operation("upload-1")
            assert pm.is_preventing_sleep is False
            assert pm.current_flags == ES_CONTINUOUS

            # Always mode keeps system awake while online
            pm.set_mode("always")
            assert pm.is_preventing_sleep is True

            # Follow Windows mode releases immediately even while online
            pm.set_mode("follow_windows")
            assert pm.is_preventing_sleep is False

            # Back to smart + stopping server clears everything
            pm.set_mode("smart")
            pm.begin_operation("upload-2")
            assert pm.is_preventing_sleep is True
            pm.set_server_online(False)
            assert pm.is_preventing_sleep is False
        finally:
            pm.close()

        # Verify all SetThreadExecutionState calls happened on ONE single owning worker thread
        tids = {tid for tid, _ in calls}
        assert len(tids) == 1
        assert calls[-1][1] == ES_CONTINUOUS


class TestDiagnosticsRedaction:
    """SEC-08: Ensure tokens, codes, private keys, and personal paths are scrubbed."""

    def test_redacts_secrets_and_home_dir(self, tmp_path):
        paths = resolve_paths(data_dir=tmp_path / "diag_vault")
        paths.ensure_dirs()
        secret_tok = "tok_super_secret_local_admin_token_xyz"
        paths.local_admin_token_path.write_text(secret_tok, encoding="utf-8")

        raw_log = (
            f"Authorization: Bearer abcdef1234567890_secret\n"
            f"Pairing code: 482913\n"
            f"URI piphotos://pair?host=192.168.1.5&port=8443&tls_fp=AA:BB&code=K3N8Y7WD\n"
            f"Admin token {secret_tok}\n"
            f"-----BEGIN EC PRIVATE KEY-----\nSECRETKEYBYTES\n-----END EC PRIVATE KEY-----\n"
            f"User home {Path.home() / 'Pictures'}\n"
        )
        (paths.logs_dir / "server.log").write_text(raw_log, encoding="utf-8")

        report = collect_redacted_diagnostics(paths, include_doctor=False)
        serialized = json.dumps(report)

        assert "abcdef1234567890_secret" not in serialized
        assert "482913" not in serialized
        assert "K3N8Y7WD" not in serialized
        assert secret_tok not in serialized
        assert "SECRETKEYBYTES" not in serialized
        assert "[PRIVATE_KEY_REDACTED]" in serialized
        assert "[REDACTED]" in serialized

    def test_redacting_filter_scrubs_log_records(self):
        f = RedactingFilter(extra_secrets=["my-secret-admin-tok"])
        rec = logging.LogRecord(
            name="piphotos",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="Header Bearer %s code=%s",
            args=("very_secret_bearer_value", "884422"),
            exc_info=None,
        )
        assert f.filter(rec) is True
        assert "very_secret_bearer_value" not in str(rec.msg)
        assert "[REDACTED]" in str(rec.msg)
