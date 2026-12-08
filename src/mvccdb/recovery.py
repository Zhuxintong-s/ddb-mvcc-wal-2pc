"""负责人：组员1。分析、重做、撤销三阶段恢复与时间旅行。

恢复从最后一个完整检查点的镜像开始；不完整检查点被忽略。UPDATE 先作为
未提交版本重做，COMMIT 再给该事务全部版本分配 commit_lsn。失败事务按
UPDATE 逆序撤销，每步写 CLR；重启时 CLR 会重做撤销且不会再次回滚同一 LSN。
"""
from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .wal import WAL, read_records


@dataclass
class RecoveryResult:
    image: dict[str, list[dict[str, Any]]]
    trace: list[dict[str, Any]]
    metrics: dict[str, Any]

    def visible_state(self) -> dict[str, Any]:
        return visible_state(self.image)


def _append_update(image: dict[str, list[dict[str, Any]]],
                   record: dict[str, Any]) -> None:
    version = {
        "update_lsn": record["lsn"], "commit_lsn": None, "commit_ts": None,
        "txid": record["txid"], "value": record.get("value"),
        "tombstone": bool(record.get("tombstone", False)),
    }
    image.setdefault(record["key"], []).append(version)


def _remove_update(image: dict[str, list[dict[str, Any]]], txid: str,
                   update_lsn: int) -> bool:
    for key, versions in list(image.items()):
        for index, version in enumerate(versions):
            if (version["txid"] == txid
                    and version["update_lsn"] == update_lsn):
                versions.pop(index)
                if not versions:
                    image.pop(key, None)
                return True
    return False


def _latest_checkpoint(records: list[dict[str, Any]]) -> dict[str, Any] | None:
    complete: dict[str, Any] | None = None
    for record in records:
        if record["type"] == "CHECKPOINT_END":
            complete = record
    return complete


def visible_state(image: dict[str, list[dict[str, Any]]], *,
                  lsn: int | None = None) -> dict[str, Any]:
    state: dict[str, Any] = {}
    for key, versions in image.items():
        candidates = [v for v in versions if v["commit_lsn"] is not None
                      and (lsn is None or v["commit_lsn"] <= lsn)]
        if not candidates:
            continue
        latest = max(candidates, key=lambda v: (v["commit_lsn"],
                                            v["update_lsn"]))
        if not latest["tombstone"]:
            state[key] = latest["value"]
    return state


def recover(path: str | Path, *, crash_point: str | None = None,
            crash_hook: Callable[[str], None] | None = None) -> RecoveryResult:
    path = Path(path)
    records, _, torn = read_records(path)
    trace: list[dict[str, Any]] = []
    metrics: dict[str, Any] = {
        "input_records": len(records), "torn_tail_detected": torn,
        "redo_updates": 0, "redo_commits": 0, "undo_updates": 0,
        "clr_redone": 0, "clr_skipped_on_restart": 0,
        "checkpoint_used": None, "recovered_losers": [],
    }

    # 1. 分析：定位最后一个完整检查点并确定重做起始 LSN。
    checkpoint = _latest_checkpoint(records)
    if checkpoint is None:
        image: dict[str, list[dict[str, Any]]] = {}
        start_lsn = 0
        trace.append({"phase": "ANALYZE", "action": "no complete checkpoint"})
    else:
        image = copy.deepcopy(checkpoint["data"]["image"])
        start_lsn = int(checkpoint["data"]["begin_lsn"])
        metrics["checkpoint_used"] = checkpoint["lsn"]
        trace.append({"phase": "ANALYZE", "action": "load checkpoint",
                      "checkpoint_lsn": checkpoint["lsn"],
                      "redo_after_lsn": start_lsn})

    # 2. 重做：历史先完整重现，包括最终需要撤销的未提交更新。
    active: dict[str, int] = {}
    updates: dict[str, list[int]] = {}
    clrs: set[tuple[str, int]] = set()
    committed: set[str] = set()
    aborted: set[str] = set()
    for record in records:
        lsn = int(record["lsn"])
        if lsn <= start_lsn:
            continue
        kind = record["type"]
        txid = record.get("txid", "SYSTEM")
        if kind == "BEGIN":
            active[txid] = lsn
        elif kind == "UPDATE":
            _append_update(image, record)
            updates.setdefault(txid, []).append(lsn)
            active.setdefault(txid, record.get("prev_lsn") or lsn)
            metrics["redo_updates"] += 1
            trace.append({"phase": "REDO", "lsn": lsn, "txid": txid,
                          "key": record.get("key"), "action": "append version"})
            if crash_point == "during_redo" and metrics["redo_updates"] == 1:
                if crash_hook is not None:
                    crash_hook(f"first UPDATE {lsn} redone in memory")
        elif kind == "COMMIT":
            committed.add(txid)
            active.pop(txid, None)
            for update_lsn in updates.get(txid, []):
                for versions in image.values():
                    for version in versions:
                        if (version["txid"] == txid
                                and version["update_lsn"] == update_lsn):
                            version["commit_lsn"] = lsn
                            version["commit_ts"] = record["ts"]
            # 防御旧版 checkpoint：镜像里可能留有本事务未回填 commit_lsn
            # 的版本（检查点与提交交错的旧缺陷）。COMMIT 已 durable，按
            # txid 一并补标记；新检查点路径下这里不会命中。
            for versions in image.values():
                for version in versions:
                    if (version["txid"] == txid
                            and version["commit_lsn"] is None
                            and version["update_lsn"] <= lsn):
                        version["commit_lsn"] = lsn
                        version["commit_ts"] = record["ts"]
            metrics["redo_commits"] += 1
            trace.append({"phase": "REDO", "lsn": lsn, "txid": txid,
                          "action": "mark all versions committed"})
        elif kind == "CLR":
            undone = int(record["data"]["undone_lsn"])
            if _remove_update(image, txid, undone):
                metrics["clr_redone"] += 1
            clrs.add((txid, undone))
            trace.append({"phase": "REDO", "lsn": lsn, "txid": txid,
                          "action": "redo CLR", "undone_lsn": undone})
        elif kind == "ABORT":
            aborted.add(txid)
            active.pop(txid, None)
            trace.append({"phase": "REDO", "lsn": lsn, "txid": txid,
                          "action": "already aborted"})

    losers = sorted(txid for txid in active
                    if txid not in committed and txid not in aborted)
    metrics["recovered_losers"] = losers
    trace.append({"phase": "ANALYZE", "action": "winner/loser classification",
                  "winners": sorted(committed), "losers": losers})

    # 3. 撤销：每条 CLR 都记录被撤销的 UPDATE LSN，重启据此跳过。
    if losers:
        wal = WAL(path)
        try:
            for txid in reversed(losers):
                for update_lsn in reversed(updates.get(txid, [])):
                    if (txid, update_lsn) in clrs:
                        metrics["clr_skipped_on_restart"] += 1
                        trace.append({"phase": "UNDO", "txid": txid,
                                      "update_lsn": update_lsn,
                                      "action": "skip: CLR already present"})
                        continue
                    removed = _remove_update(image, txid, update_lsn)
                    clr = wal.append(txid, "CLR", sync=True,
                                     data={"undone_lsn": update_lsn,
                                           "removed": removed})
                    metrics["undo_updates"] += 1
                    trace.append({"phase": "UNDO", "lsn": clr["lsn"],
                                  "txid": txid, "update_lsn": update_lsn,
                                  "action": "remove version and write CLR"})
                    if crash_point == "during_undo" and crash_hook is not None:
                        crash_hook(f"CLR {clr['lsn']} durable after undoing {update_lsn}")
                        crash_point = None
                abort = wal.append(txid, "ABORT", sync=True)
                trace.append({"phase": "UNDO", "lsn": abort["lsn"],
                              "txid": txid, "action": "transaction closed"})
        finally:
            wal.close()
    else:
        trace.append({"phase": "UNDO", "action": "no loser; no writes"})

    metrics["final_state"] = visible_state(image)
    metrics["final_records"] = len(read_records(path)[0])
    trace.append({"phase": "DONE", "state": metrics["final_state"]})
    return RecoveryResult(image=image, trace=trace, metrics=metrics)


def time_travel(path: str | Path, *, lsn: int | None = None,
                ts: float | None = None) -> dict[str, Any]:
    """只应用满足截止条件的已提交事务；未提交/已中止更新从不进入镜像。"""
    records, _, _ = read_records(path)
    image: dict[str, list[dict[str, Any]]] = {}
    pending: dict[str, list[dict[str, Any]]] = {}
    included_commits: list[dict[str, Any]] = []
    for record in records:
        kind = record["type"]
        txid = record.get("txid")
        if kind == "UPDATE":
            pending.setdefault(txid, []).append(record)
        elif kind == "COMMIT":
            allowed = ((lsn is None or record["lsn"] <= lsn)
                       and (ts is None or record["ts"] <= ts))
            if not allowed:
                continue
            for update in pending.get(txid, []):
                version = {
                    "update_lsn": update["lsn"],
                    "commit_lsn": record["lsn"], "commit_ts": record["ts"],
                    "txid": txid, "value": update.get("value"),
                    "tombstone": bool(update.get("tombstone", False)),
                }
                image.setdefault(update["key"], []).append(version)
            included_commits.append({"txid": txid, "lsn": record["lsn"],
                                     "ts": record["ts"]})
    return {"cutoff": {"lsn": lsn, "ts": ts}, "state": visible_state(image),
            "included_commits": included_commits}


def write_trace(result: RecoveryResult, destination: str | Path) -> None:
    Path(destination).write_text(json.dumps({
        "metrics": result.metrics, "trace": result.trace,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
