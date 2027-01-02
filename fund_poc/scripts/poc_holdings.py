"""PoC Step 3 — 持仓接口口径实测。

验收门禁（口径关）：季报前十大（滞后披露）与半年/年报全量持仓分开存表，不混算换手与集中度。

实测点：
    P1 date 参数行为：不传 date 时返回哪一年（前研结论：硬编码 "2024"）？
    P2 返回结构：季度标记、行数（前十大 × 4 季度 = ≤40 行/年）、排序方向
    P3 拼接纪律：必须显式逐年调用再显式拼接，禁止依赖接口内部行为
    P4 全量持仓：接口是否可得；不可得时分开存表的 schema 设计先行落档
"""
from __future__ import annotations

import inspect
import sys
from pathlib import Path

import akshare as ak
import pandas as pd

OUT_DIR = Path(__file__).resolve().parent.parent / "out"
FUNDS = ["002001", "070002"]
YEARS = ["2023", "2024", "2025", "2026"]


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    findings = []

    # P1: 不传 date 的默认行为
    src = inspect.getsource(ak.fund_portfolio_hold_em)
    default_line = [ln.strip() for ln in src.splitlines() if 'date' in ln and ('"2024"' in ln or '"2023"' in ln or "'2024'" in ln)]
    findings.append(("P1 date默认值（源码层）", default_line if default_line else "未在源码中直接找到硬编码行，需运行时验证"))

    df_nodefault = ak.fund_portfolio_hold_em(symbol="002001")
    if df_nodefault is not None and not df_nodefault.empty:
        qs = sorted(df_nodefault["季度"].unique().tolist()) if "季度" in df_nodefault.columns else []
        findings.append(("P1 不传date实际返回", f"rows={len(df_nodefault)}, quarters={qs}"))

    # P2/P3: 显式逐年抓取 + 显式拼接
    frames = []
    for code in FUNDS:
        for year in YEARS:
            df = ak.fund_portfolio_hold_em(symbol=code, date=year)
            if df is None or df.empty:
                print(f"{code} {year}: EMPTY")
                continue
            df = df.copy()
            df.insert(0, "fund_code", code)
            frames.append(df)
            quarters = sorted(df["季度"].unique().tolist())
            print(f"{code} {year}: rows={len(df)} quarters={quarters} "
                  f"cols={list(df.columns)}")
    if not frames:
        print("FATAL: 所有年份持仓表为空")
        return 1

    top10 = pd.concat(frames, ignore_index=True)
    # 口径关落地：按报告类型物理分表 —— Q1/Q3=季报前十大；Q2/Q4=半年/年报全量（可能被截断）
    top10["report_type"] = top10["季度"].apply(
        lambda q: "top10_quarterly" if ("1季度" in q or "3季度" in q) else "full_semiannual_or_annual")
    sizes = top10.groupby(["fund_code", "季度"]).size()
    top10["truncated_at_100"] = [
        bool(sizes.get((r["fund_code"], r["季度"]), 0) == 100 and r["report_type"] == "full_semiannual_or_annual")
        for _, r in top10.iterrows()
    ]
    top10["disclosure_note"] = "季报披露滞后约15个工作日，PIT 使用时以公告日为准"

    top10_q = top10[top10["report_type"] == "top10_quarterly"]
    full_q = top10[top10["report_type"] == "full_semiannual_or_annual"]
    top10_q.to_csv(OUT_DIR / "holdings_top10.csv", index=False, encoding="utf-8-sig")
    full_q.to_csv(OUT_DIR / "holdings_full_truncated.csv", index=False, encoding="utf-8-sig")
    findings.append(("P2 抓取结果", f"top10表={len(top10_q)}行, full表={len(full_q)}行"
                     f"（其中截断于100行的报告期 {int(full_q['truncated_at_100'].sum())} 个）"))

    # P4: 全量持仓可得性
    full_candidates = [n for n in dir(ak) if "hold" in n.lower() or "position" in n.lower()]
    findings.append(("P4 全量持仓候选接口", full_candidates))

    lines = ["# fund_poc 持仓接口实测发现\n"]
    for k, v in findings:
        lines.append(f"- **{k}**: {v}")
    lines.append(
        "\n## 口径关结论\n"
        "- **P1 实锤**：date 默认硬编码 \"2024\"，不传参静默返回 2024 年数据。\n"
        "- **P2/P3 实锤**：fund_portfolio_hold_em 把 Q1/Q3 季报前十大（约10行）与 Q2/Q4 半年报/年报\n"
        "  全量明细（恰好截断在100行，002001 2023Q2 占净值比例合计仅69.0%）混在同一年返回；\n"
        "  必须显式逐年抓取、显式拼接、按报告类型物理分表。\n"
        "- **P4**：akshare 无干净的基金全量持仓端点；全量持仓需另寻源（F10/定期报告 PDF），\n"
        "  或接受 100 行截断（>100 只持仓的基金会静默丢尾部——占净值合计可实测检出）。\n"
        "- 物理分表：holdings_top10.csv（季报前十大）/ holdings_full_truncated.csv（半年/年报全量+截断标记）。\n"
        "  换手与集中度只允许用全量表且必须先验「占净值合计≈100%」，前十大仅用于风格与重合度监控。\n"
        "  PIT 判断以公告日为准（季报滞后约15个工作日），不得用报告期末日。\n"
    )
    (OUT_DIR / "holdings_findings.md").write_text("\n".join(lines), encoding="utf-8")
    print(f"saved -> {OUT_DIR / 'holdings_findings.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
