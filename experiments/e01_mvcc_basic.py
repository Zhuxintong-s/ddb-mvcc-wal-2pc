"""负责人 组员3 / E01：put、delete 墓碑、快照读、RC 与 SI 语义。"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from mvccdb.storage import LocalDB  # noqa: E402


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifacts", default=str(ROOT / ".work" / "E01"))
    parser.add_argument("--result", required=True)
    args = parser.parse_args()
    artifacts = Path(args.artifacts)
    artifacts.mkdir(parents=True, exist_ok=True)
    wal = artifacts / "wal.jsonl"
    if wal.exists():
        wal.unlink()
    db = LocalDB(wal)
    observations = {}
    try:
        tx = db.begin("RC")
        db.put(tx, "alpha", "v1")
        db.put(tx, "beta", 20)
        assert db.get(tx, "alpha") == "v1"  # 读己之写
        first = db.commit(tx)
        observations["basic_put"] = db.snapshot()

        tx = db.begin("RC")
        db.delete(tx, "alpha")
        deleted = db.commit(tx)
        assert db.latest("alpha") is None
        observations["delete_tombstone"] = {
            "commit_lsn": deleted["lsn"], "alpha_after_delete": db.latest("alpha")}

        tx = db.begin("SI")
        db.put(tx, "alpha", "v2")
        second = db.commit(tx)
        reader = db.begin("SI")
        assert db.get(reader, "alpha") == "v2"
        writer = db.begin("RC")
        db.put(writer, "alpha", "v3")
        third = db.commit(writer)
        assert db.get(reader, "alpha") == "v2", "SI snapshot changed"
        rc_reader = db.begin("RC")
        assert db.get(rc_reader, "alpha") == "v3", "RC did not see latest commit"
        observations["isolation"] = {
            "si_snapshot_lsn": reader.snapshot_lsn,
            "si_repeated_read": db.get(reader, "alpha"),
            "rc_latest_read": db.get(rc_reader, "alpha"),
            "commit_lsns": [first["lsn"], second["lsn"], third["lsn"]],
        }
        db.abort(reader)
        db.abort(rc_reader)
        observations["final_state"] = db.snapshot()
        passed = (observations["basic_put"] == {"alpha": "v1", "beta": 20}
                  and db.latest("alpha") == "v3")
    finally:
        db.close()
    result = {"experiment": "E01", "owner": "组员3", "passed": bool(passed),
              "observations": observations,
              "judgement": "put/get/delete、墓碑、SI 固定快照与 RC 最新提交均符合断言"}
    Path(args.result).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not passed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
