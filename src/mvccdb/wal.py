"""公共依赖：WAL 写入、JSONL 日志格式、校验与组提交。

负责人：组员1。组员3 的 MVCC 与组员2 的 2PC 只通过 WAL.append() 写日志；
不得自行拼接日志行。记录格式变化只能由组员1 修改并同步所有实验。
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable


def _canonical(record: dict[str, Any]) -> bytes:
    return json.dumps(record, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _checksum(record: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical(record)).hexdigest()


class CorruptionError(RuntimeError):
    """WAL 中间记录损坏；不能当作崩溃尾行静默截断。"""


def read_records(path: str | Path) -> tuple[list[dict[str, Any]], int, bool]:
    """读取全部完整记录；返回 (records, valid_bytes, torn_tail)。

    只有“最后一行”可以是不完整/CRC 不符的撕裂尾；中间任何一行损坏都抛
    CorruptionError，避免把后续已提交记录一起静默丢掉。
    """
    path = Path(path)
    if not path.exists():
        return [], 0, False
    raw_lines = path.read_bytes().splitlines(keepends=True)
    records: list[dict[str, Any]] = []
    valid_bytes = 0
    torn = False
    for index, raw in enumerate(raw_lines):
        try:
            record = json.loads(raw.decode("utf-8"))
            supplied = record.pop("crc")
            if supplied != _checksum(record):
                raise ValueError("CRC mismatch")
            record["crc"] = supplied
        except (ValueError, KeyError, UnicodeDecodeError, json.JSONDecodeError):
            if index != len(raw_lines) - 1:
                raise CorruptionError(
                    f"WAL record {index + 1} is corrupt; only the last line "
                    f"may be a torn tail: {path}") from None
            torn = True
            break
        records.append(record)
        valid_bytes += len(raw)
    return records, valid_bytes, torn


def repair_tail(path: str | Path) -> bool:
    """截掉不完整尾行，使后续追加不会粘在半行之后；返回是否发生截断。"""
    records, valid_bytes, torn = read_records(path)
    del records
    if torn:
        with Path(path).open("r+b") as handle:
            handle.truncate(valid_bytes)
            handle.flush()
            os.fsync(handle.fileno())
    return torn


class WAL:
    """线程安全的 JSONL WAL。

    sync=False：写入并 flush，供 UPDATE 等预写记录使用；
    sync=True：返回前保证 fsync，供 COMMIT/PREPARE/全局决定等 durable point 使用。
    group_commit=True 时，多个 sync 调用共享一次 fsync，但语义不变。
    """

    def __init__(self, path: str | Path, *, group_commit: bool = False,
                 batch_delay_ms: float = 5.0, max_batch: int = 32):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.torn_tail_repaired = repair_tail(self.path)
        records, _, _ = read_records(self.path)
        self._next_lsn = (records[-1]["lsn"] + 1) if records else 1
        self._last_tx_lsn: dict[str, int] = {}
        for record in records:
            if record.get("txid") not in (None, "SYSTEM"):
                self._last_tx_lsn[record["txid"]] = record["lsn"]
        self._io_lock = threading.RLock()
        self._condition = threading.Condition(threading.Lock())
        self._pending: list[dict[str, Any]] = []
        self._stopping = False
        self._closed = False
        self.group_commit = group_commit
        self.batch_delay_ms = batch_delay_ms
        self.max_batch = max_batch
        self.metrics: dict[str, float | int] = {
            "sync_commits": 0, "fsync_count": 0, "group_fsync_count": 0,
            "max_batch": 0, "batch_sum": 0, "batch_samples": 0,
            "total_sync_wait_ms": 0.0,
        }
        self._file = self.path.open("a", encoding="utf-8")
        self._group_thread: threading.Thread | None = None
        if group_commit:
            self._group_thread = threading.Thread(
                target=self._group_loop, name="wal-group-flusher", daemon=True)
            self._group_thread.start()

    @property
    def last_lsn(self) -> int:
        with self._io_lock:
            return self._next_lsn - 1

    def append(self, txid: str, record_type: str, *, sync: bool = False,
               **fields: Any) -> dict[str, Any]:
        """追加一条记录。value=None 与 tombstone=True 分开表示空值和删除。"""
        started = time.perf_counter()
        waiter: dict[str, Any] | None = None
        with self._io_lock:
            if self._closed:
                raise RuntimeError("WAL is closed")
            record: dict[str, Any] = {
                "lsn": self._next_lsn,
                "prev_lsn": self._last_tx_lsn.get(txid),
                "txid": txid,
                "type": record_type,
                "ts": time.time(),
            }
            record.update(fields)
            record["crc"] = _checksum(record)
            self._file.write(json.dumps(record, ensure_ascii=False,
                                        sort_keys=True) + "\n")
            self._file.flush()
            self._next_lsn += 1
            if txid != "SYSTEM":
                self._last_tx_lsn[txid] = record["lsn"]
            if sync:
                self.metrics["sync_commits"] += 1
                if not self.group_commit:
                    os.fsync(self._file.fileno())
                    self.metrics["fsync_count"] += 1
                else:
                    waiter = {"event": threading.Event(), "error": None}
                    with self._condition:
                        self._pending.append(waiter)
                        self._condition.notify_all()
        if waiter is not None:
            waiter["event"].wait()
            if waiter["error"] is not None:
                raise waiter["error"]
        if sync:
            elapsed = (time.perf_counter() - started) * 1000.0
            with self._io_lock:
                self.metrics["total_sync_wait_ms"] += elapsed
        return record

    def _group_loop(self) -> None:
        while True:
            with self._condition:
                while not self._pending and not self._stopping:
                    self._condition.wait()
                if self._stopping and not self._pending:
                    return
                deadline = time.monotonic() + self.batch_delay_ms / 1000.0
                while (len(self._pending) < self.max_batch
                       and not self._stopping):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._condition.wait(remaining)
                batch = self._pending[:self.max_batch]
                self._pending = self._pending[len(batch):]
            error: Exception | None = None
            try:
                with self._io_lock:
                    self._file.flush()
                    os.fsync(self._file.fileno())
                    self.metrics["fsync_count"] += 1
                    self.metrics["group_fsync_count"] += 1
                    self.metrics["max_batch"] = max(
                        int(self.metrics["max_batch"]), len(batch))
                    self.metrics["batch_sum"] += len(batch)
                    self.metrics["batch_samples"] += 1
            except Exception as exc:  # 将持久化失败传给每一个等待中的提交者
                error = exc
            for waiter in batch:
                waiter["error"] = error
                waiter["event"].set()

    def checkpoint(self, image: dict[str, Any],
                   crash_hook: Callable[[str], None] | None = None,
                   crash_point: str | None = None) -> tuple[dict, dict]:
        """写完整检查点对；BEGIN 后崩溃会留下不完整检查点并被恢复器忽略。"""
        begin = self.append("SYSTEM", "CHECKPOINT_BEGIN", sync=True)
        if crash_hook is not None and crash_point == "during_checkpoint":
            crash_hook("CHECKPOINT_BEGIN durable; CHECKPOINT_END not written")
        end = self.append("SYSTEM", "CHECKPOINT_END", sync=True,
                          data={"begin_lsn": begin["lsn"], "image": image})
        return begin, end

    def close(self) -> None:
        if self._closed:
            return
        with self._condition:
            self._stopping = True
            self._condition.notify_all()
        if self._group_thread is not None:
            self._group_thread.join(timeout=5)
        with self._io_lock:
            self._file.flush()
            os.fsync(self._file.fileno())
            self._file.close()
            self._closed = True

    def metrics_snapshot(self) -> dict[str, float | int]:
        with self._io_lock:
            result = dict(self.metrics)
        samples = int(result["batch_samples"])
        result["average_batch"] = (
            float(result["batch_sum"]) / samples if samples else 0.0)
        commits = int(result["sync_commits"])
        result["average_sync_wait_ms"] = (
            float(result["total_sync_wait_ms"]) / commits if commits else 0.0)
        return result


def recover(path: str | Path, **kwargs: Any):
    """公共恢复入口；实际三阶段算法位于组员1 的 recovery.py。"""
    from .recovery import recover as _recover
    return _recover(path, **kwargs)


def time_travel(path: str | Path, *, lsn: int | None = None,
                ts: float | None = None) -> dict[str, Any]:
    """公共时间旅行入口；按 COMMIT 的 LSN/时间戳构造一致快照。"""
    from .recovery import time_travel as _time_travel
    return _time_travel(path, lsn=lsn, ts=ts)
