#!/usr/bin/env python
"""评分归因与重构实验：从回放结果反推打分逻辑的问题，并检验「按数据重拟合」能否改善。

用法（项目根目录）：
  PYTHONPATH=src python scripts/score_refit.py --horizons 120,250,500 --top 30

做四件事（全部离线读 history_panel.sqlite，不联网）：
1. 归因诊断：每个原始指标 / 维度分 / 综合分的 rank IC、十分位形状，综合分十分位的
   画像与行业构成，以及维度分的 Fama-MacBeth 截面回归（反推「数据眼里的权重」）；
2. 重构实验：若干备选打分口径（成长全市场百分位、成长+质量/估值/小市值/反向估值…）
   在 6 个月 / 1 年 / 2 年持有期上的 Top30−候选全体、IC、分年份表现；
3. 过拟合检验：净化训练/测试切分、滚动前向 FM 拟合、90 组权重网格的跨年份稳健性；
4. 写报告 out/research/评分归因与重构_YYYYMMDD.md，并打印摘要。

口径与 scripts/replay_horizons.py 完全一致：信号日为面板月度快照，T+1 开盘等权买入、
再持有 h 个交易日开盘卖出（基准 000300.SH 同区间 open→open），t 检验按重叠模型
n_eff 修正（sampling.effective_n）。纯标准库，不带 numpy/polars。
"""

from __future__ import annotations

import argparse
import math
import statistics
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from lt_screener import engine, panel, research, rules as rules_mod, sampling, store  # noqa: E402

RAW_METRICS = (
    "roe", "gross_margin", "net_margin", "ocf_to_netprofit", "debt_ratio",
    "revenue_yoy", "profit_yoy", "pe_ttm", "pb", "dividend_yield",
    "market_cap", "close_to_ma250",
)
FEATS = ("revenue_yoy", "profit_yoy", "roe", "gross_margin", "pe_ttm", "pb", "market_cap")
H_LABEL = {120: "半年 120d", 250: "1 年 250d", 500: "2 年 500d"}
DIMS = ("quality", "growth", "valuation", "shareholder")
DIM_LABEL = {"quality": "质量", "growth": "成长", "valuation": "估值", "shareholder": "股东回报"}


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------
def pct_map(items: list[tuple[str, float]]) -> dict[str, float]:
    """百分位（0-100，中位秩处理并列）。"""
    s = sorted(items, key=lambda t: (t[1], t[0]))
    n = len(s)
    out: dict[str, float] = {}
    i = 0
    while i < n:
        j = i
        while j + 1 < n and s[j + 1][1] == s[i][1]:
            j += 1
        p = ((i + j) / 2.0 + 0.5) / n * 100.0
        for k in range(i, j + 1):
            out[s[k][0]] = p
        i = j + 1
    return out


def pct(x: float | None, signed: bool = True) -> str:
    if x is None:
        return "—"
    return f"{x * 100.0:+.2f}%" if signed else f"{x * 100.0:.2f}%"


def ppt(x: float | None) -> str:
    return "—" if x is None else f"{x * 100.0:+.2f}"


def fmt(x: float | None, nd: int = 2) -> str:
    return "—" if x is None else f"{x:+.{nd}f}"


def mean(xs: list[float]) -> float:
    return sum(xs) / len(xs)


def ols(xcols: list[list[float]], y: list[float]) -> list[float]:
    """无截距最小二乘（正规方程 + 高斯消元）。xcols[k][i] 为第 k 个特征第 i 个样本。"""
    k = len(xcols)
    n = len(y)
    a = [[0.0] * (k + 1) for _ in range(k)]
    for r in range(k):
        xr = xcols[r]
        for c in range(r, k):
            xc = xcols[c]
            s = sum(xr[i] * xc[i] for i in range(n))
            a[r][c] = s
            a[c][r] = s
        a[r][k] = sum(xr[i] * y[i] for i in range(n))
    for col in range(k):
        piv = max(range(col, k), key=lambda r: abs(a[r][col]))
        if abs(a[piv][col]) < 1e-12:
            continue
        a[col], a[piv] = a[piv], a[col]
        pv = a[col][col]
        for j in range(col, k + 1):
            a[col][j] /= pv
        for r in range(k):
            if r == col:
                continue
            f = a[r][col]
            if f:
                for j in range(col, k + 1):
                    a[r][j] -= f * a[col][j]
    return [a[i][k] for i in range(k)]


def corr(a: list[float], b: list[float]) -> float:
    n = len(a)
    ma, mb = sum(a) / n, sum(b) / n
    va = sum((x - ma) ** 2 for x in a)
    vb = sum((x - mb) ** 2 for x in b)
    if va <= 0 or vb <= 0:
        return 0.0
    return sum((a[i] - ma) * (b[i] - mb) for i in range(n)) / math.sqrt(va * vb)


# ---------------------------------------------------------------------------
# 载入 + 特征
# ---------------------------------------------------------------------------
def load_dataset(panel_path: Path, rules_path: Path) -> dict:
    conn = panel.connect_panel(panel_path)
    try:
        dates = store.list_dates(conn)
        rules = rules_mod.load_rules(rules_path)
        cov: Counter[str] = Counter()
        total_rows = 0
        data: dict[str, list[dict]] = {}
        for d in dates:
            rows = store.load_snapshot(conn, d)
            if not rows:
                continue
            total_rows += len(rows)
            for r in rows:
                m = r.get("metrics") or {}
                for k in RAW_METRICS:
                    if m.get(k) is not None:
                        cov[k] += 1
            res = engine.screen(rows, rules, d, require_trend=True)
            cands = []
            for c in res.get("candidates") or []:
                if c.get("score") is None:
                    continue
                m = c.get("metrics") or {}
                cands.append(
                    {
                        "code": str(c["code"]),
                        "name": c.get("name"),
                        "industry": c.get("industry") or "",
                        "score": float(c["score"]),
                        "dims": {k: c["dimensions"].get(k) for k in DIMS},
                        "metrics": {k: m.get(k) for k in RAW_METRICS},
                    }
                )
            data[d] = cands
        codes = sorted({c["code"] for v in data.values() for c in v})
        bars = panel.load_bars(conn, codes)
        bench = panel.load_bench(conn)
        meta = {
            k: panel.get_meta(conn, k) or ""
            for k in ("built_at", "coverage_start", "coverage_end", "bench", "dividend_coverage")
        }
    finally:
        conn.close()
    return {
        "dates": dates,
        "rules": rules,
        "data": data,
        "cov": cov,
        "total_rows": total_rows,
        "bars": bars,
        "bench": bench,
        "meta": meta,
    }


def build_features(ds: dict) -> dict[str, dict[str, dict[str, float]]]:
    """每个信号日的全市场百分位特征（不做行业中性）。"""
    feats: dict[str, dict[str, dict[str, float]]] = {}
    for d, rows in ds["data"].items():
        if not rows:
            continue
        pm: dict[str, dict[str, float]] = {}
        for k in FEATS:
            pm[k] = pct_map([(c["code"], float(c["metrics"][k])) for c in rows if c["metrics"].get(k) is not None])
        f: dict[str, dict[str, float]] = {
            "rev": dict(pm["revenue_yoy"]),
            "prof": dict(pm["profit_yoy"]),
            "roe": dict(pm["roe"]),
            "gm": dict(pm["gross_margin"]),
            "pe_raw": dict(pm["pe_ttm"]),
            "pb_raw": dict(pm["pb"]),
            "cheap_pe": {c: 100.0 - v for c, v in pm["pe_ttm"].items()},
            "cheap_pb": {c: 100.0 - v for c, v in pm["pb"].items()},
            "small": {c: 100.0 - v for c, v in pm["market_cap"].items()},
        }
        # 组合特征：G=营收3:净利1；Q=ROE 60% + 毛利率 40%；V=低PE 60% + 低PB 40%
        g: dict[str, float] = {}
        for c in rows:
            code = c["code"]
            r = f["rev"].get(code)
            p = f["prof"].get(code)
            if r is not None or p is not None:
                rv = r if r is not None else p
                pv = p if p is not None else r
                g[code] = (3.0 * rv + pv) / 4.0
        f["G"] = g
        q: dict[str, float] = {}
        v_: dict[str, float] = {}
        for c in rows:
            code = c["code"]
            a, b = f["roe"].get(code), f["gm"].get(code)
            if a is not None and b is not None:
                q[code] = 0.6 * a + 0.4 * b
            a, b = f["cheap_pe"].get(code), f["cheap_pb"].get(code)
            if a is not None and b is not None:
                v_[code] = 0.6 * a + 0.4 * b
        f["Q"] = q
        f["V"] = v_
        f["S"] = f["small"]
        feats[d] = f
    return feats


def spec_score(f: dict[str, dict[str, float]], spec: list[tuple[str, float]]) -> dict[str, float]:
    keys: set[str] = set()
    for k, _ in spec:
        keys |= set(f.get(k, {}))
    out: dict[str, float] = {}
    for code in keys:
        num = den = 0.0
        for k, w in spec:
            v = f.get(k, {}).get(code)
            if v is None:
                continue
            num += w * v
            den += w
        if den > 0:
            out[code] = num / den
    return out


def build_variant_scores(ds: dict, feats: dict) -> dict[str, dict[str, dict[str, float]]]:
    """备选打分配方（名称 → {日期: {code: score}}）。"""
    specs: dict[str, list[tuple[str, float]]] = {
        "G1 营收增速单指标(全市场百分位)": [("rev", 1.0)],
        "G2 营收3:净利1(全市场百分位)": [("rev", 3.0), ("prof", 1.0)],
        "G3 G2 70% + 小市值 30%": [("G", 70.0), ("S", 30.0)],
        "G4 G2 60% + 质量(ROE+毛利) 40%": [("G", 60.0), ("Q", 40.0)],
        "G5 G2 + 高PB/高PE(反向估值)": [("rev", 3.0), ("prof", 1.0), ("pb_raw", 3.0), ("pe_raw", 3.0)],
        "G6 成长60+质量20+估值20(全市场)": [("G", 60.0), ("Q", 20.0), ("V", 20.0)],
        "G7 成长80+质量20(全市场)": [("G", 80.0), ("Q", 20.0)],
    }
    out: dict[str, dict[str, dict[str, float]]] = {
        "V0 现行(30/25/30, 行业中性)": {d: {c["code"]: c["score"] for c in rows} for d, rows in ds["data"].items() if rows}
    }
    for name, spec in specs.items():
        out[name] = {d: spec_score(feats[d], spec) for d in feats}
    return out


# ---------------------------------------------------------------------------
# 评估
# ---------------------------------------------------------------------------
def spread_rows(scores_by_date: dict[str, dict[str, float]], fwd: dict[str, dict[str, float]], top_n: int = 30) -> list[dict]:
    """逐信号日：Top-N 相对候选池等权的超额、IC、五分位。"""
    rows: list[dict] = []
    for d in sorted(fwd):
        sc = scores_by_date.get(d) or {}
        fw = {c: float(x) for c, x in fwd[d].items() if x is not None and c in sc}
        if len(fw) < max(top_n, 30):
            continue
        common = sorted(fw, key=lambda c: (-sc[c], c))
        n = len(common)
        uni = sum(fw[c] for c in common) / n
        top = sum(fw[c] for c in common[:top_n]) / top_n
        q = []
        for g in range(5):
            grp = common[g * n // 5 : (g + 1) * n // 5]
            q.append(sum(fw[c] for c in grp) / len(grp) if grp else float("nan"))
        ic, _ = research.rank_ic(sc, fw, min_names=20)
        rows.append(
            {
                "date": d,
                "n": n,
                "uni": uni,
                "top": top,
                "spread": top - uni,
                "ic": ic,
                "q": q,
            }
        )
    return rows


def agg_spread(rows: list[dict], n_eff: float) -> dict:
    sp = [r["spread"] for r in rows]
    ic = [r["ic"] for r in rows if r["ic"] is not None]
    m = research._mean_test(sp, n_eff)
    mi = research._mean_test(ic, n_eff) if ic else None
    by: dict[str, list[float]] = {}
    for r in rows:
        by.setdefault(r["date"][:4], []).append(r["spread"])
    qm = [mean([r["q"][g] for r in rows if r["q"][g] == r["q"][g]]) for g in range(5)]
    return {
        "n": len(sp),
        "mean": m["mean"],
        "t": m["t"],
        "p": m["p"],
        "t_naive": m["t_naive"],
        "pos": sum(1 for x in sp if x > 0),
        "ic": mi["mean"] if mi else None,
        "ic_t": mi["t"] if mi else None,
        "ic_pos": sum(1 for x in ic if x > 0),
        "by_year": {y: mean(v) for y, v in sorted(by.items())},
        "q": qm,
    }


def fm_dim_coefs(ds: dict, fwd: dict[str, dict[str, float]], dates: list[str]) -> dict[str, list[float]]:
    """维度分（0-100）的截面回归：每 100 分对应的 h 日超额，逐日估再平均。

    维度可用性按日判定（如 2024 年 dividend_yield 无覆盖 → 股东回报维度整维缺席），
    回归只在当日覆盖率 ≥ 90% 的维度上进行，避免 2024 全被 shareholder 的 None 滤空。
    """
    coefs: dict[str, list[float]] = {"intercept": []}
    for d in dates:
        rows = ds["data"].get(d) or []
        if len(rows) < 100:
            continue
        avail = [
            k for k in DIMS
            if sum(1 for c in rows if c["dims"].get(k) is not None) >= 0.9 * len(rows)
        ]
        if not avail:
            continue
        ys, xs = [], {k: [] for k in avail}
        for c in rows:
            if c["code"] not in fwd[d] or fwd[d][c["code"]] is None:
                continue
            if any(c["dims"].get(k) is None for k in avail):
                continue
            ys.append(float(fwd[d][c["code"]]))
            for k in avail:
                xs[k].append((float(c["dims"][k]) - 50.0) / 50.0)
        if len(ys) < 100:
            continue
        X = [[1.0] * len(ys)] + [xs[k] for k in avail]
        b = ols(X, ys)
        coefs["intercept"].append(b[0])
        for i, k in enumerate(avail):
            coefs.setdefault(k, []).append(b[i + 1])
    return coefs


def fm_feature_coefs(ds: dict, feats: dict, fwd: dict[str, dict[str, float]], dates: list[str]) -> dict[str, list[float]]:
    """全市场百分位特征（0-100，已定向：估值/市值为「贵/大」原始方向）的截面回归。"""
    keys = ("rev", "prof", "roe", "gm", "pe_raw", "pb_raw", "mktcap_raw")
    coefs: dict[str, list[float]] = {k: [] for k in keys}
    for d in dates:
        f = feats.get(d) or {}
        f_mcap = {c: 100.0 - v for c, v in f.get("small", {}).items()}
        codes, ys, rows_x = [], [], []
        for c in ds["data"].get(d) or []:
            code = c["code"]
            if code not in fwd[d] or fwd[d][code] is None:
                continue
            x = [
                f["rev"].get(code),
                f["prof"].get(code),
                f["roe"].get(code),
                f["gm"].get(code),
                f["pe_raw"].get(code),
                f["pb_raw"].get(code),
                f_mcap.get(code),
            ]
            if any(v is None for v in x):
                continue
            codes.append(code)
            ys.append(float(fwd[d][code]))
            rows_x.append([(float(v) - 50.0) / 50.0 for v in x])
        if len(ys) < 100:
            continue
        X = [[rows_x[i][j] for i in range(len(ys))] for j in range(len(keys))]
        b = ols(X, ys)
        for j, k in enumerate(keys):
            coefs[k].append(b[j] * 100.0)  # % per 100 分
    return coefs


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------
def build_report(ds: dict, feats: dict, fwd_by_h: dict[int, dict], horizons: list[int], top_n: int, generated_at: str) -> str:
    bench = ds["bench"]
    bdates = [str(b["date"]) for b in bench]
    bidx = {d: i for i, d in enumerate(bdates)}
    L: list[str] = []

    # ---------- 摘要 ----------
    L.append("# 评分归因与重构实验：高分为什么跑输、能不能按数据重改打分")
    L.append("")
    L.append(f"- 生成时间：{generated_at}")
    L.append(
        f"- 数据：`data/history_panel.sqlite`（构建于 {ds['meta'].get('built_at', '—')}，"
        f"{ds['meta'].get('coverage_start', '—')} ~ {ds['meta'].get('coverage_end', '—')}，"
        f"{len([d for d in ds['data'] if ds['data'][d]])} 个有候选的月度快照日）"
    )
    L.append(
        "- 口径：信号日 `screen(rows, rules, d, require_trend=True)` 打分，T+1 开盘等权买入 → 持有 h 个交易日开盘卖出"
        "（基准 000300.SH 同区间 open→open，不计费用）；t 用重叠修正 n_eff（`sampling.effective_n`）。"
        "与 `out/research/多期回放_评分可靠性_20270102.md` 同一口径。"
    )
    L.append(
        "- 本文回答两个问题：① 从回放结果能不能反推打分逻辑哪里不合理；② 按数据重新拟合权重/方向，"
        "能不能让分数更贴近实际收益、并且不是只拟合了一段行情。"
    )
    L.append("")
    _summary_pos = len(L)

    # 指标覆盖率
    total = ds["total_rows"] or 1
    zero_metrics = [k for k in RAW_METRICS if ds["cov"].get(k, 0) == 0]
    v2 = ds["cov"].get("dividend_yield", 0) > 0  # 补指标后新面板（四维生效）
    div_cov = ds["meta"].get("dividend_coverage", "")
    # 按信号年份核查股东回报维度覆盖率（与引擎 50% 维度门槛同口径），判断是否存在权重分段
    seg_years: list[str] = []
    if v2:
        _wd = {k: float(v.get("weight", 1)) for k, v in rules_mod.dimensions(ds["rules"]).items()}
        for _yr in sorted({d[:4] for d, rows in ds["data"].items() if rows}):
            _crows = [c for d, rows in ds["data"].items() if d[:4] == _yr for c in rows]
            if _crows and sum(1 for c in _crows if c["dims"].get("shareholder") is not None) < 0.5 * len(_crows):
                seg_years.append(_yr)
    unified = v2 and not seg_years
    L.append("## 一、现行评分实际由什么决定（不是它声称的那样）")
    L.append("")
    if seg_years:
        L.append(f"### 1.1 指标覆盖率：四个原 0 覆盖指标已接入，但股息率只在 {'/'.join(y for y in seg_years if y not in ('2023',)) or '部分年份'} 缺席")
    elif v2:
        L.append("### 1.1 指标覆盖率：四个原 0 覆盖指标已接入，2024–2026 全期四维生效")
    else:
        L.append("### 1.1 指标覆盖率：质量维度 5 个指标空了 3 个，股息率整列为空")
    L.append("")
    L.append(f"全部 {ds['total_rows']:,} 行快照里各指标非空占比：")
    L.append("")
    L.append("| 指标 | 设计归属 | 非空行 | 覆盖率 |")
    L.append("| --- | --- | ---: | ---: |")
    owner = {
        "roe": "质量(30%)", "gross_margin": "质量(30%)", "net_margin": "质量(30%)", "ocf_to_netprofit": "质量(30%)",
        "debt_ratio": "质量(30%)", "revenue_yoy": "成长(25%)", "profit_yoy": "成长(25%)", "pe_ttm": "估值(30%)",
        "pb": "估值(30%)", "dividend_yield": "股东回报(15%)", "market_cap": "排雷/未入分", "close_to_ma250": "趋势闸门",
    }
    for k in RAW_METRICS:
        n = ds["cov"].get(k, 0)
        L.append(f"| `{k}` | {owner.get(k, '')} | {n:,} | {n / total * 100:.1f}% |")
    L.append("")
    if v2:
        tail = (
            f"湖现金分红覆盖 `{div_cov}`，{seg_years[0]} 年及更早快照因 365 日窗口不完整缺席股东回报维度，"
            f"**{seg_years[0]} 与其余年份不是同一把尺子**（见 1.2 分段权重表）。"
            if seg_years else
            f"湖现金分红覆盖 `{div_cov}`，所有有候选快照（2024–2026）的 365 日窗口均完整落入覆盖期，"
            "**跨年同一把四维尺子，无需分段**。"
        )
        L.append(
            "四个原 0 覆盖指标已接上数据源（净利率、经营现金流/净利润、资产负债率由财报三表派生；"
            "股息率由 corporate_actions 现金分红按 365 天滚动窗口计算），质量维度 5 项与股东回报 1 项全部生效。"
            + tail
        )
    else:
        L.append(
            "净利率、经营现金流/净利润、资产负债率、股息率全部 **0%** 覆盖。四维打分里「股东回报」整维消失，"
            "「质量」只剩 ROE + 毛利率两个指标（且这两项的有效权重被重新放大）。"
            "所以现行的「四维 30/25/30/15」在数据上其实是三维 6 指标。"
        )
    L.append("")
    L.append("### 1.2 实际生效的权重")
    L.append("")
    rules = ds["rules"]
    dims_cfg = rules_mod.dimensions(rules)
    wdim = {k: float(v.get("weight", 1)) for k, v in dims_cfg.items()}
    avail_dims = [k for k in dims_cfg if any(ds["cov"].get(str(m["field"]), 0) > 0 for m in dims_cfg[k].get("metrics", []))]
    tot_w = sum(wdim.values())
    eff_dim = {k: (wdim[k] / sum(wdim[a] for a in avail_dims)) if k in avail_dims else 0.0 for k in dims_cfg}
    L.append("| 维度 | 设计权重 | 数据可用后实际维度权重 | 指标（设计权重 → 维内实际权重） | 占总分有效权重 |")
    L.append("| --- | ---: | ---: | --- | ---: |")
    eff_metric_rows: list[tuple[str, str, float, float]] = []
    for dn, dv in dims_cfg.items():
        ms = dv.get("metrics", [])
        avail = [m for m in ms if ds["cov"].get(str(m["field"]), 0) > 0]
        wsum = sum(float(m.get("weight", 1)) for m in avail) or 1.0
        parts = []
        for m in ms:
            f = str(m["field"])
            if ds["cov"].get(f, 0) > 0:
                mw = float(m.get("weight", 1)) / wsum
                parts.append(f"{f} {m.get('weight', 1)}→{mw * 100:.0f}%")
                eff_metric_rows.append((dn, f, eff_dim[dn] * mw, float(m.get("weight", 1))))
            else:
                parts.append(f"{f} {m.get('weight', 1)}→空")
        L.append(f"| {dv.get('label', dn)} | {wdim[dn]:.0f} | {eff_dim[dn] * 100:.1f}% | {'；'.join(parts)} | |")
    L.append("")
    L.append("折算到单指标（占总分有效权重，按当前候选池里有数据的股票）：")
    L.append("")
    L.append("| 指标 | 方向 | 有效权重 |")
    L.append("| --- | --- | ---: |")
    dir_map = {
        ("quality", "roe"): "高好", ("quality", "gross_margin"): "高好", ("quality", "net_margin"): "高好",
        ("quality", "ocf_to_netprofit"): "高好", ("quality", "debt_ratio"): "低好",
        ("growth", "revenue_yoy"): "高好", ("growth", "profit_yoy"): "高好",
        ("valuation", "pe_ttm"): "低好", ("valuation", "pb"): "低好",
        ("shareholder", "dividend_yield"): "高好",
    }
    for dn, f, w, _ in sorted(eff_metric_rows, key=lambda t: -t[2]):
        L.append(f"| `{f}` | {dir_map.get((dn, f), '—')} | **{w * 100:.1f}%** |")
    L.append("")
    share_w = sum(w for dn, f, w, _ in eff_metric_rows if dn == "growth") * 100
    if v2:
        # 按信号年份逐段核算维度有效权重（引擎口径：候选池内维度非空占比 ≥ 50% 才参与重归一）
        L.append("**按信号年份核算的维度有效权重（候选池口径）**：")
        L.append("")
        L.append("| 信号年份 | 有候选快照数 | 维度有效权重 | 与设计四维同尺？ |")
        L.append("| --- | ---: | --- | --- |")
        segs: dict[str, str] = {}
        for yr in sorted({d[:4] for d, rows in ds["data"].items() if rows}):
            crows = [c for d, rows in ds["data"].items() if d[:4] == yr for c in rows]
            if not crows:
                continue
            y_avail = [
                k for k in dims_cfg
                if sum(1 for c in crows if c["dims"].get(k) is not None) >= 0.5 * len(crows)
            ]
            y_tot = sum(wdim[a] for a in y_avail) or 1.0
            txt = " · ".join(f"{DIM_LABEL.get(k, k)} {wdim[k] / y_tot * 100:.1f}%" for k in y_avail)
            segs[yr] = txt
            L.append(
                f"| {yr} | {sum(1 for d, rows in ds["data"].items() if d[:4] == yr and rows)} | {txt} | "
                f"{'是' if '股东回报' in txt else '否（三维重归一）'} |"
            )
        L.append("")
        L.append(
            f"→ {'、'.join(seg_years)} 年股东回报维度缺席、走三维重归一（"
            + " / ".join(f"{DIM_LABEL.get(k, k)} {wdim[k] / sum(wdim[a] for a in [x for x in dims_cfg if x != 'shareholder']) * 100:.1f}%" for k in dims_cfg if k != 'shareholder')
            + "），其余年份才是设计上的四维 30/25/30/15。**跨年对比时不能把缺席年份与四维年份当成同一套评分**。"
            if seg_years else
            "→ 所有有候选的信号年份（2024–2026）均为设计上的四维 30/25/30/15，"
            "**跨年同一把尺子，可直接合并口径对比与多重检验**。"
        )
    else:
        L.append(
            f"→ 其中「质量」两指标合计 {eff_dim.get('quality', 0) * 100:.1f}%、「估值」两指标合计 {eff_dim.get('valuation', 0) * 100:.1f}%，"
            f"合计 **{(eff_dim.get('quality', 0) + eff_dim.get('valuation', 0)) * 100:.0f}%**；"
            f"唯一在这段样本里有稳定正 IC 的成长维度只占 **{share_w:.1f}%**。"
        )
    L.append("")

    # ---------- 归因：IC 表 ----------
    L.append("### 1.3 各指标 / 维度 / 综合分的前向 IC（候选池内，逐信号日 Spearman 再平均）")
    L.append("")
    hdr = "| 对象 |"
    sep = "| --- |"
    for h in horizons:
        hdr += f" {H_LABEL.get(h, f'{h}d')} IC (t_eff) | 正 IC 日 |"
        sep += " ---: | ---: |"
    L.append(hdr)
    L.append(sep)
    audit_names: list[tuple[str, str]] = (
        [(f"指标 `{k}`", k) for k in RAW_METRICS]
        + [(f"维度 {DIM_LABEL[k]}", f"dim:{k}") for k in DIMS]
        + [("**综合分**", "score")]
    )
    ic_cache: dict[tuple[int, str], dict] = {}
    for h in horizons:
        fwd = fwd_by_h[h]
        ds_valid = sorted(d for d in fwd if len([c for c in fwd[d] if fwd[d][c] is not None]) >= 30 and ds["data"].get(d))
        ne = sampling.effective_n(ds_valid, h, bidx)["n_eff"]
        for label, key in audit_names:
            ics: list[float] = []
            for d in ds_valid:
                sc: dict[str, float] = {}
                for c in ds["data"][d]:
                    if key == "score":
                        v = c["score"]
                    elif key.startswith("dim:"):
                        v = c["dims"].get(key[4:])
                    else:
                        v = c["metrics"].get(key)
                    if v is not None:
                        sc[c["code"]] = float(v)
                fw = {c: float(x) for c, x in fwd[d].items() if x is not None and c in sc}
                if len(fw) >= 30:
                    ic, _ = research.rank_ic(sc, fw, min_names=20)
                    if ic is not None:
                        ics.append(ic)
            if ics:
                mt = research._mean_test(ics, ne)
                ic_cache[(h, key)] = {"mean": mt["mean"], "t": mt["t"], "p": mt["p"], "pos": sum(1 for x in ics if x > 0),
                                      "n": len(ics), "t_naive": mt["t_naive"]}
            else:
                ic_cache[(h, key)] = None
    for label, key in audit_names:
        line = f"| {label} |"
        for h in horizons:
            st = ic_cache.get((h, key))
            if st:
                line += f" {st['mean']:+.3f} ({st['t']:+.2f}) | {st['pos']}/{st['n']} |"
            else:
                line += " — | — |"
        L.append(line)
    L.append("")
    L.append("> t 已按重叠 n_eff 修正；naive t 会把显著性放大 2–3 倍（见多期回放报告）。")
    L.append("")

    # ---------- 十分位形状 ----------
    L.append("### 1.4 十分位形状：哪里是线性的、哪里是反的")
    L.append("")
    L.append("（原始指标按数值从小到大分 D1~D10；表内为各组的平均前向超额，逐信号日分组后对日期取平均）")
    L.append("")
    for h in [x for x in horizons if x in (120, 250)]:
        fwd = fwd_by_h[h]
        ds_valid = sorted(d for d in fwd if len([c for c in fwd[d] if fwd[d][c] is not None]) >= 30 and ds["data"].get(d))
        L.append(f"**{H_LABEL.get(h, h)}（{len(ds_valid)} 个信号日）**")
        L.append("")
        L.append("| 指标 | D1(最低) | D2 | D3 | D4 | D5 | D6 | D7 | D8 | D9 | D10(最高) | D10−D1 |")
        L.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
        for k in RAW_METRICS:
            dec: list[list[float]] = [[] for _ in range(10)]
            for d in ds_valid:
                rows = [c for c in ds["data"][d] if c["metrics"].get(k) is not None and c["code"] in fwd[d] and fwd[d][c["code"]] is not None]
                rows.sort(key=lambda c: (float(c["metrics"][k]), c["code"]))
                n = len(rows)
                if n < 50:
                    continue
                for i, c in enumerate(rows):
                    dec[min(9, i * 10 // n)].append(float(fwd[d][c["code"]]))
            if not all(dec):
                continue
            ms = [mean(x) for x in dec]
            L.append(f"| `{k}` | " + " | ".join(f"{m * 100:+.2f}%" for m in ms) + f" | {ppt(ms[-1] - ms[0])} |")
        L.append("")

    # 综合分十分位 + 画像
    L.append("### 1.5 综合分十分位与高分股画像")
    L.append("")
    band_info: dict[int, dict[str, dict]] = {}
    for h in [x for x in horizons if x in (120, 250)]:
        fwd = fwd_by_h[h]
        ds_valid = sorted(d for d in fwd if len([c for c in fwd[d] if fwd[d][c] is not None]) >= 30 and ds["data"].get(d))
        ne_h = sampling.effective_n(ds_valid, h, bidx)["n_eff"]
        dec: list[list[float]] = [[] for _ in range(10)]
        dec_days: list[list[float]] = [[] for _ in range(10)]
        prof: dict[tuple[int, str], list[float]] = {}
        bands: dict[tuple[int, int], list[float]] = {}
        for d in ds_valid:
            rows = [c for c in ds["data"][d] if c["code"] in fwd[d] and fwd[d][c["code"]] is not None]
            rows.sort(key=lambda c: (-c["score"], c["code"]))
            n = len(rows)
            if n < 30:
                continue
            uni = mean([float(fwd[d][c["code"]]) for c in rows])
            day_dec: list[list[float]] = [[] for _ in range(10)]
            for i, c in enumerate(rows):
                g = min(9, i * 10 // n)
                x = float(fwd[d][c["code"]])
                dec[g].append(x)
                day_dec[g].append(x)
                prof_keys = ("roe", "gross_margin", "net_margin", "dividend_yield", "revenue_yoy", "profit_yoy",
                             "pe_ttm", "pb", "market_cap") if v2 else (
                    "roe", "gross_margin", "revenue_yoy", "profit_yoy", "pe_ttm", "pb", "market_cap")
                for k in prof_keys:
                    v = c["metrics"].get(k)
                    if v is not None:
                        prof.setdefault((g, k), []).append(float(v))
            for g in range(10):
                if day_dec[g]:
                    dec_days[g].append(mean(day_dec[g]) - uni)
            for lo, hi in ((0, 10), (10, 30), (20, 50), (50, 100)):
                a, b = int(n * lo / 100), max(int(n * lo / 100) + 1, int(n * hi / 100))
                sel = rows[a:b]
                if sel:
                    bands.setdefault((lo, hi), []).append(mean([float(fwd[d][c["code"]]) for c in sel]) - uni)
        band_info[h] = {}
        for lo, hi in ((0, 10), (10, 30), (20, 50), (50, 100)):
            v = bands.get((lo, hi)) or []
            if v:
                st = research._mean_test(v, ne_h)
                band_info[h][f"{lo}-{hi}"] = {"mean": st["mean"], "t": st["t"], "pos": sum(1 for x in v if x > 0), "n": len(v)}
        L.append(f"**{H_LABEL.get(h, h)}：D1=最高分 10% … D10=最低分 10%（画像为各组分组的全样本中位数）**")
        L.append("")
        if v2:
            L.append("| 分组 | 平均超额 | 相对候选池为正的信号日 | 中位ROE | 中位毛利率 | 中位净利率 | 中位股息率 | 中位营收增速 | 中位净利增速 | 中位PE | 中位PB | 中位市值(亿) |")
            L.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
        else:
            L.append("| 分组 | 平均超额 | 相对候选池为正的信号日 | 中位ROE | 中位毛利率 | 中位营收增速 | 中位净利增速 | 中位PE | 中位PB | 中位市值(亿) |")
            L.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
        for g in range(10):
            v = dec[g]
            dd = dec_days[g]
            med = lambda k: statistics.median(prof[(g, k)]) if prof.get((g, k)) else float("nan")  # noqa: E731
            head = (
                f"| D{g + 1}{'（最高）' if g == 0 else ('（最低）' if g == 9 else '')} | {mean(v) * 100:+.2f}% | "
                f"{sum(1 for x in dd if x > 0)}/{len(dd)} | {med('roe'):.1f} | {med('gross_margin'):.1f} | "
            )
            mid = f"{med('net_margin'):.1f} | {med('dividend_yield'):.2f}% | " if v2 else ""
            L.append(
                head + mid + f"{med('revenue_yoy'):+.1f} | {med('profit_yoy'):+.1f} | "
                f"{med('pe_ttm'):.1f} | {med('pb'):.2f} | {med('market_cap') / 1e8:.0f} |"
            )
        L.append("")
    if band_info:
        L.append("**分位带选择（按综合分排名取区间等权，相对候选全体等权的超额；检验「极端高分是否反噬」）**")
        L.append("")
        L.append("| 持有期 | " + " | ".join(f"{lo}–{hi}% 带" for lo, hi in ((0, 10), (10, 30), (20, 50), (50, 100))) + " |")
        L.append("| --- | " + " | ".join("---" for _ in range(4)) + " |")
        for h, info in band_info.items():
            cells = []
            for lo, hi in ((0, 10), (10, 30), (20, 50), (50, 100)):
                st = info.get(f"{lo}-{hi}")
                cells.append(f"{st['mean'] * 100:+.2f}%（t {st['t']:+.2f}，{st['pos']}/{st['n']} 日为正）" if st else "—")
            L.append(f"| {H_LABEL.get(h, h)} | " + " | ".join(cells) + " |")
        L.append("")

    # ---------- FM 回归 ----------
    L.append("### 1.6 用回归反推「数据眼里的权重」：维度分截面回归（Fama-MacBeth）")
    L.append("")
    L.append("每个信号日做 `fwd_excess ~ 各维度分`（分数中心化 /50，系数读作「每 100 分对应的 h 日超额」），逐日估再平均；")
    L.append("当日未覆盖的维度不进入回归（如 2024 年无股息率 → 股东回报维度缺席）：")
    L.append("")
    L.append("| 持有期 | 样本 | " + " | ".join(f"{DIM_LABEL[k]} β（t_eff）" for k in DIMS) + " | 正系数日（各可用维度） |")
    L.append("| --- | --- | " + " | ".join("---:" for _ in DIMS) + " | --- |")
    fm_store: dict[tuple[int, str], dict] = {}
    for h in [x for x in horizons if x in (120, 250)]:
        fwd = fwd_by_h[h]
        ds_valid = sorted(d for d in fwd if len([c for c in fwd[d] if fwd[d][c] is not None]) >= 30 and ds["data"].get(d))
        for tag, sub in [("全样本", ds_valid)] + [(y, [d for d in ds_valid if d[:4] == y]) for y in ("2024", "2025", "2026")]:
            if not sub:
                continue
            co = fm_dim_coefs(ds, fwd, sub)
            avail_k = [k for k in DIMS if co.get(k)]
            if not avail_k:
                continue
            st = {"n": len(co[avail_k[0]])}
            line = f"| {H_LABEL.get(h, h)} | {tag}（n={st['n']}） |"
            for k in DIMS:
                if k not in avail_k:
                    line += " — |"
                    continue
                ne = sampling.effective_n(sub, h, bidx)["n_eff"] if len(sub) >= 2 else 1.0
                mt = research._mean_test(co[k], ne)
                st[k] = (mt["mean"], mt["t"])
                line += f" {mt['mean'] * 100:+.2f}% ({mt['t']:+.2f}) |"
            line += " " + " · ".join(f"{DIM_LABEL[k]} {sum(1 for x in co[k] if x > 0)}/{len(co[k])}" for k in avail_k) + " |"
            L.append(line)
            fm_store[(h, tag)] = st
    L.append("")
    fm120 = fm_store.get((120, "全样本"), {})
    fm250 = fm_store.get((250, "全样本"), {})
    if v2:
        L.append(
            f"> 补指标后设计权重为 质量 30 : 成长 25 : 估值 30 : 股东回报 15"
            + (f"（{'/'.join(seg_years)} 年股东回报缺席 → 35.3 : 29.4 : 35.3）。" if seg_years else "（全期四维生效）。")
            + f"半年维度 β：质量 {fm120.get('quality', (0, 0))[0] * 100:+.2f}%、成长 {fm120.get('growth', (0, 0))[0] * 100:+.2f}%、"
            f"估值 {fm120.get('valuation', (0, 0))[0] * 100:+.2f}%、股东回报 {fm120.get('shareholder', (0, 0))[0] * 100:+.2f}%；"
            f"1 年：质量 {fm250.get('quality', (0, 0))[0] * 100:+.2f}%、成长 {fm250.get('growth', (0, 0))[0] * 100:+.2f}%、"
            f"估值 {fm250.get('valuation', (0, 0))[0] * 100:+.2f}%、股东回报 {fm250.get('shareholder', (0, 0))[0] * 100:+.2f}%。"
            "看 β 的符号与 t 值，而不是仅看全样本均值。"
        )
    else:
        L.append(
            "> 现行配置把权重写成 质量 30 : 成长 25 : 估值 30（有效 35.3 : 29.4 : 35.3），"
            "而截面回归在这段样本给出的符号是：**质量 ≈ 0 到负、估值（正分=便宜）1 年期为负、成长唯一稳定为正**。"
            "即权重的「大小」和「方向」两边都对不上。"
        )
    L.append("")

    # 特征级 FM（合并三个年份块，简单看）
    L.append("把维度拆成 7 个全市场百分位特征（0-100，原始方向：PE/PB 越高=越贵，市值越高=越大）做同一回归；系数读作「该特征从 50 分位升到 100 分位（+50 分位）对应的 h 日超额」，逐日回归再平均：")
    L.append("")
    L.append("| 持有期 | 营收增速 | 净利增速 | ROE | 毛利率 | PE（越高=越贵） | PB（越高=越贵） | 市值（越高=越大） |")
    L.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    fm_feat: dict[int, dict[str, float]] = {}
    for h in [x for x in horizons if x in (120, 250)]:
        fwd = fwd_by_h[h]
        ds_valid = sorted(d for d in fwd if len([c for c in fwd[d] if fwd[d][c] is not None]) >= 30 and ds["data"].get(d))
        co = fm_feature_coefs(ds, feats, fwd, ds_valid)
        fm_feat[h] = {k: mean(co[k]) for k in co if co[k]}
        vals = [f"{fm_feat[h].get(k, float('nan')):+.2f}%" for k in ("rev", "prof", "roe", "gm", "pe_raw", "pb_raw", "mktcap_raw")]
        L.append(f"| {H_LABEL.get(h, h)} | " + " | ".join(vals) + " |")
    L.append("")
    if 250 in fm_feat:
        fm = fm_feat[250]
        L.append(
            f"> 1 年期符号：营收增速 {fm.get('rev', 0):+.1f}%、净利增速 {fm.get('prof', 0):+.1f}%、ROE {fm.get('roe', 0):+.1f}%、"
            f"毛利率 {fm.get('gm', 0):+.1f}%、PE(越贵) {fm.get('pe_raw', 0):+.1f}%、PB(越贵) {fm.get('pb_raw', 0):+.1f}%、"
            f"市值(越大) {fm.get('mktcap_raw', 0):+.1f}%（% / +50 分位）。数据里的风格是「高营收增速 · 高 PE/PB（贵）· 小市值」；"
            "现行打分奖励的「低 PE/PB（便宜）· 高毛利率」系数为负或接近 0（ROE 也为负）。"
        )
        L.append("")

    # ---------- 高分组行业构成 ----------
    L.append("### 1.7 高分组合的结构：行业集中不是主因")
    L.append("")
    for h in [x for x in horizons if x in (120,)]:
        fwd = fwd_by_h[h]
        ds_valid = sorted(d for d in fwd if len([c for c in fwd[d] if fwd[d][c] is not None]) >= 30 and ds["data"].get(d))
        fin_share = []
        l1_cnt: Counter[str] = Counter()
        for d in ds_valid:
            rows = sorted(ds["data"][d], key=lambda c: (-c["score"], c["code"]))
            top = rows[:top_n]
            l1s = [str(c["industry"])[:2] for c in top]
            l1_cnt.update(l1s)
            fin_share.append(sum(1 for x in l1s if x in ("48", "49")) / top_n)
        L.append(
            f"- 各信号日 Top{top_n} 的行业（申万一级前两位）分布：" + "、".join(f"{k} 占 {v} 只次" for k, v in l1_cnt.most_common(6))
            + f"；金融（48/49）平均占 Top{top_n} 的 {mean(fin_share) * 100:.1f}%。"
        )
    if 120 in fwd_by_h:
        fwd = fwd_by_h[120]
        ds_valid = sorted(d for d in fwd if len([c for c in fwd[d] if fwd[d][c] is not None]) >= 30 and ds["data"].get(d))
        exfin: list[float] = []
        cap2: list[float] = []
        for d in ds_valid:
            rows = [c for c in ds["data"][d] if c["code"] in fwd[d] and fwd[d][c["code"]] is not None]
            if len(rows) < 60:
                continue
            rows.sort(key=lambda c: (-c["score"], c["code"]))
            uni = mean([float(fwd[d][c["code"]]) for c in rows])
            nonfin = [c for c in rows if str(c["industry"])[:2] not in ("48", "49")]
            if nonfin:
                exfin.append(mean([float(fwd[d][c["code"]]) for c in nonfin[:top_n]]) - uni)
            cnt: Counter[str] = Counter()
            sel: list[dict] = []
            for c in rows:
                l1 = str(c["industry"])[:2]
                if cnt[l1] < 2:
                    sel.append(c)
                    cnt[l1] += 1
                if len(sel) >= top_n:
                    break
            cap2.append(mean([float(fwd[d][c["code"]]) for c in sel]) - uni)
        ne120 = sampling.effective_n(ds_valid, 120, bidx)["n_eff"]
        m_ex = research._mean_test(exfin, ne120)
        m_c2 = research._mean_test(cap2, ne120)
        L.append(
            f"- 把金融股从 Top 组合里剔除后，Top{top_n} 相对候选池的超额 {m_ex['mean'] * 100:+.2f}%（t_eff {m_ex['t']:+.2f}）；"
            f"每个一级行业最多取 2 只（行业上限）后 {m_c2['mean'] * 100:+.2f}%（t_eff {m_c2['t']:+.2f}）。（半年期）"
        )
    if "m_ex" in locals():
        L.append(
            f"- 结论：行业集中不是主因——剔除金融与行业封顶后超额分别为 {m_ex['mean'] * 100:+.2f}% / "
            f"{m_c2['mean'] * 100:+.2f}%（半年期），方向与原先「金融拖累」的直觉不同；关键是维度方向与风格随年份切换。"
        )
    else:
        L.append("- 结论：不是单一行业的集中问题，而是打分方向与风格切换的匹配问题。")
    L.append("")

    # ---------- 重构实验 ----------
    L.append("## 二、重构实验：把打分依据按数据重设，会怎样")
    L.append("")
    variant_scores = build_variant_scores(ds, feats)
    L.append("### 2.1 备选口径（全部在同一个候选池、同一套前向收益上比较）")
    L.append("")
    L.append("口径说明：`全市场百分位` = 在当日全部候选里按数值排 0-100 分（不做行业中性）；`营收3:净利1` = 两个百分位按 3:1 加权；"
             "`高PB/高PE` = 把估值方向反转（贵=高分）。")
    L.append("")
    hdr2 = []
    for h in horizons:
        hdr2.append(f"{H_LABEL.get(h, h)}：Top−候选池 (t_eff, 胜日, IC)")
        hdr2.append(f"{H_LABEL.get(h, h)}：分年份")
    L.append("| 方案 | " + " | ".join(hdr2) + " |")
    L.append("| --- | " + " | ".join("---: | ---" for _ in horizons) + " |")
    var_summary: dict[str, dict[int, dict]] = {}
    for vname, vsc in variant_scores.items():
        var_summary[vname] = {}
        cells = []
        for h in horizons:
            fwd = fwd_by_h[h]
            ds_valid = sorted(d for d in fwd if len([c for c in fwd[d] if fwd[d][c] is not None]) >= 30 and ds["data"].get(d))
            ne = sampling.effective_n(ds_valid, h, bidx)["n_eff"]
            rows = spread_rows(vsc, fwd, top_n)
            st = agg_spread(rows, ne)
            var_summary[vname][h] = st
            yrs = " ".join(f"{y}:{v * 100:+.1f}" for y, v in st["by_year"].items())
            cells.append(f"{st['mean'] * 100:+.2f}% (t={st['t']:+.2f}, {st['pos']}/{st['n']}, IC {st['ic']:+.3f})")
            cells.append(yrs)
        L.append(f"| {vname} | " + " | ".join(cells) + " |")
    L.append("")
    L.append("> 每个单元格：Top{0} 等权 − 候选全体等权 的平均超额；t 为重叠修正；IC 为综合分与 h 日超额的 rank IC 均值；分年份为该方案在各信号年份的平均超额。".format(top_n))
    L.append("")

    # 现行 vs G2 逐月（h=120）
    best_name = "G2 营收3:净利1(全市场百分位)"
    if 120 in fwd_by_h and best_name in variant_scores:
        fwd = fwd_by_h[120]
        ds_valid = sorted(d for d in fwd if len([c for c in fwd[d] if fwd[d][c] is not None]) >= 30 and ds["data"].get(d))
        r0 = {r["date"]: r for r in spread_rows(variant_scores["V0 现行(30/25/30, 行业中性)"], fwd, top_n)}
        r2 = {r["date"]: r for r in spread_rows(variant_scores[best_name], fwd, top_n)}
        L.append("### 2.2 现行 vs 成长重设（G2）逐信号日对比（半年持有期）")
        L.append("")
        L.append("| 信号日 | 候选数 | 现行 Top30−候选池 | G2 Top30−候选池 | 现行 IC | G2 IC |")
        L.append("| --- | ---: | ---: | ---: | ---: | ---: |")
        for d in ds_valid:
            a, b = r0.get(d), r2.get(d)
            if not a or not b:
                continue
            L.append(
                f"| {d} | {a['n']} | {a['spread'] * 100:+.2f}% | {b['spread'] * 100:+.2f}% | "
                f"{a['ic'] if a['ic'] is not None else float('nan'):+.3f} | {b['ic'] if b['ic'] is not None else float('nan'):+.3f} |"
            )
        L.append("")

    # ---------- 过拟合检验 ----------
    L.append("## 三、过拟合检验：改善是「逻辑对了」还是「拟合了一段行情」")
    L.append("")
    oos_store: dict[str, tuple[dict, dict]] = {}
    wf_store: dict[str, float] = {}
    if 120 in fwd_by_h:
        fwd = fwd_by_h[120]
        ds_valid = sorted(d for d in fwd if len([c for c in fwd[d] if fwd[d][c] is not None]) >= 30 and ds["data"].get(d))
        first_test = next((d for d in ds_valid if d >= "2025-07-01"), None)
        if first_test:
            idx_first = bidx[first_test]
            train = [d for d in ds_valid if bidx[d] + 1 + 120 < idx_first]
            test = [d for d in ds_valid if d >= first_test]
            ne_tr = sampling.effective_n(train, 120, bidx)["n_eff"]
            ne_te = sampling.effective_n(test, 120, bidx)["n_eff"]
            L.append(f"### 3.1 净化切分（半年期）：训练 {len(train)} 个信号日（{train[0]} ~ {train[-1]}，其收益窗口在 {first_test} 前已走完）→ 测试 {len(test)} 个（{test[0]} ~ {test[-1]}）")
            L.append("")
            L.append(f"训练 n_eff={ne_tr:.2f}，测试 n_eff={ne_te:.2f}。")
            L.append("")
            L.append("| 方案 | 训练段：Top−候选池 (t_eff) | 测试段：Top−候选池 (t_eff) | 测试段正超额日 | 测试段 IC |")
            L.append("| --- | ---: | ---: | ---: | ---: |")
            for vname in ["V0 现行(30/25/30, 行业中性)", "G1 营收增速单指标(全市场百分位)", best_name, "G5 G2 + 高PB/高PE(反向估值)"]:
                vsc = variant_scores[vname]
                rtr = spread_rows({d: vsc[d] for d in train}, fwd, top_n)
                rte = spread_rows({d: vsc[d] for d in test}, fwd, top_n)
                atr, ate = agg_spread(rtr, ne_tr), agg_spread(rte, ne_te)
                oos_store[vname] = (atr, ate, ne_tr, ne_te)
                L.append(
                    f"| {vname} | {atr['mean'] * 100:+.2f}% (t={atr['t']:+.2f}) | {ate['mean'] * 100:+.2f}% (t={ate['t']:+.2f}) | "
                    f"{ate['pos']}/{ate['n']} | {ate['ic']:+.3f} |"
                )
            L.append("")

        # 3.2 滚动前向 FM 拟合
        L.append("### 3.2 滚动前向拟合：每个测试日只用「收益窗口已走完」的历史信号估权重")
        L.append("")
        keys = ("rev", "prof", "roe", "gm", "pe_raw", "pb_raw", "mktcap")
        wf_rows: list[dict] = []
        wf_betas: list[list[float]] = []
        for dtest in ds_valid:
            tr = [d for d in ds_valid if bidx[d] + 1 + 120 < bidx[dtest]]
            if len(tr) < 6:
                continue
            cols: list[list[float]] = [[] for _ in keys]
            y: list[float] = []
            for d in tr:
                f = feats[d]
                fm = {c: 100.0 - v for c, v in f["small"].items()}
                for c in ds["data"][d]:
                    code = c["code"]
                    if code not in fwd[d] or fwd[d][code] is None:
                        continue
                    x = [f["rev"].get(code), f["prof"].get(code), f["roe"].get(code), f["gm"].get(code),
                         f["pe_raw"].get(code), f["pb_raw"].get(code), fm.get(code)]
                    if any(v is None for v in x):
                        continue
                    for j, v in enumerate(x):
                        cols[j].append((float(v) - 50.0) / 50.0)
                    y.append(float(fwd[d][code]))
            if len(y) < 200:
                continue
            beta = ols(cols, y)
            f = feats[dtest]
            fm = {c: 100.0 - v for c, v in f["small"].items()}
            sc: dict[str, float] = {}
            for c in ds["data"][dtest]:
                code = c["code"]
                x = [f["rev"].get(code), f["prof"].get(code), f["roe"].get(code), f["gm"].get(code),
                     f["pe_raw"].get(code), f["pb_raw"].get(code), fm.get(code)]
                if any(v is None for v in x):
                    continue
                sc[code] = sum((float(x[j]) - 50.0) / 50.0 * beta[j] for j in range(len(keys)))
            if not sc:
                continue
            fwr = {c: float(x) for c, x in fwd[dtest].items() if x is not None and c in sc}
            if len(fwr) < 60:
                continue
            common = sorted(fwr, key=lambda c: (-sc[c], c))
            n = len(common)
            uni = sum(fwr[c] for c in common) / n
            top = sum(fwr[c] for c in common[:top_n]) / top_n
            wf_betas.append(beta)
            wf_rows.append({"date": dtest, "spread": top - uni, "n_train": len(tr)})
        if wf_rows:
            ne_wf = sampling.effective_n([r["date"] for r in wf_rows], 120, bidx)["n_eff"]
            st_wf = research._mean_test([r["spread"] for r in wf_rows], ne_wf)
            # V0 on same dates
            v0 = {r["date"]: r for r in spread_rows(variant_scores["V0 现行(30/25/30, 行业中性)"], fwd, top_n)}
            v0_vals = [v0[r["date"]]["spread"] for r in wf_rows if r["date"] in v0]
            st_v0 = research._mean_test(v0_vals, ne_wf)
            L.append(
                f"测试日 {len(wf_rows)} 个（{wf_rows[0]['date']} ~ {wf_rows[-1]['date']}，n_eff={ne_wf:.2f}）："
                f"**滚动拟合 Top{top_n}−候选池 = {st_wf['mean'] * 100:+.2f}%（t_eff={st_wf['t']:+.2f}，p={st_wf['p']:.3f}，"
                f"正超额日 {sum(1 for r in wf_rows if r['spread'] > 0)}/{len(wf_rows)}）**；"
                f"同期现行评分 {st_v0['mean'] * 100:+.2f}%（t_eff={st_v0['t']:+.2f}）。"
            )
            L.append("")
            mean_beta = [sum(b[j] for b in wf_betas) / len(wf_betas) for j in range(len(keys))]
            L.append(
                "滚动拟合的平均系数（特征为全市场百分位，系数换算成「每高 100 个百分位对应的 h 日超额」）："
                + "、".join(
                    f"{k} {v * 200.0:+.1f}%"
                    for k, v in zip(("营收增速", "净利增速", "ROE", "毛利率", "PE(贵=高)", "PB(贵=高)", "市值(大=高)"), mean_beta)
                )
                + "。"
            )
            wf_store["mean"] = st_wf["mean"]
            wf_store["t"] = st_wf["t"]
            wf_store["n"] = len(wf_rows)
            wf_store["pos"] = sum(1 for r in wf_rows if r["spread"] > 0)
            L.append("")

    # 3.3 网格稳健性
    L.append("### 3.3 权重网格：有没有一组静态权重能在三个信号年份都为正")
    L.append("")
    levels_g = (0, 20, 40, 60, 80, 100)
    levels_qv = (0, 20, 40)
    levels_s = (0, 20)
    refs: list[tuple[int, int, int, int]] = [
        (100, 0, 0, 0), (60, 20, 20, 0), (80, 20, 0, 0), (60, 20, 0, 20), (40, 40, 20, 0), (20, 40, 40, 0)
    ]
    n_combo = 0
    robust: list[tuple[tuple[int, int, int, int], dict[int, dict]]] = []
    ref_out: dict[tuple[int, int, int, int], dict[int, dict]] = {}
    grid_ok = 120 in fwd_by_h and 250 in fwd_by_h and any(d[:4] == "2026" for d in fwd_by_h[120])
    if not grid_ok:
        L.append("（本机样本缺 120/250 持有期或 2026 信号日，跳过网格稳健性检验。）")
        L.append("")
    else:
        grid_hs = [h for h in horizons if h in (120, 250, 500)]
        grid_cache: dict[int, tuple] = {}
        for h in grid_hs:
            fwd_h = fwd_by_h[h]
            ds_valid_h = sorted(
                d for d in fwd_h if len([c for c in fwd_h[d] if fwd_h[d][c] is not None]) >= 30 and ds["data"].get(d)
            )
            grid_cache[h] = (fwd_h, ds_valid_h, sampling.effective_n(ds_valid_h, h, bidx)["n_eff"])
        for a in levels_g:
            for b in levels_qv:
                for c in levels_qv:
                    for dd in levels_s:
                        if a == 0:
                            continue
                        n_combo += 1
                        spec = [(k, w) for k, w in (("G", a), ("Q", b), ("V", c), ("S", dd)) if w]
                        vsc = {d: spec_score(feats[d], spec) for d in feats}
                        res_h: dict[int, dict] = {}
                        for h in grid_hs:
                            fwd_h, ds_valid_h, ne_h = grid_cache[h]
                            res_h[h] = agg_spread(spread_rows(vsc, fwd_h, top_n), ne_h)
                        y120 = res_h.get(120, {}).get("by_year", {})
                        ok = all(y120.get(y, 0) > 0 for y in ("2024", "2025", "2026")) and res_h.get(250, {}).get("mean", -1) > 0
                        if ok:
                            robust.append(((a, b, c, dd), res_h))
                        if (a, b, c, dd) in refs:
                            ref_out[(a, b, c, dd)] = res_h
        L.append(
            f"网格：成长权重 G∈{levels_g}，质量 Q / 估值 V∈{levels_qv}，小市值 S∈{levels_s}（G>0，Q/V/S 均为全市场百分位），"
            f"共 **{n_combo}** 组；判据「半年期在 2024/2025/2026 三个信号年份都为正 且 1 年期为正」→ 通过 **{len(robust)}** 组。"
        )
        L.append("")
        L.append("| 权重 (G/Q/V/S) | 半年期 (t_eff) | 半年期分年份 | 1 年期 (t_eff) | 2 年期 (t_eff) |")
        L.append("| --- | ---: | --- | ---: | ---: |")
        for w, res_h in robust[:10]:
            cell500 = f"{res_h[500]['mean'] * 100:+.2f}% ({res_h[500]['t']:+.2f})" if 500 in res_h else "—"
            L.append(
                f"| {w} | {res_h[120]['mean'] * 100:+.2f}% ({res_h[120]['t']:+.2f}) | "
                + " ".join(f"{y}:{v * 100:+.1f}" for y, v in res_h[120]["by_year"].items())
                + f" | {res_h[250]['mean'] * 100:+.2f}% ({res_h[250]['t']:+.2f}) | {cell500} |"
            )
        if not robust:
            L.append("| （无） | — | — | — | — |")
        L.append("")
        L.append("参照组（全市场百分位的 Q/V/S 口径，与 2.1 按行业中性的现行口径可对照）：")
        L.append("")
        L.append("| 权重 (G/Q/V/S) | 半年期 (t_eff) | 半年期分年份 | 1 年期 (t_eff) | 2 年期 (t_eff) |")
        L.append("| --- | ---: | --- | ---: | ---: |")
        for w in refs:
            res_h = ref_out.get(w)
            if not res_h:
                continue
            cell500 = f"{res_h[500]['mean'] * 100:+.2f}% ({res_h[500]['t']:+.2f})" if 500 in res_h else "—"
            L.append(
                f"| {w} | {res_h[120]['mean'] * 100:+.2f}% ({res_h[120]['t']:+.2f}) | "
                + " ".join(f"{y}:{v * 100:+.1f}" for y, v in res_h[120]["by_year"].items())
                + f" | {res_h[250]['mean'] * 100:+.2f}% ({res_h[250]['t']:+.2f}) | {cell500} |"
            )
        L.append("")

    # ---------- 结论 ----------
    L.append("## 四、结论与建议")
    L.append("")
    st120 = var_summary.get("V0 现行(30/25/30, 行业中性)", {}).get(120, {})
    g2_120 = var_summary.get(best_name, {}).get(120, {})
    g2_250 = var_summary.get(best_name, {}).get(250, {})
    g2_500 = var_summary.get(best_name, {}).get(500, {})
    g5_120 = var_summary.get("G5 G2 + 高PB/高PE(反向估值)", {}).get(120, {})

    def _late(h: int, vname: str) -> list[float]:
        if h not in fwd_by_h or vname not in variant_scores:
            return []
        rr = spread_rows(variant_scores[vname], fwd_by_h[h], top_n)
        return [r["spread"] * 100 for r in rr if r["date"] >= "2026-04-01"]

    g2_late = _late(120, best_name)
    g5_late = _late(120, "G5 G2 + 高PB/高PE(反向估值)")
    g2_late_txt = " / ".join(f"{x:+.1f}%" for x in g2_late) if g2_late else "—"
    g5_late_txt = " / ".join(f"{x:+.1f}%" for x in g5_late) if g5_late else "—"
    def _ic_txt(key: str) -> str:
        return " / ".join(
            f"{ic_cache[(h, key)]['mean']:+.3f}" if ic_cache.get((h, key)) else "—"
            for h in horizons
        )

    def _beta_txt(h: int, k: str) -> str:
        st = fm_store.get((h, "全样本"), {}).get(k)
        return f"{st[0] * 100:+.2f}%（t {st[1]:+.2f}）" if st else "—"

    L.append("### 4.1 能反推出什么：逻辑不合理是具体的，不是一句「模型不行」")
    L.append("")
    if v2:
        L.append(
            "1. **四个 0 覆盖指标已接上，但「一把尺子」还没统一**：net_margin / ocf_to_netprofit / debt_ratio / dividend_yield "
            f"覆盖率分别为 {ds['cov']['net_margin'] / total * 100:.1f}% / {ds['cov']['ocf_to_netprofit'] / total * 100:.1f}% / "
            f"{ds['cov']['debt_ratio'] / total * 100:.1f}% / {ds['cov']['dividend_yield'] / total * 100:.1f}%；"
            "前三项激活了资产负债率与现金流背离两条排雷，候选池大幅收敛。"
            + (f"但分红窗口使 {'/'.join(seg_years)} 年仍是三维 35.3/29.4/35.3，其余年份才是四维 30/25/30/15（见 1.2 分段表）。"
               if seg_years else
               f"分红覆盖 `{div_cov}` 使 2024–2026 全部快照均为四维 30/25/30/15，一把尺子贯通全期（见 1.2 权重表）。")
        )
    else:
        L.append(
            "1. **数据缺口让「四维」变成「三维六指标」**：净利率、经营现金流/净利润、资产负债率、股息率 0% 覆盖；"
            "质量维度实际只剩 ROE + 毛利率，实际权重被抬到 35.3%，股东回报整维消失。规则文件与实际公式已不是同一回事。"
        )
    L.append(
        f"2. **高权重维度方向与收益不匹配**：毛利率 IC 为 {_ic_txt('gross_margin')}、ROE 为 {_ic_txt('roe')}（半年/1 年/2 年）；"
        f"估值（正分=便宜）维度 β 半年 {_beta_txt(120, 'valuation')}、1 年 {_beta_txt(250, 'valuation')}，"
        f"质量维度 β 半年 {_beta_txt(120, 'quality')}、1 年 {_beta_txt(250, 'quality')}；"
        f"估值维度 IC {_ic_txt('dim:valuation')}、股东回报 IC {_ic_txt('dim:shareholder')}。"
        "按指标拆解看，高毛利/高 ROE 一端持续拖累，而「便宜」与「高股息」只是阶段性有效。"
    )
    sc120 = ic_cache.get((120, "score"))
    sc_tag = (
        f"综合分半年 IC {sc120['mean']:+.3f}（t_eff {sc120['t']:+.2f}，{sc120['pos']}/{sc120['n']} 日为正），"
        f"1/2 年为 {_ic_txt('score').split(' / ')[1]}/{_ic_txt('score').split(' / ')[2]}"
        if sc120 else f"综合分 IC {_ic_txt('score')}"
    )
    L.append(
        f"3. **跨年偏正的因子权重仍偏低、且被行业中性稀释**：营收增速 IC {_ic_txt('revenue_yoy')}、"
        f"净利增速 {_ic_txt('profit_yoy')}、成长维度 IC {_ic_txt('dim:growth')}；{sc_tag}。"
        "排名相关性存在，但不等于最高分位能稳定跑赢次高分位。"
    )
    b120 = band_info.get(120, {})
    b010 = b120.get("0-10")
    b1030 = b120.get("10-30")
    band_desc = (
        f"最高分 0–10% 带 {b010['mean'] * 100:+.2f}%（t {b010['t']:+.2f}），10–30% 带 "
        f"{b1030['mean'] * 100:+.2f}%（t {b1030['t']:+.2f}）"
        if b010 and b1030 else "见 1.5 分位带表"
    )
    L.append(
        f"4. **分数是线性的，但收益不是**：{band_desc}；Top{top_n} 相对候选池等权 "
        f"{st120.get('mean', 0) * 100:+.2f}%（半年）。分数排序并非单调递增：最高分带反而不如次高带，"
        "现行分数更接近「避雷器」（底部差）+「中段优选」，不是稳定的「极值选股器」。"
    )
    ex_txt = (
        f"剔除金融 {m_ex['mean'] * 100:+.2f}%（t {m_ex['t']:+.2f}）、行业封顶 2 只 {m_c2['mean'] * 100:+.2f}%（t {m_c2['t']:+.2f}）"
        if "m_ex" in locals() else "见 1.7"
    )
    L.append(
        f"5. **行业集中不是主因**：Top{top_n} 金融（48/49）平均占 {mean(fin_share) * 100:.1f}%；"
        f"{ex_txt}。问题在方向与风格，不是某一个行业拖累。"
    )
    L.append(
        f"6. **趋势闸门内「越强越好」不成立**：close_to_ma250 IC {_ic_txt('close_to_ma250')}（半年/1 年/2 年）。"
        "闸门作为「准入」有效，但闸门内不应再按越强越加分。"
    )
    L.append("")
    L.append("### 4.2 按数据重拟合能不能解决：能拟合，但不稳")
    L.append("")
    L.append(
        f"- 全样本上，「成长全市场百分位（营收3:净利1）」把 Top{top_n}−候选池从现行 "
        f"{st120.get('mean', 0) * 100:+.2f}% / {var_summary.get('V0 现行(30/25/30, 行业中性)', {}).get(250, {}).get('mean', 0) * 100:+.2f}% / "
        f"{var_summary.get('V0 现行(30/25/30, 行业中性)', {}).get(500, {}).get('mean', 0) * 100:+.2f}%"
        f" 改为 **{g2_120.get('mean', 0) * 100:+.2f}%（t_eff {g2_120.get('t', 0):+.2f}）/ {g2_250.get('mean', 0) * 100:+.2f}%（{g2_250.get('t', 0):+.2f}）/ "
        f"{g2_500.get('mean', 0) * 100:+.2f}%（{g2_500.get('t', 0):+.2f}）**，幅度很大。"
    )
    late_dates = sorted({r["date"] for r in spread_rows(variant_scores[best_name], fwd_by_h[120], top_n)
                         if r["date"] >= "2026-04-01"}) if 120 in fwd_by_h else []
    late_tag = f"2026 年 4 月起的 {len(late_dates)} 个信号日（{'、'.join(late_dates)}）" if late_dates else "2026 年后半段"
    L.append(
        f"- 分年份（半年期）"
        + " ".join(f"{y}:{v * 100:+.1f}%" for y, v in g2_120.get("by_year", {}).items())
        + f"；{late_tag}分别 {g2_late_txt}（见 2.2 表）。"
    )
    L.append(
        f"- 加上「高 PB/高 PE」的反向估值（G5）全样本更强（半年 {g5_120.get('mean', 0) * 100:+.2f}%），"
        f"但同一后段同样为 {g5_late_txt}；静态押注成长/贵股在风格切换时会集中回撤。"
    )
    L.append(
        f"- **网格检验**：{n_combo} 组权重组里，满足「三年信号年份半年期都为正 且 1 年期为正」的有 **{len(robust)} 组**"
        + ("，且集中在几乎纯成长（Q/V/S=0）或低质量低估值权重，仍是单一风格押注。" if robust else "，没有静态权重能同时适配各年风格。")
    )
    oos_g2 = oos_store.get(best_name)
    oos_g5 = oos_store.get("G5 G2 + 高PB/高PE(反向估值)")
    oos_txt = ""
    if oos_g2 and oos_g5:
        oos_txt = (
            f"净化切分（3.1）测试段 G2 {oos_g2[1]['mean'] * 100:+.2f}%（t_eff {oos_g2[1]['t']:+.2f}）、"
            f"G5 {oos_g5[1]['mean'] * 100:+.2f}%（t_eff {oos_g5[1]['t']:+.2f}），但测试段 n={oos_g2[1]['n']}，n_eff 仅 {oos_g2[3]:.2f}；"
        )
    if wf_store:
        oos_txt += (
            f"滚动前向拟合 {wf_store['n']} 个测试日仅 {wf_store['mean'] * 100:+.2f}%（t_eff {wf_store['t']:+.2f}，"
            f"正超额日 {wf_store['pos']}/{wf_store['n']}），远小于静态全样本的 {g2_120.get('mean', 0) * 100:+.2f}%。"
        )
    L.append(
        "- **净化样本外与滚动拟合**：" + (oos_txt or "见 3.1 / 3.2 表。")
        + "说明「按数据调权重」的收益主要来自样本内风格选择，而不是稳定的选股逻辑。"
    )
    L.append("")
    L.append("### 4.3 建议（按「证据强度」排序）")
    L.append("")
    L.append(
        "1. **不要用这段样本的收益去静态替换默认权重**。把成长调到 60–100%、估值反向，本质是押注 2024–2025 成长风格；"
        "样本里已经出现了 2026 Q2 的反噬。默认 `config/rules.json` 建议保持，或至少只做「影子组合」跟踪。"
    )
    if v2:
        L.append(
            "2. **口径补齐后下一步修非线性与集中度**："
            + (f"① 在报告与验收里明示 {'/'.join(seg_years)}（三维）与其余年份（四维）权重分段，避免跨年对比误读；"
               if seg_years else
               "① 2023 分红回补后 2024–2026 已统一四维口径，可撤下跨年分段标签，按同尺做多重检验；")
            + "② 补指标后排雷把候选池从 50,406 收敛到 31,030，需检查小池子下的尾部集中度与换手；"
            "③ 估值维度「线性奖励便宜」与 1 年实证反向，改为「只惩罚极端贵 + 中段给中性分」的影子口径观察。"
        )
    else:
        L.append(
            "2. **先修口径不实的部分（与收益无关，纯正确性）**："
            "① 规则里声明但 0 覆盖的指标（net_margin/ocf_to_netprofit/debt_ratio/dividend_yield）要么补数据源，要么从 `rules.json` 移除并写明「暂无数据」；"
            "② 若保留质量维度，需知道它当前=ROE 60% + 毛利率 40%，且毛利率高位组是负超额（顶部反选）；"
            "③ 估值维度「线性奖励便宜」与 1 年实证反向，建议改为「只惩罚极端贵 + 中段给中性分」，不要再奖励最便宜的一端。"
        )
    L.append(
        "3. **允许维度级行业中性开关**：成长维度改全市场百分位，是对「唯一跨年份稳定因子」的识别修正（营收增速 FM 系数在 2024/2025/2026 都为正）；"
        "但目前样本仍不足，建议以影子评分验证 2–4 个季度再决定。"
    )
    b120 = band_info.get(120, {})
    b1030 = b120.get("10-30")
    b010 = b120.get("0-10")
    if b1030 and b010:
        L.append(
            "4. **使用层面**：现行综合分的可靠用途是排雷（避开最低分位 D10），不是从最高分里挑 Top；"
            f"半年期最高分 10% 带相对候选池 {b010['mean'] * 100:+.2f}%（t_eff {b010['t']:+.2f}），而次高分 10–30% 带 "
            f"{b1030['mean'] * 100:+.2f}%（t_eff {b1030['t']:+.2f}，{b1030['pos']}/{b1030['n']} 日为正）——"
            "若必须选 Top，宁可取次高分位带，并接受其超额同样不显著的事实。"
        )
    else:
        L.append(
            "4. **使用层面**：现行综合分的可靠用途是排雷（避开最低分位 D10），不是从最高分里挑 Top；若必须选 Top，宁可取次高分位带。"
        )
    L.append("")
    L.append("### 4.4 局限")
    L.append("")
    ne_desc = []
    for h in horizons:
        fwd_h = fwd_by_h.get(h) or {}
        dv = sorted(d for d in fwd_h if len([c for c in fwd_h[d] if fwd_h[d][c] is not None]) >= 30 and ds["data"].get(d))
        ne_desc.append(f"{len(dv)} 日 / n_eff {sampling.effective_n(dv, h, bidx)['n_eff']:.2f}（{H_LABEL.get(h, str(h) + 'd')}）")
    L.append(
        "- 可评估信号日有限且月度窗口重叠：" + "；".join(ne_desc)
        + "。t_eff 只能作名义参考，本文所有比较都是同一批样本上的相对大小，不是统计证明。"
    )
    L.append(
        "- 回放未计交易费用/滑点/涨跌停/停牌，等权组合与真实可执行组合存在差异；"
        "面板是月度快照（月末收盘后），T+1 开盘入场已尽量贴近可执行口径。"
    )
    L.append(
        "- 样本期恰好覆盖一次明显的风格切换（2024–2025 成长/科技 → 2026 上半年价值/低估值），"
        "因此本报告对「起点/终点」非常敏感；换一段样本可能得到相反结论。"
    )
    L.append("")
    L.append("## 附：复跑")
    L.append("")
    L.append("```bash")
    L.append("PYTHONPATH=src python scripts/score_refit.py --horizons 120,250,500 --top 30")
    L.append("```")
    L.append("")
    # ---------- 摘要（插到文首） ----------
    sum_lines = ["## 结论摘要", ""]
    eff_desc = "、".join(f"`{f}` {w * 100:.1f}%" for dn, f, w, _ in sorted(eff_metric_rows, key=lambda t: -t[2]))
    v0_s = [var_summary.get("V0 现行(30/25/30, 行业中性)", {}).get(h) for h in horizons]
    g2_s = [var_summary.get(best_name, {}).get(h) for h in horizons]
    v0_txt = " / ".join(f"{s['mean'] * 100:+.2f}%" for s in v0_s if s)
    v0_t = " / ".join(f"{s['t']:+.2f}" for s in v0_s if s)
    g2_txt = " / ".join(f"{s['mean'] * 100:+.2f}%" for s in g2_s if s)
    g2_t = " / ".join(f"{s['t']:+.2f}" for s in g2_s if s)
    if v2:
        sum_lines.append(
            f"1. **现行分数实际是什么**：4 个原 0 覆盖指标已接入，11 项指标生效（{eff_desc}）；"
            + (f"但分红窗口使 {'/'.join(seg_years)} 年有效权重为 质量 35.3 / 成长 29.4 / 估值 35.3，其余年份才是 30/25/30/15，跨年不是同一把尺子。"
               if seg_years else
               f"分红覆盖 `{div_cov}` 使 2024–2026 全部有候选快照统一为设计上的 30/25/30/15，跨年同一把尺子。")
        )
        sum_lines.append(
            f"2. **高权重维度方向与收益仍不匹配**：毛利率 IC {_ic_txt('gross_margin')}、ROE {_ic_txt('roe')}；"
            f"质量 β 半年 {_beta_txt(120, 'quality')}、1 年 {_beta_txt(250, 'quality')}，"
            f"估值（正分=便宜）β 1 年 {_beta_txt(250, 'valuation')}。"
        )
        sum_lines.append(
            f"3. **营收增速依然是唯一跨年偏正的因子**：IC {_ic_txt('revenue_yoy')}，但成长维度权重仅"
            + (" 25%（四维年份）/ 29.4%（三维年份），" if seg_years else " 25%，")
            + f"行业中性 + 与净利各半把成长维度 IC 稀释到 {_ic_txt('dim:growth')}。"
        )
    else:
        sum_lines.append(
            f"1. **现行分数实际是什么**：{eff_desc}——净利率、经营现金流/净利润、资产负债率、股息率 0% 覆盖，"
            "股东回报整维消失、质量维度实际只剩 ROE+毛利率（有效权重被抬到 35.3%），四维变三维六指标。"
        )
        sum_lines.append(
            "2. **两个高权重维度的方向在这段样本里是反的**：毛利率/ROE 高位组未来超额最差（毛利率 D10 半年 −1.60%、1 年 −2.86%）；"
            "「低 PE/PB=高分」1 年期反转（低 PB 组 D1 1 年 −0.8% vs 高 PB 组 D10 +15.2%）；截面回归质量 β≈0、估值 β（正分=便宜）1 年期为负。"
        )
        sum_lines.append(
            "3. **唯一跨年稳定为正的因子被压到最小**：营收增速（1 年 D10−D1 +22.2pp、IC +0.089）只占 14.7% 有效权重；"
            "行业中性 + 与净利各半把成长维度 IC 稀释到 +0.020。"
        )
    sum_lines.append(
        f"4. **综合分是避雷器不是选股器**：最低分位 D10 明显差，但最高分 D1 并不优于 D2–D8；Top{top_n} 相对候选池等权 "
        f"{v0_txt}（半年/1 年/2 年，t_eff {v0_t}）。"
    )
    wf_txt = (
        f"滚动前向拟合 {wf_store['n']} 个测试日仅 {wf_store['mean'] * 100:+.2f}%（t_eff {wf_store['t']:+.2f}）"
        if wf_store else "滚动前向拟合见 3.2"
    )
    sum_lines.append(
        f"5. **按数据重拟合能改善全样本，但不稳**：成长全市场百分位（营收3:净利1）把 Top{top_n}−候选池改为 "
        f"{g2_txt}（t_eff {g2_t}），{late_tag}为 {g2_late_txt}；{n_combo} 组权重网格中 **{len(robust)} 组**"
        f"能在 2024/2025/2026 三个信号年份半年期都为正且 1 年期为正；{wf_txt}。"
    )
    sum_lines.append(
        "6. **建议**：不静态替换默认权重；"
        + ("先明确分红权重分段、" if seg_years else "在已统一的四维口径上、")
        + "把「维度级行业中性开关」与「估值只罚极端贵」放影子组合观察，"
        "并把综合分定位为「避开底部 D10」的风控排序，而不是「从最高分里挑 Top」。"
    )
    sum_lines.append("")
    L[_summary_pos:_summary_pos] = sum_lines
    return "\n".join(L)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="评分归因与重构实验（反推打分逻辑 + 重拟合检验）")
    ap.add_argument("--panel", default=str(ROOT / "data" / "history_panel.sqlite"))
    ap.add_argument("--rules", default=str(ROOT / "config" / "rules.json"))
    ap.add_argument("--horizons", default="120,250,500")
    ap.add_argument("--top", type=int, default=30)
    ap.add_argument("--out", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)
    panel_path = Path(args.panel)
    if not panel_path.exists():
        print(f"[refit] 面板不存在：{panel_path}", file=sys.stderr)
        return 2
    horizons = sorted({int(x) for x in str(args.horizons).split(",") if str(x).strip()})
    if not horizons or horizons[0] < 20:
        print("[refit] --horizons 需要 ≥20 的整数列表", file=sys.stderr)
        return 2
    ds = load_dataset(panel_path, Path(args.rules))
    feats = build_features(ds)
    bench = ds["bench"]
    bidx = {str(b["date"]): i for i, b in enumerate(bench)}
    scores_all = {d: {c["code"]: c["score"] for c in rows} for d, rows in ds["data"].items() if rows}
    fwd_by_h = {h: research.forward_excess(scores_all, ds["bars"], bench, h) for h in horizons}
    md = build_report(ds, feats, fwd_by_h, horizons, args.top, generated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    out_path = Path(args.out) if args.out else ROOT / "out" / "research" / f"评分归因与重构_{datetime.now():%Y%m%d}.md"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(md, encoding="utf-8")
    if not args.quiet:
        print(md)
    print(f"[refit] 报告已写入：{out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
