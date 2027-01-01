"""QQ 音乐 OpenAPI 的只读曲库接口，使用官方请求与响应规范第 2.3 节的 GET 签名。"""
from __future__ import annotations

import hmac
import ipaddress
import re
import time
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import requests

from request_batches import batch_lookup
from scrape_pool import ScrapeSession
from scrape_sources import PROVIDERS, QQ_URL

if TYPE_CHECKING:
    from organize_music import DurationRejection, SongMetadata
    from scrape_sources import ScrapeSource

_HOST = urlsplit(QQ_URL).hostname
_SEARCH = "fcg_music_custom_search.fcg"
_SINGERS = "fcg_music_custom_query_singer_list.fcg"
_SINGER = "fcg_music_custom_get_singer_info.fcg"
_ALBUM = "fcg_music_custom_get_album_detail.fcg"
_DETAIL = "fcg_music_custom_get_song_info_batch.fcg"
_LYRIC = "fcg_music_custom_get_lyric.fcg"
_MID = re.compile(r"[A-Za-z0-9]{1,64}")
_ERRORS = {
    -2: "无法唯一确定录音版本或演奏者，请核对歌手和专辑",
    -3: "未返回可校验的歌曲时长，请检查应用的资料权限",
    -4: "歌曲详情列表无效",
    10200: "未开通该接口", 10201: "客户端 IP 受限", 10203: "签名校验失败，请检查凭据和系统时间",
    10204: "请求受限，请稍后重试", 10701: "此接口要求登录授权", 11106: "需要设备或用户登录",
}
_SONG_FIELDS = {
    "song_mid", "song_id", "song_name", "song_title", "song_play_time", "song_version", "title_suffix",
    "singer_name", "singer_id", "singer_mid", "album_name", "album_id", "album_mid",
    "album_pic", "album_pic_150x150", "album_pic_300x300", "album_pic_500x500",
    "public_time", "genre", "language", "song_num",
}


class QQError(requests.RequestException):
    """仅包含可显示的诊断，不保留完整 URL、响应正文或网络异常。"""

    def __init__(self, code: int = -1):
        self.code = code
        reason = _ERRORS.get(code, "请求失败或接口响应不完整")
        super().__init__(f"QQ 音乐{reason}" + (f"（{code}）" if code >= 0 else ""))


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _number(value, default=0) -> int:
    return int(value) if re.fullmatch(r"[0-9]{1,20}", str(value)) else default


def _public_fields(data: dict) -> dict:
    # 仅允许资料字段进入批次缓存和匹配流程，丢弃所有播放链接和票据。
    return {k: v for k, v in data.items() if k in _SONG_FIELDS and isinstance(v, (str, int))}


def _parse(data: dict, cmd: str) -> dict:
    if not isinstance(data, dict):
        raise QQError()
    code = _number(data.get("ret"), -1)
    if cmd == _SEARCH and code == 100500 and str(data.get("sub_ret")) == "-8":
        return {"results": []}
    if code or str(data.get("vcheck", 0)) != "0":
        raise QQError(code or 10701)
    if cmd == _LYRIC:
        if not isinstance(data.get("song_lyric"), str):
            raise QQError()
        return {"lrc": data["song_lyric"]}
    key = {_SEARCH: "list", _SINGERS: "singer_list"}.get(cmd, "songlist")
    rows = data.get(key)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise QQError(-4 if cmd == _DETAIL else -1)
    allowed = _public_fields(data)
    for field in ("song_sum", "total_num", "totla_num", "has_more"):
        if field in data:
            allowed[field] = int(data[field]) if isinstance(data[field], bool) else _number(data[field])
    allowed["results"] = [_public_fields(row) for row in rows]
    return allowed


class QQClient:
    """每批次使用同一客户端，每个工作线程沿用独立 ScrapeSession。"""

    def __init__(self, app_id: str, app_key: str, device_id: str, client_ip: str):
        if not app_id or not app_key or not device_id:
            raise ValueError("请在偏好设置中配置 QQ 音乐凭据。")
        try:
            ipaddress.IPv4Address(client_ip)
        except ValueError:
            raise ValueError("QQ 音乐需要真实的客户端 IP，请在偏好设置中填写。") from None
        self._common = {"app_id": app_id, "device_id": device_id, "client_ip": client_ip}
        self._key = app_key.encode("utf-8")
        self._blocked: dict[str, int] = {}
        self.last_error = ""

    def _sign(self, request: requests.PreparedRequest):
        # 在 requests 完成参数编码、拼接 Cookie 后才签名。等待配额及重试不复用旧时间戳。
        if request.method != "GET" or request.url.partition("?")[0] != QQ_URL:
            raise QQError()
        request.prepare_url(request.url, {"timestamp": int(time.time())})
        query = urlsplit(request.url).query
        request.headers["X-QYOPI-Sign"] = self._signature(query, request.headers.get("Cookie", ""))
        return request

    def _signature(self, query: str, cookie: str = "") -> str:
        plain = query + "&cookie=" + cookie
        return hmac.digest(self._key, plain.encode("utf-8"), "sha256").hex()

    def _call(self, session: requests.Session, cmd: str, *, _merged=False, **params) -> dict:
        def load():
            try:
                response = session.get(
                    QQ_URL, params={"opi_cmd": cmd, **self._common, **params}, auth=self._sign,
                    allow_redirects=False, timeout=(5, 12),
                )
                if response.status_code != 200:
                    raise QQError(10204 if response.status_code == 429 else response.status_code)
                data = response.json()
            except QQError:
                raise
            except (requests.RequestException, ValueError):
                raise QQError() from None
            try:
                return _parse(data, cmd), len(getattr(response, "content", b""))
            except QQError as exc:
                # HTTP 429 已由 ScrapeSession 退避。业务限流只在发出请求的线程记一次。
                if exc.code == 10204 and isinstance(session, ScrapeSession):
                    session._back_off(_HOST, "5")
                raise

        try:
            blocked = self._blocked.get("*") or self._blocked.get(cmd)
            if blocked:
                raise QQError(blocked)
            if isinstance(session, ScrapeSession):
                # 不共享不同客户端的权限。去重后再生成签名。
                return session.pool.shared_json((self, cmd, tuple(params.items())), load)
            return load()[0]
        except QQError as exc:
            # 某个 ID 可能使整批参数或详情列表无效，交由窗口按原任务分别重查。
            # 权限、网络和频率限制等全局故障不放大为逐首重试。
            if _merged and cmd == _DETAIL and exc.code in (-4, 10101, 100001):
                return {"results": []}
            if exc.code in (10201, 10203):
                self._blocked["*"] = exc.code
            elif exc.code in (10200, 10701) or 11100 <= exc.code <= 11109:
                self._blocked[cmd] = exc.code
            if isinstance(session, ScrapeSession):
                session.failed_hosts.add(_HOST)
                if exc.code == 10204:
                    session.limited_hosts.add(_HOST)
            self.last_error = str(exc)
            raise

    def search(self, session: requests.Session, query: str, *, require_complete=False) -> list[dict]:
        data = self._call(session, _SEARCH, w=query, t=0, p=1, num=20)
        rows = data["results"]
        if require_complete and (data.get("has_more") or data.get("total_num", 0) > len(rows)):
            raise QQError(-2)
        if rows and not any(_MID.fullmatch(_text(r.get("song_mid"))) and _text(r.get("singer_name"))
                            and (_text(r.get("song_name")) or _text(r.get("song_title"))) for r in rows):
            raise QQError()
        return rows

    def details(self, session: requests.Session, mids: list[str], *, coalesce: bool = False) -> list[dict]:
        if any(not isinstance(mid, str) or not _MID.fullmatch(mid) for mid in mids):
            raise QQError()
        requested = set(mids)

        def fetch(client: requests.Session, batch: list[str]) -> dict[str, dict | None]:
            rows = self._call(client, _DETAIL, _merged=len(batch) > len(requested), song_mid=",".join(batch))["results"]
            found = {}
            for row in rows:
                mid = row.get("song_mid")
                if mid in batch:
                    # 同一 MID 的响应矛盾时只拒绝相关候选。其他任务可继续使用各自的详情。
                    found[mid] = row if found.get(mid, row) == row else None
            return found

        # 已按歌手、专辑或本地 MID 成组的请求直接发送，只有散曲补查才短暂等候同批任务。
        # 大批量开启更多并发时，合并相邻几轮分散到达的搜索结果，减少 QQ 详情接口调用。
        window = 0.040 if isinstance(session, ScrapeSession) and session.pool.song_workers >= 16 else 0.012
        found = batch_lookup(session, (self, _DETAIL), mids, fetch, host=_HOST,
                             limit=50, window=window if coalesce else 0)
        if any(row is None for row in found.values()):
            raise QQError()
        return list(found.values())

    def lyric(self, session: requests.Session, mid: str) -> str:
        if not _MID.fullmatch(mid):
            raise QQError()
        return self._call(session, _LYRIC, song_mid=mid)["lrc"]

    def _pages(self, session, cmd, params, limit):
        rows = []
        seen = set()
        for page in range(limit):
            page_arg = "page" if cmd == _ALBUM else "page_index"
            block = self._call(session, cmd, **params, **{page_arg: page})
            part = block["results"]
            for item in part:
                mid = _text(item.get("song_mid"))
                if not _MID.fullmatch(mid) or mid in seen:
                    return []
                seen.add(mid)
                if cmd == _ALBUM:
                    # 专辑级字段可复用，曲目级歌手不能用专辑艺人代替。
                    row = _public_fields(block)
                    row = {k: v for k, v in row.items() if k.startswith("album_") or k == "public_time"}
                    row.update({k: v for k, v in item.items() if v or k not in row})
                    rows.append(row)
                else:
                    rows.append(item)
            total = block.get("song_sum") or block.get("total_num") or block.get("totla_num")
            if total and (total > 50 * limit or len(rows) > total):
                return []
            if total and len(rows) == total:
                return rows if not block.get("has_more") else []
            if not part or block.get("has_more") == 0 or (not total and "has_more" not in block and len(part) < 50):
                return [] if total or block.get("has_more") else rows
        return []  # 无法确认完整的目录，交给逐首搜索处理。

    def singer(self, session: requests.Session, name: str, *, max_pages: int = 10) -> list[dict]:
        from organize_music import normalize_text

        matches = {}
        for page in (1, 2):
            found = self._call(session, _SINGERS, query=name, page=page, page_size=20)
            for row in found["results"]:
                if normalize_text(_text(row.get("singer_name"))) == normalize_text(name):
                    if _number(row.get("song_num")) > max_pages * 50:
                        return []
                    sid = _number(row.get("singer_id"))
                    mid = _text(row.get("singer_mid"))
                    if sid or _MID.fullmatch(mid):
                        matches[sid or mid] = {"singer_id": sid} if sid else {"singer_mid": mid}
            if not found.get("has_more"):
                break
        if found.get("has_more") or len(matches) != 1:
            return []
        params = dict(next(iter(matches.values())), num_per_page=50, order=0)
        return self._pages(session, _SINGER, params, max_pages)

    def album(self, session: requests.Session, query: str) -> list[list[dict]]:
        from organize_music import normalize_text

        data = self._call(session, _SEARCH, w=query, t=8, p=1, num=10)
        matches = {}
        for item in data["results"]:
            if normalize_text(_text(item.get("album_name"))) != normalize_text(query):
                continue
            aid = _number(item.get("album_id"))
            mid = _text(item.get("album_mid"))
            if aid or _MID.fullmatch(mid):
                matches[aid or mid] = {"album_id": aid, **({"album_mid": mid} if _MID.fullmatch(mid) else {})}
        if len(matches) > 4 or data.get("has_more") or data.get("total_num", 0) > len(data["results"]):
            return []
        albums = []
        for item in matches.values():
            params = dict(item, size=50, sort_by=-3, fav_state=0)
            rows = self._pages(session, _ALBUM, params, 10)
            if not rows:
                return []
            albums.append(rows)
        return albums


def _cover(row: dict) -> str:
    for key in ("album_pic_500x500", "album_pic", "album_pic_300x300", "album_pic_150x150"):
        url = _text(row.get(key))
        try:
            parsed = urlsplit(url)
            if (parsed.scheme in ("https", "http") and parsed.username is None and parsed.port is None
                    and parsed.hostname and (parsed.hostname == "y.qq.com" or
                    parsed.hostname.endswith((".gtimg.cn", ".gtimg.com", ".qpic.cn")))):
                return parsed._replace(scheme="https").geturl()
        except ValueError:
            continue
    return ""


def from_row(row: dict) -> SongMetadata | None:
    """从各目录的同一种单曲结构提取资料。保留版本，时长未知时交给调用方决定是否补查。"""
    from organize_music import SongMetadata, normalize_text

    if not isinstance(row, dict):
        return None
    mid = _text(row.get("song_mid"))
    artist = _text(row.get("singer_name"))
    name = _text(row.get("song_name"))
    title = _text(row.get("song_title")) or name
    if not title or not artist or not _MID.fullmatch(mid):
        return None
    # song_title 有时附带译名，而 song_name 可能附带现场版等版本信息。
    if name:
        if normalize_text(title) in normalize_text(name):
            title = name
        elif normalize_text(name) not in normalize_text(title):
            return None
    suffix = _text(row.get("title_suffix"))
    if suffix and normalize_text(suffix) not in normalize_text(title):
        title += " " + suffix
    version = _number(row.get("song_version", 0), -1)
    if version == 3 and not re.search(r"\blive\b|现场", title, re.IGNORECASE):
        title += " (Live)"
    if version == 8 and not re.search(r"伴奏|\b(instrumental|karaoke)\b", title, re.IGNORECASE):
        title += " (伴奏)"
    if version not in (0, 3, 8):
        return None
    year = str(row.get("public_time") or "")[:4]
    genre = _text(row.get("genre"))
    return SongMetadata(
        title=title, artist=artist, primary_artist=artist, album=_text(row.get("album_name")),
        release_year=year if re.fullmatch(r"[12][0-9]{3}", year) else "",
        duration_ms=_number(row.get("song_play_time")) * 1000,
        cover_url=_cover(row), styles=[genre] if genre else [], language=_text(row.get("language")),
        source="QQMusic", source_id=mid,
    )


def _find(client, session, query, part1, part2, fields, local_ms, verify, limit, rejected):
    from organize_music import DurationRejection, check_duration_match, normalize_text

    first, second = normalize_text(part1), normalize_text(part2)
    candidates = {}
    for raw in client.search(session, query, require_complete=not second):
        meta = from_row(raw)
        if not meta:
            continue
        title, artist = normalize_text(meta.title), normalize_text(meta.artist)
        if not title or not artist:
            continue
        if second:
            if (first, second) not in ((title, artist), (artist, title)):
                continue
        elif first != title:
            continue
        if meta.source_id in candidates and candidates[meta.source_id][0] != raw:
            raise QQError()
        candidates[meta.source_id] = raw, meta
    if not candidates:
        return None

    # 先核对标题和歌手，仅补查无法验证时长的候选。按 MID 回填，不假定响应顺序。
    incomplete = [mid for mid, (_, meta) in candidates.items() if not meta.duration_ms]
    details = {r["song_mid"]: r for r in client.details(session, incomplete, coalesce=True)} if incomplete else {}
    matched = []
    for mid, (raw, meta) in candidates.items():
        if mid in details:
            meta = _merge(raw, meta, details[mid])
        if verify and not meta.duration_ms:
            # 只浏览权限可能不返回时长。不能据此把本地文件移至未匹配目录。
            raise QQError(-3)
        ok, _ = check_duration_match(meta.duration_ms, local_ms, verify, limit)
        if not ok:
            if rejected is not None:
                rejected.append(DurationRejection(meta.title, meta.artist, meta.duration_ms, "QQMusic",
                                                  abs(meta.duration_ms - local_ms)))
            continue
        # 文件名只含歌名时，单靠搜索热度不能决定演奏者。
        if not second and not (local_ms and meta.duration_ms and abs(meta.duration_ms - local_ms) <= min(2000, limit)):
            raise QQError(-2)
        matched.append((raw, meta))
    if len(matched) > 1:
        raise QQError(-2)
    if not matched:
        return None
    raw, meta = matched[0]
    needed = (not meta.album or not meta.release_year or ("cover" in fields and not meta.cover_url)
              or ("genre" in fields and not meta.styles) or ("language" in fields and not meta.language))
    if needed and meta.source_id not in incomplete:
        rows = client.details(session, [meta.source_id], coalesce=True)
        if rows:
            return _merge(raw, meta, rows[0])
    return meta


def _merge(raw: dict, previous: SongMetadata, extra: dict) -> SongMetadata:
    from organize_music import normalize_text

    merged = from_row({**raw, **{k: v for k, v in extra.items() if v}})
    if (not merged or merged.source_id != previous.source_id
            or normalize_text(merged.title) != normalize_text(previous.title)
            or normalize_text(merged.artist) != normalize_text(previous.artist)
            or (previous.album and normalize_text(merged.album) != normalize_text(previous.album))):
        raise QQError()
    return merged


def search_qq(
    query: str,
    part1: str,
    part2: str,
    session: requests.Session,
    local_duration_ms: int = 0,
    verify_duration: bool = True,
    max_diff_ms: int = 10000,
    rejections: list[DurationRejection] | None = None,
    *,
    client: QQClient,
    source: ScrapeSource | None = None,
    row: dict | None = None,
) -> tuple[SongMetadata | None, bool]:
    """批量结果已核实身份，跳过重复搜索。散曲严格按原歌名和歌手检索。"""
    from organize_music import DurationRejection, check_duration_match

    fields = (source or PROVIDERS["qq"])["fields"]
    try:
        meta = from_row(row) if row is not None else _find(
            client, session, query, part1, part2, fields, local_duration_ms,
            verify_duration, max_diff_ms, rejections,
        )
        if row is not None and not meta:
            raise QQError()
        if meta and verify_duration and not meta.duration_ms:
            raise QQError(-3)
    except requests.RequestException as exc:
        if isinstance(session, ScrapeSession):
            session.failed_hosts.add(_HOST)
        if isinstance(exc, QQError):
            client.last_error = str(exc)
        return None, False
    if not meta:
        return None, True
    ok, _ = check_duration_match(meta.duration_ms, local_duration_ms, verify_duration, max_diff_ms)
    if not ok:
        if rejections is not None:
            rejections.append(DurationRejection(meta.title, meta.artist, meta.duration_ms, "QQMusic",
                                                abs(meta.duration_ms - local_duration_ms)))
        return None, True
    meta.match_score = 1.0 if row is not None or part2 else 0.9
    if "cover" not in fields:
        meta.cover_url = ""
    if "genre" not in fields:
        meta.styles = []
    if "language" not in fields:
        meta.language = ""
    if "lyrics" in fields:
        return meta, attach_lyric(meta, client, session, local_duration_ms, verify_duration, max_diff_ms)
    return meta, True


def attach_lyric(
    meta: SongMetadata, client: QQClient, session: requests.Session, local_duration_ms: int,
    verify_duration: bool, max_diff_ms: int,
) -> bool:
    """单独请求已核实的录音歌词，保留直接查询与按需补查相同的时间轴校验。"""
    from organize_music import (
        LRC_TIMESTAMP_RE,
        clean_lrc_text,
        is_lrc_compatible_with_duration,
        strip_lrc_timestamps,
    )

    try:
        lyric = clean_lrc_text(client.lyric(session, meta.source_id))
    except requests.RequestException:
        return False
    if lyric and is_lrc_compatible_with_duration(
            lyric, local_duration_ms or meta.duration_ms, verify_duration, max_diff_ms):
        meta.plain_lyrics = strip_lrc_timestamps(lyric)
        if meta.plain_lyrics:
            meta.lyric_source = meta.source or "QQMusic"
            if LRC_TIMESTAMP_RE.search(lyric):
                meta.synced_lyrics = lyric
    return True
