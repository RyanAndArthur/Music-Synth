#!/usr/bin/env python3
"""
MusicLibrary Windows 桌面图形界面 (CustomTkinter v1.1.0+)
支持：
  1. 批量整理入库（支持「保存到源目录」只需选 input 目录，自动就地输出同名 .lrc / .json / .jpg；支持歌曲与歌词双重时长验证防错配）
  2. 曲库检索管理（按歌名 / 歌手 / 风格 / 歌词检索，封面预览，播放、定位、查歌词、编辑风格、清理失效记录）
  3. 分组设置、路径预览、数据源编辑和智能归档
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
from itertools import groupby, islice
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any

import customtkinter as ctk
import yaml
from PIL import Image

import ui_theme as ui
from app_config import (
    get_app_dir,
    load_or_init_config,
    resolve_app_path,
    save_config,
)
from db import (
    connect_db,
    list_all_styles,
    rebuild_index_from_library,
    remove_missing_songs,
    search_songs,
    update_song_styles,
)
from audio_tags import AUDIO_EXTS, FORMATS, read_embedded
from archive_rules import MODES, archive_mode, preview_upgrades, apply_upgrades
from batch_journal import BatchJournal, BatchState, batch_scope
from organize_music import run_organize_batch
from preferences import GROUPS, QUICK, Preferences, apply_quick
from scrape_sources import normalize_sources
from version import APP_NAME, __version__

FONT_FAMILY = ui.FONT
SOURCE_DIR_MODE_HINT = "已开启「保存到源目录」，文件会保存在原歌曲旁"
LOG_LINES = 2000


def format_duration(ms: int) -> str:
    if not ms or ms <= 0:
        return "-"
    sec = ms // 1000
    return f"{sec // 60:02d}:{sec % 60:02d}"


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
        org = self.cfg["organize"]
        org["scrape_sources"] = normalize_sources(org.get("scrape_sources"))
        archive_mode(self.cfg["naming"])
        appearance = (self.cfg.get("ui") or {}).get("appearance_mode", "Dark")
        ctk.set_appearance_mode(appearance)
        ui.apply_theme()
        super().__init__()
        ui.set_window_icon(self)
        self.app_dir = get_app_dir()
        self.current_page: str = ""
        self._settings_expanded = True
        self._maintenance = False
        self._closing = False
        self._search_after = None
        self._queue_files = []
        self._queue_done = 0
        self._last_org_input_display = ""
        self._last_org_library_display = ""

        self._normal_title = f"{APP_NAME} v{__version__} — 本地音乐曲库整理与检索工具"
        self.title(self._normal_title)
        self.geometry("1160x750")
        self.minsize(980, 650)

        self.ui_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.worker_thread: threading.Thread | None = None
        self.stop_event = threading.Event()
        self.is_running = False
        self._logs_trimmed = False
        self.batch_issues: list[dict[str, str]] = []
        self._saved_batch = BatchState()

        self.search_rows: list[dict[str, Any]] = []
        self.selected_song: dict[str, Any] = {}
        self.cover_ctk_image: ctk.CTkImage | None = None
        self.style_display_map: dict[str, str] = {}

        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        self._build_sidebar()
        self._build_pages()
        self._sync_organize_path_labels()
        self._refresh_sidebar_stats()
        self._show_page("organize")
        self._restore_batch()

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
        ).grid(row=0, column=0, padx=18, pady=(21, 17), sticky="w")
        ctk.CTkFrame(self.sidebar, height=1, fg_color=ui.BORDER).grid(
            row=1, column=0, padx=18, pady=(0, 18), sticky="ew"
        )

        self.nav_buttons: dict[str, ctk.CTkButton] = {}
        nav_items = [("organize", "批量整理"), ("search", "曲库检索"), ("settings", "偏好设置")]
        self.nav_icons = {key: (ui.nav_icon(key, False), ui.nav_icon(key, True)) for key, _ in nav_items}
        for idx, (key, label) in enumerate(nav_items, start=2):
            btn = ctk.CTkButton(
                self.sidebar, text=f"  {label}", image=self.nav_icons[key][0], anchor="w",
                width=166, height=40, border_spacing=10, corner_radius=8,
                font=ctk.CTkFont(family=FONT_FAMILY, size=14),
                fg_color="transparent", text_color=ui.MUTED, hover_color=ui.SURFACE,
                command=self._toggle_settings if key=="settings" else lambda k=key: self._show_page(k),
            )
            btn.grid(row=idx, column=0, padx=14, pady=4, sticky="ew")
            self.nav_buttons[key] = btn

        self.subnav = ctk.CTkFrame(self.sidebar, fg_color="transparent", height=1, width=1)
        self.subnav.grid(row=5, column=0, sticky="new", padx=(33, 14))
        self.subnav.grid_columnconfigure(1, weight=1)
        ctk.CTkFrame(self.subnav, width=1, height=1, fg_color=ui.BORDER).grid(row=0, column=0, rowspan=3,
                                                                    sticky="ns", pady=5)
        self.sub_buttons = {}
        for idx, (key, name) in enumerate(GROUPS.items()):
            button = ctk.CTkButton(self.subnav, text=name, height=35, width=132,
                                   anchor="w", border_spacing=9, font=ctk.CTkFont(family=ui.FONT, size=13),
                                   command=lambda k=key: self._open_settings(k))
            button.grid(row=idx, column=1, padx=(10, 0), pady=2, sticky="ew")
            self.sub_buttons[key] = button

        stats = ctk.CTkFrame(self.sidebar, corner_radius=10, fg_color=ui.PANEL, width=1)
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
        for widget in (stats, *stats.winfo_children()):
            widget.bind("<Button-1>", lambda _: self._show_page("search"))
            widget.configure(cursor="hand2")

        theme_frame = ctk.CTkFrame(self.sidebar, fg_color="transparent", width=1)
        theme_frame.grid(row=7, column=0, padx=20, pady=(0, 12), sticky="ew")
        ctk.CTkLabel(theme_frame, text="界面外观", text_color=ui.MUTED).pack(side="left")
        self.opt_theme = ctk.CTkSegmentedButton(
            theme_frame, values=["浅色", "深色"], width=94, selected_color=ui.SELECTED,
            text_color=ui.TEXT, fg_color=ui.BORDER,
            selected_hover_color=ui.HOVER, unselected_color=ui.FIELD, unselected_hover_color=ui.HOVER,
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
        self.container.grid(row=0, column=1, sticky="nsew", padx=21, pady=17)
        self.container.grid_propagate(False)
        self.container.grid_rowconfigure(0, weight=1)
        self.container.grid_columnconfigure(0, weight=1)

        self.pages: dict[str, ctk.CTkFrame] = {}
        self._build_organize_page()
        self._build_search_page()
        self.preferences = Preferences(self.container, self.cfg, self.app_dir, self._save_settings,
                                       self._preview_upgrades, self._settings_dirty, self._open_settings)
        self.pages["settings"] = self.preferences

    def _settings_dirty(self, dirty):
        arrow = "⌄" if self._settings_expanded else "›"
        self.nav_buttons["settings"].configure(text="  偏好设置" + ("  •" if dirty else "") + "   " + arrow)

    def _toggle_settings(self):
        if self.current_page == "settings":
            self._settings_expanded = not self._settings_expanded
            self._update_subnav()
        else:
            self._open_settings(self.preferences.group)

    def _open_settings(self, group, expand=None):
        self.preferences.show(group, expand)
        self._show_page("settings")

    def _update_subnav(self):
        self._settings_dirty(self.preferences.dirty)
        if self._settings_expanded:
            self.subnav.grid()
        else:
            self.subnav.grid_remove()
        for key, btn in self.sub_buttons.items():
            active = self.current_page=="settings" and self.preferences.group==key
            btn.configure(fg_color=ui.SELECTED if active else "transparent",
                          hover_color=ui.SELECTED if active else ui.SURFACE,
                          text_color=ui.GOLD if active else ui.MUTED)

    def _show_page(self, page_key: str) -> None:
        if self.current_page == "organize" and page_key != "organize" and not self._sync_quick_paths_before_run():
            return
        if page_key=="settings":
            self._settings_expanded = True

        self.current_page = page_key
        self._update_subnav()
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
    def _build_organize_page(self) -> None:
        page = ctk.CTkFrame(self.container, fg_color="transparent")
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(3, weight=1)
        self.pages["organize"] = page
        self._page_header(page, "批量整理", "匹配歌曲信息、歌词与封面。点击整理规则可调整对应偏好。")
        card = ctk.CTkFrame(page, corner_radius=12)
        card.grid(row=1, column=0, sticky="ew", pady=(0, 12))
        card.grid_columnconfigure((0, 1), weight=1, uniform="dirs")
        self.var_org_input, self.var_org_library = tk.StringVar(), tk.StringVar()
        for col, (key, label, var) in enumerate((
            ("input", "读取目录", self.var_org_input), ("library", "存储目录", self.var_org_library)
        )):
            tile = ctk.CTkFrame(card, fg_color=ui.FIELD, corner_radius=9, border_width=1)
            tile.grid(row=0, column=col, padx=(16, 6) if col==0 else (6, 16), pady=(14, 4), sticky="ew")
            tile.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(tile, text="  "+label, image=ui.preference_icon("paths"), compound="left",
                         text_color=ui.MUTED, height=25, font=ctk.CTkFont(family=ui.FONT, size=12)).grid(
                             row=0, column=0, sticky="w", padx=12, pady=(5, 0))
            entry = ctk.CTkEntry(tile, textvariable=var, border_width=0, height=29, width=1)
            entry.grid(row=1, column=0, columnspan=3, padx=8, pady=(0, 6), sticky="ew")
            entry.bind("<Return>", lambda _: self._sync_quick_paths_before_run())
            pick = ctk.CTkButton(tile, text="选择目录", width=70, height=23, fg_color="transparent",
                                  text_color=ui.GOLD, command=lambda k=key: self._quick_pick_folder(k))
            pick.grid(row=0, column=1, pady=(4, 0))
            op = ctk.CTkButton(tile, text="打开", width=49, height=23, fg_color="transparent",
                                text_color=ui.GOLD, command=lambda k=key: self._open_configured_folder(k))
            op.grid(row=0, column=2, padx=(0, 7), pady=(4, 0))
            if key=="library":
                self.ent_org_library, self.btn_org_lib_pick, self.btn_org_lib_open = entry, pick, op
            else:
                self.ent_org_input, self.btn_org_input_pick = entry, pick

        summary = ctk.CTkFrame(card, fg_color="transparent")
        summary.grid(row=1, column=0, columnspan=2, padx=16, pady=(4, 6), sticky="ew")
        summary.grid_columnconfigure((0, 1, 2), weight=1, uniform="summary")
        self.shortcuts = {}
        for col, (key, icon, panel) in enumerate((("archive", "naming", "naming"), ("scrape", "sources", "sources"),
                                                  ("audio", "flat", None))):
            btn = ctk.CTkButton(summary, text="", anchor="w", image=ui.preference_icon(icon),
                                fg_color="transparent", hover_color=ui.SURFACE, width=1, height=48,
                                font=ctk.CTkFont(family=ui.FONT, size=13),
                                command=lambda k=key, p=panel: self._open_settings(k, p))
            btn.grid(row=0, column=col, sticky="ew", padx=3)
            self.shortcuts[key] = btn
        ctk.CTkFrame(card, height=1, fg_color=ui.BORDER).grid(row=2, column=0, columnspan=2,
                                                              padx=17, sticky="ew")
        options = ctk.CTkFrame(card, fg_color="transparent")
        options.grid(row=3, column=0, columnspan=2, sticky="ew", padx=16, pady=(9, 12))
        self.quick_checks = {}
        for col, (key, label) in enumerate(QUICK.items()):
            options.grid_columnconfigure(col, weight=1)
            check = ctk.CTkCheckBox(options, text=label, width=1, checkbox_width=16, checkbox_height=16,
                                     font=ctk.CTkFont(family=ui.FONT, size=12),
                                     command=lambda k=key: self._on_toggle_quick_options(k))
            check.grid(row=0, column=col, sticky="w")
            self.quick_checks[key] = check

        ctrl_card = ctk.CTkFrame(page, fg_color=ui.PANEL, corner_radius=12)
        ctrl_card.grid(row=2, column=0, sticky="ew", pady=(0, 12))
        ctrl_card.grid_columnconfigure(0, weight=1)

        btn_row = ctk.CTkFrame(ctrl_card, fg_color="transparent")
        btn_row.grid(row=2, column=0, padx=18, pady=(12, 6), sticky="ew")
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
        self.btn_resume = ctk.CTkButton(btn_row, text="继续上次", height=40, width=134,
                                       command=lambda: self._start_organize_folder(action="resume"))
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
        self.queue_tab = ctk.CTkButton(tabs, text="整理队列", width=102, font=tab_font, state="disabled",
                                       command=lambda: self._show_issues(False, queue_visible=True))
        self.queue_tab.pack(side="left", padx=(6, 0))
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
        self._build_queue(log_panel)
        self._build_issues(log_panel)
        self._show_issues(False)

    def _build_issues(self, panel: ctk.CTkFrame) -> None:
        self.issue_actions = ctk.CTkFrame(panel, fg_color="transparent")
        self.issue_actions.grid(row=0, column=1, padx=14, pady=10, sticky="e")
        self.retry_buttons = []
        for label, action in (("重试选中", "retry"), ("全部重试", "retry_all")):
            button = ctk.CTkButton(self.issue_actions, text=label, width=74,
                                   command=lambda a=action: self._start_organize_folder(action=a))
            button.pack(side="left", padx=(0, 5))
            self.retry_buttons.append(button)
        ctk.CTkButton(self.issue_actions, text="定位文件", width=74, command=self._locate_issue).pack(side="left")
        ctk.CTkButton(self.issue_actions, text="导出清单", width=74, command=self._export_issues).pack(
            side="left", padx=(5, 0))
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

    def _build_queue(self, panel):
        self.queue_box = ctk.CTkTextbox(panel, wrap="none", state="disabled",
                                       font=ctk.CTkFont(family=FONT_FAMILY, size=13))
        self.queue_box.grid(row=1, column=0, columnspan=2, sticky="nsew", padx=14, pady=(0, 14))
        self.queue_actions = ctk.CTkFrame(panel, fg_color="transparent")
        self.queue_actions.grid(row=0, column=1, padx=14, pady=10, sticky="e")
        for label, step in (("上一页", -1), ("当前", 0), ("下一页", 1)):
            ctk.CTkButton(self.queue_actions, text=label, width=62,
                          command=lambda s=step: self._render_queue(s)).pack(side="left", padx=3)
        self._queue_page = None

    def _render_queue(self, step=None):
        total = len(self._queue_files)
        if not total or not self._queue_visible:
            return
        last = (total - 1) // 100
        current = min(self._queue_done // 100, last)
        if step == 0:
            self._queue_page = None
        if step:
            page = current if self._queue_page is None else self._queue_page
            self._queue_page = max(0, min(page + step, last))
        start = (current if self._queue_page is None else self._queue_page) * 100
        rows = []
        for i, name in enumerate(self._queue_files[start:start+100], start):
            status = "已处理" if i < self._queue_done else ("待处理" if self.is_running else "未处理")
            rows.append(f"{i+1:>5}     {status}     {name}")
        self.queue_box.configure(state="normal")
        self.queue_box.delete("1.0", "end")
        self.queue_box.insert("end", "\n".join(rows))
        if self._queue_page is None:
            self.queue_box.see(f"{self._queue_done-start+1}.0")
        self.queue_box.configure(state="disabled")

    def _show_issues(self, visible: bool, queue_visible=False) -> None:
        self._queue_visible = queue_visible
        self._render_queue()
        for tab, body, actions, active in (
            (self.log_tab, self.log_body, self.log_clear, not (visible or queue_visible)),
            (self.queue_tab, self.queue_box, self.queue_actions, queue_visible),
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
        ctk.CTkLabel(page, text="曲库检索", font=(ui.FONT, 24, "bold")).grid(
            row=0, column=0, sticky="w", pady=(4, 14))

        self._scopes = {"全部字段": "keyword", "歌曲名": "title", "歌手": "artist", "专辑": "album", "歌词": "lyrics"}
        self._search_request = threading.Event()
        self._search_database = None
        self._styles_dirty = True
        self._sort_column = ""
        self._sort_reverse = False
        self._result_page = 0
        self._page_size = 100

        filters = ctk.CTkFrame(page, fg_color="transparent")
        filters.grid(row=1, column=0, sticky="ew", pady=(0, 14))
        filters.columnconfigure(0, weight=1)
        box = ctk.CTkFrame(filters, fg_color=ui.PANEL, border_width=1, corner_radius=9)
        box.grid(row=0, column=0, sticky="ew")
        box.columnconfigure(3, weight=1)
        ctk.CTkLabel(box, text="", image=ui.nav_icon("search", False)).grid(row=0, column=0, padx=(12, 0))
        self.cmb_s_scope = ctk.CTkOptionMenu(
            box, values=list(self._scopes), width=94, height=32, fg_color=ui.PANEL,
            button_color=ui.PANEL, command=lambda _: self._run_search())
        self.cmb_s_scope.grid(row=0, column=1, pady=3)
        ctk.CTkFrame(box, width=1, height=22, fg_color=ui.BORDER).grid(row=0, column=2)
        self.ent_s_kw = ctk.CTkEntry(box, height=32, width=110, border_width=0, fg_color=ui.PANEL,
                                     placeholder_text="输入关键词")
        self.ent_s_kw.grid(row=0, column=3, padx=(6, 8), sticky="ew")
        self.ent_s_kw.bind("<KeyRelease>", self._schedule_search)
        self.ent_s_kw.bind("<Return>", lambda _: self._run_search())
        self.ent_s_kw.bind("<Escape>", lambda _: self._reset_search())
        self.cmb_s_style = ctk.CTkOptionMenu(
            filters, values=["全部风格"], width=148, height=38, dynamic_resizing=False,
            fg_color=ui.PANEL, button_color=ui.PANEL, command=lambda _: self._run_search())
        self.cmb_s_style.grid(row=0, column=1, padx=10)
        ctk.CTkButton(filters, text="显示全部", width=84, height=38, fg_color=ui.PANEL,
                      border_width=1, command=self._reset_search).grid(row=0, column=2)
        self.lbl_search_count = ctk.CTkLabel(filters, text="0 首", text_color=ui.MUTED, anchor="e")
        self.lbl_search_count.grid(row=0, column=3, padx=(12, 0))

        table = ctk.CTkFrame(page, corner_radius=10, border_width=1)
        table.grid(row=2, column=0, sticky="nsew")
        table.grid_rowconfigure(0, weight=1)
        table.grid_columnconfigure(0, weight=1)
        self.tree_style = ttk.Style()
        self.tree_style.theme_use("default")
        self._apply_native_theme()
        self.tree_style.configure("Library.Treeview", rowheight=int(43 * page._get_widget_scaling()))
        self._columns = {
            "title": ("歌曲名", "title", 148), "artist": ("歌手", "artist", 108),
            "styles": ("风格", "styles_text", 107), "album": ("专辑", "album", 122),
            "year": ("年份", "release_year", 70), "duration": ("时长", "duration_ms", 70),
            "lrc": ("歌词", "has_lrc", 66),
        }
        self.tree = ttk.Treeview(table, columns=tuple(self._columns), show="headings",
                                 selectmode="browse", style="Library.Treeview", height=4)
        for col, (text, _, width) in self._columns.items():
            narrow = col in ("year", "duration", "lrc")
            anchor = "center" if narrow else "w"
            self.tree.column(col, width=int(width * page._get_widget_scaling()), anchor=anchor,
                             minwidth=52, stretch=not narrow)
            self.tree.heading(col, text=text, anchor=anchor, command=lambda c=col: self._sort_tree(
                c, self._sort_column == c and not self._sort_reverse))
        scroll_y = ctk.CTkScrollbar(table, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll_y.set)
        self.tree.grid(row=0, column=0, sticky="nsew", padx=(9, 0), pady=7)
        scroll_y.grid(row=0, column=1, sticky="ns", pady=8, padx=(0, 2))
        self.search_empty = ctk.CTkLabel(table, text="", text_color=ui.MUTED, fg_color=ui.PANEL)
        self.search_empty.grid(row=0, column=0, pady=(36, 0))
        self.tree.bind("<<TreeviewSelect>>", self._on_select_song)
        self.tree.bind("<Double-1>", lambda e: self._play_selected() if self.tree.identify_row(e.y) else None)
        self.tree.bind("<Return>", lambda _: self._play_selected())

        detail = ctk.CTkFrame(page, corner_radius=10, border_width=1)
        detail.grid(row=3, column=0, sticky="ew", pady=(14, 16))
        detail.columnconfigure(1, weight=1)
        self.cover_placeholder = ui.record_icon(46)
        self.lbl_cover = ctk.CTkLabel(detail, image=self.cover_placeholder, text="", width=70,
                                      height=70, corner_radius=8, fg_color=ui.FIELD)
        self.lbl_cover.grid(row=0, column=0, rowspan=3, padx=15, pady=(14, 12))
        self.lbl_detail_title = ctk.CTkLabel(detail, text="", font=(ui.FONT, 16, "bold"),
                                             width=1, height=25, anchor="w")
        self.lbl_detail_title.grid(row=0, column=1, sticky="ew", padx=(0, 14), pady=(14, 0))
        self.lbl_detail_meta = ctk.CTkLabel(detail, text="", font=(ui.FONT, 12), text_color=ui.MUTED,
                                            width=1, height=22, anchor="w")
        self.lbl_detail_meta.grid(row=1, column=1, sticky="ew", padx=(0, 14))
        self.lbl_detail_path = ctk.CTkLabel(detail, text="", font=(ui.FONT, 12), text_color=ui.MUTED,
                                            width=1, height=22, anchor="w")
        self.lbl_detail_path.grid(row=2, column=1, sticky="ew", padx=(0, 14), pady=(0, 12))
        actions = ctk.CTkFrame(detail, fg_color="transparent")
        actions.grid(row=3, column=0, columnspan=2, sticky="w", padx=15, pady=(0, 14))
        self.btn_play = ctk.CTkButton(actions, text="▷  播放", **ui.PRIMARY, width=86, command=self._play_selected)
        self.btn_open_dir = ctk.CTkButton(actions, text="文件位置", width=94, command=self._open_selected_folder)
        self.btn_lyrics = ctk.CTkButton(actions, text="查看歌词", width=94, command=self._view_selected_lyrics)
        self.btn_edit_tags = ctk.CTkButton(actions, text="编辑风格", width=94, command=self._edit_selected_styles)
        self._song_actions = (self.btn_play, self.btn_open_dir, self.btn_lyrics, self.btn_edit_tags)
        for button in self._song_actions:
            button.configure(height=32)
            button.pack(side="left", padx=(0, 9))
        self._clear_detail_panel()

        ctk.CTkFrame(page, height=1, corner_radius=0, fg_color=ui.BORDER).grid(row=4, column=0, sticky="ew")
        footer = ctk.CTkFrame(page, fg_color="transparent")
        footer.grid(row=5, column=0, sticky="ew", pady=(10, 0))
        self._page_note = ctk.CTkLabel(footer, text="", text_color=ui.MUTED)
        self._page_note.pack(side="left")
        self._pager = ctk.CTkFrame(footer, fg_color="transparent")
        self._prev_page = ctk.CTkButton(self._pager, text="上一页", width=66,
                                        command=lambda: self._render_results(self._result_page - 1))
        self._next_page = ctk.CTkButton(self._pager, text="下一页", width=66,
                                        command=lambda: self._render_results(self._result_page + 1))
        self._prev_page.pack(side="left", padx=8)
        self._next_page.pack(side="left")
        self.btn_cleanup = ctk.CTkButton(footer, text="清理失效记录", fg_color="transparent",
                                         text_color=ui.MUTED, command=self._clean_stale_records, width=110)
        self.btn_cleanup.pack(side="right")
        self.btn_reindex = ctk.CTkButton(footer, text="重建索引", fg_color="transparent",
                                         text_color=ui.MUTED, command=self._reindex_library, width=84)
        self.btn_reindex.pack(side="right")

    # ==========================================================================
    # 页面 3：路径与参数设置
    # ==========================================================================
    def _save_settings(self, cfg):
        save_config(cfg, self.cfg_path)
        db_changed = self.cfg["paths"]["database"] != cfg["paths"]["database"]
        scope_changed = batch_scope(self.cfg, self.app_dir) != batch_scope(cfg, self.app_dir)
        self.cfg = cfg
        self._sync_organize_path_labels()
        if scope_changed and not self.is_running:
            self._restore_batch()
        if db_changed:
            self._refresh_sidebar_stats()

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
        self.tree_style.configure("Preview.Treeview", rowheight=23, background=ui.color(ui.FIELD),
                                  fieldbackground=ui.color(ui.FIELD))
        self.tree_style.configure("Issues.Treeview.Heading", padding=(4, 4))
        self.tree_style.map("Treeview.Heading", background=[("active", ui.color(ui.HOVER))])
        self.tree_style.map(
            "Treeview", background=[("selected", ui.color(ui.SELECTED))],
            foreground=[("selected", ui.color(ui.GOLD))],
        )

    def _on_change_theme(self, choice: str) -> None:
        mode = "Dark" if choice == "深色" else "Light"
        cfg = copy.deepcopy(self.cfg)
        cfg.setdefault("ui", {})["appearance_mode"] = mode
        try:
            save_config(cfg, self.cfg_path)
        except OSError as exc:
            self.opt_theme.set("深色" if ctk.get_appearance_mode() == "Dark" else "浅色")
            messagebox.showerror("外观未保存", str(exc), parent=self)
            return
        ctk.set_appearance_mode(mode)
        self.cfg = cfg
        self.preferences.base["ui"] = copy.deepcopy(cfg["ui"])
        self._apply_native_theme()

    def _sync_organize_path_labels(self):
        paths, org, naming = self.cfg["paths"], self.cfg["organize"], self.cfg["naming"]
        source, compress = org["save_to_source_dir"], org["compress_audio"]
        self._last_org_input_display = str(resolve_app_path(paths["input"], self.app_dir))
        self._last_org_library_display = str(resolve_app_path(paths["library"], self.app_dir))
        self.var_org_input.set(self._last_org_input_display)
        self.var_org_library.set(SOURCE_DIR_MODE_HINT if source else self._last_org_library_display)
        for key, check in self.quick_checks.items():
            value = naming[key] if key in naming else org[key]
            blocked = (source and key in ("per_song_folder", "compress_audio")) or (
                        compress and key=="save_to_source_dir")
            check.configure(state="normal")
            if value and not blocked:
                check.select()
            else:
                check.deselect()
            check.configure(state="disabled" if blocked or self.is_running else "normal")
        for widget in (self.ent_org_library, self.btn_org_lib_pick, self.btn_org_lib_open):
            widget.configure(state="disabled" if source or self.is_running else "normal")
        for widget in (self.ent_org_input, self.btn_org_input_pick):
            widget.configure(state="disabled" if self.is_running else "normal")
        mode = archive_mode(naming)
        brief = "保存到源目录" if source else MODES[mode]
        if mode=="smart" and not source:
            brief += f" · {naming['artist_threshold']} 首起"
        count = sum(s["enabled"] for s in org["scrape_sources"])
        audio = (f"MP3 · {org['bitrate_kbps']} kbps" if compress else
                 ("原格式 · CUE 分轨" if org["split_cue"] else "保留原格式"))
        for key, summary in (("archive", brief), ("scrape", f"{count} 个来源 · {org['scrape_workers']} 首并发"),
                             ("audio", audio)):
            self.shortcuts[key].configure(text=f"  {GROUPS[key]}    ›\n  {summary}")

    def _quick_pick_folder(self, key: str):
        current = resolve_app_path(self.cfg["paths"].get(key, key), self.app_dir)
        chosen = filedialog.askdirectory(title="选择文件夹", initialdir=current if current.exists() else self.app_dir)
        if chosen:
            (self.var_org_input if key=="input" else self.var_org_library).set(chosen)
            self._sync_quick_paths_before_run()

    def _open_configured_folder(self, key: str):
        if not self._sync_quick_paths_before_run():
            return
        p = resolve_app_path(self.cfg["paths"].get(key, key), self.app_dir)
        try:
            p.mkdir(parents=True, exist_ok=True)
            os.startfile(str(p))
        except OSError as exc:
            messagebox.showerror("无法打开目录", str(exc))

    # 批处理日志

    def _append_log(self, level: str, text: str) -> None:
        self._append_logs([(level, text)])

    def _append_logs(self, logs: list[tuple[str, str]]) -> None:
        self.log_box.configure(state="normal")
        self.log_empty.grid_remove()
        for level, lines in groupby(logs, key=lambda row: row[0]):
            self.log_box.insert("end", "".join(text + "\n" for _, text in lines), level)
        first = int(self.log_box.index("end-1c").split(".")[0]) - LOG_LINES
        if first > 1:
            self.log_box.delete("1.0", f"{first}.0")
            if not self._logs_trimmed:
                self._logs_trimmed = True
                self.log_tab.configure(text="最近日志")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _clear_log(self) -> None:
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_empty.grid()
        self._logs_trimmed = False
        self.log_tab.configure(text="整理日志")
        self.log_box.configure(state="disabled")

    def _on_toggle_quick_options(self, key):
        value = bool(self.quick_checks[key].get())
        if not self._sync_quick_paths_before_run():
            return
        cfg = copy.deepcopy(self.cfg)
        apply_quick(cfg, key, value)
        changed = [key]
        if key=="compress_audio" and value:
            changed.extend(("move_source", "move_unmatched", "save_to_source_dir"))
        self._commit_quick(cfg, changed)

    def _commit_quick(self, cfg, keys):
        try:
            self._save_settings(cfg)
        except OSError as exc:
            self._sync_organize_path_labels()
            messagebox.showerror("设置未保存", str(exc))
            return False
        self.preferences.quick_change(cfg, keys)
        return True

    def _sync_quick_paths_before_run(self) -> bool:
        cfg = copy.deepcopy(self.cfg)
        changed = []
        for key, value, previous in (("input", self.var_org_input.get(), self._last_org_input_display),
                                     ("library", self.var_org_library.get(), self._last_org_library_display)):
            value = value.strip()
            if value and value!=previous and value!=SOURCE_DIR_MODE_HINT:
                cfg["paths"][key] = value.replace("\\", "/")
                changed.append(key)
        return not changed or self._commit_quick(cfg, changed)

    def _restore_batch(self, state: BatchState | None = None) -> None:
        if state is None:
            state = BatchJournal(self.app_dir, self.cfg, lambda msg: self._append_log("warn", msg)).read()
            self._show_issues(False)
            self.lbl_progress.configure(text="可继续上次整理" if state.pending else "准备就绪")
        self._saved_batch = state
        issues = [issue for issue, _ in state.failures]
        if issues != self.batch_issues:
            self.issue_tree.delete(*self.issue_tree.get_children())
            self.batch_issues.clear()
            self.issues_tab.configure(text="待处理  0", state="disabled")
            if issues:
                self._add_issues(issues)
        self._sync_recovery_buttons()

    def _sync_recovery_buttons(self) -> None:
        busy = self.is_running or self._maintenance
        remaining = len(self._saved_batch.pending)
        if remaining:
            self.btn_resume.configure(text=f"继续上次 · {remaining:,}", state="disabled" if busy else "normal")
            self.btn_resume.pack(side="left", padx=(10, 0))
        else:
            self.btn_resume.pack_forget()
        for button in self.retry_buttons:
            button.configure(state="disabled" if busy or not self._saved_batch.failures else "normal")

    def _set_running_state(self, running: bool) -> None:
        self.is_running = running
        self._sync_recovery_buttons()
        self._sync_organize_path_labels()
        if running:
            self._show_issues(False)
            self._queue_done = 0
            self._queue_page = None
            self._queue_files = []
            self.queue_tab.configure(text="整理队列", state="disabled")
            self.issue_tree.delete(*self.issue_tree.get_children())
            self.batch_issues.clear()
            self.issues_tab.configure(text="待处理  0", state="disabled")
            self.lbl_progress.configure(text="正在读取歌曲…")
            self.lbl_percent.configure(text="0%")
        self.btn_start.configure(state="disabled" if running else "normal")
        self.btn_pick_files.configure(state="disabled" if running else "normal")
        self.btn_stop.configure(state="normal" if running else "disabled")

    def _start_organize_folder(self, selected_files: list[Path] | None = None, *, action: str = "") -> None:
        saved = self._saved_batch
        if self.is_running or self._maintenance or not self._sync_quick_paths_before_run():
            return
        if action and saved is not self._saved_batch:
            return  # 同步快速路径期间已切换曲库
        selection = self.issue_tree.selection()
        if action == "retry" and not selection:
            return
        if not action and self._saved_batch.pending and not messagebox.askyesno(
                "仍有未完成的整理", "开始新批次会替换上次的断点和待处理清单。确定要开始吗？", parent=self):
            return
        self.stop_event.clear()
        self._set_running_state(True)
        self.progress_bar.set(0.0)
        cfg_snapshot = copy.deepcopy(self.cfg)
        database = cfg_snapshot["paths"]["database"]

        def log(level, message):
            self.ui_queue.put(("log", (level, message)))

        def worker() -> None:
            journal = BatchJournal(self.app_dir, cfg_snapshot, lambda msg: log("warn", msg))

            def report(item):
                journal.issue(item)
                self.ui_queue.put(("issue", item))

            def progress(cur, total, name):
                journal.position = cur
                self.ui_queue.put(("progress", (cur, total, name)))

            try:
                files, tracks = selected_files, None
                if action:
                    index = int(selection[0]) if selection else 0
                    journal.requested, journal.state = saved.select(cfg_snapshot, action, index)
                    files = list(dict.fromkeys(Path(t.path) for t in journal.requested))
                    tracks = {(Path(t.path), t.number) for t in journal.requested if t.number}
                    # 恢复时可能已发布过未及记录的副本。采用手选模式，保留原件，避免覆盖或重复编号。
                    cfg_snapshot["organize"].update(move_source=False, move_unmatched=False, conflict_policy="skip")
                    if files:
                        log("info", "继续整理或重试时保留原件，同名文件只补缺。")
                    else:
                        log("warn", "没有可重试的曲目，请核对文件位置、扫描设置或目录升级状态。")
                if action and not files:
                    journal.start([])
                    res = {"total": 0}
                else:
                    res = run_organize_batch(
                        cfg=cfg_snapshot, base_dir=self.app_dir, selected_files=files, resume_tracks=tracks,
                        on_log=log, on_progress=progress, on_issue=report,
                        on_library_count=lambda total: self.ui_queue.put(("library_count", (database, total))),
                        on_queue=lambda names: self.ui_queue.put(("queue", names)),
                        on_plan=journal.start, on_checkpoint=journal.checkpoint, stop_event=self.stop_event,
                    )
            except Exception as exc:
                log("error", f"执行异常：{exc}")
                res = {"errors": 1, "total": 0}
            res["journal"] = (journal.scope, journal.finish())
            self.ui_queue.put(("done", res))

        self.worker_thread = threading.Thread(target=worker, daemon=True)
        self.worker_thread.start()

    def _start_organize_selected_files(self) -> None:
        if self.is_running or self._maintenance or not self._sync_quick_paths_before_run():
            return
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
        # 大量本地命中时分批让出主线程，每批只刷新一次进度。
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
            elif kind == "queue":
                self._queue_files = payload
                self.queue_tab.configure(text=f"整理队列  {len(payload)}", state="normal" if payload else "disabled")
            elif kind == "maintenance":
                self._maintenance_done(*payload)
            elif kind == "search":
                self._finish_search(*payload)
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
        if progress is not None:
            self._queue_done = progress[0]
            self._render_queue()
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
            if self._closing:
                self.destroy()
                return
            if "journal" in done:
                scope, saved = done["journal"]
                self._restore_batch(saved if scope == batch_scope(self.cfg, self.app_dir) else None)
            self._render_queue()
            if self.batch_issues:
                self._show_issues(True)
            self._refresh_sidebar_stats()
            if self.current_page == "search":
                self._refresh_search_styles()
                self._run_search()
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
        # 与下一次检索共用连接。在批量整理页也无需扫描整张风格表。
        self._styles_dirty = True

    def _clear_detail_panel(self) -> None:
        self.selected_song = {}
        self.cover_ctk_image = None
        self.lbl_cover.configure(image=self.cover_placeholder)
        self.lbl_detail_title.configure(text="尚未选择歌曲")
        self.lbl_detail_meta.configure(text="选择歌曲查看详情，双击播放")
        self.lbl_detail_path.configure(text="")
        for button in self._song_actions:
            button.configure(state="disabled")

    def _schedule_search(self, event: Any = None) -> None:
        if event and event.keysym in ("Return", "Escape", "Up", "Down", "Left", "Right", "Tab"):
            return
        self._search_request.set()
        if self._search_after:
            self.after_cancel(self._search_after)
        self._search_after = self.after(250, self._run_search)

    def _run_search(self, reselect_audio_path: str = "") -> None:
        if self._search_after:
            self.after_cancel(self._search_after)
            self._search_after = None
        self._search_request.set()
        self._search_request = cancelled = threading.Event()
        db_path, _ = self._get_db_and_lib_paths()
        if self._search_database != db_path:
            self._search_database = db_path
            self._styles_dirty = True
            self.search_rows = []
            self.tree.delete(*self.tree.get_children())
            self._clear_detail_panel()
            self.cmb_s_style.set("全部风格")
        scope = self._scopes[self.cmb_s_scope.get()]
        term = self.ent_s_kw.get().strip()
        style = self.style_display_map.get(self.cmb_s_style.get(), "")
        refresh_styles = self._styles_dirty
        self.lbl_search_count.configure(text="检索中…")
        if self.selected_song and not reselect_audio_path:
            reselect_audio_path = self.selected_song["audio_path"]
        ui_queue = self.ui_queue

        def worker():
            # 线程只接收普通数据。快速连续输入时由 SQLite 中断上一次扫描。
            try:
                with closing(connect_db(db_path)) as conn:
                    conn.set_progress_handler(cancelled.is_set, 2000)
                    styles = list_all_styles(conn) if refresh_styles else None
                    if cancelled.is_set():
                        return
                    active = style if styles is None or any(s == style for s, _ in styles) else ""
                    rows = search_songs(conn, style=active, compact=True, include_lyrics=scope == "keyword",
                                        **{scope: term})
            except Exception as exc:
                if not cancelled.is_set():
                    ui_queue.put(("search", (cancelled, db_path, str(exc))))
                return
            if not cancelled.is_set():
                ui_queue.put(("search", (cancelled, db_path, "", rows, styles, active, term, reselect_audio_path)))

        threading.Thread(target=worker, name="library-search", daemon=True).start()

    def _finish_search(self, request, db_path, error, rows=None, styles=None, style="", term="", path=""):
        if request is not self._search_request or request.is_set() or db_path != self._get_db_and_lib_paths()[0]:
            return
        if styles is not None:
            self._styles_dirty = False
            self.style_display_map = {"全部风格": ""}
            self.style_display_map.update({f"{name} ({n})": name for name, n in styles})
            self.cmb_s_style.configure(values=list(self.style_display_map))
            self.cmb_s_style.set(next(k for k, name in self.style_display_map.items() if name == style))
        self.search_rows = rows or []
        if error:
            empty = f"检索失败，{error}"
        elif style or term:
            empty = "没有匹配的歌曲，请调整筛选条件"
        else:
            empty = "曲库为空，请先整理歌曲或重建索引"
        self.search_empty.configure(text=empty, wraplength=520)
        self.lbl_search_count.configure(text=f"{len(self.search_rows):,} 首")
        if self._sort_column:
            self._sort_results()
        self._render_results(0, path)

    def _render_results(self, page, path=""):
        rows = self.search_rows
        total = len(rows)
        size = self._page_size
        pages = max(1, (total + size - 1) // size)
        selected = None
        if path:
            # 传入的路径来自同一索引，避免对所有曲目重新访问磁盘解析路径。
            selected = next((i for i, row in enumerate(rows) if row["audio_path"] == path), None)
            if selected is not None:
                page = selected // size
        self._result_page = min(max(0, page), pages - 1)
        first = self._result_page * size
        if pages > 1:
            self._pager.pack(side="left", padx=(10, 0))
            self._prev_page.configure(state="normal" if first else "disabled")
            self._next_page.configure(state="normal" if first + size < total else "disabled")
            self._page_note.configure(text=f"第 {self._result_page + 1} / {pages} 页")
        else:
            self._pager.pack_forget()
            self._page_note.configure(text="点击表头排序，双击歌曲播放")

        self.tree.delete(*self.tree.get_children())
        if not total:
            self.search_empty.grid()
            self._clear_detail_panel()
            return
        self.search_empty.grid_remove()
        for i, song in enumerate(rows[first:first + size], first):
            self.tree.insert("", "end", iid=str(i), values=(
                song["title"] or "-", song["artist"] or "-", song["styles_text"] or "-",
                song["album"] or "-", song["release_year"] or "-",
                format_duration(int(song["duration_ms"] or 0)), "有" if song["has_lrc"] else "无"))
        self.tree.yview_moveto(0)
        iid = str(selected if selected is not None else first)
        self.tree.selection_set(iid)
        self.tree.focus(iid)
        self.tree.see(iid)

    def _reset_search(self) -> None:
        self.ent_s_kw.delete(0, "end")
        self.cmb_s_scope.set("全部字段")
        self.cmb_s_style.set("全部风格")
        self._sort_column = ""
        for col, (name, _, _) in self._columns.items():
            self.tree.heading(col, text=name)
        self._run_search()

    def _sort_results(self):
        field = self._columns[self._sort_column][1]

        def key(song):
            value = song[field]
            if field in ("duration_ms", "has_lrc", "release_year"):
                return int(value) if str(value).isdecimal() else -1
            return (value or "").casefold()

        self.search_rows.sort(key=key, reverse=self._sort_reverse)

    def _sort_tree(self, col: str, reverse: bool) -> None:
        self._sort_column = col
        self._sort_reverse = reverse
        self._sort_results()
        for key, (name, _, _) in self._columns.items():
            marker = (" ↓" if reverse else " ↑") if key == col else ""
            self.tree.heading(key, text=name + marker)
        self._render_results(0)

    def _on_select_song(self, _event: Any = None) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        if idx < 0 or idx >= len(self.search_rows):
            return
        song = self.search_rows[idx]
        if song is self.selected_song:
            return
        self.selected_song = song
        for button in self._song_actions:
            button.configure(state="normal")
        path = song["audio_path"]
        meta = "   ·   ".join([song["artist"] or "-", song["album"] or "-", song["release_year"] or "-",
                               format_duration(int(song["duration_ms"] or 0))])
        self.lbl_detail_title.configure(text=song["title"] or song["unified_name"])
        self.lbl_detail_meta.configure(text=meta)
        self.lbl_detail_path.configure(text=path if len(path) <= 78 else "…" + path[-77:])
        img = extract_cover_image(Path(path), Path(song["folder_path"]))
        self.cover_ctk_image = ctk.CTkImage(light_image=img, size=(70, 70)) if img else None
        self.lbl_cover.configure(image=self.cover_ctk_image or self.cover_placeholder)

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

    def _load_selected_lyrics(self) -> str:
        song = self.selected_song
        if song.get("lrc_path"):
            try:
                content = Path(song["lrc_path"]).read_text(encoding="utf-8-sig", errors="replace")
                if content.strip():
                    return content
            except OSError:
                pass
        with closing(connect_db(self._get_db_and_lib_paths()[0])) as conn:
            row = conn.execute("SELECT plain_lyrics FROM songs WHERE id=? AND audio_path=?",
                               (song["id"], song["audio_path"])).fetchone()
        return (row[0] or "") if row else ""

    def _view_selected_lyrics(self) -> None:
        if not self.selected_song:
            return
        song = self.selected_song
        try:
            content = self._load_selected_lyrics()
        except Exception as exc:
            messagebox.showerror("读取歌词失败", str(exc))
            return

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
        if self.is_running or self._maintenance:
            messagebox.showinfo("曲库操作中", "请等当前整理或曲库操作结束后再编辑风格。", parent=self)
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
            with closing(connect_db(db_path)) as conn:
                ok = update_song_styles(conn, int(song["id"]), tags)
            if ok:
                self._refresh_search_styles()
                self._run_search(reselect_audio_path=remember_audio_path)
                win.destroy()
            else:
                messagebox.showerror("保存失败", "未能更新风格标签。", parent=win)

        ent.bind("<Return>", lambda _e: do_save())
        ctk.CTkButton(win, text="保存风格标签", **ui.PRIMARY, command=do_save, font=ctk.CTkFont(family=FONT_FAMILY, size=13)).pack(pady=(0, 12))

    def _run_maintenance(self, title, work, finish):
        if self.is_running or self._maintenance:
            messagebox.showinfo("任务运行中", "请等待当前整理或曲库操作结束后重试。", parent=self)
            return
        self._maintenance = True
        self._sync_recovery_buttons()
        self.btn_start.configure(state="disabled")
        self.btn_pick_files.configure(state="disabled")
        self.preferences.preview_button.configure(state="disabled")
        self.title(f"{APP_NAME} — {title}…")

        def worker():
            try:
                result = work()
            except Exception as exc:
                self.ui_queue.put(("maintenance", (finish, None, exc)))
            else:
                self.ui_queue.put(("maintenance", (finish, result, None)))

        threading.Thread(target=worker, daemon=True).start()

    def _maintenance_done(self, finish, result, error):
        self._maintenance = False
        self._sync_recovery_buttons()
        self.title(self._normal_title)
        self.btn_start.configure(state="normal")
        self.btn_pick_files.configure(state="normal")
        self.preferences.preview_button.configure(state="normal")
        if error is not None:
            messagebox.showerror("曲库操作失败", str(error), parent=self)
            return
        finish(result)

    def _library_changed(self, title, msg):
        self._refresh_sidebar_stats()
        if self.current_page == "search":
            self._refresh_search_styles()
            self._run_search()
        messagebox.showinfo(title, msg, parent=self)

    def _preview_upgrades(self, cfg):
        database = resolve_app_path(cfg["paths"]["database"], self.app_dir)
        library = resolve_app_path(cfg["paths"]["library"], self.app_dir)
        threshold = cfg["naming"]["artist_threshold"]
        self._run_maintenance("读取升级清单", lambda: preview_upgrades(database, library, threshold),
                              lambda plans: self._show_upgrade_plans(database, library, plans))

    def _show_upgrade_plans(self, database, library, plans):
        if not plans:
            messagebox.showinfo("无需升级", "所选曲库索引中没有达到门槛且需要迁移的歌曲。\n"
                                "若有尚未收录的文件，可先到「曲库检索」重建索引。", parent=self)
            return
        dialog = ctk.CTkToplevel(self)
        dialog.title("已有曲库升级预览")
        dialog.geometry("760x490")
        dialog.minsize(610, 390)
        dialog.transient(self)
        dialog.grid_columnconfigure(0, weight=1)
        dialog.grid_rowconfigure(1, weight=2)
        dialog.grid_rowconfigure(2, weight=1)
        ctk.CTkLabel(dialog, text=f"共 {len(plans)} 位歌手达到 {plans[0].threshold} 首门槛。选择歌手查看文件变动，支持多选。",
                     anchor="w").grid(row=0, column=0, padx=18, pady=10, sticky="ew")
        tree = ttk.Treeview(dialog, columns=("artist", "n", "path"), show="headings", height=5)
        for col, label, width in (("artist", "歌手", 150), ("n", "待移动 / 已收录", 130), ("path", "目标目录", 330)):
            tree.heading(col, text=label, anchor="w")
            tree.column(col, width=width, stretch=col=="path")
        for i, plan in enumerate(plans):
            tree.insert("", "end", iid=str(i), values=(plan.artist, f"{len(plan.moves)} / {plan.count}", str(plan.target)))
        tree.grid(row=1, column=0, sticky="nsew", padx=(18, 0))
        scroll = ctk.CTkScrollbar(dialog, command=tree.yview)
        scroll.grid(row=1, column=1, sticky="ns", padx=(0, 9))
        tree.configure(yscrollcommand=scroll.set)
        detail = ctk.CTkTextbox(dialog, height=90, wrap="char", state="disabled")
        detail.grid(row=2, column=0, columnspan=2, sticky="nsew", padx=18, pady=10)
        bar = ctk.CTkFrame(dialog, fg_color="transparent")
        bar.grid(row=3, column=0, columnspan=2, sticky="ew", padx=18, pady=(0, 14))

        def selected():
            return [plans[int(i)] for i in tree.selection()]

        offset = 0

        def refresh(_=None, step=0):
            nonlocal offset
            offset = max(0, offset + 80 * step) if step else 0
            items = selected()
            count = sum(len(item.moves) for item in items)
            action.configure(text=f"升级所选  {count} 首", state="normal" if items else "disabled")
            moves = (move for item in items for move in item.moves)
            lines = [f"{source}\n   →  {dest}" for source, dest in islice(moves, offset, offset+80)]
            if count > 80:
                previous.configure(state="normal" if offset else "disabled")
                following.configure(state="normal" if offset+80<count else "disabled")
                pages.pack(side="left", padx=10)
                lines.insert(0, f"第 {offset+1}–{offset+len(lines)} 首，共 {count} 首")
            else:
                pages.pack_forget()
            detail.configure(state="normal")
            detail.delete("1.0", "end")
            detail.insert("1.0", "\n".join(lines))
            detail.yview_moveto(0)
            detail.configure(state="disabled")

        def confirm():
            items = selected()
            count = sum(len(item.moves) for item in items)
            if not items or not messagebox.askyesno(
                "确认升级", f"将立即移动 {len(items)} 位歌手的 {count} 首歌曲和关联文件，并更新索引。\n"
                f"曲库：{library}\n此操作独立于偏好保存，撤销设置不会还原文件。确定继续吗？", parent=dialog
            ):
                return
            dialog.destroy()
            self._run_maintenance("正在升级歌手目录", lambda: apply_upgrades(database, library, items),
                                  lambda n: self._library_changed("升级完成", f"已移动 {n} 首歌曲并更新曲库索引。"))

        ctk.CTkButton(bar, text="全选", width=75,
                      command=lambda: tree.selection_set(tree.get_children())).pack(side="left")
        pages = ctk.CTkFrame(bar, fg_color="transparent")
        previous = ctk.CTkButton(pages, text="上一页", width=62, command=lambda: refresh(step=-1))
        following = ctk.CTkButton(pages, text="下一页", width=62, command=lambda: refresh(step=1))
        previous.pack(side="left")
        following.pack(side="left", padx=5)
        action = ctk.CTkButton(bar, text="升级所选", command=confirm, **ui.PRIMARY)
        action.pack(side="right")
        ctk.CTkButton(bar, text="取消", command=dialog.destroy, width=76).pack(side="right", padx=8)
        tree.bind("<<TreeviewSelect>>", refresh)
        tree.selection_set("0")
        dialog.bind("<Escape>", lambda _: dialog.destroy())
        dialog.wait_visibility()
        dialog.grab_set()

    def _reindex_library(self) -> None:
        db_path, lib_path = self._get_db_and_lib_paths()

        def work():
            with closing(connect_db(db_path)) as conn:
                return rebuild_index_from_library(conn, lib_path)

        self._run_maintenance("正在重建索引", work, lambda cnt: self._library_changed(
            "索引重建完成", f"已扫描目录：\n{lib_path}\n共收录 {cnt} 首歌曲。"))

    def _clean_stale_records(self) -> None:
        db_path, _ = self._get_db_and_lib_paths()

        def work():
            with closing(connect_db(db_path)) as conn:
                return remove_missing_songs(conn)

        self._run_maintenance("正在清理索引", work, lambda n: self._library_changed(
            "清理完成", f"已清理 {n} 条音频文件不存在的失效记录。"))

    def _on_close(self) -> None:
        if self._maintenance:
            messagebox.showinfo("曲库操作中", "请等待曲库操作结束后再退出。", parent=self)
            return
        if self._closing:
            return
        if self.preferences.dirty or self.preferences.sources.editing:
            answer = messagebox.askyesnocancel("偏好尚未保存", "退出前保存偏好设置吗？", parent=self)
            if answer is None or (answer and not self.preferences.save()):
                return
        if self.is_running:
            if messagebox.askyesno("任务运行中", "当前正在整理入库，确定要停止并退出程序吗？"):
                self._closing = True
                self._stop_organize()
            return
        self.destroy()


def main() -> None:
    if sys.platform == "win32":
        from ctypes import windll

        windll.shell32.SetCurrentProcessExplicitAppUserModelID("RyanAndArthur.MusicLibrary")
    try:
        app = MusicLibraryApp()
    except (ValueError, OSError, yaml.YAMLError) as exc:
        messagebox.showerror("无法加载配置", f"请检查 config.yaml。\n{exc}")
        return
    app.mainloop()


if __name__ == "__main__":
    main()
