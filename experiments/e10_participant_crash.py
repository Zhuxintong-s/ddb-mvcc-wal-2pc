"""负责人 组员2 / E10：参与者 YES 后崩溃，展示 2PC 阻塞窗口及重启后的决定补交。"""
import argparse
import json
import shutil
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from mvccdb.twopc import Coordinator, NodeProcess  # noqa: E402


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifacts", default=str(ROOT / ".work" / "E10"))
    parser.add_argument("--result", required=True)
    args = parser.parse_args()
    artifacts = Path(args.artifacts)
    if artifacts.exists():
        shutil.rmtree(artifacts)
    artifacts.mkdir(parents=True, exist_ok=True)
    marker = artifacts / "N2_yes_sent.txt"
    n1 = NodeProcess("N1", artifacts / "N1" / "wal.jsonl", {"A": 100})
    n2 = NodeProcess("N2", artifacts / "N2" / "wal.jsonl", {"B": 100},
                     crash_after_prepare=str(marker))
    coordinator = None
    try:
        n1.start()
        n2.start()
        ports = {"N1": n1.port, "N2": n2.port}
        coordinator = Coordinator(artifacts / "coordinator" / "wal.jsonl", ports)
        outcome = {}
        thread = threading.Thread(target=lambda: outcome.update(coordinator.execute(
            {"N1": {"A": -30}, "N2": {"B": 30}}, txid="participant-crash")))
        thread.start()
        deadline = 15
        import time
        started = time.monotonic()
        while not marker.exists() and time.monotonic() - started < deadline:
            time.sleep(0.03)
        assert marker.exists(), "N2 did not reach durable PREPARE"
        n2.kill()
        thread.join(timeout=10)
        assert not thread.is_alive(), "coordinator did not finish unreachable handling"
        during = {"N1": n1.status(), "N2": "HARD_KILLED", "coordinator": outcome}
        n2.restart()
        # 实验使用动态端口；重启后更新路由，生产系统应使用稳定服务发现地址。
        coordinator.participants["N2"] = n2.port
        recovered_prepared = n2.status()
        recovery = coordinator.recover()
        final = {"N1": n1.status(), "N2": n2.status()}
        passed = (outcome["decision"] == "GLOBAL_COMMIT"
                  and outcome["delivery"]["N1"] == "ACK"
                  and outcome["delivery"]["N2"].startswith("UNREACHABLE")
                  and recovered_prepared["prepared"] == ["participant-crash"]
                  and final["N1"]["balances"] == {"A": 70}
                  and final["N2"]["balances"] == {"B": 130}
                  and not final["N2"]["prepared"])
        result = {"experiment": "E10", "owner": "组员2", "passed": passed,
                  "during_crash": during, "N2_after_restart_before_recovery": recovered_prepared,
                  "recovery_actions": recovery, "final": final,
                  "known_boundary": "N2 不可用期间全局已决定但无法交付；N1 已提交而 N2 尚未提交，体现 2PC 阻塞/部分可见窗口",
                  "judgement": "参与者重启后 PREPARE 仍在且余额未提前可见；协调者重发决定后双方完成且总额守恒"}
    finally:
        if coordinator is not None:
            coordinator.close()
        n1.kill()
        n2.kill()
    Path(args.result).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not passed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
