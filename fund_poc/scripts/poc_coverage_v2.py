"""覆盖率二轮（50 只）：直接读 out/holdings_raw/*.csv（batch50 已落盘），不重复抓网。

指标与 10 只基线一致：coverage_rate = 非截断全量期 / 抓到的全量期；
max_consecutive_missing >= 2 触发断粮预警。
产出 full_holdings_coverage_v2.csv + 按预注册口径的分流统计。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
OUT_DIR = HERE.parent / "out"
RAW_DIR = OUT_DIR / "holdings_raw"
ALERT_CONSECUTIVE = 2


def main() -> int:
    snap = pd.read_csv(OUT_DIR / "universe_snapshot.csv", dtype={"基金代码": str})
    name_map = dict(zip(snap["基金代码"], snap["基金简称"]))
    reg = json.loads((HERE.parent / "lifecycle_registry.json").read_text(encoding="utf-8"))
    name_map.update({e["code"]: e.get("name", "") for e in reg.get("entries", [])})

    parts = [pd.read_csv(f, dtype={"fund_code": str})
             for f in sorted(RAW_DIR.glob("*.csv"))]
    all_h = pd.concat(parts, ignore_index=True)
    all_h["report_type"] = all_h["季度"].apply(
        lambda q: "top10_quarterly" if ("1季度" in q or "3季度" in q)
        else "full_semiannual_or_annual")
    full = all_h[all_h["report_type"] == "full_semiannual_or_annual"]
    sizes = full.groupby(["fund_code", "季度"]).size()
    truncated_keys = {k for k, n in sizes.items() if n >= 100}

    st = pd.DataFrame([{"fund_code": c, "季度": q, "rows": int(n),
                        "truncated": (c, q) in truncated_keys}
                       for (c, q), n in sizes.items()])
    st["year_half"] = st["季度"].str.extract(r"(\d{4})年(\d)季度").apply(
        lambda r: f"{r[0]}H{1 if r[1]=='2' else 2}", axis=1)

    report = []
    # 名单来源 = 批量正式名单（净值文件全集），不是 holdings_raw——
    # 否则零持仓基金（如 ETF 510820，不走 fund_portfolio_hold_em）会被静默漏算
    universe_codes = {f.stem.replace("adj_nav_", "") for f in OUT_DIR.glob("adj_nav_*.csv")}
    raw_codes = set(all_h["fund_code"].unique())
    for code in sorted(universe_codes | raw_codes):
        sub = st[st["fund_code"] == code].sort_values("year_half")
        name = name_map.get(code, "")
        if code not in raw_codes or sub.empty:
            report.append({"fund_code": code, "name": name, "full_periods": 0,
                           "truncated_periods": 0, "coverage_rate": None,
                           "max_consecutive_missing": None,
                           "alert": "NO_HOLDINGS_DATA",
                           "no_holdings_reason": "ETF/无持仓接口数据（静默漏算防线）"})
            continue
        full_periods = int((~sub["truncated"]).sum())
        expected = len(sub)
        coverage = full_periods / expected
        max_run = run = 0
        for v in sub["truncated"]:
            run = run + 1 if v else 0
            max_run = max(max_run, run)
        alert = ("FULL_PERIOD_DROUGHT" if max_run >= ALERT_CONSECUTIVE else "-")
        report.append({"fund_code": code, "name": name, "full_periods": full_periods,
                       "truncated_periods": int(sub["truncated"].sum()),
                       "coverage_rate": round(coverage, 3),
                       "max_consecutive_missing": max_run, "alert": alert,
                       "no_holdings_reason": ""})

    rep = pd.DataFrame(report)
    # 预注册口径分流（README「coverage_rate=0 分流口径」）—— 桶持久化进 CSV
    def bucket(r) -> str:
        if r["alert"] == "NO_HOLDINGS_DATA":
            return "excluded_no_holdings"
        c = r["coverage_rate"]
        if c is None or pd.isna(c) or c == 0:
            return "excluded_concentration"
        if c < 0.5:
            return "downweight"
        return "shadow_pool"
    rep["bucket"] = rep.apply(bucket, axis=1)
    rep.to_csv(OUT_DIR / "full_holdings_coverage_v2.csv", index=False, encoding="utf-8-sig")

    zero = rep[rep["bucket"] == "excluded_concentration"]
    low = rep[rep["bucket"] == "downweight"]
    high = rep[rep["bucket"] == "shadow_pool"]
    nodata = rep[rep["bucket"] == "excluded_no_holdings"]
    drought = int((rep["alert"] == "FULL_PERIOD_DROUGHT").sum())
    n = len(rep)
    print(f"覆盖 {n} 只（对账：应等于批量正式名单数） | 断粮预警 {drought} 只")
    print(f"预注册分流: coverage>=0.5 进影子池 {len(high)} 只 | "
          f"0<cov<0.5 降权 {len(low)} 只 | cov=0 剔除集中度池 {len(zero)} 只 | "
          f"无持仓数据剔除 {len(nodata)} 只 | 合计 {len(high)+len(low)+len(zero)+len(nodata)}")
    if n != 50:
        print(f"!! 对账失败: {n} != 50")
    print("\ncov=0 名单:")
    print(zero[["fund_code", "name", "truncated_periods", "max_consecutive_missing"]].to_string(index=False))
    if not nodata.empty:
        print("\n无持仓数据名单:")
        print(nodata[["fund_code", "name"]].to_string(index=False))
    print("\n覆盖率分布（分位）:")
    print(rep["coverage_rate"].describe().to_string())
    return 0


if __name__ == "__main__":
    sys.exit(main())
