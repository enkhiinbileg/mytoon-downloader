"""
MYTOON Video Studio — Desktop GUI (Video & SRT Downloader)
Dark Studio Edition UI matching MYTOON Pro.
"""

from __future__ import annotations

import ctypes
import io
import json
import os
import queue
import re
import sys
import tempfile
import threading
import time
from tkinter import filedialog, messagebox
from typing import Optional

import customtkinter as ctk
import httpx
from PIL import Image

import video_core as core

# Fix Taskbar Icon for Windows
try:
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("mytoon.video.studio.v1")
except Exception:
    pass

ctk.set_appearance_mode("Dark")
ctk.set_default_color_theme("blue")

APP_DATA_DIR = os.path.join(os.getenv("LOCALAPPDATA") or os.path.expanduser("~"), "MYTOON-VideoStudio")
SETTINGS_PATH = os.path.join(APP_DATA_DIR, "settings.json")
HANIME_SESSION_PATH = os.path.join(APP_DATA_DIR, "hanime_session.json")
BROWSER_PROFILE_DIR = os.path.join(APP_DATA_DIR, "chrome_profile")

DEFAULT_SETTINGS = {
    "save_path": os.path.join(os.path.expanduser("~"), "Downloads", "MYTOON-Video"),
    "mode": "Видео + SRT",
    "quality": "1080p",
    "threads": "8",
    "srt_lang": "Англи / Япон (EN/JA)",
    "srt_method": "Whisper AI",
    "whisper_mode": "Япон дуу → Англи SRT",
    "whisper_model": "small",
    "whisper_device": "auto",
    "ocr_fps": "2.0",
    "ocr_crop": "24%",
    "translate_mn": False,
    "resume": True,
    "organize_folders": True,
}

SUB_LANG_MODES = {
    "Англи / Япон (EN/JA)": {
        "allowed": {"en", "ja"},
        "ytdlp": "en,en-.*,en_.*,eng,ja,ja-.*,ja_.*,jpn",
    },
    "Зөвхөн Англи (EN)": {
        "allowed": {"en"},
        "ytdlp": "en,en-.*,en_.*,eng",
    },
    "Зөвхөн Япон (JA)": {
        "allowed": {"ja"},
        "ytdlp": "ja,ja-.*,ja_.*,jpn",
    },
    "Бүх хэл": {
        "allowed": None,
        "ytdlp": "en,en-.*,en_.*,eng,ja,ja-.*,ja_.*,jpn,mn,mn-.*",
    },
}

WHISPER_MODES = {
    "Япон дуу → Англи SRT": ("ja", "translate"),
    "Япон дуу → Япон SRT": ("ja", "transcribe"),
    "Англи дуу → Англи SRT": ("en", "transcribe"),
    "Автомат → Англи SRT": ("auto", "translate"),
    "Автомат хэл (Transcribe)": ("auto", "transcribe"),
}


def resource_path(relative_path: str) -> str:
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, relative_path)


class VideoDownloaderGUI(ctk.CTk):
    def __init__(self, allow_home: bool = False):
        self._ui_queue: queue.Queue = queue.Queue()
        self.allow_home = allow_home
        self.return_to_home = False
        self._closing = False
        super().__init__()
        self._drain_after_id = super().after(30, self._drain_ui_queue)

        self.title("MYTOON Video Studio — Video & SRT Downloader")
        self.geometry("1260x860")
        self.minsize(1060, 740)
        self.configure(fg_color="#06070A")

        # Studio Dark Design Tokens (matching MYTOON Pro)
        self.CRIMSON = "#E61919"
        self.CRIMSON_DARK = "#A81212"
        self.BG_PANEL = "#0B0D13"
        self.BG_CARD = "#12151E"
        self.SURFACE = "#171B26"
        self.BORDER = "#222736"
        self.TEXT_MAIN = "#F1F5F9"
        self.TEXT_MUTED = "#94A3B8"
        self.GREEN = "#10B981"
        self.AMBER = "#F59E0B"
        self.BLUE = "#3B82F6"

        os.makedirs(APP_DATA_DIR, exist_ok=True)
        self.settings = self.load_settings()

        # Runtime state
        self.working = False
        self.capturing = False
        self.cancel_event = threading.Event()
        self.capture_stop_event = threading.Event()
        self.verified_info: Optional[dict] = None
        self.parsed_extra_headers: dict[str, str] = {}
        self.local_video_path: Optional[str] = None
        self.last_output_dir: Optional[str] = None
        self.last_srt_path: Optional[str] = None
        self._poster_ctk_image = None
        self._task_started_at = 0.0
        self._srt_preview_lines = 0

        # Detect hardware once in background or quickly
        _, _, self.hw_label = core.detect_whisper_device("auto")

        # Root Grid Layout (Sidebar + Main Workspace)
        self.grid_columnconfigure(0, weight=0)
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        self._build_sidebar()
        self._build_workspace()
        self._on_srt_method_changed(self.srt_method_combo.get())
        self._refresh_hanime_badge()
        self._refresh_chrome_badge()
        self._bridge_server = None
        self._start_extension_bridge()
        self.protocol("WM_DELETE_WINDOW", self.on_close)

    # ------------------------------------------------------------------
    # Thread-safe UI Queue
    # ------------------------------------------------------------------
    def after(self, ms, func=None, *args):
        if func is None:
            return super().after(ms)
        if not ms:
            self._ui_queue.put((0, func, args))
            return None
        if threading.current_thread() is threading.main_thread():
            return super().after(ms, func, *args)
        self._ui_queue.put((ms, func, args))
        return None

    def _drain_ui_queue(self):
        if getattr(self, "_closing", False):
            return
        try:
            for _ in range(100):
                ms, func, args = self._ui_queue.get_nowait()
                if ms and ms > 0:
                    super().after(ms, func, *args)
                else:
                    try:
                        func(*args)
                    except Exception as ui_err:
                        print(f"[UI Queue Error] {ui_err}", file=sys.stderr)
        except queue.Empty:
            pass
        if not getattr(self, "_closing", False):
            try:
                if self.winfo_exists():
                    self._drain_after_id = super().after(30, self._drain_ui_queue)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Settings Persistence
    # ------------------------------------------------------------------
    def load_settings(self) -> dict:
        data = dict(DEFAULT_SETTINGS)
        try:
            if os.path.exists(SETTINGS_PATH):
                with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    data.update(loaded)
        except Exception:
            pass
        return data

    def save_settings(self, *_args):
        try:
            q_val = self.quality_menu.get()
            if q_val not in ("1080p", "720p", "480p", "360p"):
                q_val = self.settings.get("quality", DEFAULT_SETTINGS["quality"])
                if q_val not in ("1080p", "720p", "480p", "360p"):
                    q_val = DEFAULT_SETTINGS["quality"]
            data = {
                "save_path": self.path_entry.get().strip() or DEFAULT_SETTINGS["save_path"],
                "mode": self.mode_combo.get(),
                "quality": q_val,
                "threads": self.threads_combo.get(),
                "srt_lang": self.srt_lang_menu.get(),
                "srt_method": self.srt_method_combo.get(),
                "whisper_mode": self.whisper_mode_menu.get(),
                "whisper_model": self.whisper_model_menu.get(),
                "whisper_device": self.whisper_device_combo.get(),
                "ocr_fps": self.ocr_fps_combo.get(),
                "ocr_crop": self.ocr_crop_combo.get(),
                "translate_mn": False,
                "resume": bool(self.resume_var.get()),
                "organize_folders": bool(self.organize_folders_var.get()),
            }
            self.settings = data
            with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def on_close(self):
        self._closing = True
        aid = getattr(self, "_drain_after_id", None)
        if aid is not None:
            try:
                self.after_cancel(aid)
            except Exception:
                pass
            self._drain_after_id = None
        self.save_settings()
        self.cancel_event.set()
        self.capture_stop_event.set()
        srv = getattr(self, "_bridge_server", None)
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
            self._bridge_server = None
        try:
            for aid in self.tk.splitlist(self.tk.call("after", "info")):
                try:
                    self.tk.call("after", "cancel", aid)
                except Exception:
                    pass
        except Exception:
            pass
        self.destroy()

    def go_home(self):
        if self.working or self.capturing:
            ok = messagebox.askyesno(
                "Үндсэн цэс рүү буцах",
                "Одоо хийгдэж байгаа үйлдлийг зогсоогоод үндсэн цэс рүү буцах уу?",
            )
            if not ok:
                return
        self.return_to_home = True
        self.on_close()

    # ------------------------------------------------------------------
    # Build Sidebar
    # ------------------------------------------------------------------
    def _build_sidebar(self):
        self.sidebar_container = ctk.CTkFrame(
            self, width=385, corner_radius=0, fg_color=self.BG_PANEL,
            border_width=1, border_color="#181C26",
        )
        self.sidebar_container.grid(row=0, column=0, sticky="nsew")
        self.sidebar_container.grid_propagate(False)
        self.sidebar_container.grid_columnconfigure(0, weight=1)
        self.sidebar_container.grid_rowconfigure(1, weight=1)

        # Brand Header
        brand = ctk.CTkFrame(self.sidebar_container, fg_color="transparent")
        brand.grid(row=0, column=0, padx=18, pady=(16, 8), sticky="ew")
        brand.grid_columnconfigure(1, weight=1)

        try:
            logo_path = resource_path("logo.png")
            if os.path.exists(logo_path):
                logo_img = Image.open(logo_path)
                ico_path = resource_path("logo.ico")
                if os.path.exists(ico_path):
                    self.after(200, lambda p=ico_path: self.iconbitmap(p) if not self._closing and self.winfo_exists() and os.path.exists(p) else None)
                ctk_logo = ctk.CTkImage(light_image=logo_img, dark_image=logo_img, size=(62, 38))
                ctk.CTkLabel(brand, image=ctk_logo, text="").grid(row=0, column=0, rowspan=2, padx=(0, 12), sticky="w")
            else:
                ctk.CTkLabel(
                    brand, text="V", width=44, height=44, corner_radius=10,
                    fg_color=self.CRIMSON, font=ctk.CTkFont(family="Segoe UI", size=22, weight="bold"),
                    text_color="white",
                ).grid(row=0, column=0, rowspan=2, padx=(0, 12), sticky="w")
        except Exception:
            pass

        ctk.CTkLabel(
            brand, text="MYTOON VIDEO", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=19, weight="bold"), text_color="white",
        ).grid(row=0, column=1, sticky="sw")

        ctk.CTkLabel(
            brand, text="VIDEO & SRT STUDIO v1.0", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color=self.CRIMSON,
        ).grid(row=1, column=1, sticky="nw")

        if self.allow_home:
            self.home_button = ctk.CTkButton(
                brand,
                text="← Цэс",
                width=64,
                height=30,
                corner_radius=8,
                fg_color=self.SURFACE,
                hover_color="#252B3B",
                border_width=1,
                border_color="#2E364A",
                font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
                text_color=self.TEXT_MAIN,
                command=self.go_home,
            )
            self.home_button.grid(row=0, column=2, rowspan=2, padx=(6, 0), sticky="e")

        # Scrollable Sidebar Content
        self.sidebar = ctk.CTkScrollableFrame(
            self.sidebar_container, width=360, corner_radius=0, fg_color="transparent",
            scrollbar_button_color="#1E2330", scrollbar_button_hover_color="#2D3548",
        )
        self.sidebar.grid(row=1, column=0, sticky="nsew", padx=2, pady=(0, 6))
        self.sidebar.grid_columnconfigure(0, weight=1)

        # --- CARD 1: URL Input & Local File Tools ---
        url_card = ctk.CTkFrame(
            self.sidebar, corner_radius=14, fg_color=self.BG_CARD,
            border_width=1, border_color=self.BORDER,
        )
        url_card.grid(row=0, column=0, padx=12, pady=(6, 8), sticky="ew")
        url_card.grid_columnconfigure(0, weight=1)

        url_hdr = ctk.CTkFrame(url_card, fg_color="transparent")
        url_hdr.grid(row=0, column=0, padx=14, pady=(12, 6), sticky="ew")
        url_hdr.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            url_hdr, text="ВИДЕО ХАЯГ (URL / .m3u8 / cURL)", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color=self.TEXT_MUTED,
        ).grid(row=0, column=0, sticky="w")

        hdr_btns = ctk.CTkFrame(url_hdr, fg_color="transparent")
        hdr_btns.grid(row=0, column=1, sticky="e")

        ctk.CTkButton(
            hdr_btns, text="? Заавар", width=62, height=24, corner_radius=6,
            command=self.show_stream_guide, fg_color="#0F172A", hover_color="#1E293B",
            border_width=1, border_color="#334155",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color="#60A5FA",
        ).pack(side="left", padx=(0, 5))

        ctk.CTkButton(
            hdr_btns, text="Хуулж шалгах", width=94, height=24, corner_radius=6,
            command=self.paste_url_and_verify, fg_color=self.SURFACE, hover_color="#252B3B",
            border_width=1, border_color="#2E364A",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color="#E2E8F0",
        ).pack(side="left")

        url_row = ctk.CTkFrame(url_card, fg_color="transparent")
        url_row.grid(row=1, column=0, padx=14, pady=(0, 6), sticky="ew")
        url_row.grid_columnconfigure(0, weight=1)

        self.url_entry = ctk.CTkEntry(
            url_row, placeholder_text="hanime.tv / .m3u8 / .mp4 / Copy as cURL...", height=38,
            fg_color="#090B10", border_color="#262C3D", corner_radius=9,
            font=ctk.CTkFont(family="Segoe UI", size=12), text_color="white",
        )
        self.url_entry.grid(row=0, column=0, padx=(0, 6), sticky="ew")
        self.url_entry.bind("<Return>", lambda _e: self.verify_url())

        self.verify_button = ctk.CTkButton(
            url_row, text="Шалгах", width=72, height=38, corner_radius=9,
            command=self.verify_url, fg_color=self.CRIMSON, hover_color=self.CRIMSON_DARK,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
        )
        self.verify_button.grid(row=0, column=1, sticky="e")

        # Optional Referer & Custom Filename (for direct .m3u8 / .mp4 from any browser)
        extra_row = ctk.CTkFrame(url_card, fg_color="transparent")
        extra_row.grid(row=2, column=0, padx=14, pady=(0, 8), sticky="ew")
        extra_row.grid_columnconfigure(0, weight=1)
        extra_row.grid_columnconfigure(1, weight=1)

        self.referer_entry = ctk.CTkEntry(
            extra_row, placeholder_text="Referer (заавал биш)", height=30,
            fg_color="#090B10", border_color="#222736", corner_radius=7,
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color="#CBD5E1",
        )
        self.referer_entry.grid(row=0, column=0, padx=(0, 4), sticky="ew")

        self.custom_name_entry = ctk.CTkEntry(
            extra_row, placeholder_text="Файлын нэр (заавал биш)", height=30,
            fg_color="#090B10", border_color="#222736", corner_radius=7,
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color="#CBD5E1",
        )
        self.custom_name_entry.grid(row=0, column=1, padx=(4, 0), sticky="ew")

        # Persistent Chrome Session Status + Controls
        chrome_status_row = ctk.CTkFrame(url_card, fg_color="transparent")
        chrome_status_row.grid(row=3, column=0, padx=14, pady=(2, 4), sticky="ew")
        chrome_status_row.grid_columnconfigure(0, weight=1)

        self.chrome_status_label = ctk.CTkLabel(
            chrome_status_row, text="○ Chrome: Нэвтрээгүй", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color=self.TEXT_MUTED,
        )
        self.chrome_status_label.grid(row=0, column=0, sticky="w")

        self.chrome_clear_btn = ctk.CTkButton(
            chrome_status_row, text="Цэвэрлэх", width=62, height=20, corner_radius=6,
            command=self.clear_chrome_session, fg_color="transparent", hover_color="#2A1215",
            border_width=1, border_color="#3F2428",
            font=ctk.CTkFont(family="Segoe UI", size=10), text_color="#FCA5A5",
        )
        self.chrome_clear_btn.grid(row=0, column=1, sticky="e")

        chrome_row = ctk.CTkFrame(url_card, fg_color="transparent")
        chrome_row.grid(row=4, column=0, padx=14, pady=(0, 8), sticky="ew")
        chrome_row.grid_columnconfigure(0, weight=3)
        chrome_row.grid_columnconfigure(1, weight=2)
        chrome_row.grid_columnconfigure(2, weight=1)

        self.browser_capture_btn = ctk.CTkButton(
            chrome_row, text="🌐 Chrome-оор нэвтрэх", height=34, corner_radius=8,
            command=self.open_chrome_login, fg_color="#1D4ED8", hover_color="#1E40AF",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"), text_color="white",
        )
        self.browser_capture_btn.grid(row=0, column=0, padx=(0, 4), sticky="ew")

        self.chrome_grab_btn = ctk.CTkButton(
            chrome_row, text="📥 Табаас авах", height=34, corner_radius=8,
            command=self.grab_chrome_tab_and_verify, fg_color="#0F2922", hover_color="#134E4A",
            border_width=1, border_color="#059669", state="disabled",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color="#34D399",
        )
        self.chrome_grab_btn.grid(row=0, column=1, padx=(2, 4), sticky="ew")

        self.chrome_close_btn = ctk.CTkButton(
            chrome_row, text="✓ Хаах", width=56, height=34, corner_radius=8,
            command=self.close_chrome_login, fg_color=self.SURFACE, hover_color="#252B3B",
            border_width=1, border_color="#2E364A", state="disabled",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color="#CBD5E1",
        )
        self.chrome_close_btn.grid(row=0, column=2, sticky="ew")

        # Full Series / All Episodes Batch Button
        self.series_btn = ctk.CTkButton(
            url_card, text="📚 Цувралын бүх ангийг хайх / татах", height=34, corner_radius=8,
            command=self.open_series_downloader, fg_color="#312E81", hover_color="#3730A3",
            border_width=1, border_color="#6366F1",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"), text_color="#E0E7FF",
        )
        self.series_btn.grid(row=5, column=0, padx=14, pady=(0, 8), sticky="ew")

        # Quick local tools + Extension row
        local_row = ctk.CTkFrame(url_card, fg_color="transparent")
        local_row.grid(row=6, column=0, padx=14, pady=(0, 12), sticky="ew")
        local_row.grid_columnconfigure(0, weight=1)
        local_row.grid_columnconfigure(1, weight=1)
        local_row.grid_columnconfigure(2, weight=1)

        self.pick_local_video_btn = ctk.CTkButton(
            local_row, text="🎬 Локал", height=30, corner_radius=7,
            command=self.pick_local_video, fg_color=self.SURFACE, hover_color="#252B3B",
            border_width=1, border_color="#2E364A",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"), text_color="#CBD5E1",
        )
        self.pick_local_video_btn.grid(row=0, column=0, padx=(0, 3), sticky="ew")

        self.translate_existing_srt_btn = ctk.CTkButton(
            local_row, text="🌍 Орчуулах", height=30, corner_radius=7,
            command=self.translate_existing_srt, fg_color=self.SURFACE, hover_color="#252B3B",
            border_width=1, border_color="#2E364A",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"), text_color="#34D399",
        )
        self.translate_existing_srt_btn.grid(row=0, column=1, padx=3, sticky="ew")

        self.ext_setup_btn = ctk.CTkButton(
            local_row, text="🧩 Extension", height=30, corner_radius=7,
            command=self.show_extension_setup, fg_color=self.SURFACE, hover_color="#252B3B",
            border_width=1, border_color="#2E364A",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color="#94A3B8",
        )
        self.ext_setup_btn.grid(row=0, column=2, padx=(3, 0), sticky="ew")

        # --- CARD 2: Media Preview Card ---
        info_card = ctk.CTkFrame(
            self.sidebar, corner_radius=14, fg_color=self.BG_CARD,
            border_width=1, border_color=self.BORDER,
        )
        info_card.grid(row=1, column=0, padx=12, pady=6, sticky="ew")
        info_card.grid_columnconfigure(0, weight=1)

        badge_row = ctk.CTkFrame(info_card, fg_color="transparent")
        badge_row.grid(row=0, column=0, padx=14, pady=(10, 4), sticky="ew")
        badge_row.grid_columnconfigure(0, weight=1)

        self.site_badge_label = ctk.CTkLabel(
            badge_row, text="● МЭДЭЭЛЭЛ ХҮЛЭЭГДЭЖ БАЙНА", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color=self.TEXT_MUTED,
        )
        self.site_badge_label.grid(row=0, column=0, sticky="w")

        self.hw_badge_label = ctk.CTkLabel(
            badge_row, text=self.hw_label, anchor="e",
            font=ctk.CTkFont(family="Consolas", size=10, weight="bold"),
            text_color="#34D399" if "CUDA" in self.hw_label else self.AMBER,
        )
        self.hw_badge_label.grid(row=0, column=1, sticky="e")

        self.preview_image_label = ctk.CTkLabel(
            info_card, text="Хаяг оруулаад 'Шалгах' дарна уу", width=310, height=150,
            fg_color="#080A0F", corner_radius=10,
            font=ctk.CTkFont(family="Segoe UI", size=12), text_color="#475569",
        )
        self.preview_image_label.grid(row=1, column=0, padx=14, pady=4, sticky="ew")

        self.video_title_label = ctk.CTkLabel(
            info_card, text="Мэдээлэл байхгүй", anchor="w", justify="left",
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            text_color=self.TEXT_MAIN, wraplength=310,
        )
        self.video_title_label.grid(row=2, column=0, padx=14, pady=(6, 2), sticky="ew")

        self.video_meta_label = ctk.CTkLabel(
            info_card, text="Үргэлжлэх хугацаа: —  |  Хадмал: —", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color=self.TEXT_MUTED,
        )
        self.video_meta_label.grid(row=3, column=0, padx=14, pady=(0, 12), sticky="ew")

        # --- CARD 3: Download Settings ---
        dl_card = ctk.CTkFrame(
            self.sidebar, corner_radius=14, fg_color=self.BG_CARD,
            border_width=1, border_color=self.BORDER,
        )
        dl_card.grid(row=2, column=0, padx=12, pady=6, sticky="ew")
        dl_card.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            dl_card, text="ТАТАЛТЫН ТОХИРГОО", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"), text_color=self.TEXT_MUTED,
        ).grid(row=0, column=0, padx=14, pady=(12, 6), sticky="w")

        ctk.CTkLabel(
            dl_card, text="Татах горим:", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=12), text_color="#CBD5E1",
        ).grid(row=1, column=0, padx=14, pady=(2, 4), sticky="w")

        self.mode_combo = ctk.CTkSegmentedButton(
            dl_card, values=["Видео + SRT", "Зөвхөн Видео", "Зөвхөн SRT"], height=34, corner_radius=8,
            fg_color="#090B10", selected_color=self.CRIMSON, selected_hover_color=self.CRIMSON_DARK,
            unselected_color="#090B10", unselected_hover_color=self.SURFACE,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            command=lambda _v: self.save_settings(),
        )
        self.mode_combo.set(self.settings.get("mode", "Видео + SRT"))
        self.mode_combo.grid(row=2, column=0, padx=14, pady=(0, 10), sticky="ew")

        # Quality + Threads side-by-side row
        qt_row = ctk.CTkFrame(dl_card, fg_color="transparent")
        qt_row.grid(row=3, column=0, padx=14, pady=(0, 10), sticky="ew")
        qt_row.grid_columnconfigure(0, weight=1)
        qt_row.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            qt_row, text="Видео чанар:", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=12), text_color="#CBD5E1",
        ).grid(row=0, column=0, sticky="w", pady=(0, 4))

        ctk.CTkLabel(
            qt_row, text="Урсгал (Threads):", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=12), text_color="#CBD5E1",
        ).grid(row=0, column=1, padx=(8, 0), sticky="w", pady=(0, 4))

        self.quality_menu = ctk.CTkOptionMenu(
            qt_row, values=["1080p", "720p", "480p", "360p"], height=34, corner_radius=8,
            fg_color="#090B10", button_color=self.SURFACE, button_hover_color="#252B3B",
            dropdown_fg_color=self.BG_CARD, dropdown_hover_color=self.SURFACE,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=lambda _v: self.save_settings(),
        )
        saved_q = self.settings.get("quality", "1080p")
        self.quality_menu.set(saved_q if saved_q in ("1080p", "720p", "480p", "360p") else "1080p")
        self.quality_menu.grid(row=1, column=0, sticky="ew")

        self.threads_combo = ctk.CTkSegmentedButton(
            qt_row, values=["4", "8", "12", "16"], height=34, corner_radius=8,
            fg_color="#090B10", selected_color=self.SURFACE, selected_hover_color="#2A3144",
            unselected_color="#090B10", unselected_hover_color="#141824",
            font=ctk.CTkFont(family="Consolas", size=11, weight="bold"),
            command=lambda _v: self.save_settings(),
        )
        self.threads_combo.set(str(self.settings.get("threads", "8")))
        self.threads_combo.grid(row=1, column=1, padx=(8, 0), sticky="ew")

        # Save path
        ctk.CTkLabel(
            dl_card, text="Хадгалах хавтас:", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=12), text_color="#CBD5E1",
        ).grid(row=4, column=0, padx=14, pady=(0, 4), sticky="w")

        path_row = ctk.CTkFrame(dl_card, fg_color="transparent")
        path_row.grid(row=5, column=0, padx=14, pady=(0, 10), sticky="ew")
        path_row.grid_columnconfigure(0, weight=1)

        self.path_entry = ctk.CTkEntry(
            path_row, placeholder_text="Хадгалах хавтас...", height=34, corner_radius=8,
            fg_color="#090B10", border_color="#262C3D", font=ctk.CTkFont(family="Segoe UI", size=11),
        )
        self.path_entry.grid(row=0, column=0, padx=(0, 6), sticky="ew")
        self.path_entry.insert(0, self.settings.get("save_path") or DEFAULT_SETTINGS["save_path"])
        self.path_entry.bind("<FocusOut>", lambda _e: self.save_settings())

        ctk.CTkButton(
            path_row, text="Сонгох", width=68, height=34, corner_radius=8,
            command=self.browse_folder, fg_color=self.SURFACE, hover_color="#252B3B",
            border_width=1, border_color="#2E364A",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
        ).grid(row=0, column=1, sticky="e")

        self.resume_var = ctk.BooleanVar(value=bool(self.settings.get("resume", True)))
        ctk.CTkSwitch(
            dl_card, text="Тасалдсан таталтыг үргэлжлүүлэх (Resume)",
            variable=self.resume_var, command=self.save_settings,
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color="#E2E8F0",
            progress_color=self.CRIMSON,
        ).grid(row=6, column=0, padx=14, pady=(0, 8), sticky="w")

        self.organize_folders_var = ctk.BooleanVar(value=bool(self.settings.get("organize_folders", True)))
        ctk.CTkSwitch(
            dl_card, text="Анги бүрийг тусдаа хавтсанд эмхлэх",
            variable=self.organize_folders_var, command=self.save_settings,
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color="#34D399",
            progress_color=self.GREEN,
        ).grid(row=7, column=0, padx=14, pady=(0, 12), sticky="w")

        # --- CARD 4: SRT Subtitle Settings ---
        srt_card = ctk.CTkFrame(
            self.sidebar, corner_radius=14, fg_color=self.BG_CARD,
            border_width=1, border_color=self.BORDER,
        )
        srt_card.grid(row=3, column=0, padx=12, pady=6, sticky="ew")
        srt_card.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            srt_card, text="SRT ХАДМАЛ ТОХИРГОО", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"), text_color=self.TEXT_MUTED,
        ).grid(row=0, column=0, padx=14, pady=(12, 6), sticky="w")

        ctk.CTkLabel(
            srt_card, text="Хадмалын хэл (SRT):", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=12), text_color="#CBD5E1",
        ).grid(row=1, column=0, padx=14, pady=(0, 4), sticky="w")

        saved_srt_lang = self.settings.get("srt_lang", "Англи / Япон (EN/JA)")
        if saved_srt_lang not in SUB_LANG_MODES:
            saved_srt_lang = "Англи / Япон (EN/JA)"
        self.srt_lang_menu = ctk.CTkOptionMenu(
            srt_card, values=list(SUB_LANG_MODES.keys()), height=34, corner_radius=8,
            fg_color="#090B10", button_color=self.SURFACE, button_hover_color="#252B3B",
            dropdown_fg_color=self.BG_CARD, dropdown_hover_color=self.SURFACE,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=self._on_srt_lang_changed,
        )
        self.srt_lang_menu.set(saved_srt_lang)
        self.srt_lang_menu.grid(row=2, column=0, padx=14, pady=(0, 10), sticky="ew")

        ctk.CTkLabel(
            srt_card, text="SRT гаргах арга (бэлэн SRT байхгүй бол):", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=12), text_color="#CBD5E1",
        ).grid(row=3, column=0, padx=14, pady=(0, 4), sticky="w")

        self.srt_method_combo = ctk.CTkSegmentedButton(
            srt_card, values=["Whisper AI", "Video OCR", "Хоёулаа"], height=34, corner_radius=8,
            fg_color="#090B10", selected_color=self.BLUE, selected_hover_color="#2563EB",
            unselected_color="#090B10", unselected_hover_color=self.SURFACE,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            command=self._on_srt_method_changed,
        )
        self.srt_method_combo.set(self.settings.get("srt_method", "Whisper AI"))
        self.srt_method_combo.grid(row=4, column=0, padx=14, pady=(0, 10), sticky="ew")

        # Whisper sub-panel
        self.whisper_frame = ctk.CTkFrame(srt_card, fg_color="#0D1018", corner_radius=10, border_width=1, border_color="#1D2230")
        self.whisper_frame.grid(row=5, column=0, padx=14, pady=(0, 8), sticky="ew")
        self.whisper_frame.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            self.whisper_frame, text="Whisper AI (Дуунаас SRT үүсгэх):", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"), text_color="#60A5FA",
        ).grid(row=0, column=0, padx=10, pady=(8, 4), sticky="w")

        saved_wm = self.settings.get("whisper_mode", "Япон дуу → Англи SRT")
        if saved_wm not in WHISPER_MODES:
            saved_wm = "Япон дуу → Англи SRT"
        self.whisper_mode_menu = ctk.CTkOptionMenu(
            self.whisper_frame, values=list(WHISPER_MODES.keys()), height=32, corner_radius=7,
            fg_color="#090B10", button_color=self.SURFACE, button_hover_color="#252B3B",
            dropdown_fg_color=self.BG_CARD, dropdown_hover_color=self.SURFACE,
            font=ctk.CTkFont(family="Segoe UI", size=11),
            command=lambda _v: self.save_settings(),
        )
        self.whisper_mode_menu.set(saved_wm)
        self.whisper_mode_menu.grid(row=1, column=0, padx=10, pady=(0, 6), sticky="ew")

        wm_row = ctk.CTkFrame(self.whisper_frame, fg_color="transparent")
        wm_row.grid(row=2, column=0, padx=10, pady=(0, 10), sticky="ew")
        wm_row.grid_columnconfigure(0, weight=1)
        wm_row.grid_columnconfigure(1, weight=1)

        self.whisper_model_menu = ctk.CTkOptionMenu(
            wm_row, values=["base", "small", "medium", "large-v3-turbo"], height=30, corner_radius=7,
            fg_color="#090B10", button_color=self.SURFACE, button_hover_color="#252B3B",
            dropdown_fg_color=self.BG_CARD, dropdown_hover_color=self.SURFACE,
            font=ctk.CTkFont(family="Consolas", size=11),
            command=lambda _v: self.save_settings(),
        )
        self.whisper_model_menu.set(self.settings.get("whisper_model", "small"))
        self.whisper_model_menu.grid(row=0, column=0, padx=(0, 4), sticky="ew")

        self.whisper_device_combo = ctk.CTkSegmentedButton(
            wm_row, values=["auto", "cuda", "cpu"], height=30, corner_radius=7,
            fg_color="#090B10", selected_color=self.SURFACE, selected_hover_color="#2A3144",
            unselected_color="#090B10", unselected_hover_color="#141824",
            font=ctk.CTkFont(family="Consolas", size=10, weight="bold"),
            command=lambda _v: self.save_settings(),
        )
        self.whisper_device_combo.set(self.settings.get("whisper_device", "auto"))
        self.whisper_device_combo.grid(row=0, column=1, padx=(4, 0), sticky="ew")

        # OCR sub-panel
        self.ocr_frame = ctk.CTkFrame(srt_card, fg_color="#0D1018", corner_radius=10, border_width=1, border_color="#1D2230")
        self.ocr_frame.grid(row=6, column=0, padx=14, pady=(0, 8), sticky="ew")
        self.ocr_frame.grid_columnconfigure(0, weight=1)
        self.ocr_frame.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            self.ocr_frame, text="Video OCR (Шигтгэсэн хадмал унших):", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"), text_color="#FBBF24",
        ).grid(row=0, column=0, columnspan=2, padx=10, pady=(8, 4), sticky="w")

        ctk.CTkLabel(
            self.ocr_frame, text="Давтамж (FPS):", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color=self.TEXT_MUTED,
        ).grid(row=1, column=0, padx=(10, 4), sticky="w")

        ctk.CTkLabel(
            self.ocr_frame, text="Доод бүс (%):", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color=self.TEXT_MUTED,
        ).grid(row=1, column=1, padx=(4, 10), sticky="w")

        self.ocr_fps_combo = ctk.CTkSegmentedButton(
            self.ocr_frame, values=["1.5", "2.0", "3.0"], height=28, corner_radius=7,
            fg_color="#090B10", selected_color=self.SURFACE, selected_hover_color="#2A3144",
            unselected_color="#090B10", unselected_hover_color="#141824",
            font=ctk.CTkFont(family="Consolas", size=11, weight="bold"),
            command=lambda _v: self.save_settings(),
        )
        self.ocr_fps_combo.set(self.settings.get("ocr_fps", "2.0"))
        self.ocr_fps_combo.grid(row=2, column=0, padx=(10, 4), pady=(2, 10), sticky="ew")

        self.ocr_crop_combo = ctk.CTkSegmentedButton(
            self.ocr_frame, values=["20%", "24%", "30%"], height=28, corner_radius=7,
            fg_color="#090B10", selected_color=self.SURFACE, selected_hover_color="#2A3144",
            unselected_color="#090B10", unselected_hover_color="#141824",
            font=ctk.CTkFont(family="Consolas", size=11, weight="bold"),
            command=lambda _v: self.save_settings(),
        )
        saved_crop = self.settings.get("ocr_crop", "24%")
        self.ocr_crop_combo.set(saved_crop if saved_crop in ("20%", "24%", "30%") else "24%")
        self.ocr_crop_combo.grid(row=2, column=1, padx=(4, 10), pady=(2, 10), sticky="ew")

        # Auto Mongolian translation is permanently disabled during download (Video + EN/JA SRT only)
        self.translate_mn_var = ctk.BooleanVar(value=False)

        # --- CARD 5: Optional Account Login ---
        acc_card = ctk.CTkFrame(
            self.sidebar, corner_radius=14, fg_color=self.BG_CARD,
            border_width=1, border_color=self.BORDER,
        )
        acc_card.grid(row=4, column=0, padx=12, pady=(6, 12), sticky="ew")
        acc_card.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            acc_card, text="АККАУНТ (ЗААВАЛ БИШ — 1080p PREMIUM)", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color=self.TEXT_MUTED,
        ).grid(row=0, column=0, padx=14, pady=(12, 6), sticky="w")

        self.hanime_login_btn = ctk.CTkButton(
            acc_card, text="HANIME.TV НЭВТРЭХ", height=36, corner_radius=8,
            command=self.start_hanime_login, fg_color=self.SURFACE, hover_color="#252B3B",
            border_width=1, border_color=self.CRIMSON,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"), text_color=self.TEXT_MAIN,
        )
        self.hanime_login_btn.grid(row=1, column=0, padx=14, pady=(0, 12), sticky="ew")

    # ------------------------------------------------------------------
    # Build Right Main Workspace
    # ------------------------------------------------------------------
    def _build_workspace(self):
        self.main_frame = ctk.CTkFrame(self, corner_radius=0, fg_color="#06070A")
        self.main_frame.grid(row=0, column=1, padx=22, pady=18, sticky="nsew")
        self.main_frame.grid_columnconfigure(0, weight=1)
        self.main_frame.grid_rowconfigure(3, weight=1)

        # Header Card
        header = ctk.CTkFrame(
            self.main_frame, corner_radius=16, fg_color=self.BG_PANEL,
            border_width=1, border_color=self.BORDER,
        )
        header.grid(row=0, column=0, sticky="ew", pady=(0, 12))
        header.grid_columnconfigure(0, weight=1)

        h_left = ctk.CTkFrame(header, fg_color="transparent")
        h_left.grid(row=0, column=0, padx=20, pady=14, sticky="w")

        t_row = ctk.CTkFrame(h_left, fg_color="transparent")
        t_row.pack(anchor="w")

        ctk.CTkLabel(
            t_row, text="ХЯНАХ САМБАР",
            font=ctk.CTkFont(family="Segoe UI", size=20, weight="bold"), text_color="white",
        ).pack(side="left", padx=(0, 12))

        self.state_badge = ctk.CTkLabel(
            t_row, text="● БЭЛЭН", height=24, corner_radius=12,
            fg_color="#12261E", text_color="#34D399", padx=10,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
        )
        self.state_badge.pack(side="left")

        ctk.CTkLabel(
            h_left, text="hanime.tv болон видео сайтуудаас MP4 татах + Whisper AI / Video OCR хадмал (.srt) гаргах систем",
            font=ctk.CTkFont(family="Segoe UI", size=12), text_color=self.TEXT_MUTED,
        ).pack(anchor="w", pady=(2, 0))

        h_actions = ctk.CTkFrame(header, fg_color="transparent")
        h_actions.grid(row=0, column=1, padx=20, pady=14, sticky="e")

        self.cancel_button = ctk.CTkButton(
            h_actions, text="ЗОГСООХ", height=42, width=115,
            command=self.cancel_task, state="disabled",
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            fg_color="#171A24", hover_color="#7F1D1D",
            border_width=1, border_color="#333A4D", corner_radius=10,
        )
        self.cancel_button.pack(side="left", padx=(0, 10))

        self.start_button = ctk.CTkButton(
            h_actions, text="▶  ЭХЛҮҮЛЭХ", height=44, width=185,
            command=self.start_pipeline,
            font=ctk.CTkFont(family="Segoe UI", size=14, weight="bold"),
            fg_color=self.CRIMSON, hover_color=self.CRIMSON_DARK, corner_radius=11,
        )
        self.start_button.pack(side="left")

        # 4 KPI Metric Cards
        metrics = ctk.CTkFrame(self.main_frame, fg_color="transparent")
        metrics.grid(row=1, column=0, sticky="ew", pady=(0, 12))
        for i in range(4):
            metrics.grid_columnconfigure(i, weight=1, uniform="m")

        def make_card(col: int, title: str, init_val: str, color: str):
            c = ctk.CTkFrame(
                metrics, corner_radius=14, fg_color=self.BG_PANEL,
                border_width=1, border_color=self.BORDER,
            )
            c.grid(row=0, column=col, padx=(0 if col == 0 else 8, 0), sticky="ew")
            ctk.CTkLabel(
                c, text=title, anchor="w",
                font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color=self.TEXT_MUTED,
            ).pack(anchor="w", padx=16, pady=(10, 2))
            v = ctk.CTkLabel(
                c, text=init_val, anchor="w",
                font=ctk.CTkFont(family="Consolas", size=18, weight="bold"), text_color=color,
            )
            v.pack(anchor="w", padx=16, pady=(0, 10))
            return v

        self.metric_stage = make_card(0, "ОДООГИЙН ҮЕ ШАТ", "Бэлэн", "#F8FAFC")
        self.metric_progress = make_card(1, "ЯВЦ / СЕГМЕНТ", "0 / 0", "#60A5FA")
        self.metric_size_cues = make_card(2, "ХЭМЖЭЭ / SRT МӨР", "0.0 MB", "#34D399")
        self.metric_speed = make_card(3, "ХУРД / ХУГАЦАА", "0.00 MB/s", "#FBBF24")

        # Progress Card
        prog_card = ctk.CTkFrame(
            self.main_frame, corner_radius=14, fg_color=self.BG_PANEL,
            border_width=1, border_color=self.BORDER,
        )
        prog_card.grid(row=2, column=0, sticky="ew", pady=(0, 12))
        prog_card.grid_columnconfigure(0, weight=1)

        p_top = ctk.CTkFrame(prog_card, fg_color="transparent")
        p_top.grid(row=0, column=0, sticky="ew", padx=18, pady=(12, 6))
        p_top.grid_columnconfigure(0, weight=1)

        self.stats_label = ctk.CTkLabel(
            p_top, text="Бэлэн — hanime.tv эсвэл видео линк оруулаад 'Шалгах' / 'ЭХЛҮҮЛЭХ' дарна уу", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"), text_color="#CBD5E1",
        )
        self.stats_label.grid(row=0, column=0, sticky="w")

        self.percent_label = ctk.CTkLabel(
            p_top, text="0.0%",
            font=ctk.CTkFont(family="Consolas", size=18, weight="bold"), text_color=self.CRIMSON,
        )
        self.percent_label.grid(row=0, column=1, sticky="e")

        self.progress_bar = ctk.CTkProgressBar(
            prog_card, progress_color=self.CRIMSON, fg_color="#181C26", height=12, corner_radius=6,
        )
        self.progress_bar.grid(row=1, column=0, sticky="ew", padx=18, pady=(0, 14))
        self.progress_bar.set(0)

        # Bottom Console + SRT Preview Card
        bottom_card = ctk.CTkFrame(
            self.main_frame, corner_radius=16, fg_color=self.BG_PANEL,
            border_width=1, border_color=self.BORDER,
        )
        bottom_card.grid(row=3, column=0, sticky="nsew")
        bottom_card.grid_columnconfigure(0, weight=1)
        bottom_card.grid_rowconfigure(1, weight=1)

        bar = ctk.CTkFrame(bottom_card, fg_color="transparent")
        bar.grid(row=0, column=0, sticky="ew", padx=16, pady=(12, 6))
        bar.grid_columnconfigure(1, weight=1)

        self.view_tab_switch = ctk.CTkSegmentedButton(
            bar, values=["Ажиллагааны Лог", "SRT Урьдчилан харах"], height=30, corner_radius=8,
            fg_color="#090B10", selected_color=self.SURFACE, selected_hover_color="#2A3144",
            unselected_color="#090B10", unselected_hover_color="#141824",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            command=self._switch_console_tab,
        )
        self.view_tab_switch.set("Ажиллагааны Лог")
        self.view_tab_switch.grid(row=0, column=0, sticky="w")

        btns = ctk.CTkFrame(bar, fg_color="transparent")
        btns.grid(row=0, column=2, sticky="e")

        ctk.CTkButton(
            btns, text="📂 Хавтас нээх", width=116, height=28, corner_radius=7,
            command=self.open_output_folder, fg_color=self.SURFACE, hover_color="#252B3B",
            border_width=1, border_color=self.CRIMSON,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
        ).pack(side="left", padx=(0, 8))

        ctk.CTkButton(
            btns, text="📋 Хуулах", width=88, height=28, corner_radius=7,
            command=self.copy_active_view, fg_color=self.SURFACE, hover_color="#252B3B",
            border_width=1, border_color="#2E364A",
            font=ctk.CTkFont(family="Segoe UI", size=11),
        ).pack(side="left", padx=(0, 8))

        ctk.CTkButton(
            btns, text="Цэвэрлэх", width=84, height=28, corner_radius=7,
            command=self.clear_active_view, fg_color=self.SURFACE, hover_color="#252B3B",
            border_width=1, border_color="#2E364A",
            font=ctk.CTkFont(family="Segoe UI", size=11),
        ).pack(side="left")

        # Console textbox
        self.log_text = ctk.CTkTextbox(
            bottom_card, font=ctk.CTkFont(family="Consolas", size=12),
            fg_color="#050609", border_width=1, border_color="#141822",
            text_color="#CBD5E1", corner_radius=12,
        )
        self.log_text.grid(row=1, column=0, sticky="nsew", padx=14, pady=(0, 14))
        try:
            tb = self.log_text._textbox
            tb.tag_config("ts", foreground="#475569")
            tb.tag_config("ok", foreground="#34D399")
            tb.tag_config("warn", foreground="#FBBF24")
            tb.tag_config("err", foreground="#F87171")
            tb.tag_config("accent", foreground="#60A5FA")
            tb.tag_config("info", foreground="#CBD5E1")
        except Exception:
            pass

        # SRT Preview textbox (shares same grid cell, hidden initially)
        self.srt_text = ctk.CTkTextbox(
            bottom_card, font=ctk.CTkFont(family="Consolas", size=12),
            fg_color="#050609", border_width=1, border_color="#141822",
            text_color="#E2E8F0", corner_radius=12,
        )
        self.srt_text.insert("0.0", "SRT үүсгэх үед хадмалын мөрүүд энд шууд харагдана...\n")
        self.srt_text.configure(state="disabled")

        self.log_text.insert(
            "0.0",
            f"─── MYTOON Video Studio v1.0 ───\n"
            f"Төхөөрөмж: {self.hw_label} | FFmpeg: {'OK' if core.find_executable('ffmpeg') else 'Олдсонгүй'}\n"
            f"hanime.tv линк эсвэл локал видео сонгоод эхлүүлнэ үү.\n\n",
        )
        self.log_text.configure(state="disabled")

    # ------------------------------------------------------------------
    # UI Helpers
    # ------------------------------------------------------------------
    def _get_srt_lang_config(self) -> tuple[str, Optional[set[str]], str]:
        choice = self.srt_lang_menu.get()
        cfg = SUB_LANG_MODES.get(choice, SUB_LANG_MODES["Англи / Япон (EN/JA)"])
        return choice, cfg["allowed"], cfg["ytdlp"]

    def _on_srt_lang_changed(self, value: str):
        if value == "Зөвхөн Япон (JA)":
            self.whisper_mode_menu.set("Япон дуу → Япон SRT")
        elif value == "Зөвхөн Англи (EN)" and self.whisper_mode_menu.get() == "Япон дуу → Япон SRT":
            self.whisper_mode_menu.set("Япон дуу → Англи SRT")
        self.verified_info = None
        self.save_settings()

    def _on_srt_method_changed(self, value: str):
        self.save_settings()
        show_whisper = value in ("Whisper AI", "Хоёулаа")
        show_ocr = value in ("Video OCR", "Хоёулаа")
        if show_whisper:
            self.whisper_frame.grid()
        else:
            self.whisper_frame.grid_remove()
        if show_ocr:
            self.ocr_frame.grid()
        else:
            self.ocr_frame.grid_remove()

    def _switch_console_tab(self, tab_name: str):
        if tab_name == "SRT Урьдчилан харах":
            self.log_text.grid_remove()
            self.srt_text.grid(row=1, column=0, sticky="nsew", padx=14, pady=(0, 14))
        else:
            self.srt_text.grid_remove()
            self.log_text.grid(row=1, column=0, sticky="nsew", padx=14, pady=(0, 14))

    def set_state(self, state: str):
        styles = {
            "ready": ("● БЭЛЭН", "#12261E", "#34D399"),
            "checking": ("● ШАЛГАЖ БАЙНА", "#172554", "#60A5FA"),
            "downloading": ("● ТАТАЖ БАЙНА", "#2E1015", "#FB7185"),
            "srt": ("● SRT ҮҮСГЭЖ БАЙНА", "#1E1B4B", "#818CF8"),
            "translating": ("● ОРЧУУЛЖ БАЙНА", "#0F2922", "#34D399"),
            "done": ("● ДУУСЛАА", "#12261E", "#34D399"),
            "error": ("● АЛДАА", "#2F1215", "#F87171"),
            "cancelled": ("● ЗОГСООСОН", "#2D220D", "#FBBF24"),
        }
        text, bg, fg = styles.get(state, styles["ready"])
        self.after(0, lambda: self.state_badge.configure(text=text, fg_color=bg, text_color=fg))

    def log(self, message: str):
        def _append():
            ts = time.strftime("[%H:%M:%S] ")
            low = message.lower()
            if any(k in message for k in ("✅", "Амжилттай", "амжилттай")):
                tag = "ok"
            elif any(k in message for k in ("❌", "Алдаа", "алдаа")) or "error" in low:
                tag = "err"
            elif any(k in message for k in ("⚠️", "Зогсоо", "зогсоо")):
                tag = "warn"
            elif any(k in message for k in ("🔎", "🤖", "👁️", "🌍", "🎬", "⬇️", "🎙️", "🔑")):
                tag = "accent"
            else:
                tag = "info"

            self.log_text.configure(state="normal")
            tb = self.log_text._textbox
            tb.insert("end", ts, "ts")
            tb.insert("end", message + "\n", tag)
            self.log_text.see("end")
            self.log_text.configure(state="disabled")

        self.after(0, _append)

    def clear_srt_preview(self, header_msg: str = ""):
        def _clear():
            self._srt_preview_lines = 0
            self.srt_text.configure(state="normal")
            self.srt_text.delete("0.0", "end")
            if header_msg:
                self.srt_text.insert("0.0", header_msg + "\n\n")
            self.srt_text.configure(state="disabled")

        self.after(0, _clear)

    def append_srt_cue(self, cue: core.SrtCue):
        def _add():
            self._srt_preview_lines += 1
            block = (
                f"{cue.index}\n"
                f"{core.format_srt_timestamp(cue.start)} --> {core.format_srt_timestamp(cue.end)}\n"
                f"{cue.text}\n\n"
            )
            self.srt_text.configure(state="normal")
            self.srt_text.insert("end", block)
            self.srt_text.see("end")
            self.srt_text.configure(state="disabled")

        self.after(0, _add)

    def set_progress(self, percent: float, status: Optional[str] = None):
        pct = max(0.0, min(100.0, float(percent)))

        def _upd():
            self.progress_bar.set(pct / 100.0)
            self.percent_label.configure(text=f"{pct:.1f}%")
            if status is not None:
                self.stats_label.configure(text=status)

        self.after(0, _upd)

    def copy_active_view(self):
        tab = self.view_tab_switch.get()
        widget = self.srt_text if tab == "SRT Урьдчилан харах" else self.log_text
        content = widget.get("0.0", "end").strip()
        if not content:
            return
        self.clipboard_clear()
        self.clipboard_append(content)
        self.log(f"📋 '{tab}' агуулгыг санах ойд хууллаа.")

    def clear_active_view(self):
        tab = self.view_tab_switch.get()
        widget = self.srt_text if tab == "SRT Урьдчилан харах" else self.log_text
        widget.configure(state="normal")
        widget.delete("0.0", "end")
        widget.configure(state="disabled")

    def browse_folder(self):
        folder = filedialog.askdirectory(initialdir=self.path_entry.get().strip() or os.path.expanduser("~"))
        if folder:
            self.path_entry.delete(0, "end")
            self.path_entry.insert(0, folder)
            self.save_settings()

    def open_output_folder(self):
        folder = self.last_output_dir or self.path_entry.get().strip() or DEFAULT_SETTINGS["save_path"]
        os.makedirs(folder, exist_ok=True)
        try:
            os.startfile(folder)
        except Exception as e:
            self.log(f"⚠️ Хавтас нээж чадсангүй: {e}")

    def _refresh_hanime_badge(self):
        has_sess = os.path.exists(HANIME_SESSION_PATH) and os.path.getsize(HANIME_SESSION_PATH) > 30
        if has_sess:
            self.hanime_login_btn.configure(
                text="✓ HANIME.TV ХОЛБОГДСОН", border_color=self.GREEN, text_color="#34D399"
            )
        else:
            self.hanime_login_btn.configure(
                text="HANIME.TV НЭВТРЭХ", border_color=self.CRIMSON, text_color=self.TEXT_MAIN
            )

    def _set_busy(self, busy: bool):
        self.working = busy

        def _upd():
            state = "disabled" if busy else "normal"
            self.start_button.configure(state=state)
            self.verify_button.configure(state=state)
            self.series_btn.configure(state=state)
            self.pick_local_video_btn.configure(state=state)
            self.translate_existing_srt_btn.configure(state=state)
            if not self.capturing:
                self.browser_capture_btn.configure(state=state)
            self.cancel_button.configure(state="normal" if busy else "disabled")

        self.after(0, _upd)

    def _reset_metrics(self, stage_text: str = "Бэлдэж байна"):
        def _upd():
            self.metric_stage.configure(text=stage_text)
            self.metric_progress.configure(text="0 / 0")
            self.metric_size_cues.configure(text="0.0 MB")
            self.metric_speed.configure(text="0.00 MB/s")
            self.progress_bar.set(0.0)
            self.percent_label.configure(text="0.0%")

        self.after(0, _upd)

    def cancel_task(self):
        if not self.working:
            return
        self.cancel_event.set()
        self.capture_stop_event.set()
        self.log("⚠️ Зогсоох команд илгээлээ... Одоогийн алхам дуусаад зогсоно.")
        self.set_state("cancelled")

    # ------------------------------------------------------------------
    # User's Own Google Chrome & Local Extension Bridge (127.0.0.1:17891)
    # ------------------------------------------------------------------
    def _start_extension_bridge(self):
        try:
            self._bridge_server = core.start_extension_bridge_server(
                self._handle_extension_capture,
                port=17891,
            )
            self.log("🔌 Chrome Extension гүүр ажиллаж байна (127.0.0.1:17891).")
        except OSError:
            # Port already bound (e.g., second instance open)
            self._bridge_server = None
        except Exception as e:
            self.log(f"⚠️ Extension гүүр эхлэхэд анхааруулга: {e}")

    def _handle_extension_capture(self, payload: dict) -> dict:
        """Called on bridge HTTP thread when the user's Chrome Extension sends subtitles/videos."""
        info = core.build_info_from_extension_payload(payload, log_cb=self.log)
        caps = info.get("captured_subtitles") or []
        vids = [q for q in info.get("qualities", []) if q.get("kind") != "subtitle-only"]

        self.verified_info = info
        self.local_video_path = None
        self.parsed_extra_headers = dict(info.get("extra_headers") or {})

        req_mode = info.get("requested_mode", "auto")

        def _sync_ui():
            if info.get("url"):
                self.url_entry.delete(0, "end")
                self.url_entry.insert(0, info["url"])
            if req_mode == "srt" or (not vids and caps):
                self.mode_combo.set("Зөвхөн SRT")
            elif req_mode == "both":
                self.mode_combo.set("Видео + SRT")
            try:
                self.deiconify()
                self.lift()
            except Exception:
                pass

        self.after(0, _sync_ui)
        self._apply_verified_info(info)

        lang_choice, allowed_sub_langs, _ = self._get_srt_lang_config()
        filtered_caps = core.filter_subtitles_by_lang(caps, allowed_sub_langs)
        preview_cap = filtered_caps[0] if filtered_caps else (caps[0] if caps else None)

        if preview_cap and preview_cap.get("srt_text"):
            preview_cues = core.parse_srt_text(preview_cap["srt_text"])
            self.clear_srt_preview(
                f"─── Миний Chrome-оос авсан SRT ({preview_cap['label']}, {len(preview_cues)} мөр) ───"
            )
            for c in preview_cues[:40]:
                self.append_srt_cue(c)
            self.after(0, lambda: (
                self.view_tab_switch.set("SRT Урьдчилан харах"),
                self._switch_console_tab("SRT Урьдчилан харах"),
                self.metric_stage.configure(text="Chrome-оос авлаа"),
                self.metric_progress.configure(text=f"{len(vids)} видео"),
                self.metric_size_cues.configure(text=f"{len(preview_cues)} мөр"),
            ))
            tr_hint = " + Монгол руу орчуулна уу" if self.translate_mn_var.get() else ""
            self.log(
                f"🎉 Chrome-оос бэлэн SRT ({preview_cap['label']}, {len(preview_cues)} мөр) ирлээ! "
                f"Одоо '▶ ЭХЛҮҮЛЭХ' дарж хадгална уу{tr_hint}."
            )
        else:
            self.log(f"🎉 Chrome-оос {len(vids)} видео урсгал ирлээ! Одоо '▶ ЭХЛҮҮЛЭХ' дарна уу.")

        self.set_progress(100.0, f"Chrome-оос ирлээ: {info['title']} — '▶ ЭХЛҮҮЛЭХ' дарна уу")
        self.set_state("ready")
        return {"ok": True, "sub_count": len(caps), "vid_count": len(vids), "title": info["title"]}

    def _refresh_chrome_badge(self):
        def _check():
            st = core.get_chrome_session_status(BROWSER_PROFILE_DIR)

            def _apply():
                if st["is_open"]:
                    n_tabs = len(st.get("open_tabs") or [])
                    self.chrome_status_label.configure(
                        text=f"● Chrome нээлттэй ({n_tabs} таб)", text_color="#60A5FA"
                    )
                    self.browser_capture_btn.configure(text="🌐 Шинэ таб нээх")
                    self.chrome_grab_btn.configure(state="normal")
                    self.chrome_close_btn.configure(state="normal")
                    self.chrome_clear_btn.configure(state="normal")
                    self.after(3000, self._refresh_chrome_badge)
                elif st["has_profile"]:
                    cnt = st.get("cookie_count", 0)
                    lbl = f"● Chrome хадгалагдсан ({cnt} cookie)" if cnt else "● Chrome session хадгалагдсан"
                    self.chrome_status_label.configure(text=lbl, text_color="#34D399")
                    self.browser_capture_btn.configure(text="🌐 Chrome-оор нэвтрэх")
                    self.chrome_grab_btn.configure(state="disabled")
                    self.chrome_close_btn.configure(state="disabled")
                    self.chrome_clear_btn.configure(state="normal")
                else:
                    self.chrome_status_label.configure(text="○ Chrome: Нэвтрээгүй", text_color=self.TEXT_MUTED)
                    self.browser_capture_btn.configure(text="🌐 Chrome-оор нэвтрэх")
                    self.chrome_grab_btn.configure(state="disabled")
                    self.chrome_close_btn.configure(state="disabled")
                    self.chrome_clear_btn.configure(state="disabled")

            self.after(0, _apply)

        threading.Thread(target=_check, daemon=True).start()

    def open_chrome_login(self):
        raw = self.url_entry.get().strip()
        target = core.parse_curl_or_url(raw)["url"] if raw and not os.path.exists(raw) else ""
        if not target:
            target = "https://www.google.com"
        self.browser_capture_btn.configure(state="disabled", text="Нээж байна...")

        def worker():
            try:
                core.open_chrome_login_session(target, profile_dir=BROWSER_PROFILE_DIR, log_cb=self.log)
            except Exception as e:
                self.log(f"❌ Chrome нээж чадсангүй: {e}")
            finally:
                self.after(0, lambda: self.browser_capture_btn.configure(state="normal"))
                self._refresh_chrome_badge()

        threading.Thread(target=worker, daemon=True).start()

    def close_chrome_login(self):
        self.chrome_close_btn.configure(state="disabled")

        def worker():
            try:
                core.close_chrome_login_session(profile_dir=BROWSER_PROFILE_DIR, log_cb=self.log)
            except Exception as e:
                self.log(f"⚠️ Chrome хаахад алдаа: {e}")
            finally:
                self._refresh_chrome_badge()

        threading.Thread(target=worker, daemon=True).start()

    def clear_chrome_session(self):
        def worker():
            try:
                core.clear_chrome_login_session(profile_dir=BROWSER_PROFILE_DIR)
                self.log("🗑️ Chrome нэвтрэлтийн session цэвэрлэгдлээ.")
            except Exception as e:
                self.log(f"⚠️ Цэвэрлэхэд алдаа: {e}")
            finally:
                self._refresh_chrome_badge()

        threading.Thread(target=worker, daemon=True).start()

    def grab_chrome_tab_and_verify(self):
        if self.working:
            return

        _AD_TAB_HINTS = (
            "ref=intersidal", "interstitial", "popunder", "popads", "doubleclick",
            "exoclick", "clickadu", "juicyads", "trafficjunky", "adserver",
            "chaturbate", "stripchat", "bongacams", "livejasmin", "tsyndicate",
            "velvetloom", "googlesyndication",
        )

        def _pick_and_verify(chosen_url: str):
            self.url_entry.delete(0, "end")
            self.url_entry.insert(0, chosen_url)
            self.log(f"📥 Chrome таб-аас авлаа: {chosen_url}")
            self.verify_url()

        def _show_tab_picker(tabs_list: list[dict]):
            win = ctk.CTkToplevel(self)
            win.title("Chrome таб сонгох")
            win.geometry("620x360")
            win.configure(fg_color="#0B0D13")
            win.grab_set()

            ctk.CTkLabel(
                win,
                text="Татах видеотой Chrome табаа сонгоно уу:",
                anchor="w",
                font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
                text_color=self.TEXT_MAIN,
            ).pack(fill="x", padx=18, pady=(16, 8))

            scroll = ctk.CTkScrollableFrame(
                win, fg_color="#12151E", border_width=1, border_color="#222736", corner_radius=10
            )
            scroll.pack(fill="both", expand=True, padx=18, pady=(0, 12))

            for tab in tabs_list:
                t_title = (tab.get("title") or tab.get("url") or "Tab").strip()
                t_url = (tab.get("url") or "").strip()
                short_title = t_title[:72] + ("..." if len(t_title) > 72 else "")
                short_url = t_url[:86] + ("..." if len(t_url) > 86 else "")

                def _choose(u=t_url):
                    win.destroy()
                    _pick_and_verify(u)

                btn = ctk.CTkButton(
                    scroll,
                    text=f"{short_title}\n{short_url}",
                    anchor="w",
                    height=52,
                    corner_radius=8,
                    fg_color=self.SURFACE,
                    hover_color="#1E3A8A",
                    border_width=1,
                    border_color="#2E364A",
                    font=ctk.CTkFont(family="Segoe UI", size=11),
                    command=_choose,
                )
                btn.pack(fill="x", padx=6, pady=4)

            ctk.CTkButton(
                win, text="Болих", width=100, height=32, corner_radius=8,
                fg_color=self.SURFACE, hover_color="#252B3B",
                command=win.destroy,
            ).pack(pady=(0, 14))

        def worker():
            tabs = core.list_chrome_open_tabs(BROWSER_PROFILE_DIR)
            if not tabs:
                self.log("⚠️ Chrome дотор нээлттэй вэб хуудас олдсонгүй.")
                return

            clean_tabs = [
                t for t in tabs
                if not any(h in (t.get("url") or "").lower() for h in _AD_TAB_HINTS)
            ]
            if not clean_tabs:
                clean_tabs = tabs

            if len(clean_tabs) == 1:
                chosen = clean_tabs[0]["url"]
                self.after(0, lambda: _pick_and_verify(chosen))
            else:
                self.after(0, lambda: _show_tab_picker(clean_tabs))

        threading.Thread(target=worker, daemon=True).start()

    def open_in_my_chrome(self):
        """Open the entered URL directly as a tab inside the user's OWN already-open Google Chrome."""
        raw = self.url_entry.get().strip()
        target = core.parse_curl_or_url(raw)["url"] if raw else "https://hentaihaven.xxx/"
        if not target:
            target = "https://hentaihaven.xxx/"
        core.open_in_user_chrome(target)
        self.log(f"🌐 Таны өөрийн Google Chrome дээр нээлээ: {target}")
        self.log(
            "👉 Chrome дээрээ ангиа тоглуулаад (CC хадмалаа асаагаад) баруун дээд булангийн "
            "MYTOON Extension дээр дарж 'Зөвхөн SRT илгээх' эсвэл 'Видео + SRT илгээх' дарна уу!"
        )

    def show_extension_setup(self):
        app_dir = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
        top_ext = os.path.join(app_dir, "chrome_extension")
        ext_dir = os.path.abspath(top_ext if os.path.isdir(top_ext) else resource_path("chrome_extension"))
        try:
            self.clipboard_clear()
            self.clipboard_append(ext_dir)
        except Exception:
            pass

        win = ctk.CTkToplevel(self)
        win.title("MYTOON Chrome Extension суулгах (Зөвхөн 1 удаа — 15 секунд)")
        win.geometry("640x430")
        win.configure(fg_color="#0B0D13")
        win.grab_set()

        box = ctk.CTkTextbox(
            win, font=ctk.CTkFont(family="Segoe UI", size=13),
            fg_color="#12151E", border_width=1, border_color="#222736",
            text_color="#E2E8F0", corner_radius=12, wrap="word",
        )
        box.pack(fill="both", expand=True, padx=18, pady=(18, 12))
        guide = (
            "Энэ Extension-ийг өөрийн Google Chrome дээрээ ЗӨВХӨН 1 УДАА суулгачихвал "
            "цаашид шинэ хоосон цонх нээхгүйгээр өөрийн Chrome дээрээ үзэж байгаа дурын сайтнаас "
            "(hentaihaven.xxx, hanime.tv г.м) 1 товшилтоор SRT + Видео шууд татна!\n\n"
            "━━━ СУУЛГАХ 3 АЛХАМ ━━━\n"
            "1. Доорх 'Chrome Extensions нээх' товчийг дарна (эсвэл Chrome дээрээ  chrome://extensions  гэж орно).\n"
            "2. Баруун дээд булангийн  Developer mode  унтраалгыг АСААНА.\n"
            "3. Зүүн дээд булангийн  Load unpacked  товч дараад доорх хавтсыг сонгоно:\n"
            f"   {ext_dir}\n"
            "   (Зам нь аль хэдийн Clipboard руу хуулагдсан — Ctrl+V хийгээд Select Folder дарна уу!)\n\n"
            "━━━ АШИГЛАХ ━━━\n"
            "• Өөрийн Chrome дээрээ ангиа нээж Play + CC (хадмал) дарна.\n"
            "• Chrome-ийн баруун дээд булангийн MYTOON лого дээр ногоон тоо гарч ирнэ → дарна → "
            "'📝 Зөвхөн SRT илгээх' эсвэл '🚀 Видео + SRT илгээх' дарна!"
        )
        box.insert("0.0", guide)
        box.configure(state="disabled")

        btn_row = ctk.CTkFrame(win, fg_color="transparent")
        btn_row.pack(pady=(0, 16))

        ctk.CTkButton(
            btn_row, text="🌐 Chrome Extensions нээх", width=185, height=36, corner_radius=9,
            fg_color="#1D4ED8", hover_color="#1E40AF",
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=lambda: core.open_in_user_chrome("chrome://extensions/"),
        ).pack(side="left", padx=6)

        ctk.CTkButton(
            btn_row, text="📂 Extension хавтас нээх", width=185, height=36, corner_radius=9,
            fg_color="#059669", hover_color="#047857",
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=lambda: os.startfile(ext_dir) if os.path.exists(ext_dir) else None,
        ).pack(side="left", padx=6)

        ctk.CTkButton(
            btn_row, text="Хаах", width=95, height=36, corner_radius=9,
            fg_color=self.SURFACE, hover_color="#252B3B",
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=win.destroy,
        ).pack(side="left", padx=6)

    # ------------------------------------------------------------------
    # Interactive Visible Browser Capture (SRT / VTT / ASS + Video)
    # ------------------------------------------------------------------
    def toggle_browser_capture(self):
        if self.capturing:
            self.capture_stop_event.set()
            self.log("✓ Браузераас барьсан хадмал/видеог авч байна...")
            return

        if self.working:
            return

        raw = self.url_entry.get().strip()
        if not raw:
            messagebox.showwarning(
                "Анхаар",
                "Эхлээд сайтын хаягаа оруулна уу (жнь: https://hentaihaven.xxx/watch/...).",
            )
            return
        if os.path.exists(raw):
            messagebox.showinfo("Мэдээлэл", "Энэ нь локал видео байна — шууд '▶ ЭХЛҮҮЛЭХ' дарна уу.")
            return

        parsed = core.parse_curl_or_url(raw)
        target_url = parsed["url"]
        if not target_url:
            messagebox.showwarning("Анхаар", "Хүчинтэй вэб хаяг оруулна уу.")
            return

        self.capturing = True
        self.capture_stop_event.clear()
        self.cancel_event.clear()
        self._set_busy(True)
        self.set_state("checking")
        self.browser_capture_btn.configure(
            state="normal",
            text="✓ Олдсоныг авч хаах",
            fg_color="#059669",
            hover_color="#047857",
        )
        self.after(0, lambda: self.metric_stage.configure(text="Браузер барих"))
        self.set_progress(25.0, "Браузерт ангиа нээгээд Play (ба CC хадмал) дарна уу...")

        found_counts = {"sub": 0, "vid": 0}

        def on_found(ev):
            if ev.get("kind") == "subtitle":
                found_counts["sub"] += 1
            elif ev.get("kind") == "video":
                found_counts["vid"] += 1
            s_n, v_n = found_counts["sub"], found_counts["vid"]
            msg = f"Олдсон: {s_n} хадмал, {v_n} видео — браузераа хаах эсвэл 'Олдсоныг авч хаах' дарна уу!"
            self.set_progress(75.0, msg)
            self.after(0, lambda: (
                self.metric_progress.configure(text=f"{v_n} видео"),
                self.metric_size_cues.configure(text=f"{s_n} хадмал"),
            ))

        _, allowed_sub_langs, _ = self._get_srt_lang_config()
        do_translate_mn = bool(self.translate_mn_var.get())

        def worker():
            try:
                info = core.capture_from_browser(
                    target_url,
                    profile_dir=BROWSER_PROFILE_DIR,
                    stop_event=self.capture_stop_event,
                    cancel_event=self.cancel_event,
                    on_found_cb=on_found,
                    log_cb=self.log,
                )
                self.verified_info = info
                self.local_video_path = None
                self.parsed_extra_headers = dict(info.get("extra_headers") or {})

                def _sync_after_capture():
                    self.url_entry.delete(0, "end")
                    self.url_entry.insert(0, info["url"])
                    if not info.get("video_kind") or info.get("video_kind") == "none":
                        self.mode_combo.set("Зөвхөн SRT")

                self.after(0, _sync_after_capture)
                self._apply_verified_info(info)

                # Preview first matching captured SRT immediately!
                caps = info.get("captured_subtitles") or []
                filtered_caps = core.filter_subtitles_by_lang(caps, allowed_sub_langs)
                preview_cap = filtered_caps[0] if filtered_caps else (caps[0] if caps else None)
                if preview_cap and preview_cap.get("srt_text"):
                    preview_cues = core.parse_srt_text(preview_cap["srt_text"])
                    self.clear_srt_preview(
                        f"─── Сайтаас барьсан бэлэн SRT ({preview_cap['label']}, {len(preview_cues)} мөр) ───"
                    )
                    for c in preview_cues[:40]:
                        self.append_srt_cue(c)
                    tr_hint = " + Монгол руу орчуулна уу" if do_translate_mn else ""
                    self.log(
                        f"🎉 Бэлэн SRT ({preview_cap['label']}, {len(preview_cues)} мөр) баригдлаа! "
                        f"Одоо '▶ ЭХЛҮҮЛЭХ' дарж хадгална уу{tr_hint}."
                    )
                else:
                    self.log("🎉 Видео урсгал баригдлаа! Одоо '▶ ЭХЛҮҮЛЭХ' дарна уу.")

                self.set_progress(100.0, f"Бэлэн: {info['title']} — '▶ ЭХЛҮҮЛЭХ' дарна уу")
                self.set_state("ready")
            except core.TaskCancelled:
                self.log("⚠️ Браузер барилтыг зогсоолоо.")
                self.set_state("cancelled")
            except Exception as e:
                self.log(f"❌ {e}")
                self.set_progress(0.0, "Хадмал/видео баригдсангүй")
                self.set_state("error")
            finally:
                self.capturing = False
                self.after(0, lambda: self.browser_capture_btn.configure(
                    text="🌐 Браузераар нээж SRT / Видео барих",
                    fg_color="#1D4ED8",
                    hover_color="#1E40AF",
                    state="normal",
                ))
                self._set_busy(False)

        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------------
    # Account Login (Optional)
    # ------------------------------------------------------------------
    def start_hanime_login(self):
        if self.working:
            return
        self._set_busy(True)
        self.set_state("checking")

        def worker():
            try:
                ok = core.login_hanime_account(HANIME_SESSION_PATH, log_cb=self.log)
                self.after(0, self._refresh_hanime_badge)
                self.set_state("ready" if ok else "ready")
            except Exception as e:
                self.log(f"❌ Нэвтрэхэд алдаа гарлаа: {e}")
                self.set_state("error")
            finally:
                self._set_busy(False)

        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------------
    # Stream Guide Dialog (DevTools .m3u8 / Copy as cURL)
    # ------------------------------------------------------------------
    def show_stream_guide(self):
        win = ctk.CTkToplevel(self)
        win.title("Браузераас .m3u8 / .mp4 линк авах заавар")
        win.geometry("620x440")
        win.configure(fg_color="#0B0D13")
        win.grab_set()

        box = ctk.CTkTextbox(
            win, font=ctk.CTkFont(family="Segoe UI", size=13),
            fg_color="#12151E", border_width=1, border_color="#222736",
            text_color="#E2E8F0", corner_radius=12, wrap="word",
        )
        box.pack(fill="both", expand=True, padx=18, pady=(18, 12))
        guide = (
            "Cloudflare хамгаалалттай эсвэл дурын вэб сайт (жишээ нь hentaihaven.xxx) дээрээс "
            "видео + SRT татах 2 амархан арга:\n\n"
            "━━━ АРГА А: Браузераас 'Copy as cURL' хуулж татах (Хамгийн хялбар) ━━━\n"
            "1. Chrome эсвэл Edge дээр видеоны ангиа нээгээд F12 дарна (Network таб руу орно).\n"
            "2. Filter хэсэгт  m3u8  (эсвэл  mp4 ) гэж бичээд видеогоо Play дарж тоглуулна.\n"
            "3. Гарч ирсэн .m3u8 / .mp4 мөр дээр баруун товч дарна →\n"
            "     Copy → Copy as cURL (bash эсвэл cmd аль нь ч болно)\n"
            "4. Энэ програм дээрээ 'Хуулж шалгах' товчийг дарна!\n"
            "   → URL, Referer, Cookie автоматаар танигдаад шууд MP4 + SRT + Монгол орчуулга хийгдэнэ.\n\n"
            "━━━ АРГА Б: Энгийн .m3u8 / .mp4 линк хуулах ━━━\n"
            "• Хэрэв зөвхөн .m3u8 эсвэл .mp4 линкээ хуулсан бөгөөд 403 алдаа гарвал\n"
            "  'Referer (заавал биш)' нүдэнд тухайн сайтын хаягийг (жнь: https://hentaihaven.xxx/) бичнэ үү.\n\n"
            "━━━ АРГА В: Локал видеоноос SRT гаргах ━━━\n"
            "• Хэрэв видеогоо өмнө нь татчихсан бол '🎬 Локал видео' товчоор файлаа сонгоод\n"
            "  шууд Whisper AI / Video OCR + Монгол SRT үүсгэж болно."
        )
        box.insert("0.0", guide)
        box.configure(state="disabled")

        ctk.CTkButton(
            win, text="Ойлголоо", width=130, height=36, corner_radius=9,
            fg_color=self.CRIMSON, hover_color=self.CRIMSON_DARK,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=win.destroy,
        ).pack(pady=(0, 16))

    # ------------------------------------------------------------------
    # URL Paste & Verify / Local Video Pick
    # ------------------------------------------------------------------
    def _ingest_raw_input(self, raw_text: str) -> tuple[str, str, dict[str, str]]:
        """Parse plain URL or Copy-as-cURL, syncing URL and Referer fields cleanly."""
        parsed = core.parse_curl_or_url(raw_text)
        url = parsed["url"]
        headers = parsed["headers"]
        referer = parsed["referer"]

        if headers:
            self.parsed_extra_headers = dict(headers)
            if url:
                self.url_entry.delete(0, "end")
                self.url_entry.insert(0, url)
            if referer:
                self.referer_entry.delete(0, "end")
                self.referer_entry.insert(0, referer)
            self.log(f"📋 cURL/Fetch командаас URL болон {len(headers)} header автоматаар задлав.")
        else:
            # Plain URL pasted -> keep manual referer if user typed one, clear stale cURL headers
            if not self.verified_info or self.verified_info.get("url") != url:
                self.parsed_extra_headers = {}

        eff_referer = self.referer_entry.get().strip() or referer
        return url, eff_referer, dict(self.parsed_extra_headers)

    def paste_url_and_verify(self):
        try:
            clip = self.clipboard_get().strip()
        except Exception:
            clip = ""
        if not clip:
            self.log("⚠️ Clipboard хоосон байна.")
            return
        self.url_entry.delete(0, "end")
        self.url_entry.insert(0, clip)
        self.verify_url()

    def pick_local_video(self):
        if self.working:
            return
        path = filedialog.askopenfilename(
            title="Видео файл сонгох",
            filetypes=[
                ("Видео файлууд", "*.mp4 *.mkv *.webm *.mov *.avi *.ts"),
                ("Бүх файлууд", "*.*"),
            ],
        )
        if not path:
            return
        self.local_video_path = path
        self.verified_info = None
        self.parsed_extra_headers = {}
        self.url_entry.delete(0, "end")
        self.url_entry.insert(0, path)

        meta = core.probe_video_metadata(path)
        fname = os.path.basename(path)
        dur = core.format_duration(meta.get("duration", 0))
        res_str = f"{meta.get('width', 0)}x{meta.get('height', 0)}" if meta.get("width") else "—"
        sub_count = len(meta.get("subtitle_streams") or [])
        sub_txt = f"{sub_count} soft track" if sub_count else "AI / OCR ашиглана"

        self.site_badge_label.configure(text="● ЛОКАЛ ВИДЕО", text_color="#60A5FA")
        self._poster_ctk_image = None
        self.preview_image_label.configure(image=None, text=f"🎬 Локал видео\n{res_str}")
        self.video_title_label.configure(text=fname)
        self.video_meta_label.configure(text=f"Хугацаа: {dur}  |  Хадмал: {sub_txt}")
        self.mode_combo.set("Зөвхөн SRT")
        self.log(f"🎬 Локал видео сонголоо: {fname} ({dur}, {res_str})")

    def verify_url(self):
        raw = self.url_entry.get().strip()
        if not raw or self.working:
            return
        if os.path.exists(raw):
            self.local_video_path = raw
            self.verified_info = None
            return

        url, eff_referer, extra_headers = self._ingest_raw_input(raw)
        if not url:
            self.log("⚠️ Хүчинтэй URL эсвэл cURL команд олдсонгүй.")
            return

        self.local_video_path = None
        self.cancel_event.clear()
        self._set_busy(True)
        self.set_state("checking")
        self.set_progress(15.0, "Видеоны мэдээлэл болон чанаруудыг шалгаж байна...")

        _, allowed_sub_langs, _ = self._get_srt_lang_config()
        do_translate_mn = bool(self.translate_mn_var.get())

        def worker():
            try:
                info = core.extract_video_info(
                    url,
                    session_path=HANIME_SESSION_PATH,
                    referer=eff_referer,
                    extra_headers=extra_headers,
                    profile_dir=BROWSER_PROFILE_DIR,
                    allowed_sub_langs=allowed_sub_langs,
                    cancel_event=self.cancel_event,
                    log_cb=self.log,
                )
                self.verified_info = info
                self.parsed_extra_headers = dict(info.get("extra_headers") or extra_headers or {})
                self._apply_verified_info(info)
                caps = info.get("captured_subtitles") or []
                filtered_caps = core.filter_subtitles_by_lang(caps, allowed_sub_langs)
                preview_cap = filtered_caps[0] if filtered_caps else (caps[0] if caps else None)
                if preview_cap and preview_cap.get("srt_text"):
                    preview_cues = core.parse_srt_text(preview_cap["srt_text"])
                    self.clear_srt_preview(
                        f"─── Сайтаас барьсан бэлэн SRT ({preview_cap['label']}, {len(preview_cues)} мөр) ───"
                    )
                    for c in preview_cues[:40]:
                        self.append_srt_cue(c)
                    self.after(0, lambda: (
                        self.view_tab_switch.set("SRT Урьдчилан харах"),
                        self._switch_console_tab("SRT Урьдчилан харах"),
                    ))
                    tr_hint = " + Монгол руу орчуулна уу" if do_translate_mn else ""
                    self.log(
                        f"🎉 Бэлэн SRT ({preview_cap['label']}, {len(preview_cues)} мөр) олдлоо! "
                        f"Одоо '▶ ЭХЛҮҮЛЭХ' дарж хадгална уу{tr_hint}."
                    )
                self.set_progress(100.0, f"Шалгаж дууслаа: {info['title']}")
                self.set_state("ready")
                self._refresh_chrome_badge()
            except core.TaskCancelled:
                self.log("⚠️ Шалгалтыг зогсоолоо.")
                self.set_state("cancelled")
            except Exception as e:
                self.log(f"❌ Шалгахад алдаа гарлаа: {e}")
                self.set_progress(0.0, "Шалгалт амжилтгүй боллоо")
                self.set_state("error")
            finally:
                self._set_busy(False)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_verified_info(self, info: dict):
        title = info.get("title", "Video")
        site = info.get("site", "Video").upper()
        dur = core.format_duration(info.get("duration", 0))
        native_subs = info.get("native_subtitles") or []
        sub_label = f"Soft ({', '.join(native_subs[:3])})" if native_subs else "Шигтгэсэн (AI/OCR)"

        qual_options = []
        unlocked_opts = []
        for q in info.get("qualities", []):
            lbl = f"{q['label']} (Premium 🔒)" if q.get("locked") else q["label"]
            qual_options.append(lbl)
            if not q.get("locked"):
                unlocked_opts.append(lbl)
        if not qual_options:
            qual_options = ["1080p", "720p"]
            unlocked_opts = ["1080p", "720p"]
        pref_q = (self.settings.get("quality") or "1080p").lower()
        default_q = next((x for x in unlocked_opts if x.lower() == pref_q), unlocked_opts[0] if unlocked_opts else qual_options[0])

        def _upd_ui():
            self.site_badge_label.configure(text=f"● {site}", text_color="#34D399")
            self.video_title_label.configure(text=title)
            self.video_meta_label.configure(text=f"Хугацаа: {dur}  |  Хадмал: {sub_label}")
            self.quality_menu.configure(values=qual_options)
            if default_q:
                self.quality_menu.set(default_q)

        self.after(0, _upd_ui)
        self.log(
            f"✅ Олдлоо: {title} | Хугацаа: {dur} | "
            f"Боломжит чанарууд: {', '.join(q['label'] for q in info.get('qualities', []) if not q.get('locked'))}"
        )

        # Fetch poster image asynchronously
        poster_url = info.get("poster_url")
        if poster_url:
            def _load_poster():
                try:
                    r = httpx.get(
                        poster_url,
                        headers={"User-Agent": core.USER_AGENT, "Referer": "https://hanime.tv/"},
                        timeout=12.0,
                        follow_redirects=True,
                    )
                    if r.status_code == 200 and len(r.content) > 500:
                        img = Image.open(io.BytesIO(r.content)).convert("RGB")
                        img.thumbnail((310, 156))
                        ctk_img = ctk.CTkImage(light_image=img, dark_image=img, size=img.size)

                        def _set_img():
                            self._poster_ctk_image = ctk_img
                            self.preview_image_label.configure(image=ctk_img, text="")

                        self.after(0, _set_img)
                except Exception:
                    pass

            threading.Thread(target=_load_poster, daemon=True).start()

    # ------------------------------------------------------------------
    # Standalone Translate Existing SRT File
    # ------------------------------------------------------------------
    def translate_existing_srt(self):
        if self.working:
            return
        srt_path = filedialog.askopenfilename(
            title="Монгол руу орчуулах хадмал (.srt/.vtt/.ass) сонгох",
            filetypes=[("Хадмалын файлууд", "*.srt *.vtt *.ass *.ssa"), ("Бүх файлууд", "*.*")],
        )
        if not srt_path:
            return

        stem, _ = os.path.splitext(srt_path)
        out_mn = f"{stem}.mn.srt"
        self.last_output_dir = os.path.dirname(os.path.abspath(out_mn))
        self.cancel_event.clear()
        self._set_busy(True)
        self.set_state("translating")
        self.clear_srt_preview(f"─── Монгол орчуулга: {os.path.basename(out_mn)} ───")
        self.view_tab_switch.set("SRT Урьдчилан харах")
        self._switch_console_tab("SRT Урьдчилан харах")
        self._task_started_at = time.time()

        def worker():
            try:
                self.after(0, lambda: self.metric_stage.configure(text="Орчуулга"))

                def on_prog(d):
                    elapsed = core.format_duration(time.time() - self._task_started_at)
                    done, tot = d.get("done", 0), d.get("total", 0)
                    self.set_progress(d.get("percent", 0.0), f"Монгол руу орчуулж байна: {done} / {tot} мөр")
                    self.after(0, lambda: (
                        self.metric_progress.configure(text=f"{done} / {tot}"),
                        self.metric_size_cues.configure(text=f"{done} мөр"),
                        self.metric_speed.configure(text=elapsed),
                    ))

                core.translate_srt_file(
                    srt_path,
                    out_mn,
                    target_lang="mn",
                    cancel_event=self.cancel_event,
                    progress_cb=on_prog,
                    cue_cb=self.append_srt_cue,
                    log_cb=self.log,
                )
                self.last_srt_path = out_mn
                self.set_progress(100.0, f"Орчуулж дууслаа: {os.path.basename(out_mn)}")
                self.set_state("done")
            except core.TaskCancelled:
                self.log("⚠️ Орчуулгыг зогсоолоо.")
                self.set_state("cancelled")
            except Exception as e:
                self.log(f"❌ Орчуулахад алдаа гарлаа: {e}")
                self.set_state("error")
            finally:
                self._set_busy(False)

        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------------
    # Full Series Discovery & Batch Episode Downloader
    # ------------------------------------------------------------------
    def _collect_pipeline_options(self) -> dict:
        srt_lang_choice, allowed_sub_langs, ytdlp_sub_langs = self._get_srt_lang_config()
        return {
            "base_out_dir": self.path_entry.get().strip() or DEFAULT_SETTINGS["save_path"],
            "mode": self.mode_combo.get(),  # "Видео + SRT" | "Зөвхөн Видео" | "Зөвхөн SRT"
            "selected_quality": self.quality_menu.get(),
            "threads": int(self.threads_combo.get() or "8"),
            "srt_lang_choice": srt_lang_choice,
            "allowed_sub_langs": allowed_sub_langs,
            "ytdlp_sub_langs": ytdlp_sub_langs,
            "srt_method": self.srt_method_combo.get(),
            "whisper_mode": self.whisper_mode_menu.get(),
            "whisper_model": self.whisper_model_menu.get(),
            "whisper_device": self.whisper_device_combo.get(),
            "ocr_fps": float(self.ocr_fps_combo.get() or "2.0"),
            "ocr_crop": float((self.ocr_crop_combo.get() or "24%").replace("%", "")) / 100.0,
            "do_resume": bool(self.resume_var.get()),
            "organize_folders": bool(self.organize_folders_var.get()),
            "custom_name": self.custom_name_entry.get().strip(),
        }

    def open_series_downloader(self):
        if self.working:
            return
        raw = self.url_entry.get().strip()
        if raw and os.path.exists(raw):
            messagebox.showinfo("Мэдээлэл", "Энэ нь локал файл байна. Вэб сайтын цуврал эсвэл 1-р ангийн линк оруулна уу.")
            return

        target_url = core.parse_curl_or_url(raw)["url"] if raw else ""
        if not target_url:
            # Automatically fall back to open non-ad Chrome tab if URL field is empty
            tabs = core.list_chrome_open_tabs(BROWSER_PROFILE_DIR)
            ad_hints = ("ref=intersidal", "popunder", "doubleclick", "exoclick", "pornhaven.")
            clean = [t for t in tabs if not any(h in (t.get("url") or "").lower() for h in ad_hints)]
            if clean:
                target_url = clean[0]["url"]
                self.url_entry.delete(0, "end")
                self.url_entry.insert(0, target_url)
            else:
                messagebox.showwarning(
                    "Анхаар",
                    "Цувралын эсвэл аль нэг ангийн URL хаягаа оруулна уу (жнь: https://hentaihaven.xxx/watch/...).",
                )
                return

        self.cancel_event.clear()
        self._set_busy(True)
        self._reset_metrics("Анги хайж байна")
        self.set_state("checking")
        self.set_progress(20.0, "Цувралын бүх ангийн жагсаалтыг хайж байна...")

        def worker():
            try:
                series_data = core.discover_series_episodes(
                    target_url,
                    profile_dir=BROWSER_PROFILE_DIR,
                    session_path=HANIME_SESSION_PATH,
                    cancel_event=self.cancel_event,
                    log_cb=self.log,
                )
                self.set_progress(100.0, f"Олдсон: {series_data['series_title']} ({len(series_data['episodes'])} анги)")
                self.set_state("ready")
                self._set_busy(False)
                self.after(0, lambda: self._show_series_picker(series_data))
            except core.TaskCancelled:
                self.log("⚠️ Цуврал хайлтыг зогсоолоо.")
                self.set_progress(0.0, "Зогсоосон")
                self.set_state("cancelled")
                self._set_busy(False)
            except Exception as e:
                self.log(f"❌ Цувралын анги хайхад алдаа гарлаа: {e}")
                self.set_progress(0.0, "Хайлт амжилтгүй боллоо")
                self.set_state("error")
                self._set_busy(False)

        threading.Thread(target=worker, daemon=True).start()

    def _show_series_picker(self, series_data: dict):
        episodes = series_data.get("episodes") or []
        if not episodes:
            messagebox.showinfo("Анги олдсонгүй", "Энэ хуудаснаас ангиудын жагсаалт олдсонгүй.")
            return

        win = ctk.CTkToplevel(self)
        win.title(f"📚 Бүх анги татах — {series_data.get('series_title', 'Series')}")
        win.geometry("680x540")
        win.configure(fg_color="#0B0D13")
        win.transient(self)
        win.grab_set()
        try:
            win.lift()
            win.focus_force()
            win.attributes("-topmost", True)
            win.after(250, lambda: win.attributes("-topmost", False))
        except Exception:
            pass

        # Series Folder Name Editor
        top = ctk.CTkFrame(win, fg_color="#12151E", border_width=1, border_color="#222736", corner_radius=12)
        top.pack(fill="x", padx=18, pady=(16, 10))
        top.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            top, text="Цувралын хавтасны нэр:", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"), text_color=self.TEXT_MAIN,
        ).grid(row=0, column=0, padx=14, pady=(10, 4), sticky="w")

        series_name_entry = ctk.CTkEntry(
            top, height=34, corner_radius=8, fg_color="#090B10", border_color="#262C3D",
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"), text_color="white",
        )
        series_name_entry.grid(row=1, column=0, padx=14, pady=(0, 6), sticky="ew")
        series_name_entry.insert(0, series_data.get("series_title") or "Series")

        base_dir_preview = self.path_entry.get().strip() or DEFAULT_SETTINGS["save_path"]
        preview_lbl = ctk.CTkLabel(
            top,
            text=f"📂 Хадгалах бүтэц: {base_dir_preview}\\{series_data.get('series_title') or 'Series'}\\Episode 01\\ (MP4 + SRT)",
            anchor="w",
            font=ctk.CTkFont(family="Consolas", size=10), text_color="#34D399",
        )
        preview_lbl.grid(row=2, column=0, padx=14, pady=(0, 10), sticky="w")

        def _refresh_path_preview(_e=None):
            sn = core.sanitize_filename(series_name_entry.get().strip() or "Series")
            preview_lbl.configure(text=f"📂 Хадгалах бүтэц: {base_dir_preview}\\{sn}\\Episode 01\\ (MP4 + SRT)")

        series_name_entry.bind("<KeyRelease>", _refresh_path_preview)

        # Select All / Clear row
        sel_bar = ctk.CTkFrame(win, fg_color="transparent")
        sel_bar.pack(fill="x", padx=18, pady=(0, 6))

        ctk.CTkLabel(
            sel_bar, text=f"Олдсон ангиуд ({len(episodes)}):", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"), text_color="#CBD5E1",
        ).pack(side="left")

        ep_vars: list[tuple[ctk.BooleanVar, dict]] = []
        start_btn_ref: list[Optional[ctk.CTkButton]] = [None]

        def _update_count():
            cnt = sum(1 for v, _ in ep_vars if v.get())
            btn = start_btn_ref[0]
            if btn is not None:
                btn.configure(
                    text=f"▶ Сонгосон ангиудыг татах ({cnt} анги)",
                    state="normal" if cnt > 0 else "disabled",
                )

        def _set_all(val: bool):
            for v, _ in ep_vars:
                v.set(val)
            _update_count()

        ctk.CTkButton(
            sel_bar, text="Цэвэрлэх", width=76, height=26, corner_radius=7,
            fg_color=self.SURFACE, hover_color="#252B3B", border_width=1, border_color="#2E364A",
            font=ctk.CTkFont(family="Segoe UI", size=10), command=lambda: _set_all(False),
        ).pack(side="right")

        ctk.CTkButton(
            sel_bar, text="Бүгдийг сонгох", width=106, height=26, corner_radius=7,
            fg_color=self.SURFACE, hover_color="#252B3B", border_width=1, border_color="#2E364A",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), command=lambda: _set_all(True),
        ).pack(side="right", padx=(0, 6))

        # Pack bottom button bar BEFORE expandable scroll list so action buttons are ALWAYS visible!
        btn_row = ctk.CTkFrame(win, fg_color="transparent")
        btn_row.pack(side="bottom", fill="x", padx=18, pady=(0, 16))

        scroll = ctk.CTkScrollableFrame(
            win, fg_color="#12151E", border_width=1, border_color="#222736", corner_radius=10
        )
        scroll.pack(fill="both", expand=True, padx=18, pady=(0, 12))

        for ep in episodes:
            var = ctk.BooleanVar(value=True)
            ep_vars.append((var, ep))
            row_f = ctk.CTkFrame(scroll, fg_color="#0D1018", corner_radius=8)
            row_f.pack(fill="x", padx=6, pady=3)
            short_u = ep["url"][:78] + ("..." if len(ep["url"]) > 78 else "")
            cb = ctk.CTkCheckBox(
                row_f,
                text=f"  {ep['label']}   —   {ep['title'][:45]}   ({short_u})",
                variable=var,
                command=_update_count,
                font=ctk.CTkFont(family="Segoe UI", size=11),
                text_color="#E2E8F0",
                fg_color=self.CRIMSON,
                hover_color=self.CRIMSON_DARK,
            )
            cb.pack(anchor="w", padx=10, pady=7)

        def _launch():
            chosen_eps = [ep for v, ep in ep_vars if v.get()]
            if not chosen_eps:
                return
            sname = core.sanitize_filename(series_name_entry.get().strip() or series_data.get("series_title") or "Series")
            win.destroy()
            self._run_batch_episodes(sname, chosen_eps)

        start_batch_btn = ctk.CTkButton(
            btn_row,
            text=f"▶ Сонгосон ангиудыг татах ({len(episodes)} анги)",
            height=40,
            corner_radius=10,
            fg_color=self.CRIMSON,
            hover_color=self.CRIMSON_DARK,
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            command=_launch,
        )
        start_batch_btn.pack(side="right")
        start_btn_ref[0] = start_batch_btn

        ctk.CTkButton(
            btn_row, text="Болих", width=96, height=40, corner_radius=10,
            fg_color=self.SURFACE, hover_color="#252B3B", border_width=1, border_color="#2E364A",
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"), command=win.destroy,
        ).pack(side="left")

    def _run_batch_episodes(self, series_name: str, episodes: list[dict]):
        if self.working or not episodes:
            return
        self.save_settings()
        opts = self._collect_pipeline_options()
        opts["organize_folders"] = True  # Always organize batch series into clean per-episode folders!
        os.makedirs(opts["base_out_dir"], exist_ok=True)
        series_dir = os.path.join(opts["base_out_dir"], core.sanitize_filename(series_name, fallback="Series"))
        os.makedirs(series_dir, exist_ok=True)
        self.last_output_dir = series_dir

        self.cancel_event.clear()
        self._set_busy(True)
        self._task_started_at = time.time()
        self.clear_srt_preview()
        self.log(f"📚 Цуврал таталт эхэллээ: '{series_name}' — нийт {len(episodes)} анги")
        self.log(f"📂 Хавтас: {series_dir}")

        def worker():
            succeeded: list[str] = []
            failed: list[tuple[str, str]] = []
            total_eps = len(episodes)
            use_chrome_directly = bool((self.verified_info or {}).get("site") == "browser-capture")
            try:
                for idx_ep, ep in enumerate(episodes, start=1):
                    core.check_cancel(self.cancel_event)
                    ep_lbl = ep.get("label") or f"Episode {idx_ep:02d}"
                    ep_url = ep["url"]
                    prefix = f"[{idx_ep}/{total_eps}] "
                    self.log(f"\n━━━ {prefix}{ep_lbl} эхэллээ: {ep_url} ━━━")
                    try:
                        ep_dir, _sdir, summary_files = self._execute_single_episode(
                            opts,
                            is_local_file=False,
                            parsed_url=ep_url,
                            series_override=series_name,
                            ep_label_override=ep_lbl,
                            batch_prefix=prefix,
                            is_batch=True,
                            prefer_chrome=use_chrome_directly,
                        )
                        if (self.verified_info or {}).get("site") == "browser-capture":
                            use_chrome_directly = True
                        succeeded.append(ep_lbl)
                        self.log(f"✅ {prefix}{ep_lbl} дууслаа → {ep_dir} ({', '.join(summary_files)})")
                    except core.TaskCancelled:
                        raise
                    except Exception as ep_err:
                        failed.append((ep_lbl, str(ep_err)))
                        self.log(f"❌ {prefix}{ep_lbl} алдаа: {ep_err} — дараагийн анги руу шилжиж байна...")

                total_elapsed = core.format_duration(time.time() - self._task_started_at)
                self.last_output_dir = series_dir
                self.after(0, lambda: (
                    self.metric_stage.configure(text=f"Дууслаа ({len(succeeded)}/{total_eps})"),
                    self.metric_speed.configure(text=total_elapsed),
                ))
                self.set_progress(
                    100.0,
                    f"Цуврал дууслаа: {len(succeeded)}/{total_eps} амжилттай ({total_elapsed})",
                )
                self.set_state("done" if not failed else ("done" if succeeded else "error"))
                self.log(f"\n🎉 Цуврал таталт дууслаа ({total_elapsed})! Амжилттай: {len(succeeded)}/{total_eps}")
                if failed:
                    self.log("⚠️ Алдаатай ангиуд: " + "; ".join(f"{lbl}: {err}" for lbl, err in failed))
                self.log(f"📂 Цувралын хавтас: {series_dir}")
            except core.TaskCancelled:
                self.log(f"⚠️ Цуврал таталтыг зогсоолоо (дууссан: {len(succeeded)}/{total_eps}).")
                self.set_progress(0.0, "Зогсоосон")
                self.set_state("cancelled")
            finally:
                self._set_busy(False)

        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------------
    # Single Episode Execution Engine (shared by single + batch mode)
    # ------------------------------------------------------------------
    def _execute_single_episode(
        self,
        opts: dict,
        *,
        is_local_file: bool = False,
        raw_input: str = "",
        parsed_url: str = "",
        eff_referer: str = "",
        extra_headers: Optional[dict] = None,
        pre_info: Optional[dict] = None,
        series_override: str = "",
        ep_label_override: str = "",
        batch_prefix: str = "",
        is_batch: bool = False,
        prefer_chrome: bool = False,
    ) -> tuple[str, str, list[str]]:
        mode = opts["mode"]
        selected_quality = opts["selected_quality"]
        threads = opts["threads"]
        srt_lang_choice = opts["srt_lang_choice"]
        allowed_sub_langs = opts["allowed_sub_langs"]
        ytdlp_sub_langs = opts["ytdlp_sub_langs"]
        srt_method = opts["srt_method"]
        whisper_mode = opts["whisper_mode"]
        whisper_model = opts["whisper_model"]
        whisper_device = opts["whisper_device"]
        ocr_fps = opts["ocr_fps"]
        ocr_crop = opts["ocr_crop"]
        do_resume = opts["do_resume"]
        organize_folders = opts["organize_folders"]
        custom_name = opts["custom_name"] if not is_batch else ""
        extra_headers = dict(extra_headers or {})

        ep_started = time.time()
        temp_video_to_delete: Optional[str] = None
        video_path: Optional[str] = None
        native_srts: list[str] = []
        info: Optional[dict] = None
        out_dir = opts["base_out_dir"]
        series_dir = out_dir
        stem = "Video"

        self._reset_metrics(f"{batch_prefix}Бэлдэж байна")

        try:
            # Batch Resume fast-skip if episode folder already has completed MP4 + SRT
            if is_batch and do_resume and series_override and ep_label_override:
                cand_dir, cand_stem, cand_sdir = core.build_episode_output_dir(
                    opts["base_out_dir"],
                    f"{series_override} {ep_label_override}",
                    url=parsed_url,
                    series_override=series_override,
                    ep_label_override=ep_label_override,
                    organize_folders=True,
                )
                if os.path.isdir(cand_dir):
                    ex_vids = [
                        f for f in os.listdir(cand_dir)
                        if f.lower().endswith((".mp4", ".mkv", ".webm"))
                        and not f.endswith(".muxing.mp4")
                        and os.path.getsize(os.path.join(cand_dir, f)) > 50_000
                    ]
                    ex_srts = [
                        f for f in os.listdir(cand_dir)
                        if f.lower().endswith(".srt")
                        and os.path.getsize(os.path.join(cand_dir, f)) > 20
                    ]
                    need_vid = mode in ("Видео + SRT", "Зөвхөн Видео")
                    need_srt = mode in ("Видео + SRT", "Зөвхөн SRT")
                    if (not need_vid or ex_vids) and (not need_srt or ex_srts):
                        self.log(f"⏭️ {batch_prefix}{ep_label_override} аль хэдийн хавтсанд бэлэн байна — алгаслаа.")
                        return cand_dir, cand_sdir, sorted(ex_vids + ex_srts)

            # Step 1: Resolve video source (local file OR remote URL)
            if is_local_file:
                video_path = os.path.abspath(raw_input)
                raw_title = custom_name or os.path.splitext(os.path.basename(video_path))[0]
                out_dir, stem, series_dir = core.build_episode_output_dir(
                    opts["base_out_dir"], raw_title, organize_folders=organize_folders
                )
                os.makedirs(out_dir, exist_ok=True)
                self.log(f"🎬 Локал видео ашиглаж байна: {os.path.basename(video_path)}")
            else:
                info = pre_info
                if not info or (info.get("url") != parsed_url and info.get("site") != "browser-capture"):
                    self.set_state("checking")
                    self.after(0, lambda: self.metric_stage.configure(text=f"{batch_prefix}Шалгаж байна"))
                    self.set_progress(5.0, f"{batch_prefix}Видеоны мэдээлэл татаж байна...")
                    info = core.extract_video_info(
                        parsed_url,
                        session_path=HANIME_SESSION_PATH,
                        referer=eff_referer,
                        extra_headers=extra_headers,
                        profile_dir=BROWSER_PROFILE_DIR,
                        allowed_sub_langs=allowed_sub_langs,
                        prefer_chrome=prefer_chrome,
                        cancel_event=self.cancel_event,
                        log_cb=self.log,
                    )
                    self.verified_info = info
                    self._apply_verified_info(info)

                raw_title = custom_name or info.get("title") or info.get("slug") or "Video"
                out_dir, stem, series_dir = core.build_episode_output_dir(
                    opts["base_out_dir"],
                    raw_title,
                    url=parsed_url,
                    series_override=series_override,
                    ep_label_override=ep_label_override,
                    organize_folders=organize_folders,
                )
                os.makedirs(out_dir, exist_ok=True)
                self.last_output_dir = series_dir if is_batch else out_dir

                site_type = info.get("site")
                is_srt_only = mode == "Зөвхөн SRT"

                # FAST PATH: If site already gave matching ready-made subtitles and user only wants SRT, skip downloading video!
                matching_caps = core.filter_subtitles_by_lang(
                    info.get("captured_subtitles") or [], allowed_sub_langs, keep_und_if_none=False
                )
                matching_hls_subs = core.filter_subtitles_by_lang(
                    info.get("hls_subtitle_tracks") or [], allowed_sub_langs, keep_und_if_none=False
                )
                has_ready_subs = bool(matching_caps or matching_hls_subs)
                skip_video_download = (
                    site_type == "direct-subtitle"
                    or (is_srt_only and has_ready_subs)
                    or (site_type == "browser-capture" and info.get("video_kind") == "none")
                )

                if skip_video_download:
                    if mode == "Зөвхөн Видео":
                        raise RuntimeError("Энэ холбоос дээр зөвхөн хадмал баригдсан (видео урсгал байхгүй).")
                    self.log("⚡ Сайтаас бэлэн хадмал баригдсан тул видео таталгүйгээр шууд SRT хадгалж байна!")
                else:
                    playable = [q for q in info.get("qualities", []) if not q.get("locked") and q.get("kind") != "subtitle-only"]
                    if not playable:
                        raise RuntimeError("Татах боломжтой видео чанар олдсонгүй.")

                    chosen = next(
                        (q for q in playable if q["label"].lower() == selected_quality.lower()),
                        playable[0],
                    )

                    # Smart optimization: if SRT-only with Whisper AI only, lowest quality downloads 3-4x faster!
                    if is_srt_only and srt_method == "Whisper AI" and len(playable) > 1:
                        lowest = min(playable, key=lambda q: q.get("height") or 9999)
                        if lowest["label"] != chosen["label"]:
                            self.log(
                                f"⚡ Зөвхөн Whisper SRT тул дууг хурдан авахын тулд {lowest['label']} түр татна."
                            )
                            chosen = lowest

                    dl_dir = tempfile.gettempdir() if is_srt_only else out_dir
                    safe_q_lbl = core.sanitize_filename(chosen["label"], fallback="video")
                    chosen_kind = chosen.get("kind") or site_type
                    ext = chosen.get("ext") or info.get("ext", ".mp4")
                    if chosen_kind != "direct-media":
                        ext = ".mp4"
                    target_mp4 = os.path.join(
                        dl_dir,
                        f"{stem}{ext}" if chosen_kind == "direct-media" else f"{stem}_{safe_q_lbl}.mp4",
                    )

                    self.set_state("downloading")
                    self.after(0, lambda lbl=chosen["label"]: self.metric_stage.configure(text=f"{batch_prefix}Таталт ({lbl})"))

                    def on_dl_prog(d):
                        pct = d.get("percent", 0.0)
                        done = d.get("done", 0)
                        tot = d.get("total", 0)
                        mb = d.get("bytes", 0) / (1024 * 1024)
                        spd = d.get("speed_bps", 0.0) / (1024 * 1024)
                        track_lbl = d.get("track") or "Видео"
                        if d.get("stage") == "mux":
                            stage_txt = f"{batch_prefix}FFmpeg MP4 нэгтгэж байна..."
                            prog_txt = f"{done} / {tot}"
                        elif chosen_kind == "direct-media":
                            stage_txt = f"{batch_prefix}Файл татаж байна: {mb:.1f} MB"
                            prog_txt = f"{done} / {tot} MB" if tot > 0 else f"{mb:.1f} MB"
                        else:
                            stage_txt = f"{batch_prefix}{track_lbl} татаж байна: {done} / {tot} ({mb:.1f} MB)"
                            prog_txt = f"{done} / {tot}"
                        self.set_progress(pct, stage_txt)
                        spd_txt = f"{spd:.2f} MB/s" if spd > 0 else core.format_duration(time.time() - ep_started)
                        self.after(0, lambda p=prog_txt, m=f"{mb:.1f} MB", s=spd_txt: (
                            self.metric_progress.configure(text=p),
                            self.metric_size_cues.configure(text=m),
                            self.metric_speed.configure(text=s),
                        ))

                    req_hdrs = chosen.get("headers") or info.get("extra_headers") or extra_headers
                    if chosen_kind == "hanime.tv":
                        video_path = core.download_hls_video(
                            chosen["url"],
                            target_mp4,
                            m3u8_text=info.get("m3u8_cache", {}).get(chosen["label"]),
                            audio_m3u8_url=chosen.get("audio_url") or None,
                            referer="https://hanime.tv/",
                            threads=threads,
                            resume=do_resume,
                            cancel_event=self.cancel_event,
                            progress_cb=on_dl_prog,
                            log_cb=self.log,
                        )
                    elif chosen_kind == "direct-hls":
                        video_path = core.download_hls_video(
                            chosen["url"],
                            target_mp4,
                            m3u8_text=info.get("m3u8_cache", {}).get(chosen["label"]),
                            audio_m3u8_url=chosen.get("audio_url") or None,
                            referer=eff_referer or None,
                            extra_headers=req_hdrs,
                            threads=threads,
                            resume=do_resume,
                            cancel_event=self.cancel_event,
                            progress_cb=on_dl_prog,
                            log_cb=self.log,
                        )
                    elif chosen_kind == "direct-media":
                        video_path = core.download_direct_video_file(
                            chosen["url"],
                            target_mp4,
                            referer=eff_referer or None,
                            extra_headers=req_hdrs,
                            resume=do_resume,
                            cancel_event=self.cancel_event,
                            progress_cb=on_dl_prog,
                            log_cb=self.log,
                        )
                    else:
                        video_path, native_srts = core.download_ytdlp_video(
                            parsed_url,
                            dl_dir,
                            stem,
                            quality_height=chosen.get("height"),
                            download_subs=(mode != "Зөвхөн Видео"),
                            sub_langs=ytdlp_sub_langs,
                            allowed_sub_langs=allowed_sub_langs,
                            referer=eff_referer or None,
                            extra_headers=req_hdrs,
                            profile_dir=BROWSER_PROFILE_DIR,
                            cancel_event=self.cancel_event,
                            progress_cb=on_dl_prog,
                            log_cb=self.log,
                        )

                    if is_srt_only:
                        temp_video_to_delete = video_path

            # Step 2: SRT Extraction / Generation
            produced_srts: list[str] = []
            if mode in ("Видео + SRT", "Зөвхөн SRT"):
                core.check_cancel(self.cancel_event)

                used_srt_paths: set[str] = set()

                def _alloc_srt_path(lang_tag: str, fallback_slug: str, total_count: int) -> str:
                    if lang_tag and lang_tag != "und":
                        base_name = f"{stem}.{lang_tag}"
                    elif total_count == 1:
                        base_name = stem
                    else:
                        base_name = f"{stem}_{fallback_slug}"
                    cand = os.path.join(out_dir, f"{base_name}.srt")
                    n = 2
                    while cand in used_srt_paths:
                        cand = os.path.join(out_dir, f"{base_name}_{n}.srt")
                        n += 1
                    used_srt_paths.add(cand)
                    return cand

                # 2a-0. Direct / Browser-captured ready-made subtitles from site (filtered by selected language)!
                if info and info.get("captured_subtitles"):
                    raw_caps = info["captured_subtitles"]
                    caps = core.filter_subtitles_by_lang(
                        raw_caps, allowed_sub_langs, keep_und_if_none=True
                    )
                    if allowed_sub_langs and len(caps) < len(raw_caps):
                        self.log(
                            f"🌐 Хадмалын хэлний шүүлтүүр ({srt_lang_choice}): "
                            f"{len(raw_caps)}-аас {len(caps)} хадмал сонголоо."
                        )
                    for idx_c, cap in enumerate(caps):
                        cap_lang = cap.get("_lang") or "und"
                        lbl_slug = core.sanitize_filename(cap.get("label") or f"sub{idx_c + 1}")
                        if cap.get("is_hls_vtt"):
                            tmp_dst = os.path.join(
                                tempfile.gettempdir(),
                                f"hls_sub_{os.getpid()}_{idx_c}_{int(time.time() * 1000)}.srt",
                            )
                            got = core.download_hls_subtitle_track(
                                cap["url"], tmp_dst, extra_headers=cap.get("headers"), log_cb=self.log
                            )
                            if got and os.path.exists(got):
                                if cap_lang == "und":
                                    try:
                                        with open(got, "r", encoding="utf-8", errors="replace") as sf:
                                            cap_lang = core.detect_subtitle_language(srt_text=sf.read(6000))
                                    except Exception:
                                        cap_lang = "und"
                                if allowed_sub_langs and cap_lang not in allowed_sub_langs:
                                    try:
                                        os.remove(got)
                                    except Exception:
                                        pass
                                    continue
                                dst_srt = _alloc_srt_path(cap_lang, lbl_slug, len(caps))
                                import shutil
                                shutil.move(got, dst_srt)
                                produced_srts.append(dst_srt)
                        elif cap.get("srt_text"):
                            if allowed_sub_langs and cap_lang not in allowed_sub_langs:
                                continue
                            dst_srt = _alloc_srt_path(cap_lang, lbl_slug, len(caps))
                            with open(dst_srt, "w", encoding="utf-8") as sf:
                                sf.write(cap["srt_text"])
                            produced_srts.append(dst_srt)
                            self.log(
                                f"✅ Сайтын бэлэн SRT хадгалагдлаа ({cap_lang.upper()}): {os.path.basename(dst_srt)} "
                                f"({cap.get('cues_count', 0)} мөр)"
                            )

                # 2a-1. HLS Master Playlist #EXT-X-MEDIA:TYPE=SUBTITLES tracks
                if not produced_srts and info and info.get("hls_subtitle_tracks"):
                    req_hdrs = info.get("extra_headers") or extra_headers
                    raw_hls_subs = info["hls_subtitle_tracks"]
                    hls_subs = core.filter_subtitles_by_lang(
                        raw_hls_subs, allowed_sub_langs, keep_und_if_none=True
                    )
                    if allowed_sub_langs and len(hls_subs) < len(raw_hls_subs):
                        self.log(
                            f"🌐 HLS хадмалын шүүлтүүр ({srt_lang_choice}): "
                            f"{len(raw_hls_subs)}-аас {len(hls_subs)} хадмал сонголоо."
                        )
                    for idx_h, sub_track in enumerate(hls_subs):
                        t_lang = sub_track.get("_lang") or "und"
                        lbl_slug = core.sanitize_filename(sub_track.get("lang") or sub_track.get("name") or f"sub{idx_h + 1}")
                        tmp_dst = os.path.join(
                            tempfile.gettempdir(),
                            f"hls_m_sub_{os.getpid()}_{idx_h}_{int(time.time() * 1000)}.srt",
                        )
                        got = core.download_hls_subtitle_track(
                            sub_track["url"],
                            tmp_dst,
                            extra_headers=req_hdrs,
                            log_cb=self.log,
                        )
                        if got and os.path.exists(got):
                            if t_lang == "und":
                                try:
                                    with open(got, "r", encoding="utf-8", errors="replace") as sf:
                                        t_lang = core.detect_subtitle_language(srt_text=sf.read(6000))
                                except Exception:
                                    t_lang = "und"
                            if allowed_sub_langs and t_lang not in allowed_sub_langs:
                                try:
                                    os.remove(got)
                                except Exception:
                                    pass
                                continue
                            dst_srt = _alloc_srt_path(t_lang, lbl_slug, len(hls_subs))
                            import shutil
                            shutil.move(got, dst_srt)
                            produced_srts.append(dst_srt)

                # 2a-2. Check if yt-dlp already grabbed native soft subs
                if not produced_srts and native_srts:
                    for ns in native_srts:
                        dst = os.path.join(out_dir, os.path.basename(ns))
                        if os.path.abspath(ns) != os.path.abspath(dst):
                            import shutil
                            shutil.copy2(ns, dst)
                        produced_srts.append(dst)
                        self.log(f"✅ Сайтаас бэлэн SRT татлаа: {os.path.basename(dst)}")

                # 2b. Check embedded soft subtitle tracks inside container (filtered by language)
                if not produced_srts and video_path:
                    found_embs = core.extract_embedded_subtitles_filtered(
                        video_path,
                        out_dir,
                        stem,
                        allowed_langs=allowed_sub_langs,
                        log_cb=self.log,
                    )
                    if found_embs:
                        produced_srts.extend(found_embs)

                # Show preview for ready-made / extracted SRTs
                if produced_srts and os.path.exists(produced_srts[0]):
                    try:
                        with open(produced_srts[0], "r", encoding="utf-8", errors="replace") as pf:
                            prev_cues = core.parse_srt_text(pf.read())
                        if prev_cues:
                            self.clear_srt_preview(
                                f"─── Хадгалсан SRT ({os.path.basename(produced_srts[0])}, {len(prev_cues)} мөр) ───"
                            )
                            for c in prev_cues[:40]:
                                self.append_srt_cue(c)
                    except Exception:
                        pass

                # 2c. Run Whisper AI and/or Video OCR when no native soft subs exist
                if not produced_srts and video_path:
                    run_whisper = srt_method in ("Whisper AI", "Хоёулаа")
                    run_ocr = srt_method in ("Video OCR", "Хоёулаа")
                    multi = run_whisper and run_ocr

                    if run_whisper:
                        self.set_state("srt")
                        self.after(0, lambda: self.metric_stage.configure(text=f"{batch_prefix}Whisper AI"))
                        lang, w_task = WHISPER_MODES.get(whisper_mode, ("ja", "translate"))
                        suffix = ".whisper.srt" if multi else (".ja.srt" if (lang == "ja" and w_task == "transcribe") else ".en.srt")
                        out_srt = os.path.join(out_dir, f"{stem}{suffix}")
                        self.clear_srt_preview(f"─── Whisper AI ({whisper_model}): {os.path.basename(out_srt)} ───")

                        def on_w_prog(d):
                            elapsed = core.format_duration(time.time() - ep_started)
                            done_s = core.format_duration(d.get("done", 0))
                            tot_s = core.format_duration(d.get("total", 0))
                            cues_n = d.get("cues", 0)
                            self.set_progress(d.get("percent", 0.0), f"{batch_prefix}Whisper AI: {done_s} / {tot_s} ({cues_n} мөр)")
                            self.after(0, lambda p=f"{done_s} / {tot_s}", c=f"{cues_n} мөр", e=elapsed: (
                                self.metric_progress.configure(text=p),
                                self.metric_size_cues.configure(text=c),
                                self.metric_speed.configure(text=e),
                            ))

                        core.generate_srt_whisper(
                            video_path,
                            out_srt,
                            model_size=whisper_model,
                            language=lang,
                            task=w_task,
                            device_pref=whisper_device,
                            cancel_event=self.cancel_event,
                            progress_cb=on_w_prog,
                            cue_cb=self.append_srt_cue,
                            log_cb=self.log,
                        )
                        produced_srts.append(out_srt)

                    if run_ocr:
                        self.set_state("srt")
                        self.after(0, lambda: self.metric_stage.configure(text=f"{batch_prefix}Video OCR"))
                        suffix = ".ocr.srt" if multi else ".ocr.en.srt"
                        out_ocr = os.path.join(out_dir, f"{stem}{suffix}")
                        self.clear_srt_preview(f"─── Video OCR: {os.path.basename(out_ocr)} ───")

                        def on_o_prog(d):
                            elapsed = core.format_duration(time.time() - ep_started)
                            done_s = core.format_duration(d.get("done", 0))
                            tot_s = core.format_duration(d.get("total", 0))
                            cues_n = d.get("cues", 0)
                            self.set_progress(d.get("percent", 0.0), f"{batch_prefix}Video OCR: {done_s} / {tot_s} ({cues_n} мөр)")
                            self.after(0, lambda p=f"{done_s} / {tot_s}", c=f"{cues_n} мөр", e=elapsed: (
                                self.metric_progress.configure(text=p),
                                self.metric_size_cues.configure(text=c),
                                self.metric_speed.configure(text=e),
                            ))

                        core.generate_srt_ocr(
                            video_path,
                            out_ocr,
                            sample_fps=ocr_fps,
                            crop_bottom_ratio=ocr_crop,
                            cancel_event=self.cancel_event,
                            progress_cb=on_o_prog,
                            cue_cb=self.append_srt_cue,
                            log_cb=self.log,
                        )
                        produced_srts.append(out_ocr)

                # No automatic Mongolian translation — keep original English/Japanese SRT directly!

            if produced_srts:
                self.last_srt_path = produced_srts[-1]

            summary_files: list[str] = []
            if video_path and not temp_video_to_delete and os.path.exists(video_path):
                summary_files.append(os.path.basename(video_path))
            summary_files.extend(os.path.basename(p) for p in produced_srts)
            return out_dir, series_dir, summary_files
        finally:
            if temp_video_to_delete and os.path.exists(temp_video_to_delete):
                try:
                    os.remove(temp_video_to_delete)
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # Main Single Download + SRT Pipeline
    # ------------------------------------------------------------------
    def start_pipeline(self):
        if self.working:
            return
        raw_input = self.url_entry.get().strip()
        if not raw_input:
            messagebox.showwarning("Анхаар", "Видеоны URL хаяг эсвэл локал видео файл оруулна уу.")
            return

        self.save_settings()
        opts = self._collect_pipeline_options()
        os.makedirs(opts["base_out_dir"], exist_ok=True)
        self.last_output_dir = opts["base_out_dir"]

        if "(Premium" in opts["selected_quality"]:
            messagebox.showinfo(
                "Premium чанар",
                "1080p нь hanime.tv Premium аккаунт шаардана.\n"
                "720p / 480p / 360p сонгох эсвэл зүүн доод хэсгээс өөрийн Premium аккаунтаар нэвтэрнэ үү.",
            )
            return

        # Parse cURL / plain URL before starting worker thread
        is_local_file = os.path.exists(raw_input)
        parsed_url = ""
        eff_referer = self.referer_entry.get().strip()
        extra_headers = dict(self.parsed_extra_headers)
        if not is_local_file:
            parsed_url, eff_referer, extra_headers = self._ingest_raw_input(raw_input)
            if not parsed_url:
                messagebox.showwarning("Анхаар", "Хүчинтэй URL эсвэл cURL команд оруулна уу.")
                return

        pre_info = self.verified_info
        self.cancel_event.clear()
        self._set_busy(True)
        self._task_started_at = time.time()
        self.clear_srt_preview()

        def worker():
            try:
                ep_dir, _sdir, summary_files = self._execute_single_episode(
                    opts,
                    is_local_file=is_local_file,
                    raw_input=raw_input,
                    parsed_url=parsed_url,
                    eff_referer=eff_referer,
                    extra_headers=extra_headers,
                    pre_info=pre_info,
                )
                self.last_output_dir = ep_dir
                total_elapsed = core.format_duration(time.time() - self._task_started_at)
                self.after(0, lambda: (
                    self.metric_stage.configure(text="Дууслаа"),
                    self.metric_speed.configure(text=total_elapsed),
                ))
                self.set_progress(100.0, f"Бүх үйлдэл амжилттай дууслаа ({total_elapsed})")
                self.set_state("done")
                self.log(f"🎉 Бүх ажил дууслаа ({total_elapsed})! Хадгалсан файлууд: {', '.join(summary_files)}")
                self.log(f"📂 Хавтас: {ep_dir}")
            except core.TaskCancelled:
                self.log("⚠️ Үйлдэл хэрэглэгчийн хүсэлтээр зогслоо.")
                self.set_progress(0.0, "Зогсоосон")
                self.set_state("cancelled")
            except Exception as e:
                self.log(f"❌ Алдаа гарлаа: {e}")
                self.set_progress(0.0, f"Алдаа: {e}")
                self.set_state("error")
            finally:
                self._set_busy(False)

        threading.Thread(target=worker, daemon=True).start()


if __name__ == "__main__":
    base_dir = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
    os.chdir(base_dir)
    if base_dir not in sys.path:
        sys.path.insert(0, base_dir)
    try:
        import mytoon_studio
    except ImportError:
        app = VideoDownloaderGUI()
        app.mainloop()
    else:
        arg_mode = "video" if "--video" in sys.argv else ("webtoon" if "--webtoon" in sys.argv else None)
        mytoon_studio.run_studio(initial_mode=arg_mode)
