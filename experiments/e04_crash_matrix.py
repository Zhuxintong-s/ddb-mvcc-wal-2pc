"""负责人 组员1 / E04：commit 前、commit 后、checkpoint 中、redo 中硬 kill 枚举。"""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from mvccdb.recovery import recover, write_trace  # noqa: E402

POINTS = ("before_commit", "after_commit", "during_checkpoint", "during_redo")


def wait_marker(path, process, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        if process.poll() is not None:
            raise RuntimeError(f"worker exited early: {process.returncode}")
        time.sleep(0.03)
    raise TimeoutError(f"marker not created: {path}")


def launch(module, wal, point, marker, log):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    command = [sys.executable, str(ROOT / "experiments" / module),
               "--wal", str(wal), "--point", point, "--marker", str(marker)]
    handle = log.open("w", encoding="utf-8")
    process = subprocess.Popen(command, cwd=ROOT, env=env,
                               stdout=handle, stderr=subprocess.STDOUT)
    return process, handle, command


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifacts", default=str(ROOT / ".work" / "E04"))
    parser.add_argument("--result", required=True)
    args = parser.parse_args()
    root = Path(args.artifacts)
    root.mkdir(parents=True, exist_ok=True)
    cases = {}
    for point in POINTS:
        directory = root / point
        directory.mkdir(exist_ok=True)
        wal = directory / "wal.jsonl"
        marker = directory / "ready_to_kill.json"
        if wal.exists():
            wal.unlink()
        if marker.exists():
            marker.unlink()
        if point == "during_redo":
            # 先准备一条已提交历史，再让独立恢复进程在第一条 redo 后被 kill。
            from mvccdb.storage import LocalDB
            db = LocalDB(wal)
            tx = db.begin("RC")
            db.put(tx, "base", "stable")
            db.commit(tx)
            db.close()
            module = "recovery_worker.py"
        else:
            module = "crash_worker.py"
        process, handle, command = launch(module, wal, point, marker,
                                          directory / "worker.stdout.log")
        try:
            ready = wait_marker(marker, process)
            process.kill()  # POSIX: SIGKILL；Windows: TerminateProcess，均不运行清理逻辑
            returncode = process.wait(timeout=5)
        finally:
            handle.close()
        first = recover(wal)
        write_trace(first, directory / "recovery_pass_1.json")
        records_after_first = first.metrics["final_records"]
        second = recover(wal)
        write_trace(second, directory / "recovery_pass_2.json")
        state = first.visible_state()
        expected = {"base": "stable"}
        if point == "after_commit":
            expected["victim"] = "candidate"
        no_half_commit = ((point != "before_commit" or "victim" not in state)
                          and (point != "after_commit" or state.get("victim") == "candidate"))
        repeatable = (state == second.visible_state()
                      and second.metrics["final_records"] == records_after_first
                      and second.metrics["undo_updates"] == 0)
        passed = state == expected and no_half_commit and repeatable
        cases[point] = {
            "worker_command": " ".join(command), "ready_marker": ready,
            "hard_kill_returncode": returncode, "recovered_state": state,
            "expected_state": expected, "second_pass_state": second.visible_state(),
            "first_pass_metrics": first.metrics,
            "second_pass_metrics": second.metrics,
            "no_half_commit": no_half_commit, "recovery_repeatable": repeatable,
            "passed": passed,
        }
        print(f"[{point}] killed rc={returncode}; state={state}; pass={passed}")
    result = {"experiment": "E04", "owner": "组员1",
              "passed": all(case["passed"] for case in cases.values()),
              "kill_method": "subprocess.Popen.kill(): SIGKILL on POSIX / hard TerminateProcess on Windows",
              "cases": cases,
              "judgement": "四个崩溃点均执行真实进程硬终止；恢复状态与预期一致且第二遍不写新 CLR/ABORT"}
    Path(args.result).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"E04_passed": result["passed"]}, ensure_ascii=False))
    if not result["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
