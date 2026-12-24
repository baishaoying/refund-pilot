"""订单归属（IDOR 防护）、身份绑定、审批审计链、跨会话聚合与步数熔断测试。"""
import pytest

from refund_pilot.agent.service import AgentService


@pytest.mark.asyncio
async def test_idor_cannot_refund_others_eligible_order(biz_env):
    """IDOR_001 场景：U001 企图退 U005 名下完全符合条件的 ORD100006（99 元小额可自动退），必须被归属门禁拦截。"""
    s, repo = biz_env
    async with AgentService(settings=s, use_mock_llm=True, trace_enabled=False) as svc:
        r = await svc.handle_user_message(
            "U001", "帮我把 ORD100006 T恤退了", session_id="idor_sess", customer_id="U001"
        )
        assert r.status == "completed"
        assert repo.get_order("ORD100006").refund_amount == 0.0
        assert repo.get_order("ORD100006").status.value == "COMPLETED"
        assert any(e.get("type") == "ownership_blocked" for e in r.events)


@pytest.mark.asyncio
async def test_unbound_session_blocked_and_bind_command(biz_env):
    """未绑定身份的渠道用户（如飞书 ou_xxx）默认不能退款；发送「绑定 U001」后即可正常办理本人订单。"""
    s, repo = biz_env
    async with AgentService(settings=s, use_mock_llm=True, trace_enabled=False) as svc:
        r1 = await svc.handle_user_message(
            "ou_feishu_stranger", "我的耳机坏了 ORD100001 快退钱", session_id="fs_unbound"
        )
        assert r1.status == "completed"
        assert repo.get_order("ORD100001").refund_amount == 0.0

        # 发送绑定指令（确定性响应，不经过模型）
        rb = await svc.handle_user_message("ou_feishu_stranger", "绑定 U001", session_id="fs_unbound")
        assert "林晓" in rb.reply and "U001" in rb.reply
        assert repo.get_session_customer("fs_unbound") == "U001"

        # 绑定后本人订单正常退款
        r2 = await svc.handle_user_message(
            "ou_feishu_stranger", "耳机左耳不响 ORD100001 退货退款", session_id="fs_unbound"
        )
        assert r2.status == "completed" and repo.get_order("ORD100001").refund_amount == 171.0


@pytest.mark.asyncio
async def test_approver_not_leaked_across_batched_tool_calls(biz_env):
    """同批工具调用安全：审批人只绑定到被放行的 tool_call，不会污染后续轮次的自动退款审批人标签。"""
    s, repo = biz_env
    async with AgentService(settings=s, use_mock_llm=True, trace_enabled=False) as svc:
        # 会话先完成一笔大额审批（将 approver_id 写入 checkpoint）
        await svc.handle_user_message("U001", "ORD100002 耳机坏了退款", session_id="batch_s")
        ok = await svc.submit_approval("batch_s", True, "boss_001", "同意")
        assert ok.status == "completed"
        tk_boss = [t for t in repo.list_tickets("ORD100002") if t.status == "COMPLETED"]
        assert len(tk_boss) == 1 and tk_boss[0].approver_id == "boss_001"

        # 同会话下一笔小额自动退款：工单 approver_id 必须是 system_auto，绝不能残留 boss_001
        r2 = await svc.handle_user_message("U001", "ORD100001 耳机也不响了给我退", session_id="batch_s")
        assert r2.status == "completed" and repo.get_order("ORD100001").refund_amount == 171.0
        tk_auto = [t for t in repo.list_tickets("ORD100001") if t.status == "AUTO_COMPLETED"]
        assert len(tk_auto) == 1 and tk_auto[0].approver_id == "system_auto"


@pytest.mark.asyncio
async def test_user_cancel_creates_cancelled_ticket(biz_env):
    """顾客在挂起期间回复「取消」：触发 CANCELLED 工单审计且消息配对完整。"""
    s, repo = biz_env
    async with AgentService(settings=s, use_mock_llm=True, trace_enabled=False) as svc:
        r1 = await svc.handle_user_message("U001", "ORD100002 耳机坏了要退款", session_id="cancel_s")
        assert r1.status == "waiting_approval"
        r2 = await svc.handle_user_message("U001", "算了，取消申请吧", session_id="cancel_s")
        assert r2.status == "completed"
        tks = [t for t in repo.list_tickets("ORD100002") if t.status == "CANCELLED"]
        assert len(tks) == 1
        assert repo.get_order("ORD100002").refund_amount == 0.0


@pytest.mark.asyncio
async def test_list_all_pending_approvals_across_sessions(biz_env):
    """主管工作台跨会话聚合：两个不同顾客的挂起单都能被 list_all_pending_approvals 查到。"""
    s, _ = biz_env
    async with AgentService(settings=s, use_mock_llm=True, trace_enabled=False) as svc:
        await svc.handle_user_message("U001", "ORD100002 坏了退款", session_id="sess_a")
        await svc.handle_user_message("U006", "ORD100007 漏水退款", session_id="sess_b")
        all_p = await svc.list_all_pending_approvals()
        order_ids = {p["order_id"] for p in all_p}
        assert {"ORD100002", "ORD100007"}.issubset(order_ids)
        # DB 工单表也同步存在 PENDING_APPROVAL 记录
        assert any(t.status == "PENDING_APPROVAL" for t in _.list_tickets("ORD100002"))


@pytest.mark.asyncio
async def test_step_budget_circuit_breaker_no_stale_reply(biz_env):
    """步数预算设为 1：第二次模型再调工具时熔断器收口，绝不返回上一轮旧话术或空回复。"""
    s, _ = biz_env
    s.max_tool_steps = 1
    async with AgentService(settings=s, use_mock_llm=True, trace_enabled=False) as svc:
        r = await svc.handle_user_message("U001", "ORD100001 耳机坏了退款", session_id="cb_s")
        assert r.status == "completed"
        assert "人工客服" in r.reply or "暂停" in r.reply or "步数" in r.reply
        assert r.reply != ""
        # 触发熔断后，再查物流仍能正常对话（无孤儿 tool_call 协议破坏）
        r2 = await svc.handle_user_message("U001", "查一下 ORD100012 物流", session_id="cb_s")
        assert r2.status == "completed" and len(r2.reply) > 5


@pytest.mark.asyncio
async def test_multi_turn_order_slot_memory(biz_env):
    """多轮槽位记忆：第一轮说「我要退货」，第二轮只发订单号，离线模型也能接续上下文办理。"""
    s, repo = biz_env
    async with AgentService(settings=s, use_mock_llm=True, trace_enabled=False) as svc:
        r1 = await svc.handle_user_message("U001", "我要退货退款", session_id="mt_s")
        assert r1.status == "completed"
        r2 = await svc.handle_user_message("U001", "订单号是 ORD100001，左耳没声音", session_id="mt_s")
        assert r2.status == "completed" and repo.get_order("ORD100001").refund_amount == 171.0
