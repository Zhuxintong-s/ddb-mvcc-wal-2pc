"""负责人：组员3。MVCC 版本链、RC/SI 读、写偏差防护与本地事务。

组员3 不解析 WAL 文本；所有日志写入、恢复与时间旅行都调用组员1 的公共
wal.py 接口。版本在 COMMIT durable 之后才获得 commit_lsn，因此崩溃时不会
暴露半提交状态。读路径只持有短暂的状态锁，SI 快照不随并发写而改变。
"""
from __future__ import annotations

import itertools
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .wal import WAL, read_records, recover, time_travel


class TransactionError(RuntimeError):
    pass


class WriteConflict(TransactionError):
    pass


@dataclass
class Transaction:
    txid: str
    isolation: str
    snapshot_lsn: int
    guarded: bool = False
    writes: list[tuple[str, int]] = field(default_factory=list)
    status: str = "ACTIVE"


class LocalDB:
    """单节点 MVCC 数据库；一个实例可安全服务多个客户端线程。"""

    def __init__(self, wal_path: str | Path, *, group_commit: bool = False,
                 batch_delay_ms: float = 5.0, max_batch: int = 32):
        self.wal_path = Path(wal_path)
        self.wal_path.parent.mkdir(parents=True, exist_ok=True)
        recovered = recover(self.wal_path)
        self.image = recovered.image
        self.last_recovery = recovered
        self.wal = WAL(self.wal_path, group_commit=group_commit,
                       batch_delay_ms=batch_delay_ms, max_batch=max_batch)
        self._state_lock = threading.RLock()
        self._constraint_guard = threading.Lock()
        self._active: set[str] = set()
        self._reserved: dict[str, str] = {}
        # txid 必须跨重启单调，否则新事务会与 WAL 中的旧事务同名，
        # prev_lsn 链和撤销都会串到旧事务上。
        max_tx_seq = 0
        try:
            records, _, _ = read_records(self.wal_path)
        except Exception:
            records = []
        for record in records:
            match = re.fullmatch(r"tx-(\d+)", str(record.get("txid", "")))
            if match:
                max_tx_seq = max(max_tx_seq, int(match.group(1)))
        self._ids = itertools.count(max_tx_seq + 1)
        committed_lsns = [v["commit_lsn"] for versions in self.image.values()
                          for v in versions if v["commit_lsn"] is not None]
        self._snapshot_lsn = max(committed_lsns, default=0)

    def begin(self, isolation: str = "SI", *, guarded: bool = False) -> Transaction:
        isolation = isolation.upper()
        if isolation not in {"RC", "SI"}:
            raise ValueError("isolation must be RC or SI")
        if guarded:
            # 显式约束锁：覆盖“读后写不同行”的整个事务，修复写偏差。
            self._constraint_guard.acquire()
        try:
            with self._state_lock:
                tx = Transaction(f"tx-{next(self._ids)}", isolation,
                                 self._snapshot_lsn, guarded)
                self._active.add(tx.txid)
                self.wal.append(tx.txid, "BEGIN", isolation=isolation)
                return tx
        except Exception:
            if guarded:
                self._constraint_guard.release()
            raise

    def _check_active(self, tx: Transaction) -> None:
        if tx.status != "ACTIVE":
            raise TransactionError(f"transaction {tx.txid} is {tx.status}")

    @staticmethod
    def _value(version: dict[str, Any] | None) -> Any:
        if version is None or version["tombstone"]:
            return None
        return version["value"]

    @staticmethod
    def _order(version: dict[str, Any]) -> tuple[int, int]:
        """提交版本的全序：commit_lsn 相同时用 update_lsn 打破平局。

        同一事务可以多次写同一个 key，这些版本共享 commit_lsn；只看
        commit_lsn 会让 max() 取到列表里的第一个旧版本。
        """
        return int(version["commit_lsn"]), int(version["update_lsn"])

    def get(self, tx: Transaction, key: str) -> Any:
        """读己之写，然后按 RC 最新提交或 SI 固定快照读取。"""
        self._check_active(tx)
        with self._state_lock:
            versions = self.image.get(key, [])
            own = [v for v in versions if v["txid"] == tx.txid
                   and v["commit_lsn"] is None]
            if own:
                return self._value(max(own, key=lambda v: v["update_lsn"]))
            committed = [v for v in versions if v["commit_lsn"] is not None]
            if tx.isolation == "SI":
                committed = [v for v in committed
                             if v["commit_lsn"] <= tx.snapshot_lsn]
            if not committed:
                return None
            return self._value(max(committed, key=self._order))

    def put(self, tx: Transaction, key: str, value: Any) -> int:
        return self._write(tx, key, value, False)

    def delete(self, tx: Transaction, key: str) -> int:
        return self._write(tx, key, None, True)

    def _write(self, tx: Transaction, key: str, value: Any,
               tombstone: bool) -> int:
        self._check_active(tx)
        # WAL before data：先取得持久化 UPDATE LSN，再挂入内存版本链。
        record = self.wal.append(tx.txid, "UPDATE", key=key, value=value,
                                 tombstone=tombstone)
        version = {
            "update_lsn": record["lsn"], "commit_lsn": None,
            "commit_ts": None, "txid": tx.txid, "value": value,
            "tombstone": tombstone,
        }
        with self._state_lock:
            self.image.setdefault(key, []).append(version)
            tx.writes.append((key, record["lsn"]))
        return record["lsn"]

    def _remove_own_versions(self, tx: Transaction) -> None:
        for key, _ in tx.writes:
            versions = self.image.get(key, [])
            versions[:] = [v for v in versions if v["txid"] != tx.txid
                           or v["commit_lsn"] is not None]
            if not versions:
                self.image.pop(key, None)

    def commit(self, tx: Transaction) -> dict[str, Any]:
        self._check_active(tx)
        keys = [key for key, _ in tx.writes]
        conflict_message: str | None = None
        try:
            with self._state_lock:
                conflicts: list[str] = []
                for key in keys:
                    latest = [v for v in self.image.get(key, [])
                              if v["commit_lsn"] is not None]
                    if latest and max(latest, key=lambda v: v["commit_lsn"])[
                            "commit_lsn"] > tx.snapshot_lsn:
                        conflicts.append(key)
                    if key in self._reserved and self._reserved[key] != tx.txid:
                        conflicts.append(key)
                if conflicts:
                    conflict_message = f"{tx.txid} conflicts on {sorted(set(conflicts))}"
                    self._active.discard(tx.txid)
                    self._remove_own_versions(tx)
                    tx.status = "ABORTED"
                else:
                    for key in keys:
                        self._reserved[key] = tx.txid
                    # 不在这里移出 _active：COMMIT 还未 durable 时，
                    # 并发 checkpoint 必须能看见本事务并 fail-stop，
                    # 否则会复制出 commit_lsn=None 的版本并永久丢掉它。
            if conflict_message is not None:
                self.wal.append(tx.txid, "ABORT", sync=True,
                                data={"reason": conflict_message})
                raise WriteConflict(conflict_message)
            try:
                # durable point：组提交也只延缓 fsync，不提前确认客户端。
                commit = self.wal.append(tx.txid, "COMMIT", sync=True)
            except Exception:
                with self._state_lock:
                    self._active.add(tx.txid)
                raise
            with self._state_lock:
                write_lsns = {update_lsn for _, update_lsn in tx.writes}
                for key, _ in tx.writes:
                    for version in self.image.get(key, []):
                        if (version["txid"] == tx.txid
                                and version["update_lsn"] in write_lsns):
                            version["commit_lsn"] = commit["lsn"]
                            version["commit_ts"] = commit["ts"]
                self._snapshot_lsn = max(self._snapshot_lsn, commit["lsn"])
                tx.status = "COMMITTED"
                self._active.discard(tx.txid)
            return commit
        finally:
            with self._state_lock:
                for key in keys:
                    if self._reserved.get(key) == tx.txid:
                        self._reserved.pop(key, None)
            if tx.guarded:
                self._constraint_guard.release()

    def abort(self, tx: Transaction) -> None:
        if tx.status != "ACTIVE":
            return
        try:
            self.wal.append(tx.txid, "ABORT", sync=True)
            with self._state_lock:
                self._remove_own_versions(tx)
                self._active.discard(tx.txid)
                tx.status = "ABORTED"
        finally:
            if tx.guarded:
                self._constraint_guard.release()

    def latest(self, key: str) -> Any:
        with self._state_lock:
            versions = [v for v in self.image.get(key, [])
                        if v["commit_lsn"] is not None]
            if not versions:
                return None
            return self._value(max(versions, key=self._order))

    def snapshot(self) -> dict[str, Any]:
        state: dict[str, Any] = {}
        with self._state_lock:
            for key in list(self.image):
                value = self.latest(key)
                if value is not None:
                    state[key] = value
        return state

    def checkpoint(self, crash_hook=None, crash_point: str | None = None):
        # 整个检查点（复制镜像 + 写 CHECKPOINT_BEGIN/END）都在状态锁内，
        # 阻止新事务在“复制镜像之后、BEGIN 之前”插入 LSN 更小的 UPDATE。
        with self._state_lock:
            if self._active:
                raise TransactionError("checkpoint requires no active transactions")
            import copy
            image = copy.deepcopy(self.image)
            return self.wal.checkpoint(image, crash_hook=crash_hook,
                                       crash_point=crash_point)

    def as_of(self, *, lsn: int | None = None,
              ts: float | None = None) -> dict[str, Any]:
        return time_travel(self.wal_path, lsn=lsn, ts=ts)

    def close(self) -> None:
        self.wal.close()

    def __enter__(self) -> "LocalDB":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
