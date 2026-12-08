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


def _median(values):
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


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
    parser.add_argument("--repeats", type=int, default=5,
                        help="重复次数；报告取中位数与范围，避免单次调度噪声")
    args = parser.parse_args()
    artifacts = Path(args.artifacts)
    artifacts.mkdir(parents=True, exist_ok=True)
    baseline_runs, grouped_runs = [], []
    for index in range(args.repeats):
        baseline_runs.append(
            run_case(artifacts / f"baseline_{index}.jsonl", False))
        grouped_runs.append(
            run_case(artifacts / f"grouped_{index}.jsonl", True))
    baseline, grouped = baseline_runs[0], grouped_runs[0]
    ratios = [1 - g["wal_metrics"]["fsync_count"]
              / b["wal_metrics"]["fsync_count"]
              for b, g in zip(baseline_runs, grouped_runs)]
    reduction = _median(ratios)
    passed = all(
        b["state_count"] == g["state_count"] == 48
        and g["wal_metrics"]["max_batch"] > 1
        and g["wal_metrics"]["fsync_count"] < b["wal_metrics"]["fsync_count"]
        for b, g in zip(baseline_runs, grouped_runs))
    result = {
        "experiment": "E07", "owner": "组员1", "passed": passed,
        "baseline": baseline, "group_commit": grouped,
        "fsync_reduction_ratio": reduction,
        "repeats": args.repeats,
        "baseline_runs": baseline_runs, "group_commit_runs": grouped_runs,
        "median": {
            "baseline_fsync": _median([r["wal_metrics"]["fsync_count"]
                                       for r in baseline_runs]),
            "grouped_fsync": _median([r["wal_metrics"]["fsync_count"]
                                      for r in grouped_runs]),
            "baseline_commits_per_second": _median(
                [r["commits_per_second"] for r in baseline_runs]),
            "grouped_commits_per_second": _median(
                [r["commits_per_second"] for r in grouped_runs]),
            "baseline_average_sync_wait_ms": _median(
                [r["wal_metrics"]["average_sync_wait_ms"]
                 for r in baseline_runs]),
            "grouped_average_sync_wait_ms": _median(
                [r["wal_metrics"]["average_sync_wait_ms"]
                 for r in grouped_runs]),
            "grouped_max_batch": _median(
                [r["wal_metrics"]["max_batch"] for r in grouped_runs]),
            "grouped_average_batch": _median(
                [r["wal_metrics"]["average_batch"] for r in grouped_runs]),
            "baseline_elapsed_seconds": _median(
                [r["elapsed_seconds"] for r in baseline_runs]),
            "grouped_elapsed_seconds": _median(
                [r["elapsed_seconds"] for r in grouped_runs]),
            "reduction_ratio": reduction,
        },
        "range": {
            "baseline_fsync": [min(r["wal_metrics"]["fsync_count"]
                                   for r in baseline_runs),
                               max(r["wal_metrics"]["fsync_count"]
                                   for r in baseline_runs)],
            "grouped_fsync": [min(r["wal_metrics"]["fsync_count"]
                                  for r in grouped_runs),
                              max(r["wal_metrics"]["fsync_count"]
                                  for r in grouped_runs)],
            "reduction_ratio": [min(ratios), max(ratios)],
        },
        "judgement": ("组提交不提前确认；每次重复中 48 个事务均可见，最大批次"
                      "大于 1 且 fsync 次数下降；报告使用重复中位数，不把单次"
                      "调度结果当作确定值"),
    }
    Path(args.result).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not passed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
