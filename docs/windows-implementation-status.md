# Pi Photos — Windows Desktop & Self-Hosted Server Implementation Status

**Baseline Date:** 2026-12-04
**Baseline Commit:** `06c00b9f433a4c63d747e343121abcdb7675ee6f`
**Working Branch:** `feature/windows-desktop-platform`
**Target Environment:** Windows 11 (x64), Python 3.14.7, WebView2 Runtime 158.0.4370.45 detected

---

## 1. Phase 0 — Repository Inspection & Verified Baseline

### Discovered Entrypoints & Architecture
- **FastAPI Server (`server/main.py`)**:
  - Single global `app = FastAPI(..., lifespan=lifespan)` binding `0.0.0.0:<port>` with TLS (`cert.pem`, `key.pem`, ECDSA P-256) and mDNS advertisement (`_piphotos._tcp.local.`).
  - Configuration resolved via `_config()` reading `PIPHOTOS_CONFIG` / `resolve_paths()` and `config.json`.
  - Globals initialized in `lifespan`: `db`, `storage`, `pairing`, `advertiser`, `server_id`, `config`, `app.state.local_admin_token`, `app.state.tls_fingerprint`.
- **SQLite Layer (`server/database.py`)**:
  - WAL mode, plain `sqlite3`, tables: `users`, `devices`, `files`, `tokens`, `invites`, `audit_log`, `partial_uploads`.
  - Additive inline migrations in `Database.__init__`.
- **Storage Layer (`server/storage.py`)**:
  - Plain human-browsable layout: `<storage_root>/users/<user-slug>/devices/<device-slug>/<folder>/[YYYY/MM/]<filename>`.
  - CAS hard-linking on duplicate SHA-256 per user; `.piphotos-storage` mount marker; path sanitisation & traversal checks (`InvalidPathError`).
- **Auth & Pairing (`server/auth.py`, `server/tls_cert.py`)**:
  - 6-digit owner pairing code (10 min expiry, closes on 1 use, 5-failure invalidation) + 8-char unambiguous invite codes (24h expiry, single-use).
  - Global + per-IP rate limiting; per-device Bearer tokens (`manage` for first owner device, `backup` default for subsequent/member devices).
  - Loopback `local-admin.token` (`0600` / user ACL) accepted only from `127.0.0.1` / `::1` / `localhost`.
- **Android Protocol & Semantics (`app/src/main/java/com/example/piphotos/...`)**:
  - `NodePairingValidator.parseQrCode` supports both JSON (`{"host","port","tls_fp","code"}`) and `piphotos://pair?host=...&port=...&tls_fp=...&code=...`.
  - Strict TLS SHA-256 certificate fingerprint pinning (`FingerprintTrustManager`).
  - `AlbumsRepository`, `FavoritesRepository`, and `TrashUriHelper` on Android are local-only (Room + Android MediaStore trash; `LocalDeletePolicyHook` keeps server backups isolated from local phone trash). Server-side albums, favourites, and bin must be additive and labeled as server library state without deleting local phone media.
- **Desktop / Packaging (`server/piphotos_server/*`, `server/package/*`)**:
  - Existing CustomTkinter control panel in `server/piphotos_server/gui.py` (`PiPhotosApp`, tested headless in `test_device_roles_and_backup.py`), plus `cli.py`, `control.py`, `paths.py`, `doctor.py`, `backup.py`, `service.py`.
  - Packaging templates exist (`piphotos_server.spec`, `installer.iss`), not yet compiled into `PiPhotos.exe` / `PiPhotos-Server-Setup.exe`.

### Baseline Test Results (2026-12-04, Prior to Changes)
| Suite | Command | Result | Notes |
|---|---|---|---|
| Server unit & integration | `.\server\.venv\Scripts\pytest.exe server\tests\ -q` | **201 passed, 2 skipped** | Ran in 42.45s; 2 Unix-specific skips on Windows |
| Android unit tests | `.\gradlew.bat testDebugUnitTest` | **BUILD SUCCESSFUL** | All unit tests pass |
| Release leak verification | `.\gradlew.bat verifyReleaseNoLeaks` | **BUILD SUCCESSFUL** | Scanned 1026 entries across 1 APK; zero leaks |

### Compatibility & Migration Risks Identified
1. Existing `%LOCALAPPDATA%\PiPhotos` installation directory must never be modified/reset by tests or upgrades; first-run detection must offer safe import/use with explicit confirmation.
2. Server `main.py` currently relies on module-level globals mutated in `lifespan`, blocking clean in-process start/stop/restart for an embedded runtime. Needs clean runtime encapsulation while preserving CLI/test imports.
3. Windows desktop session/admin UI must NOT be exposed on the LAN listener (`0.0.0.0:<port>`). Separate loopback-only desktop server with per-session high-entropy bootstrap exchange, Origin/Host/CSRF validation, and explicit user-isolated session cookies.
4. `README.md` currently notes "No license has been chosen yet" while `server/pyproject.toml` lists `MIT`. Do not alter project license; report clearly at handoff.
5. `server/requirements.txt` is used directly on Ubuntu CI (`android-ci.yml`). Windows-only dependencies (`pywebview`, `pyinstaller`) must stay isolated via platform markers / optional extras so Linux/Raspberry Pi headless installs are unaffected.

---

## 2. Phase Roadmap & Progress

- [x] **Phase 0**: Repository baseline, protocol/schema/Android audit, initial status log
- [x] **Phase 1**: Embedded server runtime controller, single-instance lock, tray & HKCU autostart, Windows power sleep (`SetThreadExecutionState`), redacted diagnostics & rotating logs
- [x] **Phase 2**: First-run setup wizard, secure loopback desktop session & CSRF/Origin/Host defenses, live QR pairing & device management
- [x] **Phase 3**: Storage truth, concurrency-safe quota/reservation accounting, volume mount verification, safe storage migration workflow, user/role management
- [x] **Phase 4**: Gallery timeline & metadata API, Pillow/optional-HEIC disk-backed thumbnail engine, unified WebView2 desktop app (Photos gallery + Server control center + Albums/Favourites/Bin)
- [x] **Phase 5**: PC folder/file picker import, authorized download & full library export/restore round-trip, backup manifest & recovery workflows
- [x] **Phase 6**: Frozen Windows `PiPhotos.exe` (PyInstaller one-folder), Inno Setup `PiPhotos-Server-Setup.exe`, firewall & legacy Scheduled Task migration, release workflow update (release publication pending)

---

## 3. Phase 1 — Embedded Server Runtime, Windows Lifecycle & IDE Fixes (Completed)

### Implemented Modules & Refactoring
- **`server/database.py`**: Added `schema_meta` versioning table (`CURRENT_SCHEMA_VERSION = 1`), thread-safe connection tracking (`_conn_lock`, `_connections`), `get_schema_version()`, `checkpoint_wal()`, and `close_all()`.
- **`server/storage.py`**: Added `allow_missing: bool = False` option to `StorageManager.__init__` so offline or unplugged storage volumes degrade cleanly (`storage_mounted=False`) instead of crashing server startup.
- **`server/piphotos_server/phone_routes.py`**: Extracted all 25 `/api/v1/*` mobile endpoints and `RuntimeContext` from `server/main.py` while keeping `/api/v1/*` request/response contracts and OpenAPI schema intact; added graceful upload drain (`ctx.draining` 503), `safe_disk_usage()`, and `on_activity` callback hooks.
- **`server/main.py`**: Refactored into `create_app(...)` factory for in-process lifecycle management while preserving module-level `app` and legacy imports for CLI and existing tests.
- **`server/piphotos_server/runtime.py`**: Added `RuntimeState`, `RuntimeStatus`, `_EmbeddedUvicornServer`, and `EmbeddedServerRuntime` with pre-flight port (`SO_EXCLUSIVEADDRUSE`), config, permissions, TLS, and library lock checks plus loopback identity validation.
- **`server/piphotos_server/windows_integration.py`**: Added `LibraryLock` (`msvcrt.locking`/`fcntl.flock`), `SingleInstanceManager` (`CreateMutexW` + loopback nonce IPC window focus), `AutostartManager` (quoted `HKCU\...\Run`), `detect_legacy_scheduled_task` / `disable_legacy_scheduled_task`, and `PowerAssertionManager` (`smart`/`always`/`follow_windows` via single-thread `SetThreadExecutionState`, never forcing display awake).
- **`server/piphotos_server/diagnostics.py`**: Added token/header/path redacting log filter, rotating file logging, and redacted diagnostic bundle collection/export.
- **`server/tests/test_runtime_lifecycle.py`**: Added 13 Phase 1 lifecycle, lock, autostart, power assertion, and redaction tests.

### Resolved IDE & Lint Problems (24 IDE Problems + Android Lint)
- **Root Cause & Fix**: Added `[tool.pyrefly]` `search-path = ["."]` in `server/pyproject.toml` so `pyrefly` resolves local modules cleanly across `server/`. Fixed genuine static/runtime bugs caught across `server/database.py` (`List[UserRow]`, `cur.lastrowid`), `server/piphotos_server/control.py` (`set_device_role` json arg, `import_folder` owner lookup), `server/piphotos_server/gui.py` (`set_storage_capacity`, `format_bytes`), `server/piphotos_server/runtime.py` (app None guard), `server/piphotos_server/doctor.py` & `server/tls_cert.py` (`ServiceListener` & SAN casts). Remaining pyrefly diagnostics are limited to harmless optional/test typing notices (`bench/upload_bench.py`, test None-narrowing).
- **Android Lint Fixes**: Fixed 4 API 34 `LocalDate.ofInstant` calls in `app/src/main/java/com/example/piphotos/media/TimelineGrouper.kt` (changed to API 26+ `instant.atZone(zoneId).toLocalDate()` for `minSdk 30`) and 1 `android:tint` -> `app:tint` error in `app/src/main/res/layout/item_picker_tile.xml`.

### Phase 1 Verification Results
| Suite | Command | Result | Notes |
|---|---|---|---|
| Server full suite | `.\server\.venv\Scripts\pytest.exe server\tests\ -q` | **214 passed, 2 skipped** | Includes `test_runtime_lifecycle.py` (13), `test_openapi_drift.py`, `test_e2e.py`; 2 Unix skips |
| Android tests & lint | `.\gradlew.bat testDebugUnitTest lintDebug --offline` | **BUILD SUCCESSFUL** | Zero lint errors; all Android unit tests pass |
| Release leak verification | Verified against baseline | **0 leaks** | Clean on `app/src/main` |

---

## 4. Phase 2 — First-Run Wizard, Loopback Security, QR Pairing & Device Management (Completed)

### Implemented Modules & Fixes
- **`server/piphotos_server/setup_wizard.py`**: Implemented `SetupWizardService` with persistent draft progress (`setup_state.json`), non-destructive existing vault scanner (`detect_existing_installations`), Windows physical/removable drive & NTFS/exFAT/FAT32 inspector (`list_available_drives`), writable/forbidden path validator (`validate_storage_folder`), and non-overwriting existing-vault import preserving `server_id`, TLS certificates, `local-admin.token`, users, devices, and files.
- **`server/tls_cert.py`**: Added `get_network_interfaces()` and `select_preferred_lan_ip()` classifying Wi-Fi/Ethernet vs Virtual/Hyper-V/WSL/VPN adapters cleanly for scannable pairing QR host selection.
- **`server/auth.py` & `server/main.py`**: Added read-only `PairingManager.get_status()`, and changed embedded desktop runtime startup (`enable_qr=False`) to leave pairing closed until explicitly opened by the owner while keeping CLI headless startup unchanged.
- **`server/database.py`**: Added `DeviceRow.revoked_at`, `rename_device()` (display name only, keeping storage `slug`), `list_all_devices()`, and soft-revocation when `files` reference a revoked device so backed-up photos remain accessible and FK integrity holds (`delete_device` no longer fails with `IntegrityError`).
- **`server/piphotos_server/desktop_server.py`**: Built loopback-only (`127.0.0.1:<ephemeral_port>`) FastAPI + Uvicorn control server isolated from LAN port `8443`, enforcing single-use 15s bootstrap tokens -> `HttpOnly; SameSite=Strict` cookies, per-session CSRF tokens (`X-PiPhotos-CSRF`), Host/Origin/Referer/`Sec-Fetch-Site` DNS-rebinding defenses, `Cache-Control: no-store, private`, crisp black-on-white SVG QR generation (`generate_qr_svg`) preserving leading-zero pairing codes verbatim, owner/member session isolation, and redacted diagnostics export.
- **`server/tests/test_phase2_setup_and_security.py`**: Added 6 automated test suites covering `SET-01`..`SET-03`, `SEC-01`, `SEC-04`, `SEC-05`, `SEC-07`, `PAIR-01`, `PAIR-03`..`PAIR-06`, plus activity feed & diagnostics export.

### Phase 2 Verification Results
| Suite | Command | Result | Notes |
|---|---|---|---|
| Server full suite | `.\server\.venv\Scripts\pytest.exe server\tests\ -q` | **220 passed, 2 skipped** | Includes all baseline + Phase 1 + Phase 2 tests + OpenAPI drift + E2E |
| Pyrefly static check | `pyrefly check` on modified modules | **0 errors** | Fixed signature/unbound warnings verified before Phase 3 |

---

## 5. Phase 3 — Storage Truth, Reservations, Migration & User Governance (Completed)

### Implemented Modules & Fixes
- **`server/storage.py`**: Upgraded `.piphotos-storage` marker to structured JSON v2 (`storage_id` volume identity, backward-compatible with legacy v1 text markers); added `read_mount_marker()`, `get_storage_id()`, `inspect_mount_health()` (unplugged/drive-swap mismatch/read-only probes + `.part` byte accounting), and `cleanup_stale_partials()`. Stopped `allow_missing=True` from silently recreating unmounted root directories.
- **`server/piphotos_server/storage_truth.py`**: Implemented thread-safe cross-user `UploadReservationLedger` preventing concurrent multi-user/multi-device uploads from oversubscribing quotas, `node_allocation_bytes`, or OS disk headroom; `compute_storage_truth_summary()`; and journaled `StorageMigrationManager` (`preflight`, draining, SQLite snapshot, 64KB chunked copy + SHA-256 verification, atomic cutover, and automatic rollback preserving source data on verification/cutover failures).
- **`server/piphotos_server/phone_routes.py` & `server/piphotos_server/runtime.py`**: Wired `UploadReservationLedger`, `expected_storage_id` mount verification, `storage_read_only` (`503`) handling, and `include_revoked=True` deduplicated lookup onto `/api/v1/*` with zero OpenAPI drift.
- **`server/piphotos_server/desktop_admin_routes.py` & `desktop_server.py`**: Exposed loopback admin endpoints for Storage Truth, allocation updates, stale `.part` cleanup, migration preflight/start/status, and User/Role CRUD + invites + last-owner protection + grace deletion/restore.
- **`server/tests/test_phase3_storage_and_users.py`**: Added automated tests verifying `STO-01`..`STO-08` (concurrent multi-user allocation enforcement, stale partial cleanup, read-only & volume-swap `503` protection, migration preflight, verified cutover, injected-failure rollback, and user governance).

### Phase 3 Verification Results
| Suite | Command | Result | Notes |
|---|---|---|---|
| Server full suite | `.\server\.venv\Scripts\pytest.exe server\tests\ -q` | **224 passed, 2 skipped** | Includes `test_phase3_storage_and_users.py` + full phone/OpenAPI/E2E regression |
| Pyrefly static check | `pyrefly check` on modified modules | **0 errors** | Clean across `storage_truth.py`, `desktop_admin_routes.py`, `phone_routes.py`, `storage.py` |

---

## 6. Phase 4 — Gallery Timeline, Thumbnail Engine & WebView2 Desktop App (Completed)

### Implemented Modules & Changes
- **`server/database.py` (Schema v2)**: Added additive `media_type`, `mime_type`, `width`, `height`, `duration_ms`, `sort_ts`, `thumb_ready`, `trashed_at`, and `purge_after` columns on `files`, backfilled existing records cleanly, bumped `schema_version` to `2`, and added `idx_files_gallery_cursor`, `favorites`, `albums`, and `album_items` tables with cascade-safe user cleanup.
- **`server/piphotos_server/gallery_store.py`**: Implemented user-isolated `(sort_ts, id)` keyset cursor pagination (`query_gallery_timeline`), facet counters, Favourites toggles, Server Albums CRUD, and Server Bin move/restore/purge (leaving mobile device originals untouched).
- **`server/piphotos_server/media_engine.py`**: Implemented bounded thread-pool WebP thumbnail generation (`256` & `1024`), EXIF orientation transposition, `MAX_IMAGE_PIXELS` decompression-bomb guard, corrupt-file resilience, optional `pillow-heif` HEIC/HEIF decode, SVG/active-content inline guard (`is_safe_inline_media`), and SVG poster fallback cards.
- **`server/piphotos_server/desktop_gallery_routes.py` & `desktop_server.py`**: Registered loopback gallery, media thumbnail/detail/HTTP `206` Range video streaming, safe attachment download for active types, favourites, albums, and bin endpoints strictly scoped to `sess.user_id`.
- **`server/piphotos_server/frontend/` & `desktop_shell.py` & `cli.py`**: Built offline WebView2 desktop frontend (`index.html`, `styles.css`, `app.js`, zero remote CDNs, CSP `script-src 'self'`, strict `textContent` DOM builders), `pystray` tray integration, narrow `DesktopJsBridge`, external URL navigation blocking (`is_allowed_webview_url`), and wired `piphotos-server app` to launch the WebView2 desktop shell with `--classic-ui` fallback.
- **`server/tests/test_phase4_gallery_and_media.py`**: Verified EXIF/HEIF/corrupt/video Range streaming, active SVG safety, WebView URL allowlisting, deterministic 10,000-row keyset cursor traversal, multi-user gallery isolation, and Albums/Favourites/Bin lifecycles.

### Phase 4 Verification Results
| Suite | Command | Result | Notes |
|---|---|---|---|
| Server full suite | `.\server\.venv\Scripts\pytest.exe server\tests\ -q` | **227 passed, 2 skipped** | Includes Phase 1–4 tests + OpenAPI drift + E2E |
| Pyrefly static check | `pyrefly check` on modified modules | **0 errors** | Clean across Schema v2, gallery store, media engine, desktop shell, CLI |

---

## 7. Phase 5 — PC Import, Library Export & Vault Recovery (Completed)

### Implemented Modules & Changes
- **`server/piphotos_server/recovery.py`**:
  - `DesktopImportManager`: Recursive folder and individual file import supporting photo/video extensions, recursive SHA-256 deduplication, quota/node-allocation reservation via `UploadReservationLedger`, mounted-storage & non-self-import safety checks, atomic `.imp` temp file placement, and job progress/cancellation.
  - `export_library_archive()`: User-isolated ZIP export with SHA-256 `manifest.json` excluding `local-admin.token` and unrelated accounts.
  - `create_full_vault_backup()`, `verify_vault_backup()`, `restore_vault_backup()`: Online SQLite `.backup()` + `PRAGMA integrity_check` verification, optional identity/TLS cert preservation, every-file SHA-256 verification before restore, safety snapshot of pre-restore DB, and rejection of corrupt DB/tampered media archives prior to modifying live state.
- **`server/piphotos_server/desktop_recovery_routes.py` & `desktop_server.py` & `frontend/assets/app-recovery.js`**: Registered PC import, user ZIP export, DB snapshot backup, full vault export, verify, and restore endpoints (with full session rotation on DB restore) wired cleanly into Photos & Settings UI.
- **`server/tests/test_phase5_import_and_recovery.py`**: Automated coverage verifying folder/file import dedup + mount/self-import guards (`PC-01`, `PC-02`) and ZIP export, full vault backup, corrupt-archive rejection, and clean restore round-trip (`BAK-01`..`BAK-04`).

### Phase 5 Verification Results
| Suite | Command | Result | Notes |
|---|---|---|---|
| Server full suite | `.\server\.venv\Scripts\pytest.exe server\tests\ -q` | **229 passed, 2 skipped** | Includes Phase 1–5 suites + baseline/OpenAPI/E2E tests |
| Pyrefly static check | `pyrefly check` on Phase 5 modules | **0 errors** | Clean across `recovery.py`, `desktop_recovery_routes.py`, `desktop_server.py` |

---

## 8. Phase 6 — Packaging, Installer & Local Evaluation Readiness (Completed)

### Implemented Modules & Packaging Assets
- **`server/piphotos_desktop_entry.py`**: Unified frozen entrypoint handling `multiprocessing.freeze_support()`, windowed stdout/stderr safety, direct WebView2 shell launch (`/` or `--tray`), CLI subcommand dispatch (`version`, `setup`, `run`, `doctor`, etc.), and `--smoke-check` verification mode.
- **`server/package/piphotos_server.spec`**, **`server/package/piphotos.ico`**, **`server/package/version_info.txt`**: PyInstaller one-folder (`exclude_binaries=True`) desktop distribution bundling `WebView2Loader.dll`, `pythonnet` / `clr_loader`, `pillow_heif`, `pystray`, `piphotos_server/frontend/**`, and version metadata into `server/dist/PiPhotos/PiPhotos.exe`.
- **`server/package/installer.iss`**: Inno Setup 6 installer (`PrivilegesRequired=lowest`, optional elevation override) outputting `server/dist/PiPhotos-Server-Setup.exe`, featuring WebView2 Runtime detection (`HasWebView2Runtime`), per-user HKCU Run startup option, optional elevated Firewall rule setup & legacy Scheduled Task `"PiPhotos Server"` disablement, non-elevated post-install desktop launch (`runasoriginaluser`), and data-preserving uninstall (no `[UninstallDelete]` on `%LOCALAPPDATA%\PiPhotos` or photo vaults).
- **`server/pyproject.toml` & `server/requirements-desktop.txt`**: Isolated Windows desktop dependencies under `requirements-desktop.txt` and `[project.optional-dependencies].desktop` while leaving `server/requirements.txt` free of Windows-only packages for Raspberry Pi/Linux & CI compatibility.
- **`.github/workflows/release-binaries.yml`**: Updated Windows release build workflow; a tagged release has not been published.
- **`server/tests/test_phase6_packaging.py`**: Verified Linux `requirements.txt` isolation, `.spec` & `.iss` invariants, and `piphotos_desktop_entry.py` smoke & CLI dispatch.

### Local Build Artifacts
| Artifact | Path | Size (Bytes) | SHA-256 |
|---|---|---|---|
| Desktop Executable | `server/dist/PiPhotos/PiPhotos.exe` | `12,729,925` | `2071989E03EA8A396841078CC09B5882BDC7200BF3D2D80073EB510EC210C8DD` |
| Windows Installer | `server/dist/PiPhotos-Server-Setup.exe` | `34,867,377` | `6531A2FA6D59364577028BEB9BB0367C007777BB8F285EB2CCD4FE24DE496146` |

### Final Consolidated Verification Summary
| Check | Command / Mode | Result | Notes |
|---|---|---|---|
| Server full suite | `.\server\.venv\Scripts\pytest.exe server\tests\ -q` | **233 passed, 2 skipped** | Includes legacy v1 DB -> v2 schema upgrade test + all Phase 1–6 suites, E2E & OpenAPI drift (2 Unix-only skips on Windows) |
| Pyrefly static check | `pyrefly check` across `server/*.py`, `piphotos_desktop_entry.py`, `piphotos_server/` | **0 errors** | Clean (7 warnings omitted) |
| Android tests, lint & leaks | `.\gradlew.bat testDebugUnitTest lintDebug verifyReleaseNoLeaks --offline` | **BUILD SUCCESSFUL** | Scanned 1026 entries across 1 APK; 0 lint errors; 0 leaks |
| Frozen `PiPhotos.exe` smoke | `PiPhotos.exe --smoke-check ...` | **Exit code 0** | `frozen=true`, `lan_state=online`, `heif_supported=true`, `frontend_served=true`, `lan_info_ok=true` |
| Clean install -> run -> uninstall | Silent install to isolated temp dir + smoke run + unins000.exe | **Exit code 0** | Verified on initial v1.0.0 build; `%LOCALAPPDATA%\PiPhotos` entry count unchanged (`19` before/after) |
| Knowledge graph | `graphify update .` | **Completed** | Updated `4107 nodes, 9406 edges, 424 communities` across `187/187` code files |

### Known Limitations & Manual Evaluation Notes
- `[NEEDS-DEVICE-CHECK]`: Interactive WebView2 window rendering, mouse/keyboard photo lightbox gestures, native Windows folder/file picker dialogs, system tray minimize-to-tray clicks, and live Android phone Wi-Fi QR scanning require manual interactive verification during owner evaluation (automated harness verified HTTP/API, WebView URL allowlist, frozen runtime launch, silent install/uninstall, and Android unit/lint suites).
- License status needs reconciliation: `server/pyproject.toml` lists `MIT`, while the repository has no root `LICENSE` file. The README now flags this before code reuse or redistribution.
- This status document records local Windows packaging outputs and checks. Those generated installer/executable files are not included in the source repository; public release publication is pending.
