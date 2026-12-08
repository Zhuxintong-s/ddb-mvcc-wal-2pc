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
    content = [title, f"full raw output: {destination.parent / 'output.log'}", ""] + lines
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
    (EVIDENCE / "code_lines.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")


def run_one(item, selected_only=False) -> dict:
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
    passed = exit_code == 0 and bool(result.get("passed")) and not timed_out
    files = {}
    for path in sorted(directory.rglob("*")):
        if path.is_file() and path.name != "manifest.json":
            files[str(path.relative_to(directory))] = sha256(path)
    manifest = {"experiment": experiment_id, "title": title, "owner": owner,
                "command": command_text, "local_start": start_iso, "local_end": end_iso,
                "duration_seconds": duration, "exit_code": exit_code,
                "timed_out": timed_out, "passed": passed, "sha256": files}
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
    raw = f"$ {command_text}\n\n[stdout]\n{completed.stdout}\n[stderr]\n{completed.stderr}\n[exit_code] {completed.returncode}\n"
    (directory / "output.log").write_text(raw, encoding="utf-8")
    (directory / "result.json").write_text(json.dumps(
        {"experiment": "E00", "passed": completed.returncode == 0}, indent=2), encoding="utf-8")
    (directory / "timestamp.txt").write_text(
        f"local_start={start}\nlocal_end={iso_now()}\nduration_seconds={time.perf_counter()-started:.6f}\n",
        encoding="utf-8")
    make_screenshot(raw, directory / "screenshot.png", f"E00 | unit tests | {start}")
    return {"experiment": "E00", "title": item[2], "owner": "公共",
            "command": command_text, "local_start": start,
            "duration_seconds": time.perf_counter() - started,
            "exit_code": completed.returncode, "passed": completed.returncode == 0}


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
    summary = {"generated_at": iso_now(), "python": sys.version,
               "platform": sys.platform, "experiments": manifests,
               "all_passed": all(item["passed"] for item in manifests)}
    (EVIDENCE / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n===== SUMMARY =====")
    for item in manifests:
        print(f"{item['experiment']:>3}  {'PASS' if item['passed'] else 'FAIL':4}  {item['title']}")
    print(f"Evidence: {EVIDENCE}")
    if not summary["all_passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
