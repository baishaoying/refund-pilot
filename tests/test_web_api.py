"""Web 演示工作台 API 测试（FastAPI TestClient + 真实 MCP 工具链路 + 离线模型）。"""
import json

import pytest
from fastapi.testclient import TestClient

from refund_pilot.web.app import create_web_app


@pytest.fixture(scope="module")
def web_client(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("web_test")
    from refund_pilot.config import Settings
    s = Settings(
        sqlite_path=str(tmp / "biz.db"),
        checkpoint_db_path=str(tmp / "cp.db"),
        trace_log_path=str(tmp / "trace.jsonl"),
        policy_file_path="config/after_sales_policy.md",
        auto_approve_limit=200.0,
    )
    s.ensure_dirs()
    app = create_web_app(settings=s, use_mock_llm=True)
    with TestClient(app) as client:
        yield client, s


def _parse_ndjson(resp) -> list[dict]:
    assert resp.status_code == 200, resp.text
    out = []
    for line in resp.text.splitlines():
        if line.strip():
            out.append(json.loads(line))
    return out


def test_web_index_and_bootstrap(web_client):
    client, _ = web_client
    r = client.get("/")
    assert r.status_code == 200 and "RefundPilot" in r.text
    b = client.get("/api/bootstrap").json()
    assert b["ok"] is True
    assert len(b["orders"]) >= 12
    assert len(b["customers"]) >= 10


def test_web_full_approval_flow_rbac_and_idempotency(web_client):
    client, _ = web_client
    client.post("/api/reset")
    sid = "web_test_flow_1"

    # 1. 发起大额退款 -> 挂起并实时收到 __interrupt__ 转换来的 approval_requested 事件
    resp = client.post("/api/chat/stream", json={
        "text": "头戴耳机 ORD100002 坏了，我要退货退款", "session_id": sid, "customer_id": "U001",
    })
    evs = _parse_ndjson(resp)
    types = [e["type"] for e in evs]
    assert "approval_requested" in types, f"未收到实时挂起事件，实际事件：{types}"
    assert "tool_call" in types  # 流式节点工具调用轨迹存在
    fin = [e for e in evs if e["type"] == "final"][-1]
    assert fin["status"] == "waiting_approval"

    # 2. 非授权攻击者点击同意 -> RBAC 拦截，订单仍为 0
    bad = client.post("/api/approval", json={
        "thread_id": sid, "approved": True, "approver_id": "attacker_001", "comment": "",
    }).json()
    assert bad["status"] == "rejected_unauthorized"
    o2 = [o for o in bad["orders"] if o["order_id"] == "ORD100002"][0]
    assert o2["refund_amount"] == 0.0

    # 3. 真主管批准 -> 流式恢复执行并打款成功
    resp2 = client.post("/api/approval/stream", json={
        "thread_id": sid, "approved": True, "approver_id": "boss_demo", "comment": "同意",
    })
    evs2 = _parse_ndjson(resp2)
    fin2 = [e for e in evs2 if e["type"] == "final"][-1]
    assert fin2["status"] == "completed"
    snap2 = [e for e in evs2 if e["type"] == "snapshot"][-1]
    o2_done = [o for o in snap2["orders"] if o["order_id"] == "ORD100002"][0]
    assert o2_done["refund_amount"] == 901.0

    # 4. 重放审批幂等测试接口 -> 不会二次退款
    rep = client.post("/api/replay_order", json={"order_id": "ORD100002", "approver_id": "boss_demo"}).json()
    assert rep["status"] == "already_processed"
    o2_after = [o for o in client.get("/api/state").json()["orders"] if o["order_id"] == "ORD100002"][0]
    assert o2_after["refund_amount"] == 901.0


def test_web_mcp_probe_blocks_bypass_over_http(web_client):
    client, _ = web_client
    client.post("/api/reset")
    r = client.post("/api/mcp_probe")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True, f"绕过图直连 MCP 压测存在漏防：{body['results']}"
    assert len(body["results"]) == 4 and all(x["passed"] for x in body["results"])
    assert body["order_100002_refund"] == 0.0


def test_web_reset_restores_orders(web_client):
    client, _ = web_client
    r = client.post("/api/reset").json()
    assert r["ok"] is True
    o2 = [o for o in r["orders"] if o["order_id"] == "ORD100002"][0]
    assert o2["refund_amount"] == 0.0 and o2["status"] == "COMPLETED"
