"""飞书渠道接入：WebSocket 长连接收发消息与新版交互审批卡片。

架构关键（基于 lark-oapi 源码级验证）：
1. SDK 的 `_handle_data_frame` 会【同步】调用回调函数，等回调 return 之后才发送 ACK 帧给飞书；
   且卡片回调 return 的 JSON 会直接作为按钮点击后的弹窗 toast 展示给用户。
2. 因此回调函数里【严禁同步阻塞跑 LLM】（否则超 3 秒触发飞书重推，造成重复执行！）。
   本实现采用“专属后台 asyncio Loop 线程 + run_coroutine_threadsafe 投递任务”模式：
   回调函数毫秒级投递并立即 return，满足 3s ACK 限制；Agent 在后台 loop 异步执行完毕后主动调 API 发消息。
3. 卡片审批防伪造：审批人取回调中的 `operator.open_id`（飞书平台认证身份），
   同时在按钮 `value` 中携带 `thread_id` 与顾客会话 `chat_id`，即使服务重启也能准确恢复流程并通知顾客。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from collections import OrderedDict
from datetime import UTC, datetime
from typing import Any

import lark_oapi as lark
from lark_oapi.api.im.v1 import (
    CreateMessageRequest,
    CreateMessageRequestBody,
    P2ImMessageReceiveV1,
    PatchMessageRequest,
    PatchMessageRequestBody,
)
from lark_oapi.event.callback.model.p2_card_action_trigger import (
    P2CardActionTrigger,
    P2CardActionTriggerResponse,
)

from refund_pilot.agent.service import AgentService, AgentTurnResult
from refund_pilot.config import Settings

logger = logging.getLogger(__name__)


class FeishuChannel:
    def __init__(self, settings: Settings, agent_service: AgentService):
        self.s = settings
        self.agent = agent_service
        if not settings.feishu_app_id or not settings.feishu_app_secret:
            raise ValueError("缺少飞书凭证：请在 .env 中配置 FEISHU_APP_ID 与 FEISHU_APP_SECRET")

        self.api_client = (
            lark.Client.builder()
            .app_id(settings.feishu_app_id)
            .app_secret(settings.feishu_app_secret)
            .timeout(10.0)
            .build()
        )
        self._bg_loop = asyncio.new_event_loop()
        self._bg_thread = threading.Thread(target=self._run_bg_loop, name="agent-bg-loop", daemon=True)
        self._bg_thread.start()

        # 消息与卡片回调幂等缓存（LRU 500 条，防飞书超时重推导致同一指令/点击执行两次）
        self._seen_msg_ids: OrderedDict[str, bool] = OrderedDict()
        self._seen_lock = threading.Lock()

        # 机器人自身身份信息（用于群聊精确识别是否 @ 了本机器人，避免 @ 同事时误触发）
        self._bot_open_id: str = (settings.feishu_bot_open_id or "").strip()
        self._bot_name: str = ""
        self._bot_lock = threading.Lock()
        self._bot_refreshing = False

        handler = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(self._on_message_receive)
            .register_p2_card_action_trigger(self._on_card_action)
            .build()
        )
        self.ws_client = lark.ws.Client(
            settings.feishu_app_id,
            settings.feishu_app_secret,
            event_handler=handler,
            log_level=lark.LogLevel.INFO,
        )

    def _run_bg_loop(self) -> None:
        asyncio.set_event_loop(self._bg_loop)
        self._bg_loop.run_forever()

    def _submit_bg(self, coro) -> None:
        asyncio.run_coroutine_threadsafe(coro, self._bg_loop)

    # ---------------- 飞书同步回调（必须毫秒级返回） ----------------

    def _mark_seen(self, msg_id: str) -> bool:
        """返回 True 表示是首次见到的消息；False 表示重复推送。"""
        if not msg_id:
            return True
        with self._seen_lock:
            if msg_id in self._seen_msg_ids:
                return False
            self._seen_msg_ids[msg_id] = True
            while len(self._seen_msg_ids) > 500:
                self._seen_msg_ids.popitem(last=False)
            return True

    def _on_message_receive(self, data: P2ImMessageReceiveV1) -> None:
        try:
            ev = data.event
            sender = ev.sender
            # 忽略机器人自己或其它应用发出的消息，防自触发死循环
            if getattr(sender, "sender_type", "user") != "user":
                return
            msg = ev.message
            message_id = msg.message_id
            if not self._mark_seen(message_id):
                logger.info("重复消息已幂等忽略: %s", message_id)
                return

            chat_id = msg.chat_id
            open_id = sender.sender_id.open_id if sender and sender.sender_id else "unknown"

            if msg.message_type != "text":
                self._submit_bg(self._send_text_async(chat_id, "抱歉，我目前只能处理文字消息，请直接用文字描述您的订单问题（附上订单号，如 ORD100001）。"))
                return

            content_obj = json.loads(msg.content)
            text = str(content_obj.get("text", "")).strip()
            # 群聊只在明确 @ 了「本机器人」时响应（按 open_id 精确比对 mentions，而非只要含 @ 就触发）
            if not self._is_bot_mentioned(msg, text):
                return
            text = re.sub(r"@_user_\d+", "", text).strip()
            if not text:
                return

            # 投递到后台 loop，立即返回（满足 3 秒 ACK）
            self._submit_bg(self._handle_user_async(chat_id, open_id, text))
        except Exception as e:
            logger.error("on_message_receive error: %s", e)

    def _on_card_action(self, data: P2CardActionTrigger) -> P2CardActionTriggerResponse:
        """主管点击审批卡片按钮：立即返回 toast，后台异步恢复 Agent。"""
        try:
            ev = data.event
            header = getattr(data, "header", None)
            dedup_id = (
                getattr(header, "event_id", "") or getattr(ev, "token", "") or getattr(data, "uuid", "") or ""
            )
            if dedup_id and not self._mark_seen(f"card:{dedup_id}"):
                logger.info("重复卡片回调已忽略: %s", dedup_id)
                return P2CardActionTriggerResponse({
                    "toast": {"type": "info", "content": "该审批操作已受理，请勿重复点击。"}
                })

            operator_id = ev.operator.open_id if ev.operator else ""
            action = ev.action
            value = action.value if action and isinstance(action.value, dict) else {}

            decision_action = value.get("action", "")
            thread_id = str(value.get("thread_id", "") or "")
            requester_chat_id = str(value.get("rc", "") or "")
            comment = str(value.get("comment", "") or "")
            context = getattr(ev, "context", None)
            open_message_id = str(getattr(context, "open_message_id", "") or "") if context else ""

            # 第一道即时反馈：非主管白名单直接弹窗拒绝（后台 submit_approval 仍有二次强校验）
            if operator_id not in self.s.supervisor_id_set:
                return P2CardActionTriggerResponse({
                    "toast": {"type": "error", "content": "权限不足：您不是该系统的授权审批主管。"}
                })

            if decision_action not in ("approve", "reject") or not thread_id:
                return P2CardActionTriggerResponse({
                    "toast": {"type": "warning", "content": "无效的审批操作参数"}
                })

            # 投递后台执行，立即返回成功 toast（< 50ms）
            self._submit_bg(self._handle_approval_async(
                thread_id, decision_action == "approve", operator_id, comment, requester_chat_id, open_message_id
            ))
            tip = "已收到【同意退款】指令，正在恢复执行..." if decision_action == "approve" else "已收到【拒绝】指令，正在处理..."
            return P2CardActionTriggerResponse({
                "toast": {"type": "info", "content": tip}
            })
        except Exception as e:
            logger.error("on_card_action error: %s", e)
            return P2CardActionTriggerResponse({
                "toast": {"type": "error", "content": f"系统处理异常：{type(e).__name__}"}
            })

    # ---------------- 机器人身份解析与群聊 @ 判断 ----------------

    def _fetch_bot_identity_sync(self) -> None:
        """调用飞书 /open-apis/bot/v3/info 获取机器人 open_id 与名称（同步方法，带客户端 10s 超时）。"""
        if not self._bot_lock.acquire(blocking=False):
            return
        try:
            req = (
                lark.BaseRequest.builder()
                .http_method(lark.HttpMethod.GET)
                .uri("/open-apis/bot/v3/info")
                .token_types({lark.AccessTokenType.TENANT})
                .build()
            )
            resp = self.api_client.request(req)
            raw = getattr(resp, "raw", None)
            content = getattr(raw, "content", b"") if raw is not None else b""
            payload = json.loads(content.decode("utf-8")) if content else {}
            bot_info = payload.get("bot") or (payload.get("data") or {}).get("bot") or {}
            oid = str(bot_info.get("open_id") or "").strip()
            if oid:
                self._bot_open_id = oid
                self._bot_name = str(bot_info.get("app_name") or "").strip()
                logger.info("已获取机器人身份信息：open_id=%s name=%s", self._bot_open_id, self._bot_name)
            else:
                logger.warning(
                    "获取机器人信息未返回 open_id（code=%s msg=%s），可在 .env 手动配置 FEISHU_BOT_OPEN_ID",
                    payload.get("code"), payload.get("msg"),
                )
        except Exception as e:
            logger.warning("获取机器人 open_id 失败：%s（可在 .env 配置 FEISHU_BOT_OPEN_ID 指定）", e)
        finally:
            self._bot_lock.release()

    def _schedule_bot_open_id_refresh(self) -> None:
        if self._bot_open_id or self._bot_refreshing:
            return
        self._bot_refreshing = True

        def _run() -> None:
            try:
                self._fetch_bot_identity_sync()
            finally:
                self._bot_refreshing = False

        threading.Thread(target=_run, name="bot-info-refresh", daemon=True).start()

    def _is_bot_mentioned(self, msg: Any, text: str) -> bool:
        """判断消息是否需要本机器人响应：私聊必响应；群聊必须明确 @ 了本机器人。"""
        if getattr(msg, "chat_type", "") != "group":
            return True
        mentions = list(getattr(msg, "mentions", None) or [])
        bot_oid = self._bot_open_id or self.s.feishu_bot_open_id.strip()
        if bot_oid:
            for m in mentions:
                if isinstance(m, dict):
                    oid = (m.get("id") or {}).get("open_id") or m.get("open_id") or ""
                else:
                    oid = getattr(getattr(m, "id", None), "open_id", "") or ""
                if oid and oid == bot_oid:
                    return True
            return False

        # 尚未拿到机器人 open_id（如未开启机器人信息接口权限且未手填 FEISHU_BOT_OPEN_ID）时的保守兜底：
        # 宁可本次不插话也不误触发群聊，同时后台异步刷新机器人身份供后续消息使用
        self._schedule_bot_open_id_refresh()
        if self._bot_name and self._bot_name in text:
            return True
        logger.info("群消息未确认 @ 本机器人（open_id 未就绪），已忽略以免误触发；若误拦可配置 FEISHU_BOT_OPEN_ID")
        return False

    # ---------------- 后台异步处理与消息推送 ----------------

    async def _handle_user_async(self, chat_id: str, open_id: str, text: str) -> None:
        try:
            # 贴心提示：未配置主管白名单时，打印发消息用户的 open_id，方便一键复制填入 .env
            if not self.s.supervisor_id_set:
                print(f"\n[配置助手] 收到用户消息，你的 open_id 是：{open_id}\n"
                      f"如需让此账号拥有退款审批权限，请将它填入 .env 的 SUPERVISOR_OPEN_IDS 后重启服务。\n")
            # 会话按 chat_id + open_id 双维度隔离：既避免群聊里多个成员共用上下文/身份绑定，
            # 也保证卡片恢复时通过 payload 中的完整 thread_id 精确找回发起人状态机
            session_id = f"feishu_{chat_id}_{open_id}"
            result: AgentTurnResult = await self.agent.handle_user_message(
                user_id=open_id, text=text, session_id=session_id
            )
            await self._send_text_async(chat_id, result.reply)

            # 若有挂起审批，给当前会话（或指定主管/群）发送审批卡片
            for approval in result.approvals:
                target_chat = self.s.feishu_admin_chat_id or chat_id
                await self._send_approval_card_async(target_chat, approval, requester_chat_id=chat_id)
        except Exception as e:
            logger.exception("handle user failed")
            await self._send_text_async(chat_id, f"抱歉，系统繁忙（{type(e).__name__}），请稍后再试或联系人工客服。")

    async def _handle_approval_async(
        self, thread_id: str, approved: bool, operator_id: str, comment: str,
        requester_chat_id: str, open_message_id: str = "",
    ) -> None:
        try:
            result = await self.agent.submit_approval(
                thread_id=thread_id, approved=approved, approver_id=operator_id, comment=comment
            )
            if result.status == "rejected_unauthorized":
                # 越权点击不修改卡片按钮状态（留给真主管处理），也不向顾客群发内部权限报错
                logger.warning("越权审批已被后台二次门禁拦截：operator=%s thread=%s", operator_id, thread_id)
                return

            # 以数据库工单状态为权威依据渲染最终卡片（拒绝/批准/幂等归档），并移除按钮防继续点击
            event_oid = next((str(e.get("order_id")) for e in reversed(result.events) if e.get("order_id")), "")
            all_tks = self.agent.repo.list_tickets()
            tks = [
                t for t in all_tks
                if t.idempotency_key.split(":", 1)[0] == thread_id and (not event_oid or t.order_id == event_oid)
            ]
            if not tks and event_oid:
                tks = [t for t in all_tks if t.order_id == event_oid]
            terminal_tks = [t for t in tks if t.status in ("COMPLETED", "AUTO_COMPLETED", "REJECTED")]
            tk = (terminal_tks or tks)[0] if (terminal_tks or tks) else None
            is_paid = (tk is not None and tk.status in ("COMPLETED", "AUTO_COMPLETED")) or (
                tk is None and result.status == "completed" and approved
            )
            is_rejected = (tk is not None and tk.status == "REJECTED") or (tk is None and not is_paid and not approved)

            order_id = tk.order_id if tk else next(
                (str(e.get("order_id")) for e in result.events if e.get("order_id")), ""
            )
            amount = tk.quote_amount if tk else 0
            item_title = ""
            if order_id:
                o = self.agent.repo.get_order(order_id)
                item_title = o.item_title if o else ""
            approver_shown = (tk.approver_id if tk and tk.approver_id else "") or operator_id
            time_shown = (str(tk.updated_at)[:19] if tk and tk.updated_at else datetime.now(UTC).astimezone().strftime("%Y-%m-%d %H:%M:%S"))
            summary = (tk.result_message if tk and tk.result_message else "") or result.reply or ""

            if open_message_id:
                card = self._build_resolved_card(
                    order_id=order_id, item_title=item_title, amount=amount,
                    is_paid=is_paid, is_rejected=is_rejected,
                    approver_id=approver_shown, handled_at=time_shown,
                    summary=summary, thread_id=thread_id, duplicated=(result.status == "already_processed"),
                )
                await self._patch_card_async(open_message_id, card)

            # 顾客群只推一次真实审批结果：重复点击（already_processed）不再向顾客群发「提醒」消息骚扰顾客
            if requester_chat_id and result.status != "already_processed":
                tag = "主管已批准并执行" if is_paid else ("主管已驳回" if is_rejected else "主管已处理")
                msg = f"【审批结果】{tag}：\n{result.reply}"
                await self._send_text_async(requester_chat_id, msg)
        except Exception:
            logger.exception("handle approval failed")

    def _build_resolved_card(
        self, order_id: str, item_title: str, amount: Any, is_paid: bool, is_rejected: bool,
        approver_id: str, handled_at: str, summary: str, thread_id: str, duplicated: bool = False,
    ) -> dict[str, Any]:
        if is_paid and not is_rejected:
            color, title = "green", f"✅ 退款已批准并执行 — 订单 {order_id}"
        elif is_rejected:
            color, title = "red", f"❌ 退款申请已驳回 — 订单 {order_id}"
        else:
            color, title = "grey", f"☑ 审批单已处理归档 — 订单 {order_id}"
        note_text = "此审批单已办结并关闭操作按钮；重复点击不会重复退款。" if not duplicated else "该审批单此前已办结（本次为重复点击，已幂等忽略并关闭按钮）。"
        brief = summary[:260] + ("…" if len(summary) > 260 else "")
        return {
            "config": {"wide_screen_mode": True, "enable_forward": False},
            "header": {"template": color, "title": {"tag": "plain_text", "content": title}},
            "elements": [
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "content": (
                            f"**订单编号**：{order_id}\n"
                            f"**商品**：{item_title or '-'}\n"
                            f"**退款金额**：{amount} 元\n"
                            f"**审批主管**：`{approver_id}`\n"
                            f"**处理时间**：{handled_at}\n"
                            f"**处理结果**：{brief}\n"
                            f"**会话编号**：`{thread_id}`"
                        ),
                    },
                },
                {"tag": "hr"},
                {"tag": "note", "elements": [{"tag": "plain_text", "content": note_text}]},
            ],
        }

    def _build_approval_card(self, approval: dict[str, Any], requester_chat_id: str) -> dict[str, Any]:
        tid = approval.get("thread_id") or approval.get("session_id")
        order_id = approval.get("order_id", "")
        amount = approval.get("amount", 0)
        item_title = approval.get("item_title", "")
        clause = approval.get("policy_clause", "")
        requester = approval.get("requester_user_id", "")

        return {
            "config": {"wide_screen_mode": True, "enable_forward": False},
            "header": {
                "template": "orange",
                "title": {"tag": "plain_text", "content": f"【退款审批】订单 {order_id} 待您审核"},
            },
            "elements": [
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "content": (
                            f"**商品**：{item_title}\n"
                            f"**申请顾客**：{requester}\n"
                            f"**拟退款金额**：<font color='red'>**{amount} 元**</font>\n"
                            f"**政策依据**：{clause}\n"
                            f"**核算说明**：{approval.get('reason_summary', '')}\n"
                            f"**会话编号**：`{tid}`"
                        ),
                    },
                },
                {"tag": "hr"},
                {
                    "tag": "action",
                    "actions": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": "同意退款"},
                            "type": "primary",
                            # 注意：新版回调 parameters 用 behaviors 的 callback value（必须为对象！）
                            "behaviors": [
                                {
                                    "type": "callback",
                                    "value": {"action": "approve", "thread_id": tid, "rc": requester_chat_id},
                                }
                            ],
                            "confirm": {
                                "title": {"tag": "plain_text", "content": "确认同意退款？"},
                                "text": {"tag": "plain_text", "content": f"将立即向订单 {order_id} 原路打款 {amount} 元，确认执行吗？"},
                            },
                        },
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": "拒绝申请"},
                            "type": "danger",
                            "behaviors": [
                                {
                                    "type": "callback",
                                    "value": {"action": "reject", "thread_id": tid, "rc": requester_chat_id},
                                }
                            ],
                        },
                    ],
                },
                {
                    "tag": "note",
                    "elements": [{"tag": "plain_text", "content": "安全提示：审批权限仅限系统配置的主管白名单，重复点击不会重复扣款。"}],
                },
            ],
        }

    async def _send_text_async(self, chat_id: str, text: str) -> bool:
        return await asyncio.to_thread(self._send_text_sync, chat_id, text)

    def _send_text_sync(self, chat_id: str, text: str) -> bool:
        content = json.dumps({"text": text}, ensure_ascii=False)
        req = (
            CreateMessageRequest.builder()
            .receive_id_type("chat_id")
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(chat_id).msg_type("text").content(content).build()
            )
            .build()
        )
        resp = self.api_client.im.v1.message.create(req)
        if not resp.success():
            logger.error("飞书发送文本失败: code=%s msg=%s", resp.code, resp.msg)
            return False
        return True

    async def _send_approval_card_async(self, chat_id: str, approval: dict[str, Any], requester_chat_id: str) -> bool:
        card = self._build_approval_card(approval, requester_chat_id)
        return await asyncio.to_thread(self._send_card_sync, chat_id, card)

    def _send_card_sync(self, chat_id: str, card: dict[str, Any]) -> bool:
        req = (
            CreateMessageRequest.builder()
            .receive_id_type("chat_id")
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(chat_id).msg_type("interactive")
                .content(json.dumps(card, ensure_ascii=False)).build()
            )
            .build()
        )
        resp = self.api_client.im.v1.message.create(req)
        if not resp.success():
            logger.error("飞书发送卡片失败: code=%s msg=%s", resp.code, resp.msg)
            return False
        return True

    async def _patch_card_async(self, message_id: str, card: dict[str, Any]) -> bool:
        return await asyncio.to_thread(self._patch_card_sync, message_id, card)

    def _patch_card_sync(self, message_id: str, card: dict[str, Any]) -> bool:
        req = (
            PatchMessageRequest.builder()
            .message_id(message_id)
            .request_body(PatchMessageRequestBody.builder().content(json.dumps(card, ensure_ascii=False)).build())
            .build()
        )
        resp = self.api_client.im.v1.message.patch(req)
        if not resp.success():
            logger.warning("飞书更新审批卡片失败: code=%s msg=%s", resp.code, resp.msg)
            return False
        return True

    def close(self) -> None:
        """停止后台 asyncio Loop 线程（优雅停机时先停飞书渠道，再关闭 AgentService）。"""
        if self._bg_loop.is_running():
            self._bg_loop.call_soon_threadsafe(self._bg_loop.stop)
        if self._bg_thread.is_alive() and threading.current_thread() is not self._bg_thread:
            self._bg_thread.join(timeout=3.0)

    def start(self) -> None:
        """阻塞运行飞书长连接客户端（先解析机器人 open_id，再连接 WebSocket）。"""
        if not self._bot_open_id:
            self._fetch_bot_identity_sync()
        logger.info("正在建立飞书 WebSocket 长连接（机器人 open_id=%s）...", self._bot_open_id or "未知")
        self.ws_client.start()
