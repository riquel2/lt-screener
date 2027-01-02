"""PoC Step 2 — 复权净值重建 + 四重验证（v2，修正 V1/V3 后的正式版）。

复权递推（财富口径，分红再投资 + 拆分/折算）：
    普通日:   wealth_t = wealth_{t-1} * nav_t / nav_{t-1}
    除息日:   wealth_t = wealth_{t-1} * (nav_t + D) / nav_{t-1}     D=每份现金分红
    折算日:   wealth_t = wealth_{t-1} * f * nav_t / nav_{t-1}       f=份额折算比例(份额倍增)

验证（全部独立于递推公式与事件表本身）：
    V1 事件级对齐: 东财「日增长率」已含分红再投资 ——
        除息日: ((nav_ex+D)/nav_prev-1)*100 vs 日增长率, 容差 0.01pp（公布值保留2位小数）
        折算日: f*nav_t/nav_prev ≈ 1 且 日增长率 ≈ 0
        （旧版「nav跌幅≈D」假设错误：除息日当天还有市场涨跌，已废弃）
    V2 全序列交叉: 复权日收益 vs 东财日增长率逐日比对（独立管线，含分红/折算日）
    V3 事件完整性: akshare 分红送配详情∪拆分详情 vs xalpha pingzhongdata 端点 comment 标记
        —— 两个独立数据端点的事件集合必须一致
    V4 总收益交叉: 复权总收益 ≥ 累计净值口径总收益 - 容差
        （累计净值=单位净值+Σ现金分红，不含再投资增值；若分红后净值上涨，复权必然更高）

空 DataFrame 即失败纪律：净值表为空直接报错；拆分/分红表为空需注明「该基金确实无此事件」。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import akshare as ak
import numpy as np
import pandas as pd

OUT_DIR = Path(__file__).resolve().parent.parent / "out"

FUNDS = {
    "002001": "华夏回报混合A",
    "070002": "嘉实增长混合A",
    "161005": "富国天惠成长混合(LOF)A",
    "163402": "兴全趋势投资混合(LOF)A",
    "160505": "博时主题行业混合(LOF)",
    "110022": "易方达消费行业股票A",
    "260108": "景顺长城新兴成长混合A",
    "519069": "汇添富价值精选混合A",
    # 清盘样本
    "017419": "华商创新医疗混合(已清盘)",
    "010850": "海富通富利三个月持有A(已清盘)",
}

TOL_PP = 0.01      # V1 事件级容差（百分点）：东财日增长率公布值保留2位小数
TOL_PUB = 0.05     # V2 全序列容差：覆盖东财估值日边界/舍入披露惯例
TOL_BUILDUP = 1.5  # 建仓期例外上限（pp）：新基金成立90天内东财日增长率报0
TOL_SPLIT = 0.005  # 折算连续性容差：公告比例只给4位小数（如 1:3.9939）


def parse_dividend(raw: str) -> float | None:
    if not isinstance(raw, str):
        return None
    m = re.search(r"每10份派现金([\d.]+)元", raw)
    return float(m.group(1)) / 10.0 if m else None


def parse_split(raw: str) -> float | None:
    """'1:3.9939' -> 份额倍增因子 3.9939。"""
    if not isinstance(raw, str):
        return None
    m = re.match(r"1:([\d.]+)", raw.strip())
    return float(m.group(1)) if m else None


def fetch_all(code: str) -> dict:
    out = {}
    for key, ind in [("nav", "单位净值走势"), ("cum", "累计净值走势"),
                     ("div", "分红送配详情"), ("split", "拆分详情")]:
        out[key] = ak.fund_open_fund_info_em(symbol=code, indicator=ind)
        if key == "nav" and (out["nav"] is None or out["nav"].empty):
            raise RuntimeError(f"{code} 单位净值走势为空 —— 空表即失败")
    return out


def build(code: str, data: dict) -> tuple[pd.DataFrame, dict]:
    nav = data["nav"].copy()
    nav["净值日期"] = pd.to_datetime(nav["净值日期"])
    nav = nav.sort_values("净值日期").reset_index(drop=True)
    nav["单位净值"] = pd.to_numeric(nav["单位净值"])
    nav["日增长率"] = pd.to_numeric(nav["日增长率"], errors="coerce")

    divs: dict[pd.Timestamp, float] = {}
    unparsed = []
    if not data["div"].empty:
        for _, row in data["div"].iterrows():
            d = parse_dividend(row.get("每10份分红", ""))
            if d is None:
                unparsed.append(f"{row.get('年份','?')}|{row.get('除息日','?')}|{row.get('每10份分红','?')}")
                continue
            divs[pd.Timestamp(row["除息日"])] = d
    splits: dict[pd.Timestamp, float] = {}
    if not data["split"].empty:
        for _, row in data["split"].iterrows():
            f = parse_split(row.get("拆分折算比例", ""))
            if f is None:
                unparsed.append(f"SPLIT|{row.get('拆分折算日','?')}|{row.get('拆分折算比例','?')}")
                continue
            splits[pd.Timestamp(row["拆分折算日"])] = f

    # ---- V1a 拆分/折算事件预核对（先核对、后应用；162413 实训） ----
    # 分级基金的「份额折算」多为 A/B 子份额折算，对母基金净值序列没有 nav 重置效果
    # （162413 实测 5/7 连续性失败）；连续性核对失败的折算不得机械应用，剔除并记录。
    v1_events, v1_fail = [], []
    skipped_splits: list[str] = []
    to_skip: list[pd.Timestamp] = []
    for z_date, f in sorted(splits.items()):
        idx = nav.index[nav["净值日期"] == z_date]
        if len(idx) == 0 or idx[0] == 0:
            v1_fail.append({"type": "split", "date": str(z_date.date()), "f": f, "issue": "折算日不在净值序列"})
            continue
        i = idx[0]
        cont = f * nav["单位净值"].iloc[i] / nav["单位净值"].iloc[i - 1]
        pub = nav["日增长率"].iloc[i]
        ok = abs(cont - 1.0) <= TOL_SPLIT and (pub != pub or abs(pub) <= 0.5)
        v1_events.append({"type": "split", "date": str(z_date.date()), "f": f,
                          "continuity": round(cont, 6), "published_pct": pub, "pass": bool(ok)})
        if ok:
            continue
        v1_fail.append(v1_events[-1])
        skipped_splits.append(str(z_date.date()))
        to_skip.append(z_date)
    for k in to_skip:
        del splits[k]

    # 财富口径递推
    wealth = np.ones(len(nav))
    for i in range(1, len(nav)):
        date_i = nav["净值日期"].iloc[i]
        prev_nav = nav["单位净值"].iloc[i - 1]
        cur_nav = nav["单位净值"].iloc[i]
        d = divs.get(date_i, 0.0)
        f = splits.get(date_i, 1.0)
        wealth[i] = wealth[i - 1] * f * (cur_nav + d) / prev_nav
    nav["adj_wealth"] = wealth

    # ---- V1b 分红事件级对齐（东财日增长率 = 独立基准） ----
    for ex_date, d in sorted(divs.items()):
        idx = nav.index[nav["净值日期"] == ex_date]
        if len(idx) == 0 or idx[0] == 0:
            v1_fail.append({"type": "div", "date": str(ex_date.date()), "issue": "除息日不在净值序列"})
            continue
        i = idx[0]
        calc = ((nav["单位净值"].iloc[i] + d) / nav["单位净值"].iloc[i - 1] - 1) * 100
        pub = nav["日增长率"].iloc[i]
        ok = pub == pub and abs(calc - pub) <= TOL_PP  # pub 非 NaN
        v1_events.append({"type": "div", "date": str(ex_date.date()), "D": round(d, 4),
                          "calc_pct": round(calc, 4), "published_pct": pub, "pass": bool(ok)})
        if not ok:
            v1_fail.append(v1_events[-1])

    # ---- V2 全序列日收益交叉（含披露惯例分类） ----
    adj_ret = nav["adj_wealth"].pct_change() * 100
    diff = (adj_ret - nav["日增长率"]).abs()
    mask = nav["日增长率"].notna()
    mask.iloc[0] = False
    inception = nav["净值日期"].iloc[0]
    hard_fail_mask = pd.Series(False, index=nav.index)
    buildup = 0
    boundary = 0
    for i in nav.index[mask & (diff > TOL_PUB)]:
        pub_i = nav["日增长率"].iloc[i]
        days_from_inception = (nav["净值日期"].iloc[i] - inception).days
        # 建仓期例外：东财对建仓期日增长率报 0
        if pub_i == 0 and days_from_inception <= 90 and abs(adj_ret.iloc[i]) <= TOL_BUILDUP:
            buildup += 1
        else:
            boundary += 1
            hard_fail_mask.iloc[i] = True
    v2 = {"checked": int(mask.sum()),
          "mismatch": int((mask & (diff > TOL_PUB)).sum()),
          "within_tol": int((mask & (diff <= TOL_PUB)).sum()),
          "buildup_exception": buildup,
          "hard_fail": int(hard_fail_mask.sum()),
          "max_abs_diff_pp": float(diff[mask].max()) if mask.any() else None}
    bad = mask & hard_fail_mask
    if bad.any():
        sample = nav.loc[bad].head(5).copy()
        sample["adj_ret_pct"] = adj_ret[bad].head(5)
        v2["mismatch_sample"] = sample[["净值日期", "单位净值", "日增长率", "adj_ret_pct"]].to_dict("records")

    # ---- V4 总收益方向性交叉（累计净值口径不含再投资增值） ----
    cum = data["cum"].copy()
    cum["累计净值"] = pd.to_numeric(cum["累计净值"])
    cum_ret = (cum["累计净值"].iloc[-1] / cum["累计净值"].iloc[0] - 1) * 100
    adj_ret_total = (wealth[-1] - 1) * 100
    v1_ok = {pd.Timestamp(e["date"]) for e in v1_events if e["pass"]}

    meta = {
        "code": code,
        "rows": len(nav),
        "first": str(nav["净值日期"].iloc[0].date()),
        "last": str(nav["净值日期"].iloc[-1].date()),
        "n_dividends": len(divs), "n_splits": len(splits),
        "skipped_splits": skipped_splits,
        "unparsed_events": unparsed,
        "adj_total_return_pct": round(adj_ret_total, 2),
        "cum_nav_total_return_pct": round(cum_ret, 2),
        "v1_events": v1_events, "v1_fail": v1_fail,
        "v2": v2,
        "v1_ok_dates": sorted(str(d.date()) for d in v1_ok),
    }
    return nav, meta


def xalpha_events(code: str) -> tuple[set, str]:
    """独立端点（pingzhongdata JS）取分红/折算日集合。"""
    import xalpha
    fi = xalpha.fundinfo(code)
    sp = fi.price[fi.price["comment"] != 0]
    return set(pd.to_datetime(sp["date"])), fi.price


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    try:
        import xalpha
        XA_VERSION = xalpha.__version__
        HAS_XALPHA = True
    except ImportError:
        XA_VERSION, HAS_XALPHA = None, False

    all_meta = []
    for code, name in FUNDS.items():
        data = fetch_all(code)
        nav, meta = build(code, data)
        nav.to_csv(OUT_DIR / f"adj_nav_{code}.csv", index=False, encoding="utf-8-sig")

        # ---- V3 事件完整性（跨端点） ----
        if HAS_XALPHA:
            try:
                xa_dates, xa_price = xalpha_events(code)
                mine = set()
                for _, row in data["div"].iterrows():
                    d = parse_dividend(row.get("每10份分红", ""))
                    if d is not None:
                        mine.add(pd.Timestamp(row["除息日"]))
                for _, row in data["split"].iterrows():
                    f = parse_split(row.get("拆分折算比例", ""))
                    if f is not None:
                        mine.add(pd.Timestamp(row["拆分折算日"]))
                only_ak = sorted(str(d.date()) for d in mine - xa_dates)
                only_xa = sorted(str(d.date()) for d in xa_dates - mine)
                # only_in_akshare 的事件若已通过 V1 事件级核对（发布日增长率吻合），
                # 判定为 xalpha 端点漏标而非 akshare 多记
                v1_ok = {pd.Timestamp(s) for s in meta["v1_ok_dates"]}
                verified_extra = [d for d in (mine - xa_dates) if pd.Timestamp(d) in v1_ok]
                unverified_extra = [str(d.date()) for d in (mine - xa_dates) if pd.Timestamp(d) not in v1_ok]
                meta["v3_xalpha"] = {
                    "done": True, "xalpha_version": XA_VERSION,
                    "akshare_events": len(mine), "xalpha_events": len(xa_dates),
                    "only_in_akshare": only_ak,
                    "only_in_xalpha": only_xa,
                    "verified_extra_in_akshare": sorted(str(d.date()) for d in verified_extra),
                    "unverified_extra": unverified_extra,
                    "xa_price_rows": len(xa_price),
                    "pass": mine == xa_dates or (not only_xa and not unverified_extra),
                }
            except Exception as e:  # noqa: BLE001
                meta["v3_xalpha"] = {"done": False, "note": f"{type(e).__name__}: {str(e)[:150]}"}

        v1_pass = not meta["v1_fail"]
        v2_pass = meta["v2"]["hard_fail"] == 0
        v3_pass = meta.get("v3_xalpha", {}).get("pass", False)
        v4_pass = meta["adj_total_return_pct"] >= meta["cum_nav_total_return_pct"] - 1.0
        meta["gates"] = {"v1": v1_pass, "v2": v2_pass, "v3": v3_pass, "v4": v4_pass}
        all_meta.append(meta)
        print(f"{code} {name}: divs={meta['n_dividends']} splits={meta['n_splits']} "
              f"adj={meta['adj_total_return_pct']}% cum={meta['cum_nav_total_return_pct']}% | "
              f"V1={'PASS' if v1_pass else 'FAIL:' + str(meta['v1_fail'])} "
              f"V2={'PASS' if v2_pass else 'FAIL'} "
              f"(diffs={meta['v2']['mismatch']}, buildup={meta['v2']['buildup_exception']}, "
              f"max={meta['v2']['max_abs_diff_pp']:.3f}pp) "
              f"V3={'PASS' if v3_pass else 'FAIL/SKIP'} V4={'PASS' if v4_pass else 'FAIL'}")

    (OUT_DIR / "adjusted_nav_validation.json").write_text(
        json.dumps({"xalpha_version": XA_VERSION, "funds": all_meta},
                   ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    print(f"saved -> {OUT_DIR / 'adjusted_nav_validation.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
