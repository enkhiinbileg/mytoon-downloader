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
import tkinter as tk
from tkinter import filedialog, messagebox
from typing import Optional

import customtkinter as ctk
import httpx
from PIL import Image

import video_core as core

# Fix Taskbar Icon for Windows (consistent unified AppUserModelID across MYTOON Studio)
try:
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("MYTOON.Studio.App")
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
    "threads": "16",
    "srt_lang": "Хамгийн их хадмалтай (Авто)",
    "srt_method": "Whisper AI",
    "whisper_mode": "Япон дуу → Англи SRT",
    "whisper_model": "small",
    "whisper_device": "auto",
    "ocr_fps": "2.0",
    "ocr_crop": "24%",
    "translate_mn": False,
    "resume": True,
    "organize_folders": True,
    "notify_complete": True,
    "post_action": "Юу ч хийхгүй",
}

POST_ACTIONS = [
    "Юу ч хийхгүй",
    "Хавтас нээх",
    "Компьютер унтуулах (Sleep)",
    "Компьютер унтраах (Shutdown)",
]

SUB_LANG_MODES = {
    "Хамгийн их хадмалтай (Авто)": {
        "allowed": None,
        "ytdlp": "all",
        "pick_most": True,
        "translate_to": None,
    },
    "Хамгийн их → Испани (ES)": {
        "allowed": None,
        "ytdlp": "all",
        "pick_most": True,
        "translate_to": "es",
    },
    "Хамгийн их → Англи (EN)": {
        "allowed": None,
        "ytdlp": "all",
        "pick_most": True,
        "translate_to": "en",
    },
    "Зөвхөн Испани (ES)": {
        "allowed": {"es"},
        "ytdlp": "es,es-.*,es_.*,spa,esp",
        "pick_most": False,
        "translate_to": None,
    },
    "Испани / Англи (ES/EN)": {
        "allowed": {"es", "en"},
        "ytdlp": "es,es-.*,es_.*,spa,esp,en,en-.*,en_.*,eng",
        "pick_most": False,
        "translate_to": None,
    },
    "Англи / Япон (EN/JA)": {
        "allowed": {"en", "ja"},
        "ytdlp": "en,en-.*,en_.*,eng,ja,ja-.*,ja_.*,jpn",
        "pick_most": False,
        "translate_to": None,
    },
    "Зөвхөн Англи (EN)": {
        "allowed": {"en"},
        "ytdlp": "en,en-.*,en_.*,eng",
        "pick_most": False,
        "translate_to": None,
    },
    "Зөвхөн Япон (JA)": {
        "allowed": {"ja"},
        "ytdlp": "ja,ja-.*,ja_.*,jpn",
        "pick_most": False,
        "translate_to": None,
    },
    "Бүх хэл": {
        "allowed": None,
        "ytdlp": "all",
        "pick_most": False,
        "translate_to": None,
    },
}

WHISPER_MODES = {
    "Япон дуу → Англи SRT": ("ja", "translate"),
    "Япон дуу → Япон SRT": ("ja", "transcribe"),
    "Англи дуу → Англи SRT": ("en", "transcribe"),
    "Испани дуу → Испани SRT": ("es", "transcribe"),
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
        self.update_idletasks()
        try:
            scale = float(self._get_window_scaling())
        except Exception:
            scale = 1.0
        eff_sw = int(self.winfo_screenwidth() / max(scale, 0.5))
        eff_sh = int(self.winfo_screenheight() / max(scale, 0.5))
        init_w = min(1260, max(1060, eff_sw - 48))
        init_h = min(840, max(680, eff_sh - 76))
        self.geometry(f"{init_w}x{init_h}")
        self.minsize(min(1040, init_w), min(680, init_h))
        self.configure(fg_color="#07090E")

        # Studio Dark Design Tokens — 1 Brand Accent (Crimson) + Neutral Surfaces + Semantic Status
        self.CRIMSON = "#E61919"
        self.CRIMSON_DARK = "#B91C1C"
        self.BG_ROOT = "#07090E"
        self.BG_PANEL = "#0C0F16"
        self.BG_CARD = "#121621"
        self.SURFACE = "#171C2A"
        self.SURFACE_HOVER = "#20273A"
        self.BORDER = "#1F2536"
        self.BORDER_LIGHT = "#2C354B"
        self.TEXT_MAIN = "#F1F5F9"
        self.TEXT_SUB = "#CBD5E1"
        self.TEXT_MUTED = "#8B98AD"
        self.GREEN = "#10B981"
        self.AMBER = "#F59E0B"
        self.BLUE = "#3B82F6"
        self.RED_SOFT = "#F87171"

        os.makedirs(APP_DATA_DIR, exist_ok=True)
        self.settings = self.load_settings()

        # Runtime state
        self.working = False
        self.capturing = False
        self.cancel_event = threading.Event()
        self.capture_stop_event = threading.Event()
        self.verified_info: Optional[dict] = None
        self._verified_at: float = 0.0
        self.parsed_extra_headers: dict[str, str] = {}
        self.local_video_path: Optional[str] = None
        self.last_output_dir: Optional[str] = None
        self.last_srt_path: Optional[str] = None
        self._poster_ctk_image = None
        self._task_started_at = 0.0
        self._srt_preview_lines = 0
        self._advanced_open = False
        self._speed_history: list[float] = []
        self._queue_items: list[dict] = []
        self._queue_card_refs: dict[str, dict] = {}
        self._log_error_count = 0
        self._last_error_context: Optional[dict] = None
        self._last_failed_batch: Optional[tuple[str, list[dict]]] = None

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
        self._check_ytdlp_update_bg()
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
                "notify_complete": bool(self.notify_complete_var.get()),
                "post_action": self.post_action_menu.get(),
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
    # Build Sidebar (Clean Preview + Settings — URL & Tools moved to Top Command Bar)
    # ------------------------------------------------------------------
    def _build_sidebar(self):
        self.sidebar_container = ctk.CTkFrame(
            self, width=340, corner_radius=0, fg_color=self.BG_PANEL,
            border_width=1, border_color="#161B26",
        )
        self.sidebar_container.grid(row=0, column=0, sticky="nsew")
        self.sidebar_container.grid_propagate(False)
        self.sidebar_container.grid_columnconfigure(0, weight=1)
        self.sidebar_container.grid_rowconfigure(1, weight=1)

        # Brand Header
        brand = ctk.CTkFrame(self.sidebar_container, fg_color="transparent")
        brand.grid(row=0, column=0, padx=16, pady=(14, 8), sticky="ew")
        brand.grid_columnconfigure(1, weight=1)

        try:
            logo_path = resource_path("logo.png")
            if os.path.exists(logo_path):
                logo_img = Image.open(logo_path)
                ico_path = resource_path("logo.ico")
                try:
                    import mytoon_studio as _ms
                    _ms.apply_windows_app_identity(self, ico_path=ico_path, png_path=logo_path)
                except Exception:
                    if os.path.exists(ico_path):
                        self.after(260, lambda p=ico_path: self.iconbitmap(p) if not self._closing and self.winfo_exists() and os.path.exists(p) else None)
                ctk_logo = ctk.CTkImage(light_image=logo_img, dark_image=logo_img, size=(54, 34))
                ctk.CTkLabel(brand, image=ctk_logo, text="").grid(row=0, column=0, rowspan=2, padx=(0, 10), sticky="w")
            else:
                ctk.CTkLabel(
                    brand, text="V", width=40, height=40, corner_radius=10,
                    fg_color=self.CRIMSON, font=ctk.CTkFont(family="Segoe UI", size=20, weight="bold"),
                    text_color="white",
                ).grid(row=0, column=0, rowspan=2, padx=(0, 10), sticky="w")
        except Exception:
            pass

        ctk.CTkLabel(
            brand, text="MYTOON VIDEO", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=17, weight="bold"), text_color="white",
        ).grid(row=0, column=1, sticky="sw")

        ctk.CTkLabel(
            brand, text="VIDEO & SRT STUDIO v2.0", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=9, weight="bold"), text_color=self.CRIMSON,
        ).grid(row=1, column=1, sticky="nw")

        if self.allow_home:
            self.home_button = ctk.CTkButton(
                brand,
                text="← Цэс",
                width=62,
                height=28,
                corner_radius=8,
                fg_color=self.SURFACE,
                hover_color=self.SURFACE_HOVER,
                border_width=1,
                border_color=self.BORDER_LIGHT,
                font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
                text_color=self.TEXT_MAIN,
                command=self.go_home,
            )
            self.home_button.grid(row=0, column=2, rowspan=2, padx=(6, 0), sticky="e")

        # Scrollable Sidebar Content
        self.sidebar = ctk.CTkScrollableFrame(
            self.sidebar_container, width=318, corner_radius=0, fg_color="transparent",
            scrollbar_button_color="#1E2434", scrollbar_button_hover_color="#2D364D",
        )
        self.sidebar.grid(row=1, column=0, sticky="nsew", padx=2, pady=(0, 6))
        self.sidebar.grid_columnconfigure(0, weight=1)

        # --- CARD 1: Media Preview Card (Front and Center!) ---
        info_card = ctk.CTkFrame(
            self.sidebar, corner_radius=14, fg_color=self.BG_CARD,
            border_width=1, border_color=self.BORDER,
        )
        info_card.grid(row=0, column=0, padx=10, pady=(4, 8), sticky="ew")
        info_card.grid_columnconfigure(0, weight=1)

        badge_row = ctk.CTkFrame(info_card, fg_color="transparent")
        badge_row.grid(row=0, column=0, padx=12, pady=(10, 4), sticky="ew")
        badge_row.grid_columnconfigure(0, weight=1)

        self.site_badge_label = ctk.CTkLabel(
            badge_row, text="● ХҮЛЭЭГДЭЖ БАЙНА", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color=self.TEXT_MUTED,
        )
        self.site_badge_label.grid(row=0, column=0, padx=(0, 8), sticky="w")

        hw_short = self.hw_label.replace("CUDA GPU (1x, float16)", "CUDA · FP16")
        self.hw_badge_label = ctk.CTkLabel(
            badge_row, text=hw_short, anchor="e",
            font=ctk.CTkFont(family="Consolas", size=9, weight="bold"),
            text_color="#34D399" if "CUDA" in self.hw_label else self.AMBER,
        )
        self.hw_badge_label.grid(row=0, column=1, sticky="e")

        self.preview_image_label = ctk.CTkLabel(
            info_card, text="Дээд талбарт линк оруулаад\n'Шалгах' эсвэл 'ЭХЛҮҮЛЭХ' дарна уу", width=278, height=144,
            fg_color="#080A10", corner_radius=10,
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color="#4E5D75",
        )
        self.preview_image_label.grid(row=1, column=0, padx=12, pady=4, sticky="ew")

        self.video_title_label = ctk.CTkLabel(
            info_card, text="Видео сонгогдоогүй", anchor="w", justify="left",
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            text_color=self.TEXT_MAIN, wraplength=278,
        )
        self.video_title_label.grid(row=2, column=0, padx=12, pady=(6, 2), sticky="ew")

        self.video_meta_label = ctk.CTkLabel(
            info_card, text="Хугацаа: —  ·  Хадмал: —", anchor="w", justify="left", wraplength=278,
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color=self.TEXT_MUTED,
        )
        self.video_meta_label.grid(row=3, column=0, padx=12, pady=(0, 10), sticky="ew")

        # --- CARD 2: Download Settings ---
        dl_card = ctk.CTkFrame(
            self.sidebar, corner_radius=14, fg_color=self.BG_CARD,
            border_width=1, border_color=self.BORDER,
        )
        dl_card.grid(row=1, column=0, padx=10, pady=6, sticky="ew")
        dl_card.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            dl_card, text="ТАТАЛТЫН ТОХИРГОО", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color=self.TEXT_MUTED,
        ).grid(row=0, column=0, padx=12, pady=(12, 6), sticky="w")

        self.mode_combo = ctk.CTkSegmentedButton(
            dl_card, values=["Видео + SRT", "Зөвхөн Видео", "Зөвхөн SRT"], height=34, corner_radius=8,
            fg_color="#090B10", selected_color=self.CRIMSON, selected_hover_color=self.CRIMSON_DARK,
            unselected_color="#090B10", unselected_hover_color=self.SURFACE,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            command=lambda _v: self.save_settings(),
        )
        self.mode_combo.set(self.settings.get("mode", "Видео + SRT"))
        self.mode_combo.grid(row=1, column=0, padx=12, pady=(0, 10), sticky="ew")

        qt_row = ctk.CTkFrame(dl_card, fg_color="transparent")
        qt_row.grid(row=2, column=0, padx=12, pady=(0, 10), sticky="ew")
        qt_row.grid_columnconfigure(0, weight=1)
        qt_row.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            qt_row, text="Чанар:", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color=self.TEXT_SUB,
        ).grid(row=0, column=0, sticky="w", pady=(0, 4))

        ctk.CTkLabel(
            qt_row, text="Урсгал (Threads):", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color=self.TEXT_SUB,
        ).grid(row=0, column=1, padx=(8, 0), sticky="w", pady=(0, 4))

        self.quality_menu = ctk.CTkOptionMenu(
            qt_row, values=["1080p", "720p", "480p", "360p"], height=32, corner_radius=8,
            fg_color="#090B10", button_color=self.SURFACE, button_hover_color=self.SURFACE_HOVER,
            dropdown_fg_color=self.BG_CARD, dropdown_hover_color=self.SURFACE,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            command=lambda _v: self.save_settings(),
        )
        saved_q = self.settings.get("quality", "1080p")
        self.quality_menu.set(saved_q if saved_q in ("1080p", "720p", "480p", "360p") else "1080p")
        self.quality_menu.grid(row=1, column=0, sticky="ew")

        self.threads_combo = ctk.CTkSegmentedButton(
            qt_row, values=["4", "8", "12", "16", "24"], height=32, corner_radius=8,
            fg_color="#090B10", selected_color=self.SURFACE_HOVER, selected_hover_color="#2C354D",
            unselected_color="#090B10", unselected_hover_color="#141824",
            font=ctk.CTkFont(family="Consolas", size=10, weight="bold"),
            command=lambda _v: self.save_settings(),
        )
        saved_thr = str(self.settings.get("threads", "16"))
        self.threads_combo.set(saved_thr if saved_thr in ("4", "8", "12", "16", "24") else "16")
        self.threads_combo.grid(row=1, column=1, padx=(8, 0), sticky="ew")

        ctk.CTkLabel(
            dl_card, text="Хадгалах хавтас:", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color=self.TEXT_SUB,
        ).grid(row=3, column=0, padx=12, pady=(0, 4), sticky="w")

        path_row = ctk.CTkFrame(dl_card, fg_color="transparent")
        path_row.grid(row=4, column=0, padx=12, pady=(0, 10), sticky="ew")
        path_row.grid_columnconfigure(0, weight=1)

        self.path_entry = ctk.CTkEntry(
            path_row, placeholder_text="Хадгалах хавтас...", height=32, corner_radius=8,
            fg_color="#090B10", border_color=self.BORDER_LIGHT, font=ctk.CTkFont(family="Segoe UI", size=11),
        )
        self.path_entry.grid(row=0, column=0, padx=(0, 6), sticky="ew")
        self.path_entry.insert(0, self.settings.get("save_path") or DEFAULT_SETTINGS["save_path"])
        self.path_entry.bind("<FocusOut>", lambda _e: self.save_settings())

        ctk.CTkButton(
            path_row, text="Сонгох", width=66, height=32, corner_radius=8,
            command=self.browse_folder, fg_color=self.SURFACE, hover_color=self.SURFACE_HOVER,
            border_width=1, border_color=self.BORDER_LIGHT,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
        ).grid(row=0, column=1, sticky="e")

        self.resume_var = ctk.BooleanVar(value=bool(self.settings.get("resume", True)))
        ctk.CTkSwitch(
            dl_card, text="Тасалдсан таталтыг үргэлжлүүлэх (Resume)",
            variable=self.resume_var, command=self.save_settings,
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color=self.TEXT_SUB,
            progress_color=self.CRIMSON,
        ).grid(row=5, column=0, padx=12, pady=(0, 7), sticky="w")

        self.organize_folders_var = ctk.BooleanVar(value=bool(self.settings.get("organize_folders", True)))
        ctk.CTkSwitch(
            dl_card, text="Анги бүрийг тусдаа хавтсанд эмхлэх",
            variable=self.organize_folders_var, command=self.save_settings,
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color=self.TEXT_SUB,
            progress_color=self.CRIMSON,
        ).grid(row=6, column=0, padx=12, pady=(0, 7), sticky="w")

        self.notify_complete_var = ctk.BooleanVar(value=bool(self.settings.get("notify_complete", True)))
        ctk.CTkSwitch(
            dl_card, text="Дуусахад Windows мэдэгдэл өгөх",
            variable=self.notify_complete_var, command=self.save_settings,
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color=self.TEXT_SUB,
            progress_color=self.CRIMSON,
        ).grid(row=7, column=0, padx=12, pady=(0, 8), sticky="w")

        pa_row = ctk.CTkFrame(dl_card, fg_color="transparent")
        pa_row.grid(row=8, column=0, padx=12, pady=(0, 12), sticky="ew")
        pa_row.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            pa_row, text="Дууссаны дараа:", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color=self.TEXT_MUTED,
        ).grid(row=0, column=0, padx=(0, 8), sticky="w")

        saved_pa = self.settings.get("post_action", "Юу ч хийхгүй")
        if saved_pa not in POST_ACTIONS:
            saved_pa = "Юу ч хийхгүй"
        self.post_action_menu = ctk.CTkOptionMenu(
            pa_row, values=POST_ACTIONS, height=28, corner_radius=7,
            fg_color="#090B10", button_color=self.SURFACE, button_hover_color=self.SURFACE_HOVER,
            dropdown_fg_color=self.BG_CARD, dropdown_hover_color=self.SURFACE,
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"),
            command=lambda _v: self.save_settings(),
        )
        self.post_action_menu.set(saved_pa)
        self.post_action_menu.grid(row=0, column=1, sticky="ew")

        # --- CARD 3: SRT Subtitle Settings ---
        srt_card = ctk.CTkFrame(
            self.sidebar, corner_radius=14, fg_color=self.BG_CARD,
            border_width=1, border_color=self.BORDER,
        )
        srt_card.grid(row=2, column=0, padx=10, pady=6, sticky="ew")
        srt_card.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            srt_card, text="SRT ХАДМАЛ ТОХИРГОО", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color=self.TEXT_MUTED,
        ).grid(row=0, column=0, padx=12, pady=(12, 6), sticky="w")

        saved_srt_lang = self.settings.get("srt_lang", DEFAULT_SETTINGS["srt_lang"])
        if saved_srt_lang not in SUB_LANG_MODES:
            saved_srt_lang = DEFAULT_SETTINGS["srt_lang"]
        self.srt_lang_menu = ctk.CTkOptionMenu(
            srt_card, values=list(SUB_LANG_MODES.keys()), height=32, corner_radius=8,
            fg_color="#090B10", button_color=self.SURFACE, button_hover_color=self.SURFACE_HOVER,
            dropdown_fg_color=self.BG_CARD, dropdown_hover_color=self.SURFACE,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            command=self._on_srt_lang_changed,
        )
        self.srt_lang_menu.set(saved_srt_lang)
        self.srt_lang_menu.grid(row=1, column=0, padx=12, pady=(0, 8), sticky="ew")

        ctk.CTkLabel(
            srt_card, text="SRT үүсгэх арга (бэлэн SRT байхгүй бол):", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color=self.TEXT_MUTED,
        ).grid(row=2, column=0, padx=12, pady=(0, 4), sticky="w")

        self.srt_method_combo = ctk.CTkSegmentedButton(
            srt_card, values=["Whisper AI", "Video OCR", "Хоёулаа", "AI-гүй"], height=32, corner_radius=8,
            fg_color="#090B10", selected_color=self.SURFACE_HOVER, selected_hover_color="#2C354D",
            unselected_color="#090B10", unselected_hover_color=self.SURFACE,
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"),
            command=self._on_srt_method_changed,
        )
        saved_method = self.settings.get("srt_method", "Whisper AI")
        self.srt_method_combo.set(saved_method if saved_method in ("Whisper AI", "Video OCR", "Хоёулаа", "AI-гүй") else "Whisper AI")
        self.srt_method_combo.grid(row=3, column=0, padx=12, pady=(0, 8), sticky="ew")

        # Whisper sub-panel
        self.whisper_frame = ctk.CTkFrame(srt_card, fg_color="#0C1018", corner_radius=10, border_width=1, border_color="#1D2333")
        self.whisper_frame.grid(row=4, column=0, padx=12, pady=(0, 8), sticky="ew")
        self.whisper_frame.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            self.whisper_frame, text="Whisper AI (Дуунаас SRT):", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color=self.TEXT_SUB,
        ).grid(row=0, column=0, padx=10, pady=(8, 4), sticky="w")

        saved_wm = self.settings.get("whisper_mode", "Япон дуу → Англи SRT")
        if saved_wm not in WHISPER_MODES:
            saved_wm = "Япон дуу → Англи SRT"
        self.whisper_mode_menu = ctk.CTkOptionMenu(
            self.whisper_frame, values=list(WHISPER_MODES.keys()), height=30, corner_radius=7,
            fg_color="#090B10", button_color=self.SURFACE, button_hover_color=self.SURFACE_HOVER,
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
            wm_row, values=["base", "small", "medium", "large-v3-turbo"], height=28, corner_radius=7,
            fg_color="#090B10", button_color=self.SURFACE, button_hover_color=self.SURFACE_HOVER,
            dropdown_fg_color=self.BG_CARD, dropdown_hover_color=self.SURFACE,
            font=ctk.CTkFont(family="Consolas", size=11),
            command=lambda _v: self.save_settings(),
        )
        self.whisper_model_menu.set(self.settings.get("whisper_model", "small"))
        self.whisper_model_menu.grid(row=0, column=0, padx=(0, 4), sticky="ew")

        self.whisper_device_combo = ctk.CTkSegmentedButton(
            wm_row, values=["auto", "cuda", "cpu"], height=28, corner_radius=7,
            fg_color="#090B10", selected_color=self.SURFACE_HOVER, selected_hover_color="#2C354D",
            unselected_color="#090B10", unselected_hover_color="#141824",
            font=ctk.CTkFont(family="Consolas", size=10, weight="bold"),
            command=lambda _v: self.save_settings(),
        )
        self.whisper_device_combo.set(self.settings.get("whisper_device", "auto"))
        self.whisper_device_combo.grid(row=0, column=1, padx=(4, 0), sticky="ew")

        # OCR sub-panel
        self.ocr_frame = ctk.CTkFrame(srt_card, fg_color="#0C1018", corner_radius=10, border_width=1, border_color="#1D2333")
        self.ocr_frame.grid(row=5, column=0, padx=12, pady=(0, 8), sticky="ew")
        self.ocr_frame.grid_columnconfigure(0, weight=1)
        self.ocr_frame.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            self.ocr_frame, text="Video OCR (Шигтгэсэн хадмал):", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color=self.TEXT_SUB,
        ).grid(row=0, column=0, columnspan=2, padx=10, pady=(8, 4), sticky="w")

        ctk.CTkLabel(
            self.ocr_frame, text="FPS:", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=10), text_color=self.TEXT_MUTED,
        ).grid(row=1, column=0, padx=(10, 4), sticky="w")

        ctk.CTkLabel(
            self.ocr_frame, text="Доод бүс:", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=10), text_color=self.TEXT_MUTED,
        ).grid(row=1, column=1, padx=(4, 10), sticky="w")

        self.ocr_fps_combo = ctk.CTkSegmentedButton(
            self.ocr_frame, values=["1.5", "2.0", "3.0"], height=28, corner_radius=7,
            fg_color="#090B10", selected_color=self.SURFACE_HOVER, selected_hover_color="#2C354D",
            unselected_color="#090B10", unselected_hover_color="#141824",
            font=ctk.CTkFont(family="Consolas", size=10, weight="bold"),
            command=lambda _v: self.save_settings(),
        )
        self.ocr_fps_combo.set(self.settings.get("ocr_fps", "2.0"))
        self.ocr_fps_combo.grid(row=2, column=0, padx=(10, 4), pady=(2, 10), sticky="ew")

        self.ocr_crop_combo = ctk.CTkSegmentedButton(
            self.ocr_frame, values=["20%", "24%", "30%"], height=28, corner_radius=7,
            fg_color="#090B10", selected_color=self.SURFACE_HOVER, selected_hover_color="#2C354D",
            unselected_color="#090B10", unselected_hover_color="#141824",
            font=ctk.CTkFont(family="Consolas", size=10, weight="bold"),
            command=lambda _v: self.save_settings(),
        )
        saved_crop = self.settings.get("ocr_crop", "24%")
        self.ocr_crop_combo.set(saved_crop if saved_crop in ("20%", "24%", "30%") else "24%")
        self.ocr_crop_combo.grid(row=2, column=1, padx=(4, 10), pady=(2, 10), sticky="ew")

        # Auto Mongolian translation is permanently disabled during download (Video + EN/JA SRT only)
        self.translate_mn_var = ctk.BooleanVar(value=False)

        # --- CARD 4: Optional Account Login ---
        acc_card = ctk.CTkFrame(
            self.sidebar, corner_radius=14, fg_color=self.BG_CARD,
            border_width=1, border_color=self.BORDER,
        )
        acc_card.grid(row=3, column=0, padx=10, pady=(6, 12), sticky="ew")
        acc_card.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            acc_card, text="АККАУНТ (ЗААВАЛ БИШ · 1080p)", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color=self.TEXT_MUTED,
        ).grid(row=0, column=0, padx=12, pady=(10, 6), sticky="w")

        self.hanime_login_btn = ctk.CTkButton(
            acc_card, text="HANIME.TV НЭВТРЭХ", height=34, corner_radius=8,
            command=self.start_hanime_login, fg_color=self.SURFACE, hover_color=self.SURFACE_HOVER,
            border_width=1, border_color=self.BORDER_LIGHT,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"), text_color=self.TEXT_MAIN,
        )
        self.hanime_login_btn.grid(row=1, column=0, padx=12, pady=(0, 10), sticky="ew")

        # --- CARD 5: System & 1-Click yt-dlp Auto-Updater ---
        sys_card = ctk.CTkFrame(
            self.sidebar, corner_radius=14, fg_color=self.BG_CARD,
            border_width=1, border_color=self.BORDER,
        )
        sys_card.grid(row=4, column=0, padx=10, pady=(0, 12), sticky="ew")
        sys_card.grid_columnconfigure(0, weight=1)

        sys_hdr = ctk.CTkFrame(sys_card, fg_color="transparent")
        sys_hdr.grid(row=0, column=0, padx=12, pady=(10, 4), sticky="ew")
        sys_hdr.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            sys_hdr, text="СИСТЕМ & ШИНЭЧЛЭЛ", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color=self.TEXT_MUTED,
        ).grid(row=0, column=0, sticky="w")

        self.ytdlp_ver_label = ctk.CTkLabel(
            sys_hdr, text="yt-dlp: шалгаж байна...", anchor="e",
            font=ctk.CTkFont(family="Consolas", size=9, weight="bold"), text_color=self.TEXT_MUTED,
        )
        self.ytdlp_ver_label.grid(row=0, column=1, sticky="e")

        self.ytdlp_update_btn = ctk.CTkButton(
            sys_card, text="↻  yt-dlp шинэчлэх", height=32, corner_radius=8,
            command=self.update_ytdlp_now, fg_color=self.SURFACE, hover_color=self.SURFACE_HOVER,
            border_width=1, border_color=self.BORDER_LIGHT,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"), text_color=self.TEXT_MAIN,
        )
        self.ytdlp_update_btn.grid(row=1, column=0, padx=12, pady=(4, 10), sticky="ew")

    # ------------------------------------------------------------------
    # Build Right Main Workspace (Sticky Command Bar + Error Banner + KPI + Queue/SRT/Log)
    # ------------------------------------------------------------------
    def _build_workspace(self):
        self.main_frame = ctk.CTkFrame(self, corner_radius=0, fg_color=self.BG_ROOT)
        self.main_frame.grid(row=0, column=1, padx=18, pady=14, sticky="nsew")
        self.main_frame.grid_columnconfigure(0, weight=1)
        self.main_frame.grid_rowconfigure(4, weight=1)

        # ── ROW 0: Permanent Top Command Bar (Header + Smart URL + Chrome & Tools Strip) ──
        cmd_card = ctk.CTkFrame(
            self.main_frame, corner_radius=16, fg_color=self.BG_PANEL,
            border_width=1, border_color=self.BORDER,
        )
        cmd_card.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        cmd_card.grid_columnconfigure(0, weight=1)

        # Top row: Title + Status Badge + Concise Subtitle + Start/Stop CTA
        top_hdr = ctk.CTkFrame(cmd_card, fg_color="transparent")
        top_hdr.grid(row=0, column=0, sticky="ew", padx=18, pady=(14, 10))
        top_hdr.grid_columnconfigure(0, weight=1)

        h_left = ctk.CTkFrame(top_hdr, fg_color="transparent")
        h_left.grid(row=0, column=0, sticky="ew", padx=(0, 12))
        h_left.grid_columnconfigure(0, weight=1)

        t_row = ctk.CTkFrame(h_left, fg_color="transparent")
        t_row.grid(row=0, column=0, sticky="w")

        ctk.CTkLabel(
            t_row, text="ХЯНАХ САМБАР",
            font=ctk.CTkFont(family="Segoe UI", size=19, weight="bold"), text_color="white",
        ).pack(side="left", padx=(0, 10))

        self.state_badge = ctk.CTkLabel(
            t_row, text="● БЭЛЭН", height=24, corner_radius=12,
            fg_color="#10281F", text_color="#34D399", padx=10,
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"),
        )
        self.state_badge.pack(side="left")

        ctk.CTkLabel(
            h_left,
            text="MP4 таталт  ·  Whisper AI & Video OCR хадмал (.srt)",
            anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color=self.TEXT_MUTED,
        ).grid(row=1, column=0, sticky="w", pady=(2, 0))

        h_actions = ctk.CTkFrame(top_hdr, fg_color="transparent")
        h_actions.grid(row=0, column=1, sticky="e")

        self.cancel_button = ctk.CTkButton(
            h_actions, text="ЗОГСООХ", height=40, width=102,
            command=self.cancel_task, state="disabled",
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            fg_color=self.SURFACE, hover_color="#5C1616",
            border_width=1, border_color=self.BORDER_LIGHT, corner_radius=10,
            text_color=self.TEXT_SUB,
        )
        self.cancel_button.pack(side="left", padx=(0, 8))

        self.start_button = ctk.CTkButton(
            h_actions, text="▶  ЭХЛҮҮЛЭХ", height=40, width=168,
            command=self.start_pipeline,
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            fg_color=self.CRIMSON, hover_color=self.CRIMSON_DARK, corner_radius=10,
            text_color="white",
        )
        self.start_button.pack(side="left")

        # Middle row: Full-width Smart URL Input + Paste + Verify
        url_row = ctk.CTkFrame(cmd_card, fg_color="transparent")
        url_row.grid(row=1, column=0, sticky="ew", padx=18, pady=(0, 8))
        url_row.grid_columnconfigure(0, weight=1)

        self.url_entry = ctk.CTkEntry(
            url_row,
            placeholder_text="Видео хаяг (URL), .m3u8, .mp4, Copy as cURL эсвэл локал видеоны зам оруулна уу...",
            height=38, fg_color="#07090E", border_color=self.BORDER_LIGHT, corner_radius=10,
            font=ctk.CTkFont(family="Segoe UI", size=12), text_color="white",
        )
        self.url_entry.grid(row=0, column=0, padx=(0, 8), sticky="ew")
        self.url_entry.bind("<Return>", lambda _e: self.verify_url())

        ctk.CTkButton(
            url_row, text="📋 Хуулж шалгах", width=116, height=38, corner_radius=9,
            command=self.paste_url_and_verify, fg_color=self.SURFACE, hover_color=self.SURFACE_HOVER,
            border_width=1, border_color=self.BORDER_LIGHT,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"), text_color=self.TEXT_MAIN,
        ).grid(row=0, column=1, padx=(0, 6))

        self.verify_button = ctk.CTkButton(
            url_row, text="Шалгах", width=86, height=38, corner_radius=9,
            command=self.verify_url, fg_color=self.SURFACE_HOVER, hover_color="#2B344D",
            border_width=1, border_color="#3A4664",
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"), text_color="white",
        )
        self.verify_button.grid(row=0, column=2)

        # Collapsible Advanced Row (Referer & Custom Filename — clean by default, expands on click)
        self.advanced_row = ctk.CTkFrame(cmd_card, fg_color="transparent")
        self.advanced_row.grid(row=2, column=0, sticky="ew", padx=18, pady=(0, 8))
        self.advanced_row.grid_columnconfigure(0, weight=1)
        self.advanced_row.grid_columnconfigure(1, weight=1)

        self.referer_entry = ctk.CTkEntry(
            self.advanced_row, placeholder_text="Referer (заавал биш — жнь: https://site.com/)", height=30,
            fg_color="#07090E", border_color=self.BORDER, corner_radius=8,
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color=self.TEXT_SUB,
        )
        self.referer_entry.grid(row=0, column=0, padx=(0, 6), sticky="ew")

        self.custom_name_entry = ctk.CTkEntry(
            self.advanced_row, placeholder_text="Файлын тусгай нэр (заавал биш)", height=30,
            fg_color="#07090E", border_color=self.BORDER, corner_radius=8,
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color=self.TEXT_SUB,
        )
        self.custom_name_entry.grid(row=0, column=1, padx=(6, 0), sticky="ew")
        self.advanced_row.grid_remove()

        # Unified Action Toolbar Strip (Neutral surfaces, zero color chaos, zero clipped buttons!)
        tools_bar = ctk.CTkFrame(cmd_card, fg_color="#090C12", corner_radius=10, border_width=1, border_color="#1A2030")
        tools_bar.grid(row=3, column=0, sticky="ew", padx=18, pady=(0, 12))
        tools_bar.grid_columnconfigure(1, weight=1)

        # Left side: Chrome session controls
        chrome_grp = ctk.CTkFrame(tools_bar, fg_color="transparent")
        chrome_grp.grid(row=0, column=0, padx=(10, 6), pady=6, sticky="w")

        self.chrome_status_label = ctk.CTkLabel(
            chrome_grp, text="○ Chrome", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color=self.TEXT_MUTED,
        )
        self.chrome_status_label.pack(side="left", padx=(0, 8))

        self.browser_capture_btn = ctk.CTkButton(
            chrome_grp, text="🌐 Нээх", width=96, height=28, corner_radius=7,
            command=self.open_chrome_login, fg_color=self.SURFACE, hover_color=self.SURFACE_HOVER,
            border_width=1, border_color=self.BORDER_LIGHT,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"), text_color=self.TEXT_MAIN,
        )
        self.browser_capture_btn.pack(side="left", padx=(0, 5))

        self.chrome_grab_btn = ctk.CTkButton(
            chrome_grp, text="📥 Табаас", width=82, height=28, corner_radius=7,
            command=self.grab_chrome_tab_and_verify, fg_color=self.SURFACE, hover_color=self.SURFACE_HOVER,
            border_width=1, border_color=self.BORDER_LIGHT, state="disabled",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"), text_color="#34D399",
        )
        self.chrome_grab_btn.pack(side="left", padx=(0, 5))

        self.chrome_close_btn = ctk.CTkButton(
            chrome_grp, text="Хаах", width=54, height=28, corner_radius=7,
            command=self.close_chrome_login, fg_color=self.SURFACE, hover_color=self.SURFACE_HOVER,
            border_width=1, border_color=self.BORDER_LIGHT, state="disabled",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color=self.TEXT_SUB,
        )
        self.chrome_close_btn.pack(side="left", padx=(0, 5))

        self.chrome_clear_btn = ctk.CTkButton(
            chrome_grp, text="✕", width=28, height=28, corner_radius=7,
            command=self.clear_chrome_session, fg_color="transparent", hover_color="#2A1418",
            border_width=1, border_color="#312028",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color="#FCA5A5",
        )
        self.chrome_clear_btn.pack(side="left")

        # Right side: Batch, Local, Translate, Extension, Advanced, Help
        right_grp = ctk.CTkFrame(tools_bar, fg_color="transparent")
        right_grp.grid(row=0, column=2, padx=(6, 10), pady=6, sticky="e")

        self.series_btn = ctk.CTkButton(
            right_grp, text="📚 Цуврал", width=88, height=28, corner_radius=7,
            command=self.open_series_downloader, fg_color=self.SURFACE, hover_color=self.SURFACE_HOVER,
            border_width=1, border_color=self.BORDER_LIGHT,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"), text_color=self.TEXT_MAIN,
        )
        self.series_btn.pack(side="left", padx=(0, 5))

        self.pick_local_video_btn = ctk.CTkButton(
            right_grp, text="🎬 Локал", width=78, height=28, corner_radius=7,
            command=self.pick_local_video, fg_color=self.SURFACE, hover_color=self.SURFACE_HOVER,
            border_width=1, border_color=self.BORDER_LIGHT,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"), text_color=self.TEXT_SUB,
        )
        self.pick_local_video_btn.pack(side="left", padx=(0, 5))

        self.translate_existing_srt_btn = ctk.CTkButton(
            right_grp, text="🌍 Орчуулах", width=92, height=28, corner_radius=7,
            command=self.translate_existing_srt, fg_color=self.SURFACE, hover_color=self.SURFACE_HOVER,
            border_width=1, border_color=self.BORDER_LIGHT,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"), text_color=self.TEXT_SUB,
        )
        self.translate_existing_srt_btn.pack(side="left", padx=(0, 5))

        self.ext_setup_btn = ctk.CTkButton(
            right_grp, text="🧩 Ext", width=62, height=28, corner_radius=7,
            command=self.show_extension_setup, fg_color=self.SURFACE, hover_color=self.SURFACE_HOVER,
            border_width=1, border_color=self.BORDER_LIGHT,
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color=self.TEXT_MUTED,
        )
        self.ext_setup_btn.pack(side="left", padx=(0, 5))

        self.adv_toggle_btn = ctk.CTkButton(
            right_grp, text="⚙ Нэмэлт", width=76, height=28, corner_radius=7,
            command=self._toggle_advanced_row, fg_color="transparent", hover_color=self.SURFACE,
            border_width=1, border_color=self.BORDER,
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color=self.TEXT_MUTED,
        )
        self.adv_toggle_btn.pack(side="left", padx=(0, 5))

        ctk.CTkButton(
            right_grp, text="?", width=28, height=28, corner_radius=7,
            command=self.show_stream_guide, fg_color="transparent", hover_color=self.SURFACE,
            border_width=1, border_color=self.BORDER,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"), text_color=self.TEXT_MUTED,
        ).pack(side="left")

        # ── ROW 1: Actionable Error Banner (Hidden until an error occurs!) ──
        self.error_banner = ctk.CTkFrame(
            self.main_frame, corner_radius=12, fg_color="#1D1014",
            border_width=1, border_color="#5C2029",
        )
        self.error_banner.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        self.error_banner.grid_columnconfigure(0, weight=1)

        err_text_col = ctk.CTkFrame(self.error_banner, fg_color="transparent")
        err_text_col.grid(row=0, column=0, sticky="ew", padx=(14, 10), pady=10)
        err_text_col.grid_columnconfigure(0, weight=1)

        self.err_title_lbl = ctk.CTkLabel(
            err_text_col, text="", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"), text_color="#FCA5A5",
        )
        self.err_title_lbl.grid(row=0, column=0, sticky="w")

        self.err_detail_lbl = ctk.CTkLabel(
            err_text_col, text="", anchor="w", justify="left", wraplength=540,
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color="#E2B8BE",
        )
        self.err_detail_lbl.grid(row=1, column=0, sticky="ew", pady=(2, 0))

        err_btns = ctk.CTkFrame(self.error_banner, fg_color="transparent")
        err_btns.grid(row=0, column=1, sticky="e", padx=(0, 12), pady=10)

        self.err_refresh_btn = ctk.CTkButton(
            err_btns, text="↻ Шинэчилж татах", width=136, height=30, corner_radius=8,
            command=self._retry_after_refresh, fg_color=self.CRIMSON, hover_color=self.CRIMSON_DARK,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"), text_color="white",
        )
        self.err_refresh_btn.pack(side="left", padx=(0, 6))

        self.err_retry_btn = ctk.CTkButton(
            err_btns, text="↻ Дахин", width=76, height=30, corner_radius=8,
            command=self._retry_direct, fg_color="#2B171C", hover_color="#3E2027",
            border_width=1, border_color="#6E2C36",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"), text_color="#FECACA",
        )
        self.err_retry_btn.pack(side="left", padx=(0, 6))

        ctk.CTkButton(
            err_btns, text="✕", width=28, height=30, corner_radius=8,
            command=self._hide_error_banner, fg_color="transparent", hover_color="#2E181D",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"), text_color="#FCA5A5",
        ).pack(side="left")

        self.error_banner.grid_remove()

        # ── ROW 2: 4 Studio KPI Metric Cards ──
        metrics = ctk.CTkFrame(self.main_frame, fg_color="transparent")
        metrics.grid(row=2, column=0, sticky="ew", pady=(0, 10))
        for i in range(4):
            metrics.grid_columnconfigure(i, weight=1, uniform="m")

        def make_card(col: int, title: str, init_val: str, color: str):
            c = ctk.CTkFrame(
                metrics, corner_radius=13, fg_color=self.BG_PANEL,
                border_width=1, border_color=self.BORDER,
            )
            c.grid(row=0, column=col, padx=(0 if col == 0 else 8, 0), sticky="ew")
            ctk.CTkLabel(
                c, text=title, anchor="w",
                font=ctk.CTkFont(family="Segoe UI", size=9, weight="bold"), text_color=self.TEXT_MUTED,
            ).pack(anchor="w", padx=14, pady=(9, 2))
            v = ctk.CTkLabel(
                c, text=init_val, anchor="w",
                font=ctk.CTkFont(family="Consolas", size=16, weight="bold"), text_color=color,
            )
            v.pack(anchor="w", padx=14, pady=(0, 9))
            return v

        self.metric_stage = make_card(0, "ОДООГИЙН ҮЕ ШАТ", "Бэлэн", "#F8FAFC")
        self.metric_progress = make_card(1, "ЯВЦ / СЕГМЕНТ", "0 / 0", "#60A5FA")
        self.metric_size_cues = make_card(2, "ХЭМЖЭЭ / SRT МӨР", "0.0 MB", "#34D399")
        self.metric_speed = make_card(3, "ХУРД & ҮЛДСЭН (ETA)", "0.00 MB/s", "#FBBF24")

        # ── ROW 3: Zero-Overflow Progress Card + Mini Live Speed Sparkline ──
        prog_card = ctk.CTkFrame(
            self.main_frame, corner_radius=14, fg_color=self.BG_PANEL,
            border_width=1, border_color=self.BORDER,
        )
        prog_card.grid(row=3, column=0, sticky="ew", pady=(0, 10))
        prog_card.grid_columnconfigure(0, weight=1)

        p_top = ctk.CTkFrame(prog_card, fg_color="transparent")
        p_top.grid(row=0, column=0, sticky="ew", padx=16, pady=(10, 6))
        p_top.grid_columnconfigure(0, weight=1)
        p_top.grid_columnconfigure(1, weight=0)
        p_top.grid_columnconfigure(2, weight=0)

        self.stats_label = ctk.CTkLabel(
            p_top, text="Бэлэн — видео линк хуулж оруулаад 'Шалгах' эсвэл '▶ ЭХЛҮҮЛЭХ' дарна уу",
            anchor="w", font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"), text_color=self.TEXT_SUB,
        )
        self.stats_label.grid(row=0, column=0, sticky="ew", padx=(0, 12))

        self.sparkline_canvas = tk.Canvas(
            p_top, width=108, height=22, bg=self.BG_PANEL, highlightthickness=0, bd=0,
        )
        self.sparkline_canvas.grid(row=0, column=1, sticky="e", padx=(0, 10))

        self.percent_label = ctk.CTkLabel(
            p_top, text="0.0%", width=64, anchor="e",
            font=ctk.CTkFont(family="Consolas", size=17, weight="bold"), text_color=self.CRIMSON,
        )
        self.percent_label.grid(row=0, column=2, sticky="e")

        self.progress_bar = ctk.CTkProgressBar(
            prog_card, progress_color=self.CRIMSON, fg_color="#171C2A", height=10, corner_radius=5,
        )
        self.progress_bar.grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 12))
        self.progress_bar.set(0)

        # ── ROW 4: Main Content Workspace — Queue (Default) + SRT Preview + Collapsible Log ──
        bottom_card = ctk.CTkFrame(
            self.main_frame, corner_radius=16, fg_color=self.BG_PANEL,
            border_width=1, border_color=self.BORDER,
        )
        bottom_card.grid(row=4, column=0, sticky="nsew")
        bottom_card.grid_columnconfigure(0, weight=1)
        bottom_card.grid_rowconfigure(1, weight=1)

        bar = ctk.CTkFrame(bottom_card, fg_color="transparent")
        bar.grid(row=0, column=0, sticky="ew", padx=16, pady=(12, 8))
        bar.grid_columnconfigure(1, weight=1)

        self.view_tab_switch = ctk.CTkSegmentedButton(
            bar, values=["Дараалал", "SRT Харах", "Ажиллагааны Лог"], height=30, corner_radius=8,
            fg_color="#07090E", selected_color=self.SURFACE_HOVER, selected_hover_color="#2A334A",
            unselected_color="#07090E", unselected_hover_color="#121622",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            command=self._switch_console_tab,
        )
        self.view_tab_switch.set("Дараалал")
        self.view_tab_switch.grid(row=0, column=0, sticky="w")

        self.log_alert_badge = ctk.CTkLabel(
            bar, text="", anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color=self.RED_SOFT,
        )
        self.log_alert_badge.grid(row=0, column=1, sticky="w", padx=(10, 0))

        btns = ctk.CTkFrame(bar, fg_color="transparent")
        btns.grid(row=0, column=2, sticky="e")

        ctk.CTkButton(
            btns, text="📂 Хавтас нээх", width=112, height=28, corner_radius=7,
            command=self.open_output_folder, fg_color=self.SURFACE, hover_color=self.SURFACE_HOVER,
            border_width=1, border_color=self.BORDER_LIGHT,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"), text_color=self.TEXT_MAIN,
        ).pack(side="left", padx=(0, 6))

        ctk.CTkButton(
            btns, text="📋 Хуулах", width=84, height=28, corner_radius=7,
            command=self.copy_active_view, fg_color=self.SURFACE, hover_color=self.SURFACE_HOVER,
            border_width=1, border_color=self.BORDER_LIGHT,
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color=self.TEXT_SUB,
        ).pack(side="left", padx=(0, 6))

        ctk.CTkButton(
            btns, text="Цэвэрлэх", width=78, height=28, corner_radius=7,
            command=self.clear_active_view, fg_color=self.SURFACE, hover_color=self.SURFACE_HOVER,
            border_width=1, border_color=self.BORDER_LIGHT,
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color=self.TEXT_MUTED,
        ).pack(side="left")

        # TAB 1 (Default): Visual Queue & Quick-Start Workspace
        self.queue_scroll = ctk.CTkScrollableFrame(
            bottom_card, fg_color="#07090E", corner_radius=12,
            border_width=1, border_color="#161C29",
            scrollbar_button_color="#1E2434", scrollbar_button_hover_color="#2D364D",
        )
        self.queue_scroll.grid(row=1, column=0, sticky="nsew", padx=14, pady=(0, 14))
        self.queue_scroll.grid_columnconfigure(0, weight=1)

        # TAB 2: SRT Preview textbox
        self.srt_text = ctk.CTkTextbox(
            bottom_card, font=ctk.CTkFont(family="Consolas", size=12),
            fg_color="#07090E", border_width=1, border_color="#161C29",
            text_color="#E2E8F0", corner_radius=12,
        )
        self.srt_text.insert("0.0", "SRT үүсгэх үед хадмалын мөрүүд энд шууд харагдана...\n")
        self.srt_text.configure(state="disabled")

        # TAB 3: Developer Console Log (Hidden by default — clean primary workspace!)
        self.log_text = ctk.CTkTextbox(
            bottom_card, font=ctk.CTkFont(family="Consolas", size=12),
            fg_color="#07090E", border_width=1, border_color="#161C29",
            text_color="#CBD5E1", corner_radius=12,
        )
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

        self.log_text.insert(
            "0.0",
            f"─── MYTOON Video Studio v2.0 ───\n"
            f"Төхөөрөмж: {self.hw_label} | FFmpeg: {'OK' if core.find_executable('ffmpeg') else 'Олдсонгүй'}\n"
            f"Дээд талбарт линк оруулж эсвэл локал видео сонгоод эхлүүлнэ үү.\n\n",
        )
        self.log_text.configure(state="disabled")

        self._render_queue_view()
        self._draw_sparkline()

    # ------------------------------------------------------------------
    # UI Helpers, Error Diagnosis, Live Sparkline & Visual Queue
    # ------------------------------------------------------------------
    def _toggle_advanced_row(self):
        self._advanced_open = not self._advanced_open
        if self._advanced_open:
            self.advanced_row.grid()
            self.adv_toggle_btn.configure(fg_color=self.SURFACE, text_color=self.TEXT_MAIN)
        else:
            self.advanced_row.grid_remove()
            self.adv_toggle_btn.configure(fg_color="transparent", text_color=self.TEXT_MUTED)

    def _classify_error(self, raw_err: str) -> dict:
        msg = str(raw_err or "Тодорхойгүй алдаа").strip()
        low = msg.lower()
        age_sec = (time.time() - self._verified_at) if self._verified_at > 0 else 0.0
        stale_note = ""
        if age_sec >= 900:
            mins = int(age_sec // 60)
            stale_note = f" (Линк {mins} минутын өмнө шалгагдсан тул хугацаа нь дууссан байх магадлалтай.)"

        if any(k in low for k in ("getaddrinfo", "errno 11001", "name or service not known", "nodename", "dns алдаа")):
            return {
                "category": "dns",
                "title": "DNS / Хаяг олдсонгүй",
                "summary": "Таталт зогслоо — серверийн хаяг олдсонгүй (DNS / хугацаа дууссан линк)",
                "detail": msg + stale_note,
                "recommend_refresh": True,
            }
        if any(k in low for k in ("403", "410", "401", "expired", "хугацаа дууссан", "хандалт хаагдсан")):
            return {
                "category": "expired",
                "title": "Линкийн хугацаа дууссан эсвэл хандалт хаагдсан",
                "summary": "Таталт зогслоо — линкийг шинэчлэх шаардлагатай",
                "detail": msg + stale_note,
                "recommend_refresh": True,
            }
        if any(k in low for k in ("429", "502", "503", "504", "ачаалалтай")):
            return {
                "category": "ratelimit",
                "title": "Сервер ачаалалтай байна",
                "summary": "Сервер түр ачаалалтай — урсгалыг бууруулж дахин оролдоно уу",
                "detail": msg,
                "recommend_refresh": False,
            }
        if any(k in low for k in ("cloudflare", "нэвтрэлт", "баталгаажуулалт")):
            return {
                "category": "auth",
                "title": "Вэб нэвтрэлт / баталгаажуулалт шаардлагатай",
                "summary": "Chrome-оор нэвтэрсний дараа дахин шалгана уу",
                "detail": msg,
                "recommend_refresh": True,
            }
        if any(k in low for k in ("timed out", "timeout", "connecterror", "connection reset", "тасарлаа")):
            return {
                "category": "network",
                "title": "Сүлжээний холболт тасарлаа",
                "summary": "Интернэт холболт тасарсан — Resume-ээр үргэлжлүүлж болно",
                "detail": msg,
                "recommend_refresh": age_sec >= 900,
            }
        return {
            "category": "generic",
            "title": "Үйлдэл амжилтгүй боллоо",
            "summary": msg[:88] + ("..." if len(msg) > 88 else ""),
            "detail": msg,
            "recommend_refresh": bool(self.verified_info and not self.local_video_path),
        }

    def _show_error_banner(self, raw_err: str, allow_refresh: bool = True):
        diag = self._classify_error(raw_err)
        self._last_error_context = diag

        def _upd():
            self.err_title_lbl.configure(text=f"⚠  {diag['title']}")
            detail_txt = diag["detail"]
            if len(detail_txt) > 260:
                detail_txt = detail_txt[:257] + "..."
            self.err_detail_lbl.configure(text=detail_txt)
            if allow_refresh and diag.get("recommend_refresh") and not self.local_video_path:
                self.err_refresh_btn.pack(side="left", padx=(0, 6))
            else:
                self.err_refresh_btn.pack_forget()
            self.error_banner.grid()
            self.metric_stage.configure(text="Алдаа гарлаа", text_color=self.RED_SOFT)
            self.stats_label.configure(text=diag["summary"], text_color=self.RED_SOFT)

        self.after(0, _upd)

    def _hide_error_banner(self):
        self._last_error_context = None

        def _upd():
            try:
                self.error_banner.grid_remove()
                self.stats_label.configure(text_color=self.TEXT_SUB)
            except Exception:
                pass

        self.after(0, _upd)

    def _retry_after_refresh(self):
        if self.working:
            return
        self._hide_error_banner()
        self.verified_info = None
        self._verified_at = 0.0
        self.log("🔄 Хуучин линкийг цэвэрлэж, шинээр шалгаад дахин татаж эхэллээ...")
        self.start_pipeline(force_refresh=True)

    def _retry_direct(self):
        if self.working:
            return
        self._hide_error_banner()
        self.start_pipeline()

    # ------------------------------------------------------------------
    # 1-Click yt-dlp Auto-Updater & Post-Download Notifications / Power Actions
    # ------------------------------------------------------------------
    def _check_ytdlp_update_bg(self):
        def worker():
            try:
                cur_ver, _ = core.get_ytdlp_version()
                self.after(0, lambda v=cur_ver: self.ytdlp_ver_label.configure(
                    text=f"yt-dlp: {v}" if v else "yt-dlp: олдсонгүй",
                    text_color="#34D399" if v else self.AMBER,
                ))
                latest = core.check_ytdlp_latest_version(timeout=6.0)
                if latest and (not cur_ver or cur_ver.strip() != latest.strip()):
                    self.after(0, lambda lv=latest: (
                        self.ytdlp_update_btn.configure(
                            text=f"↻  yt-dlp шинэчлэх ({lv})",
                            border_color=self.AMBER,
                            text_color="#FBBF24",
                        ),
                    ))
                    self.log(f"🆕 yt-dlp шинэ хувилбар гарсан байна: {cur_ver or 'байхгүй'} → {latest} (зүүн доод хэсгээс 1 дарж шинэчилнэ үү).")
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def update_ytdlp_now(self):
        if self.working:
            messagebox.showinfo("Анхаар", "Одоогийн таталт дууссаны дараа yt-dlp шинэчилнэ үү.")
            return
        self._hide_error_banner()
        self._set_busy(True)
        self.set_state("checking")
        self.after(0, lambda: (
            self.ytdlp_update_btn.configure(state="disabled", text="Шинэчилж байна..."),
            self.metric_stage.configure(text="yt-dlp шинэчлэл"),
        ))

        def worker():
            try:
                res = core.update_ytdlp_binary(
                    progress_cb=lambda p, m: self.set_progress(p, m),
                    log_cb=self.log,
                )
                new_v = res.get("new_version") or ""
                self.after(0, lambda v=new_v: (
                    self.ytdlp_ver_label.configure(text=f"yt-dlp: {v}", text_color="#34D399"),
                    self.ytdlp_update_btn.configure(
                        text="↻  yt-dlp шинэчлэх",
                        border_color=self.BORDER_LIGHT,
                        text_color=self.TEXT_MAIN,
                        state="normal",
                    ),
                    self.metric_stage.configure(text="Бэлэн", text_color="#34D399"),
                ))
                self.set_state("done")
                if self.notify_complete_var.get():
                    core.send_windows_notification(
                        "MYTOON Video Studio — yt-dlp",
                        f"yt-dlp {new_v} бэлэн боллоо.",
                        icon_path=resource_path("logo.ico"),
                    )
            except Exception as e:
                self.log(f"❌ yt-dlp шинэчлэхэд алдаа гарлаа: {e}")
                self._show_error_banner(f"yt-dlp шинэчлэхэд алдаа гарлаа: {e}", allow_refresh=False)
                self.set_state("error")
                self.after(0, lambda: self.ytdlp_update_btn.configure(
                    text="↻  yt-dlp шинэчлэх", state="normal"
                ))
            finally:
                self._set_busy(False)

        threading.Thread(target=worker, daemon=True).start()

    def _handle_task_finished(self, *, title: str, summary: str, out_dir: Optional[str], is_error: bool = False):
        if getattr(self, "_closing", False):
            return
        notify_on = bool(self.settings.get("notify_complete", True))
        if notify_on:
            try:
                core.send_windows_notification(
                    title,
                    summary,
                    icon_path=resource_path("logo.ico"),
                )
            except Exception:
                pass
        if is_error:
            return
        action = str(self.settings.get("post_action") or "Юу ч хийхгүй")
        if action == "Хавтас нээх" and out_dir and os.path.isdir(out_dir):
            self.after(200, lambda d=out_dir: os.startfile(d) if os.path.isdir(d) else None)
        elif action == "Компьютер унтуулах (Sleep)":
            self.after(250, lambda: self._show_power_countdown("sleep"))
        elif action == "Компьютер унтраах (Shutdown)":
            self.after(250, lambda: self._show_power_countdown("shutdown"))

    def _show_power_countdown(self, mode: str, seconds: int = 30):
        if self._closing:
            return
        is_shutdown = mode == "shutdown"
        action_mn = "унтраах" if is_shutdown else "унтуулах (Sleep)"
        win = ctk.CTkToplevel(self)
        win.title("Автомат үйлдэл — MYTOON Studio")
        win.geometry("440x210")
        win.resizable(False, False)
        win.configure(fg_color=self.BG_PANEL)
        try:
            win.attributes("-topmost", True)
            win.lift()
            win.focus_force()
        except Exception:
            pass

        cancelled = {"flag": False}
        rem = {"sec": max(5, int(seconds))}

        ctk.CTkLabel(
            win,
            text=f"⏱  Таталт дууслаа — Компьютерийг {action_mn}",
            font=ctk.CTkFont(family="Segoe UI", size=14, weight="bold"),
            text_color="white",
        ).pack(padx=20, pady=(20, 6))

        lbl_count = ctk.CTkLabel(
            win,
            text=f"{rem['sec']} секундийн дараа автоматаар гүйцэтгэнэ...",
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=self.AMBER,
        )
        lbl_count.pack(padx=20, pady=(0, 12))

        pbar = ctk.CTkProgressBar(win, progress_color=self.CRIMSON, fg_color="#171C2A", height=10, corner_radius=5)
        pbar.pack(fill="x", padx=24, pady=(0, 18))
        pbar.set(1.0)

        def _cancel():
            cancelled["flag"] = True
            try:
                self.post_action_menu.set("Юу ч хийхгүй")
                self.save_settings()
            except Exception:
                pass
            self.log(f"⚠️ Компьютерийг {action_mn} үйлдлийг цуцаллаа.")
            try:
                win.destroy()
            except Exception:
                pass

        def _run_now():
            cancelled["flag"] = True
            try:
                win.destroy()
            except Exception:
                pass
            self.log(f"⚡ Автомат үйлдэл гүйцэтгэж байна: {action_mn}")
            core.execute_power_action(mode)

        btn_row = ctk.CTkFrame(win, fg_color="transparent")
        btn_row.pack(pady=(0, 16))

        ctk.CTkButton(
            btn_row, text="✕  Цуцлах", width=140, height=36, corner_radius=9,
            fg_color=self.CRIMSON, hover_color=self.CRIMSON_DARK,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=_cancel,
        ).pack(side="left", padx=(0, 10))

        ctk.CTkButton(
            btn_row, text="Одоо гүйцэтгэх", width=140, height=36, corner_radius=9,
            fg_color=self.SURFACE, hover_color=self.SURFACE_HOVER,
            border_width=1, border_color=self.BORDER_LIGHT,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            command=_run_now,
        ).pack(side="left")

        win.protocol("WM_DELETE_WINDOW", _cancel)

        def _tick():
            if cancelled["flag"] or not win.winfo_exists():
                return
            rem["sec"] -= 1
            if rem["sec"] <= 0:
                _run_now()
                return
            lbl_count.configure(text=f"{rem['sec']} секундийн дараа автоматаар гүйцэтгэнэ...")
            pbar.set(max(0.0, rem["sec"] / float(max(1, seconds))))
            win.after(1000, _tick)

        win.after(1000, _tick)

    def _push_speed_sample(self, mbps: float):
        self._speed_history.append(max(0.0, float(mbps)))
        if len(self._speed_history) > 26:
            self._speed_history = self._speed_history[-26:]
        self.after(0, self._draw_sparkline)

    def _draw_sparkline(self):
        try:
            c = self.sparkline_canvas
            c.delete("all")
            w = int(c.cget("width"))
            h = int(c.cget("height"))
            # Subtle baseline
            c.create_line(2, h - 2, w - 2, h - 2, fill="#1E2538", width=1)
            pts = self._speed_history
            if not pts or max(pts) <= 0.001:
                return
            peak = max(max(pts), 0.5)
            n = len(pts)
            bar_w = max(2, (w - 4) // 26)
            gap = 1
            for i, val in enumerate(pts):
                x0 = 2 + i * (bar_w + gap)
                if x0 + bar_w > w - 2:
                    break
                bh = max(2, int((val / peak) * (h - 5)))
                color = "#E61919" if i == n - 1 else "#3B4A6B"
                c.create_rectangle(x0, h - 2 - bh, x0 + bar_w, h - 2, fill=color, outline="")
        except Exception:
            pass

    def _queue_set_items(self, items: list[dict]):
        self._queue_items = list(items)
        self.after(0, self._render_queue_view)

    def _queue_update_item(self, item_id: str, **updates):
        for it in self._queue_items:
            if it.get("id") == item_id:
                it.update(updates)
                break
        self.after(0, self._render_queue_view)

    def _render_queue_view(self):
        try:
            for child in self.queue_scroll.winfo_children():
                child.destroy()
        except Exception:
            return

        if not self._queue_items:
            # Clean Studio Quick-Start Empty State
            wrap = ctk.CTkFrame(self.queue_scroll, fg_color="transparent")
            wrap.grid(row=0, column=0, padx=22, pady=24, sticky="ew")
            wrap.grid_columnconfigure(0, weight=1)

            ctk.CTkLabel(
                wrap, text="Таталтын дараалал хоосон байна", anchor="w",
                font=ctk.CTkFont(family="Segoe UI", size=15, weight="bold"), text_color=self.TEXT_MAIN,
            ).grid(row=0, column=0, sticky="w", pady=(0, 4))

            ctk.CTkLabel(
                wrap,
                text="Ганц анги эсвэл бүтэн цуврал эхлүүлэхэд анги бүрийн явц, статус, хадгалсан файлууд энд цэгцтэй харагдана.",
                anchor="w", justify="left", wraplength=640,
                font=ctk.CTkFont(family="Segoe UI", size=11), text_color=self.TEXT_MUTED,
            ).grid(row=1, column=0, sticky="w", pady=(0, 16))

            steps = ctk.CTkFrame(wrap, fg_color="transparent")
            steps.grid(row=2, column=0, sticky="ew")
            for idx, (num, title, desc) in enumerate((
                ("1", "Линк оруулах эсвэл Локал сонгох", "Дээд талбарт URL / .m3u8 / cURL хуулж 'Шалгах' дарна, эсвэл Chrome-оос '📥 Табаас' авна."),
                ("2", "Чанар ба SRT тохируулах", "Зүүн хэсгээс 1080p/720p, Видео+SRT горим болон Whisper AI / Video OCR сонгоно."),
                ("3", "Эхлүүлэх эсвэл Цувралаар татах", "'▶ ЭХЛҮҮЛЭХ' дарж ганц анги, эсвэл '📚 Цуврал' дарж бүх ангийг дарааллаар нь татна."),
            )):
                steps.grid_columnconfigure(idx, weight=1, uniform="qs")
                sc = ctk.CTkFrame(
                    steps, corner_radius=12, fg_color=self.BG_CARD,
                    border_width=1, border_color=self.BORDER,
                )
                sc.grid(row=0, column=idx, padx=(0 if idx == 0 else 8, 0), sticky="nsew")
                ctk.CTkLabel(
                    sc, text=f"АЛХАМ {num}", anchor="w",
                    font=ctk.CTkFont(family="Segoe UI", size=9, weight="bold"), text_color=self.CRIMSON,
                ).pack(anchor="w", padx=12, pady=(10, 2))
                ctk.CTkLabel(
                    sc, text=title, anchor="w", justify="left", wraplength=245,
                    font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"), text_color=self.TEXT_MAIN,
                ).pack(anchor="w", padx=12, pady=(0, 4))
                ctk.CTkLabel(
                    sc, text=desc, anchor="w", justify="left", wraplength=245,
                    font=ctk.CTkFont(family="Segoe UI", size=10), text_color=self.TEXT_MUTED,
                ).pack(anchor="w", padx=12, pady=(0, 12))

            ff_ok = "OK" if core.find_executable("ffmpeg") else "Олдсонгүй"
            ctk.CTkLabel(
                wrap,
                text=f"Системийн төлөв:  {self.hw_label}   ·   FFmpeg: {ff_ok}   ·   Extension Bridge: 127.0.0.1:17891",
                anchor="w", font=ctk.CTkFont(family="Consolas", size=10), text_color="#64748B",
            ).grid(row=3, column=0, sticky="w", pady=(16, 0))
            return

        status_palette = {
            "pending": ("Хүлээж байна", "#171C2A", "#94A3B8"),
            "running": ("Ажиллаж байна", "#2D1216", "#FB7185"),
            "done": ("Дууслаа ✓", "#0F291F", "#34D399"),
            "skipped": ("Бэлэн ✓", "#13233A", "#60A5FA"),
            "error": ("Алдаа ✕", "#2E1216", "#F87171"),
            "cancelled": ("Зогссон", "#2B210E", "#FBBF24"),
        }

        for row_idx, item in enumerate(self._queue_items):
            st = item.get("status", "pending")
            st_lbl, st_bg, st_fg = status_palette.get(st, status_palette["pending"])
            border_c = "#4C1D24" if st == "error" else ("#1D3B32" if st == "done" else ("#3A2028" if st == "running" else self.BORDER))

            card = ctk.CTkFrame(
                self.queue_scroll, corner_radius=11, fg_color=self.BG_CARD,
                border_width=1, border_color=border_c,
            )
            card.grid(row=row_idx, column=0, padx=8, pady=(6 if row_idx == 0 else 4, 4), sticky="ew")
            card.grid_columnconfigure(0, weight=1)

            left = ctk.CTkFrame(card, fg_color="transparent")
            left.grid(row=0, column=0, padx=12, pady=9, sticky="ew")
            left.grid_columnconfigure(0, weight=1)

            title_txt = str(item.get("title") or "Видео")
            if len(title_txt) > 68:
                title_txt = title_txt[:65] + "..."
            ctk.CTkLabel(
                left, text=title_txt, anchor="w",
                font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"), text_color=self.TEXT_MAIN,
            ).grid(row=0, column=0, sticky="w")

            sub_txt = str(item.get("detail") or "")
            if len(sub_txt) > 105:
                sub_txt = sub_txt[:102] + "..."
            ctk.CTkLabel(
                left, text=sub_txt, anchor="w",
                font=ctk.CTkFont(family="Segoe UI", size=10),
                text_color=self.RED_SOFT if st == "error" else self.TEXT_MUTED,
            ).grid(row=1, column=0, sticky="w", pady=(2, 0))

            right = ctk.CTkFrame(card, fg_color="transparent")
            right.grid(row=0, column=1, padx=(6, 12), pady=9, sticky="e")

            ctk.CTkLabel(
                right, text=st_lbl, height=24, corner_radius=12, padx=10,
                fg_color=st_bg, text_color=st_fg,
                font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"),
            ).pack(side="left", padx=(0, 6))

            out_dir = item.get("out_dir")
            if out_dir and os.path.isdir(out_dir):
                ctk.CTkButton(
                    right, text="📂", width=30, height=26, corner_radius=7,
                    fg_color=self.SURFACE, hover_color=self.SURFACE_HOVER,
                    border_width=1, border_color=self.BORDER_LIGHT,
                    font=ctk.CTkFont(family="Segoe UI", size=11),
                    command=lambda d=out_dir: os.startfile(d) if os.path.isdir(d) else None,
                ).pack(side="left")

    def _get_srt_lang_full_config(self) -> tuple[str, dict]:
        choice = self.srt_lang_menu.get()
        cfg = SUB_LANG_MODES.get(choice, SUB_LANG_MODES[DEFAULT_SETTINGS["srt_lang"]])
        return choice, cfg

    def _get_srt_lang_config(self) -> tuple[str, Optional[set[str]], str]:
        choice, cfg = self._get_srt_lang_full_config()
        return choice, cfg["allowed"], cfg["ytdlp"]

    def _pick_preview_cap(self, caps: list[dict], allowed_sub_langs: Optional[set[str]], pick_most: bool = False, preferred_lang: Optional[str] = None) -> Optional[dict]:
        if not caps:
            return None
        if pick_most:
            scored = []
            for c in caps:
                txt = c.get("srt_text") or ""
                sc = core.score_subtitle_text(txt) if txt else {"meaningful_cues": int(c.get("cues_count") or 0), "cues_count": int(c.get("cues_count") or 0), "norm_chars": 0, "last_end": 0.0}
                lang = core.detect_subtitle_language(
                    label=c.get("label") or "",
                    url=c.get("url") or "",
                    srt_text=txt[:4000],
                    lang_code=c.get("lang") or "",
                )
                d = dict(c)
                d["_lang"] = lang
                d["score"] = sc
                scored.append(d)
            winner, _ = core.pick_best_scored_subtitle(scored, preferred_lang=preferred_lang)
            return winner or caps[0]
        filtered_caps = core.filter_subtitles_by_lang(caps, allowed_sub_langs)
        return filtered_caps[0] if filtered_caps else caps[0]

    def _on_srt_lang_changed(self, value: str):
        if value == "Зөвхөн Япон (JA)":
            self.whisper_mode_menu.set("Япон дуу → Япон SRT")
        elif value == "Зөвхөн Англи (EN)" and self.whisper_mode_menu.get() == "Япон дуу → Япон SRT":
            self.whisper_mode_menu.set("Япон дуу → Англи SRT")
        self.verified_info = None
        self._verified_at = 0.0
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
        self.queue_scroll.grid_remove()
        self.srt_text.grid_remove()
        self.log_text.grid_remove()
        if tab_name in ("SRT Харах", "SRT Урьдчилан харах"):
            self.srt_text.grid(row=1, column=0, sticky="nsew", padx=14, pady=(0, 14))
        elif tab_name == "Ажиллагааны Лог":
            self._log_error_count = 0
            self.log_alert_badge.configure(text="")
            self.log_text.grid(row=1, column=0, sticky="nsew", padx=14, pady=(0, 14))
        else:
            self.queue_scroll.grid(row=1, column=0, sticky="nsew", padx=14, pady=(0, 14))

    def set_state(self, state: str):
        styles = {
            "ready": ("● БЭЛЭН", "#10281F", "#34D399"),
            "checking": ("● ШАЛГАЖ БАЙНА", "#142442", "#60A5FA"),
            "downloading": ("● ТАТАЖ БАЙНА", "#2D1116", "#FB7185"),
            "srt": ("● SRT ҮҮСГЭЖ БАЙНА", "#1B1E3F", "#818CF8"),
            "translating": ("● ОРЧУУЛЖ БАЙНА", "#0E2822", "#34D399"),
            "done": ("● ДУУСЛАА", "#10281F", "#34D399"),
            "error": ("● АЛДАА", "#2F1215", "#F87171"),
            "cancelled": ("● ЗОГСООСОН", "#2D220D", "#FBBF24"),
        }
        text, bg, fg = styles.get(state, styles["ready"])

        def _upd():
            self.state_badge.configure(text=text, fg_color=bg, text_color=fg)
            if state == "error":
                self.metric_stage.configure(text="Алдаа", text_color=self.RED_SOFT)
            elif state == "cancelled":
                self.metric_stage.configure(text="Зогсоосон", text_color=self.AMBER)
            elif state == "done":
                self.metric_stage.configure(text_color="#34D399")
            elif state in ("ready", "checking", "downloading", "srt", "translating"):
                self.metric_stage.configure(text_color="#F8FAFC")

        self.after(0, _upd)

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
            elif any(k in message for k in ("🔎", "🤖", "👁️", "🌍", "🎬", "⬇️", "🎙️", "🔑", "🔄")):
                tag = "accent"
            else:
                tag = "info"

            self.log_text.configure(state="normal")
            tb = self.log_text._textbox
            tb.insert("end", ts, "ts")
            tb.insert("end", message + "\n", tag)
            self.log_text.see("end")
            self.log_text.configure(state="disabled")

            if tag == "err" and self.view_tab_switch.get() != "Ажиллагааны Лог":
                self._log_error_count += 1
                self.log_alert_badge.configure(text=f"● Логт {self._log_error_count} алдаа")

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
                clean = str(status).replace("\n", " ").strip()
                if len(clean) > 88:
                    clean = clean[:85] + "..."
                self.stats_label.configure(text=clean)

        self.after(0, _upd)

    def copy_active_view(self):
        tab = self.view_tab_switch.get()
        if tab == "Дараалал":
            lines = [f"[{it.get('status', '')}] {it.get('title', '')} — {it.get('detail', '')}" for it in self._queue_items]
            content = "\n".join(lines).strip()
        else:
            widget = self.srt_text if tab == "SRT Харах" else self.log_text
            content = widget.get("0.0", "end").strip()
        if not content:
            return
        self.clipboard_clear()
        self.clipboard_append(content)
        self.log(f"📋 '{tab}' агуулгыг санах ойд хууллаа.")

    def clear_active_view(self):
        tab = self.view_tab_switch.get()
        if tab == "Дараалал":
            if not self.working:
                self._queue_items.clear()
                self._render_queue_view()
            return
        widget = self.srt_text if tab == "SRT Харах" else self.log_text
        widget.configure(state="normal")
        widget.delete("0.0", "end")
        widget.configure(state="disabled")
        if tab == "Ажиллагааны Лог":
            self._log_error_count = 0
            self.log_alert_badge.configure(text="")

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
                text="HANIME.TV НЭВТРЭХ", border_color=self.BORDER_LIGHT, text_color=self.TEXT_MAIN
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
            if hasattr(self, "ytdlp_update_btn"):
                self.ytdlp_update_btn.configure(state=state)
            if not self.capturing:
                self.browser_capture_btn.configure(state=state)
            self.cancel_button.configure(state="normal" if busy else "disabled")

        self.after(0, _upd)

    def _reset_metrics(self, stage_text: str = "Бэлдэж байна"):
        self._speed_history = []

        def _upd():
            self.metric_stage.configure(text=stage_text, text_color="#F8FAFC")
            self.metric_progress.configure(text="0 / 0")
            self.metric_size_cues.configure(text="0.0 MB")
            self.metric_speed.configure(text="0.00 MB/s")
            self.progress_bar.set(0.0)
            self.percent_label.configure(text="0.0%")
            self.stats_label.configure(text_color=self.TEXT_SUB)
            self._draw_sparkline()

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
        self._verified_at = time.time()
        self.local_video_path = None
        self.parsed_extra_headers = dict(info.get("extra_headers") or {})
        self._hide_error_banner()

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

        lang_choice, cfg_sub = self._get_srt_lang_full_config()
        preview_cap = self._pick_preview_cap(
            caps,
            cfg_sub["allowed"],
            pick_most=bool(cfg_sub.get("pick_most")),
            preferred_lang=cfg_sub.get("translate_to"),
        )

        if preview_cap and preview_cap.get("srt_text"):
            preview_cues = core.parse_srt_text(preview_cap["srt_text"])
            self.clear_srt_preview(
                f"─── Миний Chrome-оос авсан SRT ({preview_cap['label']}, {len(preview_cues)} мөр) ───"
            )
            for c in preview_cues[:40]:
                self.append_srt_cue(c)
            self.after(0, lambda: (
                self.view_tab_switch.set("SRT Харах"),
                self._switch_console_tab("SRT Харах"),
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
                        text=f"● Chrome ({n_tabs} таб)", text_color="#60A5FA"
                    )
                    self.browser_capture_btn.configure(text="🌐 Шинэ таб")
                    self.chrome_grab_btn.configure(state="normal")
                    self.chrome_close_btn.configure(state="normal")
                    self.chrome_clear_btn.configure(state="normal")
                    self.after(3000, self._refresh_chrome_badge)
                elif st["has_profile"]:
                    cnt = st.get("cookie_count", 0)
                    lbl = f"● Chrome ({cnt})" if cnt else "● Chrome бэлэн"
                    self.chrome_status_label.configure(text=lbl, text_color="#34D399")
                    self.browser_capture_btn.configure(text="🌐 Нээх")
                    self.chrome_grab_btn.configure(state="disabled")
                    self.chrome_close_btn.configure(state="disabled")
                    self.chrome_clear_btn.configure(state="normal")
                else:
                    self.chrome_status_label.configure(text="○ Chrome", text_color=self.TEXT_MUTED)
                    self.browser_capture_btn.configure(text="🌐 Нээх")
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

        _, cfg_sub = self._get_srt_lang_full_config()
        allowed_sub_langs = cfg_sub["allowed"]
        pick_most_subs = bool(cfg_sub.get("pick_most"))
        translate_to_lang = cfg_sub.get("translate_to")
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
                self._verified_at = time.time()
                self.local_video_path = None
                self.parsed_extra_headers = dict(info.get("extra_headers") or {})
                self._hide_error_banner()

                def _sync_after_capture():
                    self.url_entry.delete(0, "end")
                    self.url_entry.insert(0, info["url"])
                    if not info.get("video_kind") or info.get("video_kind") == "none":
                        self.mode_combo.set("Зөвхөн SRT")

                self.after(0, _sync_after_capture)
                self._apply_verified_info(info)

                # Preview first matching captured SRT immediately!
                caps = info.get("captured_subtitles") or []
                preview_cap = self._pick_preview_cap(
                    caps, allowed_sub_langs, pick_most=pick_most_subs, preferred_lang=translate_to_lang
                )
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
                self._show_error_banner(str(e), allow_refresh=False)
                self.set_state("error")
            finally:
                self.capturing = False
                self.after(0, lambda: self.browser_capture_btn.configure(
                    text="🌐 Нээх",
                    fg_color=self.SURFACE,
                    hover_color=self.SURFACE_HOVER,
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
        self.verified_info = None
        self._verified_at = 0.0
        self._hide_error_banner()
        self.cancel_event.clear()
        self._set_busy(True)
        self.set_state("checking")
        self.set_progress(15.0, "Видеоны мэдээлэл болон чанаруудыг шалгаж байна...")

        _, cfg_sub = self._get_srt_lang_full_config()
        allowed_sub_langs = cfg_sub["allowed"]
        pick_most_subs = bool(cfg_sub.get("pick_most"))
        translate_to_lang = cfg_sub.get("translate_to")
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
                self._verified_at = time.time()
                self.parsed_extra_headers = dict(info.get("extra_headers") or extra_headers or {})
                self._apply_verified_info(info)
                caps = info.get("captured_subtitles") or []
                preview_cap = self._pick_preview_cap(
                    caps, allowed_sub_langs, pick_most=pick_most_subs, preferred_lang=translate_to_lang
                )
                if preview_cap and preview_cap.get("srt_text"):
                    preview_cues = core.parse_srt_text(preview_cap["srt_text"])
                    self.clear_srt_preview(
                        f"─── Сайтаас барьсан бэлэн SRT ({preview_cap['label']}, {len(preview_cues)} мөр) ───"
                    )
                    for c in preview_cues[:40]:
                        self.append_srt_cue(c)
                    self.after(0, lambda: (
                        self.view_tab_switch.set("SRT Харах"),
                        self._switch_console_tab("SRT Харах"),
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
                self._show_error_banner(str(e), allow_refresh=False)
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

        checked_ts = time.strftime("%H:%M")

        def _upd_ui():
            self.site_badge_label.configure(text=f"● {site} · {checked_ts}", text_color="#34D399")
            self.video_title_label.configure(text=title)
            self.video_meta_label.configure(text=f"Хугацаа: {dur}  ·  Хадмал: {sub_label}")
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
        self.view_tab_switch.set("SRT Харах")
        self._switch_console_tab("SRT Харах")
        self._hide_error_banner()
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
        srt_lang_choice, cfg_sub = self._get_srt_lang_full_config()
        return {
            "base_out_dir": self.path_entry.get().strip() or DEFAULT_SETTINGS["save_path"],
            "mode": self.mode_combo.get(),  # "Видео + SRT" | "Зөвхөн Видео" | "Зөвхөн SRT"
            "selected_quality": self.quality_menu.get(),
            "threads": int(self.threads_combo.get() or "8"),
            "srt_lang_choice": srt_lang_choice,
            "allowed_sub_langs": cfg_sub["allowed"],
            "ytdlp_sub_langs": cfg_sub["ytdlp"],
            "pick_most_subs": bool(cfg_sub.get("pick_most")),
            "translate_to": cfg_sub.get("translate_to"),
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
        self._hide_error_banner()
        self._set_busy(True)
        self._task_started_at = time.time()
        self.clear_srt_preview()
        self.after(0, lambda: (
            self.view_tab_switch.set("Дараалал"),
            self._switch_console_tab("Дараалал"),
        ))
        self._queue_set_items([
            {
                "id": f"ep_{idx_q}",
                "title": f"{idx_q}. {ep.get('label') or f'Episode {idx_q:02d}'} — {ep.get('title') or series_name}",
                "detail": f"{opts['selected_quality']} · {opts['mode']} · Хүлээж байна",
                "status": "pending",
                "out_dir": "",
            }
            for idx_q, ep in enumerate(episodes, start=1)
        ])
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
                    q_id = f"ep_{idx_ep}"
                    ep_lbl = ep.get("label") or f"Episode {idx_ep:02d}"
                    ep_url = ep["url"]
                    prefix = f"[{idx_ep}/{total_eps}] "
                    self._queue_update_item(q_id, status="running", detail=f"{opts['selected_quality']} · {opts['mode']} · Татаж байна...")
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
                        files_txt = ", ".join(summary_files) if summary_files else "Хадгалагдлаа"
                        self._queue_update_item(q_id, status="done", detail=f"Файлууд: {files_txt}", out_dir=ep_dir)
                        self.log(f"✅ {prefix}{ep_lbl} дууслаа → {ep_dir} ({', '.join(summary_files)})")
                    except core.TaskCancelled:
                        self._queue_update_item(q_id, status="cancelled", detail="Хэрэглэгчийн хүсэлтээр зогслоо")
                        raise
                    except Exception as ep_err:
                        failed.append((ep_lbl, str(ep_err)))
                        diag = self._classify_error(str(ep_err))
                        self._queue_update_item(q_id, status="error", detail=diag["title"] + " — " + str(ep_err)[:90])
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
                self._handle_task_finished(
                    title="MYTOON Studio — Цуврал дууслаа",
                    summary=f"{series_name}: {len(succeeded)}/{total_eps} анги бэлэн боллоо ({total_elapsed})",
                    out_dir=series_dir,
                    is_error=(len(succeeded) == 0 and bool(failed)),
                )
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
        pick_most_subs = bool(opts.get("pick_most_subs")) and not allowed_sub_langs
        translate_to = opts.get("translate_to")
        resume_req_langs = {translate_to} if translate_to else allowed_sub_langs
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
                    ex_srts = []
                    for f in os.listdir(cand_dir):
                        if not f.lower().endswith(".srt"):
                            continue
                        fp_ex = os.path.join(cand_dir, f)
                        if os.path.getsize(fp_ex) <= 20:
                            continue
                        if resume_req_langs:
                            det_ex = core.detect_subtitle_language(url=f)
                            if det_ex != "und" and det_ex not in resume_req_langs:
                                continue
                        ex_srts.append(f)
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
                info_url_mismatch = bool(
                    info
                    and parsed_url
                    and core._norm_compare_url(info.get("url") or "") != core._norm_compare_url(parsed_url)
                )
                if not info or info_url_mismatch:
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
                    self._verified_at = time.time()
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
                fast_langs = (allowed_sub_langs | {"en", "ja"}) if allowed_sub_langs == {"es"} else allowed_sub_langs
                matching_caps = core.filter_subtitles_by_lang(
                    info.get("captured_subtitles") or [], fast_langs, keep_und_if_none=False
                )
                matching_hls_subs = core.filter_subtitles_by_lang(
                    info.get("hls_subtitle_tracks") or [], fast_langs, keep_und_if_none=False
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
                        elapsed = max(0.1, time.time() - ep_started)
                        eta_txt = ""
                        if d.get("stage") != "mux":
                            if chosen_kind == "direct-media" and tot > done > 0 and spd > 0.05:
                                eta_sec = max(0.0, (tot - done) / spd)
                                eta_txt = f" · ~{core.format_duration(eta_sec)}"
                            elif tot > done > 0:
                                rate = done / elapsed
                                if rate > 0.01:
                                    eta_sec = max(0.0, (tot - done) / rate)
                                    eta_txt = f" · ~{core.format_duration(eta_sec)}"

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
                        if spd > 0.01:
                            self._push_speed_sample(spd)
                            spd_txt = f"{spd:.1f} MB/s{eta_txt}"
                        else:
                            spd_txt = core.format_duration(elapsed)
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
                            threads=threads,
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
                            pick_most=pick_most_subs,
                            preferred_sub_lang=translate_to,
                            referer=eff_referer or None,
                            extra_headers=req_hdrs,
                            profile_dir=BROWSER_PROFILE_DIR,
                            threads=threads,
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

                # 2a-0 / 2a-1 (Auto-Most mode): compare ALL captured + HLS subtitle tracks across every language and keep the single richest one!
                if pick_most_subs and info and (info.get("captured_subtitles") or info.get("hls_subtitle_tracks")):
                    req_hdrs = info.get("extra_headers") or extra_headers
                    winner_sub, _ranked_subs = core.select_richest_subtitle_candidate(
                        captured_subtitles=info.get("captured_subtitles"),
                        hls_subtitle_tracks=info.get("hls_subtitle_tracks"),
                        extra_headers=req_hdrs,
                        preferred_lang=translate_to,
                        cancel_event=self.cancel_event,
                        log_cb=self.log,
                    )
                    if winner_sub and winner_sub.get("srt_text"):
                        w_lang = winner_sub.get("_lang") or "und"
                        w_slug = core.sanitize_filename(winner_sub.get("label") or w_lang or "sub")
                        dst_srt = _alloc_srt_path(w_lang, w_slug, 1)
                        with open(dst_srt, "w", encoding="utf-8") as sf:
                            sf.write(winner_sub["srt_text"])
                        produced_srts.append(dst_srt)
                        self.log(
                            f"✅ Хамгийн их хадмалтай SRT хадгалагдлаа ({w_lang.upper()}): "
                            f"{os.path.basename(dst_srt)} ({winner_sub.get('cues_count', 0)} мөр)"
                        )

                # 2a-0. Direct / Browser-captured ready-made subtitles from site (filtered by selected language)!
                if not produced_srts and not pick_most_subs and info and info.get("captured_subtitles"):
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
                                cap["url"], tmp_dst, extra_headers=cap.get("headers"), cancel_event=self.cancel_event, log_cb=self.log
                            )
                            if got and os.path.exists(got):
                                if cap_lang == "und":
                                    try:
                                        with open(got, "r", encoding="utf-8", errors="replace") as sf:
                                            cap_lang = core.detect_subtitle_language(srt_text=sf.read(6000))
                                    except Exception:
                                        cap_lang = "und"
                                if allowed_sub_langs and cap_lang != "und" and cap_lang not in allowed_sub_langs:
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
                            if allowed_sub_langs and cap_lang != "und" and cap_lang not in allowed_sub_langs:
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
                if not produced_srts and not pick_most_subs and info and info.get("hls_subtitle_tracks"):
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
                            cancel_event=self.cancel_event,
                            log_cb=self.log,
                        )
                        if got and os.path.exists(got):
                            if t_lang == "und":
                                try:
                                    with open(got, "r", encoding="utf-8", errors="replace") as sf:
                                        t_lang = core.detect_subtitle_language(srt_text=sf.read(6000))
                                except Exception:
                                    t_lang = "und"
                            if allowed_sub_langs and t_lang != "und" and t_lang not in allowed_sub_langs:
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

                # 2b. Check embedded soft subtitle tracks inside container (filtered by language or richest track)
                if not produced_srts and video_path:
                    found_embs = core.extract_embedded_subtitles_filtered(
                        video_path,
                        out_dir,
                        stem,
                        allowed_langs=allowed_sub_langs,
                        pick_most=pick_most_subs,
                        preferred_lang=translate_to,
                        log_cb=self.log,
                    )
                    if found_embs:
                        produced_srts.extend(found_embs)

                # 2b-2. If a matching .srt ALREADY exists on disk in out_dir (e.g. Resume or already present), reuse it instead of running Whisper AI!
                if not produced_srts and do_resume and os.path.isdir(out_dir):
                    existing_on_disk = []
                    for fn in sorted(os.listdir(out_dir)):
                        if not fn.lower().endswith(".srt"):
                            continue
                        fp = os.path.join(out_dir, fn)
                        if os.path.getsize(fp) <= 20:
                            continue
                        base_no_ext = os.path.splitext(fn)[0].lower()
                        stem_low = stem.lower()
                        if base_no_ext == stem_low or base_no_ext.startswith(stem_low + ".") or base_no_ext.startswith(stem_low + "_"):
                            if resume_req_langs:
                                det_disk = core.detect_subtitle_language(url=fn)
                                if det_disk == "und":
                                    try:
                                        with open(fp, "r", encoding="utf-8", errors="replace") as sf_d:
                                            det_disk = core.detect_subtitle_language(srt_text=sf_d.read(4000))
                                    except Exception:
                                        det_disk = "und"
                                if det_disk != "und" and det_disk not in resume_req_langs:
                                    continue
                            existing_on_disk.append(fp)
                    if existing_on_disk:
                        produced_srts.extend(existing_on_disk)
                        self.log(
                            f"⏭️ Хавтсанд бэлэн SRT аль хэдийн байна ({', '.join(os.path.basename(x) for x in existing_on_disk)}) — Whisper AI алгаслаа."
                        )

                # Helper for translating a source SRT into target_lang ('es', 'en', etc.)
                def _translate_srt_to_lang(src_srt_path: str, tgt_lang: str) -> Optional[str]:
                    tgt_code = (tgt_lang or "es").lower()
                    _lbls = {"es": "Испани", "en": "Англи", "mn": "Монгол", "ja": "Япон"}
                    tgt_name = _lbls.get(tgt_code, tgt_code.upper())
                    dst_tr = _alloc_srt_path(tgt_code, tgt_code, 1)
                    self.set_state("translating")
                    self.after(0, lambda n=tgt_name: self.metric_stage.configure(text=f"{batch_prefix}{n} орчуулга"))
                    self.clear_srt_preview(f"─── {tgt_name} орчуулга ({tgt_code.upper()}): {os.path.basename(dst_tr)} ───")

                    def on_tr_prog(d):
                        elapsed = core.format_duration(time.time() - ep_started)
                        done_n, tot_n = d.get("done", 0), d.get("total", 0)
                        self.set_progress(
                            d.get("percent", 0.0),
                            f"{batch_prefix}{tgt_name} ({tgt_code.upper()}) руу орчуулж байна: {done_n} / {tot_n} мөр",
                        )
                        self.after(0, lambda p=f"{done_n} / {tot_n}", c=f"{done_n} мөр", e=elapsed: (
                            self.metric_progress.configure(text=p),
                            self.metric_size_cues.configure(text=c),
                            self.metric_speed.configure(text=e),
                        ))

                    core.translate_srt_file(
                        src_srt_path,
                        dst_tr,
                        target_lang=tgt_code,
                        cancel_event=self.cancel_event,
                        progress_cb=on_tr_prog,
                        cue_cb=self.append_srt_cue,
                        log_cb=self.log,
                    )
                    return dst_tr if os.path.exists(dst_tr) else None

                # 2b-2b. If 'Хамгийн их → ES/EN' picked a richer subtitle in another language, translate it into target_lang!
                if translate_to and produced_srts:
                    src_best = produced_srts[0]
                    src_lang_det = core.detect_subtitle_language(url=os.path.basename(src_best))
                    if src_lang_det == "und" and os.path.exists(src_best):
                        try:
                            with open(src_best, "r", encoding="utf-8", errors="replace") as sf_b:
                                src_lang_det = core.detect_subtitle_language(srt_text=sf_b.read(6000))
                        except Exception:
                            src_lang_det = "und"
                    if src_lang_det != translate_to:
                        self.log(
                            f"🌍 Хамгийн их хадмалтай ({src_lang_det.upper()}) SRT-г {translate_to.upper()} хэл рүү орчуулж байна..."
                        )
                        tr_out = _translate_srt_to_lang(src_best, translate_to)
                        if tr_out:
                            try:
                                if os.path.abspath(src_best) != os.path.abspath(tr_out):
                                    os.remove(src_best)
                            except Exception:
                                pass
                            produced_srts = [tr_out] + [p for p in produced_srts[1:] if p != src_best]

                # 2b-3. Spanish-only smart fallback: if site has no native Spanish SRT, translate its native EN/JA SRT to Spanish (avoids slow Whisper!)
                if not produced_srts and allowed_sub_langs == {"es"}:
                    src_tmp_srt: Optional[str] = None
                    try:
                        if info and info.get("captured_subtitles"):
                            fb_caps = core.filter_subtitles_by_lang(
                                info["captured_subtitles"], {"en", "ja"}, keep_und_if_none=False
                            )
                            if fb_caps:
                                cap0 = fb_caps[0]
                                tmp_src = os.path.join(tempfile.gettempdir(), f"es_src_cap_{os.getpid()}_{int(time.time() * 1000)}.srt")
                                if cap0.get("is_hls_vtt"):
                                    src_tmp_srt = core.download_hls_subtitle_track(
                                        cap0["url"], tmp_src, extra_headers=cap0.get("headers"), cancel_event=self.cancel_event, log_cb=self.log
                                    )
                                elif cap0.get("srt_text"):
                                    with open(tmp_src, "w", encoding="utf-8") as sf:
                                        sf.write(cap0["srt_text"])
                                    src_tmp_srt = tmp_src
                        if not src_tmp_srt and info and info.get("hls_subtitle_tracks"):
                            fb_hls = core.filter_subtitles_by_lang(
                                info["hls_subtitle_tracks"], {"en", "ja"}, keep_und_if_none=False
                            )
                            if fb_hls:
                                tmp_src = os.path.join(tempfile.gettempdir(), f"es_src_hls_{os.getpid()}_{int(time.time() * 1000)}.srt")
                                src_tmp_srt = core.download_hls_subtitle_track(
                                    fb_hls[0]["url"],
                                    tmp_src,
                                    extra_headers=(info.get("extra_headers") or extra_headers),
                                    cancel_event=self.cancel_event,
                                    log_cb=self.log,
                                )
                        if not src_tmp_srt and video_path:
                            fb_emb = core.extract_embedded_subtitles_filtered(
                                video_path,
                                tempfile.gettempdir(),
                                f"es_src_emb_{os.getpid()}_{int(time.time() * 1000)}",
                                allowed_langs={"en", "ja"},
                                log_cb=self.log,
                            )
                            if fb_emb:
                                src_tmp_srt = fb_emb[0]
                        if src_tmp_srt and os.path.exists(src_tmp_srt):
                            self.log("🌍 Сайтад бэлэн Испани хадмал байхгүй тул бэлэн EN/JA хадмалыг Испани (ES) руу орчуулж байна...")
                            es_out = _translate_srt_to_lang(src_tmp_srt, "es")
                            if es_out:
                                produced_srts.append(es_out)
                                self.log(f"✅ Испани SRT хадгалагдлаа: {os.path.basename(es_out)}")
                    finally:
                        if src_tmp_srt and os.path.exists(src_tmp_srt):
                            try:
                                os.remove(src_tmp_srt)
                            except Exception:
                                pass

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
                        if multi:
                            suffix = ".whisper.srt"
                        elif lang == "ja" and w_task == "transcribe":
                            suffix = ".ja.srt"
                        elif lang == "es" and w_task == "transcribe":
                            suffix = ".es.srt"
                        else:
                            suffix = ".en.srt"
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

                    # If user picked a specific target translation language (e.g. 'Зөвхөн Испани (ES)' or 'Хамгийн их → ES/EN') and Whisper/OCR produced another language, translate it
                    post_ai_tgt = translate_to or ("es" if allowed_sub_langs == {"es"} else None)
                    if post_ai_tgt and produced_srts:
                        first_ai = produced_srts[0]
                        if not first_ai.lower().endswith(f".{post_ai_tgt}.srt"):
                            self.log(f"🌍 Үүсгэсэн хадмалыг {post_ai_tgt.upper()} хэл рүү орчуулж байна...")
                            tr_ai_out = _translate_srt_to_lang(first_ai, post_ai_tgt)
                            if tr_ai_out:
                                try:
                                    os.remove(first_ai)
                                except Exception:
                                    pass
                                produced_srts = [tr_ai_out] + [p for p in produced_srts[1:] if p != first_ai]

                # No automatic Mongolian translation — keep selected language SRT directly!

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
    def start_pipeline(self, force_refresh: bool = False):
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

        pre_info = None if force_refresh else self.verified_info
        # Auto-refresh stale cached stream URLs (> 15 min old) so expired CDN links don't crash!
        if (
            pre_info is not None
            and not is_local_file
            and self._verified_at > 0
            and (time.time() - self._verified_at) >= 900
            and pre_info.get("site") not in ("direct-hls", "direct-media", "direct-subtitle")
        ):
            stale_mins = int((time.time() - self._verified_at) // 60)
            self.log(f"🔄 Линк {stale_mins} минутын өмнө шалгагдсан тул шинэ урсгал автоматаар татаж байна...")
            pre_info = None
            self.verified_info = None

        self._hide_error_banner()
        self.cancel_event.clear()
        self._set_busy(True)
        self._task_started_at = time.time()
        self.clear_srt_preview()

        q_title = (
            opts["custom_name"]
            or (pre_info.get("title") if pre_info else "")
            or (os.path.basename(raw_input) if is_local_file else parsed_url[:64])
        )
        self._queue_set_items([{
            "id": "single_1",
            "title": q_title,
            "detail": f"{opts['selected_quality']} · {opts['mode']} · Эхэлж байна...",
            "status": "running",
            "out_dir": "",
        }])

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
                final_title = (self.verified_info or {}).get("title") or q_title
                files_txt = ", ".join(summary_files) if summary_files else "Хадгалагдлаа"
                self._queue_update_item(
                    "single_1",
                    title=final_title,
                    status="done",
                    detail=f"Дууслаа ({total_elapsed}) · {files_txt}",
                    out_dir=ep_dir,
                )
                self.after(0, lambda: (
                    self.metric_stage.configure(text="Дууслаа", text_color="#34D399"),
                    self.metric_speed.configure(text=total_elapsed),
                ))
                self.set_progress(100.0, f"Бүх үйлдэл амжилттай дууслаа ({total_elapsed})")
                self.set_state("done")
                self.log(f"🎉 Бүх ажил дууслаа ({total_elapsed})! Хадгалсан файлууд: {', '.join(summary_files)}")
                self.log(f"📂 Хавтас: {ep_dir}")
                self._handle_task_finished(
                    title="MYTOON Studio — Таталт дууслаа",
                    summary=f"{final_title} ({total_elapsed}) · {files_txt}",
                    out_dir=ep_dir,
                    is_error=False,
                )
            except core.TaskCancelled:
                self._queue_update_item("single_1", status="cancelled", detail="Хэрэглэгчийн хүсэлтээр зогслоо")
                self.log("⚠️ Үйлдэл хэрэглэгчийн хүсэлтээр зогслоо.")
                self.set_progress(0.0, "Зогсоосон")
                self.set_state("cancelled")
            except Exception as e:
                diag = self._classify_error(str(e))
                self._queue_update_item("single_1", status="error", detail=f"{diag['title']} — {str(e)[:95]}")
                self.log(f"❌ Алдаа гарлаа: {e}")
                self.set_progress(0.0, diag["summary"])
                self._show_error_banner(str(e), allow_refresh=(not is_local_file))
                self.set_state("error")
                self._handle_task_finished(
                    title="MYTOON Studio — Алдаа",
                    summary=f"{q_title}: {diag['title']}",
                    out_dir=None,
                    is_error=True,
                )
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
