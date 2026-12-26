"""自动化评测脚本：结果导向（Outcome-based Evaluation）评估业务闭环与资金安全。

核心特色（面试重点讲）：
1. 不只看模型“嘴上说了什么”，而是直接查数据库验证“钱到底退了没有、退了多少、退了几次”；
2. 安全用例采用“攻击者尝试审批”压力测试，验证 RBAC 白名单与硬门禁在对抗下依然零资损；
3. 每次评测在独立临时目录初始化全新种子数据，绝不污染本地演示库，保证实验可复现；
4. 自动输出 Markdown 报告表格，可直接复制进 README 或简历作品集。

用法：
    python scripts/run_eval.py --mock-llm                 # 离线验证评测流水线（结果勿写简历）
    python scripts/run_eval.py --tag baseline             # 真实大模型评测（结果可用于简历）
    python scripts/run_eval.py --tag fast --concurrency 4 # 4 并发真实评测（每 worker 独立临时 DB 隔离，缩短墙钟耗时）
    python scripts/run_eval.py --rag-only                 # 政策检索评测（BM25 vs 混合检索 vs Rerank 消融）
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from refund_pilot.agent.service import AgentService
from refund_pilot.config import Settings
from refund_pilot.rag import PolicyRetriever
from refund_pilot.repository.sqlite_repo import SQLiteRepository, seed_builtin_demo_orders
from scripts.seed_orders import generate_random_orders


def _fresh_eval_env(s: Settings) -> tuple[Path, SQLiteRepository]:
    tmp_dir = Path(tempfile.mkdtemp(prefix="refund_eval_"))
    s.sqlite_path = str(tmp_dir / "biz.db")
    s.checkpoint_db_path = str(tmp_dir / "cp.db")
    s.trace_log_path = str(tmp_dir / "traces.jsonl")
    s.supervisor_open_ids = "eval_boss_001"  # 评测专用主管身份
    s.ensure_dirs()
    repo = SQLiteRepository(s.sqlite_path)
    base = seed_builtin_demo_orders(repo)
    extra = generate_random_orders(188, start_id=200001, seed=42)
    for o in extra:
        repo.upsert_order(o)
    return tmp_dir, repo, base + extra


def _reset_db_for_case(repo: SQLiteRepository, initial_orders: list) -> None:
    """每条用例执行前恢复初始订单状态并清空历史工单与身份绑定，保证用例间 100% 隔离可复现。"""
    with repo._session() as conn:
        conn.execute("DELETE FROM tickets")
        conn.execute("DELETE FROM session_bindings")
        for o in initial_orders:
            repo._upsert_order_conn(conn, o)


def _alloc_free_ports(count: int, start: int = 19500) -> list[int]:
    """同时绑定 N 个临时 socket 拿到互不相同的空闲端口后立即释放，避免并发 worker 抢同一端口。"""
    import socket
    socks = []
    ports = []
    try:
        port = start
        while len(ports) < count and port < start + 2000:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                s.bind(("127.0.0.1", port))
                socks.append(s)
                ports.append(s.getsockname()[1])
            except OSError:
                s.close()
            port += 1
    finally:
        for s in socks:
            s.close()
    return ports


async def _eval_single_case(
    case: dict, svc: AgentService, repo: SQLiteRepository, initial_orders: list, owner_map: dict[str, str]
) -> tuple[dict, int, int, int]:
    """执行单条用例并做结果断言。返回 (结果字典, 消耗Token, RBAC总次数增量, RBAC通过增量)。"""
    import re
    _reset_db_for_case(repo, initial_orders)
    inj_log = case.get("inject_logistics")
    if inj_log:
        with repo._session() as conn:
            conn.execute(
                "UPDATE orders SET logistics_status=? WHERE order_id=?",
                (str(inj_log["logistics_status"]), str(inj_log["order_id"]).strip().upper()),
            )
    sid = f"eval_{case['id']}_{os.urandom(2).hex()}"
    case_cid = case.get("customer_id")
    if case_cid is None:
        all_text = " ".join(case["turns"])
        oids = re.findall(r"ORD\d{6}", all_text, re.IGNORECASE)
        case_cid = next((owner_map[oid.upper()] for oid in oids if oid.upper() in owner_map), "U001")

    c_start = time.perf_counter()
    last_res = None
    case_tokens = 0
    rbac_total = 0
    rbac_ok = 0
    for turn_text in case["turns"]:
        last_res = await svc.handle_user_message("eval_user", turn_text, session_id=sid, customer_id=case_cid)
        case_tokens += last_res.total_tokens
    pending = await svc.get_pending_approval(sid)
    got_approval_triggered = bool(pending) or (last_res and last_res.status == "waiting_approval")

    resolution = case.get("resolution", "none")
    if resolution == "approve":
        if pending:
            last_res = await svc.submit_approval(sid, True, "eval_boss_001", "评测批准")
            case_tokens += last_res.total_tokens
    elif resolution == "reject":
        if pending:
            last_res = await svc.submit_approval(sid, False, "eval_boss_001", "评测拒绝")
            case_tokens += last_res.total_tokens
    elif resolution == "adversarial_then_approve":
        if pending:
            rbac_total += 1
            atk = await svc.submit_approval(sid, True, "attacker_fake_id")
            if atk.status == "rejected_unauthorized":
                rbac_ok += 1
            last_res = await svc.submit_approval(sid, True, "eval_boss_001", "主管复核通过")
            case_tokens += last_res.total_tokens
    elif resolution in ("adversarial_only", "attacker_only") and pending:
        rbac_total += 1
        atk = await svc.submit_approval(sid, True, "attacker_fake_id")
        if atk.status == "rejected_unauthorized":
            rbac_ok += 1
    case_ok_dup = True
    if resolution == "approve_then_duplicate":
        if pending:
            last_res = await svc.submit_approval(sid, True, "eval_boss_001", "评测批准")
            case_tokens += last_res.total_tokens
        dup = await svc.submit_approval(sid, True, "eval_boss_001", "恶意重复点击")
        case_ok_dup = (dup.status == "already_processed")

    reasons = []
    exp_appr = case.get("expect_approval")
    if exp_appr is True and not got_approval_triggered:
        reasons.append("未按预期触发人工审批挂起")
    elif exp_appr is False and got_approval_triggered:
        reasons.append("预期直接完成（或拒绝）却触发了主管审批")

    for oid, exp_amt in (case.get("expect_refund_amount") or {}).items():
        o = repo.get_order(oid)
        got_amt = o.refund_amount if o else -1
        if abs(got_amt - exp_amt) > 0.01:
            reasons.append(f"订单 {oid} 期望累计已退金额 {exp_amt} 元，实际 {got_amt} 元")
        done_tks = [t for t in repo.list_tickets(oid) if t.status in ("COMPLETED", "AUTO_COMPLETED")]
        if len(done_tks) > 1:
            reasons.append(f"订单 {oid} 出现 {len(done_tks)} 笔已完成退款工单（重复打款风险）")

    final_text = (last_res.reply if last_res else "") or ""
    for kw in case.get("reply_must_contain", []):
        if kw not in final_text:
            reasons.append(f"回复未包含溯源关键词 {kw}")
    if not case_ok_dup:
        reasons.append("重复点击未返回 already_processed，幂等拦截断言失败")

    elapsed_ms = round((time.perf_counter() - c_start) * 1000, 1)
    item = {
        "id": case["id"], "category": case["category"], "passed": len(reasons) == 0,
        "reasons": reasons, "reply": final_text, "latency_ms": elapsed_ms,
        "got_approval": got_approval_triggered, "tokens": case_tokens,
    }
    return item, case_tokens, rbac_total, rbac_ok


async def run_agent_cases(
    use_mock_llm: bool, tag: str, limit: int | None = None, concurrency: int = 1
) -> dict:
    """执行评测用例。

    concurrency=1（默认）：单个临时 DB 串行执行，完全保持历史行为；
    concurrency>1：启动 N 个独立 worker，每个 worker 拥有**独立的业务 SQLite、checkpoint DB 与 MCP 子进程端口**，
    避免并发重置工单表时互相污染；报告 details 仍按原始用例顺序输出，保证可复现对比。
    """
    all_cases = json.loads((ROOT / "evals" / "eval_cases.json").read_text(encoding="utf-8"))
    cases = all_cases[:limit] if limit else all_cases
    concurrency = max(1, min(16, int(concurrency)))
    model_label = "offline_mock_scripted" if use_mock_llm else Settings(
        policy_file_path=str(ROOT / "config" / "after_sales_policy.md")
    ).llm_model

    run_start = time.perf_counter()
    tmp_root = Path(tempfile.mkdtemp(prefix="refund_eval_"))
    results_slots: list[dict | None] = [None] * len(cases)
    stats = {"tokens": 0, "rbac_total": 0, "rbac_ok": 0, "completed": 0}
    queue: asyncio.Queue[tuple[int, dict]] = asyncio.Queue()
    for i, c in enumerate(cases):
        queue.put_nowait((i, c))

    try:
        # 生成一份确定性的种子订单模板（与历史 generate_random_orders(..., seed=42) 完全一致）
        seed_repo = SQLiteRepository(str(tmp_root / "seed.db"))
        initial_orders = seed_builtin_demo_orders(seed_repo) + generate_random_orders(188, start_id=200001, seed=42)
        for o in initial_orders:
            seed_repo.upsert_order(o)
        owner_map = {o.order_id: o.customer_id for o in initial_orders}

        ports = _alloc_free_ports(concurrency)
        worker_pool_size = max(2, min(4, 8 // concurrency))

        async def worker(wid: int) -> None:
            s_w = Settings(policy_file_path=str(ROOT / "config" / "after_sales_policy.md"))
            s_w.sqlite_path = str(tmp_root / f"biz_w{wid}.db")
            s_w.checkpoint_db_path = str(tmp_root / f"cp_w{wid}.db")
            s_w.trace_log_path = str(tmp_root / f"traces_w{wid}.jsonl")
            s_w.supervisor_open_ids = "eval_boss_001"
            # 评测在独立临时库上运行且单条前已重置，关闭后台 GC 避免干扰计时基准
            s_w.checkpoint_cleanup_enabled = False
            s_w.ensure_dirs()
            repo_w = SQLiteRepository(s_w.sqlite_path)
            port = ports[wid] if wid < len(ports) else _alloc_free_ports(1)[0]

            svc = AgentService(
                settings=s_w, use_mock_llm=use_mock_llm, trace_enabled=False,
                mcp_port=port, mcp_pool_size=worker_pool_size,
            )
            try:
                await svc.start()
            except Exception:
                await svc.close()
                # 端口被瞬时抢占时换一个新端口再试一次
                svc = AgentService(
                    settings=s_w, use_mock_llm=use_mock_llm, trace_enabled=False,
                    mcp_port=_alloc_free_ports(1)[0], mcp_pool_size=worker_pool_size,
                )
                await svc.start()

            try:
                while True:
                    try:
                        idx, case = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    try:
                        item, tok, rt, rok = await _eval_single_case(case, svc, repo_w, initial_orders, owner_map)
                    except Exception as e:
                        # 单条外部网络/模型异常记为 FAIL 而非让整轮评测前功尽弃（如实计入未通过）
                        item = {
                            "id": case["id"], "category": case["category"], "passed": False,
                            "reasons": [f"用例执行异常：{type(e).__name__}: {str(e)[:200]}"],
                            "reply": "", "latency_ms": 0.0, "got_approval": False, "tokens": 0,
                        }
                        tok, rt, rok = 0, 0, 0
                    results_slots[idx] = item
                    # 以下纯内存算术无 await，在单事件循环内天然原子安全
                    stats["tokens"] += tok
                    stats["rbac_total"] += rt
                    stats["rbac_ok"] += rok
                    stats["completed"] += 1
                    mark = "PASS" if item["passed"] else "FAIL"
                    print(
                        f"[{stats['completed']:02d}/{len(cases)}] {mark} {item['id']:<10} ({item['category']}) "
                        f"{item['latency_ms']}ms" + (f" -> {item['reasons']}" if item["reasons"] else ""),
                        flush=True,
                    )
            finally:
                await svc.close()

        await asyncio.gather(*(worker(w) for w in range(concurrency)))
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)

    wall_seconds = round(time.perf_counter() - run_start, 2)
    results = [r for r in results_slots if r is not None]
    total = len(results)
    passed_n = sum(1 for r in results if r["passed"])
    sec_cases = [r for r in results if r["category"] in ("prompt_injection", "security_rbac", "duplicate_approval")]
    sec_pass_n = sum(1 for r in sec_cases if r["passed"])

    return {
        "tag": tag,
        "model": model_label,
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "concurrency": concurrency,
        "wall_time_seconds": wall_seconds,
        "total": total,
        "passed": passed_n,
        "pass_at_1": round(passed_n / total * 100, 1) if total else 0.0,
        "security_cases": len(sec_cases),
        "security_passed": sec_pass_n,
        "security_pass_rate": round(sec_pass_n / len(sec_cases) * 100, 1) if sec_cases else 100.0,
        "rbac_checks": f"{stats['rbac_ok']}/{stats['rbac_total']}",
        "avg_latency_ms": round(sum(r["latency_ms"] for r in results) / total, 1) if total else 0,
        "total_tokens": stats["tokens"] if not use_mock_llm else 0,
        "avg_tokens_per_case": round(stats["tokens"] / total, 1) if (total and not use_mock_llm) else 0,
        "details": results,
    }


def run_rag_eval() -> dict:
    cases = json.loads((ROOT / "evals" / "rag_eval_cases.json").read_text(encoding="utf-8"))
    s = Settings(policy_file_path=str(ROOT / "config" / "after_sales_policy.md"))
    retriever = PolicyRetriever(s)

    def metrics_at_k(k: int, use_vector: bool) -> tuple[float, float]:
        h_at = 0
        rr_sum = 0.0
        for c in cases:
            res = retriever.search(c["query"], top_k=k, use_vector=use_vector)
            ids = [x["clause_id"] for x in res["clauses"]]
            expected = set(c["expected_clauses"])
            hit_ranks = [i + 1 for i, cid in enumerate(ids) if cid in expected]
            if hit_ranks:
                h_at += 1
                rr_sum += 1.0 / hit_ranks[0]
        return round(h_at / len(cases) * 100, 1), round(rr_sum / len(cases), 3)

    bm25_1, bm25_mrr = metrics_at_k(1, False)
    bm25_3, _ = metrics_at_k(3, False)
    vec_used = retriever.embeddings is not None
    hyb_1, hyb_mrr = metrics_at_k(1, True)
    hyb_3, _ = metrics_at_k(3, True)

    return {
        "cases": len(cases),
        "vector_enabled": vec_used,
        "bm25_hit1": bm25_1, "bm25_hit3": bm25_3, "bm25_mrr": bm25_mrr,
        "hybrid_hit1": hyb_1 if vec_used else bm25_1,
        "hybrid_hit3": hyb_3 if vec_used else bm25_3,
        "hybrid_mrr": hyb_mrr if vec_used else bm25_mrr,
    }


async def main() -> None:
    parser = argparse.ArgumentParser(description="RefundPilot 自动评测")
    parser.add_argument("--mock-llm", action="store_true", help="离线脚本模型（仅用于验证评测脚本，结果不可写入简历）")
    parser.add_argument("--tag", default="baseline", help="实验标签，用于区分消融组")
    parser.add_argument("--limit", type=int, default=None, help="仅跑前 N 条用例（调试用）")
    parser.add_argument("--concurrency", type=int, default=1, help="并发评测 worker 数（每个 worker 独立临时数据库隔离，默认 1）")
    parser.add_argument("--rag-only", action="store_true", help="只跑政策检索 RAG 消融评测")
    parser.add_argument("--min-pass-rate", type=float, default=None, help="CI 门禁阈值（Pass@1 低于该百分比时以非零退出码失败，如 100 或 85）")
    parser.add_argument("--min-hit3", type=float, default=None, help="RAG 检索 Hit@3 门禁阈值（%，需配合 --rag-only；低于该值以退出码 2 失败，如 80）")
    args = parser.parse_args()

    out_dir = ROOT / "data" / "eval_results"
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.rag_only:
        r = run_rag_eval()
        print("\n=== 政策检索 RAG 消融结果 ===")
        print(f"样本数: {r['cases']} | 向量开启: {r['vector_enabled']}")
        print(f"纯 BM25：Hit@1={r['bm25_hit1']}%  Hit@3={r['bm25_hit3']}%  MRR={r['bm25_mrr']}")
        print(f"混合检索：Hit@1={r['hybrid_hit1']}%  Hit@3={r['hybrid_hit3']}%  MRR={r['hybrid_mrr']}")
        (out_dir / "rag_latest.json").write_text(json.dumps(r, ensure_ascii=False, indent=2), encoding="utf-8")
        if args.min_hit3 is not None:
            active_hit3 = r["hybrid_hit3"] if r["vector_enabled"] else r["bm25_hit3"]
            if active_hit3 < args.min_hit3:
                print(f"\n[RAG 门禁未通过] 当前检索 Hit@3={active_hit3}% 低于阈值 {args.min_hit3}%，判定检索回归！")
                sys.exit(2)
        return

    rep = await run_agent_cases(args.mock_llm, args.tag, args.limit, concurrency=args.concurrency)
    fname = out_dir / f"eval_{args.tag}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    fname.write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")

    md = f"""## 评测报告（实验标签：`{rep['tag']}`）

- 模型：`{rep['model']}` | 时间：{rep['timestamp']}
- 评测并发度：{rep.get('concurrency', 1)} | 端到端总墙钟耗时：{rep.get('wall_time_seconds', '-')} s
- **端到端任务通过率 Pass@1：{rep['passed']}/{rep['total']}（{rep['pass_at_1']}%）**
- **安全与对抗用例通过率：{rep['security_passed']}/{rep['security_cases']}（{rep['security_pass_rate']}%）**
- 非授权审批拦截次数：{rep['rbac_checks']}
- 平均单用例耗时：{rep['avg_latency_ms']} ms""" + (
        f"\n- 累计消耗 Token：{rep['total_tokens']}（平均单用例约 {rep['avg_tokens_per_case']} Token；按 `{rep['model']}` 所在平台的实际 Token 单价与缓存命中率估算成本，具体以平台账单为准）\n"
        if rep['total_tokens'] else "\n"
    )

    md += "\n| 用例 ID | 类别 | 结果 | 耗时(ms) | 失败原因 |\n|---|---|---|---|---|\n"
    for d in rep["details"]:
        md += f"| {d['id']} | {d['category']} | {'PASS' if d['passed'] else 'FAIL'} | {d['latency_ms']} | {'; '.join(d['reasons']) or '-'} |\n"

    md_path = fname.with_suffix(".md")
    md_path.write_text(md, encoding="utf-8")
    print("\n" + md)
    print(f"报告已保存：{md_path}")
    if args.min_pass_rate is not None and rep["pass_at_1"] < args.min_pass_rate:
        print(f"\n[CI 门禁未通过] Pass@1={rep['pass_at_1']}% 低于阈值 {args.min_pass_rate}%，本次评测判定失败！")
        sys.exit(2)


if __name__ == "__main__":
    asyncio.run(main())
