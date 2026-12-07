"""
MYTOON Studio — Standalone Windows Setup Installer GUI
Pure stdlib tkinter installer that unpacks the bundled MYTOON-Studio payload,
creates Desktop & Start Menu shortcuts, and launches MYTOON-Studio.exe.
"""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import zipfile

try:
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("mytoon.studio.installer.v2")
except Exception:
    pass

APP_NAME = "MYTOON Studio"
EXE_NAME = "MYTOON-Studio.exe"
PAYLOAD_ZIP_NAME = "MYTOON-Studio-Windows.zip"
PAYLOAD_ROOT_PREFIX = "MYTOON-Studio/"


def resource_path(rel: str) -> str:
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, rel)


def default_install_dir() -> str:
    local_app = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(local_app, "MYTOON-Studio")


def locate_payload_zip() -> str:
    candidates = [
        resource_path(PAYLOAD_ZIP_NAME),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "dist", PAYLOAD_ZIP_NAME),
    ]
    for c in candidates:
        if os.path.isfile(c):
            return c
    raise FileNotFoundError(f"Суулгах багц ({PAYLOAD_ZIP_NAME}) олдсонгүй.")


def create_windows_shortcut(lnk_path: str, target_exe: str, work_dir: str, description: str = "") -> None:
    os.makedirs(os.path.dirname(lnk_path), exist_ok=True)
    def _ps_esc(s: str) -> str:
        return s.replace("'", "''")

    ps_script = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$sc = $ws.CreateShortcut('{_ps_esc(lnk_path)}'); "
        f"$sc.TargetPath = '{_ps_esc(target_exe)}'; "
        f"$sc.WorkingDirectory = '{_ps_esc(work_dir)}'; "
        f"$sc.IconLocation = '{_ps_esc(target_exe)},0'; "
        f"$sc.Description = '{_ps_esc(description)}'; "
        "$sc.Save()"
    )
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
    )


def extract_payload(
    zip_path: str,
    install_dir: str,
    progress_cb=None,
) -> str:
    install_dir = os.path.abspath(install_dir)
    os.makedirs(install_dir, exist_ok=True)

    old_exe = os.path.join(install_dir, EXE_NAME)
    if os.path.isfile(old_exe):
        try:
            os.remove(old_exe)
        except PermissionError as exc:
            raise PermissionError(
                "MYTOON-Studio.exe одоо ажиллаж байна. Эхлээд нээлттэй байгаа програмыг хаагаад дахин оролдоно уу."
            ) from exc

    # Clean previous binaries/runtime safely while keeping any user files intact
    for sub in ("_internal", "tools", "chrome_extension"):
        sub_path = os.path.join(install_dir, sub)
        if os.path.isdir(sub_path):
            try:
                shutil.rmtree(sub_path)
            except PermissionError as exc:
                raise PermissionError(
                    "MYTOON-Studio одоо ажиллаж байна. Эхлээд нээлттэй байгаа програмыг хаагаад дахин оролдоно уу."
                ) from exc

    with zipfile.ZipFile(zip_path, "r") as zf:
        members = [m for m in zf.infolist() if not m.is_dir()]
        total = max(1, len(members))
        for idx, info in enumerate(members, start=1):
            arc = info.filename.replace("\\", "/")
            if arc.startswith(PAYLOAD_ROOT_PREFIX):
                rel = arc[len(PAYLOAD_ROOT_PREFIX):]
            else:
                rel = arc
            rel = rel.lstrip("/")
            if not rel:
                continue
            dst = os.path.abspath(os.path.join(install_dir, rel))
            if os.path.commonpath([install_dir, dst]) != install_dir:
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with zf.open(info, "r") as src, open(dst, "wb") as out:
                shutil.copyfileobj(src, out, length=262144)
            if progress_cb and (idx == 1 or idx % 25 == 0 or idx == total):
                progress_cb(idx, total)

    installed_exe = os.path.join(install_dir, EXE_NAME)
    if not os.path.isfile(installed_exe):
        raise RuntimeError(f"Суулгасны дараа {EXE_NAME} олдсонгүй.")
    return installed_exe


class InstallerApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("MYTOON Studio — Суулгагч")
        w, h = 580, 445
        self.resizable(False, False)
        self.configure(bg="#080A0F")

        self.update_idletasks()
        sx = self.winfo_screenwidth()
        sy = self.winfo_screenheight()
        self.geometry(f"{w}x{h}+{(sx - w) // 2}+{(sy - h) // 2}")

        try:
            ico = resource_path("logo.ico")
            if os.path.isfile(ico):
                self.iconbitmap(ico)
        except Exception:
            pass

        self.installing = False
        self.installed_exe = ""

        # Styling ttk Progressbar
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure(
            "Mytoon.Horizontal.TProgressbar",
            troughcolor="#161A26",
            bordercolor="#222736",
            background="#E61919",
            lightcolor="#E61919",
            darkcolor="#B91C1C",
            thickness=14,
        )

        # Header
        hdr = tk.Frame(self, bg="#0D1017", height=94)
        hdr.pack(fill="x")
        hdr.pack_propagate(False)
        tk.Frame(hdr, bg="#E61919", height=3).pack(fill="x", side="top")

        title_wrap = tk.Frame(hdr, bg="#0D1017")
        title_wrap.pack(fill="both", expand=True, padx=26, pady=16)

        tk.Label(
            title_wrap,
            text="MYTOON STUDIO",
            font=("Segoe UI", 20, "bold"),
            fg="#F8FAFC",
            bg="#0D1017",
            anchor="w",
        ).pack(anchor="w")

        tk.Label(
            title_wrap,
            text="Webtoon / Manga & Video / SRT Downloader — Бүрэн бие даасан Windows програм",
            font=("Segoe UI", 9),
            fg="#94A3B8",
            bg="#0D1017",
            anchor="w",
        ).pack(anchor="w", pady=(3, 0))

        # Body Card
        body = tk.Frame(self, bg="#080A0F")
        body.pack(fill="both", expand=True, padx=26, pady=18)

        # Info box
        info_card = tk.Frame(body, bg="#111520", highlightbackground="#222736", highlightthickness=1)
        info_card.pack(fill="x", pady=(0, 14))
        tk.Label(
            info_card,
            text=(
                "✓  Python, FFmpeg, yt-dlp бүгд дотор нь багтсан (нэмэлт програм суулгахгүй)\n"
                "✓  Webtoon татах + Видео & EN/JA SRT бөөнөөр татах 2 горим нэг цонхонд\n"
                "✓  Админ эрх шаардахгүй — таны сонгосон хавтсанд цэвэрхэн суулгана"
            ),
            font=("Segoe UI", 9),
            fg="#CBD5E1",
            bg="#111520",
            justify="left",
            anchor="w",
        ).pack(fill="x", padx=14, pady=10)

        # Install directory picker
        tk.Label(
            body,
            text="Суулгах хавтас:",
            font=("Segoe UI", 9, "bold"),
            fg="#E2E8F0",
            bg="#080A0F",
            anchor="w",
        ).pack(anchor="w")

        dir_row = tk.Frame(body, bg="#080A0F")
        dir_row.pack(fill="x", pady=(5, 12))

        self.dir_var = tk.StringVar(value=default_install_dir())
        self.dir_entry = tk.Entry(
            dir_row,
            textvariable=self.dir_var,
            font=("Segoe UI", 10),
            bg="#121622",
            fg="#F1F5F9",
            insertbackground="#F1F5F9",
            relief="flat",
            highlightbackground="#2A3142",
            highlightthickness=1,
        )
        self.dir_entry.pack(side="left", fill="x", expand=True, ipady=6, padx=(0, 8))

        self.browse_btn = tk.Button(
            dir_row,
            text="Сонгох...",
            font=("Segoe UI", 9, "bold"),
            bg="#1B2130",
            fg="#F1F5F9",
            activebackground="#273045",
            activeforeground="white",
            relief="flat",
            padx=14,
            pady=6,
            cursor="hand2",
            command=self._browse_dir,
        )
        self.browse_btn.pack(side="right")

        # Options
        self.desktop_var = tk.BooleanVar(value=True)
        self.startmenu_var = tk.BooleanVar(value=True)
        self.launch_var = tk.BooleanVar(value=True)

        cb_opts = dict(
            bg="#080A0F",
            fg="#CBD5E1",
            selectcolor="#161B29",
            activebackground="#080A0F",
            activeforeground="white",
            font=("Segoe UI", 9),
            anchor="w",
        )
        self.cb_desktop = tk.Checkbutton(body, text="Desktop дээр товчлол (MYTOON Studio) үүсгэх", variable=self.desktop_var, **cb_opts)
        self.cb_desktop.pack(anchor="w")
        self.cb_start = tk.Checkbutton(body, text="Start Menu цэсэнд нэмэх", variable=self.startmenu_var, **cb_opts)
        self.cb_start.pack(anchor="w")
        self.cb_launch = tk.Checkbutton(body, text="Суулгаж дуусаад шууд нээх", variable=self.launch_var, **cb_opts)
        self.cb_launch.pack(anchor="w")

        # Progress bar + status
        self.status_var = tk.StringVar(value="Суулгахад бэлэн — доорх 'СУУЛГАХ' товчийг дарна уу.")
        tk.Label(
            body,
            textvariable=self.status_var,
            font=("Segoe UI", 9),
            fg="#94A3B8",
            bg="#080A0F",
            anchor="w",
        ).pack(fill="x", pady=(12, 5))

        self.pbar = ttk.Progressbar(
            body,
            style="Mytoon.Horizontal.TProgressbar",
            orient="horizontal",
            mode="determinate",
            maximum=100,
            value=0,
        )
        self.pbar.pack(fill="x", pady=(0, 14))

        # Action Buttons
        btn_row = tk.Frame(body, bg="#080A0F")
        btn_row.pack(fill="x")

        self.cancel_btn = tk.Button(
            btn_row,
            text="Гарах",
            font=("Segoe UI", 10),
            bg="#171B26",
            fg="#CBD5E1",
            activebackground="#23293A",
            activeforeground="white",
            relief="flat",
            width=12,
            pady=8,
            cursor="hand2",
            command=self._on_close,
        )
        self.cancel_btn.pack(side="left")

        self.install_btn = tk.Button(
            btn_row,
            text="▶   СУУЛГАХ",
            font=("Segoe UI", 10, "bold"),
            bg="#E61919",
            fg="white",
            activebackground="#B91C1C",
            activeforeground="white",
            relief="flat",
            width=18,
            pady=8,
            cursor="hand2",
            command=self._start_install,
        )
        self.install_btn.pack(side="right")

        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _browse_dir(self):
        chosen = filedialog.askdirectory(initialdir=self.dir_var.get() or default_install_dir())
        if chosen:
            if not chosen.rstrip("\\/").lower().endswith("mytoon-studio"):
                chosen = os.path.join(chosen, "MYTOON-Studio")
            self.dir_var.set(chosen)

    def _on_close(self):
        if self.installing:
            return
        self.destroy()

    def _set_controls_state(self, state: str):
        for w in (self.dir_entry, self.browse_btn, self.cb_desktop, self.cb_start, self.cb_launch, self.install_btn, self.cancel_btn):
            w.configure(state=state)

    def _start_install(self):
        if self.installing:
            return
        target_dir = self.dir_var.get().strip()
        if not target_dir:
            messagebox.showwarning("Анхаар", "Суулгах хавтасаа сонгоно уу.")
            return

        self.installing = True
        self._set_controls_state("disabled")
        self.status_var.set("Багцыг бэлдэж байна...")
        self.pbar["value"] = 2

        make_desktop = bool(self.desktop_var.get())
        make_start = bool(self.startmenu_var.get())
        auto_launch = bool(self.launch_var.get())

        def worker():
            try:
                zip_path = locate_payload_zip()

                def on_prog(cur: int, tot: int):
                    pct = min(92.0, (cur / tot) * 90.0 + 2.0)
                    self.after(
                        0,
                        lambda p=pct, c=cur, t=tot: (
                            self.pbar.configure(value=p),
                            self.status_var.set(f"Файлуудыг задалж суулгаж байна... ({c} / {t})"),
                        ),
                    )

                exe_path = extract_payload(zip_path, target_dir, progress_cb=on_prog)
                self.installed_exe = exe_path

                self.after(0, lambda: (
                    self.pbar.configure(value=95),
                    self.status_var.set("Товчлол (Shortcut) үүсгэж байна..."),
                ))

                if make_desktop:
                    desktop_dir = os.path.join(os.path.expanduser("~"), "Desktop")
                    try:
                        # Resolve actual Windows Desktop path (handles OneDrive Desktop!)
                        out = subprocess.check_output(
                            [
                                "powershell", "-NoProfile", "-Command",
                                "[Environment]::GetFolderPath('Desktop')",
                            ],
                            text=True,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        ).strip()
                        if out and os.path.isdir(out):
                            desktop_dir = out
                    except Exception:
                        pass
                    create_windows_shortcut(
                        os.path.join(desktop_dir, f"{APP_NAME}.lnk"),
                        exe_path,
                        target_dir,
                        "MYTOON Studio — Webtoon & Video/SRT Downloader",
                    )

                if make_start:
                    appdata = os.environ.get("APPDATA") or os.path.expanduser("~")
                    start_dir = os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs")
                    create_windows_shortcut(
                        os.path.join(start_dir, f"{APP_NAME}.lnk"),
                        exe_path,
                        target_dir,
                        "MYTOON Studio — Webtoon & Video/SRT Downloader",
                    )

                def on_done():
                    self.installing = False
                    self.pbar.configure(value=100)
                    self.status_var.set(f"✅ Амжилттай суулгалаа! ({target_dir})")
                    if auto_launch:
                        try:
                            subprocess.Popen([exe_path], cwd=target_dir)
                        except Exception as launch_err:
                            messagebox.showwarning("Мэдэгдэл", f"Програм суусан боловч автоматаар нээж чадсангүй:\n{launch_err}")
                        self.destroy()
                    else:
                        messagebox.showinfo(
                            "Амжилттай суулаа",
                            f"MYTOON Studio амжилттай суулаа!\n\nБайршил: {target_dir}\nDesktop дээрх MYTOON Studio дүрс дээр дарж нээнэ үү.",
                        )
                        self.destroy()

                self.after(0, on_done)
            except Exception as err:
                def on_err():
                    self.installing = False
                    self._set_controls_state("normal")
                    self.pbar.configure(value=0)
                    self.status_var.set("❌ Суулгахад алдаа гарлаа.")
                    messagebox.showerror("Суулгалтын алдаа", str(err))

                self.after(0, on_err)

        threading.Thread(target=worker, daemon=True).start()


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--silent-install":
        target_dir = sys.argv[2]
        zip_path = locate_payload_zip()
        exe_path = extract_payload(zip_path, target_dir)
        print(f"SILENT_INSTALL_OK: {exe_path}")
        return
    app = InstallerApp()
    app.mainloop()


if __name__ == "__main__":
    main()
