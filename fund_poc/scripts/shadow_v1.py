"""主动权益影子组合 v1 —— 首期基线（2027-01-02）。

纪律（与股票端影子台账对齐，预注册、不回测调参）：
    - 回放池掩码（归因）：剔除 split_mechanism_unverified / merger_suspension_etf /
      FETCH/BUILD_FAIL；不补默认值。
    - 集中度池掩码（coverage）：仅 bucket=shadow_pool（coverage>=0.5）参与集中度/换手。
    - 双掩码交集（33 只）为影子组合 v1 池，等权 1/33，季末调仓。
    - 基准：沪深300（sh000300，新浪日线缓存）。

产出：
    - 回放冒烟（2019→2026-12-31，仅验证管线可算，明确标注非选基信号）
    - 首期基线 shadow_v1_entries.csv（入选名单/权重/规模观测/集中度观测）
    - shadow_v1_baseline.md 汇总（对照基准 + 告警；换手首期记 None）
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
OUT_DIR = HERE.parent / "out"
sys.path.insert(0, str(HERE))
from holdings_guard import load_full_holdings  # noqa: E402
from poc_universe_v1 import as_of  # noqa: E402

REPLAY_EXCLUDE = {"split_mechanism_unverified", "merger_suspension_etf", "FETCH/BUILD_FAIL"}
BT_START, BT_END = "2019-01-01", "2026-12-31"
TOP5_CONC_ALERT = 0.70  # 最新全量期前五大占比合计告警线（集中度池中位数口径）


def build_pools() -> tuple[list[str], list[str], list[str]]:
    """三掩码：回放池（归因）∩ 集中度池（coverage）∩ PIT 可申购池（宇宙表）。

    PIT 实例（首跑抓出）：017419 清盘基金 coverage=100% 且归因 clean，
    前两掩码都拦不住——只有宇宙表 as_of 能把 delisted_before 剔除。"""
    rep = pd.read_csv(OUT_DIR / "full_holdings_coverage_v2.csv", dtype={"fund_code": str})
    r = pd.read_csv(OUT_DIR / "residual_attribution.csv", dtype={"fund_code": str})
    att = dict(zip(r["fund_code"], r["attribution"]))
    replay = [c for c, v in att.items() if v not in REPLAY_EXCLUDE]
    conc_pool = set(rep[rep["bucket"] == "shadow_pool"]["fund_code"])

    snap = pd.read_csv(OUT_DIR / "universe_snapshot.csv", dtype={"基金代码": str})
    snap_ts = json.loads((OUT_DIR / "universe_meta.json").read_text(encoding="utf-8"))["fetched_at"]
    registry = json.loads((HERE.parent / "lifecycle_registry.json").read_text(encoding="utf-8"))
    asof = pd.Timestamp.today().strftime("%Y-%m-%d")
    pit = as_of(snap, snap_ts, registry, asof)
    active = set(pit[pit["lifecycle_status"] == "active"]["基金代码"])
    pool = sorted(set(replay) & conc_pool & active)
    return pool, replay, active


def load_returns(pool: list[str]) -> pd.DataFrame:
    """复权日收益宽表（对齐基准交易日历；净值未公布日视为 0 收益，口径注明）。"""
    bench = pd.read_csv(OUT_DIR / "benchmark_000300_sina.csv", parse_dates=["date"])
    cal = pd.DatetimeIndex(sorted(bench.loc[bench["date"].between(BT_START, BT_END), "date"]))
    cols = {}
    for code in pool:
        d = pd.read_csv(OUT_DIR / f"adj_nav_{code}.csv", parse_dates=["净值日期"])
        w = d.set_index("净值日期")["adj_wealth"].sort_index()
        w = w[(w.index >= BT_START) & (w.index <= BT_END)]
        ret = w.pct_change()
        ret.index = ret.index.normalize()
        ret = ret[ret.index.isin(cal)]  # 非交易日净值日（极少）剔除
        cols[code] = ret.reindex(cal).fillna(0.0)  # 交易日无净值 -> 视为持平
    return pd.DataFrame(cols, index=cal)


def quarter_ends(cal: pd.DatetimeIndex) -> list[pd.Timestamp]:
    s = pd.Series(cal)
    return sorted({g.max() for _, g in s.groupby([cal.year, cal.quarter])})[:-1]


def backtest_smoke(rets: pd.DataFrame, bench: pd.Series) -> dict:
    """等权全池回放（池常驻，无调仓动作）。仅管线冒烟：无选基信号、无容量约束，
    不得用于评估选基能力。"""
    cal = rets.index
    port = rets.mean(axis=1)
    port_wealth = (1 + port).cumprod()
    bench_ret = bench.pct_change().reindex(cal).fillna(0.0)
    bench_wealth = (1 + bench_ret).cumprod()
    excess = port - bench_ret

    def mdd(w: pd.Series) -> float:
        return float((w / w.cummax() - 1).min())

    n_years = (cal[-1] - cal[0]).days / 365.25
    return {
        "period": f"{cal[0].date()} -> {cal[-1].date()}",
        "port_total_ret": float(port_wealth.iloc[-1] - 1),
        "bench_total_ret": float(bench_wealth.iloc[-1] - 1),
        "excess_total_pp": float((port_wealth.iloc[-1] - 1) * 100 - (bench_wealth.iloc[-1] - 1) * 100),
        "port_ann_vol": float(port.std() * np.sqrt(244)),
        "bench_ann_vol": float(bench_ret.std() * np.sqrt(244)),
        "port_mdd": mdd(port_wealth),
        "bench_mdd": mdd(bench_wealth),
        "monthly_win_rate": float((excess.resample("ME").sum() > 0).mean()),
        "corr": float(port.corr(bench_ret)),
        "n_years": n_years,
    }


def concentration_obs(pool: list[str]) -> pd.DataFrame:
    """最新非截断全量期的集中度观测（只读守卫入口）。"""
    full = load_full_holdings()
    full = full[full["fund_code"].isin(pool)]
    full["占净值比例"] = pd.to_numeric(full["占净值比例"], errors="coerce")
    key = ["fund_code", "季度"]
    obs = []
    for code, g in full.groupby("fund_code"):
        g = g.sort_values("季度")
        latest_q = g["季度"].iloc[-1]
        sub = g[g["季度"] == latest_q]
        top5 = sub["占净值比例"].nlargest(5).sum() / 100
        p = sub["占净值比例"].dropna() / 100
        hhi = float((p ** 2).sum()) if len(p) else float("nan")
        obs.append({"fund_code": code, "latest_full_period": latest_q,
                    "n_stocks": len(sub), "top5_sum": round(top5, 3),
                    "hhi": round(hhi, 4)})
    return pd.DataFrame(obs)


def scale_obs(pool: list[str]) -> pd.DataFrame:
    led = pd.read_csv(OUT_DIR / "scale_ledger.csv", dtype={"fund_code": str})
    led = led[led["fund_code"].isin(pool)]
    latest_q = led["quarter"].max()
    sub = led[led["quarter"] == latest_q]
    return sub[["fund_code", "quarter", "scale_yi", "mom_pct",
                "anomaly_class"]].reset_index(drop=True)


def main() -> int:
    pool, replay, active = build_pools()
    print(f"PIT 三掩码池 {len(pool)} 只（回放池 {len(replay)} ∩ 集中度池 ∩ PIT active {len(active)}）")

    # ---- 回放冒烟 ----
    rets = load_returns(pool)
    bench = pd.read_csv(OUT_DIR / "benchmark_000300_sina.csv", parse_dates=["date"])
    bench = bench.set_index("date")["close"]
    bt = backtest_smoke(rets, bench)
    print("回放冒烟（管线验证，非选基信号）:")
    for k, v in bt.items():
        print(f"  {k}: {v if not isinstance(v, float) else round(v, 4)}")
    rets.to_csv(OUT_DIR / "shadow_v1_backtest_smoke.csv", encoding="utf-8-sig")

    # ---- 首期影子基线 ----
    conc = concentration_obs(pool)
    scale = scale_obs(pool)
    entries = pd.DataFrame({
        "fund_code": pool,
        "weight": [round(1 / len(pool), 6)] * len(pool),
        "signal_date": ["2026-12-31"] * len(pool),
        "entry_date": ["2027-01-02"] * len(pool),  # T+1 净值确认
    })
    entries = entries.merge(conc, on="fund_code", how="left").merge(
        scale, on="fund_code", how="left")
    entries.to_csv(OUT_DIR / "shadow_v1_entries.csv", index=False, encoding="utf-8-sig")

    conc_med = conc["top5_sum"].median()
    conc_alerts = conc[conc["top5_sum"] > TOP5_CONC_ALERT]
    n_review = int((scale["anomaly_class"] == "review_needed").sum())
    md = f"""# 影子组合 v1 首期基线（2027-01-02）

## 池与掩码

- 回放池 {len(replay)} 只（剔除 split_mechanism_unverified / merger_suspension_etf）∩ 集中度池（coverage>=0.5）∩ PIT 可申购池（宇宙表 as_of active，剔除 delisted_before/snapshot_lag）→ **三掩码池 {len(pool)} 只**。
- PIT 实例：017419（清盘基金）coverage=100% 且归因 clean，前两掩码拦不住，被宇宙表 PIT 剔除——三掩码缺一不可。
- 权重：等权 1/{len(pool)}；信号日 2026-12-31，入场 2027-01-02（T+1 净值确认）。
- 首期换手：**None**（无上期持仓，下期起计）。

## 回放冒烟（仅验证管线可算，非选基信号，不得用于评估选基能力）

| 指标 | 组合 | 沪深300 |
|---|---|---|
| 区间收益 {bt['period']} | {bt['port_total_ret']:.1%} | {bt['bench_total_ret']:.1%} |
| 超额 | {bt['excess_total_pp']:+.1f}pp | - |
| 年化波动 | {bt['port_ann_vol']:.1%} | {bt['bench_ann_vol']:.1%} |
| 最大回撤 | {bt['port_mdd']:.1%} | {bt['bench_mdd']:.1%} |

- 月度胜率 {bt['monthly_win_rate']:.0%}，日收益相关 {bt['corr']:.2f}。

## 集中度观测（最新非截断全量期，守卫入口）

- 前五大占比合计中位数 **{conc_med:.0%}**；告警线 {TOP5_CONC_ALERT:.0%} 触发 **{len(conc_alerts)} 只**
  {('：' + '、'.join(conc_alerts['fund_code'] + '(' + conc_alerts['top5_sum'].map(lambda x: f'{x:.0%}') + ')')) if len(conc_alerts) else ''}

## 规模反身性观测（{scale['quarter'].max() if len(scale) else '-'}）

- 台账覆盖 {len(scale)}/{len(pool)} 只；review_needed **{n_review} 只**（人工复核，不自动归因）。

## 评估纪律（预注册）

- 评估门槛照搬股票端：相对基准超额、最大回撤、风格漂移、红线 1–4；
  每季度运行本脚本落新基线，历史 PIT 以前瞻累积快照/规模台账为准。
"""
    (OUT_DIR / "shadow_v1_baseline.md").write_text(md, encoding="utf-8")
    print("\nsaved -> shadow_v1_baseline.md / shadow_v1_entries.csv / shadow_v1_backtest_smoke.csv")
    return 0


if __name__ == "__main__":
    sys.exit(main())
