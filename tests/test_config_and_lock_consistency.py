"""工程配置一致性测试：Compose 变量透传、.env.example 字段映射、Docker 锁文件与 pyproject 区间一致、RAG 门禁。"""
from __future__ import annotations

import asyncio
import sys
import tomllib
from pathlib import Path

import pytest
import yaml
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from refund_pilot.config import ROOT_DIR, Settings

ROOT = Path(ROOT_DIR)


def test_env_example_keys_map_to_settings_fields():
    """.env.example 中每个 KEY 都必须是合法的 Settings 字段名，防止文档拼写错误或配置漂移。"""
    fields = set(Settings.model_fields.keys())
    unknown = []
    for raw in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key = line.split("=", 1)[0].strip().lower()
        if key not in fields:
            unknown.append(key)
    assert not unknown, f".env.example 中存在 Settings 不认识的配置项：{unknown}"


def test_embedding_base_url_default_is_absolute_url():
    s = Settings(embedding_api_key="")
    assert s.embedding_base_url.startswith("https://")
    assert Settings(embedding_api_key="sk-test").embedding_base_url.rstrip("/").startswith("https://")


def test_docker_compose_forwards_all_runtime_groups():
    """docker-compose 必须透传 RAG/多维表格/飞书/Web 令牌变量，避免 .env 在容器内静默失效。"""
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    env = compose["services"]["refund-pilot-web"]["environment"]
    required_keys = {
        "LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL", "SUPERVISOR_OPEN_IDS",
        "EMBEDDING_API_KEY", "EMBEDDING_BASE_URL", "EMBEDDING_MODEL",
        "RERANK_API_KEY", "RERANK_MODEL", "FEISHU_ADMIN_CHAT_ID", "FEISHU_BOT_OPEN_ID",
        "STORAGE_BACKEND", "FEISHU_BITABLE_APP_TOKEN", "FEISHU_TABLE_ORDERS", "FEISHU_TABLE_TICKETS",
        "WEB_DEMO_TOKEN", "WEB_RATE_LIMIT_PER_MINUTE",
    }
    missing = required_keys - set(env.keys())
    assert not missing, f"docker-compose.yml 漏传环境变量：{sorted(missing)}"


def test_docker_constraints_lock_satisfies_pyproject_ranges():
    """Docker 使用的 constraints.lock 必须精确锁定，且满足 pyproject 所有直接依赖版本区间；杜绝双轨 requirements.txt。"""
    assert not (ROOT / "requirements.txt").exists(), "不应再保留双轨 requirements.txt（统一以 pyproject.toml 声明依赖）"

    lock_pins: dict[str, str] = {}
    for raw in (ROOT / "docker" / "constraints.lock").read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        spec_part = line.split(" ;", 1)[0].strip()
        assert "==" in spec_part, f"锁文件中出现非精确版本行：{line}"
        name, ver = spec_part.split("==", 1)
        lock_pins[canonicalize_name(name)] = ver.strip()

    assert len(lock_pins) >= 50, "锁文件应包含完整传递依赖，而非只有几个顶层包"

    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    for dep_str in pyproject["project"]["dependencies"]:
        req = Requirement(dep_str)
        cname = canonicalize_name(req.name)
        assert cname in lock_pins, f"直接依赖 {req.name} 未在 docker/constraints.lock 中锁定"
        assert req.specifier.contains(lock_pins[cname], prereleases=True), (
            f"锁文件版本 {req.name}=={lock_pins[cname]} 不满足 pyproject 区间 {req.specifier}"
        )


def test_rag_min_hit3_gate_enforced(monkeypatch, tmp_path):
    """--rag-only 配合 --min-hit3 时，低于检索阈值必须退出码 2 失败，达标则正常退出 0。"""
    import scripts.run_eval as run_eval

    fake_r = {
        "cases": 32, "vector_enabled": False,
        "bm25_hit1": 75.0, "bm25_hit3": 87.5, "bm25_mrr": 0.75,
        "hybrid_hit1": 75.0, "hybrid_hit3": 87.5, "hybrid_mrr": 0.75,
    }
    monkeypatch.setattr(run_eval, "run_rag_eval", lambda: fake_r)
    monkeypatch.setattr(run_eval, "ROOT", tmp_path)  # 报告写入临时目录，不污染仓库 data/

    monkeypatch.setattr(sys, "argv", ["run_eval.py", "--rag-only", "--min-hit3", "80"])
    asyncio.run(run_eval.main())  # 87.5 >= 80：正常返回不抛 SystemExit

    monkeypatch.setattr(sys, "argv", ["run_eval.py", "--rag-only", "--min-hit3", "90"])
    with pytest.raises(SystemExit) as ei:
        asyncio.run(run_eval.main())
    assert ei.value.code == 2
