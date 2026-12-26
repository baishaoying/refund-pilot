"""维护性加固专项测试：版本单源、会话锁回收、RAG 向量缓存自愈与隔离。"""
from __future__ import annotations

import asyncio
import importlib.metadata
import json
import tomllib
from pathlib import Path

import refund_pilot
from refund_pilot.agent.service import AgentService
from refund_pilot.rag.retriever import PolicyRetriever
from refund_pilot.web.app import create_web_app

ROOT = Path(__file__).resolve().parents[1]


def test_version_single_source(biz_env):
    """pyproject / 包 __version__ / FastAPI 元数据三处版本必须一致（直接读 pyproject，升版本无需改测试）。"""
    settings, _ = biz_env
    pyproject_v = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    meta_v = importlib.metadata.version("refund-pilot")
    assert pyproject_v == refund_pilot.__version__ == meta_v
    app = create_web_app(settings=settings, use_mock_llm=True)
    assert app.version == meta_v


async def test_session_locks_reclaimed_and_mutual_exclusion():
    """会话锁在并发互斥正确的前提下，使用完毕后不驻留内存。"""
    svc = AgentService.__new__(AgentService)
    svc._session_locks = {}
    svc._session_lock_refs = {}
    svc._locks_guard = asyncio.Lock()

    active_by_session: dict[str, int] = {}
    overlaps_within_session = 0
    max_concurrent_sessions = 0

    async def worker(sid: str) -> None:
        nonlocal overlaps_within_session, max_concurrent_sessions
        async with svc._session_guard(sid):
            active_by_session[sid] = active_by_session.get(sid, 0) + 1
            if active_by_session[sid] > 1:
                overlaps_within_session += 1
            concurrent = sum(1 for v in active_by_session.values() if v > 0)
            max_concurrent_sessions = max(max_concurrent_sessions, concurrent)
            await asyncio.sleep(0.02)
            active_by_session[sid] -= 1

    # 10 个不同会话 + 5 个重复会话共 15 个协程：同会话严格互斥、跨会话并行、结束后锁全部回收
    tasks = [worker(f"sess_{i % 10}") for i in range(15)]
    await asyncio.gather(*tasks)
    assert overlaps_within_session == 0
    assert max_concurrent_sessions > 1
    assert svc._session_locks == {}
    assert svc._session_lock_refs == {}


def _make_offline_retriever(tmp_path, biz_env, monkeypatch, model="text-embedding-v3", base_url="https://api.example.com/v1", dim=4):
    settings, _ = biz_env
    settings.embedding_api_key = "fake-embed-key"
    settings.embedding_model = model
    settings.embedding_base_url = base_url

    import refund_pilot.rag.retriever as ret_mod

    monkeypatch.setattr(ret_mod, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(
        PolicyRetriever,
        "_embed_texts",
        lambda self, texts: [[float((i + 1) * (j + 1)) for j in range(dim)] for i in range(len(texts))],
    )
    return PolicyRetriever(settings=settings)


def test_embedding_cache_recovers_from_corrupt_file(tmp_path, biz_env, monkeypatch):
    """缓存 JSON 被写坏时能自愈重建，且采用原子写入不留临时文件。"""
    r1 = _make_offline_retriever(tmp_path, biz_env, monkeypatch)
    cache_file = r1._cache_path
    assert cache_file.exists()
    valid_data = json.loads(cache_file.read_text(encoding="utf-8"))
    assert len(valid_data) == len(r1.chunks)

    # 人为写入截断的损坏 JSON，重建应自动忽略旧缓存并重新拉取成功
    cache_file.write_text('{"broken": [0.1, 0.', encoding="utf-8")
    r2 = PolicyRetriever(settings=r1.s)
    assert r2.embeddings is not None
    assert r2.embeddings.shape == (len(r2.chunks), 4)
    assert json.loads(cache_file.read_text(encoding="utf-8"))
    assert not cache_file.with_suffix(".json.tmp").exists()


def test_embedding_cache_isolated_by_base_url_and_sanitized_filename(tmp_path, biz_env, monkeypatch):
    """同名模型切换 base_url 不串缓存；含斜杠的模型名不会拼出非法目录路径。"""
    r_a = _make_offline_retriever(tmp_path, biz_env, monkeypatch, model="BAAI/bge-m3", base_url="https://a.example.com/v1")
    r_b = _make_offline_retriever(tmp_path, biz_env, monkeypatch, model="BAAI/bge-m3", base_url="https://b.example.com/v1")

    assert "/" not in r_a._cache_path.name and "\\" not in r_a._cache_path.name
    assert r_a._cache_path.name != r_b._cache_path.name
    assert r_a._cache_key("同一段政策文本") != r_b._cache_key("同一段政策文本")
    assert r_a.embeddings is not None and r_b.embeddings is not None
