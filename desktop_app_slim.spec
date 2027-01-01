# -*- mode: python ; coding: utf-8 -*-

import sys
from pathlib import Path

from PyInstaller.utils.hooks import copy_metadata


project_root = Path.cwd()
sys.path.insert(0, str(project_root))
from video_automation.build_info import write_build_info

datas = [
    (str(write_build_info(project_root, "standard")), "."),
    (str(project_root / "web"), "web"),
    (str(project_root / ".env.example"), "."),
]
datas += copy_metadata("certifi")
datas += copy_metadata("Pillow")
for tool_script in ["check_desktop_tools.ps1", "install_desktop_tools.ps1"]:
    path = project_root / "tools" / tool_script
    if path.exists():
        datas.append((str(path), "tools"))
tools_bin = project_root / "tools" / "bin"
if tools_bin.exists():
    datas.append((str(tools_bin), "tools/bin"))

heavy_optional_excludes = [
    "accelerate",
    "av",
    "datasets",
    "funasr",
    "librosa",
    "llvmlite",
    "modelscope",
    "numba",
    "onnxruntime",
    "scipy",
    "sklearn",
    "soundfile",
    "tensorflow",
    "torch",
    "torchaudio",
    "torchvision",
    "transformers",
]


a = Analysis(
    ["desktop_app.py"],
    pathex=[str(project_root)],
    binaries=[],
    datas=datas,
    hiddenimports=["webview", "certifi"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=heavy_optional_excludes,
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="VideoAutomationStandard",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,  # Do not execute an optional UPX binary from PATH.
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    contents_directory=".",
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,  # Do not execute an optional UPX binary from PATH.
    upx_exclude=[],
    name="VideoAutomationStandard",
)
