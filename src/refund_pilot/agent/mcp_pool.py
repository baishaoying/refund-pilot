"""MCP Streamable HTTP 常驻会话池（消除每次工具调用重复 initialize 握手开销）。

对比无状态 MultiServerMCPClient.get_tools()：
- 无状态模式每次工具调用都要新建 HTTP 会话：initialize → notifications/initialized → GET SSE 流 → tools/call
  共 4~5 次本地 HTTP 往返；实测单次热调用约 50ms。
- 本会话池预建 K 个常驻会话，稳态每次工具调用只需 1 个 POST（实测热调用延迟下降一半左右）。

关键架构设计（为什么用“每槽位专属常驻 worker 任务”）：
anyio / MCP 的 Streamable HTTP 上下文底层持有 anyio task group cancel scope，其 __aenter__ 与 __aexit__
必须在**同一个 asyncio Task** 内执行，跨任务退出会报 RuntimeError: Attempted to exit cancel scope in a
different task。因此每个槽位由一个常驻 _SlotWorker 协程独占会话的完整生命周期（打开、收发、关闭、重连），
业务协程只通过命令队列投递 (name, args, reply_future) 并 await 自己的结果：

1. 会话复用：同一槽位的会话常驻内存，槽位间并行、槽位内由队列天然串行，无需额外加锁；
2. 断线自愈：连接失效异常自动重试 1 次（请求排入队列，等新会话握手完成后自动执行）；
3. 超时安全：外层业务超时只取消调用方等待的 reply_future，不会取消流上的协程导致协议错位；
   单次调用若超过池级硬超时则由 worker 在同任务内安全轮换新会话；
4. 崩溃协同：MCP 子进程被守护任务重启后调用 reconnect_all() 主动刷新全部槽位，挂起 HITL 恢复无需重建图。
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from contextlib import suppress
from typing import Any

from anyio import BrokenResourceError, ClosedResourceError, EndOfStream
from httpx import TransportError
from langchain_core.tools import BaseTool
from langchain_mcp_adapters.tools import load_mcp_tools
from mcp.shared.exceptions import McpError
from pydantic import Field

logger = logging.getLogger(__name__)

_TRANSPORT_EXC_TYPES = (BrokenResourceError, ClosedResourceError, EndOfStream, TransportError, ConnectionError)


def _flatten_exceptions(exc: BaseException) -> list[BaseException]:
    out: list[BaseException] = [exc]
    sub = getattr(exc, "exceptions", None)  # BaseExceptionGroup / anyio.ExceptionGroup
    if sub:
        for e in sub:
            out.extend(_flatten_exceptions(e))
    cause = exc.__cause__
    if cause is not None and cause is not exc:
        out.extend(_flatten_exceptions(cause))
    ctx = exc.__context__
    if ctx is not None and ctx is not exc and ctx is not cause:
        out.extend(_flatten_exceptions(ctx))
    return out


def is_session_transport_error(exc: BaseException) -> bool:
    """判断异常是否属于“会话/传输层断开”，而非工具业务返回错误。"""
    for e in _flatten_exceptions(exc):
        if isinstance(e, _TRANSPORT_EXC_TYPES):
            return True
        if isinstance(e, McpError):
            msg = str(e).lower()
            if any(k in msg for k in ("session", "closed", "404", "invalid", "terminated")):
                return True
        if isinstance(e, RuntimeError):
            msg = str(e).lower()
            if any(k in msg for k in ("client session", "session is closed", "closed resource", "stream is closed")):
                return True
    return False


def _complete_future(fut: asyncio.Future | None, result: Any = None, exc: BaseException | None = None) -> None:
    if fut is None or fut.done():
        return
    if exc is not None:
        fut.set_exception(exc)
    else:
        fut.set_result(result)


class _SlotWorker:
    """独占一个常驻 MCP 会话的独立协程任务（同任务完成 __aenter__ / __aexit__ / 重连）。"""

    def __init__(self, owner: MCPSessionPool, index: int) -> None:
        self.owner = owner
        self.index = index
        self.queue: asyncio.Queue[tuple[str, Any, asyncio.Future | None]] = asyncio.Queue(maxsize=256)
        self.task: asyncio.Task | None = None
        self.ready = False
        self.sessions_opened = 0
        self._ready_waiters: list[asyncio.Future] = []
        self._stop_requested = False

    def start(self) -> None:
        self.task = asyncio.create_task(self._run(), name=f"mcp-slot-worker-{self.index}")

    def _wake_ready_waiters(self) -> None:
        waiters, self._ready_waiters = self._ready_waiters, []
        for fut in waiters:
            _complete_future(fut, result=True)

    async def wait_next_session_ready(self, timeout: float) -> None:
        fut = asyncio.get_running_loop().create_future()
        self._ready_waiters.append(fut)
        try:
            await asyncio.wait_for(fut, timeout=timeout)
        except BaseException:
            with suppress(Exception):
                self._ready_waiters.remove(fut)
            raise

    async def _run(self) -> None:
        backoff = 0.3
        try:
            while not self.owner._closed and not self._stop_requested:
                session_broken = False
                try:
                    async with self.owner.client.session(self.owner.server_name) as session:
                        tools_list = await asyncio.wait_for(
                            load_mcp_tools(session, server_name=self.owner.server_name),
                            timeout=self.owner.connect_timeout,
                        )
                        tmap = {t.name: t for t in tools_list}
                        self.owner._prototype_tools = tools_list
                        self.sessions_opened += 1
                        self.ready = True
                        backoff = 0.3
                        self._wake_ready_waiters()

                        while not self.owner._closed and not self._stop_requested and not session_broken:
                            cmd, payload, fut = await self.queue.get()
                            if cmd == "close":
                                _complete_future(fut, result=True)
                                self._stop_requested = True
                                session_broken = True
                                break
                            if cmd == "reconnect":
                                if fut is not None:
                                    self._ready_waiters.append(fut)
                                self.owner.reconnect_count += 1
                                session_broken = True
                                break
                            if cmd == "call":
                                try:
                                    tool_fn = tmap.get(payload["name"])
                                    if tool_fn is None:
                                        raise KeyError(f"工具 {payload['name']} 未在 MCP 服务中注册")
                                    res = await asyncio.wait_for(
                                        tool_fn.ainvoke(payload["args"]), timeout=self.owner.call_timeout
                                    )
                                    _complete_future(fut, result=res)
                                except asyncio.CancelledError:
                                    raise
                                except Exception as e:
                                    _complete_future(fut, exc=e)
                                    if is_session_transport_error(e) or isinstance(e, TimeoutError):
                                        if is_session_transport_error(e):
                                            self.owner.reconnect_count += 1
                                        session_broken = True
                                        break
                    # 内层循环结束 → 在此 worker 任务内正常退出 async with
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    # __aenter__ 失败或 __aexit__ 报告了传输层已断开错误：捕获后在同任务内进入下一轮重建
                    logger.debug("MCP 槽位 %d 会话周期重连中：%s", self.index, type(e).__name__)
                finally:
                    self.ready = False

                if self._stop_requested or self.owner._closed:
                    break
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 5.0)
        finally:
            self.ready = False
            closed_exc = RuntimeError("MCP 常驻会话池已关闭")
            for fut in self._ready_waiters:
                _complete_future(fut, exc=closed_exc)
            self._ready_waiters.clear()
            while True:
                try:
                    _, _, fut = self.queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                _complete_future(fut, exc=closed_exc)

    async def aclose(self, grace_timeout: float = 3.0) -> None:
        self._stop_requested = True
        if self.task is None:
            return
        with suppress(asyncio.QueueFull):
            self.queue.put_nowait(("close", None, None))
        try:
            await asyncio.wait_for(asyncio.shield(self.task), timeout=grace_timeout)
        except Exception:
            self.task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(self.task, timeout=3.0)

    def is_running(self) -> bool:
        return self.task is not None and not self.task.done()


class _PooledMCPTool(BaseTool):
    """对外暴露给 LangGraph / bind_tools 的逻辑工具：schema 固定，调用路由到会话池。"""

    model_config = {"arbitrary_types_allowed": True}

    pool: Any = Field(default=None, exclude=True)
    tool_key: str = ""

    def _run(self, **kwargs: Any) -> Any:
        raise NotImplementedError("MCP 常驻会话工具仅支持异步调用（ainvoke）")

    async def _arun(self, **kwargs: Any) -> Any:
        return await self.pool.call_tool(self.tool_key, kwargs)


class MCPSessionPool:
    def __init__(
        self,
        client: Any,
        server_name: str = "refund",
        pool_size: int = 4,
        connect_timeout: float = 10.0,
        call_timeout: float = 25.0,
    ) -> None:
        self.client = client
        self.server_name = server_name
        self.pool_size = max(1, min(16, int(pool_size)))
        self.connect_timeout = max(2.0, float(connect_timeout))
        self.call_timeout = max(5.0, float(call_timeout))
        self.workers: list[_SlotWorker] = [_SlotWorker(self, i) for i in range(self.pool_size)]
        self._rr = 0
        self._closed = False
        self.reconnect_count = 0
        self._prototype_tools: list[BaseTool] = []

    def build_tools(self) -> list[BaseTool]:
        """按已加载的原型工具构造固定 schema 的池化工具，确保模型看到的工具定义完全一致。"""
        return [
            _PooledMCPTool(
                pool=self,
                tool_key=proto.name,
                name=proto.name,
                description=proto.description or "",
                args_schema=proto.args_schema,
            )
            for proto in self._prototype_tools
        ]

    async def start(self) -> list[BaseTool]:
        """预建立全部常驻会话并返回给 LangGraph 使用的逻辑工具列表。"""
        self._closed = False
        for w in self.workers:
            w.start()
        results = await asyncio.gather(
            *(w.wait_next_session_ready(timeout=self.connect_timeout * 1.5) for w in self.workers),
            return_exceptions=True,
        )
        if not self._prototype_tools:
            first_exc = next((r for r in results if isinstance(r, BaseException)), None)
            raise RuntimeError(f"MCP 常驻会话池初始化失败：{first_exc}")
        return self.build_tools()

    def _pick_worker(self) -> _SlotWorker:
        """优先派发队列最短的槽位（平局轮询），自动均衡负载。"""
        min_q = min(w.queue.qsize() for w in self.workers)
        candidates = [w for w in self.workers if w.queue.qsize() == min_q]
        chosen = candidates[self._rr % len(candidates)]
        self._rr += 1
        return chosen

    async def _submit_once(self, name: str, args: dict[str, Any], worker: _SlotWorker | None = None) -> Any:
        w = worker or self._pick_worker()
        fut = asyncio.get_running_loop().create_future()
        try:
            w.queue.put_nowait(("call", {"name": name, "args": args}, fut))
        except asyncio.QueueFull as e:
            raise RuntimeError("MCP 会话池请求队列已满，请稍后重试") from e
        try:
            return await fut
        finally:
            # 外层超时取消时仅取消未来结果句柄，不影响 worker 内部正在执行的会话流
            if not fut.done():
                fut.cancel()

    async def call_tool(self, name: str, arguments: Mapping[str, Any]) -> Any:
        if self._closed:
            raise RuntimeError("MCP 会话池已关闭")
        args = dict(arguments)
        # 关键：断线重试必须固定在“同一个槽位 worker”的队列上！
        # 因为该槽位队列只在新会话握手成功后才开始消费，若重试时负载均衡换到另一槽位，会再次打到尚未重连的旧会话上
        # 导致连续报 Session terminated。写工具（如 execute_refund）本身具备幂等键保护，传输断连重试不会重复打款。
        w = self._pick_worker()
        max_attempts = 3  # 首次执行 + 最多 2 次同槽位断线重试
        for attempt in range(max_attempts):
            try:
                return await self._submit_once(name, args, worker=w)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if not is_session_transport_error(e) or self._closed or attempt == max_attempts - 1:
                    raise
                logger.warning(
                    "MCP 槽位 %d 工具 %s 遇到会话断连（%s），在该槽位重连后的新会话上重试（第 %d/%d 次）",
                    w.index, name, type(e).__name__, attempt + 1, max_attempts - 1,
                )
                await asyncio.sleep(0.2 * (attempt + 1))
        raise RuntimeError("unreachable")

    async def reconnect_all(self) -> None:
        """MCP 子进程重启后主动刷新全部常驻槽位（等待新会话真正握手成功）。"""
        if self._closed:
            return

        async def _one(w: _SlotWorker) -> None:
            fut = asyncio.get_running_loop().create_future()
            try:
                w.queue.put_nowait(("reconnect", None, fut))
                await asyncio.wait_for(fut, timeout=self.connect_timeout * 2 + 5.0)
            except Exception:
                pass

        with suppress(Exception):
            await asyncio.gather(*(_one(w) for w in self.workers))

    async def aclose(self) -> None:
        self._closed = True
        with suppress(Exception):
            await asyncio.gather(*(w.aclose() for w in self.workers), return_exceptions=True)
