"""偏好设置中的刮削数据源。编辑、排序和预演只操作配置副本。"""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from copy import deepcopy
from functools import partial

import customtkinter as ctk
from PIL import Image, ImageDraw

import ui_theme as ui
from scrape_sources import (
    CONDITIONS,
    FIELDS,
    PROVIDERS,
    ScrapeSource,
    normalize_sources,
    preview_route,
)

SCENARIOS = {"正常匹配": "all", "缺少歌词": "lyrics", "缺少封面": "cover", "缺少风格": "genre", "未匹配": "empty"}
WHEN = {label: key for key, label in CONDITIONS.items()}
TYPES = {source["name"]: kind for kind, source in PROVIDERS.items()}


def _icon(kind: str) -> ctk.CTkImage:
    def draw(dark: int) -> Image.Image:
        colors = {
            "ne": (("#FCE4E5", "#C6343A"), ("#38272A", "#FF7474")),
            "kg": (("#E2EFFE", "#196CCA"), ("#212C3C", "#69B2FF")),
            "it": (("#F2E6FB", "#8545BD"), ("#32283C", "#C792FF")),
            "lr": (("#DEF5EE", "#087B68"), ("#1D3431", "#5FD6B1")),
            "dz": (("#F3E4FF", "#853CE0"), ("#352348", "#BA86FF")),
            "mb": (("#FFF0D9", "#94500D"), ("#382E22", "#F7BE76")),
            "qq": (("#DBF7E9", "#137456"), ("#15362E", "#62D6A6")),
        }
        bg, ink = colors[kind][dark]
        image = Image.new("RGBA", (128, 128))
        pen = ImageDraw.Draw(image)
        pen.rounded_rectangle((0, 0, 127, 127), radius=34, fill=bg)
        if kind == "ne":
            for r in (36, 12):
                pen.ellipse((64 - r, 64 - r, 64 + r, 64 + r), outline=ink, width=6)
            for a in (10, 190):
                pen.arc((39, 39, 89, 89), a, a + 65, fill=ink, width=5)
        elif kind == "kg":
            for x, h in zip(range(32, 100, 16), (10, 25, 38, 28, 12)):
                pen.line((x, 64 - h, x, 64 + h), fill=ink, width=6)
        elif kind == "it":
            pen.line([(50, 89), (50, 45), (92, 34), (92, 78)], fill=ink, width=6)
            pen.line((50, 60, 92, 49), fill=ink, width=6)
            for x, y in ((38, 89), (80, 78)):
                pen.ellipse((x - 14, y - 10, x + 14, y + 10), outline=ink, width=6)
        elif kind == "qq":
            pen.arc((24, 24, 104, 104), 76, 365, fill=ink, width=7)
            pen.line([(67, 76), (67, 42), (86, 51)], fill=ink, width=7)
            pen.ellipse((46, 67, 69, 85), fill=ink)
        elif kind == "dz":
            for x, h in zip(range(32, 101, 16), (28, 36, 24, 36, 28)):
                pen.rounded_rectangle((x - 5, 57 - h, x + 5, 61 + h - abs(64 - x) // 2), radius=5, fill=ink)
        elif kind == "mb":
            pen.regular_polygon((64, 64, 42), n_sides=6, outline=ink, width=6)
            for x, h in ((47, 9), (64, 21), (81, 14)):
                pen.line((x, 64 - h, x, 64 + h), fill=ink, width=6)
        else:
            for y, end in ((36, 98), (54, 80), (72, 62), (90, 55)):
                pen.line((30, y, end, y), fill=ink, width=6)
            pen.ellipse((67, 82, 93, 103), outline=ink, width=6)
            pen.line([(90, 92), (90, 60), (104, 65)], fill=ink, width=6)
        return image

    return ctk.CTkImage(light_image=draw(0), dark_image=draw(1), size=(34, 34))


def _options(fields: list[str]) -> list[str]:
    return [label for key, label in CONDITIONS.items() if key in ("always", "empty") or key in fields]


def _line(parent) -> None:
    ctk.CTkFrame(parent, height=1, corner_radius=0, fg_color=ui.BORDER).pack(fill="x")


class SourceEditor(ctk.CTkFrame):
    def __init__(self, parent, sources: list[ScrapeSource] | None, on_change: Callable[[], None],
                 on_qq: Callable[[], None] | None = None):
        super().__init__(parent, fg_color="transparent")
        self._on_change = on_change
        self._on_qq = on_qq
        self._icons = {kind: _icon(kind) for kind in PROVIDERS}
        self._form: ctk.CTkFrame | None = None
        self._scenario = "缺少风格"
        self._sources = normalize_sources(sources)
        self._build_list()

    @property
    def editing(self) -> bool:
        return self._form is not None

    def get_sources(self) -> list[ScrapeSource]:
        return deepcopy(self._sources)

    def set_sources(self, sources: list[ScrapeSource] | None) -> None:
        updated = normalize_sources(sources)
        if self.editing:
            self._cancel()
        if self._sources != updated:
            self._sources = updated
            self._refresh()

    def _build_list(self) -> None:
        self._list = ctk.CTkFrame(self, fg_color="transparent")
        self._list.pack(fill="x")
        bar = ctk.CTkFrame(self._list, fg_color="transparent")
        bar.pack(fill="x", pady=(0, 8))
        self._count = ctk.CTkLabel(bar, text="", text_color=ui.MUTED)
        self._count.pack(side="left")
        ctk.CTkButton(
            bar,
            text="＋ 添加数据源",
            width=112,
            height=30,
            fg_color=ui.SELECTED,
            text_color=ui.GOLD,
            command=self._edit,
        ).pack(side="right")
        if self._on_qq:
            self.qq_link = ctk.CTkButton(
                bar, text="QQ 音乐凭据  ›", width=116, height=30,
                command=self._on_qq, text_color=ui.GOLD, fg_color="transparent",
            )
            self.qq_link.pack(side="right", padx=8)
        _line(self._list)
        self._table = ctk.CTkFrame(self._list, fg_color="transparent")
        self._table.pack(fill="x")
        self._table.columnconfigure(2, weight=1)
        headers = ("#", "数据源与采用字段", "查询时机", "启用", "调整顺序", "操作")
        for i, (col, span) in enumerate(((0, 1), (1, 2), (3, 1), (4, 1), (5, 2), (7, 1))):
            ctk.CTkLabel(
                self._table,
                text=headers[i],
                font=(ui.FONT, 12),
                height=28,
                text_color=ui.MUTED,
                anchor="w" if i in (1, 2) else "center",
            ).grid(row=0, column=col, columnspan=span, sticky="ew", padx=6)
        self._rows: list[dict] = []
        _line(self._list)
        self._hint = ctk.CTkLabel(
            self._list,
            text="",
            text_color=ui.MUTED,
            font=(ui.FONT, 12),
            anchor="w",
            justify="left",
            wraplength=580,
        )
        self._hint.pack(fill="x", pady=5)
        _line(self._list)
        trial = ctk.CTkFrame(self._list, fg_color="transparent")
        trial.pack(fill="x", pady=(10, 4))
        ctk.CTkLabel(trial, text="查询预演", font=(ui.FONT, 14, "bold")).pack(side="left")
        selector = ctk.CTkSegmentedButton(
            trial,
            values=list(SCENARIOS),
            command=self._preview,
            height=32,
            font=(ui.FONT, 12),
            fg_color=ui.BORDER,
            unselected_color=ui.FIELD,
            unselected_hover_color=ui.HOVER,
            selected_color=ui.SELECTED,
            selected_hover_color=ui.SELECTED,
            text_color=ui.TEXT,
        )
        selector.pack(side="right")
        selector.set(self._scenario)
        self._route = ctk.CTkLabel(
            self._list, text="", anchor="w", justify="left", wraplength=580, text_color=ui.GOLD, height=24
        )
        self._route.pack(fill="x")
        self._route_tip = ctk.CTkLabel(
            self._list,
            text="",
            anchor="w",
            justify="left",
            wraplength=580,
            font=(ui.FONT, 12),
            text_color=ui.MUTED,
            height=24,
        )
        self._route_tip.pack(fill="x")
        self._refresh()

    def _new_row(self, index: int) -> dict:
        table = self._table
        row = 2 * index + 2
        separator = ctk.CTkFrame(table, height=1, corner_radius=0, fg_color=ui.BORDER)
        separator.grid(row=row - 1, column=0, columnspan=8, sticky="ew")
        number = ctk.CTkLabel(table, text=str(index + 1), width=24, text_color=ui.MUTED)
        number.grid(row=row, column=0)
        logo = ctk.CTkLabel(table, text="", width=36)
        logo.grid(row=row, column=1, padx=8, pady=10)
        meta = ctk.CTkFrame(table, fg_color="transparent")
        meta.grid(row=row, column=2, sticky="ew", padx=(2, 10), pady=6)
        name = ctk.CTkLabel(
            meta, text="", anchor="w", height=22, font=(ui.FONT, 14, "bold"), wraplength=240, justify="left"
        )
        name.pack(fill="x")
        fields = ctk.CTkLabel(meta, text="", anchor="w", height=21, text_color=ui.MUTED, font=(ui.FONT, 12))
        fields.pack(fill="x")
        when = ctk.CTkOptionMenu(
            table,
            width=130,
            height=32,
            dynamic_resizing=False,
            command=lambda label: self._update(index, when=WHEN[label]),
        )
        when.grid(row=row, column=3, padx=8)
        enabled = ctk.CTkSwitch(
            table,
            text="",
            width=40,
            switch_width=36,
            switch_height=20,
            command=lambda: self._update(index, enabled=bool(enabled.get())),
        )
        enabled.grid(row=row, column=4, padx=9)
        buttons = []
        for col, delta, text in ((5, -1, "↑"), (6, 1, "↓")):
            button = ctk.CTkButton(
                table,
                text=text,
                width=34,
                height=32,
                font=(ui.FONT, 17),
                fg_color="transparent",
                command=partial(self._move, index, delta),
            )
            button.grid(row=row, column=col)
            buttons.append(button)
        edit = ctk.CTkButton(
            table,
            text="编辑",
            fg_color="transparent",
            text_color=ui.GOLD,
            width=53,
            height=32,
            command=partial(self._edit, index),
        )
        edit.grid(row=row, column=7, padx=(6, 0))
        return dict(
            logo=logo,
            name=name,
            fields=fields,
            when=when,
            enabled=enabled,
            up=buttons[0],
            down=buttons[1],
            widgets=[separator, number, logo, meta, when, enabled, *buttons, edit],
        )

    def _refresh(self) -> None:
        enabled = [s for s in self._sources if s["enabled"]]
        self._count.configure(text=f"已启用 {len(enabled)} / {len(self._sources)}")
        while len(self._rows) > len(self._sources):
            for widget in self._rows.pop()["widgets"]:
                widget.destroy()
        for i, source in enumerate(self._sources):
            if i == len(self._rows):
                self._rows.append(self._new_row(i))
            row = self._rows[i]
            row["name"].configure(text=source["name"], text_color=ui.TEXT if source["enabled"] else ui.DISABLED)
            row["logo"].configure(image=self._icons[source["kind"]])
            row["fields"].configure(text=" · ".join(["歌曲信息", *(FIELDS[f] for f in source["fields"])]))
            row["when"].configure(values=_options(source["fields"]))
            row["when"].set(CONDITIONS[source["when"]])
            if source["enabled"]:
                row["enabled"].select()
            else:
                row["enabled"].deselect()
            row["up"].configure(state="disabled" if i == 0 else "normal")
            row["down"].configure(state="disabled" if i == len(self._sources) - 1 else "normal")
        missing = [FIELDS[f] for f in ("lyrics", "cover") if not any(f in s["fields"] for s in enabled)]
        self._hint.configure(
            text=(
                "当前没有启用提供" + "或".join(missing) + "的来源。"
                if missing
                else "同分时优先采用靠前的来源。Deezer 和 MusicBrainz 可补充歌曲信息与封面，建议仅在未匹配时查询。"
            ),
            text_color=ui.GOLD if missing else ui.MUTED,
        )
        self._preview(self._scenario)

    def _preview(self, scenario: str) -> None:
        self._scenario = scenario
        route = preview_route(self._sources, SCENARIOS[scenario])
        skipped = [s["name"] for s in self._sources if s["enabled"] and s["name"] not in route]
        self._route.configure(text="  →  ".join(route))
        result = "会跳过 " + "、".join(skipped) if skipped else "会查询全部已启用来源"
        self._route_tip.configure(text=f"假设每个来源都{scenario}，{result}。预演不联网。")

    def _apply(self, sources: list[ScrapeSource]) -> None:
        try:
            self.set_sources(sources)
        except ValueError as exc:
            if self.editing:
                self._error.configure(text=str(exc))
            else:
                self._refresh()
                self._hint.configure(text=str(exc), text_color=ui.RED)
            return
        self._on_change()

    def _update(self, index: int, **changes) -> None:
        sources = self.get_sources()
        sources[index].update(changes)
        self._apply(sources)

    def _move(self, index: int, delta: int) -> None:
        sources = self.get_sources()
        other = index + delta
        if 0 <= other < len(sources):
            sources[index], sources[other] = sources[other], sources[index]
            self._apply(sources)

    def _cancel(self) -> None:
        if self._form is not None:
            self._form.destroy()
            self._form = None
        self._list.pack(fill="x")

    def _edit(self, index: int | None = None) -> None:
        self._list.pack_forget()
        self._index = index
        source = self._sources[index] if index is not None else PROVIDERS["ne"]
        builtin = index is not None and source["key"] in PROVIDERS
        form = self._form = ctk.CTkFrame(self, fg_color="transparent")
        form.pack(fill="x")
        header = ctk.CTkFrame(form, fg_color="transparent")
        header.pack(fill="x", pady=(0, 6))
        self._logo = ctk.CTkLabel(
            header,
            text="编辑数据源" if index is not None else "添加兼容数据源",
            compound="left",
            padx=10,
            font=(ui.FONT, 15, "bold"),
        )
        self._logo.pack(side="left")
        self._on = tk.BooleanVar(master=self, value=source["enabled"])
        ctk.CTkSwitch(header, text="启用", variable=self._on, width=76).pack(side="right")
        inputs = ctk.CTkFrame(form, fg_color="transparent")
        inputs.pack(fill="x")
        inputs.columnconfigure((0, 1), weight=1, uniform="pair")
        for i, text in enumerate(("显示名称", "接口类型", "搜索接口地址")):
            ctk.CTkLabel(inputs, text=text, text_color=ui.MUTED, height=24).grid(
                row=2 * (i // 2), column=i % 2, sticky="w", pady=(5, 2)
            )
        self._name = ctk.CTkEntry(inputs, height=32, placeholder_text="数据源名称")
        self._name.grid(row=1, column=0, sticky="ew", padx=(0, 12))
        self._kind = ctk.CTkOptionMenu(
            inputs,
            height=32,
            values=[label for label, kind in TYPES.items() if kind != "qq" or source["kind"] == "qq"],
            command=self._change_kind,
            state="disabled" if builtin else "normal",
        )
        self._kind.grid(row=1, column=1, sticky="ew")
        self._kind.set(PROVIDERS[source["kind"]]["name"])
        self._url = ctk.CTkEntry(inputs, height=32, placeholder_text="https://example.com/search")
        self._url.grid(row=3, column=0, columnspan=2, sticky="ew")
        if index is not None:
            self._name.insert(0, source["name"])
            self._url.insert(0, source["url"])
        if source["kind"] == "qq":
            self._url.configure(state="disabled")
        ctk.CTkLabel(
            form,
            anchor="w",
            justify="left",
            font=(ui.FONT, 12),
            text_color=ui.MUTED,
            wraplength=590,
            text=("仅使用 QQ 音乐官方地址。请在「QQ 音乐凭据」中配置 AppID 和 AppKey。"
                  if source["kind"] == "qq" else
                  "只填写与所选接口兼容的搜索地址，不含参数或密钥。详情、歌词等独立接口沿用原平台。"),
        ).pack(fill="x", pady=(3, 8))
        _line(form)
        timing = ctk.CTkFrame(form, fg_color="transparent")
        timing.pack(fill="x", pady=(10, 6))
        ctk.CTkLabel(timing, text="何时查询", font=(ui.FONT, 14, "bold")).pack(side="left")
        self._when = ctk.CTkOptionMenu(timing, height=32)
        self._when.pack(side="right")
        ctk.CTkLabel(form, text="采用字段", font=(ui.FONT, 14, "bold")).pack(anchor="w")
        fields = ctk.CTkFrame(form, fg_color="transparent")
        fields.pack(fill="x", pady=(6, 3))
        self._fields = {}
        for key, label in {"info": "歌曲信息", **FIELDS}.items():
            check = ctk.CTkCheckBox(fields, text=label, checkbox_width=17, checkbox_height=17, width=90)
            check.pack(side="left", padx=(0, 10))
            self._fields[key] = check
        ctk.CTkLabel(
            form,
            text="歌曲信息用于识别曲目，始终保留。未勾选的灰色字段在此接口不可用。",
            text_color=ui.MUTED,
            font=(ui.FONT, 12),
        ).pack(anchor="w")
        self._error = ctk.CTkLabel(form, text="", text_color=ui.RED, anchor="w", wraplength=570)
        self._error.pack(fill="x")
        buttons = ctk.CTkFrame(form, fg_color="transparent")
        buttons.pack(fill="x", pady=(4, 0))
        if index is not None and not builtin:
            ctk.CTkButton(buttons, text="移除来源", command=self._remove, width=94, **ui.DANGER).pack(side="left")
        ctk.CTkButton(
            buttons,
            text="添加到列表" if index is None else "完成编辑",
            command=self._finish,
            width=110,
            **ui.PRIMARY,
        ).pack(side="right")
        ctk.CTkButton(buttons, text="取消", command=self._cancel, width=76).pack(side="right", padx=8)
        self._fill_options(source)
        self._name.focus_set()

    def _change_kind(self, label: str) -> None:
        self._fill_options(PROVIDERS[TYPES[label]])

    def _fill_options(self, source: ScrapeSource) -> None:
        kind = source["kind"]
        supported = PROVIDERS[kind]["fields"]
        self._logo.configure(image=self._icons[kind])
        self._when.configure(values=_options(supported))
        self._when.set(CONDITIONS[source["when"]])
        for key, check in self._fields.items():
            if key == "info" or key in source["fields"]:
                check.select()
            else:
                check.deselect()
            check.configure(state="normal" if key in supported else "disabled")
        self._error.configure(text="")

    def _remove(self) -> None:
        sources = self.get_sources()
        sources.pop(self._index)
        self._apply(sources)

    def _finish(self) -> None:
        sources = self.get_sources()
        if self._index is None:
            keys = {s["key"] for s in sources}
            key = next(f"extra{i}" for i in range(1, len(keys) + 2) if f"extra{i}" not in keys)
        else:
            key = sources[self._index]["key"]
        updated = ScrapeSource(
            key=key,
            name=self._name.get(),
            url=self._url.get(),
            kind=TYPES[self._kind.get()],
            enabled=self._on.get(),
            when=WHEN[self._when.get()],
            fields=[k for k in FIELDS if self._fields[k].get()],
        )
        if self._index is None:
            sources.append(updated)
        else:
            sources[self._index] = updated
        self._apply(sources)
