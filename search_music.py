#!/usr/bin/env python3
"""
独立音乐曲库检索与管理工具 (MusicLibrary)
支持按「歌曲名 / 歌手 / 风格 / 综合关键词（含歌词）」检索，
查到后可直接打开所在文件夹、播放歌曲、查看歌词或编辑自定义风格标签。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import yaml
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from db import (
    connect_db,
    list_all_artists,
    list_all_styles,
    rebuild_index_from_library,
    search_songs,
    update_song_styles,
)

console = Console()
BASE_DIR = Path(__file__).resolve().parent


def load_paths(config_path: Path) -> tuple[Path, Path]:
    from app_config import get_app_dir, load_or_init_config, resolve_app_path

    app_dir = get_app_dir()
    cfg, _ = load_or_init_config(config_path if config_path.is_file() else (app_dir / "config.yaml"))
    paths = cfg.get("paths") or {}
    org = cfg.get("organize") or {}
    db_path = resolve_app_path(paths.get("database", "library.db"), app_dir)
    active_lib_raw = paths.get("input", "input") if org.get("save_to_source_dir") else paths.get("library", "library")
    lib_path = resolve_app_path(active_lib_raw, app_dir)
    return db_path, lib_path


def format_duration(ms: int) -> str:
    if not ms or ms <= 0:
        return "-"
    sec = ms // 1000
    return f"{sec // 60:02d}:{sec % 60:02d}"


def render_results_table(rows: list[dict[str, Any]], title: str) -> None:
    if not rows:
        console.print("[yellow]未找到匹配的歌曲。[/yellow]")
        return

    table = Table(title=f"{title}（共 {len(rows)} 首）", show_header=True, header_style="bold cyan")
    table.add_column("#", justify="right", style="bold")
    table.add_column("歌曲名", style="bold green")
    table.add_column("歌手", style="cyan")
    table.add_column("风格", style="magenta")
    table.add_column("专辑")
    table.add_column("年份", justify="center")
    table.add_column("时长", justify="right")
    table.add_column("歌词", justify="center")

    for i, r in enumerate(rows, start=1):
        table.add_row(
            str(i),
            r.get("title") or "-",
            r.get("artist") or "-",
            r.get("styles_text") or "-",
            r.get("album") or "-",
            r.get("release_year") or "-",
            format_duration(int(r.get("duration_ms") or 0)),
            "[green]有[/green]" if r.get("has_lrc") else "[dim]无[/dim]",
        )

    console.print(table)


def post_result_actions(rows: list[dict[str, Any]], conn: Any) -> None:
    if not rows:
        return
    console.print(
        "[dim]快捷操作：输入 [bold]p 序号[/bold] 播放 | [bold]o 序号[/bold] 打开文件夹 | "
        "[bold]l 序号[/bold] 查看歌词 | [bold]t 序号[/bold] 修改风格 | 直接回车返回主菜单[/dim]"
    )
    while True:
        cmd = input("操作 > ").strip()
        if not cmd:
            return
        parts = cmd.split(maxsplit=1)
        if len(parts) != 2 or not parts[1].isdigit():
            console.print("[yellow]格式示例：o 1（打开第1首文件夹）或 p 1（播放第1首），直接回车返回。[/yellow]")
            continue

        action = parts[0].lower()
        idx = int(parts[1]) - 1
        if idx < 0 or idx >= len(rows):
            console.print(f"[red]序号超出范围（1 ~ {len(rows)}）[/red]")
            continue

        song = rows[idx]
        audio_path = Path(song["audio_path"])
        folder_path = Path(song["folder_path"])

        if action == "p":
            if audio_path.is_file():
                console.print(f"[green]正在调用系统播放器打开:[/green] {audio_path.name}")
                os.startfile(str(audio_path))
            else:
                console.print(f"[red]音频文件不存在:[/red] {audio_path}")
        elif action == "o":
            if audio_path.is_file():
                subprocess.Popen(["explorer", f"/select,{audio_path}"])
                console.print(f"[green]已在资源管理器中定位:[/green] {audio_path}")
            elif folder_path.is_dir():
                os.startfile(str(folder_path))
            else:
                console.print(f"[red]目录不存在:[/red] {folder_path}")
        elif action == "l":
            lrc_path = Path(song["lrc_path"]) if song.get("lrc_path") else None
            if lrc_path and lrc_path.is_file():
                content = lrc_path.read_text(encoding="utf-8")
                console.print(Panel(content, title=f"歌词: {song['unified_name']}", border_style="cyan"))
            elif song.get("plain_lyrics"):
                console.print(Panel(song["plain_lyrics"], title=f"歌词: {song['unified_name']}", border_style="cyan"))
            else:
                console.print("[yellow]该歌曲暂无歌词。[/yellow]")
        elif action == "t":
            console.print(f"当前风格: [magenta]{song.get('styles_text') or '无'}[/magenta]")
            raw_tags = input("输入新的风格标签（多个用空格或逗号分隔，直接回车取消）> ").strip()
            if raw_tags:
                new_tags = [x for x in raw_tags.replace("，", ",").replace("/", ",").replace(" ", ",").split(",") if x.strip()]
                if update_song_styles(conn, int(song["id"]), new_tags):
                    song["styles_text"] = " / ".join(new_tags)
                    console.print(f"[green]风格已更新并同步写入 JSON 与音频标签:[/green] {song['styles_text']}")
        else:
            console.print("[yellow]未知指令，可用 p / o / l / t，或直接回车返回。[/yellow]")


def interactive_loop(conn: Any, library_dir: Path) -> None:
    while True:
        total = conn.execute("SELECT COUNT(*) FROM songs").fetchone()[0]
        styles = list_all_styles(conn)
        top_styles = "  ".join(f"[magenta]{k}[/magenta]({v})" for k, v in styles[:10]) or "[dim]暂无[/dim]"

        console.print()
        console.print(
            Panel(
                f"当前曲库已收录: [bold green]{total}[/bold green] 首  |  曲库目录: {library_dir}\n"
                f"热门风格: {top_styles}\n\n"
                f"  [bold cyan][1][/bold cyan] 按歌曲名检索          [bold cyan][2][/bold cyan] 按歌手检索\n"
                f"  [bold cyan][3][/bold cyan] 按风格 / 语种检索     [bold cyan][4][/bold cyan] 综合检索（含歌词内容）\n"
                f"  [bold cyan][5][/bold cyan] 查看全部歌曲          [bold cyan][6][/bold cyan] 查看全部歌手 / 风格分布\n"
                f"  [bold cyan][7][/bold cyan] 重建本地索引          [bold cyan][0][/bold cyan] 退出",
                title="MusicLibrary 本地曲库检索系统",
                border_style="cyan",
            )
        )

        choice = input("请选择功能 (0-7) > ").strip()

        if choice == "0":
            return
        elif choice == "1":
            kw = input("输入歌曲名关键词 > ").strip()
            if kw:
                rows = search_songs(conn, title=kw)
                render_results_table(rows, f"按歌名检索: {kw}")
                post_result_actions(rows, conn)
        elif choice == "2":
            artists = list_all_artists(conn)
            if artists:
                preview = "  ".join(f"{a}({c})" for a, c in artists[:15])
                console.print(f"[dim]曲库歌手: {preview}[/dim]")
            kw = input("输入歌手名关键词 > ").strip()
            if kw:
                rows = search_songs(conn, artist=kw)
                render_results_table(rows, f"按歌手检索: {kw}")
                post_result_actions(rows, conn)
        elif choice == "3":
            if styles:
                style_line = "  ".join(f"[bold]{i}[/bold].{k}({v})" for i, (k, v) in enumerate(styles, start=1))
                console.print(Panel(style_line, title="曲库现有风格标签（可输入序号或直接输入风格名）", border_style="magenta"))
            kw = input("输入风格名或序号 > ").strip()
            if kw:
                if kw.isdigit() and 1 <= int(kw) <= len(styles):
                    kw = styles[int(kw) - 1][0]
                rows = search_songs(conn, style=kw)
                render_results_table(rows, f"按风格检索: {kw}")
                post_result_actions(rows, conn)
        elif choice == "4":
            kw = input("输入任意关键词（支持歌名/歌手/专辑/风格/歌词）> ").strip()
            if kw:
                rows = search_songs(conn, keyword=kw, include_lyrics=True)
                render_results_table(rows, f"综合检索: {kw}")
                post_result_actions(rows, conn)
        elif choice == "5":
            rows = search_songs(conn)
            render_results_table(rows, "全部已入库歌曲")
            post_result_actions(rows, conn)
        elif choice == "6":
            t_style = Table(title="风格标签分布", show_header=True)
            t_style.add_column("风格", style="magenta")
            t_style.add_column("歌曲数", justify="right")
            for s, c in styles:
                t_style.add_row(s, str(c))
            console.print(t_style)

            t_art = Table(title="歌手分布", show_header=True)
            t_art.add_column("歌手", style="cyan")
            t_art.add_column("歌曲数", justify="right")
            for a, c in list_all_artists(conn):
                t_art.add_row(a, str(c))
            console.print(t_art)
        elif choice == "7":
            cnt = rebuild_index_from_library(conn, library_dir)
            console.print(f"[bold green]索引重建完成！共收录 {cnt} 首歌曲。[/bold green]")
        else:
            console.print("[yellow]请输入 0 ~ 7 之间的数字。[/yellow]")


def main() -> int:
    parser = argparse.ArgumentParser(description="独立音乐曲库检索工具（按歌名 / 歌手 / 风格）")
    parser.add_argument("--config", default=str(BASE_DIR / "config.yaml"), help="配置文件路径")
    parser.add_argument("--title", default="", help="按歌曲名检索")
    parser.add_argument("--artist", default="", help="按歌手检索")
    parser.add_argument("--style", "--genre", dest="style", default="", help="按风格/流派/语种检索")
    parser.add_argument("--query", "-q", default="", help="综合关键词检索（含歌词）")
    parser.add_argument("--all", action="store_true", help="列出全部已入库歌曲")
    parser.add_argument("--list-styles", action="store_true", help="列出曲库全部风格标签及统计")
    parser.add_argument("--reindex", action="store_true", help="扫描 library/ 重建本地索引")
    args = parser.parse_args()

    db_path, library_dir = load_paths(Path(args.config))
    conn = connect_db(db_path)

    try:
        if args.reindex:
            cnt = rebuild_index_from_library(conn, library_dir)
            console.print(f"[bold green]索引重建完成！共收录 {cnt} 首歌曲 -> {db_path}[/bold green]")
            return 0

        if args.list_styles:
            styles = list_all_styles(conn)
            t = Table(title="曲库风格标签统计", show_header=True)
            t.add_column("风格", style="magenta")
            t.add_column("歌曲数", justify="right")
            for s, c in styles:
                t.add_row(s, str(c))
            console.print(t)
            return 0

        has_cli_query = bool(args.title or args.artist or args.style or args.query or args.all)
        if has_cli_query:
            rows = search_songs(
                conn,
                title=args.title,
                artist=args.artist,
                style=args.style,
                keyword=args.query,
                include_lyrics=bool(args.query),
            )
            desc_parts = []
            if args.title:
                desc_parts.append(f"歌名={args.title}")
            if args.artist:
                desc_parts.append(f"歌手={args.artist}")
            if args.style:
                desc_parts.append(f"风格={args.style}")
            if args.query:
                desc_parts.append(f"综合={args.query}")
            label = " / ".join(desc_parts) if desc_parts else "全部歌曲"
            render_results_table(rows, f"检索结果 ({label})")
            return 0

        # 无命令行过滤参数时进入交互式检索界面
        interactive_loop(conn, library_dir)
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
