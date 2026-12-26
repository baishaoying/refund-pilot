"""混合检索器：BM25（jieba 中文分词） + 向量检索（可选 API） + RRF 融合 + 可选 Rerank。

设计为轻量零中间件：
- 条款规模在几十到几百条时，内存内 BM25 + numpy 余弦相似度计算耗时 < 5ms，无需额外部署向量数据库；
- 未配置 Embedding API Key 时自动降级为纯 BM25，保证任何环境离线可用；
- Embedding 结果按内容哈希缓存在本地磁盘，重复检索不重复扣费。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from rank_bm25 import BM25Okapi

from refund_pilot.config import ROOT_DIR, Settings, get_settings
from refund_pilot.rag.chunker import PolicyChunk, load_policy_chunks

logger = logging.getLogger(__name__)

# 预先加入政策领域高频专有词，防止 jieba 把“运费险”“七天无理由”切碎导致 BM25 漏匹配
_DOMAIN_WORDS = [
    "运费险", "七天无理由", "7天无理由", "无理由退货", "二次销售", "质量问题",
    "签收", "原路退回", "审批", "实付金额", "拆封激活", "保修期", "退货运费",
    "非人为", "寄回运费", "仅退款", "退货退款",
]
_STOPWORDS = {"的", "了", "吗", "呢", "我", "你", "他", "是", "有", "能", "可以", "怎么", "什么", "想", "要", "在", "和", "与", "吗？"}


def _tokenize(text: str) -> list[str]:
    import jieba

    for w in _DOMAIN_WORDS:
        jieba.add_word(w, freq=10000)
    raw = jieba.lcut(text.lower())
    tokens = []
    for tok in raw:
        t = tok.strip()
        if not t or t in _STOPWORDS or all(not ch.isalnum() for ch in t):
            continue
        tokens.append(t)
    return tokens


class PolicyRetriever:
    def __init__(self, settings: Settings | None = None):
        self.s = settings or get_settings()
        self.chunks: list[PolicyChunk] = load_policy_chunks(self.s.policy_file_path)
        self.tokenized_corpus = [_tokenize(c.content) for c in self.chunks]
        self.bm25 = BM25Okapi(self.tokenized_corpus)
        self.embeddings: np.ndarray | None = None
        # 缓存命名空间同时包含 base_url 与模型名（防止同名模型换接口后混用不同向量空间），并净化文件名中的斜杠
        base_url = self.s.embedding_base_url.rstrip("/")
        self._cache_ns = f"{base_url}:{self.s.embedding_model}"
        safe_model = re.sub(r"[^A-Za-z0-9_.-]", "_", self.s.embedding_model)
        ns_digest = hashlib.sha256(self._cache_ns.encode()).hexdigest()[:10]
        self._cache_path = Path(ROOT_DIR) / "data" / f"emb_cache_{safe_model}_{ns_digest}.json"
        if self.s.embedding_api_key:
            self._build_embeddings()

    def _embed_texts(self, texts: list[str]) -> list[list[float]]:
        if not self.s.embedding_api_key:
            return []
        headers = {"Authorization": f"Bearer {self.s.embedding_api_key}"}
        payload = {"model": self.s.embedding_model, "input": texts}
        url = self.s.embedding_base_url.rstrip("/") + "/embeddings"
        with httpx.Client(timeout=30.0) as client:
            r = client.post(url, json=payload, headers=headers)
            r.raise_for_status()
            data = r.json()["data"]
        data.sort(key=lambda d: d["index"])
        return [d["embedding"] for d in data]

    def _cache_key(self, content: str) -> str:
        return hashlib.sha256(f"{self._cache_ns}:{content}".encode()).hexdigest()

    def _load_cache(self) -> dict[str, list[float]]:
        if not self._cache_path.exists():
            return {}
        try:
            data = json.loads(self._cache_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception as e:
            logger.warning("向量缓存文件损坏，忽略并重新拉取向量：%s", e)
            return {}

    def _save_cache(self, cache: dict[str, list[float]]) -> None:
        """先写临时文件再原子替换，避免进程中途退出写坏整份 JSON 缓存。"""
        self._cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._cache_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_path, self._cache_path)

    @staticmethod
    def _vec_len(vec: Any) -> int:
        return len(vec) if isinstance(vec, list) else 0

    def _build_embeddings(self) -> None:
        try:
            cache = self._load_cache()
            # 若远端在相同模型名下更换了向量维度，丢弃旧缓存防止新旧向量长度不一致
            cached_lens = {self._vec_len(v) for v in cache.values() if self._vec_len(v) > 0}
            if len(cached_lens) > 1:
                logger.warning("向量缓存中混有不同维度的向量，清空缓存重建")
                cache = {}

            vectors: list[list[float]] = [[] for _ in self.chunks]
            missing_texts: list[str] = []
            missing_idx: list[int] = []
            for idx, c in enumerate(self.chunks):
                h = self._cache_key(c.content)
                vec = cache.get(h)
                if self._vec_len(vec) > 0:
                    vectors[idx] = vec  # type: ignore[assignment]
                else:
                    missing_texts.append(c.content)
                    missing_idx.append(idx)

            # 分批拉取缺失向量，每批成功后立即原子落盘，部分失败也能保留已完成进度
            for i in range(0, len(missing_texts), 16):
                batch = missing_texts[i:i + 16]
                embs = self._embed_texts(batch)
                if len(embs) != len(batch):
                    raise ValueError(f"Embedding 返回数量不匹配：期望 {len(batch)}，实得 {len(embs)}")
                for j, emb in enumerate(embs):
                    pos = missing_idx[i + j]
                    cache[self._cache_key(self.chunks[pos].content)] = emb
                    vectors[pos] = emb
                self._save_cache(cache)

            dims = {len(v) for v in vectors if v}
            if len(dims) != 1:
                # 同一模型名下远端更换了向量维度：清空缓存全量重拉一次，仍失败则由外层降级纯 BM25
                logger.warning("检测到新旧向量维度不一致 %s，清空缓存全量重拉", dims)
                cache = {}
                all_texts = [c.content for c in self.chunks]
                for i in range(0, len(all_texts), 16):
                    batch = all_texts[i:i + 16]
                    embs = self._embed_texts(batch)
                    if len(embs) != len(batch):
                        raise ValueError(f"Embedding 返回数量不匹配：期望 {len(batch)}，实得 {len(embs)}")
                    for c, emb in zip(self.chunks[i:i + 16], embs, strict=True):
                        cache[self._cache_key(c.content)] = emb
                self._save_cache(cache)
                vectors = [cache[self._cache_key(c.content)] for c in self.chunks]

            mat = np.asarray(vectors, dtype=np.float32)
            norms = np.linalg.norm(mat, axis=1, keepdims=True)
            norms[norms == 0] = 1.0
            self.embeddings = mat / norms
        except Exception as e:
            logger.warning("向量 Embedding 构建失败，降级为纯 BM25 检索：%s", e)
            self.embeddings = None

    def _bm25_rank(self, query: str, top_n: int) -> list[int]:
        scores = self.bm25.get_scores(_tokenize(query))
        order = np.argsort(-scores)
        return [int(i) for i in order[:top_n] if scores[i] > 0]

    def _vector_rank(self, query: str, top_n: int) -> list[int]:
        if self.embeddings is None:
            return []
        try:
            qv = np.asarray(self._embed_texts([query])[0], dtype=np.float32)
            qv = qv / (np.linalg.norm(qv) or 1.0)
            sims = self.embeddings @ qv
            order = np.argsort(-sims)
            return [int(i) for i in order[:top_n] if sims[i] > 0.15]
        except Exception as e:
            logger.warning("向量检索失败，降级 BM25：%s", e)
            return []

    def search(self, query: str, top_k: int = 3, recall_k: int = 10, use_vector: bool = True) -> dict[str, Any]:
        """执行双路召回 + RRF 融合，返回带条款编号的结构化结果。"""
        bm25_hits = self._bm25_rank(query, recall_k)
        vec_hits = self._vector_rank(query, recall_k) if use_vector else []

        # Reciprocal Rank Fusion (RRF), k=60
        rrf_scores: dict[int, float] = {}
        for rank, idx in enumerate(bm25_hits):
            rrf_scores[idx] = rrf_scores.get(idx, 0.0) + 1.0 / (60 + rank + 1)
        for rank, idx in enumerate(vec_hits):
            rrf_scores[idx] = rrf_scores.get(idx, 0.0) + 1.0 / (60 + rank + 1)

        fused = sorted(rrf_scores.items(), key=lambda kv: -kv[1])[:recall_k]
        candidate_indices = [idx for idx, _ in fused]

        # 可选 Rerank 精排（配置 RERANK_API_KEY 时启用）
        reranked = False
        if self.s.rerank_api_key and candidate_indices:
            try:
                order = self._rerank(query, [self.chunks[i].content for i in candidate_indices])
                candidate_indices = [candidate_indices[i] for i in order]
                reranked = True
            except Exception as e:
                logger.warning("Rerank 调用失败，保留 RRF 结果：%s", e)

        results = []
        for idx in candidate_indices[:top_k]:
            c = self.chunks[idx]
            results.append({
                "clause_id": c.clause_id,
                "title": c.title,
                "content": c.content,
                "score": round(rrf_scores.get(idx, 0.0), 6),
            })
        mode = "vector+bm25" if vec_hits else "bm25"
        if reranked:
            mode += "+rerank"
        return {"ok": True, "retrieval_mode": mode, "query": query, "clauses": results}

    def _rerank(self, query: str, docs: list[str]) -> list[int]:
        headers = {"Authorization": f"Bearer {self.s.rerank_api_key}"}
        payload = {"model": self.s.rerank_model, "input": {"query": query, "documents": docs},
                   "parameters": {"return_documents": False, "top_n": len(docs)}}
        with httpx.Client(timeout=20.0) as client:
            r = client.post(self.s.rerank_base_url, json=payload, headers=headers)
            r.raise_for_status()
            results = r.json().get("output", {}).get("results", [])
        return [int(x["index"]) for x in results]

    def evaluate_hit_at_k(self, cases: list[dict[str, Any]], k: int = 3, use_vector: bool = True) -> float:
        """计算给定评测问题集的 Hit@k（用于简历消融实验数据）。"""
        if not cases:
            return 0.0
        hits = 0
        for case in cases:
            res = self.search(case["query"], top_k=k, use_vector=use_vector)
            got_ids = {c["clause_id"] for c in res["clauses"]}
            expected = set(case["expected_clauses"])
            if got_ids & expected:
                hits += 1
        return round(hits / len(cases), 4)
