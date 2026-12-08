"""负责人 组员2 / E08：两个真实 TCP 参与者上的转账提交与余额不足中止。"""
import argparse
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from mvccdb.twopc import Coordinator, NodeProcess  # noqa: E402


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifacts", default=str(ROOT / ".work" / "E08"))
    parser.add_argument("--result", required=True)
    args = parser.parse_args()
    artifacts = Path(args.artifacts)
    if artifacts.exists():
        shutil.rmtree(artifacts)
    artifacts.mkdir(parents=True, exist_ok=True)
    nodes = [NodeProcess("N1", artifacts / "N1" / "wal.jsonl", {"A": 100}),
             NodeProcess("N2", artifacts / "N2" / "wal.jsonl", {"B": 100})]
    coordinator = None
    try:
        for node in nodes:
            node.start()
        ports = {node.node_id: node.port for node in nodes}
        coordinator = Coordinator(artifacts / "coordinator" / "wal.jsonl", ports)
        committed = coordinator.execute({"N1": {"A": -30}, "N2": {"B": 30}},
                                        txid="transfer-commit")
        after_commit = {node.node_id: node.status() for node in nodes}
        aborted = coordinator.execute({"N1": {"A": -150}, "N2": {"B": 150}},
                                      txid="transfer-abort")
        after_abort = {node.node_id: node.status() for node in nodes}
        passed = (after_commit["N1"]["balances"] == {"A": 70}
                  and after_commit["N2"]["balances"] == {"B": 130}
                  and after_abort == after_commit
                  and aborted["decision"] == "GLOBAL_ABORT"
                  and not after_abort["N1"]["prepared"]
                  and not after_abort["N2"]["prepared"])
        result = {"experiment": "E08", "owner": "组员2", "passed": passed,
                  "participant_ports": ports, "committed_transaction": committed,
                  "aborted_transaction": aborted, "after_commit": after_commit,
                  "after_abort": after_abort,
                  "conservation": {"initial_sum": 200, "final_sum": 70 + 130},
                  "judgement": "正常转账两节点均提交且总额守恒；余额不足导致全局中止，两个节点均不保留 prepared 更新"}
    finally:
        if coordinator is not None:
            coordinator.close()
        for node in nodes:
            node.kill()
    Path(args.result).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not passed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
