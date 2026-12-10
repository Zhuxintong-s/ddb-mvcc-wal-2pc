"""负责人 组员1 / E07：相同 48 个事务下逐条 fsync 与组提交的持久化次数对比。

支持多轮重复测量：每轮使用全新的 WAL，基线/组提交交替先后执行以减小顺序偏差，
最终以中位数作为报告值，同时保留每轮原始数据与范围，保证结果可追溯。
"""
import argparse
import json
import statistics
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from mvccdb.storage import LocalDB  # noqa: E402

THREAD_COUNT, COMMITS_PER_THREAD = 8, 6


def run_case(path, group):
    if path.exists():
        path.unlink()
    db = LocalDB(path, group_commit=group, batch_delay_ms=8.0, max_batch=16)
    barrier = threading.Barrier(THREAD_COUNT)
    errors = []

    def client(client_id):
        try:
            barrier.wait(timeout=5)
            for sequence in range(COMMITS_PER_THREAD):
                tx = db.begin("RC")
                db.put(tx, f"key-{client_id}-{sequence}", sequence)
                db.commit(tx)
        except Exception as exc:
            errors.append(repr(exc))

    started = time.perf_counter()
    threads = [threading.Thread(target=client, args=(i,)) for i in range(THREAD_COUNT)]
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
    commits = THREAD_COUNT * COMMITS_PER_THREAD
    return {"commits": commits, "state_count": state_count,
            "elapsed_seconds": elapsed, "commits_per_second": commits / elapsed,
            "wal_metrics": metrics}


def median(values):
    return statistics.median(values)


def median_count(values):
    return int(round(statistics.median(values)))


def spread(values):
    return {"median": median(values), "min": min(values), "max": max(values)}


def aggregate(case_trials):
    metrics_list = [item["wal_metrics"] for item in case_trials]
    counts = ("sync_commits", "fsync_count", "group_fsync_count", "max_batch",
              "batch_sum", "batch_samples")
    floats = ("total_sync_wait_ms", "average_batch", "average_sync_wait_ms")
    wal_metrics = {}
    for key in counts:
        wal_metrics[key] = median_count([m[key] for m in metrics_list])
    for key in floats:
        wal_metrics[key] = median([m[key] for m in metrics_list])
    return {
        "commits": 48,
        "state_count": min(item["state_count"] for item in case_trials),
        "elapsed_seconds": median([item["elapsed_seconds"] for item in case_trials]),
        "commits_per_second": median([item["commits_per_second"] for item in case_trials]),
        "wal_metrics": wal_metrics,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifacts", default=str(ROOT / ".work" / "E07"))
    parser.add_argument("--result", required=True)
    parser.add_argument("--trials", type=int, default=5,
                        help="重复轮数，默认 5；每轮都重新建 WAL")
    args = parser.parse_args()
    if args.trials < 1:
        raise SystemExit("--trials 必须 >= 1")
    artifacts = Path(args.artifacts)
    artifacts.mkdir(parents=True, exist_ok=True)

    trials = []
    for index in range(1, args.trials + 1):
        order = ("baseline", "group") if index % 2 == 1 else ("group", "baseline")
        case_results = {}
        for case in order:
            if case == "baseline":
                case_results["baseline"] = run_case(
                    artifacts / f"baseline_t{index}_wal.jsonl", False)
            else:
                case_results["group_commit"] = run_case(
                    artifacts / f"grouped_t{index}_wal.jsonl", True)
        base = case_results["baseline"]
        group = case_results["group_commit"]
        reduction = 1 - group["wal_metrics"]["fsync_count"] / base["wal_metrics"]["fsync_count"]
        trials.append({
            "trial": index,
            "order": list(order),
            "baseline": base,
            "group_commit": group,
            "fsync_reduction_ratio": reduction,
            "passed": (base["state_count"] == group["state_count"] == 48
                       and group["wal_metrics"]["max_batch"] > 1
                       and group["wal_metrics"]["fsync_count"]
                       < base["wal_metrics"]["fsync_count"]),
        })

    baseline = aggregate([item["baseline"] for item in trials])
    grouped = aggregate([item["group_commit"] for item in trials])
    reduction = 1 - grouped["wal_metrics"]["fsync_count"] / baseline["wal_metrics"]["fsync_count"]
    passed = all(item["passed"] for item in trials)

    result = {
        "experiment": "E07",
        "owner": "组员1",
        "passed": passed,
        "trials_requested": args.trials,
        "baseline": baseline,
        "group_commit": grouped,
        "fsync_reduction_ratio": reduction,
        "stats": {
            "baseline": {
                "fsync_count": spread([t["baseline"]["wal_metrics"]["fsync_count"] for t in trials]),
                "commits_per_second": spread([t["baseline"]["commits_per_second"] for t in trials]),
                "average_sync_wait_ms": spread(
                    [t["baseline"]["wal_metrics"]["average_sync_wait_ms"] for t in trials]),
            },
            "group_commit": {
                "fsync_count": spread([t["group_commit"]["wal_metrics"]["fsync_count"] for t in trials]),
                "commits_per_second": spread(
                    [t["group_commit"]["commits_per_second"] for t in trials]),
                "average_sync_wait_ms": spread(
                    [t["group_commit"]["wal_metrics"]["average_sync_wait_ms"] for t in trials]),
                "max_batch": spread([t["group_commit"]["wal_metrics"]["max_batch"] for t in trials]),
            },
            "fsync_reduction_ratio": spread([t["fsync_reduction_ratio"] for t in trials]),
        },
        "trials": trials,
        "judgement": (
            f"{args.trials} 轮重复测量，表中取中位数；组提交不提前确认，"
            "每轮 48 个事务均可见、最大批次大于 1 且 fsync 次数下降。"
            "吞吐与等待的绝对值随机器负载变化，不作跨环境外推"),
    }
    Path(args.result).write_text(json.dumps(result, ensure_ascii=False, indent=2),
                                 encoding="utf-8")

    print(f"trials = {args.trials}")
    print(f"{'指标':<22}{'基线(中位数)':>16}{'组提交(中位数)':>18}{'范围(组提交)':>22}")
    print(f"{'fsync 次数':<22}{baseline['wal_metrics']['fsync_count']:>16}"
          f"{grouped['wal_metrics']['fsync_count']:>18}"
          f"{str(result['stats']['group_commit']['fsync_count']['min']) + '–' + str(result['stats']['group_commit']['fsync_count']['max']):>22}")
    print(f"{'吞吐(commits/s)':<20}{baseline['commits_per_second']:>16.1f}"
          f"{grouped['commits_per_second']:>18.1f}")
    print(f"{'平均等待(ms)':<21}{baseline['wal_metrics']['average_sync_wait_ms']:>16.2f}"
          f"{grouped['wal_metrics']['average_sync_wait_ms']:>18.2f}")
    print(f"fsync 降低比例（中位数） = {reduction * 100:.2f}%，"
          f"范围 {result['stats']['fsync_reduction_ratio']['min'] * 100:.2f}%–"
          f"{result['stats']['fsync_reduction_ratio']['max'] * 100:.2f}%")
    if not passed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
