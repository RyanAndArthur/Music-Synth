"""归档副本的音频检测、MP3 转码与校验。"""

from __future__ import annotations

import json
import math
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

BITRATES = (128, 192, 256, 320)
DEFAULT_BITRATE = 320


class AudioError(RuntimeError):
    """无法安全生成归档副本。"""


def tool_path(name: str) -> Path | None:
    root = Path(__file__).resolve().parent
    frozen = getattr(sys, "frozen", False)
    directory = root / "audio" if frozen else root / "build" / "audio"
    tool = directory / f"{name}.exe"
    if sys.platform == "win32" and tool.is_file():
        return tool
    # 单文件发行版只使用包内程序，不依赖当前目录和系统 PATH。
    installed = None if frozen else shutil.which(name)
    return Path(installed) if installed else None


def tools_ready() -> bool:
    return all(tool_path(name) is not None for name in ("ffmpeg", "ffprobe"))


def _run(name: str, *args: str, timeout: int = 60) -> str:
    tool = tool_path(name)
    if not tool:
        raise AudioError(f"找不到 {name}，请检查 FFmpeg 工具")
    try:
        result = subprocess.run(
            [str(tool), "-hide_banner", "-v", "error", *args],
            stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AudioError(f"{name} 执行失败：{exc}") from exc
    if result.returncode:
        raise AudioError(f"{name} 返回 {result.returncode}：{result.stderr.strip()[-400:]}")
    return result.stdout


@dataclass(frozen=True)
class AudioInfo:
    codec: str
    duration: float
    bitrate: int
    sample_rate: int
    channels: int
    cover_index: int | None

    def needs_mp3(self, target: int) -> bool:
        if self.codec in ("flac", "alac") or self.codec.startswith("pcm_"):
            return True
        # AAC 等编码器报告的是平均值，标称 128 kbps 可能实测为 128011 bps。
        return round(self.bitrate / 1000) > target


def probe(path: Path) -> AudioInfo:
    """只统计音轨，避免高分辨率封面使低码率音频被误判。"""
    src = str(path.resolve())
    raw = _run(
        "ffprobe", "-protocol_whitelist", "file", "-show_entries",
        "stream=index,codec_type,codec_name,duration,bit_rate,sample_rate,channels:"
        "stream_disposition=attached_pic:format=duration", "-of", "json", src,
    )
    try:
        data = json.loads(raw)
        streams = data["streams"]
        audio = next(s for s in streams if s["codec_type"] == "audio")
        cover = next((s["index"] for s in streams if s.get("disposition", {}).get("attached_pic")
                      and s["codec_name"] in ("mjpeg", "png")), None)
        duration = float(audio.get("duration") or data["format"]["duration"])
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("无有效时长")
        codec = audio["codec_name"]
        bitrate = int(audio.get("bit_rate") or 0)
        if not bitrate and codec in ("opus", "vorbis", "aac", "mp3"):
            packets = _run("ffprobe", "-protocol_whitelist", "file", "-select_streams", "a:0",
                           "-show_entries", "packet=size", "-of", "csv=p=0", src)
            sizes = (line.split(",", 1)[0] for line in packets.splitlines())
            bitrate = round(sum(int(n) for n in sizes if n.isdigit()) * 8 / duration)
        return AudioInfo(codec, duration, bitrate, int(audio["sample_rate"]), int(audio["channels"]), cover)
    except (ValueError, KeyError, StopIteration, TypeError) as exc:
        raise AudioError(f"无法读取音轨信息：{path.name}") from exc


def transcode(src: Path, dest: Path, info: AudioInfo, target: int) -> None:
    """仅写入调用方创建的临时路径，保留原有的音频元数据和内嵌封面。"""
    if target not in BITRATES:
        raise AudioError(f"不支持的 MP3 码率：{target}")
    # MPEG-1 Layer III 才能提供全部四档码率。保留常用采样率及单声道。
    rate = info.sample_rate if info.sample_rate in (32000, 44100, 48000) else 44100
    cover = [] if info.cover_index is None else ["-map", f"0:{info.cover_index}", "-c:v", "copy"]
    _run(
        "ffmpeg", "-nostdin", "-n", "-xerror", "-protocol_whitelist", "file", "-i", str(src.resolve()),
        "-map", "0:a:0", *cover, "-map_metadata", "0", "-c:a", "libmp3lame", "-b:a", f"{target}k",
        "-ar", str(rate), "-ac", str(min(info.channels, 2)), "-f", "mp3", str(dest.resolve()),
        timeout=max(120, int(info.duration)),
    )


def verify_mp3(path: Path, source: AudioInfo, target: int) -> None:
    output = probe(path)
    if output.codec != "mp3" or output.bitrate != target * 1000:
        raise AudioError(f"目标码率校验失败，期望 MP3 {target} kbps，实际 {output.codec} {output.bitrate} bps")
    if abs(source.duration - output.duration) > 0.25:
        raise AudioError(f"转码前后时长不一致（{source.duration:.2f} → {output.duration:.2f} 秒）")
    _run("ffmpeg", "-nostdin", "-xerror", "-protocol_whitelist", "file", "-i", str(path.resolve()),
         "-map", "0:a:0", "-f", "null", "-", timeout=max(120, int(source.duration)))


@dataclass(frozen=True)
class ArchiveCopy:
    source: Path
    info: AudioInfo
    target: int

    @property
    def encode(self) -> bool:
        return self.info.needs_mp3(self.target)

    @property
    def suffix(self) -> str:
        return ".mp3" if self.encode else self.source.suffix.lower()

    @contextmanager
    def stage(self, destination: Path) -> Iterator[Path]:
        """在目标分区写入并验证，失败时保留旧副本和原件。"""
        with TemporaryDirectory(prefix=".music-", dir=destination.parent) as tmp:
            candidate = Path(tmp) / (".track" + self.suffix)
            if self.encode:
                transcode(self.source, candidate, self.info, self.target)
            else:
                shutil.copyfile(self.source, candidate)
            yield candidate
            if self.encode:
                verify_mp3(candidate, self.info, self.target)
            candidate.replace(destination)
