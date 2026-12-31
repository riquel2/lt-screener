"""快照装配：把「腾讯实时行情 + 东财基本面 + 交易所上市日期」拼成规范化的候选行。

数据流：
    ak.stock_info_a_code_name()                → 全 A 代码表（约 5500 只）
    tencent.fetch_quotes(codes)                → 现价/涨跌/成交额/PE_TTM/PB/市值/换手/量比
    fundamentals.fetch_fundamentals(as_of)     → ROE/毛利率/增速/负债率/现金流/股息率/行业/公告日
    → rows: [{code, name, industry, listed_date, metrics{...}}]

趋势字段 close_to_ma250 不在这里算（需要逐只拉 K 线），由调用方对高分候选再补齐。
"""

from __future__ import annotations

import json
import time
import urllib.request
from datetime import date
from typing import Any, Iterable, Mapping

import akshare as ak

from . import fundamentals, tencent

_CNINFO_LIST = "http://www.cninfo.com.cn/new/data/szse_stock.json"

# 行情覆盖率闸门：整体与分板块都要 >= 90%，否则视为本次抓取残缺（限流/断连），
# 宁可丢弃本次快照保留旧快照，也不用残缺样本去覆盖打分与调仓依据。
MIN_COVERAGE = 0.90
BOARD_MIN_SIZE = 20
# 基本面覆盖率闸门：有行情的股票里必须有 ≥ 80% 拿到基本面记录。
# 否则（东财接口挂掉时 build_snapshot 会降级成空 fund）整张表只剩估值维度，
# 打分结果没有意义，必须拒绝落库而不是悄悄写一张废快照。
MIN_FUND_COVERAGE = 0.80


def board_of(code: str) -> str:
    """按代码前缀判板块：科创板 / 沪市主板 / 创业板 / 北交所 / 深市主板。"""
    c = str(code).strip().zfill(6)
    if c.startswith(("688", "689")):
        return "科创板"
    if c.startswith("6"):
        return "沪市主板"
    if c.startswith(("300", "301")):
        return "创业板"
    if c.startswith(("4", "8", "9")):
        return "北交所"
    return "深市主板"


def coverage_report(
    codes_names: Iterable[tuple[str, str]],
    quotes: Mapping[str, Any],
) -> dict[str, Any]:
    """统计行情覆盖率：整体 + 分板块（覆盖率 = 有行情记录的代码 / 代码表只数）。"""
    codes = [str(c) for c, _ in codes_names]
    total = len(codes)
    covered = sum(1 for c in codes if c in quotes)
    boards: dict[str, dict[str, Any]] = {}
    for c in codes:
        e = boards.setdefault(board_of(c), {"total": 0, "covered": 0})
        e["total"] += 1
        if c in quotes:
            e["covered"] += 1
    for e in boards.values():
        e["ratio"] = round(e["covered"] / e["total"], 4) if e["total"] else 0.0
    return {
        "total": total,
        "covered": covered,
        "ratio": round(covered / total, 4) if total else 0.0,
        "by_board": boards,
    }


def coverage_gate(
    cov: Mapping[str, Any],
    *,
    min_ratio: float = MIN_COVERAGE,
    min_board_size: int = BOARD_MIN_SIZE,
) -> tuple[bool, list[str]]:
    """覆盖率闸门：整体与每个「够大」的板块都必须达到 min_ratio。"""
    problems: list[str] = []
    if not cov.get("total"):
        return False, ["代码表为空"]
    if float(cov.get("ratio") or 0.0) < min_ratio:
        problems.append(f"整体行情覆盖率 {cov.get('ratio', 0):.1%} < {min_ratio:.0%}（{cov.get('covered')}/{cov.get('total')}）")
    for name, e in sorted((cov.get("by_board") or {}).items()):
        if e["total"] >= min_board_size and e["ratio"] < min_ratio:
            problems.append(f"{name} 覆盖率 {e['ratio']:.1%} < {min_ratio:.0%}（{e['covered']}/{e['total']}）")
    return (not problems), problems


def _codes_from_cninfo() -> list[tuple[str, str]]:
    """兜底：从巨潮股票列表取全 A 代码与名称（category == 'A股'）。"""
    req = urllib.request.Request(
        _CNINFO_LIST,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
            "Referer": "http://www.cninfo.com.cn/",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.loads(r.read().decode("utf-8", "ignore"))
    return [
        (str(x["code"]).zfill(6), str(x.get("zwjc") or "").strip())
        for x in data.get("stockList") or []
        if x.get("category") == "A股" and x.get("code")
    ]


def fetch_all_codes() -> list[tuple[str, str]]:
    """全 A 股（沪/深/北）代码与名称。

    主路径 akshare（上交所接口在部分网络下会超时，重试一次）；
    失败后降级到巨潮股票列表，保证流水线不会因为单一接口抖动而中断。
    """
    for attempt in range(2):
        try:
            df = ak.stock_info_a_code_name()
            return [(str(c).strip().zfill(6), str(n).strip()) for c, n in zip(df["code"], df["name"])]
        except Exception:  # noqa: BLE001
            time.sleep(1.5 * (attempt + 1))
    return _codes_from_cninfo()


def assemble_rows(
    codes_names: Iterable[tuple[str, str]],
    quotes: dict[str, dict[str, Any]],
    fund: dict[str, dict[str, Any]],
    source: str = "tencent_qt",
) -> list[dict[str, Any]]:
    """纯函数：把行情与基本面拼成规范行（便于单测，不联网）。

    Args:
        source: 行情来源标记（写进每行 metrics.data_source，防止复权/不复权口径混库）。
    """
    rows: list[dict[str, Any]] = []
    for code, name in codes_names:
        q = quotes.get(code)
        if not q or q.get("price") is None:
            continue
        f = fund.get(code) or {}
        price = q.get("price")
        dps = f.get("dividend_per_share")
        dividend_yield = (dps / price * 100.0) if (dps is not None and price) else None
        amount = q.get("amount")
        metrics: dict[str, Any] = {
            "data_source": source,               # 行情来源标记（腾讯 qt 实时快照，不复权）
            "quote_ts": q.get("ts"),             # 行情时间戳（腾讯 qt 返回，如 20261231150500）：核验数据日期/时效
            "close": price,
            "prev_close": q.get("prev_close"),   # 交易所口径昨收（除权日已调整），涨跌停/除权判断用
            "open": q.get("open"),               # 开盘价，账本「信号日 D-1 → 调仓日开盘」成交用
            "pct": q.get("pct"),
            "amount": amount,
            # 成交额 0 是"停牌/无成交"而非缺失：显式标记，下游（账本/回测）据此判不可交易
            "trade_status": "no_trade" if (amount is not None and amount <= 0) else "ok",
            "market_cap": q.get("market_cap"),
            "turnover_rate": q.get("turnover_rate"),
            "vol_ratio": q.get("vol_ratio"),
            "pe_ttm": q.get("pe_ttm"),
            "pb": q.get("pb"),
            "roe": f.get("roe"),
            "gross_margin": f.get("gross_margin"),
            "net_margin": f.get("net_margin"),
            "revenue_yoy": f.get("revenue_yoy"),
            "profit_yoy": f.get("profit_yoy"),
            "ocf_to_netprofit": f.get("ocf_to_netprofit"),
            "debt_ratio": f.get("debt_ratio"),
            "dividend_yield": dividend_yield,
        }
        rows.append(
            {
                "code": code,
                "name": q.get("name") or name,
                "industry": f.get("industry"),
                "listed_date": f.get("listed_date"),
                "metrics": metrics,
            }
        )
    return rows


def summarize_quote_times(quotes: Mapping[str, Any]) -> dict[str, Any]:
    """从腾讯行情时间戳（14 位 YYYYMMDDHHMMSS）汇总行情日期分布。

    用途：落库前核验「抓到的行情真的是 as_of 那天的数据」——周末/盘前跑会得到上一交易日
    的时间戳、盘中跑会得到当天的未收盘时间戳；没有这道核验，`run --date 旧日期` 会把
    现在抓到的实时价贴上任意日期标签写进快照库（污染信号与回测）。

    Returns:
        {"quote_dates": {date: n}, "quote_date": 众数日期|None, "quote_time": 该日最大时间 HH:MM:SS|None}
    """
    counts: dict[str, int] = {}
    latest: dict[str, str] = {}
    for q in quotes.values():
        ts = str(q.get("ts") or "").strip()
        if len(ts) < 8 or not ts[:8].isdigit():
            continue
        d = f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}"
        counts[d] = counts.get(d, 0) + 1
        if ts > latest.get(d, ""):
            latest[d] = ts
    if not counts:
        return {"quote_dates": {}, "quote_date": None, "quote_time": None}
    # 众数日期：停牌股可能停在旧时间戳，按覆盖最广的日期判定本次抓取属于哪一天
    mode_date = max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0]
    raw = latest.get(mode_date, "")
    t = f"{raw[8:10]}:{raw[10:12]}:{raw[12:14]}" if len(raw) >= 14 else None
    return {"quote_dates": counts, "quote_date": mode_date, "quote_time": t}


def quote_date_gate(meta: Mapping[str, Any], as_of_iso: str) -> str:
    """核验行情日期是否与基准日一致；一致返回 ""，否则返回拒绝原因。"""
    qd = meta.get("quote_date")
    if not qd:
        return "无法确认行情时间戳（腾讯行情未返回 ts）：不能证明这是基准日的行情"
    if str(qd) != str(as_of_iso):
        counts = meta.get("quote_dates") or {}
        dist = "、".join(f"{d}×{n}" for d, n in sorted(counts.items(), key=lambda kv: -kv[1])[:3])
        return (
            f"行情时间戳日期 {qd} 与基准日 {as_of_iso} 不一致（分布：{dist or qd}）："
            "实时接口只能拿到现在的行情，不能回填/覆盖历史日；请改用与行情同日的基准日，或先 --dry-run 预演"
        )
    return ""


def build_snapshot(as_of: date, verbose: bool = False) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """抓取当日全市场快照（行情 + 基本面）。

    Args:
        as_of: 基准日（用于财报 Point-in-Time 过滤与报告期推算）。
        verbose: 打印进度。

    Returns:
        (rows, meta) —— rows 已按 code 排序；meta 记录各数据源条数与报告期，
        并带覆盖度自检：coverage（整体+分板块）、coverage_ok / coverage_problems（交给调用方决定
        是否落库）、no_trade（成交额 0/无价，停牌未成交）与 missing（代码表里有、行情里没有）。

    Raises:
        RuntimeError: 连行情都拿不到时抛出（避免静默出空报告）。
    """
    codes_names = fetch_all_codes()
    if verbose:
        print(f"[snapshot] 代码表 {len(codes_names)} 只")

    quotes = tencent.fetch_quotes([c for c, _ in codes_names])
    if verbose:
        print(f"[snapshot] 腾讯行情 {len(quotes)} 只")
    if not quotes:
        raise RuntimeError("腾讯行情为空：网络不可用或被限流")

    try:
        fund, fmeta = fundamentals.fetch_fundamentals(as_of)
    except Exception as exc:  # noqa: BLE001 - 基本面失败时降级为纯行情
        fund, fmeta = {}, {"error": str(exc)}
    if verbose:
        print(f"[snapshot] 基本面 {len(fund)} 只，报告期 {fmeta.get('report_period')}")

    rows = assemble_rows(codes_names, quotes, fund, source="tencent_qt")
    rows.sort(key=lambda r: r["code"])

    cov = coverage_report(codes_names, quotes)
    ok, problems = coverage_gate(cov)
    # 基本面覆盖闸门：有行情的股票中拿到基本面记录的比例（fund 为空 = 东财接口挂了/被 PIT 清空）
    covered_codes = [c for c, _ in codes_names if c in quotes]
    fund_hit = sum(1 for c in covered_codes if c in fund)
    fund_cov = round(fund_hit / len(covered_codes), 4) if covered_codes else 0.0
    if fund_cov < MIN_FUND_COVERAGE:
        ferr = fmeta.get("error") if isinstance(fmeta, dict) else None
        problems = list(problems) + [
            f"基本面覆盖率 {fund_cov:.1%} < {MIN_FUND_COVERAGE:.0%}（{fund_hit}/{len(covered_codes)}"
            + (f"；{str(ferr)[:120]}" if ferr else "")
            + "）"
        ]
        ok = False
    qt = summarize_quote_times(quotes)
    no_trade = [
        c
        for c, _ in codes_names
        if c in quotes
        and ((quotes[c].get("amount") is not None and quotes[c].get("amount") <= 0) or quotes[c].get("price") is None)
    ]
    meta = {
        "codes": len(codes_names),
        "quotes": len(quotes),
        "fundamentals": len(fund),
        "fundamentals_meta": fmeta,
        "fundamentals_coverage": fund_cov,
        "coverage": cov,
        "coverage_ok": ok,
        "coverage_problems": problems,
        "no_trade": len(no_trade),
        "no_trade_sample": no_trade[:10],
        "missing": cov["total"] - cov["covered"],
        "quote_dates": qt["quote_dates"],
        "quote_date": qt["quote_date"],
        "quote_time": qt["quote_time"],
    }
    return rows, meta
