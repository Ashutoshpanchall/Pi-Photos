# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec producing the self-contained one-folder Windows PiPhotos.exe bundle."""

from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_submodules

spec_dir = Path(SPECPATH).resolve()
server_dir = spec_dir.parent

datas = [
    (str(server_dir / "piphotos_server" / "frontend"), "piphotos_server/frontend"),
]
binaries = []
hiddenimports = [
    "main",
    "auth",
    "database",
    "storage",
    "tls_cert",
    "discovery",
    "models",
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.lifespan.on",
    "zeroconf._utils.ipaddress",
    "zeroconf._handlers.answers",
    "qrcode",
]

for pkg in ("webview", "clr_loader", "pythonnet", "pillow_heif", "pystray"):
    pkg_datas, pkg_bins, pkg_hidden = collect_all(pkg)
    datas.extend(pkg_datas)
    binaries.extend(pkg_bins)
    hiddenimports.extend(pkg_hidden)

hiddenimports.extend(collect_submodules("piphotos_server"))
hiddenimports.extend(collect_submodules("PIL"))

a = Analysis(
    [str(server_dir / "piphotos_desktop_entry.py")],
    pathex=[str(server_dir)],
    binaries=binaries,
    datas=datas,
    hiddenimports=list(dict.fromkeys(hiddenimports)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "pytest",
        "_pytest",
        "customtkinter",
        "tkinter",
        "unittest",
        "matplotlib",
        "numpy",
        "pandas",
    ],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="PiPhotos",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    icon=str(spec_dir / "piphotos.ico"),
    version=str(spec_dir / "version_info.txt"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="PiPhotos",
)
