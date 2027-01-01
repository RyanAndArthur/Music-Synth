"""音频格式、容器标签与封面。整理、索引和预览使用同一套字段。"""
from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path

from mutagen.aac import AAC
from mutagen.aiff import AIFF
from mutagen.asf import ASF, ASFByteArrayAttribute
from mutagen.id3 import APIC, ID3, TALB, TCON, TDRC, TIT2, TPE1, TRCK, USLT, ID3NoHeaderError
from mutagen.monkeysaudio import MonkeysAudio
from mutagen.wave import WAVE
from mutagen.wavpack import WavPack

LEGACY_EXTS = (".mp3", ".flac", ".wav", ".m4a", ".ogg", ".opus")
FORMATS = {
    ".ape": MonkeysAudio, ".wv": WavPack, ".aif": AIFF, ".aiff": AIFF,
    ".aifc": AIFF, ".wma": ASF, ".aac": AAC, ".wav": WAVE,
}
AUDIO_EXTS = tuple(dict.fromkeys((*LEGACY_EXTS, *FORMATS)))
APE_TAGS = (".ape", ".wv")


@dataclass
class Embedded:
    duration_ms: int
    title: str = ""
    artist: str = ""
    album: str = ""
    year: str = ""
    genre: str = ""
    lyrics: str = ""
    cover: bytes | None = None
    track: int = 0


def _id3(path: Path) -> ID3:
    try:
        return ID3(path)
    except ID3NoHeaderError:
        return ID3()


def _asf_cover(values) -> bytes | None:
    # WM/Picture 前五个字节为图片类型和字节数，随后是两个 UTF-16LE 零终止字符串。
    for value in values:
        data = value.value
        if isinstance(data, bytes) and len(data) >= 5:
            size = int.from_bytes(data[1:5], "little")
            if 0 < size <= len(data) - 9:
                return data[-size:]
    return None


def read_embedded(path: Path) -> Embedded:
    ext = path.suffix.lower()
    audio = FORMATS[ext](path)
    info = Embedded(round(audio.info.length * 1000))
    tags = _id3(path) if ext == ".aac" else audio.tags
    if not tags:
        return info

    def text(key: str) -> str:
        val = tags.get(key)
        if not val:
            return ""
        if isinstance(val, list):
            return " / ".join(map(str, val))
        return str(val).replace("\0", " / ").strip()

    value = text("Track" if ext in APE_TAGS else "WM/TrackNumber" if ext == ".wma" else "TRCK")
    number = value.partition("/")[0].strip()
    if number.isdecimal() and len(number) <= 4:
        info.track = int(number)
    if ext in APE_TAGS:
        info.title, info.artist, info.album = text("Title"), text("Artist"), text("Album")
        info.year, info.genre, info.lyrics = text("Year"), text("Genre"), text("Lyrics")
        image = tags.get("Cover Art (Front)")
        if image:
            info.cover = bytes(image).partition(b"\0")[2] or None
    elif ext == ".wma":
        info.title, info.artist = text("Title"), text("Author") or text("WM/AlbumArtist")
        info.album, info.year = text("WM/AlbumTitle"), text("WM/Year")
        info.genre, info.lyrics = text("WM/Genre"), text("WM/Lyrics")
        info.cover = _asf_cover(tags.get("WM/Picture", []))
    else:
        info.title, info.artist, info.album = text("TIT2"), text("TPE1"), text("TALB")
        info.year, info.genre = text("TDRC"), text("TCON")
        lyrics, pictures = tags.getall("USLT"), tags.getall("APIC")
        if lyrics:
            info.lyrics = lyrics[0].text
        if pictures:
            info.cover = pictures[0].data
    return info


def read_backup(path: Path) -> Embedded:
    """只在补缺时读取歌词和图片，避免完整曲库扫描时加载每份封面。"""
    ext = path.suffix.lower()
    if ext in FORMATS:
        return read_embedded(path)
    import mutagen

    audio = mutagen.File(path)
    if audio is None or not audio.tags:
        raise ValueError("无可用标签")
    info = Embedded(round(audio.info.length * 1000))
    tags = audio.tags
    if ext == ".mp3":
        info.title, info.artist = str(tags.get("TIT2", "")), str(tags.get("TPE1", ""))
        lyrics, images = tags.getall("USLT"), tags.getall("APIC")
        info.lyrics = lyrics[0].text if lyrics else ""
        info.cover = images[0].data if images else None
    elif ext == ".m4a":
        info.title, info.artist = tags["©nam"][0], tags["©ART"][0]
        info.lyrics = tags.get("©lyr", [""])[0]
        if tags.get("covr"):
            info.cover = bytes(tags["covr"][0])
    else:
        info.title, info.artist = tags["title"][0], tags["artist"][0]
        info.lyrics = tags.get("lyrics", [""])[0]
        if ext == ".flac" and audio.pictures:
            info.cover = audio.pictures[0].data
        elif ext in (".ogg", ".opus") and tags.get("metadata_block_picture"):
            import base64
            from mutagen.flac import Picture

            info.cover = Picture(base64.b64decode(tags["metadata_block_picture"][0])).data
    return info


def write_embedded(path: Path, styles: list[str], *, title: str = "", artist: str = "",
                   album: str = "", year: str = "", lyrics: str = "",
                   cover: tuple[bytes, str] | None = None, styles_only: bool = False, track: int = 0) -> None:
    ext = path.suffix.lower()
    # 裸 AAC 可前置 ID3。AIFF 和 WAV 必须通过各自的容器写入 ID3 块。
    if ext in (".mp3", ".aac"):
        tags = _id3(path)
    else:
        audio = FORMATS[ext](path)
        if audio.tags is None:
            audio.add_tags()
        tags = audio.tags

    if ext in APE_TAGS or ext == ".wma":
        asf = ext == ".wma"
        keys = (("Title", "Author", "WM/AlbumTitle", "WM/Year", "WM/Lyrics") if asf
                else ("Title", "Artist", "Album", "Year", "Lyrics"))
        for key, val in zip(keys, (title, artist, album, year, lyrics)):
            if val:
                tags[key] = val
        genre = "WM/Genre" if asf else "Genre"
        if styles:
            tags[genre] = " / ".join(styles)
        elif styles_only and genre in tags:
            del tags[genre]
        if cover:
            data, mime = cover
            if asf:
                header = struct.pack("<BI", 3, len(data)) + (mime + "\0\0").encode("utf-16-le")
                tags["WM/Picture"] = [ASFByteArrayAttribute(header + data)]
            else:
                name = b"cover.png" if "png" in mime else b"cover.jpg"
                tags["Cover Art (Front)"] = name + b"\0" + data
    else:
        for frame, val in ((TIT2, title), (TPE1, artist), (TALB, album), (TDRC, year), (TCON, styles)):
            if val:
                tags.add(frame(encoding=3, text=val))
        if track:
            tags.add(TRCK(encoding=3, text=str(track)))
        if styles_only and not styles:
            tags.delall("TCON")
        if lyrics:
            tags.delall("USLT")
            tags.add(USLT(encoding=3, lang="chi", desc="", text=lyrics))
        if cover:
            data, mime = cover
            tags.delall("APIC")
            tags.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=data))
    if ext in (".mp3", ".aac"):
        tags.save(path)
    else:
        audio.save()
