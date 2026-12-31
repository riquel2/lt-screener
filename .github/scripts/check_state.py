#!/usr/bin/env python3
"""CI 状态断言：跑完 run 之后检查「该有的产物真的有了」。

- 预演（--preview）：快照不落库，断言报告文件 out/<date>/result.json 存在且观察池非空；
- 正式：断言 out/<date>/result.json 存在、快照库里有该交易日的快照且行数 ≥ --min-rows。

任何一项不达标 → 打印问题并退出 1（让 workflow 变红，而不是悄悄发空报告）。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path


def check(db: Path, out: Path, date: str, preview: bool, min_rows: int) -> list[str]:
    """返回问题列表（空 = 通过）。"""
    problems: list[str] = []
    report = out / date / "result.json"
    if not report.exists():
        problems.append(f"缺报告：{report}")
    else:
        try:
            payload = json.loads(report.read_text(encoding="utf-8"))
            picked = (payload.get("result") or {}).get("picked") or []
            stats = (payload.get("result") or {}).get("stats") or {}
            print(f"[check] 报告 {date}：样本 {stats.get('input')} · 入选 {len(picked)}")
            if not picked:
                problems.append(f"{date} 观察池为空（picked=0）")
        except (ValueError, OSError) as exc:
            problems.append(f"报告无法解析：{exc}")

    if not preview:
        if not db.exists():
            problems.append(f"快照库不存在：{db}")
        else:
            conn = sqlite3.connect(str(db))
            try:
                n = conn.execute("SELECT COUNT(*) FROM snapshot WHERE snap_date = ?", (date,)).fetchone()[0]
                print(f"[check] 快照库 {date} 行数：{n}")
                if n < int(min_rows):
                    problems.append(f"快照库 {date} 只有 {n} 行 < 门槛 {min_rows}")
            except sqlite3.Error as exc:
                problems.append(f"快照库无法读取：{exc}")
            finally:
                conn.close()
    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="CI 状态断言")
    ap.add_argument("--db", default="data/screener.db")
    ap.add_argument("--out", default="out")
    ap.add_argument("--date", required=True, help="基准日 YYYY-MM-DD")
    ap.add_argument("--preview", action="store_true", help="预演模式：不检查快照库（未落库）")
    ap.add_argument("--min-rows", type=int, default=1000, help="快照库单日最少行数（默认 1000）")
    args = ap.parse_args(argv)
    problems = check(Path(args.db), Path(args.out), args.date, args.preview, args.min_rows)
    if problems:
        for p in problems:
            print(f"[check][FAIL] {p}", file=sys.stderr)
        return 1
    print("[check] OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
