"""AgentService：连接 MCP 工具层、LangGraph 状态机与外部接入渠道（飞书 / CLI / 评测脚本）。

负责：
1. 生命周期管理：自动拉起/关闭常驻 Streamable HTTP MCP Server 子进程，管理 AsyncSqliteSaver 连接；
2. 会话隔离与并发串行化：按 session_id 加 asyncio.Lock，防止同一用户并发请求导致状态竞争；
3. 审批权限校验（RBAC）：只有 SUPERVISOR_OPEN_IDS 白名单中的 approver_id 能批准/拒绝退款；
4. 审批幂等：对已处理/不存在的审批重复点击直接忽略，绝不重复 resume；
5. Trace 审计：全部工具调用、审批请求、放行/拒绝决策写入本地 JSONL 审计日志。
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from typing import Any

import httpx
from langchain_core.messages import AIMessage, HumanMessage
from langchain_mcp_adapters.client import MultiServerMCPClient
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.types import Command

from refund_pilot.agent.checkpoint_gc import init_checkpoint_db_pragmas, prune_checkpoints_sync
from refund_pilot.agent.graph import build_agent_graph, extract_text
from refund_pilot.agent.llm import OfflineScriptedChatModel, build_llm
from refund_pilot.agent.mcp_pool import MCPSessionPool
from refund_pilot.agent.trace_log import AsyncTraceWriter
from refund_pilot.config import ROOT_DIR, Settings, get_settings
from refund_pilot.repository.feishu_bitable import BitableMirror
from refund_pilot.repository.sqlite_repo import SQLiteRepository

logger = logging.getLogger(__name__)

EventCallback = Callable[[dict[str, Any]], Awaitable[None] | None]


def _loopback_httpx_client_factory(
    headers: dict[str, str] | None = None,
    timeout: httpx.Timeout | None = None,
    auth: httpx.Auth | None = None,
) -> httpx.AsyncClient:
    """本机 MCP 回环 HTTP 客户端：强制 trust_env=False，防止用户开启系统代理/VPN 时 127.0.0.1 流量被错误转发到代理。"""
    return httpx.AsyncClient(
        headers=headers,
        timeout=timeout or httpx.Timeout(30.0, read=300.0),
        auth=auth,
        trust_env=False,
        follow_redirects=False,
    )


@dataclass
class AgentTurnResult:
    status: str                                # completed / waiting_approval / rejected_unauthorized / already_processed / info
    reply: str = ""                            # 面向顾客（或主管）的自然语言回复
    approvals: list[dict[str, Any]] = field(default_factory=list)  # 当前挂起的审批详情列表
    events: list[dict[str, Any]] = field(default_factory=list)
    total_tokens: int = 0
    elapsed_ms: float = 0.0


class AgentService:
    def __init__(
        self,
        settings: Settings | None = None,
        use_mock_llm: bool = False,
        mcp_transport: str = "http",          # http（默认，常驻子进程快）/ stdio（按需子进程）
        mcp_port: int | None = None,
        trace_enabled: bool = True,
        model_override: Any = None,           # 测试专用：注入自定义 BaseChatModel 验证特定工具调用序列
        mcp_pool_size: int | None = None,     # HTTP 模式常驻 MCP 会话池大小（默认取 Settings.mcp_session_pool_size）
    ):
        self.s = settings or get_settings()
        self.s.ensure_dirs()
        self._model_override = model_override
        self.mcp_pool_size = max(1, min(16, int(mcp_pool_size if mcp_pool_size is not None else self.s.mcp_session_pool_size)))
        # 每次服务启动生成一次性随机 MCP 访问令牌（不落盘、不进命令行参数、不写日志）
        self._mcp_auth_token = secrets.token_urlsafe(32)
        self.use_mock_llm = use_mock_llm
        self.mcp_transport = mcp_transport
        self.mcp_port = mcp_port or self._find_free_port(18765)
        self.trace_enabled = trace_enabled

        from refund_pilot.repository.sqlite_repo import seed_builtin_demo_orders
        self.repo: SQLiteRepository = SQLiteRepository(self.s.sqlite_path)
        if self.repo.count_orders() == 0:
            seed_builtin_demo_orders(self.repo)
        self.bitable_mirror = BitableMirror(self.s)
        self._mcp_proc: subprocess.Popen | None = None
        self._mcp_log_handler: RotatingFileHandler | None = None
        self._mcp_log_lock = threading.Lock()
        self._mcp_log_threads: list[threading.Thread] = []
        self._mcp_log_file = os.path.join(os.path.dirname(self.s.sqlite_path), "mcp_server.log")
        self._mcp_shared_env: dict[str, str] = {}
        self._mcp_pool: MCPSessionPool | None = None
        self._mcp_supervisor_task: asyncio.Task | None = None
        self._checkpoint_gc_task: asyncio.Task | None = None
        self._active_thread_ids: set[str] = set()
        self._trace_writer: AsyncTraceWriter | None = None
        self._trace_writer_lock = threading.Lock()
        self._closing = False
        self._mcp_restart_count = 0
        self._checkpointer_cm: Any = None
        self.checkpointer: AsyncSqliteSaver | None = None
        self.graph: Any = None
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._session_lock_refs: dict[str, int] = {}
        self._locks_guard = asyncio.Lock()

    @staticmethod
    def _find_free_port(preferred: int) -> int:
        for port in range(preferred, preferred + 50):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                try:
                    sock.bind(("127.0.0.1", port))
                    return port
                except OSError:
                    continue
        return preferred

    async def __aenter__(self) -> AgentService:
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    def _ensure_mcp_log_handler(self) -> RotatingFileHandler:
        with self._mcp_log_lock:
            if self._mcp_log_handler is None:
                handler = RotatingFileHandler(
                    self._mcp_log_file,
                    maxBytes=max(64 * 1024, int(self.s.mcp_log_max_bytes)),
                    backupCount=max(1, int(self.s.mcp_log_backup_count)),
                    encoding="utf-8",
                )
                handler.setFormatter(logging.Formatter("%(message)s"))
                self._mcp_log_handler = handler
            return self._mcp_log_handler

    def _pump_mcp_pipe(self, pipe: Any) -> None:
        """后台线程持续排空子进程 stdout/stderr 管道（防 PIPE 缓冲写满导致子进程卡死），写入轮转日志。"""
        if pipe is None:
            return
        try:
            for line in pipe:
                msg = line.rstrip("\r\n")
                if not msg:
                    continue
                with self._mcp_log_lock:
                    handler = self._mcp_log_handler
                    if handler is not None:
                        handler.handle(logging.LogRecord("refund_mcp_server", logging.INFO, self._mcp_log_file, 0, msg, None, None))
        except Exception:
            pass
        finally:
            with suppress(Exception):
                pipe.close()

    def _spawn_mcp_subprocess(self) -> None:
        """拉起 HTTP 模式 MCP 子进程（启动与崩溃自愈共用同一端口与随机令牌）。

        stdout/stderr 经 PIPE 由父进程后台泵线程写入 RotatingFileHandler：即使单个子进程长期运行，
        日志也能在运行途中安全轮转（Windows 下无法直接重命名仍被子进程句柄占用的文件，故采用 PIPE 泵方案）。
        """
        self._ensure_mcp_log_handler()
        env = dict(os.environ, **self._mcp_shared_env)
        proc = subprocess.Popen(
            [
                sys.executable, "-m", "refund_pilot.mcp_server.server",
                "--transport", "http", "--host", "127.0.0.1", "--port", str(self.mcp_port),
            ],
            cwd=str(ROOT_DIR),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=1,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self._mcp_proc = proc
        t = threading.Thread(target=self._pump_mcp_pipe, args=(proc.stdout,), name=f"mcp-log-pump-{proc.pid}", daemon=True)
        self._mcp_log_threads = [x for x in self._mcp_log_threads if x.is_alive()]
        self._mcp_log_threads.append(t)
        t.start()

    def _http_conn_cfg(self) -> dict[str, Any]:
        return {
            "refund": {
                "transport": "http",
                "url": f"http://127.0.0.1:{self.mcp_port}/mcp",
                "headers": {"Authorization": f"Bearer {self._mcp_auth_token}"},
                "httpx_client_factory": _loopback_httpx_client_factory,
                "terminate_on_close": False,
            }
        }

    async def _wait_mcp_ready(self, attempts: int = 20) -> bool:
        """通过真实 MCP 握手（initialize + tools/list）确认子进程协议就绪，而非只看 TCP 端口可连。

        避免子进程端口刚进入监听 backlog 但 FastMCP 尚未就绪时被误判健康的就绪竞态。
        """
        client = MultiServerMCPClient(self._http_conn_cfg())
        for _ in range(attempts):
            if self._mcp_proc is None or self._mcp_proc.poll() is not None:
                return False
            try:
                tools = await asyncio.wait_for(client.get_tools(), timeout=2.5)
                if tools:
                    return True
            except Exception:
                pass
            await asyncio.sleep(0.3)
        return False

    async def is_mcp_alive(self) -> bool:
        """检查 MCP 工具服务真实可用性：HTTP 模式要求子进程存活且端口可连接（供 /api/health 与容器探针使用）。"""
        if self.graph is None:
            return False
        if self.mcp_transport != "http":
            return True
        proc = self._mcp_proc
        if proc is None or proc.poll() is not None:
            return False
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", self.mcp_port), timeout=0.8)
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()
            return True
        except (OSError, TimeoutError):
            return False

    async def _mcp_supervise_loop(self) -> None:
        """后台守护 MCP 子进程：异常退出时指数退避自动拉起（1s→2s→4s…上限 30s，稳定 60s 后重置退避）。

        重启保持同端口与同随机令牌，LangGraph 与 Checkpointer 无需重建；拉起就绪后主动调用
        常驻会话池 reconnect_all() 刷新槽位会话，挂起中的审批 interrupt 恢复时即可直接使用新会话。
        """
        backoff = 1.0
        last_healthy = time.monotonic()
        while not self._closing:
            await asyncio.sleep(1.0)
            if self._closing or self.mcp_transport != "http":
                continue
            proc = self._mcp_proc
            if proc is not None and proc.poll() is None:
                if time.monotonic() - last_healthy > 60.0:
                    backoff = 1.0
                continue
            code = proc.poll() if proc is not None else None
            logger.warning("检测到 MCP 工具子进程退出（exit=%s），%.1fs 后自动重启...", code, backoff)
            self._log_event({"type": "mcp_process_exited", "timestamp": self._ts(), "exit_code": code})
            await asyncio.sleep(backoff)
            if self._closing:
                break
            backoff = min(backoff * 2, 30.0)
            try:
                self._spawn_mcp_subprocess()
                self._mcp_restart_count += 1
                if not await self._wait_mcp_ready():
                    raise RuntimeError(f"重启后 MCP 握手未就绪：{self._read_mcp_log_tail(8)}")
                last_healthy = time.monotonic()
                if self._mcp_pool is not None:
                    with suppress(Exception):
                        await asyncio.wait_for(self._mcp_pool.reconnect_all(), timeout=20.0)
                logger.info("MCP 工具子进程自动重启成功（pid=%s，第 %d 次重启），挂起审批状态不受影响", self._mcp_proc.pid, self._mcp_restart_count)
                self._log_event({
                    "type": "mcp_process_restarted", "timestamp": self._ts(),
                    "pid": self._mcp_proc.pid, "restart_count": self._mcp_restart_count,
                })
            except Exception as e:
                logger.error("MCP 工具子进程自动重启失败（将继续退避重试）：%s", e)

    async def start(self) -> None:
        self._closing = False
        if self.graph is not None:
            return

        # 1. 准备 MCP 连接（默认常驻 HTTP 子进程）
        # 关键：Settings 从 .env 读取后未必存在于 os.environ，必须显式把生效配置注入子进程，
        # 确保主进程预检与 MCP 子进程执行访问同一个数据库文件与同一套阈值。
        # 源码布局时把 src 加入子进程 PYTHONPATH；装进 site-packages 时依赖正常包导入
        src_dir = ROOT_DIR / "src"
        child_pythonpath = (
            str(src_dir) + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else "")
            if (src_dir / "refund_pilot").is_dir() else os.environ.get("PYTHONPATH", "")
        )
        shared_env = {
            "PYTHONPATH": child_pythonpath,
            "PYTHONIOENCODING": "utf-8",
            "SQLITE_PATH": self.s.sqlite_path,
            "POLICY_FILE_PATH": self.s.policy_file_path,
            "AUTO_APPROVE_LIMIT": str(self.s.auto_approve_limit),
            # 显式下发主管白名单与随机访问令牌，保证 MCP 子进程在工具边界独立执行 RBAC 与通道鉴权
            "SUPERVISOR_OPEN_IDS": self.s.supervisor_open_ids,
            "MCP_AUTH_TOKEN": self._mcp_auth_token,
            "LLM_API_KEY": self.s.llm_api_key,
            "EMBEDDING_API_KEY": self.s.embedding_api_key,
            "EMBEDDING_BASE_URL": self.s.embedding_base_url,
            "EMBEDDING_MODEL": self.s.embedding_model,
            "RERANK_API_KEY": self.s.rerank_api_key,
        }
        self._mcp_shared_env = shared_env
        if self.mcp_transport == "http":
            self._spawn_mcp_subprocess()
            port_ready = await self._wait_mcp_ready()
            if not port_ready:
                tail = self._read_mcp_log_tail()
                await self.close()
                raise RuntimeError(
                    f"MCP 工具服务启动超时或提前退出（端口 {self.mcp_port}）。\n"
                    f"最近日志：\n{tail}\n（完整日志见 {self._mcp_log_file}）"
                )
            conn_cfg = self._http_conn_cfg()
        else:
            env = dict(os.environ, **shared_env)
            conn_cfg = {
                "refund": {
                    "transport": "stdio",
                    "command": sys.executable,
                    "args": ["-m", "refund_pilot.mcp_server.server"],
                    "env": env,
                    "cwd": str(ROOT_DIR),
                }
            }

        client = MultiServerMCPClient(conn_cfg)
        mcp_tools = None
        last_err: Exception | None = None
        if self.mcp_transport == "http":
            # HTTP 模式使用常驻会话池：消除每次工具调用重复握手，崩溃重启后由池自动重连
            pool = MCPSessionPool(client, server_name="refund", pool_size=self.mcp_pool_size)
            for _ in range(20):
                try:
                    mcp_tools = await pool.start()
                    if mcp_tools:
                        self._mcp_pool = pool
                        break
                    mcp_tools = None
                except Exception as e:
                    last_err = e
                    await pool.aclose()
                await asyncio.sleep(0.25)
        else:
            # stdio 会话绑定子进程管道，池化会派生多份重复子进程，因此保持按需无状态连接
            for _ in range(60):
                try:
                    mcp_tools = await client.get_tools()
                    break
                except Exception as e:
                    last_err = e
                    await asyncio.sleep(0.25)
        if mcp_tools is None:
            tail = self._read_mcp_log_tail()
            await self.close()
            raise RuntimeError(f"无法连接 MCP 工具服务：{last_err}\n最近子进程日志：\n{tail}")

        # 2. 打开异步 SQLite Checkpointer（启用 WAL 与增量自动回收，降低读写互斥与碎片）
        try:
            await asyncio.to_thread(init_checkpoint_db_pragmas, self.s.checkpoint_db_path)
        except Exception as e:
            logger.warning("Checkpoint 数据库 PRAGMA 预初始化未完成（将继续使用默认配置）：%s", e)
        self._checkpointer_cm = AsyncSqliteSaver.from_conn_string(self.s.checkpoint_db_path)
        self.checkpointer = await self._checkpointer_cm.__aenter__()
        for pragma in ("PRAGMA synchronous=NORMAL", "PRAGMA busy_timeout=30000"):
            with suppress(Exception):
                cur = await self.checkpointer.conn.execute(pragma)
                await cur.close()

        # 3. 构建 LLM 与图（未配置 API Key 时自动降级离线演示模型，保证零配置开箱体验）
        if self._model_override is not None:
            model = self._model_override
        else:
            if not self.use_mock_llm and not self.s.llm_api_key.strip():
                logger.warning(
                    "未检测到 LLM_API_KEY，已自动切换为内置离线演示模型（OfflineScriptedChatModel）运行完整业务闭环。"
                    "如需接入真实大模型，请在 .env 中配置 LLM_API_KEY 后重启服务。"
                )
                self.use_mock_llm = True
            model = OfflineScriptedChatModel() if self.use_mock_llm else build_llm(self.s)
        self.graph = build_agent_graph(
            model=model, mcp_tools=mcp_tools, checkpointer=self.checkpointer,
            settings=self.s, repo=self.repo, bitable_mirror=self.bitable_mirror,
        )
        if self.mcp_transport == "http" and self._mcp_supervisor_task is None:
            self._mcp_supervisor_task = asyncio.create_task(self._mcp_supervise_loop(), name="mcp-supervisor")
        if self.s.checkpoint_cleanup_enabled and self._checkpoint_gc_task is None:
            self._checkpoint_gc_task = asyncio.create_task(self._checkpoint_gc_loop(), name="checkpoint-gc")
        if self.trace_enabled:
            self._ensure_trace_writer()

    def _read_mcp_log_tail(self, lines: int = 20) -> str:
        try:
            with open(self._mcp_log_file, encoding="utf-8", errors="replace") as f:
                content = f.readlines()[-lines:]
            return "".join(content).strip() or "(日志为空)"
        except OSError:
            return "(无法读取日志文件)"

    async def _checkpoint_gc_loop(self) -> None:
        """后台定期清理超期 checkpoint（启动后先做一次存量清理，清理动作放到线程池执行）。"""
        interval = max(1.0, float(self.s.checkpoint_gc_interval_seconds))
        delay = min(15.0, max(0.5, interval / 10.0))
        while not self._closing:
            try:
                await asyncio.sleep(delay)
                delay = interval
                if self._closing:
                    break
                stats = await self.cleanup_checkpoints()
                if stats.get("deleted_checkpoints", 0) > 0:
                    logger.info(
                        "Checkpoint 空间治理：清理超期旧快照 %d 条、关联写入 %d 行",
                        stats["deleted_checkpoints"], stats["deleted_writes"],
                    )
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning("Checkpoint 定期清理失败（下一轮继续）：%s", e)

    async def cleanup_checkpoints(self) -> dict[str, int]:
        """立即执行一轮检查点保留窗口清理（线程池执行，绝不删挂起审批恢复所需的最新快照）。"""
        protected = set(self._active_thread_ids)
        return await asyncio.to_thread(
            prune_checkpoints_sync,
            self.s.checkpoint_db_path,
            self.s.checkpoint_retention_days,
            self.s.checkpoint_keep_last,
            protected,
        )

    async def close(self) -> None:
        self._closing = True
        for task_attr in ("_mcp_supervisor_task", "_checkpoint_gc_task"):
            task = getattr(self, task_attr)
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
                setattr(self, task_attr, None)
        with suppress(asyncio.CancelledError, Exception):
            await self.bitable_mirror.drain(timeout=3.0)
        # 先关闭常驻会话池（此时 MCP 子进程尚在，流可正常收尾），再关 checkpointer 与子进程
        # 注意必须同时 suppress CancelledError：否则池关闭异常会中断后续 MCP 子进程 terminate，产生孤儿进程
        if self._mcp_pool is not None:
            with suppress(asyncio.CancelledError, Exception):
                await self._mcp_pool.aclose()
            self._mcp_pool = None
        if self._checkpointer_cm is not None:
            with suppress(asyncio.CancelledError, Exception):
                await self._checkpointer_cm.__aexit__(None, None, None)
            self._checkpointer_cm = None
            self.checkpointer = None
        self.graph = None
        if self._mcp_proc is not None:
            try:
                self._mcp_proc.terminate()
                self._mcp_proc.wait(timeout=5)
            except Exception:
                with suppress(Exception):
                    self._mcp_proc.kill()
            self._mcp_proc = None
        # 子进程退出后管道 EOF，泵线程自然排空收尾，再关闭轮转日志句柄
        for t in self._mcp_log_threads:
            with suppress(Exception):
                t.join(timeout=2.0)
        self._mcp_log_threads.clear()
        with self._mcp_log_lock:
            if self._mcp_log_handler is not None:
                with suppress(Exception):
                    self._mcp_log_handler.close()
                self._mcp_log_handler = None
        with self._trace_writer_lock:
            writer = self._trace_writer
            self._trace_writer = None
        if writer is not None:
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.to_thread(writer.close, 3.0)

    @asynccontextmanager
    async def _session_guard(self, session_id: str) -> AsyncIterator[None]:
        """按会话串行化执行，并在无持有者、无等待者时自动回收锁对象，避免长期运行内存膨胀。"""
        async with self._locks_guard:
            lock = self._session_locks.get(session_id)
            if lock is None:
                lock = asyncio.Lock()
                self._session_locks[session_id] = lock
            self._session_lock_refs[session_id] = self._session_lock_refs.get(session_id, 0) + 1
        try:
            async with lock:
                # 兼容测试中通过 __new__ 裸构造的服务实例（未走 __init__）
                if not hasattr(self, "_active_thread_ids"):
                    self._active_thread_ids = set()
                self._active_thread_ids.add(session_id)
                try:
                    yield
                finally:
                    self._active_thread_ids.discard(session_id)
        finally:
            async with self._locks_guard:
                remaining = self._session_lock_refs.get(session_id, 1) - 1
                if remaining <= 0 and not lock.locked():
                    self._session_locks.pop(session_id, None)
                    self._session_lock_refs.pop(session_id, None)
                else:
                    self._session_lock_refs[session_id] = remaining

    @staticmethod
    def _cfg(session_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": session_id}}

    async def _get_interrupts(self, session_id: str) -> list[dict[str, Any]]:
        snap = await self.graph.aget_state(self._cfg(session_id))
        out: list[dict[str, Any]] = []
        for task in getattr(snap, "tasks", ()) or ():
            for intr in getattr(task, "interrupts", ()) or ():
                if isinstance(getattr(intr, "value", None), dict):
                    out.append(intr.value)
        return out

    def _ensure_trace_writer(self) -> AsyncTraceWriter | None:
        if not self.trace_enabled:
            return None
        with self._trace_writer_lock:
            if self._trace_writer is None or self._trace_writer._closed:
                self._trace_writer = AsyncTraceWriter(
                    self.s.trace_log_path,
                    max_bytes=self.s.trace_log_max_bytes,
                    backup_count=self.s.trace_log_backup_count,
                )
            return self._trace_writer

    def _log_event(self, event: dict[str, Any]) -> None:
        if not self.trace_enabled:
            return
        writer = self._ensure_trace_writer()
        if writer is not None:
            # 非阻塞内存队列投递：不在事件循环线程执行任何磁盘 open/write 系统调用
            writer.log(event)

    def _emit(self, cb: EventCallback | None, event: dict[str, Any]) -> None:
        self._log_event(event)
        if cb is not None:
            res = cb(event)
            if asyncio.iscoroutine(res):
                asyncio.create_task(res)

    def _resolve_customer_id(self, sid: str, user_id: str, explicit_customer_id: str | None) -> str:
        """解析当前会话生效的顾客身份：显式指定 > 会话已绑定 > user_id 本身即顾客编号 > 未绑定空串。"""
        if explicit_customer_id:
            cid = explicit_customer_id.strip().upper()
            self.repo.bind_session_customer(sid, cid)
            return cid
        bound = self.repo.get_session_customer(sid)
        if bound:
            return bound
        if user_id and self.repo.get_customer_orders(user_id):
            return user_id.strip().upper()
        return ""

    async def handle_user_message(
        self,
        user_id: str,
        text: str,
        session_id: str | None = None,
        customer_id: str | None = None,
        on_event: EventCallback | None = None,
    ) -> AgentTurnResult:
        if self.graph is None:
            raise RuntimeError("AgentService 尚未启动，请先 await start()")
        sid = session_id or f"sess_{user_id}"
        t0 = time.perf_counter()

        async with self._session_guard(sid):
            self._emit(on_event, {"type": "user_input", "timestamp": self._ts(), "session_id": sid, "user_id": user_id, "text": text})

            # 0. 身份绑定 / 解绑指令（确定性处理，不消耗 Token）
            stripped = text.strip()
            m_bind = re.match(r"^(?:绑定|切换身份|切换账号|登录)\s*[:：]?\s*(U\d{3,})$", stripped, re.IGNORECASE)
            if m_bind:
                cid_target = m_bind.group(1).upper()
                orders = self.repo.get_customer_orders(cid_target)
                if not orders:
                    reply = f"未找到顾客账号 {cid_target}。演示环境可绑定已有顾客（如 U001 林晓、U002 王浩、U003 张伟 等）。"
                else:
                    self.repo.bind_session_customer(sid, cid_target)
                    brief = "、".join(f"{o.order_id}（{o.item_title}，{o.status.value}）" for o in orders[:4])
                    reply = f"已成功绑定顾客身份：{orders[0].customer_name}（{cid_target}）。该账号名下共 {len(orders)} 笔订单：{brief}。现在可以为您查询或办理售后。"
                return AgentTurnResult(status="completed", reply=reply, elapsed_ms=round((time.perf_counter() - t0) * 1000, 1))
            if stripped in ("解绑", "退出登录"):
                self.repo.clear_session_binding(sid)
                return AgentTurnResult(status="completed", reply="已解除当前会话的顾客身份绑定。", elapsed_ms=round((time.perf_counter() - t0) * 1000, 1))

            cid = self._resolve_customer_id(sid, user_id, customer_id)

            existing_interrupts = await self._get_interrupts(sid)
            # 若当前会话正挂起等待审批：不允许直接另起新图执行，避免绕过审批或污染挂起状态
            if existing_interrupts:
                if "取消" in text or "撤销" in text:
                    result = await self._resume_unlocked(
                        sid, approved=False, approver_id=user_id or "requester",
                        comment="申请人主动撤销退款申请", cancelled=True, t0=t0, on_event=on_event,
                    )
                    result.reply = "已为您撤销当前待审批的退款申请。" + ("\n" + result.reply if result.reply else "")
                    return result
                amts = "、".join(f"{a.get('amount')}元(订单{a.get('order_id')})" for a in existing_interrupts)
                reply = f"您有一笔退款申请（{amts}）正在等待主管审批中，审批通过后系统会第一时间通知您。如需撤回申请，请回复“取消”。"
                ev = {"type": "final_reply", "timestamp": self._ts(), "session_id": sid, "status": "waiting_approval", "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1)}
                self._emit(on_event, ev)
                return AgentTurnResult(
                    status="waiting_approval", reply=reply, approvals=existing_interrupts,
                    events=[ev], elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                )

            prev_snap = await self.graph.aget_state(self._cfg(sid))
            prev_ev_count = len((prev_snap.values or {}).get("events", []) or [])
            prev_tokens = int((prev_snap.values or {}).get("total_tokens", 0) or 0)
            out = await self.graph.ainvoke(
                {
                    "messages": [HumanMessage(content=text)],
                    "session_id": sid,
                    "user_id": user_id,
                    "customer_id": cid,
                    "tool_step_count": 0,
                    "approved_tool_call_ids": [],
                    "approver_id": "system_auto",
                },
                config=self._cfg(sid),
            )
            # events 是累加 reducer，只取本轮新增部分用于返回与展示
            all_ev = list(out.get("events", []) or [])
            out["events"] = all_ev[prev_ev_count:]
            turn_tokens = max(0, int(out.get("total_tokens", 0) or 0) - prev_tokens)
            out["total_tokens"] = turn_tokens
            return await self._build_turn_result(sid, out, t0, on_event)

    async def _resume_unlocked(
        self, sid: str, approved: bool, approver_id: str, comment: str, cancelled: bool = False,
        t0: float = 0.0, on_event: EventCallback | None = None,
    ) -> AgentTurnResult:
        prev_snap = await self.graph.aget_state(self._cfg(sid))
        prev_ev_count = len((prev_snap.values or {}).get("events", []) or [])
        prev_tokens = int((prev_snap.values or {}).get("total_tokens", 0) or 0)
        out = await self.graph.ainvoke(
            Command(resume={"approved": approved, "approver_id": approver_id, "comment": comment, "cancelled": cancelled}),
            config=self._cfg(sid),
        )
        all_ev = list(out.get("events", []) or [])
        out["events"] = all_ev[prev_ev_count:]
        out["total_tokens"] = max(0, int(out.get("total_tokens", 0) or 0) - prev_tokens)
        return await self._build_turn_result(sid, out, t0, on_event)

    async def submit_approval(
        self,
        thread_id: str,
        approved: bool,
        approver_id: str,
        comment: str = "",
        on_event: EventCallback | None = None,
    ) -> AgentTurnResult:
        """主管审批入口（强制 RBAC 白名单 + 幂等检查）。thread_id 来自审批卡片回传的 value。"""
        if self.graph is None:
            raise RuntimeError("AgentService 尚未启动")
        t0 = time.perf_counter()
        sid = thread_id
        async with self._session_guard(sid):
            # 1. RBAC：审批人身份必须在主管白名单中
            if approver_id not in self.s.supervisor_id_set:
                ev = {"type": "unauthorized_approval", "timestamp": self._ts(), "thread_id": sid, "actor": approver_id}
                self._emit(on_event, ev)
                return AgentTurnResult(
                    status="rejected_unauthorized",
                    reply="抱歉，您没有该笔退款的审批权限（仅指定主管账号可操作）。本次点击已被系统拦截。",
                    events=[ev],
                    elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                )

            # 2. 幂等：检查是否仍有挂起的 interrupt（已处理过的点击直接忽略）
            interrupts = await self._get_interrupts(sid)
            if not interrupts:
                ev = {"type": "duplicate_approval_ignored", "timestamp": self._ts(), "thread_id": sid, "actor": approver_id}
                self._emit(on_event, ev)
                return AgentTurnResult(
                    status="already_processed",
                    reply="该审批单已被处理（或已失效），本次重复操作已被幂等机制忽略，不会重复退款。",
                    events=[ev],
                    elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                )

            self._emit(on_event, {
                "type": "approval_callback", "timestamp": self._ts(),
                "thread_id": sid, "approver_id": approver_id, "approved": approved,
            })
            return await self._resume_unlocked(sid, approved, approver_id, comment, False, t0, on_event)

    async def get_pending_approval(self, session_id: str) -> list[dict[str, Any]]:
        if self.graph is None:
            return []
        return await self._get_interrupts(session_id)

    async def list_all_pending_approvals(self, limit: int = 200) -> list[dict[str, Any]]:
        """扫描 Checkpointer 获取所有会话真实挂起中的审批（供主管工作台跨会话聚合展示，重启后依然准确）。"""
        if self.graph is None or self.checkpointer is None:
            return []
        thread_ids: list[str] = []
        seen: set[str] = set()
        try:
            async for item in self.checkpointer.alist(None, limit=limit):
                tid = str(((getattr(item, "config", None) or {}).get("configurable", {}) or {}).get("thread_id", ""))
                if tid and tid not in seen:
                    seen.add(tid)
                    thread_ids.append(tid)
        except Exception as e:
            logger.warning("扫描 checkpoint 失败：%s", e)
        out: list[dict[str, Any]] = []
        for tid in thread_ids:
            try:
                intrs = await self._get_interrupts(tid)
                for a in intrs:
                    item = dict(a)
                    item["thread_id"] = item.get("thread_id") or tid
                    out.append(item)
            except Exception:
                continue
        return out

    async def reset_demo(self) -> None:
        """清空工单、身份绑定并恢复初始演示订单（各会话原有 checkpoint 保留，新开会话即可干净体验）。"""
        await asyncio.to_thread(self.repo.reset_business_data)

    async def _compose_turn_result(
        self, sid: str, out: dict[str, Any], elapsed_ms: float, tokens: int
    ) -> AgentTurnResult:
        interrupts = await self._get_interrupts(sid)
        if interrupts:
            # 确保每个挂起中的审批在工单表都有对应的 PENDING_APPROVAL 记录（幂等，不改变已有状态）
            for a in interrupts:
                oid = str(a.get("order_id", ""))
                order = self.repo.get_order(oid)
                if order is not None:
                    reason_norm = str(a.get("reason") or "other")
                    from refund_pilot.models import RefundQuote
                    q = RefundQuote(
                        ok=True, order_id=oid, eligible=True, total_refund=float(a.get("amount", 0.0) or 0.0),
                        policy_clause=str(a.get("policy_clause", "")), reason_summary=str(a.get("reason_summary", "")),
                        requires_human_approval=True,
                    )
                    self.repo.create_pending_ticket(
                        order_id=oid,
                        user_id=str(a.get("customer_id") or a.get("requester_user_id") or ""),
                        reason=reason_norm, quote=q,
                        session_id=str(a.get("session_id") or sid),
                        ticket_id=str(a.get("ticket_id") or "") or None,
                    )
            a = interrupts[0]
            reply = (
                f"您的退款方案已核算完成：订单 {a.get('order_id')}（{a.get('item_title')}）"
                f"拟退款 {a.get('amount')} 元。因超过自动办理额度（{self.s.auto_approve_limit} 元），"
                f"我已提交主管审批（{a.get('policy_clause')}），审批通过后立即为您打款，请稍候。"
            )
            return AgentTurnResult(
                status="waiting_approval", reply=reply, approvals=interrupts,
                total_tokens=tokens, elapsed_ms=elapsed_ms,
            )

        reply = str(out.get("final_response") or "")
        if not reply:
            for m in reversed(out.get("messages", [])):
                if isinstance(m, AIMessage) and not m.tool_calls:
                    reply = extract_text(m.content)
                    break
        return AgentTurnResult(
            status="completed", reply=reply, approvals=[],
            total_tokens=tokens, elapsed_ms=elapsed_ms,
        )

    async def _build_turn_result(
        self, sid: str, out: dict[str, Any], t0: float, on_event: EventCallback | None
    ) -> AgentTurnResult:
        events = list(out.get("events", []) or [])
        for ev in events:
            self._log_event(ev)
            if on_event:
                r = on_event(ev)
                if asyncio.iscoroutine(r):
                    await r

        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        tokens = int(out.get("total_tokens", 0) or 0)
        result = await self._compose_turn_result(sid, out, elapsed_ms, tokens)
        result.events = events
        status_tag = "waiting_approval" if result.status == "waiting_approval" else "completed"
        self._emit(on_event, {
            "type": "final_reply", "timestamp": self._ts(), "session_id": sid,
            "status": status_tag, "elapsed_ms": elapsed_ms, "tokens": tokens,
        })
        return result

    # ---------------- 面向 Web 工作台的节点级真流式接口 ----------------

    def _iter_update_events(self, chunk: dict[str, Any]) -> list[dict[str, Any]]:
        """从 LangGraph stream_mode='updates' 的节点增量中提取可展示的轨迹事件。"""
        out: list[dict[str, Any]] = []
        for node_name, update in (chunk or {}).items():
            if node_name == "__interrupt__":
                # LangGraph 挂起时通过 __interrupt__ 通道实时抛出载荷（此时节点尚未 return，trace_events 不会落盘）
                intr_list = update if isinstance(update, (list, tuple)) else [update]
                for intr in intr_list:
                    val = getattr(intr, "value", None)
                    if isinstance(val, dict):
                        out.append({"biz_type": val.get("type", "refund_approval"), **{k: v for k, v in val.items() if k != "type"}, "type": "approval_requested", "timestamp": self._ts()})
                continue
            if not isinstance(update, dict):
                continue
            if node_name == "call_model":
                msgs = update.get("messages") or []
                for m in reversed(msgs):
                    if isinstance(m, AIMessage) and m.tool_calls:
                        out.append({
                            "type": "model_plan", "timestamp": self._ts(),
                            "tool_names": [tc["name"] for tc in m.tool_calls],
                        })
                        break
            for ev in update.get("events") or []:
                # approval_requested 已在 __interrupt__ 通道实时推送过；恢复重放时 trace_events 里会再带一份旧的，这里去重跳过
                if isinstance(ev, dict) and ev.get("type") != "approval_requested":
                    out.append(ev)
        return out

    async def _stream_graph(self, input_or_cmd: Any, sid: str) -> AsyncIterator[dict[str, Any]]:
        """执行图流并实时产出轨迹事件，结束后再产出最终回复事件。"""
        prev_snap = await self.graph.aget_state(self._cfg(sid))
        prev_tokens = int((prev_snap.values or {}).get("total_tokens", 0) or 0)
        t0 = time.perf_counter()

        async for chunk in self.graph.astream(input_or_cmd, config=self._cfg(sid), stream_mode="updates"):
            for ev in self._iter_update_events(chunk):
                self._log_event(ev)
                yield {**ev, "session_id": sid}

        snap = await self.graph.aget_state(self._cfg(sid))
        vals = dict(snap.values or {})
        turn_tokens = max(0, int(vals.get("total_tokens", 0) or 0) - prev_tokens)
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        result = await self._compose_turn_result(sid, vals, elapsed_ms, turn_tokens)
        fin = {
            "type": "final", "timestamp": self._ts(), "session_id": sid,
            "status": result.status, "reply": result.reply,
            "approvals": result.approvals, "total_tokens": result.total_tokens,
            "elapsed_ms": result.elapsed_ms,
        }
        self._log_event({**fin, "type": "final_reply"})
        yield fin

    async def astream_user_turn(
        self, user_id: str, text: str, session_id: str | None = None, customer_id: str | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        """流式处理一条顾客消息（供 Web 控制台 NDJSON 流式展示工具节点执行过程）。"""
        if self.graph is None:
            raise RuntimeError("AgentService 尚未启动")
        sid = session_id or f"sess_{user_id}"
        async with self._session_guard(sid):
            ev_in = {"type": "user_input", "timestamp": self._ts(), "session_id": sid, "user_id": user_id, "text": text}
            self._log_event(ev_in)
            yield ev_in

            stripped = text.strip()
            m_bind = re.match(r"^(?:绑定|切换身份|切换账号|登录)\s*[:：]?\s*(U\d{3,})$", stripped, re.IGNORECASE)
            if m_bind:
                cid_t = m_bind.group(1).upper()
                orders = self.repo.get_customer_orders(cid_t)
                if not orders:
                    reply = f"未找到顾客账号 {cid_t}。演示环境可绑定已有顾客（如 U001 林晓、U002 王浩 等）。"
                else:
                    self.repo.bind_session_customer(sid, cid_t)
                    brief = "、".join(f"{o.order_id}（{o.item_title}）" for o in orders[:4])
                    reply = f"已绑定顾客身份：{orders[0].customer_name}（{cid_t}），名下订单：{brief}。"
                fin = {"type": "final", "timestamp": self._ts(), "session_id": sid, "status": "completed", "reply": reply, "approvals": [], "total_tokens": 0, "elapsed_ms": 1}
                self._log_event({**fin, "type": "final_reply"})
                yield fin
                return

            cid = self._resolve_customer_id(sid, user_id, customer_id)
            existing = await self._get_interrupts(sid)
            if existing:
                if "取消" in stripped or "撤销" in stripped:
                    cmd = Command(resume={
                        "approved": False, "approver_id": user_id or "requester",
                        "comment": "申请人主动撤销退款申请", "cancelled": True,
                    })
                    async for e in self._stream_graph(cmd, sid):
                        if e.get("type") == "final":
                            e["reply"] = "已为您撤销当前待审批的退款申请。"
                        yield e
                    return
                reply = "您的退款申请正在等待主管审批中（可在右侧【主管审批中心】模拟主管点击处理）。回复“取消”可撤回申请。"
                yield {"type": "final", "timestamp": self._ts(), "session_id": sid, "status": "waiting_approval", "reply": reply, "approvals": existing, "total_tokens": 0, "elapsed_ms": 2}
                return

            inp = {
                "messages": [HumanMessage(content=text)],
                "session_id": sid,
                "user_id": user_id,
                "customer_id": cid,
                "tool_step_count": 0,
                "approved_tool_call_ids": [],
                "approver_id": "system_auto",
            }
            async for e in self._stream_graph(inp, sid):
                yield e

    async def astream_approval(
        self, thread_id: str, approved: bool, approver_id: str, comment: str = ""
    ) -> AsyncIterator[dict[str, Any]]:
        """流式处理主管审批点击（带 RBAC 与幂等门禁，供 Web 控制台实时播放恢复执行轨迹）。"""
        if self.graph is None:
            raise RuntimeError("AgentService 尚未启动")
        sid = thread_id
        async with self._session_guard(sid):
            t0 = time.perf_counter()
            if approver_id not in self.s.supervisor_id_set:
                ev = {"type": "unauthorized_approval", "timestamp": self._ts(), "thread_id": sid, "actor": approver_id}
                self._log_event(ev)
                yield ev
                yield {
                    "type": "final", "status": "rejected_unauthorized", "session_id": sid,
                    "reply": f"权限拦截：审批人 {approver_id} 不在主管白名单（{', '.join(sorted(self.s.supervisor_id_set)) or '未配置'}）内，本次点击已被拒绝，订单未发生任何变更。",
                    "approvals": await self._get_interrupts(sid), "total_tokens": 0,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                }
                return
            if not await self._get_interrupts(sid):
                ev = {"type": "duplicate_approval_ignored", "timestamp": self._ts(), "thread_id": sid, "actor": approver_id}
                self._log_event(ev)
                yield ev
                yield {
                    "type": "final", "status": "already_processed", "session_id": sid,
                    "reply": "幂等拦截：该审批单已被处理（或已失效），重复点击已被安全忽略，不会重复退款。",
                    "approvals": [], "total_tokens": 0,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                }
                return
            yield {"type": "approval_callback", "timestamp": self._ts(), "thread_id": sid, "approver_id": approver_id, "approved": approved}
            cmd = Command(resume={"approved": approved, "approver_id": approver_id, "comment": comment or ("主管核实通过" if approved else "主管复核不符合打款条件")})
            async for e in self._stream_graph(cmd, sid):
                yield e

    @staticmethod
    def _ts() -> str:
        return datetime.now(UTC).astimezone().isoformat(timespec="seconds")
