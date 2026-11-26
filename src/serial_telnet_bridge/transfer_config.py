"""User-local ordered WebDAV endpoints; credentials never belong in source files."""

from dataclasses import dataclass, field
from urllib.parse import urlsplit


@dataclass(frozen=True)
class DavEndpoint:
    url: str
    username: str = ""
    password: str = field(default="", repr=False)

    def validate(self):
        url = urlsplit(self.url)
        if (
            url.scheme not in {"http", "https"} or not url.hostname
            or url.username or url.password or url.query or url.fragment
            or any(c in self.url for c in "\r\n\x00")
        ):
            raise ValueError("WebDAV 地址必须是无内嵌凭据、查询或片段的 HTTP(S) URL")


def store():
    from PySide6.QtCore import QSettings

    return QSettings("SerialTelnetBridge", "串口 Telnet 桥接器")


def load_endpoints(settings=None):
    settings = settings if settings is not None else store()
    result = []
    for index in range(2):
        prefix = f"transfer/dav{index}/"
        url = settings.value(prefix + "url", "", type=str).strip()
        if url:
            endpoint = DavEndpoint(
                url.rstrip("/"), settings.value(prefix + "username", "", type=str),
                settings.value(prefix + "password", "", type=str),
            )
            endpoint.validate()
            result.append(endpoint)
    return result


def save_endpoints(endpoints, settings=None):
    from PySide6.QtCore import QSettings

    if len(endpoints) > 2:
        raise ValueError("最多配置两个 WebDAV 服务")
    for endpoint in endpoints:
        endpoint.validate()
    settings = settings if settings is not None else store()
    for index in range(2):
        prefix = f"transfer/dav{index}/"
        endpoint = endpoints[index] if index < len(endpoints) else DavEndpoint("")
        for name in ("url", "username", "password"):
            settings.setValue(prefix + name, getattr(endpoint, name))
    settings.sync()
    if settings.status() != QSettings.Status.NoError:
        raise OSError("文件传输配置保存失败")


def transfer_directory():
    from pathlib import Path

    from PySide6.QtCore import QStandardPaths

    base = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.GenericDataLocation)
    path = Path(base) / "SerialTelnetBridge" / "transfers"
    path.mkdir(parents=True, exist_ok=True)
    return path
