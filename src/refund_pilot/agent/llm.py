"""LLM 工厂：生产使用 DeepSeek / Qwen（OpenAI 兼容协议），离线测试/演示兜底使用确定性脚本模型。"""
from __future__ import annotations

import json
import re
import uuid
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_openai import ChatOpenAI

from refund_pilot.agent.tool_guard import unwrap_tool_output
from refund_pilot.config import Settings, get_settings


def build_llm(settings: Settings | None = None) -> BaseChatModel:
    s = settings or get_settings()
    if not s.llm_api_key:
        raise ValueError(
            "未配置 LLM_API_KEY。请在 .env 中填入 DeepSeek 或阿里云百炼 API Key；"
            "如果想先无 Key 离线体验流程，可加上 --mock-llm 参数运行。"
        )
    return ChatOpenAI(
        model=s.llm_model,
        api_key=s.llm_api_key,
        base_url=s.llm_base_url,
        temperature=s.llm_temperature,
        max_tokens=1200,
        timeout=45.0,
        max_retries=2,
    )


def _make_ai_tool_calls(calls: list[tuple[str, dict[str, Any]]]) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[
            {"name": name, "args": args, "id": f"call_{uuid.uuid4().hex[:10]}", "type": "tool_call"}
            for name, args in calls
        ],
    )


def _extract_order_id(text: str) -> str | None:
    m = re.search(r"\b(ORD\d{6})\b", text, re.IGNORECASE)
    return m.group(1).upper() if m else None


class OfflineScriptedChatModel(BaseChatModel):
    """确定性脚本模型（不访问外网、零 Token 费用）。

    两个用途（README 与简历中须诚实区分，不要把它的分数当真实大模型指标）：
    1. 单元测试：保证 CI 在无 API Key 环境下确定性验证状态机、HITL 中断恢复与防重逻辑；
    2. 面试现场保底演示：遇到网络抖动/API 欠费，一键切换 `--mock-llm` 流畅演示业务闭环。
    """

    model_config = {"extra": "allow"}

    @property
    def _llm_type(self) -> str:
        return "offline-scripted-refund-agent"

    def bind_tools(self, tools: Any, **kwargs: Any) -> "OfflineScriptedChatModel":
        return self

    def _generate(self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        # 找到本轮最后一条用户消息及其之后的所有 ToolMessage
        last_human_idx = -1
        for i in range(len(messages) - 1, -1, -1):
            if isinstance(messages[i], HumanMessage):
                last_human_idx = i
                break
        user_text = str(messages[last_human_idx].content) if last_human_idx >= 0 else ""
        # 多轮槽位补齐：若本轮用户只说了“帮我退了”没带订单号，回看历史最近提到过的订单号
        order_id_ctx = _extract_order_id(user_text)
        if not order_id_ctx:
            for m in reversed(messages[:max(last_human_idx, 0)]):
                if isinstance(m, HumanMessage):
                    oid_prev = _extract_order_id(str(m.content))
                    if oid_prev:
                        order_id_ctx = oid_prev
                        break
        turn_msgs = messages[last_human_idx + 1:] if last_human_idx >= 0 else messages

        tool_outputs: dict[str, list[dict[str, Any]]] = {}
        called_names: list[str] = []
        for m in turn_msgs:
            if isinstance(m, ToolMessage):
                called_names.append(m.name or "")
                raw = m.content if isinstance(m.content, str) else json.dumps(m.content, ensure_ascii=False)
                raw = unwrap_tool_output(raw)
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        tool_outputs.setdefault(m.name or "", []).append(parsed)
                except (json.JSONDecodeError, TypeError):
                    pass

        # 意图继承：当前轮没出现退款关键词，但最近 3 轮顾客明确说过要退货/退款且正在给订单信息，则继承退款意图
        recent_humans = [str(m.content) for m in messages[:max(last_human_idx + 1, 0)] if isinstance(m, HumanMessage)][-3:]
        intent_keys = (
            "退", "退款", "退货", "不想要", "不要了", "退掉", "取消订单", "拒收",
            "坏了", "不响", "没声音", "没反应", "质量", "售后", "破损", "退款到账", "办理",
        )
        refund_intent = any(k in user_text for k in intent_keys) or (
            any(k in h for h in recent_humans for k in intent_keys) and order_id_ctx is not None
        )
        logistics_intent = any(k in user_text for k in ("物流", "快递", "到哪了", "发货", "运单", "什么时候到"))

        msg = self._decide(user_text, tool_outputs, called_names, order_id_ctx, refund_intent, logistics_intent)
        return ChatResult(generations=[ChatGeneration(message=msg)])

    def _decide(
        self, user_text: str, outputs: dict[str, list[dict[str, Any]]], called: list[str],
        order_id_ctx: str | None = None, refund_intent: bool = False, logistics_intent: bool = False,
    ) -> AIMessage:
        order_id = order_id_ctx or _extract_order_id(user_text)

        # A. 明确订单相关意图
        if order_id:
            # 1. 尚未查订单 -> 先 get_order
            if "get_order" not in called:
                return _make_ai_tool_calls([("get_order", {"order_id": order_id})])

            order_res = outputs.get("get_order", [{}])[-1]
            if not order_res.get("ok"):
                return AIMessage(content=order_res.get("message", "抱歉，没有查到该订单，请您核对订单号是否正确。"))

            # 2. 物流查询
            if logistics_intent and not refund_intent:
                if "get_logistics" not in called:
                    return _make_ai_tool_calls([("get_logistics", {"order_id": order_id})])
                log_res = outputs.get("get_logistics", [{}])[-1]
                tracks = "；".join(log_res.get("latest_tracks", []))
                return AIMessage(content=f"您的订单 {order_id} 当前物流状态：{log_res.get('logistics_status', '')}。最新轨迹：{tracks}。")

            # 3. 政策咨询但未明确要求办理退款
            policy_only = any(k in user_text for k in ("规定", "政策", "规则", "条款")) and "帮我" not in user_text and "申请" not in user_text
            if policy_only:
                if "search_policy" not in called:
                    return _make_ai_tool_calls([("search_policy", {"query": user_text})])
                return self._summarize_policy(outputs)

            # 4. 退款办理主链路
            if refund_intent:
                # 若用户明确提到“不要了/无理由”且订单已激活，先走 calc 也能拿到准确规则，无需猜测
                if "calc_refund" not in called:
                    return _make_ai_tool_calls([("calc_refund", {"order_id": order_id, "reason": user_text})])
                quote = outputs.get("calc_refund", [{}])[-1]
                if not quote.get("eligible"):
                    clause = str(quote.get("policy_clause") or "")
                    tag = f"{clause}：" if clause else ""
                    prefix = f"根据 {tag}" if tag else ""
                    return AIMessage(content=f"{prefix}{quote.get('reason_summary', '当前不符合自动退款条件。')}")

                if "execute_refund" not in called:
                    # 注意：模型只传 order_id 与 reason，绝不传金额！
                    return _make_ai_tool_calls([("execute_refund", {"order_id": order_id, "reason": quote.get("normalized_reason", "quality")})])

                exec_res = outputs.get("execute_refund", [{}])[-1]
                if exec_res.get("status") == "cancelled":
                    return AIMessage(content=f"您订单 {order_id} 的退款申请已按您的要求撤销，未产生任何扣款或退款。如后续需要办理，随时可以告诉我。")
                if exec_res.get("status") == "rejected":
                    return AIMessage(content=f"很抱歉，您订单 {order_id} 的退款申请经主管审批未通过。{exec_res.get('message', '')} 如您有疑问，我可以为您转接人工客服进一步核实。")
                if exec_res.get("executed"):
                    ins = exec_res.get("insurance_payout", 0)
                    extra = f" 此外您的运费险预计由保险赔付 {ins} 元（以保险到账为准）。" if ins else ""
                    return AIMessage(content=f"已为您办理退款：订单 {order_id} 退款 {exec_res.get('refund_amount')} 元已原路退回原支付账户（工单号 {exec_res.get('ticket_id')}）。{extra} 请注意查收。")
                return AIMessage(content=exec_res.get("message", "很抱歉，本次退款未能完成，已为您转人工客服跟进。"))

            # 仅查订单状态
            status_map = {"PAID": "待发货", "SHIPPED": "运输中", "COMPLETED": "已签收", "REFUNDED": "已退款", "CLOSED": "已关闭"}
            st = status_map.get(order_res.get("status"), order_res.get("status"))
            return AIMessage(content=f"查询到您的订单 {order_id}（{order_res.get('item_title')}，实付 {order_res.get('paid_amount')} 元）当前状态为：{st}。请问需要我帮您办理退货退款或查询物流吗？")

        # B. 无订单号：区分政策咨询 vs 缺订单号的退款申请
        is_policy_question = (
            any(k in user_text for k in ("吗", "政策", "规定", "规则", "条款", "怎么", "什么条件", "多少"))
            and not ("帮我退" in user_text or "给我退" in user_text)
        )
        if refund_intent and not is_policy_question:
            if "search_policy" in called:
                # 已经查过政策则汇总说明，不陷入循环
                return AIMessage(content="办理退货退款需要核对您的具体订单。请提供订单号（格式如 ORD100001），我查询订单状态后为您核算退款方案。")
            # 先查一下政策库以便附带通用说明，随后引导提供订单号
            return _make_ai_tool_calls([("search_policy", {"query": user_text or "退货退款申请条件"})])
        if "search_policy" not in called:
            return _make_ai_tool_calls([("search_policy", {"query": user_text or "七天无理由退货政策"})])
        if refund_intent and not order_id and not is_policy_question:
            return AIMessage(
                content="您好，办理具体订单退款前需要核实订单信息。请提供您的订单号（格式如 ORD100001），我马上为您查询处理！"
            )
        return self._summarize_policy(outputs)

    @staticmethod
    def _summarize_policy(outputs: dict[str, list[dict[str, Any]]]) -> AIMessage:
        res = outputs.get("search_policy", [{}])[-1]
        clauses = res.get("clauses", [])
        if not clauses:
            return AIMessage(content="抱歉，政策库中暂未检索到完全匹配的规定，我已为您转接人工客服进一步核实，避免给您错误承诺。")
        lines = []
        for c in clauses[:2]:
            body = c.get("content", "").splitlines()
            summary = " ".join(line for line in body if line and not line.startswith("[POL-"))[:150]
            lines.append(f"- [{c['clause_id']}] {c['title'].split('] ', 1)[-1]}：{summary}……")
        return AIMessage(content="根据平台售后政策（供您参考）：\n" + "\n".join(lines) + "\n如果您有具体订单需要办理，可以把订单号发给我。")
