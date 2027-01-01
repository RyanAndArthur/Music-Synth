"""刮削来源的配置、验证和查询条件。预演与实际检索共用同一套条件。"""

from __future__ import annotations

from copy import deepcopy
from typing import TypedDict
from urllib.parse import urlsplit

QQ_URL = "https://qplaycloud.y.qq.com/rpc_proxy/fcgi-bin/music_open_api.fcg"


class ScrapeSource(TypedDict):
    key: str
    kind: str
    name: str
    url: str
    when: str
    enabled: bool
    fields: list[str]


DEFAULT_SOURCES: list[ScrapeSource] = [
    dict(
        key="ne",
        kind="ne",
        name="网易云音乐",
        url="https://music.163.com/api/search/get/web",
        when="always",
        enabled=True,
        fields=["lyrics", "cover", "genre"],
    ),
    dict(
        key="kg",
        kind="kg",
        name="酷狗音乐",
        url="http://mobilecdn.kugou.com/api/v3/search/song",
        when="always",
        enabled=True,
        fields=["lyrics", "cover", "language"],
    ),
    dict(
        key="it",
        kind="it",
        name="iTunes",
        url="https://itunes.apple.com/search",
        when="genre",
        enabled=True,
        fields=["cover", "genre"],
    ),
    dict(
        key="lr",
        kind="lr",
        name="LRCLIB",
        url="https://lrclib.net/api/search",
        when="empty",
        enabled=True,
        fields=["lyrics"],
    ),
    dict(
        key="dz",
        kind="dz",
        name="Deezer",
        url="https://api.deezer.com/search/track",
        when="empty",
        enabled=False,
        fields=["cover"],
    ),
    dict(
        key="mb",
        kind="mb",
        name="MusicBrainz",
        url="https://musicbrainz.org/ws/2/recording/",
        when="empty",
        enabled=False,
        fields=["cover"],
    ),
    dict(
        key="qq", kind="qq", name="QQ音乐", url=QQ_URL, when="always", enabled=False,
        fields=["lyrics", "cover", "genre", "language"],
    ),
]
PROVIDERS = {source["kind"]: source for source in DEFAULT_SOURCES}
FIELDS = {"lyrics": "歌词", "cover": "封面", "genre": "风格", "language": "语言"}
CONDITIONS = {
    "always": "每次查询",
    "empty": "没有匹配时",
    "lyrics": "缺少歌词时",
    "cover": "缺少封面时",
    "genre": "缺少风格时",
}


def _valid_url(url: str) -> bool:
    # 只配置搜索接口的入口，参数由对应平台的适配器生成。
    if any(c.isspace() or not c.isprintable() or c in "?#\\" for c in url):
        return False
    try:
        parts = urlsplit(url)
        return (
            parts.scheme in ("http", "https")
            and bool(parts.hostname)
            and parts.username is None
            and parts.port != 0
        )
    except ValueError:
        return False


def normalize_sources(value: object = None) -> list[ScrapeSource]:
    """旧版缺少该选项时沿用原有顺序。不要在用户配置错误时静默启用其他来源。"""
    if value is None:
        return deepcopy(DEFAULT_SOURCES)
    if not isinstance(value, list):
        raise ValueError("刮削数据源必须是列表。")
    result: list[ScrapeSource] = []
    for i, item in enumerate(value, 1):
        if not isinstance(item, dict):
            raise ValueError(f"第 {i} 个刮削数据源的格式不正确。")
        kind = item.get("kind")
        if not isinstance(kind, str) or kind not in PROVIDERS:
            raise ValueError(f"第 {i} 个刮削数据源的接口类型无效。")
        provider = PROVIDERS[kind]
        key = item.get("key", kind)
        name = item.get("name", provider["name"])
        url = item.get("url", provider["url"])
        when = item.get("when", provider["when"])
        enabled = item.get("enabled", kind != "qq")
        if kind == "qq" and (key != "qq" or url != QQ_URL):
            raise ValueError("QQ 音乐只允许使用内置的官方 OpenAPI 地址。")
        fields = item.get("fields", provider["fields"])
        if (
            not isinstance(key, str)
            or not key.strip()
            or key.strip() != key
            or (key in PROVIDERS and key != kind)
            or any(s["key"] == key for s in result)
        ):
            raise ValueError(f"第 {i} 个刮削数据源的标识无效或重复。")
        if not isinstance(name, str) or not name.strip() or not name.isprintable() or len(name.strip()) > 24:
            raise ValueError(f"第 {i} 个刮削数据源需填写 1–24 个字符的名称。")
        name = name.strip()
        if any(s["name"].casefold() == name.casefold() for s in result):
            raise ValueError(f"已有名为“{name}”的数据源。")
        if not isinstance(url, str) or not _valid_url(url.strip()):
            raise ValueError(f"请为“{name}”填写不含参数、账号和密钥的 HTTP 或 HTTPS 搜索地址。")
        url = url.strip()
        if any(s["url"] == url for s in result):
            raise ValueError(f"“{name}”的搜索地址已在列表中。")
        if not isinstance(enabled, bool):
            raise ValueError(f"“{name}”的启用状态必须是 true 或 false。")
        if not isinstance(fields, list) or any(f not in provider["fields"] for f in fields):
            raise ValueError(f"“{name}”的采用字段不受此接口支持。")
        if not isinstance(when, str) or when not in CONDITIONS:
            raise ValueError(f"“{name}”的查询条件无效。")
        if when in FIELDS and when not in fields:
            raise ValueError(f"“{name}”需勾选“{FIELDS[when]}”字段或更改查询时机。")
        result.append(
            dict(
                key=key,
                kind=kind,
                name=name,
                url=url,
                when=when,
                enabled=enabled,
                fields=[f for f in provider["fields"] if f in fields],
            )
        )
    if not any(s["enabled"] for s in result):
        raise ValueError("请至少保留一个启用的刮削数据源。")
    return result


def five_source_preset(sources: list[ScrapeSource]) -> list[ScrapeSource]:
    """显式选择预设才启用五源。自定义地址需要用户自行确认，不能随预设启用。"""
    items = normalize_sources(sources)
    order = {"qq": "always", "ne": "always", "kg": "always", "lr": "lyrics", "it": "genre"}
    by_key = {s["key"]: s for s in items}
    result = []
    for key, when in order.items():
        standard = PROVIDERS[key]
        item = by_key.get(key, standard)
        if item["url"] != standard["url"]:
            raise ValueError(f"{item['name']} 使用自定义地址，请在刮削数据源中手动调整。")
        result.append(dict(item, enabled=True, when=when, fields=list(standard["fields"])))
    result.extend(s for s in items if s["key"] not in order)
    return normalize_sources(result)


def should_query(source: ScrapeSource, available: set[str]) -> bool:
    """存在候选曲目时 available 至少含 info。没有候选时尝试所有已启用来源。"""
    when = source["when"]
    return source["enabled"] and (not available or when == "always" or (when != "empty" and when not in available))


def preview_route(sources: list[ScrapeSource], scenario: str) -> list[str]:
    """假设所有来源都能给出候选和选中字段，只有模拟场景指定的字段缺失。"""
    available: set[str] = set()
    route = []
    for source in sources:
        if should_query(source, available):
            route.append(source["name"])
            if scenario != "empty":
                available.add("info")
                available.update(field for field in source["fields"] if field != scenario)
    return route
