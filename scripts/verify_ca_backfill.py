"""核验 2023 corporate_actions 回补的三道关（只读，不改湖与面板）。

1. 分区完整性：2023..2026 各年行数、action_type 分布、ex_date 覆盖、重复键。
2. PIT 与送转边界：直接复用 panel._preload_dividends / dividend_yield_for，
   核对覆盖起止、现金分红与送转口径分离、2024-01 快照不误计 2023 末期跨期事件。
3. 基线零漂移：重建后的面板与归档基线逐行比对旧字段（除 dividend_yield）。

用法：
  PYTHONPATH=src python scripts/verify_ca_backfill.py \\
      --lake ../cne-lake/data/cnequity \\
      --panel data/history_panel.sqlite \\
      --baseline C:/Users/rique/WorkBuddy/history_panel_104530_before_2023div_20270102.sqlite \\
      --out out/research/2023分红回补核验_20270102.md
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

from lt_screener import panel

OLD_FIELDS = tuple(k for k in panel.METRIC_FIELDS if k != "dividend_yield")


def _read_year(lake: Path, year: str):
    pl = panel._require_polars()
    parts = sorted((lake / "lake" / "data" / "main" / "corporate_actions" / year).glob("*.parquet"))
    if not parts:
        return None
    return pl.concat([pl.read_parquet(p) for p in parts], how="diagonal_relaxed")


def check_partitions(lake: Path, lines: list[str]) -> list[str]:
    problems: list[str] = []
    lines.append("## 1. 分区完整性\n")
    lines.append("| 年份 | 行数 | cash_dividend | bonus | 其他 | ex_date 起 | ex_date 止 | 重复(symbol,ex_date,action_type) |")
    lines.append("| --- | ---: | ---: | ---: | ---: | --- | --- | ---: |")
    stats: dict[str, dict] = {}
    for year in ("2023", "2024", "2025", "2026"):
        df = _read_year(lake, year)
        if df is None:
            lines.append(f"| {year} | 缺失 | - | - | - | - | - | - |")
            problems.append(f"{year} 分区缺失")
            continue
        types = Counter(df["action_type"].to_list())
        dates = [str(x) for x in df["ex_date"].drop_nulls().to_list()]
        dup = df.height - len(set(zip(df["symbol"].to_list(), df["ex_date"].to_list(), df["action_type"].to_list())))
        lo, hi = (min(dates), max(dates)) if dates else ("-", "-")
        others = df.height - types.get("cash_dividend", 0) - types.get("bonus", 0)
        lines.append(
            f"| {year} | {df.height} | {types.get('cash_dividend', 0)} | {types.get('bonus', 0)} "
            f"| {others} | {lo} | {hi} | {dup} |"
        )
        stats[year] = {"rows": df.height, "types": dict(types), "lo": lo, "hi": hi, "dup": dup}

    if "2023" in stats:
        s = stats["2023"]
        neighbor_mean = sum(stats[y]["rows"] for y in ("2024", "2025", "2026") if y in stats) / 3
        band = (neighbor_mean * 0.75, neighbor_mean * 1.25)
        if not (band[0] <= s["rows"] <= band[1]):
            problems.append(f"2023 行数 {s['rows']} 不在邻年合理带 [{band[0]:.0f}, {band[1]:.0f}]")
        if s["lo"] > "2023-01-31" or s["hi"] < "2023-12-01":
            problems.append(f"2023 ex_date 覆盖不完整：{s['lo']}..{s['hi']}")
        cash_share = s["types"].get("cash_dividend", 0) / max(s["rows"], 1)
        if not (0.80 <= cash_share <= 0.98):
            problems.append(f"2023 cash_dividend 占比 {cash_share:.1%} 与既有年份结构不符")
        if s["dup"]:
            problems.append(f"2023 存在 {s['dup']} 条重复 (symbol, ex_date, action_type)")

    lines.append("")
    lines.append("判定口径：2023 行数应落在 2024–2026 均值的 ±25% 内，ex_date 覆盖全年，"
                 "cash_dividend 占比与既定年份一致（送转不混入现金分红）。\n")
    return problems


def check_pit_boundary(lake: Path, panel_path: Path, lines: list[str]) -> list[str]:
    problems: list[str] = []
    lines.append("## 2. PIT 与送转边界\n")
    gaps: list[str] = []
    div_idx, cov_start, cov_end = panel._preload_dividends(lake, gaps)
    lines.append(f"- 现金分红覆盖：`{cov_start}..{cov_end}`，含现金分红标的 {len(div_idx)} 只")
    lines.append(f"- 完整 365 日窗口最早可用快照日：`{(date.fromisoformat(cov_start) + timedelta(days=panel.DIVIDEND_WINDOW_DAYS)).isoformat()}`"
                 if cov_start else "- 覆盖起止为空")
    if cov_start is None or cov_start > "2023-01-31":
        problems.append(f"cov_start={cov_start}，2024 年初快照仍缺完整 365 日窗口")
    if cov_end is None or cov_end < "2026-12-01":
        problems.append(f"cov_end={cov_end}，覆盖末端异常")

    # 核对现金分红事件日集合，确保送转/配股没有串入 idx
    cash_dates: set[tuple[str, str]] = set()
    for year in ("2023", "2024", "2025", "2026"):
        df = _read_year(lake, year)
        if df is None:
            continue
        cd = df.filter(
            (panel._require_polars().col("action_type") == "cash_dividend")
            & panel._require_polars().col("cash_dividend").is_not_null()
            & (panel._require_polars().col("cash_dividend") > 0)
        )
        cash_dates.update(zip(cd["symbol"].to_list(), [str(x) for x in cd["ex_date"].to_list()]))
    idx_dates = {(sym, d) for sym, (ds, _) in div_idx.items() for d in ds}
    lines.append(f"- 湖现金分红事件 {len(cash_dates)} 条 / 分红前缀索引事件 {len(idx_dates)} 条；"
                 f"仅索引有 {len(idx_dates - cash_dates)} 条，仅湖有 {len(cash_dates - idx_dates)} 条")
    if idx_dates != cash_dates:
        problems.append("分红前缀索引与现金分红事件集不一致（疑似送转/红股串入或口径漂移）")

    # 抽查 2024-01 快照 dividend_yield 与按新覆盖期重算值一致，且窗口不外溢到 2023 年末
    conn = sqlite3.connect(panel_path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT snap_date, code, name, industry, listed_date, metrics, updated_at "
            "FROM snapshot WHERE snap_date >= '2024-01-01' AND snap_date < '2024-02-01' "
            "ORDER BY snap_date, code"
        ).fetchall()
    finally:
        conn.close()
    non_null = 0
    mismatch = 0
    for snap_date, code, name, industry, listed_date, metrics_s, updated_at in rows:
        m = json.loads(metrics_s)
        want = panel.dividend_yield_for(div_idx.get(code), snap_date, m.get("close"), cov_start=cov_start)
        got = m.get("dividend_yield")
        if want is not None:
            non_null += 1
        if (want is None) != (got is None) or (want is not None and abs(want - got) > 1e-9):
            mismatch += 1
    lines.append(f"- 2024-01 快照 {len(rows)} 行：新口径应给值 {non_null} 行，与重建面板不一致 {mismatch} 行")
    if mismatch:
        problems.append(f"2024-01 快照 dividend_yield 重算不一致 {mismatch} 行")
    lines.append("- 送转边界：`_preload_dividends` 只取 `action_type == 'cash_dividend'` 且 `cash_dividend > 0`；"
                 "窗口 `(d-365d, d]` 按 `ex_date` 且要求完整落入覆盖期。\n")
    return problems


def check_baseline_drift(panel_path: Path, baseline: Path, lines: list[str]) -> list[str]:
    problems: list[str] = []
    lines.append("## 3. 基线零漂移（旧字段逐行比对）\n")
    if not baseline.exists():
        lines.append(f"- 基线不存在：{baseline}（跳过比对）\n")
        return [f"基线文件不存在：{baseline}"]

    def _open(p: Path):
        c = sqlite3.connect(p.resolve().as_uri() + "?mode=ro", uri=True)
        c.execute("PRAGMA cache_size = -65536")
        return c

    a, b = _open(baseline), _open(panel_path)
    try:
        na = a.execute("SELECT COUNT(*) FROM snapshot").fetchone()[0]
        nb = b.execute("SELECT COUNT(*) FROM snapshot").fetchone()[0]
        qa = "SELECT snap_date, code, name, industry, listed_date, metrics FROM snapshot ORDER BY snap_date, code"
        qb = "SELECT snap_date, code, name, industry, listed_date, metrics FROM snapshot ORDER BY snap_date, code"
        ca, cb = a.execute(qa), b.execute(qb)
        ra, rb = ca.fetchone(), cb.fetchone()
        diff = 0
        keys_diff = 0
        examples: list[str] = []
        while ra is not None or rb is not None:
            if ra is None or rb is None:
                keys_diff += 1
                break
            if ra[:5] != rb[:5]:
                keys_diff += 1
                if len(examples) < 5:
                    examples.append(f"key/meta 差异 {ra[:2]} vs {rb[:2]}")
            else:
                ma, mb = json.loads(ra[5]), json.loads(rb[5])
                for k in OLD_FIELDS:
                    if ma.get(k) != mb.get(k):
                        diff += 1
                        if len(examples) < 5:
                            examples.append(f"{ra[0]}/{ra[1]}.{k}: {ma.get(k)} → {mb.get(k)}")
            ra, rb = ca.fetchone(), cb.fetchone()
        lines.append(f"- snapshot 行数：基线 {na} / 新面板 {nb}")
        lines.append(f"- 旧字段（{len(OLD_FIELDS)} 项）差异单元格：{diff}；键或元信息差异：{keys_diff}")
        if examples:
            lines.append("- 差异样例：" + "；".join(examples))
        if na != nb or diff or keys_diff:
            problems.append(f"基线漂移：行数 {na}→{nb}，旧字段差异 {diff}，键/元信息差异 {keys_diff}")

        ba = a.execute("SELECT COUNT(*) FROM bar").fetchone()[0]
        bb = b.execute("SELECT COUNT(*) FROM bar").fetchone()[0]
        ga = a.execute("SELECT COUNT(*) FROM bench").fetchone()[0]
        gb = b.execute("SELECT COUNT(*) FROM bench").fetchone()[0]
        lines.append(f"- bar 行数：{ba} / {bb}；bench 行数：{ga} / {gb}")
        if ba != bb or ga != gb:
            problems.append(f"bar/bench 行数变化：{ba}→{bb}, {ga}→{gb}")
    finally:
        a.close()
        b.close()
    lines.append("")
    return problems


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lake", required=True)
    ap.add_argument("--panel", required=True)
    ap.add_argument("--baseline", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    lines = ["# 2023 分红回补三道关核验\n", f"- 湖：`{args.lake}`", f"- 面板：`{args.panel}`",
             f"- 基线：`{args.baseline}`\n"]
    problems: list[str] = []
    problems += check_partitions(Path(args.lake), lines)
    problems += check_pit_boundary(Path(args.lake), Path(args.panel), lines)
    problems += check_baseline_drift(Path(args.panel), Path(args.baseline), lines)

    if problems:
        lines.append("## 结论：未通过\n")
        for p in problems:
            lines.append(f"- {p}")
    else:
        lines.append("## 结论：三道关全部通过\n")
        lines.append("- 2023 分区完整、现金分红与送转口径分离、2024 年初快照 PIT 无跨期、旧字段零漂移；"
                     "可替换现役面板并进入全套连锁重跑。")

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
