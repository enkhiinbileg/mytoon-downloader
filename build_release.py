"""
Build a ready-to-share standalone Windows portable package:
  dist/MYTOON-Studio/          (extracted folder, double-click MYTOON-Studio.exe)
  dist/MYTOON-Studio-Windows.zip  (single zip file ready to send to anyone)
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import zipfile


ROOT = os.path.dirname(os.path.abspath(__file__))
DIST_DIR = os.path.join(ROOT, "dist")
BUILD_DIR = os.path.join(ROOT, "build")
APP_DIR = os.path.join(DIST_DIR, "MYTOON-Studio")
ZIP_PATH = os.path.join(DIST_DIR, "MYTOON-Studio-Windows.zip")
SETUP_EXE_PATH = os.path.join(DIST_DIR, "MYTOON-Studio-Setup.exe")
SPEC_PATH = os.path.join(ROOT, "MYTOON-Studio.spec")
SETUP_SPEC_PATH = os.path.join(ROOT, "MYTOON-Studio-Setup.spec")


README_TEXT = """============================================================
  MYTOON STUDIO — Webtoon & Video/SRT Downloader (Windows)
============================================================

ЯАЖ АШИГЛАХ ВЭ? (Суулгалт шаардахгүй)
------------------------------------------------------------
1. Энэ ZIP файлыг бүтнээр нь нэг хавтас руу задлаарай (Extract All).
   (ZIP дотроос нь шууд нээх биш, эхлээд задлаад ажиллуулна!)
2. Задалсан хавтас доторх "MYTOON-Studio.exe" дээр давхар дарж нээнэ үү.
   - Windows Defender анх удаа анхааруулга гаргавал:
     "More info" -> "Run anyway" дарж нээнэ.
3. Програм нээгдэхэд 2 сонголт гарч ирнэ:
   [1] Webtoon татах  — Webtoon / Manhwa / Manga зураг, PDF, CBZ татах
   [2] Видео татах    — Цувралын бүх анги эсвэл ганц видео (1080p MP4 + EN/JA SRT)
4. Дотор нь орсны дараа дээд буланд байрлах "← Цэс" товчоор буцаад
   нөгөө горим руугаа шууд шилжих боломжтой.

ЧУХАЛ ТЭМДЭГЛЭЛ
------------------------------------------------------------
- Python, FFmpeg, yt-dlp тусад нь суулгах ШААРДЛАГАГҮЙ (бүгд дотор нь багтсан).
- Сайт руу нэвтрэх болон Cloudflare хамгаалалттай видео татахад
  таны компьютер дээрх Google Chrome (эсвэл Microsoft Edge) ашиглагдана.
- "chrome_extension" хавтас нь нэмэлтээр Chrome дээр суулгах туслах
  өргөтгөл (заавал биш, програм доторх "Extension" товч дээр заавар нь бий).
- "MYTOON-Studio.exe", "_internal", "tools" хавтаснуудыг хамт нэг хавтас
  дотор нь байлгаарай (зөвхөн .exe-г нь тусад нь зөөж болохгүй).
"""


def locate_portable_ffmpeg() -> str:
    try:
        import imageio_ffmpeg

        p = imageio_ffmpeg.get_ffmpeg_exe()
        if p and os.path.isfile(p):
            return p
    except Exception:
        pass
    found = shutil.which("ffmpeg")
    if found and os.path.isfile(found):
        return found
    raise FileNotFoundError("FFmpeg binary not found for bundling!")


def main():
    os.chdir(ROOT)
    print("==> 1/4: Building MYTOON-Studio.exe with PyInstaller...")
    if os.path.isdir(APP_DIR):
        shutil.rmtree(APP_DIR)

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        SPEC_PATH,
    ]
    res = subprocess.run(cmd, cwd=ROOT)
    if res.returncode != 0:
        raise SystemExit(f"PyInstaller failed with exit code {res.returncode}")

    print("==> 2/4: Bundling standalone FFmpeg, Chrome Extension & Guide...")
    tools_dir = os.path.join(APP_DIR, "tools")
    os.makedirs(tools_dir, exist_ok=True)
    ffmpeg_src = locate_portable_ffmpeg()
    ffmpeg_dst = os.path.join(tools_dir, "ffmpeg.exe")
    shutil.copy2(ffmpeg_src, ffmpeg_dst)
    print(f"    Bundled FFmpeg: {os.path.getsize(ffmpeg_dst)/1048576:.1f} MB")

    ext_src = os.path.join(ROOT, "chrome_extension")
    ext_dst = os.path.join(APP_DIR, "chrome_extension")
    if os.path.isdir(ext_src):
        if os.path.isdir(ext_dst):
            shutil.rmtree(ext_dst)
        shutil.copytree(ext_src, ext_dst)
        print("    Bundled chrome_extension/")

    readme_path = os.path.join(APP_DIR, "README_ЗААВАР.txt")
    with open(readme_path, "w", encoding="utf-8-sig") as f:
        f.write(README_TEXT.strip() + "\n")

    print("==> 3/4: Compressing portable folder into ZIP...")
    if os.path.isfile(ZIP_PATH):
        os.remove(ZIP_PATH)

    file_count = 0
    with zipfile.ZipFile(ZIP_PATH, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for dirpath, _dirnames, filenames in os.walk(APP_DIR):
            for fn in filenames:
                full = os.path.join(dirpath, fn)
                arc = os.path.relpath(full, DIST_DIR)
                zf.write(full, arc)
                file_count += 1

    folder_mb = sum(
        os.path.getsize(os.path.join(r, f))
        for r, _, fs in os.walk(APP_DIR)
        for f in fs
    ) / 1048576.0
    zip_mb = os.path.getsize(ZIP_PATH) / 1048576.0

    print("==> 4/5: Building single-file Setup Installer (MYTOON-Studio-Setup.exe)...")
    if os.path.isfile(SETUP_SPEC_PATH):
        res_setup = subprocess.run(
            [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", SETUP_SPEC_PATH],
            cwd=ROOT,
        )
        if res_setup.returncode != 0:
            raise SystemExit(f"Setup PyInstaller failed with exit code {res_setup.returncode}")

    if os.path.isdir(BUILD_DIR):
        shutil.rmtree(BUILD_DIR, ignore_errors=True)

    setup_mb = os.path.getsize(SETUP_EXE_PATH) / 1048576.0 if os.path.isfile(SETUP_EXE_PATH) else 0.0
    print("==> 5/5: DONE!")
    print(f"    Folder : {APP_DIR} ({folder_mb:.1f} MB, {file_count} files)")
    print(f"    ZIP    : {ZIP_PATH} ({zip_mb:.1f} MB)")
    if setup_mb > 0:
        print(f"    SETUP  : {SETUP_EXE_PATH} ({setup_mb:.1f} MB)")


if __name__ == "__main__":
    main()
