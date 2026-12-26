"""FastMCP 工具服务：通过标准 MCP 协议（stdio / Streamable HTTP）向 Agent 暴露业务能力。

运行方式（通常由主程序 MultiServerMCPClient 自动拉起子进程，无需手动启动）：
    python -m refund_pilot.mcp_server.server

工具设计原则（面试亮点）：
1. 窄接口（Narrow Interface）：每个工具只干一件事，返回精简 JSON，防止无用字段撑爆上下文；
2. 零口算金额：退款金额只由 `rules.quote_refund` 决定，`execute_refund` 不接受 amount 参数；
3. 身份强注入：user_id / approver_id 由上层图节点从可信 state 覆写后传入，本层只做执行与事务防重；
4. 错误结构化：业务失败返回标准 JSON（含 error_code 与处理建议），而不是抛栈崩溃，便于模型自我修正。
"""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from typing import Any

from fastmcp import FastMCP

# 保证以脚本方式直接运行时也能找到 refund_pilot 包
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..")))

from refund_pilot.config import get_settings
from refund_pilot.rag import PolicyRetriever
from refund_pilot.repository import get_repository
from refund_pilot.rules import normalize_reason, quote_refund

logger = logging.getLogger("refund_mcp_server")
logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s [MCP] %(levelname)s %(message)s")
# 资源治理：屏蔽内部回环 HTTP 请求与 uvicorn 访问日志的 INFO 刷屏（一次工具调用原本会产生近 10 行访问日志）
for _noisy_logger in ("httpx", "httpcore", "uvicorn.access"):
    logging.getLogger(_noisy_logger).setLevel(logging.WARNING)

mcp = FastMCP(name="refund-pilot-tools")

_repo = None
_retriever = None
_retriever_lock = threading.Lock()


def _get_repo():
    global _repo
    if _repo is None:
        _repo = get_repository()
    return _repo


def _get_retriever() -> PolicyRetriever:
    # 加锁惰性单例：防止并发 search_policy 同时触发重复 Embedding 拉取与向量矩阵构建
    global _retriever
    if _retriever is None:
        with _retriever_lock:
            if _retriever is None:
                _retriever = PolicyRetriever(get_settings())
    return _retriever


def _dump(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


@mcp.tool
def get_order(order_id: str) -> str:
    """查询订单详情（商品名称、实付金额、订单状态、签收天数、是否已拆封激活、是否含运费险）。
    调用退款或售后判断前必须先调用本工具确认订单真实状态。
    """
    repo = _get_repo()
    order = repo.get_order(order_id)
    if order is None:
        return _dump({"ok": False, "error_code": "ORDER_NOT_FOUND", "order_id": order_id,
                      "message": f"未查询到订单 {order_id}，请提示顾客核对订单号（通常为 ORD 加 6 位数字）。"})
    return _dump({
        "ok": True,
        "order_id": order.order_id,
        "customer_id": order.customer_id,
        "customer_name": order.customer_name,
        "item_title": order.item_title,
        "category": order.category,
        "paid_amount": order.paid_amount,
        "shipping_fee_paid": order.shipping_fee_paid,
        "shipping_insurance": order.shipping_insurance,
        "status": order.status.value,
        "signed_days_ago": order.signed_days_ago,
        "activated": order.activated,
        "refund_amount": order.refund_amount,
    })


@mcp.tool
def get_logistics(order_id: str) -> str:
    """查询订单物流状态与最新物流轨迹节点。"""
    return _dump(_get_repo().get_logistics(order_id))


@mcp.tool
def search_policy(query: str, top_k: int = 3) -> str:
    """检索售后退款与运费政策条款。回答任何政策类问题或解释拒绝原因时，必须引用返回结果中的条款编号（如 [POL-201]）。
    query 建议传入具体的政策关键词，如“耳机拆封激活后七天无理由退货”、“运费险赔付标准”。
    """
    top_k_clamped = min(max(int(top_k), 1), 5)  # 限制返回条数防上下文膨胀
    return _dump(_get_retriever().search(query, top_k=top_k_clamped))


@mcp.tool
def calc_refund(order_id: str, reason: str, estimated_return_shipping: float = 12.0) -> str:
    """计算确定性退款方案（唯一权威的金额来源）。
    reason 可传：quality（质量问题）、no_reason（7天无理由）、wrong_item（错漏发）或中文描述。
    estimated_return_shipping 为预估顾客寄回运费（用于核算运费补偿与运费险），默认 12 元。
    """
    s = get_settings()
    repo = _get_repo()
    order = repo.get_order(order_id)
    r_norm = normalize_reason(reason)
    q = quote_refund(order, r_norm, s.auto_approve_limit, estimated_return_shipping)
    result = q.model_dump()
    result["normalized_reason"] = r_norm.value
    return _dump(result)


@mcp.tool
def create_after_sales_ticket(
    order_id: str, reason: str,
    user_id: str = "", session_id: str = "", customer_id: str = "",
) -> str:
    """登记政策未覆盖、需线下人工核实的特殊售后异常工单。内置幂等键，重复调用不会重复建单。

    重要边界：凡办理退货退款（无论金额大小、是否超出自动审批额度）都严禁使用本工具，必须直接调用 execute_refund。
    本工具只写工单登记表、不触发系统主管审批挂起流程，超额退款误用本工具会产生主管无法审批的孤儿记录。
    user_id / session_id / customer_id 由系统网关自动注入，无需调用方填写。
    """
    s = get_settings()
    repo = _get_repo()
    r_norm = normalize_reason(reason)
    order = repo.get_order(order_id)
    if order is None:
        return _dump({"ok": False, "error_code": "ORDER_NOT_FOUND", "message": f"订单 {order_id} 不存在，无法创建工单。"})
    requester = (customer_id or user_id or "").strip().upper()
    if not requester:
        return _dump({
            "ok": False, "error_code": "IDENTITY_REQUIRED", "order_id": order.order_id,
            "message": "缺少可信顾客身份标识（未绑定顾客身份），无法创建退款工单。",
        })
    if order.customer_id.upper() != requester:
        return _dump({
            "ok": False, "error_code": "ORDER_OWNERSHIP_MISMATCH", "order_id": order.order_id,
            "message": f"订单 {order.order_id} 不属于当前顾客账号，无法代为创建退款工单（防越权保护）。",
        })
    q = quote_refund(order, r_norm, s.auto_approve_limit)
    ticket = repo.create_pending_ticket(order_id.strip().upper(), requester, r_norm.value, q, session_id or "default")
    return _dump({
        "ok": True,
        "ticket_id": ticket.ticket_id,
        "order_id": ticket.order_id,
        "status": ticket.status,
        "quote_amount": ticket.quote_amount,
        "policy_clause": q.policy_clause,
    })


@mcp.tool
def execute_refund(
    order_id: str,
    reason: str,
    user_id: str = "",
    approver_id: str = "",
    session_id: str = "",
    customer_id: str = "",
    estimated_return_shipping: float = 12.0,
    ticket_id_hint: str = "",
) -> str:
    """执行退款打款并更新工单状态（写操作，高风险）。

    安全约束：
    - 不接收 amount 参数！金额由服务端根据订单与原因实时重算；
    - user_id / customer_id / approver_id / session_id 由图网关在服务端强制覆写，模型传入也会被忽略；
    - 强制校验订单归属（非本人或空身份直接拒绝），超额退款必须携带白名单主管 ID；
    - 工具层自身执行 RBAC 白名单校验（不依赖上游 LangGraph），绕过图直接调本工具也无法退大额；
    - 数据库原子事务保证同一订单绝不会退款两次。
    """
    s = get_settings()
    repo = _get_repo()
    r_norm = normalize_reason(reason)
    res = repo.execute_refund_atomic(
        order_id=order_id,
        reason=r_norm.value,
        user_id=(user_id or customer_id or "").strip(),
        auto_limit=s.auto_approve_limit,
        estimated_return_shipping=estimated_return_shipping,
        session_id=session_id or "default",
        approver_id=(approver_id or "").strip() or "system_auto",
        ticket_id_hint=ticket_id_hint or None,
        customer_id=(customer_id or "").strip(),
        supervisor_ids=s.supervisor_id_set,
    )
    return _dump(res)


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="RefundPilot FastMCP Server")
    parser.add_argument("--transport", default="stdio", choices=["stdio", "http"], help="MCP 传输协议")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    # 启动阶段预热检索器（含 BM25 分词与可选 Embedding 缓存拉取），
    # 避免第一次 search_policy 工具调用因冷启动拉向量超过上层 tool_timeout_seconds（默认 15s）被误判超时。
    # 预热失败不影响启动：PolicyRetriever 内部已自动降级纯 BM25。
    try:
        t_warm = time.perf_counter()
        retriever = _get_retriever()
        logger.info(
            "政策检索器预热完成（条款 %d 条，向量%s启用，耗时 %.0fms）",
            len(retriever.chunks), "" if retriever.embeddings is not None else "未", (time.perf_counter() - t_warm) * 1000,
        )
    except Exception as e:
        logger.warning("检索器预热异常（首次调用时将重试，BM25 兜底）：%s", e)

    if args.transport == "http":
        # Streamable HTTP 长驻模式：进程常驻内存，避免 stdio 每次调用冷启动
        # 资源治理：在 uvicorn/FastMCP 初始化日志配置之后再设置子 logger 级别，并关闭 uvicorn access_log
        # （uvicorn 的 dictConfig 会把 uvicorn.access 级别重置回 INFO，单靠模块顶部 setLevel 会被覆盖）
        for _noisy_logger in ("httpx", "httpcore", "uvicorn.access", "mcp.server.lowlevel"):
            logging.getLogger(_noisy_logger).setLevel(logging.WARNING)
        # 通道安全：挂载 Bearer Token 鉴权 ASGI 中间件，Token 从环境变量读取（避免 CLI 参数在进程列表中泄露）
        from starlette.middleware import Middleware

        from refund_pilot.mcp_server.auth import McpBearerAuthMiddleware

        token = os.environ.get("MCP_AUTH_TOKEN", "").strip()
        middleware = [Middleware(McpBearerAuthMiddleware, token=token)] if token else None
        if not token:
            logger.warning(
                "未检测到 MCP_AUTH_TOKEN 环境变量：HTTP 端口未启用 Bearer 鉴权，仅限本机临时手动调试；"
                "通过 AgentService 启动时会自动生成随机 Token 并强制鉴权。"
            )
        mcp.run(
            transport="http", host=args.host, port=args.port, show_banner=False,
            middleware=middleware, uvicorn_config={"access_log": False},
        )
    else:
        mcp.run(transport="stdio", show_banner=False)


if __name__ == "__main__":
    main()
