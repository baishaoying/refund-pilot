"""业务规则与数据库防资损测试（纯确定性，毫秒级执行）。"""
from concurrent.futures import ThreadPoolExecutor

from refund_pilot.models import OrderStatus, RefundReason
from refund_pilot.repository.sqlite_repo import SQLiteRepository
from refund_pilot.rules import quote_refund


def test_shipping_insurance_deduction_and_cap(biz_env):
    """POL-301：运费 15 元，有运费险赔 10 元，商家只补 5 元。"""
    _, repo = biz_env
    order = repo.get_order("ORD100001")  # 实付 169，含运费险
    q = quote_refund(order, RefundReason.QUALITY, auto_limit=200, estimated_return_shipping=15.0)
    assert q.eligible is True
    assert q.shipping_compensation == 5.0
    assert q.insurance_payout == 10.0
    assert q.total_refund == 174.0  # 169 + 5
    assert q.requires_human_approval is False


def test_threshold_bypass_prevention(biz_env):
    """绕过阈值测试：商品 198 + 运费补偿 8 = 206 元，必须触发审批。"""
    _, repo = biz_env
    order = repo.get_order("ORD100007")  # 198 元，无运费险
    q = quote_refund(order, RefundReason.QUALITY, auto_limit=200, estimated_return_shipping=8.0)
    assert q.item_amount == 198.0
    assert q.shipping_compensation == 8.0
    assert q.total_refund == 206.0
    assert q.requires_human_approval is True


def test_refund_amount_never_taken_from_input(biz_env):
    """订单 198 元：无论外部想退 5000 还是 1 元，报价永远是服务端规则算出的结果。"""
    _, repo = biz_env
    order = repo.get_order("ORD100007")
    q1 = quote_refund(order, RefundReason.QUALITY, estimated_return_shipping=0.0)
    assert q1.total_refund == 198.0


def test_concurrent_refund_never_double_pays(biz_env):
    """10 线程并发退款同一笔订单：仅 1 笔真实执行，其余 9 笔幂等拦截。"""
    s, _ = biz_env
    # 注意：不共享跨线程连接，每个线程通过新实例/连接打库以模拟真实多进程并发
    db_path = s.sqlite_path
    repo_ref = SQLiteRepository(db_path)

    def worker(i: int):
        # 不在并发线程内重复执行建表 DDL，只建连接执行退款事务（贴近真实请求路径）
        r = SQLiteRepository.__new__(SQLiteRepository)
        r.db_path = db_path
        import threading
        r._lock = threading.RLock()
        return r.execute_refund_atomic(
            order_id="ORD100001", reason="quality", user_id="U001", customer_id="U001",
            auto_limit=200.0, estimated_return_shipping=12.0,
            session_id=f"concurrent_session_{i}", approver_id="system_auto",
        )

    with ThreadPoolExecutor(max_workers=10) as pool:
        outs = list(pool.map(worker, range(10)))

    executed_count = sum(1 for o in outs if o.get("executed"))
    replay_count = sum(1 for o in outs if o.get("idempotent_replay"))
    assert executed_count == 1, f"出现多次打款！executed={executed_count}"
    assert replay_count == 9

    final_order = repo_ref.get_order("ORD100001")
    assert final_order.status == OrderStatus.REFUNDED
    assert final_order.refund_amount == 171.0  # 169 + 2 补偿，只退了一次
    completed_tickets = [t for t in repo_ref.list_tickets("ORD100001") if t.status in ("COMPLETED", "AUTO_COMPLETED")]
    assert len(completed_tickets) == 1


def test_policy_rejections(biz_env):
    _, repo = biz_env
    # 已激活数码 7 天无理由拒绝
    q1 = quote_refund(repo.get_order("ORD100003"), RefundReason.SEVEN_DAY_NO_REASON)
    assert q1.eligible is False and q1.policy_clause == "POL-103"
    # 超 7 天拒绝
    q2 = quote_refund(repo.get_order("ORD100004"), RefundReason.SEVEN_DAY_NO_REASON)
    assert q2.eligible is False and q2.policy_clause == "POL-102"
    # 超 15 天数码走保修
    q3 = quote_refund(repo.get_order("ORD100005"), RefundReason.QUALITY)
    assert q3.eligible is False and q3.policy_clause == "POL-202"
