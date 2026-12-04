# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import (
    collect_all,
    collect_data_files,
)

datas = [
    ("logo.png", "."),
    ("logo.ico", "."),
]
binaries = []
hiddenimports = [
    "mytoon_studio",
    "gui_downloader",
    "video_downloader",
    "video_core",
    "PIL._tkinter_finder",
    "lxml.etree",
    "lxml._elementpath",
    "bs4",
    "httpx",
    "deep_translator",
    "playwright.sync_api",
    "faster_whisper",
    "ctranslate2",
    "onnxruntime",
    "cv2",
    "numpy",
    "av",
    "tokenizers",
    "huggingface_hub",
]

for pkg in ("customtkinter", "certifi", "faster_whisper"):
    datas += collect_data_files(pkg)

for pkg in ("playwright", "ctranslate2", "onnxruntime", "av", "rapidocr_onnxruntime", "yt_dlp"):
    p_datas, p_bins, p_hidden = collect_all(pkg)
    datas += p_datas
    binaries += p_bins
    hiddenimports += p_hidden

a = Analysis(
    ["mytoon_studio.py"],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=list(dict.fromkeys(hiddenimports)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "nvidia",
        "torch",
        "torchvision",
        "torchaudio",
        "scipy",
        "matplotlib",
        "pandas",
        "IPython",
        "jupyter",
        "notebook",
        "pytest",
        "imageio_ffmpeg",
        "tkinter.test",
    ],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="MYTOON-Studio",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=["logo.ico"],
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="MYTOON-Studio",
)
