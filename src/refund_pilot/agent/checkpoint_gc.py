"""LangGraph AsyncSqliteSaver 检查点库的磁盘治理（WAL + 增量自动清理 + 保留窗口清理）。

为什么需要它：
AsyncSqliteSaver 默认每个 super-step 写一条全量状态快照（含完整 messages 列表）且从不清理，
长会话快照数与单条快照体积双增长，存储呈 O(N²) 膨胀，且默认 rollback 日志模式限制读写并发。

安全不变量（绝不破坏挂起审批恢复）：
1. 每个 (thread_id, checkpoint_ns) 最新 `keep_last`（至少 2）条快照无条件保留——
   HITL `interrupt` 的恢复状态与 pending writes 就保存在最新快照中，因此挂起审批永不被删断链；
2. 时间戳在 `retention_days` 以内的新快照全部保留；
3. 当前正在执行中的 thread_id（protected_thread_ids）本轮整体跳过；
4. 删除 checkpoints 时同事务删除对应的 writes 行（绝不遗留孤儿 writes 外键脏数据）；
5. 清理在独立 SQLite 连接 + 后台线程执行，不抢占 saver 自有连接，并回收 WAL 文件体积。
"""
from __future__ import annotations

import logging
import sqlite3
import time
import uuid
from collections.abc import Collection
from contextlib import suppress
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# UUID epoch（1582-10-15）到 Unix epoch（1970-01-01）的毫秒偏移
_UUID_EPOCH_OFFSET_MS = 12_219_292_800_000


def checkpoint_time_ms(checkpoint_id: str) -> int | None:
    """从 LangGraph 的 UUIDv6（兼容 UUIDv1）checkpoint_id 解析 Unix 毫秒时间戳；解析失败返回 None。"""
    try:
        u = uuid.UUID(str(checkpoint_id))
    except (ValueError, AttributeError, TypeError):
        return None
    if u.version == 6:
        ts60 = (u.time_low << 28) | (u.time_mid << 12) | (u.fields[2] & 0x0FFF)
    elif u.version == 1:
        ts60 = u.time
    else:
        return None
    return ts60 // 10_000 - _UUID_EPOCH_OFFSET_MS


def init_checkpoint_db_pragmas(db_path: str) -> dict[str, Any]:
    """初始化 checkpoint 数据库的持久化 PRAGMA（WAL、INCREMENTAL 自动碎片回收、busy_timeout）。

    在 AsyncSqliteSaver 建表之前调用可零成本启用 auto_vacuum；对已有库则尽量原地开启 WAL。
    """
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30.0, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        # 空库时立即开启 incremental auto_vacuum，让后续删除的行页可以真正还给操作系统
        has_tables = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchone()[0]
        auto_vac = int(conn.execute("PRAGMA auto_vacuum").fetchone()[0])
        if auto_vac == 0:
            conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
            # 空库或很小的库直接 VACUUM 一次即可生效；超大历史库不强做全量重写以免长时间锁库
            size_bytes = Path(db_path).stat().st_size if Path(db_path).exists() else 0
            if has_tables == 0 or size_bytes < 50 * 1024 * 1024:
                conn.execute("VACUUM")
            auto_vac = int(conn.execute("PRAGMA auto_vacuum").fetchone()[0])
        return {"journal_mode": str(mode).lower(), "auto_vacuum": auto_vac}
    finally:
        conn.close()


def prune_checkpoints_sync(
    db_path: str,
    retention_days: float = 7.0,
    keep_last: int = 8,
    protected_thread_ids: Collection[str] = (),
) -> dict[str, int]:
    """同步执行一轮检查点清理（由调用方通过 asyncio.to_thread 在线程池运行）。

    返回删除的 checkpoints / writes 行数与保留统计，便于监控与测试断言。
    """
    keep_n = max(2, int(keep_last))
    cutoff_ms = int((time.time() - float(retention_days) * 86400.0) * 1000)
    protected = set(protected_thread_ids or ())
    stats = {"deleted_checkpoints": 0, "deleted_writes": 0, "kept_checkpoints": 0, "protected_threads": len(protected)}

    conn = sqlite3.connect(db_path, timeout=30.0, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA journal_mode=WAL")
        tbls = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "checkpoints" not in tbls:
            return stats
        has_writes = "writes" in tbls

        rows = conn.execute(
            "SELECT thread_id, checkpoint_ns, checkpoint_id FROM checkpoints "
            "ORDER BY thread_id, checkpoint_ns, checkpoint_id DESC"
        ).fetchall()

        groups: dict[tuple[str, str], list[tuple[str, str, str]]] = {}
        for tid, ns, cid in rows:
            groups.setdefault((tid, ns), []).append((tid, ns, cid))

        to_delete: list[tuple[str, str, str]] = []
        for (tid, _ns), items in groups.items():
            if tid in protected:
                stats["kept_checkpoints"] += len(items)
                continue
            for idx, item in enumerate(items):
                if idx < keep_n:
                    stats["kept_checkpoints"] += 1
                    continue
                ts_ms = checkpoint_time_ms(item[2])
                if ts_ms is None or ts_ms >= cutoff_ms:
                    # 时间未知或仍在保留期内：保留
                    stats["kept_checkpoints"] += 1
                else:
                    to_delete.append(item)

        if not to_delete:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            return stats

        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "CREATE TEMP TABLE IF NOT EXISTS _rp_del_cp ("
                "thread_id TEXT NOT NULL, checkpoint_ns TEXT NOT NULL, checkpoint_id TEXT NOT NULL, "
                "PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)) WITHOUT ROWID"
            )
            for i in range(0, len(to_delete), 2000):
                conn.executemany("INSERT OR IGNORE INTO _rp_del_cp VALUES (?, ?, ?)", to_delete[i:i + 2000])
            sub = "SELECT thread_id, checkpoint_ns, checkpoint_id FROM _rp_del_cp"
            if has_writes:
                cur = conn.execute(
                    f"DELETE FROM writes WHERE (thread_id, checkpoint_ns, checkpoint_id) IN ({sub})"
                )
                stats["deleted_writes"] = max(0, cur.rowcount)
            cur = conn.execute(f"DELETE FROM checkpoints WHERE (thread_id, checkpoint_ns, checkpoint_id) IN ({sub})")
            stats["deleted_checkpoints"] = max(0, cur.rowcount)
            conn.execute("DROP TABLE _rp_del_cp")
            conn.execute("COMMIT")
        except Exception:
            with suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise

        # 提交后再收缩 WAL 文件与空闲页（可能与其他连接并发，失败不影响主流程）
        for pragma_sql in ("PRAGMA wal_checkpoint(TRUNCATE)", "PRAGMA incremental_vacuum(500)"):
            try:
                conn.execute(pragma_sql).fetchall()
            except sqlite3.Error as e:
                logger.debug("checkpoint 空间回收 PRAGMA 暂时跳过：%s", e)
        return stats
    finally:
        conn.close()
