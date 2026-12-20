# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller build for SINGLE-FILE executable (PharmacyManagement.exe).

Generates a single standalone executable (--onefile) containing:
- Application source code and dependencies (PySide6, openpyxl, etc.)
- All screens, database, and UI submodules
- Production licensing configuration
- Pre-populated read-only seed database (``seed/pharmacy.db``) copied to
  ``%LOCALAPPDATA%\\PharmacyManagementSystem\\pharmacy.db`` on first launch
"""

from pathlib import Path
import sys
from PyInstaller.utils.hooks import collect_submodules

PROJECT_ROOT = Path(SPECPATH).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

_COLLECTED_APP_MODULES = (
    collect_submodules("screens")
    + collect_submodules("database")
    + collect_submodules("ui")
    + collect_submodules("reports")
    + collect_submodules("core")
    + collect_submodules("licensing")
)
for _required_mod in ("ui.main_window", "screens.counter_sale", "screens.user_management", "database.owner_sync_dao"):
    if _required_mod not in _COLLECTED_APP_MODULES:
        raise SystemExit(f"[BUILD] Missing required submodule in collect_submodules: {_required_mod}")

SEED_DB = PROJECT_ROOT / "build" / "seed" / "pharmacy.db"
if not SEED_DB.is_file() or SEED_DB.stat().st_size == 0:
    raise SystemExit(
        f"[BUILD] Seed database snapshot not found or empty: {SEED_DB}\n"
        "Create a clean SQLite backup snapshot of data/pharmacy.db before building."
    )

APP_NAME = "PharmacyManagement"
block_cipher = None

a = Analysis(
    [str(PROJECT_ROOT / "main.py")],
    pathex=[str(PROJECT_ROOT)],
    binaries=[],
    datas=[
        (str(PROJECT_ROOT / "licensing" / "config.json"), "licensing"),
        (str(SEED_DB), "seed"),
    ],
    hiddenimports=[
        "PySide6.QtPrintSupport",
        "openpyxl",
        "openpyxl.cell",
        "openpyxl.styles",
        "openpyxl.utils",
        "openpyxl.workbook",
        "openpyxl.worksheet",
        "licensing",
        "licensing.client",
        "licensing.gate",
        "licensing.protocol",
        "licensing.storage",
        "licensing.qt",
        "licensing.fingerprint",
        "licensing.mobile_sync",
        "psutil",
        "httpx",
        "cryptography",
    ] + _COLLECTED_APP_MODULES,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "tkinter",
        "matplotlib",
        "scipy",
        "IPython",
        "notebook",
        "pytest",
        "sqlalchemy",
        "fastapi",
        "starlette",
        "uvicorn",
        "PySide6.QtQuick",
        "PySide6.QtQml",
        "PySide6.QtQmlModels",
        "PySide6.QtOpenGL",
        "PySide6.QtOpenGLWidgets",
        "PySide6.QtWebEngineCore",
        "PySide6.QtWebEngineWidgets",
        "PySide6.QtMultimedia",
        "PySide6.QtMultimediaWidgets",
        "PySide6.QtSql",
        "PySide6.QtTest",
        "PySide6.QtDesigner",
        "PySide6.QtHelp",
        "PySide6.QtBluetooth",
        "PySide6.QtSensors",
        "PySide6.QtSerialPort",
        "PySide6.QtPositioning",
        "PySide6.QtLocation",
        "PySide6.QtNfc",
        "PySide6.Qt3DCore",
        "PySide6.QtCharts",
        "PySide6.QtDBus",
        "PySide6.QtVirtualKeyboard",
        "PySide6.QtWebSockets",
        "PySide6.QtWebChannel",
        "PySide6.QtXml",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

# Trim unused Qt binaries & non-English translations so --onefile extracts
# ~40% less data and ~120 fewer files on every launch/close.
# NOTE: Qt6Network.dll is intentionally KEPT because Qt6Pdf.dll links to it.
_DROP_BINARY_SUBSTRINGS = (
    "opengl32sw.dll",
    "qt6quick",
    "qt6qml",
    "qt6opengl",
    "qt6virtualkeyboard",
    "qt6shadertools",
    "qt6dbus",
    "qt6websockets",
    "qt6webchannel",
    "qt6multimedia",
    "qt6sql",
    "qt6xml",
    "qtnetwork.pyd",
    "qdirect2d.dll",
    "qoffscreen.dll",
    "qminimal.dll",
    "qtvirtualkeyboardplugin.dll",
    "qtuiotouchplugin.dll",
    "qicns.dll",
    "qtga.dll",
    "qwbmp.dll",
    "qwebp.dll",
    "qtiff.dll",
    "qgif.dll",
    "imageformats\\qpdf.dll",
    "imageformats/qpdf.dll",
)

a.binaries = [
    b for b in a.binaries
    if not any(s in b[0].lower() for s in _DROP_BINARY_SUBSTRINGS)
]

# Keep only English Qt translations (skip ~100 foreign .qm files)
a.datas = [
    d for d in a.datas
    if not (
        ("translations\\" in d[0].lower() or "translations/" in d[0].lower())
        and d[0].lower().endswith(".qm")
        and "_en" not in d[0].lower()
    )
]

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name=APP_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=True,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=None,
)
