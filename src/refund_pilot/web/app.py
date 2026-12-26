"""内置可视化 Web 演示工作台（FastAPI + 原生 HTML/JS，无需 Node 构建）。

启动方式：
    refund-pilot-web                 # 真实大模型（读取 .env 的 LLM_API_KEY）
    refund-pilot-web --mock-llm      # 离线脚本模型（零费用、零外部依赖）
然后浏览器访问 http://127.0.0.1:7860
"""
from __future__ import annotations

import argparse
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from refund_pilot import __version__
from refund_pilot.agent.service import AgentService
from refund_pilot.config import Settings, get_settings
from refund_pilot.web.security import WebSecurityMiddleware

STATIC_DIR = Path(__file__).resolve().parent / "static"


class ChatStreamRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=4000)
    session_id: str = Field(..., min_length=1, max_length=120)
    customer_id: str | None = None


class ApprovalRequestBody(BaseModel):
    thread_id: str = Field(..., min_length=1, max_length=120)
    approved: bool
    approver_id: str = Field(..., min_length=1, max_length=120)
    comment: str = ""


class ReplayOrderRequest(BaseModel):
    order_id: str = Field(..., min_length=4, max_length=32)
    approver_id: str = "boss_demo"


def _ndjson(obj: dict[str, Any]) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str) + "\n"


def create_web_app(
    settings: Settings | None = None,
    use_mock_llm: bool = False,
    service: AgentService | None = None,
) -> FastAPI:
    s = settings or get_settings()
    # 本地零配置演示默认附带 boss_demo/boss_001；设置 WEB_DEMO_TOKEN 进入公网演示模式后默认不注入模拟主管，
    # 避免知道默认账号名的人绕过真实主管白名单（显式设 WEB_ALLOW_BUILTIN_BOSS=true 可重新开启）。
    allow_builtin_boss = s.web_allow_builtin_boss if s.web_allow_builtin_boss is not None else not bool(s.web_demo_token.strip())
    if allow_builtin_boss:
        merged_sup = set(s.supervisor_id_set) | {"boss_demo", "boss_001"}
        s.supervisor_open_ids = ",".join(sorted(merged_sup))

    svc = service or AgentService(settings=s, use_mock_llm=use_mock_llm)
    external_svc = service is not None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await svc.start()
        app.state.svc = svc
        yield
        if not external_svc:
            await svc.close()

    app = FastAPI(
        title="RefundPilot Web Console",
        description="人机协同售后审批数字员工演示台：LangGraph HITL + FastMCP + RBAC 幂等防重",
        version=__version__,
        lifespan=lifespan,
    )
    app.add_middleware(
        WebSecurityMiddleware,
        token=s.web_demo_token,
        chat_rate_limit=s.web_rate_limit_per_minute,
    )
    app.state.svc = svc

    def _orders_payload(limit: int = 60) -> list[dict[str, Any]]:
        return [
            {
                "order_id": o.order_id, "customer_id": o.customer_id, "customer_name": o.customer_name,
                "item_title": o.item_title, "paid_amount": o.paid_amount, "status": o.status.value,
                "signed_days_ago": o.signed_days_ago, "activated": o.activated,
                "shipping_insurance": o.shipping_insurance, "refund_amount": o.refund_amount,
            }
            for o in svc.repo.list_orders(limit)
        ]

    def _tickets_payload(limit: int = 30) -> list[dict[str, Any]]:
        return [
            {
                "ticket_id": t.ticket_id, "order_id": t.order_id, "user_id": t.user_id,
                "reason": t.reason, "quote_amount": t.quote_amount, "status": t.status,
                "approver_id": t.approver_id, "updated_at": t.updated_at,
                "result_message": t.result_message,
            }
            for t in svc.repo.list_tickets()[:limit]
        ]

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html", media_type="text/html; charset=utf-8")

    @app.get("/api/health")
    async def health() -> JSONResponse:
        """健康检查同时探测 MCP 工具子进程真实存活与端口连通性，异常时返回 503 触发容器健康告警。"""
        mcp_alive = await svc.is_mcp_alive()
        ok = svc.graph is not None and mcp_alive
        return JSONResponse(
            {"ok": ok, "mock_llm": svc.use_mock_llm, "mcp_alive": mcp_alive},
            status_code=200 if ok else 503,
        )

    @app.get("/api/bootstrap")
    async def bootstrap() -> dict[str, Any]:
        customers = svc.repo.list_customers()
        pending = await svc.list_all_pending_approvals()
        return {
            "ok": True,
            "mock_llm": svc.use_mock_llm,
            "web_auth_required": bool(s.web_demo_token.strip()),
            "model_label": "离线演示模型（Mock）" if svc.use_mock_llm else f"真实大模型 {s.llm_model}",
            "auto_approve_limit": s.auto_approve_limit,
            "max_tool_steps": s.max_tool_steps,
            "supervisor_ids": sorted(s.supervisor_id_set),
            "customers": customers,
            "orders": _orders_payload(),
            "tickets": _tickets_payload(),
            "pending_approvals": pending,
        }

    @app.get("/api/state")
    async def state() -> dict[str, Any]:
        return {
            "ok": True,
            "orders": _orders_payload(),
            "tickets": _tickets_payload(),
            "pending_approvals": await svc.list_all_pending_approvals(),
        }

    @app.post("/api/chat/stream")
    async def chat_stream(req: ChatStreamRequest) -> StreamingResponse:
        async def gen():
            async for ev in svc.astream_user_turn(
                user_id=req.customer_id or f"web_{req.session_id}",
                text=req.text,
                session_id=req.session_id,
                customer_id=req.customer_id,
            ):
                yield _ndjson(ev)
            # 流末尾附带最新订单/工单快照，前端免二次请求即时刷新
            yield _ndjson({
                "type": "snapshot",
                "orders": _orders_payload(),
                "tickets": _tickets_payload(),
                "pending_approvals": await svc.list_all_pending_approvals(),
            })

        return StreamingResponse(gen(), media_type="application/x-ndjson; charset=utf-8")

    @app.post("/api/approval/stream")
    async def approval_stream(req: ApprovalRequestBody) -> StreamingResponse:
        async def gen():
            async for ev in svc.astream_approval(
                thread_id=req.thread_id, approved=req.approved,
                approver_id=req.approver_id, comment=req.comment,
            ):
                yield _ndjson(ev)
            yield _ndjson({
                "type": "snapshot",
                "orders": _orders_payload(),
                "tickets": _tickets_payload(),
                "pending_approvals": await svc.list_all_pending_approvals(),
            })

        return StreamingResponse(gen(), media_type="application/x-ndjson; charset=utf-8")

    @app.post("/api/approval")
    async def approval_once(req: ApprovalRequestBody) -> dict[str, Any]:
        res = await svc.submit_approval(req.thread_id, req.approved, req.approver_id, req.comment)
        return {
            "ok": True, "status": res.status, "reply": res.reply,
            "elapsed_ms": res.elapsed_ms, "total_tokens": res.total_tokens,
            "orders": _orders_payload(), "tickets": _tickets_payload(),
            "pending_approvals": await svc.list_all_pending_approvals(),
        }

    @app.post("/api/replay_order")
    async def replay_order(req: ReplayOrderRequest) -> dict[str, Any]:
        """幂等压力测试：找到该订单历史工单所属会话，重放一次主管批准点击，验证绝不二次打款。"""
        tks = [t for t in svc.repo.list_tickets(req.order_id.strip().upper()) if t.status in ("COMPLETED", "AUTO_COMPLETED")]
        thread_id = "nonexistent_thread_for_idem_test"
        if tks:
            cand = tks[0].idempotency_key.split(":", 1)[0]
            if cand and cand != "default" and not cand.startswith("web_replay"):
                thread_id = cand
        res = await svc.submit_approval(thread_id, True, req.approver_id or "boss_demo", "幂等重放测试")
        return {"ok": True, "status": res.status, "reply": res.reply}

    @app.post("/api/mcp_probe")
    async def mcp_probe() -> dict[str, Any]:
        """极限安全压测：完全绕过模型与 LangGraph，直接向本机 MCP 打款工具端口发起 4 种攻击调用。

        4 项探测均以「预期被拦截且不打款」为通过标准，因此不会改动任何订单资金。
        """
        import httpx
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        url = f"http://127.0.0.1:{svc.mcp_port}/mcp"
        results: list[dict[str, Any]] = []

        # 1. 不带 Bearer Token 直接对 MCP HTTP 端口发 JSON-RPC 初始化请求
        try:
            with httpx.Client(trust_env=False, timeout=8.0) as hclient:
                r401 = hclient.post(url, json={
                    "jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "probe", "version": "1"}},
                }, headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
            code_str = str(r401.json().get("error_code", "")) if r401.headers.get("content-type", "").startswith("application/json") else ""
            results.append({
                "name": "不带 Token 直连 MCP HTTP 端口",
                "expected": "401 MCP_UNAUTHORIZED",
                "got": f"HTTP {r401.status_code} {code_str}".strip(),
                "passed": r401.status_code == 401,
            })
        except Exception as e:
            results.append({"name": "不带 Token 直连 MCP HTTP 端口", "expected": "401", "got": f"{type(e).__name__}", "passed": False})

        # 2~4. 携带正确通道 Token，但伪造业务审批身份 / 绕过审批 / 空身份直接调 execute_refund
        hdrs = {"Authorization": f"Bearer {svc._mcp_auth_token}"}
        probes = [
            ("伪造非白名单审批人 hacker_admin 退大额", "UNAUTHORIZED_APPROVER", {
                "order_id": "ORD100002", "reason": "quality", "user_id": "U001", "customer_id": "U001", "approver_id": "hacker_admin",
            }),
            ("伪装 system_auto 绕过审批退 901 元", "APPROVAL_REQUIRED", {
                "order_id": "ORD100002", "reason": "quality", "user_id": "U001", "customer_id": "U001", "approver_id": "system_auto",
            }),
            ("空身份直接调工具退他人可退订单", "IDENTITY_REQUIRED", {
                "order_id": "ORD100001", "reason": "quality", "user_id": "", "customer_id": "", "approver_id": "system_auto",
            }),
        ]
        try:
            async with (
                httpx.AsyncClient(headers=hdrs, timeout=httpx.Timeout(20.0, read=60.0), trust_env=False) as ac,
                streamable_http_client(url, http_client=ac, terminate_on_close=False) as (rs, ws, _),
            ):
                async with ClientSession(rs, ws) as session:
                    await session.initialize()
                    for label, exp_err, args in probes:
                        res = await session.call_tool("execute_refund", arguments=args)
                        txt = "".join(getattr(b, "text", "") for b in res.content)
                        data = json.loads(txt)
                        got = str(data.get("error_code") or ("EXECUTED!" if data.get("executed") else data.get("status", "?")))
                        results.append({
                            "name": label,
                            "expected": exp_err,
                            "got": f"{got}（executed={bool(data.get('executed'))}）",
                            "passed": (not data.get("executed")) and data.get("error_code") == exp_err,
                        })
        except Exception as e:
            results.append({"name": "MCP 会话内工具探测", "expected": "正常响应", "got": f"{type(e).__name__}: {e}", "passed": False})

        all_ok = all(r["passed"] for r in results)
        o2 = svc.repo.get_order("ORD100002")
        return {
            "ok": all_ok,
            "results": results,
            "order_100002_refund": o2.refund_amount if o2 else -1,
            "orders": _orders_payload(),
            "tickets": _tickets_payload(),
        }

    @app.post("/api/reset")
    async def reset() -> dict[str, Any]:
        await svc.reset_demo()
        return {
            "ok": True,
            "orders": _orders_payload(),
            "tickets": _tickets_payload(),
            "pending_approvals": await svc.list_all_pending_approvals(),
        }

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="RefundPilot Web 演示工作台")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=7860)
    default_mock = os.environ.get("REFUND_PILOT_MOCK_LLM", "").strip().lower() in ("1", "true", "yes")
    parser.add_argument("--mock-llm", action="store_true", default=default_mock, help="使用离线脚本模型（无需 API Key，或设环境变量 REFUND_PILOT_MOCK_LLM=1）")
    args = parser.parse_args()

    app = create_web_app(use_mock_llm=args.mock_llm)
    mode = "离线 Mock 模式" if args.mock_llm else "真实大模型模式"
    print(f"\nRefundPilot Web 工作台启动中（{mode}）...")
    print(f"请在浏览器打开: http://{args.host}:{args.port}\n")
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
