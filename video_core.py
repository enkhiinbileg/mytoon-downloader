"""
MYTOON Video Studio — Core Engine
Supports:
  - hanime.tv video metadata & HLS stream extraction (via Playwright + multi-threaded AES-128 HLS download + FFmpeg lossless MP4 mux)
  - Generic URL video & native soft subtitle download (via yt-dlp)
  - SRT extraction & generation:
      1. Native / embedded soft subtitles (ffprobe + ffmpeg / yt-dlp)
      2. Whisper AI speech-to-text & translation (faster-whisper, CUDA GPU or CPU int8)
      3. Burned-in / hardcoded subtitle OCR (FFmpeg cropped frame pipe + RapidOCR + temporal merging)
  - SRT auto-translation to Mongolian (or any target language) preserving exact timestamps
"""

from __future__ import annotations

import difflib
import glob
import json
import os
import re
import shutil
import site
import socket
import subprocess
import sys
import tempfile
import threading
import time
import wave
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Callable, Optional
from urllib.parse import quote, unquote, urljoin, urlparse

import httpx

os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


# ---------------------------------------------------------------------------
# Exceptions & Data Types
# ---------------------------------------------------------------------------

class TaskCancelled(Exception):
    """Raised when the user cancels a running download / SRT task."""


@dataclass
class SrtCue:
    index: int
    start: float
    end: float
    text: str


# ---------------------------------------------------------------------------
# Environment & Utility Helpers
# ---------------------------------------------------------------------------

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)

DEFAULT_VIDEO_STUDIO_DIR = os.path.join(
    os.getenv("LOCALAPPDATA") or os.path.expanduser("~"),
    "MYTOON-VideoStudio",
)
DEFAULT_CHROME_PROFILE_DIR = os.path.join(DEFAULT_VIDEO_STUDIO_DIR, "chrome_profile")
_CHROME_PROFILE_LOCK = threading.Lock()

_CUDA_DLL_DIRS_ADDED = False
_DLL_HANDLES = []


def setup_cuda_dlls() -> list[str]:
    """Register pip-installed NVIDIA cuBLAS / cuDNN DLL folders on Windows."""
    global _CUDA_DLL_DIRS_ADDED
    added: list[str] = []
    if os.name != "nt":
        return added
    if _CUDA_DLL_DIRS_ADDED:
        return added

    roots = []
    try:
        roots.extend(site.getsitepackages())
    except Exception:
        pass
    try:
        usp = site.getusersitepackages()
        if usp:
            roots.append(usp)
    except Exception:
        pass

    # Also support bundled PyInstaller directory if frozen
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        roots.append(meipass)

    seen = set()
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        for sub in (
            os.path.join(root, "nvidia", "cublas", "bin"),
            os.path.join(root, "nvidia", "cudnn", "bin"),
            os.path.join(root, "nvidia", "cuda_runtime", "bin"),
        ):
            norm = os.path.normcase(os.path.abspath(sub))
            if norm not in seen and os.path.isdir(sub):
                seen.add(norm)
                try:
                    if hasattr(os, "add_dll_directory"):
                        _DLL_HANDLES.append(os.add_dll_directory(sub))
                except Exception:
                    pass
                os.environ["PATH"] = sub + os.pathsep + os.environ.get("PATH", "")
                added.append(sub)

    _CUDA_DLL_DIRS_ADDED = True
    return added


def detect_whisper_device(device_pref: str = "auto") -> tuple[str, str, str]:
    """
    Return (device, compute_type, human_label) for faster-whisper.
    Automatically detects CUDA GPU (e.g. RTX 4060 Ti) when cuBLAS/cuDNN DLLs are present.
    """
    setup_cuda_dlls()
    pref = (device_pref or "auto").lower().strip()
    if pref == "cpu":
        return "cpu", "int8", "CPU (int8)"

    try:
        import ctranslate2

        cuda_count = ctranslate2.get_cuda_device_count()
        if cuda_count > 0:
            # Verify cublas / cudnn DLL can actually load on Windows
            if os.name == "nt":
                import ctypes

                ok_cublas = False
                for dll in ("cublas64_12.dll", "cublas64_11.dll"):
                    try:
                        ctypes.WinDLL(dll)
                        ok_cublas = True
                        break
                    except OSError:
                        continue
                if ok_cublas:
                    return "cuda", "float16", f"CUDA GPU ({cuda_count}x, float16)"
            else:
                return "cuda", "float16", f"CUDA GPU ({cuda_count}x, float16)"
    except Exception:
        pass

    return "cpu", "int8", "CPU (int8)"


USER_TOOLS_DIR = os.path.join(
    os.getenv("LOCALAPPDATA") or os.path.expanduser("~"),
    "MYTOON-VideoStudio",
    "tools",
)


def _is_dir_writable(dir_path: str) -> bool:
    try:
        os.makedirs(dir_path, exist_ok=True)
        probe = os.path.join(dir_path, f".wprobe_{os.getpid()}_{int(time.time() * 1000)}")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("1")
        os.remove(probe)
        return True
    except Exception:
        return False


def find_executable(name: str) -> Optional[str]:
    """Locate ffmpeg, ffprobe, or yt-dlp reliably on Windows (user-updated & bundled tools first)."""
    exe = name if name.lower().endswith(".exe") else f"{name}.exe"

    # 0. User-updated tools take priority for yt-dlp so 1-click updates activate immediately
    if exe.lower() == "yt-dlp.exe":
        user_yt = os.path.join(USER_TOOLS_DIR, "yt-dlp.exe")
        if os.path.isfile(user_yt):
            return user_yt

    # 1. Bundled portable tools next to the executable / script or inside _MEIPASS
    search_roots = []
    if getattr(sys, "frozen", False):
        search_roots.append(os.path.dirname(os.path.abspath(sys.executable)))
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        search_roots.append(meipass)
    search_roots.append(os.path.dirname(os.path.abspath(__file__)))

    for root in search_roots:
        for cand in (
            os.path.join(root, "tools", exe),
            os.path.join(root, exe),
        ):
            if os.path.isfile(cand):
                return cand

    # 1b. Other tools in USER_TOOLS_DIR
    user_other = os.path.join(USER_TOOLS_DIR, exe)
    if os.path.isfile(user_other):
        return user_other

    # 2. System PATH
    found = shutil.which(name)
    if found:
        return found

    # 3. Common Windows install locations
    patterns = [
        os.path.expandvars(rf"%APPDATA%\Python\Python*\Scripts\{exe}"),
        os.path.expandvars(rf"%LOCALAPPDATA%\Programs\Python\Python*\Scripts\{exe}"),
        os.path.join(os.path.dirname(sys.executable), "Scripts", exe),
        os.path.expandvars(rf"%LOCALAPPDATA%\Microsoft\WinGet\Packages\*FFmpeg*\*\bin\{exe}"),
        os.path.expandvars(rf"%LOCALAPPDATA%\Microsoft\WinGet\Links\{exe}"),
    ]
    for pattern in patterns:
        matches = sorted(glob.glob(pattern), reverse=True)
        if matches:
            return matches[0]

    # 4. Fallback to imageio-ffmpeg if available
    if name.lower() in ("ffmpeg", "ffmpeg.exe"):
        try:
            import imageio_ffmpeg

            p = imageio_ffmpeg.get_ffmpeg_exe()
            if p and os.path.isfile(p):
                return p
        except Exception:
            pass
    return None


def _ytdlp_cmd_prefix() -> Optional[list[str]]:
    """Return command prefix to invoke yt-dlp (user-updated binary > bundled binary > module)."""
    user_yt = os.path.join(USER_TOOLS_DIR, "yt-dlp.exe")
    if os.path.isfile(user_yt):
        return [user_yt]
    if getattr(sys, "frozen", False):
        app_dir = os.path.dirname(os.path.abspath(sys.executable))
        for cand in (os.path.join(app_dir, "tools", "yt-dlp.exe"), os.path.join(app_dir, "yt-dlp.exe")):
            if os.path.isfile(cand):
                return [cand]
        try:
            import yt_dlp  # noqa: F401
            return [sys.executable, "--ytdlp"]
        except Exception:
            pass
    ytdlp = find_executable("yt-dlp")
    if ytdlp:
        return [ytdlp]
    try:
        import yt_dlp  # noqa: F401
        if not getattr(sys, "frozen", False):
            return [sys.executable, "-m", "yt_dlp"]
    except Exception:
        pass
    return None


def get_ytdlp_version() -> tuple[str, str]:
    """Return (version_string, binary_or_module_label) for the active yt-dlp."""
    prefix = _ytdlp_cmd_prefix()
    if not prefix:
        return "", ""
    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        res = subprocess.run(
            prefix + ["--version"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=creationflags,
        )
        ver = (res.stdout or "").strip().splitlines()
        ver_str = ver[0].strip() if ver else ""
        return ver_str, " ".join(prefix)
    except Exception:
        return "", " ".join(prefix)


def check_ytdlp_latest_version(timeout: float = 8.0) -> Optional[str]:
    """Resolve the latest official yt-dlp release tag via GitHub redirect (zero API rate-limit)."""
    try:
        with httpx.Client(follow_redirects=False, timeout=timeout, headers={"User-Agent": "MYTOON-Studio/2.0"}) as cli:
            r = cli.get("https://github.com/yt-dlp/yt-dlp/releases/latest")
            loc = r.headers.get("location") or ""
            m = re.search(r"/tag/([^/?#]+)", loc)
            if m:
                return m.group(1).strip()
        with httpx.Client(follow_redirects=True, timeout=timeout, headers={"User-Agent": "MYTOON-Studio/2.0"}) as cli:
            r = cli.head("https://github.com/yt-dlp/yt-dlp/releases/latest")
            m = re.search(r"/tag/([^/?#]+)", str(r.url))
            if m:
                return m.group(1).strip()
    except Exception:
        pass
    return None


def update_ytdlp_binary(
    progress_cb: Optional[Callable[[float, str], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    """Download & SHA-256 verify the latest official yt-dlp.exe into user tools dir."""
    import hashlib

    log = log_cb or (lambda _m: None)
    prog = progress_cb or (lambda _p, _m: None)

    old_ver, _ = get_ytdlp_version()
    prog(5.0, "yt-dlp сүүлийн хувилбарыг шалгаж байна...")
    latest_ver = check_ytdlp_latest_version(timeout=10.0)
    if latest_ver and old_ver and old_ver.strip() == latest_ver.strip():
        user_yt = os.path.join(USER_TOOLS_DIR, "yt-dlp.exe")
        if os.path.isfile(user_yt) or find_executable("yt-dlp"):
            prog(100.0, f"yt-dlp аль хэдийн сүүлийн хувилбар байна ({old_ver})")
            log(f"✅ yt-dlp аль хэдийн сүүлийн хувилбар байна ({old_ver}).")
            return {
                "ok": True,
                "updated": False,
                "old_version": old_ver,
                "new_version": old_ver,
                "path": user_yt if os.path.isfile(user_yt) else (find_executable("yt-dlp") or ""),
            }

    # Prefer writable app tools dir if already used, otherwise USER_TOOLS_DIR (always user-writable)
    target_dir = USER_TOOLS_DIR
    os.makedirs(target_dir, exist_ok=True)
    dest_exe = os.path.join(target_dir, "yt-dlp.exe")
    part_exe = dest_exe + ".part"

    base_url = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/"
    log(f"⬇️ yt-dlp шинэ хувилбар ({latest_ver or 'latest'}) татаж байна...")
    prog(12.0, f"yt-dlp ({latest_ver or 'latest'}) татаж байна...")

    timeout = httpx.Timeout(connect=15.0, read=45.0, write=15.0, pool=15.0)
    with httpx.Client(follow_redirects=True, timeout=timeout, headers={"User-Agent": "MYTOON-Studio/2.0"}) as cli:
        sums_resp = cli.get(base_url + "SHA2-256SUMS")
        expected_sha = ""
        if sums_resp.status_code == 200:
            for line in sums_resp.text.splitlines():
                parts = line.strip().split()
                if len(parts) >= 2 and parts[-1].lstrip("*").lower() == "yt-dlp.exe":
                    expected_sha = parts[0].lower()
                    break

        hasher = hashlib.sha256()
        downloaded = 0
        try:
            with cli.stream("GET", base_url + "yt-dlp.exe") as resp:
                resp.raise_for_status()
                total = int(resp.headers.get("content-length") or 0)
                with open(part_exe, "wb") as f:
                    for chunk in resp.iter_bytes(chunk_size=65536):
                        if not chunk:
                            continue
                        f.write(chunk)
                        hasher.update(chunk)
                        downloaded += len(chunk)
                        if total > 0:
                            pct = 15.0 + (downloaded / total) * 75.0
                            prog(pct, f"yt-dlp татаж байна: {downloaded / 1048576:.1f} / {total / 1048576:.1f} MB")
        except Exception:
            try:
                if os.path.exists(part_exe):
                    os.remove(part_exe)
            except Exception:
                pass
            raise

    if downloaded < 5 * 1024 * 1024:
        try:
            os.remove(part_exe)
        except Exception:
            pass
        raise RuntimeError(f"Татсан yt-dlp.exe хэт жижиг байна ({downloaded} байт).")

    actual_sha = hasher.hexdigest().lower()
    if expected_sha and actual_sha != expected_sha:
        try:
            os.remove(part_exe)
        except Exception:
            pass
        raise RuntimeError("yt-dlp.exe SHA-256 баталгаажуулалт таарсангүй.")

    os.replace(part_exe, dest_exe)
    prog(95.0, "Шинэ yt-dlp хувилбарыг шалгаж байна...")
    new_ver, _ = get_ytdlp_version()
    new_ver = new_ver or latest_ver or "latest"
    prog(100.0, f"yt-dlp шинэчлэгдлээ: {new_ver}")
    log(f"✅ yt-dlp амжилттай шинэчлэгдлээ: {old_ver or 'хуучин'} → {new_ver}")
    return {
        "ok": True,
        "updated": True,
        "old_version": old_ver,
        "new_version": new_ver,
        "path": dest_exe,
    }


def send_windows_notification(title: str, message: str, icon_path: Optional[str] = None) -> None:
    """Display a native Windows 10/11 toast notification asynchronously (zero extra deps)."""
    if sys.platform != "win32":
        return

    def _fire():
        try:
            import winreg
            from xml.sax.saxutils import escape as xml_escape

            aumid = "MYTOON.VideoStudio"
            try:
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"Software\Classes\AppUserModelId\{aumid}") as k:
                    winreg.SetValueEx(k, "DisplayName", 0, winreg.REG_SZ, "MYTOON Video Studio")
                    if icon_path and os.path.isfile(icon_path):
                        winreg.SetValueEx(k, "IconUri", 0, winreg.REG_SZ, os.path.abspath(icon_path))
            except Exception:
                aumid = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"

            t_xml = xml_escape(str(title or "MYTOON Studio")[:120])
            m_xml = xml_escape(str(message or "")[:240])
            ps = (
                "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null; "
                "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null; "
                f"$xmlStr = '<toast><visual><binding template=\"ToastText02\"><text id=\"1\">{t_xml}</text><text id=\"2\">{m_xml}</text></binding></visual></toast>'; "
                "$doc = New-Object Windows.Data.Xml.Dom.XmlDocument; "
                "$doc.LoadXml($xmlStr); "
                "$toast = New-Object Windows.UI.Notifications.ToastNotification $doc; "
                f"$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{aumid}'); "
                "$notifier.Show($toast)"
            )
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8,
                creationflags=creationflags,
            )
        except Exception:
            pass

    threading.Thread(target=_fire, daemon=True).start()


def execute_power_action(action: str) -> bool:
    """Execute Windows Sleep or Shutdown safely (called only after user countdown completes)."""
    if sys.platform != "win32":
        return False
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        if action == "sleep":
            subprocess.Popen(
                ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
                creationflags=creationflags,
            )
            return True
        if action == "shutdown":
            subprocess.Popen(
                ["shutdown", "/s", "/t", "5", "/c", "MYTOON Studio: Таталт дууссан тул компьютер унтарч байна."],
                creationflags=creationflags,
            )
            return True
    except Exception:
        return False
    return False


def sanitize_filename(name: str, fallback: str = "Video") -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", str(name or "")).strip()
    name = re.sub(r"\s+", " ", name).strip(" .")
    if len(name) > 100:
        name = name[:100].rstrip(" .")
    return name or fallback


def parse_iso8601_duration(val: str) -> float:
    """Parse ISO 8601 duration like PT29M42S or PT1H02M05S to seconds."""
    if not val:
        return 0.0
    m = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?$", str(val).strip(), re.I)
    if not m:
        return 0.0
    h = float(m.group(1) or 0)
    mi = float(m.group(2) or 0)
    s = float(m.group(3) or 0)
    return h * 3600.0 + mi * 60.0 + s


def format_duration(seconds: float) -> str:
    sec = max(0, int(round(seconds or 0)))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def format_srt_timestamp(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000.0)))
    h, rem = divmod(ms_total, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def parse_srt_timestamp(ts: str) -> float:
    """Parse HH:MM:SS,mmm / HH:MM:SS.mmm / MM:SS.mmm / H:MM:SS.cc timestamps."""
    s = (ts or "").strip()
    m3 = re.match(r"(\d+):(\d{2}):(\d{2})[,.](\d{1,3})", s)
    if m3:
        h, mi, sec = int(m3.group(1)), int(m3.group(2)), int(m3.group(3))
        frac = m3.group(4)
        ms = int(frac.ljust(3, "0")[:3])
        return h * 3600.0 + mi * 60.0 + sec + ms / 1000.0
    m2 = re.match(r"(\d+):(\d{2})[,.](\d{1,3})", s)
    if m2:
        mi, sec = int(m2.group(1)), int(m2.group(2))
        frac = m2.group(3)
        ms = int(frac.ljust(3, "0")[:3])
        return mi * 60.0 + sec + ms / 1000.0
    return 0.0


def parse_srt_text(raw: str) -> list[SrtCue]:
    """Parse standard SRT or WebVTT text into a list of SrtCue items."""
    cues: list[SrtCue] = []
    text = (raw or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return cues

    # Remove all WebVTT segment headers / metadata lines (including repeated headers in joined HLS VTT segments)
    text = re.sub(r"(?im)^WEBVTT[^\n]*\n?", "", text)
    text = re.sub(r"(?im)^X-TIMESTAMP-MAP=[^\n]*\n?", "", text)
    text = re.sub(r"(?im)^(?:KIND|LANGUAGE):[^\n]*\n?", "", text)

    blocks = re.split(r"\n{2,}", text)
    idx_counter = 1
    for block in blocks:
        lines = [ln.strip() for ln in block.split("\n") if ln.strip() != ""]
        if not lines:
            continue
        first_up = lines[0].upper()
        if first_up.startswith(("NOTE", "STYLE", "REGION", "KIND:", "LANGUAGE:")):
            continue
        ts_line_idx = -1
        for i, ln in enumerate(lines):
            if "-->" in ln:
                ts_line_idx = i
                break
        if ts_line_idx == -1:
            continue
        ts_parts = lines[ts_line_idx].split("-->")
        if len(ts_parts) != 2:
            continue
        start_tok = ts_parts[0].strip().split()[-1] if ts_parts[0].strip() else ""
        end_tok = ts_parts[1].strip().split()[0] if ts_parts[1].strip() else ""
        if not re.search(r"\d:\d{2}", start_tok) or not re.search(r"\d:\d{2}", end_tok):
            continue
        start = parse_srt_timestamp(start_tok)
        end = parse_srt_timestamp(end_tok)
        body_raw = "\n".join(lines[ts_line_idx + 1 :]).strip()
        # Strip WebVTT / HTML inline formatting tags (<i>, <c.color>, <v Speaker>, <00:01.000>) without erasing plain words
        body = re.sub(
            r"</?(?:c|v|lang|i|b|u|s|em|strong|ruby|rt|rp|font|span|br|div|p|small|sub|sup|a)(?:[\s.][^>]*)?\s*/?>|<\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?\s*>",
            "",
            body_raw,
            flags=re.I,
        )
        # Decode basic HTML entities
        body = (
            body.replace("&amp;", "&")
            .replace("&lt;", "<")
            .replace("&gt;", ">")
            .replace("&quot;", '"')
            .replace("&#39;", "'")
            .replace("&nbsp;", " ")
            .strip()
        )
        if not body:
            continue
        cues.append(SrtCue(index=idx_counter, start=start, end=end, text=body))
        idx_counter += 1
    return cues


def parse_ass_text(raw: str) -> list[SrtCue]:
    """Parse SubStation Alpha (.ass / .ssa) subtitles into clean SrtCue items."""
    text = (raw or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if "Dialogue:" not in text:
        return []

    start_idx = 1
    end_idx = 2
    text_idx = 9
    in_events = False
    raw_cues: list[tuple[float, float, str]] = []

    for ln in text.split("\n"):
        s = ln.strip()
        if not s:
            continue
        if s.startswith("["):
            in_events = s.lower() == "[events]"
            continue
        if in_events and s.lower().startswith("format:"):
            cols = [c.strip().lower() for c in s.split(":", 1)[1].split(",")]
            if "start" in cols:
                start_idx = cols.index("start")
            if "end" in cols:
                end_idx = cols.index("end")
            if "text" in cols:
                text_idx = cols.index("text")
            continue
        if s.startswith("Dialogue:"):
            payload = s.split(":", 1)[1].lstrip()
            parts = payload.split(",", text_idx)
            if len(parts) <= text_idx:
                continue
            body_raw = parts[text_idx]
            # Skip vector drawing lines like {\p1}m 0 0 l 100 100
            if re.search(r"\{\\[^}]*p[1-9]", body_raw):
                continue
            body = re.sub(r"\{[^}]*\}", "", body_raw)
            body = body.replace(r"\N", "\n").replace(r"\n", "\n").replace(r"\h", " ")
            body = "\n".join(line.strip() for line in body.split("\n") if line.strip()).strip()
            if not body:
                continue
            st = parse_srt_timestamp(parts[start_idx])
            en = parse_srt_timestamp(parts[end_idx])
            if en > st:
                raw_cues.append((st, en, body))

    raw_cues.sort(key=lambda x: (x[0], x[1]))
    cues: list[SrtCue] = []
    for st, en, body in raw_cues:
        if cues and abs(cues[-1].start - st) < 0.05 and abs(cues[-1].end - en) < 0.05 and cues[-1].text == body:
            continue
        cues.append(SrtCue(index=len(cues) + 1, start=st, end=en, text=body))
    return cues


def parse_any_subtitle_text(raw: str) -> tuple[list[SrtCue], str]:
    """Detect and parse SRT, WebVTT, or ASS/SSA subtitle text. Returns (cues, format_name)."""
    head = (raw or "").lstrip("\ufeff \t\r\n")[:400]
    if not head:
        return [], ""
    if "[Script Info]" in head or "Dialogue:" in raw[:4000]:
        cues = parse_ass_text(raw)
        if cues:
            return cues, "ass"
    if head.upper().startswith("WEBVTT"):
        cues = parse_srt_text(raw)
        if cues:
            return cues, "vtt"
    if "-->" in raw[:4000]:
        cues = parse_srt_text(raw)
        if cues:
            return cues, "srt"
    return [], ""


def score_subtitle_cues(cues: list[SrtCue]) -> dict:
    """Measure subtitle completeness: meaningful cues, total cues, language-normalized char count, and end time."""
    if not cues:
        return {"meaningful_cues": 0, "cues_count": 0, "norm_chars": 0, "last_end": 0.0}
    meaningful = 0
    norm_chars = 0.0
    last_end = 0.0
    for c in cues:
        txt = (c.text or "").strip()
        if c.end > last_end:
            last_end = float(c.end)
        # Count Unicode word characters (letters/digits across all scripts)
        word_chars = re.findall(r"[^\W_]", txt)
        if word_chars:
            meaningful += 1
            cjk_count = len(re.findall(r"[\u3040-\u30FF\u3400-\u9FFF\uAC00-\uD7AF]", txt))
            thai_count = len(re.findall(r"[\u0E00-\u0EFF]", txt))
            other_count = max(0, len(word_chars) - cjk_count - thai_count)
            norm_chars += cjk_count * 2.5 + thai_count * 1.8 + other_count
    return {
        "meaningful_cues": meaningful,
        "cues_count": len(cues),
        "norm_chars": int(round(norm_chars)),
        "last_end": last_end,
    }


def score_subtitle_text(raw: str) -> dict:
    """Parse any SRT/VTT/ASS text and return its richness metrics."""
    cues, _fmt = parse_any_subtitle_text(raw)
    return score_subtitle_cues(cues)


def subtitle_richness_rank(
    score: dict,
    lang: str = "und",
    preferred_lang: Optional[str] = None,
) -> tuple[int, int, int, float, int]:
    """Sorting key (higher is better) to choose the fullest/richest subtitle track."""
    pref_bonus = 2 if (preferred_lang and lang == preferred_lang) else (1 if lang in ("en", "es", "ja") else 0)
    return (
        int(score.get("meaningful_cues", 0)),
        int(score.get("cues_count", 0)),
        int(score.get("norm_chars", 0)),
        round(float(score.get("last_end", 0.0)), 1),
        pref_bonus,
    )


def pick_best_scored_subtitle(
    entries: list[dict],
    preferred_lang: Optional[str] = None,
) -> tuple[Optional[dict], list[dict]]:
    """
    Given entries each having {'score': dict, '_lang': str, ...}, rank them by richness.
    If preferred_lang is already as complete as the #1 winner (>=98% cues and >=92% text richness),
    prefer it directly to avoid needless translation.
    """
    valid = [e for e in (entries or []) if int((e.get("score") or {}).get("cues_count", 0)) > 0]
    if not valid:
        return None, []
    ranked = sorted(
        valid,
        key=lambda e: subtitle_richness_rank(e["score"], e.get("_lang") or "und", preferred_lang),
        reverse=True,
    )
    winner = ranked[0]
    if preferred_lang and (winner.get("_lang") or "und") != preferred_lang:
        top_sc = winner["score"]
        top_m = max(1, int(top_sc.get("meaningful_cues", 0) or top_sc.get("cues_count", 1)))
        top_nc = max(1, int(top_sc.get("norm_chars", 0)))
        for cand in ranked[1:]:
            if (cand.get("_lang") or "und") == preferred_lang:
                c_sc = cand["score"]
                c_m = int(c_sc.get("meaningful_cues", 0) or c_sc.get("cues_count", 0))
                c_nc = int(c_sc.get("norm_chars", 0))
                if c_m >= top_m * 0.98 and c_nc >= top_nc * 0.80:
                    winner = cand
                break
    return winner, ranked


def convert_subtitle_file_to_srt(input_path: str, output_srt: str) -> str:
    """Convert any local .vtt / .ass / .ssa / .srt file to standard UTF-8 .srt."""
    with open(input_path, "r", encoding="utf-8", errors="replace") as f:
        raw = f.read()
    cues, _fmt = parse_any_subtitle_text(raw)
    if not cues:
        raise RuntimeError(f"Хадмалын файлыг уншиж чадсангүй: {os.path.basename(input_path)}")
    return write_srt_file(cues, output_srt)


def format_cues_to_srt(cues: list[SrtCue]) -> str:
    out_blocks = []
    for idx, cue in enumerate(cues, start=1):
        start_str = format_srt_timestamp(cue.start)
        end_str = format_srt_timestamp(max(cue.end, cue.start + 0.2))
        out_blocks.append(f"{idx}\n{start_str} --> {end_str}\n{cue.text.strip()}")
    return "\n\n".join(out_blocks) + ("\n" if out_blocks else "")


def write_srt_file(cues: list[SrtCue], path: str) -> str:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(format_cues_to_srt(cues))
    return path


def check_cancel(cancel_event: Optional[threading.Event]) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise TaskCancelled("Хэрэглэгч үйлдлийг зогсоолоо.")


def _subprocess_kwargs() -> dict:
    kw: dict = {}
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        kw["startupinfo"] = si
        kw["creationflags"] = subprocess.CREATE_NO_WINDOW
    return kw


def probe_video_metadata(video_path: str) -> dict:
    """Use ffprobe (or ffmpeg -i fallback) to get duration, width, height, and subtitle streams."""
    if not video_path or not os.path.exists(video_path):
        return {"duration": 0.0, "width": 0, "height": 0, "subtitle_streams": []}

    ffprobe = find_executable("ffprobe")
    if ffprobe:
        cmd = [
            ffprobe,
            "-v", "error",
            "-show_streams",
            "-show_format",
            "-of", "json",
            video_path,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, **_subprocess_kwargs())
        if res.returncode == 0:
            data = json.loads(res.stdout or "{}")
            duration = float(data.get("format", {}).get("duration") or 0.0)
            width = 0
            height = 0
            sub_streams = []
            for st in data.get("streams", []):
                ctype = st.get("codec_type")
                if ctype == "video" and not width:
                    width = int(st.get("width") or 0)
                    height = int(st.get("height") or 0)
                    if not duration and st.get("duration"):
                        duration = float(st["duration"])
                elif ctype == "subtitle":
                    sub_streams.append({
                        "index": st.get("index"),
                        "codec": st.get("codec_name", ""),
                        "language": (st.get("tags") or {}).get("language", "und"),
                        "title": (st.get("tags") or {}).get("title", ""),
                    })
            return {
                "duration": duration,
                "width": width,
                "height": height,
                "subtitle_streams": sub_streams,
            }

    # Fallback: parse `ffmpeg -hide_banner -i <video_path>` stderr when ffprobe is not bundled
    ffmpeg = find_executable("ffmpeg")
    if not ffmpeg:
        return {"duration": 0.0, "width": 0, "height": 0, "subtitle_streams": []}
    res = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", video_path],
        capture_output=True, text=True, encoding="utf-8", errors="ignore",
        **_subprocess_kwargs(),
    )
    out = res.stderr or ""
    duration = 0.0
    m_dur = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", out)
    if m_dur:
        duration = int(m_dur.group(1)) * 3600 + int(m_dur.group(2)) * 60 + float(m_dur.group(3))
    width, height = 0, 0
    m_vid = re.search(r"Stream\s+#\d+:\d+.*?Video:.*?,\s*(\d{2,5})x(\d{2,5})\b", out)
    if m_vid:
        width, height = int(m_vid.group(1)), int(m_vid.group(2))
    sub_streams = []
    for m_sub in re.finditer(
        r"Stream\s+#\d+:(\d+)(?:\(([^)]+)\))?.*?Subtitle:\s*([A-Za-z0-9_]+)", out
    ):
        sub_streams.append({
            "index": int(m_sub.group(1)),
            "codec": m_sub.group(3) or "",
            "language": (m_sub.group(2) or "und").strip(),
            "title": "",
        })
    return {
        "duration": duration,
        "width": width,
        "height": height,
        "subtitle_streams": sub_streams,
    }


# ---------------------------------------------------------------------------
# URL Classification, cURL Parser & Browser Helper
# ---------------------------------------------------------------------------

def parse_curl_or_url(raw_text: str) -> dict:
    """
    Parse either a plain URL or a browser DevTools 'Copy as cURL (bash/cmd)' / 'Copy as fetch' snippet.
    Returns {'url': str, 'headers': dict[str, str], 'referer': str}.
    """
    txt = (raw_text or "").strip()
    if not txt:
        return {"url": "", "headers": {}, "referer": ""}

    headers: dict[str, str] = {}
    url = ""

    # 1. Detect Copy as cURL (bash or Windows cmd)
    if re.match(r"^curl(?:\.exe)?\s+", txt, re.I):
        # Join Windows cmd '^' or bash '\' line continuations
        cleaned = re.sub(r"[\^\\]\r?\n", " ", txt)
        # Unescape Windows cmd caret escapes like ^" or ^& or ^^
        cleaned = re.sub(r"\^([\"&|<>^%])", r"\1", cleaned)

        # Extract URL (first http(s):// token, quoted or bare)
        m_url = re.search(r"""['"]?(https?://[^\s'"]+)['"]?""", cleaned)
        if m_url:
            url = m_url.group(1).strip()

        # Extract -H / --header pairs
        for hm in re.finditer(r"""(?:-H|--header)\s+(?:'([^']+)'|"([^"]+)")""", cleaned):
            h_line = hm.group(1) or hm.group(2) or ""
            if ":" in h_line:
                k, v = h_line.split(":", 1)
                k, v = k.strip(), v.strip()
                if k and not k.startswith(":"):
                    headers[k] = v

        # Extract -b / --cookie
        bm = re.search(r"""(?:-b|--cookie)\s+(?:'([^']+)'|"([^"]+)")""", cleaned)
        if bm:
            headers["Cookie"] = (bm.group(1) or bm.group(2) or "").strip()

        # Extract -e / --referer
        em = re.search(r"""(?:-e|--referer)\s+(?:'([^']+)'|"([^"]+)")""", cleaned)
        if em:
            headers["Referer"] = (em.group(1) or em.group(2) or "").strip()

        # Extract -A / --user-agent
        am = re.search(r"""(?:-A|--user-agent)\s+(?:'([^']+)'|"([^"]+)")""", cleaned)
        if am:
            headers["User-Agent"] = (am.group(1) or am.group(2) or "").strip()

    # 2. Detect Copy as fetch("url", { headers: { ... } })
    elif re.match(r"^fetch\s*\(", txt, re.I):
        m_url = re.search(r"""fetch\s*\(\s*['"](https?://[^'"]+)['"]""", txt)
        if m_url:
            url = m_url.group(1).strip()
        m_hdr = re.search(r"""["']?headers["']?\s*:\s*(\{[^}]+\})""", txt, re.S)
        if m_hdr:
            try:
                parsed_h = json.loads(m_hdr.group(1))
                if isinstance(parsed_h, dict):
                    headers.update({str(k): str(v) for k, v in parsed_h.items()})
            except Exception:
                pass
        m_ref = re.search(r"""["']?referrer["']?\s*:\s*['"](https?://[^'"]+)['"]""", txt)
        if m_ref:
            headers.setdefault("Referer", m_ref.group(1).strip())
    else:
        url = normalize_video_url(txt)

    # Filter out hop-by-hop / problematic headers that httpx manages automatically
    drop_keys = {"accept-encoding", "content-length", "host", "connection", "sec-fetch-mode", "sec-fetch-site", "sec-fetch-dest"}
    clean_headers = {k: v for k, v in headers.items() if k.lower() not in drop_keys}

    referer = ""
    for k, v in clean_headers.items():
        if k.lower() == "referer":
            referer = v
            break

    return {"url": url, "headers": clean_headers, "referer": referer}


def normalize_video_url(raw_url: str) -> str:
    url = (raw_url or "").strip()
    if not url:
        return ""
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    return url


def is_hanime_url(url: str) -> bool:
    try:
        host = (urlparse(url).netloc or "").lower()
        return host == "hanime.tv" or host.endswith(".hanime.tv")
    except Exception:
        return False


def is_direct_hls_url(url: str) -> bool:
    try:
        p = urlparse(url)
        path_low = (p.path or "").lower()
        query_low = (p.query or "").lower()
        return path_low.endswith(".m3u8") or ".m3u8" in path_low or "m3u8" in query_low
    except Exception:
        return False


def is_direct_media_url(url: str) -> bool:
    try:
        path_low = (urlparse(url).path or "").lower()
        return any(path_low.endswith(ext) for ext in (".mp4", ".mkv", ".webm", ".mov", ".m4v", ".ts"))
    except Exception:
        return False


def is_direct_subtitle_url(url: str) -> bool:
    try:
        path_low = (urlparse(url).path or "").lower()
        return any(path_low.endswith(ext) for ext in (".srt", ".vtt", ".ass", ".ssa"))
    except Exception:
        return False


def launch_persistent_browser(playwright, profile_dir: str, headless: bool = False):
    """Launch a normal Google Chrome window (fallback Edge/Chromium) with a persistent profile."""
    os.makedirs(profile_dir, exist_ok=True)
    args = [
        "--disable-blink-features=AutomationControlled",
        "--autoplay-policy=no-user-gesture-required",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if headless:
        args.append("--mute-audio")

    for ch in ("chrome", "msedge"):
        try:
            return playwright.chromium.launch_persistent_context(
                profile_dir,
                channel=ch,
                headless=headless,
                viewport={"width": 1280, "height": 720} if headless else None,
                ignore_https_errors=True,
                args=args,
            )
        except Exception:
            pass

    for path in (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe"),
    ):
        if os.path.exists(path):
            try:
                return playwright.chromium.launch_persistent_context(
                    profile_dir,
                    executable_path=path,
                    headless=headless,
                    viewport={"width": 1280, "height": 720} if headless else None,
                    ignore_https_errors=True,
                    args=args,
                )
            except Exception:
                pass

    return playwright.chromium.launch_persistent_context(
        profile_dir,
        headless=headless,
        viewport={"width": 1280, "height": 720} if headless else None,
        ignore_https_errors=True,
        args=args,
    )


def launch_browser(playwright, headless: bool = True):
    """Launch Google Chrome first, falling back to Edge or Playwright Chromium."""
    for ch in ("chrome", "msedge"):
        try:
            return playwright.chromium.launch(channel=ch, headless=headless)
        except Exception:
            pass

    for path in (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe"),
    ):
        if os.path.exists(path):
            try:
                return playwright.chromium.launch(executable_path=path, headless=headless)
            except Exception:
                pass

    return playwright.chromium.launch(headless=headless)


def load_saved_cookies(session_path: Optional[str]) -> list[dict]:
    if not session_path or not os.path.exists(session_path):
        return []
    try:
        with open(session_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return data
        if isinstance(data, dict) and isinstance(data.get("cookies"), list):
            return data["cookies"]
    except Exception:
        pass
    return []


def login_hanime_account(session_path: str, log_cb: Optional[Callable[[str], None]] = None) -> bool:
    """Open a real browser window so the user can sign in to their own hanime.tv account."""
    if sync_playwright is None:
        raise RuntimeError("Playwright суугаагүй байна (pip install playwright).")

    log = log_cb or (lambda _m: None)
    log("🌐 hanime.tv нэвтрэх цонх нээж байна... Нэвтэрч орсны дараа цонхыг хаана уу.")

    os.makedirs(os.path.dirname(os.path.abspath(session_path)), exist_ok=True)
    saved = False
    with sync_playwright() as p:
        browser = launch_browser(p, headless=False)
        ctx = browser.new_context(user_agent=USER_AGENT, viewport={"width": 1180, "height": 820})
        existing = load_saved_cookies(session_path)
        if existing:
            try:
                ctx.add_cookies(existing)
            except Exception:
                pass
        page = ctx.new_page()
        page.goto("https://hanime.tv/login", wait_until="domcontentloaded", timeout=30000)

        # Wait until user logs in (storeS gets user) or closes browser
        start = time.time()
        while time.time() - start < 300:
            try:
                if page.is_closed():
                    break
                logged_in = page.evaluate(
                    "() => document.documentElement.getAttribute('data-logged-in') === 'true'"
                )
                if logged_in:
                    cookies = ctx.cookies()
                    storage = page.evaluate("() => localStorage.getItem('storeS')")
                    with open(session_path, "w", encoding="utf-8") as f:
                        json.dump({"cookies": cookies, "storeS": storage}, f, indent=2)
                    saved = True
                    log("✅ hanime.tv аккаунт амжилттай холбогдлоо!")
                    page.wait_for_timeout(1200)
                    break
            except Exception:
                break
            time.sleep(0.8)

        try:
            browser.close()
        except Exception:
            pass
    return saved


# ---------------------------------------------------------------------------
# Hanime.tv Extractor
# ---------------------------------------------------------------------------

_DECRYPT_HANDSHAKE_JS = """
async (tok) => {
    function b64uToBytes(e) {
        let t = String(e || '').replace(/-/g, '+').replace(/_/g, '/');
        t = t.padEnd(Math.ceil(t.length / 4) * 4, '=');
        const r = atob(t);
        const u = new Uint8Array(r.length);
        for (let i = 0; i < r.length; i++) u[i] = r.charCodeAt(i);
        return u;
    }
    const enc = new TextEncoder();
    const keyHash = await crypto.subtle.digest('SHA-256', enc.encode('htv-insecure-handshake-v1'));
    const key = await crypto.subtle.importKey('raw', keyHash, {name: 'AES-GCM'}, false, ['decrypt']);
    const obj = JSON.parse(new TextDecoder().decode(b64uToBytes(tok)));
    const data = b64uToBytes(obj.data);
    const tag = b64uToBytes(obj.tag);
    const combined = new Uint8Array(data.length + tag.length);
    combined.set(data, 0);
    combined.set(tag, data.length);
    const plain = await crypto.subtle.decrypt(
        {name: 'AES-GCM', iv: b64uToBytes(obj.iv), additionalData: enc.encode('htv-insecure-v1'), tagLength: 128},
        key,
        combined
    );
    return JSON.parse(new TextDecoder().decode(plain));
}
"""


def extract_hanime_info(
    url: str,
    session_path: Optional[str] = None,
    cancel_event: Optional[threading.Event] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    """
    Extract metadata and playable HLS stream URLs from a hanime.tv video page.
    Only accesses streams legitimately available to the current session (free 720p/480p/360p,
    or 1080p if the user signed into their own premium account).
    """
    if sync_playwright is None:
        raise RuntimeError("Playwright суугаагүй байна. `pip install playwright` ажиллуулна уу.")

    log = log_cb or (lambda _m: None)
    check_cancel(cancel_event)

    parsed = urlparse(url)
    slug = parsed.path.rstrip("/").split("/")[-1] or "hanime-video"
    log(f"🔎 hanime.tv хуудсыг шалгаж байна: {slug}")

    session_data = {}
    if session_path and os.path.exists(session_path):
        try:
            with open(session_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                session_data = raw
        except Exception:
            pass

    x_tokens: list[str] = []
    captured_m3u8: dict[str, str] = {}

    with sync_playwright() as p:
        browser = launch_browser(p, headless=True)
        try:
            ctx = browser.new_context(user_agent=USER_AGENT)
            cookies = session_data.get("cookies") if isinstance(session_data, dict) else None
            if cookies:
                try:
                    ctx.add_cookies(cookies)
                except Exception:
                    pass

            page = ctx.new_page()

            if session_data.get("storeS"):
                store_val = session_data["storeS"]
                page.add_init_script(
                    f"try {{ localStorage.setItem('storeS', {json.dumps(store_val)}); }} catch (e) {{}}"
                )

            def on_response(resp):
                try:
                    u = resp.url
                    if "/api/v11/handshake" in u:
                        xt = resp.headers.get("x-token")
                        if xt:
                            x_tokens.append(xt)
                    ct = (resp.headers.get("content-type") or "").lower()
                    if ("mpegurl" in ct or "/hls/" in u) and resp.status == 200:
                        txt = resp.text()
                        if "#EXTM3U" in txt:
                            captured_m3u8[u] = txt
                except Exception:
                    pass

            page.on("response", on_response)
            page.goto(url, wait_until="domcontentloaded", timeout=35000)

            # Wait up to 15s for handshake token or HLS manifest
            for _ in range(60):
                check_cancel(cancel_event)
                if x_tokens and captured_m3u8:
                    break
                if x_tokens and _ >= 12:
                    break
                page.wait_for_timeout(250)

            # Extract metadata from JSON-LD + DOM
            meta = page.evaluate("""() => {
                let ld = null;
                for (const s of document.querySelectorAll('script[type="application/ld+json"]')) {
                    try {
                        const j = JSON.parse(s.textContent || '');
                        if (j && (j['@type'] === 'VideoObject' || j.name)) { ld = j; break; }
                    } catch (e) {}
                }
                const h1 = document.querySelector('h1');
                const ogImg = document.querySelector('meta[property="og:image"]');
                return {
                    title: (ld && ld.name) || (h1 && h1.textContent.trim()) || document.title,
                    poster_url: (ld && ld.thumbnailUrl) || (ogImg && ogImg.content) || '',
                    duration_iso: (ld && ld.duration) || '',
                    description: (ld && ld.description) || '',
                    page_title: document.title || '',
                };
            }""")

            # Check for Cloudflare / challenge page
            if "just a moment" in (meta.get("page_title") or "").lower():
                raise RuntimeError("Cloudflare шалгалт гарсан тул автоматаар алгасах боломжгүй.")

            sources = []
            if x_tokens:
                try:
                    decoded = page.evaluate(_DECRYPT_HANDSHAKE_JS, x_tokens[0])
                    sources = decoded.get("sources") or []
                except Exception as e:
                    log(f"⚠️ Handshake тайлахад анхааруулга: {e}")

            qualities = []
            m3u8_cache: dict[str, str] = {}

            for src_item in sources:
                raw_src = (src_item.get("src") or "").strip()
                height = int(src_item.get("height") or 0)
                width = int(src_item.get("width") or 0)
                label = src_item.get("label") or (f"{height}p" if height else "HLS")
                kind = (src_item.get("kind") or "").lower()
                locked = (not raw_src) or (kind == "promotion")
                full_url = urljoin("https://hanime.tv", raw_src) if raw_src else ""
                qualities.append({
                    "label": label,
                    "height": height,
                    "width": width,
                    "url": full_url,
                    "locked": locked,
                })
                if full_url and full_url in captured_m3u8:
                    m3u8_cache[label] = captured_m3u8[full_url]

            # Fallback if only captured_m3u8 was observed
            if not any(not q["locked"] for q in qualities) and captured_m3u8:
                first_url, first_txt = next(iter(captured_m3u8.items()))
                qualities.append({
                    "label": "720p",
                    "height": 720,
                    "width": 1280,
                    "url": first_url,
                    "locked": False,
                })
                m3u8_cache["720p"] = first_txt

            if not any(not q["locked"] for q in qualities):
                raise RuntimeError(
                    "Видео урсгал (HLS manifest) олдсонгүй. Линкээ шалгаад дахин оролдоно уу."
                )

            # Clean title
            title = (meta.get("title") or slug).strip()
            title = re.sub(r"^Watch\s+", "", title, flags=re.I)
            title = re.sub(r"\s+Hentai Video.*$", "", title, flags=re.I)
            title = re.sub(r"\s*-\s*hanime\.tv$", "", title, flags=re.I).strip() or slug

            duration = parse_iso8601_duration(meta.get("duration_iso", ""))
            # Estimate duration from captured m3u8 EXTINF if ISO duration missing
            if duration <= 0 and m3u8_cache:
                sample_txt = next(iter(m3u8_cache.values()))
                duration = sum(
                    float(m) for m in re.findall(r"#EXTINF:([0-9.]+)", sample_txt)
                )

            # Sort playable qualities descending by height, keep locked info at end/top clearly
            qualities.sort(key=lambda q: (q["locked"], -q["height"]))

            return {
                "site": "hanime.tv",
                "url": url,
                "slug": slug,
                "title": title,
                "poster_url": meta.get("poster_url") or "",
                "duration": duration,
                "qualities": qualities,
                "native_subtitles": [],  # hanime.tv embeds hardcoded subtitles only
                "m3u8_cache": m3u8_cache,
                "has_hardcoded_subs_likely": True,
            }
        finally:
            try:
                browser.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Persistent Google Chrome Session & Cookie Sync (CDP + Profile)
# ---------------------------------------------------------------------------

def _profile_paths(profile_dir: Optional[str] = None) -> tuple[str, str, str, str]:
    prof = os.path.abspath(profile_dir or DEFAULT_CHROME_PROFILE_DIR)
    base = os.path.dirname(prof)
    return (
        prof,
        os.path.join(base, "cookies.json"),
        os.path.join(base, "cookies.txt"),
        os.path.join(base, "chrome_meta.json"),
    )


def _pick_free_port(preferred: int = 9231) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", preferred))
            return preferred
        except OSError:
            pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def get_active_chrome_cdp_url(profile_dir: Optional[str] = None) -> Optional[str]:
    """Return active CDP endpoint if the app's persistent Chrome window is open."""
    _, _, _, meta_path = _profile_paths(profile_dir)
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            port = json.load(f).get("cdp_port")
    except Exception:
        return None
    if not isinstance(port, int) or port <= 0:
        return None
    cdp_url = f"http://127.0.0.1:{port}"
    try:
        r = httpx.get(f"{cdp_url}/json/version", timeout=0.4)
        if r.status_code == 200 and r.json().get("Browser"):
            return cdp_url
    except Exception:
        pass
    return None


def list_chrome_open_tabs(profile_dir: Optional[str] = None) -> list[dict[str, str]]:
    """Return open HTTP/HTTPS tabs from the persistent Chrome window."""
    cdp_url = get_active_chrome_cdp_url(profile_dir)
    if not cdp_url:
        return []
    try:
        r = httpx.get(f"{cdp_url}/json/list", timeout=0.6)
        if r.status_code != 200:
            return []
        tabs: list[dict[str, str]] = []
        for item in r.json():
            if item.get("type") != "page":
                continue
            tu = (item.get("url") or "").strip()
            if not tu.startswith(("http://", "https://")):
                continue
            tabs.append({"id": str(item.get("id") or ""), "title": (item.get("title") or tu).strip(), "url": tu})
        return tabs
    except Exception:
        return []


def save_profile_cookies(cookies: list[dict], profile_dir: Optional[str] = None) -> int:
    """Persist Playwright cookies to JSON and Netscape cookies.txt (for yt-dlp)."""
    prof, json_path, txt_path, _ = _profile_paths(profile_dir)
    os.makedirs(os.path.dirname(json_path), exist_ok=True)
    os.makedirs(prof, exist_ok=True)
    valid = [c for c in (cookies or []) if isinstance(c, dict) and c.get("name") and c.get("domain")]
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(valid, f, ensure_ascii=False, indent=2)

    lines = ["# Netscape HTTP Cookie File", "# Generated by MYTOON Video Studio", ""]
    for c in valid:
        domain = str(c.get("domain") or "")
        include_sub = "TRUE" if domain.startswith(".") else "FALSE"
        path = str(c.get("path") or "/")
        secure = "TRUE" if c.get("secure") else "FALSE"
        exp_raw = c.get("expires", 0)
        try:
            expires = max(0, int(float(exp_raw))) if exp_raw and float(exp_raw) > 0 else 0
        except (TypeError, ValueError):
            expires = 0
        name = str(c.get("name") or "").replace("\t", " ").replace("\n", "")
        value = str(c.get("value") or "").replace("\t", " ").replace("\n", "")
        lines.append(f"{domain}\t{include_sub}\t{path}\t{secure}\t{expires}\t{name}\t{value}")

    with open(txt_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return len(valid)


def _read_profile_cookies(profile_dir: Optional[str] = None) -> list[dict]:
    _, json_path, _, _ = _profile_paths(profile_dir)
    try:
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def load_profile_cookies_for_url(url: str, profile_dir: Optional[str] = None) -> dict[str, str]:
    """Return unexpired Chrome profile cookies matching the URL's host and path."""
    parsed = urlparse(url)
    host = parsed.netloc.split(":")[0].lower()
    req_path = parsed.path or "/"
    is_https = parsed.scheme.lower() == "https"
    if not host:
        return {}
    now = time.time()
    matched: dict[str, str] = {}
    for c in _read_profile_cookies(profile_dir):
        name = c.get("name")
        value = c.get("value")
        domain = str(c.get("domain") or "").lower()
        c_path = str(c.get("path") or "/")
        if not name or value is None or not domain:
            continue
        if c.get("secure") and not is_https:
            continue
        exp = c.get("expires")
        if isinstance(exp, (int, float)) and 0 < exp < now:
            continue
        bare = domain.lstrip(".")
        if not (host == bare or (domain.startswith(".") and host.endswith("." + bare))):
            continue
        if req_path.startswith(c_path):
            matched[str(name)] = str(value)
    return matched


def ensure_profile_cookies_synced(profile_dir: Optional[str] = None) -> Optional[str]:
    """Ensure cookies.txt reflects the latest Chrome session (open CDP window or saved profile)."""
    prof, _, txt_path, _ = _profile_paths(profile_dir)
    cdp_url = get_active_chrome_cdp_url(prof)
    if cdp_url and sync_playwright is not None:
        try:
            with sync_playwright() as p:
                b = p.chromium.connect_over_cdp(cdp_url)
                try:
                    if b.contexts:
                        save_profile_cookies(b.contexts[0].cookies(), prof)
                finally:
                    b.close()
        except Exception:
            pass
        return txt_path if os.path.exists(txt_path) and os.path.getsize(txt_path) > 0 else None

    db_path = os.path.join(prof, "Default", "Network", "Cookies")
    if os.path.exists(db_path) and sync_playwright is not None:
        needs_refresh = (
            not os.path.exists(txt_path)
            or os.path.getmtime(db_path) > os.path.getmtime(txt_path) + 2
        )
        if needs_refresh:
            with _CHROME_PROFILE_LOCK:
                if not get_active_chrome_cdp_url(prof):
                    try:
                        with sync_playwright() as p:
                            ctx = launch_persistent_browser(p, prof, headless=True)
                            try:
                                save_profile_cookies(ctx.cookies(), prof)
                            finally:
                                ctx.close()
                    except Exception:
                        pass
    if os.path.exists(txt_path) and os.path.getsize(txt_path) > 0:
        return txt_path
    return None


def open_chrome_login_session(
    start_url: str = "",
    profile_dir: Optional[str] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    """Open real Google Chrome using the persistent profile so the user can log in once."""
    log = log_cb or (lambda _m: None)
    prof, _, _, meta_path = _profile_paths(profile_dir)
    os.makedirs(prof, exist_ok=True)
    target = (start_url or "").strip()
    if target and not re.match(r"^(https?|chrome)://", target, re.I):
        target = "https://" + target
    if not target:
        target = "https://www.google.com"

    cdp_url = get_active_chrome_cdp_url(prof)
    if cdp_url:
        try:
            httpx.put(f"{cdp_url}/json/new?{quote(target, safe=':/?&=')}", timeout=2.0)
            log(f"🌐 Нээлттэй Chrome цонхонд шинэ таб нээлээ: {target}")
            return {"status": "already_open", "url": target}
        except Exception:
            pass

    chrome_exe = find_chrome_executable()
    if not chrome_exe:
        for edge in (
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        ):
            if os.path.exists(edge):
                chrome_exe = edge
                break
    if not chrome_exe:
        raise RuntimeError("Google Chrome эсвэл Microsoft Edge олдсонгүй.")

    with _CHROME_PROFILE_LOCK:
        cdp_url = get_active_chrome_cdp_url(prof)
        if cdp_url:
            httpx.put(f"{cdp_url}/json/new?{quote(target, safe=':/?&=')}", timeout=2.0)
            return {"status": "already_open", "url": target}

        port = _pick_free_port(9231)
        cmd = [
            chrome_exe,
            f"--user-data-dir={prof}",
            f"--remote-debugging-port={port}",
            "--no-first-run",
            "--no-default-browser-check",
            target,
        ]
        subprocess.Popen(cmd, creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))

        deadline = time.time() + 10.0
        ready = False
        while time.time() < deadline:
            try:
                r = httpx.get(f"http://127.0.0.1:{port}/json/version", timeout=0.5)
                if r.status_code == 200:
                    ready = True
                    break
            except Exception:
                time.sleep(0.25)

        if not ready:
            raise RuntimeError("Chrome цонхтой холбогдож чадсангүй. Хуучин цонх нээлттэй бол хаагаад дахин оролдоно уу.")

        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump({"cdp_port": port, "last_url": target, "opened_at": time.time()}, f, indent=2)

    log(f"🌐 Chrome цонх нээгдлээ: {target}")
    log("👉 Сайт руугаа орж нэвтэрсний дараа энэ програм дээр ангийнхаа линкийг шууд оруулаад 'Шалгах' эсвэл '▶ ЭХЛҮҮЛЭХ' дарна уу!")
    return {"status": "opened", "url": target}


def close_chrome_login_session(
    profile_dir: Optional[str] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    """Save cookies from the open Chrome login window and close it cleanly."""
    log = log_cb or (lambda _m: None)
    prof, _, _, _ = _profile_paths(profile_dir)
    cdp_url = get_active_chrome_cdp_url(prof)
    if not cdp_url:
        return {"status": "not_open", "cookie_count": len(_read_profile_cookies(prof))}

    count = 0
    if sync_playwright is not None:
        with _CHROME_PROFILE_LOCK:
            with sync_playwright() as p:
                b = p.chromium.connect_over_cdp(cdp_url)
                try:
                    if b.contexts:
                        count = save_profile_cookies(b.contexts[0].cookies(), prof)
                    cdp = b.new_browser_cdp_session()
                    cdp.send("Browser.close")
                finally:
                    try:
                        b.close()
                    except Exception:
                        pass
            deadline = time.time() + 6.0
            while time.time() < deadline and get_active_chrome_cdp_url(prof):
                time.sleep(0.2)

    log(f"✅ Chrome session ({count} cookie) амжилттай хадгалагдлаа!")
    return {"status": "closed", "cookie_count": count}


def clear_chrome_login_session(profile_dir: Optional[str] = None) -> dict:
    """Close Chrome session if open and clear saved profile & cookies."""
    prof, json_path, txt_path, meta_path = _profile_paths(profile_dir)
    if get_active_chrome_cdp_url(prof):
        try:
            close_chrome_login_session(prof)
        except Exception:
            pass
    with _CHROME_PROFILE_LOCK:
        for fp in (json_path, txt_path, meta_path):
            try:
                if os.path.exists(fp):
                    os.remove(fp)
            except Exception:
                pass
        if os.path.exists(prof):
            shutil.rmtree(prof, ignore_errors=True)
    return {"status": "cleared"}


def get_chrome_session_status(profile_dir: Optional[str] = None) -> dict:
    """Return status of the Chrome login session and open tabs."""
    prof, _, _, _ = _profile_paths(profile_dir)
    cdp_url = get_active_chrome_cdp_url(prof)
    is_open = cdp_url is not None
    tabs = list_chrome_open_tabs(prof) if is_open else []
    cookies = _read_profile_cookies(prof)
    now = time.time()
    active = [c for c in cookies if not (isinstance(c.get("expires"), (int, float)) and 0 < c["expires"] < now)]
    db_exists = os.path.exists(os.path.join(prof, "Default", "Network", "Cookies"))
    return {
        "is_open": is_open,
        "open_tabs": tabs,
        "cookie_count": len(active),
        "has_profile": db_exists or len(active) > 0,
    }


# ---------------------------------------------------------------------------
# Direct HLS (.m3u8) & Direct Media (.mp4/.mkv/.webm) Extractors & Downloaders
# ---------------------------------------------------------------------------

def _build_request_headers(
    url: str,
    referer: Optional[str] = None,
    extra_headers: Optional[dict] = None,
    profile_dir: Optional[str] = None,
) -> dict[str, str]:
    headers: dict[str, str] = {"User-Agent": USER_AGENT}
    if extra_headers:
        for k, v in extra_headers.items():
            if k and v is not None:
                headers[str(k)] = str(v)

    if not any(k.lower() == "cookie" for k in headers):
        matched_cookies = load_profile_cookies_for_url(url, profile_dir=profile_dir)
        if matched_cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in matched_cookies.items())

    has_ref = any(k.lower() == "referer" for k in headers)
    if referer and referer.strip():
        ref = normalize_video_url(referer.strip())
        # Override or set Referer + matching Origin
        headers = {k: v for k, v in headers.items() if k.lower() not in ("referer", "origin")}
        headers["Referer"] = ref
        p = urlparse(ref)
        if p.scheme and p.netloc:
            headers["Origin"] = f"{p.scheme}://{p.netloc}"
    elif not has_ref:
        p = urlparse(url)
        if p.scheme and p.netloc:
            headers["Referer"] = f"{p.scheme}://{p.netloc}/"
    return headers


def _guess_title_from_url(url: str, fallback: str = "Stream_Video") -> str:
    p = urlparse(url)
    parts = [seg for seg in p.path.split("/") if seg]
    generic = {"index", "master", "playlist", "chunklist", "manifest", "video", "stream", "hls"}
    for seg in reversed(parts):
        stem = os.path.splitext(seg)[0]
        if stem and stem.lower() not in generic and len(stem) >= 3:
            return sanitize_filename(stem, fallback=fallback)
    host = (p.netloc or "").replace("www.", "").split(":")[0]
    return sanitize_filename(f"{host}_{time.strftime('%Y%m%d_%H%M%S')}" if host else fallback, fallback=fallback)


def _is_audio_only_hls_url(url: str) -> bool:
    p = (urlparse(url or "").path or "").lower()
    return bool(re.search(r"(?:^|[/._\-])(audio|aac|mp4a|opus|sound)(?:$|[/._\-0-9])", p))


def _parse_hls_master_tracks(m3u8_text: str, base_url: str) -> dict:
    """
    Parse an HLS Master Playlist into:
      - subtitle_tracks: list[{lang, name, url}]
      - audio_tracks: list[{group_id, lang, name, default, autoselect, url}]
      - variants: list[{label, height, width, bandwidth, url, audio_url}]
    """
    lines = [ln.strip() for ln in (m3u8_text or "").splitlines() if ln.strip()]
    subtitle_tracks: list[dict] = []
    audio_groups: dict[str, list[dict]] = {}
    all_audio_tracks: list[dict] = []

    for ln in lines:
        if not ln.startswith("#EXT-X-MEDIA:"):
            continue
        attrs = dict(re.findall(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', ln[len("#EXT-X-MEDIA:"):]))
        m_type = attrs.get("TYPE", "").strip('"').upper()
        uri = attrs.get("URI", "").strip('"')
        if not uri:
            continue
        abs_uri = urljoin(base_url, uri)
        if m_type == "SUBTITLES":
            subtitle_tracks.append({
                "lang": attrs.get("LANGUAGE", "und").strip('"'),
                "name": attrs.get("NAME", "Subtitle").strip('"'),
                "url": abs_uri,
            })
        elif m_type == "AUDIO":
            gid = attrs.get("GROUP-ID", "").strip('"')
            entry = {
                "group_id": gid,
                "lang": attrs.get("LANGUAGE", "und").strip('"'),
                "name": attrs.get("NAME", "Audio").strip('"'),
                "default": attrs.get("DEFAULT", "").strip('"').upper() == "YES",
                "autoselect": attrs.get("AUTOSELECT", "").strip('"').upper() == "YES",
                "channels": attrs.get("CHANNELS", "").strip('"'),
                "url": abs_uri,
            }
            audio_groups.setdefault(gid, []).append(entry)
            all_audio_tracks.append(entry)

    def _pick_audio(group_id: str) -> str:
        cands = audio_groups.get(group_id) if group_id else None
        if not cands:
            cands = all_audio_tracks
        if not cands:
            return ""
        def _rank(a: dict):
            lc = detect_subtitle_language(label=a["name"], lang_code=a["lang"])
            return (
                1 if a["default"] else 0,
                1 if a["autoselect"] else 0,
                1 if lc in ("ja", "en") else 0,
            )
        return max(cands, key=_rank)["url"]

    variants: list[dict] = []
    for idx, ln in enumerate(lines):
        if not ln.startswith("#EXT-X-STREAM-INF:"):
            continue
        attrs = dict(re.findall(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', ln[len("#EXT-X-STREAM-INF:"):]))
        next_url = next((urljoin(base_url, l) for l in lines[idx + 1:] if not l.startswith("#")), "")
        if not next_url:
            continue
        res_str = attrs.get("RESOLUTION", "").strip('"')
        width, height = 0, 0
        if "x" in res_str.lower():
            try:
                w_s, h_s = res_str.lower().split("x", 1)
                width, height = int(w_s), int(h_s)
            except Exception:
                pass
        bw = int(attrs.get("BANDWIDTH") or 0)
        label = f"{height}p" if height > 0 else (f"{bw // 1000}kbps" if bw > 0 else f"HLS {len(variants) + 1}")
        if any(v["label"] == label for v in variants):
            label = f"{label} ({bw // 1000}k)" if bw else f"{label}_{len(variants) + 1}"
        audio_gid = attrs.get("AUDIO", "").strip('"')
        variants.append({
            "label": label,
            "height": height,
            "width": width,
            "bandwidth": bw,
            "url": next_url,
            "audio_url": _pick_audio(audio_gid),
        })

    variants.sort(key=lambda q: (-q["height"], -q.get("bandwidth", 0)))
    return {
        "subtitle_tracks": subtitle_tracks,
        "audio_tracks": all_audio_tracks,
        "variants": variants,
    }


def extract_direct_hls_info(
    url: str,
    referer: Optional[str] = None,
    extra_headers: Optional[dict] = None,
    cancel_event: Optional[threading.Event] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    """Inspect a direct .m3u8 URL (master or media playlist) with optional Referer/cURL headers."""
    log = log_cb or (lambda _m: None)
    check_cancel(cancel_event)

    req_headers = _build_request_headers(url, referer=referer, extra_headers=extra_headers)
    log("🔎 Шууд HLS (.m3u8) урсгалыг шалгаж байна...")

    with httpx.Client(headers=req_headers, timeout=25.0, follow_redirects=True) as client:
        r = client.get(url)
        if r.status_code in (401, 403):
            raise RuntimeError(
                f"Сервер HTTP {r.status_code} буцаалаа. Браузераас 'Copy as cURL' эсвэл 'Referer' хаягийг оруулж үзнэ үү."
            )
        r.raise_for_status()
        m3u8_text = r.text
        final_url = str(r.url)

    if "#EXTM3U" not in m3u8_text:
        raise RuntimeError("Энэ линк хүчинтэй HLS (.m3u8) playlist биш байна.")

    lines = [ln.strip() for ln in m3u8_text.splitlines() if ln.strip()]
    qualities = []
    m3u8_cache: dict[str, str] = {}
    hls_subtitle_tracks: list[dict] = []

    duration = 0.0
    if "#EXT-X-STREAM-INF:" in m3u8_text:
        parsed_master = _parse_hls_master_tracks(m3u8_text, final_url)
        hls_subtitle_tracks = parsed_master["subtitle_tracks"]
        for v in parsed_master["variants"]:
            qualities.append({
                "label": v["label"],
                "height": v["height"],
                "width": v["width"],
                "bandwidth": v["bandwidth"],
                "url": v["url"],
                "audio_url": v.get("audio_url", ""),
                "locked": False,
            })
    else:
        # Media playlist directly
        duration = sum(float(m) for m in re.findall(r"#EXTINF:([0-9.]+)", m3u8_text))
        segs = [ln for ln in lines if not ln.startswith("#")]
        label = f"HLS ({len(segs)} seg)"
        qualities.append({
            "label": label,
            "height": 720,
            "width": 0,
            "url": final_url,
            "locked": False,
        })
        m3u8_cache[label] = m3u8_text

    if not qualities:
        raise RuntimeError("HLS playlist дотор татах боломжтой урсгал олдсонгүй.")

    title = _guess_title_from_url(final_url, fallback=f"HLS_Video_{time.strftime('%H%M%S')}")
    if referer:
        ref_parts = [s for s in urlparse(referer).path.split("/") if s]
        if ref_parts:
            cand = sanitize_filename(ref_parts[-1])
            if len(cand) >= 3 and cand.lower() not in ("watch", "video", "embed", "player"):
                title = cand

    return {
        "site": "direct-hls",
        "url": final_url,
        "slug": sanitize_filename(title),
        "title": title,
        "poster_url": "",
        "duration": duration,
        "qualities": qualities,
        "native_subtitles": [f"{t['name']} ({t['lang']})" for t in hls_subtitle_tracks],
        "hls_subtitle_tracks": hls_subtitle_tracks,
        "m3u8_cache": m3u8_cache,
        "extra_headers": req_headers,
        "has_hardcoded_subs_likely": not bool(hls_subtitle_tracks),
    }


def extract_direct_media_info(
    url: str,
    referer: Optional[str] = None,
    extra_headers: Optional[dict] = None,
    cancel_event: Optional[threading.Event] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    """Inspect a direct .mp4 / .mkv / .webm download URL."""
    log = log_cb or (lambda _m: None)
    check_cancel(cancel_event)

    req_headers = _build_request_headers(url, referer=referer, extra_headers=extra_headers)
    log("🔎 Шууд видео файлын линкийг шалгаж байна...")

    size_bytes = 0
    final_url = url
    ext = os.path.splitext(urlparse(url).path)[1].lower() or ".mp4"
    filename_hint = ""

    with httpx.Client(headers=req_headers, timeout=20.0, follow_redirects=True) as client:
        try:
            r = client.head(url)
            if r.status_code in (405, 501) or int(r.headers.get("content-length") or 0) == 0:
                probe_h = dict(req_headers)
                probe_h["Range"] = "bytes=0-1023"
                r = client.get(url, headers=probe_h)
            if r.status_code in (401, 403):
                raise RuntimeError(
                    f"Сервер HTTP {r.status_code} буцаалаа. Браузераас 'Copy as cURL' эсвэл 'Referer' хаяг оруулж үзнэ үү."
                )
            r.raise_for_status()
            final_url = str(r.url)
            cr = r.headers.get("content-range", "")
            m_tot = re.search(r"/(\d+)$", cr)
            if m_tot:
                size_bytes = int(m_tot.group(1))
            elif r.headers.get("content-length"):
                size_bytes = int(r.headers["content-length"])
            cd = r.headers.get("content-disposition", "")
            m_fn = re.search(r'filename="?([^";]+)"?', cd)
            if m_fn:
                filename_hint = os.path.splitext(m_fn.group(1))[0]
        except RuntimeError:
            raise
        except Exception as e:
            raise RuntimeError(f"Шууд видео линк шалгахад алдаа гарлаа: {e}") from e

    title = sanitize_filename(filename_hint) if filename_hint else _guess_title_from_url(final_url, fallback="Direct_Video")
    size_lbl = f" ({size_bytes / (1024 * 1024):.1f} MB)" if size_bytes > 0 else ""

    return {
        "site": "direct-media",
        "url": final_url,
        "slug": sanitize_filename(title),
        "title": title,
        "poster_url": "",
        "duration": 0.0,
        "size_bytes": size_bytes,
        "ext": ext,
        "qualities": [{"label": f"Direct {ext.lstrip('.').upper()}{size_lbl}", "height": 1080, "width": 0, "url": final_url, "locked": False}],
        "native_subtitles": [],
        "m3u8_cache": {},
        "extra_headers": req_headers,
        "has_hardcoded_subs_likely": True,
    }


def download_direct_video_file(
    url: str,
    output_path: str,
    referer: Optional[str] = None,
    extra_headers: Optional[dict] = None,
    threads: int = 12,
    resume: bool = True,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[dict], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> str:
    """Download a direct MP4/MKV/WEBM URL using parallel HTTP Range chunks (5-10x faster) with automatic single-stream fallback."""
    log = log_cb or (lambda _m: None)
    prog = progress_cb or (lambda _d: None)
    check_cancel(cancel_event)

    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    part_path = output_path + ".part"
    meta_path = output_path + ".chunks.json"

    req_headers = _build_request_headers(url, referer=referer, extra_headers=extra_headers)
    eff_threads = max(1, min(12, int(threads or 8)))

    # 1. Fast Range capability probe (bytes=0-0) to enable parallel chunked downloading
    total_size = 0
    supports_range = False
    final_url = url
    if eff_threads > 1:
        try:
            probe_h = dict(req_headers)
            probe_h["Range"] = "bytes=0-0"
            with httpx.Client(headers=probe_h, timeout=httpx.Timeout(connect=8.0, read=12.0, write=8.0, pool=8.0), follow_redirects=True) as pcli:
                pr = pcli.get(url)
            final_url = str(pr.url)
            if pr.status_code == 206:
                cr = pr.headers.get("content-range", "")
                m_tot = re.search(r"/(\d+)$", cr)
                if m_tot:
                    total_size = int(m_tot.group(1))
                    supports_range = total_size >= 4 * 1024 * 1024
        except Exception:
            supports_range = False

    # 2. Multi-threaded parallel Range chunk downloader (when server supports 206 & file >= 4 MB)
    if supports_range and total_size >= 4 * 1024 * 1024:
        chunk_size = 2 * 1024 * 1024 if total_size < 120 * 1024 * 1024 else 4 * 1024 * 1024
        chunks: list[tuple[int, int, int]] = []
        pos = 0
        idx = 0
        while pos < total_size:
            end = min(total_size - 1, pos + chunk_size - 1)
            chunks.append((idx, pos, end))
            pos = end + 1
            idx += 1

        done_chunks: set[int] = set()
        if resume and os.path.exists(part_path) and os.path.getsize(part_path) == total_size and os.path.exists(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as mf:
                    mdata = json.load(mf)
                if mdata.get("total_size") == total_size and mdata.get("chunk_size") == chunk_size:
                    done_chunks = set(int(x) for x in (mdata.get("done") or []))
            except Exception:
                done_chunks = set()

        if not done_chunks:
            with open(part_path, "wb") as f_init:
                f_init.truncate(total_size)

        already_bytes = sum((e - s + 1) for i, s, e in chunks if i in done_chunks)
        if already_bytes > 0:
            log(f"🔄 Олон урсгалт таталтыг үргэлжлүүлж байна ({already_bytes / (1024 * 1024):.1f} / {total_size / (1024 * 1024):.1f} MB, {eff_threads} урсгал)...")
        else:
            log(f"⬇️ Шууд видео файл олон урсгалаар татаж эхэллээ ({total_size / (1024 * 1024):.1f} MB, {eff_threads} урсгал)...")

        t_start = time.time()
        downloaded_session = 0
        cur_total_bytes = already_bytes
        lock = threading.Lock()
        file_lock = threading.Lock()
        abort_event = threading.Event()
        last_ui = 0.0
        worker_local = threading.local()
        created_clients: list[httpx.Client] = []
        chunk_timeout = httpx.Timeout(connect=8.0, read=18.0, write=8.0, pool=10.0)

        def _get_cli(force_fresh: bool = False) -> httpx.Client:
            cli = getattr(worker_local, "client", None)
            if cli is not None and force_fresh:
                try:
                    cli.close()
                except Exception:
                    pass
                cli = None
                worker_local.client = None
            if cli is None:
                cli = httpx.Client(
                    headers=req_headers,
                    timeout=chunk_timeout,
                    limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
                    follow_redirects=True,
                )
                worker_local.client = cli
                with lock:
                    created_clients.append(cli)
            return cli

        def _save_meta():
            try:
                with open(meta_path, "w", encoding="utf-8") as mf:
                    json.dump({"total_size": total_size, "chunk_size": chunk_size, "done": sorted(done_chunks)}, mf)
            except Exception:
                pass

        def _dl_chunk(ci: int, start_b: int, end_b: int):
            nonlocal downloaded_session, cur_total_bytes, last_ui
            expected_len = end_b - start_b + 1
            last_err = None
            for attempt in range(5):
                check_cancel(cancel_event)
                if abort_event.is_set():
                    raise TaskCancelled("Таталт зогссон.")
                try:
                    cli = _get_cli(force_fresh=(attempt >= 1))
                    buf = bytearray()
                    with cli.stream("GET", final_url, headers={"Range": f"bytes={start_b}-{end_b}"}) as resp:
                        if resp.status_code not in (200, 206):
                            resp.raise_for_status()
                        for piece in resp.iter_bytes(chunk_size=131072):
                            check_cancel(cancel_event)
                            if abort_event.is_set():
                                raise TaskCancelled("Таталт зогссон.")
                            if not piece:
                                continue
                            buf.extend(piece)
                            with lock:
                                downloaded_session += len(piece)
                                cur_total_bytes = min(total_size, cur_total_bytes + len(piece))
                                now = time.time()
                                if now - last_ui >= 0.15:
                                    last_ui = now
                                    elapsed = max(0.1, now - t_start)
                                    speed = downloaded_session / elapsed
                                    pct = min(99.0, cur_total_bytes / total_size * 99.0)
                                    prog({
                                        "stage": "download",
                                        "done": int(cur_total_bytes / (1024 * 1024)),
                                        "total": max(1, int(total_size / (1024 * 1024))),
                                        "percent": pct,
                                        "bytes": cur_total_bytes,
                                        "speed_bps": speed,
                                    })
                    if len(buf) != expected_len:
                        # Roll back overcounted session bytes on short read
                        with lock:
                            cur_total_bytes = max(already_bytes, cur_total_bytes - len(buf))
                        raise IOError(f"Chunk #{ci} incomplete ({len(buf)} != {expected_len})")
                    with file_lock:
                        with open(part_path, "r+b") as out_f:
                            out_f.seek(start_b)
                            out_f.write(buf)
                    with lock:
                        done_chunks.add(ci)
                        if len(done_chunks) % 4 == 0:
                            _save_meta()
                    return
                except TaskCancelled:
                    raise
                except Exception as exc:
                    last_err = exc
                    time.sleep(min(4.0, 0.5 * (attempt + 1)))
            raise RuntimeError(f"Хэсэг #{ci + 1} татахад алдаа гарлаа: {last_err}")

        pending = [(i, s, e) for i, s, e in chunks if i not in done_chunks]
        pool = ThreadPoolExecutor(max_workers=eff_threads)
        try:
            futs = [pool.submit(_dl_chunk, i, s, e) for i, s, e in pending]
            for fut in as_completed(futs):
                fut.result()
        except Exception:
            abort_event.set()
            _save_meta()
            raise
        finally:
            abort_event.set()
            pool.shutdown(wait=False, cancel_futures=True)
            for cli in created_clients:
                try:
                    cli.close()
                except Exception:
                    pass

        try:
            if os.path.exists(meta_path):
                os.remove(meta_path)
        except Exception:
            pass
        os.replace(part_path, output_path)
        final_bytes = os.path.getsize(output_path)
        prog({
            "stage": "done",
            "done": int(final_bytes / (1024 * 1024)),
            "total": max(1, int(final_bytes / (1024 * 1024))),
            "percent": 100.0,
            "bytes": final_bytes,
            "speed_bps": 0.0,
        })
        log(f"✅ Видео амжилттай татагдлаа: {os.path.basename(output_path)} ({final_bytes / (1024 * 1024):.1f} MB)")
        return output_path

    # 3. Single-stream fallback (server doesn't support Range or small file)
    existing_size = os.path.getsize(part_path) if (resume and os.path.exists(part_path)) else 0
    if existing_size > 0:
        req_headers["Range"] = f"bytes={existing_size}-"
        log(f"🔄 Таталтыг үргэлжлүүлж байна ({existing_size / (1024 * 1024):.1f} MB-аас)...")
    else:
        log("⬇️ Шууд видео файл татаж эхэллээ...")

    t_start = time.time()
    downloaded_session = 0

    with httpx.Client(headers=req_headers, timeout=60.0, follow_redirects=True) as client:
        with client.stream("GET", final_url) as resp:
            if existing_size > 0 and resp.status_code == 200:
                existing_size = 0
            resp.raise_for_status()

            content_len = int(resp.headers.get("content-length") or 0)
            total_bytes = existing_size + content_len if content_len > 0 else 0
            mode = "ab" if existing_size > 0 else "wb"

            with open(part_path, mode) as out_f:
                last_ui = 0.0
                for chunk in resp.iter_bytes(chunk_size=524288):
                    check_cancel(cancel_event)
                    if not chunk:
                        continue
                    out_f.write(chunk)
                    downloaded_session += len(chunk)
                    cur_bytes = existing_size + downloaded_session
                    now = time.time()
                    if now - last_ui >= 0.15:
                        last_ui = now
                        elapsed = max(0.1, now - t_start)
                        speed = downloaded_session / elapsed
                        pct = (cur_bytes / total_bytes * 99.0) if total_bytes > 0 else 50.0
                        prog({
                            "stage": "download",
                            "done": int(cur_bytes / (1024 * 1024)),
                            "total": max(1, int(total_bytes / (1024 * 1024))) if total_bytes else 0,
                            "percent": pct,
                            "bytes": cur_bytes,
                            "speed_bps": speed,
                        })

    os.replace(part_path, output_path)
    final_bytes = os.path.getsize(output_path)
    prog({
        "stage": "done",
        "done": int(final_bytes / (1024 * 1024)),
        "total": max(1, int(final_bytes / (1024 * 1024))),
        "percent": 100.0,
        "bytes": final_bytes,
        "speed_bps": 0.0,
    })
    log(f"✅ Видео амжилттай татагдлаа: {os.path.basename(output_path)} ({final_bytes / (1024 * 1024):.1f} MB)")
    return output_path


def download_hls_subtitle_track(
    sub_url: str,
    output_srt: str,
    extra_headers: Optional[dict] = None,
    cancel_event: Optional[threading.Event] = None,
    quiet: bool = False,
    log_cb: Optional[Callable[[str], None]] = None,
) -> Optional[str]:
    """Download an HLS WebVTT subtitle playlist or direct VTT/SRT/ASS file and convert to SRT (keep-alive pool + retry recovery)."""
    log = log_cb or (lambda _m: None)
    base_headers = _build_request_headers(sub_url, extra_headers=extra_headers)
    variants = _build_segment_header_variants(sub_url, sub_url, base_headers)
    timeout_cfg = httpx.Timeout(connect=8.0, read=16.0, write=8.0, pool=10.0)

    def _fetch_text_with_fallback(target_url: str, preferred_hdrs: Optional[dict[str, str]] = None) -> tuple[str, str, dict[str, str]]:
        cand_list = []
        if preferred_hdrs is not None:
            cand_list.append(("preferred", preferred_hdrs))
        cand_list.extend(variants)
        last_exc: Optional[Exception] = None
        for _vname, hdrs in cand_list:
            for attempt in range(2):
                check_cancel(cancel_event)
                try:
                    with httpx.Client(headers=hdrs, timeout=timeout_cfg, follow_redirects=True) as cli:
                        r = cli.get(target_url)
                    if r.status_code == 200 and r.text.strip():
                        return r.text, str(r.url), hdrs
                    last_exc = RuntimeError(f"HTTP {r.status_code}")
                    if r.status_code in (401, 403):
                        break  # try next header variant immediately
                except TaskCancelled:
                    raise
                except Exception as exc:
                    last_exc = exc
                if attempt == 0:
                    time.sleep(0.35)
        raise last_exc or RuntimeError("Хадмал татаж чадсангүй")

    try:
        check_cancel(cancel_event)
        txt, final_url, good_hdrs = _fetch_text_with_fallback(sub_url)
        chunks: list[str] = []
        if "#EXTM3U" in txt:
            seg_urls = [
                urljoin(final_url, ln.strip())
                for ln in txt.splitlines()
                if ln.strip() and not ln.strip().startswith("#")
            ]
            if seg_urls:
                limits = httpx.Limits(max_connections=8, max_keepalive_connections=6)
                with httpx.Client(headers=good_hdrs, timeout=timeout_cfg, follow_redirects=True, limits=limits) as shared_cli:
                    def _dl_sub_seg(idx_url: tuple[int, str]) -> tuple[int, str]:
                        idx_s, su = idx_url
                        for attempt in range(3):
                            if cancel_event is not None and cancel_event.is_set():
                                return idx_s, ""
                            try:
                                rs = shared_cli.get(su)
                                if rs.status_code == 200 and rs.text:
                                    return idx_s, rs.text
                                if rs.status_code in (401, 403):
                                    with httpx.Client(headers={"User-Agent": USER_AGENT, "Accept": "*/*"}, timeout=timeout_cfg, follow_redirects=True) as cli2:
                                        rs2 = cli2.get(su)
                                    if rs2.status_code == 200 and rs2.text:
                                        return idx_s, rs2.text
                            except Exception:
                                pass
                            time.sleep(0.25 * (attempt + 1))
                        return idx_s, ""

                    workers = max(1, min(6, len(seg_urls)))
                    results_map: dict[int, str] = {}
                    with ThreadPoolExecutor(max_workers=workers) as pool:
                        for idx_s, body in pool.map(_dl_sub_seg, list(enumerate(seg_urls))):
                            results_map[idx_s] = body

                check_cancel(cancel_event)
                # Sequential recovery pass for any segment that failed under concurrency / rate-limiting
                failed_indices = [i for i in range(len(seg_urls)) if not results_map.get(i)]
                if failed_indices:
                    still_failed = 0
                    for fi in failed_indices:
                        check_cancel(cancel_event)
                        recovered = ""
                        for attempt in range(3):
                            try:
                                rec_txt, _u, _h = _fetch_text_with_fallback(seg_urls[fi], preferred_hdrs=good_hdrs)
                                if rec_txt:
                                    recovered = rec_txt
                                    break
                            except TaskCancelled:
                                raise
                            except Exception:
                                time.sleep(0.4 * (attempt + 1))
                        if recovered:
                            results_map[fi] = recovered
                        else:
                            still_failed += 1
                    if still_failed and not quiet:
                        log(f"⚠️ Хадмалын {still_failed}/{len(seg_urls)} сегмент татагдсангүй.")

                chunks = [results_map[i] for i in range(len(seg_urls)) if results_map.get(i)]
        else:
            chunks.append(txt)

        combined = "\n\n".join(chunks)
        cues, _fmt = parse_any_subtitle_text(combined)
        if not cues:
            cleaned = re.sub(r"(?im)^WEBVTT[^\n]*\n?", "", combined)
            cleaned = re.sub(r"<[^>]+>", "", cleaned)
            cues = parse_srt_text(cleaned)
        if not cues:
            return None
        # Deduplicate overlapping cues from VTT segments
        deduped: list[SrtCue] = []
        for c in cues:
            if deduped and abs(c.start - deduped[-1].start) < 0.15 and c.text == deduped[-1].text:
                continue
            deduped.append(SrtCue(index=len(deduped) + 1, start=c.start, end=c.end, text=c.text))
        write_srt_file(deduped, output_srt)
        if not quiet:
            log(f"✅ HLS дотроос soft subtitle татлаа: {os.path.basename(output_srt)} ({len(deduped)} мөр)")
        return output_srt
    except TaskCancelled:
        raise
    except Exception as e:
        if not quiet:
            log(f"⚠️ HLS soft subtitle татахад алдаа ({e}), AI/OCR руу шилжинэ.")
        return None


def select_richest_subtitle_candidate(
    captured_subtitles: Optional[list[dict]] = None,
    hls_subtitle_tracks: Optional[list[dict]] = None,
    extra_headers: Optional[dict] = None,
    preferred_lang: Optional[str] = None,
    cancel_event: Optional[threading.Event] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> tuple[Optional[dict], list[dict]]:
    """
    Compare ALL available subtitle tracks across captured_subtitles and hls_subtitle_tracks,
    fetching unfetched HLS/VTT playlists in parallel, and return the single track with the
    most complete subtitle content (meaningful cue count + text richness).
    """
    log = log_cb or (lambda _m: None)
    check_cancel(cancel_event)

    merged_by_url: dict[str, dict] = {}
    ordered_keys: list[str] = []

    def _add_candidate(item: dict, is_hls_track: bool = False):
        u = (item.get("url") or "").strip()
        key = u or f"inline_{len(ordered_keys)}"
        cand = dict(item)
        if is_hls_track and not cand.get("srt_text"):
            cand["is_hls_vtt"] = True
            cand.setdefault("label", cand.get("name") or cand.get("lang") or "Subtitle")
        if key in merged_by_url:
            # Prefer entry that already has srt_text cached
            if cand.get("srt_text") and not merged_by_url[key].get("srt_text"):
                merged_by_url[key] = cand
        else:
            merged_by_url[key] = cand
            ordered_keys.append(key)

    for cap in (captured_subtitles or []):
        _add_candidate(cap, is_hls_track=False)
    for hsub in (hls_subtitle_tracks or []):
        _add_candidate(hsub, is_hls_track=True)

    candidates = [merged_by_url[k] for k in ordered_keys]
    if not candidates:
        return None, []

    need_fetch = [c for c in candidates if not c.get("srt_text") and (c.get("url") or "").startswith("http")]
    if need_fetch:
        log(f"🔎 Хамгийн их хадмалтай хэлийг олохын тулд нийт {len(candidates)} хадмалыг харьцуулж шалгаж байна...")

        def _fetch_one(idx_cand: tuple[int, dict]) -> tuple[int, str]:
            idx_c, c = idx_cand
            if cancel_event is not None and cancel_event.is_set():
                return idx_c, ""
            tmp_p = os.path.join(
                tempfile.gettempdir(),
                f"probe_sub_{os.getpid()}_{idx_c}_{int(time.time() * 1000)}.srt",
            )
            try:
                hdrs = c.get("headers") or extra_headers
                got = download_hls_subtitle_track(
                    c["url"],
                    tmp_p,
                    extra_headers=hdrs,
                    cancel_event=cancel_event,
                    quiet=True,
                )
                if got and os.path.exists(got):
                    with open(got, "r", encoding="utf-8", errors="replace") as sf:
                        return idx_c, sf.read()
            except TaskCancelled:
                raise
            except Exception:
                pass
            finally:
                if os.path.exists(tmp_p):
                    try:
                        os.remove(tmp_p)
                    except Exception:
                        pass
            return idx_c, ""

        workers = max(1, min(6, len(need_fetch)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for idx_c, fetched_srt in pool.map(_fetch_one, list(enumerate(need_fetch))):
                if fetched_srt:
                    need_fetch[idx_c]["srt_text"] = fetched_srt

    check_cancel(cancel_event)
    scored: list[dict] = []
    for c in candidates:
        raw_txt = c.get("srt_text") or ""
        if not raw_txt.strip():
            continue
        sc = score_subtitle_text(raw_txt)
        if sc["cues_count"] <= 0:
            continue
        lang = detect_subtitle_language(
            label=c.get("label") or c.get("name") or "",
            url=c.get("url") or "",
            srt_text=raw_txt[:6000],
            lang_code=c.get("lang") or c.get("srclang") or "",
        )
        entry = dict(c)
        entry["_lang"] = lang
        entry["score"] = sc
        entry["cues_count"] = sc["cues_count"]
        scored.append(entry)

    winner, ranked = pick_best_scored_subtitle(scored, preferred_lang=preferred_lang)
    if winner:
        top_parts = []
        for r in ranked[:5]:
            r_lang = (r.get("_lang") or "und").upper()
            r_cnt = int(r["score"]["cues_count"])
            top_parts.append(f"{r_lang} ({r_cnt})")
        w_lang = (winner.get("_lang") or "und").upper()
        w_cnt = int(winner["score"]["cues_count"])
        log(
            f"🏆 Хамгийн их хадмалтайг сонголоо: {w_lang} ({w_cnt} мөр) | "
            f"{len(ranked)} хэл шалгалаа — Топ {len(top_parts)}: {', '.join(top_parts)}"
        )
    return winner, ranked


def extract_direct_subtitle_info(
    url: str,
    referer: Optional[str] = None,
    extra_headers: Optional[dict] = None,
    cancel_event: Optional[threading.Event] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    """Download and parse a direct .srt / .vtt / .ass / .ssa subtitle URL."""
    log = log_cb or (lambda _m: None)
    check_cancel(cancel_event)

    req_headers = _build_request_headers(url, referer=referer, extra_headers=extra_headers)
    log("🔎 Шууд хадмалын линкийг шалгаж байна...")
    with httpx.Client(headers=req_headers, timeout=20.0, follow_redirects=True) as client:
        r = client.get(url)
        if r.status_code in (401, 403):
            raise RuntimeError(
                f"Сервер HTTP {r.status_code} буцаалаа. Браузераас 'Copy as cURL' эсвэл 'Referer' хаяг оруулна уу."
            )
        r.raise_for_status()
        raw_txt = r.text
        final_url = str(r.url)

    cues, fmt = parse_any_subtitle_text(raw_txt)
    if not cues:
        raise RuntimeError("Энэ линк хүчинтэй .srt / .vtt / .ass хадмал биш байна.")

    title = _guess_title_from_url(final_url, fallback="Subtitle")
    srt_text = format_cues_to_srt(cues)
    dur = max((c.end for c in cues), default=0.0)
    log(f"✅ Шууд хадмал татлаа ({fmt.upper()}): {len(cues)} мөр")

    return {
        "site": "direct-subtitle",
        "url": final_url,
        "slug": sanitize_filename(title),
        "title": title,
        "poster_url": "",
        "duration": dur,
        "qualities": [{"label": f"SRT ({len(cues)} мөр)", "height": 0, "width": 0, "url": final_url, "locked": False}],
        "native_subtitles": [f"{fmt.upper()} ({len(cues)} мөр)"],
        "captured_subtitles": [{
            "url": final_url,
            "label": "Subtitle",
            "format": fmt,
            "cues_count": len(cues),
            "srt_text": srt_text,
            "headers": req_headers,
        }],
        "m3u8_cache": {},
        "extra_headers": req_headers,
        "has_hardcoded_subs_likely": False,
    }


_AD_DOMAIN_HINTS = (
    "velvetloom.", "aj2756.", "doubleclick.", "googlesyndication.", "smartfloralab.",
    "clickadu.", "exoclick.", "trafficjunky.", "juicyads.", "popads.", "tsyndicate.",
    "imasdk.", "2mdn.net", "vast", "preroll", "adserver",
    "pornhaven.", "solodusk", "chaturbate", "stripchat", "bongacams", "livejasmin",
    "trafficstars", "ero-advertising", "plugrush", "adskeeper", "mgid.", "exosrv.",
    "realsrv.", "magsrv.",
)


def _is_likely_ad_url(url: str) -> bool:
    low = (url or "").lower()
    return any(h in low for h in _AD_DOMAIN_HINTS)


_LANG_CODE_MAP = {
    "en": "en", "eng": "en", "english": "en",
    "ja": "ja", "jp": "ja", "jpn": "ja", "japanese": "ja", "日本語": "ja",
    "mn": "mn", "mon": "mn", "mongolian": "mn", "монгол": "mn",
    "es": "es", "spa": "es", "esp": "es", "spanish": "es", "español": "es", "espanol": "es",
    "castellano": "es", "castilian": "es", "latino": "es", "latinoamerica": "es", "latinoamérica": "es",
    "es-419": "es", "es-la": "es", "es-mx": "es", "es-es": "es", "es_419": "es", "es_la": "es", "es_mx": "es", "es_es": "es",
    "fr": "fr", "fre": "fr", "fra": "fr", "french": "fr", "français": "fr", "francais": "fr",
    "de": "de", "ger": "de", "deu": "de", "german": "de", "deutsch": "de",
    "ru": "ru", "rus": "ru", "russian": "ru", "русский": "ru",
    "pt": "pt", "por": "pt", "portuguese": "pt", "português": "pt", "portugues": "pt",
    "it": "it", "ita": "it", "italian": "it", "italiano": "it",
    "ko": "ko", "kor": "ko", "korean": "ko", "한국어": "ko",
    "zh": "zh", "chi": "zh", "zho": "zh", "chinese": "zh", "中文": "zh", "mandarin": "zh", "cantonese": "zh",
    "ar": "ar", "ara": "ar", "arabic": "ar", "العربية": "ar",
    "vi": "vi", "vie": "vi", "vietnamese": "vi", "tiếng việt": "vi", "tieng viet": "vi",
    "th": "th", "tha": "th", "thai": "th", "ไทย": "th",
    "tr": "tr", "tur": "tr", "turkish": "tr", "türkçe": "tr", "turkce": "tr",
    "pl": "pl", "pol": "pl", "polish": "pl", "polski": "pl",
    "id": "id", "ind": "id", "indonesian": "id", "bahasa indonesia": "id",
    "nl": "nl", "nld": "nl", "dut": "nl", "dutch": "nl", "nederlands": "nl",
    "uk": "uk", "ukr": "uk", "ukrainian": "uk", "українська": "uk",
    "hi": "hi", "hin": "hi", "hindi": "hi", "हिन्दी": "hi",
    "ro": "ro", "ron": "ro", "rum": "ro", "romanian": "ro", "română": "ro",
    "he": "he", "heb": "he", "hebrew": "he", "עברית": "he",
    "fa": "fa", "fas": "fa", "per": "fa", "persian": "fa", "farsi": "fa", "فارسی": "fa",
    "ms": "ms", "msa": "ms", "may": "ms", "malay": "ms", "bahasa melayu": "ms",
    "cs": "cs", "ces": "cs", "cze": "cs", "czech": "cs", "čeština": "cs",
    "hu": "hu", "hun": "hu", "hungarian": "hu", "magyar": "hu",
    "sv": "sv", "swe": "sv", "swedish": "sv", "svenska": "sv",
    "tl": "tl", "tgl": "tl", "fil": "tl", "filipino": "tl", "tagalog": "tl",
    "da": "da", "dan": "da", "danish": "da", "dansk": "da",
    "el": "el", "ell": "el", "gre": "el", "greek": "el", "ελληνικά": "el",
    "fi": "fi", "fin": "fi", "finnish": "fi", "suomi": "fi",
    "no": "no", "nb": "no", "nn": "no", "nor": "no", "norwegian": "no", "norsk": "no",
    "bg": "bg", "bul": "bg", "bulgarian": "bg", "български": "bg",
    "hr": "hr", "hrv": "hr", "croatian": "hr", "hrvatski": "hr",
    "sr": "sr", "srp": "sr", "serbian": "sr",
    "sk": "sk", "slk": "sk", "slo": "sk", "slovak": "sk", "slovenčina": "sk",
    "sl": "sl", "slv": "sl", "slovenian": "sl", "slovenščina": "sl",
    "lt": "lt", "lit": "lt", "lithuanian": "lt",
    "lv": "lv", "lav": "lv", "latvian": "lv",
    "et": "et", "est": "et", "estonian": "et",
    "ca": "ca", "cat": "ca", "catalan": "ca", "català": "ca",
    "bn": "bn", "ben": "bn", "bengali": "bn",
    "ur": "ur", "urd": "ur", "urdu": "ur",
    "ta": "ta", "tam": "ta", "tamil": "ta",
}

_LANG_DISPLAY_NAMES = {
    "en": "English",
    "ja": "Japanese",
    "mn": "Mongolian",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "ru": "Russian",
    "pt": "Portuguese",
    "it": "Italian",
    "ko": "Korean",
    "zh": "Chinese",
    "ar": "Arabic",
    "vi": "Vietnamese",
    "th": "Thai",
    "tr": "Turkish",
    "pl": "Polish",
    "id": "Indonesian",
    "nl": "Dutch",
    "uk": "Ukrainian",
    "hi": "Hindi",
    "ro": "Romanian",
    "he": "Hebrew",
    "fa": "Persian",
    "ms": "Malay",
    "cs": "Czech",
    "hu": "Hungarian",
    "sv": "Swedish",
    "tl": "Filipino",
    "da": "Danish",
    "el": "Greek",
    "fi": "Finnish",
    "no": "Norwegian",
    "bg": "Bulgarian",
    "hr": "Croatian",
    "sr": "Serbian",
    "sk": "Slovak",
    "sl": "Slovenian",
    "lt": "Lithuanian",
    "lv": "Latvian",
    "et": "Estonian",
    "ca": "Catalan",
    "bn": "Bengali",
    "ur": "Urdu",
    "ta": "Tamil",
}

_URL_LONG_LANG_WORDS = (
    ("english", "en"), ("japanese", "ja"), ("mongolian", "mn"), ("spanish", "es"),
    ("espanol", "es"), ("español", "es"), ("castellano", "es"), ("latino", "es"),
    ("french", "fr"), ("francais", "fr"), ("german", "de"),
    ("deutsch", "de"), ("russian", "ru"), ("portuguese", "pt"), ("portugues", "pt"),
    ("italian", "it"), ("italiano", "it"), ("korean", "ko"), ("chinese", "zh"),
    ("arabic", "ar"), ("vietnamese", "vi"), ("indonesian", "id"), ("turkish", "tr"),
    ("polish", "pl"), ("dutch", "nl"), ("ukrainian", "uk"), ("hindi", "hi"),
    ("thai", "th"), ("romanian", "ro"), ("hebrew", "he"), ("persian", "fa"),
    ("malay", "ms"), ("czech", "cs"), ("hungarian", "hu"), ("swedish", "sv"),
    ("filipino", "tl"), ("tagalog", "tl"), ("danish", "da"), ("greek", "el"),
    ("finnish", "fi"), ("norwegian", "no"), ("bulgarian", "bg"), ("croatian", "hr"),
    ("serbian", "sr"), ("slovak", "sk"), ("slovenian", "sl"), ("lithuanian", "lt"),
    ("latvian", "lv"), ("estonian", "et"), ("catalan", "ca"), ("bengali", "bn"),
    ("urdu", "ur"), ("tamil", "ta"),
)

_URL_SHORT_LANG_CODES = (
    "eng", "en", "jpn", "ja", "jp", "mon", "mn", "spa", "esp", "es", "fre", "fra", "fr",
    "ger", "deu", "de", "rus", "ru", "por", "pt", "ita", "it", "kor", "ko",
    "chi", "zho", "zh", "ara", "ar", "vie", "vi", "tha", "th", "tur", "tr",
    "pol", "pl", "ind", "nl", "nld", "dut", "ukr", "uk", "hin", "hi", "ron", "ro",
    "heb", "he", "fas", "fa", "msa", "ms", "ces", "cs", "hun", "hu", "swe", "sv",
    "dan", "da", "ell", "gre", "el", "fin", "fi", "nor", "nb", "nn", "bul", "bg",
    "hrv", "hr", "srp", "sr", "slk", "sk", "slv", "sl", "lit", "lt", "lav", "lv",
    "est", "et", "cat", "ca", "ben", "bn", "urd", "ur", "tam", "ta",
)

_LATIN_STOPWORDS = {
    "en": {
        "the", "you", "and", "that", "this", "what", "are", "for", "not", "have",
        "with", "your", "from", "they", "will", "would", "just", "was", "were",
        "been", "here", "there", "where", "who", "why", "how", "yes", "wait",
        "stop", "please", "sorry", "thank", "know", "like", "dont", "cant", "its",
    },
    "es": {
        "que", "los", "las", "una", "para", "por", "con", "pero", "como", "esta",
        "esto", "estoy", "eres", "donde", "cuando", "porque", "tambien", "gracias",
        "hola", "aqui", "nada", "todo", "muy", "bien", "quiero", "puedo", "tengo",
    },
    "fr": {
        "les", "des", "une", "est", "pas", "vous", "nous", "mais", "pour", "dans",
        "avec", "tout", "plus", "comme", "suis", "etre", "fait", "bien", "ici",
        "rien", "quoi", "oui", "non", "merci", "alors", "cest", "jai",
    },
    "de": {
        "und", "nicht", "ich", "das", "ist", "sie", "ein", "eine", "der", "die",
        "den", "dem", "wir", "ihr", "aber", "auch", "noch", "nur", "wie", "was",
        "wer", "hier", "doch", "schon", "oder", "wenn", "kann", "hast", "bist", "danke",
    },
    "pt": {
        "nao", "voce", "uma", "para", "com", "por", "mas", "como", "esta", "isso",
        "estou", "aqui", "tudo", "nada", "muito", "bem", "quero", "posso", "tenho",
        "obrigado", "tambem", "entao", "onde", "quando",
    },
    "it": {
        "che", "non", "per", "una", "sono", "con", "come", "tutto", "questo",
        "questa", "anche", "cosa", "dove", "quando", "perche", "grazie", "ciao",
        "bene", "niente", "sempre", "voglio", "posso", "siamo",
    },
    "id": {
        "yang", "dan", "tidak", "ini", "itu", "aku", "kamu", "kau", "kita", "kami",
        "dengan", "untuk", "dari", "akan", "bisa", "sudah", "tapi", "kalau",
        "kenapa", "apa", "siapa", "dimana", "terima", "kasih", "jangan", "lagi",
    },
}


def _match_lang_token(raw: str) -> str:
    txt = (raw or "").strip().lower()
    if not txt or txt in ("und", "unknown", "auto", "default", "subtitle", "subtitles", "cc", "forced"):
        return "und"
    # Direct exact code or BCP-47 prefix (e.g., en-US, ja_JP, pt-BR, zh-Hans)
    if txt in _LANG_CODE_MAP:
        return _LANG_CODE_MAP[txt]
    first = re.split(r"[-_\s(/\[\],]+", txt)[0]
    if first in _LANG_CODE_MAP:
        return _LANG_CODE_MAP[first]
    # Native script / multi-word names inside label (e.g. "English (CC)", "日本語", "Español (LatAm)")
    for k, v in _LANG_CODE_MAP.items():
        if len(k) >= 4 or any(ord(ch) > 127 for ch in k):
            if k in txt:
                return v
    # Check whole-word tokens in label (e.g. "Sub ENG", "JP Hard")
    for tok in re.findall(r"[a-z]{2,12}", txt):
        if tok in _LANG_CODE_MAP:
            return _LANG_CODE_MAP[tok]
    return "und"


def _detect_lang_from_url(url: str) -> str:
    if not url:
        return "und"
    try:
        pu = urlparse(url)
        path = unquote(pu.path or "").lower()
        query = unquote(pu.query or "").lower()
    except Exception:
        path = (url or "").lower()
        query = ""

    # 1. Explicit language query params (?lang=en, ?language=ja, ?sub=es)
    for m in re.finditer(r"(?:^|&)(?:lang|language|srclang|sublang|locale|sub)=([^&]+)", query):
        found = _match_lang_token(m.group(1))
        if found != "und":
            return found

    # 2. Full language words in path or query
    combined = f"{path}?{query}"
    for word, code in _URL_LONG_LANG_WORDS:
        if re.search(rf"(?:^|[/._\-?=&0-9]){re.escape(word)}(?:$|[/._\-?=&0-9])", combined):
            return code

    # 3. Short ISO codes in path / filename only (avoids false positives like ?id=12345)
    for code in _URL_SHORT_LANG_CODES:
        if re.search(rf"(?:^|[/._\-]){re.escape(code)}(?:$|[/._\-])", path):
            return _LANG_CODE_MAP[code]

    return "und"


def _detect_lang_from_text(srt_text: str) -> str:
    if not srt_text:
        return "und"
    # Strip SRT sequence numbers, timestamps, WEBVTT headers, HTML/ASS tags
    lines = []
    for ln in srt_text.splitlines():
        s = ln.strip()
        if not s or s.isdigit() or "-->" in s or s.upper().startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
            continue
        s = re.sub(r"<[^>]+>|\{[^}]+\}", " ", s)
        s = re.sub(r"\s+", " ", s).strip()
        if s:
            lines.append(s)
        if sum(len(x) for x in lines) >= 4000:
            break
    sample = " ".join(lines)
    if not sample:
        return "und"

    kana = len(re.findall(r"[\u3040-\u30FF]", sample))
    if kana >= 2:
        return "ja"
    if len(re.findall(r"[\uAC00-\uD7AF]", sample)) >= 3:
        return "ko"
    cyr = len(re.findall(r"[\u0400-\u04FF]", sample))
    if cyr >= 5:
        if re.search(r"[өүӨҮ]", sample):
            return "mn"
        return "ru"
    if len(re.findall(r"[\u0600-\u06FF]", sample)) >= 5:
        return "ar"
    if len(re.findall(r"[\u0E00-\u0E7F]", sample)) >= 5:
        return "th"
    if len(re.findall(r"[\u0900-\u097F]", sample)) >= 5:
        return "hi"
    if len(re.findall(r"[\u0590-\u05FF]", sample)) >= 5:
        return "he"
    cjk = len(re.findall(r"[\u4E00-\u9FFF]", sample))
    if cjk >= 5 and kana == 0:
        return "zh"

    latin_chars = len(re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿĀ-ž]", sample))
    if latin_chars < 6:
        return "und"

    # Unique diacritics for Latin-script languages
    if len(re.findall(r"[ăđơưĂĐƠƯảạằắẳẵặầấẩẫậẻẹềếểễệỉịỏọồốổỗộờớởỡợủụừứửữựỷỹỵ]", sample)) >= 2:
        return "vi"
    if len(re.findall(r"[ğışĞİŞ]", sample)) >= 2:
        return "tr"
    if len(re.findall(r"[ąćęłńśźżĄĆĘŁŃŚŹŻ]", sample)) >= 2:
        return "pl"

    # Strip common apostrophes and fold basic accents for stopword counting
    low = sample.lower()
    fold_map = str.maketrans("áàâäãéèêëíìîïóòôöõúùûüñçß", "aaaaaeeeeiiiiooooouuuuncs")
    words = re.findall(r"[a-z]{2,}", low.translate(fold_map))
    scores: dict[str, int] = {lang: 0 for lang in _LATIN_STOPWORDS}
    for w in words:
        for lang, sw in _LATIN_STOPWORDS.items():
            if w in sw:
                scores[lang] += 1

    if "¿" in sample or "¡" in sample or "ñ" in low:
        scores["es"] += 3
    if "ã" in low or "õ" in low:
        scores["pt"] += 3
    if "ß" in sample or "ü" in low or "ä" in low or "ö" in low:
        scores["de"] += 2
    if "œ" in low or "ç" in low:
        scores["fr"] += 2

    best_lang, best_score = max(scores.items(), key=lambda kv: (kv[1], 1 if kv[0] == "en" else 0))
    if best_score >= 2:
        return best_lang
    # Short pure-ASCII Latin text with no foreign markers -> English
    non_ascii_latin = len(re.findall(r"[À-ÖØ-öø-ÿĀ-ž]", sample))
    if non_ascii_latin == 0:
        return "en"
    return best_lang if best_score >= 1 else "und"


def detect_subtitle_language(
    label: str = "",
    url: str = "",
    srt_text: str = "",
    lang_code: str = "",
) -> str:
    """Detect normalized subtitle language code ('en', 'ja', 'es', 'ru', 'mn', ..., or 'und')."""
    for candidate in (lang_code, label):
        found = _match_lang_token(candidate)
        if found != "und":
            return found
    found_url = _detect_lang_from_url(url)
    if found_url != "und":
        return found_url
    return _detect_lang_from_text(srt_text)


def filter_subtitles_by_lang(
    items: list[dict],
    allowed_langs: Optional[set[str]],
    keep_und_if_none: bool = False,
) -> list[dict]:
    """
    Filter subtitle dicts (captured_subtitles or hls_subtitle_tracks) to allowed language codes.
    Annotates each returned copy with '_lang' (e.g. 'en', 'ja', 'und').
    """
    annotated: list[dict] = []
    for item in (items or []):
        d = dict(item)
        lang = detect_subtitle_language(
            label=d.get("label") or d.get("name") or "",
            url=d.get("url") or "",
            srt_text=d.get("srt_text") or "",
            lang_code=d.get("lang") or d.get("srclang") or "",
        )
        d["_lang"] = lang
        annotated.append(d)

    if not allowed_langs:
        return annotated

    matched = [d for d in annotated if d["_lang"] in allowed_langs]
    if not matched and keep_und_if_none:
        matched = [d for d in annotated if d["_lang"] == "und"]

    # Prefer requested primary language first, then larger cue count
    if allowed_langs and "es" in allowed_langs and "en" not in allowed_langs:
        order = {"es": 0, "en": 1, "ja": 2}
    else:
        order = {"en": 0, "ja": 1, "es": 2}
    matched.sort(key=lambda d: (order.get(d["_lang"], 9), -(d.get("cues_count") or 0)))
    return matched


def _guess_sub_label(url: str) -> str:
    lang = _detect_lang_from_url(url)
    if lang in _LANG_DISPLAY_NAMES:
        return _LANG_DISPLAY_NAMES[lang]
    stem = os.path.splitext(os.path.basename(urlparse(url).path))[0]
    return sanitize_filename(stem[:24], fallback="Subtitle") if stem else "Subtitle"


def _is_skippable_frame(fr) -> bool:
    """Return True for detached, blank, ad, or CAPTCHA iframes that should never be evaluated."""
    try:
        if fr.is_detached():
            return True
        u = (fr.url or "").strip().lower()
    except Exception:
        return True
    if not u or u.startswith(("about:", "javascript:", "chrome-extension:", "chrome:", "data:", "blob:")):
        return True
    if _is_likely_ad_url(u):
        return True
    if any(k in u for k in ("challenges.cloudflare", "turnstile", "recaptcha", "hcaptcha")):
        return True
    return False


_JUNK_XHR_TOKENS = (
    "/cdn-cgi/", "/wp-json/", "/wp-admin/", "/analytics", "/collect", "/beacon",
    "/heartbeat", "/telemetry", "/metrics", "/pixel", "/viewcount", "/pageview",
    "/track?", "/track/", "/tracker", "/tracking", "/ping?", "/ping/", "/events?",
    "socket.io", "sockjs", "eventsource", "histats", "statcounter", "mc.yandex",
    "sentry.io", "disqus.com", "google-analytics", "googletagmanager",
    "doubleclick", "googlesyndication", "facebook.com/tr", "popads", "exoclick",
    "juicyads", "tsyndicate", "trafficjunky", "adserver", "recaptcha", "turnstile",
)


def _is_junk_xhr_url(u: str) -> bool:
    ul = (u or "").lower()
    if not ul:
        return True
    if _is_likely_ad_url(ul):
        return True
    return any(tok in ul for tok in _JUNK_XHR_TOKENS)


class _BrowserMediaCollector:
    """Shared network + DOM sniffer for subtitle (.vtt/.srt/.ass) and video (.m3u8/.mp4) streams."""

    def __init__(
        self,
        initial_url: str,
        profile_dir: Optional[str] = None,
        allowed_sub_langs: Optional[set[str]] = None,
        on_found_cb: Optional[Callable[[dict], None]] = None,
        log_cb: Optional[Callable[[str], None]] = None,
    ):
        self.profile_dir = profile_dir
        self.allowed_sub_langs = set(allowed_sub_langs) if allowed_sub_langs else None
        self.on_found = on_found_cb or (lambda _d: None)
        self.log = log_cb or (lambda _m: None)
        self.lock = threading.Lock()

        self.captured_subs: list[dict] = []
        self.seen_sub_urls: set[str] = set()
        self.seen_sub_hashes: set[int] = set()
        self.sub_frame_urls: set[str] = set()
        self.skipped_sub_count: int = 0
        self._logged_skip_notice: bool = False

        self.captured_hls: list[dict] = []
        self.seen_hls_urls: set[str] = set()

        self.captured_mp4: list[dict] = []
        self.seen_mp4_urls: set[str] = set()
        self.seen_probed_media_urls: set[str] = set()

        # Non-blocking queues filled by Playwright callbacks and drained on the main sniff loop
        self._pending_finished: list[dict] = []
        self._pending_probe_urls: list[tuple[str, str, str]] = []
        self._queued_finished_urls: set[str] = set()

        self.last_page_title = ""
        self.last_page_url = initial_url
        self.last_poster_url = ""
        self.player_video_duration: float = 0.0
        self._logged_dur_mismatch: bool = False

    @staticmethod
    def extract_req_headers(resp) -> dict[str, str]:
        out: dict[str, str] = {"User-Agent": USER_AGENT}
        try:
            rh = resp.request.headers or {}
            for k, v in rh.items():
                if k.lower() in ("referer", "origin", "cookie", "user-agent", "authorization"):
                    out[k] = v
        except Exception:
            pass
        return out

    def _is_sub_allowed(self, label: str = "", url: str = "", srt_text: str = "", lang_code: str = "", allow_und: bool = False) -> bool:
        if not self.allowed_sub_langs:
            return True
        det = detect_subtitle_language(label=label, url=url, srt_text=srt_text, lang_code=lang_code)
        if det in self.allowed_sub_langs:
            return True
        if allow_und and det == "und":
            return True
        return False

    def _subtitle_expected_duration(self) -> float:
        dur = 0.0
        for s in self.captured_subs:
            txt = s.get("srt_text") or ""
            if txt:
                cues_tmp = parse_srt_text(txt)
                if cues_tmp:
                    dur = max(dur, cues_tmp[-1].end)
        return dur

    def _resolve_master_hls_duration(self, master_url: str, body: str, headers: dict[str, str]) -> float:
        lines = [ln.strip() for ln in (body or "").splitlines() if ln.strip()]
        child_urls: list[str] = []
        for idx, ln in enumerate(lines):
            if ln.startswith("#EXT-X-STREAM-INF:"):
                nu = next((urljoin(master_url, l) for l in lines[idx + 1:] if not l.startswith("#")), "")
                if nu:
                    child_urls.append(nu)
        # First check already-captured media playlists
        for m in self.captured_hls:
            if not m.get("is_master") and m.get("duration", 0) > 0 and m.get("url") in child_urls:
                return float(m["duration"])
        # Otherwise probe the first child media playlist quickly
        if child_urls:
            try:
                req_h = _build_request_headers(child_urls[0], extra_headers=headers, profile_dir=self.profile_dir)
                r = httpx.get(child_urls[0], headers=req_h, timeout=5.0, follow_redirects=True)
                if r.status_code == 200 and "#EXTM3U" in r.text:
                    return sum(float(m) for m in re.findall(r"#EXTINF:([0-9.]+)", r.text))
            except Exception:
                pass
        return 0.0

    def _has_any_subtitles(self) -> bool:
        if self.captured_subs:
            return True
        for h in self.captured_hls:
            if "#EXT-X-MEDIA:TYPE=SUBTITLES" in (h.get("text") or "").upper():
                return True
        return False

    def _is_duration_match(self, hd: float) -> bool:
        """Check whether an HLS duration (sec) matches the page's live <video>.duration or subtitle timeline."""
        if hd <= 0.0:
            return True
        if self.player_video_duration >= 60.0:
            tol = max(25.0, self.player_video_duration * 0.04)
            return abs(hd - self.player_video_duration) <= tol
        expected = self._subtitle_expected_duration()
        if expected >= 300.0:
            return (expected * 0.45) <= hd <= (expected * 1.35)
        return True

    def _has_matching_episode_video(self) -> bool:
        expected = self._subtitle_expected_duration()
        for h in self.captured_hls:
            hd = float(h.get("duration") or 0.0)
            from_sub = bool(h.get("frame_url") and h.get("frame_url") in self.sub_frame_urls)
            if self.player_video_duration >= 60.0:
                if hd > 0.0 and self._is_duration_match(hd):
                    return True
                continue
            if expected >= 300.0:
                if hd > 0.0 and self._is_duration_match(hd):
                    return True
                if hd <= 0.0 and from_sub:
                    return True
            else:
                return True
        for mp in self.captured_mp4:
            sz = int(mp.get("size_bytes") or 0)
            from_sub = bool(mp.get("frame_url") and mp.get("frame_url") in self.sub_frame_urls)
            if expected >= 300.0:
                if from_sub and (sz == 0 or sz >= 15_000_000):
                    return True
                if sz >= 60_000_000:
                    return True
            else:
                return True
        return False

    def _register_hls(
        self,
        url: str,
        body: str,
        headers: dict[str, str],
        source_tag: str = "",
        frame_url: str = "",
    ) -> bool:
        if "#EXTM3U" not in body:
            return False
        if ".vtt" in body.lower() and "#EXT-X-STREAM-INF" not in body:
            return False
        dur = sum(float(m) for m in re.findall(r"#EXTINF:([0-9.]+)", body))
        is_master = "#EXT-X-STREAM-INF:" in body
        if not is_master and dur < 15.0:
            return False
        if is_master and dur <= 0.0:
            dur = self._resolve_master_hls_duration(url, body, headers)
        with self.lock:
            if url in self.seen_hls_urls:
                return False
            self.seen_hls_urls.add(url)
            item = {
                "url": url,
                "text": body,
                "is_master": is_master,
                "duration": dur,
                "headers": headers,
                "frame_url": frame_url or "",
            }
            self.captured_hls.append(item)
            # Back-fill duration on any parent master playlist referencing this media playlist
            if not is_master and dur > 0:
                for prev in self.captured_hls:
                    if prev.get("is_master") and (prev.get("duration") or 0) <= 0:
                        if os.path.basename(urlparse(url).path) in (prev.get("text") or ""):
                            prev["duration"] = dur
        dur_tag = f" ({format_duration(dur)})" if dur > 0 else ""
        kind_txt = f"Master HLS{dur_tag}" if is_master else f"HLS ({format_duration(dur)})"
        prefix = f"{source_tag} " if source_tag else ""
        if dur > 0 and self.player_video_duration >= 60.0 and not self._is_duration_match(dur):
            if not self._logged_dur_mismatch:
                self._logged_dur_mismatch = True
                self.log(
                    f"⚠️ Баригдсан урсгал ({format_duration(dur)}) энэ ангийн видеотой "
                    f"({format_duration(self.player_video_duration)}) зөрж байна — зөв урсгал хайж байна..."
                )
        else:
            self.log(f"✅ {prefix}Видео урсгал барилаа: {kind_txt}")
        self.on_found({"kind": "video", "item": item})
        return True

    def _register_mp4(
        self,
        url: str,
        size_bytes: int,
        ext: str,
        headers: dict[str, str],
        source_tag: str = "",
        frame_url: str = "",
    ) -> bool:
        with self.lock:
            if url in self.seen_mp4_urls:
                return False
            self.seen_mp4_urls.add(url)
            item = {
                "url": url,
                "size_bytes": size_bytes,
                "ext": ext or ".mp4",
                "headers": headers,
                "frame_url": frame_url or "",
            }
            self.captured_mp4.append(item)
        sz_txt = f"{size_bytes / (1024 * 1024):.1f} MB" if size_bytes > 0 else "Stream"
        prefix = f"{source_tag} " if source_tag else ""
        self.log(f"✅ {prefix}Шууд видео файл барилаа: {sz_txt}")
        self.on_found({"kind": "video", "item": item})
        return True

    def on_response(self, resp) -> None:
        """Non-blocking header-only response hook (NEVER calls resp.text() or httpx inside callback!)."""
        try:
            u = resp.url
            if not u.startswith(("http://", "https://")) or _is_likely_ad_url(u):
                return
            status = resp.status
            if status not in (200, 206):
                return
            frame_url = ""
            try:
                frame_url = (resp.frame.url or "").strip()
            except Exception:
                frame_url = ""
            if frame_url and _is_likely_ad_url(frame_url):
                return
            ct = (resp.headers.get("content-type") or "").lower()
            path_low = (urlparse(u).path or "").lower()
            u_low = u.lower()
            try:
                clen = int(resp.headers.get("content-length") or 0)
            except Exception:
                clen = 0
            req_type = ""
            try:
                req_type = (resp.request.resource_type or "").lower()
            except Exception:
                pass

            # Direct MP4/MKV/WEBM video stream detection (header-only, zero body read!)
            is_audio = ct.startswith("audio/") or path_low.endswith((".mp3", ".aac", ".m4a", ".ogg", ".wav"))
            is_video_ct = (
                ct.startswith("video/")
                or any(path_low.endswith(ext) for ext in (".mp4", ".webm", ".mkv"))
                or (req_type == "media" and not is_audio)
            )
            if is_video_ct and u not in self.seen_mp4_urls:
                cr = resp.headers.get("content-range", "")
                m_tot = re.search(r"/(\d+)$", cr)
                total_sz = int(m_tot.group(1)) if m_tot else clen
                is_preview = any(k in u_low for k in ("preview", "thumb", "teaser", "trailer", "sprite"))
                if total_sz >= 2_000_000 or (total_sz == 0 and ct.startswith("video/") and not is_preview):
                    ext = os.path.splitext(path_low)[1]
                    if ext not in (".mp4", ".webm", ".mkv"):
                        ext = ".webm" if "webm" in ct else ".mp4"
                    self._register_mp4(u, total_sz, ext, self.extract_req_headers(resp), frame_url=frame_url)
        except Exception:
            pass

    def on_request_finished(self, req) -> None:
        """Non-blocking finished-request hook: queues small completed subtitle/HLS/JSON responses safely."""
        try:
            if req.failure is not None:
                return
            resp = req.response()
            if resp is None or resp.status not in (200, 206):
                return
            u = resp.url
            if not u.startswith(("http://", "https://")) or _is_likely_ad_url(u):
                return
            ct = (resp.headers.get("content-type") or "").lower()
            path_low = (urlparse(u).path or "").lower()
            u_low = u.lower()
            is_explicit_sub_or_hls = (
                any(path_low.endswith(ext) for ext in (".vtt", ".srt", ".ass", ".ssa", ".m3u8"))
                or any(k in ct for k in ("text/vtt", "subrip", "x-ssa", "x-ass", "ttml", "mpegurl"))
            )
            if not is_explicit_sub_or_hls and _is_junk_xhr_url(u):
                return
            frame_url = ""
            try:
                frame_url = (resp.frame.url or "").strip()
            except Exception:
                frame_url = ""
            if frame_url and _is_likely_ad_url(frame_url):
                return
            if "event-stream" in ct or "multipart/" in ct:
                return
            try:
                clen = int(resp.headers.get("content-length") or 0)
            except Exception:
                clen = 0
            if clen > 2_500_000:
                return
            req_type = (req.resource_type or "").lower()

            # 1. Subtitle response candidate
            maybe_sub = (
                any(path_low.endswith(ext) for ext in (".vtt", ".srt", ".ass", ".ssa"))
                or any(k in ct for k in ("text/vtt", "subrip", "x-ssa", "x-ass", "ttml"))
                or (
                    any(k in u_low for k in (".vtt", ".srt", ".ass", "subtitle", "captions", "/sub/", "/subs/", "/tracks/"))
                    and not any(x in ct for x in ("image/", "video/", "audio/", "javascript", "css", "font", "html"))
                    and clen < 2_500_000
                )
            )
            if maybe_sub and u not in self.seen_sub_urls:
                if not self._is_sub_allowed(url=u, allow_und=True):
                    with self.lock:
                        self.seen_sub_urls.add(u)
                        self.skipped_sub_count += 1
                    return
                kind = "sub"
            else:
                # 2. HLS (.m3u8 or obfuscated #EXTM3U manifest on xhr/fetch, e.g. .txt)
                is_asset_ext = path_low.endswith((
                    ".ts", ".m4s", ".mp4", ".webm", ".mkv", ".svg", ".css", ".js",
                    ".woff", ".woff2", ".ico", ".html", ".htm", ".vtt", ".srt", ".ass", ".ssa",
                    ".mp3", ".aac", ".m4a", ".png", ".jpg", ".jpeg", ".webp", ".gif",
                ))
                maybe_hls = (
                    ".m3u8" in u_low
                    or "mpegurl" in ct
                    or "/hls/" in u_low
                    or (
                        not is_asset_ext
                        and req_type in ("xhr", "fetch")
                        and (clen == 0 or clen < 512_000)
                        and not any(x in ct for x in ("image/", "video/", "audio/", "javascript", "css", "font", "html", "json"))
                        and (
                            clen > 0
                            or path_low.endswith(".txt")
                            or any(k in u_low for k in ("master", "playlist", "manifest", "index", "stream", "video", "media"))
                        )
                    )
                )
                if maybe_hls and u not in self.seen_hls_urls:
                    kind = "hls"
                elif (
                    req_type in ("xhr", "fetch")
                    and ("json" in ct or path_low.endswith(".json"))
                    and (clen == 0 or clen < 250_000)
                    and not self._has_matching_episode_video()
                ):
                    kind = "json"
                else:
                    return

            with self.lock:
                if u in self._queued_finished_urls or len(self._pending_finished) >= 60:
                    return
                self._queued_finished_urls.add(u)
                self._pending_finished.append({
                    "kind": kind,
                    "resp": resp,
                    "url": u,
                    "frame_url": frame_url,
                    "headers": self.extract_req_headers(resp),
                })
        except Exception:
            pass

    def drain_pending(
        self,
        cancel_event: Optional[threading.Event] = None,
        deadline: Optional[float] = None,
    ) -> None:
        """Process queued completed responses safely outside Playwright's event dispatcher."""
        with self.lock:
            items = list(self._pending_finished)
            self._pending_finished.clear()

        for it in items:
            check_cancel(cancel_event)
            if deadline is not None and time.monotonic() > deadline:
                break
            u = it["url"]
            kind = it["kind"]
            resp = it["resp"]
            frame_url = it["frame_url"]
            headers = it["headers"]

            if kind == "json" and self._has_matching_episode_video():
                continue
            try:
                body = resp.text()
            except Exception:
                continue
            if not body:
                continue

            if kind == "sub":
                if "#xywh=" in body[:2000] or ".jpg" in body[:1200] or ".webp" in body[:1200]:
                    continue
                if "#EXTM3U" in body and ".vtt" in body.lower():
                    with self.lock:
                        if u in self.seen_sub_urls:
                            continue
                        self.seen_sub_urls.add(u)
                        item = {
                            "url": u,
                            "label": _guess_sub_label(u),
                            "format": "hls-vtt",
                            "cues_count": body.lower().count(".vtt"),
                            "srt_text": "",
                            "is_hls_vtt": True,
                            "headers": headers,
                        }
                        self.captured_subs.append(item)
                    self.log(f"✅ Бэлэн HLS хадмал барилаа: {item['label']} ({os.path.basename(urlparse(u).path)})")
                    self.on_found({"kind": "subtitle", "item": item})
                    continue

                cues, fmt = parse_any_subtitle_text(body)
                if len(cues) >= 1:
                    srt_text = format_cues_to_srt(cues)
                    if not self._is_sub_allowed(url=u, srt_text=srt_text, allow_und=True):
                        with self.lock:
                            self.seen_sub_urls.add(u)
                            self.skipped_sub_count += 1
                        continue
                    h_val = hash(srt_text[:2000])
                    with self.lock:
                        if h_val in self.seen_sub_hashes or u in self.seen_sub_urls:
                            self.seen_sub_urls.add(u)
                            continue
                        self.seen_sub_urls.add(u)
                        self.seen_sub_hashes.add(h_val)
                        det_lc = detect_subtitle_language(url=u, srt_text=srt_text)
                        lbl = _guess_sub_label(u)
                        if lbl == "Subtitle" and det_lc in _LANG_DISPLAY_NAMES:
                            lbl = _LANG_DISPLAY_NAMES[det_lc]
                        item = {
                            "url": u,
                            "label": lbl,
                            "lang": det_lc if det_lc != "und" else "",
                            "format": fmt,
                            "cues_count": len(cues),
                            "srt_text": srt_text,
                            "is_hls_vtt": False,
                            "headers": headers,
                        }
                        self.captured_subs.append(item)
                    self.log(f"✅ Бэлэн хадмал барилаа ({fmt.upper()}): {item['label']} — {len(cues)} мөр!")
                    self.on_found({"kind": "subtitle", "item": item})
            elif kind == "hls":
                if body.lstrip().startswith("#EXTM3U"):
                    self._register_hls(u, body, headers, frame_url=frame_url)
            elif kind == "json":
                if any(tok in body for tok in (".m3u8", ".mp4", ".webm", "\\/hls\\/", "/hls/")):
                    unescaped = body.replace("\\/", "/")
                    ref_hdr = headers.get("referer") or headers.get("Referer") or frame_url or u
                    for m_u in re.findall(
                        r'https?://[^\s"\'<>\\]+?(?:\.m3u8|\.mp4|\.webm|/hls/[^\s"\'<>\\]+)(?:\?[^\s"\'<>\\]*)?',
                        unescaped,
                        flags=re.I,
                    ):
                        with self.lock:
                            if len(self._pending_probe_urls) < 16:
                                self._pending_probe_urls.append((m_u, ref_hdr, frame_url))

        with self.lock:
            probe_items = list(self._pending_probe_urls)
            self._pending_probe_urls.clear()

        for m_u, ref_hdr, fr_u in probe_items:
            check_cancel(cancel_event)
            if self._has_matching_episode_video():
                break
            if deadline is not None and time.monotonic() > deadline:
                break
            self._probe_and_add_video_url(
                m_u, ref_hdr, frame_url=fr_u, cancel_event=cancel_event, deadline=deadline
            )

    def _probe_and_add_video_url(
        self,
        url: str,
        referer: str,
        frame=None,
        frame_url: str = "",
        cancel_event: Optional[threading.Event] = None,
        deadline: Optional[float] = None,
    ) -> bool:
        """Probe a candidate HLS/MP4 URL discovered in DOM, player API, performance entries, or inline scripts."""
        check_cancel(cancel_event)
        if deadline is not None and time.monotonic() > deadline:
            return False
        u = (url or "").strip()
        if not u or not u.startswith(("http://", "https://")) or _is_junk_xhr_url(u):
            return False
        u_low = u.lower()
        path_low = (urlparse(u).path or "").lower()
        if path_low.endswith((
            ".vtt", ".srt", ".ass", ".ssa", ".jpg", ".jpeg", ".png", ".webp", ".gif",
            ".svg", ".css", ".js", ".woff", ".woff2", ".ico", ".ts", ".m4s", ".mp3", ".aac",
        )):
            return False
        if any(k in u_low for k in ("preview", "thumb", "teaser", "trailer", "sprite", "doubleclick", "googlesyndication")):
            return False
        with self.lock:
            if u in self.seen_probed_media_urls or u in self.seen_hls_urls or u in self.seen_mp4_urls:
                return False
            self.seen_probed_media_urls.add(u)

        req_h = _build_request_headers(u, referer=referer, profile_dir=self.profile_dir)
        try:
            rp = urlparse(referer or self.last_page_url)
            if rp.scheme and rp.netloc:
                req_h.setdefault("Origin", f"{rp.scheme}://{rp.netloc}")
        except Exception:
            pass

        eff_frame_url = frame_url or referer or ""
        try:
            probe_h = dict(req_h)
            probe_h["Range"] = "bytes=0-65535"
            with httpx.Client(
                headers=probe_h, timeout=httpx.Timeout(4.5, connect=3.0), follow_redirects=True
            ) as client:
                with client.stream("GET", u) as r:
                    if r.status_code not in (200, 206):
                        raise RuntimeError(f"HTTP {r.status_code}")
                    ct = (r.headers.get("content-type") or "").lower()
                    cr = r.headers.get("content-range", "")
                    m_tot = re.search(r"/(\d+)$", cr)
                    try:
                        clen = int(r.headers.get("content-length") or 0)
                    except Exception:
                        clen = 0
                    total_sz = int(m_tot.group(1)) if m_tot else clen
                    final_u = str(r.url)
                    final_path = (urlparse(final_u).path or "").lower()

                    if ct.startswith("video/") or (
                        final_path.endswith((".mp4", ".webm", ".mkv"))
                        and not any(k in ct for k in ("html", "text/", "json"))
                    ):
                        if total_sz >= 2_000_000 or (total_sz == 0 and ct.startswith("video/")):
                            ext = os.path.splitext(final_path)[1]
                            if ext not in (".mp4", ".webm", ".mkv"):
                                ext = ".webm" if "webm" in ct else ".mp4"
                            return self._register_mp4(final_u, total_sz, ext, req_h, source_tag="DOM/Player", frame_url=eff_frame_url)
                        return False

                    if any(k in ct for k in ("image/", "audio/", "font", "css", "javascript", "html", "event-stream")):
                        return False

                    chunks = []
                    got_bytes = 0
                    for ch in r.iter_bytes(chunk_size=16384):
                        check_cancel(cancel_event)
                        chunks.append(ch)
                        got_bytes += len(ch)
                        if got_bytes >= 131072:
                            break
                    head_txt = b"".join(chunks).decode("utf-8", errors="replace")

            if head_txt.lstrip().startswith("#EXTM3U"):
                full_body = head_txt
                if r.status_code == 206 or got_bytes >= 131072:
                    try:
                        r_full = httpx.get(
                            final_u, headers=req_h, timeout=httpx.Timeout(6.0, connect=3.0), follow_redirects=True
                        )
                        if r_full.status_code == 200 and "#EXTM3U" in r_full.text:
                            full_body = r_full.text
                    except Exception:
                        pass
                return self._register_hls(final_u, full_body, req_h, source_tag="DOM/Player", frame_url=eff_frame_url)
        except TaskCancelled:
            raise
        except Exception:
            # Fallback: fetch manifest using Chrome's own network stack with a strict 4s JS AbortController timeout
            if (
                frame is not None
                and not _is_skippable_frame(frame)
                and not path_low.endswith((".mp4", ".webm", ".mkv"))
                and (deadline is None or time.monotonic() <= deadline)
            ):
                try:
                    txt = frame.evaluate(
                        """async (u) => {
                            const ctrl = new AbortController();
                            const timer = setTimeout(() => ctrl.abort(), 3800);
                            try {
                                const work = (async () => {
                                    const r = await fetch(u, {credentials: 'include', signal: ctrl.signal});
                                    if (!r.ok) return '';
                                    const ct = (r.headers.get('content-type') || '').toLowerCase();
                                    if (ct.startsWith('video/') || ct.startsWith('image/') || ct.startsWith('audio/') || ct.includes('event-stream')) return '';
                                    const cl = parseInt(r.headers.get('content-length') || '0', 10);
                                    if (cl > 1000000) return '';
                                    const t = await r.text();
                                    return t.slice(0, 260000);
                                })();
                                const guard = new Promise(res => setTimeout(() => res(''), 4200));
                                return await Promise.race([work, guard]);
                            } catch (e) {
                                return '';
                            } finally {
                                clearTimeout(timer);
                            }
                        }""",
                        u,
                    )
                    if isinstance(txt, str) and txt.lstrip().startswith("#EXTM3U"):
                        return self._register_hls(u, txt, req_h, source_tag="ChromeFetch", frame_url=eff_frame_url)
                except Exception:
                    pass
        return False

    def scan_dom_media(
        self,
        pages: list,
        cancel_event: Optional[threading.Event] = None,
        deadline: Optional[float] = None,
    ) -> None:
        """Inspect <video>, <source>, JWPlayer/Video.js/Hls.js APIs, performance resources, and player scripts for video URLs."""
        if self._has_matching_episode_video():
            return
        for pg in pages:
            check_cancel(cancel_event)
            if deadline is not None and time.monotonic() > deadline:
                return
            try:
                if pg.is_closed():
                    continue
                # Prioritize frames that own <track> subtitles (the main episode player iframe!)
                frames_sorted = sorted(
                    list(pg.frames),
                    key=lambda f: (0 if (f.url or "") in self.sub_frame_urls else 1),
                )
                for fr in frames_sorted:
                    check_cancel(cancel_event)
                    if self._has_matching_episode_video():
                        return
                    if deadline is not None and time.monotonic() > deadline:
                        return
                    if _is_skippable_frame(fr):
                        continue
                    try:
                        scan_res = fr.evaluate(
                            r"""() => {
                                const items = [];
                                const seen = new Set();
                                let maxVideoDur = 0;
                                const add = (u, tier) => {
                                    if (typeof u !== 'string') return;
                                    const s = u.trim();
                                    if (!s || s.startsWith('blob:') || s.startsWith('data:')) return;
                                    if (seen.has(s)) return;
                                    seen.add(s);
                                    items.push([tier, s]);
                                };
                                // 1. HTML5 <video> and <source> (+ capture real live <video>.duration for mismatch guard!)
                                document.querySelectorAll('video').forEach(v => {
                                    try {
                                        if (typeof v.duration === 'number' && isFinite(v.duration) && v.duration > maxVideoDur) {
                                            maxVideoDur = v.duration;
                                        }
                                    } catch (e) {}
                                    add(v.currentSrc, 0);
                                    add(v.src, 0);
                                    v.querySelectorAll('source').forEach(s => add(s.src, 0));
                                });
                                document.querySelectorAll('source[src]').forEach(s => add(s.src, 0));

                                // 2. JWPlayer API (Tier 0 - active player state)
                                if (typeof window.jwplayer === 'function') {
                                    try {
                                        const jw = window.jwplayer();
                                        if (jw && typeof jw.getDuration === 'function') {
                                            const jd = Number(jw.getDuration());
                                            if (isFinite(jd) && jd > maxVideoDur) maxVideoDur = jd;
                                        }
                                        const item = jw && typeof jw.getPlaylistItem === 'function' ? jw.getPlaylistItem() : null;
                                        if (item) {
                                            add(item.file, 0);
                                            if (Array.isArray(item.sources)) item.sources.forEach(s => add(s && (s.file || s.src), 0));
                                        }
                                        const cfg = jw && typeof jw.getConfig === 'function' ? jw.getConfig() : null;
                                        if (cfg) {
                                            add(cfg.file, 0);
                                            if (Array.isArray(cfg.sources)) cfg.sources.forEach(s => add(s && (s.file || s.src), 0));
                                            if (Array.isArray(cfg.playlist)) {
                                                cfg.playlist.forEach(p => {
                                                    if (!p) return;
                                                    add(p.file, 0);
                                                    if (Array.isArray(p.sources)) p.sources.forEach(s => add(s && (s.file || s.src), 0));
                                                });
                                            }
                                        }
                                    } catch (e) {}
                                }

                                // 3. Video.js / Plyr / ArtPlayer / Hls.js globals (Tier 0)
                                try {
                                    if (window.videojs && typeof window.videojs.getAllPlayers === 'function') {
                                        window.videojs.getAllPlayers().forEach(p => {
                                            if (typeof p.duration === 'function') {
                                                const vd = Number(p.duration());
                                                if (isFinite(vd) && vd > maxVideoDur) maxVideoDur = vd;
                                            }
                                            if (typeof p.currentSrc === 'function') add(p.currentSrc(), 0);
                                            if (typeof p.currentSources === 'function') {
                                                (p.currentSources() || []).forEach(s => add(s && s.src, 0));
                                            }
                                        });
                                    }
                                } catch (e) {}
                                try {
                                    ['hls', 'player', 'plyr', 'art', 'dp', 'playerInstance'].forEach(k => {
                                        const obj = window[k];
                                        if (!obj || typeof obj !== 'object') return;
                                        if (typeof obj.duration === 'number' && isFinite(obj.duration) && obj.duration > maxVideoDur) {
                                            maxVideoDur = obj.duration;
                                        }
                                        add(obj.url, 0);
                                        add(obj.src, 0);
                                        add(obj.source, 0);
                                        if (obj.media) add(obj.media.currentSrc || obj.media.src, 0);
                                        if (obj.video) add(obj.video.currentSrc || obj.video.src, 0);
                                    });
                                } catch (e) {}

                                // 4. Performance Resource Timing entries in REVERSE order (NEWEST FIRST so stale SPA/previous-episode manifests never win!)
                                try {
                                    if (window.performance && typeof performance.getEntriesByType === 'function') {
                                        const junkRe = /(?:\/cdn-cgi\/|\/wp-json\/|\/wp-admin\/|analytics|collect|beacon|heartbeat|telemetry|pixel|track(?:er|ing)?\b|histats|statcounter|disqus|sentry|doubleclick|googlesyndication|googletagmanager|popads|exoclick|juicyads|tsyndicate|trafficjunky|adserver|recaptcha|turnstile|socket\.io)/i;
                                        const entries = performance.getEntriesByType('resource') || [];
                                        for (let i = entries.length - 1; i >= 0; i--) {
                                            const e = entries[i];
                                            const n = (e && e.name) ? String(e.name) : '';
                                            const nl = n.toLowerCase();
                                            if (!nl || junkRe.test(nl)) continue;
                                            const itype = (e && e.initiatorType) ? String(e.initiatorType).toLowerCase() : '';
                                            const skipExt = /\.(?:ts|m4s|vtt|srt|ass|js|css|svg|woff2?|ico|png|jpe?g|webp|gif)(?:\?|$)/i.test(nl);
                                            if (
                                                nl.includes('.m3u8') || nl.includes('/hls/') ||
                                                nl.includes('master.') || nl.includes('playlist') ||
                                                nl.includes('manifest') || nl.includes('.mp4') ||
                                                nl.includes('.webm') || nl.includes('.mkv') ||
                                                itype === 'video' ||
                                                ((itype === 'xmlhttprequest' || itype === 'fetch') && !skipExt)
                                            ) {
                                                add(n, 1);
                                            }
                                        }
                                    }
                                } catch (e) {}

                                // 5. Inline <script> player configs (Tier 2 - fallback only)
                                try {
                                    const reMedia = /https?:\/\/[^\s"'<>\\]+?(?:\.m3u8|\.mp4|\.webm|\/hls\/[^\s"'<>\\]+)(?:\?[^\s"'<>\\]*)?/gi;
                                    const reFile = /\b(?:file|src|source|hlsUrl|videoUrl)\s*[:=]\s*["'](https?:\/\/[^"'\s<>]+)["']/gi;
                                    document.querySelectorAll('script:not([src])').forEach(sc => {
                                        const txt = (sc.textContent || '').replace(/\\\//g, '/');
                                        if (!txt || txt.length > 300000) return;
                                        let m;
                                        while ((m = reMedia.exec(txt)) !== null) add(m[0], 2);
                                        while ((m = reFile.exec(txt)) !== null) add(m[1], 2);
                                    });
                                } catch (e) {}

                                return { items, maxVideoDur };
                            }"""
                        )
                        if isinstance(scan_res, dict):
                            v_dur = float(scan_res.get("maxVideoDur") or 0.0)
                            if v_dur >= 30.0:
                                in_sub_fr = (fr.url or "") in self.sub_frame_urls
                                if in_sub_fr or self.player_video_duration < 30.0:
                                    self.player_video_duration = v_dur
                            candidates = scan_res.get("items") or []
                        else:
                            candidates = []
                        fr_ref = fr.url or self.last_page_url
                        def _cand_prio(pair) -> tuple[int, int]:
                            tier, u_str = pair[0], pair[1]
                            ul = u_str.lower()
                            if ".m3u8" in ul or "/hls/" in ul:
                                ep = 0
                            elif ".mp4" in ul or ".webm" in ul or ".mkv" in ul:
                                ep = 1
                            elif any(k in ul for k in ("master", "playlist", "manifest", "stream", ".txt")):
                                ep = 2
                            else:
                                ep = 3
                            return (int(tier), ep)
                        sorted_cands = sorted(candidates, key=_cand_prio)
                        probed = 0
                        for _tier, raw_u in sorted_cands:
                            check_cancel(cancel_event)
                            if self._has_matching_episode_video():
                                return
                            if deadline is not None and time.monotonic() > deadline:
                                return
                            if probed >= 10:
                                break
                            vu = urljoin(fr_ref, raw_u)
                            if _is_junk_xhr_url(vu):
                                continue
                            if vu in self.seen_probed_media_urls or vu in self.seen_hls_urls or vu in self.seen_mp4_urls:
                                continue
                            probed += 1
                            self._probe_and_add_video_url(
                                vu, fr_ref, frame=fr, frame_url=fr.url or "",
                                cancel_event=cancel_event, deadline=deadline,
                            )
                    except TaskCancelled:
                        raise
                    except Exception:
                        pass
            except TaskCancelled:
                raise
            except Exception:
                pass

    def scan_dom_tracks(
        self,
        pages: list,
        cancel_event: Optional[threading.Event] = None,
        deadline: Optional[float] = None,
    ) -> None:
        """Inspect <track[src]>, video.textTracks, and jwplayer captions across frames (pre-filtered by allowed_sub_langs)."""
        skipped_now = 0
        for pg in pages:
            check_cancel(cancel_event)
            if deadline is not None and time.monotonic() > deadline:
                break
            try:
                if pg.is_closed():
                    continue
                for fr in pg.frames:
                    check_cancel(cancel_event)
                    if deadline is not None and time.monotonic() > deadline:
                        break
                    if _is_skippable_frame(fr):
                        continue
                    try:
                        tracks = fr.evaluate(
                            r"""() => {
                                const out = [];
                                const seen = new Set();
                                const pushTrack = (src, label, lang) => {
                                    const s = (typeof src === 'string') ? src.trim() : '';
                                    if (!s || s.startsWith('blob:') || s.startsWith('data:')) return;
                                    const sl = s.toLowerCase();
                                    if (/(?:thumb|sprite|preview|storyboard|bif)(?:[._/-]|$)/i.test(sl)) return;
                                    if (seen.has(s)) return;
                                    seen.add(s);
                                    out.push({src: s, label: label || lang || 'Subtitle', lang: lang || ''});
                                };
                                // 1. HTML5 <track[src]>
                                document.querySelectorAll('track[src]').forEach(t => {
                                    if (t.src) pushTrack(t.src, t.label || t.srclang, t.srclang);
                                });
                                // 2. video.textTracks
                                document.querySelectorAll('video').forEach(v => {
                                    if (v.textTracks) {
                                        for (let i = 0; i < v.textTracks.length; i++) {
                                            const tt = v.textTracks[i];
                                            if (tt.id && tt.id.startsWith('http')) {
                                                pushTrack(tt.id, tt.label || tt.language, tt.language);
                                            }
                                        }
                                    }
                                });
                                // 3. JWPlayer tracks
                                if (typeof window.jwplayer === 'function') {
                                    try {
                                        const jw = window.jwplayer();
                                        const item = jw && typeof jw.getPlaylistItem === 'function' ? jw.getPlaylistItem() : null;
                                        if (item && Array.isArray(item.tracks)) {
                                            item.tracks.forEach(t => {
                                                if (t && t.file && (!t.kind || t.kind === 'captions' || t.kind === 'subtitles')) {
                                                    pushTrack(t.file, t.label || t.language, t.language || t.lang);
                                                }
                                            });
                                        }
                                        const cfg = jw && typeof jw.getConfig === 'function' ? jw.getConfig() : null;
                                        if (cfg && Array.isArray(cfg.tracks)) {
                                            cfg.tracks.forEach(t => {
                                                if (t && t.file && (!t.kind || t.kind === 'captions' || t.kind === 'subtitles')) {
                                                    pushTrack(t.file, t.label || t.language, t.language || t.lang);
                                                }
                                            });
                                        }
                                    } catch (e) {}
                                }
                                // 4. Video.js / ArtPlayer / Plyr subtitle tracks
                                try {
                                    if (window.videojs && typeof window.videojs.getAllPlayers === 'function') {
                                        window.videojs.getAllPlayers().forEach(p => {
                                            const rts = typeof p.remoteTextTracks === 'function' ? p.remoteTextTracks() : null;
                                            if (rts) {
                                                for (let i = 0; i < rts.length; i++) {
                                                    const t = rts[i];
                                                    if (t && t.src) pushTrack(t.src, t.label || t.language, t.language);
                                                }
                                            }
                                        });
                                    }
                                } catch (e) {}
                                // 5. Already-fetched .vtt/.srt/.ass/.ssa in Performance Resource Timing (catches JS-fetched subs in existing tabs!)
                                try {
                                    if (window.performance && typeof performance.getEntriesByType === 'function') {
                                        performance.getEntriesByType('resource').forEach(e => {
                                            const n = (e && e.name) ? String(e.name) : '';
                                            const nl = n.toLowerCase();
                                            if (/\.(?:vtt|srt|ass|ssa)(?:\?|$)/i.test(nl)) {
                                                pushTrack(n, '', '');
                                            }
                                        });
                                    }
                                } catch (e) {}
                                // 6. Inline <script> subtitle URLs
                                try {
                                    const reSub = /https?:\/\/[^\s"'<>\\]+?\.(?:vtt|srt|ass|ssa)(?:\?[^\s"'<>\\]*)?/gi;
                                    document.querySelectorAll('script:not([src])').forEach(sc => {
                                        const txt = (sc.textContent || '').replace(/\\\//g, '/');
                                        if (!txt || txt.length > 300000) return;
                                        let m;
                                        while ((m = reSub.exec(txt)) !== null) pushTrack(m[0], '', '');
                                    });
                                } catch (e) {}
                                return out;
                            }"""
                        )
                        if tracks and fr.url:
                            with self.lock:
                                self.sub_frame_urls.add(fr.url)
                        # If user wants Spanish-only ('es') but frame has no explicit Spanish track, keep 'en' as fallback source
                        es_only_fallback_en = False
                        if tracks and self.allowed_sub_langs == {"es"}:
                            has_es_track = any(
                                detect_subtitle_language(
                                    label=t.get("label") or "",
                                    url=urljoin(fr.url or self.last_page_url, (t.get("src") or "").strip()),
                                    lang_code=t.get("lang") or "",
                                ) == "es"
                                for t in tracks
                            )
                            es_only_fallback_en = not has_es_track
                        pending_tracks: list[tuple[str, str, str, dict[str, str]]] = []
                        fr_ref_url = fr.url or self.last_page_url
                        for tr in (tracks or []):
                            check_cancel(cancel_event)
                            tu = urljoin(fr_ref_url, (tr.get("src") or "").strip())
                            if not tu or tu in self.seen_sub_urls or not tu.startswith("http"):
                                continue
                            tr_label = tr.get("label") or ""
                            tr_lang = tr.get("lang") or ""
                            # Skip explicitly unwanted subtitle languages BEFORE fetching over HTTP!
                            det_pre = detect_subtitle_language(label=tr_label, url=tu, lang_code=tr_lang)
                            allowed_pre = self._is_sub_allowed(label=tr_label, url=tu, lang_code=tr_lang, allow_und=True)
                            if not allowed_pre and not (es_only_fallback_en and det_pre == "en"):
                                with self.lock:
                                    self.seen_sub_urls.add(tu)
                                    self.skipped_sub_count += 1
                                skipped_now += 1
                                continue
                            req_h = _build_request_headers(tu, referer=fr_ref_url, profile_dir=self.profile_dir)
                            pending_tracks.append((tu, tr_label, tr_lang, req_h))

                        if pending_tracks:
                            # Fetch DOM <track> URLs over HTTP in parallel (fast even for 26+ language tracks!)
                            def _fetch_dom_track_http(item_t: tuple[str, str, str, dict[str, str]]) -> tuple[str, str, str, dict[str, str], str]:
                                tu_i, lbl_i, lng_i, rh_i = item_t
                                if cancel_event is not None and cancel_event.is_set():
                                    return tu_i, lbl_i, lng_i, rh_i, ""
                                body_i = ""
                                used_h = rh_i
                                for _vn, vh in _build_segment_header_variants(tu_i, fr_ref_url, rh_i)[:3]:
                                    try:
                                        r_sub = httpx.get(
                                            tu_i, headers=vh, timeout=httpx.Timeout(6.0, connect=3.0), follow_redirects=True
                                        )
                                        if r_sub.status_code == 200 and r_sub.text.strip():
                                            body_i = r_sub.text
                                            used_h = vh
                                            break
                                        if r_sub.status_code not in (401, 403):
                                            break
                                    except Exception:
                                        continue
                                return tu_i, lbl_i, lng_i, used_h, body_i

                            t_workers = max(1, min(8, len(pending_tracks)))
                            fetched_results: list[tuple[str, str, str, dict[str, str], str]] = []
                            with ThreadPoolExecutor(max_workers=t_workers) as tpool:
                                fetched_results = list(tpool.map(_fetch_dom_track_http, pending_tracks))

                            # Batched browser-context fallback for cookie/Cloudflare-gated tracks (single Promise.all!)
                            need_browser_idx = [i for i, r in enumerate(fetched_results) if not r[4]]
                            if need_browser_idx and not _is_skippable_frame(fr):
                                check_cancel(cancel_event)
                                try:
                                    b_urls = [fetched_results[i][0] for i in need_browser_idx]
                                    b_bodies = fr.evaluate(
                                        """async (urls) => {
                                            const ctrl = new AbortController();
                                            const timer = setTimeout(() => ctrl.abort(), 4500);
                                            try {
                                                const jobs = urls.map(async (u) => {
                                                    try {
                                                        const r = await fetch(u, {credentials: 'include', signal: ctrl.signal});
                                                        if (!r.ok) return '';
                                                        return (await r.text()).slice(0, 1500000);
                                                    } catch (e) { return ''; }
                                                });
                                                const guard = new Promise(res => setTimeout(() => res(urls.map(() => '')), 5000));
                                                return await Promise.race([Promise.all(jobs), guard]);
                                            } catch (e) { return urls.map(() => ''); } finally { clearTimeout(timer); }
                                        }""",
                                        b_urls,
                                    ) or []
                                    if isinstance(b_bodies, list):
                                        for idx_pos, b_txt in zip(need_browser_idx, b_bodies):
                                            if b_txt:
                                                tu_i, lbl_i, lng_i, rh_i, _ = fetched_results[idx_pos]
                                                fetched_results[idx_pos] = (tu_i, lbl_i, lng_i, rh_i, b_txt)
                                except Exception:
                                    pass

                            for tu, tr_label, tr_lang, req_h, sub_body in fetched_results:
                                check_cancel(cancel_event)
                                if not sub_body:
                                    continue
                                if "#xywh=" in sub_body[:2000] or ".jpg" in sub_body[:1200] or ".webp" in sub_body[:1200]:
                                    with self.lock:
                                        self.seen_sub_urls.add(tu)
                                    continue
                                cues, fmt = parse_any_subtitle_text(sub_body)
                                if len(cues) >= 1:
                                    srt_text = format_cues_to_srt(cues)
                                    det_post = detect_subtitle_language(
                                        label=tr_label, url=tu, srt_text=srt_text, lang_code=tr_lang
                                    )
                                    allowed_post = self._is_sub_allowed(
                                        label=tr_label, url=tu, srt_text=srt_text, lang_code=tr_lang, allow_und=True
                                    )
                                    if not allowed_post and not (es_only_fallback_en and det_post == "en"):
                                        with self.lock:
                                            self.seen_sub_urls.add(tu)
                                            self.skipped_sub_count += 1
                                        skipped_now += 1
                                        continue
                                    h_val = hash(srt_text[:2000])
                                    with self.lock:
                                        if h_val not in self.seen_sub_hashes:
                                            self.seen_sub_urls.add(tu)
                                            self.seen_sub_hashes.add(h_val)
                                            self.captured_subs.append({
                                                "url": tu,
                                                "label": tr_label or _guess_sub_label(tu),
                                                "lang": tr_lang,
                                                "format": fmt,
                                                "cues_count": len(cues),
                                                "srt_text": srt_text,
                                                "is_hls_vtt": False,
                                                "headers": req_h,
                                            })
                                            if len(pending_tracks) <= 6:
                                                self.log(f"✅ DOM <track> хадмал олдлоо: {tr_label or _guess_sub_label(tu)} ({len(cues)} мөр)")
                            if len(pending_tracks) > 6 and self.captured_subs:
                                self.log(f"✅ DOM <track>-аас нийт {len(self.captured_subs)} хэлний хадмал барилаа.")
                    except TaskCancelled:
                        raise
                    except Exception:
                        pass
            except TaskCancelled:
                raise
            except Exception:
                pass
        if skipped_now > 0 and self.allowed_sub_langs and not self._logged_skip_notice:
            self._logged_skip_notice = True
            langs_str = "/".join(sorted(x.upper() for x in self.allowed_sub_langs))
            self.log(f"🌐 Бусад {skipped_now} хэлний хадмалыг алгасаж, зөвхөн {langs_str} хадмал авлаа.")

    def assemble_info(self) -> dict:
        qualities: list[dict] = []
        m3u8_cache: dict[str, str] = {}
        hls_sub_tracks: list[dict] = []
        best_headers: dict[str, str] = {}
        duration = 0.0
        video_kind = "none"

        expected_dur = self._subtitle_expected_duration()

        # Resolve true durations for all Master HLS playlists so short ads never masquerade as the main episode
        for h in self.captured_hls:
            if h.get("is_master") and (h.get("duration") or 0.0) <= 0.0:
                h["duration"] = self._resolve_master_hls_duration(h["url"], h["text"], h["headers"])

        valid_hls: list[dict] = []
        skipped_short_hls: list[dict] = []
        for h in self.captured_hls:
            hd = float(h.get("duration") or 0.0)
            if expected_dur >= 300.0 and hd > 0.0 and hd < expected_dur * 0.45:
                skipped_short_hls.append(h)
                continue
            valid_hls.append(h)

        if skipped_short_hls:
            short_durs = ", ".join(format_duration(float(x.get("duration") or 0.0)) for x in skipped_short_hls[:3])
            self.log(
                f"⚠️ Богино/сурталчилгааны видео алгаслаа ({short_durs}) — "
                f"үндсэн ангийн хадмал {format_duration(expected_dur)} урттай."
            )

        def _hls_rank(h: dict):
            hd = float(h.get("duration") or 0.0)
            from_sub = 1 if (h.get("frame_url") and h.get("frame_url") in self.sub_frame_urls) else 0
            dur_ok = 1 if (expected_dur < 300.0 or hd >= expected_dur * 0.45) else 0
            not_audio_only = 0 if (not h.get("is_master") and _is_audio_only_hls_url(h.get("url", ""))) else 1
            if self.player_video_duration >= 60.0 and hd > 0.0:
                matches_player = 1 if self._is_duration_match(hd) else 0
                closeness = -abs(hd - self.player_video_duration)
                return (not_audio_only, matches_player, from_sub, 1 if h.get("is_master") else 0, round(closeness, 1), hd)
            # Bucket duration to 30s so a Master HLS and its own child media playlist tie on duration and Master wins
            dur_bucket = int(hd // 30)
            return (not_audio_only, dur_ok, from_sub, dur_bucket, 1 if h.get("is_master") else 0, hd)

        if valid_hls:
            chosen_h = max(valid_hls, key=_hls_rank)
            best_headers = chosen_h["headers"]
            duration = float(chosen_h.get("duration") or 0.0)
            video_kind = "direct-hls"
            if chosen_h.get("is_master"):
                parsed_master = _parse_hls_master_tracks(chosen_h["text"], chosen_h["url"])
                hls_sub_tracks.extend(parsed_master["subtitle_tracks"])
                for v in parsed_master["variants"]:
                    qualities.append({
                        "label": v["label"], "height": v["height"], "width": v["width"],
                        "url": v["url"], "audio_url": v.get("audio_url", ""),
                        "locked": False, "kind": "direct-hls",
                        "headers": best_headers,
                    })
                if parsed_master["audio_tracks"]:
                    self.log(f"🔊 Тусдаа аудио урсгал олдлоо ({len(parsed_master['audio_tracks'])} track) — видеотой хамт нэгтгэнэ.")
            else:
                paired_audio = ""
                for other in valid_hls:
                    if other is chosen_h or other.get("is_master"):
                        continue
                    if _is_audio_only_hls_url(other.get("url", "")):
                        od = float(other.get("duration") or 0.0)
                        if duration <= 0 or od <= 0 or abs(od - duration) <= max(30.0, duration * 0.15):
                            paired_audio = other["url"]
                            break
                lbl = f"HLS ({format_duration(duration)})"
                qualities.append({
                    "label": lbl, "height": 720, "width": 0,
                    "url": chosen_h["url"], "audio_url": paired_audio,
                    "locked": False, "kind": "direct-hls",
                    "headers": best_headers,
                })
                m3u8_cache[lbl] = chosen_h["text"]

        valid_mp4s: list[dict] = []
        for mp in self.captured_mp4:
            sz = int(mp.get("size_bytes") or 0)
            from_sub = bool(mp.get("frame_url") and mp.get("frame_url") in self.sub_frame_urls)
            # Ignore small non-player ad/promo MP4 clips on long episodes
            if expected_dur >= 600.0 and not from_sub and 0 < sz < 55_000_000:
                self.log(f"⚠️ Богино/гадны MP4 алгаслаа ({sz / (1024 * 1024):.1f} MB).")
                continue
            valid_mp4s.append(mp)

        for mp in sorted(
            valid_mp4s,
            key=lambda x: (0 if (x.get("frame_url") in self.sub_frame_urls) else 1, -int(x.get("size_bytes") or 0)),
        ):
            mb = mp["size_bytes"] / (1024 * 1024)
            lbl = f"MP4 ({mb:.0f} MB)" if mp["size_bytes"] > 0 else "MP4 (Stream)"
            if any(q["label"] == lbl for q in qualities):
                lbl = f"{lbl} #{len(qualities) + 1}"
            qualities.append({
                "label": lbl, "height": 1080, "width": 0,
                "url": mp["url"], "locked": False, "kind": "direct-media",
                "ext": mp["ext"], "headers": mp["headers"],
            })
            if not best_headers:
                best_headers = mp["headers"]
            if video_kind == "none":
                video_kind = "direct-media"

        if not qualities and skipped_short_hls:
            self.log(
                "👉 Үндсэн ангийн видео урсгал хараахан баригдаагүй байна. "
                "Chrome дээр ангиа Play дарж (сурталчилгаа байвал алгасаад) 3-5 секунд тоглуулсны дараа "
                "дахин 'Шалгах' дарна уу!"
            )

        def _cap_sort_rank(s: dict) -> tuple[int, int]:
            lc = detect_subtitle_language(s.get("label", ""), s.get("url", ""), s.get("srt_text", ""), s.get("lang", ""))
            if self.allowed_sub_langs and "es" in self.allowed_sub_langs and "en" not in self.allowed_sub_langs:
                r = 0 if lc == "es" else (1 if lc == "en" else 2)
            else:
                r = 0 if lc == "en" else (1 if lc == "ja" else (2 if lc == "es" else 3))
            return (r, -(s.get("cues_count") or 0))

        self.captured_subs.sort(key=_cap_sort_rank)
        if duration <= 0 and expected_dur > 0:
            duration = expected_dur

        if not qualities and self.captured_subs:
            qualities.append({
                "label": f"Зөвхөн SRT ({self.captured_subs[0]['cues_count']} мөр)",
                "height": 0, "width": 0, "url": self.captured_subs[0]["url"],
                "locked": False, "kind": "subtitle-only", "headers": self.captured_subs[0]["headers"],
            })

        raw_title = self.last_page_title or _guess_title_from_url(self.last_page_url, fallback="Captured_Video")
        raw_title = re.sub(r"\s*[-|–—]\s*(Hentai\s*Haven|hanime\.tv|Watch\s+Free\s+Hentai|Watch\s+Hentai).*$", "", raw_title, flags=re.I).strip()
        raw_title = re.sub(r"^Watch\s+", "", raw_title, flags=re.I).strip()
        title = sanitize_filename(raw_title, fallback="Captured_Video")

        sub_labels = [f"{s['label']} ({s['cues_count']} мөр)" for s in self.captured_subs]
        sub_labels.extend(f"{t['name']} ({t['lang']})" for t in hls_sub_tracks)

        return {
            "site": "browser-capture",
            "video_kind": video_kind,
            "url": self.last_page_url,
            "slug": title,
            "title": title,
            "poster_url": self.last_poster_url,
            "duration": duration,
            "qualities": qualities,
            "native_subtitles": sub_labels,
            "captured_subtitles": self.captured_subs,
            "hls_subtitle_tracks": hls_sub_tracks,
            "m3u8_cache": m3u8_cache,
            "extra_headers": best_headers,
            "has_hardcoded_subs_likely": not bool(self.captured_subs or hls_sub_tracks),
        }


def _norm_compare_url(u: str) -> str:
    try:
        p = urlparse((u or "").strip())
        path = (p.path or "").rstrip("/")
        q = f"?{p.query}" if p.query else ""
        return f"{(p.netloc or '').lower()}{path}{q}"
    except Exception:
        return (u or "").strip().rstrip("/").lower()


def _trigger_page_playback(
    pg,
    preferred_frame_urls: Optional[set[str]] = None,
    allow_iframe_click: bool = False,
) -> None:
    """Trigger muted video playback inside the main video player frame(s), avoiding ad/CAPTCHA iframes."""
    play_selectors = (
        ".jw-icon-display", ".jw-display-icon-container", ".vjs-big-play-button",
        ".plyr__control--overlaid", ".art-state", ".fp-play", ".play-btn",
        ".play-button", "#play-button", ".btn-play", "[aria-label*='Play' i]", "video",
    )
    pref = set(preferred_frame_urls or ())
    frames = list(pg.frames)
    if pref:
        # Focus on the subtitle-owning player frame(s) first so we don't accidentally play sidebar ads
        frames = [fr for fr in frames if (fr.url or "") in pref] or frames

    for fr in frames:
        if _is_skippable_frame(fr):
            continue
        try:
            fr.evaluate(
                """() => {
                    document.querySelectorAll('video').forEach(v => {
                        try { v.muted = true; v.play().catch(() => {}); } catch (e) {}
                    });
                    if (typeof window.jwplayer === 'function') {
                        try {
                            const jw = window.jwplayer();
                            if (jw && typeof jw.setMute === 'function') jw.setMute(true);
                            if (jw && typeof jw.play === 'function') jw.play(true);
                        } catch (e) {}
                    }
                    if (window.videojs && typeof window.videojs.getAllPlayers === 'function') {
                        try {
                            window.videojs.getAllPlayers().forEach(p => {
                                if (p && typeof p.muted === 'function') p.muted(true);
                                if (p && typeof p.play === 'function') p.play();
                            });
                        } catch (e) {}
                    }
                }"""
            )
        except Exception:
            pass
        for sel in play_selectors:
            try:
                loc = fr.locator(sel).first
                if loc.is_visible(timeout=200):
                    loc.click(timeout=450, force=True)
                    break
            except Exception:
                continue

    if allow_iframe_click and pref:
        # Only click an iframe whose src matches a known subtitle-owning player frame (never random ad iframes!)
        try:
            iframes = pg.locator("iframe")
            cnt = min(iframes.count(), 8)
            for i in range(cnt):
                loc = iframes.nth(i)
                src = (loc.get_attribute("src") or "").strip()
                if not src:
                    continue
                abs_src = urljoin(pg.url or "", src)
                if abs_src not in pref and not any(p.startswith(abs_src) or abs_src.startswith(p) for p in pref):
                    continue
                box = loc.bounding_box(timeout=250)
                if box and box.get("width", 0) >= 300 and box.get("height", 0) >= 200:
                    pg.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                    break
        except Exception:
            pass


def auto_sniff_with_chrome(
    url: str,
    profile_dir: Optional[str] = None,
    allowed_sub_langs: Optional[set[str]] = None,
    wait_seconds: int = 12,
    cancel_event: Optional[threading.Event] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    """
    Automatically extract video & subtitle streams for a URL using the user's persistent
    Chrome session (attaching via CDP if Chrome is open, or launching the saved profile headlessly).
    """
    if sync_playwright is None:
        raise RuntimeError("Playwright суугаагүй байна (`pip install playwright`).")

    log = log_cb or (lambda _m: None)
    target_url = normalize_video_url(url)
    prof, _, _, _ = _profile_paths(profile_dir)
    collector = _BrowserMediaCollector(
        target_url,
        profile_dir=prof,
        allowed_sub_langs=allowed_sub_langs,
        log_cb=log,
    )
    is_gated = False

    def _is_page_gated(pg) -> tuple[bool, str]:
        try:
            t = (pg.title() or "").strip()
            body_low = pg.locator("body").inner_text(timeout=2500).lower()
        except Exception:
            return False, ""
        gated = (
            "just a moment" in t.lower()
            or "attention required" in t.lower()
            or "verify you are human" in body_low
            or "checking your browser" in body_low
        )
        return gated, t

    def _capture_meta(pg, title_val: str) -> None:
        if title_val and "just a moment" not in title_val.lower():
            collector.last_page_title = title_val
        if pg.url and pg.url.startswith("http"):
            collector.last_page_url = pg.url
        if not collector.last_poster_url:
            try:
                og = pg.evaluate("() => (document.querySelector('meta[property=\"og:image\"]') || {}).content || ''")
                if og:
                    collector.last_poster_url = og
            except Exception:
                pass

    def _cdp_list_target_ids(base_cdp_url: Optional[str]) -> set[str]:
        if not base_cdp_url:
            return set()
        try:
            r = httpx.get(f"{base_cdp_url}/json/list", timeout=1.0)
            if r.status_code == 200:
                return {str(it.get("id") or "") for it in r.json() if it.get("type") == "page" and it.get("id")}
        except Exception:
            pass
        return set()

    def _cdp_force_close_targets(base_cdp_url: Optional[str], tids: set[str]) -> None:
        if not base_cdp_url or not tids:
            return
        for tid in list(tids):
            try:
                httpx.get(f"{base_cdp_url}/json/close/{tid}", timeout=1.2)
            except Exception:
                pass

    soft_deadline = time.monotonic() + max(24.0, float(wait_seconds) + 14.0)
    hard_deadline = time.monotonic() + max(45.0, float(wait_seconds) + 34.0)
    watchdog_timed_out = False

    with _CHROME_PROFILE_LOCK:
        with sync_playwright() as p:
            cdp_url = get_active_chrome_cdp_url(prof)
            browser = None
            ctx = None
            ex_pg = None
            temp_page = None
            temp_target_ids: set[str] = set()
            is_cdp = False
            sniff_done = threading.Event()

            if cdp_url:
                try:
                    browser = p.chromium.connect_over_cdp(cdp_url, timeout=10000)
                    if browser.contexts:
                        ctx = browser.contexts[0]
                        is_cdp = True
                        log("🌐 Нээлттэй Chrome session-тэй холбогдлоо...")
                except Exception:
                    browser = None
                    ctx = None

            if not is_cdp:
                ctx = launch_persistent_browser(p, prof, headless=True)
                try:
                    ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
                except Exception:
                    pass
                log("🌐 Хадгалсан Chrome profile ашиглан шалгаж байна...")

            def _dismiss_dialog(d):
                try:
                    d.dismiss()
                except Exception:
                    pass

            def _attach_page_listeners(pg):
                try:
                    pg.on("response", collector.on_response)
                    pg.on("requestfinished", collector.on_request_finished)
                    pg.on("dialog", _dismiss_dialog)
                except Exception:
                    pass

            def _detach_page_listeners(pg):
                if pg is None:
                    return
                for ev, fn in (
                    ("response", collector.on_response),
                    ("requestfinished", collector.on_request_finished),
                    ("dialog", _dismiss_dialog),
                ):
                    try:
                        pg.remove_listener(ev, fn)
                    except Exception:
                        pass

            def _watchdog():
                nonlocal watchdog_timed_out
                while not sniff_done.wait(0.5):
                    cancelled_now = cancel_event is not None and cancel_event.is_set()
                    expired_now = time.monotonic() > hard_deadline
                    if cancelled_now or expired_now:
                        if expired_now and not cancelled_now:
                            watchdog_timed_out = True
                            log("⚠️ Chrome таб хэт удаан хүлээгдсэн тул гацалтаас гаргаж байна...")
                        if is_cdp and temp_target_ids:
                            _cdp_force_close_targets(cdp_url, temp_target_ids)
                        break

            wd_thread = threading.Thread(target=_watchdog, daemon=True)
            wd_thread.start()

            try:
                # 1. If open Chrome ALREADY has this exact episode open, inspect it first — UNLESS multiple tabs from
                #    the same site are open (prevents cookie-bound player servers from serving another tab's video!).
                existing_matches = []
                same_host_tabs = []
                if is_cdp:
                    norm_target = _norm_compare_url(target_url)
                    target_host = (urlparse(target_url).netloc or "").lower()
                    for pg in ctx.pages:
                        if pg.is_closed():
                            continue
                        pg_u = pg.url or ""
                        if target_host and (urlparse(pg_u).netloc or "").lower() == target_host:
                            same_host_tabs.append(pg)
                        if _norm_compare_url(pg_u) == norm_target:
                            existing_matches.append(pg)

                skip_stale_multi_tab = bool(existing_matches and len(same_host_tabs) > 1)
                if skip_stale_multi_tab:
                    log(
                        f"🔄 Энэ сайтын өөр таб Chrome дээр нээлттэй байгаа ({len(same_host_tabs)} таб) тул "
                        f"өмнөх видеотой холилдохоос сэргийлж шинэ цэвэр таб дээр шалгаж байна..."
                    )
                    existing_matches = []

                if existing_matches:
                    ex_pg = existing_matches[-1]
                    _attach_page_listeners(ex_pg)
                    gated_ex, t_ex = _is_page_gated(ex_pg)
                    if gated_ex:
                        is_gated = True
                    else:
                        _capture_meta(ex_pg, t_ex)
                        try:
                            save_profile_cookies(ctx.cookies(), prof)
                        except Exception:
                            pass
                        # Scan tracks FIRST so we know the main player iframe & expected episode duration
                        collector.scan_dom_tracks([ex_pg], cancel_event=cancel_event, deadline=soft_deadline)
                        collector.scan_dom_media([ex_pg], cancel_event=cancel_event, deadline=soft_deadline)
                        collector.drain_pending(cancel_event=cancel_event, deadline=soft_deadline)

                        if not collector._has_matching_episode_video():
                            _trigger_page_playback(ex_pg, preferred_frame_urls=collector.sub_frame_urls, allow_iframe_click=False)
                            for _ in range(4):
                                check_cancel(cancel_event)
                                if time.monotonic() > soft_deadline:
                                    break
                                ex_pg.wait_for_timeout(1000)
                                collector.drain_pending(cancel_event=cancel_event, deadline=soft_deadline)
                                collector.scan_dom_media([ex_pg], cancel_event=cancel_event, deadline=soft_deadline)
                                if collector._has_matching_episode_video():
                                    break

                # 2. If full-length video still not captured (or no open matching tab), open a fresh temp tab & listen from load start
                need_fresh_tab = (not existing_matches) or (not collector._has_matching_episode_video() and not is_gated)
                if need_fresh_tab and time.monotonic() <= soft_deadline:
                    # Drop any mismatched/stale video URLs captured from an existing tab before opening a fresh clean tab
                    if existing_matches and collector.captured_hls and not collector._has_matching_episode_video():
                        with collector.lock:
                            collector.captured_hls.clear()
                            collector.seen_hls_urls.clear()
                            collector.seen_probed_media_urls.clear()
                            collector._logged_dur_mismatch = False
                    check_cancel(cancel_event)
                    before_ids = _cdp_list_target_ids(cdp_url) if is_cdp else set()
                    temp_page = ctx.new_page() if is_cdp else (ctx.pages[0] if ctx.pages else ctx.new_page())
                    if is_cdp:
                        after_ids = _cdp_list_target_ids(cdp_url)
                        temp_target_ids.update(after_ids - before_ids)
                    try:
                        temp_page.set_default_timeout(8000)
                        temp_page.set_default_navigation_timeout(20000)
                    except Exception:
                        pass
                    _attach_page_listeners(temp_page)
                    try:
                        temp_page.bring_to_front()
                    except Exception:
                        pass

                    log("🌐 Ангийн хуудсыг Chrome таб дээр ачаалж байна...")
                    try:
                        temp_page.goto(target_url, wait_until="domcontentloaded", timeout=18000)
                    except Exception as nav_err:
                        check_cancel(cancel_event)
                        if watchdog_timed_out:
                            raise RuntimeError("Хуудас ачаалах хугацаа хэтэрлээ (Chrome timeout).")
                        log(f"⚠️ Хуудас ачаалах анхааруулга ({type(nav_err).__name__}) — ачаалсан хэсгээс үргэлжлүүлж байна...")

                    check_cancel(cancel_event)
                    temp_page.wait_for_timeout(1500)
                    collector.drain_pending(cancel_event=cancel_event, deadline=soft_deadline)
                    gated_new, t_new = _is_page_gated(temp_page)
                    if gated_new:
                        is_gated = True
                    else:
                        _capture_meta(temp_page, t_new)
                        if not collector._has_matching_episode_video():
                            log("🔎 Видео болон хадмалын урсгал хайж байна...")
                        collector.scan_dom_tracks([temp_page], cancel_event=cancel_event, deadline=soft_deadline)
                        collector.scan_dom_media([temp_page], cancel_event=cancel_event, deadline=soft_deadline)
                        collector.drain_pending(cancel_event=cancel_event, deadline=soft_deadline)

                        if not (collector._has_matching_episode_video() and collector._has_any_subtitles()):
                            _trigger_page_playback(temp_page, preferred_frame_urls=collector.sub_frame_urls, allow_iframe_click=False)
                            max_steps = max(4, int(wait_seconds))
                            for step in range(max_steps):
                                check_cancel(cancel_event)
                                if watchdog_timed_out or time.monotonic() > soft_deadline:
                                    break
                                temp_page.wait_for_timeout(1000)
                                collector.drain_pending(cancel_event=cancel_event, deadline=soft_deadline)
                                if step in (2, 5) and not collector._has_matching_episode_video():
                                    _trigger_page_playback(
                                        temp_page,
                                        preferred_frame_urls=collector.sub_frame_urls,
                                        allow_iframe_click=(step == 5),
                                    )
                                if step % 2 == 1:
                                    try:
                                        save_profile_cookies(ctx.cookies(), prof)
                                    except Exception:
                                        pass
                                    collector.scan_dom_tracks([temp_page], cancel_event=cancel_event, deadline=soft_deadline)
                                    collector.scan_dom_media([temp_page], cancel_event=cancel_event, deadline=soft_deadline)
                                if step in (4, 8) and not collector._has_matching_episode_video():
                                    log(f"⏳ Видео тоглуулагчийг хүлээж байна ({step}/{max_steps} сек)...")
                                has_vid = collector._has_matching_episode_video()
                                has_sub = collector._has_any_subtitles()
                                if has_vid and has_sub and step >= 1:
                                    break
                                if has_vid and step >= 4:
                                    break

                        try:
                            save_profile_cookies(ctx.cookies(), prof)
                        except Exception:
                            pass
                        collector.drain_pending(cancel_event=cancel_event, deadline=soft_deadline)
                        collector.scan_dom_tracks([temp_page], cancel_event=cancel_event, deadline=soft_deadline)
                        collector.scan_dom_media([temp_page], cancel_event=cancel_event, deadline=soft_deadline)
                        try:
                            _capture_meta(temp_page, (temp_page.title() or "").strip())
                        except Exception:
                            pass

                try:
                    save_profile_cookies(ctx.cookies(), prof)
                except Exception:
                    pass
            except TaskCancelled:
                raise
            except Exception:
                check_cancel(cancel_event)
                if watchdog_timed_out and not (collector.captured_subs or collector.captured_hls or collector.captured_mp4):
                    raise RuntimeError("Ангийн хуудас ачаалах хугацаа хэтэрлээ (Chrome tab timeout).")
                if not (collector.captured_subs or collector.captured_hls or collector.captured_mp4):
                    raise
            finally:
                sniff_done.set()
                _detach_page_listeners(ex_pg)
                _detach_page_listeners(temp_page)
                if is_cdp:
                    closed_ok = False
                    try:
                        if temp_page is not None and not temp_page.is_closed():
                            temp_page.close(run_before_unload=False)
                        closed_ok = True
                    except Exception:
                        closed_ok = False
                    if not closed_ok and temp_target_ids:
                        _cdp_force_close_targets(cdp_url, temp_target_ids)
                    try:
                        if browser is not None:
                            browser.close()
                    except Exception:
                        pass
                else:
                    try:
                        if ctx is not None:
                            ctx.close()
                    except Exception:
                        pass

    if is_gated and not (collector.captured_subs or collector.captured_hls or collector.captured_mp4):
        raise RuntimeError(
            "Сайт нэвтрэлт эсвэл хүн баталгаажуулалт (Cloudflare) шаардаж байна.\n"
            "👉 '🌐 Chrome-оор нэвтрэх' товчийг дарж уг хуудас руу орж өөрөө нэвтэрч/баталгаажуулсны дараа дахин шалгана уу!"
        )

    if not collector.captured_subs and not collector.captured_hls and not collector.captured_mp4:
        raise RuntimeError(
            "Видео эсвэл хадмал олдсонгүй. '🌐 Chrome-оор нэвтрэх' дээр ангиа нээж тоглуулсны дараа "
            "'📥 Табаас авах' эсвэл дахин 'Шалгах' дарж үзнэ үү."
        )

    return collector.assemble_info()


# ---------------------------------------------------------------------------
# Series & Episode Organization + Full Series Episode Discovery
# ---------------------------------------------------------------------------

def _clean_series_title(raw: str) -> str:
    t = (raw or "").strip()
    t = re.sub(
        r"\s*[-|–—]\s*(Hentai\s*Haven|hanime\.tv|Watch\s+Free\s+Hentai|Watch\s+Hentai|Hentai\s+Video).*$",
        "", t, flags=re.I,
    ).strip()
    t = re.sub(r"^Watch\s+", "", t, flags=re.I).strip()
    t = re.sub(r"\s+", " ", t).strip(" -–—_:")
    return t


def _format_ep_label(num_str: str) -> str:
    s = (num_str or "").strip()
    if re.fullmatch(r"\d+", s):
        n = int(s)
        return f"Episode {n:02d}"
    m = re.match(r"^(\d+)([.\-_]\d+)?$", s)
    if m:
        return f"Episode {int(m.group(1)):02d}{m.group(2) or ''}"
    return f"Episode {s}" if s else ""


def split_series_and_episode(title: str, url: str = "") -> tuple[str, str]:
    """
    Split a raw title/URL into (series_name, ep_label), e.g.:
      'Eroge! H mo Game mo Kaihatsu Zanmai Episode 1' -> ('Eroge! H mo Game mo Kaihatsu Zanmai', 'Episode 01')
    Returns (clean_title, '') when no episode number is present.
    """
    clean = _clean_series_title(title)
    ep_num = ""
    series = clean

    patterns = (
        r"^(?P<series>.+?)\s*[-–—:|]?\s*\b(?:episode|ep\.?|ova|part|анги)\s*#?\s*(?P<num>\d+(?:\.\d+)?)\b.*$",
        r"^(?P<series>.+?)\s*[-–—]\s*(?P<num>\d{1,3})\s*$",
        r"^(?P<series>.+?)\s+#(?P<num>\d{1,3})\s*$",
    )
    for pat in patterns:
        m = re.match(pat, clean, flags=re.I)
        if m:
            cand_s = m.group("series").strip(" -–—_:|")
            if len(cand_s) >= 2:
                series = cand_s
                ep_num = m.group("num")
                break

    if not ep_num and url:
        path = unquote(urlparse(url).path or "").rstrip("/")
        m_url = re.search(r"/(?:episode|ep|ova|part)[-_]?(\d+(?:\.\d+)?)(?:/|$)", path, flags=re.I)
        if not m_url:
            m_url = re.search(r"-(\d{1,3})$", path)
        if m_url:
            ep_num = m_url.group(1)
            # Strip trailing bare number from title if URL gave the episode number
            m_tail = re.match(rf"^(.+?)\s+{re.escape(ep_num)}\s*$", series)
            if m_tail and len(m_tail.group(1).strip()) >= 2:
                series = m_tail.group(1).strip(" -–—_:|")

    series_clean = sanitize_filename(series, fallback="Video")
    ep_label = _format_ep_label(ep_num) if ep_num else ""
    if ep_label and re.fullmatch(r"(?:episode|ep|ova|part)[_\s#-]*\d+(?:\.\d+)?", series_clean, flags=re.I):
        ep_label = ""
    return series_clean, ep_label


def build_episode_output_dir(
    base_dir: str,
    title: str,
    url: str = "",
    series_override: str = "",
    ep_label_override: str = "",
    organize_folders: bool = True,
) -> tuple[str, str, str]:
    """
    Compute (target_dir, file_stem, series_dir) for neat folder organization:
      <base_dir>/<Series Name>/<Episode 01>/Episode 01_1080p.mp4 + Episode 01.en.srt
    """
    series_name, ep_label = split_series_and_episode(title, url=url)
    if series_override.strip():
        series_name = sanitize_filename(series_override.strip(), fallback=series_name)
    if ep_label_override.strip():
        ep_label = sanitize_filename(ep_label_override.strip(), fallback=ep_label)

    if not organize_folders:
        stem = sanitize_filename(title or f"{series_name} {ep_label}".strip(), fallback="Video")
        return base_dir, stem, base_dir

    series_dir = os.path.join(base_dir, series_name)
    if ep_label:
        ep_dir = os.path.join(series_dir, ep_label)
        return ep_dir, ep_label, series_dir
    return series_dir, series_name, series_dir


def _extract_ep_num_from_link(url: str, text: str = "") -> Optional[float]:
    path = unquote(urlparse(url or "").path or "").rstrip("/")
    for pat in (
        r"/(?:episode|ep|ova|part|chapter)[-_]?(\d+(?:\.\d+)?)(?:/|$)",
        r"[-_](?:episode|ep|ova|part)[-_]?(\d+(?:\.\d+)?)(?:/|$)",
        r"-(\d{1,3})$",
        r"/(\d{1,3})$",
    ):
        m = re.search(pat, path, flags=re.I)
        if m:
            try:
                return float(m.group(1))
            except Exception:
                pass
    for pat in (
        r"\b(?:episode|ep\.?|ova|part|анги)\s*#?\s*(\d+(?:\.\d+)?)\b",
        r"^\s*#?(\d{1,3})\s*$",
    ):
        m = re.search(pat, text or "", flags=re.I)
        if m:
            try:
                return float(m.group(1))
            except Exception:
                pass
    return None


def discover_series_episodes(
    raw_url: str,
    profile_dir: Optional[str] = None,
    session_path: Optional[str] = None,
    cancel_event: Optional[threading.Event] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    """
    Discover all episodes belonging to a series given EITHER the series page URL
    OR any single episode URL (supports hentaihaven.xxx, hanime.tv, and generic streaming sites).
    Returns: {"series_title": str, "source_url": str, "episodes": [{"num", "label", "title", "url"}]}
    """
    if sync_playwright is None:
        raise RuntimeError("Playwright суугаагүй байна (`pip install playwright`).")

    log = log_cb or (lambda _m: None)
    parsed = parse_curl_or_url(raw_url)
    target_url = normalize_video_url(parsed["url"])
    if not target_url:
        raise RuntimeError("Хүчинтэй вэб хаяг оруулна уу.")

    check_cancel(cancel_event)
    pu = urlparse(target_url)
    host = (pu.netloc or "").lower()
    path_clean = (pu.path or "/").rstrip("/")

    # Determine series base path / parent URL (e.g. /watch/<slug>/episode-1 -> /watch/<slug>/)
    parent_series_url = ""
    series_path_prefix = ""
    sibling_slug_prefix = ""

    m_watch_ep = re.match(r"^(.+?)/(?:episode|ep|ova|part|chapter)[-_]?\d+(?:\.\d+)?$", path_clean, flags=re.I)
    if m_watch_ep:
        series_path_prefix = m_watch_ep.group(1).rstrip("/") + "/"
        parent_series_url = f"{pu.scheme}://{pu.netloc}{series_path_prefix}"
    else:
        m_sib = re.match(r"^(.+/)([a-z0-9][a-z0-9._-]*?)-(\d{1,3})$", path_clean, flags=re.I)
        if m_sib:
            sibling_slug_prefix = f"{m_sib.group(1)}{m_sib.group(2)}-".lower()
        elif path_clean and path_clean != "/":
            series_path_prefix = path_clean + "/"

    prof, _, _, _ = _profile_paths(profile_dir)
    is_gated = False
    raw_links: list[dict] = []
    page_title = ""

    def _scrape_links_from_page(pg) -> tuple[str, list[dict], bool]:
        try:
            t = (pg.title() or "").strip()
            body_low = pg.locator("body").inner_text(timeout=2500).lower()
        except Exception:
            return "", [], False
        if (
            "just a moment" in t.lower()
            or "attention required" in t.lower()
            or "verify you are human" in body_low
            or "checking your browser" in body_low
        ):
            return t, [], True

        items = pg.evaluate(
            """() => {
                const out = [];
                const seen = new Set();
                const add = (href, text, src) => {
                    const u = (href || '').trim();
                    if (!u || u.startsWith('#') || u.startsWith('javascript:') || u.startsWith('mailto:')) return;
                    try {
                        const abs = new URL(u, window.location.href).href;
                        const k = abs + '|' + (text || '').trim();
                        if (seen.has(k)) return;
                        seen.add(k);
                        out.push({url: abs, text: (text || '').trim(), source: src});
                    } catch (e) {}
                };

                // 1. <select> episode dropdowns (WordPress Madara / HentaiHaven episode pages!)
                document.querySelectorAll('select option').forEach(opt => {
                    const redir = opt.getAttribute('data-redirect') || opt.getAttribute('data-url') || opt.value || '';
                    if (redir && (redir.startsWith('http') || redir.startsWith('/'))) {
                        add(redir, opt.textContent || '', 'select');
                    }
                });

                // 2. hanime.tv NUXT franchise videos
                try {
                    const fv = window.__NUXT__ && window.__NUXT__.state && window.__NUXT__.state.data
                        && window.__NUXT__.state.data.video && window.__NUXT__.state.data.video.franchise_videos;
                    if (Array.isArray(fv)) {
                        fv.forEach(v => {
                            if (v && v.slug) {
                                add('/videos/hentai/' + v.slug, v.name || v.slug, 'hanime_franchise');
                            }
                        });
                    }
                } catch (e) {}

                // 3. Dedicated episode list containers & all anchor links on page
                document.querySelectorAll('.wp-manga-chapter a, .listing-chapters_wrap a, .episodes a, .episode-list a, [class*="episode"] a, [class*="chapter"] a').forEach(a => {
                    add(a.getAttribute('href'), a.textContent || a.getAttribute('title') || '', 'ep_list');
                });
                document.querySelectorAll('a[href]').forEach(a => {
                    add(a.getAttribute('href'), a.textContent || a.getAttribute('title') || '', 'anchor');
                });
                return out;
            }"""
        )
        return t, (items or []), False

    def _filter_episode_links(links: list[dict]) -> list[dict]:
        by_url: dict[str, dict] = {}
        skip_parts = (
            "/tag/", "/genre/", "/category/", "/author/", "/wp-login", "/login", "/register",
            "/account", "/search", "/comment", "#comment", "/contact", "/dmca", "/privacy",
        )
        for item in links:
            u = (item.get("url") or "").strip().split("#")[0]
            if not u.startswith(("http://", "https://")) or _is_likely_ad_url(u):
                continue
            p_item = urlparse(u)
            if (p_item.netloc or "").lower() != host:
                continue
            low_u = u.lower()
            if any(sp in low_u for sp in skip_parts):
                continue
            item_path = (p_item.path or "/").rstrip("/")
            item_path_low = item_path.lower()
            src_kind = item.get("source") or ""
            txt = (item.get("text") or "").strip()

            belongs = False
            if src_kind == "hanime_franchise":
                belongs = True
            elif series_path_prefix:
                pref_low = series_path_prefix.lower()
                if item_path_low.startswith(pref_low) and len(item_path_low) > len(pref_low):
                    belongs = True
            elif sibling_slug_prefix:
                if item_path_low.startswith(sibling_slug_prefix):
                    belongs = True
            elif src_kind in ("select", "ep_list"):
                if _extract_ep_num_from_link(u, txt) is not None:
                    belongs = True

            if not belongs:
                continue

            ep_num = _extract_ep_num_from_link(u, txt)
            if ep_num is None and src_kind != "hanime_franchise":
                continue

            norm_k = _norm_compare_url(u)
            if norm_k not in by_url:
                num_str = str(int(ep_num)) if (ep_num is not None and ep_num == int(ep_num)) else (str(ep_num) if ep_num is not None else "")
                label = _format_ep_label(num_str) if num_str else sanitize_filename(txt[:30], fallback="Episode")
                by_url[norm_k] = {
                    "num": ep_num if ep_num is not None else 9999.0,
                    "label": label,
                    "title": txt or label,
                    "url": u,
                }
            elif txt and len(txt) > len(by_url[norm_k]["title"]):
                by_url[norm_k]["title"] = txt

        eps = list(by_url.values())
        eps.sort(key=lambda e: (e["num"], e["url"]))
        # Re-number cleanly if any lacked numeric labels
        for idx, e in enumerate(eps, start=1):
            if not e["label"]:
                e["label"] = f"Episode {idx:02d}"
        return eps

    log(f"📚 Цувралын бүх ангийг хайж байна: {target_url}")

    with _CHROME_PROFILE_LOCK:
        with sync_playwright() as p:
            cdp_url = get_active_chrome_cdp_url(prof)
            browser = None
            ctx = None
            temp_page = None
            is_cdp = False

            if cdp_url:
                try:
                    browser = p.chromium.connect_over_cdp(cdp_url)
                    if browser.contexts:
                        ctx = browser.contexts[0]
                        is_cdp = True
                except Exception:
                    browser = None
                    ctx = None

            if not is_cdp:
                if is_hanime_url(target_url) and session_path and os.path.exists(session_path):
                    browser = p.chromium.launch(headless=True)
                    ctx = browser.new_context(storage_state=session_path, user_agent=USER_AGENT, ignore_https_errors=True)
                else:
                    ctx = launch_persistent_browser(p, prof, headless=True)

            try:
                # 1. Reuse already-open Chrome tab if matching target_url
                existing_pg = None
                if is_cdp:
                    norm_t = _norm_compare_url(target_url)
                    for pg in ctx.pages:
                        if not pg.is_closed() and _norm_compare_url(pg.url) == norm_t:
                            existing_pg = pg
                            break

                if existing_pg is not None:
                    t0, links0, gated0 = _scrape_links_from_page(existing_pg)
                    if gated0:
                        is_gated = True
                    else:
                        page_title = t0 or page_title
                        raw_links.extend(links0)
                else:
                    temp_page = ctx.new_page() if is_cdp else (ctx.pages[0] if ctx.pages else ctx.new_page())
                    try:
                        temp_page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
                    except Exception:
                        pass
                    temp_page.wait_for_timeout(1800)
                    t0, links0, gated0 = _scrape_links_from_page(temp_page)
                    if gated0:
                        is_gated = True
                    else:
                        page_title = t0 or page_title
                        raw_links.extend(links0)

                found_eps = _filter_episode_links(raw_links)

                # 2. If only <= 1 episode found on an episode URL, also check parent series page (/watch/<slug>/)!
                if len(found_eps) <= 1 and parent_series_url and not is_gated:
                    check_cancel(cancel_event)
                    log(f"🔎 Цувралын үндсэн хуудаснаас ангиудыг шалгаж байна: {parent_series_url}")
                    if temp_page is None or temp_page.is_closed():
                        temp_page = ctx.new_page()
                    try:
                        temp_page.goto(parent_series_url, wait_until="domcontentloaded", timeout=30000)
                    except Exception:
                        pass
                    temp_page.wait_for_timeout(1800)
                    t1, links1, gated1 = _scrape_links_from_page(temp_page)
                    if not gated1:
                        if t1:
                            page_title = t1
                        raw_links.extend(links1)
                        found_eps = _filter_episode_links(raw_links)
            finally:
                if is_cdp:
                    try:
                        if temp_page is not None and not temp_page.is_closed():
                            temp_page.close()
                    except Exception:
                        pass
                    try:
                        if browser is not None:
                            browser.close()
                    except Exception:
                        pass
                else:
                    try:
                        if ctx is not None:
                            ctx.close()
                    except Exception:
                        pass
                    try:
                        if browser is not None:
                            browser.close()
                    except Exception:
                        pass

    if is_gated and not found_eps:
        raise RuntimeError(
            "Сайт нэвтрэлт эсвэл хүн баталгаажуулалт (Cloudflare) шаардаж байна.\n"
            "👉 '🌐 Chrome-оор нэвтрэх' товчоор хуудас руу орж өөрөө нэвтэрсний дараа дахин оролдоно уу!"
        )

    series_title, _ = split_series_and_episode(page_title or _guess_title_from_url(parent_series_url or target_url), url=target_url)

    # Always include the current URL itself as fallback if it's an episode page and nothing else matched
    if not found_eps:
        _, ep_lbl = split_series_and_episode(page_title, url=target_url)
        found_eps = [{
            "num": _extract_ep_num_from_link(target_url, page_title) or 1.0,
            "label": ep_lbl or "Episode 01",
            "title": _clean_series_title(page_title) or ep_lbl or "Episode 01",
            "url": target_url,
        }]

    log(f"✅ '{series_title}' цувралаас нийт {len(found_eps)} анги олдлоо!")
    return {
        "series_title": series_title,
        "source_url": target_url,
        "episodes": found_eps,
    }


def capture_from_browser(
    url: str,
    profile_dir: str,
    stop_event: Optional[threading.Event] = None,
    cancel_event: Optional[threading.Event] = None,
    on_found_cb: Optional[Callable[[dict], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    """
    Open a normal visible browser window so the user can navigate, complete any site verification
    themselves, choose an episode, and press Play. Passively listens to browser network responses
    (including cross-origin iframes) to capture ready-made subtitles (.vtt/.srt/.ass) and video
    streams (.m3u8/.mp4) along with their exact request headers.
    """
    if sync_playwright is None:
        raise RuntimeError("Playwright суугаагүй байна (`pip install playwright`).")

    log = log_cb or (lambda _m: None)
    target_url = normalize_video_url(url)

    log("🌐 Браузер цонх нээж байна...")
    log("👉 Хэрэв шалгалт гарвал өөрөө давж, ангиа сонгоод Play (болон CC хадмал) дарна уу.")
    log("👉 Хадмал/видео олдмогц доор мэдээлнэ — дараа нь браузераа хаах эсвэл 'Олдсоныг авах' дарна уу.")

    collector = _BrowserMediaCollector(target_url, profile_dir=profile_dir, on_found_cb=on_found_cb, log_cb=log)

    with _CHROME_PROFILE_LOCK:
        with sync_playwright() as p:
            ctx = launch_persistent_browser(p, profile_dir, headless=False)
            try:
                ctx.on("response", collector.on_response)
                ctx.on("requestfinished", collector.on_request_finished)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                try:
                    page.goto(target_url, wait_until="domcontentloaded", timeout=45000)
                except Exception as nav_err:
                    log(f"⚠️ Хуудас ачаалах явцад анхааруулга: {nav_err}")

                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise TaskCancelled("Хэрэглэгч үйлдлийг зогсоолоо.")
                    if stop_event is not None and stop_event.is_set():
                        break
                    collector.drain_pending(cancel_event=cancel_event)
                    open_pages = [pg for pg in ctx.pages if not pg.is_closed()]
                    if not open_pages:
                        break
                    try:
                        cur_pg = open_pages[-1]
                        t = (cur_pg.title() or "").strip()
                        if t and "just a moment" not in t.lower() and "attention required" not in t.lower():
                            collector.last_page_title = t
                            collector.last_page_url = cur_pg.url or collector.last_page_url
                            if not collector.last_poster_url:
                                og = cur_pg.evaluate(
                                    "() => (document.querySelector('meta[property=\"og:image\"]') || {}).content || ''"
                                )
                                if og:
                                    collector.last_poster_url = og
                    except Exception:
                        pass
                    time.sleep(0.4)

                try:
                    save_profile_cookies(ctx.cookies(), profile_dir)
                except Exception:
                    pass
                collector.drain_pending(cancel_event=cancel_event)
                alive_pages = [pg for pg in ctx.pages if not pg.is_closed()]
                collector.scan_dom_media(alive_pages, cancel_event=cancel_event)
                collector.scan_dom_tracks(alive_pages, cancel_event=cancel_event)
            finally:
                try:
                    ctx.close()
                except Exception:
                    pass

    if not collector.captured_subs and not collector.captured_hls and not collector.captured_mp4:
        raise RuntimeError(
            "Браузераас видео эсвэл хадмал баригдсангүй. "
            "Ангиа нээгээд Play болон CC (хадмал) товчийг дарж хэдэн секунд тоглуулсны дараа хаана уу."
        )

    return collector.assemble_info()
# ---------------------------------------------------------------------------
# User's Own Google Chrome Launcher & Local Chrome Extension Bridge
# ---------------------------------------------------------------------------

def find_chrome_executable() -> Optional[str]:
    """Locate the user's installed Google Chrome executable on Windows."""
    for path in (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    ):
        if os.path.exists(path):
            return path
    return shutil.which("chrome") or shutil.which("google-chrome")


def open_in_user_chrome(url: str) -> bool:
    """Open a URL as a normal new tab inside the user's own already-open Google Chrome."""
    target = (url or "").strip()
    if not target:
        return False
    if not re.match(r"^(https?|chrome)://", target, re.I):
        target = "https://" + target

    chrome = find_chrome_executable()
    if chrome:
        subprocess.Popen([chrome, target])
        return True
    import webbrowser
    webbrowser.open(target)
    return True


def build_info_from_extension_payload(
    payload: dict,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    """Convert a JSON capture payload sent by the Chrome Extension into a normalized video/SRT info dict."""
    log = log_cb or (lambda _m: None)
    page_url = (payload.get("page_url") or "").strip()
    raw_title = (payload.get("title") or "").strip()
    raw_title = re.sub(r"\s*[-|–—]\s*(HentaiHaven|hanime\.tv|Watch Hentai).*$", "", raw_title, flags=re.I).strip()
    raw_title = re.sub(r"^Watch\s+", "", raw_title, flags=re.I).strip()
    title = sanitize_filename(raw_title or _guess_title_from_url(page_url, fallback="Chrome_Video"))

    captured_subs: list[dict] = []
    seen_hashes: set[int] = set()

    for sub in payload.get("subtitles") or []:
        s_url = (sub.get("url") or "").strip()
        s_hdrs = sub.get("headers") or ({"Referer": page_url} if page_url else {})
        raw_text = sub.get("raw_text") or ""

        # If Chrome couldn't pre-fetch text, try fetching with captured headers from Python
        if not raw_text and s_url:
            try:
                req_h = _build_request_headers(s_url, extra_headers=s_hdrs)
                with httpx.Client(headers=req_h, timeout=15.0, follow_redirects=True) as client:
                    r = client.get(s_url)
                    if r.status_code == 200:
                        raw_text = r.text
            except Exception:
                pass

        if not raw_text:
            continue
        if "#xywh=" in raw_text[:2000]:
            continue

        if "#EXTM3U" in raw_text and ".vtt" in raw_text.lower():
            captured_subs.append({
                "url": s_url,
                "label": sub.get("label") or _guess_sub_label(s_url),
                "lang": sub.get("lang") or sub.get("srclang") or "",
                "format": "hls-vtt",
                "cues_count": raw_text.lower().count(".vtt"),
                "srt_text": "",
                "is_hls_vtt": True,
                "headers": s_hdrs,
            })
            continue

        cues, fmt = parse_any_subtitle_text(raw_text)
        if len(cues) >= 1:
            srt_text = format_cues_to_srt(cues)
            hv = hash(srt_text[:2000])
            if hv in seen_hashes:
                continue
            seen_hashes.add(hv)
            captured_subs.append({
                "url": s_url,
                "label": sub.get("label") or _guess_sub_label(s_url),
                "lang": sub.get("lang") or sub.get("srclang") or "",
                "format": fmt or "srt",
                "cues_count": len(cues),
                "srt_text": srt_text,
                "is_hls_vtt": False,
                "headers": s_hdrs,
            })
            log(f"✅ Chrome-оос хадмал хүлээн авлаа ({(fmt or 'srt').upper()}): {captured_subs[-1]['label']} — {len(cues)} мөр")

    def _sub_sort_key(s: dict):
        lc = detect_subtitle_language(
            label=s.get("label") or "",
            url=s.get("url") or "",
            srt_text=s.get("srt_text") or "",
            lang_code=s.get("lang") or "",
        )
        return (0 if lc == "en" else (1 if lc == "ja" else 2), -(s.get("cues_count") or 0))

    captured_subs.sort(key=_sub_sort_key)

    qualities: list[dict] = []
    m3u8_cache: dict[str, str] = {}
    hls_sub_tracks: list[dict] = []
    best_headers: dict[str, str] = {}
    duration = 0.0
    video_kind = "none"

    for vid in payload.get("videos") or []:
        v_url = (vid.get("url") or "").strip()
        if not v_url:
            continue
        v_kind = vid.get("kind") or ("direct-hls" if is_direct_hls_url(v_url) else "direct-media")
        v_hdrs = vid.get("headers") or ({"Referer": page_url} if page_url else {})
        if not best_headers:
            best_headers = v_hdrs

        if v_kind == "direct-hls":
            m3u8_txt = vid.get("m3u8_text") or ""
            if not m3u8_txt:
                try:
                    req_h = _build_request_headers(v_url, extra_headers=v_hdrs)
                    with httpx.Client(headers=req_h, timeout=15.0, follow_redirects=True) as client:
                        r = client.get(v_url)
                        if r.status_code == 200 and "#EXTM3U" in r.text:
                            m3u8_txt = r.text
                            v_url = str(r.url)
                except Exception:
                    pass

            if m3u8_txt and "#EXT-X-STREAM-INF:" in m3u8_txt:
                parsed_master = _parse_hls_master_tracks(m3u8_txt, v_url)
                hls_sub_tracks.extend(parsed_master["subtitle_tracks"])
                for v in parsed_master["variants"]:
                    lbl = v["label"]
                    if any(q["label"] == lbl for q in qualities):
                        lbl = f"{lbl}_{len(qualities) + 1}"
                    qualities.append({
                        "label": lbl, "height": v["height"], "width": v["width"],
                        "url": v["url"], "audio_url": v.get("audio_url", ""),
                        "locked": False, "kind": "direct-hls", "headers": v_hdrs,
                    })
                video_kind = "direct-hls"
            else:
                dur = sum(float(m) for m in re.findall(r"#EXTINF:([0-9.]+)", m3u8_txt)) if m3u8_txt else 0.0
                if dur > duration:
                    duration = dur
                lbl = vid.get("label") or (f"HLS ({format_duration(dur)})" if dur else f"HLS #{len(qualities) + 1}")
                if any(q["label"] == lbl for q in qualities):
                    lbl = f"{lbl}_{len(qualities) + 1}"
                qualities.append({
                    "label": lbl, "height": 720, "width": 0, "url": v_url,
                    "locked": False, "kind": "direct-hls", "headers": v_hdrs,
                })
                if m3u8_txt:
                    m3u8_cache[lbl] = m3u8_txt
                video_kind = "direct-hls"
        else:
            sz = int(vid.get("size_bytes") or 0)
            lbl = vid.get("label") or (f"MP4 ({sz / (1024 * 1024):.1f} MB)" if sz else f"MP4 #{len(qualities) + 1}")
            if any(q["label"] == lbl for q in qualities):
                lbl = f"{lbl}_{len(qualities) + 1}"
            ext = os.path.splitext(urlparse(v_url).path)[1].lower() or ".mp4"
            qualities.append({
                "label": lbl, "height": 1080, "width": 0, "url": v_url,
                "locked": False, "kind": "direct-media", "ext": ext, "headers": v_hdrs,
            })
            if video_kind == "none":
                video_kind = "direct-media"

    qualities.sort(key=lambda q: -q.get("height", 0))

    if duration <= 0 and captured_subs:
        for s in captured_subs:
            if s.get("srt_text"):
                ctmp = parse_srt_text(s["srt_text"])
                if ctmp:
                    duration = max(duration, ctmp[-1].end)
                    break

    if not qualities and captured_subs:
        qualities.append({
            "label": f"Зөвхөн SRT ({captured_subs[0]['cues_count']} мөр)",
            "height": 0, "width": 0, "url": captured_subs[0]["url"],
            "locked": False, "kind": "subtitle-only", "headers": captured_subs[0]["headers"],
        })

    sub_labels = [f"{s['label']} ({s['cues_count']} мөр)" for s in captured_subs]
    sub_labels.extend(f"{t['name']} ({t['lang']})" for t in hls_sub_tracks)

    return {
        "site": "browser-capture",
        "video_kind": video_kind,
        "requested_mode": payload.get("mode") or "auto",
        "url": page_url or (qualities[0]["url"] if qualities else ""),
        "slug": title,
        "title": title,
        "poster_url": "",
        "duration": duration,
        "qualities": qualities,
        "native_subtitles": sub_labels,
        "captured_subtitles": captured_subs,
        "hls_subtitle_tracks": hls_sub_tracks,
        "m3u8_cache": m3u8_cache,
        "extra_headers": best_headers,
        "has_hardcoded_subs_likely": not bool(captured_subs or hls_sub_tracks),
    }


def start_extension_bridge_server(
    on_capture_cb: Callable[[dict], dict],
    port: int = 17891,
):
    """
    Start a lightweight loopback-only HTTP server on 127.0.0.1:<port> so the user's
    own Google Chrome Extension can push detected subtitles & video streams straight into the GUI.
    """
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class BridgeHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def _send_json(self, code: int, obj: dict):
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()
            self.wfile.write(raw)

        def do_OPTIONS(self):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()

        def do_GET(self):
            if self.path.rstrip("/") == "/ping":
                self._send_json(200, {"ok": True, "app": "MYTOON Video Studio"})
            else:
                self._send_json(404, {"ok": False})

        def do_POST(self):
            if self.path.rstrip("/") != "/capture":
                self._send_json(404, {"ok": False})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(min(length, 25_000_000))
                payload = json.loads(body.decode("utf-8", errors="replace"))
                res = on_capture_cb(payload) or {"ok": True}
                self._send_json(200, res)
            except Exception as e:
                self._send_json(500, {"ok": False, "error": str(e)})

    server = ThreadingHTTPServer(("127.0.0.1", port), BridgeHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


# ---------------------------------------------------------------------------
# Generic yt-dlp Info Extractor (YouTube, Vimeo, direct streams, etc.)
# ---------------------------------------------------------------------------

def extract_ytdlp_info(
    url: str,
    referer: Optional[str] = None,
    extra_headers: Optional[dict] = None,
    profile_dir: Optional[str] = None,
    cancel_event: Optional[threading.Event] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    ytdlp_cmd = _ytdlp_cmd_prefix()
    if not ytdlp_cmd:
        raise RuntimeError("yt-dlp олдсонгүй. hanime.tv-ээс бусад сайтад yt-dlp шаардлагатай.")
    log = log_cb or (lambda _m: None)
    check_cancel(cancel_event)

    log("🔎 yt-dlp ашиглан видеоны мэдээлэл шалгаж байна...")
    cmd = [*ytdlp_cmd, "--dump-single-json", "--no-playlist", "--no-warnings"]
    ffmpeg_bin = find_executable("ffmpeg")
    if ffmpeg_bin:
        cmd.extend(["--ffmpeg-location", os.path.dirname(ffmpeg_bin)])
    cookie_file = ensure_profile_cookies_synced(profile_dir)
    if cookie_file:
        cmd.extend(["--cookies", cookie_file])
    if referer:
        cmd.extend(["--referer", normalize_video_url(referer)])
    if extra_headers:
        for k, v in extra_headers.items():
            if k.lower() not in ("referer",):
                cmd.extend(["--add-header", f"{k}:{v}"])
    cmd.append(url)
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=45, **_subprocess_kwargs())
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip().splitlines()
        msg = err[-1] if err else "Unknown error"
        if "403" in msg or "cloudflare" in msg.lower():
            raise RuntimeError(
                f"Сайт 403/Cloudflare хамгаалалттай байна ({msg})."
            )
        raise RuntimeError(f"yt-dlp мэдээлэл татаж чадсангүй: {msg}")

    data = json.loads(res.stdout)
    heights = sorted(
        {int(f.get("height") or 0) for f in (data.get("formats") or []) if f.get("height")},
        reverse=True,
    )
    qualities = [
        {"label": f"{h}p", "height": h, "width": 0, "url": url, "locked": False}
        for h in heights[:6]
    ]
    if not qualities:
        qualities = [{"label": "Best", "height": 1080, "width": 0, "url": url, "locked": False}]

    subs = sorted(set(list((data.get("subtitles") or {}).keys()) + list((data.get("automatic_captions") or {}).keys())))
    extractor_name = (data.get("extractor_key") or data.get("extractor") or "").strip().lower()

    # If yt-dlp generic extractor returned an HLS manifest_url without surfacing #EXT-X-MEDIA subtitles, parse them directly!
    hls_sub_tracks: list[dict] = []
    if not subs:
        manifest_urls = []
        for f in (data.get("formats") or []):
            mu = (f.get("manifest_url") or "").strip()
            if mu and mu not in manifest_urls:
                manifest_urls.append(mu)
        for mu in manifest_urls[:2]:
            try:
                mh = _build_request_headers(mu, referer=referer or url, extra_headers=extra_headers, profile_dir=profile_dir)
                mr = httpx.get(mu, headers=mh, timeout=httpx.Timeout(6.0, connect=3.0), follow_redirects=True)
                if mr.status_code == 200 and "#EXT-X-MEDIA:" in mr.text and "SUBTITLES" in mr.text.upper():
                    parsed_m = _parse_hls_master_tracks(mr.text, str(mr.url))
                    if parsed_m.get("subtitle_tracks"):
                        hls_sub_tracks.extend(parsed_m["subtitle_tracks"])
                        subs = [f"{t['name']} ({t['lang']})" for t in hls_sub_tracks]
                        break
            except Exception:
                continue

    return {
        "site": urlparse(url).netloc or "yt-dlp",
        "extractor": extractor_name,
        "url": url,
        "slug": sanitize_filename(data.get("id") or data.get("title") or "video"),
        "title": data.get("title") or "Video",
        "poster_url": data.get("thumbnail") or "",
        "duration": float(data.get("duration") or 0.0),
        "qualities": qualities,
        "native_subtitles": subs,
        "hls_subtitle_tracks": hls_sub_tracks,
        "m3u8_cache": {},
        "extra_headers": extra_headers or {},
        "referer": referer or "",
        "has_hardcoded_subs_likely": False,
    }


_BROWSER_PREFERRED_HOST_HINTS = (
    "hentaihaven.", "hentaimama.", "hentaicity.", "hentai.tv", "hentaistream.",
    "muchohentai.", "hstream.", "aniwave.", "hianime.", "9anime.", "gogoanime.",
    "miruro.", "animepahe.", "hanime1.",
)

_YTDLP_DEDICATED_HOST_HINTS = (
    "youtube.com", "youtu.be", "vimeo.com", "twitch.tv", "tiktok.com",
    "twitter.com", "x.com", "bilibili.com", "dailymotion.com", "facebook.com",
    "instagram.com", "reddit.com", "soundcloud.com", "nicovideo.jp",
)


def _should_prefer_chrome_sniff(url: str, profile_dir: Optional[str] = None) -> bool:
    """Return True for iframe/HLS streaming sites where Chrome session captures soft SRTs & faster HLS than yt-dlp generic."""
    host = (urlparse(url).netloc or "").lower()
    if not host or any(h in host for h in _YTDLP_DEDICATED_HOST_HINTS):
        return False
    if any(h in host for h in _BROWSER_PREFERRED_HOST_HINTS):
        return True
    # If the user already has this exact URL (or same streaming site) open in MYTOON's Chrome, sniff it directly!
    try:
        tabs = list_chrome_open_tabs(profile_dir)
        norm_u = _norm_compare_url(url)
        for t in tabs:
            tu = t.get("url") or ""
            if _norm_compare_url(tu) == norm_u:
                return True
            if (urlparse(tu).netloc or "").lower() == host:
                return True
    except Exception:
        pass
    return False


def extract_video_info(
    raw_input: str,
    session_path: Optional[str] = None,
    referer: Optional[str] = None,
    extra_headers: Optional[dict] = None,
    profile_dir: Optional[str] = None,
    allowed_sub_langs: Optional[set[str]] = None,
    prefer_chrome: bool = False,
    cancel_event: Optional[threading.Event] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    parsed = parse_curl_or_url(raw_input)
    url = parsed["url"]
    if not url:
        raise RuntimeError("Хүчинтэй URL эсвэл cURL команд оруулна уу.")

    merged_headers = dict(parsed["headers"])
    if extra_headers:
        merged_headers.update(extra_headers)
    eff_referer = (referer or "").strip() or parsed["referer"]

    if is_hanime_url(url):
        return extract_hanime_info(url, session_path=session_path, cancel_event=cancel_event, log_cb=log_cb)
    if is_direct_subtitle_url(url):
        return extract_direct_subtitle_info(
            url, referer=eff_referer, extra_headers=merged_headers, cancel_event=cancel_event, log_cb=log_cb
        )
    if is_direct_hls_url(url):
        return extract_direct_hls_info(
            url, referer=eff_referer, extra_headers=merged_headers, cancel_event=cancel_event, log_cb=log_cb
        )
    if is_direct_media_url(url):
        return extract_direct_media_info(
            url, referer=eff_referer, extra_headers=merged_headers, cancel_event=cancel_event, log_cb=log_cb
        )

    # Probe unknown URL with Content-Type if cURL/Referer was pasted (some CDN m3u8/mp4/vtt URLs have no extension!)
    if merged_headers or eff_referer:
        try:
            probe_h = _build_request_headers(url, referer=eff_referer, extra_headers=merged_headers, profile_dir=profile_dir)
            probe_h["Range"] = "bytes=0-2047"
            with httpx.Client(headers=probe_h, timeout=12.0, follow_redirects=True) as client:
                pr = client.get(url)
                ct = (pr.headers.get("content-type") or "").lower()
                if pr.status_code in (200, 206):
                    head_txt = pr.text.lstrip()
                    if "mpegurl" in ct or head_txt.startswith("#EXTM3U"):
                        return extract_direct_hls_info(
                            url, referer=eff_referer, extra_headers=merged_headers, cancel_event=cancel_event, log_cb=log_cb
                        )
                    if ct.startswith("video/"):
                        return extract_direct_media_info(
                            url, referer=eff_referer, extra_headers=merged_headers, cancel_event=cancel_event, log_cb=log_cb
                        )
                    if any(k in ct for k in ("vtt", "subrip", "srt", "ass", "ssa")) or head_txt.upper().startswith("WEBVTT") or "[Script Info]" in head_txt[:200]:
                        return extract_direct_subtitle_info(
                            url, referer=eff_referer, extra_headers=merged_headers, cancel_event=cancel_event, log_cb=log_cb
                        )
        except Exception:
            pass

    log = log_cb or (lambda _m: None)
    use_chrome_first = (prefer_chrome or _should_prefer_chrome_sniff(url, profile_dir=profile_dir)) and sync_playwright is not None
    if use_chrome_first:
        try:
            return auto_sniff_with_chrome(
                url,
                profile_dir=profile_dir,
                allowed_sub_langs=allowed_sub_langs,
                wait_seconds=12,
                cancel_event=cancel_event,
                log_cb=log_cb,
            )
        except TaskCancelled:
            raise
        except Exception as chrome_err:
            if prefer_chrome:
                raise
            log(f"⚠️ Chrome session-оор шалгаж чадсангүй ({chrome_err}), yt-dlp-ээр оролдож байна...")
    try:
        yt_info = extract_ytdlp_info(
            url,
            referer=eff_referer,
            extra_headers=merged_headers,
            profile_dir=profile_dir,
            cancel_event=cancel_event,
            log_cb=log_cb,
        )
        # If yt-dlp only used its 'generic' HTML scraper and missed soft subtitles or duration, upgrade via Chrome!
        if (
            sync_playwright is not None
            and yt_info.get("extractor") == "generic"
            and (not yt_info.get("native_subtitles") or float(yt_info.get("duration") or 0.0) <= 0.0)
        ):
            log("🔎 Сайтын тоглуулагчаас бэлэн хадмал (SRT) болон чанаруудыг бүрэн авахаар Chrome session ашиглаж байна...")
            try:
                chrome_info = auto_sniff_with_chrome(
                    url,
                    profile_dir=profile_dir,
                    allowed_sub_langs=allowed_sub_langs,
                    wait_seconds=12,
                    cancel_event=cancel_event,
                    log_cb=log_cb,
                )
                if chrome_info and (
                    chrome_info.get("captured_subtitles")
                    or chrome_info.get("hls_subtitle_tracks")
                    or chrome_info.get("qualities")
                ):
                    return chrome_info
            except TaskCancelled:
                raise
            except Exception as upg_err:
                log(f"⚠️ Chrome нэмэлт шалгалт алгаслаа ({upg_err}) — yt-dlp үр дүнгээр үргэлжлүүлнэ.")
        return yt_info
    except TaskCancelled:
        raise
    except Exception as ytdlp_err:
        check_cancel(cancel_event)
        if sync_playwright is not None:
            log(f"⚠️ Шууд yt-dlp амжилтгүй ({ytdlp_err}). Chrome session ашиглан хуудсыг шалгаж байна...")
            return auto_sniff_with_chrome(
                url,
                profile_dir=profile_dir,
                allowed_sub_langs=allowed_sub_langs,
                wait_seconds=12,
                cancel_event=cancel_event,
                log_cb=log_cb,
            )
        raise


# ---------------------------------------------------------------------------
# Multi-Threaded HLS Downloader + FFmpeg Lossless Muxer
# ---------------------------------------------------------------------------

def _parse_hls_playlist(m3u8_text: str, base_url: str) -> dict:
    """Parse key directive, optional EXT-X-MAP init segment, EXT-X-BYTERANGE, and segment entries."""
    lines = [ln.strip() for ln in m3u8_text.splitlines() if ln.strip()]
    key_info = None
    map_info = None
    segments = []
    header_lines = []
    pending_extinf = None
    pending_byterange: Optional[tuple[int, Optional[int]]] = None
    last_end_by_url: dict[str, int] = {}

    def _parse_br(spec: str) -> Optional[tuple[int, Optional[int]]]:
        s = (spec or "").strip().strip('"')
        if not s:
            return None
        if "@" in s:
            ln_s, off_s = s.split("@", 1)
            try:
                return int(ln_s), int(off_s)
            except Exception:
                return None
        try:
            return int(s), None
        except Exception:
            return None

    for ln in lines:
        if ln.startswith("#EXT-X-KEY:"):
            attrs = dict(re.findall(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', ln[len("#EXT-X-KEY:"):]))
            uri = attrs.get("URI", "").strip('"')
            if uri:
                key_info = {
                    "raw": ln,
                    "method": attrs.get("METHOD", "AES-128"),
                    "uri": urljoin(base_url, uri),
                    "iv": attrs.get("IV"),
                }
        elif ln.startswith("#EXT-X-MAP:"):
            attrs = dict(re.findall(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', ln[len("#EXT-X-MAP:"):]))
            uri = attrs.get("URI", "").strip('"')
            if uri:
                br_map = _parse_br(attrs.get("BYTERANGE", ""))
                map_range = None
                if br_map:
                    mlen, moff = br_map
                    start_m = moff if moff is not None else 0
                    map_range = (start_m, start_m + mlen - 1)
                map_info = {"raw": ln, "uri": urljoin(base_url, uri), "byte_range": map_range}
        elif ln.startswith("#EXTINF:"):
            pending_extinf = ln
        elif ln.startswith("#EXT-X-BYTERANGE:"):
            pending_byterange = _parse_br(ln[len("#EXT-X-BYTERANGE:"):])
        elif ln.startswith("#"):
            if not ln.startswith("#EXT-X-ENDLIST"):
                header_lines.append(ln)
        else:
            seg_url = urljoin(base_url, ln)
            byte_range = None
            if pending_byterange is not None:
                blen, boff = pending_byterange
                start_b = boff if boff is not None else last_end_by_url.get(seg_url, 0)
                end_b = start_b + blen - 1
                last_end_by_url[seg_url] = end_b + 1
                byte_range = (start_b, end_b)
                pending_byterange = None
            segments.append({
                "extinf": pending_extinf or "#EXTINF:10.0,",
                "url": seg_url,
                "byte_range": byte_range,
            })
            pending_extinf = None

    return {
        "headers": header_lines,
        "key": key_info,
        "map": map_info,
        "segments": segments,
    }


def _build_segment_header_variants(
    seg_url: str,
    m3u8_url: str,
    base_headers: dict[str, str],
) -> list[tuple[str, dict[str, str]]]:
    """Generate prioritized header variants for HLS segment requests (handles cross-host CDNs)."""
    variants: list[tuple[str, dict[str, str]]] = []
    seen_keys: set[tuple[tuple[str, str], ...]] = set()

    def _add(name: str, h: dict[str, str]) -> None:
        h_clean = {k: v for k, v in h.items() if k and v is not None}
        if not any(k.lower() == "accept" for k in h_clean):
            h_clean["Accept"] = "*/*"
        sig = tuple(sorted((k.lower(), v) for k, v in h_clean.items()))
        if sig not in seen_keys:
            seen_keys.add(sig)
            variants.append((name, h_clean))

    seg_host = (urlparse(seg_url).netloc or "").lower()
    m3u8_p = urlparse(m3u8_url)
    m3u8_host = (m3u8_p.netloc or "").lower()

    # If segment host differs from playlist host, avoid sending foreign cookies first after original
    _add("default", dict(base_headers))

    no_cookie = {k: v for k, v in base_headers.items() if k.lower() != "cookie"}
    _add("no-cookie", no_cookie)

    no_origin_cookie = {k: v for k, v in no_cookie.items() if k.lower() != "origin"}
    _add("no-origin", no_origin_cookie)

    if m3u8_p.scheme and m3u8_host and m3u8_host != seg_host:
        m3u8_ref = {k: v for k, v in no_origin_cookie.items() if k.lower() != "referer"}
        m3u8_ref["Referer"] = f"{m3u8_p.scheme}://{m3u8_host}/"
        _add("m3u8-referer", m3u8_ref)

    ua = next((v for k, v in base_headers.items() if k.lower() == "user-agent"), USER_AGENT)
    _add("minimal", {"User-Agent": ua, "Accept": "*/*"})
    return variants


def download_hls_video(
    m3u8_url: str,
    output_mp4: str,
    m3u8_text: Optional[str] = None,
    audio_m3u8_url: Optional[str] = None,
    referer: Optional[str] = "https://hanime.tv/",
    extra_headers: Optional[dict] = None,
    threads: int = 8,
    resume: bool = True,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[dict], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> str:
    """
    Download an HLS stream (including AES-128 encrypted, fMP4, EXT-X-BYTERANGE, and separate audio tracks)
    in parallel with pre-flight header adaptation, per-worker clients, rate-limit throttling,
    live progress heartbeat, and instant abort on error/cancel.
    """
    ffmpeg = find_executable("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg олдсонгүй! Видео нэгтгэхэд FFmpeg шаардлагатай.")

    log = log_cb or (lambda _m: None)
    prog = progress_cb or (lambda _d: None)
    check_cancel(cancel_event)

    req_headers = _build_request_headers(m3u8_url, referer=referer, extra_headers=extra_headers)
    if not any(k.lower() == "accept" for k in req_headers):
        req_headers["Accept"] = "*/*"

    out_dir = os.path.dirname(os.path.abspath(output_mp4))
    os.makedirs(out_dir, exist_ok=True)
    stem = os.path.splitext(os.path.basename(output_mp4))[0]
    cache_dir = os.path.join(out_dir, f".hls_tmp_{sanitize_filename(stem)[:40]}")
    os.makedirs(cache_dir, exist_ok=True)

    bytes_total_all = 0
    total_segs_all = 0

    def _download_single_track(
        client: httpx.Client,
        track_url: str,
        track_text: Optional[str],
        track_dir: str,
        label_mn: str,
        pct_start: float,
        pct_span: float,
    ) -> tuple[str, bool, int]:
        nonlocal bytes_total_all
        os.makedirs(track_dir, exist_ok=True)
        if not track_text:
            r = client.get(track_url)
            r.raise_for_status()
            track_text = r.text
            track_url = str(r.url)

        parsed = _parse_hls_playlist(track_text, track_url)
        segments = parsed["segments"]
        if not segments:
            raise RuntimeError(f"HLS playlist ({label_mn}) дотор сегмент олдсонгүй.")

        # Guard Resume cache against cross-video segment collisions (e.g. different episode sharing 'Episode 01_720p')
        _tp = urlparse(track_url)
        _sig_obj = {
            "host_path": f"{(_tp.netloc or '').lower()}{_tp.path or ''}",
            "total_segs": len(segments),
            "seg0_path": (urlparse(segments[0]["url"]).path or "") if segments else "",
        }
        _meta_file = os.path.join(track_dir, ".track_meta.json")
        if resume and os.path.isdir(track_dir):
            _prev_sig = None
            if os.path.isfile(_meta_file):
                try:
                    with open(_meta_file, "r", encoding="utf-8") as mf:
                        _prev_sig = json.load(mf)
                except Exception:
                    _prev_sig = None
            has_old_segs = any(fn.startswith("seg_") for fn in os.listdir(track_dir))
            if has_old_segs and _prev_sig != _sig_obj:
                shutil.rmtree(track_dir, ignore_errors=True)
                os.makedirs(track_dir, exist_ok=True)
        try:
            with open(_meta_file, "w", encoding="utf-8") as mf:
                json.dump(_sig_obj, mf)
        except Exception:
            pass

        local_key_line = None
        if parsed["key"]:
            key_path = os.path.join(track_dir, "key.bin")
            log(f"🔑 AES-128 түлхүүр татаж байна ({label_mn})...")
            rk = client.get(parsed["key"]["uri"])
            rk.raise_for_status()
            with open(key_path, "wb") as kf:
                kf.write(rk.content)
            iv_part = f",IV={parsed['key']['iv']}" if parsed["key"].get("iv") else ""
            local_key_line = f'#EXT-X-KEY:METHOD={parsed["key"]["method"]},URI="key.bin"{iv_part}'

        local_map_line = None
        has_map = False
        if parsed.get("map"):
            init_path = os.path.join(track_dir, "init.mp4")
            map_h = {}
            if parsed["map"].get("byte_range"):
                bs, be = parsed["map"]["byte_range"]
                map_h["Range"] = f"bytes={bs}-{be}"
            ri = client.get(parsed["map"]["uri"], headers=map_h)
            ri.raise_for_status()
            with open(init_path, "wb") as inf:
                inf.write(ri.content)
            local_map_line = '#EXT-X-MAP:URI="init.mp4"'
            has_map = True

        total_segs = len(segments)
        eff_threads = max(1, min(24, int(threads)))
        seg0 = segments[0]
        seg0_host = urlparse(seg0["url"]).netloc or seg0["url"][:48]
        has_byterange = any(s.get("byte_range") for s in segments)
        br_tag = ", byte-range" if has_byterange else ""
        log(f"⬇️ {label_mn}: нийт {total_segs} сегмент татаж эхэллээ ({eff_threads} урсгал{br_tag})...")

        # Warm up DNS cache once before spawning worker threads
        try:
            seg0_p = urlparse(seg0["url"])
            if seg0_p.hostname:
                socket.getaddrinfo(seg0_p.hostname, seg0_p.port or (443 if seg0_p.scheme == "https" else 80))
        except Exception:
            pass

        seg_ext = ".m4s" if has_map else ".ts"

        # Emit initial 0/total progress immediately
        prog({
            "stage": "download",
            "track": label_mn,
            "done": 0,
            "total": total_segs,
            "percent": pct_start,
            "bytes": bytes_total_all,
            "speed_bps": 0.0,
        })

        # --- PRE-FLIGHT SEGMENT #0 PROBE (fast fail + automatic header adaptation) ---
        active_seg_headers = dict(req_headers)
        seg0_path = os.path.join(track_dir, f"seg_00000{seg_ext}")
        seg0_cached = resume and os.path.exists(seg0_path) and os.path.getsize(seg0_path) > 256
        if not seg0_cached:
            variants = _build_segment_header_variants(seg0["url"], track_url, req_headers)
            probe_ok = False
            probe_err = None
            probe_timeout = httpx.Timeout(connect=10.0, read=18.0, write=10.0, pool=10.0)
            for v_idx, (v_name, v_hdrs) in enumerate(variants):
                check_cancel(cancel_event)
                call_hdrs = dict(v_hdrs)
                if seg0.get("byte_range"):
                    bs, be = seg0["byte_range"]
                    call_hdrs["Range"] = f"bytes={bs}-{be}"
                try:
                    with httpx.Client(headers=call_hdrs, timeout=probe_timeout, follow_redirects=True) as probe_cli:
                        pr = probe_cli.get(seg0["url"])
                    if pr.status_code in (200, 206):
                        pdata = pr.content
                        ct_low = (pr.headers.get("content-type") or "").lower()
                        if "text/html" in ct_low and (b"just a moment" in pdata[:2048].lower() or b"<html" in pdata[:256].lower()):
                            raise RuntimeError(
                                f"Сегмент сервер ({seg0_host}) видео биш HTML/Cloudflare хуудас буцаалаа (HTTP {pr.status_code})."
                            )
                        if len(pdata) < 64:
                            raise IOError(f"Segment #1 хэт жижиг ({len(pdata)} bytes)")
                        tmp0 = seg0_path + ".part"
                        with open(tmp0, "wb") as sf0:
                            sf0.write(pdata)
                        os.replace(tmp0, seg0_path)
                        active_seg_headers = dict(v_hdrs)
                        probe_ok = True
                        if v_idx > 0:
                            log(f"✓ Сегмент header таарууллаа ({v_name}) — {seg0_host} ({len(pdata)/1024:.0f} KB)")
                        break
                    else:
                        cf_mit = (pr.headers.get("cf-mitigated") or "").lower()
                        if cf_mit == "challenge":
                            probe_err = f"Сегмент сервер ({seg0_host}) Cloudflare хамгаалалттай байна (HTTP {pr.status_code})."
                            break
                        probe_err = f"HTTP {pr.status_code}"
                        if v_idx == 0:
                            log(f"⚠️ 1-р сегмент ({seg0_host}) {probe_err} — өөр header хувилбараар туршиж байна...")
                        # For 429/503, pause briefly, cap concurrency, and retry SAME headers once before trying next variant
                        if pr.status_code in (429, 502, 503, 504):
                            eff_threads = min(eff_threads, 8)
                            time.sleep(1.2)
                            with httpx.Client(headers=call_hdrs, timeout=probe_timeout, follow_redirects=True) as probe_cli2:
                                pr2 = probe_cli2.get(seg0["url"])
                            if pr2.status_code in (200, 206) and len(pr2.content) >= 64:
                                tmp0 = seg0_path + ".part"
                                with open(tmp0, "wb") as sf0:
                                    sf0.write(pr2.content)
                                os.replace(tmp0, seg0_path)
                                active_seg_headers = dict(v_hdrs)
                                probe_ok = True
                                log(f"✓ Сегмент холболт сэргэлээ ({eff_threads} урсгал) — {seg0_host} ({len(pr2.content)/1024:.0f} KB)")
                                break
                            continue
                except TaskCancelled:
                    raise
                except Exception as pe:
                    probe_err = str(pe)
                    if v_idx == 0:
                        log(f"⚠️ 1-р сегмент ({seg0_host}) алдаа: {probe_err[:120]}")
                    # If first try timed out or connection refused, don't retry 5 header variants slowly
                    if any(k in probe_err.lower() for k in ("timed out", "timeout", "getaddrinfo", "connecterror")):
                        if v_idx >= 1:
                            break
                        eff_threads = min(eff_threads, 8)
                        time.sleep(0.8)

            if not probe_ok:
                err_low = (probe_err or "").lower()
                if any(k in err_low for k in ("getaddrinfo", "name or service not known", "nodename", "temporary failure in name resolution", "errno 11001")):
                    raise RuntimeError(
                        f"DNS алдаа — серверийн хаяг олдсонгүй ({seg0_host}): {probe_err}. "
                        f"Линкийн хугацаа дууссан эсвэл интернэт/DNS холболт тасарсан байж магадгүй — ангиа дахин шалгаад оролдоно уу."
                    )
                if any(k in err_low for k in ("http 401", "http 403", "http 410", "expired", "forbidden")):
                    raise RuntimeError(
                        f"Линкийн хугацаа дууссан эсвэл хандалт хаагдсан ({seg0_host}, {probe_err}): "
                        f"Ангиа дахин шалгаж шинэ линк авсны дараа оролдоно уу."
                    )
                if any(k in err_low for k in ("http 429", "http 502", "http 503", "http 504")):
                    raise RuntimeError(
                        f"Сервер түр ачаалалтай байна ({seg0_host}, {probe_err}): "
                        f"Урсгалыг 4 эсвэл 8 болгож бууруулаад дахин оролдоно уу."
                    )
                if any(k in err_low for k in ("timed out", "timeout", "connecterror", "connection reset", "remoteprotocolerror")):
                    raise RuntimeError(
                        f"Сүлжээний холболт тасарлаа ({seg0_host}): {probe_err}. "
                        f"Интернэт холболтоо шалгаад дахин оролдоно уу."
                    )
                raise RuntimeError(
                    f"Видео сегмент ({seg0_host}) татаж чадсангүй: {probe_err or 'Холболт амжилтгүй'}. "
                    f"Ангиа дахин шалгаад оролдоно уу."
                )

        lock = threading.Lock()
        done_count = 0
        track_bytes = 0
        t_start = time.time()
        last_prog_ts = 0.0
        last_log_ts = t_start
        last_log_pct = 0
        last_warn_ts = 0.0
        rate_limit_hits = 0
        throttle_until = 0.0
        abort_event = threading.Event()

        # Per-thread httpx.Client avoids cross-thread connection pool stalls under high concurrency
        worker_local = threading.local()
        created_clients: list[httpx.Client] = []
        seg_timeout = httpx.Timeout(connect=6.0, read=12.0, write=8.0, pool=10.0)

        def _get_worker_client(force_fresh: bool = False) -> httpx.Client:
            cli = getattr(worker_local, "client", None)
            if cli is not None and force_fresh:
                try:
                    cli.close()
                except Exception:
                    pass
                cli = None
                worker_local.client = None
            if cli is None:
                cli = httpx.Client(
                    headers=active_seg_headers,
                    timeout=seg_timeout,
                    limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
                    follow_redirects=True,
                )
                worker_local.client = cli
                with lock:
                    created_clients.append(cli)
            return cli

        def _check_abort() -> None:
            check_cancel(cancel_event)
            if abort_event.is_set():
                raise TaskCancelled("Таталт зогссон.")

        def _report_progress(force: bool = False) -> None:
            nonlocal last_prog_ts, last_log_ts, last_log_pct
            now = time.time()
            elapsed = max(0.1, now - t_start)
            speed = track_bytes / elapsed
            if force or (now - last_prog_ts >= 0.15) or done_count == total_segs:
                last_prog_ts = now
                prog({
                    "stage": "download",
                    "track": label_mn,
                    "done": done_count,
                    "total": total_segs,
                    "percent": pct_start + (done_count / total_segs) * pct_span,
                    "bytes": bytes_total_all,
                    "speed_bps": speed,
                })
            track_pct = int((done_count / total_segs) * 100)
            if done_count < total_segs and (
                (track_pct >= last_log_pct + 20) or (now - last_log_ts >= 8.0 and done_count > 0)
            ):
                last_log_pct = (track_pct // 20) * 20
                last_log_ts = now
                mb_now = bytes_total_all / (1024 * 1024)
                spd_mb = speed / (1024 * 1024)
                log(f"   ⏳ {label_mn}: {track_pct}% ({done_count}/{total_segs}) | {mb_now:.1f} MB | {spd_mb:.2f} MB/s")

        # Count pre-flight Segment #0 immediately so UI moves right away (1 / 1318!)
        if os.path.exists(seg0_path) and os.path.getsize(seg0_path) > 64:
            sz0 = os.path.getsize(seg0_path)
            done_count = 1
            track_bytes = sz0
            bytes_total_all += sz0
            _report_progress(force=True)

        # Adaptive concurrency semaphore (lets us throttle smoothly if server sends 429/503)
        active_sem = threading.Semaphore(eff_threads)

        def download_segment(idx: int, seg_item: dict) -> str:
            nonlocal done_count, track_bytes, bytes_total_all, last_warn_ts, rate_limit_hits, throttle_until
            _check_abort()
            seg_url = seg_item["url"]
            seg_br = seg_item.get("byte_range")
            seg_name = f"seg_{idx:05d}{seg_ext}"
            seg_path = os.path.join(track_dir, seg_name)

            if idx == 0 and os.path.exists(seg_path) and os.path.getsize(seg_path) > 64:
                return seg_name

            if resume and os.path.exists(seg_path) and os.path.getsize(seg_path) > 256:
                sz = os.path.getsize(seg_path)
                with lock:
                    done_count += 1
                    track_bytes += sz
                    bytes_total_all += sz
                    _report_progress()
                return seg_name

            req_extra = {}
            if seg_br:
                req_extra["Range"] = f"bytes={seg_br[0]}-{seg_br[1]}"

            last_err = None
            for attempt in range(5):
                _check_abort()
                # Respect global rate-limit pause if triggered by another worker
                wait_until = throttle_until
                now_t = time.time()
                if wait_until > now_t:
                    slept_rl = 0.0
                    gap = min(4.0, wait_until - now_t)
                    while slept_rl < gap:
                        _check_abort()
                        step_s = min(0.2, gap - slept_rl)
                        time.sleep(step_s)
                        slept_rl += step_s

                try:
                    with active_sem:
                        _check_abort()
                        w_cli = _get_worker_client(force_fresh=(attempt >= 1))
                        resp = w_cli.get(seg_url, headers=req_extra)
                        if resp.status_code in (429, 502, 503, 504):
                            retry_after = 0.0
                            try:
                                retry_after = min(5.0, float(resp.headers.get("retry-after") or 0))
                            except Exception:
                                retry_after = 0.0
                            with lock:
                                rate_limit_hits += 1
                                throttle_until = max(throttle_until, time.time() + max(1.2, retry_after))
                            resp.raise_for_status()
                        resp.raise_for_status()
                        data = resp.content
                    if len(data) < 64:
                        raise IOError(f"Segment хэт жижиг ({len(data)} bytes)")
                    with open(seg_path, "wb") as sf:
                        sf.write(data)
                    with lock:
                        done_count += 1
                        track_bytes += len(data)
                        bytes_total_all += len(data)
                        _report_progress()
                    return seg_name
                except TaskCancelled:
                    raise
                except Exception as e:
                    last_err = e
                    now_w = time.time()
                    with lock:
                        if now_w - last_warn_ts >= 4.0 and not abort_event.is_set():
                            last_warn_ts = now_w
                            log(f"⚠️ Сегмент #{idx + 1} дахин оролдож байна ({attempt + 1}/5): {str(e)[:110]}")
                    backoff = min(5.0, 0.7 * (attempt + 1))
                    slept = 0.0
                    while slept < backoff:
                        _check_abort()
                        step_s = min(0.2, backoff - slept)
                        time.sleep(step_s)
                        slept += step_s

            seg_host = urlparse(seg_url).netloc or seg_url[:48]
            raise RuntimeError(f"Сегмент #{idx + 1} ({label_mn}, {seg_host}) татахад алдаа гарлаа: {last_err}")

        # Live 1-second UI heartbeat so elapsed clock & status never look frozen on slow segments
        hb_stop = threading.Event()

        def _heartbeat():
            while not hb_stop.wait(1.0):
                if abort_event.is_set() or (cancel_event is not None and cancel_event.is_set()):
                    break
                with lock:
                    if time.time() - last_prog_ts >= 0.9:
                        _report_progress(force=True)

        hb_thread = threading.Thread(target=_heartbeat, daemon=True)
        hb_thread.start()

        seg_files = [""] * total_segs
        seg_files[0] = f"seg_00000{seg_ext}"
        pool = ThreadPoolExecutor(max_workers=eff_threads)
        try:
            futures = {
                pool.submit(download_segment, i, seg): i
                for i, seg in enumerate(segments)
                if i > 0
            }
            for fut in as_completed(futures):
                i = futures[fut]
                seg_files[i] = fut.result()
        except Exception:
            abort_event.set()
            raise
        finally:
            hb_stop.set()
            abort_event.set()
            # Cancel all remaining queued futures immediately (prevents 20-minute hang on error/cancel!)
            pool.shutdown(wait=False, cancel_futures=True)
            for cli in created_clients:
                try:
                    cli.close()
                except Exception:
                    pass

        with lock:
            _report_progress(force=True)

        check_cancel(cancel_event)

        local_m3u8 = os.path.join(track_dir, "local.m3u8")
        m3u8_lines = [
            ln for ln in parsed["headers"]
            if not ln.startswith("#EXT-X-KEY:")
            and not ln.startswith("#EXT-X-MAP:")
            and not ln.startswith("#EXT-X-BYTERANGE:")
        ]
        if not m3u8_lines or not m3u8_lines[0].startswith("#EXTM3U"):
            m3u8_lines.insert(0, "#EXTM3U")
        if local_key_line:
            m3u8_lines.append(local_key_line)
        if local_map_line:
            m3u8_lines.append(local_map_line)
        for seg, fname in zip(segments, seg_files):
            m3u8_lines.append(seg["extinf"])
            m3u8_lines.append(fname)
        m3u8_lines.append("#EXT-X-ENDLIST")

        with open(local_m3u8, "w", encoding="utf-8") as mf:
            mf.write("\n".join(m3u8_lines) + "\n")

        return local_m3u8, has_map, total_segs

    video_local_m3u8 = ""
    audio_local_m3u8 = ""
    video_has_map = False
    audio_has_map = False

    limits = httpx.Limits(
        max_connections=max(24, int(threads) * 2),
        max_keepalive_connections=max(12, int(threads)),
    )
    timeout_cfg = httpx.Timeout(connect=12.0, read=25.0, write=10.0, pool=15.0)
    with httpx.Client(headers=req_headers, timeout=timeout_cfg, limits=limits, follow_redirects=True) as client:
        if not m3u8_text:
            log("📄 HLS playlist (m3u8) татаж байна...")
            r = client.get(m3u8_url)
            r.raise_for_status()
            m3u8_text = r.text
            m3u8_url = str(r.url)

        # Handle master playlist redirecting to variant playlist (+ separate audio track if present!)
        if "#EXT-X-STREAM-INF:" in m3u8_text:
            parsed_master = _parse_hls_master_tracks(m3u8_text, m3u8_url)
            if not parsed_master["variants"]:
                raise RuntimeError("HLS master playlist хоосон байна.")
            m3u8_url = parsed_master["variants"][0]["url"]
            if not audio_m3u8_url and parsed_master["variants"][0].get("audio_url"):
                audio_m3u8_url = parsed_master["variants"][0]["audio_url"]
            m3u8_text = None

        has_sep_audio = bool(audio_m3u8_url)
        video_local_m3u8, video_has_map, v_segs = _download_single_track(
            client,
            m3u8_url,
            m3u8_text,
            os.path.join(cache_dir, "v"),
            "Видео",
            0.0,
            78.0 if has_sep_audio else 92.0,
        )
        total_segs_all = v_segs

        if has_sep_audio and audio_m3u8_url:
            log("🔊 Тусдаа аудио урсгал татаж байна...")
            try:
                audio_local_m3u8, audio_has_map, a_segs = _download_single_track(
                    client,
                    audio_m3u8_url,
                    None,
                    os.path.join(cache_dir, "a"),
                    "Аудио",
                    78.0,
                    15.0,
                )
                total_segs_all += a_segs
            except TaskCancelled:
                raise
            except Exception as aud_err:
                log(f"⚠️ Тусдаа аудио урсгал татахад алдаа гарлаа ({aud_err}), видеог дангаар нэгтгэнэ...")
                audio_local_m3u8 = ""

    # Mux to MP4 cleanly via FFmpeg
    log("🎬 FFmpeg ашиглан MP4 файл руу нэгтгэж байна...")
    prog({
        "stage": "mux",
        "done": total_segs_all,
        "total": total_segs_all,
        "percent": 95.0,
        "bytes": bytes_total_all,
        "speed_bps": 0.0,
    })

    tmp_mp4 = output_mp4 + ".muxing.mp4"
    v_rel = os.path.relpath(video_local_m3u8, cache_dir)
    a_rel = os.path.relpath(audio_local_m3u8, cache_dir) if audio_local_m3u8 else ""

    if a_rel:
        audio_codec = ""
        ffprobe = find_executable("ffprobe")
        if ffprobe:
            try:
                pr = subprocess.run(
                    [
                        ffprobe, "-v", "error",
                        "-allowed_extensions", "ALL", "-protocol_whitelist", "file,crypto",
                        "-select_streams", "a:0",
                        "-show_entries", "stream=codec_name",
                        "-of", "default=nw=1:nk=1",
                        a_rel,
                    ],
                    capture_output=True, text=True, cwd=cache_dir, **_subprocess_kwargs(),
                )
                codec_lines = [ln.strip().lower() for ln in (pr.stdout or "").splitlines() if ln.strip()]
                audio_codec = codec_lines[0] if codec_lines else ""
            except Exception:
                audio_codec = ""
        else:
            try:
                pr = subprocess.run(
                    [
                        ffmpeg, "-hide_banner",
                        "-allowed_extensions", "ALL", "-protocol_whitelist", "file,crypto",
                        "-i", a_rel,
                    ],
                    capture_output=True, text=True, encoding="utf-8", errors="ignore",
                    cwd=cache_dir, **_subprocess_kwargs(),
                )
                m_ac = re.search(r"Audio:\s*([a-zA-Z0-9_]+)", pr.stderr or "")
                audio_codec = m_ac.group(1).lower() if m_ac else ""
            except Exception:
                audio_codec = ""

        # AAC/MP3 copies losslessly; Opus/Vorbis/etc. converts audio to universal AAC so Windows Media Player always has sound
        if audio_codec and audio_codec not in ("aac", "mp3"):
            log(f"🔊 Аудио ({audio_codec}) → AAC 192k хөрвүүлж видеотой нэгтгэж байна...")
            cmd_list = [[
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-allowed_extensions", "ALL", "-protocol_whitelist", "file,crypto",
                "-i", v_rel,
                "-allowed_extensions", "ALL", "-protocol_whitelist", "file,crypto",
                "-i", a_rel,
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                "-movflags", "+faststart", tmp_mp4,
            ]]
        else:
            cmd_list = []
            if not audio_has_map:
                cmd_list.append([
                    ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-allowed_extensions", "ALL", "-protocol_whitelist", "file,crypto",
                    "-i", v_rel,
                    "-allowed_extensions", "ALL", "-protocol_whitelist", "file,crypto",
                    "-i", a_rel,
                    "-map", "0:v:0", "-map", "1:a:0",
                    "-c", "copy", "-bsf:a", "aac_adtstoasc",
                    "-movflags", "+faststart", tmp_mp4,
                ])
            cmd_list.append([
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-allowed_extensions", "ALL", "-protocol_whitelist", "file,crypto",
                "-i", v_rel,
                "-allowed_extensions", "ALL", "-protocol_whitelist", "file,crypto",
                "-i", a_rel,
                "-map", "0:v:0", "-map", "1:a:0",
                "-c", "copy",
                "-movflags", "+faststart", tmp_mp4,
            ])
            cmd_list.append([
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-allowed_extensions", "ALL", "-protocol_whitelist", "file,crypto",
                "-i", v_rel,
                "-allowed_extensions", "ALL", "-protocol_whitelist", "file,crypto",
                "-i", a_rel,
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                "-movflags", "+faststart", tmp_mp4,
            ])
    else:
        cmd_list = []
        if not video_has_map:
            cmd_list.append([
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-allowed_extensions", "ALL", "-protocol_whitelist", "file,crypto",
                "-i", v_rel, "-c", "copy", "-bsf:a", "aac_adtstoasc",
                "-movflags", "+faststart", tmp_mp4,
            ])
        cmd_list.append([
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-allowed_extensions", "ALL", "-protocol_whitelist", "file,crypto",
            "-i", v_rel, "-c", "copy",
            "-movflags", "+faststart", tmp_mp4,
        ])

    last_stderr = ""
    mux_ok = False
    for cmd in cmd_list:
        res = subprocess.run(cmd, capture_output=True, text=True, cwd=cache_dir, **_subprocess_kwargs())
        if res.returncode == 0 and os.path.exists(tmp_mp4) and os.path.getsize(tmp_mp4) > 512:
            mux_ok = True
            break
        last_stderr = (res.stderr or last_stderr).strip()

    if not mux_ok:
        raise RuntimeError(f"FFmpeg MP4 нэгтгэхэд алдаа гарлаа: {last_stderr}")

    os.replace(tmp_mp4, output_mp4)
    shutil.rmtree(cache_dir, ignore_errors=True)

    final_mb = os.path.getsize(output_mp4) / (1024 * 1024)
    prog({
        "stage": "done",
        "done": total_segs_all,
        "total": total_segs_all,
        "percent": 100.0,
        "bytes": os.path.getsize(output_mp4),
        "speed_bps": 0.0,
    })
    log(f"✅ Видео амжилттай хадгалагдлаа: {os.path.basename(output_mp4)} ({final_mb:.1f} MB)")
    return output_mp4


# ---------------------------------------------------------------------------
# Generic yt-dlp Video + Native Subtitles Downloader
# ---------------------------------------------------------------------------

def download_ytdlp_video(
    url: str,
    output_dir: str,
    base_name: str,
    quality_height: Optional[int] = None,
    download_subs: bool = True,
    sub_langs: str = "en,en-.*,en_.*,eng,ja,ja-.*,ja_.*,jpn",
    allowed_sub_langs: Optional[set[str]] = None,
    pick_most: bool = False,
    preferred_sub_lang: Optional[str] = None,
    referer: Optional[str] = None,
    extra_headers: Optional[dict] = None,
    profile_dir: Optional[str] = None,
    threads: int = 12,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[dict], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> tuple[str, list[str]]:
    ytdlp_cmd = _ytdlp_cmd_prefix()
    if not ytdlp_cmd:
        raise RuntimeError("yt-dlp олдсонгүй.")
    log = log_cb or (lambda _m: None)
    prog = progress_cb or (lambda _d: None)
    check_cancel(cancel_event)

    os.makedirs(output_dir, exist_ok=True)
    safe_base = sanitize_filename(base_name)
    out_tmpl = os.path.join(output_dir, f"{safe_base}.%(ext)s")

    fmt = (
        f"bestvideo[height<={quality_height}]+bestaudio/best[height<={quality_height}]/best"
        if quality_height
        else "bestvideo+bestaudio/best"
    )
    conc_frags = max(4, min(16, int(threads or 12)))
    cmd = [
        *ytdlp_cmd,
        "--no-playlist",
        "--newline",
        "--concurrent-fragments", str(conc_frags),
        "--http-chunk-size", "10M",
        "--retries", "5",
        "--fragment-retries", "5",
        "-f", fmt,
        "--merge-output-format", "mp4",
        "-o", out_tmpl,
    ]
    ffmpeg_bin = find_executable("ffmpeg")
    if ffmpeg_bin:
        cmd.extend(["--ffmpeg-location", os.path.dirname(ffmpeg_bin)])
    cookie_file = ensure_profile_cookies_synced(profile_dir)
    if cookie_file:
        cmd.extend(["--cookies", cookie_file])
    if referer:
        cmd.extend(["--referer", normalize_video_url(referer)])
    if extra_headers:
        for k, v in extra_headers.items():
            if k.lower() not in ("referer",):
                cmd.extend(["--add-header", f"{k}:{v}"])
    if download_subs:
        eff_sub_langs = sub_langs or "en,en-.*,en_.*,eng,ja,ja-.*,ja_.*,jpn"
        cmd.append("--write-subs")
        # Avoid combining --write-auto-subs with --sub-langs all (prevents YouTube 429 on 150+ auto-translated tracks)
        if eff_sub_langs.strip().lower() != "all":
            cmd.append("--write-auto-subs")
        cmd.extend([
            "--sub-langs", eff_sub_langs,
            "--convert-subs", "srt",
        ])
    cmd.append(url)

    log("⬇️ yt-dlp ашиглан татаж эхэллээ...")
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        **_subprocess_kwargs(),
    )

    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            if cancel_event is not None and cancel_event.is_set():
                proc.terminate()
                raise TaskCancelled("Хэрэглэгч үйлдлийг зогсоолоо.")
            line = raw_line.strip()
            if not line:
                continue
            m = re.search(r"(\d+(?:\.\d+)?)%", line)
            if m:
                pct = float(m.group(1))
                prog({"stage": "download", "done": int(pct), "total": 100, "percent": pct, "bytes": 0, "speed_bps": 0.0})
            elif line.startswith("[") or "ERROR" in line:
                log(line)
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError(f"yt-dlp алдаатай дууслаа (code {rc}).")
    finally:
        if proc.poll() is None:
            proc.terminate()

    mp4_path = os.path.join(output_dir, f"{safe_base}.mp4")
    if not os.path.exists(mp4_path):
        candidates = sorted(
            glob.glob(os.path.join(output_dir, f"{safe_base}.*")),
            key=lambda p: os.path.getsize(p),
            reverse=True,
        )
        vids = [p for p in candidates if os.path.splitext(p)[1].lower() in (".mp4", ".mkv", ".webm")]
        if not vids:
            raise RuntimeError("Татсан видео файл олдсонгүй.")
        mp4_path = vids[0]

    # Collect .srt files AND convert any .vtt/.ass/.ssa subtitles yt-dlp left unconverted
    srt_files = sorted(glob.glob(os.path.join(output_dir, f"{safe_base}*.srt")))
    extra_sub_files = []
    for ext_pat in ("*.vtt", "*.ass", "*.ssa"):
        extra_sub_files.extend(glob.glob(os.path.join(output_dir, f"{safe_base}{ext_pat}")))
    for esp in sorted(extra_sub_files):
        cand_srt = os.path.splitext(esp)[0] + ".srt"
        if os.path.exists(cand_srt):
            continue
        try:
            with open(esp, "r", encoding="utf-8", errors="replace") as sf:
                cues, _fmt = parse_any_subtitle_text(sf.read())
            if cues:
                write_srt_file(cues, cand_srt)
                srt_files.append(cand_srt)
                try:
                    os.remove(esp)
                except Exception:
                    pass
        except Exception:
            pass
    srt_files = sorted(set(srt_files))

    if pick_most and len(srt_files) > 1:
        scored_files: list[dict] = []
        for sp in srt_files:
            rel = os.path.basename(sp)
            stem_no_ext = os.path.splitext(rel)[0]
            tail_code = stem_no_ext[len(safe_base):].lstrip("._-") if stem_no_ext.startswith(safe_base) else ""
            raw_txt = ""
            try:
                with open(sp, "r", encoding="utf-8", errors="replace") as sf:
                    raw_txt = sf.read()
            except Exception:
                continue
            sc = score_subtitle_text(raw_txt)
            if sc["cues_count"] <= 0:
                continue
            lang = detect_subtitle_language(lang_code=tail_code, url=rel, srt_text=raw_txt[:6000])
            scored_files.append({"path": sp, "_lang": lang, "score": sc})
        winner_f, ranked_f = pick_best_scored_subtitle(scored_files, preferred_lang=preferred_sub_lang)
        if winner_f:
            keep_path = winner_f["path"]
            top_parts = [f"{(r['_lang'] or 'und').upper()} ({r['score']['cues_count']})" for r in ranked_f[:5]]
            log(
                f"🏆 Хамгийн их хадмалтайг сонголоо: {(winner_f['_lang'] or 'und').upper()} "
                f"({winner_f['score']['cues_count']} мөр) | {len(ranked_f)} хэл шалгалаа — Топ {len(top_parts)}: {', '.join(top_parts)}"
            )
            for sp in srt_files:
                if sp != keep_path:
                    try:
                        os.remove(sp)
                    except Exception:
                        pass
            srt_files = [keep_path]
    elif allowed_sub_langs and srt_files:
        classified: list[tuple[str, str]] = []
        for sp in srt_files:
            # yt-dlp names subtitles like "<base>.en.srt" or "<base>.ja-JP.srt"
            rel = os.path.basename(sp)
            stem_no_ext = os.path.splitext(rel)[0]
            tail_code = stem_no_ext[len(safe_base):].lstrip("._-") if stem_no_ext.startswith(safe_base) else ""
            raw_txt = ""
            try:
                with open(sp, "r", encoding="utf-8", errors="replace") as sf:
                    raw_txt = sf.read(6000)
            except Exception:
                pass
            lang = detect_subtitle_language(lang_code=tail_code, url=rel, srt_text=raw_txt)
            classified.append((sp, lang))

        has_explicit = any(lang in allowed_sub_langs for _, lang in classified)
        kept_srts: list[str] = []
        for sp, lang in classified:
            keep = (lang in allowed_sub_langs) or (not has_explicit and lang == "und")
            if keep:
                kept_srts.append(sp)
            else:
                try:
                    os.remove(sp)
                except Exception:
                    pass
        srt_files = kept_srts
    return mp4_path, srt_files


# ---------------------------------------------------------------------------
# SRT Method 1: Native / Embedded Soft Subtitles
# ---------------------------------------------------------------------------

def extract_embedded_subtitles(
    video_path: str,
    output_srt: str,
    allowed_langs: Optional[set[str]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> Optional[str]:
    """If the video file already contains a matching soft subtitle stream, extract it to SRT."""
    paths = extract_embedded_subtitles_filtered(
        video_path,
        os.path.dirname(os.path.abspath(output_srt)),
        os.path.splitext(os.path.basename(output_srt))[0],
        allowed_langs=allowed_langs,
        single_output_path=output_srt,
        log_cb=log_cb,
    )
    return paths[0] if paths else None


def extract_embedded_subtitles_filtered(
    video_path: str,
    output_dir: str,
    stem: str,
    allowed_langs: Optional[set[str]] = None,
    single_output_path: Optional[str] = None,
    pick_most: bool = False,
    preferred_lang: Optional[str] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> list[str]:
    """Extract embedded soft subtitle track(s) matching allowed_langs (e.g. {'en', 'ja'}), or the single richest track when pick_most=True."""
    log = log_cb or (lambda _m: None)
    meta = probe_video_metadata(video_path)
    subs = meta.get("subtitle_streams") or []
    text_subs = [s for s in subs if s.get("codec") not in ("hdmv_pgs_subtitle", "dvd_subtitle")]
    if not text_subs:
        return []

    ffmpeg = find_executable("ffmpeg")
    if not ffmpeg:
        return []

    os.makedirs(output_dir, exist_ok=True)
    if pick_most:
        scored_emb: list[dict] = []
        try:
            for s in text_subs:
                meta_lang = detect_subtitle_language(
                    label=s.get("title") or "",
                    lang_code=s.get("language") or "",
                )
                tmp_srt = os.path.join(
                    tempfile.gettempdir(),
                    f"emb_most_{os.getpid()}_{s.get('index', 0)}_{int(time.time() * 1000)}.srt",
                )
                cmd = [
                    ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-i", video_path,
                    "-map", f"0:{s['index']}",
                    tmp_srt,
                ]
                res = subprocess.run(cmd, capture_output=True, text=True, **_subprocess_kwargs())
                if res.returncode != 0 or not os.path.exists(tmp_srt) or os.path.getsize(tmp_srt) <= 20:
                    if os.path.exists(tmp_srt):
                        try:
                            os.remove(tmp_srt)
                        except Exception:
                            pass
                    continue
                try:
                    with open(tmp_srt, "r", encoding="utf-8", errors="replace") as sf:
                        raw_txt = sf.read()
                except Exception:
                    raw_txt = ""
                sc = score_subtitle_text(raw_txt)
                if sc["cues_count"] <= 0:
                    try:
                        os.remove(tmp_srt)
                    except Exception:
                        pass
                    continue
                eff_lang = meta_lang
                if eff_lang == "und":
                    eff_lang = detect_subtitle_language(srt_text=raw_txt[:6000])
                scored_emb.append({"tmp_path": tmp_srt, "_lang": eff_lang, "score": sc, "stream": s})

            winner_e, ranked_e = pick_best_scored_subtitle(scored_emb, preferred_lang=preferred_lang)
            if not winner_e:
                return []
            top_parts = [f"{(r['_lang'] or 'und').upper()} ({r['score']['cues_count']})" for r in ranked_e[:5]]
            w_lang = winner_e["_lang"]
            if len(ranked_e) > 1:
                log(
                    f"🏆 Дотоод хадмалуудаас хамгийн ихийг сонголоо: {(w_lang or 'und').upper()} "
                    f"({winner_e['score']['cues_count']} мөр) — Топ {len(top_parts)}: {', '.join(top_parts)}"
                )
            if single_output_path:
                dst = single_output_path
            elif w_lang and w_lang != "und":
                dst = os.path.join(output_dir, f"{stem}.{w_lang}.srt")
            else:
                dst = os.path.join(output_dir, f"{stem}.srt")
            shutil.move(winner_e["tmp_path"], dst)
            log(f"✅ Soft subtitle ({w_lang.upper() if w_lang != 'und' else winner_e['stream'].get('language')}) гаргалаа: {os.path.basename(dst)}")
            return [dst]
        finally:
            for item_e in scored_emb:
                tp = item_e.get("tmp_path")
                if tp and os.path.exists(tp):
                    try:
                        os.remove(tp)
                    except Exception:
                        pass
    if allowed_langs and "es" in allowed_langs and "en" not in allowed_langs:
        order = {"es": 0, "en": 1, "ja": 2}
    else:
        order = {"en": 0, "ja": 1, "es": 2}

    # Classify streams by metadata first
    candidates: list[tuple[dict, str]] = []
    for s in text_subs:
        lang = detect_subtitle_language(
            label=s.get("title") or "",
            lang_code=s.get("language") or "",
        )
        if not allowed_langs or lang in allowed_langs or lang == "und":
            candidates.append((s, lang))

    # Prefer explicit allowed_langs over 'und', English before Japanese
    candidates.sort(key=lambda pair: (0 if pair[1] != "und" else 1, order.get(pair[1], 9)))

    # If we already have explicit matches for allowed_langs, don't probe unrelated 'und' tracks
    if allowed_langs and any(lang in allowed_langs for _, lang in candidates):
        candidates = [(s, lang) for s, lang in candidates if lang in allowed_langs]

    extracted: list[str] = []
    extracted_langs: set[str] = set()

    for stream, meta_lang in candidates:
        if single_output_path and extracted:
            break
        if allowed_langs and meta_lang != "und" and meta_lang in extracted_langs:
            continue

        tmp_srt = os.path.join(
            tempfile.gettempdir(),
            f"emb_sub_{os.getpid()}_{stream.get('index', 0)}_{int(time.time() * 1000)}.srt",
        )
        cmd = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", video_path,
            "-map", f"0:{stream['index']}",
            tmp_srt,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, **_subprocess_kwargs())
        if res.returncode != 0 or not os.path.exists(tmp_srt) or os.path.getsize(tmp_srt) <= 20:
            try:
                if os.path.exists(tmp_srt):
                    os.remove(tmp_srt)
            except Exception:
                pass
            continue

        eff_lang = meta_lang
        if eff_lang == "und":
            try:
                with open(tmp_srt, "r", encoding="utf-8", errors="replace") as sf:
                    eff_lang = detect_subtitle_language(srt_text=sf.read(6000))
            except Exception:
                eff_lang = "und"

        if allowed_langs and eff_lang not in allowed_langs:
            # Keep unknown-language ('und') embedded track if no explicit allowed match was found yet
            if not (eff_lang == "und" and not extracted):
                try:
                    os.remove(tmp_srt)
                except Exception:
                    pass
                continue

        if allowed_langs and eff_lang in extracted_langs:
            try:
                os.remove(tmp_srt)
            except Exception:
                pass
            continue

        if single_output_path:
            dst = single_output_path
        elif eff_lang and eff_lang != "und":
            dst = os.path.join(output_dir, f"{stem}.{eff_lang}.srt")
        else:
            dst = os.path.join(output_dir, f"{stem}.srt")

        shutil.move(tmp_srt, dst)
        extracted.append(dst)
        if eff_lang != "und":
            extracted_langs.add(eff_lang)
        log(f"✅ Soft subtitle ({eff_lang.upper() if eff_lang != 'und' else stream.get('language')}) гаргалаа: {os.path.basename(dst)}")

        if not allowed_langs:
            break

    return extracted


# ---------------------------------------------------------------------------
# SRT Method 2: Whisper AI (faster-whisper, CUDA GPU or CPU int8)
# ---------------------------------------------------------------------------

def generate_srt_whisper(
    video_path: str,
    output_srt: str,
    model_size: str = "small",
    language: Optional[str] = "ja",
    task: str = "translate",
    device_pref: str = "auto",
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[dict], None]] = None,
    cue_cb: Optional[Callable[[SrtCue], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> str:
    """
    Extract audio via FFmpeg and transcribe/translate to SRT using faster-whisper.
    Uses CUDA GPU (float16) automatically when available, falling back to CPU (int8).
    """
    log = log_cb or (lambda _m: None)
    prog = progress_cb or (lambda _d: None)
    on_cue = cue_cb or (lambda _c: None)
    check_cancel(cancel_event)

    ffmpeg = find_executable("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg олдсонгүй.")

    setup_cuda_dlls()
    try:
        from faster_whisper import WhisperModel
    except ImportError as e:
        raise RuntimeError(
            "faster-whisper суугаагүй байна. `pip install faster-whisper` ажиллуулна уу."
        ) from e

    meta = probe_video_metadata(video_path)
    total_dur = max(1.0, float(meta.get("duration") or 0.0))

    # 1. Extract 16kHz mono WAV to temp
    tmp_wav = os.path.join(tempfile.gettempdir(), f"whisper_audio_{os.getpid()}_{int(time.time())}.wav")
    log("🔊 Видеоноос дууны зам (16kHz WAV) ялгаж байна...")
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", video_path,
        "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
        tmp_wav,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, **_subprocess_kwargs())
    if res.returncode != 0 or not os.path.exists(tmp_wav):
        raise RuntimeError(f"Дууны зам ялгахад алдаа гарлаа: {res.stderr.strip()}")

    try:
        check_cancel(cancel_event)
        device, compute_type, dev_label = detect_whisper_device(device_pref)
        log(f"🤖 Whisper AI загвар ачаалж байна: '{model_size}' [{dev_label}] (анх удаа бол татаж авна)...")
        prog({"stage": "whisper_load", "done": 0, "total": int(total_dur), "percent": 3.0})

        try:
            model = WhisperModel(model_size, device=device, compute_type=compute_type)
        except Exception as gpu_err:
            if device == "cuda":
                log(f"⚠️ CUDA ачаалахад алдаа ({gpu_err}), CPU (int8) горим руу шилжлээ...")
                device, compute_type = "cpu", "int8"
                model = WhisperModel(model_size, device=device, compute_type=compute_type)
            else:
                raise

        check_cancel(cancel_event)
        # Load 16kHz mono PCM WAV directly into float32 numpy array (avoids PyAV version incompatibilities)
        import numpy as np

        with wave.open(tmp_wav, "rb") as wf:
            pcm_bytes = wf.readframes(wf.getnframes())
        audio_np = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0

        lang_arg = None if (not language or language == "auto") else language
        task_label = "Орчуулах (-> EN)" if task == "translate" else "Буулгах (Transcribe)"
        log(f"🎙️ Whisper AI ажиллаж эхэллээ: хэл={lang_arg or 'автомат'}, горим={task_label}...")

        segments_iter, info = model.transcribe(
            audio_np,
            language=lang_arg,
            task=task,
            beam_size=5,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 400, "speech_pad_ms": 200},
            condition_on_previous_text=False,
        )

        if getattr(info, "duration", 0):
            total_dur = max(1.0, float(info.duration))
        if getattr(info, "language", None):
            log(f"🌐 Илэрсэн хэл: {info.language} ({getattr(info, 'language_probability', 0.0) * 100:.0f}%)")

        cues: list[SrtCue] = []
        idx = 1
        for seg in segments_iter:
            check_cancel(cancel_event)
            txt = re.sub(r"\s+", " ", (seg.text or "")).strip()
            if not txt:
                continue
            cue = SrtCue(index=idx, start=float(seg.start), end=float(seg.end), text=txt)
            cues.append(cue)
            on_cue(cue)
            idx += 1
            pct = min(99.0, 5.0 + (float(seg.end) / total_dur) * 94.0)
            prog({
                "stage": "whisper",
                "done": int(seg.end),
                "total": int(total_dur),
                "percent": pct,
                "cues": len(cues),
            })

        write_srt_file(cues, output_srt)
        prog({"stage": "done", "done": int(total_dur), "total": int(total_dur), "percent": 100.0, "cues": len(cues)})
        log(f"✅ Whisper SRT үүслээ: {os.path.basename(output_srt)} ({len(cues)} мөр)")
        return output_srt
    finally:
        try:
            if os.path.exists(tmp_wav):
                os.remove(tmp_wav)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# SRT Method 3: Hardcoded / Burned-In Subtitle OCR (FFmpeg pipe + RapidOCR)
# ---------------------------------------------------------------------------

def _normalize_ocr_text(text: str) -> str:
    text = re.sub(r"[ \t]+", " ", text or "").strip()
    text = re.sub(r"\s*\n\s*", "\n", text).strip()
    # Drop pure punctuation/symbol noise
    alnum = re.sub(r"[^A-Za-z0-9\u0400-\u04FF\u3040-\u30FF\u4E00-\u9FFF]", "", text)
    if len(alnum) < 2:
        return ""
    # Reject noisy all-caps background label gibberish (e.g. beer cans / street signs with many weird tokens)
    letters = re.findall(r"[A-Za-z]", text)
    if len(letters) >= 10:
        upper_ratio = sum(1 for ch in letters if ch.isupper()) / len(letters)
        if upper_ratio > 0.85:
            return ""
    return text


def _text_similarity(a: str, b: str) -> float:
    a_clean = re.sub(r"[^a-z0-9\u0400-\u04ff\u3040-\u30ff\u4e00-\u9fff]+", "", a.lower())
    b_clean = re.sub(r"[^a-z0-9\u0400-\u04ff\u3040-\u30ff\u4e00-\u9fff]+", "", b.lower())
    if not a_clean or not b_clean:
        return 0.0
    if a_clean == b_clean:
        return 1.0
    return difflib.SequenceMatcher(None, a_clean, b_clean).ratio()


def generate_srt_ocr(
    video_path: str,
    output_srt: str,
    sample_fps: float = 2.0,
    crop_bottom_ratio: float = 0.24,
    min_confidence: float = 0.72,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[dict], None]] = None,
    cue_cb: Optional[Callable[[SrtCue], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> str:
    """
    Extract hardcoded (burned-in) subtitles from the bottom band of a video into an SRT file.
    Pipes cropped BGR frames directly from FFmpeg, detects dark-outlined bright subtitle text,
    skips unchanged frames, runs RapidOCR (no angle-cls, multi-threaded), and merges temporal cues.
    """
    log = log_cb or (lambda _m: None)
    prog = progress_cb or (lambda _d: None)
    on_cue = cue_cb or (lambda _c: None)
    check_cancel(cancel_event)

    ffmpeg = find_executable("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg олдсонгүй.")

    try:
        import cv2
        import numpy as np
        from rapidocr_onnxruntime import RapidOCR
    except ImportError as e:
        raise RuntimeError(
            "OCR сан суугаагүй байна (`pip install rapidocr-onnxruntime opencv-python-headless`)."
        ) from e

    meta = probe_video_metadata(video_path)
    width = int(meta.get("width") or 0)
    height = int(meta.get("height") or 0)
    duration = max(1.0, float(meta.get("duration") or 0.0))
    if width <= 0 or height <= 0:
        raise RuntimeError("Видеоны хэмжээг уншиж чадсангүй (ffprobe).")

    crop_ratio = min(0.42, max(0.12, float(crop_bottom_ratio)))
    crop_h = max(32, int(round(height * crop_ratio)) // 2 * 2)
    crop_y = max(0, height - crop_h)
    # Trim extreme left/right 5% margins (channel logos/watermarks)
    crop_x = int(round(width * 0.05)) // 2 * 2
    crop_w = max(64, (width - 2 * crop_x) // 2 * 2)

    # Cap OCR frame width at 860px for 2-3x faster inference while keeping text crisp
    out_w = min(crop_w, 860) // 2 * 2
    out_h = max(32, int(round(crop_h * (out_w / crop_w))) // 2 * 2)

    fps = max(0.5, min(4.0, float(sample_fps)))
    total_frames_est = max(1, int(round(duration * fps)))
    frame_bytes = out_w * out_h * 3

    log(
        f"👁️ Video OCR эхэллээ: {out_w}x{out_h} доод бүс ({int(crop_ratio * 100)}%), "
        f"{fps:.1f} fps (~{total_frames_est} фрэйм)..."
    )

    cpu_threads = max(2, min(8, (os.cpu_count() or 4)))
    ocr_engine = RapidOCR(use_cls=False, intra_op_num_threads=cpu_threads)
    outline_kernel = np.ones((7, 7), np.uint8)

    vf = f"fps={fps},crop={crop_w}:{crop_h}:{crop_x}:{crop_y}"
    if out_w != crop_w or out_h != crop_h:
        vf += f",scale={out_w}:{out_h}"

    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel", "error",
        "-i", video_path,
        "-vf", vf,
        "-f", "rawvideo",
        "-pix_fmt", "bgr24",
        "-",
    ]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        **_subprocess_kwargs(),
    )

    cues: list[SrtCue] = []
    active_start: Optional[float] = None
    active_end: float = 0.0
    active_text: str = ""
    active_score: float = 0.0
    active_hits: int = 0

    prev_thumb = None
    last_ocr_text = ""
    last_ocr_score = 0.0
    frames_since_ocr = 0
    ocr_calls = 0

    def flush_active(next_start: Optional[float] = None):
        nonlocal active_start, active_end, active_text, active_score, active_hits
        if active_start is None or not active_text:
            active_start = None
            return
        dur = active_end - active_start
        # Require at least 2 matching frames (filters out brief panning background labels)
        if active_hits >= 2 or (dur >= 0.55 and active_score >= 0.85):
            padded_end = active_end + (0.35 / fps)
            if next_start is not None:
                padded_end = min(padded_end, max(active_start + 0.25, next_start - 0.04))
            cue = SrtCue(
                index=len(cues) + 1,
                start=active_start,
                end=max(active_start + 0.35, padded_end),
                text=active_text,
            )
            cues.append(cue)
            on_cue(cue)
        active_start = None
        active_text = ""
        active_score = 0.0
        active_hits = 0

    try:
        assert proc.stdout is not None
        frame_idx = 0
        while True:
            check_cancel(cancel_event)
            raw = proc.stdout.read(frame_bytes)
            if not raw or len(raw) < frame_bytes:
                break

            t_sec = frame_idx / fps
            frame_idx += 1

            frame = np.frombuffer(raw, dtype=np.uint8).reshape((out_h, out_w, 3))

            # Detect bright white/yellow text pixels that sit adjacent to a dark subtitle outline
            hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
            v_chan = hsv[:, :, 2]
            s_chan = hsv[:, :, 1]
            h_chan = hsv[:, :, 0]
            bright_white = (v_chan > 190) & (s_chan < 80)
            bright_yellow = (v_chan > 190) & (h_chan >= 15) & (h_chan <= 40)
            bright_mask = (bright_white | bright_yellow).astype(np.uint8) * 255
            dark_mask = (v_chan < 85).astype(np.uint8) * 255
            dark_near = cv2.dilate(dark_mask, outline_kernel, iterations=1)
            outlined_mask = cv2.bitwise_and(bright_mask, dark_near)

            outlined_ratio = float(np.count_nonzero(outlined_mask)) / float(outlined_mask.size)
            thumb = cv2.resize(outlined_mask, (140, 32), interpolation=cv2.INTER_AREA)

            need_ocr = False
            if outlined_ratio < 0.0012:
                curr_text = ""
                curr_score = 0.0
                prev_thumb = thumb
                last_ocr_text = ""
                last_ocr_score = 0.0
                frames_since_ocr = 0
            else:
                if prev_thumb is None:
                    need_ocr = True
                else:
                    diff = float(np.mean(cv2.absdiff(thumb, prev_thumb)))
                    if diff > 6.0 or frames_since_ocr >= int(fps * 4.0):
                        need_ocr = True

                if need_ocr:
                    ocr_calls += 1
                    frames_since_ocr = 0
                    prev_thumb = thumb
                    result, _ = ocr_engine(frame)
                    lines_found = []
                    scores = []
                    if result:
                        items = []
                        for box, txt, conf in result:
                            c = float(conf)
                            if c < min_confidence:
                                continue
                            xs = [pt[0] for pt in box]
                            ys = [pt[1] for pt in box]
                            cy = sum(ys) / len(ys)
                            cx = min(xs)
                            items.append((cy, cx, txt.strip(), c))
                        items.sort(key=lambda it: (round(it[0] / max(10, out_h * 0.14)), it[1]))

                        grouped: list[list[tuple]] = []
                        line_tol = max(12.0, out_h * 0.14)
                        for it in items:
                            if not grouped or abs(it[0] - grouped[-1][0][0]) > line_tol:
                                grouped.append([it])
                            else:
                                grouped[-1].append(it)
                        for grp in grouped:
                            grp.sort(key=lambda it: it[1])
                            line_str = " ".join(it[2] for it in grp if it[2])
                            if line_str:
                                lines_found.append(line_str)
                                scores.extend(it[3] for it in grp)

                    curr_text = _normalize_ocr_text("\n".join(lines_found))
                    curr_score = (sum(scores) / len(scores)) if scores else 0.0
                    last_ocr_text = curr_text
                    last_ocr_score = curr_score
                else:
                    frames_since_ocr += 1
                    curr_text = last_ocr_text
                    curr_score = last_ocr_score

            # Update active cue state machine
            if not curr_text:
                if active_start is not None:
                    flush_active(next_start=t_sec)
            else:
                if active_start is None:
                    active_start = t_sec
                    active_end = t_sec + (1.0 / fps)
                    active_text = curr_text
                    active_score = curr_score
                    active_hits = 1
                else:
                    sim = _text_similarity(active_text, curr_text)
                    if sim >= 0.78:
                        active_end = t_sec + (1.0 / fps)
                        active_hits += 1
                        if (len(curr_text) * curr_score) > (len(active_text) * active_score * 1.02):
                            active_text = curr_text
                            active_score = curr_score
                    else:
                        flush_active(next_start=t_sec)
                        active_start = t_sec
                        active_end = t_sec + (1.0 / fps)
                        active_text = curr_text
                        active_score = curr_score
                        active_hits = 1

            if frame_idx % max(1, int(fps * 2)) == 0:
                pct = min(99.0, (frame_idx / total_frames_est) * 99.0)
                prog({
                    "stage": "ocr",
                    "done": int(t_sec),
                    "total": int(duration),
                    "percent": pct,
                    "cues": len(cues),
                    "ocr_calls": ocr_calls,
                })

        flush_active(next_start=None)
    finally:
        try:
            if proc.stdout:
                proc.stdout.close()
        except Exception:
            pass
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()

    write_srt_file(cues, output_srt)
    prog({
        "stage": "done",
        "done": int(duration),
        "total": int(duration),
        "percent": 100.0,
        "cues": len(cues),
        "ocr_calls": ocr_calls,
    })
    log(f"✅ Video OCR SRT үүслээ: {os.path.basename(output_srt)} ({len(cues)} мөр, {ocr_calls} OCR дуудалт)")
    return output_srt


# ---------------------------------------------------------------------------
# SRT Auto-Translator (e.g., EN/JA -> Mongolian)
# ---------------------------------------------------------------------------

def _translate_batch_clients5(
    client: httpx.Client,
    texts: list[str],
    source_lang: str,
    target_lang: str,
) -> list[str]:
    """Translate a batch of strings 1-to-1 using Google's dict-chrome-ex endpoint."""
    params = [("client", "dict-chrome-ex"), ("sl", source_lang), ("tl", target_lang)]
    for t in texts:
        params.append(("q", t))
    resp = client.get("https://clients5.google.com/translate_a/t", params=params)
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, list) or len(data) != len(texts):
        raise ValueError(f"Unexpected translate response length: {type(data)}")
    out: list[str] = []
    for item, orig in zip(data, texts):
        if isinstance(item, list) and item:
            out.append(str(item[0]).strip() or orig)
        elif isinstance(item, str):
            out.append(item.strip() or orig)
        else:
            out.append(orig)
    return out


def translate_srt_file(
    input_srt: str,
    output_srt: str,
    target_lang: str = "mn",
    source_lang: str = "auto",
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[dict], None]] = None,
    cue_cb: Optional[Callable[[SrtCue], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> str:
    """
    Translate an SRT file to target_lang (default Mongolian 'mn') while preserving
    exact index numbering and timestamps. Uses 1-to-1 multi-query batching.
    """
    log = log_cb or (lambda _m: None)
    prog = progress_cb or (lambda _d: None)
    on_cue = cue_cb or (lambda _c: None)
    check_cancel(cancel_event)

    with open(input_srt, "r", encoding="utf-8", errors="replace") as f:
        cues, _fmt = parse_any_subtitle_text(f.read())

    if not cues:
        raise RuntimeError("Орчуулах хадмалын файл (.srt/.vtt/.ass) хоосон эсвэл буруу форматтай байна.")

    total = len(cues)
    log(f"🌍 SRT орчуулж эхэллээ ({source_lang} → {target_lang}): нийт {total} мөр...")

    # Pack into GET-safe batches (~1400 raw chars or max 15 cues per request)
    batches: list[list[SrtCue]] = []
    cur_batch: list[SrtCue] = []
    cur_len = 0
    for cue in cues:
        t_flat = re.sub(r"\s+", " ", cue.text).strip()
        if cur_batch and (len(cur_batch) >= 15 or cur_len + len(t_flat) + 8 > 1400):
            batches.append(cur_batch)
            cur_batch = []
            cur_len = 0
        cur_batch.append(cue)
        cur_len += len(t_flat) + 8
    if cur_batch:
        batches.append(cur_batch)

    translated_cues: list[SrtCue] = []
    done = 0
    failed_batches = 0

    with httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=20.0, follow_redirects=True) as client:
        for batch in batches:
            check_cancel(cancel_event)
            texts = [re.sub(r"\s+", " ", c.text).strip() for c in batch]
            results: Optional[list[str]] = None

            for attempt in range(3):
                check_cancel(cancel_event)
                try:
                    results = _translate_batch_clients5(client, texts, source_lang, target_lang)
                    break
                except Exception as e:
                    if attempt < 2:
                        time.sleep(0.7 * (attempt + 1))
                    else:
                        log(f"⚠️ Багц орчуулахад алдаа ({e}), нэг бүрчлэн оролдож байна...")

            # Per-cue fallback if batch failed
            if results is None:
                results = []
                batch_had_err = False
                for orig in texts:
                    check_cancel(cancel_event)
                    try:
                        one = _translate_batch_clients5(client, [orig], source_lang, target_lang)
                        results.append(one[0])
                    except Exception:
                        batch_had_err = True
                        results.append(orig)
                    time.sleep(0.15)
                if batch_had_err:
                    failed_batches += 1

            for cue, tr_text in zip(batch, results):
                new_cue = SrtCue(index=cue.index, start=cue.start, end=cue.end, text=tr_text)
                translated_cues.append(new_cue)
                on_cue(new_cue)
                done += 1

            prog({
                "stage": "translate",
                "done": done,
                "total": total,
                "percent": min(99.0, (done / total) * 99.0),
            })
            time.sleep(0.15)

    write_srt_file(translated_cues, output_srt)
    prog({"stage": "done", "done": total, "total": total, "percent": 100.0})
    if failed_batches:
        log(f"⚠️ Зарим хэсэг орчуулагдаж чадаагүй ({failed_batches} багц), үлдсэн нь хадгалагдлаа.")
    _tr_names = {
        "mn": "Монгол", "es": "Испани", "en": "Англи", "ja": "Япон",
        "ru": "Орос", "ko": "Солонгос", "fr": "Франц", "de": "Герман",
    }
    tgt_label = _tr_names.get((target_lang or "").lower(), (target_lang or "SRT").upper())
    log(f"✅ {tgt_label} SRT амжилттай хадгалагдлаа: {os.path.basename(output_srt)} ({len(translated_cues)} мөр)")
    return output_srt


# ---------------------------------------------------------------------------
# Quick CLI Entry Point (for scripting / verification)
# ---------------------------------------------------------------------------

def _cli_main():
    import argparse

    parser = argparse.ArgumentParser(description="MYTOON Video & SRT Downloader CLI")
    parser.add_argument("url", help="Video URL (hanime.tv or yt-dlp supported URL) or local video path")
    parser.add_argument("-o", "--out", default=os.path.join(os.path.expanduser("~"), "Downloads", "MYTOON-Video"))
    parser.add_argument("-q", "--quality", default="720p", help="Quality label (e.g. 720p, 480p, 360p)")
    parser.add_argument("--mode", choices=["both", "video", "srt"], default="both")
    parser.add_argument("--srt-method", choices=["whisper", "ocr"], default="whisper")
    parser.add_argument("--whisper-model", default="small")
    parser.add_argument("--whisper-lang", default="ja")
    parser.add_argument("--whisper-task", choices=["translate", "transcribe"], default="translate")
    parser.add_argument("--translate-mn", action="store_true")
    parser.add_argument("--threads", type=int, default=8)
    args = parser.parse_args()

    def log(msg):
        print(msg, flush=True)

    os.makedirs(args.out, exist_ok=True)
    video_path = None
    temp_video = False

    if os.path.exists(args.url):
        video_path = os.path.abspath(args.url)
        stem = os.path.splitext(os.path.basename(video_path))[0]
    else:
        info = extract_video_info(args.url, log_cb=log)
        stem = sanitize_filename(info["title"])
        playable = [q for q in info["qualities"] if not q.get("locked")]
        chosen = next((q for q in playable if q["label"].lower() == args.quality.lower()), playable[0])
        if args.mode == "srt" and args.srt_method == "whisper":
            # Lowest quality is fastest when we only need audio
            chosen = min(playable, key=lambda q: q.get("height") or 9999)
        target_mp4 = os.path.join(
            tempfile.gettempdir() if args.mode == "srt" else args.out,
            f"{stem}_{chosen['label']}.mp4",
        )
        temp_video = args.mode == "srt"
        if info["site"] == "hanime.tv":
            video_path = download_hls_video(
                chosen["url"],
                target_mp4,
                m3u8_text=info.get("m3u8_cache", {}).get(chosen["label"]),
                threads=args.threads,
                log_cb=log,
            )
        else:
            video_path, _ = download_ytdlp_video(
                args.url,
                os.path.dirname(target_mp4),
                stem,
                quality_height=chosen.get("height"),
                log_cb=log,
            )

    if args.mode in ("both", "srt") and video_path:
        srt_path = os.path.join(args.out, f"{stem}.srt")
        if args.srt_method == "ocr":
            generate_srt_ocr(video_path, srt_path, log_cb=log)
        else:
            generate_srt_whisper(
                video_path,
                srt_path,
                model_size=args.whisper_model,
                language=args.whisper_lang,
                task=args.whisper_task,
                log_cb=log,
            )
        if args.translate_mn:
            mn_path = os.path.join(args.out, f"{stem}.mn.srt")
            translate_srt_file(srt_path, mn_path, target_lang="mn", log_cb=log)

    if temp_video and video_path and os.path.exists(video_path):
        os.remove(video_path)


if __name__ == "__main__":
    _cli_main()
