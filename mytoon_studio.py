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
from PIL import Image

try:
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("mytoon.studio.unified.v2")
except Exception:
    pass

ctk.set_appearance_mode("Dark")
ctk.set_default_color_theme("blue")


def resource_path(relative_path: str) -> str:
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, relative_path)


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
        try:
            ico_path = resource_path("logo.ico")
            if os.path.exists(ico_path):
                aid = self.after(120, lambda p=ico_path: self.iconbitmap(p) if self.winfo_exists() and os.path.exists(p) else None)
                self._after_ids.append(aid)
        except Exception:
            pass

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
