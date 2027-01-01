"""QQ 音乐凭据仅由当前 Windows 用户的本机凭据管理器或进程环境提供。"""
from __future__ import annotations

import ctypes
import ipaddress
import json
import os
import platform
import re
import sys
import uuid
from ctypes import wintypes
from dataclasses import asdict, dataclass, field

_TARGET = "MusicLibrary/QQMusic/OpenAPI"
_CRED_TYPE_GENERIC = 1
_CRED_PERSIST_LOCAL_MACHINE = 2
_ERROR_NOT_FOUND = 1168
_ENV = ("MUSIC_SYNTH_QQ_APP_ID", "MUSIC_SYNTH_QQ_APP_KEY", "MUSIC_SYNTH_QQ_CLIENT_IP")


@dataclass(frozen=True)
class QQCredentials:
    app_id: str
    app_key: str = field(repr=False)
    device_id: str = field(default_factory=lambda: uuid.uuid4().hex, repr=False)
    client_ip: str = field(default="", repr=False)

    def __post_init__(self):
        if not re.fullmatch(r"[1-9][0-9]{0,19}", self.app_id):
            raise ValueError("请填写 QQ 音乐的数字 AppID。")
        if not self.app_key or not self.app_key.isprintable() or any(c.isspace() for c in self.app_key):
            raise ValueError("请填写与 AppID 对应的 AppKey，不能含空白字符。")
        if not re.fullmatch(r"[0-9a-f]{32}", self.device_id):
            raise ValueError("QQ 音乐设备标识无效。")
        if self.client_ip:
            try:
                ip = ipaddress.IPv4Address(self.client_ip)
                if ip.is_multicast or not ip.is_global:
                    raise ValueError
            except ValueError:
                raise ValueError("请填写真实的客户端公网 IPv4。") from None


class _Credential(ctypes.Structure):
    # wincred.h CREDENTIALW。CredentialBlob 使用长度字段，避免把二进制数据当作 C 字符串。
    _fields_ = [
        ("Flags", wintypes.DWORD), ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR), ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME), ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.c_void_p), ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR),
    ]


def _manager():
    if sys.platform != "win32":
        raise OSError("本机凭据仅可在 Windows 上保存。其他系统请使用环境变量。")
    api = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
    ptr = ctypes.POINTER(_Credential)
    lookup = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    api.CredReadW.argtypes = [*lookup, ctypes.POINTER(ptr)]
    api.CredWriteW.argtypes = [ptr, wintypes.DWORD]
    api.CredDeleteW.argtypes = lookup
    api.CredFree.argtypes = [ctypes.c_void_p]
    api.CredFree.restype = None
    return api


def using_environment() -> bool:
    return any(os.getenv(name) for name in _ENV[:2])


def load_credentials() -> QQCredentials | None:
    """环境变量与本机凭据独立，不能拼接两组不同应用的 AppID 和 AppKey。"""
    if using_environment():
        app_id, key, ip = (os.getenv(name, "") for name in _ENV)
        device = uuid.uuid5(uuid.NAMESPACE_DNS, "MusicLibrary.QQMusic." + platform.node()).hex
        return QQCredentials(app_id, key, device, ip)
    if sys.platform != "win32":
        return None
    api = _manager()
    ptr = ctypes.POINTER(_Credential)()
    if not api.CredReadW(_TARGET, _CRED_TYPE_GENERIC, 0, ctypes.byref(ptr)):
        if ctypes.get_last_error() == _ERROR_NOT_FOUND:
            return None
        raise OSError("无法读取 Windows 凭据管理器中的 QQ 音乐凭据。")
    try:
        cred = ptr.contents
        if not cred.CredentialBlob or not 0 < cred.CredentialBlobSize <= 2560:
            raise ValueError
        data = ctypes.string_at(cred.CredentialBlob, cred.CredentialBlobSize)
        values = json.loads(data.decode("utf-8"))
        if not isinstance(values, dict) or not all(isinstance(v, str) for v in values.values()):
            raise ValueError
        return QQCredentials(**values)
    except (TypeError, ValueError):
        raise ValueError("QQ 音乐本机凭据损坏，请在 Windows 凭据管理器中移除并重新保存。") from None
    finally:
        api.CredFree(ptr)


def store_credentials(value: QQCredentials | None) -> None:
    """写入单条通用凭据。传入 None 时只移除本应用的 QQ 音乐凭据。"""
    if using_environment():
        raise ValueError("QQ 音乐当前使用环境变量，请在环境中修改凭据。")
    api = _manager()
    if value is None:
        if not api.CredDeleteW(_TARGET, _CRED_TYPE_GENERIC, 0) and ctypes.get_last_error() != _ERROR_NOT_FOUND:
            raise OSError("无法清除 QQ 音乐本机凭据。")
        return
    raw = json.dumps(asdict(value), ensure_ascii=False).encode("utf-8")
    if len(raw) > 2560:
        raise ValueError("QQ 音乐凭据过长，请核对填写内容。")
    blob = ctypes.create_string_buffer(raw)
    cred = _Credential(Type=_CRED_TYPE_GENERIC, TargetName=_TARGET, UserName="QQMusic",
                       CredentialBlobSize=len(raw), CredentialBlob=ctypes.addressof(blob),
                       Persist=_CRED_PERSIST_LOCAL_MACHINE)
    try:
        if not api.CredWriteW(ctypes.byref(cred), 0):
            raise OSError("无法将 QQ 音乐凭据保存到 Windows 凭据管理器。")
    finally:
        ctypes.memset(blob, 0, len(raw))
