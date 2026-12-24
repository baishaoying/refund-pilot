"""RAG 政策检索测试：结构化切分与检索命中率。"""
import json
from pathlib import Path

from refund_pilot.rag import PolicyRetriever
from refund_pilot.rag.chunker import load_policy_chunks


def test_policy_chunks_have_no_empty_duplicates():
    chunks = load_policy_chunks("config/after_sales_policy.md")
    # 手册共 11 个正式条款
    assert len(chunks) == 11
    ids = [c.clause_id for c in chunks]
    assert len(ids) == len(set(ids)), "存在重复条款 chunk"
    for c in chunks:
        assert len(c.content) > 60, f"条款 {c.clause_id} 内容过短或为空壳"


def test_bm25_retrieves_expected_clauses(biz_env):
    s, _ = biz_env
    retriever = PolicyRetriever(s)
    res = retriever.search("耳机拆封激活了还能七天无理由退吗", top_k=3, use_vector=False)
    ids = [c["clause_id"] for c in res["clauses"]]
    assert "POL-103" in ids or "POL-201" in ids

    res2 = retriever.search("运费险首重赔多少钱", top_k=3, use_vector=False)
    ids2 = [c["clause_id"] for c in res2["clauses"]]
    assert "POL-301" in ids2


def test_rag_benchmark_report(biz_env):
    s, _ = biz_env
    retriever = PolicyRetriever(s)
    cases = json.loads(Path("evals/rag_eval_cases.json").read_text(encoding="utf-8"))
    hit3 = retriever.evaluate_hit_at_k(cases, k=3, use_vector=False)
    print(f"\n纯 BM25 政策检索基线 Hit@3 = {hit3 * 100:.1f}%")
    assert hit3 >= 0.80, f"基线 Hit@3 偏低：{hit3}"
