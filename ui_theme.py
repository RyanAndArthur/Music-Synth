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


def preference_image(key: str, size: int, ink: str) -> Image.Image:
    """在导航、归档选项与目录树里使用同一组线条图标。"""
    image = Image.new("RGBA", (80, 80))
    p = ImageDraw.Draw(image)
    if key in ("paths", "artist", "letter", "both", "smart"):
        p.line([(7, 30), (7, 16), (31, 16), (39, 24), (68, 24)], fill=ink, width=5)
        p.rounded_rectangle((6, 26, 73, 68), radius=7, outline=ink, width=5)
        if key in ("letter", "both"):
            p.line([(29, 57), (39, 36), (49, 57)], fill=ink, width=5)
            p.line((32, 50, 46, 50), fill=ink, width=4)
            if key == "both":
                p.rectangle((54, 50, 78, 71), outline=ink, width=4)
        elif key in ("artist", "smart"):
            p.ellipse((33, 34, 46, 47), outline=ink, width=4)
            p.arc((27, 49, 53, 68), 180, 360, fill=ink, width=4)
            if key == "smart":
                p.polygon([(61, 2), (65, 12), (76, 16), (65, 20), (61, 31),
                           (57, 20), (46, 16), (57, 12)], fill=ink)
    elif key == "flat":
        p.line([(30, 58), (30, 20), (66, 12), (66, 50)], fill=ink, width=6)
        p.ellipse((9, 51, 31, 69), fill=ink)
        p.ellipse((46, 43, 67, 61), fill=ink)
    elif key == "sources":
        p.ellipse((10, 9, 70, 31), outline=ink, width=5)
        for x in (12, 68):
            p.line((x, 19, x, 61), fill=ink, width=5)
        for y in (29, 49):
            p.arc((10, y, 70, y+22), 0, 180, fill=ink, width=5)
    elif key == "files":
        p.rounded_rectangle((22, 8, 67, 55), radius=6, outline=ink, width=5)
        p.line([(11, 24), (11, 68), (51, 68)], fill=ink, width=5)
    elif key == "matching":
        p.ellipse((9, 9, 71, 71), outline=ink, width=6)
        p.line([(40, 21), (40, 40), (55, 49)], fill=ink, width=5)
    else:
        p.rectangle((6, 7, 23, 25), outline=ink, width=5)
        p.line([(14, 25), (14, 60), (45, 60)], fill=ink, width=5)
        p.line((14, 37, 45, 37), fill=ink, width=5)
        for y in (28, 52):
            p.rounded_rectangle((43, y, 72, y+17), radius=3, outline=ink, width=5)
    return image.resize((size, size), Image.Resampling.LANCZOS)


def preference_icon(key: str, size: int = 18) -> ctk.CTkImage:
    return ctk.CTkImage(light_image=preference_image(key, size, GOLD[0]),
                        dark_image=preference_image(key, size, GOLD[1]), size=(size, size))
