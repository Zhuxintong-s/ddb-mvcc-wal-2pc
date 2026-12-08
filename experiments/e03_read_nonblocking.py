"""负责人 组员3 / E03：长快照读期间并发写可提交，且读者版本保持不变。"""
import argparse
import json
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from mvccdb.storage import LocalDB  # noqa: E402


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifacts", default=str(ROOT / ".work" / "E03"))
    parser.add_argument("--result", required=True)
    args = parser.parse_args()
    artifacts = Path(args.artifacts)
    artifacts.mkdir(parents=True, exist_ok=True)
    wal = artifacts / "wal.jsonl"
    if wal.exists():
        wal.unlink()
    db = LocalDB(wal)
    tx = db.begin("RC")
    db.put(tx, "counter", 0)
    db.commit(tx)
    reader_ready = threading.Event()
    write_done = threading.Event()
    observed = {}

    def reader():
        snapshot_tx = db.begin("SI")
        observed["before"] = db.get(snapshot_tx, "counter")
        reader_ready.set()
        write_done.wait(timeout=5)
        observed["during_write_after_commit"] = db.get(snapshot_tx, "counter")
        db.abort(snapshot_tx)

    def writer():
        reader_ready.wait(timeout=5)
        started = time.perf_counter()
        write_tx = db.begin("RC")
        db.put(write_tx, "counter", 1)
        commit = db.commit(write_tx)
        observed["writer_commit_lsn"] = commit["lsn"]
        observed["writer_commit_ms"] = (time.perf_counter() - started) * 1000
        write_done.set()

    threads = [threading.Thread(target=reader), threading.Thread(target=writer)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive(), "reader/writer blocked each other"
    observed["new_reader"] = db.latest("counter")
    passed = (observed["before"] == 0
              and observed["during_write_after_commit"] == 0
              and observed["new_reader"] == 1)
    result = {"experiment": "E03", "owner": "组员3", "passed": passed,
              "observations": observed,
              "judgement": "写事务在快照读未结束时完成 durable commit；旧读者仍读 0，新读者读 1"}
    db.close()
    Path(args.result).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not passed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
