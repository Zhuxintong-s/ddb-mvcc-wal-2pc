"""负责人 组员1 / E05：撤销写 CLR 后再次硬崩溃，重启不重复回滚。"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))
from mvccdb.storage import LocalDB  # noqa: E402
from mvccdb.recovery import recover, write_trace  # noqa: E402
from experiments.e04_crash_matrix import launch, wait_marker  # noqa: E402


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifacts", default=str(ROOT / ".work" / "E05"))
    parser.add_argument("--result", required=True)
    args = parser.parse_args()
    artifacts = Path(args.artifacts)
    artifacts.mkdir(parents=True, exist_ok=True)
    wal = artifacts / "wal.jsonl"
    marker = artifacts / "ready_to_kill.json"
    for path in (wal, marker):
        if path.exists():
            path.unlink()
    db = LocalDB(wal)
    committed = db.begin("RC")
    db.put(committed, "durable", "yes")
    db.commit(committed)
    loser = db.begin("RC")
    db.put(loser, "loser_a", 1)
    db.put(loser, "loser_b", 2)
    db.close()  # 没有 COMMIT/ABORT，留下两个待撤销 UPDATE

    process, handle, command = launch("recovery_worker.py", wal, "during_undo", marker,
                                      artifacts / "worker.stdout.log")
    try:
        ready = wait_marker(marker, process)
        process.kill()
        returncode = process.wait(timeout=5)
    finally:
        handle.close()
    after_crash = recover(wal)
    write_trace(after_crash, artifacts / "recovery_after_undo_crash.json")
    final_records = after_crash.metrics["final_records"]
    repeated = recover(wal)
    write_trace(repeated, artifacts / "recovery_repeated.json")
    state = after_crash.visible_state()
    passed = (state == {"durable": "yes"}
              and after_crash.metrics["clr_skipped_on_restart"] >= 1
              and after_crash.metrics["undo_updates"] == 1
              and repeated.metrics["final_records"] == final_records
              and repeated.metrics["undo_updates"] == 0)
    result = {"experiment": "E05", "owner": "组员1", "passed": passed,
              "worker_command": " ".join(command), "ready_marker": ready,
              "hard_kill_returncode": returncode,
              "after_crash_metrics": after_crash.metrics,
              "repeated_metrics": repeated.metrics,
              "judgement": "第一条 CLR 后撤销进程被硬 kill；重启跳过该 UPDATE，仅撤销剩余一条，第三遍无恢复写入"}
    Path(args.result).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not passed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
