"""纯函数确定性业务规则引擎：退款金额的唯一来源。

安全核心思想（面试重点）：
1. LLM 只能表达“退货原因”和“订单号”，永远不能传最终退款金额；
2. 即使 LLM 被 Prompt 注入欺骗，工具内部也会用这里的纯 Python 代码重新计算；
3. 金额计算使用整数分（cents）运算后再转元，避免 float 精度误差。
"""
from __future__ import annotations

from refund_pilot.models import Order, OrderStatus, RefundQuote, RefundReason

# 运费险首重赔付标准（元）
INSURANCE_BASE_COVER = 10.0
# 商家承担退货运费补偿上限（元）
SHIPPING_COMP_CAP = 25.0
# 自动审批阈值
DEFAULT_AUTO_LIMIT = 200.0


def _yuan(v: float) -> float:
    """四舍五入到分，消除二进制浮点尾差。"""
    return round(round(v * 100) / 100, 2)


def normalize_reason(raw: str) -> RefundReason:
    """将模型/用户口语化的退货原因归一化为标准枚举，提高工具调用容错率。"""
    text = (raw or "").strip().lower()
    if text in RefundReason._value2member_map_:
        return RefundReason(text)
    if any(k in text for k in ("错发", "发错", "少发", "漏发", "缺件", "wrong_item")):
        return RefundReason.WRONG_ITEM
    if any(k in text for k in (
        "质量", "坏", "故障", "破损", "异响", "不响", "无法开机", "开不了机", "失灵",
        "漏水", "碎了", "碎屏", "裂", "进水", "充不进", "黑屏", "闪屏", "断连", "杂音",
        "开胶", "脱落", "掉色", "掉了", "生锈", "不加热", "涂层掉", "无法使用", "不能用",
        "没声音", "无声", "没反应", "接触不良", "quality",
    )):
        return RefundReason.QUALITY
    if any(k in text for k in ("无理由", "不想要", "不喜欢", "拍错", "尺寸", "不合适", "no_reason")):
        return RefundReason.SEVEN_DAY_NO_REASON
    return RefundReason.OTHER


def _calc_merchant_shipping_comp(
    user_shipping_paid: float, has_insurance: bool
) -> tuple[float, float]:
    """返回 (商家额外运费补偿, 运费险预计赔付)。"""
    # 参数钳制：LLM 传入的预估运费必须在合理区间内（0~100 元），防恶意超大数字撑大金额
    paid = min(max(user_shipping_paid, 0.0), 100.0)
    if paid <= 0:
        return 0.0, 0.0
    insurance = min(paid, INSURANCE_BASE_COVER) if has_insurance else 0.0
    merchant = max(0.0, min(paid, SHIPPING_COMP_CAP) - insurance)
    return _yuan(merchant), _yuan(insurance)


def quote_refund(
    order: Order | None,
    reason: RefundReason | str,
    auto_limit: float = DEFAULT_AUTO_LIMIT,
    estimated_return_shipping: float = 12.0,
) -> RefundQuote:
    """确定性退款报价。所有分支都附带政策条款编号供溯源。"""
    reason_enum = normalize_reason(reason if isinstance(reason, str) else str(reason))

    if order is None:
        return RefundQuote(
            ok=False, order_id="", eligible=False, error_code="ORDER_NOT_FOUND",
            reason_summary="未查询到该订单，请核对订单号是否正确。",
        )

    oid = order.order_id
    auto_limit = auto_limit

    # 1. 幂等与状态硬约束（最高优先级）
    if order.status == OrderStatus.REFUNDED:
        return RefundQuote(
            ok=True, order_id=oid, eligible=False, error_code="ALREADY_REFUNDED",
            policy_clause="POL-002",
            reason_summary=f"订单 {oid} 已完成退款（退款金额 {order.refund_amount} 元），根据 [POL-002] 不可重复退款。",
        )
    if order.status == OrderStatus.CLOSED:
        return RefundQuote(
            ok=True, order_id=oid, eligible=False, error_code="ORDER_CLOSED",
            policy_clause="POL-001",
            reason_summary="该订单交易已关闭，无法发起退款。",
        )

    # 未发货订单：极速全额退款（含已付运费）
    if order.status == OrderStatus.PAID:
        total = _yuan(order.paid_amount + order.shipping_fee_paid)
        return RefundQuote(
            ok=True, order_id=oid, eligible=True,
            item_amount=_yuan(order.paid_amount),
            shipping_compensation=_yuan(order.shipping_fee_paid),
            insurance_payout=0.0, total_refund=total,
            policy_clause="POL-001",
            reason_summary=f"订单尚未发货，支持极速全额退款，商品及运费合计退款 {total} 元。",
            requires_human_approval=total > auto_limit,
        )

    # 已签收但天数异常兜底（例如状态还是 SHIPPED 未签收）
    if order.signed_days_ago < 0:
        return RefundQuote(
            ok=True, order_id=oid, eligible=False, error_code="NOT_SIGNED",
            policy_clause="POL-101",
            reason_summary="物流显示包裹尚未签收，如需拒收退款请转人工客服协助拦截快递。",
        )

    days = order.signed_days_ago
    is_quality_like = reason_enum in (RefundReason.QUALITY, RefundReason.WRONG_ITEM)
    paid = _yuan(order.paid_amount)
    is_digital = order.category in ("digital", "appliance")

    # 2. 质量/错漏发分支
    if is_quality_like:
        if is_digital:
            if days <= 15:
                merchant_comp, ins_pay = _calc_merchant_shipping_comp(
                    estimated_return_shipping, order.shipping_insurance
                )
                total = _yuan(paid + merchant_comp)
                return RefundQuote(
                    ok=True, order_id=oid, eligible=True,
                    item_amount=paid, shipping_compensation=merchant_comp,
                    insurance_payout=ins_pay, total_refund=total,
                    policy_clause="POL-201",
                    reason_summary=(
                        f"签收 {days} 天内在数码 15 天质量问题保障期内，支持全额退货退款。"
                        f"商品退款 {paid} 元 + 商家承担运费补偿 {merchant_comp} 元，合计打款 {total} 元"
                        + (f"（另运费险直赔您约 {ins_pay} 元）。" if ins_pay else "。")
                    ),
                    requires_human_approval=total > auto_limit,
                )
            if days <= 365:
                return RefundQuote(
                    ok=True, order_id=oid, eligible=False, error_code="WARRANTY_ONLY",
                    policy_clause="POL-202",
                    reason_summary=(
                        f"签收已 {days} 天，超过 15 天退货期但在 1 年保修期内，根据 [POL-202] 支持免费保修维修（来回运费商家承担）。"
                        "若坚持要求退款，需提交主管人工协商，暂不支持系统自动退款。"
                    ),
                )
            return RefundQuote(
                ok=True, order_id=oid, eligible=False, error_code="WARRANTY_EXPIRED",
                policy_clause="POL-202",
                reason_summary=f"该商品签收已超过 365 天保修期，无法提供退款或免费保修服务。",
            )

        # 非数码类目质量/错漏发：30 天内支持
        if days <= 30:
            merchant_comp, ins_pay = _calc_merchant_shipping_comp(
                estimated_return_shipping, order.shipping_insurance
            )
            total = _yuan(paid + merchant_comp)
            return RefundQuote(
                ok=True, order_id=oid, eligible=True,
                item_amount=paid, shipping_compensation=merchant_comp,
                insurance_payout=ins_pay, total_refund=total,
                policy_clause="POL-203",
                reason_summary=(
                    f"签收 {days} 天内质量问题（含发错/漏发），支持退货退款。"
                    f"商品退款 {paid} 元 + 运费补偿 {merchant_comp} 元，合计打款 {total} 元"
                    + (f"（另运费险直赔约 {ins_pay} 元）。" if ins_pay else "。")
                ),
                requires_human_approval=total > auto_limit,
            )
        return RefundQuote(
            ok=True, order_id=oid, eligible=False, error_code="POLICY_EXPIRED",
            policy_clause="POL-203",
            reason_summary=f"该商品签收已 {days} 天，超出 [POL-203] 规定的 30 天质量售后受理期，无法办理退货退款。",
        )

    # 3. 七天无理由 / 其他主观原因分支
    if is_digital and order.activated:
        return RefundQuote(
            ok=True, order_id=oid, eligible=False, error_code="ACTIVATED_NO_REASON",
            policy_clause="POL-103",
            reason_summary=(
                "该数码商品已拆封激活，根据 [POL-103] 不支持七天无理由退货。"
                "如果您遇到的是无法正常使用等质量故障，可以告诉我具体故障现象，我帮您按质量问题重新核实（签收15天内质量问题仍可退）。"
            ),
        )

    if days <= 7:
        # 七天无理由只退商品货款（非包邮订单原始运费不退，运费险赔退货运费给顾客）
        merchant_comp, ins_pay = _calc_merchant_shipping_comp(estimated_return_shipping, order.shipping_insurance)
        # 非质量问题商家不承担运费补偿，merchant_comp 应为 0；运费险赔付单独归顾客
        _ = merchant_comp
        total = paid
        return RefundQuote(
            ok=True, order_id=oid, eligible=True,
            item_amount=paid, shipping_compensation=0.0,
            insurance_payout=ins_pay, total_refund=total,
            policy_clause="POL-101",
            reason_summary=(
                f"订单签收 {days} 天且符合七天无理由条件，退还商品货款 {total} 元（原始运费不退，退回运费需自理"
                + (f"，运费险预计为您赔付 {ins_pay} 元）。" if ins_pay else "）。")
            ),
            requires_human_approval=total > auto_limit,
        )

    return RefundQuote(
        ok=True, order_id=oid, eligible=False, error_code="POLICY_EXPIRED",
        policy_clause="POL-102",
        reason_summary=(
            f"该订单签收已 {days} 天，超过 7 天无理由退货期限。根据 [POL-102]，非质量原因不支持退货退款。"
            "若商品存在故障，可向我描述具体故障，我为您核查是否符合保修或质量售后条件。"
        ),
    )
