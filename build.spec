# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller specification for RobRun Raid Guard (Windows onefile GUI)."""

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

block_cipher = None

datas = [
    ("src/ui", "src/ui"),
    ("assets", "assets"),
]
datas += collect_data_files("webview")

hiddenimports = [
    "cv2",
    "numpy",
    "PIL",
    "mss",
    "mss.windows",
    "psutil",
    "requests",
    "pycaw",
    "pycaw.pycaw",
    "comtypes",
    "comtypes.stream",
    "pydirectinput",
    "win32api",
    "win32con",
    "win32gui",
    "win32process",
    "pywintypes",
    "clr",
    "pythonnet",
]
hiddenimports += collect_submodules("webview")
hiddenimports += collect_submodules("src")

a = Analysis(
    ["src/main.py"],
    pathex=["."],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "scipy", "pandas", "pytest"],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name="RobRunRaidGuard",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
