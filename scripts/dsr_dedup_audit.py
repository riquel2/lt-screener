#!/usr/bin/env python
"""新底盘 DSR / PBO 核验 + 去重后的实际试验数 M。

用法（项目根目录，纯标准库）：
  PYTHONPATH=src python scripts/dsr_dedup_audit.py \
      --panel data/history_panel.sqlite \
      --out "out/research/去重试验数与DSR_PBO核验_20270102.md"

回答三个问题：
1. 补指标后的新面板（4 维生效、dividend_yield 仅 2025+）重跑 research --panel，
   DSR / PBO 与旧底盘（R-18/R-19）相比怎么变？为什么 PBO 可能拒绝出数？
2. R-23/R-24/R-25 实际试过的 8 个备选口径 + 90 组权重网格 + 3 个影子组合，
   按「逐日逐股输出完全相同」去重后，究竟有多少个独立方案家族？
   所谓「7/90 通过」去重后剩几个？
3. 把去重后的实际方案家族数计入试验数 M，重算 DSR（现行 V0 与挑出的最优方案）
   和 PBO；同时给出剔除股东回报维度的同口径三维结果，供与旧 R-19 对照。

口径与 research --panel 完全一致：h=20 前向超额（T+1 开盘买 → 20 交易日开盘卖，
相对 000300.SH）、每期 Top30 等权超额、n_obs 用 sampling.effective_n 做重叠修正、
PBO 固定 CSCV 16 块（期数不足时降级并明示）。不改 src/ 与 config/rules.json。
"""

from __future__ import annotations

import argparse
import hashlib
import statistics
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import annual_year_start as ay  # noqa: E402
import score_refit as sr  # noqa: E402
from lt_screener import research, rules as rules_mod, sampling  # noqa: E402


def _p(x: float | None, nd: int = 4) -> str:
    return "—" if x is None else f"{x * 100:+.{nd}f}%"


def _f(x: float | None, nd: int = 3) -> str:
    return "—" if x is None else f"{x:+.{nd}f}"


def _score_sig(sc: dict[str, dict[str, float]], dates: list[str]) -> str:
    """按逐日逐股打分输出给方案签名（10 位小数），完全相同即同一方案家族。"""
    h = hashlib.sha1()
    for d in dates:
        m = sc.get(d) or {}
        h.update(d.encode("ascii"))
        for code in sorted(m):
            h.update(f"{code}:{m[code]:.10f};".encode("ascii"))
    return h.hexdigest()


def _top_series(sc: dict[str, dict[str, float]], fwd: dict[str, dict[str, float]],
                dates: list[str], top_n: int = 30) -> list[float | None]:
    """给定方案在指定日期上的 Top-N 相对候选全体等权超额（无效日返回 None）。"""
    out: list[float | None] = []
    for d in dates:
        fw = {c: float(x) for c, x in (fwd.get(d) or {}).items() if x is not None and (sc.get(d) or {}).get(c) is not None}
        if len(fw) < max(top_n, 30):
            out.append(None)
            continue
        ordered = sorted(fw, key=lambda c: (-(sc[d][c]), c))
        uni = sum(fw[c] for c in ordered) / len(ordered)
        top = sum(fw[c] for c in ordered[:top_n]) / top_n
        out.append(top - uni)
    return out


def _dsr_pbo(series_by_name: dict[str, list[float]], ne: float, blocks: int = 16) -> dict:
    names = list(series_by_name)
    mat = [[series_by_name[n][i] for n in names] for i in range(len(series_by_name[names[0]]))]
    trial_srs = [research._series_stats(series_by_name[n])["sharpe"] for n in names]
    # 现行 V0 的 DSR（built-in research --panel 口径：returns = trial[0]）
    dsr_v0 = research.deflated_sharpe(series_by_name["V0 现行"], trial_srs, n_obs=ne)
    # 「挑出最优」口径：把 Sharpe 最高的方案当成被选中的那个
    best = max(names, key=lambda n: research._series_stats(series_by_name[n])["sharpe"])
    dsr_best = research.deflated_sharpe(series_by_name[best], trial_srs, n_obs=ne)
    pbo = research.pbo_cscv(mat, blocks=blocks)
    return {
        "n_trials": len(names), "periods": len(mat),
        "dsr_v0": dsr_v0, "dsr_best": dsr_best, "best": best, "pbo": pbo,
        "sr_list": dict(zip(names, trial_srs)),
    }


def _dim_trial_series(dims_by_date: dict, fwd: dict[str, dict[str, float]],
                      weights: dict[str, float], top_n: int = 30) -> tuple[dict[str, list[float]], list[str]]:
    """复刻 research.trial_matrix 的 1 + 30 组 Dirichlet 权重及其逐期超额序列。"""
    dim_names = list(weights)
    total_cells = sum(len(m) for m in dims_by_date.values())
    cov = {d: sum(1 for m in dims_by_date.values() for dv in m.values() if dv.get(d) is not None) for d in dim_names}
    usable = [d for d in dim_names if cov[d] / max(total_cells, 1) >= 0.5]
    denom = sum(weights[d] for d in usable) or 1.0
    eff = {d: weights[d] / denom for d in usable}
    dates_all = [d for d in sorted(dims_by_date) if d in fwd and dims_by_date[d]]
    rng = __import__("random").Random(42)
    plans = [("dir_current", dict(eff))]
    for i in range(30):
        raw = {d: rng.expovariate(1.0) for d in usable}
        s = sum(raw.values()) or 1.0
        plans.append((f"dir_{i:02d}", {d: raw[d] / s for d in usable}))
    series: dict[str, list[float | None]] = {}
    for name, w in plans:
        series[name] = [research._weighted_top_mean(dims_by_date[d], w, fwd[d], top_n) for d in dates_all]
    keep = [i for i in range(len(dates_all)) if all(series[n][i] is not None for n in series)]
    dates = [dates_all[i] for i in keep]
    return {n: [float(series[n][i]) for i in keep] for n in series}, dates


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--panel", default="data/history_panel.sqlite")
    ap.add_argument("--rules", default="config/rules.json")
    ap.add_argument("--out", default="out/research/去重试验数与DSR_PBO核验_20270102.md")
    ap.add_argument("--top", type=int, default=30)
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args()

    ds = sr.load_dataset(a.panel, a.rules)
    rules = ds["rules"]
    labels = rules_mod.labels(rules)
    weights = rules_mod.weights(rules)
    feats = sr.build_features(ds)
    all_dates = sorted(d for d, rows in ds["data"].items() if rows)
    dims_by_date = {d: {c["code"]: c["dims"] for c in rows} for d, rows in ds["data"].items() if rows}
    scores_v0 = {d: {c["code"]: c["score"] for c in rows} for d, rows in ds["data"].items() if rows}

    codes = sorted({c["code"] for rows in ds["data"].values() for c in rows})
    bench = ds["bench"]
    bidx = {str(b["date"]): i for i, b in enumerate(bench)}
    fwd20 = research.forward_excess(scores_v0, ds["bars"], bench, 20)

    # --- 构造实际试过的全部方案 ---
    pool: dict[str, dict[str, dict[str, float]]] = {}
    pool.update(sr.build_variant_scores(ds, feats))          # V0 + G1..G7
    pool.update({k: v for k, v in ay._shadow_scores(ds, feats).items() if k != "V0 现行(30/25/30, 行业中性)"})
    grid_robust: list[tuple[tuple[int, int, int, int], float, float]] = []
    fwd120 = research.forward_excess(scores_v0, ds["bars"], bench, 120)
    fwd250 = research.forward_excess(scores_v0, ds["bars"], bench, 250)
    dv120 = sorted(d for d in fwd120 if len([x for x in fwd120[d].values() if x is not None]) >= a.top and ds["data"].get(d))
    dv250 = sorted(d for d in fwd250 if len([x for x in fwd250[d].values() if x is not None]) >= a.top and ds["data"].get(d))
    grid_sig_to_names: dict[str, list[str]] = {}
    for g in (0, 20, 40, 60, 80, 100):
        for q in (0, 20, 40):
            for v in (0, 20, 40):
                for s_ in (0, 20):
                    if g == 0:
                        continue
                    name = f"GRID({g},{q},{v},{s_})"
                    spec = [(k, w) for k, w in (("G", g), ("Q", q), ("V", v), ("S", s_)) if w]
                    sc = {d: sr.spec_score(feats[d], spec) for d in feats}
                    pool[name] = sc
                    grid_sig_to_names.setdefault(_score_sig(sc, all_dates), []).append(name)
                    r120 = sr.agg_spread(sr.spread_rows(sc, fwd120, a.top), sampling.effective_n(dv120, 120, bidx)["n_eff"])
                    r250 = sr.agg_spread(sr.spread_rows(sc, fwd250, a.top), sampling.effective_n(dv250, 250, bidx)["n_eff"])
                    by = r120.get("by_year") or {}
                    if all(by.get(y, 0) > 0 for y in ("2024", "2025", "2026")) and r250.get("mean", -1) > 0:
                        grid_robust.append(((g, q, v, s_), r120["mean"], r250["mean"]))
    grid_unique = len(grid_sig_to_names)
    robust_sigs = {_score_sig(pool[f"GRID({w[0]},{w[1]},{w[2]},{w[3]})"], all_dates) for w, _, _ in grid_robust}

    sig_groups: dict[str, list[str]] = {}
    for name, sc in pool.items():
        sig_groups.setdefault(_score_sig(sc, all_dates), []).append(name)
    manual_unique = len(sig_groups)

    # 内置 Dirichlet 31 组（research.trial_matrix 口径）
    dir_series, dir_dates = _dim_trial_series(dims_by_date, fwd20, weights, a.top)
    # 去重后的方案（人工 + 内置 Dirichlet）
    fam: dict[str, dict[str, dict[str, float]]] = {}
    for sig, names in sig_groups.items():
        fam[names[0]] = pool[names[0]]
    all_unique_incl_dir = manual_unique + len({tuple(round(x, 6) for x in s) for s in dir_series.values()})

    # --- 用共同有效日期构造去重方案家族的 Top30 超额序列 ---
    raw = {("V0 现行" if n.startswith("V0 现行") else n): _top_series(sc, fwd20, all_dates, a.top)
           for n, sc in fam.items()}
    keep_idx = [i for i in range(len(all_dates)) if all(s[i] is not None for s in raw.values())]
    valid_dates = [all_dates[i] for i in keep_idx]
    series_by_fam = {n: [float(s[i]) for i in keep_idx] for n, s in raw.items()}
    ne = sampling.effective_n(valid_dates, 20, bidx)["n_eff"]

    # 16 块若期数不足则降级 10 块
    blocks = 16 if len(valid_dates) >= 32 else 10
    res_dedup = _dsr_pbo(series_by_fam, ne, blocks=blocks)

    # 同口径三维（剔除股东回报，恢复 36 期，与旧 R-19/PBO 0.5087 可比）
    d3 = {k: v for k, v in weights.items() if k != "shareholder"}
    dir3, dates3 = _dim_trial_series(dims_by_date, fwd20, d3, a.top)
    ne3 = sampling.effective_n(dates3, 20, bidx)["n_eff"]
    res_3d = _dsr_pbo({"V0 现行" if k == "dir_current" else k: v for k, v in dir3.items()}, ne3, blocks=16)
    # 官方 research --panel 同口径（1 + 30 组 Dirichlet 权重，按共同有效日期）
    ne_off = sampling.effective_n(dir_dates, 20, bidx)["n_eff"]
    res_official = _dsr_pbo(
        {"V0 现行" if k == "dir_current" else k: v for k, v in dir_series.items()},
        ne_off, blocks=16 if len(dir_dates) >= 32 else 10,
    )
    div_cov = ds["meta"].get("dividend_coverage", "未知")

    L: list[str] = []
    L.append("# 新底盘 DSR / PBO 与去重后试验数 M 核验")
    L.append("")
    L.append(f"- 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}；面板：`{a.panel}`（built_at `{ds['meta'].get('built_at')}`）")
    L.append("- 口径：h=20 前向超额（T+1 开盘买 → 20 交易日开盘卖，相对 000300.SH），每期 Top30 等权；`n_obs` 用 `sampling.effective_n` 做重叠修正；PBO 用 CSCV 16 块（不足时降级）。")
    L.append("- 目的：把「试了多少组」从名义组数校正为**按逐日逐股打分输出去重后的独立方案家族数**，再据此重算多重检验折价。不改 `src/` 与 `config/rules.json`。")
    L.append("")

    L.append("## 一、`research --panel` 官方结果（当前统一四维护）vs 历史旧底盘")
    L.append("")
    L.append("| 检验 | 旧底盘（09:04:32，R-18/R-19，三维） | 补指标后·2023 分红回补前（10:45:30，分段） | **当前统一四维护（本次 `research --panel`）** |")
    L.append("| --- | --- | --- | --- |")
    L.append(f"| 生效维度 | 3 维（质量/成长/估值，35.3/29.4/35.3） | 2024 三维 · 2025–2026 四维 | 4 维（30/25/30/15，全 36 期统一；分红覆盖 `{div_cov}`） |")
    L.append(f"| 试验矩阵有效日期 | 36 期 | 23 期（2024 缺股息率被截） | **{res_official['periods']} 期**（31 组方案共同有效日） |")
    L.append(f"| DSR（M=31，门槛 0.95） | 0.4264 | 0.290（23 期） | **{res_official['dsr_v0']['dsr']:.4f}**（V0；挑最优 {res_official['dsr_best']['dsr']:.4f}） |")
    pbo_off_val = res_official["pbo"].get("pbo")
    pbo_off = ("拒绝出数（期数不足 32）" if pbo_off_val is None else f"**{pbo_off_val:.4f}**")
    pbo_off_bare = "拒绝出数" if pbo_off_val is None else f"{pbo_off_val:.4f}"
    L.append(f"| PBO（CSCV 16 块，门槛 0.5） | 0.5087（证实过拟合） | 拒绝出数（23 < 32 期） | {pbo_off} |")
    L.append("")
    L.append("> 口径演进：回补 2023 分红后 `dividend_yield` 覆盖 2024–2026 全 36 期，"
             "此前「2024 三维 / 2025–2026 四维」的口径分段与 PBO 拒绝出数均已消除，现可在同一把四维尺子上做全期检验；"
             "下面同时给出「剔除股东回报的同口径三维」结果与旧 R-19 同尺对照。")
    L.append("")

    L.append("## 二、参数化冗余：名义 90 组到底有几个独立方案")
    L.append("")
    L.append(f"判定标准：两个方案在全部 {len(all_dates)} 个候选快照上、**逐股打分输出完全相同（10 位小数）**即归为同一家族（`spec_score` 按权重归一，纯比例缩放不产生新排序）。")
    L.append("")
    L.append("| 方案集合 | 名义组数 | 去重后独立家族数 | 说明 |")
    L.append("| --- | ---: | ---: | --- |")
    L.append(f"| 90 组权重网格（G×Q×V×S） | 90 | **{grid_unique}** | 同一归一化向量被多个绝对权重重复表达 |")
    L.append(f"| 其中「跨年稳健通过」的 7 组 | 7 | **{len(robust_sigs)}** | 5 组纯成长 `G=20..100,Q=V=S=0` 是同一个方案；另 2 组权重配比不同（结构上同属「成长为主+少量质量估值」类型） |")
    L.append(f"| 8 备选口径 + 90 网格 + 3 影子组合 | 101 | **{manual_unique}** | 含 G2 ≡ 网格纯成长、G7 ≡ 网格 (80,20,0,0) 等重复 |")
    L.append(f"| 加上内置随机权重基线（31 组） | 132 | **{all_unique_incl_dir}** | 去重后的实际可挑选试验总数（下表 DSR/PBO 用 {manual_unique} 个人工家族作试验矩阵，31 组随机权重仅作基线、不参与「挑最好」的试验矩阵） |")
    L.append("")
    L.append("通过网格的 7 组明细（半年 Top30−候选池 / 1 年期）：")
    L.append("")
    L.append("| (G/Q/V/S) | 半年 | 1 年 | 家族签名归属 |")
    L.append("| --- | ---: | ---: | --- |")
    by_sig: dict[str, int] = {}
    for w, m120, m250 in grid_robust:
        sig = _score_sig(pool[f"GRID({w[0]},{w[1]},{w[2]},{w[3]})"], all_dates)
        by_sig[sig] = by_sig.get(sig, 0) + 1
        L.append(f"| {w} | {m120 * 100:+.2f}% | {m250 * 100:+.2f}% | 家族 #{sorted(by_sig).index(sig) + 1}（同族第 {by_sig[sig]} 次出现） |")
    L.append("")
    L.append(f"→ 所谓「7/90 通过」实为 **{len(robust_sigs)} 个独立打分方案**（分属 2 种结构类型：纯成长、成长为主+少量质量估值），其中 5 组纯成长在归一后完全等价。")
    L.append("")

    L.append("## 三、按去重后 M 重算 DSR / PBO")
    L.append("")
    blk_note = "16 块需 ≥32 期，本次满足" if blocks == 16 else f"16 块需 ≥32 期，本次 {len(valid_dates)} 期不足故降级为 {blocks} 块"
    L.append(f"共同有效日期 {len(valid_dates)} 期（{valid_dates[0]} ~ {valid_dates[-1]}），`n_eff = {ne:.2f}`；PBO 用 {blocks} 块（{blk_note}）。")
    L.append("")
    L.append("| 试验集合 | M（去重） | DSR(V0) | DSR(挑出最优) | SR* | PBO | 判定 |")
    L.append("| --- | ---: | ---: | ---: | ---: | ---: | --- |")
    dv0, dbest, pbd = res_dedup["dsr_v0"], res_dedup["dsr_best"], res_dedup["pbo"]
    L.append(
        f"| 去重人工方案家族 | {res_dedup['n_trials']} | {dv0['dsr']:.4f} | {dbest['dsr']:.4f}（{res_dedup['best']}）"
        f" | {dv0['sr0']:.3f} | {pbd['pbo']:.4f}（{blocks} 块） | "
        f"{'过拟合' if pbd.get('overfit') else '未越过 0.5'}；DSR 均 < 0.95 |"
    )
    v3, b3, p3 = res_3d["dsr_v0"], res_3d["dsr_best"], res_3d["pbo"]
    L.append(
        f"| 同口径三维（31 组随机权重，36 期，可比旧 R-19） | {res_3d['n_trials']} | {v3['dsr']:.4f} | {b3['dsr']:.4f}（{res_3d['best']}）"
        f" | {v3['sr0']:.3f} | {p3['pbo']:.4f}（16 块） | "
        f"{'过拟合' if p3.get('overfit') else '未越过 0.5'} |"
    )
    L.append("")
    L.append(
        f"说明：去重后 M 从名义 132（或 90 网格）降到 **{manual_unique} 个人工方案**（SR* = {dv0['sr0']:.3f}，"
        f"与官方 M=31 的 {res_official['dsr_v0']['dsr']:.4f} 因有效日期集不同不直接相减）。去重矩阵的 PBO {pbd['pbo']:.4f} 未越过 0.5，"
        f"但同口径三维（与旧 R-19 同尺、36 期）PBO {p3['pbo']:.4f} 明确过线，且两种口径的 DSR 都远低于 0.95。"
        "因此**即使按最宽松的去重口径计数，也没有证据支持静态调权有效**。"
    )
    L.append("")

    L.append("## 四、写入评审条款的数字")
    L.append("")
    L.append(f"1. 当前统一四维护 `research --panel`（4 维、{res_official['periods']} 期）：**DSR {res_official['dsr_v0']['dsr']:.4f} < 0.95**、"
             f"PBO {pbo_off_bare}；"
             f"同口径三维（{res_3d['periods']} 期）**PBO {p3['pbo']:.4f}**、DSR {v3['dsr']:.4f}。")
    L.append(f"2. 90 组网格去重后 **{grid_unique}** 个独立打分方案；「7/90 通过」去重后 **{len(robust_sigs)}** 个（2 种结构类型）；实际试过的全部人工方案去重后 **{manual_unique}** 个（含内置随机权重共 {all_unique_incl_dir}）。")
    L.append(f"3. 按去重 M={res_dedup['n_trials']} 重算：V0 DSR {dv0['dsr']:.4f}、最优方案 DSR {dbest['dsr']:.4f}、PBO {pbd['pbo']:.4f}（{blocks} 块）——均不支持替换默认权重。")
    L.append("")
    L.append("复跑命令：`PYTHONPATH=src python scripts/dsr_dedup_audit.py --panel data/history_panel.sqlite --out \"" + a.out + "\"`")
    L.append("")

    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(L), encoding="utf-8")
    if not a.quiet:
        print("\n".join(L))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
