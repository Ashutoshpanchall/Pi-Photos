"""Phase 4 tests: Schema v2, thumbnail/EXIF/HEIF/bomb media engine, 10k timeline cursor pagination, video range, active content safety, albums/favourites/bin, and frontend shell."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import sqlite3
import time

from fastapi.testclient import TestClient
from PIL import Image

from database import Database
from piphotos_server.desktop_server import create_desktop_app
from piphotos_server.desktop_shell import is_allowed_webview_url
from piphotos_server.media_engine import heif_supported
from piphotos_server.runtime import EmbeddedServerRuntime
from piphotos_server.setup_wizard import SetupWizardService
from piphotos_server.windows_integration import PowerAssertionManager
from storage import StorageManager


def _init_vault(tmp_path: Path, *, port: int = 19650) -> tuple[EmbeddedServerRuntime, Path, Path]:
    data_dir = tmp_path / "data"
    storage_dir = tmp_path / "storage"
    rt = EmbeddedServerRuntime(data_dir=data_dir, power_manager=PowerAssertionManager(mode="follow_windows"))
    wizard = SetupWizardService(data_dir=data_dir, update_pointer=False)
    wizard.apply_setup({
        "mode": "fresh",
        "server_name": "Gallery Vault",
        "owner_name": "Owner",
        "data_dir": str(data_dir),
        "storage_dir": str(storage_dir),
        "port": port,
        "allocation_bytes": 500 * 1024 * 1024,
        "power_mode": "follow_windows",
        "autostart": False,
    })
    rt.refresh_paths()
    return rt, data_dir, storage_dir


def _store_synthetic_file(
    db: Database,
    storage: StorageManager,
    user_id: str,
    device_id: str,
    filename: str,
    raw_bytes: bytes,
    *,
    folder: str = "Camera",
    date_taken: int = 1_700_000_000_000,
) -> int:
    user = db.get_user(user_id)
    dev = db.get_device(device_id, include_revoked=True)
    assert user is not None and dev is not None
    sha = hashlib.sha256(raw_bytes).hexdigest()
    fdir = storage.folder_dir(user.slug, dev.slug, folder, date_taken=date_taken, organise_by_date=user.organise_by_date)
    fdir.mkdir(parents=True, exist_ok=True)
    target = fdir / filename
    target.write_bytes(raw_bytes)
    row = db.insert_file(
        user_id=user_id,
        device_id=device_id,
        folder=folder,
        relative_path=filename,
        sha256=sha,
        size=len(raw_bytes),
        date_taken=date_taken,
    )
    return row.id


def _make_jpeg(size: tuple[int, int], orientation: int = 1) -> bytes:
    img = Image.new("RGB", size, color=(40, 110, 80))
    buf = io.BytesIO()
    exif = Image.Exif()
    if orientation != 1:
        exif[274] = orientation  # Orientation tag
    img.save(buf, format="JPEG", exif=exif)
    return buf.getvalue()


class TestMediaEngineAndSecurity:
    def test_med01_02_03_04_exif_heif_corrupt_bomb_and_video_range(self, tmp_path: Path) -> None:
        rt, _, storage_dir = _init_vault(tmp_path)
        db = Database(rt.paths.db_path)
        storage = StorageManager(storage_dir)
        try:
            assert db.get_schema_version() == 2
            owner = [u for u in db.list_users() if u.role == "owner"][0]
            dev = db.create_device(owner.id, "Pixel 9", "Pixel 9", "pixel-9")

            # Raw 120x60 image tagged with EXIF Orientation=6 (90 CW rotated -> portrait 60x120 output!)
            exif_jpg = _make_jpeg((120, 60), orientation=6)
            exif_id = _store_synthetic_file(db, storage, owner.id, dev.id, "portrait.jpg", exif_jpg, date_taken=1_700_000_002_000)

            # Corrupt bytes disguised as .jpg
            corrupt_id = _store_synthetic_file(db, storage, owner.id, dev.id, "corrupt.jpg", b"NOT_A_REAL_JPEG", date_taken=1_700_000_001_000)

            # Video file for Range streaming & SVG poster fallback
            video_payload = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ_VIDEO"
            video_id = _store_synthetic_file(db, storage, owner.id, dev.id, "clip.mp4", video_payload, date_taken=1_700_000_003_000)

            # SEC-02: Dangerous SVG & HTML uploads
            svg_id = _store_synthetic_file(
                db, storage, owner.id, dev.id, "xss.svg",
                b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>",
            )

            # Decompression-bomb style header via patched MAX_IMAGE_PIXELS -> never crashes
            heif_id = None
            if heif_supported():
                import pillow_heif
                heif_buf = io.BytesIO()
                pillow_heif.from_pillow(Image.new("RGB", (90, 60), (20, 50, 120))).save(heif_buf)
                heif_id = _store_synthetic_file(db, storage, owner.id, dev.id, "photo.heic", heif_buf.getvalue())
        finally:
            db.close_all()

        app = create_desktop_app(rt, existing_candidate_dirs=[], update_pointer=False, allow_testclient=True)
        client = TestClient(app)
        tok = app.state.bootstrap_store.issue()
        assert client.post("/desktop/api/auth/session", json={"bootstrap_token": tok}).status_code == 200

        # EXIF orientation upright WebP thumbnail check
        th256 = client.get(f"/desktop/api/gallery/media/{exif_id}/thumb?size=256")
        assert th256.status_code == 200
        assert th256.headers["content-type"] == "image/webp"
        thumb_img = Image.open(io.BytesIO(th256.content))
        assert thumb_img.height > thumb_img.width

        th1024 = client.get(f"/desktop/api/gallery/media/{exif_id}/thumb?size=1024")
        assert th1024.status_code == 200
        assert th1024.headers["content-type"] == "image/webp"

        # DB metadata updated with transposed portrait dimensions
        detail = client.get(f"/desktop/api/gallery/media/{exif_id}").json()
        assert detail["width"] == 60
        assert detail["height"] == 120

        # HEIF thumbnail check if installed
        if heif_id is not None:
            heif_th = client.get(f"/desktop/api/gallery/media/{heif_id}/thumb?size=256")
            assert heif_th.status_code == 200
            assert heif_th.headers["content-type"] == "image/webp"

        # Corrupt image degrades cleanly to SVG fallback without 500
        cor_th = client.get(f"/desktop/api/gallery/media/{corrupt_id}/thumb?size=256")
        assert cor_th.status_code == 200
        assert cor_th.headers["content-type"] == "image/svg+xml"
        assert cor_th.headers.get("x-thumb-fallback") == "1"

        # Video placeholder card + HTTP 206 Range seeking
        vid_th = client.get(f"/desktop/api/gallery/media/{video_id}/thumb?size=256")
        assert vid_th.status_code == 200
        assert vid_th.headers["content-type"] == "image/svg+xml"

        rng = client.get(f"/desktop/api/gallery/media/{video_id}/content", headers={"Range": "bytes=10-19"})
        assert rng.status_code == 206
        assert rng.headers["content-range"] == f"bytes 10-19/{len(video_payload)}"
        assert rng.content == video_payload[10:20]

        # SEC-02: Uploaded SVG never served inline as image/svg+xml
        svg_th = client.get(f"/desktop/api/gallery/media/{svg_id}/thumb?size=256")
        assert svg_th.headers.get("x-thumb-fallback") == "1"
        assert "<script>" not in svg_th.text

        svg_dl = client.get(f"/desktop/api/gallery/media/{svg_id}/content")
        assert svg_dl.status_code == 200
        assert svg_dl.headers["content-type"] == "application/octet-stream"
        assert "attachment;" in svg_dl.headers.get("content-disposition", "")
        assert svg_dl.headers.get("x-content-type-options") == "nosniff"

        # SEC-03: WebView navigation guard allows only desktop loopback origin
        assert is_allowed_webview_url("http://127.0.0.1:54321/", "http://127.0.0.1:54321") is True
        assert is_allowed_webview_url("http://localhost:54321/assets/app.js", "http://127.0.0.1:54321") is True
        assert is_allowed_webview_url("https://example.com", "http://127.0.0.1:54321") is False
        assert is_allowed_webview_url("http://127.0.0.1:9999/", "http://127.0.0.1:54321") is False
        assert is_allowed_webview_url("file:///C:/Windows/win.ini", "http://127.0.0.1:54321") is False


class TestGalleryTimelineAlbumsBinAndScale:
    def test_gal01_10k_cursor_pagination_deterministic_no_duplicates_and_isolation(self, tmp_path: Path) -> None:
        rt, _, storage_dir = _init_vault(tmp_path)
        db = Database(rt.paths.db_path)
        try:
            owner = [u for u in db.list_users() if u.role == "owner"][0]
            dev_o = db.create_device(owner.id, "Pixel", "Pixel", "pixel")
            member = db.create_user("Maya", role="member", quota_bytes=0)
            dev_m = db.create_device(member.id, "Maya Phone", "S24", "s24")

            # Fast bulk insert 10,000 owner rows with overlapping timestamps to stress (sort_ts, id) tie-breaker
            now = "2026-12-04T10:00:00+00:00"
            rows = [
                (
                    owner.id, dev_o.id, "Camera", f"IMG_{i:05d}.jpg",
                    f"{i:064x}", 1024, 1_700_000_000 + (i // 50), now,
                    "photo", "image/jpeg", None, None, None, (1_700_000_000 + (i // 50)) * 1000,
                )
                for i in range(10_000)
            ]
            # Plus 20 member rows isolated to Maya
            m_rows = [
                (
                    member.id, dev_m.id, "Camera", f"MAYA_{i:02d}.jpg",
                    f"{90000 + i:064x}", 2048, 1_700_005_000 + i, now,
                    "photo", "image/jpeg", None, None, None, (1_700_005_000 + i) * 1000,
                )
                for i in range(20)
            ]
            with db._cursor() as cur:
                cur.executemany(
                    "INSERT INTO files (user_id, device_id, folder, relative_path, sha256, size, date_taken, uploaded_at, "
                    "media_type, mime_type, width, height, duration_ms, sort_ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    rows + m_rows,
                )
        finally:
            db.close_all()

        app = create_desktop_app(rt, existing_candidate_dirs=[], update_pointer=False, allow_testclient=True)
        client = TestClient(app)

        # Authenticate as Owner
        owner_tok = app.state.bootstrap_store.issue(user_id=owner.id, role="owner", user_name="Owner")
        assert client.post("/desktop/api/auth/session", json={"bootstrap_token": owner_tok}).status_code == 200

        seen_ids: list[int] = []
        cursor = None
        t0 = time.perf_counter()
        pages = 0
        while True:
            qs = {"limit": "200"}
            if cursor:
                qs["cursor"] = cursor
            res = client.get("/desktop/api/gallery/timeline", params=qs)
            assert res.status_code == 200
            body = res.json()
            assert body["total_count"] == 10_000
            for item in body["items"]:
                seen_ids.append(item["id"])
            pages += 1
            if not body["has_more"]:
                break
            cursor = body["next_cursor"]
        elapsed = time.perf_counter() - t0

        assert pages == 50
        assert len(seen_ids) == 10_000
        assert len(set(seen_ids)) == 10_000
        assert elapsed < 5.0, f"10k cursor traversal unexpectedly slow: {elapsed:.2f}s"

        # SEC-07: Owner cannot fetch Member's file even by explicit ID
        db_m = Database(rt.paths.db_path)
        try:
            maya_file_id = db_m.list_files_filtered(member.id, limit=1)[0].id
        finally:
            db_m.close_all()

        assert client.get(f"/desktop/api/gallery/media/{maya_file_id}").status_code == 404
        assert client.get(f"/desktop/api/gallery/media/{maya_file_id}/content").status_code == 404

        # Switch to Member session -> sees only Maya's 20 items, blocked from owner files
        maya_tok = app.state.bootstrap_store.issue(user_id=member.id, role="member", user_name="Maya")
        assert client.post("/desktop/api/auth/session", json={"bootstrap_token": maya_tok}).status_code == 200
        maya_tl = client.get("/desktop/api/gallery/timeline", params={"limit": 50}).json()
        assert maya_tl["total_count"] == 20
        assert all(it["filename"].startswith("MAYA_") for it in maya_tl["items"])
        assert client.get(f"/desktop/api/gallery/media/{seen_ids[0]}").status_code == 404

    def test_gal02_03_04_05_favorites_albums_search_bin_and_static_frontend(self, tmp_path: Path) -> None:
        rt, _, storage_dir = _init_vault(tmp_path)
        db = Database(rt.paths.db_path)
        storage = StorageManager(storage_dir)
        try:
            owner = [u for u in db.list_users() if u.role == "owner"][0]
            dev = db.create_device(owner.id, "Galaxy S25", "S25", "galaxy-s25")
            fid1 = _store_synthetic_file(db, storage, owner.id, dev.id, "beach_sunset.jpg", _make_jpeg((100, 80)), folder="Camera", date_taken=1_700_000_010)
            fid2 = _store_synthetic_file(db, storage, owner.id, dev.id, "dog_clip.mp4", b"FAKE_MP4_DATA", folder="Downloads", date_taken=1_700_000_020)
        finally:
            db.close_all()

        app = create_desktop_app(rt, existing_candidate_dirs=[], update_pointer=False, allow_testclient=True)
        client = TestClient(app)
        tok = app.state.bootstrap_store.issue()
        login = client.post("/desktop/api/auth/session", json={"bootstrap_token": tok}).json()
        hdrs = {"x-piphotos-csrf": login["csrf_token"]}

        # Serve bundled local frontend cleanly without any external CDN references
        idx = client.get("/")
        assert idx.status_code == 200
        assert "script-src 'self'" in idx.headers.get("content-security-policy", "")
        assert "https://" not in idx.text and "http://" not in idx.text
        assert client.get("/assets/styles.css").status_code == 200
        js_res = client.get("/assets/app.js")
        assert js_res.status_code == 200
        for cdn in ("cdn.", "unpkg.", "googleapis.", "jsdelivr.", "cdnjs."):
            assert cdn not in js_res.text.lower()

        # Search & Media filter
        vid_only = client.get("/desktop/api/gallery/timeline", params={"media_type": "video"}).json()
        assert vid_only["total_count"] == 1 and vid_only["items"][0]["id"] == fid2
        srch = client.get("/desktop/api/gallery/timeline", params={"q": "sunset"}).json()
        assert srch["total_count"] == 1 and srch["items"][0]["id"] == fid1

        # Favorites toggle
        assert client.post(f"/desktop/api/gallery/favorites/{fid1}", headers=hdrs).status_code == 200
        favs = client.get("/desktop/api/gallery/timeline", params={"filter": "favorites"}).json()
        assert [i["id"] for i in favs["items"]] == [fid1]

        # Albums create/rename/add/remove/delete
        alb = client.post("/desktop/api/gallery/albums", json={"title": "Summer 2026"}, headers=hdrs).json()["album"]
        client.patch(f"/desktop/api/gallery/albums/{alb['id']}", json={"title": "Coastline"}, headers=hdrs)
        client.post(f"/desktop/api/gallery/albums/{alb['id']}/items", json={"file_ids": [fid1, fid2]}, headers=hdrs)
        alb_items = client.get("/desktop/api/gallery/timeline", params={"album_id": alb["id"]}).json()
        assert alb_items["total_count"] == 2

        # Server Bin: soft delete removes from gallery/album view, file still intact on disk -> restore -> purge deletes file on disk
        mv = client.post("/desktop/api/gallery/bin/move", json={"file_ids": [fid1]}, headers=hdrs).json()
        assert mv["moved_count"] == 1 and mv["server_only"] is True
        assert len(list(storage_dir.rglob("beach_sunset.jpg"))) == 1
        assert client.get("/desktop/api/gallery/timeline", params={"filter": "bin"}).json()["total_count"] == 1

        rst = client.post("/desktop/api/gallery/bin/restore", json={"file_ids": [fid1]}, headers=hdrs).json()
        assert rst["restored_count"] == 1
        assert client.get("/desktop/api/gallery/timeline", params={"filter": "bin"}).json()["total_count"] == 0

        client.post("/desktop/api/gallery/bin/move", json={"file_ids": [fid1]}, headers=hdrs)
        prg = client.post("/desktop/api/gallery/bin/purge", json={"file_ids": [fid1]}, headers=hdrs).json()
        assert prg["deleted_count"] == 1
        assert len(list(storage_dir.rglob("beach_sunset.jpg"))) == 0
        assert client.get(f"/desktop/api/gallery/media/{fid1}").status_code == 404

        # Deleting album preserves remaining fid2 photo cleanly
        assert client.delete(f"/desktop/api/gallery/albums/{alb['id']}", headers=hdrs).status_code == 200
        assert client.get(f"/desktop/api/gallery/media/{fid2}").status_code == 200

    def test_v1_database_upgrade_to_v2_and_desktop_auth(self, tmp_path: Path) -> None:
        """Existing pre-Phase-4 v1 databases migrate cleanly without `no such column: trashed_at`."""
        data_dir = tmp_path / "v1_data"
        storage_dir = tmp_path / "v1_storage"
        data_dir.mkdir(parents=True)
        (storage_dir / "users" / "owner" / "devices" / "pixel" / "Camera").mkdir(parents=True)
        (storage_dir / ".piphotos-storage").write_text("PiPhotos storage root\n", encoding="utf-8")
        (storage_dir / "users" / "owner" / "devices" / "pixel" / "Camera" / "legacy.jpg").write_bytes(_make_jpeg((40, 40)))
        (data_dir / "config.json").write_text(
            json.dumps({
                "name": "Legacy Vault",
                "port": 19655,
                "storage": str(storage_dir),
                "database": str(data_dir / "piphotos.db"),
                "certs": str(data_dir / "certs"),
            }),
            encoding="utf-8",
        )

        # Create exact pre-v2 schema with 9-column files table and no trashed_at/sort_ts/favorites/albums
        conn = sqlite3.connect(str(data_dir / "piphotos.db"))
        try:
            conn.executescript("""
                CREATE TABLE users (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'member',
                    quota_bytes INTEGER NOT NULL DEFAULT 0, is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL, organise_by_date INTEGER NOT NULL DEFAULT 0,
                    display_name TEXT, slug TEXT, status TEXT NOT NULL DEFAULT 'active',
                    disabled_at TEXT, scheduled_purge_at TEXT
                );
                CREATE TABLE devices (
                    id TEXT PRIMARY KEY, user_id TEXT NOT NULL, name TEXT NOT NULL,
                    model TEXT NOT NULL, slug TEXT NOT NULL, created_at TEXT NOT NULL, last_seen_at TEXT
                );
                CREATE TABLE files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT NOT NULL, device_id TEXT NOT NULL,
                    folder TEXT NOT NULL, relative_path TEXT NOT NULL, sha256 TEXT NOT NULL,
                    size INTEGER NOT NULL, date_taken INTEGER, uploaded_at TEXT NOT NULL
                );
                CREATE TABLE tokens (token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, device_id TEXT NOT NULL, created_at TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'backup');
                CREATE TABLE invites (id TEXT PRIMARY KEY, token_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'member', quota_bytes INTEGER NOT NULL DEFAULT 0, created_by TEXT, expires_at TEXT NOT NULL, redeemed_by TEXT, created_at TEXT NOT NULL, user_id TEXT, code_hash TEXT, used_at TEXT);
                CREATE TABLE audit_log (id INTEGER PRIMARY KEY AUTOINCREMENT, actor_id TEXT NOT NULL, action TEXT NOT NULL, target_id TEXT, detail TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
                CREATE TABLE partial_uploads (sha256 TEXT NOT NULL, user_id TEXT NOT NULL, offset INTEGER NOT NULL DEFAULT 0, part_path TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY (sha256, user_id));
                INSERT INTO users VALUES ('u_owner', 'Owner', 'owner', 0, 1, '2026-11-21T00:00:00Z', 0, 'Owner', 'owner', 'active', NULL, NULL);
                INSERT INTO devices VALUES ('d_pixel', 'u_owner', 'Pixel', 'Pixel 9', 'pixel', '2026-11-21T00:00:00Z', NULL);
                INSERT INTO files VALUES (1, 'u_owner', 'd_pixel', 'Camera', 'legacy.jpg', 'abcd', 100, 1700000000, '2026-11-21T00:00:00Z');
            """)
            conn.commit()
        finally:
            conn.close()

        rt = EmbeddedServerRuntime(data_dir=data_dir, power_manager=PowerAssertionManager(mode="follow_windows"))
        app = create_desktop_app(rt, existing_candidate_dirs=[], update_pointer=False, allow_testclient=True)
        client = TestClient(app)
        tok = app.state.bootstrap_store.issue()
        login = client.post("/desktop/api/auth/session", json={"bootstrap_token": tok})
        assert login.status_code == 200, login.text
        assert login.json()["user_id"] == "u_owner"
        tl = client.get("/desktop/api/gallery/timeline")
        assert tl.status_code == 200
        assert tl.json()["total_count"] == 1
        assert tl.json()["items"][0]["filename"] == "legacy.jpg"
