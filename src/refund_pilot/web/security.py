"""Web 演示台安全中间件：可选访问令牌鉴权 + 单 IP 滑动窗口防刷限流（纯 ASGI，零额外依赖）。

适用场景：
- 本地默认（不设 WEB_DEMO_TOKEN 且限流默认 20 次/分）：零配置直接打开浏览器即可演示；
- 公网演示（部署云服务器 / Spaces 给面试官发链接）：设置 WEB_DEMO_TOKEN 后，
  除 `/api/health` 外的 `/api/*` 接口必须携带 `X-Demo-Token` 或 `Authorization: Bearer`；
  聊天接口按 IP 限流，防止脚本恶意刷接口消耗 LLM API 额度或频繁重置演示数据。
"""
from __future__ import annotations

import hmac
import json
import threading
import time
from collections import defaultdict, deque
from typing import Any

_EXEMPT_PREFIXES = ("/api/health",)


def _json_response(status: int, payload: dict[str, Any], extra_headers: list[tuple[bytes, bytes]] | None = None) -> tuple[int, list[tuple[bytes, bytes]], bytes]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = [
        (b"content-type", b"application/json; charset=utf-8"),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    return status, headers, body


class SlidingWindowLimiter:
    """线程安全的内存滑动窗口限流器（按桶名 + 客户端标识隔离计数，自动清理空闲键防内存膨胀）。"""

    def __init__(self, window_seconds: float = 60.0, clock: Any = None) -> None:
        self.window = float(window_seconds)
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()
        self._clock = clock or time.monotonic

    def allow(self, key: str, limit: int) -> bool:
        if limit <= 0:
            return True
        now = self._clock()
        cutoff = now - self.window
        with self._lock:
            q = self._hits[key]
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= limit:
                return False
            q.append(now)
            # 防海量随机源 IP 导致字典无限增长：超过阈值时顺带清理已过期空闲队列
            if len(self._hits) > 10000:
                for k in [k for k, v in self._hits.items() if not v or v[-1] <= cutoff]:
                    self._hits.pop(k, None)
            return True


class WebSecurityMiddleware:
    """统一处理 Web API 的可选令牌校验与写接口限流。非 `/api/` 路径与 `/api/health` 直接放行。"""

    def __init__(
        self,
        app: Any,
        token: str = "",
        chat_rate_limit: int = 20,
        mutating_rate_limit: int | None = None,
        limiter: SlidingWindowLimiter | None = None,
    ) -> None:
        self.app = app
        self.token = (token or "").strip()
        self.chat_rate_limit = int(chat_rate_limit)
        self.mutating_rate_limit = int(mutating_rate_limit) if mutating_rate_limit is not None else max(int(chat_rate_limit) * 3, 30)
        self.limiter = limiter or SlidingWindowLimiter(window_seconds=60.0)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        path: str = scope.get("path", "")
        if scope.get("type") != "http" or not path.startswith("/api/") or path.startswith(_EXEMPT_PREFIXES):
            await self.app(scope, receive, send)
            return

        if self.token:
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
            provided = headers.get("x-demo-token", "").strip()
            if not provided:
                auth = headers.get("authorization", "").strip()
                if auth.lower().startswith("bearer "):
                    provided = auth[7:].strip()
            if not provided or not hmac.compare_digest(provided.encode("utf-8"), self.token.encode("utf-8")):
                status, hdrs, body = _json_response(401, {
                    "ok": False, "error_code": "WEB_DEMO_UNAUTHORIZED",
                    "message": "需要有效的演示访问令牌：请在页面右上角输入访问令牌后重试。",
                })
                await send({"type": "http.response.start", "status": status, "headers": hdrs})
                await send({"type": "http.response.body", "body": body})
                return

        client_ip = (scope.get("client") or ("unknown", 0))[0]
        method = str(scope.get("method", "GET")).upper()
        if path == "/api/chat/stream" and self.chat_rate_limit > 0:
            allowed = self.limiter.allow(f"chat:{client_ip}", self.chat_rate_limit)
            limit_desc = f"每分钟最多发起 {self.chat_rate_limit} 次对话"
        elif method != "GET" and self.mutating_rate_limit > 0:
            allowed = self.limiter.allow(f"write:{client_ip}", self.mutating_rate_limit)
            limit_desc = f"每分钟最多执行 {self.mutating_rate_limit} 次写操作"
        else:
            allowed, limit_desc = True, ""

        if not allowed:
            status, hdrs, body = _json_response(
                429,
                {"ok": False, "error_code": "RATE_LIMITED", "message": f"请求过于频繁（{limit_desc}），请稍后再试。"},
                extra_headers=[(b"retry-after", b"30")],
            )
            await send({"type": "http.response.start", "status": status, "headers": hdrs})
            await send({"type": "http.response.body", "body": body})
            return

        await self.app(scope, receive, send)
