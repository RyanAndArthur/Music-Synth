#!/usr/bin/env python3
"""
MusicLibrary Windows 桌面图形界面 (CustomTkinter v1.0.1+)
支持：
  1. 批量整理入库（联网匹配歌词、元信息、风格标签、封面，统一命名归档；支持独立子文件夹与平铺原地整理）
  2. 曲库检索管理（按歌名 / 歌手 / 风格 / 歌词检索，封面预览，播放、定位、查歌词、编辑风格、清理失效记录）
  3. 路径与参数可视化配置（自动同步防漏存，严格保留便携相对路径，适配跨电脑 U 盘/拷贝使用）
"""

from __future__ import annotations

import base64
import copy
import io
import os
import queue
import subprocess
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any

import customtkinter as ctk
from PIL import Image

from app_config import (
    DEFAULT_CONFIG,
    get_app_dir,
    load_or_init_config,
    resolve_app_path,
    save_config,
)
from db import (
    connect_db,
    list_all_styles,
    normalize_storage_path,
    rebuild_index_from_library,
    remove_missing_songs,
    search_songs,
    update_song_styles,
)
from organize_music import SongMetadata, format_unified_name, run_organize_batch
from version import APP_NAME, __version__

FONT_FAMILY = "Microsoft YaHei UI"
CONFLICT_DISPLAY_TO_KEY = {
    "跳过重复音频，自动补齐缺失歌词/JSON并入库 (skip)": "skip",
    "覆盖已存在歌曲并重写标签/歌词 (overwrite)": "overwrite",
    "自动编号保留多份 (rename)": "rename",
}
CONFLICT_KEY_TO_DISPLAY = {v: k for k, v in CONFLICT_DISPLAY_TO_KEY.items()}


def format_duration(ms: int) -> str:
    if not ms or ms <= 0:
        return "-"
    sec = ms // 1000
    return f"{sec // 60:02d}:{sec % 60:02d}"


def parse_duration_for_sort(val: str) -> int:
    if not val or val == "-" or ":" not in val:
        return -1
    try:
        m, s = val.split(":", 1)
        return int(m) * 60 + int(s)
    except Exception:
        return -1


def extract_cover_image(audio_path: Path, folder_path: Path, size: tuple[int, int] = (92, 92)) -> Image.Image | None:
    """优先从音频内嵌标签（MP3 / FLAC / M4A / OGG / OPUS）或同目录同名封面图提取专辑封面。"""
    img_bytes: bytes | None = None

    if audio_path.is_file():
        ext = audio_path.suffix.lower()
        try:
            if ext == ".mp3":
                from mutagen.id3 import ID3

                tags = ID3(audio_path)
                apics = tags.getall("APIC")
                if apics:
                    img_bytes = apics[0].data
            elif ext == ".flac":
                from mutagen.flac import FLAC

                fl = FLAC(audio_path)
                if fl.pictures:
                    img_bytes = fl.pictures[0].data
            elif ext == ".m4a":
                from mutagen.mp4 import MP4

                mp4 = MP4(audio_path)
                covr = (mp4.tags or {}).get("covr")
                if covr:
                    img_bytes = bytes(covr[0])
            elif ext in (".ogg", ".opus"):
                import mutagen
                from mutagen.flac import Picture

                ogg = mutagen.File(audio_path)
                if ogg is not None and "metadata_block_picture" in ogg:
                    b64_data = ogg["metadata_block_picture"][0]
                    pic = Picture(base64.b64decode(b64_data))
                    img_bytes = pic.data
        except Exception:
            pass

    if img_bytes is None and folder_path.is_dir():
        candidates: list[Path] = []
        if audio_path.name:
            candidates.extend([audio_path.with_suffix(".jpg"), audio_path.with_suffix(".png")])
        candidates.extend([folder_path / "cover.jpg", folder_path / "cover.png", folder_path / "folder.jpg"])
        for cand in candidates:
            if cand.is_file():
                try:
                    img_bytes = cand.read_bytes()
                    break
                except Exception:
                    pass

    if not img_bytes:
        return None

    try:
        im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
        im.thumbnail(size, Image.Resampling.LANCZOS)
        return im
    except Exception:
        return None


class MusicLibraryApp(ctk.CTk):
    def __init__(self) -> None:
        super().__init__()

        self.app_dir = get_app_dir()
        self.cfg, self.cfg_path = load_or_init_config()
        self.current_page: str = ""
        self._loading_ui = False
        self._last_org_input_display = ""
        self._last_org_library_display = ""

        appearance = (self.cfg.get("ui") or {}).get("appearance_mode", "Dark")
        ctk.set_appearance_mode(appearance)
        ctk.set_default_color_theme("blue")

        self.title(f"{APP_NAME} v{__version__} — 本地音乐曲库整理与检索工具")
        self.geometry("1160x740")
        self.minsize(960, 640)

        self.ui_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.worker_thread: threading.Thread | None = None
        self.stop_event = threading.Event()
        self.is_running = False

        self.search_rows: list[dict[str, Any]] = []
        self.selected_song: dict[str, Any] = {}
        self.cover_ctk_image: ctk.CTkImage | None = None
        self.style_display_map: dict[str, str] = {}

        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        self._build_sidebar()
        self._build_pages()
        self._load_settings_into_ui()
        self._refresh_sidebar_stats()
        self._refresh_search_styles()
        self._run_search()
        self._show_page("organize")

        self.after(100, self._poll_ui_queue)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ==========================================================================
    # 侧边栏
    # ==========================================================================
    def _build_sidebar(self) -> None:
        self.sidebar = ctk.CTkFrame(self, width=200, corner_radius=0)
        self.sidebar.grid(row=0, column=0, sticky="nsew")
        self.sidebar.grid_rowconfigure(5, weight=1)

        ctk.CTkLabel(
            self.sidebar,
            text="🎵 MusicLibrary",
            font=ctk.CTkFont(family=FONT_FAMILY, size=20, weight="bold"),
        ).grid(row=0, column=0, padx=20, pady=(24, 4), sticky="w")

        ctk.CTkLabel(
            self.sidebar,
            text=f"v{__version__} · 刮削 · 统一命名 · 检索",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=("gray40", "gray65"),
        ).grid(row=1, column=0, padx=20, pady=(0, 20), sticky="w")

        self.nav_buttons: dict[str, ctk.CTkButton] = {}
        nav_items = [
            ("organize", "📥  批量整理入库"),
            ("search", "🔍  曲库检索管理"),
            ("settings", "⚙️  路径与参数设置"),
        ]
        for idx, (key, label) in enumerate(nav_items, start=2):
            btn = ctk.CTkButton(
                self.sidebar,
                text=label,
                anchor="w",
                height=42,
                corner_radius=8,
                font=ctk.CTkFont(family=FONT_FAMILY, size=14),
                fg_color="transparent",
                text_color=("gray15", "gray90"),
                hover_color=("gray82", "gray25"),
                command=lambda k=key: self._show_page(k),
            )
            btn.grid(row=idx, column=0, padx=14, pady=5, sticky="ew")
            self.nav_buttons[key] = btn

        self.stats_card = ctk.CTkFrame(self.sidebar, corner_radius=10)
        self.stats_card.grid(row=6, column=0, padx=14, pady=(10, 8), sticky="ew")

        self.lbl_total_songs = ctk.CTkLabel(
            self.stats_card,
            text="曲库收录：0 首",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13, weight="bold"),
        )
        self.lbl_total_songs.pack(padx=12, pady=(10, 2), anchor="w")

        self.lbl_cfg_hint = ctk.CTkLabel(
            self.stats_card,
            text=f"配置：{self.cfg_path.name}",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            text_color=("gray40", "gray65"),
        )
        self.lbl_cfg_hint.pack(padx=12, pady=(0, 10), anchor="w")

        theme_frame = ctk.CTkFrame(self.sidebar, fg_color="transparent")
        theme_frame.grid(row=7, column=0, padx=14, pady=(4, 18), sticky="ew")
        ctk.CTkLabel(
            theme_frame,
            text="界面外观：",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
        ).pack(side="left")

        self.opt_theme = ctk.CTkOptionMenu(
            theme_frame,
            values=["深色", "浅色"],
            width=86,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=self._on_change_theme,
        )
        current_mode = (self.cfg.get("ui") or {}).get("appearance_mode", "Dark")
        self.opt_theme.set("深色" if current_mode == "Dark" else "浅色")
        self.opt_theme.pack(side="right")

    def _build_pages(self) -> None:
        self.container = ctk.CTkFrame(self, fg_color="transparent")
        self.container.grid(row=0, column=1, sticky="nsew", padx=18, pady=16)
        self.container.grid_rowconfigure(0, weight=1)
        self.container.grid_columnconfigure(0, weight=1)

        self.pages: dict[str, ctk.CTkFrame] = {}
        self._build_organize_page()
        self._build_search_page()
        self._build_settings_page()

    def _show_page(self, page_key: str) -> None:
        # 离开设置页时，自动同步并保存设置页上的所有改动，彻底杜绝忘点保存按钮导致设置失效！
        if self.current_page == "settings" and page_key != "settings":
            self._collect_settings_ui_to_cfg(show_dialog=False)

        self.current_page = page_key
        for k, frame in self.pages.items():
            if k == page_key:
                frame.grid(row=0, column=0, sticky="nsew")
            else:
                frame.grid_forget()

        for k, btn in self.nav_buttons.items():
            if k == page_key:
                btn.configure(fg_color=("#3B8ED0", "#1F6AA5"), text_color="white")
            else:
                btn.configure(fg_color="transparent", text_color=("gray15", "gray90"))

        if page_key == "search":
            self._refresh_search_styles()
            self._run_search()
        elif page_key == "organize":
            self._sync_organize_path_labels()

    # ==========================================================================
    # 页面 1：批量整理入库
    # ==========================================================================
    def _build_organize_page(self) -> None:
        page = ctk.CTkFrame(self.container, fg_color="transparent")
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(3, weight=1)
        self.pages["organize"] = page

        ctk.CTkLabel(
            page,
            text="批量整理与联网匹配入库",
            font=ctk.CTkFont(family=FONT_FAMILY, size=22, weight="bold"),
        ).grid(row=0, column=0, sticky="w", pady=(0, 12))

        path_card = ctk.CTkFrame(page, corner_radius=10)
        path_card.grid(row=1, column=0, sticky="ew", pady=(0, 12))
        path_card.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(path_card, text="读取目录 (input)：", font=ctk.CTkFont(family=FONT_FAMILY, size=13, weight="bold")).grid(
            row=0, column=0, padx=(14, 8), pady=(12, 6), sticky="w"
        )
        self.var_org_input = tk.StringVar()
        ctk.CTkEntry(path_card, textvariable=self.var_org_input, font=ctk.CTkFont(family=FONT_FAMILY, size=12)).grid(
            row=0, column=1, padx=4, pady=(12, 6), sticky="ew"
        )
        ctk.CTkButton(
            path_card,
            text="选择目录",
            width=84,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=lambda: self._quick_pick_folder("input"),
        ).grid(row=0, column=2, padx=4, pady=(12, 6))
        ctk.CTkButton(
            path_card,
            text="打开",
            width=60,
            fg_color="gray40",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=lambda: self._open_configured_folder("input"),
        ).grid(row=0, column=3, padx=(4, 14), pady=(12, 6))

        ctk.CTkLabel(path_card, text="存储目录 (library)：", font=ctk.CTkFont(family=FONT_FAMILY, size=13, weight="bold")).grid(
            row=1, column=0, padx=(14, 8), pady=(6, 12), sticky="w"
        )
        self.var_org_library = tk.StringVar()
        ctk.CTkEntry(path_card, textvariable=self.var_org_library, font=ctk.CTkFont(family=FONT_FAMILY, size=12)).grid(
            row=1, column=1, padx=4, pady=(6, 12), sticky="ew"
        )
        ctk.CTkButton(
            path_card,
            text="选择目录",
            width=84,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=lambda: self._quick_pick_folder("library"),
        ).grid(row=1, column=2, padx=4, pady=(6, 12))
        ctk.CTkButton(
            path_card,
            text="打开",
            width=60,
            fg_color="gray40",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=lambda: self._open_configured_folder("library"),
        ).grid(row=1, column=3, padx=(4, 14), pady=(6, 12))

        ctrl_card = ctk.CTkFrame(page, corner_radius=10)
        ctrl_card.grid(row=2, column=0, sticky="ew", pady=(0, 12))
        ctrl_card.grid_columnconfigure(0, weight=1)

        btn_row = ctk.CTkFrame(ctrl_card, fg_color="transparent")
        btn_row.grid(row=0, column=0, padx=14, pady=(12, 8), sticky="ew")

        self.btn_start = ctk.CTkButton(
            btn_row,
            text="▶  开始批量整理入库",
            height=40,
            width=190,
            font=ctk.CTkFont(family=FONT_FAMILY, size=14, weight="bold"),
            fg_color="#2E8B57",
            hover_color="#236B43",
            command=self._start_organize_folder,
        )
        self.btn_start.pack(side="left", padx=(0, 10))

        self.btn_pick_files = ctk.CTkButton(
            btn_row,
            text="📄  选指定歌曲入库",
            height=40,
            width=155,
            font=ctk.CTkFont(family=FONT_FAMILY, size=13),
            command=self._start_organize_selected_files,
        )
        self.btn_pick_files.pack(side="left", padx=(0, 10))

        self.btn_stop = ctk.CTkButton(
            btn_row,
            text="■  停止",
            height=40,
            width=86,
            fg_color="#B22222",
            hover_color="#8B1A1A",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13),
            state="disabled",
            command=self._stop_organize,
        )
        self.btn_stop.pack(side="left", padx=(0, 14))

        self.var_org_recursive = tk.BooleanVar(value=True)
        self.chk_org_recursive = ctk.CTkCheckBox(
            btn_row,
            text="包含子文件夹",
            variable=self.var_org_recursive,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=self._on_toggle_quick_recursive,
        )
        self.chk_org_recursive.pack(side="left", padx=(0, 12))

        self.var_org_per_song = tk.BooleanVar(value=True)
        self.chk_org_per_song = ctk.CTkCheckBox(
            btn_row,
            text="每首歌建子文件夹",
            variable=self.var_org_per_song,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=self._on_toggle_quick_per_song,
        )
        self.chk_org_per_song.pack(side="left", padx=(0, 10))

        ctk.CTkButton(
            btn_row,
            text="清空日志",
            height=34,
            width=78,
            fg_color="gray40",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=self._clear_log,
        ).pack(side="right")

        self.lbl_progress = ctk.CTkLabel(
            ctrl_card,
            text="准备就绪：支持新目录归档或读取=存储原地整理；关闭「每首歌建子文件夹」时会在单目录生成同名 .mp3 + .lrc + .json 并入库。",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=("gray35", "gray70"),
        )
        self.lbl_progress.grid(row=1, column=0, padx=14, pady=(0, 4), sticky="w")

        self.progress_bar = ctk.CTkProgressBar(ctrl_card, height=12)
        self.progress_bar.grid(row=2, column=0, padx=14, pady=(0, 12), sticky="ew")
        self.progress_bar.set(0.0)

        self.log_box = ctk.CTkTextbox(
            page,
            font=ctk.CTkFont(family="Consolas", size=12),
            corner_radius=10,
            wrap="word",
        )
        self.log_box.grid(row=3, column=0, sticky="nsew")
        self.log_box.configure(state="disabled")

        self.log_box._textbox.tag_config("success", foreground="#4CD964")
        self.log_box._textbox.tag_config("warn", foreground="#FFB347")
        self.log_box._textbox.tag_config("error", foreground="#FF6B6B")
        self.log_box._textbox.tag_config("info", foreground="#A0C4FF")

    # ==========================================================================
    # 页面 2：曲库检索管理
    # ==========================================================================
    def _build_search_page(self) -> None:
        page = ctk.CTkFrame(self.container, fg_color="transparent")
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(2, weight=1)
        self.pages["search"] = page

        ctk.CTkLabel(
            page,
            text="本地曲库检索与管理",
            font=ctk.CTkFont(family=FONT_FAMILY, size=22, weight="bold"),
        ).grid(row=0, column=0, sticky="w", pady=(0, 12))

        filter_card = ctk.CTkFrame(page, corner_radius=10)
        filter_card.grid(row=1, column=0, sticky="ew", pady=(0, 12))
        for c in (1, 3, 5, 7):
            filter_card.grid_columnconfigure(c, weight=1)

        ctk.CTkLabel(filter_card, text="歌名：", font=ctk.CTkFont(family=FONT_FAMILY, size=12)).grid(
            row=0, column=0, padx=(12, 4), pady=12, sticky="e"
        )
        self.ent_s_title = ctk.CTkEntry(filter_card, placeholder_text="如：晚风", font=ctk.CTkFont(family=FONT_FAMILY, size=12))
        self.ent_s_title.grid(row=0, column=1, padx=4, pady=12, sticky="ew")
        self.ent_s_title.bind("<Return>", lambda _e: self._run_search())

        ctk.CTkLabel(filter_card, text="歌手：", font=ctk.CTkFont(family=FONT_FAMILY, size=12)).grid(
            row=0, column=2, padx=(8, 4), pady=12, sticky="e"
        )
        self.ent_s_artist = ctk.CTkEntry(filter_card, placeholder_text="如：白小白", font=ctk.CTkFont(family=FONT_FAMILY, size=12))
        self.ent_s_artist.grid(row=0, column=3, padx=4, pady=12, sticky="ew")
        self.ent_s_artist.bind("<Return>", lambda _e: self._run_search())

        ctk.CTkLabel(filter_card, text="风格：", font=ctk.CTkFont(family=FONT_FAMILY, size=12)).grid(
            row=0, column=4, padx=(8, 4), pady=12, sticky="e"
        )
        self.cmb_s_style = ctk.CTkComboBox(
            filter_card,
            values=["全部风格"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=lambda _v: self._run_search(),
        )
        self.cmb_s_style.set("全部风格")
        self.cmb_s_style.grid(row=0, column=5, padx=4, pady=12, sticky="ew")
        self.cmb_s_style.bind("<Return>", lambda _e: self._run_search())

        ctk.CTkLabel(filter_card, text="综合/歌词：", font=ctk.CTkFont(family=FONT_FAMILY, size=12)).grid(
            row=0, column=6, padx=(8, 4), pady=12, sticky="e"
        )
        self.ent_s_kw = ctk.CTkEntry(filter_card, placeholder_text="搜专辑或歌词", font=ctk.CTkFont(family=FONT_FAMILY, size=12))
        self.ent_s_kw.grid(row=0, column=7, padx=4, pady=12, sticky="ew")
        self.ent_s_kw.bind("<Return>", lambda _e: self._run_search())

        btn_bar = ctk.CTkFrame(filter_card, fg_color="transparent")
        btn_bar.grid(row=1, column=0, columnspan=8, padx=12, pady=(0, 10), sticky="ew")

        ctk.CTkButton(
            btn_bar,
            text="🔍 立即检索",
            width=110,
            font=ctk.CTkFont(family=FONT_FAMILY, size=13, weight="bold"),
            command=self._run_search,
        ).pack(side="left", padx=(0, 8))

        ctk.CTkButton(
            btn_bar,
            text="↺ 显示全部",
            width=96,
            fg_color="gray40",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=self._reset_search,
        ).pack(side="left", padx=(0, 8))

        ctk.CTkButton(
            btn_bar,
            text="🔄 重建本地索引",
            width=124,
            fg_color="gray40",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=self._reindex_library,
        ).pack(side="left", padx=(0, 8))

        ctk.CTkButton(
            btn_bar,
            text="🧹 清理失效记录",
            width=124,
            fg_color="gray40",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=self._clean_stale_records,
        ).pack(side="left")

        self.lbl_search_count = ctk.CTkLabel(
            btn_bar,
            text="匹配结果：0 首",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=("gray35", "gray70"),
        )
        self.lbl_search_count.pack(side="right")

        table_frame = ctk.CTkFrame(page, corner_radius=10)
        table_frame.grid(row=2, column=0, sticky="nsew", pady=(0, 12))
        table_frame.grid_rowconfigure(0, weight=1)
        table_frame.grid_columnconfigure(0, weight=1)

        self.tree_style = ttk.Style()
        self._apply_treeview_theme()

        cols = ("title", "artist", "styles", "album", "year", "duration", "lrc")
        self.tree = ttk.Treeview(table_frame, columns=cols, show="headings", selectmode="browse")
        headers = [
            ("title", "歌曲名", 210, "w"),
            ("artist", "歌手", 130, "w"),
            ("styles", "风格标签", 210, "w"),
            ("album", "专辑", 160, "w"),
            ("year", "年份", 60, "center"),
            ("duration", "时长", 65, "center"),
            ("lrc", "歌词", 55, "center"),
        ]
        for cid, text, width, anchor in headers:
            self.tree.heading(cid, text=text, command=lambda c=cid: self._sort_tree(c, False))
            self.tree.column(cid, width=width, anchor=anchor)

        scroll_y = ttk.Scrollbar(table_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll_y.set)
        self.tree.grid(row=0, column=0, sticky="nsew", padx=(8, 0), pady=8)
        scroll_y.grid(row=0, column=1, sticky="ns", pady=8, padx=(0, 6))

        self.tree.bind("<<TreeviewSelect>>", self._on_select_song)
        self.tree.bind("<Double-1>", lambda _e: self._play_selected())

        detail_card = ctk.CTkFrame(page, corner_radius=10, height=116)
        detail_card.grid(row=3, column=0, sticky="ew")
        detail_card.grid_columnconfigure(1, weight=1)

        self.lbl_cover = ctk.CTkLabel(
            detail_card,
            text="无封面",
            width=92,
            height=92,
            corner_radius=8,
            fg_color=("gray80", "gray22"),
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
        )
        self.lbl_cover.grid(row=0, column=0, rowspan=2, padx=12, pady=12)

        self.lbl_detail_title = ctk.CTkLabel(
            detail_card,
            text="点击上方列表中的歌曲查看详情（双击可直接播放）",
            font=ctk.CTkFont(family=FONT_FAMILY, size=15, weight="bold"),
            anchor="w",
        )
        self.lbl_detail_title.grid(row=0, column=1, padx=6, pady=(14, 2), sticky="ew")

        self.lbl_detail_meta = ctk.CTkLabel(
            detail_card,
            text="风格：-   |   专辑：-   |   路径：-",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=("gray35", "gray70"),
            anchor="w",
        )
        self.lbl_detail_meta.grid(row=1, column=1, padx=6, pady=(0, 12), sticky="ew")

        act_frame = ctk.CTkFrame(detail_card, fg_color="transparent")
        act_frame.grid(row=0, column=2, rowspan=2, padx=12, pady=12)

        self.btn_play = ctk.CTkButton(
            act_frame, text="▶ 播放", width=86, font=ctk.CTkFont(family=FONT_FAMILY, size=12), command=self._play_selected
        )
        self.btn_play.grid(row=0, column=0, padx=4, pady=4)

        self.btn_open_dir = ctk.CTkButton(
            act_frame,
            text="📂 打开目录",
            width=96,
            fg_color="gray40",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=self._open_selected_folder,
        )
        self.btn_open_dir.grid(row=0, column=1, padx=4, pady=4)

        self.btn_lyrics = ctk.CTkButton(
            act_frame,
            text="📝 查看歌词",
            width=86,
            fg_color="gray40",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=self._view_selected_lyrics,
        )
        self.btn_lyrics.grid(row=1, column=0, padx=4, pady=4)

        self.btn_edit_tags = ctk.CTkButton(
            act_frame,
            text="🏷️ 编辑风格",
            width=96,
            fg_color="#6A5ACD",
            hover_color="#5346A8",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=self._edit_selected_styles,
        )
        self.btn_edit_tags.grid(row=1, column=1, padx=4, pady=4)

    # ==========================================================================
    # 页面 3：路径与参数设置
    # ==========================================================================
    def _build_settings_page(self) -> None:
        page = ctk.CTkFrame(self.container, fg_color="transparent")
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(1, weight=1)
        self.pages["settings"] = page

        ctk.CTkLabel(
            page,
            text="路径与整理参数设置（切换页面时自动保存生效）",
            font=ctk.CTkFont(family=FONT_FAMILY, size=22, weight="bold"),
        ).grid(row=0, column=0, sticky="w", pady=(0, 12))

        scroll = ctk.CTkScrollableFrame(page, corner_radius=10)
        scroll.grid(row=1, column=0, sticky="nsew", pady=(0, 12))
        scroll.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            scroll,
            text="一、读取与存储路径（可选择任意盘符目录，支持便携相对路径；读取=存储时自动进入原地刮削模式）",
            font=ctk.CTkFont(family=FONT_FAMILY, size=14, weight="bold"),
        ).grid(row=0, column=0, columnspan=3, padx=12, pady=(10, 8), sticky="w")

        self.var_set_input = tk.StringVar()
        self.var_set_library = tk.StringVar()
        self.var_set_unmatched = tk.StringVar()
        self.var_set_db = tk.StringVar()

        path_rows = [
            (1, "待整理输入目录 (input)：", self.var_set_input, True),
            (2, "整理后曲库目录 (library)：", self.var_set_library, True),
            (3, "未命中归档目录 (unmatched)：", self.var_set_unmatched, True),
            (4, "SQLite 索引文件 (library.db)：", self.var_set_db, False),
        ]
        for row_idx, label, var, is_dir in path_rows:
            ctk.CTkLabel(scroll, text=label, font=ctk.CTkFont(family=FONT_FAMILY, size=13)).grid(
                row=row_idx, column=0, padx=(14, 8), pady=6, sticky="w"
            )
            ctk.CTkEntry(scroll, textvariable=var, font=ctk.CTkFont(family=FONT_FAMILY, size=12)).grid(
                row=row_idx, column=1, padx=4, pady=6, sticky="ew"
            )
            ctk.CTkButton(
                scroll,
                text="选择目录" if is_dir else "选择文件",
                width=88,
                font=ctk.CTkFont(family=FONT_FAMILY, size=12),
                command=lambda v=var, d=is_dir: self._browse_setting_path(v, d),
            ).grid(row=row_idx, column=2, padx=(4, 14), pady=6)

        ctk.CTkLabel(
            scroll,
            text="二、统一命名与目录结构",
            font=ctk.CTkFont(family=FONT_FAMILY, size=14, weight="bold"),
        ).grid(row=5, column=0, columnspan=3, padx=12, pady=(18, 8), sticky="w")

        ctk.CTkLabel(scroll, text="统一命名模板：", font=ctk.CTkFont(family=FONT_FAMILY, size=13)).grid(
            row=6, column=0, padx=(14, 8), pady=6, sticky="w"
        )
        self.cmb_pattern = ctk.CTkComboBox(
            scroll,
            values=[
                "{artist} - {title}",
                "{title} - {artist}",
                "{artist} - {title} ({year})",
                "{title} - {artist} - {album}",
            ],
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=lambda _v: (self._update_naming_preview(), self._auto_save_switch_change()),
        )
        self.cmb_pattern.grid(row=6, column=1, columnspan=2, padx=(4, 14), pady=6, sticky="ew")
        self.cmb_pattern.bind("<KeyRelease>", lambda _e: self._update_naming_preview())

        self.lbl_naming_preview = ctk.CTkLabel(
            scroll,
            text="命名预览：陈小春 - 街角的晚风.mp3",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=("#1F6AA5", "#66B2FF"),
        )
        self.lbl_naming_preview.grid(row=7, column=1, columnspan=2, padx=(4, 14), pady=(0, 8), sticky="w")

        ctk.CTkLabel(
            scroll,
            text="三、整理行为与元数据参数",
            font=ctk.CTkFont(family=FONT_FAMILY, size=14, weight="bold"),
        ).grid(row=8, column=0, columnspan=3, padx=12, pady=(16, 8), sticky="w")

        self.sw_recursive_scan = ctk.CTkSwitch(
            scroll,
            text="递归扫描输入目录的所有子文件夹（推荐，适合按专辑/歌手分层的批量目录）",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13),
            command=self._auto_save_switch_change,
        )
        self.sw_recursive_scan.grid(row=9, column=0, columnspan=3, padx=14, pady=6, sticky="w")

        self.sw_per_song = ctk.CTkSwitch(
            scroll,
            text="每首歌创建独立子文件夹（关闭则所有歌曲、同名 .lrc 与 .json 平铺在曲库根目录）",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13),
            command=self._auto_save_switch_change,
        )
        self.sw_per_song.grid(row=10, column=0, columnspan=3, padx=14, pady=6, sticky="w")

        self.sw_move_source = ctk.CTkSwitch(
            scroll,
            text="入库后移动原文件（关闭则为复制，保留 input 中的原文件）",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13),
            command=self._auto_save_switch_change,
        )
        self.sw_move_source.grid(row=11, column=0, columnspan=3, padx=14, pady=6, sticky="w")

        self.sw_move_unmatched = ctk.CTkSwitch(
            scroll,
            text="未命中音源的歌曲自动移至 unmatched 目录（断网时会自动保护不移动）",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13),
            command=self._auto_save_switch_change,
        )
        self.sw_move_unmatched.grid(row=12, column=0, columnspan=3, padx=14, pady=6, sticky="w")

        self.sw_write_tags = ctk.CTkSwitch(
            scroll,
            text="自动写入 MP3/FLAC/M4A/OGG/OPUS 标签（歌名、歌手、专辑、风格、年份、封面与歌词）",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13),
            command=self._auto_save_switch_change,
        )
        self.sw_write_tags.grid(row=13, column=0, columnspan=3, padx=14, pady=6, sticky="w")

        self.sw_save_cover = ctk.CTkSwitch(
            scroll,
            text="在歌曲目录额外保存一份同名独立封面图片（<歌名>.jpg）",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13),
            command=self._auto_save_switch_change,
        )
        self.sw_save_cover.grid(row=14, column=0, columnspan=3, padx=14, pady=6, sticky="w")

        ctk.CTkLabel(scroll, text="同名歌曲冲突策略：", font=ctk.CTkFont(family=FONT_FAMILY, size=13)).grid(
            row=15, column=0, padx=(14, 8), pady=8, sticky="w"
        )
        self.opt_conflict = ctk.CTkOptionMenu(
            scroll,
            values=list(CONFLICT_DISPLAY_TO_KEY.keys()),
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=lambda _v: self._auto_save_switch_change(),
        )
        self.opt_conflict.grid(row=15, column=1, columnspan=2, padx=(4, 14), pady=8, sticky="ew")

        ctk.CTkLabel(scroll, text="联网检索间隔（秒）：", font=ctk.CTkFont(family=FONT_FAMILY, size=13)).grid(
            row=16, column=0, padx=(14, 8), pady=8, sticky="w"
        )
        self.var_delay = tk.StringVar()
        ctk.CTkEntry(scroll, textvariable=self.var_delay, width=120, font=ctk.CTkFont(family=FONT_FAMILY, size=12)).grid(
            row=16, column=1, padx=4, pady=8, sticky="w"
        )

        ctk.CTkLabel(scroll, text="支持的音频后缀：", font=ctk.CTkFont(family=FONT_FAMILY, size=13)).grid(
            row=17, column=0, padx=(14, 8), pady=8, sticky="w"
        )
        self.var_exts = tk.StringVar()
        ctk.CTkEntry(scroll, textvariable=self.var_exts, font=ctk.CTkFont(family=FONT_FAMILY, size=12)).grid(
            row=17, column=1, columnspan=2, padx=(4, 14), pady=8, sticky="ew"
        )

        save_bar = ctk.CTkFrame(page, fg_color="transparent")
        save_bar.grid(row=2, column=0, sticky="ew")

        ctk.CTkButton(
            save_bar,
            text="💾  保存所有设置",
            height=40,
            width=160,
            fg_color="#2E8B57",
            hover_color="#236B43",
            font=ctk.CTkFont(family=FONT_FAMILY, size=14, weight="bold"),
            command=lambda: self._collect_settings_ui_to_cfg(show_dialog=True),
        ).pack(side="left", padx=(0, 12))

        ctk.CTkButton(
            save_bar,
            text="↺ 恢复便携默认路径（跟随程序目录）",
            height=40,
            fg_color="gray40",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=self._reset_portable_defaults,
        ).pack(side="left")

    # ==========================================================================
    # 配置同步与主题样式
    # ==========================================================================
    def _apply_treeview_theme(self) -> None:
        mode = ctk.get_appearance_mode()
        self.tree_style.theme_use("default")
        if mode == "Dark":
            self.tree_style.configure(
                "Treeview",
                background="#232323",
                foreground="#EAEAEA",
                rowheight=28,
                fieldbackground="#232323",
                borderwidth=0,
                font=(FONT_FAMILY, 10),
            )
            self.tree_style.configure(
                "Treeview.Heading",
                background="#323232",
                foreground="#FFFFFF",
                relief="flat",
                font=(FONT_FAMILY, 10, "bold"),
            )
            self.tree_style.map("Treeview", background=[("selected", "#1F6AA5")], foreground=[("selected", "#FFFFFF")])
        else:
            self.tree_style.configure(
                "Treeview",
                background="#FFFFFF",
                foreground="#1A1A1A",
                rowheight=28,
                fieldbackground="#FFFFFF",
                borderwidth=0,
                font=(FONT_FAMILY, 10),
            )
            self.tree_style.configure(
                "Treeview.Heading",
                background="#E8ECF0",
                foreground="#1A1A1A",
                relief="flat",
                font=(FONT_FAMILY, 10, "bold"),
            )
            self.tree_style.map("Treeview", background=[("selected", "#3B8ED0")], foreground=[("selected", "#FFFFFF")])

    def _on_change_theme(self, choice: str) -> None:
        mode = "Dark" if choice == "深色" else "Light"
        ctk.set_appearance_mode(mode)
        self.cfg.setdefault("ui", {})["appearance_mode"] = mode
        save_config(self.cfg, self.cfg_path)
        self._apply_treeview_theme()

    def _load_settings_into_ui(self) -> None:
        self._loading_ui = True
        try:
            paths = self.cfg.get("paths", {})
            naming = self.cfg.get("naming", {})
            org = self.cfg.get("organize", {})

            self.var_set_input.set(paths.get("input", "input"))
            self.var_set_library.set(paths.get("library", "library"))
            self.var_set_unmatched.set(paths.get("unmatched", "unmatched"))
            self.var_set_db.set(paths.get("database", "library.db"))

            self.cmb_pattern.set(naming.get("pattern", "{artist} - {title}"))
            self._update_naming_preview()

            rec_val = bool(org.get("recursive_scan", True))
            per_val = bool(naming.get("per_song_folder", True))
            self._set_switch(self.sw_recursive_scan, rec_val)
            self.var_org_recursive.set(rec_val)
            self._set_switch(self.sw_per_song, per_val)
            self.var_org_per_song.set(per_val)

            self._set_switch(self.sw_move_source, bool(org.get("move_source", True)))
            self._set_switch(self.sw_move_unmatched, bool(org.get("move_unmatched", True)))
            self._set_switch(self.sw_write_tags, bool(org.get("write_audio_tags", True)))
            self._set_switch(self.sw_save_cover, bool(org.get("save_cover_file", False)))

            conflict_key = str(org.get("conflict_policy", "skip")).lower()
            default_disp = list(CONFLICT_DISPLAY_TO_KEY.keys())[0]
            self.opt_conflict.set(CONFLICT_KEY_TO_DISPLAY.get(conflict_key, default_disp))
            self.var_delay.set(str(org.get("request_delay_sec", 0.35)))
            exts = org.get("supported_extensions") or [".mp3", ".flac", ".wav", ".m4a", ".ogg", ".opus"]
            self.var_exts.set(", ".join(exts))

            self._sync_organize_path_labels()
        finally:
            self._loading_ui = False

    @staticmethod
    def _set_switch(sw: ctk.CTkSwitch, value: bool) -> None:
        if value:
            sw.select()
        else:
            sw.deselect()

    def _sync_organize_path_labels(self) -> None:
        """在首页展示解析后的直观完整路径，同时记录快照以便仅在用户手动编辑时才写回配置，保留便携相对路径。"""
        paths = self.cfg.get("paths", {})
        inp_disp = str(resolve_app_path(paths.get("input", "input"), self.app_dir))
        lib_disp = str(resolve_app_path(paths.get("library", "library"), self.app_dir))
        self._last_org_input_display = inp_disp
        self._last_org_library_display = lib_disp
        self.var_org_input.set(inp_disp)
        self.var_org_library.set(lib_disp)

    def _update_naming_preview(self) -> None:
        sample = SongMetadata(title="街角的晚风", artist="陈小春", album="街角的晚风", release_year="2025")
        pat = self.cmb_pattern.get().strip() or "{artist} - {title}"
        preview = format_unified_name(pat, sample)
        self.lbl_naming_preview.configure(text=f"命名预览：{preview}.mp3  +  {preview}.lrc  +  {preview}.json")

    def _browse_setting_path(self, var: tk.StringVar, is_dir: bool) -> None:
        current = resolve_app_path(var.get() or ".", self.app_dir)
        initial = str(current if current.is_dir() else current.parent)
        if is_dir:
            chosen = filedialog.askdirectory(title="选择文件夹", initialdir=initial if Path(initial).exists() else str(self.app_dir))
        else:
            chosen = filedialog.asksaveasfilename(
                title="选择 SQLite 数据库文件",
                initialdir=initial if Path(initial).exists() else str(self.app_dir),
                initialfile="library.db",
                defaultextension=".db",
                filetypes=[("SQLite Database", "*.db"), ("All Files", "*.*")],
            )
        if chosen:
            var.set(chosen.replace("\\", "/"))
            self._collect_settings_ui_to_cfg(show_dialog=False)

    def _quick_pick_folder(self, key: str) -> None:
        current = resolve_app_path(self.cfg["paths"].get(key, key), self.app_dir)
        chosen = filedialog.askdirectory(
            title=f"选择 {key} 目录",
            initialdir=str(current) if current.exists() else str(self.app_dir),
        )
        if chosen:
            norm = chosen.replace("\\", "/")
            self.cfg["paths"][key] = norm
            if key == "input":
                self.var_set_input.set(norm)
            elif key == "library":
                self.var_set_library.set(norm)
            save_config(self.cfg, self.cfg_path)
            self._sync_organize_path_labels()
            self._append_log("info", f"已更新 {key} 目录：{norm}")

    def _open_configured_folder(self, key: str) -> None:
        p = resolve_app_path(self.cfg["paths"].get(key, key), self.app_dir)
        p.mkdir(parents=True, exist_ok=True)
        os.startfile(str(p))

    def _auto_save_switch_change(self) -> None:
        """设置页开关或下拉框变动时立即同步保存，防止切换页面后丢失。"""
        if self._loading_ui:
            return
        self._collect_settings_ui_to_cfg(show_dialog=False)

    def _collect_settings_ui_to_cfg(self, show_dialog: bool = False) -> bool:
        try:
            delay_val = float(self.var_delay.get().strip())
            if delay_val < 0:
                raise ValueError
        except ValueError:
            if show_dialog:
                messagebox.showerror("参数错误", "联网检索间隔必须为大于等于 0 的数字（例如 0.35）。")
                return False
            delay_val = float(self.cfg.get("organize", {}).get("request_delay_sec", 0.35))

        raw_exts = [e.strip().lower() for e in self.var_exts.get().replace("，", ",").split(",") if e.strip()]
        clean_exts = [e if e.startswith(".") else f".{e}" for e in raw_exts] or [".mp3", ".flac", ".wav", ".m4a"]

        self.cfg["paths"]["input"] = self.var_set_input.get().strip() or "input"
        self.cfg["paths"]["library"] = self.var_set_library.get().strip() or "library"
        self.cfg["paths"]["unmatched"] = self.var_set_unmatched.get().strip() or "unmatched"
        self.cfg["paths"]["database"] = self.var_set_db.get().strip() or "library.db"

        per_val = bool(self.sw_per_song.get())
        rec_val = bool(self.sw_recursive_scan.get())

        self.cfg["naming"]["pattern"] = self.cmb_pattern.get().strip() or "{artist} - {title}"
        self.cfg["naming"]["per_song_folder"] = per_val
        self.var_org_per_song.set(per_val)

        self.cfg["organize"]["recursive_scan"] = rec_val
        self.var_org_recursive.set(rec_val)
        self.cfg["organize"]["move_source"] = bool(self.sw_move_source.get())
        self.cfg["organize"]["move_unmatched"] = bool(self.sw_move_unmatched.get())
        self.cfg["organize"]["write_audio_tags"] = bool(self.sw_write_tags.get())
        self.cfg["organize"]["save_cover_file"] = bool(self.sw_save_cover.get())
        self.cfg["organize"]["conflict_policy"] = CONFLICT_DISPLAY_TO_KEY.get(self.opt_conflict.get(), "skip")
        self.cfg["organize"]["request_delay_sec"] = delay_val
        self.cfg["organize"]["supported_extensions"] = clean_exts

        save_config(self.cfg, self.cfg_path)
        self._sync_organize_path_labels()
        self._refresh_sidebar_stats()
        self._refresh_search_styles()

        if show_dialog:
            messagebox.showinfo("保存成功", f"配置已保存至：\n{self.cfg_path}")
        return True

    def _reset_portable_defaults(self) -> None:
        if not messagebox.askyesno("恢复默认", "确定将路径和参数恢复为便携默认设置（保存在程序同级目录）吗？"):
            return
        theme = (self.cfg.get("ui") or {}).get("appearance_mode", "Dark")
        self.cfg = copy.deepcopy(DEFAULT_CONFIG)
        self.cfg["ui"]["appearance_mode"] = theme
        save_config(self.cfg, self.cfg_path)
        self._load_settings_into_ui()
        self._refresh_sidebar_stats()

    # ==========================================================================
    # 整理入库后台线程
    # ==========================================================================
    def _append_log(self, level: str, text: str) -> None:
        self.log_box.configure(state="normal")
        self.log_box._textbox.insert("end", text + "\n", level)
        self.log_box._textbox.see("end")
        self.log_box.configure(state="disabled")

    def _clear_log(self) -> None:
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")

    def _on_toggle_quick_recursive(self) -> None:
        val = bool(self.var_org_recursive.get())
        self.cfg.setdefault("organize", {})["recursive_scan"] = val
        self._loading_ui = True
        self._set_switch(self.sw_recursive_scan, val)
        self._loading_ui = False
        save_config(self.cfg, self.cfg_path)

    def _on_toggle_quick_per_song(self) -> None:
        val = bool(self.var_org_per_song.get())
        self.cfg.setdefault("naming", {})["per_song_folder"] = val
        self._loading_ui = True
        self._set_switch(self.sw_per_song, val)
        self._loading_ui = False
        save_config(self.cfg, self.cfg_path)

    def _sync_quick_paths_before_run(self) -> None:
        """
        仅当用户在首页路径输入框里真正手动编辑了文本时才写回配置；
        如果只是展示默认相对路径的解析值，绝不篡改 config.yaml 里的相对路径（保证便携性），
        也绝不反向重置设置页上的开关状态！
        """
        inp = self.var_org_input.get().strip()
        lib = self.var_org_library.get().strip()
        changed = False

        if inp and inp != self._last_org_input_display:
            norm_inp = inp.replace("\\", "/")
            self.cfg["paths"]["input"] = norm_inp
            self.var_set_input.set(norm_inp)
            changed = True

        if lib and lib != self._last_org_library_display:
            norm_lib = lib.replace("\\", "/")
            self.cfg["paths"]["library"] = norm_lib
            self.var_set_library.set(norm_lib)
            changed = True

        if changed:
            save_config(self.cfg, self.cfg_path)
            self._sync_organize_path_labels()

    def _set_running_state(self, running: bool) -> None:
        self.is_running = running
        self.btn_start.configure(state="disabled" if running else "normal")
        self.btn_pick_files.configure(state="disabled" if running else "normal")
        self.btn_stop.configure(state="normal" if running else "disabled")

    def _start_organize_folder(self) -> None:
        if self.is_running:
            return
        self._sync_quick_paths_before_run()
        self.stop_event.clear()
        self._set_running_state(True)
        self.progress_bar.set(0.0)
        cfg_snapshot = copy.deepcopy(self.cfg)

        def worker() -> None:
            try:
                res = run_organize_batch(
                    cfg=cfg_snapshot,
                    base_dir=self.app_dir,
                    override_input=None,
                    on_log=lambda lv, msg: self.ui_queue.put(("log", (lv, msg))),
                    on_progress=lambda cur, tot, name: self.ui_queue.put(("progress", (cur, tot, name))),
                    stop_event=self.stop_event,
                )
                self.ui_queue.put(("done", res))
            except Exception as exc:
                self.ui_queue.put(("log", ("error", f"执行异常：{exc}")))
                self.ui_queue.put(("done", {"ok": 0, "skipped": 0, "missed": 0, "errors": 1, "stopped": False, "total": 0}))

        self.worker_thread = threading.Thread(target=worker, daemon=True)
        self.worker_thread.start()

    def _start_organize_selected_files(self) -> None:
        if self.is_running:
            return
        self._sync_quick_paths_before_run()
        chosen = filedialog.askopenfilenames(
            title="选择要整理入库的歌曲文件",
            filetypes=[("音频文件", "*.mp3 *.flac *.wav *.m4a *.ogg *.opus"), ("所有文件", "*.*")],
        )
        if not chosen:
            return

        self.stop_event.clear()
        self._set_running_state(True)
        self.progress_bar.set(0.0)
        cfg_snapshot = copy.deepcopy(self.cfg)
        file_list = [Path(p) for p in chosen]

        def worker() -> None:
            ok_sum = skip_sum = miss_sum = err_sum = 0
            total = len(file_list)
            self.ui_queue.put(("log", ("info", f"已选择 {total} 首指定歌曲，开始逐首匹配入库（保留原文件）...")))
            for idx, fp in enumerate(file_list, start=1):
                if self.stop_event.is_set():
                    self.ui_queue.put(("log", ("warn", f"已停止，已完成 {idx - 1}/{total} 首。")))
                    break
                self.ui_queue.put(("progress", (idx - 1, total, fp.name)))
                res = run_organize_batch(
                    cfg=cfg_snapshot,
                    base_dir=self.app_dir,
                    override_input=fp,
                    on_log=lambda lv, msg: self.ui_queue.put(("log", (lv, msg))),
                    on_progress=None,
                    stop_event=self.stop_event,
                )
                ok_sum += res.get("ok", 0)
                skip_sum += res.get("skipped", 0)
                miss_sum += res.get("missed", 0)
                err_sum += res.get("errors", 0)
                self.ui_queue.put(("progress", (idx, total, fp.name)))

            self.ui_queue.put(
                (
                    "done",
                    {
                        "ok": ok_sum,
                        "skipped": skip_sum,
                        "missed": miss_sum,
                        "errors": err_sum,
                        "stopped": self.stop_event.is_set(),
                        "total": total,
                    },
                )
            )

        self.worker_thread = threading.Thread(target=worker, daemon=True)
        self.worker_thread.start()

    def _stop_organize(self) -> None:
        if self.is_running:
            self.stop_event.set()
            self.lbl_progress.configure(text="正在等待当前歌曲完成后安全停止...")

    def _poll_ui_queue(self) -> None:
        try:
            while True:
                kind, payload = self.ui_queue.get_nowait()
                if kind == "log":
                    lv, msg = payload
                    self._append_log(lv, msg)
                elif kind == "progress":
                    cur, tot, name = payload
                    if tot > 0:
                        self.progress_bar.set(cur / tot)
                        self.lbl_progress.configure(text=f"进度：{cur}/{tot}  |  当前：{name}")
                    else:
                        self.progress_bar.set(0.0)
                        self.lbl_progress.configure(text="输入目录暂无可处理的音频文件。")
                elif kind == "done":
                    self._set_running_state(False)
                    self._refresh_sidebar_stats()
                    self._refresh_search_styles()
                    ok_c = payload.get("ok", 0)
                    sk_c = payload.get("skipped", 0)
                    ms_c = payload.get("missed", 0)
                    er_c = payload.get("errors", 0)
                    if payload.get("total", 0) > 0:
                        self.lbl_progress.configure(
                            text=f"整理完成：成功 {ok_c} 首 | 跳过/已同步 {sk_c} 首 | 未命中 {ms_c} 首 | 异常 {er_c} 首"
                        )
        except queue.Empty:
            pass
        self.after(100, self._poll_ui_queue)

    # ==========================================================================
    # 曲库检索、详情与管理
    # ==========================================================================
    def _get_db_and_lib_paths(self) -> tuple[Path, Path]:
        paths = self.cfg.get("paths", {})
        db_path = resolve_app_path(paths.get("database", "library.db"), self.app_dir)
        lib_path = resolve_app_path(paths.get("library", "library"), self.app_dir)
        return db_path, lib_path

    def _refresh_sidebar_stats(self) -> None:
        db_path, _ = self._get_db_and_lib_paths()
        try:
            conn = connect_db(db_path)
            total = conn.execute("SELECT COUNT(*) FROM songs").fetchone()[0]
            conn.close()
        except Exception:
            total = 0
        self.lbl_total_songs.configure(text=f"曲库收录：{total} 首")

    def _refresh_search_styles(self) -> None:
        db_path, _ = self._get_db_and_lib_paths()
        try:
            conn = connect_db(db_path)
            styles = list_all_styles(conn)
            conn.close()
        except Exception:
            styles = []

        self.style_display_map = {"全部风格": ""}
        values = ["全部风格"]
        for name, cnt in styles:
            label = f"{name} ({cnt})"
            values.append(label)
            self.style_display_map[label] = name

        current = self.cmb_s_style.get()
        self.cmb_s_style.configure(values=values)
        if current not in values:
            self.cmb_s_style.set("全部风格")

    def _clear_detail_panel(self) -> None:
        self.selected_song = {}
        self.cover_ctk_image = None
        self.lbl_cover.configure(image=None, text="无封面")
        self.lbl_detail_title.configure(text="点击上方列表中的歌曲查看详情（双击可直接播放）")
        self.lbl_detail_meta.configure(text="风格：-   |   专辑：-   |   路径：-")

    def _run_search(self, reselect_audio_path: str = "") -> None:
        db_path, _ = self._get_db_and_lib_paths()
        title_q = self.ent_s_title.get().strip()
        artist_q = self.ent_s_artist.get().strip()
        raw_style = self.cmb_s_style.get().strip()
        style_q = self.style_display_map.get(raw_style, "" if raw_style == "全部风格" else raw_style)
        kw_q = self.ent_s_kw.get().strip()

        try:
            conn = connect_db(db_path)
            rows = search_songs(
                conn,
                title=title_q,
                artist=artist_q,
                style=style_q,
                keyword=kw_q,
                include_lyrics=bool(kw_q),
            )
            conn.close()
        except Exception as exc:
            messagebox.showerror("检索失败", str(exc))
            return

        self.search_rows = rows
        for item in self.tree.get_children():
            self.tree.delete(item)

        reselect_iid: str | None = None
        target_norm = normalize_storage_path(reselect_audio_path).lower() if reselect_audio_path else ""

        for idx, r in enumerate(rows):
            iid = str(idx)
            self.tree.insert(
                "",
                "end",
                iid=iid,
                values=(
                    r.get("title") or "-",
                    r.get("artist") or "-",
                    r.get("styles_text") or "-",
                    r.get("album") or "-",
                    r.get("release_year") or "-",
                    format_duration(int(r.get("duration_ms") or 0)),
                    "有" if r.get("has_lrc") else "无",
                ),
            )
            if target_norm and normalize_storage_path(r.get("audio_path", "")).lower() == target_norm:
                reselect_iid = iid

        self.lbl_search_count.configure(text=f"匹配结果：{len(rows)} 首")
        self._refresh_sidebar_stats()

        if reselect_iid is not None:
            self.tree.selection_set(reselect_iid)
            self.tree.see(reselect_iid)
            self._on_select_song()
        else:
            self._clear_detail_panel()

    def _reset_search(self) -> None:
        self.ent_s_title.delete(0, "end")
        self.ent_s_artist.delete(0, "end")
        self.ent_s_kw.delete(0, "end")
        self.cmb_s_style.set("全部风格")
        self._run_search()

    def _sort_tree(self, col: str, reverse: bool) -> None:
        def sort_key(val: str) -> Any:
            if col == "duration":
                return parse_duration_for_sort(val)
            if col == "year":
                return int(val) if val.isdigit() else -1
            return val.lower()

        items = [(sort_key(self.tree.set(k, col)), k) for k in self.tree.get_children("")]
        items.sort(key=lambda x: x[0], reverse=reverse)
        for index, (_val, k) in enumerate(items):
            self.tree.move(k, "", index)
        self.tree.heading(col, command=lambda: self._sort_tree(col, not reverse))

    def _on_select_song(self, _event: Any = None) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        if idx < 0 or idx >= len(self.search_rows):
            return
        song = self.search_rows[idx]
        self.selected_song = song

        self.lbl_detail_title.configure(text=f"{song.get('title', '')}  —  {song.get('artist', '')}")
        self.lbl_detail_meta.configure(
            text=f"风格：{song.get('styles_text') or '未分类'}   |   专辑：{song.get('album') or '-'}   |   文件：{song.get('audio_path', '')}"
        )

        pil_img = extract_cover_image(Path(song.get("audio_path", "")), Path(song.get("folder_path", "")))
        if pil_img is not None:
            self.cover_ctk_image = ctk.CTkImage(light_image=pil_img, dark_image=pil_img, size=(92, 92))
            self.lbl_cover.configure(image=self.cover_ctk_image, text="")
        else:
            self.cover_ctk_image = None
            self.lbl_cover.configure(image=None, text="无封面")

    def _play_selected(self) -> None:
        if not self.selected_song:
            return
        p = Path(self.selected_song["audio_path"])
        if p.is_file():
            os.startfile(str(p))
        else:
            messagebox.showwarning("文件不存在", f"未找到音频文件：\n{p}")

    def _open_selected_folder(self) -> None:
        if not self.selected_song:
            return
        audio_p = Path(self.selected_song["audio_path"])
        folder_p = Path(self.selected_song["folder_path"])
        if audio_p.is_file():
            subprocess.Popen(["explorer", f"/select,{audio_p}"])
        elif folder_p.is_dir():
            os.startfile(str(folder_p))
        else:
            messagebox.showwarning("目录不存在", f"未找到目录：\n{folder_p}")

    def _view_selected_lyrics(self) -> None:
        if not self.selected_song:
            return
        song = self.selected_song
        lrc_p = Path(song["lrc_path"]) if song.get("lrc_path") else None
        content = ""
        if lrc_p and lrc_p.is_file():
            content = lrc_p.read_text(encoding="utf-8", errors="replace")
        elif song.get("plain_lyrics"):
            content = song["plain_lyrics"]

        if not content:
            messagebox.showinfo("暂无歌词", f"歌曲《{song.get('title')}》暂无歌词。")
            return

        win = ctk.CTkToplevel(self)
        win.title(f"歌词 - {song.get('unified_name')}")
        win.geometry("540x600")
        win.transient(self)

        tb = ctk.CTkTextbox(win, font=ctk.CTkFont(family=FONT_FAMILY, size=13), wrap="word")
        tb.pack(fill="both", expand=True, padx=14, pady=(14, 8))
        tb.insert("1.0", content)
        tb.configure(state="disabled")

        ctk.CTkButton(
            win,
            text="复制全部歌词",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=lambda: (
                self.clipboard_clear(),
                self.clipboard_append(content),
                messagebox.showinfo("已复制", "歌词已复制到剪贴板。", parent=win),
            ),
        ).pack(pady=(0, 12))

    def _edit_selected_styles(self) -> None:
        if not self.selected_song:
            return
        song = self.selected_song
        remember_audio_path = song.get("audio_path", "")

        win = ctk.CTkToplevel(self)
        win.title(f"编辑风格标签 - {song.get('title')}")
        win.geometry("460x200")
        win.transient(self)
        win.grab_set()

        ctk.CTkLabel(
            win,
            text=f"歌曲：{song.get('title')} - {song.get('artist')}",
            font=ctk.CTkFont(family=FONT_FAMILY, size=14, weight="bold"),
        ).pack(padx=16, pady=(16, 4), anchor="w")

        ctk.CTkLabel(
            win,
            text="输入风格标签（多个标签用逗号、斜杠或空格分隔，自动同步 JSON 和音频标签）：",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            text_color=("gray35", "gray70"),
        ).pack(padx=16, pady=(0, 8), anchor="w")

        ent = ctk.CTkEntry(win, font=ctk.CTkFont(family=FONT_FAMILY, size=13))
        ent.insert(0, song.get("styles_text") or "")
        ent.pack(fill="x", padx=16, pady=(0, 14))
        ent.focus_set()

        def do_save() -> None:
            raw = ent.get().strip()
            tags = [x.strip() for x in raw.replace("，", ",").replace("/", ",").replace(" ", ",").split(",") if x.strip()]
            db_path, _ = self._get_db_and_lib_paths()
            conn = connect_db(db_path)
            ok = update_song_styles(conn, int(song["id"]), tags)
            conn.close()
            if ok:
                self._refresh_search_styles()
                self._run_search(reselect_audio_path=remember_audio_path)
                win.destroy()
            else:
                messagebox.showerror("保存失败", "未能更新风格标签。", parent=win)

        ent.bind("<Return>", lambda _e: do_save())
        ctk.CTkButton(win, text="💾 保存风格标签", command=do_save, font=ctk.CTkFont(family=FONT_FAMILY, size=13)).pack(pady=(0, 12))

    def _reindex_library(self) -> None:
        db_path, lib_path = self._get_db_and_lib_paths()
        conn = connect_db(db_path)
        cnt = rebuild_index_from_library(conn, lib_path)
        conn.close()
        self._refresh_sidebar_stats()
        self._refresh_search_styles()
        self._run_search()
        messagebox.showinfo("索引重建完成", f"已扫描曲库目录并收录 {cnt} 首歌曲（无 JSON 的音频也已自动从内嵌标签收录）。")

    def _clean_stale_records(self) -> None:
        db_path, _ = self._get_db_and_lib_paths()
        conn = connect_db(db_path)
        removed = remove_missing_songs(conn)
        conn.close()
        self._refresh_sidebar_stats()
        self._refresh_search_styles()
        self._run_search()
        messagebox.showinfo("清理完成", f"已清理 {removed} 条音频文件不存在的失效记录。")

    def _on_close(self) -> None:
        if self.current_page == "settings":
            self._collect_settings_ui_to_cfg(show_dialog=False)
        if self.is_running:
            if not messagebox.askyesno("任务运行中", "当前正在整理入库，确定要停止并退出程序吗？"):
                return
            self.stop_event.set()
        self.destroy()


def main() -> None:
    app = MusicLibraryApp()
    app.mainloop()


if __name__ == "__main__":
    main()
