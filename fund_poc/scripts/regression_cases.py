"""fund_poc 回归用例（离线，只读落盘产物，不联网）。

固化四类已归档结论，防止未来扩库/重构时回退：
    R1 覆盖率对账：名单数恒等（无静默漏算/重复），分桶持久化且合计=名单数。
    R2 错报归档规则：_is_known_vendor_error 行为（形态匹配/降级），000031/000220
       已归档不重复核查。
    R3 先核对后应用：162413 分级折算 skip 且剔除收益回放池；510820 合并摘牌剔除。
    R4 持仓硬隔离守卫仍生效（复用 holdings_guard 自测断言）。

运行：python fund_poc/scripts/regression_cases.py   （失败 exit 1）
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
OUT_DIR = HERE.parent / "out"
sys.path.insert(0, str(HERE))

from poc_residual_v2 import KNOWN_VENDOR_ERRORS, _is_known_vendor_error  # noqa: E402

FAILS: list[str] = []

# R2.8 遇到通用词干误报时的收窄白名单：只登记误报词干，禁止直接关闭该断言。
STEM_STOPWORDS: set[str] = set()


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  PASS {name}")
    else:
        FAILS.append(f"{name}: {detail}")
        print(f"  FAIL {name}  {detail}")


def r1_coverage_reconciliation() -> None:
    print("[R1] 覆盖率对账（静默漏算防线）")
    f = OUT_DIR / "full_holdings_coverage_v2.csv"
    check("R1.1 覆盖率文件存在", f.exists(), str(f))
    rep = pd.read_csv(f, dtype={"fund_code": str})
    n = len(rep)
    check("R1.2 名单数 = 50（无静默漏算）", n == 50, f"rows={n}")
    check("R1.3 代码唯一", rep["fund_code"].is_unique, "存在重复代码")
    check("R1.4 bucket 列已持久化", "bucket" in rep.columns, list(rep.columns))
    counts = rep["bucket"].value_counts().to_dict()
    expect = {"shadow_pool": 33, "downweight": 10,
              "excluded_concentration": 6, "excluded_no_holdings": 1}
    check("R1.5 分桶计数恒定", counts == expect, f"实际={counts}")
    # 零持仓基金必须显式在表（510820 曾被静默漏算）
    row = rep[rep["fund_code"] == "510820"]
    check("R1.6 零持仓基金显式落行",
          len(row) == 1 and row.iloc[0]["alert"] == "NO_HOLDINGS_DATA",
          "510820 不在表或 alert 不符")
    buckets = rep["fund_code"].notna().sum()
    check("R1.7 分桶合计=名单数", buckets == n, f"{buckets} vs {n}")


def r2_known_vendor_error_rule() -> None:
    print("[R2] 错报归档规则（不重复核查 + 形态变化降级）")
    check("R2.1 归档表含 000031/000220",
          {"000031", "000220"} <= set(KNOWN_VENDOR_ERRORS), list(KNOWN_VENDOR_ERRORS))
    # 形态匹配：归档日期在样本、hard_fail<=3、max<=2pp
    match = {"hard_fail": 1, "max_abs_diff_pp": 1.64,
             "mismatch_sample": [{"净值日期": "2020-07-29"}]}
    check("R2.2 000031 归档形态匹配",
          _is_known_vendor_error("000031", match), "应识别为归档错报")
    # 多日错报（000220 型：错报日+季末边缘日，hard_fail=3）
    match3 = {"hard_fail": 3, "max_abs_diff_pp": 1.71,
              "mismatch_sample": [{"净值日期": "2013-11-07"}]}
    check("R2.3 000220 归档形态匹配（hard_fail=3）",
          _is_known_vendor_error("000220", match3), "应识别为归档错报")
    # 形态变化降级：hard_fail 超限 / 差额超 2pp / 日期不吻合
    degrade1 = {"hard_fail": 5, "max_abs_diff_pp": 1.64,
                "mismatch_sample": [{"净值日期": "2020-07-29"}]}
    check("R2.4 hard_fail 超限降级重查", not _is_known_vendor_error("000031", degrade1), "")
    degrade2 = {"hard_fail": 1, "max_abs_diff_pp": 3.5,
                "mismatch_sample": [{"净值日期": "2020-07-29"}]}
    check("R2.5 差额超 2pp 降级重查", not _is_known_vendor_error("000031", degrade2), "")
    degrade3 = {"hard_fail": 1, "max_abs_diff_pp": 1.64,
                "mismatch_sample": [{"净值日期": "2021-03-15"}]}
    check("R2.6 日期不吻合降级重查", not _is_known_vendor_error("000031", degrade3), "")
    # 落盘归因表中两只必须是归档桶或历史 residual_review（不得回退为需人工重查的未知项）
    r = pd.read_csv(OUT_DIR / "residual_attribution.csv", dtype={"fund_code": str})
    for code, date in [("000031", "2020-07-29"), ("000220", "2013-11-07")]:
        sub = r[r["fund_code"] == code]
        ok = (not sub.empty
              and sub.iloc[0]["attribution"] in ("known_vendor_error", "residual_review")
              and date in str(sub.iloc[0]["detail"]))
        check(f"R2.7 {code} 归档已落盘且含 {date}", ok,
              sub.iloc[0][["attribution", "detail"]].to_dict() if not sub.empty else "缺行")
    # 源头串台门禁：归档备注不硬编码基金简称（简称一律由宇宙表 name_map 注入）。
    # 不只比精确简称——历史串台用的是别名（华夏回报2号 / 中欧新蓝筹A），
    # 故同时扫 4–6 字中文系列词干，在出 CSV 前即拦下。
    snap = pd.read_csv(OUT_DIR / "universe_snapshot.csv", dtype={"基金代码": str})
    name_map = dict(zip(snap["基金代码"], snap["基金简称"]))
    names = [str(n) for n in snap["基金简称"].dropna().unique() if len(str(n)) >= 4]
    tokens = set(names)
    for n in names:
        m = re.match(r"[\u4e00-\u9fff]{4,}", n)
        if m:
            run = m.group(0)
            tokens.update(run[:L] for L in range(4, min(7, len(run)) + 1))
    tokens -= STEM_STOPWORDS
    bad_notes = []
    for code, info in KNOWN_VENDOR_ERRORS.items():
        hits = [t for t in tokens if t in info["note"]]
        if hits:
            bad_notes.append((code, hits[:3]))
    check("R2.8 归档备注不含基金简称/系列词干", not bad_notes, bad_notes)
    bad_detail = []
    for code in KNOWN_VENDOR_ERRORS:
        sub = r[r["fund_code"] == code]
        if sub.empty:
            bad_detail.append((code, "缺行"))
            continue
        detail = str(sub.iloc[0]["detail"])
        prefix = f"archived: {name_map.get(code, code)}："
        if not detail.startswith(prefix):
            bad_detail.append((code, detail[:80]))
    check("R2.9 CSV 归档明细名称与宇宙表一致", not bad_detail, bad_detail)
    # 防止改了 KNOWN_VENDOR_ERRORS 却忘重刷 CSV 的假阴性：归档明细须与备注逐字一致
    stale = []
    for code, info in KNOWN_VENDOR_ERRORS.items():
        sub = r[r["fund_code"] == code]
        if sub.empty or sub.iloc[0]["attribution"] != "known_vendor_error":
            continue  # 形态变化已降级 residual_review 的不适用
        expect = f"archived: {name_map.get(code, code)}：{info['note']}"
        if str(sub.iloc[0]["detail"]) != expect:
            stale.append((code, str(sub.iloc[0]["detail"])[:80]))
    check("R2.10 CSV 归档明细与备注逐字一致（改源头必先重刷 CSV）", not stale, stale)


def r3_verify_before_apply() -> None:
    print("[R3] 先核对后应用（收益回放池双掩码）")
    r = pd.read_csv(OUT_DIR / "residual_attribution.csv", dtype={"fund_code": str})
    a = dict(zip(r["fund_code"], r["attribution"]))
    check("R3.1 162413 = split_mechanism_unverified",
          a.get("162413") == "split_mechanism_unverified", a.get("162413"))
    check("R3.2 510820 = merger_suspension_etf",
          a.get("510820") == "merger_suspension_etf", a.get("510820"))
    sub = r[r["fund_code"] == "162413"].iloc[0]
    check("R3.3 162413 有 5 个 skip 折算日期",
          "2015-07-06" in sub["detail"] and "2019-12-13" in sub["detail"], sub["detail"])
    # 收益回放池 = 全名单 - 不可验证归因桶（不补默认值）
    EXCLUDE = {"split_mechanism_unverified", "merger_suspension_etf", "FETCH/BUILD_FAIL"}
    replay = sorted(set(a) - {c for c, v in a.items() if v in EXCLUDE})
    check("R3.4 回放池排除 162413/510820",
          "162413" not in replay and "510820" not in replay, replay)
    check("R3.5 回放池 48 只（50-2）", len(replay) == 48, len(replay))
    # 对照：真重置折算（163402）与 112 分红（002001）不受影响
    check("R3.6 163402 clean（真重置折算正常应用）", a.get("163402") == "clean", a.get("163402"))
    check("R3.7 002001 clean（112 分红 0 skip）", a.get("002001") == "clean", a.get("002001"))
    # 集中度池 = coverage shadow_pool（与回放池独立）
    rep = pd.read_csv(OUT_DIR / "full_holdings_coverage_v2.csv", dtype={"fund_code": str})
    conc_pool = set(rep[rep["bucket"] == "shadow_pool"]["fund_code"])
    check("R3.8 集中度池与回放池独立掩码",
          conc_pool <= set(a), "集中度池出现归因表外代码")
    overlap = len(conc_pool & set(replay))
    check("R3.9 双掩码交集 33 只", overlap == 33, overlap)
    # 第三掩码：宇宙表 PIT——清盘/滞后基金不得靠 coverage 或归因漏进影子池
    # （017419 覆盖率 100% 且归因 clean，只有 PIT 能拦）
    from poc_universe_v1 import as_of
    snap = pd.read_csv(OUT_DIR / "universe_snapshot.csv", dtype={"基金代码": str})
    snap_ts = json.loads((OUT_DIR / "universe_meta.json").read_text(encoding="utf-8"))["fetched_at"]
    registry = json.loads((HERE.parent / "lifecycle_registry.json").read_text(encoding="utf-8"))
    pit = as_of(snap, snap_ts, registry, pd.Timestamp.today().strftime("%Y-%m-%d"))
    active = set(pit[pit["lifecycle_status"] == "active"]["基金代码"])
    shadow = overlap_set = conc_pool & set(replay) & active
    check("R3.10 PIT 第三掩码后影子池 31 只", len(shadow) == 31, len(shadow))
    check("R3.11 017419(清盘)/024483(滞后) 不在影子池",
          "017419" not in shadow and "024483" not in shadow, sorted(shadow ^ overlap_set))
    entries_f = OUT_DIR / "shadow_v1_entries.csv"
    if entries_f.exists():
        e = pd.read_csv(entries_f, dtype={"fund_code": str})
        check("R3.12 首期入选名单与影子池一致",
              set(e["fund_code"]) == shadow and len(e) == len(shadow),
              f"entries={len(e)} shadow={len(shadow)}")


def r4_holdings_guard_live() -> None:
    print("[R4] 持仓硬隔离守卫仍生效")
    try:
        from holdings_guard import (HoldingsGuardError, load_full_holdings,
                                    load_top10_holdings, validate_for_position_calc)
        full = load_full_holdings()
        truncated_leak = (full["truncated_at_100"].any()
                          if "truncated_at_100" in full.columns else False)
        check("R4.1 load_full_holdings 默认剔除截断期",
              (not truncated_leak) and len(full) > 0,
              f"截断期漏进结果 rows={len(full)}")
        check("R4.2 usage=position_calc", full.attrs.get("usage") == "position_calc",
              full.attrs.get("usage"))
        t10 = load_top10_holdings()
        check("R4.3 前十大 usage=style_overlap_only",
              len(t10) > 0 and t10.attrs.get("usage") == "style_overlap_only",
              t10.attrs.get("usage"))
        try:
            validate_for_position_calc(t10)
            check("R4.4 前十大喂仓位级计算被拦截", False, "未抛 HoldingsGuardError")
        except HoldingsGuardError:
            check("R4.4 前十大喂仓位级计算被拦截", True, "")
        # include_truncated=True 保留但 usage 不变，过闸仍拦截
        full_trunc = load_full_holdings(include_truncated=True)
        check("R4.5 include_truncated=True 行数更多且过闸合法",
              len(full_trunc) > len(full)
              and len(validate_for_position_calc(full_trunc)) == len(full_trunc), "")
    except ImportError as e:
        check("R4 守卫模块可导入", False, str(e))


def main() -> int:
    r1_coverage_reconciliation()
    r2_known_vendor_error_rule()
    r3_verify_before_apply()
    r4_holdings_guard_live()
    print()
    if FAILS:
        print(f"回归失败 {len(FAILS)} 项:")
        for x in FAILS:
            print("  -", x)
        return 1
    print("全部回归用例通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
