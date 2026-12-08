"""负责人 组员2 / E09：协调者在全局决定前后分别硬崩溃并依据决策日志恢复。"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from mvccdb.twopc import Coordinator, NodeProcess  # noqa: E402


def wait_marker(path, process):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if path.exists():
            return path.read_text(encoding="utf-8").strip()
        if process.poll() is not None:
            raise RuntimeError(f"coordinator worker exited early: {process.returncode}")
        time.sleep(0.03)
    raise TimeoutError("coordinator marker timeout")


def run_case(point, root):
    directory = root / point
    directory.mkdir(parents=True, exist_ok=True)
    nodes = [NodeProcess("N1", directory / "N1" / "wal.jsonl", {"A": 100}),
             NodeProcess("N2", directory / "N2" / "wal.jsonl", {"B": 100})]
    marker = directory / "ready_to_kill.txt"
    worker_log = directory / "coordinator_worker.log"
    try:
        for node in nodes:
            node.start()
        ports = {node.node_id: node.port for node in nodes}
        coordinator_wal = directory / "coordinator" / "wal.jsonl"
        command = [sys.executable, "-m", "mvccdb.twopc", "--wal", str(coordinator_wal),
                   "--participants", json.dumps(ports),
                   "--plan", json.dumps({"N1": {"A": -30}, "N2": {"B": 30}}),
                   "--txid", f"crash-{point}", "--crash-point", point,
                   "--marker", str(marker)]
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
        with worker_log.open("w", encoding="utf-8") as handle:
            process = subprocess.Popen(command, cwd=ROOT, env=env,
                                       stdout=handle, stderr=subprocess.STDOUT)
            marker_text = wait_marker(marker, process)
            process.kill()
            returncode = process.wait(timeout=5)
        during = {node.node_id: node.status() for node in nodes}
        coordinator = Coordinator(coordinator_wal, ports)
        recovered = coordinator.recover()
        final = {node.node_id: node.status() for node in nodes}
        coordinator.close()
        expected = ({"A": 70}, {"B": 130}) if point == "after_decision" else ({"A": 100}, {"B": 100})
        decision = recovered[0]["decision"]
        passed = (final["N1"]["balances"] == expected[0]
                  and final["N2"]["balances"] == expected[1]
                  and decision == ("GLOBAL_COMMIT" if point == "after_decision" else "GLOBAL_ABORT")
                  and all(not status["prepared"] for status in final.values()))
        return {"worker_command": " ".join(command), "ready_marker": marker_text,
                "hard_kill_returncode": returncode, "during_crash": during,
                "recovery_actions": recovered, "final": final, "passed": passed}
    finally:
        for node in nodes:
            node.kill()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifacts", default=str(ROOT / ".work" / "E09"))
    parser.add_argument("--result", required=True)
    args = parser.parse_args()
    artifacts = Path(args.artifacts)
    if artifacts.exists():
        shutil.rmtree(artifacts)
    artifacts.mkdir(parents=True, exist_ok=True)
    cases = {point: run_case(point, artifacts)
             for point in ("before_decision", "after_decision")}
    result = {"experiment": "E09", "owner": "组员2",
              "passed": all(case["passed"] for case in cases.values()), "cases": cases,
              "judgement": "决定前崩溃由恢复器全局中止；GLOBAL_COMMIT durable 后崩溃必须重发提交，最终两节点原子一致"}
    Path(args.result).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not result["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
