"""MusicLibrary 视觉样式。双值颜色按 CustomTkinter 的浅色、深色顺序排列。"""

from __future__ import annotations

import sys
from pathlib import Path

import customtkinter as ctk
from PIL import Image, ImageDraw

ICON = Path(__file__).resolve().parent / "assets" / "MusicLibrary.ico"
FONT = "Microsoft YaHei UI"

BACKGROUND = ("#F5F3EE", "#0D0D0F")
SIDEBAR = ("#ECE9E2", "#121214")
PANEL = ("#FFFFFF", "#19191C")
FIELD = ("#FAF9F6", "#101012")
SURFACE = ("#EBE8E1", "#29292D")
HOVER = ("#E1DDD3", "#38383D")
BORDER = ("#D4CFC3", "#39393E")
TEXT = ("#211F1C", "#F4F2ED")
MUTED = ("#655F55", "#AEABA5")
DISABLED = ("#827D74", "#86858A")
GOLD = ("#79500F", "#EBC47C")
SELECTED = ("#F4E3BF", "#382D1E")
RED = ("#A52B31", "#FF817D")

PRIMARY = dict(fg_color="#E8BD70", hover_color="#F5D294", text_color="#1C150A",
               text_color_disabled="#695231")
DANGER = dict(fg_color=("#FAE6E5", "#402123"), hover_color=("#F7CFCE", "#572729"),
              text_color=RED)


def color(pair: tuple[str, str]) -> str:
    """原生 Tk 控件不支持颜色对。"""
    return pair[1] if ctk.get_appearance_mode() == "Dark" else pair[0]


def apply_theme() -> None:
    # 沿用当前版本内置的字体与各平台参数，只覆盖项目使用的控件。
    theme = ctk.ThemeManager.theme
    theme["CTkFont"].update(family=FONT)
    theme["CTk"].update(fg_color=BACKGROUND)
    theme["CTkToplevel"].update(fg_color=BACKGROUND)
    theme["CTkFrame"].update(fg_color=PANEL, top_fg_color=SURFACE, border_color=BORDER)
    theme["CTkLabel"].update(text_color=TEXT)
    theme["CTkButton"].update(fg_color=SURFACE, hover_color=HOVER, border_color=BORDER,
                              text_color=TEXT, text_color_disabled=DISABLED, corner_radius=7)
    theme["CTkEntry"].update(fg_color=FIELD, border_color=BORDER, border_width=1,
                             text_color=TEXT, placeholder_text_color=MUTED)
    theme["CTkCheckBox"].update(fg_color=PRIMARY["fg_color"], hover_color=PRIMARY["hover_color"],
                                border_color=DISABLED, checkmark_color="#271A0B", border_width=2,
                                text_color=TEXT, text_color_disabled=DISABLED, corner_radius=5)
    theme["CTkSwitch"].update(fg_color=DISABLED, progress_color=PRIMARY["fg_color"],
                              button_color="#201C17", button_hover_color="#453424",
                              text_color=TEXT, text_color_disabled=DISABLED)
    theme["CTkProgressBar"].update(fg_color=SURFACE, progress_color=GOLD)
    theme["CTkOptionMenu"].update(fg_color=SURFACE, button_color=SURFACE, button_hover_color=HOVER,
                                  text_color=TEXT, text_color_disabled=DISABLED)
    theme["CTkComboBox"].update(fg_color=FIELD, border_color=BORDER, border_width=1,
                                button_color=SURFACE, button_hover_color=HOVER,
                                text_color=TEXT, text_color_disabled=DISABLED)
    theme["DropdownMenu"].update(fg_color=PANEL, hover_color=SELECTED, text_color=TEXT)
    theme["CTkTextbox"].update(fg_color=FIELD, text_color=TEXT, border_color=BORDER,
                               scrollbar_button_color=BORDER, scrollbar_button_hover_color=DISABLED)
    theme["CTkScrollbar"].update(button_color=BORDER, button_hover_color=DISABLED)


def set_window_icon(window: ctk.CTk | ctk.CTkToplevel) -> None:
    if sys.platform == "win32":
        window.iconbitmap(str(ICON))
        # CustomTkinter 5.2.2 会在 200 ms 后给子窗口重新设置默认图标。
        if isinstance(window, ctk.CTkToplevel):
            window.after(250, lambda: window.iconbitmap(str(ICON)))


def record_icon(size: int) -> ctk.CTkImage:
    with Image.open(ICON) as record:
        return ctk.CTkImage(light_image=record.convert("RGBA"), size=(size, size))


def nav_icon(page: str, active: bool) -> ctk.CTkImage:
    """按 4 倍尺寸绘制，避免依赖系统表情字体。"""
    def draw(ink: str) -> Image.Image:
        icon = Image.new("RGBA", (80, 80))
        pen = ImageDraw.Draw(icon)
        if page == "organize":
            pen.line([(8, 25), (8, 15), (31, 15), (40, 25)], fill=ink, width=6)
            pen.rounded_rectangle((5, 22, 74, 67), radius=8, outline=ink, width=6)
            pen.line((28, 44, 51, 44), fill=ink, width=6)
            pen.line((40, 33, 40, 55), fill=ink, width=6)
        elif page == "search":
            pen.ellipse((6, 6, 59, 59), outline=ink, width=7)
            pen.line((50, 50, 72, 72), fill=ink, width=7)
        else:
            for x, y in ((26, 16), (54, 40), (34, 64)):
                pen.line((6, y, x - 8, y), fill=ink, width=6)
                pen.line((x + 8, y, 74, y), fill=ink, width=6)
                pen.ellipse((x - 9, y - 9, x + 9, y + 9), outline=ink, width=6)
        return icon

    light, dark = GOLD if active else MUTED
    return ctk.CTkImage(light_image=draw(light), dark_image=draw(dark), size=(18, 18))
