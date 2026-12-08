"""负责人 组员1：在 redo/undo 中等待父进程硬 kill，用于恢复可重入实验。"""
import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from mvccdb.recovery import recover  # noqa: E402


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--wal", required=True)
    parser.add_argument("--point", required=True, choices=["during_redo", "during_undo"])
    parser.add_argument("--marker", required=True)
    args = parser.parse_args()

    def hook(text):
        Path(args.marker).write_text(json.dumps({"ready_to_kill": True,
                                                "point": args.point, "detail": text},
                                               ensure_ascii=False), encoding="utf-8")
        while True:
            time.sleep(60)

    recover(args.wal, crash_point=args.point, crash_hook=hook)


if __name__ == "__main__":
    main()
