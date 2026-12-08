"""负责人 组员3 / E02：SI 写偏差、反依赖环与显式约束锁修复。"""
import argparse
import json
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from mvccdb.storage import LocalDB  # noqa: E402


def initialize(db):
    tx = db.begin("RC")
    db.put(tx, "doctor_A", 1)
    db.put(tx, "doctor_B", 1)
    db.commit(tx)


def unguarded_round(db, barrier, own, outcomes, index):
    tx = db.begin("SI")
    values = {key: db.get(tx, key) for key in ("doctor_A", "doctor_B")}
    barrier.wait(timeout=5)  # 保证两个事务都基于同一快照完成约束检查
    if sum(values.values()) == 2:
        db.put(tx, own, 0)
        db.commit(tx)
        outcomes[index] = {"status": "COMMITTED", "read": values}
    else:
        db.abort(tx)
        outcomes[index] = {"status": "ABORTED", "read": values}


def guarded_round(db, own, outcomes, index):
    tx = db.begin("SI", guarded=True)
    values = {key: db.get(tx, key) for key in ("doctor_A", "doctor_B")}
    if sum(values.values()) == 2:
        db.put(tx, own, 0)
        db.commit(tx)
        outcomes[index] = {"status": "COMMITTED", "read": values}
    else:
        db.abort(tx)
        outcomes[index] = {"status": "ABORTED", "read": values,
                           "reason": "约束锁后重读：另一名医生已下班"}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifacts", default=str(ROOT / ".work" / "E02"))
    parser.add_argument("--result", required=True)
    args = parser.parse_args()
    artifacts = Path(args.artifacts)
    artifacts.mkdir(parents=True, exist_ok=True)
    observations = {}
    for mode in ("unguarded", "guarded"):
        directory = artifacts / mode
        directory.mkdir(exist_ok=True)
        wal = directory / "wal.jsonl"
        if wal.exists():
            wal.unlink()
        db = LocalDB(wal)
        initialize(db)
        outcomes = [None, None]
        threads = []
        if mode == "unguarded":
            barrier = threading.Barrier(2)
            for i, key in enumerate(("doctor_A", "doctor_B")):
                threads.append(threading.Thread(target=unguarded_round,
                                                args=(db, barrier, key, outcomes, i)))
        else:
            for i, key in enumerate(("doctor_A", "doctor_B")):
                threads.append(threading.Thread(target=guarded_round,
                                                args=(db, key, outcomes, i)))
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
            assert not thread.is_alive(), f"{mode} round deadlocked"
        state = db.snapshot()
        observations[mode] = {"transactions": outcomes, "final_state": state,
                              "at_least_one_on_call": sum(state.values()) >= 1}
        db.close()
    graph = {
        "nodes": ["T1", "T2"],
        "edges": [
            {"from": "T1", "to": "T2", "type": "rw anti-dependency",
             "reason": "T1 reads doctor_B=1, then T2 writes doctor_B=0"},
            {"from": "T2", "to": "T1", "type": "rw anti-dependency",
             "reason": "T2 reads doctor_A=1, then T1 writes doctor_A=0"},
        ],
        "cycle": ["T1", "T2", "T1"],
    }
    (artifacts / "dependency_graph.json").write_text(
        json.dumps(graph, ensure_ascii=False, indent=2), encoding="utf-8")
    passed = (not observations["unguarded"]["at_least_one_on_call"]
              and observations["guarded"]["at_least_one_on_call"])
    result = {"experiment": "E02", "owner": "组员3", "passed": passed,
              "observations": observations, "dependency_graph": graph,
              "judgement": "无锁时两个 SI 事务均提交且不变量被破坏；约束锁后一例中止且不变量恢复"}
    Path(args.result).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not passed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
