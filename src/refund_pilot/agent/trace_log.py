"""非阻塞、带大小轮转的 JSONL Trace 审计日志写入器。

设计目标（资源治理）：
1. 业务协程 / 飞书回调线程只向有界内存队列 `put_nowait`，绝不在调用线程执行文件 open/write；
2. 队列满时丢弃观测日志并计数（dropped_count），绝不让磁盘抖动拖慢退款主链路或撑爆内存；
3. 单写线程独占 `RotatingFileHandler`，跨平台（含 Windows 文件锁场景）安全轮转，限制磁盘总占用。
"""
from __future__ import annotations

import json
import logging
import queue
import threading
from contextlib import suppress
from logging.handlers import RotatingFileHandler
from typing import Any

logger = logging.getLogger(__name__)


class AsyncTraceWriter:
    def __init__(
        self,
        path: str,
        max_bytes: int = 10 * 1024 * 1024,
        backup_count: int = 3,
        queue_size: int = 10000,
    ) -> None:
        self.path = path
        self.max_bytes = max(1024, int(max_bytes))
        self.backup_count = max(1, int(backup_count))
        self._queue: queue.Queue[str | None] = queue.Queue(maxsize=max(16, int(queue_size)))
        self._closed = False
        self._close_lock = threading.Lock()
        self.dropped_count = 0
        self._thread = threading.Thread(target=self._run, name="trace-writer", daemon=True)
        self._thread.start()

    def log(self, event: dict[str, Any]) -> None:
        """线程安全、微秒级非阻塞投递一条审计事件。"""
        if self._closed:
            return
        try:
            line = json.dumps(event, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return
        try:
            self._queue.put_nowait(line)
        except queue.Full:
            self.dropped_count += 1

    def _write_batch(self, handler: RotatingFileHandler, lines: list[str]) -> None:
        for line in lines:
            record = logging.LogRecord("refund_pilot.trace", logging.INFO, self.path, 0, line, None, None)
            handler.handle(record)

    def _run(self) -> None:
        handler: RotatingFileHandler | None = None
        try:
            # delay=True：只有真正写入第一条事件时才创建文件（trace_enabled=False 或零调用不产空文件）
            handler = RotatingFileHandler(
                self.path, maxBytes=self.max_bytes, backupCount=self.backup_count,
                encoding="utf-8", delay=True,
            )
            handler.setFormatter(logging.Formatter("%(message)s"))
            stop = False
            while not stop:
                try:
                    first = self._queue.get(timeout=0.5)
                except queue.Empty:
                    continue
                if first is None:
                    break
                batch = [first]
                while len(batch) < 100:
                    try:
                        item = self._queue.get_nowait()
                    except queue.Empty:
                        break
                    if item is None:
                        stop = True
                        break
                    batch.append(item)
                self._write_batch(handler, batch)
        except Exception as e:
            logger.warning("Trace 后台写入线程异常退出：%s", e)
        finally:
            if handler is not None:
                try:
                    handler.flush()
                    handler.close()
                except Exception:
                    pass

    def close(self, timeout: float = 3.0) -> None:
        """停止接收新事件，刷出队列内剩余日志并关闭文件句柄（可重复调用）。"""
        with self._close_lock:
            if self._closed:
                # 已在关闭流程中，等待写线程收尾即可
                pass
            else:
                self._closed = True
                with suppress(queue.Full):
                    self._queue.put(None, timeout=max(0.1, timeout / 2))
        if threading.current_thread() is not self._thread:
            self._thread.join(timeout=timeout)
