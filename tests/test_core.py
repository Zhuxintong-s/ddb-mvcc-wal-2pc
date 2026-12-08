"""核心回归测试；故障与多进程验收由 E04-E10 独立覆盖。"""
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from mvccdb.storage import LocalDB, WriteConflict
from mvccdb.recovery import recover
from mvccdb.wal import WAL, read_records


class CoreTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.wal = Path(self.temp.name) / "wal.jsonl"

    def tearDown(self):
        self.temp.cleanup()

    def test_mvcc_rc_si_delete_and_read_own_write(self):
        db = LocalDB(self.wal)
        tx = db.begin("RC")
        db.put(tx, "k", "v1")
        self.assertEqual(db.get(tx, "k"), "v1")
        db.commit(tx)
        snapshot = db.begin("SI")
        writer = db.begin("RC")
        db.put(writer, "k", "v2")
        db.commit(writer)
        self.assertEqual(db.get(snapshot, "k"), "v1")
        rc = db.begin("RC")
        self.assertEqual(db.get(rc, "k"), "v2")
        db.put(rc, "gone", 1)
        db.commit(rc)
        delete = db.begin("RC")
        db.delete(delete, "gone")
        db.commit(delete)
        self.assertIsNone(db.latest("gone"))
        db.close()

    def test_first_updater_wins_conflict(self):
        db = LocalDB(self.wal)
        seed = db.begin("RC")
        db.put(seed, "k", 0)
        db.commit(seed)
        left, right = db.begin("SI"), db.begin("SI")
        db.put(left, "k", 1)
        db.put(right, "k", 2)
        db.commit(left)
        with self.assertRaises(WriteConflict):
            db.commit(right)
        self.assertEqual(db.latest("k"), 1)
        self.assertEqual(right.status, "ABORTED")
        db.close()

    def test_recovery_undo_and_idempotence(self):
        db = LocalDB(self.wal)
        committed = db.begin("RC")
        db.put(committed, "safe", 1)
        db.commit(committed)
        loser = db.begin("RC")
        db.put(loser, "bad", 2)
        db.close()
        first = recover(self.wal)
        self.assertEqual(first.visible_state(), {"safe": 1})
        self.assertEqual(first.metrics["undo_updates"], 1)
        count = first.metrics["final_records"]
        second = recover(self.wal)
        self.assertEqual(second.visible_state(), {"safe": 1})
        self.assertEqual(second.metrics["final_records"], count)
        self.assertEqual(second.metrics["undo_updates"], 0)

    def test_time_travel_lsn(self):
        db = LocalDB(self.wal)
        commits = []
        for value in ("v1", "v2"):
            tx = db.begin("RC")
            db.put(tx, "k", value)
            commits.append(db.commit(tx))
        self.assertEqual(db.as_of(lsn=commits[0]["lsn"])["state"], {"k": "v1"})
        self.assertEqual(db.as_of(lsn=commits[1]["lsn"])["state"], {"k": "v2"})
        db.close()

    def test_checkpoint_and_incomplete_tail(self):
        db = LocalDB(self.wal)
        tx = db.begin("RC")
        db.put(tx, "k", 1)
        db.commit(tx)
        db.checkpoint()
        db.close()
        with self.wal.open("ab") as handle:
            handle.write(b'{"lsn":999,"partial":')
        records, _, torn = read_records(self.wal)
        self.assertTrue(torn)
        recovered = recover(self.wal)
        self.assertEqual(recovered.visible_state(), {"k": 1})
        wal = WAL(self.wal)
        wal.append("SYSTEM", "CHECKPOINT_BEGIN", sync=True)
        wal.close()
        self.assertFalse(read_records(self.wal)[2])

    def test_group_commit_preserves_all_commits(self):
        db = LocalDB(self.wal, group_commit=True, batch_delay_ms=5, max_batch=8)
        barrier = threading.Barrier(4)
        errors = []

        def client(index):
            try:
                barrier.wait(timeout=3)
                for sequence in range(2):
                    tx = db.begin("RC")
                    db.put(tx, f"{index}-{sequence}", sequence)
                    db.commit(tx)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=client, args=(i,)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertFalse(errors)
        self.assertEqual(len(db.snapshot()), 8)
        self.assertGreater(db.wal.metrics_snapshot()["max_batch"], 1)
        db.close()

    def test_wal_crc_detects_changed_record(self):
        wal = WAL(self.wal)
        wal.append("t", "BEGIN")
        wal.append("t", "UPDATE", key="k", value="v")
        wal.close()
        lines = self.wal.read_text(encoding="utf-8").splitlines()
        record = json.loads(lines[-1])
        record["value"] = "tampered"
        lines[-1] = json.dumps(record, ensure_ascii=False)
        self.wal.write_text("\n".join(lines) + "\n", encoding="utf-8")
        records, _, torn = read_records(self.wal)
        self.assertTrue(torn)
        self.assertEqual(len(records), 1)


if __name__ == "__main__":
    unittest.main()
