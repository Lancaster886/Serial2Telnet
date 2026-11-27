"""Persistable application-wide MCP configuration."""

import ipaddress
import re
from dataclasses import dataclass, field


@dataclass(frozen=True)
class McpConfig:
    host: str = "127.0.0.1"
    port: int = 8765
    auth_enabled: bool = False
    token: str = field(default="", repr=False)
    auto_start: bool = True

    def validate(self) -> None:
        try:
            ipaddress.IPv4Address(self.host)
        except ValueError as error:
            raise ValueError("监听地址请输入 IPv4 地址，例如 127.0.0.1 或 0.0.0.0。") from error
        if not 1 <= self.port <= 65535:
            raise ValueError("端口必须在 1–65535 之间。")
        if self.auth_enabled and not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", self.token):
            raise ValueError("启用认证时请输入有效 Token（字母、数字或 . _ ~ + / - =）。")
