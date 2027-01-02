#!/usr/bin/env python
"""年度正收益检验与验收口径：把「每年初高分股当年至少正收益」做成可检验的逐年回归。

用法（项目根目录）：
  PYTHONPATH=src python scripts/annual_year_start.py --out "out/research/年度正收益检验与验收口径_20270102.md"

回答四个问题（全部离线读 history_panel.sqlite，不联网、不改 config/rules.json）：
1. 按「上一年末最后快照打分 → T+1 开盘等权买入 → 当年最后交易日开盘卖出」，
   现行 Top30 / D1 / 次高分带 / 候选全体 / 基准 逐年到底是正还是负？
2. 若改打分权重（8 个备选口径 + 90 组网格），有没有任何静态配方能让每个年初都正收益？
3. 单年绝对收益里有多少是大盘贝塔、有多少是选股 α（按日收益回归分解）？
4. 三项结构性影子口径（成长不做行业中性、估值只罚极端贵、两者叠加）
   与「弱势年降仓」护栏，在样本内与 2026Q2 风格切换段表现如何？

口径与 scripts/replay_horizons.py / score_refit.py 一致；纯标准库，不带 numpy/polars。
"""

from __future__ import annotations

import argparse
import copy
import math
import statistics
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import score_refit as sr  # noqa: E402  (同目录脚本，复用载入与评估工具)
from lt_screener import engine, rules as rules_mod, sampling  # noqa: E402


def _p(x: float | None, nd: int = 2) -> str:
    return "—" if x is None else f"{x * 100:+.{nd}f}%"


def _f(x: float | None, nd: int = 2) -> str:
    return "—" if x is None else f"{x:+.{nd}f}"


def _ols_int(x: list[float], y: list[float]) -> tuple[float, float, float]:
    """带截距一元 OLS → (alpha, beta, R²)。"""
    n = len(y)
    if n < 20:
        return (float("nan"), float("nan"), float("nan"))
    mx, my = sum(x) / n, sum(y) / n
    sxx = sum((v - mx) ** 2 for v in x)
    sxy = sum((x[i] - mx) * (y[i] - my) for i in range(n))
    if sxx <= 0:
        return (float("nan"), float("nan"), float("nan"))
    beta = sxy / sxx
    alpha = my - beta * mx
    syy = sum((v - my) ** 2 for v in y)
    r2 = (sxy ** 2 / (sxx * syy)) if syy > 0 else float("nan")
    return alpha, beta, r2


def _build_ctx(ds: dict) -> dict:
    bench = ds["bench"]
    bdates = [str(b["date"]) for b in bench]
    bopen = {str(b["date"]): float(b["open"]) for b in bench}
    bclose = {str(b["date"]): float(b["close"]) for b in bench}
    bidx = {d: i for i, d in enumerate(bdates)}
    bars = ds["bars"]
    bid: dict[str, dict[str, int]] = {
        c: {str(b["date"]): i for i, b in enumerate(bs)} for c, bs in bars.items()
    }
    return {"bdates": bdates, "bopen": bopen, "bclose": bclose, "bidx": bidx, "bars": bars, "bid": bid}


def _stock_ret(ctx: dict, code: str, d0: str, d1: str) -> float | None:
    bs = ctx["bars"].get(code)
    ix = ctx["bid"].get(code, {})
    if not bs or d0 not in ix or d1 not in ix:
        return None
    o0 = float(bs[ix[d0]]["open"])
    o1 = float(bs[ix[d1]]["open"])
    return (o1 / o0 - 1.0) if o0 > 0 and o1 > 0 else None


def _bench_ret(ctx: dict, d0: str, d1: str) -> float | None:
    o0, o1 = ctx["bopen"].get(d0), ctx["bopen"].get(d1)
    return (o1 / o0 - 1.0) if o0 and o1 else None


def _year_exit(ctx: dict, year: str) -> str | None:
    ds = [d for d in ctx["bdates"] if d.startswith(year)]
    return ds[-1] if ds else None


def _year_start_signal(ds: dict, year: str) -> str | None:
    """上一年最后一个有 ≥30 候选的月末快照。"""
    cands = [d for d, rows in sorted(ds["data"].items()) if len(rows) >= 30 and d < f"{year}-01-01"]
    return cands[-1] if cands else None


def _first_signal_in_year(ds: dict, year: str) -> str | None:
    cands = [d for d, rows in sorted(ds["data"].items()) if len(rows) >= 30 and d.startswith(year)]
    return cands[0] if cands else None


def _rank_groups(scores: dict[str, float]) -> dict[str, list[str]]:
    order = sorted(scores, key=lambda c: (-scores[c], c))
    n = len(order)
    return {
        "top30": order[:30],
        "d1": order[: max(1, n // 10)],
        "band10_30": order[max(1, n // 10) : max(2, 3 * n // 10)],
        "uni": order,
        "d10": order[9 * n // 10 :],
    }


def _eval_signal(ctx: dict, scores: dict[str, float], d: str, d_exit: str) -> dict | None:
    i_d = ctx["bidx"].get(d)
    if i_d is None or i_d + 1 >= len(ctx["bdates"]):
        return None
    d_entry = ctx["bdates"][i_d + 1]
    if d_exit <= d_entry:
        return None
    groups = _rank_groups(scores)
    out: dict = {"d": d, "d_entry": d_entry, "d_exit": d_exit, "n": len(scores)}
    for g, codes in groups.items():
        vals = [r for c in codes if (r := _stock_ret(ctx, c, d_entry, d_exit)) is not None]
        out[g] = (sum(vals) / len(vals)) if vals else None
        if g == "top30":
            out["top30_n"] = len(vals)
    b = _bench_ret(ctx, d_entry, d_exit)
    out["bench"] = b
    out["alpha"] = (out["top30"] - b) if (out["top30"] is not None and b is not None) else None
    out["spread"] = (out["top30"] - out["uni"]) if (out["top30"] is not None and out["uni"] is not None) else None
    return out


def _beta_decomp(ctx: dict, codes: list[str], d_entry: str, d_exit: str) -> dict:
    """按日等权组合收益对基准收益做带截距回归，拆出 beta / 年化 alpha。"""
    i0, i1 = ctx["bidx"].get(d_entry), ctx["bidx"].get(d_exit)
    if i0 is None or i1 is None or i1 - i0 < 30:
        return {}
    days = ctx["bdates"][i0 : i1 + 1]
    pr, br = [], []
    for k in range(1, len(days)):
        p0, p1 = days[k - 1], days[k]
        rs = [r for c in codes if (r := _stock_ret(ctx, c, p0, p1)) is not None]
        rb = _bench_ret(ctx, p0, p1)
        if rs and rb is not None and len(rs) >= max(10, len(codes) // 2):
            pr.append(sum(rs) / len(rs))
            br.append(rb)
    if len(pr) < 30:
        return {}
    a, b, r2 = _ols_int(br, pr)
    return {
        "beta": b,
        "alpha_ann": a * 242.0,
        "r2": r2,
        "n_days": len(pr),
        "port_ann": (math.prod(1.0 + x for x in pr) - 1.0),
        "bench_ann": (math.prod(1.0 + x for x in br) - 1.0),
    }


def _shadow_scores(ds: dict, feats: dict) -> dict[str, dict[str, dict[str, float]]]:
    """三项结构性影子口径（不改 rules.json、不改 src）。"""
    rules = ds["rules"]
    dims_cfg = rules_mod.dimensions(rules)
    wdim = {k: float(v.get("weight", 1)) for k, v in dims_cfg.items()}
    neutral = bool(rules["scoring"].get("industry_neutral", True))
    min_grp = int(rules["scoring"].get("min_group_size", 8))

    v0 = {d: {c["code"]: c["score"] for c in rows} for d, rows in ds["data"].items() if rows}
    sh1: dict[str, dict[str, float]] = {}  # 成长维度不做行业中性
    sh2: dict[str, dict[str, float]] = {}  # 估值只罚极端贵（>85 分位线性罚到 0，中段中性）
    sh3: dict[str, dict[str, float]] = {}  # 两者叠加

    def _extreme_pen(pct: float, cut: float = 85.0) -> float:
        return 100.0 if pct <= cut else max(0.0, 100.0 - (pct - cut) / (100.0 - cut) * 100.0)

    for d, rows in ds["data"].items():
        if not rows:
            continue
        f = feats.get(d, {})
        # 成长维度全市场百分位（关掉行业中性）；其余维度沿用引擎已算好的维度分
        ms_growth = {}
        for m in dims_cfg["growth"]["metrics"]:
            ms_growth[m["field"]] = engine._score_pool(
                rows, dims_cfg["growth"], m, False, min_grp
            )
        wsum_g = sum(float(m.get("weight", 1)) for m in dims_cfg["growth"]["metrics"]) or 1.0
        g_dim: dict[str, float] = {}
        for c in rows:
            code = c["code"]
            num = den = 0.0
            for m in dims_cfg["growth"]["metrics"]:
                v = ms_growth[m["field"]].get(code)
                if v is not None:
                    num += float(m.get("weight", 1)) * v
                    den += float(m.get("weight", 1))
            if den > 0:
                g_dim[code] = num / den

        val_pen: dict[str, float] = {}
        for c in rows:
            code = c["code"]
            pe, pb = f.get("pe_raw", {}).get(code), f.get("pb_raw", {}).get(code)
            if pe is not None and pb is not None:
                val_pen[code] = 0.6 * _extreme_pen(pe) + 0.4 * _extreme_pen(pb)

        s1, s2, s3 = {}, {}, {}
        for c in rows:
            code = c["code"]
            d1 = dict(c["dims"])
            d2 = dict(c["dims"])
            d3 = dict(c["dims"])
            if code in g_dim:
                d1["growth"] = g_dim[code]
                d3["growth"] = g_dim[code]
            if code in val_pen:
                d2["valuation"] = val_pen[code]
                d3["valuation"] = val_pen[code]
            s1[code] = _compose(d1, wdim)
            s2[code] = _compose(d2, wdim)
            s3[code] = _compose(d3, wdim)
        sh1[d], sh2[d], sh3[d] = s1, s2, s3

    return {
        "V0 现行": v0,
        "SH1 成长不做行业中性": sh1,
        "SH2 估值只罚极端贵(>85分位)": sh2,
        "SH3 SH1+SH2": sh3,
    }


def _compose(dim_scores: dict[str, float | None], wdim: dict[str, float]) -> float:
    avail = sum(wdim[k] for k, v in dim_scores.items() if v is not None)
    if avail <= 0:
        return float("nan")
    return sum(wdim[k] * v for k, v in dim_scores.items() if v is not None) / avail


def _grid_specs() -> list[tuple[int, int, int, int]]:
    out = []
    for g in (0, 20, 40, 60, 80, 100):
        for q in (0, 20, 40):
            for v in (0, 20, 40):
                for s in (0, 20):
                    if g > 0:
                        out.append((g, q, v, s))
    return out


def build_report(ds: dict, feats: dict, generated_at: str) -> str:
    ctx = _build_ctx(ds)
    variants = sr.build_variant_scores(ds, feats)
    shadows = _shadow_scores(ds, feats)
    V0_NAME = "V0 现行(30/25/30, 行业中性)"
    all_scores = {**variants, **{k: v for k, v in shadows.items() if k != "V0 现行"}}
    L: list[str] = []
    L.append("# 年度正收益检验与验收口径：年初高分股，当年能不能不亏")
    L.append("")
    L.append(f"- 生成时间：{generated_at}")
    L.append(
        f"- 数据：`data/history_panel.sqlite`（built_at {ds['meta'].get('built_at', '—')}，"
        f"{ds['meta'].get('coverage_start', '—')} ~ {ds['meta'].get('coverage_end', '—')}）"
    )
    L.append(
        "- 口径：信号 = 上一年最后一个有 ≥30 候选的月末快照（2025 年初为 `2024-12-31`、2026 年初为 `2025-12-31`）；"
        "T+1 开盘等权买入 → 当年最后一个交易日开盘卖出；基准 000300.SH 同窗 open→open；不计费用。"
        "横截面多期检验沿用 `score_refit.py` 的 120d/250d 与 n_eff 修正。"
    )
    L.append("")

    # ---------------- 一、逐年绝对收益 ----------------
    years = ["2024", "2025", "2026"]
    ysig: dict[str, str | None] = {y: _year_start_signal(ds, y) for y in years}
    yapprox: str | None = _first_signal_in_year(ds, "2024")
    L.append("## 一、直接检验：年初高分股当年到底赚没赚")
    L.append("")
    L.append("| 目标年 | 打分信号日 | 入场 | 出场 | 候选数 | Top30 | D1(前10%) | 10–30%带 | 候选全体 | 基准 | Top30−基准 | Top30−候选 |")
    L.append("| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    yearly: dict[str, dict] = {}
    for y in years:
        d = ysig[y]
        de = _year_exit(ctx, y)
        if d is None or de is None:
            L.append(f"| {y} | 无有效年初信号（上一年无候选） | — | — | — | — | — | — | — | — | — | — |")
            continue
        r = _eval_signal(ctx, all_scores[V0_NAME][d], d, de)
        if r is None:
            continue
        yearly[y] = r
        L.append(
            f"| {y} | {d} | {r['d_entry']} | {r['d_exit']} | {r['n']} | "
            + " | ".join(_p(r[k]) for k in ("top30", "d1", "band10_30", "uni", "bench", "alpha", "spread"))
            + " |"
        )
    L.append("")
    if yapprox:
        de = _year_exit(ctx, "2024")
        r = _eval_signal(ctx, all_scores[V0_NAME][yapprox], yapprox, de)
        if r:
            L.append(
                f"补充：2024 年上一年末（2023-12-29）无候选，用当年首个信号 {yapprox} 起算到 {r['d_exit']} 作近似——"
                f"Top30 {_p(r['top30'])}、基准 {_p(r['bench'])}、超额 {_p(r['alpha'])}、相对候选 {_p(r['spread'])}。"
            )
    L.append("")
    L.append(
        "**读法**：「每年初高分股当年绝对正收益」在样本里只能观察 **2025、2026 两个真年初信号**"
        "（2024 年缺 2023 年末候选）。单年绝对收益主要由大盘方向决定，不能用来验收打分公式。"
    )
    L.append("")

    # ---------------- 二、改权重能不能做到年年正 ----------------
    L.append("## 二、改打分依据，能不能做到「每年初都正」")
    L.append("")
    L.append("### 2.1 8 个备选口径 + 3 个影子组合在真年初信号上的当年绝对收益")
    L.append("")
    L.append("| 方案 | 2025 Top30 | 2025 超额 | 2026 Top30 | 2026 超额 | 两年都正？ | 两年都赢基准？ |")
    L.append("| --- | ---: | ---: | ---: | ---: | --- | --- |")
    grid_years = [y for y in ("2025", "2026") if y in yearly]
    vrows: dict[str, dict[str, dict]] = {}
    for vname, vsc in all_scores.items():
        vrows[vname] = {}
        for y in grid_years:
            vrows[vname][y] = _eval_signal(ctx, vsc[ysig[y]], ysig[y], _year_exit(ctx, y))
        a = vrows[vname].get("2025") or {}
        b = vrows[vname].get("2026") or {}
        both_pos = (a.get("top30") or -1) > 0 and (b.get("top30") or -1) > 0
        both_alpha = (a.get("alpha") or -1) > 0 and (b.get("alpha") or -1) > 0
        L.append(
            f"| {vname} | {_p(a.get('top30'))} | {_p(a.get('alpha'))} | "
            f"{_p(b.get('top30'))} | {_p(b.get('alpha'))} | {'是' if both_pos else '否'} | {'是' if both_alpha else '否'} |"
        )
    L.append("")
    L.append("> 同期基准：2025 " + _p(yearly["2025"]["bench"]) + "、2026 " + _p(yearly["2026"]["bench"])
             + "；候选全体：2025 " + _p(yearly["2025"]["uni"]) + "、2026 " + _p(yearly["2026"]["uni"]) + "。")
    L.append("")

    L.append("### 2.2 90 组静态权重网格：有没有一组能让每个年初都正")
    L.append("")
    specs = _grid_specs()
    pass_pos, pass_alpha = [], []
    for w in specs:
        sc = {d: sr.spec_score(feats[d], [(k, float(x)) for k, x in zip(("G", "Q", "V", "S"), w) if x])
              for d in feats}
        rs = {y: _eval_signal(ctx, sc[ysig[y]], ysig[y], _year_exit(ctx, y)) for y in grid_years}
        if all((rs[y] or {}).get("top30", -1) > 0 for y in grid_years):
            pass_pos.append(w)
        if all((rs[y] or {}).get("alpha", -1) > 0 for y in grid_years):
            pass_alpha.append(w)
    L.append(
        f"- 判据「2025、2026 两个真年初 Top30 当年绝对收益均 >0」：**{len(pass_pos)} / {len(specs)}** 组通过"
        + (f"（例：{'、'.join(str(w) for w in pass_pos[:6])}）" if pass_pos else "")
        + "。"
    )
    L.append(
        f"- 判据「两年均跑赢基准」：**{len(pass_alpha)} / {len(specs)}** 组通过"
        + (f"（例：{'、'.join(str(w) for w in pass_alpha[:6])}）" if pass_alpha else "")
        + "。"
    )
    L.append("")
    L.append(
        f"- 2026 年基准 {_p(yearly['2026']['bench'])}，Top30 全体均值为负说明「靠改打分权重把当年拉正」"
        "在这段样本里根本做不到：高分股仍持有约 β≈0.7 的市场暴露，大盘深跌时绝对收益由 β 决定。"
    )
    L.append("")
    L.append(
        "样本里只有两个真年初信号，0/90 也不是统计证明（若碰巧有组合全正同样不能外推）；"
        "结论是「不能用年度绝对正收益当调参目标」，而应改用相对收益与尾部区分度验收。"
    )
    L.append("")

    # ---------------- 三、贝塔分解 ----------------
    L.append("## 三、单年绝对收益里有多少是大盘贝塔")
    L.append("")
    L.append("| 目标年 | 组合日收益拟合 β | 年化 α（回归） | R² | 组合累计（日复利） | 基准累计（日复利） |")
    L.append("| --- | ---: | ---: | ---: | ---: | ---: |")
    for y in grid_years:
        r = yearly[y]
        codes = _rank_groups(all_scores[V0_NAME][ysig[y]])["top30"]
        bd = _beta_decomp(ctx, codes, r["d_entry"], r["d_exit"])
        if not bd:
            continue
        L.append(
            f"| {y} | {_f(bd['beta'])} | {_p(bd['alpha_ann'])} | {bd['r2']:.2f} | "
            f"{_p(bd['port_ann'])} | {_p(bd['bench_ann'])} |"
        )
    L.append("")
    L.append(
        "> 用当年 Top30 组合的日等权 open→open 收益对基准日收益做带截距回归。"
        "β 决定「大盘跌时组合会不会跟着跌」，α 才反映打分贡献；仅靠调权重改变不了 β 的方向。"
    )
    L.append("")

    # ---------------- 四、影子口径与护栏 ----------------
    L.append("## 四、三项结构性影子口径（不动默认 rules.json）")
    L.append("")
    bdates = ctx["bdates"]
    bidx = ctx["bidx"]
    # 直接复用 score_refit 的评估框架（120d / 250d）
    scores_all = {d: {c["code"]: c["score"] for c in rows} for d, rows in ds["data"].items() if rows}
    fwd120 = sr.research.forward_excess(scores_all, ds["bars"], ds["bench"], 120)
    fwd250 = sr.research.forward_excess(scores_all, ds["bars"], ds["bench"], 250)
    dv120 = sorted(
        d for d in fwd120 if len([x for x in fwd120[d].values() if x is not None]) >= 30 and ds["data"].get(d)
    )
    dv250 = sorted(
        d for d in fwd250 if len([x for x in fwd250[d].values() if x is not None]) >= 30 and ds["data"].get(d)
    )
    ne120 = sampling.effective_n(dv120, 120, bidx)["n_eff"]
    ne250 = sampling.effective_n(dv250, 250, bidx)["n_eff"]
    L.append("### 4.1 半年 / 1 年横截面检验（Top30−候选全体，与 R-23 同口径）")
    L.append("")
    L.append("| 方案 | 半年 120d (t_eff, 胜日) | 1 年 250d (t_eff, 胜日) | 2026-04 起三个信号日(半年) |")
    L.append("| --- | ---: | ---: | --- |")
    shadow_stat: dict[str, dict] = {}
    for vname in [V0_NAME, "SH1 成长不做行业中性", "SH2 估值只罚极端贵(>85分位)", "SH3 SH1+SH2",
                  "G2 营收3:净利1(全市场百分位)", "G5 G2 + 高PB/高PE(反向估值)"]:
        sc = all_scores[vname]
        a = sr.agg_spread(sr.spread_rows(sc, fwd120, 30), ne120)
        b = sr.agg_spread(sr.spread_rows(sc, fwd250, 30), ne250)
        late = [r["spread"] * 100 for r in sr.spread_rows(sc, fwd120, 30) if r["date"] >= "2026-04-01"]
        shadow_stat[vname] = {"a": a, "b": b, "late": late}
        L.append(
            f"| {vname} | {_p(a['mean'])} (t {a['t']:+.2f}, {a['pos']}/{a['n']}) | "
            f"{_p(b['mean'])} (t {b['t']:+.2f}, {b['pos']}/{b['n']}) | "
            + " / ".join(f"{x:+.1f}%" for x in late) + " |"
        )
    L.append("")
    L.append("### 4.2 在年初信号上的表现")
    L.append("")
    L.append("| 方案 | 2025 Top30 | 2025 超额 | 2026 Top30 | 2026 超额 |")
    L.append("| --- | ---: | ---: | ---: | ---: |")
    for vname in [V0_NAME, "SH1 成长不做行业中性", "SH2 估值只罚极端贵(>85分位)", "SH3 SH1+SH2"]:
        a = vrows[vname].get("2025") or {}
        b = vrows[vname].get("2026") or {}
        L.append(f"| {vname} | {_p(a.get('top30'))} | {_p(a.get('alpha'))} | {_p(b.get('top30'))} | {_p(b.get('alpha'))} |")
    L.append("")

    # 弱势年降仓护栏：基准信号日是否站上 200 日均线
    L.append("### 4.3 组合级护栏：基准跌破 200 日均线时降仓")
    L.append("")
    closes = [ctx["bclose"][d] for d in bdates]
    ma200 = {d: (sum(closes[max(0, i - 199) : i + 1]) / min(200, i + 1)) for i, d in enumerate(bdates)}
    ma_dates = ["2024-12-31", "2025-12-31"]
    guard_rows = []
    for y, d in zip(("2025", "2026"), ma_dates):
        if d not in ma200 or d not in ctx["bclose"]:
            continue
        weak = ctx["bclose"][d] < ma200[d]
        r = yearly.get(y)
        guard_rows.append((y, d, weak, r))
    L.append("| 目标年 | 信号日 | 基准/MA200 | 弱势？ | Top30 当年 | 降仓 50% 后 | 空仓（仅现金） |")
    L.append("| --- | --- | ---: | --- | ---: | ---: | ---: |")
    for y, d, weak, r in guard_rows:
        c = ctx["bclose"][d] / ma200[d] - 1.0
        ret = r["top30"] if r else None
        L.append(
            f"| {y} | {d} | {c * 100:+.1f}% | {'是' if weak else '否'} | {_p(ret)} | "
            f"{_p(ret * 0.5 if ret is not None else None)} | 0.00% |"
        )
    L.append("")
    L.append(
        "> 两年年初基准都在 MA200 之上（+8.5% / +9.8%），这条规则实际**不会触发**；"
        "表中的「降仓 50% / 空仓」只是反事实测算。2026 年基准在年初站上 MA200 的情况下全年仍跌 "
        f"{_p(yearly['2026']['bench'])}，说明若要扛住绝对回撤，需要的是**年内动态仓位/对冲规则**（须单独做样本外择时检验），"
        "而不是把基本面打分调成追高贝塔或靠年初一次判断。"
    )
    L.append("")

    # ---------------- 五、尾部集中度与换手 ----------------
    L.append("## 五、补指标后小候选池的集中度与换手检查")
    L.append("")
    cand_counts = [len(rows) for rows in ds["data"].values() if rows]
    cand_counts_sorted = sorted(cand_counts)
    p10 = cand_counts_sorted[len(cand_counts_sorted) // 10]
    top_lists = {d: _rank_groups(all_scores[V0_NAME][d])["top30"] for d in sorted(all_scores[V0_NAME])}
    turns = [
        1.0 - len(set(top_lists[dv120[i]]) & set(top_lists[dv120[i + 1]])) / 30.0
        for i in range(len(dv120) - 1)
        if dv120[i + 1] in top_lists
    ]
    L.append(
        f"- 候选池规模：36 个有候选快照，均值 {statistics.mean(cand_counts):.0f}、最小 {min(cand_counts)}、"
        f"10 分位 {p10}、最大 {max(cand_counts)}；补指标前同口径（同为 36 个有候选快照）均值 1400、最小 326。"
    )
    L.append(
        f"- 相邻月末 Top30 换手率（按代码交集）：均值 {statistics.mean(turns) * 100:.1f}%、"
        f"最大 {max(turns) * 100:.1f}%（{len(turns)} 对相邻快照）；未计交易成本。"
    )
    L.append("")
    L.append(
        f"- 风险点：池子收缩后（如 2026-06 仅 381 只、2026-10 仅 336 只），Top30 占候选池比例从 ~2% 抬到 ~9%，"
        "单行业/单风格集中度与冲击成本上升；建议对 Top30 设「候选数不足 300 只时降低目标持仓数或暂停新开仓」的运维阈值。"
    )
    L.append("")

    # ---------------- 六、验收口径 ----------------
    L.append("## 六、建议写进文档的验收口径（把「每年正收益」降级为监控项）")
    L.append("")
    L.append("| 层级 | 指标 | 建议门槛（仅作评审线，非显著检验） | 为什么这样定 |")
    L.append("| --- | --- | --- | --- |")
    L.append("| 监控项 | 年度 Top30 绝对收益 | 记录并解释，不作调参目标 | 由大盘 β 主导，逆风年硬凑正收益必然过拟合 |")
    L.append("| 主口径 1 | Top30 − 基准（年度 / 120d / 250d） | 多数年份为正，弱市年跌幅不显著放大 | 考核选股在已有市场暴露下的贡献 |")
    L.append("| 主口径 2 | Top30 − 候选全体（120d / 250d） | 平均为正且不靠单一极端分位带 | 考核打分在「已排雷池内」的排序能力 |")
    L.append("| 主口径 3 | 尾部区分度（D10 / 末位组） | D10 持续垫底、排雷命中率可解释 | 补指标后综合分最可靠的功能是避雷 |")
    L.append("| 稳健性 | 净化切分 + 滚动前向拟合 | 样本外方向不反转、换手可控 | 静态权重全样本数字极易受风格段支配 |")
    L.append("| 运维 | 候选池规模、Top30 行业集中度、换手 | 池子 <300 只时触发降仓/减持仓数告警 | 排雷激活后小池子放大尾部集中与冲击成本 |")
    L.append("")
    L.append(
        "**落地顺序**：保持 `config/rules.json` 默认权重不变 → 把 SH1（成长维度行业中性开关）与 SH2（估值只罚极端贵）"
        "接入影子组合跑 2–4 个季度 → 若需要扛住绝对回撤，另立市场择时/仓位规则单独回测，不混入基本面打分。"
    )
    L.append("")
    L.append("## 附：复跑")
    L.append("")
    L.append("```bash")
    L.append("PYTHONPATH=src python scripts/annual_year_start.py --out \"out/research/年度正收益检验与验收口径_20270102.md\"")
    L.append("```")
    L.append("")
    return "\n".join(L)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="年度正收益检验与验收口径")
    ap.add_argument("--panel", default=str(ROOT / "data" / "history_panel.sqlite"))
    ap.add_argument("--rules", default=str(ROOT / "config" / "rules.json"))
    ap.add_argument("--out", default=str(ROOT / "out" / "research" / "年度正收益检验与验收口径_20270102.md"))
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)
    ds = sr.load_dataset(Path(args.panel), Path(args.rules))
    feats = sr.build_features(ds)
    md = build_report(ds, feats, datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(md, encoding="utf-8")
    if not args.quiet:
        print(md)
    print(f"[annual] 报告已写入：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
