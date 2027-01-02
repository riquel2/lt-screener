"""全量持仓非截断期覆盖率统计 —— 扩库稀疏性基线工具（10 只基线，50 只复用）。

盯点背景：fund_portfolio_hold_em 把 Q1/Q3 前十大与 Q2/Q4 全量明细混返回，
全量明细恰好截断在 100 行。剔除截断期后每个基金每年最多剩 2 个真全量期；
若某基金连续多个半年度都截断（持股 >100 只的分散型基金），集中度/换手将无数据。

指标：
    coverage_rate = 非截断全量期数 / 应有全量期数（Q2+Q4）
    max_consecutive_missing = 连续截断/缺失的最大半年度数 —— ≥2 触发集中度断粮预警
"""
from __future__ import annotations

import sys
from pathlib import Path

import akshare as ak
import pandas as pd

OUT_DIR = Path(__file__).resolve().parent.parent / "out"
FUNDS = {
    "002001": "华夏回报混合A", "070002": "嘉实增长混合A", "161005": "富国天惠成长混合(LOF)A",
    "163402": "兴全趋势投资混合(LOF)A", "160505": "博时主题行业混合(LOF)", "110022": "易方达消费行业股票A",
    "260108": "景顺长城新兴成长混合A", "519069": "汇添富价值精选混合A",
    "017419": "华商创新医疗混合(已清盘)", "010850": "海富通富利三个月持有A(已清盘)",
}
YEARS = ["2021", "2022", "2023", "2024", "2025", "2026"]
ALERT_CONSECUTIVE = 2


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    frames = []
    for code in FUNDS:
        for year in YEARS:
            try:
                df = ak.fund_portfolio_hold_em(symbol=code, date=year)
            except Exception as e:  # noqa: BLE001
                print(f"{code} {year}: EXC {type(e).__name__}")
                continue
            if df is None or df.empty:
                continue
            df = df.copy()
            df.insert(0, "fund_code", code)
            frames.append(df)
    if not frames:
        print("FATAL: 无任何持仓数据")
        return 1
    all_h = pd.concat(frames, ignore_index=True)
    all_h["report_type"] = all_h["季度"].apply(
        lambda q: "top10_quarterly" if ("1季度" in q or "3季度" in q) else "full_semiannual_or_annual")
    all_h.to_csv(OUT_DIR / "holdings_raw_10funds.csv", index=False, encoding="utf-8-sig")

    full = all_h[all_h["report_type"] == "full_semiannual_or_annual"]
    sizes = full.groupby(["fund_code", "季度"]).size()
    truncated_keys = {k for k, n in sizes.items() if n >= 100}

    # 每基金每半年度状态
    status_rows = []
    for (code, quarter), n in sizes.items():
        status_rows.append({"fund_code": code, "季度": quarter, "rows": int(n),
                            "truncated": (code, quarter) in truncated_keys})
    st = pd.DataFrame(status_rows)
    st["year_half"] = st["季度"].str.extract(r"(\d{4})年(\d)季度").apply(
        lambda r: f"{r[0]}H{1 if r[1]=='2' else 2}", axis=1)

    report = []
    for code, name in FUNDS.items():
        sub = st[st["fund_code"] == code].sort_values("year_half")
        if sub.empty:
            report.append({"fund_code": code, "name": name, "full_periods": 0,
                           "truncated_periods": 0, "coverage_rate": None,
                           "max_consecutive_missing": None, "alert": "NO_DATA"})
            continue
        full_periods = int((~sub["truncated"]).sum())
        truncated_periods = int(sub["truncated"].sum())
        expected = len(sub)  # 抓到的全量期总数（历史清盘期接口可能少）
        coverage = full_periods / expected if expected else None
        # 连续截断/缺失段
        sub2 = sub.assign(missing=sub["truncated"])
        max_run = run = 0
        for v in sub2["missing"]:
            run = run + 1 if v else 0
            max_run = max(max_run, run)
        alert = "FULL_PERIOD_DROUGHT" if max_run >= ALERT_CONSECUTIVE else "-"
        report.append({"fund_code": code, "name": name, "full_periods": full_periods,
                       "truncated_periods": truncated_periods,
                       "coverage_rate": round(coverage, 3) if coverage is not None else None,
                       "max_consecutive_missing": max_run, "alert": alert})

    rep = pd.DataFrame(report)
    rep.to_csv(OUT_DIR / "full_holdings_coverage.csv", index=False, encoding="utf-8-sig")
    print(rep.to_string())
    n_alert = int((rep["alert"] == "FULL_PERIOD_DROUGHT").sum())
    print(f"\n断粮预警基金数（连续≥{ALERT_CONSECUTIVE} 个半年度无真全量期）: {n_alert}/{len(rep)}")
    print("saved -> full_holdings_coverage.csv / holdings_raw_10funds.csv")
    return 0


if __name__ == "__main__":
    sys.exit(main())
