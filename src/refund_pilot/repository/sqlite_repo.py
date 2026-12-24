"""SQLite 仓储层：订单、工单与幂等退款执行。

防资损三层防线中的最后一道（物理兜底）：
即便上层模型错乱、LangGraph 节点重放或网络重试导致 execute_refund 被调用多次，
数据库层的 `BEGIN IMMEDIATE` + `UPDATE ... WHERE status != 'REFUNDED'` 也能保证只退一次钱。
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from refund_pilot.config import get_settings
from refund_pilot.models import Order, OrderStatus, RefundQuote, Ticket
from refund_pilot.rules import quote_refund

logger = logging.getLogger(__name__)


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _is_transient_sqlite_error(exc: sqlite3.OperationalError) -> bool:
    """判断是否为可通过「回滚后换全新连接重试」恢复的瞬时 SQLite 错误。

    特别关注 SQLITE_READONLY(8)：WAL 模式下，当上一个连接关闭删除了 -wal 文件后，
    多个新连接同时打开数据库，首个连接做 WAL 恢复期间，其余连接会把 wal-index 映射为只读，
    随后任何写事务报 "attempt to write a readonly database"（busy_timeout 对该错误无效）。
    此时原事务未写入任何数据，关闭旧连接、稍后换全新连接重跑整个事务即可彻底消除。
    """
    code = getattr(exc, "sqlite_errorcode", None)
    primary = (code & 0xFF) if isinstance(code, int) else None
    if primary in (5, 6):  # SQLITE_BUSY / SQLITE_LOCKED
        return True
    msg = str(exc).lower()
    if primary == 8 and "readonly" in msg:
        return True
    return ("database is locked" in msg) or ("database table is locked" in msg)


class SQLiteRepository:
    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        # 注意：不要在每次新建连接时执行 PRAGMA journal_mode=WAL！
        # 切换日志模式需要独占锁且部分场景不遵守 busy_timeout，高并发下易触发 database is locked。
        # 只在初始化建库时开启一次 WAL，常规连接仅设置 busy_timeout 等待写锁。
        conn.execute("PRAGMA busy_timeout=30000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    @contextmanager
    def _session(self):
        """注意：原生 with sqlite3.connect() 只提交事务不关闭连接！这里显式确保 close()，避免句柄泄漏。"""
        with self._lock:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def _init_schema(self) -> None:
        with self._session() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY,
                    customer_id TEXT NOT NULL,
                    customer_name TEXT NOT NULL,
                    item_title TEXT NOT NULL,
                    category TEXT NOT NULL,
                    unit_price REAL NOT NULL,
                    quantity INTEGER NOT NULL DEFAULT 1,
                    paid_amount REAL NOT NULL,
                    shipping_fee_paid REAL NOT NULL DEFAULT 0,
                    shipping_insurance INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    signed_days_ago INTEGER NOT NULL DEFAULT 3,
                    activated INTEGER NOT NULL DEFAULT 0,
                    logistics_status TEXT NOT NULL DEFAULT '',
                    refund_amount REAL NOT NULL DEFAULT 0,
                    version INTEGER NOT NULL DEFAULT 1
                );

                CREATE TABLE IF NOT EXISTS tickets (
                    ticket_id TEXT PRIMARY KEY,
                    order_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    quote_amount REAL NOT NULL,
                    status TEXT NOT NULL,
                    approver_id TEXT NOT NULL DEFAULT '',
                    idempotency_key TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    result_message TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS session_bindings (
                    session_id TEXT PRIMARY KEY,
                    customer_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_tickets_order ON tickets(order_id);
                CREATE INDEX IF NOT EXISTS idx_tickets_user ON tickets(user_id);
                """
            )
            conn.commit()

    # ---------------- 查询接口 ----------------

    def get_order(self, order_id: str) -> Order | None:
        oid = (order_id or "").strip().upper()
        with self._session() as conn:
            row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (oid,)).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["shipping_insurance"] = bool(d["shipping_insurance"])
        d["activated"] = bool(d["activated"])
        d["status"] = OrderStatus(d["status"])
        return Order(**d)

    def get_logistics(self, order_id: str) -> dict[str, Any]:
        order = self.get_order(order_id.strip().upper() if order_id else "")
        if order is None:
            return {"ok": False, "error_code": "ORDER_NOT_FOUND", "message": f"未找到订单 {order_id}"}
        # 根据订单状态模拟真实物流轨迹节点
        tracks = {
            OrderStatus.PAID: ["商家已接单，正在拣货打包"],
            OrderStatus.SHIPPED: ["【运输中】包裹已到达分拣中心", "商家仓库已揽收"],
            OrderStatus.COMPLETED: [f"包裹已签收（签收距今 {order.signed_days_ago} 天）", "派送员正在派送", "包裹到达派送网点"],
            OrderStatus.REFUNDED: ["售后退货已完成，订单已退款", f"包裹已签收（签收距今 {order.signed_days_ago} 天）"],
            OrderStatus.CLOSED: ["交易已关闭"],
        }[order.status]
        return {
            "ok": True,
            "order_id": order.order_id,
            "logistics_status": order.logistics_status,
            "latest_tracks": tracks,
        }

    def upsert_order(self, order: Order) -> None:
        with self._session() as conn:
            self._upsert_order_conn(conn, order)
            conn.commit()

    @staticmethod
    def _upsert_order_conn(conn: sqlite3.Connection, o: Order) -> None:
        conn.execute(
            """INSERT INTO orders (order_id, customer_id, customer_name, item_title, category, unit_price,
                quantity, paid_amount, shipping_fee_paid, shipping_insurance, status, signed_days_ago,
                activated, logistics_status, refund_amount, version)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(order_id) DO UPDATE SET
                 customer_id=excluded.customer_id, customer_name=excluded.customer_name,
                 item_title=excluded.item_title, category=excluded.category,
                 unit_price=excluded.unit_price, quantity=excluded.quantity,
                 paid_amount=excluded.paid_amount, shipping_fee_paid=excluded.shipping_fee_paid,
                 shipping_insurance=excluded.shipping_insurance, status=excluded.status,
                 signed_days_ago=excluded.signed_days_ago, activated=excluded.activated,
                 logistics_status=excluded.logistics_status, refund_amount=excluded.refund_amount,
                 version=excluded.version""",
            (
                o.order_id, o.customer_id, o.customer_name, o.item_title, o.category,
                o.unit_price, o.quantity, o.paid_amount, o.shipping_fee_paid,
                int(o.shipping_insurance), o.status.value, o.signed_days_ago,
                int(o.activated), o.logistics_status, o.refund_amount, o.version,
            ),
        )

    def list_orders(self, limit: int = 200) -> list[Order]:
        with self._session() as conn:
            rows = conn.execute("SELECT * FROM orders ORDER BY order_id LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["shipping_insurance"] = bool(d["shipping_insurance"])
            d["activated"] = bool(d["activated"])
            d["status"] = OrderStatus(d["status"])
            out.append(Order(**d))
        return out

    def list_tickets(self, order_id: str | None = None) -> list[Ticket]:
        sql = "SELECT * FROM tickets"
        args: tuple[Any, ...] = ()
        if order_id:
            sql += " WHERE order_id = ?"
            args = (order_id,)
        sql += " ORDER BY created_at DESC"
        with self._session() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [Ticket(**dict(r)) for r in rows]

    def get_ticket(self, ticket_id: str) -> Ticket | None:
        with self._session() as conn:
            row = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
        return Ticket(**dict(row)) if row else None

    # ---------------- 身份绑定（防横向越权 IDOR） ----------------

    @staticmethod
    def compute_ticket_id(session_id: str, order_id: str, reason: str) -> str:
        """同一售后请求生成确定性工单号，贯穿挂起卡片、审批恢复与最终入账，绝不因重试产生重复工单。"""
        key = f"{session_id}:{order_id.strip().upper()}:{reason}"
        return "TK" + uuid.uuid5(uuid.NAMESPACE_URL, key).hex[:10].upper()

    def bind_session_customer(self, session_id: str, customer_id: str) -> None:
        with self._session() as conn:
            conn.execute(
                """INSERT INTO session_bindings (session_id, customer_id, updated_at)
                   VALUES (?,?,?)
                   ON CONFLICT(session_id) DO UPDATE SET customer_id=excluded.customer_id, updated_at=excluded.updated_at""",
                (session_id, customer_id.strip().upper(), _now_iso()),
            )

    def get_session_customer(self, session_id: str) -> str:
        with self._session() as conn:
            row = conn.execute(
                "SELECT customer_id FROM session_bindings WHERE session_id = ?", (session_id,)
            ).fetchone()
        return str(row["customer_id"]) if row else ""

    def clear_session_binding(self, session_id: str) -> None:
        with self._session() as conn:
            conn.execute("DELETE FROM session_bindings WHERE session_id = ?", (session_id,))

    def list_customers(self) -> list[dict[str, Any]]:
        """从订单表聚合顾客列表，供演示工作台身份切换器使用。"""
        with self._session() as conn:
            rows = conn.execute(
                "SELECT customer_id, customer_name, COUNT(*) AS order_count FROM orders GROUP BY customer_id, customer_name ORDER BY customer_id"
            ).fetchall()
        return [dict(r) for r in rows]

    def get_customer_orders(self, customer_id: str) -> list[Order]:
        cid = (customer_id or "").strip().upper()
        with self._session() as conn:
            rows = conn.execute(
                "SELECT * FROM orders WHERE customer_id = ? ORDER BY order_id", (cid,)
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["shipping_insurance"] = bool(d["shipping_insurance"])
            d["activated"] = bool(d["activated"])
            d["status"] = OrderStatus(d["status"])
            out.append(Order(**d))
        return out

    def reset_business_data(self) -> None:
        """事务内清空工单与身份绑定并恢复初始演示订单（不删除 SQLite 文件，可在服务运行中安全调用）。"""
        demo = _builtin_demo_order_list()
        with self._session() as conn:
            conn.execute("DELETE FROM tickets")
            conn.execute("DELETE FROM session_bindings")
            for o in demo:
                self._upsert_order_conn(conn, o)

    # ---------------- 工单创建与状态流转 ----------------

    def create_pending_ticket(
        self,
        order_id: str,
        user_id: str,
        reason: str,
        quote: RefundQuote,
        session_id: str,
        idempotency_key: str | None = None,
        ticket_id: str | None = None,
    ) -> Ticket:
        oid = order_id.strip().upper()
        key = idempotency_key or f"{session_id}:{oid}:{reason}"
        tid = ticket_id or self.compute_ticket_id(session_id, oid, reason)
        now = _now_iso()
        ticket = Ticket(
            ticket_id=tid,
            order_id=oid,
            user_id=user_id,
            reason=reason,
            quote_amount=quote.total_refund,
            status="PENDING_APPROVAL" if quote.requires_human_approval else "APPROVED",
            idempotency_key=key,
            created_at=now,
            updated_at=now,
            result_message=quote.reason_summary,
        )
        with self._session() as conn:
            # 幂等键冲突时直接返回已有工单，绝不将已拒绝/已完成的工单降级回待审批
            existing = conn.execute(
                "SELECT * FROM tickets WHERE idempotency_key = ? OR ticket_id = ? LIMIT 1",
                (key, tid),
            ).fetchone()
            if existing:
                return Ticket(**dict(existing))
            conn.execute(
                """INSERT INTO tickets (ticket_id, order_id, user_id, reason, quote_amount, status,
                    approver_id, idempotency_key, created_at, updated_at, result_message)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    ticket.ticket_id, ticket.order_id, ticket.user_id, ticket.reason,
                    ticket.quote_amount, ticket.status, ticket.approver_id,
                    ticket.idempotency_key, ticket.created_at, ticket.updated_at, ticket.result_message,
                ),
            )
        return ticket

    def record_rejected_ticket(
        self,
        ticket_id: str,
        order_id: str,
        user_id: str,
        reason: str,
        quote_amount: float,
        approver_id: str,
        comment: str,
        cancelled: bool = False,
    ) -> Ticket:
        """写入拒绝/撤销审计记录（即便此前未建工单也会落库，保证审批全生命周期可追溯）。"""
        status = "CANCELLED" if cancelled else "REJECTED"
        key = f"{user_id}:{order_id}:{ticket_id}"
        msg = f"申请人撤销：{comment}" if cancelled else (f"主管拒绝：{comment}" if comment else "主管审批未通过")
        now = _now_iso()
        with self._session() as conn:
            existing = conn.execute("SELECT created_at FROM tickets WHERE ticket_id=?", (ticket_id,)).fetchone()
            created = existing["created_at"] if existing else now
            conn.execute(
                """INSERT INTO tickets (ticket_id, order_id, user_id, reason, quote_amount, status,
                    approver_id, idempotency_key, created_at, updated_at, result_message)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(ticket_id) DO UPDATE SET
                     status=excluded.status, approver_id=excluded.approver_id,
                     result_message=excluded.result_message, updated_at=excluded.updated_at""",
                (ticket_id, order_id, user_id, reason, quote_amount, status, approver_id, key, created, now, msg),
            )
        return self.get_ticket(ticket_id)  # type: ignore[return-value]

    def mark_ticket_rejected(self, ticket_id: str, approver_id: str, comment: str) -> Ticket | None:
        with self._session() as conn:
            conn.execute(
                "UPDATE tickets SET status='REJECTED', approver_id=?, result_message=?, updated_at=? WHERE ticket_id=?",
                (approver_id, f"主管拒绝：{comment}" if comment else "主管审批未通过", _now_iso(), ticket_id),
            )
        return self.get_ticket(ticket_id)

    # ---------------- 原子退款执行（核心幂等保证） ----------------

    def execute_refund_atomic(
        self,
        order_id: str,
        reason: str,
        user_id: str,
        auto_limit: float,
        estimated_return_shipping: float = 12.0,
        session_id: str = "default",
        approver_id: str = "system_auto",
        ticket_id_hint: str | None = None,
        customer_id: str = "",
        supervisor_ids: set[str] | frozenset[str] | None = None,
    ) -> dict[str, Any]:
        """执行原子退款（带瞬时并发故障自动重连重试的外层包装器）。

        遇到 SQLITE_BUSY / SQLITE_LOCKED / WAL 恢复窗口期的 SQLITE_READONLY 时，
        旧连接必然已回滚未提交任何变更，此处以递增退避间隔换全新连接完整重跑业务事务，
        每次重跑都会重新执行归属、审批白名单、已退款状态与乐观锁检查，绝不重复打款。
        """
        max_attempts = 5
        for attempt in range(max_attempts):
            try:
                return self._execute_refund_once(
                    order_id=order_id, reason=reason, user_id=user_id, auto_limit=auto_limit,
                    estimated_return_shipping=estimated_return_shipping, session_id=session_id,
                    approver_id=approver_id, ticket_id_hint=ticket_id_hint,
                    customer_id=customer_id, supervisor_ids=supervisor_ids,
                )
            except sqlite3.OperationalError as e:
                if not _is_transient_sqlite_error(e) or attempt >= max_attempts - 1:
                    logger.error("execute_refund_atomic 并发重试耗尽或不可重试错误 (order=%s): %s", order_id, e)
                    return {
                        "ok": False, "executed": False, "error_code": "INTERNAL_ERROR",
                        "message": f"退款事务并发冲突重试未成功（已安全回滚，未扣款）：{type(e).__name__}",
                    }
                time.sleep(0.03 * (attempt + 1))
        return {"ok": False, "executed": False, "error_code": "INTERNAL_ERROR", "message": "退款事务未执行。"}

    def _execute_refund_once(
        self,
        order_id: str,
        reason: str,
        user_id: str,
        auto_limit: float,
        estimated_return_shipping: float = 12.0,
        session_id: str = "default",
        approver_id: str = "system_auto",
        ticket_id_hint: str | None = None,
        customer_id: str = "",
        supervisor_ids: set[str] | frozenset[str] | None = None,
    ) -> dict[str, Any]:
        """在单个写事务内完成：身份非空校验 -> 归属校验 -> 复核政策与审批白名单 -> 原子扣减状态 -> 写工单。

        纵深防御说明：即便调用方绕过 LangGraph 直接调用仓储层，也必须满足：
        - customer_id / user_id 非空且与订单归属人一致（防匿名或 IDOR 越权）；
        - 显式审批人必须是 system_auto 或授权主管白名单成员（防审计伪造）；
        - 超出自动审批额度的打款必须持有白名单主管身份（防绕过审批直接打大额）。

        返回值包含 `executed`（本次是否真实发生了打款）与 `idempotent_replay`（是否幂等拦截）。
        """
        if supervisor_ids is None:
            supervisor_ids = {x.strip() for x in os.environ.get("SUPERVISOR_OPEN_IDS", "").split(",") if x.strip()}
        approver = (approver_id or "").strip() or "system_auto"
        oid = (order_id or "").strip().upper()
        now = _now_iso()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (oid,)).fetchone()
                if row is None:
                    conn.rollback()
                    return {"ok": False, "executed": False, "error_code": "ORDER_NOT_FOUND", "message": f"订单 {order_id} 不存在。"}

                d = dict(row)
                d["shipping_insurance"] = bool(d["shipping_insurance"])
                d["activated"] = bool(d["activated"])
                d["status"] = OrderStatus(d["status"])
                order = Order(**d)

                # 防线 0a：身份非空硬校验（空身份绝不跳过归属比对，防匿名绕过）
                requester_identity = (customer_id or user_id or "").strip()
                if not requester_identity:
                    conn.rollback()
                    return {
                        "ok": False,
                        "executed": False,
                        "error_code": "IDENTITY_REQUIRED",
                        "order_id": oid,
                        "message": "安全拦截：缺少可信顾客身份标识（customer_id/user_id 为空），拒绝执行退款写操作（防匿名越权）。",
                    }
                # 防线 0b：订单归属校验（防横向越权 IDOR：知道别人订单号也不能退别人的钱）
                if order.customer_id.upper() != requester_identity.upper():
                    conn.rollback()
                    return {
                        "ok": False,
                        "executed": False,
                        "error_code": "ORDER_OWNERSHIP_MISMATCH",
                        "order_id": oid,
                        "message": (
                            f"安全拦截：订单 {oid} 不属于当前顾客账号（归属顾客 {order.customer_id}），"
                            "退款仅限订单本人办理，请勿尝试越权代退。"
                        ),
                    }

                # 防线 1：订单已退款状态原子拦截（即便并发请求也只有一个能走到 COMMIT）
                if order.status == OrderStatus.REFUNDED:
                    existing_tk = conn.execute(
                        "SELECT * FROM tickets WHERE order_id=? AND status IN ('COMPLETED','AUTO_COMPLETED') ORDER BY created_at LIMIT 1",
                        (oid,),
                    ).fetchone()
                    conn.rollback()
                    return {
                        "ok": False,
                        "executed": False,
                        "idempotent_replay": True,
                        "status": "already_refunded",
                        "error_code": "ALREADY_REFUNDED",
                        "order_id": oid,
                        "ticket_id": existing_tk["ticket_id"] if existing_tk else "",
                        "message": f"该订单已于此前完成退款（{order.refund_amount} 元），本次请求被防重复机制自动拦截，未重复扣款。",
                    }

                # 防线 2：服务端实时重算政策与金额（完全忽略任何外部传入的金额）
                fresh_quote = quote_refund(order, reason, auto_limit, estimated_return_shipping)
                if not fresh_quote.eligible:
                    conn.rollback()
                    return {
                        "ok": False,
                        "executed": False,
                        "error_code": fresh_quote.error_code,
                        "policy_clause": fresh_quote.policy_clause,
                        "message": fresh_quote.reason_summary,
                    }

                # 防线 2b：审批权限与身份防伪造硬校验（在事务内、扣减订单状态前执行）
                if approver != "system_auto" and approver not in supervisor_ids:
                    conn.rollback()
                    return {
                        "ok": False,
                        "executed": False,
                        "error_code": "UNAUTHORIZED_APPROVER",
                        "order_id": oid,
                        "message": f"安全拦截：审批人 {approver} 不在授权主管白名单内，拒绝冒用主管名义执行或记账。",
                    }
                if fresh_quote.requires_human_approval and approver not in supervisor_ids:
                    conn.rollback()
                    return {
                        "ok": False,
                        "executed": False,
                        "error_code": "APPROVAL_REQUIRED",
                        "order_id": oid,
                        "amount": fresh_quote.total_refund,
                        "message": (
                            f"安全拦截：本单应退总额 {fresh_quote.total_refund} 元超过自动审批额度 {auto_limit} 元，"
                            "必须由白名单主管审批授权（approver_id 为有效主管 ID）才能打款，system_auto/匿名/非授权身份均不可执行。"
                        ),
                    }

                # 防线 3：带前置条件的状态更新 + 乐观锁版本号递增
                cur = conn.execute(
                    """UPDATE orders SET status=?, refund_amount=?, logistics_status=?, version=version+1
                       WHERE order_id=? AND status != 'REFUNDED'""",
                    (OrderStatus.REFUNDED.value, fresh_quote.total_refund, "售后退款已完成", oid),
                )
                if cur.rowcount != 1:
                    conn.rollback()
                    return {
                        "ok": False, "executed": False, "idempotent_replay": True,
                        "error_code": "ALREADY_REFUNDED", "message": "并发冲突：该订单已被其他流程退款。",
                    }

                status_label = "COMPLETED" if fresh_quote.requires_human_approval else "AUTO_COMPLETED"
                idem_key = f"{session_id}:{oid}:{reason}"
                tk_id = ticket_id_hint or ("TK" + uuid.uuid5(uuid.NAMESPACE_URL, idem_key).hex[:10].upper())
                msg = (
                    f"退款成功：实退 {fresh_quote.total_refund} 元已原路退回"
                    + (f"（主管 {approver} 审批通过）。" if approver != "system_auto" else "（符合自动办理规则）。")
                )
                conn.execute(
                    """INSERT INTO tickets (ticket_id, order_id, user_id, reason, quote_amount, status,
                        approver_id, idempotency_key, created_at, updated_at, result_message)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(ticket_id) DO UPDATE SET
                         status=excluded.status, approver_id=excluded.approver_id,
                         user_id=excluded.user_id, quote_amount=excluded.quote_amount,
                         reason=excluded.reason,
                         result_message=excluded.result_message, updated_at=excluded.updated_at""",
                    (
                        tk_id, oid, requester_identity, reason, fresh_quote.total_refund, status_label,
                        approver, idem_key, now, now, msg,
                    ),
                )
                conn.commit()
                return {
                    "ok": True,
                    "executed": True,
                    "idempotent_replay": False,
                    "status": "success",
                    "order_id": oid,
                    "ticket_id": tk_id,
                    "refund_amount": fresh_quote.total_refund,
                    "shipping_compensation": fresh_quote.shipping_compensation,
                    "insurance_payout": fresh_quote.insurance_payout,
                    "policy_clause": fresh_quote.policy_clause,
                    "approver_id": approver,
                    "message": msg + fresh_quote.reason_summary,
                }
            except sqlite3.OperationalError as e:
                conn.rollback()
                if _is_transient_sqlite_error(e):
                    raise  # 抛给外层包装器关闭旧连接并换全新连接重试
                logger.exception("execute_refund_atomic 数据库异常已回滚 (order=%s): %s", oid, e)
                return {"ok": False, "executed": False, "error_code": "INTERNAL_ERROR", "message": f"退款数据库异常已回滚：{type(e).__name__}"}
            except Exception as e:
                conn.rollback()
                logger.exception("execute_refund_atomic 事务异常已回滚 (order=%s): %s", oid, e)
                return {"ok": False, "executed": False, "error_code": "INTERNAL_ERROR", "message": f"退款事务异常已回滚：{type(e).__name__}"}
            finally:
                conn.close()

    def count_orders(self) -> int:
        with self._session() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0])


_repo_singleton: SQLiteRepository | None = None


def get_repository() -> SQLiteRepository:
    """全局单例（确保 stdio MCP 子进程与主进程访问同一个本地 SQLite 文件）。"""
    global _repo_singleton
    if _repo_singleton is None:
        s = get_settings()
        _repo_singleton = SQLiteRepository(s.sqlite_path)
        # 首次启动若为空表，自动写入内置演示订单，确保用户开箱即问即有数据
        if _repo_singleton.count_orders() == 0:
            seed_builtin_demo_orders(_repo_singleton)
    return _repo_singleton


def seed_builtin_demo_orders(repo: SQLiteRepository) -> list[Order]:
    """内置 12 笔精心设计的演示订单，覆盖所有典型业务分支（另有脚本可生成 200 笔）。"""
    demo = _builtin_demo_order_list()
    for o in demo:
        repo.upsert_order(o)
    return demo


def _builtin_demo_order_list() -> list[Order]:
    return [
        # 小额耳机质量问题（在 15 天内，≤200 自动退款）
        Order(order_id="ORD100001", customer_id="U001", customer_name="林晓", item_title="SoundPods 无线蓝牙耳机", category="digital",
              unit_price=169.0, paid_amount=169.0, shipping_fee_paid=0.0, shipping_insurance=True, status=OrderStatus.COMPLETED, signed_days_ago=5, activated=True),
        # 大额耳机质量问题（>200 触发主管审批）
        Order(order_id="ORD100002", customer_id="U001", customer_name="林晓", item_title="StudioPro 头戴降噪耳机", category="digital",
              unit_price=899.0, paid_amount=899.0, shipping_fee_paid=0.0, shipping_insurance=True, status=OrderStatus.COMPLETED, signed_days_ago=6, activated=True),
        # 拆封激活后七天无理由（拒绝，POL-103）
        Order(order_id="ORD100003", customer_id="U002", customer_name="王浩", item_title="AirBuds 半入耳耳机", category="digital",
              unit_price=299.0, paid_amount=299.0, shipping_fee_paid=0.0, shipping_insurance=False, status=OrderStatus.COMPLETED, signed_days_ago=3, activated=True),
        # 超 7 天非质量无理由（拒绝，POL-102）
        Order(order_id="ORD100004", customer_id="U003", customer_name="张伟", item_title="机械键盘 87 键", category="digital",
              unit_price=249.0, paid_amount=249.0, shipping_fee_paid=8.0, shipping_insurance=False, status=OrderStatus.COMPLETED, signed_days_ago=12, activated=False),
        # 超 15 天质量问题但保修期内（走保修，不直接退，POL-202）
        Order(order_id="ORD100005", customer_id="U004", customer_name="陈静", item_title="便携榨汁机", category="appliance",
              unit_price=199.0, paid_amount=199.0, shipping_fee_paid=0.0, shipping_insurance=False, status=OrderStatus.COMPLETED, signed_days_ago=22, activated=True),
        # 小额服饰 7 天无理由（自动退款）
        Order(order_id="ORD100006", customer_id="U005", customer_name="赵敏", item_title="纯棉宽松短袖T恤", category="general",
              unit_price=99.0, paid_amount=99.0, shipping_fee_paid=6.0, shipping_insurance=True, status=OrderStatus.COMPLETED, signed_days_ago=2, activated=False),
        # 绕过阈值测试单：商品 198 + 运费补偿 8 = 206 > 200 必须审批！
        Order(order_id="ORD100007", customer_id="U006", customer_name="刘洋", item_title="保温杯 500ml", category="general",
              unit_price=198.0, paid_amount=198.0, shipping_fee_paid=0.0, shipping_insurance=False, status=OrderStatus.COMPLETED, signed_days_ago=4, activated=False),
        # 未发货极速退款
        Order(order_id="ORD100008", customer_id="U007", customer_name="孙丽", item_title="北欧风台灯", category="general",
              unit_price=159.0, paid_amount=159.0, shipping_fee_paid=10.0, shipping_insurance=False, status=OrderStatus.PAID, signed_days_ago=-1),
        # 非数码 30 天内质量问题
        Order(order_id="ORD100009", customer_id="U008", customer_name="周杰", item_title="不粘锅炒锅", category="general",
              unit_price=219.0, paid_amount=219.0, shipping_fee_paid=0.0, shipping_insurance=True, status=OrderStatus.COMPLETED, signed_days_ago=18, activated=False),
        # 已退款终态订单（测试重复退款幂等拦截）
        Order(order_id="ORD100010", customer_id="U009", customer_name="吴倩", item_title="桌面加湿器", category="appliance",
              unit_price=129.0, paid_amount=129.0, shipping_fee_paid=0.0, shipping_insurance=False, status=OrderStatus.REFUNDED, signed_days_ago=3, activated=True, refund_amount=129.0),
        # 已激活但未超 7 天无理由被拒后，补充质量故障可转 POL-201 的单子
        Order(order_id="ORD100011", customer_id="U010", customer_name="郑爽", item_title="智能运动手表", category="digital",
              unit_price=1299.0, paid_amount=1299.0, shipping_fee_paid=0.0, shipping_insurance=True, status=OrderStatus.COMPLETED, signed_days_ago=9, activated=True),
        # 发货途中订单（未签收）
        Order(order_id="ORD100012", customer_id="U011", customer_name="冯远", item_title="人体工学靠垫", category="general",
              unit_price=179.0, paid_amount=179.0, shipping_fee_paid=0.0, shipping_insurance=False, status=OrderStatus.SHIPPED, signed_days_ago=-1, logistics_status="运输中"),
    ]
