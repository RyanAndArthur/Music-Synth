"""归档副本的音频检测、MP3 转码与校验。"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cue_sheet import CueTrack

BITRATES = (128, 192, 256, 320)
DEFAULT_BITRATE = 320
MAX_AUDIO_WORKERS = 16


def audio_worker_count(total: int, requested: int = 0, *, copying: bool = False) -> int:
    """按剩余工作量限制预处理路数。0 表示自动，手动设置独立于联网并发。"""
    if type(requested) is not int or not 0 <= requested <= MAX_AUDIO_WORKERS:
        raise ValueError(f"音频并发数必须是 0 到 {MAX_AUDIO_WORKERS} 之间的整数")
    if requested:
        return min(total, requested)
    # 给桌面、检索和按序写库留余量。复制主要受磁盘约束，限制同时写入的临时文件数。
    cores = os.cpu_count() or 2
    target = min(6, cores // 2) if copying else cores * 3 // 4
    if cores <= 4:
        target = cores // 2
    return min(total, MAX_AUDIO_WORKERS, max(1, target))


class AudioError(RuntimeError):
    """无法安全生成归档副本。"""


class _ToolFailure(AudioError):
    """保留最早的错误，避免只显示线程退出信息或截断半行。"""

    def __init__(self, name: str, code: int, stderr: str):
        if code >= 2**31:
            code -= 2**32  # Windows 以无符号 DWORD 返回 FFmpeg 的负错误码
        lines = [re.sub(r" @ (?:0x)?[\da-fA-F]+\]", "]", s.strip())
                 for s in stderr.splitlines() if s.strip()]
        self.flac_decode = name == "ffmpeg" and any(
            re.search(r"\[(?:dec:)?flac\].*(?:decoding error|error processing packet in decoder|"
                      r"decode_frame\(\) failed|invalid frame header)", line, re.I)
            for line in lines
        )
        useful = [s for s in dict.fromkeys(lines) if "Terminating thread" not in s and "Task finished" not in s]
        details = " · ".join(useful or lines)[:400]
        super().__init__(f"{name} 返回 {code}：{details or '未提供错误详情'}")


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
    # 按歌曲并行时，避免每个 FFmpeg 再为整台机器分配解码和滤镜线程。
    limits = ["-filter_threads", "1", "-threads:a", "1"] if name == "ffmpeg" else []
    try:
        result = subprocess.run(
            [str(tool), "-hide_banner", "-v", "error", *limits, *args],
            env={k: v for k, v in os.environ.items() if not k.upper().startswith("MUSIC_SYNTH_QQ_")},
            stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AudioError(f"{name} 执行失败：{exc}") from exc
    if result.returncode:
        raise _ToolFailure(name, result.returncode, result.stderr)
    return result.stdout


@dataclass(frozen=True)
class AudioInfo:
    codec: str
    duration: float
    bitrate: int
    sample_rate: int
    channels: int
    cover_index: int | None
    hybrid: bool = False

    def needs_mp3(self, target: int) -> bool:
        if not self.hybrid and (self.codec in ("flac", "alac", "ape", "wavpack", "wmalossless")
                                or self.codec.startswith("pcm_")):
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
        hybrid = False
        if codec == "wavpack":
            with path.open("rb") as stream:
                header = stream.read(32)
            hybrid = header.startswith(b"wvpk") and bool(int.from_bytes(header[24:28], "little") & 8)
        if codec == "aac" and path.suffix.lower() == ".aac":
            # 裸 ADTS 无时长索引，VBR 文件仅靠前几帧估算容易导致转码校验误报。
            packets = _run("ffprobe", "-protocol_whitelist", "file", "-select_streams", "a:0",
                           "-show_entries", "packet=duration_time,size", "-of", "csv=p=0", src)
            seconds = size = 0
            for line in packets.splitlines():
                fields = line.split(",")
                if len(fields) >= 2 and fields[0] != "N/A" and fields[1].isdigit():
                    seconds += float(fields[0])
                    # ADTS 每帧至少有 7 字节封装，排除它以免 192 kbps 文件被误判为 195。
                    size += max(0, int(fields[1]) - 7)
            if seconds > 0:
                duration, bitrate = seconds, round(size * 8 / seconds)
        elif not bitrate and (hybrid or codec in ("opus", "vorbis", "aac", "mp3", "wmav1", "wmav2",
                                                 "wmapro", "wmavoice")):
            packets = _run("ffprobe", "-protocol_whitelist", "file", "-select_streams", "a:0",
                           "-show_entries", "packet=size", "-of", "csv=p=0", src)
            sizes = (line.split(",", 1)[0] for line in packets.splitlines())
            bitrate = round(sum(int(n) for n in sizes if n.isdigit()) * 8 / duration)
        return AudioInfo(codec, duration, bitrate, int(audio["sample_rate"]), int(audio["channels"]), cover, hybrid)
    except (ValueError, KeyError, StopIteration, TypeError) as exc:
        raise AudioError(f"无法读取音轨信息：{path.name}") from exc


def transcode(src: Path, dest: Path, info: AudioInfo, target: int, track: CueTrack | None = None) -> None:
    """仅写入调用方创建的临时路径，保留原有的音频元数据和内嵌封面。"""
    if target not in BITRATES and not (track and target == 0):
        raise AudioError(f"不支持的 MP3 码率：{target}")
    # MPEG-1 Layer III 才能提供全部四档码率。保留常用采样率及单声道。
    rate = info.sample_rate if info.sample_rate in (32000, 44100, 48000) else 44100
    cover = [] if info.cover_index is None else ["-map", f"0:{info.cover_index}", "-c:v", "copy"]
    options = ["-map_metadata", "0"]
    if track:
        trim = f"atrim=start_sample={track.start}"
        if track.end is not None:
            trim += f":end_sample={track.end}"
        # 丢弃整盘标题、章节和时间戳。前后两轨共用同一个样本边界。
        options = ["-map_metadata", "-1", "-map_chapters", "-1", "-af", trim + ",asetpts=PTS-STARTPTS"]
    encoder = (["-c:a", "libmp3lame", "-b:a", f"{target}k", "-ar", str(rate),
                "-ac", str(min(info.channels, 2)), "-f", "mp3"] if target else
               ["-c:a", "flac", "-f", "flac"])
    _run(
        "ffmpeg", "-nostdin", "-n", "-xerror", "-protocol_whitelist", "file", "-i", str(src.resolve()),
        "-map", "0:a:0", *cover, *options, *encoder, "-threads:a", "1", str(dest.resolve()),
        timeout=max(120, int(info.duration)),
    )


def _recover_flac(source: Path, dest: Path, info: AudioInfo) -> AudioInfo:
    """仅当完整 PCM 与原盘 STREAMINFO 一致时，使用重新编码的临时 FLAC。"""
    from mutagen.flac import FLAC

    original = FLAC(source).info
    if not original.total_samples or not original.md5_signature:
        raise AudioError("原文件缺少采样总数或音频 MD5，无法确认音频完整性")

    # 尾部的非音频数据可能触发解码错误。仅此步骤允许解码器继续读取，
    # 从头解码整张原盘，不做裁切、重采样或声道转换。退出码和时长不足以判断是否缺帧。
    cover = [] if info.cover_index is None else ["-map", f"0:{info.cover_index}", "-c:v", "copy"]
    _run("ffmpeg", "-nostdin", "-n", "-protocol_whitelist", "file", "-i", str(source.resolve()),
         "-map", "0:a:0", *cover, "-map_metadata", "0", "-c:a", "flac", "-threads:a", "1",
         "-f", "flac", str(dest.resolve()),
         timeout=max(120, int(info.duration)))
    rebuilt = FLAC(dest).info
    if rebuilt.total_samples != original.total_samples:
        raise AudioError(f"采样数不符（预期 {original.total_samples}，读取 {rebuilt.total_samples}），"
                         "音频可能缺帧或被截断")
    if (rebuilt.channels != original.channels or rebuilt.sample_rate != original.sample_rate
            or rebuilt.bits_per_sample != original.bits_per_sample):
        raise AudioError("声道、采样率或位深与原文件不一致")
    if rebuilt.md5_signature != original.md5_signature:
        raise AudioError("音频 MD5 与原文件记录不符，无法确认音频完整性")
    recovered = probe(dest)
    if info.cover_index is not None and recovered.cover_index is None:
        raise AudioError("临时文件未保留原封面")
    return recovered


def verify_mp3(path: Path, source: AudioInfo, target: int) -> None:
    output = probe(path)
    if output.codec != "mp3" or output.bitrate != target * 1000:
        raise AudioError(f"目标码率校验失败，期望 MP3 {target} kbps，实际 {output.codec} {output.bitrate} bps")
    if abs(source.duration - output.duration) > 0.25:
        raise AudioError(f"转码前后时长不一致（{source.duration:.2f} → {output.duration:.2f} 秒）")
    verify_decode(path, source)


def verify_decode(path: Path, source: AudioInfo) -> None:
    _run("ffmpeg", "-nostdin", "-xerror", "-protocol_whitelist", "file", "-i", str(path.resolve()),
         "-map", "0:a:0", "-threads:a", "1", "-f", "null", "-", timeout=max(120, int(source.duration)))


@dataclass(frozen=True)
class ArchiveCopy:
    source: Path
    info: AudioInfo
    target: int
    track: CueTrack | None = None
    on_notice: Callable[[str], None] | None = None

    @property
    def encode(self) -> bool:
        return bool(self.target) if self.track else self.info.needs_mp3(self.target)

    @property
    def suffix(self) -> str:
        if self.encode:
            return ".mp3"
        return ".flac" if self.track else self.source.suffix.lower()

    @contextmanager
    def stage(self, destination: Path) -> Iterator[Path]:
        """在目标分区写入并验证，失败时保留旧副本和原件。"""
        with TemporaryDirectory(prefix=".music-", dir=destination.parent) as tmp:
            candidate = Path(tmp) / (".track" + self.suffix)
            if self.track or self.encode:
                try:
                    transcode(self.source, candidate, self.info, self.target, self.track)
                except _ToolFailure as exc:
                    if self.info.codec != "flac" or not exc.flac_decode:
                        raise
                    from mutagen import MutagenError
                    if self.on_notice:
                        self.on_notice("FLAC 解码异常，正在核对原始音频的采样数和 MD5…")
                    clean = Path(tmp) / "checked.flac"
                    try:
                        recovered = _recover_flac(self.source, clean, self.info)
                    except (AudioError, MutagenError, OSError) as reason:
                        raise AudioError(f"FLAC 完整性验证失败：{reason}。请检查音源。首次错误：{exc}") from reason
                    # 首次失败可能留下部分输出。新路径仍要求严格解码，并执行原有的成品校验。
                    candidate = Path(tmp) / ("retry" + self.suffix)
                    if self.on_notice:
                        self.on_notice("FLAC 采样数和音频 MD5 一致，使用已校验的临时副本重试")
                    transcode(clean, candidate, recovered, self.target, self.track)
            else:
                shutil.copyfile(self.source, candidate)
            yield candidate
            expected = replace(self.info, duration=self.track.duration) if self.track else self.info
            if self.encode:
                verify_mp3(candidate, expected, self.target)
            elif self.track:
                from mutagen.flac import FLAC
                output = FLAC(candidate).info
                tolerance = 1 if self.track.end is not None else round(expected.sample_rate * 0.25)
                if (output.sample_rate != expected.sample_rate or output.channels != expected.channels or
                        abs(output.total_samples - round(expected.duration * expected.sample_rate)) > tolerance):
                    raise AudioError("FLAC 分轨采样数、采样率或声道不符")
                verify_decode(candidate, expected)
            candidate.replace(destination)
