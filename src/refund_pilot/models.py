"""核心业务 Pydantic 模型：所有工具入参/出参的强类型契约。"""
from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class OrderStatus(str, Enum):
    PAID = "PAID"                  # 待发货
    SHIPPED = "SHIPPED"            # 已发货/运输中
    COMPLETED = "COMPLETED"        # 已签收（售后生命周期内）
    REFUNDED = "REFUNDED"          # 已退款（终态，防重核心）
    CLOSED = "CLOSED"              # 交易关闭


class RefundReason(str, Enum):
    QUALITY = "quality"                    # 质量问题（故障、破损、功能异常）
    SEVEN_DAY_NO_REASON = "no_reason"      # 7天无理由
    WRONG_ITEM = "wrong_item"              # 发错货/少发漏发
    OTHER = "other"                        # 其他主观原因


class Order(BaseModel):
    order_id: str
    customer_id: str
    customer_name: str
    item_title: str
    category: str                  # digital / appliance / general
    unit_price: float
    quantity: int = 1
    paid_amount: float             # 实付金额
    shipping_fee_paid: float = 0.0 # 下单时支付的运费
    shipping_insurance: bool = False  # 是否购买运费险
    status: OrderStatus = OrderStatus.COMPLETED
    signed_days_ago: int = 3       # 签收距业务当前日期的天数（未签收则为 None 语义，用 -1 表示未签收）
    activated: bool = False        # 数码产品是否已拆封激活
    logistics_status: str = "已签收"
    refund_amount: float = 0.0     # 已退金额
    version: int = 1               # 乐观锁版本号（幂等与并发控制）


class RefundQuote(BaseModel):
    """确定性退款报价单——金额只能由这里产生，绝不接受模型口算。"""
    ok: bool
    order_id: str
    eligible: bool = False
    item_amount: float = 0.0               # 商品货款退款金额（原路退回）
    shipping_compensation: float = 0.0     # 商家承担的退货运费补偿（随货款一并原路打款）
    insurance_payout: float = 0.0          # 预计由运费险公司直接赔付给顾客的金额（不计入商家打款）
    total_refund: float = 0.0              # 本次系统实际打款总额 = item_amount + shipping_compensation
    policy_clause: str = ""                # 命中的政策条款编号（强制溯源）
    reason_summary: str = ""               # 面向顾客的解释口径
    requires_human_approval: bool = False  # 是否超过自动审批阈值
    error_code: str = ""                   # 业务错误码（如 ALREADY_REFUNDED / POLICY_EXPIRED）


class Ticket(BaseModel):
    ticket_id: str
    order_id: str
    user_id: str                           # 发起售后的用户标识（飞书 open_id 或 CLI 用户）
    reason: str
    quote_amount: float
    status: str                            # PENDING_APPROVAL / APPROVED / REJECTED / COMPLETED / FAILED / AUTO_COMPLETED
    approver_id: str = ""                  # 实际审批人 open_id（强审计）
    idempotency_key: str                   # 唯一幂等键：order_id + reason + 会话业务键
    created_at: str
    updated_at: str
    result_message: str = ""


class ApprovalRequest(BaseModel):
    """interrupt 抛出给外层的审批请求载荷。"""
    order_id: str
    ticket_id: str
    total_refund: float
    item_title: str
    reason_summary: str
    policy_clause: str
    requester_user_id: str
    tool_call_id: str


class ApprovalDecision(BaseModel):
    """外部 resume 传入的审批决定。"""
    approved: bool
    approver_id: str
    comment: str = ""
    # 用于拒绝时不重复执行工具，直接回填 ToolMessage


class ToolTraceRecord(BaseModel):
    session_id: str
    timestamp: str
    event_type: str                        # user_input / tool_call / tool_result / approval_pending / approval_resolved / final_reply / error
    detail: dict[str, Any] = Field(default_factory=dict)
