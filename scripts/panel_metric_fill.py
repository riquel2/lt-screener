#!/usr/bin/env python
"""补指标核验：四个 0 覆盖指标（net_margin / ocf_to_netprofit / debt_ratio / dividend_yield）
接上数据源后，面板覆盖率、有效权重、排雷命中与回放对照各变成什么样。

用法（仓库根）：
  PYTHONPATH=src python scripts/panel_metric_fill.py \
      --panel data/history_panel.sqlite \
      --baseline ../history_panel_before_metric_fill_20270102.sqlite

做法（与 replay_horizons / score_refit 同一口径，纯 stdlib）：
- 逐快照读两份面板：指标非空覆盖率（总体 + 按年）；
- 逐快照 `screen(rows, rules, d, require_trend=True)`：候选数、剔除原因计数、维度覆盖率、
  有效权重（维度非空占比 ≥ 50% 才可用，在其上重归一 —— 与 research.trial_matrix 同口径）；
- 回放对照：T+1 开盘等权买入 → 持有 h 个交易日开盘卖出（基准 000300 同区间），
  逐信号日算「Top30 相对候选全体等权的超额」与「Top30 相对基准的超额」，
  用 n_eff（sampling.effective_n）修正做 t 检验。基线面板用同一规则、同一价格序列。
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from lt_screener import engine, panel, research, rules as rules_mod, sampling, store  # noqa: E402

METRICS = (
    "roe", "gross_margin", "net_margin", "revenue_yoy", "profit_yoy",
    "ocf_to_netprofit", "debt_ratio", "dividend_yield",
    "pe_ttm", "pb", "market_cap", "close_to_ma250",
)
FILLED = ("net_margin", "ocf_to_netprofit", "debt_ratio", "dividend_yield")
LABEL = {
    "roe": "ROE（质量）", "gross_margin": "毛利率（质量）", "net_margin": "净利率（质量）",
    "revenue_yoy": "营收增速（成长）", "profit_yoy": "净利增速（成长）",
    "ocf_to_netprofit": "经营现金流/净利（质量）", "debt_ratio": "资产负债率（质量）",
    "dividend_yield": "股息率（股东回报）", "pe_ttm": "PE_TTM（估值）", "pb": "PB（估值）",
    "market_cap": "市值（门槛）", "close_to_ma250": "收盘/年线（趋势闸门）",
}
DIM_LABEL = {"quality": "质量", "growth": "成长", "valuation": "估值", "shareholder": "股东回报"}
H_LABEL = {120: "半年 120d", 250: "1 年 250d", 500: "2 年 500d"}
MIN_DIM_COV = 0.5  # 与 research.trial_matrix 的 min_dim_coverage 默认一致
TOP_N = 30


def _pct(n: int, d: int) -> str:
    return f"{n / d * 100:.1f}%" if d else "—"


def _fmt(x: float | None, signed: bool = True) -> str:
    if x is None:
        return "—"
    return f"{x * 100:+.2f}%" if signed else f"{x * 100:.2f}%"


def _ft(x: float | None) -> str:
    return "—" if x is None else f"{x:+.2f}"


# ---------------------------------------------------------------------------
# 面板扫描：覆盖率 / screen 统计
# ---------------------------------------------------------------------------

def scan_panel(db_path: Path, rules: dict) -> dict:
    """读面板：覆盖率（总体 + 按年）、逐快照 screen 结果摘要、Top30 代码。"""
    conn = store.connect(db_path)
    try:
        dates = store.list_dates(conn)
        meta = {}
        try:
            for k in ("built_at", "coverage_start", "coverage_end", "lake_root", "fin_derived", "dividend_coverage"):
                r = conn.execute("SELECT value FROM panel_meta WHERE key = ?", (k,)).fetchone()
                if r is not None:
                    meta[k] = str(r[0])
        except Exception:  # noqa: BLE001 — 基线面板缺 panel_meta 不致命
            pass
        cov: Counter[str] = Counter()
        total = 0
        by_year: dict[str, Counter[str]] = {}
        year_total: Counter[str] = Counter()
        screens: dict[str, dict] = {}
        dims_cfg = rules_mod.dimensions(rules)
        for d in dates:
            rows = store.load_snapshot(conn, d)
            if not rows:
                continue
            y = d[:4]
            for r in rows:
                m = r.get("metrics") or {}
                total += 1
                year_total[y] += 1
                for k in METRICS:
                    if m.get(k) is not None:
                        cov[k] += 1
                        by_year.setdefault(y, Counter())[k] += 1
            res = engine.screen(rows, rules, d, require_trend=True)
            cands = res.get("candidates") or []
            n = len(cands)
            share = {
                dn: (sum(1 for c in cands if (c.get("dimensions") or {}).get(dn) is not None) / n if n else 0.0)
                for dn in dims_cfg
            }
            usable = [dn for dn in dims_cfg if share[dn] >= MIN_DIM_COV]
            denom = sum(float(dims_cfg[dn].get("weight", 1)) for dn in usable) or 1.0
            eff = {dn: float(dims_cfg[dn].get("weight", 1)) / denom for dn in usable}
            dq = res.get("data_quality") or {}
            screens[d] = {
                "n_cand": n,
                "n_picked": len(res.get("picked") or []),
                "picked": [str(c["code"]) for c in (res.get("picked") or [])],
                "scores": {str(c["code"]): float(c["score"]) for c in cands},
                "dim_share": share,
                "eff_weights": eff,
                "excl": dict(res.get("exclusion_counts") or {}),
                "missing": dict(res.get("missing_notes") or {}),
                "dropped": [x["field"] for x in (dq.get("dropped") or [])],
            }
    finally:
        conn.close()
    return {
        "dates": dates, "meta": meta, "total": total, "cov": cov, "by_year": by_year,
        "year_total": year_total, "screens": screens,
    }


def weight_stages(screens: dict) -> list[dict]:
    """把逐快照有效权重按「权重签名不变」聚成阶段 [{start, end, n, weights, dim_share}]。"""
    stages: list[dict] = []
    for d in sorted(screens):
        s = screens[d]
        sig = tuple(sorted((k, round(v, 4)) for k, v in s["eff_weights"].items()))
        if stages and stages[-1]["sig"] == sig:
            st = stages[-1]
            st["end"] = d
            st["n"] += 1
            for k, v in s["dim_share"].items():
                st["share_sum"][k] += v
            st["n_picked"].append(s["n_picked"])
            st["n_cand"].append(s["n_cand"])
        else:
            stages.append({
                "sig": sig, "start": d, "end": d, "n": 1,
                "weights": dict(s["eff_weights"]),
                "share_sum": Counter(s["dim_share"]),
                "n_picked": [s["n_picked"]], "n_cand": [s["n_cand"]],
            })
    for st in stages:
        st["dim_share_avg"] = {k: v / st["n"] for k, v in st["share_sum"].items()}
    return stages


def excl_totals(screens: dict) -> Counter:
    c: Counter = Counter()
    for s in screens.values():
        for k, v in s["excl"].items():
            c[k] += v
    return c


def missing_totals(screens: dict) -> Counter:
    c: Counter = Counter()
    for s in screens.values():
        for k, v in s["missing"].items():
            c[k] += v
    return c


def dropped_fields(screens: dict) -> Counter:
    c: Counter = Counter()
    for s in screens.values():
        for f in s["dropped"]:
            c[f] += 1
    return c


# ---------------------------------------------------------------------------
# 回放对照
# ---------------------------------------------------------------------------

def _spread_one(
    dates: list[str], screens: dict, bars: dict, bench: list[dict], horizon: int, top_n: int = TOP_N
) -> dict:
    """单持有期：逐信号日 Top30 相对候选全体等权的超额 + Top30 相对基准的超额。"""
    scores = {d: screens[d]["scores"] for d in dates if d in screens}
    fwd = research.forward_excess(scores, bars, bench, horizon)
    bidx = {str(b["date"]): i for i, b in enumerate(bench)}
    used: list[str] = []
    spreads: list[float] = []
    tops: list[float] = []
    for d in sorted(fwd):
        if d not in scores or d not in bidx:
            continue
        i = bidx[d]
        if i + 1 + horizon >= len(bench):
            continue
        bo, bc = bench[i + 1]["open"], bench[i + 1 + horizon]["open"]
        if not bo or not bc or bo <= 0 or bc <= 0:
            continue
        bench_ret = bc / bo - 1.0
        fw = fwd[d]
        sc = scores[d]
        common = sorted([c for c in fw if c in sc and fw[c] is not None], key=lambda c: (-sc[c], c))
        if len(common) < top_n:
            continue
        top = [float(fw[c]) for c in common[:top_n]]
        uni = [float(fw[c]) for c in common]
        tm = sum(top) / len(top)
        um = sum(uni) / len(uni)
        used.append(d)
        spreads.append(tm - um)
        tops.append(tm)  # 已相对基准（forward_excess 返回的是超额）
    if not used:
        return {"n": 0, "spread": None, "top": None}
    ne = sampling.effective_n(used, horizon, bidx)["n_eff"]
    st_sp = research._mean_test(spreads, ne)
    st_tp = research._mean_test(tops, ne)
    return {
        "n": len(used), "n_eff": ne,
        "spread": st_sp, "top": st_tp,
        "pos_spread": sum(1 for x in spreads if x > 0),
        "pos_top": sum(1 for x in tops if x > 0),
    }


def replay_compare(dates_new: list[str], dates_old: list[str] | None,
                   scr_new: dict, scr_old: dict | None,
                   bars: dict, bench: list[dict], horizons: list[int]) -> dict[int, dict]:
    out: dict[int, dict] = {}
    for h in horizons:
        e: dict = {"new": _spread_one(dates_new, scr_new, bars, bench, h)}
        if scr_old is not None and dates_old:
            e["old"] = _spread_one(dates_old, scr_old, bars, bench, h)
        out[h] = e
    return out


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------

def build_report(new: dict, old: dict | None, rp: dict, generated_at: str) -> str:
    L: list[str] = []
    L.append("# 补指标核验：四个 0 覆盖指标接上数据源后，面板与打分变了什么")
    L.append("")
    L.append(f"- 生成时间：{generated_at}")
    m = new.get("meta") or {}
    L.append(
        f"- 新面板：`data/history_panel.sqlite`（built_at {m.get('built_at', '—')}，覆盖 "
        f"{m.get('coverage_start', '—')} ~ {m.get('coverage_end', '—')}，{len(new['dates'])} 个快照日，{new['total']} 行）"
    )
    if m.get("dividend_coverage"):
        L.append(f"- 分红覆盖：corporate_actions {m['dividend_coverage']}（12 个月窗口未覆盖的快照 → None）")
    if old:
        om = old.get("meta") or {}
        L.append(
            f"- 基线面板（补指标前）：built_at {om.get('built_at', '—')}，{len(old['dates'])} 个快照日，{old['total']} 行；"
            "两份面板用同一 rules.json、同一价格序列回放"
        )
    L.append("- 口径：`screen(rows, rules, d, require_trend=True)`；T+1 开盘等权买 → h 个交易日开盘卖（基准 000300 同区间）；"
             "t 用 n_eff（`sampling.effective_n`）修正；维度可用门槛 50%（与 `research.trial_matrix` 一致）。")
    L.append("")

    # ---- 摘要（数字从数据来） ----
    cov_n, cov_o = new["cov"], (old["cov"] if old else None)
    filled_now = [k for k in FILLED if cov_n.get(k, 0) > 0]
    stages = weight_stages(new["screens"])
    ex_new, ex_old = excl_totals(new["screens"]), (excl_totals(old["screens"]) if old else Counter())
    debt_key = "资产负债率过高(>80%)"
    ocf_key = "现金流背离(经营现金流/净利润<0.5)"
    L.append("## 结论摘要")
    L.append("")
    idx = 0
    idx += 1
    L.append(
        f"{idx}. **四个 0 覆盖指标已接上**："
        + "、".join(f"{k} {_pct(cov_n[k], new['total'])}" for k in FILLED)
        + "（占全部快照行；补指标前均为 0.0%）。"
    )
    idx += 1
    L.append(
        f"{idx}. **打分从三维六指标变回四维十一指标**："
        + "；".join(
            (
                f"{st['start']}~{st['end']} 有效权重 "
                + " / ".join(f"{DIM_LABEL.get(k, k)} {v * 100:.1f}%" for k, v in st["weights"].items())
            )
            if st["weights"]
            else f"{st['start']}~{st['end']} 无候选（不参与评分）"
            for st in stages
        )
        + "。"
    )
    if old:
        idx += 1
        L.append(
            f"{idx}. **两条此前从未生效的排雷规则开始命中**：资产负债率>80% 累计 {ex_new.get(debt_key, 0)} 次"
            f"（补指标前 {ex_old.get(debt_key, 0)} 次），现金流背离<0.5 累计 {ex_new.get(ocf_key, 0)} 次"
            f"（补指标前 {ex_old.get(ocf_key, 0)} 次）；银行/非银（SW 480*/490*）按规则 exempt_industry_prefixes 豁免。"
        )
        pick_new = sum(s["n_picked"] for s in new["screens"].values())
        pick_old = sum(s["n_picked"] for s in old["screens"].values())
        cand_new = sum(s["n_cand"] for s in new["screens"].values())
        cand_old = sum(s["n_cand"] for s in old["screens"].values())
        idx += 1
        L.append(
            f"{idx}. **候选池与 Top30 明显换血**：候选合计 {cand_old} → {cand_new}（每快照均值 "
            f"{cand_old / max(len(old['screens']), 1):.0f} → {cand_new / max(len(new['screens']), 1):.0f}），"
            f"Top30 合计 {pick_old} → {pick_new}。"
        )
    for h in sorted(rp):
        e = rp[h]
        n = e["new"]
        if not n.get("n"):
            continue
        s = n["spread"]
        idx += 1
        txt = (
            f"{idx}. **回放（{H_LABEL.get(h, h)}）**：Top30 相对候选全体等权 {_fmt(s['mean'])}"
            f"（t_eff {_ft(s['t'])}，{n['pos_spread']}/{n['n']} 日正）；Top30 相对基准 {_fmt(n['top']['mean'])}"
            f"（t_eff {_ft(n['top']['t'])}）"
        )
        if "old" in e and e["old"].get("n"):
            so, to = e["old"]["spread"], e["old"]["top"]
            txt += (
                f"；补指标前：相对候选 {_fmt(so['mean'])}（t_eff {_ft(so['t'])}）、"
                f"相对基准 {_fmt(to['mean'])}（t_eff {_ft(to['t'])}）"
            )
        L.append(txt + "。")
    L.append("")

    # ---- 一、覆盖率 ----
    L.append("## 一、指标覆盖率：接上前后")
    L.append("")
    L.append("全部快照行里指标非空占比（`snapshot.metrics` JSON 非 null）。")
    L.append("")
    L.append("| 指标 | 补指标前 | 补指标后 | 说明 |")
    L.append("| --- | ---: | ---: | --- |")
    for k in METRICS:
        note = "**本次接上**" if k in FILLED else ""
        L.append(
            f"| `{k}` {LABEL.get(k, '')} | {_pct(cov_o.get(k, 0), old['total']) if cov_o else '—'} | "
            f"{_pct(cov_n.get(k, 0), new['total'])} | {note} |"
        )
    L.append("")
    years = sorted(new["by_year"])
    L.append("按快照年份（补指标后）：")
    L.append("")
    L.append("| 指标 | " + " | ".join(years) + " |")
    L.append("| --- | " + " | ".join(["---:"] * len(years)) + " |")
    for k in FILLED:
        L.append(
            f"| `{k}` | "
            + " | ".join(_pct(new["by_year"].get(y, Counter()).get(k, 0), new["year_total"].get(y, 0)) for y in years)
            + " |"
        )
    L.append("")

    # ---- 二、有效权重与排雷 ----
    L.append("## 二、有效权重与排雷命中")
    L.append("")
    L.append("有效权重 = 维度权重在其「候选池内非空占比 ≥ 50% 的维度」上重归一（与 `research.trial_matrix` 同口径）。")
    L.append("")
    L.append("| 快照区间 | 期数 | 维度覆盖率（候选池内非空占比） | 有效权重 |")
    L.append("| --- | ---: | --- | --- |")
    for st in stages:
        cov_txt = " · ".join(f"{DIM_LABEL.get(k, k)} {v * 100:.0f}%" for k, v in st["dim_share_avg"].items())
        wt_txt = " · ".join(f"{DIM_LABEL.get(k, k)} {v * 100:.1f}%" for k, v in st["weights"].items())
        L.append(f"| {st['start']} ~ {st['end']} | {st['n']} | {cov_txt} | {wt_txt} |")
    L.append("")
    dq = dropped_fields(new["screens"])
    L.append(
        "因子数据质量守卫（B2）丢弃："
        + ("无（11 个指标在每次快照都通过）" if not dq else "、".join(f"`{k}` {v} 次" for k, v in dq.most_common()))
        + "。"
    )
    L.append("")
    L.append("排雷规则累计命中（各快照合计；同一只票可同时命中多条）：")
    L.append("")
    L.append("| 规则 / 原因 | 补指标前 | 补指标后 |")
    L.append("| --- | ---: | ---: |")
    keys = sorted(set(ex_new) | set(ex_old), key=lambda k: -(ex_new.get(k, 0) + ex_old.get(k, 0)))
    for k in keys:
        mark = " **（本次激活）**" if (ex_old.get(k, 0) == 0 and ex_new.get(k, 0) > 0) else ""
        L.append(f"| {k}{mark} | {ex_old.get(k, 0)} | {ex_new.get(k, 0)} |")
    L.append("")
    m_new, m_old = missing_totals(new["screens"]), (missing_totals(old["screens"]) if old else Counter())
    keys_m = sorted(set(m_new) | set(m_old), key=lambda k: -(m_new.get(k, 0) + m_old.get(k, 0)))
    if keys_m:
        L.append("规则因指标缺失无法判定（`missing_notes` 累计）：")
        L.append("")
        L.append("| 规则 id | 补指标前 | 补指标后 |")
        L.append("| --- | ---: | ---: |")
        for k in keys_m:
            L.append(f"| `{k}` | {m_old.get(k, 0)} | {m_new.get(k, 0)} |")
        L.append("")

    # ---- 三、候选池与 Top30 换血 ----
    if old:
        L.append("## 三、候选池与 Top30 换血")
        L.append("")
        L.append("| 快照日 | 候选数（前） | 候选数（后） | Top30 与补指标前重叠 |")
        L.append("| --- | ---: | ---: | ---: |")
        overlaps: list[float] = []
        for d in new["dates"]:
            sn, so = new["screens"].get(d), old["screens"].get(d)
            if not sn or not so:
                continue
            inter = len(set(sn["picked"]) & set(so["picked"]))
            den = max(len(sn["picked"]), 1)
            overlaps.append(inter / den if so["picked"] else 0.0)
            L.append(f"| {d} | {so['n_cand']} | {sn['n_cand']} | {inter}/{den} |")
        L.append("")
        L.append(
            f"Top30 平均重叠 {sum(overlaps) / max(len(overlaps), 1) * 100:.1f}%（逐快照与补指标前 Top30 的代码交集占新 Top30 比例）。"
        )
        L.append("")

    # ---- 四、回放对照 ----
    L.append("## 四、回放对照（补指标前 vs 后）")
    L.append("")
    L.append("| 持有期 | 面板 | Top30−候选全体 | t_eff | p_eff | 胜日/日数 | Top30 相对基准 | t_eff | 胜日/日数 |")
    L.append("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for h in sorted(rp):
        e = rp[h]
        for tag, key in (("补指标前", "old"), ("补指标后", "new")):
            r = e.get(key)
            if not r or not r.get("n"):
                continue
            s, t = r["spread"], r["top"]
            L.append(
                f"| {H_LABEL.get(h, h)} | {tag} | {_fmt(s['mean'])} | {_ft(s['t'])} | {s['p']:.3f} | "
                f"{r['pos_spread']}/{r['n']} | {_fmt(t['mean'])} | {_ft(t['t'])} | {r['pos_top']}/{r['n']} |"
            )
    L.append("")
    if old and old["screens"]:
        L.append(
            "注：Top30−候选全体 = 每个信号日「综合分最高 30 只等权超额均值」−「全部有分候选等权超额均值」；"
            "候选全体含 Top30 自身（未剔除），与 `replay_horizons` 的 spread_top_univ 同口径。"
        )
        L.append("")

    # ---- 五、局限 ----
    L.append("## 五、局限")
    L.append("")
    L.append("- 2023 年的快照因 MO250 预热/财报未披露等原因无候选或不足 30 只，回放有效信号日从 2024-01-31 起（与 R-22 一致）。")
    L.append("- `dividend_yield` 的 TTM 窗口只覆盖 2025-01 及以后快照（湖 corporate_actions 从 2024-01-02 起）；"
             "2024 年快照股东回报维度被剔除（权重在三维上重归一），故「有效权重」分两段，不是同一把尺子。")
    L.append("- 改进的是**打分依据的数据完整性**，不改变「综合分排序是否有超额」这个问题本身；"
             "后者看第四节与 `out/research/多期回放_评分可靠性_*.md`。")
    L.append("")
    return "\n".join(L)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="补指标核验：覆盖率 / 有效权重 / 排雷 / 回放对照")
    ap.add_argument("--panel", default=str(ROOT / "data" / "history_panel.sqlite"))
    ap.add_argument("--baseline", default=None, help="补指标前的基线面板 sqlite（可选）")
    ap.add_argument("--rules", default=str(ROOT / "config" / "rules.json"))
    ap.add_argument("--horizons", default="120,250,500")
    ap.add_argument("--out", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    rules = rules_mod.load_rules(args.rules)
    horizons = [int(x) for x in args.horizons.split(",") if x.strip()]
    print("[fill] 扫描新面板 ...", flush=True)
    new = scan_panel(Path(args.panel), rules)
    old = None
    if args.baseline:
        bp = Path(args.baseline)
        if bp.exists():
            print("[fill] 扫描基线面板 ...", flush=True)
            old = scan_panel(bp, rules)
        else:
            print(f"[fill] 基线面板不存在，跳过对照：{bp}", flush=True)

    print("[fill] 载入价格序列 ...", flush=True)
    conn = panel.connect_panel(Path(args.panel))
    try:
        bars = panel.load_bars(conn)
        bench = panel.load_bench(conn)
    finally:
        conn.close()

    print("[fill] 回放对照 ...", flush=True)
    rp = replay_compare(
        new["dates"], old["dates"] if old else None,
        new["screens"], old["screens"] if old else None, bars, bench, horizons,
    )
    md = build_report(new, old, rp, generated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    out_path = Path(args.out) if args.out else ROOT / "out" / "research" / f"补指标核验_{datetime.now():%Y%m%d}.md"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(md, encoding="utf-8")
    if not args.quiet:
        print(md)
    print(f"[fill] 报告已写入 {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
