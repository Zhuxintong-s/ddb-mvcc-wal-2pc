"""负责人 组员1 / E07：相同 48 个事务下逐条 fsync 与组提交的持久化次数对比。"""
import argparse
import json
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from mvccdb.storage import LocalDB  # noqa: E402


def run_case(path, group):
    if path.exists():
        path.unlink()
    db = LocalDB(path, group_commit=group, batch_delay_ms=8.0, max_batch=16)
    thread_count, commits_per_thread = 8, 6
    barrier = threading.Barrier(thread_count)
    errors = []

    def client(client_id):
        try:
            barrier.wait(timeout=5)
            for sequence in range(commits_per_thread):
                tx = db.begin("RC")
                db.put(tx, f"key-{client_id}-{sequence}", sequence)
                db.commit(tx)
        except Exception as exc:
            errors.append(repr(exc))

    started = time.perf_counter()
    threads = [threading.Thread(target=client, args=(i,)) for i in range(thread_count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive(), "group commit client did not finish"
    elapsed = time.perf_counter() - started
    metrics = db.metrics_snapshot() if hasattr(db, "metrics_snapshot") else db.wal.metrics_snapshot()
    state_count = len(db.snapshot())
    db.close()
    if errors:
        raise RuntimeError(errors)
    commits = thread_count * commits_per_thread
    return {"commits": commits, "state_count": state_count,
            "elapsed_seconds": elapsed, "commits_per_second": commits / elapsed,
            "wal_metrics": metrics}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifacts", default=str(ROOT / ".work" / "E07"))
    parser.add_argument("--result", required=True)
    args = parser.parse_args()
    artifacts = Path(args.artifacts)
    artifacts.mkdir(parents=True, exist_ok=True)
    baseline = run_case(artifacts / "baseline_wal.jsonl", False)
    grouped = run_case(artifacts / "grouped_wal.jsonl", True)
    reduction = (1 - grouped["wal_metrics"]["fsync_count"]
                 / baseline["wal_metrics"]["fsync_count"])
    passed = (baseline["state_count"] == grouped["state_count"] == 48
              and grouped["wal_metrics"]["max_batch"] > 1
              and grouped["wal_metrics"]["fsync_count"]
              < baseline["wal_metrics"]["fsync_count"])
    result = {"experiment": "E07", "owner": "组员1", "passed": passed,
              "baseline": baseline, "group_commit": grouped,
              "fsync_reduction_ratio": reduction,
              "judgement": "组提交不提前确认；48 个事务均可见，最大批次大于 1 且 fsync 次数下降。吞吐按实测报告，不预设必然提升"}
    Path(args.result).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not passed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
