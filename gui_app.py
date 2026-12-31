#!/usr/bin/env python3
"""
MusicLibrary Windows 桌面图形界面 (CustomTkinter v1.1.0+)
支持：
  1. 批量整理入库（支持「保存到源目录」只需选 input 目录，自动就地输出同名 .lrc / .json / .jpg；支持歌曲与歌词双重时长验证防错配）
  2. 曲库检索管理（按歌名 / 歌手 / 风格 / 歌词检索，封面预览，播放、定位、查歌词、编辑风格、清理失效记录）
  3. 路径与参数可视化配置（自动同步防漏存，严格保留便携相对路径）
"""

from __future__ import annotations

import base64
import copy
import csv
import io
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from contextlib import closing
from itertools import groupby
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any

import customtkinter as ctk
from PIL import Image

import ui_theme as ui
from app_config import (
    DEFAULT_CONFIG,
    DEFAULT_SCRAPE_WORKERS,
    MAX_SCRAPE_WORKERS,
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
from audio_tags import AUDIO_EXTS, FORMATS, read_embedded
from audio_tools import BITRATES, DEFAULT_BITRATE, tools_ready
from organize_music import SongMetadata, archive_path, format_unified_name, run_organize_batch
from version import APP_NAME, __version__

FONT_FAMILY = ui.FONT
CONFLICT_DISPLAY_TO_KEY = {
    "跳过重复音频，自动补齐缺失歌词/JSON并入库 (skip)": "skip",
    "覆盖已存在歌曲并重写标签/歌词 (overwrite)": "overwrite",
    "自动编号保留多份 (rename)": "rename",
}
CONFLICT_KEY_TO_DISPLAY = {v: k for k, v in CONFLICT_DISPLAY_TO_KEY.items()}
SOURCE_DIR_MODE_HINT = "已开启「保存到源目录」，文件会保存在原歌曲旁"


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
    """优先从音频内嵌标签或同目录同名封面图提取专辑封面。"""
    img_bytes: bytes | None = None

    if audio_path.is_file():
        ext = audio_path.suffix.lower()
        try:
            if ext in FORMATS:
                img_bytes = read_embedded(audio_path).cover
            elif ext == ".mp3":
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
        self.cfg, self.cfg_path = load_or_init_config()
        appearance = (self.cfg.get("ui") or {}).get("appearance_mode", "Dark")
        ctk.set_appearance_mode(appearance)
        ui.apply_theme()
        super().__init__()
        ui.set_window_icon(self)
        self.app_dir = get_app_dir()
        self.current_page: str = ""
        self._loading_ui = False
        self._last_org_input_display = ""
        self._last_org_library_display = ""

        self.title(f"{APP_NAME} v{__version__} — 本地音乐曲库整理与检索工具")
        self.geometry("1160x750")
        self.minsize(980, 650)

        self.ui_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.worker_thread: threading.Thread | None = None
        self.stop_event = threading.Event()
        self.is_running = False
        self.batch_issues: list[dict[str, str]] = []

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
        self.sidebar = ctk.CTkFrame(self, fg_color=ui.SIDEBAR, corner_radius=0)
        self.sidebar.grid(row=0, column=0, sticky="nsew")
        self.sidebar.grid_columnconfigure(0, weight=1)
        self.sidebar.grid_rowconfigure(5, weight=1)

        ctk.CTkLabel(
            self.sidebar, text=f"  {APP_NAME}", image=ui.record_icon(36), compound="left",
            font=ctk.CTkFont(family="Segoe UI", size=18, weight="bold"),
        ).grid(row=0, column=0, padx=20, pady=(26, 24), sticky="w")
        ctk.CTkFrame(self.sidebar, height=1, fg_color=ui.BORDER).grid(
            row=1, column=0, padx=18, pady=(0, 18), sticky="ew"
        )

        self.nav_buttons: dict[str, ctk.CTkButton] = {}
        nav_items = [("organize", "批量整理"), ("search", "曲库检索"), ("settings", "偏好设置")]
        self.nav_icons = {key: (ui.nav_icon(key, False), ui.nav_icon(key, True)) for key, _ in nav_items}
        for idx, (key, label) in enumerate(nav_items, start=2):
            btn = ctk.CTkButton(
                self.sidebar, text=f"  {label}", image=self.nav_icons[key][0], anchor="w",
                width=178, height=44, border_spacing=14, corner_radius=8,
                font=ctk.CTkFont(family=FONT_FAMILY, size=14),
                fg_color="transparent", text_color=ui.MUTED, hover_color=ui.SURFACE,
                command=lambda k=key: self._show_page(k),
            )
            btn.grid(row=idx, column=0, padx=14, pady=4, sticky="ew")
            self.nav_buttons[key] = btn

        stats = ctk.CTkFrame(self.sidebar, corner_radius=10, fg_color=ui.PANEL)
        stats.grid(row=6, column=0, padx=14, pady=(10, 16), sticky="ew")
        ctk.CTkLabel(
            stats, text="曲库收录", text_color=ui.MUTED,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
        ).pack(padx=16, pady=(10, 0), anchor="w")
        self.lbl_total_songs = ctk.CTkLabel(
            stats, text="0 首", text_color=ui.GOLD,
            font=ctk.CTkFont(family=FONT_FAMILY, size=22, weight="bold"),
        )
        self.lbl_total_songs.pack(padx=16, pady=(0, 14), anchor="w")

        theme_frame = ctk.CTkFrame(self.sidebar, fg_color="transparent")
        theme_frame.grid(row=7, column=0, padx=20, pady=(0, 12), sticky="ew")
        ctk.CTkLabel(theme_frame, text="界面外观", text_color=ui.MUTED).pack(side="left")
        self.opt_theme = ctk.CTkOptionMenu(
            theme_frame, values=["深色", "浅色"], width=82,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12), command=self._on_change_theme,
        )
        self.opt_theme.set("深色" if ctk.get_appearance_mode() == "Dark" else "浅色")
        self.opt_theme.pack(side="right")
        ctk.CTkLabel(
            self.sidebar, text=f"v{__version__}   /   {self.cfg_path.name}", text_color=ui.MUTED,
            font=ctk.CTkFont(family="Segoe UI", size=12),
        ).grid(row=8, column=0, padx=20, pady=(0, 14), sticky="w")

    @staticmethod
    def _page_header(page: ctk.CTkFrame, title: str, hint: str) -> None:
        header = ctk.CTkFrame(page, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", pady=(0, 16))
        ctk.CTkLabel(
            header, text=title, font=ctk.CTkFont(family=FONT_FAMILY, size=24, weight="bold"),
        ).pack(anchor="w")
        ctk.CTkLabel(
            header, text=hint, height=20, text_color=ui.MUTED,
            font=ctk.CTkFont(family=FONT_FAMILY, size=13),
        ).pack(anchor="w", pady=(5, 0))

    def _build_pages(self) -> None:
        self.container = ctk.CTkFrame(self, fg_color="transparent")
        self.container.grid(row=0, column=1, sticky="nsew", padx=24, pady=22)
        self.container.grid_rowconfigure(0, weight=1)
        self.container.grid_columnconfigure(0, weight=1)

        self.pages: dict[str, ctk.CTkFrame] = {}
        self._build_organize_page()
        self._build_search_page()
        self._build_settings_page()

    def _show_page(self, page_key: str) -> None:
        if self.current_page == "settings" and page_key != "settings":
            self._collect_settings_ui_to_cfg(show_dialog=False)

        self.current_page = page_key
        for k, frame in self.pages.items():
            if k == page_key:
                frame.grid(row=0, column=0, sticky="nsew")
            else:
                frame.grid_forget()

        for k, btn in self.nav_buttons.items():
            active = k == page_key
            btn.configure(
                image=self.nav_icons[k][active],
                fg_color=ui.SELECTED if active else "transparent",
                hover_color=ui.SELECTED if active else ui.SURFACE,
                text_color=ui.GOLD if active else ui.MUTED,
            )

        if page_key == "search":
            self._refresh_search_styles()
            self._run_search()
        elif page_key == "organize":
            self._sync_organize_path_labels()

    # ==========================================================================
    # 页面 1：批量整理入库
    # ==========================================================================
    def _bitrate_menu(self, parent: ctk.CTkFrame, callback: Any) -> ctk.CTkOptionMenu:
        return ctk.CTkOptionMenu(
            parent, width=116, values=[f"{k} kbps" for k in BITRATES], variable=self.var_bitrate,
            command=lambda _choice: callback(), text_color=ui.GOLD,
        )

    def _build_organize_page(self) -> None:
        page = ctk.CTkFrame(self.container, fg_color="transparent")
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(3, weight=1)
        self.pages["organize"] = page

        self._page_header(page, "批量整理", "匹配歌曲信息、歌词与封面，按命名规则整理本地音乐。")

        path_card = ctk.CTkFrame(page, corner_radius=12)
        path_card.grid(row=1, column=0, sticky="ew", pady=(0, 14))
        path_card.grid_columnconfigure(1, weight=1)

        self.var_org_input = tk.StringVar()
        self.var_org_library = tk.StringVar()
        for row, (key, label, var) in enumerate((
            ("input", "读取目录", self.var_org_input),
            ("library", "存储目录", self.var_org_library),
        )):
            pady = (16, 6) if row == 0 else (6, 16)
            ctk.CTkLabel(
                path_card, text=label, font=ctk.CTkFont(family=FONT_FAMILY, size=13, weight="bold"),
            ).grid(row=row, column=0, padx=(18, 14), pady=pady, sticky="w")
            entry = ctk.CTkEntry(
                path_card, textvariable=var, height=34, font=ctk.CTkFont(family=FONT_FAMILY, size=13),
            )
            entry.grid(row=row, column=1, padx=(0, 8), pady=pady, sticky="ew")
            pick = ctk.CTkButton(
                path_card, text="选择目录", width=90, height=34,
                command=lambda k=key: self._quick_pick_folder(k),
            )
            pick.grid(row=row, column=2, padx=4, pady=pady)
            open_dir = ctk.CTkButton(
                path_card, text="打开", width=60, height=34, fg_color="transparent",
                text_color=ui.GOLD, command=lambda k=key: self._open_configured_folder(k),
            )
            open_dir.grid(row=row, column=3, padx=(4, 12), pady=pady)
            if key == "library":
                self.ent_org_library = entry
                self.btn_org_lib_pick = pick
                self.btn_org_lib_open = open_dir

        ctrl_card = ctk.CTkFrame(page, corner_radius=12)
        ctrl_card.grid(row=2, column=0, sticky="ew", pady=(0, 14))
        ctrl_card.grid_columnconfigure(0, weight=1)
        opt_row = ctk.CTkFrame(ctrl_card, fg_color="transparent")
        opt_row.grid(row=0, column=0, padx=18, pady=(12, 10), sticky="ew")
        archive_row = ctk.CTkFrame(ctrl_card, fg_color="transparent")
        archive_row.grid(row=1, column=0, padx=18, pady=(0, 12), sticky="ew")
        self.var_artist_folder = tk.BooleanVar()
        self.var_split_cue = tk.BooleanVar(value=True)
        self.var_compress = tk.BooleanVar()
        self.var_bitrate = tk.StringVar(value=f"{DEFAULT_BITRATE} kbps")

        self.var_org_save_source = tk.BooleanVar()
        self.var_org_recursive = tk.BooleanVar()
        self.var_org_per_song = tk.BooleanVar()
        self.var_org_save_cover = tk.BooleanVar()
        self.var_org_verify_dur = tk.BooleanVar()
        options = (
            ("保存到源目录", self.var_org_save_source),
            ("包含子文件夹", self.var_org_recursive),
            ("每首歌建子目录", self.var_org_per_song),
            ("导出封面", self.var_org_save_cover),
            ("校验时长", self.var_org_verify_dur),
            ("按歌手归档", self.var_artist_folder),
            ("CUE 自动分轨", self.var_split_cue),
            ("压缩为 MP3", self.var_compress),
        )
        for label, var in options:
            check = ctk.CTkCheckBox(
                archive_row if var in (self.var_artist_folder, self.var_split_cue, self.var_compress) else opt_row,
                text=label, variable=var, width=1, checkbox_width=18, checkbox_height=18,
                font=ctk.CTkFont(family=FONT_FAMILY, size=13), command=self._on_toggle_quick_options,
            )
            check.pack(side="left", padx=(0, 22))
            if var is self.var_org_per_song:
                self.chk_org_per_song = check
            elif var is self.var_org_save_source:
                self.chk_source = check
            elif var is self.var_artist_folder:
                self.chk_artist_folder = check
            elif var is self.var_split_cue:
                self.chk_split_cue = check
            elif var is self.var_compress:
                self.chk_compress = check
        self.quick_bitrate = self._bitrate_menu(archive_row, self._on_toggle_quick_options)
        self.quick_bitrate.pack(side="left")
        self.lbl_copy_mode = ctk.CTkLabel(
            archive_row, text="", text_color=ui.MUTED,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
        )
        self.lbl_copy_mode.pack(side="left", padx=16)

        btn_row = ctk.CTkFrame(ctrl_card, fg_color="transparent")
        btn_row.grid(row=2, column=0, padx=18, pady=(0, 6), sticky="ew")
        self.btn_start = ctk.CTkButton(
            btn_row, text="开始批量整理", height=40, width=158, **ui.PRIMARY,
            font=ctk.CTkFont(family=FONT_FAMILY, size=14, weight="bold"),
            command=self._start_organize_folder,
        )
        self.btn_start.pack(side="left", padx=(0, 10))
        self.btn_pick_files = ctk.CTkButton(
            btn_row, text="选择歌曲整理", height=40, width=134,
            command=self._start_organize_selected_files,
        )
        self.btn_pick_files.pack(side="left")
        self.btn_stop = ctk.CTkButton(
            btn_row, text="停止", height=40, width=84, state="disabled", **ui.DANGER,
            command=self._stop_organize,
        )
        self.btn_stop.pack(side="right")

        status = ctk.CTkFrame(ctrl_card, fg_color="transparent")
        status.grid(row=3, column=0, padx=18, pady=(0, 4), sticky="ew")
        status.grid_columnconfigure(0, weight=1)
        self.lbl_progress = ctk.CTkLabel(
            status, text="准备就绪", anchor="w", text_color=ui.MUTED,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
        )
        self.lbl_progress.grid(row=0, column=0, sticky="ew")
        self.lbl_percent = ctk.CTkLabel(
            status, text="0%", text_color=ui.GOLD,
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
        )
        self.lbl_percent.grid(row=0, column=1, padx=(10, 0))
        self.progress_bar = ctk.CTkProgressBar(ctrl_card, height=6)
        self.progress_bar.grid(row=4, column=0, padx=18, pady=(0, 14), sticky="ew")
        self.progress_bar.set(0.0)

        log_panel = ctk.CTkFrame(page, corner_radius=12)
        log_panel.grid(row=3, column=0, sticky="nsew")
        log_panel.grid_rowconfigure(1, weight=1)
        log_panel.grid_columnconfigure(0, weight=1)
        tabs = ctk.CTkFrame(log_panel, fg_color="transparent")
        tabs.grid(row=0, column=0, padx=14, pady=10, sticky="ew")
        tab_font = ctk.CTkFont(family=FONT_FAMILY, size=13, weight="bold")
        self.log_tab = ctk.CTkButton(tabs, text="整理日志", width=88, font=tab_font,
                                     command=lambda: self._show_issues(False))
        self.log_tab.pack(side="left")
        self.issues_tab = ctk.CTkButton(tabs, text="待处理  0", width=102, font=tab_font, state="disabled",
                                        command=lambda: self._show_issues(True))
        self.issues_tab.pack(side="left", padx=6)
        self.log_clear = ctk.CTkButton(
            log_panel, text="清空日志", width=80, fg_color="transparent", text_color=ui.MUTED, command=self._clear_log,
        )
        self.log_clear.grid(row=0, column=1, padx=12, pady=10, sticky="e")
        self.log_body = ctk.CTkFrame(log_panel, fg_color="transparent")
        self.log_body.grid(row=1, column=0, columnspan=2, sticky="nsew", padx=14, pady=(0, 14))
        self.log_body.grid_rowconfigure(0, weight=1)
        self.log_body.grid_columnconfigure(0, weight=1)
        self.log_box = ctk.CTkTextbox(
            self.log_body, font=ctk.CTkFont(family=FONT_FAMILY, size=13), corner_radius=8,
            border_spacing=10, wrap="word", state="disabled",
        )
        self.log_box.grid(row=0, column=0, sticky="nsew")
        self.log_empty = ctk.CTkLabel(
            self.log_body, text="整理开始后，歌曲匹配和保存记录会显示在这里",
            image=ui.record_icon(42), compound="top", pady=10,
            fg_color=ui.FIELD, bg_color=ui.FIELD, text_color=ui.MUTED,
        )
        self.log_empty.grid(row=0, column=0)
        self._build_issues(log_panel)
        self._show_issues(False)

    def _build_issues(self, panel: ctk.CTkFrame) -> None:
        self.issue_actions = ctk.CTkFrame(panel, fg_color="transparent")
        self.issue_actions.grid(row=0, column=1, padx=14, pady=10, sticky="e")
        ctk.CTkButton(self.issue_actions, text="定位文件", width=86, command=self._locate_issue).pack(side="left")
        ctk.CTkButton(self.issue_actions, text="导出清单", width=86, command=self._export_issues).pack(
            side="left", padx=(8, 0)
        )
        self.issue_body = ctk.CTkFrame(panel, fg_color="transparent")
        self.issue_body.grid(row=1, column=0, columnspan=2, sticky="nsew", padx=14, pady=(0, 14))
        self.issue_body.grid_rowconfigure(0, weight=1)
        self.issue_body.grid_columnconfigure(0, weight=1)
        self.issue_tree = ttk.Treeview(self.issue_body, columns=("orig", "status", "reason"),
                                       show="headings", selectmode="browse", style="Issues.Treeview", height=3)
        for key, label, width in (("orig", "歌曲或文件", 224), ("status", "状态", 130), ("reason", "原因", 390)):
            self.issue_tree.heading(key, text=label, anchor="w")
            self.issue_tree.column(key, anchor="w", width=width, minwidth=96, stretch=key != "status")
        self.issue_tree.grid(row=0, column=0, sticky="nsew")
        scroll = ctk.CTkScrollbar(self.issue_body, command=self.issue_tree.yview)
        self.issue_tree.configure(yscrollcommand=scroll.set)
        scroll.grid(row=0, column=1, sticky="ns")
        self.issue_detail = ctk.CTkTextbox(
            self.issue_body, height=50, wrap="char", state="disabled", text_color=ui.MUTED,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
        )
        self.issue_detail.grid(row=1, column=0, columnspan=2, pady=(6, 0), sticky="ew")
        self.issue_tree.bind("<<TreeviewSelect>>", lambda _e: self._show_issue_detail())
        self.issue_tree.bind("<Double-1>", lambda e: self._locate_issue() if self.issue_tree.identify_row(e.y) else None)
        self.issue_tree.bind("<Return>", lambda _e: self._locate_issue())

    def _show_issues(self, visible: bool) -> None:
        for tab, body, actions, active in (
            (self.log_tab, self.log_body, self.log_clear, not visible),
            (self.issues_tab, self.issue_body, self.issue_actions, visible),
        ):
            tab.configure(fg_color=ui.SELECTED if active else "transparent",
                          text_color=ui.GOLD if active else ui.MUTED,
                          hover_color=ui.SELECTED if active else ui.SURFACE)
            if active:
                body.grid()
                actions.grid()
            else:
                body.grid_remove()
                actions.grid_remove()

    def _add_issues(self, issues: list[dict[str, str]]) -> None:
        for item in issues:
            self.issue_tree.insert("", "end", iid=str(len(self.batch_issues)),
                                   values=(item["orig"], item["status"], item["reason"]))
            self.batch_issues.append(item)
        self.issues_tab.configure(text=f"待处理  {len(self.batch_issues):,}", state="normal")
        if not self.issue_tree.selection():
            self.issue_tree.selection_set("0")

    def _show_issue_detail(self) -> None:
        selected = self.issue_tree.selection()
        self.issue_detail.configure(state="normal")
        self.issue_detail.delete("1.0", "end")
        if selected:
            item = self.batch_issues[int(selected[0])]
            self.issue_detail.insert("1.0", f"文件位置  {item['path']}\n具体原因  {item['reason']}")
        self.issue_detail.configure(state="disabled")

    def _locate_issue(self) -> None:
        selected = self.issue_tree.selection()
        if not selected:
            return
        path = Path(self.batch_issues[int(selected[0])]["path"])
        try:
            if path.is_file():
                subprocess.Popen(["explorer", f"/select,{path}"])
            elif path.parent.is_dir():
                os.startfile(str(path.parent))
            else:
                messagebox.showwarning("文件不存在", f"未找到文件：\n{path}")
        except OSError as exc:
            messagebox.showerror("无法定位文件", str(exc))

    def _export_issues(self) -> None:
        target = filedialog.asksaveasfilename(
            title="导出待处理清单", initialfile="待处理歌曲.csv",
            defaultextension=".csv", filetypes=[("CSV 文件", "*.csv")],
        )
        if not target:
            return
        try:
            with Path(target).open("w", encoding="utf-8-sig", newline="") as out:
                writer = csv.writer(out)
                writer.writerow(["歌曲或文件", "状态", "原因", "文件位置"])
                for item in self.batch_issues:
                    # 防止表格软件把外部文件名或接口错误文本当作公式。
                    values = (item[key] for key in ("orig", "status", "reason", "path"))
                    writer.writerow("'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value
                                    for value in values)
        except OSError as exc:
            messagebox.showerror("导出失败", str(exc))

    # ==========================================================================
    # 页面 2：曲库检索管理
    # ==========================================================================
    def _build_search_page(self) -> None:
        page = ctk.CTkFrame(self.container, fg_color="transparent")
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(2, weight=1)
        self.pages["search"] = page

        self._page_header(page, "曲库检索", "按歌名、歌手、风格或歌词筛选。双击歌曲即可播放。")

        filter_card = ctk.CTkFrame(page, corner_radius=10)
        filter_card.grid(row=1, column=0, sticky="ew", pady=(0, 12))
        for c in (1, 3, 5, 7):
            filter_card.grid_columnconfigure(c, weight=1)

        ctk.CTkLabel(filter_card, text="歌名", font=ctk.CTkFont(family=FONT_FAMILY, size=12)).grid(
            row=0, column=0, padx=(12, 4), pady=12, sticky="e"
        )
        self.ent_s_title = ctk.CTkEntry(filter_card, width=92, height=34, placeholder_text="如：晚风", font=ctk.CTkFont(family=FONT_FAMILY, size=12))
        self.ent_s_title.grid(row=0, column=1, padx=4, pady=12, sticky="ew")
        self.ent_s_title.bind("<Return>", lambda _e: self._run_search())

        ctk.CTkLabel(filter_card, text="歌手", font=ctk.CTkFont(family=FONT_FAMILY, size=12)).grid(
            row=0, column=2, padx=(8, 4), pady=12, sticky="e"
        )
        self.ent_s_artist = ctk.CTkEntry(filter_card, width=92, height=34, placeholder_text="如：白小白", font=ctk.CTkFont(family=FONT_FAMILY, size=12))
        self.ent_s_artist.grid(row=0, column=3, padx=4, pady=12, sticky="ew")
        self.ent_s_artist.bind("<Return>", lambda _e: self._run_search())

        ctk.CTkLabel(filter_card, text="风格", font=ctk.CTkFont(family=FONT_FAMILY, size=12)).grid(
            row=0, column=4, padx=(8, 4), pady=12, sticky="e"
        )
        self.cmb_s_style = ctk.CTkComboBox(
            filter_card,
            values=["全部风格"], width=112, height=34,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=lambda _v: self._run_search(),
        )
        self.cmb_s_style.set("全部风格")
        self.cmb_s_style.grid(row=0, column=5, padx=4, pady=12, sticky="ew")
        self.cmb_s_style.bind("<Return>", lambda _e: self._run_search())

        ctk.CTkLabel(filter_card, text="关键词", font=ctk.CTkFont(family=FONT_FAMILY, size=12)).grid(
            row=0, column=6, padx=(8, 4), pady=12, sticky="e"
        )
        self.ent_s_kw = ctk.CTkEntry(filter_card, width=92, height=34, placeholder_text="搜专辑或歌词", font=ctk.CTkFont(family=FONT_FAMILY, size=12))
        self.ent_s_kw.grid(row=0, column=7, padx=4, pady=12, sticky="ew")
        self.ent_s_kw.bind("<Return>", lambda _e: self._run_search())

        btn_bar = ctk.CTkFrame(filter_card, fg_color="transparent")
        btn_bar.grid(row=1, column=0, columnspan=8, padx=12, pady=(0, 10), sticky="ew")

        ctk.CTkButton(
            btn_bar,
            text="立即检索", **ui.PRIMARY,
            width=110,
            font=ctk.CTkFont(family=FONT_FAMILY, size=13, weight="bold"),
            command=self._run_search,
        ).pack(side="left", padx=(0, 8))

        ctk.CTkButton(
            btn_bar,
            text="显示全部",
            width=96,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=self._reset_search,
        ).pack(side="left", padx=(0, 8))

        ctk.CTkButton(
            btn_bar,
            text="重建索引",
            width=124,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=self._reindex_library,
        ).pack(side="left", padx=(0, 8))

        ctk.CTkButton(
            btn_bar,
            text="清理失效记录", text_color=ui.RED,
            width=124,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=self._clean_stale_records,
        ).pack(side="left")

        self.lbl_search_count = ctk.CTkLabel(
            btn_bar,
            text="匹配结果：0 首",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=ui.MUTED,
        )
        self.lbl_search_count.pack(side="right")

        table_frame = ctk.CTkFrame(page, corner_radius=10)
        table_frame.grid(row=2, column=0, sticky="nsew", pady=(0, 12))
        table_frame.grid_rowconfigure(0, weight=1)
        table_frame.grid_columnconfigure(0, weight=1)

        self.tree_style = ttk.Style()
        self.tree_style.theme_use("default")
        self._apply_native_theme()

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

        scroll_y = ctk.CTkScrollbar(table_frame, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll_y.set)
        self.tree.grid(row=0, column=0, sticky="nsew", padx=(8, 0), pady=8)
        scroll_y.grid(row=0, column=1, sticky="ns", pady=8, padx=(0, 6))

        self.search_empty = ctk.CTkLabel(
            table_frame, text="", text_color=ui.MUTED, fg_color=ui.PANEL,
        )
        self.search_empty.grid(row=0, column=0, pady=(36, 0))
        self.tree.bind("<<TreeviewSelect>>", self._on_select_song)
        self.tree.bind("<Double-1>", lambda _e: self._play_selected())

        detail_card = ctk.CTkFrame(page, corner_radius=10, height=116)
        detail_card.grid(row=3, column=0, sticky="ew")
        detail_card.grid_columnconfigure(1, weight=1)

        self.cover_placeholder = ui.record_icon(58)
        self.lbl_cover = ctk.CTkLabel(
            detail_card,
            image=self.cover_placeholder, text="",
            width=92,
            height=92,
            corner_radius=8,
            fg_color=ui.FIELD,
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
        )
        self.lbl_cover.grid(row=0, column=0, rowspan=2, padx=12, pady=12)

        self.lbl_detail_title = ctk.CTkLabel(
            detail_card,
            text="尚未选择歌曲",
            font=ctk.CTkFont(family=FONT_FAMILY, size=15, weight="bold"),
            anchor="w",
        )
        self.lbl_detail_title.grid(row=0, column=1, padx=6, pady=(14, 2), sticky="ew")

        self.lbl_detail_meta = ctk.CTkLabel(
            detail_card,
            text="选中歌曲后，可查看歌词或编辑风格",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=ui.MUTED,
            anchor="w",
        )
        self.lbl_detail_meta.grid(row=1, column=1, padx=6, pady=(0, 12), sticky="ew")

        act_frame = ctk.CTkFrame(detail_card, fg_color="transparent")
        act_frame.grid(row=0, column=2, rowspan=2, padx=12, pady=12)

        self.btn_play = ctk.CTkButton(
            act_frame, text="播放", **ui.PRIMARY, width=86, font=ctk.CTkFont(family=FONT_FAMILY, size=12), command=self._play_selected
        )
        self.btn_play.grid(row=0, column=0, padx=4, pady=4)

        self.btn_open_dir = ctk.CTkButton(
            act_frame,
            text="打开目录",
            width=96,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=self._open_selected_folder,
        )
        self.btn_open_dir.grid(row=0, column=1, padx=4, pady=4)

        self.btn_lyrics = ctk.CTkButton(
            act_frame,
            text="查看歌词",
            width=86,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=self._view_selected_lyrics,
        )
        self.btn_lyrics.grid(row=1, column=0, padx=4, pady=4)

        self.btn_edit_tags = ctk.CTkButton(
            act_frame,
            text="编辑风格",
            width=96,
            text_color=ui.GOLD,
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

        self._page_header(page, "偏好设置", "更改开关或离开页面时，自动保存路径与整理参数。")

        scroll = ctk.CTkScrollableFrame(page, corner_radius=10)
        scroll.grid(row=1, column=0, sticky="nsew", pady=(0, 12))
        scroll.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            scroll,
            text="读取与存储路径", text_color=ui.GOLD,
            font=ctk.CTkFont(family=FONT_FAMILY, size=14, weight="bold"),
        ).grid(row=0, column=0, columnspan=3, padx=12, pady=(10, 8), sticky="w")

        self.var_set_input = tk.StringVar()
        self.var_set_library = tk.StringVar()
        self.var_set_unmatched = tk.StringVar()
        self.var_set_db = tk.StringVar()

        ctk.CTkLabel(scroll, text="读取目录", font=ctk.CTkFont(family=FONT_FAMILY, size=13)).grid(
            row=1, column=0, padx=(14, 8), pady=6, sticky="w"
        )
        ctk.CTkEntry(scroll, textvariable=self.var_set_input, font=ctk.CTkFont(family=FONT_FAMILY, size=12)).grid(
            row=1, column=1, padx=4, pady=6, sticky="ew"
        )
        ctk.CTkButton(
            scroll,
            text="选择目录",
            width=88,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=lambda: self._browse_setting_path(self.var_set_input, True),
        ).grid(row=1, column=2, padx=(4, 14), pady=6)

        ctk.CTkLabel(scroll, text="存储目录", font=ctk.CTkFont(family=FONT_FAMILY, size=13)).grid(
            row=2, column=0, padx=(14, 8), pady=6, sticky="w"
        )
        self.ent_set_library = ctk.CTkEntry(scroll, textvariable=self.var_set_library, font=ctk.CTkFont(family=FONT_FAMILY, size=12))
        self.ent_set_library.grid(row=2, column=1, padx=4, pady=6, sticky="ew")
        self.btn_set_library = ctk.CTkButton(
            scroll,
            text="选择目录",
            width=88,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=lambda: self._browse_setting_path(self.var_set_library, True),
        )
        self.btn_set_library.grid(row=2, column=2, padx=(4, 14), pady=6)

        ctk.CTkLabel(scroll, text="未匹配歌曲目录", font=ctk.CTkFont(family=FONT_FAMILY, size=13)).grid(
            row=3, column=0, padx=(14, 8), pady=6, sticky="w"
        )
        self.ent_set_unmatched = ctk.CTkEntry(scroll, textvariable=self.var_set_unmatched, font=ctk.CTkFont(family=FONT_FAMILY, size=12))
        self.ent_set_unmatched.grid(row=3, column=1, padx=4, pady=6, sticky="ew")
        self.btn_set_unmatched = ctk.CTkButton(
            scroll,
            text="选择目录",
            width=88,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=lambda: self._browse_setting_path(self.var_set_unmatched, True),
        )
        self.btn_set_unmatched.grid(row=3, column=2, padx=(4, 14), pady=6)

        ctk.CTkLabel(scroll, text="曲库索引文件", font=ctk.CTkFont(family=FONT_FAMILY, size=13)).grid(
            row=4, column=0, padx=(14, 8), pady=6, sticky="w"
        )
        ctk.CTkEntry(scroll, textvariable=self.var_set_db, font=ctk.CTkFont(family=FONT_FAMILY, size=12)).grid(
            row=4, column=1, padx=4, pady=6, sticky="ew"
        )
        ctk.CTkButton(
            scroll,
            text="选择文件",
            width=88,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=lambda: self._browse_setting_path(self.var_set_db, False),
        ).grid(row=4, column=2, padx=(4, 14), pady=6)

        ctk.CTkLabel(
            scroll,
            text="曲库归档与音频优化", text_color=ui.GOLD,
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
            text="", wraplength=570, justify="left",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=ui.GOLD,
        )
        self.lbl_naming_preview.grid(row=7, column=1, columnspan=2, padx=(4, 14), pady=(0, 8), sticky="w")

        self.var_set_library.trace_add("write", lambda *_: self._update_naming_preview())
        self.var_set_input.trace_add("write", lambda *_: self._update_naming_preview())

        def option(row: int, label: str, variable: tk.BooleanVar) -> ctk.CTkSwitch:
            switch = ctk.CTkSwitch(
                scroll, text=label, variable=variable, command=self._auto_save_switch_change,
                font=ctk.CTkFont(family=FONT_FAMILY, size=13),
            )
            switch.grid(row=row, column=0, columnspan=3, padx=14, pady=6, sticky="w")
            return switch

        self.sw_save_to_source = option(8, "保存到源目录，歌词、歌曲信息与封面和歌曲放在一起", self.var_org_save_source)
        self.sw_recursive_scan = option(9, "扫描读取目录下的所有子文件夹", self.var_org_recursive)
        self.sw_artist_folder = option(10, "按歌手归档，合唱歌曲归入第一位歌手的目录", self.var_artist_folder)
        self.sw_per_song = option(11, "每首歌创建独立子文件夹", self.var_org_per_song)
        self.sw_split_cue = option(12, "CUE 自动分轨，保留原盘和 CUE。默认输出 FLAC，开启压缩后输出 MP3", self.var_split_cue)
        self.sw_compress = option(13, "压缩为 MP3", self.var_compress)
        self.sw_compress.grid_configure(columnspan=1)
        audio_row = ctk.CTkFrame(scroll, fg_color="transparent")
        audio_row.grid(row=13, column=1, columnspan=2, padx=4, sticky="w")
        self.settings_bitrate = self._bitrate_menu(audio_row, self._auto_save_switch_change)
        self.settings_bitrate.pack(side="left")
        ready = tools_ready()
        ctk.CTkLabel(
            audio_row, text="FFmpeg 已就绪" if ready else "缺少 FFmpeg 或 FFprobe",
            text_color=ui.MUTED if ready else ui.RED,
        ).pack(side="left", padx=16)
        ctk.CTkLabel(
            scroll, text="压缩时保留原件。普通有损单曲的码率不超过目标时，保留原编码。",
            text_color=ui.MUTED, font=ctk.CTkFont(family=FONT_FAMILY, size=12),
        ).grid(row=14, column=0, columnspan=3, padx=14, pady=(0, 6), sticky="w")

        ctk.CTkLabel(
            scroll,
            text="时长校验与元数据", text_color=ui.GOLD,
            font=ctk.CTkFont(family=FONT_FAMILY, size=14, weight="bold"),
        ).grid(row=15, column=0, columnspan=3, padx=12, pady=(16, 8), sticky="w")

        self.sw_verify_duration = ctk.CTkSwitch(
            scroll, variable=self.var_org_verify_dur,
            text="校验本地歌曲、在线音源与歌词时长，减少现场版与剪辑版错配",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13, weight="bold"),
            command=self._auto_save_switch_change,
        )
        self.sw_verify_duration.grid(row=16, column=0, columnspan=3, padx=14, pady=6, sticky="w")

        ctk.CTkLabel(scroll, text="允许最大时长误差（秒）：", font=ctk.CTkFont(family=FONT_FAMILY, size=13)).grid(
            row=17, column=0, padx=(14, 8), pady=6, sticky="w"
        )
        dur_row = ctk.CTkFrame(scroll, fg_color="transparent")
        dur_row.grid(row=17, column=1, columnspan=2, padx=4, pady=6, sticky="w")
        self.var_max_dur_diff = tk.StringVar()
        ctk.CTkEntry(dur_row, textvariable=self.var_max_dur_diff, width=100, font=ctk.CTkFont(family=FONT_FAMILY, size=12)).pack(
            side="left", padx=(0, 10)
        )
        ctk.CTkLabel(
            dur_row,
            text="建议 8 到 15 秒，允许不同版本的尾奏略有差异",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            text_color=ui.MUTED,
        ).pack(side="left")

        self.sw_move_source = ctk.CTkSwitch(
            scroll,
            text="重命名或移动原音频文件（关闭后保留原文件，另存副本）",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13),
            command=self._auto_save_switch_change,
        )
        self.sw_move_source.grid(row=18, column=0, columnspan=3, padx=14, pady=6, sticky="w")

        self.sw_move_unmatched = ctk.CTkSwitch(
            scroll,
            text="将未匹配的歌曲移至未匹配歌曲目录（源目录模式下保留在原位）",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13),
            command=self._auto_save_switch_change,
        )
        self.sw_move_unmatched.grid(row=19, column=0, columnspan=3, padx=14, pady=6, sticky="w")

        self.sw_write_tags = ctk.CTkSwitch(
            scroll,
            text="写入音频标签（歌名、歌手、专辑、风格、年份、封面与歌词）",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13),
            command=self._auto_save_switch_change,
        )
        self.sw_write_tags.grid(row=20, column=0, columnspan=3, padx=14, pady=6, sticky="w")

        self.sw_save_cover = ctk.CTkSwitch(
            scroll, variable=self.var_org_save_cover,
            text="额外保存一份同名独立封面图片（<歌名>.jpg）",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13),
            command=self._auto_save_switch_change,
        )
        self.sw_save_cover.grid(row=21, column=0, columnspan=3, padx=14, pady=6, sticky="w")

        ctk.CTkLabel(scroll, text="同名歌曲冲突策略：", font=ctk.CTkFont(family=FONT_FAMILY, size=13)).grid(
            row=22, column=0, padx=(14, 8), pady=8, sticky="w"
        )
        self.opt_conflict = ctk.CTkOptionMenu(
            scroll,
            values=list(CONFLICT_DISPLAY_TO_KEY.keys()),
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=lambda _v: self._auto_save_switch_change(),
        )
        self.opt_conflict.grid(row=22, column=1, columnspan=2, padx=(4, 14), pady=8, sticky="ew")

        ctk.CTkLabel(scroll, text="每路检索间隔（秒）：", font=ctk.CTkFont(family=FONT_FAMILY, size=13)).grid(
            row=23, column=0, padx=(14, 8), pady=8, sticky="w"
        )
        self.var_delay = tk.StringVar()
        ctk.CTkEntry(scroll, textvariable=self.var_delay, width=100, font=ctk.CTkFont(family=FONT_FAMILY, size=12)).grid(
            row=23, column=1, padx=4, pady=8, sticky="w"
        )

        ctk.CTkLabel(scroll, text="同时刮削歌曲数：", font=ctk.CTkFont(family=FONT_FAMILY, size=13)).grid(
            row=24, column=0, padx=(14, 8), pady=8, sticky="w"
        )
        self.opt_workers = ctk.CTkOptionMenu(
            scroll, width=100, values=[str(i) for i in range(1, MAX_SCRAPE_WORKERS + 1)],
            command=lambda _v: self._auto_save_switch_change(),
        )
        self.opt_workers.grid(row=24, column=1, padx=4, pady=8, sticky="w")
        ctk.CTkLabel(scroll, text="遇到限流时请调低，设为 1 可逐首检索。").grid(
            row=24, column=2, padx=(4, 14), pady=8, sticky="w"
        )

        ctk.CTkLabel(scroll, text="支持的音频后缀：", font=ctk.CTkFont(family=FONT_FAMILY, size=13)).grid(
            row=25, column=0, padx=(14, 8), pady=8, sticky="w"
        )
        self.var_exts = tk.StringVar()
        ctk.CTkEntry(scroll, textvariable=self.var_exts, font=ctk.CTkFont(family=FONT_FAMILY, size=12)).grid(
            row=25, column=1, columnspan=2, padx=(4, 14), pady=8, sticky="ew"
        )

        save_bar = ctk.CTkFrame(page, fg_color="transparent")
        save_bar.grid(row=2, column=0, sticky="ew")

        ctk.CTkButton(
            save_bar,
            text="保存所有设置",
            height=40,
            width=160,
            **ui.PRIMARY,
            font=ctk.CTkFont(family=FONT_FAMILY, size=14, weight="bold"),
            command=lambda: self._collect_settings_ui_to_cfg(show_dialog=True),
        ).pack(side="left", padx=(0, 12))

        ctk.CTkButton(
            save_bar,
            text="恢复程序目录下的默认路径", width=200,
            height=40,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=self._reset_portable_defaults,
        ).pack(side="left")

    # ==========================================================================
    # 配置同步、源目录模式 UI 置灰联动与主题样式
    # ==========================================================================
    def _apply_native_theme(self) -> None:
        for level, ink in {
            "success": ui.GOLD, "warn": ("#99471A", "#F3A077"),
            "error": ui.RED, "info": ui.MUTED,
        }.items():
            self.log_box.tag_config(level, foreground=ui.color(ink), spacing3=4)

        self.tree_style.configure(
            "Treeview", background=ui.color(ui.PANEL), fieldbackground=ui.color(ui.PANEL),
            foreground=ui.color(ui.TEXT), rowheight=32, borderwidth=0, font=(FONT_FAMILY, 10),
        )
        self.tree_style.configure(
            "Treeview.Heading", background=ui.color(ui.SURFACE), foreground=ui.color(ui.GOLD),
            relief="flat", padding=(4, 7), font=(FONT_FAMILY, 10, "bold"),
        )
        self.tree_style.configure("Issues.Treeview", rowheight=28)
        self.tree_style.configure("Issues.Treeview.Heading", padding=(4, 4))
        self.tree_style.map("Treeview.Heading", background=[("active", ui.color(ui.HOVER))])
        self.tree_style.map(
            "Treeview", background=[("selected", ui.color(ui.SELECTED))],
            foreground=[("selected", ui.color(ui.GOLD))],
        )

    def _on_change_theme(self, choice: str) -> None:
        mode = "Dark" if choice == "深色" else "Light"
        ctk.set_appearance_mode(mode)
        self.cfg.setdefault("ui", {})["appearance_mode"] = mode
        save_config(self.cfg, self.cfg_path)
        self._apply_native_theme()

    def _update_source_dir_ui_state(self) -> None:
        """当开启「保存到源目录」时，自动置灰无需配置的存储目录与子文件夹选项。"""
        in_source_mode = bool(self.cfg.get("organize", {}).get("save_to_source_dir", False))
        lib_state = "disabled" if in_source_mode else "normal"

        self.ent_org_library.configure(state="normal")
        if in_source_mode:
            self.var_org_library.set(SOURCE_DIR_MODE_HINT)
        else:
            lib_disp = str(resolve_app_path(self.cfg.get("paths", {}).get("library", "library"), self.app_dir))
            self._last_org_library_display = lib_disp
            self.var_org_library.set(lib_disp)
        self.ent_org_library.configure(state=lib_state)

        self.btn_org_lib_pick.configure(state=lib_state)
        self.btn_org_lib_open.configure(state=lib_state)
        self.chk_org_per_song.configure(state=lib_state)

        self.ent_set_library.configure(state=lib_state)
        self.btn_set_library.configure(state=lib_state)
        self.sw_per_song.configure(state=lib_state)
        compress = self.var_compress.get()
        copy_state = "disabled" if compress else "normal"
        for widget in (self.chk_artist_folder, self.sw_artist_folder, self.chk_compress, self.sw_compress):
            widget.configure(state=lib_state)
        for widget in (self.chk_source, self.sw_save_to_source, self.sw_move_source):
            widget.configure(state=copy_state)
        for menu in (self.quick_bitrate, self.settings_bitrate):
            menu.configure(state="normal" if compress else "disabled")
        for widget in (self.sw_move_unmatched, self.ent_set_unmatched, self.btn_set_unmatched):
            widget.configure(state="disabled" if in_source_mode or compress else "normal")
        self.lbl_copy_mode.configure(
            text="保留原件" if compress else
                 ("分轨为 FLAC" if self.var_split_cue.get() else ""),
        )
        self._update_naming_preview()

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

            self.var_org_save_source.set(bool(org.get("save_to_source_dir", False)))
            self.var_org_recursive.set(bool(org.get("recursive_scan", True)))
            self.var_org_per_song.set(bool(naming.get("per_song_folder", True)))
            self.var_artist_folder.set(bool(naming.get("artist_folder", False)))
            self.var_split_cue.set(bool(org.get("split_cue", True)))
            self.var_compress.set(bool(org.get("compress_audio", False)))
            bitrate = org.get("bitrate_kbps", DEFAULT_BITRATE)
            self.var_bitrate.set(f"{bitrate if bitrate in BITRATES else DEFAULT_BITRATE} kbps")
            self.var_org_verify_dur.set(bool(org.get("verify_duration", True)))
            self.var_max_dur_diff.set(str(org.get("max_duration_diff_sec", 10.0)))
            self._set_switch(self.sw_move_source, bool(org.get("move_source", True)))
            self._set_switch(self.sw_move_unmatched, bool(org.get("move_unmatched", True)))
            self._set_switch(self.sw_write_tags, bool(org.get("write_audio_tags", True)))
            self.var_org_save_cover.set(bool(org.get("save_cover_file", False)))
            self._collect_archive_options()

            conflict_key = str(org.get("conflict_policy", "skip")).lower()
            default_disp = list(CONFLICT_DISPLAY_TO_KEY.keys())[0]
            self.opt_conflict.set(CONFLICT_KEY_TO_DISPLAY.get(conflict_key, default_disp))
            self.var_delay.set(str(org.get("request_delay_sec", 0.35)))
            workers = org.get("scrape_workers")
            if type(workers) is not int or not 1 <= workers <= MAX_SCRAPE_WORKERS:
                workers = DEFAULT_SCRAPE_WORKERS
            self.opt_workers.set(str(workers))
            exts = org.get("supported_extensions") or AUDIO_EXTS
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
        paths = self.cfg.get("paths", {})
        inp_disp = str(resolve_app_path(paths.get("input", "input"), self.app_dir))
        self._last_org_input_display = inp_disp
        self.var_org_input.set(inp_disp)
        self._update_source_dir_ui_state()

    def _update_naming_preview(self) -> None:
        sample = SongMetadata(title="街角的晚风", artist="陈小春", album="街角的晚风", release_year="2025")
        pat = self.cmb_pattern.get().strip() or "{artist} - {title}"
        preview = format_unified_name(pat, sample)
        source = self.var_org_save_source.get()
        root = self.var_set_input.get() if source else self.var_set_library.get()
        path = archive_path(Path(root), sample, preview, ".mp3",
                            self.var_artist_folder.get() and not source, self.var_org_per_song.get() and not source)
        self.lbl_naming_preview.configure(text=f"路径示例  {path}")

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

        try:
            max_dur_val = float(self.var_max_dur_diff.get().strip())
            if max_dur_val < 1:
                raise ValueError
        except ValueError:
            if show_dialog:
                messagebox.showerror("参数错误", "允许最大时长误差必须为大于等于 1 的数字（例如 10）。")
                return False
            max_dur_val = float(self.cfg.get("organize", {}).get("max_duration_diff_sec", 10.0))

        raw_exts = [e.strip().lower() for e in self.var_exts.get().replace("，", ",").split(",") if e.strip()]
        clean_exts = [e if e.startswith(".") else f".{e}" for e in raw_exts] or list(AUDIO_EXTS)

        self.cfg["paths"]["input"] = self.var_set_input.get().strip() or "input"
        # 在源目录模式下输入框被禁用，仅使用 var_set_library 中的已存值
        if self.var_set_library.get().strip():
            self.cfg["paths"]["library"] = self.var_set_library.get().strip()
        if self.var_set_unmatched.get().strip():
            self.cfg["paths"]["unmatched"] = self.var_set_unmatched.get().strip()
        self.cfg["paths"]["database"] = self.var_set_db.get().strip() or "library.db"

        self._collect_archive_options()
        self.cfg["naming"]["pattern"] = self.cmb_pattern.get().strip() or "{artist} - {title}"
        self.cfg["organize"]["max_duration_diff_sec"] = max_dur_val
        self.cfg["organize"]["write_audio_tags"] = bool(self.sw_write_tags.get())
        self.cfg["organize"]["conflict_policy"] = CONFLICT_DISPLAY_TO_KEY.get(self.opt_conflict.get(), "skip")
        self.cfg["organize"]["request_delay_sec"] = delay_val
        self.cfg["organize"]["scrape_workers"] = int(self.opt_workers.get())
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
        self._append_logs([(level, text)])

    def _append_logs(self, logs: list[tuple[str, str]]) -> None:
        self.log_box.configure(state="normal")
        self.log_empty.grid_remove()
        for level, lines in groupby(logs, key=lambda row: row[0]):
            self.log_box.insert("end", "".join(text + "\n" for _, text in lines), level)
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _clear_log(self) -> None:
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_empty.grid()
        self.log_box.configure(state="disabled")

    def _collect_archive_options(self) -> None:
        # 两页共用变量。压缩开启后移动选项保持关闭，避免退出压缩时意外移动原件。
        if self.var_compress.get():
            self.var_org_save_source.set(False)
            self.sw_move_source.deselect()
            self.sw_move_unmatched.deselect()
        if self.var_org_save_source.get():
            self.var_artist_folder.set(False)
        self.cfg["naming"].update(
            artist_folder=self.var_artist_folder.get(),
            per_song_folder=self.var_org_per_song.get(),
        )
        self.cfg["organize"].update(
            save_to_source_dir=self.var_org_save_source.get(),
            recursive_scan=self.var_org_recursive.get(),
            verify_duration=self.var_org_verify_dur.get(),
            save_cover_file=self.var_org_save_cover.get(),
            split_cue=self.var_split_cue.get(),
            compress_audio=self.var_compress.get(),
            bitrate_kbps=int(self.var_bitrate.get().split()[0]),
            move_source=bool(self.sw_move_source.get()),
            move_unmatched=bool(self.sw_move_unmatched.get()),
        )

    def _on_toggle_quick_options(self) -> None:
        self._sync_quick_paths_before_run()
        self._collect_archive_options()
        save_config(self.cfg, self.cfg_path)
        self._update_source_dir_ui_state()

    def _sync_quick_paths_before_run(self) -> None:
        inp = self.var_org_input.get().strip()
        lib = self.var_org_library.get().strip()
        in_source_mode = bool(self.cfg.get("organize", {}).get("save_to_source_dir", False))
        changed = False

        if inp and inp != self._last_org_input_display:
            norm_inp = inp.replace("\\", "/")
            self.cfg["paths"]["input"] = norm_inp
            self.var_set_input.set(norm_inp)
            changed = True

        if (not in_source_mode) and lib and lib != SOURCE_DIR_MODE_HINT and lib != self._last_org_library_display:
            norm_lib = lib.replace("\\", "/")
            self.cfg["paths"]["library"] = norm_lib
            self.var_set_library.set(norm_lib)
            changed = True

        if changed:
            save_config(self.cfg, self.cfg_path)
            self._sync_organize_path_labels()

    def _set_running_state(self, running: bool) -> None:
        self.is_running = running
        if running:
            self._show_issues(False)
            self.issue_tree.delete(*self.issue_tree.get_children())
            self.batch_issues.clear()
            self.issues_tab.configure(text="待处理  0", state="disabled")
            self.lbl_progress.configure(text="正在读取歌曲…")
            self.lbl_percent.configure(text="0%")
        self.btn_start.configure(state="disabled" if running else "normal")
        self.btn_pick_files.configure(state="disabled" if running else "normal")
        self.btn_stop.configure(state="normal" if running else "disabled")

    def _start_organize_folder(self, selected_files: list[Path] | None = None) -> None:
        if self.is_running:
            return
        self._sync_quick_paths_before_run()
        self.stop_event.clear()
        self._set_running_state(True)
        self.progress_bar.set(0.0)
        cfg_snapshot = copy.deepcopy(self.cfg)
        database = cfg_snapshot["paths"]["database"]

        def worker() -> None:
            try:
                res = run_organize_batch(
                    cfg=cfg_snapshot,
                    base_dir=self.app_dir,
                    selected_files=selected_files,
                    on_log=lambda lv, msg: self.ui_queue.put(("log", (lv, msg))),
                    on_progress=lambda cur, tot, name: self.ui_queue.put(("progress", (cur, tot, name))),
                    on_library_count=lambda total: self.ui_queue.put(("library_count", (database, total))),
                    on_issue=lambda item: self.ui_queue.put(("issue", item)),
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
            filetypes=[("音频文件和 CUE", " ".join("*" + ext for ext in (*AUDIO_EXTS, ".cue"))),
                       ("CUE 曲目表", "*.cue"), ("所有文件", "*.*")],
        )
        if not chosen:
            return

        self._start_organize_folder([Path(p) for p in chosen])

    def _stop_organize(self) -> None:
        if self.is_running:
            self.stop_event.set()
            self.lbl_progress.configure(text="正在等待当前歌曲完成后安全停止...")

    def _poll_ui_queue(self) -> None:
        # 大量本地命中时分批让出主线程，保留全部日志，每批只刷新一次进度。
        logs = []
        issues = []
        progress = library_count = done = None
        for _ in range(256):
            try:
                kind, payload = self.ui_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                logs.append(payload)
            elif kind == "progress":
                progress = payload
            elif kind == "library_count":
                database, total = payload
                if database == self.cfg["paths"]["database"]:
                    library_count = total
            elif kind == "issue":
                issues.append(payload)
            elif kind == "done":
                done = payload
                break

        if logs:
            self._append_logs(logs)
        if issues:
            self._add_issues(issues)
        if library_count is not None:
            self.lbl_total_songs.configure(text=f"{library_count:,} 首")
        if progress is not None and (done is None or done.get("stopped")):
            cur, tot, name = progress
            if tot > 0:
                self.progress_bar.set(cur / tot)
                self.lbl_percent.configure(text=f"{cur / tot:.0%}")
                if not self.stop_event.is_set():
                    display = name if len(name) <= 38 else name[:30] + "…" + name[-7:]
                    self.lbl_progress.configure(text=f"{cur} / {tot}    {display}")
            else:
                self.progress_bar.set(0.0)
                self.lbl_progress.configure(text="输入目录暂无可处理的音频文件。")
        if done is not None:
            self._set_running_state(False)
            if self.batch_issues:
                self._show_issues(True)
            self._refresh_sidebar_stats()
            self._refresh_search_styles()
            ok_c = done.get("ok", 0)
            sk_c = done.get("skipped", 0)
            ms_c = done.get("missed", 0)
            er_c = done.get("errors", 0)
            if done.get("stopped"):
                remaining = f"    待处理 {len(self.batch_issues)} 项" if self.batch_issues else ""
                self.lbl_progress.configure(text="整理已停止" + remaining)
            elif done.get("total", 0) > 0:
                self.progress_bar.set(1.0)
                self.lbl_percent.configure(text="100%")
                self.lbl_progress.configure(
                    text=f"整理完成    成功 {ok_c}    跳过或同步 {sk_c}    未匹配 {ms_c}    异常 {er_c}"
                )
            else:
                if self.batch_issues:
                    self.lbl_progress.configure(text=f"未能整理，待处理 {len(self.batch_issues)} 项")
                else:
                    self.lbl_progress.configure(text="整理失败，请查看日志" if er_c else "没有找到可整理的歌曲")
        self.after(100 if self.ui_queue.empty() else 5, self._poll_ui_queue)

    # ==========================================================================
    # 曲库检索、详情与管理
    # ==========================================================================
    def _get_db_and_lib_paths(self) -> tuple[Path, Path]:
        paths = self.cfg.get("paths", {})
        org = self.cfg.get("organize", {})
        db_path = resolve_app_path(paths.get("database", "library.db"), self.app_dir)
        active_lib_raw = paths.get("input", "input") if org.get("save_to_source_dir") else paths.get("library", "library")
        lib_path = resolve_app_path(active_lib_raw, self.app_dir)
        return db_path, lib_path

    def _refresh_sidebar_stats(self) -> None:
        db_path, _ = self._get_db_and_lib_paths()
        try:
            with closing(connect_db(db_path)) as conn:
                total = conn.execute("SELECT COUNT(*) FROM songs").fetchone()[0]
        except Exception:
            # 临时锁库等读取失败时保留最后一次成功取得的收录数。
            return
        self.lbl_total_songs.configure(text=f"{total:,} 首")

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
        self.lbl_cover.configure(image=self.cover_placeholder, text="")
        self.lbl_detail_title.configure(text="尚未选择歌曲")
        self.lbl_detail_meta.configure(text="选中歌曲后，可查看歌词或编辑风格")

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
        if rows:
            self.search_empty.grid_remove()
        else:
            filtered = any((title_q, artist_q, style_q, kw_q))
            self.search_empty.configure(text="没有匹配的歌曲，请调整筛选条件" if filtered else "曲库为空，请先整理歌曲或重建索引")
            self.search_empty.grid()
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
            self.lbl_cover.configure(image=self.cover_placeholder, text="")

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
        ui.set_window_icon(win)
        win.title(f"歌词 - {song.get('unified_name')}")
        win.geometry("540x600")
        win.transient(self)

        tb = ctk.CTkTextbox(win, font=ctk.CTkFont(family=FONT_FAMILY, size=13), wrap="word")
        tb.pack(fill="both", expand=True, padx=14, pady=(14, 8))
        tb.insert("1.0", content)
        tb.configure(state="disabled")

        ctk.CTkButton(
            win,
            text="复制全部歌词", **ui.PRIMARY,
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
        ui.set_window_icon(win)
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
            text_color=ui.MUTED,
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
        ctk.CTkButton(win, text="保存风格标签", **ui.PRIMARY, command=do_save, font=ctk.CTkFont(family=FONT_FAMILY, size=13)).pack(pady=(0, 12))

    def _reindex_library(self) -> None:
        db_path, lib_path = self._get_db_and_lib_paths()
        conn = connect_db(db_path)
        cnt = rebuild_index_from_library(conn, lib_path)
        conn.close()
        self._refresh_sidebar_stats()
        self._refresh_search_styles()
        self._run_search()
        messagebox.showinfo("索引重建完成", f"已扫描目录：\n{lib_path}\n共收录 {cnt} 首歌曲。")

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
    if sys.platform == "win32":
        from ctypes import windll

        windll.shell32.SetCurrentProcessExplicitAppUserModelID("RyanAndArthur.MusicLibrary")
    app = MusicLibraryApp()
    app.mainloop()


if __name__ == "__main__":
    main()
