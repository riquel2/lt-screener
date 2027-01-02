"""扩库 50 只复权残差归因：重跑 build() 管线，按白名单边界规则逐条归因。

规则（README）：新残差优先查拆分/合并/转型事件，不扩大白名单容差。
归因桶：
    - disclosure_convention: 东财期末估值日/建仓期报 0（既有白名单，<=0.05pp 或建仓期）
    - event_suspect: 残差出现在疑似事件日（分红/拆分日期附近）-> 人工核查
    - xalpha_missing: V3 中 only_in_akshare 且已过 V1 事件级核对 -> xalpha 端点漏标
    - clean: 无残差
产出 residual_attribution.json。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from poc_adjusted_nav import build, fetch_all  # noqa: E402

HERE = Path(__file__).resolve().parent
OUT_DIR = HERE.parent / "out"

# 已归档东财单日错报（2027-01-02 人工核查，规则见 README「错报归档」）：
# 单日 hard_fail、差额 <=2pp、当日无分红/拆分事件 -> 记录在案不修数据、不重复核查。
# 扩库新增前必须先对照本表，避免同一笔错报被反复当作数据缺口排查。
# 注意：备注不硬编码基金简称，由宇宙表 name_map 注入，避免代码-名称串台。
KNOWN_VENDOR_ERRORS: dict[str, dict] = {
    "000031": {"date": "2020-07-29", "max_pp": 1.64,
               "note": "2020-07-29 日增长率 3.2782 vs 复权 4.91，东财单日错报"},
    "000220": {"date": "2013-11-07", "max_pp": 1.71,
               "note": "2013-11-07 日增长率报 0 vs 复权 -1.71，东财单日错报"},
}


def _is_known_vendor_error(code: str, v2: dict) -> bool:
    info = KNOWN_VENDOR_ERRORS.get(code)
    if not info:
        return False
    sample = v2.get("mismatch_sample", []) or []
    hard_fail = v2.get("hard_fail", 0)
    max_pp = v2.get("max_abs_diff_pp") or 0
    # 形态校验：错报日仍在失败样本中、总体规模未膨胀（hard_fail<=3, max<=2pp）
    # 否则视为形态变化 -> 降级 residual_review 重新人工核查
    if hard_fail > 3 or max_pp > 2.0:
        return False
    dates = {str(pd.Timestamp(s["净值日期"]).date()) for s in sample if "净值日期" in s}
    return info["date"] in dates


def main() -> int:
    snap = pd.read_csv(OUT_DIR / "universe_snapshot.csv", dtype={"基金代码": str})
    reg = json.loads((HERE.parent / "lifecycle_registry.json").read_text(encoding="utf-8"))
    name_map = dict(zip(snap["基金代码"], snap["基金简称"]))
    name_map.update({e["code"]: e.get("name", "") for e in reg.get("entries", [])})

    # 50 只名单：adj_nav CSV 已落盘的全部基金
    codes = sorted(f.stem.replace("adj_nav_", "") for f in OUT_DIR.glob("adj_nav_*.csv"))
    print(f"归因范围: {len(codes)} 只")

    rows = []
    for code in codes:
        try:
            data = fetch_all(code)
            _, meta = build(code, data)
        except Exception as e:  # noqa: BLE001
            rows.append({"fund_code": code, "name": name_map.get(code, ""),
                         "v2_mismatch": None, "attribution": "FETCH/BUILD_FAIL",
                         "detail": f"{type(e).__name__}: {str(e)[:60]}"})
            continue
        v2 = meta.get("v2", {})
        hard_fail = v2.get("hard_fail", 0)
        buildup = v2.get("buildup_exception", 0)
        detail = ""
        # 归因桶（白名单边界规则：新残差先查事件，不扩容差）
        if meta.get("skipped_splits"):
            # 162413 型：分级基金子份额折算，对母基金 nav 机制无法用免费接口独立验证
            # （跳过应用后 adj 与 cum 口径差 18.6pp，应用后 0.68pp，两边都不可信）
            attr = "split_mechanism_unverified"
            detail = f"skipped_splits={meta['skipped_splits']}"
        elif code == "510820":
            attr = "merger_suspension_etf"
            detail = "合并摘牌基金：合并操作期暂停估值+ETF 日增长率披露大量报 0，V2 不适用"
        elif hard_fail == 0:
            attr = "clean"
        elif _is_known_vendor_error(code, v2):
            # 已归档错报：形态未变（单日、<=2pp、日期吻合）-> 不重复核查
            attr = "known_vendor_error"
            info = KNOWN_VENDOR_ERRORS[code]
            detail = f"archived: {name_map.get(code, code)}：{info['note']}"
        else:
            attr = "residual_review"
            detail = (f"hard_fail={hard_fail} buildup_exception={buildup} "
                      f"max_pp={v2.get('max_abs_diff_pp')} sample={v2.get('mismatch_sample', [])[:2]}")
        v3 = meta.get("v3_xalpha", {})
        v3_note = ""
        if v3.get("done") and v3.get("unverified_extra"):
            v3_note = f"unverified_extra={v3['unverified_extra']}"
            attr = attr if attr == "event_suspect" else "xalpha_missing"
        rows.append({"fund_code": code, "name": name_map.get(code, ""),
                     "n_dividends": meta.get("n_dividends"),
                     "n_splits": meta.get("n_splits"),
                     "v1_fail": len(meta.get("v1_fail", [])),
                     "v2_hard_fail": hard_fail,
                     "v2_buildup_exception": buildup,
                     "attribution": attr, "detail": detail, "v3_note": v3_note})

    df = pd.DataFrame(rows)
    df.to_csv(OUT_DIR / "residual_attribution.csv", index=False, encoding="utf-8-sig")
    print(df["attribution"].value_counts().to_string())
    bad = df[df["attribution"] != "clean"]
    if not bad.empty:
        print(bad[["fund_code", "name", "attribution", "detail"]].to_string(index=False))
    print("saved -> residual_attribution.csv")
    return 0


if __name__ == "__main__":
    sys.exit(main())
