"""50 只扩库批量验证：选样（分层抽样+历史深度验证）→ 净值复权四重验证 → 持仓抓取分表。

扩库组成（2027-01-02）：
    - 原 10 只（8 存续 + 017419/010850 清盘）
    - 新增 36 只存续主动权益（快照分层抽样 seed=42，抓取时验证净值首日 <= 2019-01-01，
      不合格从备选池替换）
    - 新增 4 只生命周期样本：023331/024483（刚清盘 snapshot_lag）、162413（2025-01 清算）、
      510820（2019 吸收合并入 510900，净值止于份额转换基准日）

ETF 特例：510820 走 fund_exchange_nav_hist_em（open 接口对已摘牌 ETF 返回空），
构造与 open 接口同构的 DataFrame 后复用 poc_adjusted_nav.build() 验证管线。

断点续传：out/adj_nav_{code}.csv 已存在则跳过净值抓取；out/holdings_raw/{code}.csv
同理。任何一只失败只记录不中断，最终汇总 batch50_summary.json。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import akshare as ak
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from poc_adjusted_nav import build, fetch_all  # noqa: E402
from poc_universe_v1 import take_snapshot  # noqa: E402

HERE = Path(__file__).resolve().parent
OUT_DIR = HERE.parent / "out"
RAW_DIR = OUT_DIR / "holdings_raw"
RAW_DIR.mkdir(parents=True, exist_ok=True)

SEED = 42
BASE_ACTIVE = ["002001", "070002", "161005", "163402", "160505",
               "110022", "260108", "519069"]
LIFECYCLE = ["023331", "024483", "162413", "510820"]
BASE_DELISTED = ["017419", "010850"]
FIRST_DAY_LIMIT = "2019-01-01"
HOLD_YEARS = list(range(2021, 2027))
# 分层配额（新存续 36 只）：类型 -> n
STRATA = [("混合型-偏股", 24), ("股票型", 6), ("混合型-灵活", 6)]


def load_registry_codes() -> set[str]:
    reg = json.loads((HERE.parent / "lifecycle_registry.json").read_text(encoding="utf-8"))
    return {e["code"] for e in reg.get("entries", [])}


def pick_candidates(snapshot: pd.DataFrame, exclude: set[str],
                    need: int) -> list[str]:
    """分层抽样（seed 固定可复现），同一基金多个份额类别只取一个（按简称去括号去重）。"""
    import re
    uni = snapshot[~snapshot["基金代码"].isin(exclude)].copy()
    uni["base_name"] = uni["基金简称"].str.replace(r"[（(].*?[)）]", "", regex=True)
    picked: list[str] = []
    for stype, n in STRATA:
        sub = uni[uni["基金类型"] == stype].drop_duplicates("base_name")
        # 优先有份额后缀的主类（通常信息更全），按代码排序保证可复现
        sub = sub.sort_values("基金代码")
        codes = sub["基金代码"].tolist()
        reserve = [c for c in codes if c not in picked]
        # 候选池给足 3 倍备选（历史深度验证可能淘汰）
        picked.extend(reserve[: n * 3])
    return picked[: need * 3]


def fetch_exchange_open(code: str) -> dict:
    """ETF/场内基金特例：fund_exchange_nav_hist_em -> 构造与 open 接口同构 data。"""
    df = ak.fund_exchange_nav_hist_em(fund=code, start_date="19900101",
                                      end_date="20991231")
    if df is None or df.empty:
        raise RuntimeError(f"{code}: exchange 接口返回空")
    df["净值日期"] = pd.to_datetime(df["净值日期"])
    nav = df[["净值日期", "单位净值", "日增长率"]].copy()
    cum = df[["净值日期", "累计净值"]].copy()
    empty_div = pd.DataFrame(columns=["净值日期", "每10份分红", "除息日"])
    empty_split = pd.DataFrame(columns=["净值日期", "拆分类型", "拆分明细"])
    return {"nav": nav, "cum": cum, "div": empty_div, "split": empty_split,
            "source": "fund_exchange_nav_hist_em"}


def verify_and_build(code: str) -> dict | None:
    """抓取 + 复权四重验证。返回 meta（失败返回 None 并打印原因）。断点续传。"""
    out_csv = OUT_DIR / f"adj_nav_{code}.csv"
    if out_csv.exists():
        print(f"{code}: 已存在，跳过")
        return None
    is_etf = code.startswith(("51", "15", "56", "58", "50"))
    try:
        if is_etf:
            data = fetch_exchange_open(code)
        else:
            data = fetch_all(code)
    except Exception as e:  # noqa: BLE001
        print(f"{code}: FETCH FAIL {type(e).__name__}: {str(e)[:80]}")
        return {"code": code, "error": f"fetch {type(e).__name__}: {str(e)[:80]}"}
    try:
        nav, meta = build(code, data)
        nav.to_csv(out_csv, index=False, encoding="utf-8-sig")
        meta["code"] = code
        if is_etf:
            meta["data_source"] = "exchange_nav"
        return meta
    except Exception as e:  # noqa: BLE001
        print(f"{code}: BUILD FAIL {type(e).__name__}: {str(e)[:80]}")
        return {"code": code, "error": f"build {type(e).__name__}: {str(e)[:80]}"}


def fetch_holdings(code: str) -> None:
    raw_csv = RAW_DIR / f"{code}.csv"
    if raw_csv.exists():
        return
    frames = []
    for y in HOLD_YEARS:
        for _ in range(2):
            try:
                df = ak.fund_portfolio_hold_em(symbol=code, date=str(y))
                break
            except Exception:  # noqa: BLE001
                df = None
                time.sleep(1)
        if df is not None and not df.empty:
            df["fund_code"] = code
            frames.append(df)
    if frames:
        pd.concat(frames, ignore_index=True).to_csv(raw_csv, index=False,
                                                    encoding="utf-8-sig")


def merge_holdings() -> tuple[pd.DataFrame, pd.DataFrame]:
    """把 out/holdings_raw/*.csv 合并升级主分表（与 poc_holdings.py 口径一致）。"""
    parts = []
    for f in sorted(RAW_DIR.glob("*.csv")):
        parts.append(pd.read_csv(f, dtype={"fund_code": str}))
    if not parts:
        raise RuntimeError("holdings_raw 为空")
    all_h = pd.concat(parts, ignore_index=True)
    is_top10 = all_h["季度"].str.contains("1季度|3季度", regex=True)
    top10 = all_h[is_top10].copy()
    full = all_h[~is_top10].copy()
    top10["report_type"] = "top10_quarterly"
    top10["truncated_at_100"] = False
    top10["disclosure_note"] = "季报披露滞后约15个工作日，PIT 使用时以公告日为准"
    cnt = full.groupby(["fund_code", "季度"]).size()
    full["truncated_at_100"] = full.set_index(["fund_code", "季度"]).index.map(
        (cnt == 100).to_dict())
    full["report_type"] = "full_semiannual_or_annual"
    return top10, full


def main() -> int:
    t0 = time.time()
    snap = take_snapshot()
    reg_codes = load_registry_codes()
    exclude = set(BASE_ACTIVE) | set(LIFECYCLE) | set(BASE_DELISTED) | reg_codes
    candidates = pick_candidates(snap, exclude, need=len(STRATA) and 36)

    # 选样：历史深度验证（首日 <= 2019-01-01），不合格换备选
    picked_active: list[str] = list(BASE_ACTIVE)
    rejected = {}
    for code in candidates:
        if len(picked_active) >= 36 + len(BASE_ACTIVE):
            break
        try:
            nav = ak.fund_open_fund_info_em(symbol=code, indicator="单位净值走势")
        except Exception:  # noqa: BLE001
            rejected[code] = "fetch_fail"
            continue
        if nav is None or nav.empty:
            rejected[code] = "empty"
            continue
        first = pd.to_datetime(nav["净值日期"]).min()
        if first > pd.Timestamp(FIRST_DAY_LIMIT):
            rejected[code] = f"first_day={first.date()}"
            continue
        picked_active.append(code)

    need = 50 - len(picked_active) - len(LIFECYCLE) - len(BASE_DELISTED)
    if need > 0:
        raise RuntimeError(f"存续样本不足: 还缺 {need} 只（备选被历史深度筛完后不够）")

    universe = picked_active + LIFECYCLE + BASE_DELISTED
    print(f"最终名单 {len(universe)} 只（存续 {len(picked_active)} + "
          f"生命周期 {len(LIFECYCLE)} + 清盘 {len(BASE_DELISTED)}）")
    print(f"备选淘汰 {len(rejected)} 只: {list(rejected.items())[:6]} ...")

    # 净值复权批量
    metas = []
    for code in universe:
        m = verify_and_build(code)
        if m:
            metas.append(m)

    # 持仓批量
    for code in universe:
        try:
            fetch_holdings(code)
        except Exception as e:  # noqa: BLE001
            print(f"{code}: holdings FAIL {type(e).__name__}")

    top10, full = merge_holdings()
    top10.to_csv(OUT_DIR / "holdings_top10.csv", index=False, encoding="utf-8-sig")
    full.to_csv(OUT_DIR / "holdings_full_truncated.csv", index=False, encoding="utf-8-sig")

    ok = [m for m in metas if "error" not in m]
    fails = [m for m in metas if "error" in m]
    summary = {
        "run_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "n_universe": len(universe),
        "active": len(picked_active),
        "lifecycle_new": LIFECYCLE,
        "rejected_candidates": rejected,
        "nav_ok": len(ok), "nav_fail": [m["code"] for m in fails],
        "fail_detail": fails,
        "holdings_top10_rows": len(top10),
        "holdings_full_rows": len(full),
        "holdings_truncated_periods": int(full["truncated_at_100"].sum()),
        "elapsed_sec": round(time.time() - t0, 1),
    }
    (OUT_DIR / "batch50_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"净值 OK {len(ok)} / FAIL {len(fails)} | 持仓 top10 {len(top10)} 行 / "
          f"full {len(full)} 行（截断期 {summary['holdings_truncated_periods']} 个）")
    print(f"elapsed {summary['elapsed_sec']}s -> batch50_summary.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
