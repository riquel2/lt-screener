#!/usr/bin/env python
"""单期选股回放示例：某信号日筛出的高分股，到某截止日表现如何。

用法（项目根目录）：
  PYTHONPATH=src python scripts/replay_pick.py \
      --as-of 2025-01-01 --until 2026-12-31 --top 10,20,30

口径（与研究检验 / 账本的可执行口径一致）：
- 信号快照 = 面板 `snapshot` 表里 <= --as-of 的最近一个快照日（面板为月度截面；
  2025-01-01 为休市日 → 取 2024-12-31）；
- 入场 = 信号日之后第一根 K 线的开盘价（T+1 开盘，不用信号日收盘价）；
- 出场 = --until 及之前最后一根可得 K 线的收盘价；
- 组合 = 等权买入、期间不再平衡、不含费用/滑点/税费；个股停牌/退市按最后可得收盘计并标 †；
- 基准 = 面板 bench（默认 000300.SH）同区间「信号日后首个开盘 → until 前最后收盘」；
- 打分用与 `research` 相同的入口 `screen(rows, rules, snap, require_trend=True)`。
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from lt_screener import engine, panel, research, rules as rules_mod, store  # noqa: E402


def _pct(x: float | None, signed: bool = True) -> str:
    if x is None:
        return "—"
    v = x * 100.0
    if signed:
        return f"{v:+.2f}%"
    return f"{v:.2f}%"


def _pts(x: float | None) -> str:
    if x is None:
        return "—"
    return f"{x * 100.0:+.2f}"


def _num(x: float | None, nd: int = 2) -> str:
    if x is None:
        return "—"
    return f"{x:.{nd}f}"


def _row(label: str, r: dict, note: str = "") -> str:
    n = r["n"]
    win = f"{r['win_rate'] * n:.0f}/{n}" if r.get("win_rate") is not None else "—"
    trunc = f"{r['n_truncated']}" if r["n_truncated"] else "0"
    return (
        f"| {label} | {n} | {_pct(r['mean_return'])} | {_pct(r['median_return'])} | "
        f"{_pts(r['excess'])} | {win} | {trunc} |{(' ' + note) if note else ''}"
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="单期选股回放：信号日高分股 → 截止日表现")
    ap.add_argument("--panel", default=str(ROOT / "data" / "history_panel.sqlite"), help="历史面板 sqlite")
    ap.add_argument("--as-of", default="2025-01-01", help="信号日（取 <= 该日的最近快照）")
    ap.add_argument("--until", default="2026-12-31", help="回放截止日（收盘价出场）")
    ap.add_argument("--top", default="10,20,30", help="前 N 名组合，逗号分隔")
    ap.add_argument("--rules", default=str(ROOT / "config" / "rules.json"), help="规则文件")
    ap.add_argument("--out", default=None, help="Markdown 输出路径（默认 out/research/回归示例_<asof>建仓.md）")
    ap.add_argument("--quiet", action="store_true", help="不打印报告正文")
    args = ap.parse_args(argv)

    panel_path = Path(args.panel)
    if not panel_path.exists():
        print(f"[replay] 面板不存在：{panel_path}（先跑 python -m lt_screener panel build）", file=sys.stderr)
        return 2
    tops = sorted({int(x) for x in str(args.top).split(",") if str(x).strip()})
    if not tops or tops[0] < 1:
        print("[replay] --top 需要正整数列表，如 10,20,30", file=sys.stderr)
        return 2

    conn = panel.connect_panel(panel_path)
    try:
        all_dates = store.list_dates(conn)
        snaps = [d for d in all_dates if d <= str(args.as_of)]
        if not snaps:
            print(f"[replay] 面板最早快照 {all_dates[0] if all_dates else '无'} 晚于信号日 {args.as_of}", file=sys.stderr)
            return 2
        snap = snaps[-1]
        rules = rules_mod.load_rules(args.rules)
        rows = store.load_snapshot(conn, snap)
        if not rows:
            print(f"[replay] 快照 {snap} 无数据", file=sys.stderr)
            return 2
        res = engine.screen(rows, rules, snap, require_trend=True)
        cands = res.get("candidates") or []
        if not cands:
            print(f"[replay] 快照 {snap} 筛选后无候选（检查 panel / rules）", file=sys.stderr)
            return 2
        snap_codes = list(dict.fromkeys(str(r["code"]) for r in rows))
        load_codes = list(dict.fromkeys(snap_codes + [str(c["code"]) for c in cands]))
        bars = panel.load_bars(conn, load_codes)
        bench = panel.load_bench(conn)
        bench_symbol = panel.get_meta(conn, "bench")
    finally:
        conn.close()

    if not bench:
        print("[replay] 面板无基准（bench 表为空）", file=sys.stderr)
        return 2

    bench_label = bench_symbol or "基准指数"

    reports: dict[str, dict] = {}
    for n in tops:
        reports[f"Top {n}"] = research.replay_performance(
            bars, bench, [str(c["code"]) for c in cands[:n]], snap, args.until
        )
    cand_codes = [str(c["code"]) for c in cands]
    reports["全部候选等权"] = research.replay_performance(bars, bench, cand_codes, snap, args.until)
    tail_n = min(tops[-1], len(cand_codes))
    reports[f"候选末位 {tail_n}（对照）"] = research.replay_performance(
        bars, bench, cand_codes[-tail_n:], snap, args.until
    )
    reports["全市场快照等权"] = research.replay_performance(bars, bench, snap_codes, snap, args.until)

    base = reports[f"Top {tops[0]}"]
    stats = res.get("stats") or {}
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    max_top = tops[-1]
    detail = reports[f"Top {max_top}"]

    lines: list[str] = []
    lines.append(f"# 单期回放示例：{args.as_of} 信号 → {args.until}")
    lines.append("")
    lines.append(f"- 生成时间：{now}")
    lines.append(
        f"- 信号快照：**{snap}**（面板月度截面里 ≤ {args.as_of} 的最近一期；"
        f"{args.as_of} 当日非交易日或非月末时按此口径）"
    )
    lines.append(
        f"- 入场：{base['entry_date']} 开盘价（信号日之后第一个交易日，T+1 开盘）；"
        f"出场：{base['exit_date']} 收盘价；等权、持有期间不再平衡、不计费用/滑点/税费"
    )
    lines.append(
        f"- 基准：{bench_label} 同日开盘 {base['bench_entry_open']:.2f} → 收盘 {base['bench_exit_close']:.2f}，"
        f"区间 **{_pct(base['bench_return'])}**"
    )
    lines.append(
        f"- 筛选漏斗：输入 {stats.get('input', '—')} 只 → 排除 {stats.get('rejected', '—')} 只 → "
        f"打分 {stats.get('scored', '—')} 只 → 观察池（Top {stats.get('picked', '—')}）"
    )
    dq = res.get("data_quality") or {}
    if dq.get("dropped"):
        lines.append(f"- 数据质量守卫剔除因子：{', '.join(dq['dropped'])}")
    lines.append("")
    lines.append("## 一、汇总")
    lines.append("")
    lines.append("| 组合 | 只数 | 等权平均收益 | 中位数 | 超额 vs 基准（百分点） | 跑赢基准 | 提前停牌† |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for label, r in reports.items():
        lines.append(_row(label, r))
    lines.append("")
    lines.append(
        "> 超额 = 组合等权平均收益 − 基准区间收益，单位为百分点；「跑赢基准」按个股收益 > 基准收益计。"
        "† 为该区间内提前停止交易（退市/长期停牌）、按最后一根可得 bar 收盘计价的只数。"
    )
    lines.append("")
    lines.append(f"## 二、Top {max_top} 明细（按得分降序）")
    lines.append("")
    lines.append(
        "| # | 代码 | 名称 | 行业 | 得分 | 质量 | 成长 | 估值 | 入场日 | 入场开盘 | 出场日 | 出场收盘 | 收益 | 超额(pp) |"
    )
    lines.append("| ---: | --- | --- | --- | ---: | ---: | ---: | ---: | --- | ---: | --- | ---: | ---: | ---: |")
    pc = detail.get("per_code") or {}
    for i, c in enumerate(cands[:max_top], start=1):
        code = str(c["code"])
        it = pc.get(code)
        dims = c.get("dimensions") or {}
        mark = " †" if it and it.get("truncated") else ""
        if it is None:
            lines.append(
                f"| {i} | {code}{mark} | {c.get('name') or ''} | {c.get('industry') or '—'} | "
                f"{c['score']:.2f} | {_num(dims.get('quality'), 1)} | {_num(dims.get('growth'), 1)} | "
                f"{_num(dims.get('valuation'), 1)} | — | — | — | — | — | — |"
            )
            continue
        lines.append(
            f"| {i} | {code}{mark} | {c.get('name') or ''} | {c.get('industry') or '—'} | "
            f"{c['score']:.2f} | {_num(dims.get('quality'), 1)} | {_num(dims.get('growth'), 1)} | "
            f"{_num(dims.get('valuation'), 1)} | {it['entry_date']} | {it['entry_open']:.2f} | "
            f"{it['exit_date']} | {it['exit_close']:.2f} | {_pct(it['return'])} | {_pts(it['excess'])} |"
        )
    lines.append("")
    lines.append("## 三、口径与限制")
    lines.append("")
    lines.append(
        "- 这是**单期、单一路径**的描述性回放（n=1 个信号日），不是统计检验：不能据此说「策略有效」或「无效」；"
        "系统性结论看 `out/research/研究检验*.md`（rank IC / 随机权重基线 / 尾部超额 / DSR / PBO 等）。"
    )
    lines.append(
        "- 当前面板的「股东回报」维度覆盖率为 0%（湖无股息数据）：`screen()` 里 coverage=0.85 ≥ 闸门 0.70 不剔除，"
        "但缺失维度不计分，得分实际是 质量/成长/估值 按原权重 30/25/30 重归一（与 `research` 试验矩阵剔除零覆盖维度的口径一致）。"
    )
    lines.append(
        "- 价格用面板 `bar` 表的复权序列（同日 open/close 乘同一复权因子，比值口径一致）；"
        "未考虑涨跌停/停牌无法成交、冲击成本与税费；退市股按最后可得收盘计，可能高估或低估可实现收益。"
    )
    lines.append(
        "- 全市场快照等权含未通过排雷的股票（亏损、小市值、ST 等），只作背景参照，不是可投资基准。"
    )
    lines.append("")
    md = "\n".join(lines)

    out_path = Path(args.out) if args.out else ROOT / "out" / "research" / f"回归示例_{args.as_of.replace('-', '')}建仓.md"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(md, encoding="utf-8")
    if not args.quiet:
        print(md)
    print(f"[replay] 报告已写入：{out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
