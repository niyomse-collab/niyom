from __future__ import annotations

import os
import base64
import io
import queue
import threading
import time
import tempfile
import subprocess
from dataclasses import fields, replace
from pathlib import Path
import sys
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageOps, ImageTk, ImageChops, ImageCms
import numpy as np

from .niyomsil_core_adapter import NiyomSilpCoreAdapter
from .processing import print_pixels
from .v21_graphics_ai import V21Settings as EnhanceSettings
from .v21_preview import render_finishing_preview
from .large_image import image_size, needs_streaming, output_size_summary, parse_scale, preview_source, thumbnail
from .v2_output import output_folder as v2_output_folder, output_path as v2_output_path
from .preview_viewport import PreviewViewport
from .face_module.detection import FaceDetector
from .face_module.selection import choose_faces
from .effect_region_selection import select_effect_regions
from .v211_ui_status import four_engine_preview_allowed, four_engine_preview_caption, four_engine_ui_status
from .v211_cuda_compat import format_cuda_driver_status, probe_cuda_12_8_driver_compatibility

APP_NAME = "NiyomSilp Design"
from .v21_brand import release_label
APP_VERSION = release_label("v2")
BRAND_THAI = "นิยมศิลป์ดีไซน์"
BRAND_EN = "NIYOMSIL DESIGN"
IMAGE_TYPES = [("Image files", "*.png;*.jpg;*.jpeg;*.bmp;*.tif;*.tiff;*.webp"), ("All files", "*.*")]


def resource_root() -> Path:
    # PyInstaller extracts bundled data under _MEIPASS in onedir/onefile builds.
    if hasattr(sys, "_MEIPASS"):
        return Path(getattr(sys, "_MEIPASS"))
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"{APP_NAME} {APP_VERSION}")
        self.geometry("1600x920")
        self.minsize(1180, 720)

        self.pipeline = NiyomSilpCoreAdapter()
        self._face_detector = FaceDetector()
        self._face_reviews = {}
        # Per-file, source-normalized ROIs copied from V2 during optional fusion.
        # This is a pixel-protection mask only; no text is read or reconstructed.
        self._effect_reviews = {}
        self._face_scanning = set()
        self._resume_after_faces = False
        self.files: list[Path] = []
        self.current_index: int | None = None
        self.original_ratio = 1.0
        self._syncing_size = False
        self._stop = threading.Event()
        self._events: queue.Queue = queue.Queue()

        # One scheduler owns all full-resolution ARM/Core jobs.  The UI may add
        # files at any time, but we never start a second competing CUDA worker.
        # This prevents duplicated jobs, shared progress corruption and VRAM
        # contention when Process is pressed again while another file is active.
        self._job_queue: queue.Queue = queue.Queue()
        self._queue_lock = threading.Lock()
        self._processing_thread: threading.Thread | None = None
        self._worker_generation = 0
        self._queued_indices: set[int] = set()
        self._reserved_output_paths: set[Path] = set()
        self._completed_indices: set[int] = set()
        # This completion set is valid only for its exact UI/export settings.
        # Otherwise moving a slider and pressing Process silently skips the file.
        self._completed_signature = None
        self._active_index: int | None = None
        self._active_settings: EnhanceSettings | None = None
        self._v211_setup_prompted = False
        self._v211_setup_running = False
        self._v211_setup_thread: threading.Thread | None = None

        self.viewport = PreviewViewport()
        self._preview_cache = {}
        self._drag_start = None
        self._preview_job = None
        self._preview_generation = 0
        self._photo_left = None
        self._photo_right = None
        self._last_result: Path | None = None
        self._brand_logo_photo = None
        self._app_started_at = time.monotonic()
        self._processing_started_at = None
        self.hardware_info = self._detect_hardware()

        self.configure(bg="#080B0F")
        self._build_style()
        self._build_ui()
        self._enable_drag_drop()
        self.after(80, self._drain_events)
        self.after(1000, self._tick_elapsed)
        self._set_status("พร้อมใช้งาน")
        self._start_cuda_driver_compatibility_probe()
        # Ask once on first launch only when no verified manifest or prior decline exists.
        self.after(600, self._offer_v211_four_ai_setup)
    def _pick_ui_font(self) -> str:
        """Choose a Thai-friendly Windows UI font and avoid italic fallback."""
        try:
            available = {name.lower(): name for name in tkfont.families(self)}
        except tk.TclError:
            available = {}
        for wanted in ("Tahoma", "Leelawadee UI", "Segoe UI", "Arial"):
            if wanted.lower() in available:
                return available[wanted.lower()]
        return "TkDefaultFont"

    def _load_brand_logo(self, max_size: tuple[int, int] = (150, 86)):
        try:
            p = resource_root() / "assets" / "logo.b64"
            raw = base64.b64decode(p.read_text(encoding="utf-8").strip())
            im = Image.open(io.BytesIO(raw)).convert("RGBA")

            # Remove only the white background connected to the outer edges.
            # This keeps intentional white details inside the Niyomsil logo.
            from PIL import ImageDraw, ImageFilter
            rgb_im = im.convert("RGB")
            mask = Image.new("L", im.size, 0)
            src = rgb_im.load()
            mp = mask.load()
            for yy in range(im.height):
                for xx in range(im.width):
                    r, g, b = src[xx, yy]
                    if min(r, g, b) >= 238 and max(r, g, b) - min(r, g, b) <= 18:
                        mp[xx, yy] = 255
            for seed in ((0, 0), (im.width - 1, 0), (0, im.height - 1), (im.width - 1, im.height - 1)):
                try:
                    if mask.getpixel(seed) == 255:
                        ImageDraw.floodfill(mask, seed, 128, thresh=0)
                except Exception:
                    pass
            bg = mask.point(lambda v: 255 if v == 128 else 0).filter(ImageFilter.GaussianBlur(0.7))
            im.putalpha(ImageChops.subtract(im.getchannel("A"), bg))
            bbox = im.getchannel("A").getbbox()
            if bbox:
                im = im.crop(bbox)
            im.thumbnail(max_size, Image.Resampling.LANCZOS)
            return ImageTk.PhotoImage(im)
        except Exception:
            return None

    def _find_installed_icc_profiles(self) -> dict[str, str]:
        profiles: dict[str, str] = {}
        if os.name == "nt":
            windows = Path(os.environ.get("WINDIR", r"C:\Windows"))
            color_dir = windows / "System32" / "spool" / "drivers" / "color"
            if color_dir.exists():
                for p in sorted(list(color_dir.glob("*.icc")) + list(color_dir.glob("*.icm"))):
                    try:
                        opened = ImageCms.getOpenProfile(str(p))
                        color_space = str(getattr(opened.profile, "xcolor_space", "")).upper()
                        if "CMYK" in color_space:
                            profiles[p.name] = str(p)
                    except Exception:
                        continue
        return profiles

    def _choose_icc_profile(self):
        p = filedialog.askopenfilename(
            title="เลือก ICC / ICM Profile สำหรับ CMYK",
            filetypes=[
                ("ICC/ICM profile", "*.icc;*.icm"),
                ("ICC profile", "*.icc"),
                ("ICM profile", "*.icm"),
                ("All files", "*.*"),
            ],
        )
        if p:
            self.icc_profile_path_var.set(p)
            self.icc_profile_name_var.set(Path(p).name)
            self._settings_changed(schedule_preview=False)

    def _installed_icc_selected(self, _event=None):
        name = self.icc_profile_name_var.get()
        path = self._installed_icc_profiles.get(name)
        if path:
            self.icc_profile_path_var.set(path)
            self._settings_changed(schedule_preview=False)

    def _color_mode_changed(self, _event=None):
        self._settings_changed(schedule_preview=False)

    def _detect_hardware(self) -> dict[str, str]:
        info = {
            "gpu": "CPU",
            "vram": "—",
            "engine": "NiyomSilp Design Engine",
            "device": "AUTO",
        }
        try:
            selected = self.pipeline.default_device()
            info["gpu"] = selected.name
            info["device"] = f"{selected.backend} (Auto)"
            if getattr(selected, "memory_mb", None):
                info["vram"] = f"{selected.memory_mb / 1024:.1f} GB"
        except Exception:
            pass
        return info

    def _start_cuda_driver_compatibility_probe(self):
        """Show a non-blocking CUDA 12.8 driver hint; never gate native Vulkan engines."""
        if os.name != "nt":
            return

        def worker():
            try:
                report = probe_cuda_12_8_driver_compatibility()
            except Exception:
                report = {"status": "driver_probe_failed", "driver_version": None}
            self._events.put(("cuda_compatibility", report))

        self._cuda_compatibility_thread = threading.Thread(
            target=worker,
            name="NiyomSilpCudaDriverCompatibility",
            daemon=True,
        )
        self._cuda_compatibility_thread.start()

    def _tick_elapsed(self):
        try:
            start = self._processing_started_at or self._app_started_at
            elapsed = max(0, int(time.monotonic() - start))
            h, rem = divmod(elapsed, 3600)
            m, s = divmod(rem, 60)
            if hasattr(self, "elapsed_var"):
                self.elapsed_var.set(f"{h:02d}:{m:02d}:{s:02d}")
        finally:
            self.after(1000, self._tick_elapsed)

    def _section(self, parent, number: str, title: str):
        shell = tk.Frame(parent, bg="#111820", bd=1, relief="solid", highlightthickness=0)
        shell.pack(fill="x", pady=(0, 8), padx=2)
        head = tk.Frame(shell, bg="#D71920", height=31)
        head.pack(fill="x")
        head.pack_propagate(False)
        tk.Label(
            head,
            text=f"{number}. {title}",
            bg="#D71920",
            fg="white",
            font=(self.ui_font_family, 10, "bold"),
            anchor="w",
            padx=10,
        ).pack(fill="both", expand=True)
        body = tk.Frame(shell, bg="#111820", padx=9, pady=8)
        body.pack(fill="x")
        return body

    def _top_action(self, parent, title: str, subtitle: str, command, accent="#D71920"):
        box = tk.Frame(parent, bg="#0D1319", bd=1, relief="solid", highlightthickness=1, highlightbackground=accent)
        box.pack(side="left", padx=4, pady=8)
        btn = tk.Button(
            box,
            text=title,
            command=command,
            bg="#0D1319",
            fg="#FFFFFF",
            activebackground=accent,
            activeforeground="#FFFFFF",
            relief="flat",
            bd=0,
            width=10,
            font=(self.ui_font_family, 10, "bold"),
            cursor="hand2",
        )
        btn.pack(padx=8, pady=(8, 1))
        tk.Label(
            box,
            text=subtitle,
            bg="#0D1319",
            fg="#AEB7C0",
            font=(self.ui_font_family, 8, "normal"),
        ).pack(pady=(0, 7))
        return box

    def _build_style(self):
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        family = self._pick_ui_font()
        self.ui_font_family = family
        body = (family, 9, "normal")
        body_bold = (family, 9, "bold")

        for name, size, weight in (
            ("TkDefaultFont", 9, "normal"),
            ("TkTextFont", 9, "normal"),
            ("TkMenuFont", 9, "normal"),
            ("TkHeadingFont", 9, "bold"),
            ("TkCaptionFont", 9, "bold"),
            ("TkSmallCaptionFont", 8, "normal"),
            ("TkIconFont", 9, "normal"),
            ("TkTooltipFont", 8, "normal"),
        ):
            try:
                font = tkfont.nametofont(name)
                font.configure(family=family, size=size, weight=weight, slant="roman")
            except tk.TclError:
                pass

        self.option_add("*Font", body)
        self.option_add("*TCombobox*Listbox.background", "#141B22")
        self.option_add("*TCombobox*Listbox.foreground", "#FFFFFF")
        self.option_add("*TCombobox*Listbox.selectBackground", "#C9151B")
        self.option_add("*TCombobox*Listbox.selectForeground", "#FFFFFF")

        style.configure(".", font=body, background="#0B1015", foreground="#E9EDF1")
        style.configure("TFrame", background="#0B1015")
        style.configure("TLabel", background="#0B1015", foreground="#E9EDF1")
        style.configure("TButton", font=body_bold, background="#18212A", foreground="#FFFFFF", padding=(8, 5), borderwidth=1)
        style.map("TButton", background=[("active", "#27333E"), ("pressed", "#C9151B")])
        style.configure("Red.TButton", font=body_bold, background="#D71920", foreground="#FFFFFF", padding=(12, 8), borderwidth=0)
        style.map("Red.TButton", background=[("active", "#F01F27"), ("pressed", "#A50E14")])
        style.configure("Dark.TCheckbutton", background="#111820", foreground="#FFFFFF", font=body)
        style.map("Dark.TCheckbutton", background=[("active", "#111820")])
        style.configure("Dark.TEntry", fieldbackground="#0B1015", foreground="#FFFFFF", insertcolor="#FFFFFF", bordercolor="#3A4650")
        style.configure("Dark.TCombobox", fieldbackground="#0B1015", background="#18212A", foreground="#FFFFFF", arrowcolor="#FFFFFF", bordercolor="#3A4650")
        style.map("Dark.TCombobox", fieldbackground=[("readonly", "#0B1015")], foreground=[("readonly", "#FFFFFF")])
        style.configure("Treeview", background="#10171D", fieldbackground="#10171D", foreground="#E8EDF2", rowheight=29, borderwidth=0)
        style.configure("Treeview.Heading", background="#171F27", foreground="#FFFFFF", font=body_bold, relief="flat")
        style.map("Treeview", background=[("selected", "#7C1117")], foreground=[("selected", "#FFFFFF")])
        style.configure("Brand.Horizontal.TProgressbar", background="#00C853", troughcolor="#26323C", bordercolor="#26323C", lightcolor="#00C853", darkcolor="#00A844")

    def _build_ui(self):
        root = tk.Frame(self, bg="#080B0F", padx=7, pady=5)
        root.pack(fill="both", expand=True)
        root.rowconfigure(1, weight=1)
        root.columnconfigure(1, weight=1)

        # ===== V2 HEADER =====
        head = tk.Frame(root, bg="#080B0F", height=132, highlightthickness=1, highlightbackground="#27313A")
        head.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 7))
        head.grid_propagate(False)

        art = tk.Canvas(head, bg="#080B0F", highlightthickness=0, bd=0)
        art.place(relx=0, rely=0, relwidth=1, relheight=1)
        art.create_polygon(0, 0, 780, 0, 650, 132, 0, 132, fill="#111820", outline="")
        art.create_polygon(355, 0, 760, 0, 650, 132, 485, 132, fill="#26080B", outline="")
        art.create_polygon(520, 0, 720, 0, 595, 132, 545, 132, fill="#5D0A0F", outline="")
        art.create_rectangle(0, 127, 1900, 132, fill="#E31B23", outline="")

        self._brand_logo_photo = self._load_brand_logo((118, 108))
        if self._brand_logo_photo:
            tk.Label(head, image=self._brand_logo_photo, bg="#111820", bd=0).place(x=20, y=10)
            try:
                self.iconphoto(True, self._brand_logo_photo)
            except Exception:
                pass

        title = tk.Frame(head, bg="#111820")
        title.place(x=145, y=17)
        line1 = tk.Frame(title, bg="#111820")
        line1.pack(anchor="w")
        tk.Label(line1, text="NiyomSilp", bg="#111820", fg="#FFFFFF",
                 font=(self.ui_font_family, 24, "bold")).pack(side="left")
        tk.Label(line1, text="Design", bg="#111820", fg="#FF2028",
                 font=(self.ui_font_family, 24, "bold")).pack(side="left")
        tk.Label(line1, text=f" {APP_VERSION}", bg="#111820", fg="#FFFFFF",
                 font=(self.ui_font_family, 16, "bold")).pack(side="left", padx=(6, 0), pady=(8, 0))
        tk.Label(
            title,
            text="โปรแกรมปรับปรุงภาพสำหรับงานป้ายไวนิล • AI Image Enhancer",
            bg="#111820",
            fg="#E0E4E8",
            font=(self.ui_font_family, 10, "bold"),
        ).pack(anchor="w", pady=(3, 0))

        actions = tk.Frame(head, bg="#080B0F")
        actions.place(relx=0.47, y=6)
        self._top_action(actions, "เปิดไฟล์", "Open Image", self.choose_files)
        self._top_action(actions, "ตั้งค่า", "Settings", lambda: self.left_canvas.yview_moveto(0.35), accent="#3B82F6")
        self._top_action(actions, "ประมวลผล", "Enhance", self.start_processing)
        self._top_action(actions, "บันทึก", "Save", self.open_output_folder, accent="#4B5563")
        self._top_action(actions, "โฟลเดอร์", "Open Folder", self.open_output_folder, accent="#2563EB")

        hw = tk.Frame(head, bg="#10161C", bd=1, relief="solid", highlightthickness=1, highlightbackground="#58636E")
        hw.place(relx=0.985, y=18, anchor="ne", width=320, height=91)
        tk.Label(hw, text="GPU", bg="#10161C", fg="#D7DEE5", font=(self.ui_font_family, 8, "bold")).place(x=12, y=10)
        tk.Label(hw, text=self.hardware_info["gpu"], bg="#10161C", fg="#7CFF4A", font=(self.ui_font_family, 8, "bold")).place(x=62, y=10)
        tk.Label(hw, text="VRAM", bg="#10161C", fg="#D7DEE5", font=(self.ui_font_family, 8, "bold")).place(x=12, y=30)
        tk.Label(hw, text=self.hardware_info["vram"], bg="#10161C", fg="#7CFF4A", font=(self.ui_font_family, 8, "bold")).place(x=62, y=30)
        tk.Label(hw, text="AI Engine", bg="#10161C", fg="#D7DEE5", font=(self.ui_font_family, 8, "bold")).place(x=12, y=50)
        tk.Label(hw, text=self.hardware_info["engine"], bg="#10161C", fg="#7CFF4A", font=(self.ui_font_family, 8, "bold")).place(x=75, y=50)
        tk.Label(hw, text="Device", bg="#10161C", fg="#D7DEE5", font=(self.ui_font_family, 8, "bold")).place(x=12, y=70)
        tk.Label(hw, text=self.hardware_info["device"], bg="#10161C", fg="#7CFF4A", font=(self.ui_font_family, 8, "bold")).place(x=62, y=70)

        # ===== LEFT CONTROL COLUMN =====
        left_outer = tk.Frame(root, bg="#080B0F", width=345)
        left_outer.grid(row=1, column=0, sticky="nsw", padx=(0, 7))
        left_outer.grid_propagate(False)
        self.left_canvas = tk.Canvas(left_outer, bg="#080B0F", highlightthickness=0, width=330)
        sb = ttk.Scrollbar(left_outer, orient="vertical", command=self.left_canvas.yview)
        self.left_inner = tk.Frame(self.left_canvas, bg="#080B0F")
        self.left_inner.bind("<Configure>", lambda e: self.left_canvas.configure(scrollregion=self.left_canvas.bbox("all")))
        self.left_canvas.create_window((0, 0), window=self.left_inner, anchor="nw", width=326)
        self.left_canvas.configure(yscrollcommand=sb.set)
        self.left_canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self._build_controls(self.left_inner)

        # ===== RIGHT WORKSPACE =====
        work = tk.Frame(root, bg="#080B0F")
        self.workspace_frame = work
        work.grid(row=1, column=1, sticky="nsew")
        # Uniform rows lock the total available space to 3:2 regardless of
        # the queue's requested height. The middle row is a fixed visual gap.
        work.columnconfigure(0, weight=1)
        work.rowconfigure(0, weight=3, uniform="workspace")
        work.rowconfigure(1, minsize=8)
        work.rowconfigure(2, weight=2, uniform="workspace")

        # 5. Preview
        preview_shell = tk.Frame(work, bg="#111820", bd=1, relief="solid")
        self.preview_shell = preview_shell
        preview_shell.grid_propagate(False)
        preview_shell.grid(row=0, column=0, sticky="nsew")
        preview_shell.rowconfigure(1, weight=1)
        preview_shell.columnconfigure(0, weight=1)

        phead = tk.Frame(preview_shell, bg="#111820", height=37)
        phead.grid(row=0, column=0, sticky="ew")
        phead.grid_propagate(False)
        tk.Label(phead, text="5. ตัวอย่างภาพ", bg="#D71920", fg="white",
                 font=(self.ui_font_family, 10, "bold"), padx=12).pack(side="left", fill="y")
        ttk.Button(phead, text="−", command=lambda: self._zoom_preview(1/1.25), width=4).pack(side="left", padx=(8, 3), pady=4)
        ttk.Button(phead, text="+", command=lambda: self._zoom_preview(1.25), width=4).pack(side="left", padx=3, pady=4)
        ttk.Button(phead, text="พอดีหน้าจอ", command=self._fit_preview).pack(side="left", padx=3, pady=4)
        ttk.Button(phead, text="1:1", command=self._actual_preview, width=6).pack(side="left", padx=3, pady=4)
        self.auto_preview = tk.BooleanVar(value=True)
        ttk.Checkbutton(phead, text="Auto Preview", variable=self.auto_preview, style="Dark.TCheckbutton").pack(side="right", padx=10)

        compare = tk.Frame(preview_shell, bg="#0B1015")
        compare.grid(row=1, column=0, sticky="nsew", padx=7, pady=(0, 7))
        compare.rowconfigure(0, weight=1)
        compare.columnconfigure(0, weight=1, uniform="preview")
        compare.columnconfigure(1, weight=1, uniform="preview")

        left_pane = tk.Frame(compare, bg="#0B1015", bd=1, relief="solid")
        right_pane = tk.Frame(compare, bg="#0B1015", bd=1, relief="solid")
        left_pane.grid(row=0, column=0, sticky="nsew", padx=(0, 5))
        right_pane.grid(row=0, column=1, sticky="nsew", padx=(5, 0))
        for pane in (left_pane, right_pane):
            pane.grid_propagate(False)
            pane.rowconfigure(1, weight=1)
            pane.columnconfigure(0, weight=1)

        tk.Label(left_pane, text="ภาพต้นฉบับ (Before)", bg="#5C6268", fg="#FFFFFF",
                 font=(self.ui_font_family, 10, "bold"), pady=6).grid(row=0, column=0, sticky="ew")
        tk.Label(right_pane, text="ภาพหลังปรับปรุง (After)", bg="#D71920", fg="#FFFFFF",
                 font=(self.ui_font_family, 10, "bold"), pady=6).grid(row=0, column=0, sticky="ew")

        self.left_image = tk.Label(left_pane, bg="#171717", anchor="center", bd=0)
        self.right_image = tk.Label(right_pane, bg="#171717", anchor="center", bd=0)
        self.left_image.grid(row=1, column=0, sticky="nsew")
        self.right_image.grid(row=1, column=0, sticky="nsew")

        self.left_caption = tk.Label(left_pane, text="ยังไม่ได้เลือกภาพ", bg="#20262B", fg="#D7DDE2", pady=6)
        self.right_caption = tk.Label(right_pane, text="NiyomSilp Design • โหมดคุณภาพเดิม • รักษาแกนประมวลผลเดิม", bg="#4B0D10", fg="#FFFFFF", pady=6)
        self.left_caption.grid(row=2, column=0, sticky="ew")
        self.right_caption.grid(row=2, column=0, sticky="ew")
        self.left_image.bind("<Configure>", lambda e: self._refresh_preview_images())
        self.right_image.bind("<Configure>", lambda e: self._refresh_preview_images())
        for panel in (self.left_image, self.right_image):
            panel.configure(cursor="fleur")
            panel.bind("<ButtonPress-1>", self._preview_drag_start)
            panel.bind("<B1-Motion>", self._preview_drag)
            panel.bind("<ButtonRelease-1>", lambda e: setattr(self, "_drag_start", None))
            panel.bind("<MouseWheel>", self._preview_wheel)
            panel.bind("<Button-4>", lambda e: self._zoom_preview(1.25))
            panel.bind("<Button-5>", lambda e: self._zoom_preview(1/1.25))

        # 6. Queue / progress
        queue_shell = tk.Frame(work, bg="#111820", bd=1, relief="solid")
        self.queue_shell = queue_shell
        queue_shell.grid_propagate(False)
        queue_shell.grid(row=2, column=0, sticky="nsew")
        queue_shell.rowconfigure(1, weight=1)
        queue_shell.columnconfigure(0, weight=1)

        qhead = tk.Frame(queue_shell, bg="#111820", height=36)
        qhead.grid(row=0, column=0, columnspan=2, sticky="ew")
        qhead.grid_propagate(False)
        tk.Label(qhead, text="6. รายการไฟล์ที่ดำเนินการ", bg="#D71920", fg="#FFFFFF",
                 font=(self.ui_font_family, 10, "bold"), padx=12).pack(side="left", fill="y")
        ttk.Button(qhead, text="เพิ่มไฟล์", command=self.choose_files).pack(side="left", padx=(10, 4), pady=4)
        ttk.Button(qhead, text="ลบที่เลือก", command=self.remove_selected).pack(side="left", padx=4, pady=4)
        ttk.Button(qhead, text="เปิดโฟลเดอร์ผลลัพธ์", command=self.open_output_folder).pack(side="left", padx=4, pady=4)
        tk.Label(qhead, text="ลากไฟล์ภาพมาวางในหน้าต่างนี้ได้", bg="#111820", fg="#BFC8D0").pack(side="right", padx=10)

        cols = ("name", "original", "output", "status", "progress", "result")
        self.tree = ttk.Treeview(queue_shell, columns=cols, show="headings", selectmode="browse")
        headings = {
            "name": "ชื่อไฟล์",
            "original": "ขนาดต้นฉบับ",
            "output": "ขนาดปลายทาง",
            "status": "สถานะ",
            "progress": "ความคืบหน้า",
            "result": "ผลลัพธ์",
        }
        for key, text_value in headings.items():
            self.tree.heading(key, text=text_value)
        self.tree.column("name", width=260)
        self.tree.column("original", width=140, anchor="center")
        self.tree.column("output", width=160, anchor="center")
        self.tree.column("status", width=180, anchor="center")
        self.tree.column("progress", width=110, anchor="center")
        self.tree.column("result", width=150, anchor="center")
        self.tree.grid(row=1, column=0, sticky="nsew")
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)
        tree_sb = ttk.Scrollbar(queue_shell, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=tree_sb.set)
        tree_sb.grid(row=1, column=1, sticky="ns")

        # ===== 7/8/9 OUTPUT STRIP =====
        export = tk.Frame(root, bg="#10161C", bd=1, relief="solid")
        export.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(7, 0))
        export.columnconfigure(2, weight=1)

        self.format_var = tk.StringVar(value="PNG")
        self.color_mode_var = tk.StringVar(value="RGB")
        self.output_dir_var = tk.StringVar(value="")
        self._installed_icc_profiles = self._find_installed_icc_profiles()
        self.icc_profile_name_var = tk.StringVar(value="")
        self.icc_profile_path_var = tk.StringVar(value="")

        b7 = tk.Frame(export, bg="#10161C", padx=8, pady=6)
        b7.grid(row=0, column=0, sticky="w")
        tk.Label(b7, text="7. รูปแบบการส่งออก", bg="#10161C", fg="#E8EDF2", font=(self.ui_font_family, 8, "bold")).pack(anchor="w")
        fmt = ttk.Combobox(b7, textvariable=self.format_var, values=("PNG", "TIFF", "PDF", "JPG"),
                           state="readonly", width=17, style="Dark.TCombobox")
        fmt.pack(pady=(3, 0))

        b8 = tk.Frame(export, bg="#10161C", padx=8, pady=6)
        b8.grid(row=0, column=1, sticky="w")
        tk.Label(b8, text="8. โหมดสี / ICC Profile", bg="#10161C", fg="#E8EDF2", font=(self.ui_font_family, 8, "bold")).grid(row=0, column=0, columnspan=3, sticky="w")
        color_mode = ttk.Combobox(b8, textvariable=self.color_mode_var, values=("RGB", "CMYK"),
                                  state="readonly", width=13, style="Dark.TCombobox")
        color_mode.grid(row=1, column=0, padx=(0, 5), pady=(3, 0))
        color_mode.bind("<<ComboboxSelected>>", self._color_mode_changed)
        icc_combo = ttk.Combobox(
            b8,
            textvariable=self.icc_profile_name_var,
            values=tuple(self._installed_icc_profiles.keys()),
            state="readonly",
            width=28,
            style="Dark.TCombobox",
        )
        icc_combo.grid(row=1, column=1, padx=5, pady=(3, 0))
        icc_combo.bind("<<ComboboxSelected>>", self._installed_icc_selected)
        ttk.Button(b8, text="เลือก ICC…", command=self._choose_icc_profile).grid(row=1, column=2, padx=(5, 0), pady=(3, 0))

        b9 = tk.Frame(export, bg="#10161C", padx=8, pady=6)
        b9.grid(row=0, column=2, sticky="ew")
        tk.Label(b9, text="9. โฟลเดอร์ปลายทาง", bg="#10161C", fg="#E8EDF2", font=(self.ui_font_family, 8, "bold")).pack(anchor="w")
        row9 = tk.Frame(b9, bg="#10161C")
        row9.pack(fill="x", pady=(3, 0))
        self.output_dir_label = tk.Label(row9, text="โฟลเดอร์เดียวกับภาพต้นฉบับ", bg="#0B1015", fg="#E8EDF2",
                                         anchor="w", padx=8, bd=1, relief="solid")
        self.output_dir_label.pack(side="left", fill="x", expand=True, ipady=5)
        ttk.Button(row9, text="เลือกโฟลเดอร์", command=self.choose_output_dir).pack(side="left", padx=(6, 0))

        # ===== STATUS BAR =====
        status = tk.Frame(root, bg="#071016", height=50)
        status.grid(row=3, column=0, columnspan=2, sticky="ew")
        status.grid_propagate(False)
        status.columnconfigure(2, weight=1)

        self.status_label = tk.Label(status, text="", bg="#071016", fg="#DDE6EC", anchor="w")
        self.status_label.grid(row=0, column=0, sticky="w", padx=(10, 8))
        self.runtime_warning_label = tk.Label(
            status, text="", bg="#071016", fg="#FFB74D", anchor="w",
            font=(self.ui_font_family, 8, "bold"),
        )
        self.runtime_warning_label.grid(
            row=1, column=0, columnspan=5, sticky="ew", padx=10, pady=(0, 3)
        )
        tk.Label(
            status,
            text=f"GPU: {self.hardware_info['gpu']}  |  AI Engine: {self.hardware_info['engine']}  |  Device: {self.hardware_info['device']}",
            bg="#071016", fg="#B6C0C8", anchor="w"
        ).grid(row=0, column=1, sticky="w")

        self.progress = ttk.Progressbar(status, mode="determinate", maximum=100, style="Brand.Horizontal.TProgressbar")
        self.progress.grid(row=0, column=2, sticky="ew", padx=12, pady=8)
        self.elapsed_var = tk.StringVar(value="00:00:00")
        tk.Label(status, textvariable=self.elapsed_var, bg="#071016", fg="#DDE6EC", width=9).grid(row=0, column=3, padx=(0, 8))
        ttk.Button(status, text="หยุด", command=self.stop_processing).grid(row=0, column=4, padx=(0, 8), pady=3)

    def _build_controls(self, parent):
        # 1. Input and print size
        size = self._section(parent, "1", "เลือกไฟล์และขนาดงานพิมพ์")
        ttk.Button(size, text="เลือกไฟล์ภาพ…", command=self.choose_files).grid(row=0, column=0, columnspan=4, sticky="ew", pady=(0, 5))
        self.input_path_label = tk.Label(
            size, text="ยังไม่ได้เลือกไฟล์", bg="#111820", fg="#B8C2CB",
            anchor="w", justify="left", wraplength=285
        )
        self.input_path_label.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(0, 6))

        self.use_print_size = tk.BooleanVar(value=False)
        ttk.Checkbutton(size, text="กำหนดขนาดงานพิมพ์", variable=self.use_print_size,
                        command=self._settings_changed, style="Dark.TCheckbutton").grid(row=2, column=0, columnspan=4, sticky="w")

        self.width_var = tk.StringVar(value="200")
        self.height_var = tk.StringVar(value="80")
        self.dpi_var = tk.StringVar(value="150")
        self.unit_var = tk.StringVar(value="cm")
        self.lock_ratio = tk.BooleanVar(value=True)

        tk.Label(size, text="Width", bg="#111820", fg="#E8EDF2").grid(row=3, column=0, sticky="w", pady=3)
        w = ttk.Entry(size, textvariable=self.width_var, width=9, style="Dark.TEntry")
        w.grid(row=3, column=1, sticky="ew", padx=(5, 8))
        tk.Label(size, text="Height", bg="#111820", fg="#E8EDF2").grid(row=3, column=2, sticky="w")
        h = ttk.Entry(size, textvariable=self.height_var, width=9, style="Dark.TEntry")
        h.grid(row=3, column=3, sticky="ew", padx=(5, 0))

        tk.Label(size, text="DPI", bg="#111820", fg="#E8EDF2").grid(row=4, column=0, sticky="w", pady=3)
        dpi = ttk.Combobox(size, textvariable=self.dpi_var, values=(72, 96, 100, 150, 200, 300, 600),
                           width=7, style="Dark.TCombobox")
        dpi.grid(row=4, column=1, sticky="ew", padx=(5, 8))
        tk.Label(size, text="หน่วย", bg="#111820", fg="#E8EDF2").grid(row=4, column=2, sticky="w")
        unit = ttk.Combobox(size, textvariable=self.unit_var, values=("mm", "cm", "m", "inch"),
                            state="readonly", width=7, style="Dark.TCombobox")
        unit.grid(row=4, column=3, sticky="ew", padx=(5, 0))

        ttk.Checkbutton(size, text="ล็อกอัตราส่วน Width / Height", variable=self.lock_ratio,
                        command=self._ratio_lock_changed,
                        style="Dark.TCheckbutton").grid(row=5, column=0, columnspan=4, sticky="w", pady=(5, 0))
        tk.Label(size, text="ปลดล็อก: กำหนดกว้าง/สูงเอง • ยืดหรือหดภาพเต็มพื้นที่ ไม่มีขอบขาว",
                 bg="#111820", fg="#84D8FF", anchor="w", justify="left", wraplength=285
                 ).grid(row=6, column=0, columnspan=4, sticky="ew", pady=(3, 0))
        self.pixel_info = tk.Label(size, text="ขนาดพิกเซลปลายทาง: เลือกไฟล์ก่อน", bg="#111820", fg="#B8C2CB", anchor="w", justify="left", wraplength=285)
        self.pixel_info.grid(row=7, column=0, columnspan=4, sticky="ew", pady=(5, 0))
        size.columnconfigure(1, weight=1)
        size.columnconfigure(3, weight=1)
        w.bind("<KeyRelease>", lambda e: self._size_edited("w"))
        h.bind("<KeyRelease>", lambda e: self._size_edited("h"))
        dpi.bind("<<ComboboxSelected>>", lambda e: self._settings_changed())
        dpi.bind("<KeyRelease>", lambda e: self._settings_changed())
        unit.bind("<<ComboboxSelected>>", lambda e: self._settings_changed())

        # 2. AI quality — same V1 settings/semantics, redesigned only.
        ai = self._section(parent, "2", "AI ปรับปรุงคุณภาพ")
        self.scale_var = tk.StringVar(value="4x")
        tk.Label(ai, text="อัตราขยายปลายทาง", bg="#111820", fg="#FFFFFF").grid(row=0, column=0, sticky="w")
        scale = ttk.Combobox(ai, textvariable=self.scale_var, values=("2x", "4x", "8x"),
                             state="normal", width=17, style="Dark.TCombobox")
        scale.grid(row=0, column=1, sticky="ew", padx=(8, 0))
        scale.bind("<<ComboboxSelected>>", lambda e: self._settings_changed())
        scale.bind("<KeyRelease>", lambda e: self._settings_changed())

        self.v1_mode = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            ai,
            text="ใช้คุณภาพ V2 เดิม (แนะนำ) — อิงขนาดงานพิมพ์และเก็บขอบแบบ V2",
            variable=self.v1_mode,
            command=self._settings_changed,
            style="Dark.TCheckbutton",
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(7, 2))
        tk.Label(ai, text="NiyomSilp Design Engine",
                 bg="#111820", fg="#84D8FF", anchor="w").grid(row=2, column=0, columnspan=2, sticky="ew")
        self.precision_ink_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            ai, text="V2.1+ เกลี่ยสีตัวอักษร / เก็บขอบละเอียด (ทดลอง)",
            variable=self.precision_ink_var,
            command=self._settings_changed,
            style="Dark.TCheckbutton",
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=(5, 2))
        # Optional V2.1.1 assists; V2 Real-ESRGAN remains the default.
        # HAT is experimental, local-checkpoint-only and never auto-downloaded.
        self.v211_photo_model_var = tk.StringVar(value="V2 Real-ESRGAN (เดิม)")
        ttk.Label(ai, text="Super AI เสริม V2.1.1 (ทดลอง)").grid(
            row=4, column=0, sticky="w", pady=(5, 2)
        )
        selection = ttk.Combobox(
            ai, textvariable=self.v211_photo_model_var,
            values=(
                "V2 Real-ESRGAN (เดิม)",
                "V2 + NAFNet Deblur (ภาพถ่าย ทดลอง)",
                "V2 + SwinIR Pre-Restore (ทดลอง)",
                "V2 + HAT Assist (ทดลอง • ต้องมีโมเดลที่ตรวจ SHA256)",
            ),
            state="readonly", width=39, style="Dark.TCombobox",
        )
        selection.grid(row=4, column=1, sticky="ew", pady=(5, 2))
        selection.bind("<<ComboboxSelected>>", lambda e: self._settings_changed())
        ai.columnconfigure(1, weight=1)

        # 3. V2 graphic finishing controls run before face restoration.
        quality = self._section(parent, "3", "การตั้งค่าขั้นสูง (NiyomSilp Design Engine)")
        self.denoise_var = tk.IntVar(value=18)
        self.flat_var = tk.IntVar(value=18)
        self.text_var = tk.IntVar(value=28)
        self.contrast_var = tk.IntVar(value=8)
        self.sharp_var = tk.IntVar(value=26)
        self.sat_var = tk.IntVar(value=0)
        self._slider(quality, "ลด Noise / เม็ดสี", self.denoise_var, 0)
        self._slider(quality, "เกลี่ยพื้นสีเรียบ", self.flat_var, 1)
        self._slider(quality, "ตัวอักษร / โลโก้", self.text_var, 2)
        self._slider(quality, "Local Contrast", self.contrast_var, 3)
        self._slider(quality, "Anti-Halo Sharpen", self.sharp_var, 4)
        self._slider(quality, "Saturation", self.sat_var, 5, -30, 30)

        # Keep the validated NiyomSilp image output unless the operator opts in.
        self.graphic_ai_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(quality, text="AI เก็บขอบกราฟิก V2.1 (ทดลอง • เปิดใช้ร่วมกับคุณภาพ V2 ได้)",
                        variable=self.graphic_ai_var, command=self._settings_changed,
                        style="Dark.TCheckbutton").grid(row=6, column=0, columnspan=3, sticky="w")

        # Optional face module. OFF is the compatibility mode: the exact ARM
        # output path is unchanged and no GFPGAN/FaceXLib model is loaded.
        tk.Frame(quality, bg="#37414B", height=1).grid(
            row=7, column=0, columnspan=3, sticky="ew", pady=(8, 7)
        )
        self.face_enabled_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            quality,
            text="NiyomSilp Design • ปรับภาพบุคคล",
            variable=self.face_enabled_var,
            command=self._settings_changed,
            style="Dark.TCheckbutton",
        ).grid(row=8, column=0, columnspan=3, sticky="w")

        tk.Label(
            quality, text="โหมด", bg="#111820", fg="#E8EDF2", anchor="w"
        ).grid(row=9, column=0, sticky="w", pady=(5, 0))
        self.face_mode_var = tk.StringVar(value="Recover")
        face_mode = ttk.Combobox(
            quality,
            textvariable=self.face_mode_var,
            values=("Protect", "Recover", "Studio AI"),
            state="readonly",
            width=14,
            style="Dark.TCombobox",
        )
        face_mode.grid(row=9, column=1, sticky="ew", padx=6, pady=(5, 0))
        face_mode.bind("<<ComboboxSelected>>", lambda _e: self._settings_changed())

        ttk.Button(quality, text="ตรวจจับใบหน้า / เลือกใหม่", command=self._rescan_current_faces).grid(
            row=12, column=0, columnspan=3, sticky="ew", pady=(5, 0))
        self.face_strength_var = tk.IntVar(value=65)
        self._slider(quality, "Face Strength", self.face_strength_var, 10, 10, 80)
        ttk.Button(
            quality, text="เลือกพื้นที่ปกป้องข้อความเอฟเฟกต์…",
            command=self._select_effect_regions,
        ).grid(row=13, column=0, columnspan=3, sticky="ew", pady=(7, 0))
        self.effect_region_status_var = tk.StringVar(value="เลือกภาพก่อนกำหนดพื้นที่ปกป้อง")
        tk.Label(
            quality, textvariable=self.effect_region_status_var,
            bg="#111820", fg="#FFD54F", anchor="w", justify="left",
            wraplength=285,
        ).grid(row=14, column=0, columnspan=3, sticky="ew", pady=(4, 0))
        tk.Label(
            quality,
            text="Recover: ฟื้นฟูใบหน้า (แนะนำ) • Protect: ใช้ใบหน้าต้นฉบับ ไม่ฟื้นฟู • Studio AI: ฟื้นฟูและแต่งผิว",
            bg="#111820",
            fg="#84D8FF",
            anchor="w",
            justify="left",
            wraplength=285,
        ).grid(row=11, column=0, columnspan=3, sticky="ew", pady=(5, 0))

        # Persist a device ID in each queued job, independent of subsequent UI changes.
        device = self._section(parent, "4", "เลือกอุปกรณ์ประมวลผล")
        self._device_choices = {"AUTO (แนะนำ)": "AUTO"}
        for item in self.pipeline.engine_manager.device_manager.get_devices():
            if item.available:
                self._device_choices[f"{item.backend} • {item.name} [{item.device_id}]"] = item.device_id
        self.device_var = tk.StringVar(value="AUTO (แนะนำ)")
        ttk.Combobox(device, textvariable=self.device_var, state="readonly",
                     values=list(self._device_choices)).pack(fill="x")
        tk.Label(device, text=f"GPU  {self.hardware_info['gpu']}  ({self.hardware_info['vram']})",
                 bg="#111820", fg="#9BFF70", anchor="w").pack(fill="x", pady=(6, 0))
        tk.Label(device, text=f"Device  {self.hardware_info['device']}",
                 bg="#111820", fg="#BFC8D0", anchor="w").pack(fill="x", pady=(2, 0))
        tk.Label(device, text="Engine  NiyomSilp Design Engine",
                 bg="#111820", fg="#84D8FF", anchor="w").pack(fill="x", pady=(2, 0))

        actions = tk.Frame(parent, bg="#080B0F")
        actions.pack(fill="x", padx=2, pady=(0, 10))
        ttk.Button(actions, text="▶  เริ่มปรับภาพ  /  AI Enhance", command=self.start_processing,
                   style="Red.TButton").pack(fill="x", ipady=5)
        row = tk.Frame(actions, bg="#080B0F")
        row.pack(fill="x", pady=(5, 0))
        ttk.Button(row, text="หยุดการทำงาน", command=self.stop_processing).pack(side="left", fill="x", expand=True, padx=(0, 3))
        ttk.Button(row, text="ล้างรายการ", command=self._clear_all_files).pack(side="left", fill="x", expand=True, padx=(3, 0))

    def _clear_all_files(self):
        if self._processing_active() or self._queued_indices:
            messagebox.showinfo(
                APP_NAME,
                "กำลังประมวลผลอยู่ กรุณากดหยุดการทำงานก่อนล้างรายการ"
            )
            return
        self.files = []
        self._completed_indices.clear()
        self._completed_signature = None
        self._queued_indices.clear()
        self._reserved_output_paths.clear()
        self._effect_reviews.clear()
        while True:
            try:
                self._job_queue.get_nowait()
                self._job_queue.task_done()
            except queue.Empty:
                break
        self.current_index = None
        self._update_effect_region_status()
        self._last_result = None
        for item in self.tree.get_children():
            self.tree.delete(item)
        self.left_image.configure(image="")
        self.right_image.configure(image="")
        self.left_caption.configure(text="ยังไม่ได้เลือกภาพ")
        self.right_caption.configure(text="NiyomSilp Design • โหมดคุณภาพเดิม • รักษาแกนประมวลผลเดิม")
        if hasattr(self, "input_path_label"):
            self.input_path_label.configure(text="ยังไม่ได้เลือกไฟล์")
        self.progress["value"] = 0
        self._set_status("พร้อมใช้งาน")

    def _slider(self, parent, text, var, row, lo=0, hi=100):
        tk.Label(parent, text=text, bg="#111820", fg="#E8EDF2", anchor="w").grid(row=row, column=0, sticky="w")
        value = tk.Label(parent, text=str(var.get()), bg="#111820", fg="#FFFFFF", width=4, anchor="e")
        value.grid(row=row, column=2, sticky="e")
        scale = ttk.Scale(parent, from_=lo, to=hi, variable=var, orient="horizontal")
        scale.grid(row=row, column=1, sticky="ew", padx=6, pady=3)
        def changed(_=None):
            value.config(text=str(round(var.get())))
            self._settings_changed()
        scale.configure(command=changed)
        parent.columnconfigure(1, weight=1)

    def _enable_drag_drop(self):
        # windnd uses the native Windows drop target and works with a normal Tk root.
        # It is optional so source mode remains usable on macOS/Linux.
        if os.name != "nt":
            return
        try:
            import windnd
            def dropped(items):
                paths = []
                for item in items:
                    if isinstance(item, bytes):
                        try:
                            paths.append(item.decode("utf-8"))
                        except UnicodeDecodeError:
                            paths.append(item.decode("mbcs", errors="replace"))
                    else:
                        paths.append(str(item))
                self.after(0, lambda: self.add_files(paths))
            windnd.hook_dropfiles(self, func=dropped)
        except Exception:
            return

    def _update_effect_region_status(self):
        if not hasattr(self, "effect_region_status_var"):
            return
        if self.current_index is None or self.current_index >= len(self.files):
            self.effect_region_status_var.set("เลือกภาพก่อนกำหนดพื้นที่ปกป้อง")
            return
        try:
            key = self._face_key(self.files[self.current_index])
            regions = self._effect_reviews.get(key, ())
        except OSError:
            regions = ()
        if regions:
            self.effect_region_status_var.set(
                f"ปกป้อง {len(regions)} พื้นที่ • คงพิกเซล V2 เดิมในบริเวณที่เลือก"
            )
        else:
            self.effect_region_status_var.set(
                "ยังไม่กำหนด ROI • ไม่มีการปกป้องเอฟเฟกต์เฉพาะจุด"
            )

    def _select_effect_regions(self):
        if self.current_index is None or self.current_index >= len(self.files):
            messagebox.showinfo(APP_NAME, "กรุณาเลือกภาพก่อนกำหนดพื้นที่ปกป้อง")
            return
        if self._processing_active() or self._queued_indices:
            messagebox.showinfo(
                APP_NAME,
                "กรุณาหยุดหรือรอคิวปัจจุบันให้เสร็จก่อนเปลี่ยนพื้นที่ปกป้อง",
            )
            return
        path = self.files[self.current_index]
        try:
            key = self._face_key(path)
            source_size = image_size(path)
            preview = thumbnail(path, (1000, 680))
            selected = select_effect_regions(
                self, preview, source_size, self._effect_reviews.get(key, ())
            )
        except Exception as exc:
            messagebox.showerror(
                APP_NAME,
                "ไม่สามารถเปิดตัวเลือกพื้นที่ปกป้องได้\n\n" + str(exc),
            )
            return
        if selected is None:
            return
        if selected:
            self._effect_reviews[key] = tuple(selected)
        else:
            self._effect_reviews.pop(key, None)
        self._update_effect_region_status()
        self._settings_changed(schedule_preview=False)
        self._set_status(
            f"{path.name} • ปกป้องข้อความ/เอฟเฟกต์ {len(selected)} พื้นที่จาก V2"
        )

    def _effect_region_signature(self):
        return tuple(sorted(
            (repr(key), tuple(tuple(region) for region in regions))
            for key, regions in self._effect_reviews.items()
        ))

    @staticmethod
    def _face_key(path):
        stat = Path(path).stat()
        return (str(path), stat.st_size, stat.st_mtime_ns)

    def _scan_faces(self, path):
        key = self._face_key(path)
        if key in self._face_reviews or key in self._face_scanning:
            return
        self._face_scanning.add(key)
        def worker():
            try:
                regions = self._face_detector.detect(path)
                self._events.put(("face_scan_done", key, regions, None))
            except Exception as exc:
                self._events.put(("face_scan_done", key, (), str(exc)))
        threading.Thread(target=worker, daemon=True, name="NiyomSilpFaceDetect").start()

    def _rescan_current_faces(self):
        if self.current_index is None:
            return
        path = self.files[self.current_index]
        self._face_reviews.pop(self._face_key(path), None)
        self._scan_faces(path)
        self._set_status("กำลังตรวจจับใบหน้าใหม่…")

    def _face_scan_done(self, key, regions, error):
        self._face_scanning.discard(key)
        path = Path(key[0])
        if path not in self.files or not path.exists() or self._face_key(path) != key:
            return  # A removed/replaced file cannot grant consent to another job.
        if error:
            self._resume_after_faces = False
            messagebox.showerror(APP_NAME, "ตรวจจับใบหน้าไม่สำเร็จ\n" + error +
                                 "\nกด ‘ตรวจจับใบหน้า / เลือกใหม่’ เพื่อลองอีกครั้ง")
            self._set_status("ตรวจจับใบหน้าผิดพลาด • ยังไม่เริ่มงานที่รอยืนยัน")
            return
        selection = choose_faces(self, path, regions) if regions else ()
        if selection is None:
            self._resume_after_faces = False
            self._set_status("ยกเลิกการเลือกใบหน้า • กดเริ่มเพื่อเลือกใหม่")
            return
        self._face_reviews[key] = selection
        if selection:
            self.face_enabled_var.set(True)
        self._set_status(f"{path.name} • พบ {len(regions)} ใบหน้า • ยืนยัน {len(selection)} ใบหน้า")
        if self._resume_after_faces and all(self._face_key(p) in self._face_reviews for i,p in enumerate(self.files)
                                            if i not in self._completed_indices):
            self._resume_after_faces = False
            self.after(0, self.start_processing)

    def choose_files(self):
        paths = filedialog.askopenfilenames(title="เลือกภาพ", filetypes=IMAGE_TYPES)
        if paths:
            self.add_files(paths)

    def add_files(self, paths):
        added = 0
        added_indices = []
        for raw in paths:
            p = Path(raw)
            if p.exists() and p not in self.files:
                try:
                    size = image_size(p)
                except Exception:
                    continue
                self.files.append(p)
                idx = len(self.files) - 1
                added_indices.append(idx)
                iid = str(idx)
                self.tree.insert("", "end", iid=iid, values=(p.name, f"{size[0]:,} × {size[1]:,}", "—", "พร้อม", "0%", "-"))
                added += 1
        for idx in added_indices:
            self._scan_faces(self.files[idx])
        if added and self.current_index is None:
            self.tree.selection_set("0")
            self.tree.focus("0")
            self._select_index(0)

        # Files dropped/added while a batch is running join the same scheduler
        # automatically. Also cover the tiny hand-off window where the previous
        # worker has just gone idle but its all_done event has not reached Tk yet.
        if (
            added_indices
            and self._active_settings is not None
            and not self._stop.is_set()
        ):
            queued = self._enqueue_jobs(added_indices, self._active_settings)
            if queued:
                self._ensure_queue_worker()
                self._set_status(f"เพิ่มภาพแล้ว {added} ไฟล์ • เข้าคิวเพิ่ม {queued} ไฟล์")
            else:
                self._set_status(f"เพิ่มภาพแล้ว {added} ไฟล์")
        else:
            self._set_status(f"เพิ่มภาพแล้ว {added} ไฟล์")

    def remove_selected(self):
        if self._processing_active() or self._queued_indices:
            messagebox.showinfo(
                APP_NAME,
                "กำลังประมวลผลอยู่ กรุณากดหยุดก่อนลบไฟล์จากคิว"
            )
            return
        sel = self.tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        # Rebuild list/tree so iid remains contiguous.
        self.files.pop(idx)
        self.current_index = None
        for item in self.tree.get_children():
            self.tree.delete(item)
        old = list(self.files)
        self.files = []
        # Indices are rebuilt from zero, so completed-state indices from the
        # previous list must not survive and block unrelated files.
        self._completed_indices.clear()
        self._completed_signature = None
        self._queued_indices.clear()
        self._reserved_output_paths.clear()
        self.add_files(old)
        if not self.files:
            self.left_image.configure(image="")
            self.right_image.configure(image="")
            self.left_caption.configure(text="ยังไม่ได้เลือกภาพ")

    def _on_tree_select(self, _event=None):
        sel = self.tree.selection()
        if sel:
            self._select_index(int(sel[0]))

    def _select_index(self, idx: int):
        if idx < 0 or idx >= len(self.files):
            return
        if self.current_index != idx:
            self.viewport.fit()
            self._preview_cache.clear()
            self._last_result = None
            self.right_image.configure(image="")
        self.current_index = idx
        p = self.files[idx]
        try:
            w, h = image_size(p)
            self.original_ratio = w / max(1, h)
            if self.lock_ratio.get():
                try:
                    width = float(self.width_var.get())
                    self.height_var.set(self._fmt(width / self.original_ratio))
                except ValueError:
                    pass
            self.left_caption.configure(text=f"{p.name}   •   {w:,} × {h:,} px")
            self._update_effect_region_status()
            if hasattr(self, "input_path_label"):
                self.input_path_label.configure(text=str(p))
            self._refresh_preview_images()
            self._settings_changed(schedule_preview=True)
        except Exception as exc:
            messagebox.showerror(APP_NAME, str(exc))

    def _fmt(self, value: float) -> str:
        return f"{value:.4f}".rstrip("0").rstrip(".")

    def _ratio_lock_changed(self):
        # Locking the checkbox itself must restore the source proportions at once.
        # With the lock off, width and height stay fully independent.
        if self.lock_ratio.get():
            self._size_edited("w")
        else:
            self._settings_changed()

    def _size_edited(self, side: str):
        if self._syncing_size:
            return
        if self.lock_ratio.get() and self.original_ratio > 0:
            self._syncing_size = True
            try:
                if side == "w":
                    v = float(self.width_var.get())
                    self.height_var.set(self._fmt(v / self.original_ratio))
                else:
                    v = float(self.height_var.get())
                    self.width_var.set(self._fmt(v * self.original_ratio))
            except ValueError:
                pass
            finally:
                self._syncing_size = False
        self._settings_changed()

    def _settings_changed(self, schedule_preview=True):
        self._update_pixel_info()
        self._update_tree_output_sizes()
        if schedule_preview and self.auto_preview.get() and self.current_index is not None:
            if self._preview_job:
                self.after_cancel(self._preview_job)
            self._preview_job = self.after(550, self.update_preview)

    def _update_pixel_info(self):
        try:
            original = (image_size(self.files[self.current_index])
                        if self.current_index is not None else None)
            if self.use_print_size.get():
                px = print_pixels(float(self.width_var.get()), float(self.height_var.get()),
                                  self.unit_var.get(), int(float(self.dpi_var.get())))
            elif original is not None:
                scale = parse_scale(self.scale_var.get())
                px = (original[0] * scale, original[1] * scale)
            else:
                self.pixel_info.configure(text="ขนาดพิกเซลปลายทาง: เลือกไฟล์ก่อน")
                return

            # A large *preview* is never allocated; this only reports the real
            # export dimensions and an informational per-image RGB buffer size.
            model_scale = self.pipeline.selected_model_scale(self.scale_var.get())
            if (original and self.use_print_size.get() and self.v1_mode.get()
                    and model_scale > 1):
                model_scale = self.pipeline._model_scale_for_dimensions(
                    original[0], original[1], px
                )
            label = output_size_summary(original or px, px, model_scale)
            if self.use_print_size.get() and self.v1_mode.get() and original:
                label += f" • AI ตาม V2: {model_scale}x"
            if original and (px[0] < original[0] or px[1] < original[1]):
                label += " • ลดจำนวนพิกเซลบางด้านตามขนาดที่ตั้ง"
            self.pixel_info.configure(text=label)
        except Exception:
            self.pixel_info.configure(text="ขนาดพิกเซลปลายทาง: —")

    def _update_tree_output_sizes(self):
        try:
            scale = parse_scale(self.scale_var.get())
        except ValueError:
            return
        target = None
        if self.use_print_size.get():
            try:
                target = print_pixels(float(self.width_var.get()), float(self.height_var.get()), self.unit_var.get(), int(float(self.dpi_var.get())))
            except Exception:
                target = None
        for i, p in enumerate(self.files):
            if not self.tree.exists(str(i)):
                continue
            try:
                w, h = image_size(p)
                ow, oh = target if target else (w * scale, h * scale)
                vals = list(self.tree.item(str(i), "values"))
                vals[2] = f"{ow:,} × {oh:,}"
                self.tree.item(str(i), values=vals)
            except Exception:
                pass

    def _settings(self) -> EnhanceSettings:
        s = EnhanceSettings(
            graphic_ai=self.graphic_ai_var.get(),
            v211_photo_model=(
                "v2_nafnet_deblur" if self.v211_photo_model_var.get().startswith("V2 + NAFNet ")
                else "v2_swinir_pre" if self.v211_photo_model_var.get().startswith("V2 + SwinIR ")
                else "v2_hat_assist" if self.v211_photo_model_var.get().startswith("V2 + HAT Assist")
                else "real_esrgan"
            ),
            denoise=round(self.denoise_var.get()),
            flat_smoothing=round(self.flat_var.get()),
            text_graphic_boost=round(self.text_var.get()),
            contrast=round(self.contrast_var.get()),
            sharpness=round(self.sharp_var.get()),
            saturation=round(self.sat_var.get()),
            ai_scale=parse_scale(self.scale_var.get()),
            device=self._device_choices[self.device_var.get()],
            dpi=max(1, int(float(self.dpi_var.get() or 150))),
            print_unit=self.unit_var.get(),
            resize_mode="fit" if self.lock_ratio.get() else "stretch",
            export_format=self.format_var.get(),
            v1_baseline=self.v1_mode.get(),
            v21_v2_quality_baseline=self.v1_mode.get(),
            v21_precision_ink=(self.v1_mode.get() and self.precision_ink_var.get()),
            color_mode=self.color_mode_var.get(),
            icc_profile_path=(self.icc_profile_path_var.get() or None),
            face_protection=self.face_enabled_var.get(),
            face_mode=self.face_mode_var.get().lower(),
            face_strength=round(self.face_strength_var.get()),
        )
        if self.use_print_size.get():
            s.print_width = float(self.width_var.get())
            s.print_height = float(self.height_var.get())
        return s

    def update_preview(self):
        self._preview_job = None
        if self.current_index is None:
            return
        preview_index = self.current_index
        p = self.files[preview_index]
        self._preview_generation += 1
        generation = self._preview_generation
        try:
            settings = self._settings()
        except Exception:
            return
        self.right_caption.configure(text="กำลังสร้าง Preview การปรับสี/ขอบ…")

        def worker():
            try:
                # Preview only the same finishing filters used in real export.
                # Do not run the costly AI model on every slider movement, and
                # do not misrepresent this RGB thumbnail as final AI/CMYK.
                source = thumbnail(p, (1200, 800))
                preview = render_finishing_preview(source, settings)
                stable = Path(tempfile.gettempdir()) / f"SignPrintAI_preview_{generation}.png"
                preview.save(stable, format="PNG")
                self._events.put(("preview_done", generation, preview_index, str(stable)))
            except Exception as exc:
                self._events.put(("preview_error", generation, preview_index, str(exc)))
        threading.Thread(target=worker, daemon=True).start()

    def _refresh_preview_images(self):
        if self.current_index is None or self.current_index >= len(self.files):
            return
        try:
            self._photo_left = self._photo_for_label(self.files[self.current_index], self.left_image)
            self.left_image.configure(image=self._photo_left)
        except Exception:
            pass
        if self._last_result and self._last_result.exists():
            try:
                self._photo_right = self._photo_for_label(self._last_result, self.right_image)
                self.right_image.configure(image=self._photo_right)
            except Exception:
                pass

    def _preview_source(self, path):
        path = Path(path)
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns, stat.st_size)
        if key not in self._preview_cache:
            # Retain only the current Before and After sources.
            for old in list(self._preview_cache):
                if old[0] == str(path):
                    del self._preview_cache[old]
            if len(self._preview_cache) >= 2:
                self._preview_cache.pop(next(iter(self._preview_cache)))
            self._preview_cache[key] = preview_source(path)
        return self._preview_cache[key]

    def _preview_box(self, panel):
        return max(1, panel.winfo_width()), max(1, panel.winfo_height())

    def _preview_reference_size(self):
        if self._last_result and self._last_result.exists():
            return self._preview_source(self._last_result).size
        if self.current_index is not None:
            return self._preview_source(self.files[self.current_index]).size
        return None

    def _photo_for_label(self, path, label):
        return ImageTk.PhotoImage(self.viewport.render(self._preview_source(path), self._preview_box(label),
                                                       self._preview_reference_size()))

    def _zoom_preview(self, factor):
        self.viewport.magnify(factor)
        self._refresh_preview_images()
        return "break"

    def _fit_preview(self):
        self.viewport.fit()
        self._refresh_preview_images()

    def _actual_preview(self):
        self.viewport.one_to_one()
        self._refresh_preview_images()

    def _preview_wheel(self, event):
        if event.delta:
            self._zoom_preview(1.25 if event.delta > 0 else 1/1.25)
        return "break"

    def _preview_drag_start(self, event):
        self._drag_start = (event.widget, event.x, event.y)
        return "break"

    def _preview_drag(self, event):
        if self._drag_start is None or self.current_index is None:
            return "break"
        panel, x, y = self._drag_start
        path = self.files[self.current_index] if panel is self.left_image else self._last_result
        if path and Path(path).exists():
            image = self._preview_source(path)
            self.viewport.pan(event.x-x, event.y-y, image.size, self._preview_box(panel), self._preview_reference_size())
            self._drag_start = (panel, event.x, event.y)
            self._refresh_preview_images()
        return "break"

    def choose_output_dir(self):
        d = filedialog.askdirectory(title="เลือกโฟลเดอร์ผลลัพธ์")
        if d:
            try:
                v2_output_folder(Path(d) / "placeholder.png", d)
            except ValueError as exc:
                messagebox.showerror(APP_NAME, str(exc))
                return
            self.output_dir_var.set(d)
            self.output_dir_label.configure(text=d)

    def _output_path(self, src: Path, settings: EnhanceSettings) -> Path:
        return v2_output_path(src, self.output_dir_var.get(), settings.export_format,
                              settings.color_mode, self._reserved_output_paths)

    @staticmethod
    def _settings_signature(settings, output_directory, effect_region_signature=()):
        """Snapshot all UI/print settings used for one batch of completed files.

        Never rely on the mutable Settings object itself: the user may move a
        slider or choose a new format/ICC/output folder after the first export.
        Per-file face/effect rectangles are assigned at enqueue; include the
        complete ROI map here so changing one file's protection forces a rerun.
        """
        return (type(settings).__qualname__,
                tuple((field.name, repr(getattr(settings, field.name)))
                      for field in fields(settings)),
                repr(effect_region_signature),
                str(output_directory))

    def _processing_active(self) -> bool:
        t = self._processing_thread
        return bool(t and t.is_alive())

    def _enqueue_jobs(self, indices, settings: EnhanceSettings) -> int:
        queued = 0
        with self._queue_lock:
            for idx in indices:
                if idx < 0 or idx >= len(self.files):
                    continue
                if idx == self._active_index or idx in self._queued_indices or idx in self._completed_indices:
                    continue
                src = self.files[idx]
                key = self._face_key(src)
                if key not in self._face_reviews:
                    self._scan_faces(src)
                    self._resume_after_faces = True
                    self._events.put(("row_status", idx, "รอตรวจจับ / ยืนยันใบหน้า"))
                    continue
                regions = self._face_reviews[key]
                effect_regions = self._effect_reviews.get(key, ())
                job_settings = replace(
                    settings,
                    face_regions=regions,
                    face_protection=bool(regions) and settings.face_protection,
                    v211_protected_effect_regions=effect_regions,
                )
                out = self._output_path(src, job_settings)
                self._reserved_output_paths.add(out)
                self._job_queue.put((idx, src, out, job_settings))
                self._queued_indices.add(idx)
                queued += 1
                self._events.put(("row_status", idx, "รอคิว"))
        return queued

    def _ensure_queue_worker(self):
        with self._queue_lock:
            if self._processing_thread and self._processing_thread.is_alive():
                return
            self._stop.clear()
            self._processing_started_at = time.monotonic()
            self._worker_generation += 1
            generation = self._worker_generation
            worker = threading.Thread(
                target=self._queue_worker,
                args=(generation,),
                daemon=True,
                name=f"NiyomSilpQueueWorker-{generation}",
            )
            self._processing_thread = worker
            worker.start()

    def _queue_worker(self, generation: int):
        stopped = False
        try:
            while not self._stop.is_set():
                try:
                    idx, src, out, settings = self._job_queue.get(timeout=0.20)
                except queue.Empty:
                    # Atomic hand-off: mark this worker idle while holding the
                    # same lock used by enqueue/start. A file added immediately
                    # after this point will see no active worker and start a new
                    # one instead of becoming an orphaned queued job.
                    with self._queue_lock:
                        if self._job_queue.empty():
                            if (
                                generation == self._worker_generation
                                and threading.current_thread() is self._processing_thread
                            ):
                                self._processing_thread = None
                                self._active_index = None
                            break
                    continue

                try:
                    with self._queue_lock:
                        self._queued_indices.discard(idx)
                        self._active_index = idx

                    self._events.put(("row_status", idx, "กำลังประมวลผล…"))

                    def pcb(v, msg, job_idx=idx):
                        file_progress = max(0, min(100, int(v)))
                        with self._queue_lock:
                            completed = len(self._completed_indices)
                        total_known = max(1, len(self.files))
                        overall = int(((completed + file_progress / 100.0) / total_known) * 100)
                        self._events.put((
                            "progress",
                            max(0, min(100, overall)),
                            f"ไฟล์ {job_idx + 1}/{total_known}: {msg}",
                            job_idx,
                            file_progress,
                        ))

                    result = self.pipeline.process(
                        src,
                        out,
                        settings,
                        progress=pcb,
                        cancel=self._stop.is_set,
                        use_ai=True,
                    )
                    with self._queue_lock:
                        self._completed_indices.add(idx)
                    self._events.put(("row_status", idx, "เสร็จแล้ว"))
                    self._events.put(("result_done", idx, str(out), result))
                except InterruptedError:
                    stopped = True
                    self._events.put(("row_status", idx, "หยุดแล้ว"))
                    break
                except Exception as exc:
                    self._events.put(("row_status", idx, f"ผิดพลาด: {exc}"))
                finally:
                    with self._queue_lock:
                        if self._active_index == idx:
                            self._active_index = None
                        self._reserved_output_paths.discard(out)
                    self._job_queue.task_done()
        finally:
            stopped = stopped or self._stop.is_set()

            if stopped:
                # Drop stale pending jobs after Stop. A later Start builds a new
                # clean queue from the current file list/settings.
                while True:
                    try:
                        idx, _src, _out, _settings = self._job_queue.get_nowait()
                    except queue.Empty:
                        break
                    with self._queue_lock:
                        self._queued_indices.discard(idx)
                        self._reserved_output_paths.discard(_out)
                    self._events.put(("row_status", idx, "หยุดแล้ว"))
                    self._job_queue.task_done()

            with self._queue_lock:
                # Never let an older finishing worker erase state belonging to
                # a newer worker that may have started during the hand-off.
                if (
                    generation == self._worker_generation
                    and threading.current_thread() is self._processing_thread
                ):
                    self._processing_thread = None
                    self._active_index = None

                # Do not clear _queued_indices globally here. Each job removes
                # its own index when it starts, and Stop removes pending jobs.
                # Global clear was the source of cross-worker queue corruption.

            self._events.put(("all_done", stopped, generation))

    def start_processing(self):
        if not self.files:
            messagebox.showinfo(APP_NAME, "กรุณาเพิ่มภาพก่อน")
            return
        try:
            requested_scale = parse_scale(self.scale_var.get())
        except Exception:
            requested_scale = 1
        # All optional assists share this existing selector; the four native
        # engines remain automatic after the accepted V2/GFPGAN output.
        chosen_model = (
            "v2_nafnet_deblur" if self.v211_photo_model_var.get().startswith("V2 + NAFNet ")
            else "v2_swinir_pre" if self.v211_photo_model_var.get().startswith("V2 + SwinIR ")
            else "v2_hat_assist" if self.v211_photo_model_var.get().startswith("V2 + HAT Assist")
            else "real_esrgan"
        )
        if requested_scale > 1 and not self.pipeline.selected_model_available(chosen_model):
            if chosen_model == "v2_hat_assist":
                from .v211_hat_engine import checkpoint_path, validate_checkpoint
                checkpoint = checkpoint_path()
                if not self.pipeline.selected_model_available("real_esrgan"):
                    reason = "ไม่พบโมเดล Real-ESRGAN หลักของ V2"
                else:
                    try:
                        validate_checkpoint(checkpoint)
                        from spandrel import ImageModelDescriptor, ModelLoader
                        reason = "ไม่พบ HAT loader ที่พร้อมใช้งานในโปรแกรม"
                    except (ImportError, OSError, RuntimeError, ValueError) as exc:
                        reason = str(exc)
                messagebox.showerror(
                    APP_NAME,
                    "V2 + HAT Assist ยังไม่พร้อมใช้งาน\n"
                    + reason
                    + "\n\nไฟล์โมเดลที่ต้องจัดเตรียมเองและผ่าน SHA256:\n"
                    + str(checkpoint)
                    + "\n\nระบบจะไม่ดาวน์โหลดหรือบรรจุ HAT weights อัตโนมัติ\n"
                    "V2 เดิมและ AI ทั้ง 4 ยังคงเป็นเส้นทางหลักเมื่อเลือก V2 Real-ESRGAN",
                )
                return
            if chosen_model == "v2_nafnet_deblur":
                # NAFNet is an unrelated optional photo-deblur checkpoint,
                # NOT one of the four native AI engines. Do not silently
                # download its weights, or strand the user at a hard error.
                from .v211_nafnet_deblur import (
                    nafnet_checkpoint_path, verify_nafnet_checkpoint
                )
                checkpoint = nafnet_checkpoint_path()
                if not self.pipeline.selected_model_available("real_esrgan"):
                    messagebox.showerror(
                        APP_NAME,
                        "ไม่พบโมเดล Real-ESRGAN หลักของ V2\n\n"
                        "ต้องซ่อมชุดโมเดล V2 ก่อนเริ่มประมวลผล",
                    )
                    return
                try:
                    verify_nafnet_checkpoint(checkpoint)
                    reason = "ไม่สามารถเปิดใช้โหมด NAFNet ได้"
                except (OSError, RuntimeError, ValueError) as exc:
                    reason = str(exc)
                approved = messagebox.askyesno(
                    APP_NAME,
                    "โหมด V2 + NAFNet Deblur ยังไม่พร้อมใช้งาน\n"
                    + reason
                    + "\n\nตำแหน่งไฟล์ NAFNet ที่ต้องใช้:\n"
                    + str(checkpoint)
                    + "\n\nต้องการเปลี่ยนกลับไปใช้ V2 Real-ESRGAN (เดิม) "
                    "แล้วดำเนินการประมวลผลต่อหรือไม่?\n\n"
                    "ระบบ AI 4 ตัวแยกจาก NAFNet และจะทำงานเองเมื่อมีโมเดลครบ "
                    "และไฟล์ตรงเงื่อนไข 2×",
                )
                if not approved:
                    return
                self.v211_photo_model_var.set("V2 Real-ESRGAN (เดิม)")
                chosen_model = "real_esrgan"
            else:
                guidance = (
                    "V2 + SwinIR Pre-Restore ต้องมี Real-ESRGAN V2 และโมเดล SwinIR ที่ตรวจสอบแล้ว\n\n"
                    "โปรดติดตั้งโมเดลเสริมเฉพาะที่ต้องใช้ ไม่ดาวน์โหลดอัตโนมัติ"
                    if chosen_model == "v2_swinir_pre" else
                    "ไม่พบโมเดล Real-ESRGAN ของ NiyomSilp Design Engine\n\n"
                    "โปรแกรมจะไม่ fallback ไปใช้ NCNN หรือ Lanczos แทน"
                )
                messagebox.showerror(APP_NAME, guidance)
                return
        if self.color_mode_var.get() == "CMYK":
            if self.format_var.get() == "PNG":
                messagebox.showerror(
                    APP_NAME,
                    "PNG ไม่รองรับ CMYK\n\nกรุณาเลือก TIFF, JPG หรือ PDF สำหรับงาน CMYK"
                )
                return
            icc_path = self.icc_profile_path_var.get().strip()
            if not icc_path or not Path(icc_path).is_file():
                messagebox.showerror(
                    APP_NAME,
                    "กรุณาเลือก ICC / ICM Profile สำหรับ CMYK ก่อนเริ่มประมวลผล"
                )
                return

        try:
            settings = self._settings()
        except Exception as exc:
            messagebox.showerror(APP_NAME, f"ค่าการตั้งค่าไม่ถูกต้อง: {exc}")
            return

        effect_signature = getattr(self, "_effect_region_signature", lambda: ())()
        signature = self._settings_signature(
            settings, self.output_dir_var.get(), effect_signature
        )
        if self._processing_active() or self._queued_indices:
            if self._completed_signature is not None and signature != self._completed_signature:
                # Do not mix two independent slider configurations within one
                # GPU/CPU batch. The user can rerun after the current job ends.
                self._set_status(
                    "กำลังประมวลผลด้วยค่าเดิมอยู่ กรุณารอให้เสร็จ แล้วกดประมวลผลอีกครั้งเพื่อใช้ค่าใหม่"
                )
                return
        elif signature != self._completed_signature:
            # New slider values, scale, DPI, ICC, format, face options or
            # destination require a fresh output even for the same input.
            # Keep previous output files intact; v2_output_path allocates a
            # unique filename on the next run for comparison.
            completed_before = tuple(self._completed_indices)
            self._completed_indices.clear()
            self._completed_signature = signature
            for idx in completed_before:
                if self.tree.exists(str(idx)):
                    values = list(self.tree.item(str(idx), "values"))
                    while len(values) < 6:
                        values.append("")
                    values[3:6] = ["รอประมวลผลค่าใหม่", "0%", "—"]
                    self.tree.item(str(idx), values=values)

        if any(self._face_key(path) not in self._face_reviews for i,path in enumerate(self.files)
               if i not in self._completed_indices):
            self._resume_after_faces = True
            for i,path in enumerate(self.files):
                if i not in self._completed_indices:
                    self._scan_faces(path)
            self._set_status("กำลังตรวจจับใบหน้า • รอเลือกและยืนยันก่อนเริ่มงาน")
            return
        self._active_settings = replace(settings)
        self.progress["value"] = 0

        # Pressing Process again never creates another ARM/CUDA worker. It only
        # adds currently-unfinished files to the existing scheduler.
        pending = [
            i for i in range(len(self.files))
            if i not in self._completed_indices
        ]
        try:
            queued = self._enqueue_jobs(pending, self._active_settings)
        except ValueError as exc:
            self._active_settings = None
            messagebox.showerror(APP_NAME, str(exc))
            return

        if queued:
            self._ensure_queue_worker()

        if self._processing_active():
            if queued:
                self._set_status(f"เพิ่มเข้าคิว {queued} ไฟล์ • NiyomSilp Design Engine กำลังทำงาน")
            else:
                self._set_status("NiyomSilp Design Engine กำลังทำงาน • ไม่มีไฟล์ซ้ำถูกเพิ่มเข้าคิว")
        elif not queued:
            # All files are already complete; do not spin up an empty worker.
            self._active_settings = None
            self._set_status("ไม่มีไฟล์ใหม่ที่รอประมวลผล")

    def stop_processing(self):
        self._resume_after_faces = False
        self._stop.set()
        self._set_status("กำลังหยุด…")

    def open_output_folder(self):
        if self.current_index is None or not self.files:
            if not self.output_dir_var.get():
                return
            source = Path(self.output_dir_var.get()) / "untitled.png"
        else:
            source = self.files[self.current_index]
        try:
            p = v2_output_folder(source, self.output_dir_var.get())
            p.mkdir(parents=True, exist_ok=True)
            if os.name == "nt":
                os.startfile(p)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                os.system(f'open "{p}"')
            else:
                os.system(f'xdg-open "{p}" >/dev/null 2>&1 &')
        except Exception as exc:
            messagebox.showerror(APP_NAME, str(exc))

    def _offer_v211_four_ai_setup(self):
        """Ask once before any network access; V2 remains available on No/failure."""
        if self._v211_setup_prompted:
            return
        self._v211_setup_prompted = True
        if os.name != "nt":
            return
        try:
            from .v211_auto_setup import initial_setup_state, record_setup_declined
            state = initial_setup_state()
        except Exception:
            self._set_status("ตรวจสอบสถานะ AI 4 ตัวไม่สำเร็จ • V2 ยังใช้งานได้")
            return

        status = state.get("status")
        if status == "already_installed":
            self._set_status("AI 4: ไฟล์/Manifest ผ่าน • รอยืนยัน GPU เมื่อประมวลผล")
            return
        if status == "declined":
            return
        if status in {"invalid_existing_manifest", "invalid_decline_marker"}:
            self._set_status("AI 4 ตัว: ข้อมูลติดตั้งเดิมไม่ผ่านการตรวจ • ใช้ V2 เดิม")
            messagebox.showwarning(
                APP_NAME,
                "พบข้อมูลติดตั้ง AI 4 ตัวที่ตรวจสอบไม่ได้\n"
                "ระบบจะไม่ดาวน์โหลดทับหรือแก้ไขข้อมูลเดิมโดยอัตโนมัติ\n\n"
                "NiyomSilp V2 ยังใช้งานได้ตามปกติ",
                parent=self,
            )
            return
        if status != "needs_consent":
            return

        accepted = messagebox.askyesno(
            APP_NAME + " · V2.1.1",
            "ต้องการดาวน์โหลดและติดตั้ง AI ทั้ง 4 ตัวจากต้นทางทางการหรือไม่?\n\n"
            "• Real-ESRGAN, Waifu2x, Real-CUGAN และ Anime4KCPP\n"
            "• จัดเก็บในโปรไฟล์ Windows นี้ และใช้แบบออฟไลน์ได้หลังติดตั้ง\n"
            "• จะเริ่มดาวน์โหลดเมื่อกด Yes เท่านั้น\n"
            "• ไม่มีการอัปโหลดภาพลูกค้า และไม่แก้ไข V1 / V2 Stable\n\n"
            "หากเลือก No จะไม่ถามซ้ำในครั้งถัดไป",
            parent=self,
            default=messagebox.NO,
        )
        if not accepted:
            try:
                record_setup_declined()
            except Exception:
                self._set_status("ข้ามการติดตั้ง AI 4 ตัว • V2 ยังใช้งานได้")
            else:
                self._set_status("ข้ามการติดตั้ง AI 4 ตัว • V2 ยังใช้งานได้")
            return
        self._start_v211_four_ai_setup()

    def _start_v211_four_ai_setup(self):
        if self._v211_setup_running:
            return
        self._v211_setup_running = True
        self._set_status("กำลังดาวน์โหลดและตรวจสอบ AI ทั้ง 4 ตัว • V2 ยังใช้งานได้")

        def worker():
            try:
                from .v211_setup_cli import provision_after_user_consent
                report = provision_after_user_consent(consent=True)
            except Exception as exc:
                try:
                    from .v211_setup_cli import safe_failure_detail
                    failure = safe_failure_detail(exc)
                except Exception:
                    failure = "setup_failed"
                self._events.put(("four_ai_setup_failed", failure))
            else:
                self._events.put(("four_ai_setup_done", report))

        self._v211_setup_thread = threading.Thread(
            target=worker,
            name="v211-four-ai-first-launch-setup",
            daemon=True,
        )
        self._v211_setup_thread.start()

    def _set_status(self, text: str):
        self.status_label.configure(text=text)

    def _drain_events(self):
        try:
            while True:
                ev = self._events.get_nowait()
                kind = ev[0]
                if kind == "progress":
                    self.progress["value"] = ev[1]
                    self._set_status(ev[2])
                    if len(ev) >= 5:
                        idx, file_progress = ev[3], ev[4]
                        if self.tree.exists(str(idx)):
                            vals = list(self.tree.item(str(idx), "values"))
                            while len(vals) < 6:
                                vals.append("")
                            bars = max(0, min(10, round(file_progress / 10)))
                            vals[4] = f"{'█' * bars}{'░' * (10 - bars)}  {file_progress}%"
                            self.tree.item(str(idx), values=vals)
                elif kind == "cuda_compatibility":
                    report = ev[1] if len(ev) > 1 and isinstance(ev[1], dict) else {}
                    warning_text, warning_colour = format_cuda_driver_status(report)
                    self.runtime_warning_label.configure(text=warning_text, fg=warning_colour)
                elif kind == "row_status":
                    i, st = ev[1], ev[2]
                    if self.tree.exists(str(i)):
                        vals = list(self.tree.item(str(i), "values"))
                        while len(vals) < 6:
                            vals.append("")
                        vals[3] = st
                        if st == "เสร็จแล้ว":
                            vals[4] = "100%"
                        self.tree.item(str(i), values=vals)
                elif kind == "face_scan_done":
                    self._face_scan_done(*ev[1:])
                elif kind == "preview_done":
                    _, generation, preview_index, path = ev
                    if generation == self._preview_generation and preview_index == self.current_index:
                        self._last_result = Path(path)
                        self.right_caption.configure(text="ตัวอย่างเกลี่ยสี/ขอบ • ยังไม่รวม AI หรือ CMYK")
                        self._refresh_preview_images()
                elif kind == "preview_error":
                    _, generation, preview_index, error = ev
                    if generation == self._preview_generation and preview_index == self.current_index:
                        self.right_caption.configure(text="Preview ผิดพลาด: " + error)
                elif kind == "four_ai_setup_done":
                    self._v211_setup_running = False
                    report = ev[1] if len(ev) > 1 and isinstance(ev[1], dict) else {}
                    from .v211_auto_setup import setup_report_assets_verified
                    if setup_report_assets_verified(report):
                        self._set_status("ติดตั้ง/ตรวจ SHA256 และ Manifest AI ทั้ง 4 แล้ว • รอยืนยัน GPU")
                        messagebox.showinfo(
                            APP_NAME,
                            "ดาวน์โหลดและตรวจสอบ archive, executable, model files และ Manifest ของ AI ทั้ง 4 ตัวเรียบร้อยแล้ว\n\n"
                            "ผลนี้ยืนยันเฉพาะการติดตั้งและไฟล์เท่านั้น ยังไม่ได้ยืนยันว่า native inference ใช้ GPU บนเครื่องนี้ได้ครบ 4 ตัว\n"
                            "ยังไม่ใช่การรับรองคุณภาพภาพหรือผล A/B เทียบ V2\n\n"
                            "ไฟล์งาน V2 เดิมยังคงเป็น Master",
                            parent=self,
                        )
                    else:
                        self._set_status("AI 4 ตัว: ผลตรวจติดตั้งไม่ครบ • ใช้ V2 เดิม")
                        messagebox.showwarning(
                            APP_NAME,
                            "ผลตรวจติดตั้ง AI ทั้ง 4 ตัวไม่ครบ\n"
                            "ระบบจะไม่เปิดใช้ Four-Engine QA และ V2 เดิมยังใช้งานได้",
                            parent=self,
                        )
                elif kind == "four_ai_setup_failed":
                    self._v211_setup_running = False
                    code = str(ev[1]) if len(ev) > 1 else "setup_failed"
                    self._set_status("ติดตั้ง AI 4 ตัวไม่สำเร็จ • V2 ยังใช้งานได้")
                    messagebox.showerror(
                        APP_NAME,
                        "ไม่สามารถดาวน์โหลดและตรวจสอบ AI ทั้ง 4 ตัวได้\n"
                        "V2 เดิมยังใช้งานได้ และไม่มีการเปลี่ยนไฟล์งานที่อนุมัติแล้ว\n\n"
                        "รายละเอียด: " + code,
                        parent=self,
                    )
                elif kind == "result_done":
                    _, idx, path, result = ev
                    face = result.get("face_protection") or {}
                    face_text = ""
                    face_warnings = [
                        item for item in face.get("face_audit", [])
                        if not item.get("heuristic_pass", True)
                    ]
                    if face.get("enabled"):
                        if face.get("applied"):
                            face_text = f" • Face {face.get('face_count', 0)}"
                        elif face.get("skipped_reason"):
                            face_text = " • Face ข้าม"
                        else:
                            face_text = " • ไม่พบใบหน้า"
                    if face_warnings:
                        face_text = f" • Face QA เตือน {len(face_warnings)}"

                    four_ai_result = result.get("four_engine_research")
                    four_ai = four_ai_result or {}
                    qa_file = four_ai.get("four_engine_fusion_output")
                    qa_file_exists = bool(qa_file and Path(qa_file).is_file())
                    ai_ui_status = four_engine_ui_status(
                        four_ai.get("status"),
                        qa_file_exists=qa_file_exists if four_ai_result is not None else None,
                    )

                    if self.tree.exists(str(idx)):
                        vals = list(self.tree.item(str(idx), "values"))
                        while len(vals) < 6:
                            vals.append("")
                        row_status = ai_ui_status["row"] if ai_ui_status else "สำเร็จ"
                        vals[5] = str(row_status) + face_text
                        self.tree.item(str(idx), values=vals)

                    if idx == self.current_index:
                        show_ai_preview = four_engine_preview_allowed(
                            qa_file_exists,
                            four_ai.get("status"),
                        )
                        # Display the real combined four-AI pixels on the right
                        # only after all candidate processes and fusion succeed.
                        # The saved V2 print export remains at the chosen path.
                        self._last_result = Path(qa_file) if show_ai_preview else Path(path)
                        caption = f"ผลลัพธ์จริง: {result['output_size'][0]:,} × {result['output_size'][1]:,} px"
                        if show_ai_preview:
                            caption += " • " + four_engine_preview_caption(four_ai.get("status"))
                        elif ai_ui_status is not None:
                            caption += " • " + str(ai_ui_status["caption"])
                        elif four_ai.get("status") == "four_engine_applied_to_v2_raster":
                            caption += " • AI 4 ตัวเสริมผลลัพธ์แล้ว (ยังไม่รับรองคุณภาพ)"
                        elif four_ai.get("status") == "models_not_installed":
                            caption += " • AI 4 ตัว: ยังไม่มีโมเดลที่ติดตั้งสำหรับ V2.1.1"
                        elif four_ai.get("status") == "face_protection_v2_only":
                            caption += " • AI 4 ตัว: ข้ามเพื่อปกป้องใบหน้าเมื่อไม่มีขอบเขตใบหน้าที่ยืนยัน • ใช้ภาพ V2 เดิม"
                        elif four_ai.get("status") == "large_image_tiling_pending":
                            caption += " • AI 4 ตัว: งานใหญ่ยังไม่รองรับ • ใช้ภาพ V2 เดิม"
                        elif four_ai.get("status") == "cancelled":
                            caption += " • AI 4 ตัว: ยกเลิกแล้ว • ไฟล์ V2 เดิมยังอยู่"
                        elif four_ai.get("status") in (
                            "auxiliary_image_too_large", "auxiliary_engine_scale_mismatch",
                            "unsupported_output_format", "unsupported_source_format",
                            "unsupported_source_mode", "unsupported_colour_mode",
                        ):
                            caption += " • AI 4 ตัว: สเกล/รูปแบบนี้ยังไม่รองรับ • ใช้ภาพ V2 เดิม"
                        elif four_ai.get("status") in (
                            "error", "incomplete_four_engine_candidates",
                            "candidate_research_complete", "four_engine_error",
                            "four_engine_incomplete", "four_engine_no_pixel_effect",
                        ):
                            caption += " • AI 4 ตัว: ยังไม่สร้าง QA ครบ • ใช้ภาพ V2 เดิม"
                        if result["output_size"][0] < result["original_size"][0] or result["output_size"][1] < result["original_size"][1]:
                            caption += " • ลดพิกเซลตามขนาด/DPI ที่ตั้ง"
                        if face.get("enabled"):
                            if face.get("applied"):
                                caption += f" • Face Protect {face.get('face_count', 0)} ใบหน้า"
                            elif face.get("skipped_reason"):
                                caption += f" • {face.get('skipped_reason')}"
                            else:
                                caption += " • ไม่พบใบหน้า"
                        if face_warnings:
                            caption += (
                                f" • Face QA เตือน {len(face_warnings)} ใบหน้า"
                                " ตรวจตา/ปาก/ตัวบุคคล และลองปรับความแรงแล้วประมวลผลซ้ำ"
                            )
                        self.right_caption.configure(text=caption)
                        self._refresh_preview_images()
                elif kind == "all_done":
                    stopped = ev[1]
                    generation = ev[2] if len(ev) > 2 else self._worker_generation

                    # A newer worker may already be running because a new file
                    # arrived during the old worker's shutdown hand-off.
                    # Ignore stale completion so it cannot reset settings/status.
                    if generation != self._worker_generation:
                        continue

                    self.progress["value"] = 100 if not stopped else self.progress["value"]
                    self._processing_started_at = None
                    self._active_settings = None
                    self._set_status("หยุดแล้ว" if stopped else "ประมวลผลไฟล์ทั้งหมดเสร็จแล้ว")
        except queue.Empty:
            pass
        self.after(80, self._drain_events)


def main():
    app = App()
    app.mainloop()


if __name__ == "__main__":
    main()
