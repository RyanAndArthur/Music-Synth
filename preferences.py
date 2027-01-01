"""MusicLibrary 偏好设置。编辑草稿与正在运行的批次各用自己的配置快照。"""

from __future__ import annotations

import copy
import math
import os
import re
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Callable

import customtkinter as ctk

import qq_credentials as qq
import ui_theme as ui
from app_config import DEFAULT_CONFIG, DEFAULT_SCRAPE_WORKERS, MAX_SCRAPE_WORKERS, recommended_workers, resolve_app_path
from archive_rules import MODES, archive_mode, archive_path
from audio_tags import AUDIO_EXTS
from audio_tools import BITRATES, DEFAULT_BITRATE, MAX_AUDIO_WORKERS, audio_worker_count, tools_ready
from organize_music import SongMetadata, format_unified_name
from scrape_sources import PROVIDERS, five_source_preset, normalize_sources
from source_editor import SourceEditor

GROUPS = {"archive": "整理与归档", "scrape": "刮削与匹配", "audio": "音频处理"}
CONFLICTS = {
    "skip": ("跳过重复音频，补齐缺项", "保留已有音频，补充缺少的歌词、封面或歌曲信息。"),
    "rename": ("自动编号，保留两份", "为新文件追加编号，例如「海风 (2).flac」。"),
    "overwrite": ("覆盖同名文件", "替换原有音频，请确认已备份。"),
}
PATTERNS = [
    "{artist} - {title}",
    "{title} - {artist}",
    "{artist} - {title} ({year})",
    "{title} - {artist} - {album}",
]
QUICK = {
    "save_to_source_dir": "保存到源目录",
    "recursive_scan": "含子文件夹",
    "per_song_folder": "每歌建目录",
    "verify_duration": "校验时长",
    "save_cover_file": "导出封面",
    "split_cue": "CUE 分轨",
    "compress_audio": "压缩 MP3",
}


def _font(size=13, bold=False):
    return ctk.CTkFont(family=ui.FONT, size=size, weight="bold" if bold else "normal")


def clean_extensions(text: str) -> list[str]:
    extensions = []
    for token in re.split(r"[,，\s]+", text.strip().lower()):
        ext = token.lstrip(".")
        if not ext or ext == "cue":
            continue
        if not ext.isalnum():
            raise ValueError(f"音频扩展名包含无效字符：{token}")
        if "." + ext not in extensions:
            extensions.append("." + ext)
    return extensions or list(AUDIO_EXTS)


def _threshold(value) -> int:
    try:
        count = int(str(value))
        if 2 <= count <= 999:
            return count
    except ValueError:
        pass
    raise ValueError("独立建目录的门槛应为 2 到 999 首。")


def apply_quick(config: dict, key: str, value) -> None:
    """只提交用户改动的快捷项，不覆盖其他正在编辑的偏好。"""
    if key == "per_song_folder":
        config["naming"][key] = value
        return
    org = config["organize"]
    org[key] = value
    if key == "compress_audio" and value:
        org.update(save_to_source_dir=False, move_source=False, move_unmatched=False)


class Preferences(ctk.CTkFrame):
    def __init__(
        self,
        parent,
        config: dict,
        app_dir: Path,
        save: Callable,
        preview: Callable,
        on_dirty: Callable,
        go_to: Callable,
    ):
        super().__init__(parent, fg_color="transparent")
        self.app_dir, self._save, self._preview, self.on_dirty = app_dir, save, preview, on_dirty
        self.go_to = go_to
        self.loading = True
        self.dirty = False
        self.group = "archive"
        self.opened = {"archive": "naming", "scrape": "sources", "audio": "audio"}
        self.v: dict[str, tk.Variable] = {}
        for group in ("paths", "naming", "organize"):
            for key, default in DEFAULT_CONFIG[group].items():
                if key in ("scrape_sources", "artist_folder"):
                    continue
                self.v[key] = tk.BooleanVar(self) if isinstance(default, bool) else tk.StringVar(self)
        self.v["archive_mode"] = tk.StringVar(self)
        self._cards = {}
        self._sections = {}
        self._summaries = {}
        self._controls = {}
        self._mode_buttons = {}
        self._ext_buttons = {}
        self._sim_added = False
        self._sim_promoted = False
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", pady=(0, 12))
        ctk.CTkLabel(header, text="偏好设置   ›", text_color=ui.MUTED, font=_font(14)).pack(side="left")
        self.heading = ctk.CTkLabel(header, text="", font=_font(23, True))
        self.heading.pack(side="left", padx=12)
        self.scroll = ctk.CTkScrollableFrame(self, fg_color="transparent", corner_radius=0, width=1, height=1)
        self.scroll.grid(row=1, column=0, sticky="nsew")
        self.scroll.grid_columnconfigure(0, weight=1)
        self._build_paths(self._section("archive", "paths", "路径与扫描"))
        self._build_naming(self._section("archive", "naming", "归档与命名"))
        self._build_files(self._section("archive", "files", "文件与冲突"))
        panel = self._section("scrape", "sources", "刮削数据源")
        self.sources = SourceEditor(panel, config["organize"].get("scrape_sources"), self.changed,
                                    on_qq=lambda: self.show("scrape", "qq"))
        self.sources.pack(fill="x")
        self._build_qq(self._section("scrape", "qq", "QQ 音乐凭据"))
        self._build_matching(self._section("scrape", "matching", "匹配与校验"))
        audio = ctk.CTkFrame(self.scroll, fg_color="transparent")
        self._cards["audio"] = {"audio": audio}
        self._build_audio(audio)
        footer = ctk.CTkFrame(self, fg_color="transparent", height=52)
        footer.grid(row=2, column=0, sticky="ew", pady=(9, 0))
        footer.grid_columnconfigure(1, weight=1)
        ctk.CTkFrame(footer, height=1, fg_color=ui.BORDER).grid(
            row=0, column=0, columnspan=4, sticky="ew", pady=(0, 11)
        )
        ctk.CTkButton(
            footer,
            text="恢复默认",
            width=86,
            height=34,
            command=self.reset,
            fg_color="transparent",
            text_color=ui.MUTED,
        ).grid(row=1, column=0, sticky="w")
        self.status = ctk.CTkLabel(footer, text="", text_color=ui.MUTED, font=_font(12))
        self.status.grid(row=1, column=1, sticky="e", padx=14)
        self.undo = ctk.CTkButton(footer, text="撤销更改", width=92, height=35, command=self.revert)
        self.undo.grid(row=1, column=2, padx=(0, 10))
        self.save_button = ctk.CTkButton(
            footer, text="保存设置", width=105, height=35, font=_font(13, True), command=self.save, **ui.PRIMARY
        )
        self.save_button.grid(row=1, column=3)
        for key, var in self.v.items():
            var.trace_add("write", lambda *_, name=key: self.changed(name))
        self.load(config)
        self.show("archive")

    def _section(self, group, key, label):
        card = ctk.CTkFrame(self.scroll, corner_radius=11, fg_color=ui.PANEL, border_width=1)
        self._cards.setdefault(group, {})[key] = card
        head = ctk.CTkFrame(card, fg_color="transparent", height=44)
        head.pack(fill="x", padx=7, pady=4)
        head.grid_columnconfigure(1, weight=1)
        btn = ctk.CTkButton(
            head,
            text="  " + label,
            image=ui.preference_icon(key),
            font=_font(14, True),
            anchor="w",
            width=158,
            height=36,
            command=lambda: self.toggle(key),
            fg_color="transparent",
            hover_color=ui.SURFACE,
        )
        btn.grid(row=0, column=0, sticky="w")
        summary = ctk.CTkButton(
            head,
            text="",
            font=_font(12),
            width=1,
            height=36,
            anchor="e",
            command=lambda: self.toggle(key),
            fg_color="transparent",
            hover_color=ui.SURFACE,
        )
        summary.grid(row=0, column=1, sticky="ew", padx=(4, 5))
        self._summaries[key] = summary
        panel = ctk.CTkFrame(card, fg_color="transparent")
        self._sections[key] = panel
        return panel

    def toggle(self, key):
        self.opened[self.group] = "" if self.opened[self.group] == key else key
        self.show(self.group)

    def show(self, group, expand=None):
        self.group = group
        if expand:
            self.opened[group] = expand
        self.heading.configure(text=GROUPS[group])
        for name, cards in self._cards.items():
            for row, (key, card) in enumerate(cards.items()):
                if name != group:
                    card.grid_remove()
                    continue
                card.grid(row=row, column=0, sticky="ew", pady=(0, 9), padx=(0, 4))
                if key in self._sections:
                    panel = self._sections[key]
                    if self.opened[group] == key:
                        panel.pack(fill="x", padx=16, pady=(0, 15))
                    else:
                        panel.pack_forget()
        self._summarize()
        self.after_idle(lambda: self.scroll._parent_canvas.yview_moveto(0))

    def _line(self, parent, title, hint="", *, label_width=0):
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x", pady=6)
        words = ctk.CTkFrame(row, fg_color="transparent")
        words.pack(side="left", fill="x", expand=True)
        ctk.CTkLabel(words, text=title, height=23, anchor="w", font=_font()).pack(fill="x")
        if hint:
            ctk.CTkLabel(
                words,
                text=hint,
                height=20,
                anchor="w",
                justify="left",
                font=_font(12),
                text_color=ui.MUTED,
                wraplength=label_width,
            ).pack(fill="x")
        return row

    @staticmethod
    def _rule(parent):
        ctk.CTkFrame(parent, height=1, fg_color=ui.BORDER).pack(fill="x", pady=7)

    def _switch(self, parent, key, title, hint="", width=0):
        line = self._line(parent, title, hint, label_width=width)
        switch = ctk.CTkSwitch(line, text="", width=42, variable=self.v[key])
        switch.pack(side="right")
        self._controls[key] = switch

    def _build_paths(self, parent):
        self._switch(
            parent, "save_to_source_dir", "保存到源目录", "在歌曲所在文件夹中命名并保存歌词、歌曲信息和封面。"
        )
        grid = ctk.CTkFrame(parent, fg_color="transparent")
        grid.pack(fill="x", pady=7)
        grid.grid_columnconfigure((0, 1), weight=1, uniform="paths")
        for i, (key, label) in enumerate(
            (
                ("input", "读取目录"),
                ("library", "曲库存储目录"),
                ("unmatched", "未匹配目录"),
                ("database", "索引数据库"),
            )
        ):
            field = ctk.CTkFrame(grid, fg_color="transparent")
            field.grid(row=i // 2, column=i % 2, padx=(0, 9) if not i % 2 else (9, 0), pady=3, sticky="ew")
            field.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(field, text=label, text_color=ui.MUTED, height=24, font=_font(12)).grid(
                row=0, column=0, sticky="w"
            )
            entry = ctk.CTkEntry(field, textvariable=self.v[key], height=33, width=1)
            entry.grid(row=1, column=0, sticky="ew")
            browse = ctk.CTkButton(field, text="浏览", width=55, height=33, command=lambda k=key: self._browse(k))
            browse.grid(row=1, column=1, padx=(6, 0))
            self._controls[key] = entry
            self._controls[key + "_pick"] = browse
        self.path_hint = ctk.CTkLabel(parent, text="", text_color=ui.MUTED, font=_font(12), anchor="w", height=21)
        self.path_hint.pack(fill="x")
        self._rule(parent)
        self._switch(parent, "recursive_scan", "包含子文件夹", "扫描读取目录下的所有层级。")
        self._rule(parent)
        line = self._line(parent, "扫描格式", "CUE 由音频处理中的自动分轨选项控制。")
        self.ext_edit = ctk.CTkButton(
            line,
            text="编辑扩展名",
            width=105,
            fg_color="transparent",
            text_color=ui.GOLD,
            command=self._toggle_extensions,
        )
        self.ext_edit.pack(side="right")
        self.ext_entry = ctk.CTkEntry(
            parent, textvariable=self.v["supported_extensions"], placeholder_text="用逗号分隔扩展名，留空恢复默认"
        )
        self.ext_grid = ctk.CTkFrame(parent, fg_color="transparent")
        self.ext_grid.pack(fill="x")
        for i, ext in enumerate(AUDIO_EXTS):
            btn = ctk.CTkButton(
                self.ext_grid,
                width=72,
                height=27,
                text=ext[1:].upper(),
                font=_font(12),
                command=lambda k=ext: self._toggle_format(k),
            )
            btn.grid(row=i // 8, column=i % 8, padx=(0, 7), pady=3, sticky="w")
            self._ext_buttons[ext] = btn

    def _browse(self, key):
        current = resolve_app_path(self.v[key].get() or ".", self.app_dir)
        initial = current if current.is_dir() else current.parent
        if key == "database":
            chosen = filedialog.asksaveasfilename(
                title="选择 SQLite 数据库",
                parent=self,
                initialdir=initial,
                initialfile=current.name,
                defaultextension=".db",
                filetypes=[("SQLite", "*.db"), ("所有文件", "*.*")],
                confirmoverwrite=False,
            )
        else:
            chosen = filedialog.askdirectory(title="选择文件夹", initialdir=initial, parent=self)
        if chosen:
            self.v[key].set(chosen.replace("\\", "/"))

    def _toggle_extensions(self):
        if self.ext_entry.winfo_manager():
            try:
                self.v["supported_extensions"].set(
                    ", ".join(clean_extensions(self.v["supported_extensions"].get()))
                )
            except ValueError as exc:
                messagebox.showerror("扫描格式", str(exc), parent=self)
                return
            self.ext_entry.pack_forget()
            self.ext_grid.pack(fill="x")
            self.ext_edit.configure(text="编辑扩展名")
        else:
            self.ext_grid.pack_forget()
            self.ext_entry.pack(fill="x", pady=5)
            self.ext_entry.focus_set()
            self.ext_edit.configure(text="完成编辑")

    def _toggle_format(self, ext):
        values = clean_extensions(self.v["supported_extensions"].get())
        if ext in values:
            if len(values) == 1:
                self.status.configure(text="请至少保留一种音频格式")
                return
            values.remove(ext)
        else:
            values.append(ext)
        self.v["supported_extensions"].set(", ".join(values))

    def _build_naming(self, parent):
        choices = ctk.CTkFrame(parent, fg_color="transparent")
        choices.pack(fill="x", pady=(4, 0))
        for i, (key, text) in enumerate(MODES.items()):
            choices.grid_columnconfigure(i, weight=1, uniform="modes")
            button = ctk.CTkButton(
                choices,
                text=text,
                width=1,
                height=55,
                font=_font(13, True),
                image=ui.preference_icon(key, 23),
                border_width=1,
                command=lambda k=key: self.v["archive_mode"].set(k),
            )
            button.grid(row=0, column=i, sticky="ew", padx=(0, 7 if i < 4 else 0))
            self._mode_buttons[key] = button
        self.mode_note = ctk.CTkLabel(parent, text="", text_color=ui.MUTED, font=_font(12), height=26, anchor="w")
        self.mode_note.pack(fill="x", pady=5)
        split = ctk.CTkFrame(parent, fg_color="transparent")
        split.pack(fill="x")
        split.grid_columnconfigure((0, 1), weight=1, uniform="columns")
        left = ctk.CTkFrame(split, fg_color="transparent")
        left.grid(row=0, column=0, sticky="new", padx=(0, 15))
        self.smart = ctk.CTkFrame(left, fg_color="transparent")
        count = self._line(self.smart, "歌手独立建目录")
        ctk.CTkLabel(count, text="首起", font=_font(12)).pack(side="right", padx=(7, 0))
        for step in (1, -1):
            ctk.CTkButton(
                count, text="+" if step > 0 else "−", width=32, height=31, command=lambda s=step: self._step(s)
            ).pack(side="right")
            if step > 0:
                ctk.CTkEntry(
                    count, width=54, height=31, justify="center", textvariable=self.v["artist_threshold"]
                ).pack(side="right", padx=3)
        line = self._line(self.smart, "达到门槛后")
        self.manual = ctk.CTkSegmentedButton(
            line,
            values=["手动升级", "自动升级"],
            text_color=ui.TEXT,
            fg_color=ui.BORDER,
            variable=self.v["upgrade_mode"],
            selected_color=ui.SELECTED,
            selected_hover_color=ui.HOVER,
            unselected_color=ui.FIELD,
            unselected_hover_color=ui.HOVER,
        )
        self.manual.pack(side="right")
        self.rule_note = ctk.CTkLabel(
            self.smart,
            text="",
            text_color=ui.MUTED,
            font=_font(12),
            height=35,
            wraplength=321,
            anchor="w",
            justify="left",
        )
        self.rule_note.pack(fill="x", pady=2)
        self.preview_button = ctk.CTkButton(
            self.smart, text="预览已有曲库升级", text_color=ui.GOLD, width=145, command=self.preview_existing
        )
        self.preview_button.pack(anchor="w", pady=(4, 0))
        self._rule(self.smart)
        self.naming_form = form = ctk.CTkFrame(left, fg_color="transparent")
        form.pack(fill="x")
        line = self._line(form, "文件命名")
        self.template_label = tk.StringVar(self, value="套用模板")
        ctk.CTkOptionMenu(
            line,
            values=PATTERNS,
            width=104,
            dynamic_resizing=False,
            variable=self.template_label,
            text_color=ui.GOLD,
            command=self._preset,
        ).pack(side="right")
        self.pattern = ctk.CTkEntry(form, textvariable=self.v["pattern"], height=32)
        self.pattern.pack(fill="x", pady=(0, 6))
        tokens = ctk.CTkFrame(form, fg_color="transparent")
        tokens.pack(fill="x")
        for k, label in (("artist", "歌手"), ("title", "歌名"), ("album", "专辑"), ("year", "年份")):
            ctk.CTkButton(
                tokens,
                text="+ " + label,
                width=62,
                height=25,
                font=_font(12),
                command=lambda token=k: self._insert(token),
            ).pack(side="left", padx=(0, 6))
        self._rule(form)
        self._switch(form, "per_song_folder", "每首歌单独建文件夹")
        right = ctk.CTkFrame(split, fg_color=ui.FIELD, border_width=1, corner_radius=10)
        right.grid(row=0, column=1, sticky="nsew")
        right.grid_columnconfigure(0, weight=1)
        right.grid_rowconfigure(1, weight=1)
        self.tree_title = ctk.CTkLabel(right, text="目录预览", anchor="w", font=_font(13, True))
        self.tree_title.grid(row=0, column=0, sticky="ew", padx=13, pady=(6, 1))
        self.preview_tree = ttk.Treeview(right, style="Preview.Treeview", show="tree", height=8)
        self.preview_tree.column("#0", width=180, stretch=True)
        self.preview_tree.grid(row=1, column=0, sticky="nsew", padx=(8, 0), pady=(2, 5))
        scroll = ctk.CTkScrollbar(right, command=self.preview_tree.yview)
        scroll.grid(row=1, column=1, sticky="ns", padx=(0, 4), pady=(2, 5))
        self.preview_tree.configure(yscrollcommand=scroll.set)
        self.sim_bar = ctk.CTkFrame(right, fg_color="transparent")
        self.sim_bar.grid(row=2, column=0, columnspan=2, sticky="ew", padx=10, pady=(0, 7))
        self.simulate = ctk.CTkButton(
            self.sim_bar,
            text="",
            width=146,
            text_color=ui.GOLD,
            fg_color="transparent",
            font=_font(12),
            command=self._simulate,
        )
        self.simulate.pack(side="left")
        self.sim_upgrade = ctk.CTkButton(
            self.sim_bar, text="预览手动升级", width=105, font=_font(12), command=self._simulate_upgrade
        )
        from PIL import ImageTk

        self.tree_images = [
            ImageTk.PhotoImage(ui.preference_image(k, 15, ui.color(ui.GOLD)), master=self)
            for k in ("paths", "flat")
        ]

    def _step(self, step):
        try:
            n = _threshold(self.v["artist_threshold"].get())
        except ValueError:
            n = 5
        self.v["artist_threshold"].set(str(max(2, min(999, n + step))))

    def _preset(self, value):
        self.v["pattern"].set(value)
        self.template_label.set("套用模板")

    def _insert(self, token):
        self.pattern.insert("insert", "{" + token + "}")
        self.pattern.focus_set()

    def _simulate(self):
        self._sim_added = not self._sim_added
        self._sim_promoted = False
        self._render_preview()

    def _simulate_upgrade(self):
        self._sim_promoted = True
        self._render_preview()

    def _build_files(self, parent):
        self._switch(parent, "move_source", "入库成功后移动原文件", "关闭时复制到曲库，保留原文件。")
        self._switch(parent, "move_unmatched", "移动未匹配歌曲", "将未命中的歌曲集中移入未匹配目录。")
        self._rule(parent)
        ctk.CTkLabel(parent, text="遇到同名文件时", anchor="w", font=_font(14, True)).pack(fill="x")
        for key, (label, hint) in CONFLICTS.items():
            ctk.CTkRadioButton(
                parent,
                text=label,
                value=key,
                variable=self.v["conflict_policy"],
                radiobutton_width=17,
                radiobutton_height=17,
                fg_color=ui.GOLD,
                hover_color=ui.GOLD,
                text_color=ui.RED if key == "overwrite" else ui.TEXT,
            ).pack(anchor="w", pady=(10, 1))
            ctk.CTkLabel(parent, text=hint, height=22, text_color=ui.MUTED, font=_font(12)).pack(
                anchor="w", padx=27
            )

    def _build_qq(self, parent):
        # 凭据草稿单独管理，不能混进 self.v、设置快照、预演或批次记录。
        row = self._line(parent, "启用 QQ 音乐", "只切换此来源时，保留当前数据源顺序。")
        self.qq_switch = ctk.CTkSwitch(row, text="", width=42, command=self._toggle_qq)
        self.qq_switch.pack(side="right")
        row = self._line(parent, "首次整理", "QQ 批量识别，网易云和酷狗核验，LRCLIB 补词，iTunes 补风格。保存后生效。")
        self.qq_preset = ctk.CTkButton(row, text="应用五源方案", width=124, height=30,
                                       command=self._five_sources)
        self.qq_preset.pack(side="right")
        self._rule(parent)
        self.qq_app_id = tk.StringVar(self)
        self.qq_app_key = tk.StringVar(self)
        self.qq_client_ip = tk.StringVar(self)
        self._qq_entries = []
        for label, hint, var in (
            ("AppID", "开发者平台分配的数字应用标识。", self.qq_app_id),
            ("AppKey", "保存后隐藏。保持同一 AppID 时留空可继续使用原密钥。", self.qq_app_key),
            ("客户端公网 IPv4", "启用时必填。使用本机实际出口地址，变更后请更新。", self.qq_client_ip),
        ):
            line = self._line(parent, label, hint, label_width=360)
            entry = ctk.CTkEntry(line, textvariable=var, height=33, width=290,
                                 show="●" if var is self.qq_app_key else "", exportselection=False)
            entry.pack(side="right")
            self._qq_entries.append(entry)
            var.trace_add("write", self._qq_edited)
        self._rule(parent)
        bar = ctk.CTkFrame(parent, fg_color="transparent")
        bar.pack(fill="x", pady=(4, 0))
        self.qq_clear = ctk.CTkButton(bar, text="清除本机凭据", width=114, height=32,
                                       command=self._clear_qq, **ui.DANGER)
        self.qq_clear.pack(side="right")
        self.qq_note = ctk.CTkLabel(bar, text="", anchor="w", font=_font(12), wraplength=500, justify="left")
        self.qq_note.pack(side="left")

    def _load_qq(self):
        self._qq_error = ""
        try:
            stored = qq.load_credentials()
        except (OSError, ValueError) as exc:
            # 凭据库不可用时，仍可打开偏好并使用其他来源。
            self._qq_error = str(exc)
            stored = None
        self._qq_clear_pending = False
        self._qq_original = (stored.app_id, stored.client_ip) if stored else ("", "")
        self.qq_app_id.set(self._qq_original[0])
        self.qq_client_ip.set(self._qq_original[1])
        self.qq_app_key.set("")
        for entry in self._qq_entries:
            entry.configure(state="disabled" if qq.using_environment() else "normal")

    def _qq_edited(self, *_):
        if not self.loading:
            self._qq_clear_pending = False
            self._flag(True)
            self._summarize()

    def _qq_summary(self):
        enabled = any(s["kind"] == "qq" and s["enabled"] for s in self.sources.get_sources())
        if bool(self.qq_switch.get()) != enabled:
            self.qq_switch.select() if enabled else self.qq_switch.deselect()
        saved = bool(self._qq_original[0])
        editable = not qq.using_environment() and not self._qq_clear_pending
        self.qq_clear.configure(state="normal" if saved and editable else "disabled")
        changed = ((self.qq_app_id.get(), self.qq_client_ip.get()) != self._qq_original
                   or bool(self.qq_app_key.get()))
        state = "已保存密钥" if saved else "未配置"
        note = "仅保存到当前用户的 Windows 凭据管理器。密钥不会写入配置文件。"
        if self._qq_error:
            state, note = "读取失败", self._qq_error
        elif qq.using_environment():
            state, note = "环境变量", "当前由环境变量提供凭据，请在环境中修改。"
        elif self._qq_clear_pending:
            state, note = "等待清除", "保存设置后移除本机凭据，撤销更改可取消。"
        elif changed:
            state = "等待保存"
        self.qq_note.configure(text=note, text_color=ui.RED if self._qq_error else ui.MUTED)
        return ("已启用" if enabled else "未启用") + " · " + state

    def _five_sources(self):
        try:
            if self.sources.editing:
                raise ValueError("请先完成或取消数据源编辑。")
            self.sources.set_sources(five_source_preset(self.sources.get_sources()))
        except ValueError as exc:
            messagebox.showerror("无法应用五源方案", str(exc), parent=self)
            return
        self.v["parallel_sources"].set(True)
        self.changed()

    def _toggle_qq(self):
        try:
            if self.sources.editing:
                raise ValueError("请先完成或取消数据源编辑。")
            sources = self.sources.get_sources()
            item = next((s for s in sources if s["kind"] == "qq"), None)
            if item is None:
                item = copy.deepcopy(PROVIDERS["qq"])
                sources.append(item)
            item["enabled"] = bool(self.qq_switch.get())
            self.sources.set_sources(sources)
        except ValueError as exc:
            self._summarize()
            messagebox.showerror("无法更改 QQ 音乐设置", str(exc), parent=self)
            return
        self.changed()

    def _clear_qq(self):
        if self.qq_switch.get():
            self.qq_switch.toggle()
            if self.qq_switch.get():
                return
        self.qq_app_id.set("")
        self.qq_app_key.set("")
        self.qq_client_ip.set("")
        self._qq_clear_pending = True
        self._summarize()

    def _save_with_qq(self, cfg):
        enabled = any(s["kind"] == "qq" and s["enabled"] for s in cfg["organize"]["scrape_sources"])
        app_id, ip = self.qq_app_id.get().strip(), self.qq_client_ip.get().strip()
        key = self.qq_app_key.get()
        changed = self._qq_clear_pending or bool(key) or (app_id, ip) != self._qq_original
        if not changed and not enabled:
            self._save(cfg)
            return
        old = qq.load_credentials()
        new = old
        if self._qq_clear_pending:
            new = None
        elif changed:
            if old and not key and old.app_id == app_id:
                key = old.app_key
            if old:
                new = qq.QQCredentials(app_id, key, old.device_id, ip)
            else:
                new = qq.QQCredentials(app_id, key, client_ip=ip)
        if enabled and (not new or not new.client_ip):
            self.go_to("scrape", "qq")
            raise ValueError("启用 QQ 音乐前，请填写 AppID、AppKey 和客户端公网 IPv4。")
        if old == new:
            self._save(cfg)
            return
        qq.store_credentials(new)
        try:
            self._save(cfg)
        except Exception:
            # YAML 提交失败时恢复同一条凭据，包括之前尚未配置的情况。
            try:
                qq.store_credentials(old)
            except (ValueError, OSError):
                raise OSError("配置保存失败且凭据恢复失败，请检查 Windows 凭据管理器。") from None
            raise

    def _build_matching(self, parent):
        suggestion = self._line(
            parent, f"本机建议 · {os.cpu_count() or 2} 个逻辑核心",
            f"联网 {recommended_workers()} 路，多源并行。音频自动分配，转码最多 {audio_worker_count(100)} 路。"
        )
        self.recommend = ctk.CTkButton(suggestion, text="采用建议", width=92, height=30,
                                        command=self._recommend, fg_color=ui.SELECTED, text_color=ui.GOLD)
        self.recommend.pack(side="right")
        self._rule(parent)
        columns = ctk.CTkFrame(parent, fg_color="transparent")
        columns.pack(fill="x")
        columns.grid_columnconfigure((0, 1), weight=1, uniform="match")
        left, right = [ctk.CTkFrame(columns, fg_color="transparent") for _ in range(2)]
        for i, (side, title) in enumerate(((left, "联网刮削"), (right, "匹配校验"))):
            side.grid(row=0, column=i, sticky="new", padx=(0, 12) if not i else (12, 0))
            ctk.CTkLabel(side, text=title, anchor="w", font=_font(14, True)).pack(fill="x", pady=6)
        workers = self._line(left, "同时检索", f"1–{MAX_SCRAPE_WORKERS} 首，设为 1 时逐首检索。", label_width=190)
        ctk.CTkLabel(workers, text="首", width=27).pack(side="right")
        ctk.CTkEntry(workers, textvariable=self.v["scrape_workers"], width=72, justify="center").pack(side="right")
        self._number(left, "request_delay_sec", "每路间隔", "检索两首歌之间的等待时间。")
        self._switch(left, "parallel_sources", "多源并行", "同时查询独立来源，按列表顺序处理同分候选。", width=220)
        self._switch(right, "verify_duration", "校验歌曲时长", "减少现场版、剪辑版的错配。", width=210)
        self._number(right, "max_duration_diff_sec", "最大时长差", "过滤超出范围的候选歌曲。")
        self._rule(parent)
        self._switch(
            parent, "write_audio_tags", "写入音频标签", "将歌曲信息、风格、封面及歌词写入支持的音频文件。"
        )
        self._switch(parent, "save_cover_file", "另存封面图片", "在歌曲旁额外保存同名 JPG 或 PNG 文件。")

    def _recommend(self):
        self.v["scrape_workers"].set(str(recommended_workers()))
        self.v["parallel_sources"].set(True)
        self.v["audio_workers"].set("自动")

    def _number(self, parent, key, label, hint):
        row = self._line(parent, label, hint, label_width=195)
        ctk.CTkLabel(row, text="秒", width=27).pack(side="right")
        entry = ctk.CTkEntry(row, textvariable=self.v[key], width=72, justify="center")
        entry.pack(side="right")
        self._controls[key] = entry

    def _build_audio(self, parent):
        def box(title):
            card = ctk.CTkFrame(parent, fg_color=ui.PANEL, corner_radius=11, border_width=1)
            card.pack(fill="x", pady=(0, 12))
            body = ctk.CTkFrame(card, fg_color="transparent")
            body.pack(fill="x", padx=17, pady=14)
            ctk.CTkLabel(body, text=title, anchor="w", font=_font(15, True), text_color=ui.GOLD).pack(fill="x")
            return body

        perf = box("并行处理")
        row = self._line(
            perf, "音频并发",
            f"自动时最多并行转码或分轨 {audio_worker_count(100)} 首，复制并写标签 {audio_worker_count(100, copying=True)} 首。"
            "原地处理仍按顺序写入。", label_width=450,
        )
        self._controls["audio_workers"] = ctk.CTkOptionMenu(
            row, variable=self.v["audio_workers"], width=118,
            values=["自动", *(str(n) for n in range(1, MAX_AUDIO_WORKERS + 1))],
        )
        self._controls["audio_workers"].pack(side="right")
        cue = box("整轨分轨")
        self._switch(cue, "split_cue", "CUE 自动分轨", "按同目录 CUE 拆分，保留整轨和 CUE 原件。")
        self.cue_note = ctk.CTkLabel(cue, text="", text_color=ui.MUTED, anchor="w", font=_font(12))
        self.cue_note.pack(fill="x")
        target = box("压缩副本")
        self._switch(target, "compress_audio", "压缩为 MP3", "只转换归档副本。关闭压缩后，移动选项仍保持关闭。")
        self._rule(target)
        row = self._line(target, "目标码率", "码率已低于或等于目标的有损音频保持原格式。")
        self._controls["bitrate_kbps"] = ctk.CTkOptionMenu(
            row, variable=self.v["bitrate_kbps"], width=118, values=[f"{n} kbps" for n in BITRATES]
        )
        self._controls["bitrate_kbps"].pack(side="right")
        self.audio_link = ctk.CTkButton(target, text="", text_color=ui.GOLD, fg_color="transparent", width=1)
        self.audio_link.pack(anchor="w")
        tools = box("音频工具")
        ctk.CTkLabel(
            tools,
            text="FFmpeg / FFprobe　" + ("已就绪" if tools_ready() else "未找到，分轨和压缩需要这两个工具"),
            text_color=ui.MUTED,
        ).pack(anchor="w")

    def load(self, cfg, *, reset=False):
        self.loading = True
        if not reset:
            self.base = copy.deepcopy(cfg)
        try:
            values = {**cfg["paths"], **cfg["naming"], **cfg["organize"]}
            values["archive_mode"] = archive_mode(cfg["naming"])
            values["upgrade_mode"] = "自动升级" if values.get("upgrade_mode") == "auto" else "手动升级"
            values["supported_extensions"] = ", ".join(values.get("supported_extensions") or AUDIO_EXTS)
            bitrate = values.get("bitrate_kbps")
            values["bitrate_kbps"] = f"{bitrate if bitrate in BITRATES else DEFAULT_BITRATE} kbps"
            if values.get("scrape_workers") not in range(1, MAX_SCRAPE_WORKERS + 1):
                values["scrape_workers"] = DEFAULT_SCRAPE_WORKERS
            values.setdefault("parallel_sources", True)
            if values.get("audio_workers") not in range(1, MAX_AUDIO_WORKERS + 1):
                values["audio_workers"] = "自动"
            if values["conflict_policy"] not in CONFLICTS:
                values["conflict_policy"] = "skip"
            for key, var in self.v.items():
                var.set(values[key])
            self.sources.set_sources(cfg["organize"].get("scrape_sources"))
            self._load_qq()
            self._sim_added = self._sim_promoted = False
            self._constraints()
        finally:
            self.loading = False
        self._refresh()
        self._flag(reset, "已恢复默认，等待保存" if reset else "")

    def _flag(self, dirty, label=""):
        self.dirty = dirty
        self.undo.configure(state="normal" if dirty else "disabled")
        self.status.configure(text=label or ("有未保存的更改" if dirty else ""))
        self.on_dirty(dirty)

    def quick_change(self, config: dict, keys):
        """首页修改可立即生效，保留其他分组仍未保存的输入。"""
        self.base = copy.deepcopy(config)
        self.loading = True
        try:
            for key in keys:
                value = (
                    config["paths"].get(key)
                    if key in config["paths"]
                    else (config["naming"].get(key) if key in config["naming"] else config["organize"][key])
                )
                self.v[key].set(f"{value} kbps" if key == "bitrate_kbps" else value)
            self._constraints()
        finally:
            self.loading = False
        self._refresh()

    def changed(self, key=None):
        if self.loading:
            return
        if key in ("artist_threshold", "upgrade_mode", "archive_mode"):
            self._sim_promoted = False
        if key in ("save_to_source_dir", "compress_audio"):
            self.loading = True
            try:
                self._constraints()
            finally:
                self.loading = False
        self._flag(True)
        self._refresh()

    def _get(self, key):
        return self.v[key].get()

    def _constraints(self):
        if self._get("compress_audio"):
            for key in ("save_to_source_dir", "move_source", "move_unmatched"):
                self.v[key].set(False)

    def _refresh(self):
        source = self._get("save_to_source_dir")
        compress = self._get("compress_audio")
        disabled = set()
        if source:
            disabled.update(("library", "library_pick", "per_song_folder", "compress_audio", "audio_workers"))
        if self._get("scrape_workers").strip() == "1":
            disabled.add("parallel_sources")
        if source or compress:
            disabled.add("move_unmatched")
        if source or compress or not self._get("move_unmatched"):
            disabled.update(("unmatched", "unmatched_pick"))
        if compress:
            disabled.update(("save_to_source_dir", "move_source"))
        else:
            disabled.add("bitrate_kbps")
        if not self._get("verify_duration"):
            disabled.add("max_duration_diff_sec")
        for key, control in self._controls.items():
            state = "disabled" if key in disabled else "normal"
            if control.cget("state") != state:
                control.configure(state=state)
        self.path_hint.configure(
            text="相对路径从程序所在目录开始。"
            + (
                "  保存到源目录时，归档方式和未匹配目录暂不生效。"
                if source
                else "  压缩副本时保留全部原件和未匹配文件。"
                if compress
                else ""
            )
        )
        self.cue_note.configure(
            text="分轨输出为 "
            + (self._get("bitrate_kbps") + " MP3" if compress else "FLAC")
            + ("，存放在原盘旁的「(分轨)」目录。" if source else "。")
            if self._get("split_cue")
            else "已关闭自动分轨。"
        )
        if source or compress:
            self.audio_link.configure(
                text="保存到源目录时无法压缩，查看路径设置  ›" if source else "压缩时保留原件，查看移动设置  ›",
                command=lambda: self.go_to("archive", "paths" if source else "files"),
            )
            self.audio_link.pack(anchor="w")
        else:
            self.audio_link.pack_forget()
        try:
            exts = clean_extensions(self._get("supported_extensions"))
        except ValueError:
            exts = []
        for ext, btn in self._ext_buttons.items():
            active = ext in exts
            btn.configure(
                fg_color=ui.SELECTED if active else ui.FIELD,
                text_color=ui.GOLD if active else ui.MUTED,
                text=("✓ " if active else "") + ext[1:].upper(),
            )
        mode = self._get("archive_mode")
        for key, btn in self._mode_buttons.items():
            active = key == mode and not source
            btn.configure(
                state="disabled" if source else "normal",
                border_color=ui.GOLD if active else ui.BORDER,
                fg_color=ui.SELECTED if active else ui.FIELD,
                text_color=ui.GOLD if active else ui.TEXT,
            )
        self.mode_note.configure(
            text="保存到源目录时只修改文件名，目录规则暂不生效。"
            if source
            else "按第一位歌手归档。中文取拼音首字母，英文取首字母，数字归入 0-9，符号归入“其他”。"
            if mode in ("letter", "both", "smart")
            else "合唱歌曲按第一位歌手归档。"
            if mode == "artist"
            else "直接存入曲库，可选择为每首歌单独建文件夹。"
        )
        if mode == "smart" and not source:
            if not self.smart.winfo_manager():
                self.smart.pack(fill="x", before=self.naming_form)
            self.sim_bar.grid()
        else:
            self.smart.pack_forget()
            self.sim_bar.grid_remove()
        self.rule_note.configure(
            text="达到门槛后，在本页预览并确认，再把该歌手的歌曲一起移入独立目录。"
            if self._get("upgrade_mode") == "手动升级"
            else "达到门槛后，在本批次结束时将新歌与已收录的歌曲一起移入歌手目录。"
        )
        self._summarize()
        self._render_preview()

    def _summarize(self):
        get = self._get

        def short(key):
            text = get(key).strip().rstrip("/\\").replace("\\", "/").split("/")[-1]
            return (text[:15] + "…") if len(text) > 16 else text or key

        mode = get("archive_mode")
        source = get("save_to_source_dir")
        path = "保存到源目录" if source else f"{short('input')} → {short('library')}"
        names = "原目录命名" if source else MODES[mode]
        if mode == "smart" and not source:
            names += f" · {get('artist_threshold')[:4]} 首起 · {get('upgrade_mode')}"
        if get("per_song_folder") and not source:
            names += " · 每歌建目录"
        summary = {
            "paths": path + (" · 含子文件夹" if get("recursive_scan") else " · 仅当前目录"),
            "naming": names,
            "files": ("移动原件" if get("move_source") else "保留原件")
            + " · "
            + CONFLICTS[get("conflict_policy")][0],
            "sources": "已启用 " + str(sum(s["enabled"] for s in self.sources.get_sources())) + " 个来源",
            "qq": self._qq_summary(),
            "matching": get("scrape_workers")[:3]
            + " 首并发 · "
            + ("多源并行 · " if get("parallel_sources") and get("scrape_workers").strip() != "1" else "")
            + (
                "时长误差 ≤ " + get("max_duration_diff_sec")[:6] + " 秒"
                if get("verify_duration")
                else "不校验时长"
            )
            + (" · 写入标签" if get("write_audio_tags") else ""),
        }
        for key, text in summary.items():
            opened = key == self.opened[self.group]
            self._summaries[key].configure(
                text=text + ("    ∧" if opened else "    ∨"), text_color=ui.GOLD if opened else ui.MUTED
            )

    def _render_preview(self):
        state = (
            self._sim_added,
            self._sim_promoted,
            *(
                self._get(key)
                for key in (
                    "input",
                    "library",
                    "save_to_source_dir",
                    "archive_mode",
                    "artist_threshold",
                    "upgrade_mode",
                    "pattern",
                    "compress_audio",
                    "per_song_folder",
                )
            ),
        )
        if state == getattr(self, "_preview_state", None):
            return
        self._preview_state = state
        tree = self.preview_tree
        tree.delete(*tree.get_children())
        get = self._get
        source = get("save_to_source_dir")
        mode = "flat" if source else get("archive_mode")
        try:
            threshold = _threshold(get("artist_threshold"))
        except ValueError:
            threshold = 5
        new = mode == "smart" and self._sim_added
        manual = new and get("upgrade_mode") == "手动升级" and not self._sim_promoted
        if manual:
            self.sim_upgrade.pack(side="right")
        else:
            self.sim_upgrade.pack_forget()
        self.simulate.configure(text="撤销模拟入库" if new else f"＋ 模拟加入林屿的第 {threshold} 首歌")
        root = get("input" if source else "library").strip() or ("input" if source else "library")
        self.tree_title.configure(
            text="目录预览    ·    "
            + (f"模拟第 {threshold} 首，等待确认升级" if manual else ("林屿已升级" if new else "示例曲库"))
        )
        parent = tree.insert("", "end", text=shorten(root), image=self.tree_images[0], open=True)
        folders = {}
        sample = ["海风", "候鸟", "夜航", "远山", "深秋", "隧道"][: threshold - 1]
        if threshold > len(sample) + 1:
            sample.append(f"… 另有 {threshold - len(sample) - 1} 首")
        groups = [
            ("安晴", ["潮汐"]),
            ("Aster", ["Blue Hour"]),
            ("林屿", sample + (["晴空"] if new else [])),
            ("周禾", ["风筝", "旧站台", "月台", "稻田", "手札", "故园"]),
        ]
        for artist, titles in groups:
            for title in titles:
                song = SongMetadata(title=title, artist=artist, album="南方来信", release_year="2025")
                name = format_unified_name(get("pattern") or PATTERNS[0], song)
                suffix = ".mp3" if get("compress_audio") or artist in ("Aster", "周禾") else ".flac"
                promoted = new and not manual if artist == "林屿" else len(titles) >= threshold
                dest = archive_path(
                    Path(), song, name, suffix, mode, get("per_song_folder") and not source, promoted=promoted
                )
                folder = parent
                for part in dest.parts[:-1]:
                    key = (folder, part)
                    if key not in folders:
                        expanded = part not in ("周禾", name) and not (mode == "letter" and part == "Z")
                        folders[key] = tree.insert(
                            folder, "end", text=part, image=self.tree_images[0], open=expanded
                        )
                    folder = folders[key]
                leaf = tree.insert(
                    folder, "end", text=title if title.startswith("…") else dest.name, image=self.tree_images[1]
                )
                if title == "晴空":
                    tree.see(leaf)

    def to_config(self):
        if self.sources.editing:
            raise ValueError("请先完成或取消数据源编辑。")
        cfg = copy.deepcopy(self.base)
        get = self._get
        for key, default in DEFAULT_CONFIG["paths"].items():
            cfg["paths"][key] = get(key).strip() or default
        mode = get("archive_mode")
        pattern = get("pattern").strip() or PATTERNS[0]
        if re.search(r"[{}]", re.sub(r"\{(artist|title|album|year)\}", "", pattern)):
            raise ValueError("命名模板只支持 {artist}、{title}、{album} 和 {year}。")
        cfg["naming"].update(
            pattern=pattern,
            archive_mode=mode,
            artist_folder=mode == "artist",
            artist_threshold=_threshold(get("artist_threshold")),
            per_song_folder=get("per_song_folder"),
            upgrade_mode="auto" if get("upgrade_mode") == "自动升级" else "manual",
        )
        org = cfg["organize"]
        for key, default in DEFAULT_CONFIG["organize"].items():
            if isinstance(default, bool):
                org[key] = get(key)
        for key, label, minimum in (
            ("request_delay_sec", "每路间隔", 0),
            ("max_duration_diff_sec", "最大时长差", 1),
        ):
            try:
                value = float(get(key))
                if not math.isfinite(value) or value < minimum:
                    raise ValueError
            except ValueError:
                raise ValueError(f"{label}必须为大于等于 {minimum} 的数字。") from None
            org[key] = value
        workers = get("scrape_workers").strip()
        if not workers.isdecimal() or len(workers) > 2 or not 1 <= int(workers) <= MAX_SCRAPE_WORKERS:
            raise ValueError(f"同时检索的歌曲数应在 1 到 {MAX_SCRAPE_WORKERS} 之间。")
        audio = get("audio_workers")
        if audio != "自动" and (not audio.isdecimal() or len(audio) > 2 or not 1 <= int(audio) <= MAX_AUDIO_WORKERS):
            raise ValueError(f"音频并发应为自动或 1 到 {MAX_AUDIO_WORKERS}。")
        org.update(
            scrape_sources=normalize_sources(self.sources.get_sources()),
            supported_extensions=clean_extensions(get("supported_extensions")),
            scrape_workers=int(workers),
            audio_workers=0 if audio == "自动" else int(audio),
            conflict_policy=get("conflict_policy"),
            bitrate_kbps=int(get("bitrate_kbps").split()[0]),
        )
        return cfg

    def save(self):
        try:
            cfg = self.to_config()
            self._save_with_qq(cfg)
        except (ValueError, OSError) as exc:
            messagebox.showerror("设置未保存", str(exc), parent=self)
            return False
        self.load(cfg)
        self._flag(False, "更改已保存")
        return True

    def revert(self):
        self.load(self.base)

    def reset(self):
        if messagebox.askyesno(
            "恢复默认", "恢复所有路径与整理选项并移除自定义来源？\n保留界面外观，保存后生效。", parent=self
        ):
            self.load(DEFAULT_CONFIG, reset=True)

    def preview_existing(self):
        try:
            cfg = self.to_config()
        except ValueError as exc:
            messagebox.showerror("无法预览", str(exc), parent=self)
            return
        self._preview(cfg)


def shorten(value: str) -> str:
    return value if len(value) <= 36 else "…" + value[-35:]
