"""
MYTOON Studio — Unified Launcher (Webtoon Downloader + Video & SRT Studio)
Opens a clean 2-choice welcome screen on launch and supports instant switching back to the menu.
"""

from __future__ import annotations

import ctypes
import multiprocessing
import os
import sys
from typing import Optional

if __name__ == "__main__":
    multiprocessing.freeze_support()
    if len(sys.argv) >= 2 and sys.argv[1] == "--ytdlp":
        import yt_dlp

        if sys.stdout is None:
            sys.stdout = open(os.devnull, "w", encoding="utf-8", errors="ignore")
        if sys.stderr is None:
            sys.stderr = open(os.devnull, "w", encoding="utf-8", errors="ignore")
        try:
            rc = yt_dlp.main(sys.argv[2:])
            sys.exit(int(rc) if isinstance(rc, int) else 0)
        except SystemExit as exc:
            sys.exit(exc.code)

import customtkinter as ctk
from PIL import Image, ImageTk

APP_USER_MODEL_ID = "MYTOON.Studio.App"

try:
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
except Exception:
    pass

ctk.set_appearance_mode("Dark")
ctk.set_default_color_theme("blue")


def resource_path(relative_path: str) -> str:
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, relative_path)


def _resolve_relaunch_target(ico_path: str) -> tuple[str, str]:
    """Return (relaunch_cmd, relaunch_icon_res) so pinning to the Windows Taskbar pins MYTOON Studio with its icon."""
    if getattr(sys, "frozen", False):
        exe_p = os.path.abspath(sys.executable)
        return f'"{exe_p}"', f"{exe_p},0"
    app_dir = os.path.dirname(os.path.abspath(__file__))
    launcher_exe = os.path.join(app_dir, "MYTOON-Studio.exe")
    if os.path.isfile(launcher_exe):
        return f'"{launcher_exe}"', f"{launcher_exe},0"
    py_exe = os.path.abspath(sys.executable)
    pyw_cand = os.path.join(os.path.dirname(py_exe), "pythonw.exe")
    if os.path.isfile(pyw_cand):
        py_exe = pyw_cand
    entry_py = os.path.abspath(__file__)
    icon_res = f"{os.path.abspath(ico_path)},0" if ico_path and os.path.isfile(ico_path) else f"{py_exe},0"
    return f'"{py_exe}" "{entry_py}"', icon_res


def _set_hwnd_taskbar_properties(hwnd: int, app_id: str, relaunch_cmd: str, display_name: str, icon_res: str) -> bool:
    """Stamp AppUserModel.ID + Relaunch* onto a top-level HWND via SHGetPropertyStoreForWindow."""
    if os.name != "nt" or not hwnd:
        return False
    try:
        from ctypes import POINTER, Structure, byref, c_ubyte, c_uint64, c_ulong, c_ushort, c_void_p, c_wchar_p, cast

        class GUID(Structure):
            _fields_ = [
                ("Data1", c_ulong),
                ("Data2", c_ushort),
                ("Data3", c_ushort),
                ("Data4", c_ubyte * 8),
            ]

        class PROPERTYKEY(Structure):
            _fields_ = [("fmtid", GUID), ("pid", c_ulong)]

        class PROPVARIANT(Structure):
            _fields_ = [
                ("vt", c_ushort),
                ("wReserved1", c_ushort),
                ("wReserved2", c_ushort),
                ("wReserved3", c_ushort),
                ("pwszVal", c_wchar_p),
                ("pad", c_uint64),
            ]

        def _make_guid(d1: int, d2: int, d3: int, d4: tuple[int, ...]) -> GUID:
            return GUID(d1, d2, d3, (c_ubyte * 8)(*d4))

        # IID_IPropertyStore = {886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99}
        iid_propstore = _make_guid(0x886D8EEB, 0x8CF2, 0x4446, (0x8D, 0x02, 0xCD, 0xBA, 0x1D, 0xBD, 0xCF, 0x99))
        # System.AppUserModel.* = {9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3}
        fmtid_aumid = _make_guid(0x9F4C2855, 0x9F79, 0x4B39, (0xA8, 0xD0, 0xE1, 0xD4, 0x2D, 0xE1, 0xD5, 0xF3))

        shell32 = ctypes.windll.shell32
        shell32.SHGetPropertyStoreForWindow.argtypes = [c_void_p, POINTER(GUID), POINTER(c_void_p)]
        shell32.SHGetPropertyStoreForWindow.restype = ctypes.c_long

        pstore = c_void_p()
        hr = shell32.SHGetPropertyStoreForWindow(c_void_p(hwnd), byref(iid_propstore), byref(pstore))
        if hr != 0 or not pstore.value:
            return False

        vtable = cast(cast(pstore, POINTER(c_void_p)).contents, POINTER(c_void_p))
        ReleaseFn = ctypes.WINFUNCTYPE(c_ulong, c_void_p)
        SetValueFn = ctypes.WINFUNCTYPE(ctypes.c_long, c_void_p, POINTER(PROPERTYKEY), POINTER(PROPVARIANT))
        CommitFn = ctypes.WINFUNCTYPE(ctypes.c_long, c_void_p)

        fn_release = ReleaseFn(vtable[2])
        fn_set_value = SetValueFn(vtable[6])
        fn_commit = CommitFn(vtable[7])

        VT_LPWSTR = 31
        try:
            for pid, val in (
                (5, app_id),        # PKEY_AppUserModel_ID
                (2, relaunch_cmd),  # PKEY_AppUserModel_RelaunchCommand
                (4, display_name),  # PKEY_AppUserModel_RelaunchDisplayNameResource
                (3, icon_res),      # PKEY_AppUserModel_RelaunchIconResource
            ):
                if not val:
                    continue
                pk = PROPERTYKEY(fmtid_aumid, pid)
                pv = PROPVARIANT(VT_LPWSTR, 0, 0, 0, val, 0)
                fn_set_value(pstore, byref(pk), byref(pv))
            fn_commit(pstore)
        finally:
            fn_release(pstore)
        return True
    except Exception:
        return False


def apply_windows_app_identity(window, ico_path: Optional[str] = None, png_path: Optional[str] = None) -> None:
    """Apply crisp multi-size window icon AND Windows Taskbar pinning identity (prevents Python icon on pin)."""
    ico = ico_path if (ico_path and os.path.isfile(ico_path)) else resource_path("logo.ico")
    png = png_path if (png_path and os.path.isfile(png_path)) else resource_path("logo.png")

    # 1. Immediate Tk iconbitmap (also marks _iconbitmap_method_called so CustomTkinter won't overwrite it at 200ms!)
    try:
        if ico and os.path.isfile(ico):
            window.iconbitmap(ico)
            setattr(window, "_iconbitmap_method_called", True)
    except Exception:
        pass

    # 2. High-res iconphoto for Alt+Tab & DPI scaling
    try:
        if png and os.path.isfile(png):
            im = Image.open(png).convert("RGBA")
            im_big = im.resize((64, 64), Image.LANCZOS)
            photo = ImageTk.PhotoImage(im_big)
            window._tk_icon_photo = photo
            window.iconphoto(True, photo)
    except Exception:
        pass

    # 3. Apply Win32 WM_SETICON (ICON_BIG + ICON_SMALL) & Taskbar IPropertyStore after window realizes
    def _apply_native():
        try:
            if getattr(window, "_closing", False) or not window.winfo_exists():
                return
            if ico and os.path.isfile(ico):
                try:
                    window.iconbitmap(ico)
                except Exception:
                    pass
            if os.name != "nt":
                return
            user32 = ctypes.windll.user32
            user32.GetParent.argtypes = [ctypes.c_void_p]
            user32.GetParent.restype = ctypes.c_void_p
            raw_id = window.winfo_id()
            hwnd = user32.GetParent(raw_id) or raw_id
            if not hwnd:
                return
            if ico and os.path.isfile(ico):
                IMAGE_ICON = 1
                LR_LOADFROMFILE = 0x0010
                WM_SETICON = 0x0080
                user32.LoadImageW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
                user32.LoadImageW.restype = ctypes.c_void_p
                user32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_void_p]
                user32.SendMessageW.restype = ctypes.c_void_p
                h_sm = user32.LoadImageW(None, os.path.abspath(ico), IMAGE_ICON, 16, 16, LR_LOADFROMFILE)
                h_lg = user32.LoadImageW(None, os.path.abspath(ico), IMAGE_ICON, 48, 48, LR_LOADFROMFILE)
                if h_sm:
                    user32.SendMessageW(hwnd, WM_SETICON, 0, h_sm)
                if h_lg:
                    user32.SendMessageW(hwnd, WM_SETICON, 1, h_lg)
                window._win32_hicons = (h_sm, h_lg)
            relaunch_cmd, icon_res = _resolve_relaunch_target(ico)
            _set_hwnd_taskbar_properties(hwnd, APP_USER_MODEL_ID, relaunch_cmd, "MYTOON Studio", icon_res)
        except Exception:
            pass

    try:
        aid = window.after(260, _apply_native)
        after_ids = getattr(window, "_after_ids", None)
        if isinstance(after_ids, list):
            after_ids.append(aid)
    except Exception:
        pass


class StudioLauncher(ctk.CTk):
    """Two-choice welcome screen: Webtoon Downloader OR Video & SRT Downloader."""

    def __init__(self):
        super().__init__()
        self.selected_mode: Optional[str] = None
        self._after_ids: list[str] = []

        self.title("MYTOON Studio — Webtoon & Video Downloader")
        win_w, win_h = 940, 590
        self.minsize(820, 520)
        self.configure(fg_color="#06070A")

        # Center window cleanly on screen
        self.update_idletasks()
        sw = self.winfo_screenwidth()
        sh = self.winfo_screenheight()
        pos_x = max(20, (sw - win_w) // 2)
        pos_y = max(20, (sh - win_h) // 2)
        self.geometry(f"{win_w}x{win_h}+{pos_x}+{pos_y}")

        # Design tokens matching MYTOON Pro Studio Dark
        self.BG_ROOT = "#06070A"
        self.BG_CARD = "#0E1118"
        self.BG_CARD_HOVER = "#131722"
        self.SURFACE = "#171B26"
        self.BORDER = "#222736"
        self.CRIMSON = "#E61919"
        self.CRIMSON_DARK = "#B91C1C"
        self.BLUE = "#2563EB"
        self.BLUE_DARK = "#1D4ED8"
        self.TEXT_MAIN = "#F8FAFC"
        self.TEXT_MUTED = "#94A3B8"

        self._logo_ctk = None
        self._load_icon()
        self._build_ui()

        self.bind("1", lambda _e: self._choose("webtoon"))
        self.bind("2", lambda _e: self._choose("video"))
        self.bind("<Escape>", lambda _e: self._close_app())
        self.protocol("WM_DELETE_WINDOW", self._close_app)

    def _load_icon(self):
        apply_windows_app_identity(self, ico_path=resource_path("logo.ico"), png_path=resource_path("logo.png"))

    def _build_ui(self):
        root = ctk.CTkFrame(self, fg_color="transparent")
        root.pack(fill="both", expand=True, padx=36, pady=(28, 22))
        root.grid_columnconfigure(0, weight=1)
        root.grid_rowconfigure(1, weight=1)

        # --- Top Brand Header ---
        header = ctk.CTkFrame(root, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", pady=(0, 22))

        brand_row = ctk.CTkFrame(header, fg_color="transparent")
        brand_row.pack(anchor="center")

        try:
            logo_path = resource_path("logo.png")
            if os.path.exists(logo_path):
                img = Image.open(logo_path)
                self._logo_ctk = ctk.CTkImage(light_image=img, dark_image=img, size=(78, 48))
                ctk.CTkLabel(brand_row, image=self._logo_ctk, text="").pack(side="left", padx=(0, 14))
        except Exception:
            pass

        title_col = ctk.CTkFrame(brand_row, fg_color="transparent")
        title_col.pack(side="left")

        t_line = ctk.CTkFrame(title_col, fg_color="transparent")
        t_line.pack(anchor="w")

        ctk.CTkLabel(
            t_line, text="MYTOON STUDIO",
            font=ctk.CTkFont(family="Segoe UI", size=28, weight="bold"),
            text_color=self.TEXT_MAIN,
        ).pack(side="left")

        ctk.CTkLabel(
            t_line, text="ALL-IN-ONE", height=24, corner_radius=12, padx=10,
            fg_color="#2E1015", text_color="#FB7185",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"),
        ).pack(side="left", padx=(12, 0), pady=(4, 0))

        ctk.CTkLabel(
            title_col,
            text="Татах төрлөө сонгоод орно уу — Webtoon / Manga эсвэл Видео & SRT",
            font=ctk.CTkFont(family="Segoe UI", size=13),
            text_color=self.TEXT_MUTED,
        ).pack(anchor="w", pady=(2, 0))

        # --- Center 2-Choice Cards ---
        cards = ctk.CTkFrame(root, fg_color="transparent")
        cards.grid(row=1, column=0, sticky="nsew")
        cards.grid_columnconfigure(0, weight=1, uniform="choice")
        cards.grid_columnconfigure(1, weight=1, uniform="choice")
        cards.grid_rowconfigure(0, weight=1)

        self.webtoon_card, self.webtoon_btn = self._build_choice_card(
            parent=cards,
            col=0,
            padx=(0, 14),
            accent=self.CRIMSON,
            accent_hover=self.CRIMSON_DARK,
            badge_bg="#2E1015",
            badge_fg="#FB7185",
            badge_text="📚  WEBTOON & MANGA",
            title="Webtoon татах",
            desc="Webtoon, Manhwa, Manga бүлгүүдийг өндөр чанартай зураг, PDF болон CBZ болгон бөөнөөр нь татах.",
            bullets=(
                "mytoon.site, Webtoons, Manga.mn болон бусад сайтууд",
                "Бүлэг сонгон бөөнөөр татах + тасалдсаныг үргэлжлүүлэх",
                "Зураг / PDF / CBZ гаралт + цуврал бүр тусдаа хавтас",
            ),
            btn_text="▶   WEBTOON ТАТАХ",
            mode_key="webtoon",
        )

        self.video_card, self.video_btn = self._build_choice_card(
            parent=cards,
            col=1,
            padx=(14, 0),
            accent=self.BLUE,
            accent_hover=self.BLUE_DARK,
            badge_bg="#172554",
            badge_fg="#60A5FA",
            badge_text="🎬  VIDEO & SRT STUDIO",
            title="Видео татах",
            desc="Цувралын бүх анги эсвэл ганц видеог дуутай MP4 болон Англи / Япон хадмал (.srt)-тай цэгцтэй хавтаст татах.",
            bullets=(
                "Chrome нэвтрэлт + шууд линк / табаас авах",
                "1080p MP4 + тусдаа аудио нэгтгэлт + EN / JA SRT",
                "Бүх анги бөөнөөр татах + анги бүр тусдаа хавтас",
            ),
            btn_text="▶   ВИДЕО ТАТАХ",
            mode_key="video",
        )

        # --- Footer Hint ---
        footer = ctk.CTkLabel(
            root,
            text="Хурдан товч:   [1] Webtoon татах    •    [2] Видео татах    •    [Esc] Гарах",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color="#64748B",
        )
        footer.grid(row=2, column=0, pady=(18, 0))

    def _build_choice_card(
        self,
        *,
        parent,
        col: int,
        padx: tuple[int, int],
        accent: str,
        accent_hover: str,
        badge_bg: str,
        badge_fg: str,
        badge_text: str,
        title: str,
        desc: str,
        bullets: tuple[str, ...],
        btn_text: str,
        mode_key: str,
    ):
        card = ctk.CTkFrame(
            parent,
            corner_radius=18,
            fg_color=self.BG_CARD,
            border_width=1,
            border_color=self.BORDER,
            cursor="hand2",
        )
        card.grid(row=0, column=col, padx=padx, sticky="nsew")
        card.grid_columnconfigure(0, weight=1)
        card.grid_rowconfigure(4, weight=1)

        # Top colored accent bar
        ctk.CTkFrame(card, height=5, corner_radius=3, fg_color=accent).grid(
            row=0, column=0, sticky="ew", padx=20, pady=(16, 14)
        )

        # Category badge
        badge = ctk.CTkLabel(
            card, text=badge_text, height=28, corner_radius=14, padx=12,
            fg_color=badge_bg, text_color=badge_fg,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
        )
        badge.grid(row=1, column=0, padx=24, pady=(0, 12), sticky="w")

        # Main Card Title
        lbl_title = ctk.CTkLabel(
            card, text=title, anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=24, weight="bold"),
            text_color=self.TEXT_MAIN,
        )
        lbl_title.grid(row=2, column=0, padx=24, pady=(0, 8), sticky="ew")

        # Description
        lbl_desc = ctk.CTkLabel(
            card, text=desc, anchor="w", justify="left", wraplength=360,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=self.TEXT_MUTED,
        )
        lbl_desc.grid(row=3, column=0, padx=24, pady=(0, 14), sticky="ew")

        # Feature bullets panel
        feat_box = ctk.CTkFrame(card, fg_color="#090B10", corner_radius=12, border_width=1, border_color="#1A1F2E")
        feat_box.grid(row=4, column=0, padx=24, pady=(0, 18), sticky="nsew")
        feat_box.grid_columnconfigure(0, weight=1)

        for idx, btxt in enumerate(bullets):
            ctk.CTkLabel(
                feat_box,
                text=f"✓   {btxt}",
                anchor="w",
                justify="left",
                wraplength=330,
                font=ctk.CTkFont(family="Segoe UI", size=11),
                text_color="#CBD5E1",
            ).grid(
                row=idx,
                column=0,
                padx=14,
                pady=(12 if idx == 0 else 5, 12 if idx == len(bullets) - 1 else 5),
                sticky="w",
            )

        # Primary Launch Button
        btn = ctk.CTkButton(
            card,
            text=btn_text,
            height=46,
            corner_radius=11,
            fg_color=accent,
            hover_color=accent_hover,
            font=ctk.CTkFont(family="Segoe UI", size=14, weight="bold"),
            text_color="white",
            command=lambda m=mode_key: self._choose(m),
        )
        btn.grid(row=5, column=0, padx=24, pady=(0, 22), sticky="ew")

        # Subtle hover highlight + click anywhere on card
        def _on_enter(_e):
            try:
                card.configure(fg_color=self.BG_CARD_HOVER, border_color=accent)
            except Exception:
                pass

        def _on_leave(_e):
            try:
                card.configure(fg_color=self.BG_CARD, border_color=self.BORDER)
            except Exception:
                pass

        for widget in (card, badge, lbl_title, lbl_desc, feat_box):
            widget.bind("<Enter>", _on_enter)
            widget.bind("<Leave>", _on_leave)
            widget.bind("<Button-1>", lambda _e, m=mode_key: self._choose(m))

        return card, btn

    def _cancel_timers(self):
        for aid in self._after_ids:
            try:
                self.after_cancel(aid)
            except Exception:
                pass
        self._after_ids.clear()
        try:
            for aid in self.tk.splitlist(self.tk.call("after", "info")):
                try:
                    self.tk.call("after", "cancel", aid)
                except Exception:
                    pass
        except Exception:
            pass

    def _choose(self, mode: str):
        self.selected_mode = mode
        self._cancel_timers()
        self.destroy()

    def _close_app(self):
        self.selected_mode = None
        self._cancel_timers()
        self.destroy()


def run_studio(initial_mode: Optional[str] = None) -> None:
    """
    Launch MYTOON Studio starting at the 2-choice welcome screen (or a requested mode),
    allowing seamless switching back and forth between Webtoon and Video modes.
    """
    base_dir = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
    try:
        os.chdir(base_dir)
    except Exception:
        pass
    if base_dir not in sys.path:
        sys.path.insert(0, base_dir)

    next_mode: Optional[str] = initial_mode or "home"
    while next_mode:
        if next_mode == "home":
            launcher = StudioLauncher()
            launcher.mainloop()
            next_mode = launcher.selected_mode
        elif next_mode == "webtoon":
            import gui_downloader

            app = gui_downloader.WebtoonDownloaderGUI(allow_home=True)
            app.mainloop()
            next_mode = "home" if getattr(app, "return_to_home", False) else None
        elif next_mode == "video":
            import video_downloader

            app = video_downloader.VideoDownloaderGUI(allow_home=True)
            app.mainloop()
            next_mode = "home" if getattr(app, "return_to_home", False) else None
        else:
            break


if __name__ == "__main__":
    arg_mode = None
    if "--webtoon" in sys.argv:
        arg_mode = "webtoon"
    elif "--video" in sys.argv:
        arg_mode = "video"
    run_studio(initial_mode=arg_mode)
