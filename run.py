"""负责人 组员1：一键运行全部测试并生成可追溯 evidence/。

用法：python run.py --demo
单独复现：python run.py --only E04 或 python run.py --only E01,E02,E03
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
EVIDENCE = ROOT / "evidence"
EXPERIMENTS = [
    ("E01", "e01_mvcc_basic.py", "MVCC 基础、墓碑、RC/SI", "组员3"),
    ("E02", "e02_write_skew.py", "写偏差与显式锁修复", "组员3"),
    ("E03", "e03_read_nonblocking.py", "快照读不阻塞写", "组员3"),
    ("E04", "e04_crash_matrix.py", "四崩溃点枚举", "组员1"),
    ("E05", "e05_undo_recrash.py", "CLR 与撤销中再崩溃", "组员1"),
    ("E06", "e06_time_travel.py", "AS OF 与日志推算对拍", "组员1"),
    ("E07", "e07_group_commit.py", "组提交扩展", "组员1"),
    ("E08", "e08_2pc_atomicity.py", "2PC 提交/中止与多节点一致性", "组员2"),
    ("E09", "e09_coordinator_crash.py", "协调者决定前后崩溃", "组员2"),
    ("E10", "e10_participant_crash.py", "参与者 YES 后崩溃", "组员2"),
]

# 判定标准在实验执行前由 run.py 写入 manifest；docs/实验判据.md 是同一份
# 判据的可读版本。改判据必须先改这里和文档，再重跑 evidence。
CRITERIA = {
    "E00": {"pass": "unittest 全部通过，退出码 0，无 FAIL/ERROR"},
    "E01": {"pass": "RC 读最新、SI 快照稳定、墓碑生效、读己之写"},
    "E02": {"pass": "无锁时约束被破坏；加锁后至少一例 ABORTED 且不变量恢复"},
    "E03": {"pass": "写者在旧快照读未结束时完成 durable commit；旧读者仍读旧值"},
    "E04": {"pass": "四崩溃点均无半提交；每例连续两次恢复状态一致且不重复写"},
    "E05": {"pass": "首条 CLR 后重启跳过已撤销 UPDATE；不重复回滚；第三遍无恢复写"},
    "E06": {"pass": "AS OF 结果与独立 manual_replay 在全部截止点逐键一致"},
    "E07": {"pass": "每次重复 48 事务均可见；fsync 均下降；报告取重复中位数"},
    "E08": {"pass": "提交分支总额守恒；中止分支无可见更新且无 prepared 残留"},
    "E09": {"pass": "决定前崩溃补 GLOBAL_ABORT；GLOBAL_COMMIT durable 后重发提交；两节点一致"},
    "E10": {"pass": "参与者重启保留 PREPARE；协调者重发决定后完成；不可达窗口被记录"},
}


def iso_now() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def make_screenshot(text: str, destination: Path, title: str) -> None:
    """将本次真实终端输出渲染为 PNG；无 Pillow 时降级为 SVG，不阻塞实验。"""
    lines = (text.splitlines() or ["(no output)"])[-55:]
    content = [title,
               f"full raw output: {destination.parent / 'output.log'}",
               "source: captured stdout rendered as PNG (not a screen capture)",
               ""] + lines
    try:
        from PIL import Image, ImageDraw, ImageFont
        font_path = Path("C:/Windows/Fonts/msyh.ttc")
        if font_path.exists():
            font = ImageFont.truetype(str(font_path), 18)
            mono = ImageFont.truetype(str(font_path), 16)
        else:
            font = ImageFont.load_default()
            mono = ImageFont.load_default()
        width, line_height = 1800, 25
        height = max(240, 45 + line_height * len(content))
        image = Image.new("RGB", (width, height), "#101418")
        draw = ImageDraw.Draw(image)
        draw.rectangle((0, 0, width, 42), fill="#263445")
        draw.text((18, 8), title, font=font, fill="#f3f6fa")
        y = 54
        for index, line in enumerate(content[1:]):
            draw.text((18, y), line[:180], font=mono,
                      fill="#8be9a8" if index >= 2 else "#a9c7e8")
            y += line_height
        image.save(destination)
    except ImportError:
        import html
        svg_lines = "".join(f'<tspan x="20" dy="24">{html.escape(line)}</tspan>'
                            for line in content)
        destination.with_suffix(".svg").write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="1800" '
            f'height="{max(240, 50 + 24 * len(content))}"><rect width="100%" height="100%" '
            f'fill="#101418"/><text x="20" y="30" fill="#8be9a8" '
            f'font-family="monospace" font-size="16">{svg_lines}</text></svg>',
            encoding="utf-8")


def write_line_counts() -> None:
    owners = {
        "组员3": ["src/mvccdb/storage.py", "experiments/e01_mvcc_basic.py",
                 "experiments/e02_write_skew.py", "experiments/e03_read_nonblocking.py"],
        "组员1": ["src/mvccdb/wal.py", "src/mvccdb/recovery.py",
                 "experiments/crash_worker.py", "experiments/recovery_worker.py",
                 "experiments/e04_crash_matrix.py", "experiments/e05_undo_recrash.py",
                 "experiments/e06_time_travel.py", "experiments/e07_group_commit.py"],
        "组员2": ["src/mvccdb/twopc.py", "experiments/e08_2pc_atomicity.py",
                 "experiments/e09_coordinator_crash.py", "experiments/e10_participant_crash.py"],
        "公共测试与入口": ["run.py", "tests/test_core.py"],
    }
    result = {}
    for owner, names in owners.items():
        files = {}
        for name in names:
            path = ROOT / name
            if not path.exists():
                continue
            lines = path.read_text(encoding="utf-8").splitlines()
            effective = sum(1 for line in lines
                            if line.strip() and not line.lstrip().startswith("#"))
            files[name] = {"physical_lines": len(lines), "nonblank_noncomment": effective}
        result[owner] = {"files": files,
                         "nonblank_noncomment_total": sum(f["nonblank_noncomment"] for f in files.values())}
    total = sum(value["nonblank_noncomment_total"] for value in result.values())
    core = sum(result[owner]["nonblank_noncomment_total"]
               for owner in ("组员1", "组员2", "组员3"))
    result["_summary"] = {"total_nonblank_noncomment": total,
                          "core_nonblank_noncomment": core,
                          "entry_and_tests": total - core}
    (EVIDENCE / "code_lines.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")


def run_one(item) -> dict:
    experiment_id, script, title, owner = item
    directory = EVIDENCE / experiment_id
    if directory.exists():
        shutil.rmtree(directory)
    directory.mkdir(parents=True)
    artifacts = directory / "artifacts"
    result_path = directory / "result.json"
    command = [sys.executable, str(ROOT / "experiments" / script),
               "--artifacts", str(artifacts), "--result", str(result_path)]
    command_text = subprocess.list2cmdline(command)
    (directory / "command.txt").write_text(command_text + "\n", encoding="utf-8")
    start_iso = iso_now()
    start_utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    started = time.perf_counter()
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    timed_out = False
    try:
        completed = subprocess.run(command, cwd=ROOT, env=env, capture_output=True,
                                   text=True, encoding="utf-8", errors="replace",
                                   timeout=180)
        stdout, stderr, exit_code = completed.stdout, completed.stderr, completed.returncode
    except subprocess.TimeoutExpired as exc:
        stdout = (exc.stdout or b"").decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        stderr = (exc.stderr or b"").decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        exit_code, timed_out = 124, True
    end_iso = iso_now()
    duration = time.perf_counter() - started
    raw = f"$ {command_text}\n\n[stdout]\n{stdout}\n[stderr]\n{stderr}\n[exit_code] {exit_code}\n"
    (directory / "output.log").write_text(raw, encoding="utf-8")
    (directory / "timestamp.txt").write_text(
        f"local_start={start_iso}\nlocal_end={end_iso}\nutc_start={start_utc}\n"
        f"duration_seconds={duration:.6f}\n", encoding="utf-8")
    make_screenshot(raw, directory / "screenshot.png", f"{experiment_id} | {title} | {start_iso}")
    result = {}
    if result_path.exists():
        result = json.loads(result_path.read_text(encoding="utf-8"))
        # 判据在运行前已由 CRITERIA 写进 manifest；这里同步进 result，
        # 便于只读 result.json 的评审者看到同一份判据。
        result.setdefault("criteria", CRITERIA.get(experiment_id, {}))
        result.setdefault("criteria_version", "2026-12-08")
        result_path.write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    passed = exit_code == 0 and bool(result.get("passed")) and not timed_out
    files = {}
    for path in sorted(directory.rglob("*")):
        if path.is_file() and path.name != "manifest.json":
            files[str(path.relative_to(directory))] = sha256(path)
    manifest = {"experiment": experiment_id, "title": title, "owner": owner,
                "command": command_text, "local_start": start_iso, "local_end": end_iso,
                "duration_seconds": duration, "exit_code": exit_code,
                "timed_out": timed_out, "passed": passed, "sha256": files,
                "criteria": CRITERIA.get(experiment_id, {}),
                "criteria_version": "2026-12-08"}
    (directory / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def run_unit_tests() -> dict:
    item = ("E00", "unit_tests", "标准库 unittest 核心回归", "公共")
    directory = EVIDENCE / "E00"
    if directory.exists():
        shutil.rmtree(directory)
    directory.mkdir(parents=True)
    command = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"]
    command_text = subprocess.list2cmdline(command)
    (directory / "command.txt").write_text(command_text + "\n", encoding="utf-8")
    start = iso_now()
    started = time.perf_counter()
    completed = subprocess.run(command, cwd=ROOT, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=120)
    duration = time.perf_counter() - started
    raw = f"$ {command_text}\n\n[stdout]\n{completed.stdout}\n[stderr]\n{completed.stderr}\n[exit_code] {completed.returncode}\n"
    (directory / "output.log").write_text(raw, encoding="utf-8")
    result = {"experiment": "E00", "passed": completed.returncode == 0,
              "criteria": CRITERIA["E00"],
              "criteria_version": "2026-12-08"}
    (directory / "result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    end = iso_now()
    (directory / "timestamp.txt").write_text(
        f"local_start={start}\nlocal_end={end}\nduration_seconds={duration:.6f}\n",
        encoding="utf-8")
    make_screenshot(raw, directory / "screenshot.png", f"E00 | unit tests | {start}")
    files = {}
    for path in sorted(directory.rglob("*")):
        if path.is_file() and path.name != "manifest.json":
            files[str(path.relative_to(directory))] = sha256(path)
    manifest = {"experiment": "E00", "title": item[2], "owner": "公共",
                "command": command_text, "local_start": start, "local_end": end,
                "duration_seconds": duration, "exit_code": completed.returncode,
                "timed_out": False, "passed": completed.returncode == 0,
                "sha256": files, "criteria": CRITERIA["E00"],
                "criteria_version": "2026-12-08"}
    (directory / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="MVCC/WAL/2PC one-command reproduction")
    parser.add_argument("--demo", action="store_true", help="run unit tests and E01-E10")
    parser.add_argument("--only", help="comma separated IDs, e.g. E04 or E01,E02,E03")
    args = parser.parse_args()
    if not args.demo and not args.only:
        parser.error("use --demo or --only")
    EVIDENCE.mkdir(exist_ok=True)
    manifests = []
    if args.demo:
        manifests.append(run_unit_tests())
        selected = EXPERIMENTS
    else:
        requested = {part.strip().upper() for part in args.only.split(",")}
        if "E00" in requested:
            manifests.append(run_unit_tests())
        selected = [item for item in EXPERIMENTS if item[0] in requested]
        unknown = requested - {item[0] for item in EXPERIMENTS} - {"E00"}
        if unknown:
            parser.error(f"unknown experiment IDs: {sorted(unknown)}")
    for item in selected:
        print(f"===== {item[0]} {item[1]} =====", flush=True)
        manifest = run_one(item)
        manifests.append(manifest)
        print(f"{item[0]}: {'PASS' if manifest['passed'] else 'FAIL'} "
              f"({manifest['duration_seconds']:.3f}s)", flush=True)
    write_line_counts()
    summary_path = EVIDENCE / "summary.json"
    previous: dict[str, dict] = {}
    if not args.demo and summary_path.exists():
        try:
            old = json.loads(summary_path.read_text(encoding="utf-8"))
            previous = {item["experiment"]: item
                        for item in old.get("experiments", [])}
        except (OSError, ValueError):
            previous = {}
    merged = dict(previous)
    for item in manifests:
        merged[item["experiment"]] = item
    ordered_ids = ["E00"] + [item[0] for item in EXPERIMENTS]
    ordered = [merged[experiment_id] for experiment_id in ordered_ids
               if experiment_id in merged]
    summary = {"generated_at": iso_now(), "python": sys.version,
               "platform": sys.platform, "mode": "full" if args.demo else "partial",
               "selected": [item["experiment"] for item in manifests],
               "experiments": ordered,
               "all_passed": all(item["passed"] for item in ordered)}
    summary_path.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n===== SUMMARY =====")
    for item in manifests:
        print(f"{item['experiment']:>3}  {'PASS' if item['passed'] else 'FAIL':4}  {item['title']}")
    print(f"Evidence: {EVIDENCE}")
    if not summary["all_passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
