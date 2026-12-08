"""负责人 组员1 / E06：按 LSN/时间点 AS OF，与独立日志推算自动对拍。"""
import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from mvccdb.storage import LocalDB  # noqa: E402


def manual_replay(wal_path, cutoff_lsn=None, cutoff_ts=None):
    """独立实现对拍：不按恢复器版本链代码，而按 UPDATE/COMMIT 顺序手算。"""
    pending, state, included = {}, {}, []
    with open(wal_path, encoding="utf-8") as handle:
        for line in handle:
            record = json.loads(line)
            kind, txid = record["type"], record.get("txid")
            if kind == "UPDATE":
                pending.setdefault(txid, []).append(record)
            elif kind == "COMMIT":
                if cutoff_lsn is not None and record["lsn"] > cutoff_lsn:
                    continue
                if cutoff_ts is not None and record["ts"] > cutoff_ts:
                    continue
                for update in pending.get(txid, []):
                    if update.get("tombstone"):
                        state.pop(update["key"], None)
                    else:
                        state[update["key"]] = update.get("value")
                included.append(record["lsn"])
    return state, included


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifacts", default=str(ROOT / ".work" / "E06"))
    parser.add_argument("--result", required=True)
    args = parser.parse_args()
    artifacts = Path(args.artifacts)
    artifacts.mkdir(parents=True, exist_ok=True)
    wal = artifacts / "wal.jsonl"
    if wal.exists():
        wal.unlink()
    db = LocalDB(wal)
    commits = []
    for key, value, delete in (("k", "v1", False), ("x", 10, False),
                               ("k", None, True), ("k", "v3", False)):
        tx = db.begin("RC")
        if delete:
            db.delete(tx, key)
        else:
            db.put(tx, key, value)
        commits.append(db.commit(tx))
        time.sleep(0.025)  # 让时间戳边界可区分，不使用时间值硬编码判定
        if len(commits) == 2:
            db.checkpoint()
    checks = []
    for index, commit in enumerate(commits, 1):
        actual = db.as_of(lsn=commit["lsn"])["state"]
        expected, included = manual_replay(wal, cutoff_lsn=commit["lsn"])
        checks.append({"kind": "LSN", "cutoff": commit["lsn"], "actual": actual,
                       "manual": expected, "manual_commit_lsns": included,
                       "match": actual == expected})
    for index in (1, 3):
        cutoff = commits[index - 1]["ts"]
        actual = db.as_of(ts=cutoff)["state"]
        expected, included = manual_replay(wal, cutoff_ts=cutoff)
        checks.append({"kind": "TIMESTAMP", "cutoff": cutoff, "actual": actual,
                       "manual": expected, "manual_commit_lsns": included,
                       "match": actual == expected})
    derivation = ["# AS OF 手工推算轨迹", "",
                  "提交顺序：C1 put k=v1；C2 put x=10；C3 delete k；C4 put k=v3。", "",
                  "| 截止点 | 手工状态 |", "|---|---|"]
    for check in checks:
        derivation.append(f"| {check['kind']}={check['cutoff']} | {check['manual']} |")
    (artifacts / "manual_derivation.md").write_text("\n".join(derivation), encoding="utf-8")
    db.close()
    passed = all(check["match"] for check in checks)
    result = {"experiment": "E06", "owner": "组员1", "passed": passed,
              "commit_points": [{"lsn": c["lsn"], "ts": c["ts"]} for c in commits],
              "checks": checks,
              "judgement": "4 个 LSN 截止点与 2 个时间点均和独立 UPDATE/COMMIT 推算逐键相等"}
    Path(args.result).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not passed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
