import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from refund_pilot.config import Settings
from refund_pilot.repository.sqlite_repo import SQLiteRepository, seed_builtin_demo_orders


@pytest.fixture()
def biz_env(tmp_path):
    """每个测试独立的临时数据库与 Settings。"""
    db_path = str(tmp_path / "biz.db")
    repo = SQLiteRepository(db_path)
    seed_builtin_demo_orders(repo)
    settings = Settings(
        sqlite_path=db_path,
        checkpoint_db_path=str(tmp_path / "cp.db"),
        trace_log_path=str(tmp_path / "trace.jsonl"),
        policy_file_path=str(ROOT / "config" / "after_sales_policy.md"),
        supervisor_open_ids="boss_001",
        auto_approve_limit=200.0,
    )
    settings.ensure_dirs()
    return settings, repo
