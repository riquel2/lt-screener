"""规模前瞻台账 —— 历史规模无法回补，从今天起每季累积（与股票端影子台账同纪律）。

首次落盘（2027-01-02）：10 只样本的 pingzhongdata 滚动 5 季窗口去重归档。

规则：
    - append-only：按 (fund_code, quarter) 去重，已存在的记录不覆盖（首次捕获即 PIT 事实）
    - 份额单季变动 |mom| >= 50% 触发异常分类：
        * 季度末落在登记表 event_date ±45 天内 -> liquidation_collapse（清盘/清算赎回，
          与正常调仓/转型区分，不进拥挤度统计）
        * 其余 -> review_needed（人工复核；不直接放宽容差）
    - 每次运行后输出新增/去重/异常分类统计
"""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from poc_scale_probe import FUNDS, fetch_pingzhong  # noqa: E402

OUT_DIR = Path(__file__).resolve().parent.parent / "out"
LEDGER = OUT_DIR / "scale_ledger.csv"
REGISTRY_PATH = Path(__file__).resolve().parent.parent / "lifecycle_registry.json"


def ledger_funds() -> dict[str, str]:
    """台账覆盖：批量正式名单（净值文件全集=50 只）∪ 生命周期登记表。
    前瞻累积台账必须与影子组合候选池同步扩，否则池内基金无规模观测。"""
    registry = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    funds = dict(FUNDS)
    for f in OUT_DIR.glob("adj_nav_*.csv"):
        funds.setdefault(f.stem.replace("adj_nav_", ""), "")
    for e in registry.get("entries", []):
        funds.setdefault(e["code"], e.get("name", ""))
    return funds

ANOMALY_PCT = 50.0
COLLAPSE_WINDOW_DAYS = 45
COLS = ["fetched_at", "fund_code", "quarter", "scale_yi", "mom_pct",
        "period_buy", "period_redeem", "total_shares", "anomaly_class"]


def classify(code: str, quarter: str, mom_pct: float | None, registry: dict) -> str:
    if mom_pct is None or abs(mom_pct) < ANOMALY_PCT:
        return ""
    reg = {e["code"]: e for e in registry.get("entries", []) if e.get("event_date")}
    e = reg.get(code)
    if e:
        try:
            qd = datetime.strptime(quarter, "%Y-%m-%d")
            ed = datetime.strptime(e["event_date"], "%Y-%m-%d")
            if abs((qd - ed).days) <= COLLAPSE_WINDOW_DAYS:
                return "liquidation_collapse"
        except ValueError:
            pass
    return "review_needed"


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    registry = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    fetched_at = time.strftime("%Y-%m-%d")

    existing: pd.DataFrame
    if LEDGER.exists():
        existing = pd.read_csv(LEDGER, dtype={"fund_code": str})
    else:
        existing = pd.DataFrame(columns=COLS)
    seen = set(zip(existing.get("fund_code", []), existing.get("quarter", [])))

    new_rows, dedup = [], 0
    anomalies = {"liquidation_collapse": 0, "review_needed": 0}
    for code, name in ledger_funds().items():
        try:
            data = fetch_pingzhong(code)
        except Exception as e:  # noqa: BLE001
            print(f"{code}: FETCH FAIL {type(e).__name__}")
            continue
        scale = data.get("Data_fluctuationScale") or {}
        buys = data.get("Data_buySedemption") or {}
        cats = scale.get("categories", [])
        ys = [s.get("y") for s in scale.get("series", [])]
        moms = scale.get("series", [])
        redeem = {}
        if buys.get("categories"):
            by_name = {s["name"]: s["data"] for s in buys.get("series", [])}
            redeem = {q: (by_name.get("期间申购", [None] * len(buys["categories"]))[i],
                          by_name.get("期间赎回", [None] * len(buys["categories"]))[i],
                          by_name.get("总份额", [None] * len(buys["categories"]))[i])
                      for i, q in enumerate(buys["categories"])}

        for i, q in enumerate(cats):
            if (code, q) in seen:
                dedup += 1
                continue
            mom_txt = moms[i].get("mom") if i < len(moms) else None
            mom_pct = None
            if isinstance(mom_txt, str) and mom_txt.rstrip("%").lstrip("+-").replace(".", "").isdigit():
                mom_pct = float(mom_txt.rstrip("%"))
            cls = classify(code, q, mom_pct, registry)
            if cls:
                anomalies[cls] = anomalies.get(cls, 0) + 1
            b, r, t = redeem.get(q, (None, None, None))
            new_rows.append({"fetched_at": fetched_at, "fund_code": code, "quarter": q,
                             "scale_yi": ys[i] if i < len(ys) else None,
                             "mom_pct": mom_pct, "period_buy": b, "period_redeem": r,
                             "total_shares": t, "anomaly_class": cls})

    added = pd.DataFrame(new_rows, columns=COLS)
    if not added.empty:
        ledger = pd.concat([existing, added], ignore_index=True)
        ledger = ledger.sort_values(["fund_code", "quarter"]).reset_index(drop=True)
    else:
        ledger = existing
    ledger.to_csv(LEDGER, index=False, encoding="utf-8-sig")

    print(f"新增 {len(added)} 行 / 去重跳过 {dedup} 行 / 台账总行数 {len(ledger)}")
    print(f"异常分类: {anomalies}")
    if not added.empty:
        an = added[added["anomaly_class"] != ""]
        if not an.empty:
            print(an[["fund_code", "quarter", "mom_pct", "anomaly_class"]].to_string(index=False))
    print(f"saved -> {LEDGER}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
