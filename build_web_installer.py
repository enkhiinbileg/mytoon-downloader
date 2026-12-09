"""
Build ultra-lightweight (~0.3 MB) MYTOON Studio Web Installer:
  dist/MYTOON-Studio-WebSetup.exe   (single tiny .exe ready to send via Telegram/Messenger/Drive)
  dist/MYTOON-Studio-WebSetup.zip   (WebSetup.exe + Mongolian instructions)

On the recipient's laptop, it automatically downloads & installs:
  - Standalone Python 3.12 (via uv, zero manual Python install)
  - All Webtoon + Video & SRT packages (+ optional Whisper AI / OCR / NVIDIA CUDA)
  - FFmpeg + FFprobe (GitHub CDN) & latest yt-dlp.exe
  - Desktop & Start Menu shortcuts + Windows Uninstall entry
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
DIST_DIR = os.path.join(ROOT, "dist")
INSTALLER_DIR = os.path.join(ROOT, "web_installer")
CS_SRC = os.path.join(INSTALLER_DIR, "MytoonWebInstaller.cs")
LAUNCHER_CS_SRC = os.path.join(INSTALLER_DIR, "MytoonLauncher.cs")
MANIFEST_SRC = os.path.join(INSTALLER_DIR, "app.manifest")

APP_VERSION = "2.0"

CORE_FILES = [
    "mytoon_studio.py",
    "gui_downloader.py",
    "video_downloader.py",
    "video_core.py",
    "logo.png",
    "logo.ico",
]

REQUIREMENTS_CORE = """customtkinter>=5.2.0
httpx>=0.27.0
pillow>=10.0.0
beautifulsoup4>=4.12.0
lxml>=5.0.0
playwright>=1.45.0
deep-translator>=1.11.0
yt-dlp
"""

REQUIREMENTS_AI = """faster-whisper>=1.1.0
rapidocr-onnxruntime>=1.3.0
opencv-python-headless>=4.9.0
"""

GUIDE_TEXT = """============================================================
  MYTOON STUDIO v2.0 — ХЯЛБАР СУУЛГАГЧ (~0.3 MB)
============================================================

1. "MYTOON-Studio-WebSetup.exe" дээр давхар дарж нээнэ үү.
   * Windows SmartScreen анхааруулга гарвал:
     "More info" -> "Run anyway" дарна уу.

2. "Суулгах" товч дарахад програм таны компьютер дээр бүх
   шаардлагатай хэрэгслийг автоматаар татаж суулгана:
   - Python 3.12 орчин + Webtoon & Video сангууд (гараар суулгах шаардлагагүй)
   - FFmpeg + FFprobe + yt-dlp сүүлийн хувилбар
   - Whisper AI + Video OCR (+ NVIDIA GPU илэрвэл CUDA хурдасгагч)

3. Суулгалт дуусахад Desktop дээр "MYTOON Studio" товчлол
   үүсэж програм автоматаар нээгдэнэ.

4. Дараа нь шинэ хувилбар гарвал дахин MYTOON-Studio-WebSetup.exe
   ажиллуулж "Шинэчлэх" дарахад 1 секундэд шинэчлэгдэнэ
   (Python, FFmpeg, AI багцуудыг дахиж татахгүй).
"""


def find_csc_exe() -> str:
    windir = os.environ.get("WINDIR", r"C:\Windows")
    for arch in ("Framework64", "Framework"):
        cand = os.path.join(windir, "Microsoft.NET", arch, "v4.0.30319", "csc.exe")
        if os.path.isfile(cand):
            return cand
    raise FileNotFoundError(".NET Framework 4 csc.exe олдсонгүй.")


def zip_directory(src_dir: str, out_zip: str) -> None:
    if os.path.isfile(out_zip):
        os.remove(out_zip)
    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for dirpath, _dirnames, filenames in os.walk(src_dir):
            for fn in filenames:
                full = os.path.join(dirpath, fn)
                arc = os.path.relpath(full, src_dir).replace("\\", "/")
                zf.write(full, arc)


def main() -> None:
    os.makedirs(DIST_DIR, exist_ok=True)
    csc_exe = find_csc_exe()
    work_dir = tempfile.mkdtemp(prefix="mytoon-web-setup-")
    stage_dir = os.path.join(work_dir, "payload")
    os.makedirs(stage_dir, exist_ok=True)

    try:
        # 1. Stage core Python modules & assets
        for rel in CORE_FILES:
            src = os.path.join(ROOT, rel)
            if not os.path.isfile(src):
                raise FileNotFoundError(f"Шаардлагатай файл олдсонгүй: {src}")
            shutil.copy2(src, os.path.join(stage_dir, rel))

        ext_src = os.path.join(ROOT, "chrome_extension")
        if os.path.isdir(ext_src):
            shutil.copytree(ext_src, os.path.join(stage_dir, "chrome_extension"))

        with open(os.path.join(stage_dir, "requirements_core.txt"), "w", encoding="utf-8") as f:
            f.write(REQUIREMENTS_CORE)
        with open(os.path.join(stage_dir, "requirements_ai.txt"), "w", encoding="utf-8") as f:
            f.write(REQUIREMENTS_AI)

        # 1b. Compile native MYTOON-Studio.exe launcher stub (with crisp multi-size logo.ico embedded!)
        icon_path = os.path.join(ROOT, "logo.ico")
        if os.path.isfile(LAUNCHER_CS_SRC):
            launcher_out = os.path.join(stage_dir, "MYTOON-Studio.exe")
            l_args = [
                csc_exe,
                "/nologo",
                "/target:winexe",
                "/platform:x64",
                "/optimize+",
                "/utf8output",
                f"/out:{launcher_out}",
                "/r:System.Windows.Forms.dll",
            ]
            if os.path.isfile(icon_path):
                l_args.append(f"/win32icon:{icon_path}")
            l_args.append(LAUNCHER_CS_SRC)
            print("[web-setup] Compiling native MYTOON-Studio.exe launcher stub...")
            l_res = subprocess.run(l_args, cwd=ROOT)
            if l_res.returncode != 0:
                raise SystemExit(f"Launcher csc.exe failed with exit code {l_res.returncode}")

        # 2. Pack app-payload.zip
        payload_zip = os.path.join(work_dir, "app-payload.zip")
        zip_directory(stage_dir, payload_zip)
        payload_kb = os.path.getsize(payload_zip) / 1024.0
        print(f"[web-setup] Packed app-payload.zip ({payload_kb:.1f} KB)")

        # 3. Stamp version into C# source & compile native WinForms .exe
        with open(CS_SRC, "r", encoding="utf-8") as f:
            cs_text = f.read().replace("__APP_VERSION__", APP_VERSION)
        stamped_cs = os.path.join(work_dir, "MytoonWebInstaller.cs")
        with open(stamped_cs, "w", encoding="utf-8") as f:
            f.write(cs_text)

        out_exe = os.path.join(DIST_DIR, "MYTOON-Studio-WebSetup.exe")
        csc_args = [
            csc_exe,
            "/nologo",
            "/target:winexe",
            "/platform:x64",
            "/optimize+",
            "/utf8output",
            f"/out:{out_exe}",
            f"/resource:{payload_zip},app-payload.zip",
            "/r:System.Windows.Forms.dll",
            "/r:System.Drawing.dll",
            "/r:System.IO.Compression.dll",
            "/r:System.IO.Compression.FileSystem.dll",
            "/r:System.Core.dll",
            "/r:Microsoft.CSharp.dll",
        ]
        if os.path.isfile(icon_path):
            csc_args.append(f"/win32icon:{icon_path}")
        if os.path.isfile(MANIFEST_SRC):
            csc_args.append(f"/win32manifest:{MANIFEST_SRC}")
        csc_args.append(stamped_cs)

        print("[web-setup] Compiling MYTOON-Studio-WebSetup.exe...")
        res = subprocess.run(csc_args, cwd=ROOT)
        if res.returncode != 0:
            raise SystemExit(f"csc.exe failed with exit code {res.returncode}")

        # 4. Create shareable ZIP with Mongolian instructions
        share_dir = os.path.join(work_dir, "share")
        os.makedirs(share_dir, exist_ok=True)
        shutil.copy2(out_exe, os.path.join(share_dir, "MYTOON-Studio-WebSetup.exe"))
        guide_dst = os.path.join(DIST_DIR, "СУУЛГАХ_ЗААВАР.txt")
        with open(guide_dst, "w", encoding="utf-8-sig") as f:
            f.write(GUIDE_TEXT.strip() + "\n")
        shutil.copy2(guide_dst, os.path.join(share_dir, "СУУЛГАХ_ЗААВАР.txt"))

        out_zip = os.path.join(DIST_DIR, "MYTOON-Studio-WebSetup.zip")
        zip_directory(share_dir, out_zip)

        exe_kb = os.path.getsize(out_exe) / 1024.0
        zip_kb = os.path.getsize(out_zip) / 1024.0
        print("")
        print("[web-setup] DONE!")
        print(f"  EXE: {out_exe} ({exe_kb:.1f} KB / {exe_kb/1024.0:.2f} MB)")
        print(f"  ZIP: {out_zip} ({zip_kb:.1f} KB / {zip_kb/1024.0:.2f} MB)")
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
