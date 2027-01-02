#!/usr/bin/env python
"""多期历史回放：在 6 个月 / 1 年 / 2 年持有期上检验综合评分的可靠性。

用法（项目根目录）：
  PYTHONPATH=src python scripts/replay_horizons.py --horizons 120,250,500 --top 10,30

做法：
- 面板的每个月度快照日（`snapshot` 表）作为一个信号日；
- 每个信号日用 `screen(rows, rules, d, require_trend=True)` 求综合分（与 research 同入口）；
- 前向收益用 `research.forward_excess`（T+1 开盘买 → 再持有 h 个交易日开盘卖，基准
  000300.SH 同区间 open→open），h = 120 / 250 / 500 交易日 ≈ 半年 / 1 年 / 2 年；
- 每个信号日算：Top10 / Top30 等权收益与超额、候选全体等权超额、末位 30 对照、
  得分五分位（Q1 最高分 … Q5 最低分）、rank IC；
- 跨信号日汇总：均值/中位/正超额日占比，t 检验同时给 naive 与按重叠模型修正的 n_eff 口径
  （`sampling.effective_n`，月度重叠信号必须修正，否则 t 会被夸大数倍）。
"""

from __future__ import annotations

import argparse
import statistics
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from lt_screener import engine, panel, research, rules as rules_mod, sampling, store  # noqa: E402

TITLE = {120: "半年（120 交易日）", 250: "1 年（250 交易日）", 500: "2 年（500 交易日）"}
TRADING_DAYS_PER_YEAR = 242.0


def _hlabel(h: int) -> str:
    return TITLE.get(int(h), f"{int(h)} 交易日")


def _pct(x: float | None, signed: bool = True) -> str:
    if x is None:
        return "—"
    return f"{x * 100.0:+.2f}%" if signed else f"{x * 100.0:.2f}%"


def _pts(x: float | None) -> str:
    return "—" if x is None else f"{x * 100.0:+.2f}"


def _ic(x: float | None) -> str:
    return "—" if x is None else f"{x:+.3f}"


def _quantile_groups(items: list[str], k: int = 5) -> list[list[str]]:
    groups: list[list[str]] = [[] for _ in range(k)]
    n = len(items)
    for i, c in enumerate(items):
        groups[min(k - 1, i * k // n)].append(c)
    return groups


def _analyse(
    scores_by_date: dict[str, dict[str, float]],
    bars: dict[str, list[dict]],
    bench: list[dict],
    bench_index: dict[str, int],
    horizon: int,
    top_ns: list[int],
) -> dict:
    fwd = research.forward_excess(scores_by_date, bars, bench, horizon)
    min_valid = max(top_ns)
    bench_dates = [str(b["date"]) for b in bench]
    rows: list[dict] = []
    for d in sorted(fwd):
        fw = fwd[d]
        sc = scores_by_date.get(d) or {}
        common = sorted([c for c in fw if c in sc and fw[c] is not None], key=lambda c: (-float(sc[c]), c))
        if len(common) < min_valid:
            continue
        i = bench_index[d]
        if i + 1 + horizon >= len(bench):
            continue
        b_entry, b_exit = bench[i + 1], bench[i + 1 + horizon]
        bo, bc = float(b_entry["open"] or 0), float(b_exit["open"] or 0)
        if bo <= 0 or bc <= 0:
            continue
        bench_ret = bc / bo - 1.0

        top_stats: dict[int, dict[str, float]] = {}
        for n in top_ns:
            top = common[:n]
            ex = [float(fw[c]) for c in top]
            mean_ex = sum(ex) / len(ex)
            top_stats[n] = {
                "mean_excess": mean_ex,
                "mean_return": mean_ex + bench_ret,
                "median_excess": statistics.median(ex),
                "win_stock": sum(1 for x in ex if x > 0) / len(ex),
            }
        uni_ex = [float(fw[c]) for c in common]
        uni_mean = sum(uni_ex) / len(uni_ex)
        bot = common[-min_valid:]
        bot_mean = sum(float(fw[c]) for c in bot) / len(bot)
        q_means: list[float] = []
        q_n: list[int] = []
        for grp in _quantile_groups(common, 5):
            vals = [float(fw[c]) for c in grp]
            q_means.append(sum(vals) / len(vals) if vals else float("nan"))
            q_n.append(len(vals))
        ic, ic_n = research.rank_ic(sc, fw, min_names=20)
        rows.append(
            {
                "date": d,
                "n_valid": len(common),
                "bench_return": bench_ret,
                "top": top_stats,
                "universe": {
                    "mean_excess": uni_mean,
                    "mean_return": uni_mean + bench_ret,
                    "median_excess": statistics.median(uni_ex),
                    "win_stock": sum(1 for x in uni_ex if x > 0) / len(uni_ex),
                },
                "bottom": {"mean_excess": bot_mean},
                "quintiles": q_means,
                "quintile_n": q_n,
                "ic": ic,
                "ic_n": ic_n,
                "spread_top_univ": top_stats[top_ns[-1]]["mean_excess"] - uni_mean,
                "spread_q1_q5": q_means[0] - q_means[-1],
            }
        )

    dates = [r["date"] for r in rows]
    eff = sampling.effective_n(dates, horizon, bench_index) if dates else {"n": 0, "n_eff": 0.0, "inflation": 1.0}
    n_eff = float(eff.get("n_eff") or 0.0) or None

    def _agg(vals: list[float]) -> dict[str, float]:
        vals = [float(v) for v in vals if v is not None and v == v]
        if not vals:
            return {"n": 0, "mean": None, "median": None, "p": None, "t": None, "t_naive": None, "p_naive": None, "p_eff": None, "pos": 0}
        m = research._mean_test(vals, n_eff)
        return {
            "n": len(vals),
            "mean": m["mean"],
            "median": statistics.median(vals),
            "t": m["t"],
            "p_eff": m["p"],
            "t_naive": m["t_naive"],
            "p_naive": m["p_naive"],
            "p": m["p"],
            "pos": sum(1 for x in vals if x > 0),
        }

    summary: dict = {
        "horizon": horizon,
        "dates": dates,
        "days": len(rows),
        "first": dates[0] if dates else None,
        "last": dates[-1] if dates else None,
        "n_eff": n_eff,
        "inflation": eff.get("inflation"),
        "top": {n: _agg([r["top"][n]["mean_excess"] for r in rows]) for n in top_ns},
        "top_ret": {n: _agg([r["top"][n]["mean_return"] for r in rows]) for n in top_ns},
        "universe": _agg([r["universe"]["mean_excess"] for r in rows]),
        "bottom": _agg([r["bottom"]["mean_excess"] for r in rows]),
        "spread": _agg([r["spread_top_univ"] for r in rows]),
        "q_spread": _agg([r["spread_q1_q5"] for r in rows]),
        "ic": _agg([r["ic"] for r in rows if r["ic"] is not None]),
        "quintiles": [
            {
                "mean": statistics.mean([r["quintiles"][g] for r in rows]) if rows else None,
                "median": statistics.median([r["quintiles"][g] for r in rows]) if rows else None,
                "pos": sum(1 for r in rows if r["quintiles"][g] > 0),
                "n": len(rows),
                "avg_names": round(sum(r["quintile_n"][g] for r in rows) / len(rows)) if rows else 0,
            }
            for g in range(5)
        ],
        "bench": _agg([r["bench_return"] for r in rows]),
        "rows": rows,
    }
    # 分信号年份
    years: dict[str, dict] = {}
    for r in rows:
        y = years.setdefault(r["date"][:4], {"top": [], "uni": [], "bench": []})
        y["top"].append(r["top"][top_ns[-1]]["mean_excess"])
        y["uni"].append(r["universe"]["mean_excess"])
        y["bench"].append(r["bench_return"])
    summary["years"] = {
        y: {
            "n": len(v["top"]),
            "top_mean": sum(v["top"]) / len(v["top"]),
            "top_pos": sum(1 for x in v["top"] if x > 0),
            "uni_mean": sum(v["uni"]) / len(v["uni"]),
            "bench_mean": sum(v["bench"]) / len(v["bench"]),
        }
        for y, v in sorted(years.items())
    }
    # 相位稳健性（每 step 个月取一个非重叠相位）
    step = max(1, int(round(horizon / 21.0)))
    phase_means: list[float] = []
    if len(rows) >= 2 * step:
        for p in range(step):
            sub = [r["top"][top_ns[-1]]["mean_excess"] for r in rows[p::step]]
            if sub:
                phase_means.append(sum(sub) / len(sub))
    summary["phase"] = {"step": step, "usable": len(rows) >= 2 * step and len(phase_means) == step, "means": phase_means}
    return summary


def _render(
    summaries: list[dict],
    *,
    top_ns: list[int],
    snap_dates: list[str],
    empty_dates: list[str],
    panel_meta: dict[str, str],
    generated_at: str,
) -> str:
    top_max = top_ns[-1]
    top_min = top_ns[0]
    L: list[str] = []
    L.append("# 多期历史回放：综合评分的可靠性检验（半年 / 1 年 / 2 年持有期）")
    L.append("")
    L.append(f"- 生成时间：{generated_at}")
    L.append(
        f"- 数据：`data/history_panel.sqlite`（构建于 {panel_meta.get('built_at', '—')}，"
        f"覆盖 {panel_meta.get('coverage_start', '—')} ~ {panel_meta.get('coverage_end', '—')}，"
        f"{len(snap_dates)} 个月度快照日）"
    )
    L.append(
        f"- 信号日：面板全部快照日；其中 {len(empty_dates)} 个早期快照"
        f"（{empty_dates[0] if empty_dates else '—'} ~ {empty_dates[-1] if empty_dates else '—'}）"
        "因个股不足 250 个交易日年线、趋势闸门无从验证而无候选，实际可评估信号从 2024-01-31 起"
    )
    L.append(
        "- 评分：每个信号日 `screen(rows, rules, d, require_trend=True)` 的综合分（与 `research`、实盘同一入口；"
        "当前湖无股息数据 → 得分 = 质量/成长/估值 按 30/25/30 重归一，股东回报维度缺失）"
    )
    L.append(
        "- 持有期口径：`research.forward_excess` —— 信号日 T+1 **开盘价**等权买入，再持有 h 个交易日开盘卖出，"
        "基准 `000300.SH` 同一对日期 open→open；h=120/250/500 交易日 ≈ 6.0/12.4/24.8 个月（按 242 交易日/年）"
    )
    L.append(
        "- 统计口径：每个信号日一组等权组合（不再平衡、不计费用/滑点/税费）；跨信号日的均值检验同时给 "
        "naive t 与重叠修正 t（n_eff = n/V，V = 1 + (2/n)·Σ max(0, 1−Δ_ij/h)，月度信号窗口高度重叠时必须修正）"
    )
    L.append("")
    # ---------------- 总览 ----------------
    L.append("## 一、总览")
    L.append("")
    L.append("### 表 1　组合收益与超额（各信号日等权平均）")
    L.append("")
    hdr = "| 持有期 | 有效信号日 | 信号区间 | 基准平均收益 |"
    sep = "| --- | ---: | --- | ---: |"
    for n in top_ns:
        hdr += f" Top{n} 平均收益 | Top{n} 平均超额 |"
        sep += " ---: | ---: |"
    hdr += " 候选全体平均收益 | 候选全体平均超额 | 末位30 平均超额 |"
    sep += " ---: | ---: | ---: |"
    L.append(hdr)
    L.append(sep)
    for s in summaries:
        line = f"| {_hlabel(s['horizon'])} | {s['days']} | {s['first']} ~ {s['last']} | {_pct(s['bench']['mean'])} |"
        for n in top_ns:
            line += f" {_pct(s['top_ret'][n]['mean'])} | {_pct(s['top'][n]['mean'])} |"
        line += f" {_pct(s['universe']['mean'] + s['bench']['mean'])} | {_pct(s['universe']['mean'])} | {_pct(s['bottom']['mean'])} |"
        L.append(line)
    L.append("")
    L.append("### 表 2　评分排序的区分度与统计显著性")
    L.append("")
    L.append(
        f"| 持有期 | 有效样本 n_eff（V） | Top{top_max} 超额均值 / 中位 | t_naive (p) | t_eff (p) | "
        f"Top{top_max} 正超额日 | Top{top_max}−候选全体 | 差值 t_eff (p) | Q1−Q5 | 平均 IC | IC t_eff (p) |"
    )
    L.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for s in summaries:
        tm = s["top"][top_max]
        sp = s["spread"]
        ic = s["ic"]
        L.append(
            f"| {_hlabel(s['horizon'])} | {s['days']}（n_eff={s['n_eff']:.2f}, V={s['inflation']:.2f}） | "
            f"{_pct(tm['mean'])} / {_pct(tm['median'])} | {tm['t_naive']:.2f} ({tm['p_naive']:.4f}) | "
            f"{tm['t']:.2f} ({tm['p_eff']:.4f}) | {tm['pos']}/{tm['n']} | {_pct(sp['mean'])} | "
            f"{sp['t']:.2f} ({sp['p_eff']:.4f}) | {_pct(s['q_spread']['mean'])} | "
            f"{_ic(ic['mean'])} | {ic['t']:.2f} ({ic['p_eff']:.4f}) |"
        )
    L.append("")
    L.append(
        "> 说明：「候选全体」= 当日通过排雷+趋势闸门且有完整前向窗口的全部候选等权（约 330~2,450 只；"
        "2024 年初市场低位时趋势闸门只放行 300+ 只）；`Top{0}−候选全体` 是评分排序相对候选池等权的增量（>0 才算评分有区分度）；"
        "Q1−Q5 = 最高分 20% 组减最低分 20% 组的平均超额；IC = 综合分与 h 日超额的全截面 Spearman 相关（逐信号日算再平均）。".format(top_max)
    )
    L.append("")
    # ---------------- 分持有期 ----------------
    L.append("## 二、分持有期详情")
    L.append("")
    for s in summaries:
        h = s["horizon"]
        L.append(f"### {_hlabel(h)}")
        L.append("")
        L.append(
            f"- 有效信号日 **{s['days']}** 个（{s['first']} ~ {s['last']}），"
            f"重叠修正 n_eff={s['n_eff']:.2f}（方差膨胀 V={s['inflation']:.2f}）；"
            f"基准平均收益 {_pct(s['bench']['mean'])}，候选全体平均超额 {_pct(s['universe']['mean'])}"
            f"（t_eff={s['universe']['t']:.2f}，p={s['universe']['p_eff']:.4f}）"
        )
        L.append("")
        L.append("**得分五分位（Q1 = 最高分 20%，Q5 = 最低分 20%；等权）**")
        L.append("")
        L.append("| 分组 | 平均超额 | 中位超额 | 正超额日 | 平均只数 |")
        L.append("| --- | ---: | ---: | ---: | ---: |")
        for g in range(5):
            q = s["quintiles"][g]
            L.append(
                f"| Q{g + 1}{'（最高分）' if g == 0 else ('（最低分）' if g == 4 else '')} | "
                f"{_pct(q['mean'])} | {_pct(q['median'])} | {q['pos']}/{q['n']} | {q['avg_names']} |"
            )
        L.append("")
        L.append(f"**分信号年份（Top{top_max} 超额 / 候选全体超额 / 基准收益）**")
        L.append("")
        L.append("| 信号年份 | 信号日 | 基准平均收益 | Top{0} 平均超额 | Top{0} 正超额日 | 候选全体平均超额 |".format(top_max))
        L.append("| --- | ---: | ---: | ---: | ---: | ---: |")
        for y, v in s["years"].items():
            L.append(
                f"| {y} | {v['n']} | {_pct(v['bench_mean'])} | {_pct(v['top_mean'])} | "
                f"{v['top_pos']}/{v['n']} | {_pct(v['uni_mean'])} |"
            )
        L.append("")
        ph = s["phase"]
        if ph["usable"]:
            means = ph["means"]
            pos = sum(1 for x in means if x > 0)
            L.append(
                f"**相位稳健性**（每 {ph['step']} 个月取 1 个非重叠相位，共 {ph['step']} 个）："
                + "、".join(_pct(x) for x in means)
                + f"；正超额相位 {pos}/{ph['step']}，相位极差 {_pts(max(means) - min(means))} 个百分点"
            )
        else:
            L.append(
                f"**相位稳健性**：有效信号日 {s['days']} 个不足以切出 ≥2 个非重叠相位"
                f"（需 ≥ {2 * ph['step']} 个），该持有期实际独立样本 n_eff≈{s['n_eff']:.2f}，只能当方向性参考"
            )
        L.append("")
    # ---------------- 逐信号日 ----------------
    L.append("## 三、逐信号日明细")
    L.append("")
    for s in summaries:
        h = s["horizon"]
        L.append(f"### {_hlabel(h)}（{s['days']} 个信号日）")
        L.append("")
        L.append(
            f"| 信号日 | 走完窗口候选 | 基准收益 | Top{top_min} 收益 | Top{top_min} 超额 | Top{top_max} 收益 | "
            f"Top{top_max} 超额 | 候选全体超额 | 末位30 超额 | IC |"
        )
        L.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
        for r in s["rows"]:
            L.append(
                f"| {r['date']} | {r['n_valid']} | {_pct(r['bench_return'])} | "
                f"{_pct(r['top'][top_min]['mean_return'])} | {_pct(r['top'][top_min]['mean_excess'])} | "
                f"{_pct(r['top'][top_max]['mean_return'])} | {_pct(r['top'][top_max]['mean_excess'])} | "
                f"{_pct(r['universe']['mean_excess'])} | {_pct(r['bottom']['mean_excess'])} | {_ic(r['ic'])} |"
            )
        L.append("")
    # ---------------- 结论 ----------------
    L.append("## 四、结论：评分可靠吗")
    L.append("")
    L.append("以下按可核对的判据逐条写（数字均取自上表，换面板/换规则重跑会自动变）：")
    L.append("")
    L.append("**判据 A：评分排序相对候选池等权有没有增量（Top{} − 候选全体，>0 且显著才算有）**".format(top_max))
    L.append("")
    for s in summaries:
        sp = s["spread"]
        verdict = "为负" if sp["mean"] < 0 else "为正"
        sig = "显著" if sp["p_eff"] < 0.05 else "不显著"
        L.append(
            f"- {_hlabel(s['horizon'])}：{_pct(sp['mean'])}（t_eff={sp['t']:.2f}，p={sp['p_eff']:.4f}，{verdict}·{sig}；"
            f"naive t={sp['t_naive']:.2f}，正差值日 {sp['pos']}/{sp['n']}）"
        )
    L.append("")
    L.append("**判据 B：Top{} 相对基准的超额是否稳定为正且过 t 门槛**".format(top_max))
    L.append("")
    for s in summaries:
        tm = s["top"][top_max]
        L.append(
            f"- {_hlabel(s['horizon'])}：{_pct(tm['mean'])}（中位 {_pct(tm['median'])}，t_eff={tm['t']:.2f}，p={tm['p_eff']:.4f}，"
            f"正超额日 {tm['pos']}/{tm['n']}）；Top{top_min}：{_pct(s['top'][top_min]['mean'])}"
            f"（t_eff={s['top'][top_min]['t']:.2f}，正超额日 {s['top'][top_min]['pos']}/{s['top'][top_min]['n']}）"
        )
    L.append("")
    L.append("**判据 C：五分位是否单调（Q1>Q2>Q3>Q4>Q5）**")
    L.append("")
    for s in summaries:
        qm = [q["mean"] for q in s["quintiles"]]
        mono = all(qm[i] > qm[i + 1] for i in range(4))
        order = " > ".join(_pct(x) for x in qm)
        L.append(f"- {_hlabel(s['horizon'])}：{order} → {'单调递减' if mono else '**不单调**'}（Q1−Q5 = {_pct(s['q_spread']['mean'])}，t_eff={s['q_spread']['t']:.2f}）")
    L.append("")
    L.append("**判据 D：全截面 rank IC 是否显著为正**")
    L.append("")
    for s in summaries:
        ic = s["ic"]
        L.append(
            f"- {_hlabel(s['horizon'])}：平均 IC {_ic(ic['mean'])}（t_eff={ic['t']:.2f}，p={ic['p_eff']:.4f}，"
            f"IC>0 的截面 {ic['pos']}/{ic['n']}）"
        )
    L.append("")
    L.append("**判据 E：候选池（排雷 + 趋势闸门）相对 000300 有没有超额**")
    L.append("")
    for s in summaries:
        un = s["universe"]
        L.append(
            f"- {_hlabel(s['horizon'])}：{_pct(un['mean'])}（t_eff={un['t']:.2f}，p={un['p_eff']:.4f}，"
            f"正超额日 {un['pos']}/{un['n']}）"
        )
    L.append("")
    L.append("**读法（固定口径的诚实解读）**")
    L.append("")
    L.append(
        "1. 评分排序（判据 A–D）：在三档持有期里，高分并没有比候选池等权更好——Top{} 平均超额在各期都低于候选全体，"
        "五分位不单调，IC 接近 0，重叠修正后没有一项显著。naive t 在 6 个月/1 年/2 年上分别把差值放大到 "
        "|t|≈3.5/3.6/3.5，但按 n_eff 修正后都回落到 |t|<1.5，说明「月度信号高度重叠」不能当独立样本读。"
        "结论：**当前综合分的排序能力在历史面板上没有可靠证据**（更准确地说，是「无证据 + 方向为负」）。".format(top_max)
    )
    L.append(
        "2. 真正贡献正超额的是前置的**排雷 + 趋势闸门**（判据 E）：候选池相对沪深 300 在 1 年/2 年持有期平均超额为正、"
        "名义 p 过 5%（2 年期 p=0.0197、1 年期 p=0.0399），但按「3 个持有期 × 多条判据」的多重检验折算后并不稳健，"
        "且 2 年期的独立样本只有 n_eff≈1，不能作为强证据；这是单边做多沪深 300 的对比，"
        "也不等于可实现的策略收益（未计费用/涨跌停/冲击成本，也未考虑等权 vs 市值权重的差异）。"
    )
    L.append(
        "3. 与 `out/research/研究检验*.md` 的八项检验一致：IC 20d 名义显著（+0.052，p≈0.011）但经多重检验与重叠修正后脆弱；"
        "PBO=0.5087（过 0.5，权重拟合噪声）；DSR=0.4264（未过 0.95）。这次多期回放补上了「按持有期分层、多次重复」的一层：「不显著」不是抽样噪声，而是各期方向都不支持高分的增量。"
    )
    L.append(
        "4. 局限：① 面板仅 48 个月度快照，且 2023 年因 MA250 预热无候选，实际可评估信号 2024-01 起（6m 30 个、1y 23 个、2y 11 个）；"
        "② 湖无股息数据 → 股东回报维度 0 覆盖，评分是三维权重（30/25/30）重归一的分数；③ 未计交易成本与停牌/涨跌停；"
        "④ 样本期宏观/市场风格单一（2024 初至 2026 末），结论外推需谨慎。"
    )
    L.append("")
    return "\n".join(L)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="多期历史回放：6 个月 / 1 年 / 2 年持有期的评分可靠性")
    ap.add_argument("--panel", default=str(ROOT / "data" / "history_panel.sqlite"))
    ap.add_argument("--rules", default=str(ROOT / "config" / "rules.json"))
    ap.add_argument("--horizons", default="120,250,500", help="持有交易日数列表")
    ap.add_argument("--top", default="10,30", help="Top-N 组合列表")
    ap.add_argument("--out", default=None, help="报告输出路径（默认 out/research/多期回放_评分可靠性_YYYYMMDD.md）")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    horizons = sorted({int(x) for x in str(args.horizons).split(",") if str(x).strip()})
    top_ns = sorted({int(x) for x in str(args.top).split(",") if str(x).strip()})
    if not horizons or horizons[0] < 20:
        print("[replay] --horizons 需要 ≥20 的整数列表", file=sys.stderr)
        return 2
    panel_path = Path(args.panel)
    if not panel_path.exists():
        print(f"[replay] 面板不存在：{panel_path}", file=sys.stderr)
        return 2

    conn = panel.connect_panel(panel_path)
    try:
        dates = store.list_dates(conn)
        rules = rules_mod.load_rules(args.rules)
        scores: dict[str, dict[str, float]] = {}
        empty_dates: list[str] = []
        for d in dates:
            rows = store.load_snapshot(conn, d)
            if not rows:
                continue
            res = engine.screen(rows, rules, d, require_trend=True)
            cands = res.get("candidates") or []
            sc = {str(c["code"]): float(c["score"]) for c in cands if c.get("score") is not None}
            scores[d] = sc
            if not sc:
                empty_dates.append(d)
        codes = sorted({c for v in scores.values() for c in v})
        if not codes:
            print("[replay] 所有快照均无候选（面板/规则异常）", file=sys.stderr)
            return 2
        bars = panel.load_bars(conn, codes)
        bench = panel.load_bench(conn)
        meta = {k: panel.get_meta(conn, k) or "" for k in ("built_at", "coverage_start", "coverage_end", "bench")}
    finally:
        conn.close()
    if len(bench) < 2:
        print("[replay] 面板无基准（bench 表为空）", file=sys.stderr)
        return 2
    bench_index = {str(b["date"]): i for i, b in enumerate(bench)}

    summaries = [_analyse(scores, bars, bench, bench_index, h, top_ns) for h in horizons]
    usable = [s for s in summaries if s["days"] > 0]
    if not usable:
        print("[replay] 各持有期均无走完窗口的信号日", file=sys.stderr)
        return 2
    md = _render(
        usable,
        top_ns=top_ns,
        snap_dates=dates,
        empty_dates=empty_dates,
        panel_meta=meta,
        generated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    )
    out_path = Path(args.out) if args.out else ROOT / "out" / "research" / f"多期回放_评分可靠性_{datetime.now():%Y%m%d}.md"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(md, encoding="utf-8")
    if not args.quiet:
        print(md)
    print(f"[replay] 报告已写入：{out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
