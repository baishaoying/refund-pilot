"""飞书渠道单元测试（全离线：mock lark WebSocket 与消息发送，覆盖群聊 @ 防误触、卡片回写、回调去重与 RBAC）。"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import lark_oapi as lark
import pytest
from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTrigger

from refund_pilot.agent.service import AgentTurnResult
from refund_pilot.channels.feishu import FeishuChannel
from refund_pilot.config import Settings
from refund_pilot.models import Order, OrderStatus, Ticket


class _DummyWSClient:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    def start(self) -> None:
        pass


def _mention(open_id: str, key: str = "@_user_1") -> SimpleNamespace:
    return SimpleNamespace(key=key, name="某人", id=SimpleNamespace(open_id=open_id))


def _msg_event(text: str, chat_type: str = "group", mentions: list | None = None, sender_open_id: str = "ou_customer_1"):
    msg = SimpleNamespace(
        message_id=f"om_{time.time_ns()}",
        chat_id="oc_group_1" if chat_type == "group" else "oc_p2p_1",
        chat_type=chat_type,
        message_type="text",
        content=json.dumps({"text": text}, ensure_ascii=False),
        mentions=mentions or [],
    )
    sender = SimpleNamespace(sender_type="user", sender_id=SimpleNamespace(open_id=sender_open_id))
    return SimpleNamespace(event=SimpleNamespace(sender=sender, message=msg))


def _card_event(event_id: str, operator_open_id: str, action: str = "approve", thread_id: str = "sess_card_1") -> P2CardActionTrigger:
    return P2CardActionTrigger({
        "schema": "2.0",
        "header": {"event_id": event_id, "event_type": "card.action.trigger"},
        "event": {
            "operator": {"open_id": operator_open_id},
            "token": f"tok_{event_id}",
            "action": {"value": {"action": action, "thread_id": thread_id, "rc": "oc_customer_chat"}},
            "context": {"open_message_id": "om_card_msg_1", "open_chat_id": "oc_admin_group"},
        },
    })


def _wait_until(cond, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.02)
    return bool(cond())


def _sample_order() -> Order:
    return Order(
        order_id="ORD100002", customer_id="U001", customer_name="林晓",
        item_title="头戴降噪耳机", category="audio", unit_price=999.0, paid_amount=999.0,
        shipping_fee_paid=0.0, status=OrderStatus.COMPLETED, signed_days_ago=3,
    )


def _sample_ticket(status: str = "COMPLETED") -> Ticket:
    return Ticket(
        ticket_id="TKTEST0001", order_id="ORD100002", user_id="U001", reason="quality",
        quote_amount=899.0, status=status, approver_id="boss_open_1",
        idempotency_key="sess_card_1:ORD100002:quality",
        created_at="2026-12-26 12:00:00", updated_at="2026-12-26 12:01:00",
        result_message="退款 899 元已原路退回" if status == "COMPLETED" else "主管驳回申请",
    )


@pytest.fixture()
def channel_factory(tmp_path, monkeypatch):
    monkeypatch.setattr(lark.ws, "Client", _DummyWSClient)
    created: list[FeishuChannel] = []

    def build(
        supervisor_open_ids: str = "boss_open_1",
        bot_open_id: str = "ou_bot_self",
        tickets: list[Ticket] | None = None,
    ):
        s = Settings(
            feishu_app_id="cli_test_id", feishu_app_secret="test_secret",
            sqlite_path=str(tmp_path / "biz.db"), checkpoint_db_path=str(tmp_path / "cp.db"),
            trace_log_path=str(tmp_path / "trace.jsonl"),
            supervisor_open_ids=supervisor_open_ids, feishu_bot_open_id=bot_open_id,
        )
        tk_list = tickets if tickets is not None else [_sample_ticket()]
        order = _sample_order()
        agent = SimpleNamespace(
            handle_user_message=AsyncMock(return_value=AgentTurnResult(status="completed", reply="好的，已为您处理")),
            submit_approval=AsyncMock(return_value=AgentTurnResult(status="completed", reply="退款已原路退回")),
            repo=SimpleNamespace(list_tickets=lambda: tk_list, get_order=lambda oid: order),
        )
        ch = FeishuChannel(s, agent)
        sent: list[tuple[str, str]] = []
        patches: list[tuple[str, dict]] = []

        async def fake_send(chat_id: str, text: str) -> bool:
            sent.append((chat_id, text))
            return True

        async def fake_patch(message_id: str, card: dict) -> bool:
            patches.append((message_id, card))
            return True

        ch._send_text_async = fake_send  # type: ignore[method-assign]
        ch._patch_card_async = fake_patch  # type: ignore[method-assign]
        ch._schedule_bot_open_id_refresh = lambda: None  # type: ignore[method-assign]
        created.append(ch)
        return ch, agent, sent, patches

    yield build
    for ch in created:
        ch.close()


def test_group_mention_other_human_not_bot_ignored(channel_factory):
    ch, agent, sent, _ = channel_factory(bot_open_id="ou_bot_self")
    # 群里 @ 张三（ou_human_zhang），并没有 @ 机器人
    ev = _msg_event("@_user_1 帮我看下 ORD100001 能不能退", chat_type="group", mentions=[_mention("ou_human_zhang")])
    ch._on_message_receive(ev)
    time.sleep(0.15)
    assert agent.handle_user_message.await_count == 0
    assert sent == []


def test_group_mention_bot_triggers_and_strips_placeholder(channel_factory):
    ch, agent, sent, _ = channel_factory(bot_open_id="ou_bot_self")
    ev = _msg_event(
        "@_user_1 帮我退一下 ORD100001", chat_type="group",
        mentions=[_mention("ou_other_human", "@_user_2"), _mention("ou_bot_self", "@_user_1")],
    )
    ch._on_message_receive(ev)
    assert _wait_until(lambda: agent.handle_user_message.await_count == 1 and len(sent) == 1)
    kwargs = agent.handle_user_message.call_args.kwargs
    assert kwargs["text"] == "帮我退一下 ORD100001"
    assert kwargs["session_id"] == "feishu_oc_group_1_ou_customer_1"
    assert sent[0][0] == "oc_group_1"


def test_group_plain_chat_and_unknown_bot_open_id_not_triggered(channel_factory):
    ch, agent, sent, _ = channel_factory(bot_open_id="ou_bot_self")
    # 群里普通闲聊（无任何 @）不触发
    ch._on_message_receive(_msg_event("今天天气真不错", chat_type="group", mentions=[]))
    # 机器人 open_id 未知时宁可保守不响应，也不能误伤群聊
    ch2, agent2, sent2, _ = channel_factory(bot_open_id="")
    ch2._on_message_receive(_msg_event("@_user_1 退款", chat_type="group", mentions=[_mention("ou_someone")]))
    time.sleep(0.15)
    assert agent.handle_user_message.await_count == 0 and sent == []
    assert agent2.handle_user_message.await_count == 0 and sent2 == []


def test_p2p_message_triggers_without_mention(channel_factory):
    ch, agent, sent, _ = channel_factory()
    ch._on_message_receive(_msg_event("查一下物流 ORD100001", chat_type="p2p", mentions=[]))
    assert _wait_until(lambda: agent.handle_user_message.await_count == 1 and len(sent) == 1)
    assert agent.handle_user_message.call_args.kwargs["session_id"] == "feishu_oc_p2p_1_ou_customer_1"


def test_fetch_bot_identity_from_api_response(channel_factory):
    ch, _, _, _ = channel_factory(bot_open_id="")
    captured = {}

    def fake_request(req):
        captured["uri"] = req.uri
        body = {"code": 0, "msg": "ok", "data": {"bot": {"open_id": "ou_bot_from_api", "app_name": "RefundPilot"}}}
        return SimpleNamespace(code=0, raw=SimpleNamespace(content=json.dumps(body).encode("utf-8")))

    ch.api_client = SimpleNamespace(request=fake_request)  # type: ignore[assignment]
    ch._fetch_bot_identity_sync()
    assert captured["uri"] == "/open-apis/bot/v3/info"
    assert ch._bot_open_id == "ou_bot_from_api"
    assert ch._bot_name == "RefundPilot"


def test_card_approve_updates_card_removes_buttons_and_dedups(channel_factory):
    ch, agent, sent, patches = channel_factory()
    r1 = ch._on_card_action(_card_event("evt_appr_1", "boss_open_1"))
    r2 = ch._on_card_action(_card_event("evt_appr_1", "boss_open_1"))  # 相同 event_id 飞书重推

    assert r1.toast is not None and r1.toast.type == "info"
    assert r2.toast is not None and "已受理" in (r2.toast.content or "")

    assert _wait_until(lambda: len(patches) == 1 and len(sent) == 1)
    assert agent.submit_approval.await_count == 1
    assert sent[0][0] == "oc_customer_chat" and "审批结果" in sent[0][1]

    mid, card = patches[0]
    assert mid == "om_card_msg_1"
    assert card["header"]["template"] == "green"
    # 按钮 action 区域已被移除，审批单不能再点
    assert all(el.get("tag") != "action" for el in card["elements"])
    body_md = card["elements"][0]["text"]["content"]
    assert "boss_open_1" in body_md and "ORD100002" in body_md


def test_card_duplicate_and_unauthorized_never_spam_customer(channel_factory):
    # 重复点击：后端返回 already_processed，卡片显示驳回状态但不再向顾客群发消息
    tk = _sample_ticket(status="REJECTED")
    ch, agent, sent, patches = channel_factory(tickets=[tk])
    agent.submit_approval = AsyncMock(return_value=AgentTurnResult(status="already_processed", reply="该审批单已被处理"))
    import asyncio
    asyncio.run(ch._handle_approval_async("sess_card_1", True, "boss_open_1", "", "oc_customer_chat", "om_card_msg_1"))
    assert sent == []  # 顾客不收到重复骚扰
    assert len(patches) == 1 and patches[0][1]["header"]["template"] == "red"
    assert all(el.get("tag") != "action" for el in patches[0][1]["elements"])

    # 越权点击：边缘门禁直接 toast error，不投递后台
    before_count = ch.agent.submit_approval.await_count
    r = ch._on_card_action(_card_event("evt_hack_1", "ou_stranger_not_boss"))
    assert r.toast is not None and r.toast.type == "error"
    assert ch.agent.submit_approval.await_count == before_count

    # 即便后台收到 rejected_unauthorized，也不向顾客群发送权限报错、不改卡片
    agent.submit_approval = AsyncMock(return_value=AgentTurnResult(status="rejected_unauthorized", reply="权限不足"))
    asyncio.run(ch._handle_approval_async("sess_card_1", True, "ou_stranger_not_boss", "", "oc_customer_chat", "om_card_msg_1"))
    assert sent == []


def test_channel_close_stops_background_thread(channel_factory):
    ch, *_ = channel_factory()
    assert ch._bg_thread.is_alive()
    ch.close()
    assert not ch._bg_thread.is_alive()
