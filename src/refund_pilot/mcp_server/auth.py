"""MCP Streamable HTTP 通道的 Bearer Token 鉴权中间件（纯 ASGI 实现，零额外依赖）。

背景：
MCP HTTP 模式监听在 127.0.0.1 本机回环端口上。虽然外网无法直连，但同一台机器上的其他进程
（例如用户误运行的恶意脚本、其他容器/低权限应用）只要能猜到或扫到端口，就可以直接调用
`execute_refund` 等高危写工具。

防护：
- 主进程 `AgentService` 每次启动用 `secrets.token_urlsafe(32)` 生成一次性随机 Token；
- 通过子进程环境变量 `MCP_AUTH_TOKEN` 传给 MCP 子进程（不走命令行参数，避免 `ps` 泄露）；
- 主进程通过 MCP 连接配置 `headers={"Authorization": "Bearer ..."}` 携带 Token 访问；
- 本中间件对所有非本 Token 的 HTTP 请求直接返回 401，使用 `hmac.compare_digest` 常量时间比较防时序侧信道。
"""
from __future__ import annotations

import hmac
import json
from typing import Any

_UNAUTHORIZED_BODY = json.dumps(
    {"ok": False, "error_code": "MCP_UNAUTHORIZED", "message": "Missing or invalid MCP Bearer token."},
    ensure_ascii=False,
).encode("utf-8")


class McpBearerAuthMiddleware:
    """纯 ASGI 中间件：校验 Authorization: Bearer <token>。token 为空时不启用拦截（仅独立手动调试场景）。"""

    def __init__(self, app: Any, token: str = "") -> None:
        self.app = app
        self.token = (token or "").strip()

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or not self.token:
            await self.app(scope, receive, send)
            return

        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }
        auth_value = headers.get("authorization", "").strip()
        expected = f"Bearer {self.token}"
        if not hmac.compare_digest(auth_value.encode("utf-8"), expected.encode("utf-8")):
            await send({
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json; charset=utf-8"),
                    (b"content-length", str(len(_UNAUTHORIZED_BODY)).encode("ascii")),
                    (b"www-authenticate", b"Bearer"),
                ],
            })
            await send({"type": "http.response.body", "body": _UNAUTHORIZED_BODY})
            return

        await self.app(scope, receive, send)
