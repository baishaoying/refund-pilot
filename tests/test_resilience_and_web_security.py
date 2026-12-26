"""稳定性与安全新特性测试：MCP 崩溃自愈保留 HITL、多维表格非阻塞投影、Web 令牌鉴权与防刷限流。"""
from __future__ import annotations

import json
import time
from pathlib import Path

from fastapi.testclient import TestClient

from refund_pilot.config import ROOT_DIR, Settings
from refund_pilot.models import Order, OrderStatus
from refund_pilot.repository.feishu_bitable import BitableMirror
from refund_pilot.web.app import create_web_app
from refund_pilot.web.security import SlidingWindowLimiter

ROOT = Path(ROOT_DIR)


def _settings(tmp_path: Path, **overrides) -> Settings:
    kw = {
        "sqlite_path": str(tmp_path / "biz.db"),
        "checkpoint_db_path": str(tmp_path / "cp.db"),
        "trace_log_path": str(tmp_path / "trace.jsonl"),
        "policy_file_path": str(ROOT / "config" / "after_sales_policy.md"),
        "auto_approve_limit": 200.0,
    }
    kw.update(overrides)
    s = Settings(**kw)
    s.ensure_dirs()
    return s


def _parse_ndjson(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def test_mcp_crash_health_503_auto_heal_and_hitl_survives(tmp_path):
    """杀掉 MCP 子进程 → 健康检查立即变 503 → 守护任务自动重启 → 原挂起审批仍能批准打款成功。"""
    s = _settings(tmp_path)
    app = create_web_app(settings=s, use_mock_llm=True)
    with TestClient(app) as client:
        svc = app.state.svc
        r = client.get("/api/health")
        assert r.status_code == 200 and r.json()["ok"] is True and r.json()["mcp_alive"] is True

        # 1. 发起大额退款，使会话进入 HITL 挂起审批状态
        chat = client.post("/api/chat/stream", json={
            "text": "订单 ORD100002 的降噪耳机坏了，我要退货退款", "session_id": "heal_sess_1", "customer_id": "U001",
        })
        evs = _parse_ndjson(chat.text)
        assert any(e.get("type") == "approval_requested" for e in evs), "未进入预期的挂起审批状态"

        # 2. 强制杀掉 MCP 工具子进程（模拟进程崩溃 / OOM）
        old_pid = svc._mcp_proc.pid
        svc._mcp_proc.kill()
        svc._mcp_proc.wait(timeout=5)

        # 健康检查直接探测 MCP 存活与端口连通性，立即如实反映 503，不再“假健康”
        down = client.get("/api/health")
        assert down.status_code == 503, f"MCP 已死但健康检查仍通过: {down.text}"
        assert down.json()["ok"] is False and down.json()["mcp_alive"] is False

        # 3. 等待后台守护任务自动拉起 MCP（同端口、同 Token）
        deadline = time.monotonic() + 25.0
        recovered = False
        while time.monotonic() < deadline:
            hr = client.get("/api/health")
            if hr.status_code == 200 and hr.json().get("mcp_alive"):
                recovered = True
                break
            time.sleep(0.3)
        assert recovered, "MCP 子进程未在限定时间内自动重启恢复"
        assert svc._mcp_restart_count >= 1
        assert svc._mcp_proc.pid != old_pid

        # 4. 原挂起审批状态完好，主管批准后断点恢复并完成打款
        ap = client.post("/api/approval", json={
            "thread_id": "heal_sess_1", "approved": True, "approver_id": "boss_demo", "comment": "MCP 自愈后批准",
        })
        assert ap.status_code == 200, ap.text
        body = ap.json()
        assert body["status"] == "completed", f"审批恢复未完成：{body}"
        o2 = next(o for o in body["orders"] if o["order_id"] == "ORD100002")
        assert o2["refund_amount"] == 901.0


async def test_bitable_schedule_sync_nonblocking_and_drains(biz_env, monkeypatch):
    """多维表格后台同步投递立即返回，同步 HTTP 耗时工作在线程池执行且不阻塞调用方。"""
    s, _ = biz_env
    s.feishu_app_id = "cli_x"
    s.feishu_app_secret = "sec_x"
    s.feishu_bitable_app_token = "basex"
    s.feishu_table_orders = "tbl_orders"
    s.feishu_table_tickets = "tbl_tickets"
    mirror = BitableMirror(s)
    assert mirror.enabled is True

    calls: list[str] = []

    def slow_order(o: Order) -> bool:
        time.sleep(0.35)
        calls.append(f"order:{o.order_id}")
        return True

    def slow_ticket(t) -> bool:
        time.sleep(0.35)
        calls.append(f"ticket:{t.ticket_id}")
        return True

    monkeypatch.setattr(mirror, "sync_order", slow_order)
    monkeypatch.setattr(mirror, "sync_ticket", slow_ticket)

    order = Order(
        order_id="ORD100001", customer_id="U001", customer_name="林晓", item_title="耳机",
        category="digital", unit_price=169.0, paid_amount=169.0, status=OrderStatus.COMPLETED,
    )
    from refund_pilot.models import Ticket
    ticket = Ticket(
        ticket_id="TK1", order_id="ORD100001", user_id="U001", reason="quality", quote_amount=169.0,
        status="COMPLETED", idempotency_key="s:ORD100001:quality",
        created_at="2026-12-26", updated_at="2026-12-26",
    )

    t0 = time.perf_counter()
    mirror.schedule_sync([order], [ticket])
    dt_ms = (time.perf_counter() - t0) * 1000
    assert dt_ms < 100, f"schedule_sync 阻塞了调用方 {dt_ms:.1f}ms"
    assert calls == [], "同步工作不应在当前协程内同步执行"

    await mirror.drain(timeout=5.0)
    assert sorted(calls) == ["order:ORD100001", "ticket:TK1"]
    assert mirror._pending == set()


def test_web_demo_token_auth_and_builtin_boss_isolation(tmp_path):
    """配置 WEB_DEMO_TOKEN 后：API 强制鉴权；默认不再注入 boss_demo 模拟主管。"""
    s = _settings(tmp_path, supervisor_open_ids="ou_real_supervisor", web_demo_token="demo-pass-888")
    app = create_web_app(settings=s, use_mock_llm=True)
    with TestClient(app) as client:
        # 健康检查与首页 HTML 放行，方便容器探针与浏览器打开页面
        assert client.get("/api/health").status_code == 200
        assert client.get("/").status_code == 200

        # 无令牌与错令牌均被 401 拦截
        r_no = client.get("/api/bootstrap")
        assert r_no.status_code == 401 and r_no.json()["error_code"] == "WEB_DEMO_UNAUTHORIZED"
        assert client.get("/api/bootstrap", headers={"X-Demo-Token": "wrong"}).status_code == 401
        assert client.post("/api/reset").status_code == 401

        # 正确 X-Demo-Token 或 Bearer Token 均可访问
        h = {"X-Demo-Token": "demo-pass-888"}
        ok = client.get("/api/bootstrap", headers=h)
        assert ok.status_code == 200
        assert ok.json()["supervisor_ids"] == ["ou_real_supervisor"]
        assert "boss_demo" not in ok.json()["supervisor_ids"]
        assert client.get("/api/bootstrap", headers={"Authorization": "Bearer demo-pass-888"}).status_code == 200

        # 知道默认 boss_demo 名字也不能审批（白名单未注入模拟主管）
        chat = client.post("/api/chat/stream", headers=h, json={
            "text": "订单 ORD100002 耳机坏了我要退款", "session_id": "web_sec_t1", "customer_id": "U001",
        })
        assert chat.status_code == 200
        ap_default = client.post("/api/approval", headers=h, json={
            "thread_id": "web_sec_t1", "approved": True, "approver_id": "boss_demo",
        })
        assert ap_default.status_code == 200
        assert ap_default.json()["status"] == "rejected_unauthorized"


def test_web_allow_builtin_boss_explicit_override(tmp_path):
    """显式设置 web_allow_builtin_boss=True 时，即使配置了令牌也允许本地模拟主管。"""
    s = _settings(tmp_path, web_demo_token="tok_x", web_allow_builtin_boss=True)
    app = create_web_app(settings=s, use_mock_llm=True)
    with TestClient(app) as client:
        b = client.get("/api/bootstrap", headers={"X-Demo-Token": "tok_x"}).json()
        assert "boss_demo" in b["supervisor_ids"]


def test_web_chat_rate_limit_and_sliding_window_unit(tmp_path):
    """聊天接口按滑动窗口限流：超过阈值返回 429 并带 Retry-After，窗口滑过后恢复。"""
    s = _settings(tmp_path, supervisor_open_ids="boss_real", web_demo_token="tok_rl", web_rate_limit_per_minute=3)
    app = create_web_app(settings=s, use_mock_llm=True)
    h = {"X-Demo-Token": "tok_rl"}
    with TestClient(app) as client:
        for i in range(3):
            r = client.post("/api/chat/stream", headers=h, json={
                "text": "请问运费险怎么赔付？", "session_id": f"rl_sess_{i}",
            })
            assert r.status_code == 200, f"第 {i + 1} 次正常请求被误限流：{r.text[:120]}"
        r4 = client.post("/api/chat/stream", headers=h, json={"text": "再问一次", "session_id": "rl_sess_4"})
        assert r4.status_code == 429
        assert r4.json()["error_code"] == "RATE_LIMITED"
        assert "retry-after" in {k.lower() for k in r4.headers}
        # 限流只针对写/聊天接口，读取状态接口不受影响
        assert client.get("/api/state", headers=h).status_code == 200

    # 单测滑动窗口时间滑动恢复逻辑（注入虚拟时钟，零真实等待）
    now = [1000.0]
    limiter = SlidingWindowLimiter(window_seconds=60.0, clock=lambda: now[0])
    assert limiter.allow("ip1", 2) is True
    assert limiter.allow("ip1", 2) is True
    assert limiter.allow("ip1", 2) is False
    assert limiter.allow("ip2", 2) is True  # 不同来源独立计数
    now[0] += 61.0
    assert limiter.allow("ip1", 2) is True  # 窗口滑过后恢复
