"""负责人 组员1：到达指定 durable point 后通知父进程，并等待真实硬终止。"""
import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from mvccdb.storage import LocalDB  # noqa: E402


def wait_for_kill(marker, point, extra=None):
    Path(marker).write_text(json.dumps({"ready_to_kill": True, "point": point,
                                       "extra": extra or {}}, ensure_ascii=False),
                            encoding="utf-8")
    while True:
        time.sleep(60)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--wal", required=True)
    parser.add_argument("--point", required=True,
                        choices=["before_commit", "after_commit", "during_checkpoint"])
    parser.add_argument("--marker", required=True)
    args = parser.parse_args()
    db = LocalDB(args.wal)
    seed = db.begin("RC")
    db.put(seed, "base", "stable")
    db.commit(seed)
    if args.point == "during_checkpoint":
        db.checkpoint(crash_point="during_checkpoint",
                      crash_hook=lambda text: wait_for_kill(args.marker, args.point, text))
    else:
        tx = db.begin("RC")
        db.put(tx, "victim", "candidate")
        if args.point == "before_commit":
            wait_for_kill(args.marker, args.point, "UPDATE flushed; COMMIT absent")
        else:
            # 模拟在 COMMIT fsync 之后、内存版本可见之前发生硬崩溃。
            commit = db.wal.append(tx.txid, "COMMIT", sync=True)
            wait_for_kill(args.marker, args.point,
                          {"commit_lsn": commit["lsn"], "state_apply": "not yet"})


if __name__ == "__main__":
    main()
