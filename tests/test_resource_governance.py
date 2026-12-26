"""资源治理测试：非阻塞日志与轮转、MCP 常驻会话池复用与崩溃自愈、Checkpoint 防膨胀安全清理、评测并发隔离。"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path

import httpx
from anyio import BrokenResourceError, ClosedResourceError

from refund_pilot.agent.mcp_pool import is_session_transport_error
from refund_pilot.agent.service import AgentService
from refund_pilot.agent.trace_log import AsyncTraceWriter
from refund_pilot.config import ROOT_DIR, Settings

ROOT = Path(ROOT_DIR)


def _make_settings(tmp_path: Path, **overrides) -> Settings:
    kw = {
        "sqlite_path": str(tmp_path / "biz.db"),
        "checkpoint_db_path": str(tmp_path / "cp.db"),
        "trace_log_path": str(tmp_path / "traces.jsonl"),
        "policy_file_path": str(ROOT / "config" / "after_sales_policy.md"),
        "supervisor_open_ids": "boss_demo",
        "auto_approve_limit": 200.0,
    }
    kw.update(overrides)
    s = Settings(**kw)
    s.ensure_dirs()
    return s


def test_is_session_transport_error_classifies_groups_and_business_errors():
    assert is_session_transport_error(httpx.ConnectError("connection refused"))
    assert is_session_transport_error(BrokenResourceError())
    assert is_session_transport_error(BaseExceptionGroup("http stream", [ClosedResourceError(), RuntimeError("other")]))
    assert not is_session_transport_error(ValueError("参数错误：eligible 为 false"))
    assert not is_session_transport_error(KeyError("order_id"))


def test_trace_writer_nonblocking_rotation_and_bounded_queue_drop(tmp_path, monkeypatch):
    path = tmp_path / "t.jsonl"
    w = AsyncTraceWriter(str(path), max_bytes=4096, backup_count=2, queue_size=2000)
    t0 = time.perf_counter()
    for i in range(400):
        w.log({"i": i, "pad": "x" * 100})
    enqueue_ms = (time.perf_counter() - t0) * 1000
    w.close()

    files = list(tmp_path.glob("t.jsonl*"))
    assert 2 <= len(files) <= 3, f"期望触发大小轮转且文件总数不超过 3，实际文件：{files}"
    assert enqueue_ms < 100, f"入队 400 条耗时 {enqueue_ms:.1f}ms，存在同步磁盘阻塞"
    assert not w._thread.is_alive(), "close() 后写线程应已退出"
    # 关闭后再次投递应为安全空操作
    w.log({"after": "close"})

    # 模拟慢盘：队列满时必须丢弃并计数，绝不无限占用内存或阻塞业务线程
    w2 = AsyncTraceWriter(str(tmp_path / "t2.jsonl"), max_bytes=4096, queue_size=16)
    orig = w2._write_batch
    monkeypatch.setattr(w2, "_write_batch", lambda h, lines: (time.sleep(0.03), orig(h, lines)))
    t0 = time.perf_counter()
    for i in range(500):
        w2.log({"i": i})
    dt_ms = (time.perf_counter() - t0) * 1000
    assert dt_ms < 100, f"慢盘压力下投递被阻塞 {dt_ms:.1f}ms"
    assert w2.dropped_count > 0, "队列打满时应丢弃观测日志而非无限积压"
    monkeypatch.setattr(w2, "_write_batch", orig)
    w2.close(timeout=5.0)


async def test_checkpoint_wal_and_aggressive_gc_preserves_hitl(tmp_path):
    s = _make_settings(tmp_path, checkpoint_cleanup_enabled=False, mcp_session_pool_size=2)
    async with AgentService(settings=s, use_mock_llm=True, trace_enabled=False) as svc:
        # WAL 持久生效（新连接查询 journal_mode 为 wal）
        con = sqlite3.connect(s.checkpoint_db_path)
        assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        con.close()

        for i in range(8):
            await svc.handle_user_message("U001", f"查一下 ORD100001 状态（第{i}轮）", session_id="sess_A", customer_id="U001")
        rb = await svc.handle_user_message("U001", "订单 ORD100002 耳机坏了要退货", session_id="sess_B", customer_id="U001")
        assert rb.status == "waiting_approval"

        def counts_for(tid: str) -> int:
            c = sqlite3.connect(s.checkpoint_db_path)
            try:
                return c.execute("SELECT COUNT(*) FROM checkpoints WHERE thread_id=?", (tid,)).fetchone()[0]
            finally:
                c.close()

        a_before = counts_for("sess_A")
        b_before = counts_for("sess_B")
        assert a_before > 10

        # 活跃执行中的会话受保护，本轮 GC 完全不动它
        svc._active_thread_ids.add("sess_A")
        s.checkpoint_retention_days = -1  # 模拟所有历史快照均已过期
        s.checkpoint_keep_last = 2
        stats = await svc.cleanup_checkpoints()
        svc._active_thread_ids.discard("sess_A")
        assert counts_for("sess_A") == a_before, "受保护会话在 GC 中不应被删快照"
        assert stats["deleted_checkpoints"] > 0
        assert counts_for("sess_B") <= 2 and counts_for("sess_B") < b_before

        # 非保护会话再执行一次清理验证压到 keep_last 且无孤儿 writes
        await svc.cleanup_checkpoints()
        assert counts_for("sess_A") <= 2
        con = sqlite3.connect(s.checkpoint_db_path)
        orphans = con.execute(
            "SELECT COUNT(*) FROM writes w LEFT JOIN checkpoints c "
            "ON w.thread_id=c.thread_id AND w.checkpoint_ns=c.checkpoint_ns AND w.checkpoint_id=c.checkpoint_id "
            "WHERE c.checkpoint_id IS NULL"
        ).fetchone()[0]
        con.close()
        assert orphans == 0, "删除快照后残留了孤儿 writes 数据"

        # 关键：只剩最新 2 条快照的挂起审批仍能正常恢复并完成打款
        res = await svc.submit_approval("sess_B", True, "boss_demo", "清理后批准")
        assert res.status == "completed"
        assert svc.repo.get_order("ORD100002").refund_amount == 901.0


async def test_checkpoint_background_gc_loop_triggers_and_pool_reuses_sessions(tmp_path):
    s = _make_settings(
        tmp_path,
        checkpoint_cleanup_enabled=True,
        checkpoint_gc_interval_seconds=0.5,
        checkpoint_retention_days=-1,
        checkpoint_keep_last=2,
        mcp_session_pool_size=3,
        trace_log_max_bytes=4096,
    )
    svc = AgentService(settings=s, use_mock_llm=True, trace_enabled=True, mcp_pool_size=3)
    await svc.start()
    pool = svc._mcp_pool
    assert pool is not None
    opened_initial = sum(w.sessions_opened for w in pool.workers)
    assert opened_initial == 3

    try:
        for i in range(5):
            await svc.handle_user_message("U001", f"查一下 ORD10000{1+i} 订单状态", session_id=f"reuse_{i}", customer_id="U001")
        # 关键不变量：5 轮多次工具调用后常驻会话数仍为初始的 3（没有每次调用重建会话）
        assert sum(w.sessions_opened for w in pool.workers) == opened_initial

        # 轮询等待后台 GC 把快照数压到每会话 <=2（最多等 6s，避免 CI 慢机抖动误判）
        deadline = time.monotonic() + 6.0
        pruned = False
        while time.monotonic() < deadline:
            con = sqlite3.connect(s.checkpoint_db_path)
            max_per_thread = con.execute(
                "SELECT COALESCE(MAX(cnt), 0) FROM (SELECT COUNT(*) cnt FROM checkpoints GROUP BY thread_id)"
            ).fetchone()[0]
            con.close()
            if 0 < max_per_thread <= 2:
                pruned = True
                break
            await asyncio.sleep(0.3)
        assert pruned, "后台 GC 定时任务未自动清理超期旧快照"

        # MCP 子进程日志已屏蔽 httpx / uvicorn.access 的 HTTP/1.1 请求刷屏，且尾部读取正常
        log_text = (tmp_path / "mcp_server.log").read_text(encoding="utf-8")
        assert "HTTP/1.1" not in log_text, f"MCP 日志仍包含大量 HTTP 访问噪音：{log_text[-300:]}"
        assert svc._read_mcp_log_tail(5)
    finally:
        await svc.close()

    assert all(not w.is_running() for w in pool.workers), "服务关闭后仍有未退出的会话池 worker"
    trace_files = list(tmp_path.glob("traces.jsonl*"))
    assert trace_files, "开启了 trace_enabled 但 close() 后未落盘任何 trace 文件"


async def test_mcp_pool_recovers_tool_calls_after_subprocess_crash(tmp_path):
    """常驻会话在 MCP 子进程崩溃后自动重连新进程，后续工具调用仍能成功。"""
    s = _make_settings(tmp_path, checkpoint_cleanup_enabled=False, mcp_session_pool_size=2)
    async with AgentService(settings=s, use_mock_llm=True, trace_enabled=False, mcp_pool_size=2) as svc:
        pool = svc._mcp_pool
        r1 = await svc.handle_user_message("U001", "查一下 ORD100001 订单状态", session_id="c_sess", customer_id="U001")
        assert r1.status == "completed"

        # 直接杀掉 MCP 子进程模拟崩溃
        svc._mcp_proc.kill()
        svc._mcp_proc.wait(timeout=5)

        # 等待后台守护拉起新进程（共享同一端口与 Token）
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if svc._mcp_restart_count >= 1 and await svc.is_mcp_alive():
                break
            await asyncio.sleep(0.3)
        assert svc._mcp_restart_count >= 1, "MCP 子进程未被守护任务重启"

        # 给池主动重连一点时间完成，随后发起退款验证工具链路完全恢复（期间断线也会触发池同槽位自动重试）
        await pool.reconnect_all()
        r2 = await svc.handle_user_message("U001", "帮我退一下 ORD100001，质量问题", session_id="c_sess_2", customer_id="U001")
        assert r2.status == "completed", f"MCP 重启后池化工具调用失败：{r2.reply}"
        assert svc.repo.get_order("ORD100001").refund_amount > 0


async def test_run_eval_concurrency_isolated_and_order_preserved():
    """并发评测时每个 worker 独立 DB，互不清除对方工单，且报告顺序与原用例一致。

    APPR_001（ORD100002 批准后退款）与 APPR_002（ORD100002 拒绝后实退 0）共享同一订单号，
    若并发时共享数据库必然互相污染失败；本测试 concurrency=3 同时执行它们以验证隔离性。
    """
    import scripts.run_eval as run_eval

    rep = await run_eval.run_agent_cases(use_mock_llm=True, tag="conc_isolation_test", limit=6, concurrency=3)
    all_cases = json.loads((ROOT / "evals" / "eval_cases.json").read_text(encoding="utf-8"))[:6]
    assert rep["concurrency"] == 3 and rep["total"] == 6
    assert rep["passed"] == 6, f"并发评测存在用例失败（疑似数据互相污染）：{[(d['id'], d['reasons']) for d in rep['details'] if not d['passed']]}"
    assert [d["id"] for d in rep["details"]] == [c["id"] for c in all_cases]
    assert rep["wall_time_seconds"] > 0
