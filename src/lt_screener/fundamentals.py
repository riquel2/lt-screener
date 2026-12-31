"""基本面数据源：AKShare（东方财富数据中心）+ 交易所股票列表。

覆盖字段（规范名 → 数据来源）：
    roe              ← 业绩报表「净资产收益率」（加权，报告期口径，非年化）
    gross_margin     ← 「销售毛利率」
    net_margin       ← 归母净利润 / 营业总收入 × 100
    revenue_yoy      ← 「营业总收入-同比增长」
    profit_yoy       ← 「净利润-同比增长」
    ocf_to_netprofit ← 经营性现金流净额 / 归母净利润（同为报告期累计口径）
    debt_ratio       ← 资产负债表「资产负债率」
    dividend_per_share ← 东财分红送配「每 10 股派息」÷ 10（股息率在装配时用 每股派息/现价 计算）
    industry         ← 业绩报表「所处行业」（东财行业分类）
    listed_date      ← 上交所/深交所/北交所股票列表

PIT 口径（Point-in-Time，收紧版，照 stock-analysis-plugin `_stock_financials --as-of` 的双分支）：
- 有公告日：`notice_date > as_of` 的记录不采纳，采纳的记录标
  `pit_status = disclosure_date_filtered_no_revision_history`（提供方只有重述后最新值，无修订历史）；
- **没有公告日：直接剔除，不得回退到报告期去推断**（标 `missing_disclosure_date`）——
  无法证明这条财报在 as_of 前已公开，就不能拿来做当天的打分；
- 若整张业绩报表都缺公告日，直接抛错拒绝出数（宁可不给数，也不漏后视）。
"""

from __future__ import annotations

import json
import math
import urllib.parse
import urllib.request
from datetime import date
from typing import Any

import akshare as ak
import pandas as pd

_H = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
    "Referer": "https://data.eastmoney.com/",
}

# PIT 状态枚举（写进每条记录与 meta，AI/下游不用猜口径）
PIT_FILTERED = "disclosure_date_filtered_no_revision_history"
PIT_PARTIAL = "disclosure_date_filtered_partial"
PIT_MISSING = "missing_disclosure_date"
PIT_FUTURE = "future_notice_date"


def _clean(v: Any) -> Any:
    """把 NaN / numpy 标量转成 Python 原生值；NaN → None。"""
    if v is None:
        return None
    if isinstance(v, float) and math.isnan(v):
        return None
    try:
        if pd.isna(v):
            return None
    except (TypeError, ValueError):
        pass
    if hasattr(v, "item"):
        try:
            return v.item()
        except Exception:  # noqa: BLE001
            return v
    return v


def _num(v: Any) -> float | None:
    v = _clean(v)
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def pit_filter(notice_date: str | None, as_of_s: str) -> tuple[bool, str]:
    """Point-in-Time 判定：公告日缺失或晚于基准日都不采纳。

    Args:
        notice_date: 最新公告日期（YYYY-MM-DD 或空）。
        as_of_s: 基准日（YYYY-MM-DD）。

    Returns:
        (是否采纳, pit_status)。公告日缺失不会回退到报告期——直接拒绝。
    """
    d = str(notice_date or "").strip()[:10]
    if not d:
        return False, PIT_MISSING
    if d > str(as_of_s)[:10]:
        return False, PIT_FUTURE
    return True, PIT_FILTERED


def latest_report_period(as_of: date) -> str:
    """推算 as_of 当天已披露的最新报告期（YYYYMMDD）。

    披露截止：年报 4-30、一季报 4-30、半年报 8-31、三季报 10-31。
    留 ~2 天缓冲，返回该时点理应可见的最近报告期。
    """
    y = as_of.year
    candidates: list[tuple[date, str]] = []
    for yy in (y, y - 1):
        candidates += [
            (date(yy, 10, 31), f"{yy}0930"),
            (date(yy, 8, 31), f"{yy}0630"),
            (date(yy, 4, 30), f"{yy}0331"),
            (date(yy, 4, 30), f"{yy - 1}1231"),
        ]
    candidates.sort(key=lambda x: x[0], reverse=True)
    for deadline, period in candidates:
        if as_of >= deadline:
            return period
    # 兜底：上一年的三季报
    return f"{y - 1}0930"


def _fetch_dividend_per_share(as_of: date) -> dict[str, float]:
    """从东财「分红送配」取最近一个年度方案的每股现金分红（元/股）。

    东财的「最新股息率 ZXGXL」字段在业绩报表里大量为空（实测 5900 只里只有 333 只有值），
    覆盖度不足以做横截面打分，所以改用「每股派息 ÷ 现价」现算：不派息的公司记为 0。
    """
    out: dict[str, float] = {}
    period = f"{as_of.year - 1}1231"  # 上一完整年度分红方案
    for attempt in (period, f"{as_of.year - 1}0630"):
        try:
            df = ak.stock_fhps_em(date=attempt)
        except Exception:  # noqa: BLE001
            continue
        if df is None or df.empty:
            continue
        for code, ratio in zip(df.get("代码", []), df.get("现金分红-现金分红比例", [])):
            c = str(_clean(code) or "").strip()
            r = _num(ratio)  # 每 10 股派息（元）
            if c and r is not None and r > 0:
                dpi = r / 10.0
                out[c] = max(out.get(c, 0.0), dpi)
        break
    return out


def _fetch_listed_dates() -> dict[str, str]:
    """上交所主板+科创板、深交所、北交所股票上市日期；任一失败静默跳过。"""
    out: dict[str, str] = {}

    def _put(code: Any, d: Any) -> None:
        code_s = str(_clean(code) or "").strip()
        d_s = str(_clean(d) or "").strip()[:10]
        if code_s and d_s:
            out[code_s] = d_s

    try:
        df = ak.stock_info_sh_name_code(symbol="主板A股")
        for c, d in zip(df["证券代码"], df["上市日期"]):
            _put(c, d)
    except Exception:  # noqa: BLE001
        pass
    try:
        df = ak.stock_info_sh_name_code(symbol="科创板")
        for c, d in zip(df["证券代码"], df["上市日期"]):
            _put(c, d)
    except Exception:  # noqa: BLE001
        pass
    try:
        df = ak.stock_info_sz_name_code(symbol="A股列表")
        for c, d in zip(df["A股代码"], df["A股上市日期"]):
            _put(c, d)
    except Exception:  # noqa: BLE001
        pass
    try:
        df = ak.stock_info_bj_name_code()
        for c, d in zip(df["证券代码"], df["上市日期"]):
            _put(c, d)
    except Exception:  # noqa: BLE001
        pass
    return out


def fetch_fundamentals(as_of: date) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """拉取 as_of 当天可见的全市场基本面（按股票代码索引）。

    Returns:
        (fundamentals, meta)
        fundamentals[code] = {roe, gross_margin, net_margin, revenue_yoy, profit_yoy,
                              ocf_to_netprofit, debt_ratio, dividend_yield, industry,
                              notice_date, report_period}
        meta = {"report_period": "20260930", "count": n, "listed_dates": {code: date}}

    Raises:
        RuntimeError: 业绩报表接口不可用（无数据）。
    """
    period = latest_report_period(as_of)
    as_of_s = as_of.isoformat()

    yjbb = ak.stock_yjbb_em(date=period)
    if yjbb is None or yjbb.empty:
        raise RuntimeError(f"业绩报表为空: period={period}")

    zcfz = ak.stock_zcfz_em(date=period)
    xjll = ak.stock_xjll_em(date=period)
    debt_map = {
        str(_clean(c)).strip(): _num(r)
        for c, r in zip(zcfz.get("股票代码", []), zcfz.get("资产负债率", []))
    }
    ocf_map = {
        str(_clean(c)).strip(): _num(v)
        for c, v in zip(xjll.get("股票代码", []), xjll.get("经营性现金流-现金流量净额", []))
    }
    dps_map = _fetch_dividend_per_share(as_of)
    listed = _fetch_listed_dates()

    out: dict[str, dict[str, Any]] = {}
    skipped_pit = 0
    skipped_missing_notice = 0
    for _, row in yjbb.iterrows():
        code = str(_clean(row.get("股票代码")) or "").strip()
        if not code:
            continue
        notice = _clean(row.get("最新公告日期"))
        notice_s = str(notice)[:10] if notice is not None else ""
        # Point-in-Time：公告日缺失 = 无法证明当时已公开（不得回退报告期）；公告日晚于基准日 = 未来信息
        ok, pit_status = pit_filter(notice_s, as_of_s)
        if not ok:
            if pit_status == PIT_MISSING:
                skipped_missing_notice += 1
            else:
                skipped_pit += 1
            continue

        revenue = _num(row.get("营业总收入-营业总收入"))
        net_profit = _num(row.get("净利润-净利润"))
        ocf = ocf_map.get(code)
        net_margin = (net_profit / revenue * 100.0) if (net_profit is not None and revenue) else None
        ocf_to_np = (ocf / net_profit) if (ocf is not None and net_profit and net_profit > 0) else None

        out[code] = {
            "roe": _num(row.get("净资产收益率")),
            "gross_margin": _num(row.get("销售毛利率")),
            "net_margin": net_margin,
            "revenue_yoy": _num(row.get("营业总收入-同比增长")),
            "profit_yoy": _num(row.get("净利润-同比增长")),
            "ocf_to_netprofit": ocf_to_np,
            "debt_ratio": debt_map.get(code),
            "dividend_per_share": dps_map.get(code, 0.0),  # 元/股；无分红方案记 0
            "industry": (_clean(row.get("所处行业")) or None),
            "notice_date": notice_s,
            "report_period": period,
            "listed_date": listed.get(code),
            "pit_status": pit_status,
        }

    if not out and skipped_missing_notice:
        raise RuntimeError(
            f"业绩报表缺少公告日（{skipped_missing_notice} 条）：无法做 PIT 过滤，拒绝使用重述后数据"
        )
    meta = {
        "report_period": period,
        "count": len(out),
        "skipped_future_notice": skipped_pit,
        "skipped_missing_notice": skipped_missing_notice,
        "listed_dates_count": len(listed),
        # 整表口径：全部带公告日 = filtered；有条目缺公告日被剔除 = partial（已降级）
        "pit_status": PIT_PARTIAL if skipped_missing_notice else PIT_FILTERED,
    }
    return out, meta
