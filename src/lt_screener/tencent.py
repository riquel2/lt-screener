"""腾讯行情数据源（qt.gtimg.cn / ifzq.gtimg.cn）+ 新浪日 K 回退，纯标准库。

用途：
1. 批量拉取 A 股实时快照（价格、涨跌幅、PE_TTM、PB、市值、成交额、换手率、量比）；
2. 计算收盘价 / MA250（年线）比值，供趋势闸门使用；
3. 盘中盯观察池（20~30 只）——同一套接口，延迟秒级；
4. 日 K 线（前复权 / 原始价）：优先腾讯 fqkline，被拒或失败时回退新浪日线。

工程约束（照着几个参考仓库的踩坑记录补上）：
- 全局限速 `MIN_INTERVAL=0.2s`（跨线程生效）——公开接口并发 6 路已经够快，再密就会挨限流；
- `ContextVar` 传递运行时间预算：`with deadline_budget(600): ...`，`_get` 在预算耗尽时抛
  `DeadlineExceeded`，不会卡住整条流水线；
- 上游明确拒绝访问（HTTP 401/403/407）抛 `ProviderAccessDenied`，**不重试**，直接换下一个源；
- `SOURCE_STATS` 记录腾讯/新浪各命中次数，供快照落库时写 `data_source`，防止复权口径混库。

字段索引来自对 `qt.gtimg.cn/q=sh600519` 返回串的实际校验：
    1 名称 / 2 代码 / 3 现价 / 4 昨收 / 5 今开 / 32 涨跌幅% / 33 最高 / 34 最低
    37 成交额(万元) / 38 换手率% / 44 流通市值(亿) / 45 总市值(亿) / 46 市净率
    49 量比 / 52 市盈率(动) / 53 市盈率(TTM) / 39 市盈率(静)
"""

from __future__ import annotations

import contextvars
import json
import re
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from typing import Any, Iterable, Iterator, Sequence

QUOTE_URL = "https://qt.gtimg.cn/q={symbols}"
# 实测 web.ifzq.gtimg.cn 会间歇性返回 HTTP 501，ifzq.gtimg.cn（不带 web）更稳；两个都试
KLINE_URLS = (
    "https://ifzq.gtimg.cn/appstock/app/fqkline/get?param={symbol},day,,,{days},qfq",
    "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={symbol},day,,,{days},qfq",
)
# 不复权（原始价）：涨跌停/一字板判定要用交易所口径原始价
KLINE_RAW_URLS = (
    "https://ifzq.gtimg.cn/appstock/app/fqkline/get?param={symbol},day,,,{days},",
    "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={symbol},day,,,{days},",
)
SINA_KLINE_URL = (
    "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
    "CN_MarketData.getKLineData?symbol={symbol}&scale=240&ma=no&datalen={days}"
)
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
    "Referer": "https://gu.qq.com/",
}
_LINE_RE = re.compile(r'v_([a-z]{2}\d{6})="([^"]*)"')

# 索引常量：集中定义，避免魔法数字散落
IDX = {
    "name": 1, "code": 2, "price": 3, "prev_close": 4, "open": 5,
    "pct": 32, "high": 33, "low": 34, "amount_wan": 37, "turnover": 38,
    "float_mv_yi": 44, "total_mv_yi": 45, "pb": 46, "vol_ratio": 49,
    "pe_dyn": 52, "pe_ttm": 53, "pe_static": 39,
}

# ---------------------------------------------------------------------------
# 限速 / 时间预算 / 降级计数
# ---------------------------------------------------------------------------
MIN_INTERVAL = 0.2  # 全局最小请求间隔（秒），跨线程生效
_throttle_lock = threading.Lock()
_last_request = [0.0]

_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar("lt_deadline", default=None)

# 各数据源命中统计（快照落库时写进 data_source / meta，防止复权口径混库）
SOURCE_STATS: dict[str, int] = {
    "tencent": 0,
    "sina": 0,
    "fail": 0,
    "quote_ok": 0,
    "quote_fail": 0,
}


class ProviderAccessDenied(RuntimeError):
    """上游明确拒绝访问（401/403/407）——重试无意义，直接换源。"""


class DeadlineExceeded(RuntimeError):
    """超出本次运行的 deadline 时间预算。"""


@contextmanager
def deadline_budget(seconds: float) -> Iterator[None]:
    """给当前上下文里的所有请求设总预算（秒）；线程池里提交的子任务同样能看到。"""
    token = _DEADLINE.set(time.monotonic() + float(seconds))
    try:
        yield
    finally:
        _DEADLINE.reset(token)


def remaining_budget() -> float | None:
    """剩余预算秒数；未设预算返回 None。"""
    dl = _DEADLINE.get()
    return None if dl is None else dl - time.monotonic()


def _throttle(interval: float | None = None) -> None:
    """全局最小请求间隔（跨线程）：距上次请求不足 interval 秒就睡够。"""
    gap = MIN_INTERVAL if interval is None else float(interval)
    if gap <= 0:
        return
    while True:
        with _throttle_lock:
            now = time.monotonic()
            wait = gap - (now - _last_request[0])
            if wait <= 0:
                _last_request[0] = now
                return
        time.sleep(min(wait, gap))


def to_symbol(code: str) -> str:
    """把 6 位代码转成腾讯符号（sh/sz/bj 前缀）。"""
    c = str(code).strip()
    if c.startswith(("6",)):
        return f"sh{c}"
    if c.startswith(("0", "3")):
        return f"sz{c}"
    return f"bj{c}"  # 4/8/9 开头（北交所，含 920 新代码段）


def _get(url: str, timeout: float = 15.0, retries: int = 2, encoding: str = "gbk") -> str:
    """带限速、重试、deadline 检查的 HTTP GET。

    Raises:
        ProviderAccessDenied: 上游 401/403/407，不重试。
        DeadlineExceeded: 预算已耗尽。
        RuntimeError: 重试用尽仍失败。
    """
    last: Exception | None = None
    for i in range(retries + 1):
        rem = remaining_budget()
        if rem is not None and rem <= 0:
            raise DeadlineExceeded("超出本次运行时间预算（deadline）")
        _throttle()
        try:
            req = urllib.request.Request(url, headers=_HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode(encoding, "ignore")
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403, 407):
                raise ProviderAccessDenied(f"HTTP {exc.code}: {url[:60]}") from exc
            last = exc
        except Exception as exc:  # noqa: BLE001 - 网络层统一降级
            last = exc
        time.sleep(0.6 * (i + 1))
    raise RuntimeError(f"请求失败: {url[:80]}... ({last})")


def _f(parts: Sequence[str], key: str) -> float | None:
    idx = IDX[key]
    if idx >= len(parts):
        return None
    s = parts[idx].strip()
    if s in ("", "-", "—"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def parse_quote_line(symbol: str, raw: str) -> dict[str, Any] | None:
    """解析单条腾讯行情串为字典；字段缺失或停牌返回 None/None 值。"""
    parts = raw.split("~")
    if len(parts) < 50:
        return None
    name = parts[IDX["name"]].strip()
    price = _f(parts, "price")
    if not name or price is None:
        return None
    amount_wan = _f(parts, "amount_wan")
    total_mv_yi = _f(parts, "total_mv_yi")
    return {
        "code": parts[IDX["code"]].strip() or symbol[2:],
        "name": name,
        "price": price,
        "prev_close": _f(parts, "prev_close"),
        "open": _f(parts, "open"),
        "pct": _f(parts, "pct"),
        "high": _f(parts, "high"),
        "low": _f(parts, "low"),
        "amount": amount_wan * 1e4 if amount_wan is not None else None,  # 万元 → 元
        "turnover_rate": _f(parts, "turnover"),
        "vol_ratio": _f(parts, "vol_ratio"),
        "pe_ttm": _f(parts, "pe_ttm"),
        "pe_dyn": _f(parts, "pe_dyn"),
        "pe_static": _f(parts, "pe_static"),
        "pb": _f(parts, "pb"),
        "market_cap": total_mv_yi * 1e8 if total_mv_yi is not None else None,  # 亿元 → 元
        "float_mv": _f(parts, "float_mv_yi") * 1e8 if _f(parts, "float_mv_yi") is not None else None,
        "ts": parts[30] if len(parts) > 30 else "",
    }


def fetch_quotes(codes: Iterable[str], batch_size: int = 60, pause: float = 0.05) -> dict[str, dict[str, Any]]:
    """批量拉取实时快照。

    Args:
        codes: 6 位股票代码集合。
        batch_size: 每次请求的代码数（腾讯单次 60 只较稳）。
        pause: 批次间休眠秒数，避免触发风控。

    Returns:
        {code: 行情字典}；停牌/解析失败的代码不出现。
    """
    code_list = [str(c).strip() for c in codes if str(c).strip()]
    out: dict[str, dict[str, Any]] = {}
    for i in range(0, len(code_list), batch_size):
        batch = code_list[i : i + batch_size]
        url = QUOTE_URL.format(symbols=",".join(to_symbol(c) for c in batch))
        try:
            text = _get(url)
        except DeadlineExceeded:
            raise
        except RuntimeError:
            SOURCE_STATS["quote_fail"] += 1
            continue
        SOURCE_STATS["quote_ok"] += 1
        for sym, raw in _LINE_RE.findall(text):
            q = parse_quote_line(sym, raw)
            if q:
                out[q["code"]] = q
        if pause:
            time.sleep(pause)
    return out


# ---------------------------------------------------------------------------
# 日 K 线：腾讯（qfq/raw）→ 新浪（不复权）回退
# ---------------------------------------------------------------------------
def _parse_tencent_rows(rows: Sequence[Sequence[Any]], source: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows:
        if len(row) < 5:
            continue
        try:
            vol = float(row[5]) if len(row) > 5 and str(row[5]).strip() not in ("", "-") else None
            out.append(
                {
                    "date": str(row[0]),
                    "open": float(row[1]),
                    "close": float(row[2]),
                    "high": float(row[3]),
                    "low": float(row[4]),
                    "volume": vol,
                    "source": source,
                }
            )
        except (TypeError, ValueError):
            continue
    return out


def _fetch_bars_sina_sym(symbol: str, days: int = 320, timeout: float = 8.0) -> list[dict[str, Any]]:
    """新浪日 K（不复权），symbol 为带前缀符号（sh600519 / sh000985）。失败返回 []。"""
    url = SINA_KLINE_URL.format(symbol=symbol, days=min(max(int(days), 1), 1023))
    try:
        text = _get(url, timeout=timeout, retries=1, encoding="utf-8")
        rows = json.loads(text)
    except DeadlineExceeded:
        return []
    except Exception:  # noqa: BLE001 - 回退源失败就当没取到
        return []
    if not isinstance(rows, list):
        return []
    out: list[dict[str, Any]] = []
    for r in rows:
        try:
            out.append(
                {
                    "date": str(r["day"])[:10],
                    "open": float(r["open"]),
                    "close": float(r["close"]),
                    "high": float(r["high"]),
                    "low": float(r["low"]),
                    "volume": float(r["volume"]) if r.get("volume") not in (None, "", "0") else None,
                    "source": "sina_raw",
                }
            )
        except (KeyError, TypeError, ValueError):
            continue
    out.sort(key=lambda b: b["date"])
    return out


def fetch_bars(
    code: str,
    days: int = 320,
    adjust: str = "qfq",
    timeout: float = 8.0,
    retries: int = 1,
) -> list[dict[str, Any]]:
    """日线 OHLCV（升序）：腾讯 fqkline（qfq/raw）→ 新浪日线（不复权）回退。

    Args:
        code: 6 位代码（也兼容已带 sh/sz/bj 前缀的符号）。
        days: 取最近多少根 K 线。
        adjust: 'qfq' 前复权 / 'raw' 不复权。
        timeout / retries: 单个入口的超时与重试。

    Returns:
        [{date, open, high, low, close, volume, source}]；全失败返回 []。
        source ∈ {'tencent_qfq', 'tencent_raw', 'sina_raw'}。
        注意：sina 回退源只有不复权价，调用方需要复权序列时要自己识别（SOURCE_STATS 有计数）。
    """
    c = str(code).strip()
    sym = c if re.match(r"^(sh|sz|bj)\d{6}$", c) else to_symbol(c)
    urls = KLINE_URLS if adjust == "qfq" else KLINE_RAW_URLS
    tencent_src = "tencent_qfq" if adjust == "qfq" else "tencent_raw"
    for tpl in urls:
        try:
            text = _get(tpl.format(symbol=sym, days=days), timeout=timeout, retries=retries, encoding="utf-8")
            j = json.loads(text)
            data = (j.get("data") or {}).get(sym) or {}
            rows = data.get("qfqday") or data.get("day") or []
            out = _parse_tencent_rows(rows, tencent_src)
            if out:
                SOURCE_STATS["tencent"] += 1
                return out
        except DeadlineExceeded:
            return []
        except ProviderAccessDenied:
            break  # 被明确拒绝就不再试备用入口，直接换新浪
        except Exception:  # noqa: BLE001 - 换下一个入口
            continue
    out = _fetch_bars_sina_sym(sym, days=days, timeout=timeout)
    if out:
        SOURCE_STATS["sina"] += 1
        return out
    SOURCE_STATS["fail"] += 1
    return []


def fetch_kline(code: str, days: int = 320, timeout: float = 8.0, retries: int = 1) -> list[tuple[str, float]]:
    """前复权日线收盘序列 [(日期, 收盘)]（升序）；失败返回空列表（不抛异常）。"""
    bars = fetch_bars(code, days=days, adjust="qfq", timeout=timeout, retries=retries)
    return [(b["date"], b["close"]) for b in bars]


def ma_ratio(closes: Sequence[float], window: int = 250) -> float | None:
    """收盘价 / MA(window)；数据不足 window 根返回 None。"""
    if len(closes) < window:
        return None
    ma = sum(closes[-window:]) / window
    if ma <= 0:
        return None
    return closes[-1] / ma


def fetch_kline_detail(code: str, days: int = 320) -> dict[str, Any]:
    """一次 K 线请求里顺带算出多个指标（不额外发请求）。

    原本只为 MA250 抓 320 根前复权日线；同一批 bar 还能得到
    60 日涨跌幅（closes[-1] / closes[-61] − 1）和最近 61 根收盘（给相关性聚类用）。

    Args:
        code: 6 位股票代码。
        days: 抓取根数（至少 61 才够算 60 日涨跌幅与 MA250）。

    Returns:
        {"ma_ratio": float|None, "pct_60d": float|None, "source": str|None, "closes": list[float]}
        取不到时各字段为 None / 空列表（不抛异常）。
    """
    empty: dict[str, Any] = {"ma_ratio": None, "pct_60d": None, "source": None, "closes": []}
    rem = remaining_budget()
    if rem is not None and rem <= 0:
        return empty
    bars = fetch_bars(code, days=days, adjust="qfq")
    if not bars:
        return empty
    closes = [float(b["close"]) for b in bars]
    pct_60d = (closes[-1] / closes[-61] - 1.0) if len(closes) >= 61 and closes[-61] > 0 else None
    return {
        "ma_ratio": ma_ratio(closes),
        "pct_60d": pct_60d,
        "source": bars[0].get("source"),
        "closes": closes[-61:],
    }


def fetch_ma250_ratio_detail(code: str, days: int = 320) -> tuple[float | None, str | None]:
    """单只股票的 收盘价 / MA250（前复权）及该序列的实际来源（tencent_qfq / sina_raw / None）。"""
    d = fetch_kline_detail(code, days=days)
    return d["ma_ratio"], d["source"]


def fetch_ma250_ratio(code: str, days: int = 320) -> float | None:
    """单只股票的 收盘价 / MA250（前复权）。"""
    return fetch_ma250_ratio_detail(code, days)[0]


def fetch_index_bars(symbol: str, days: int = 120, timeout: float = 8.0) -> list[dict[str, Any]]:
    """指数日线（腾讯 qfq → 新浪回退）；symbol 为带前缀符号（sh000300 / sh000985）。"""
    for tpl in KLINE_URLS:
        try:
            text = _get(tpl.format(symbol=symbol, days=days), timeout=timeout, retries=1, encoding="utf-8")
            j = json.loads(text)
            data = (j.get("data") or {}).get(symbol) or {}
            rows = data.get("qfqday") or data.get("day") or []
            out = _parse_tencent_rows(rows, "tencent_qfq")
            if out:
                SOURCE_STATS["tencent"] += 1
                return out
        except DeadlineExceeded:
            return []
        except ProviderAccessDenied:
            break
        except Exception:  # noqa: BLE001 - 换下一个入口
            continue
    out = _fetch_bars_sina_sym(symbol, days=days, timeout=timeout)
    if out:
        SOURCE_STATS["sina"] += 1
    return out


def fetch_index_close(
    symbol: str, days: int = 12, on_date: str | None = None
) -> tuple[str, float] | None:
    """取指数最近一根日线收盘价，返回 (日期, 收盘)；失败返回 None。

    symbol 直接是腾讯符号（如 sh000300 沪深300、sh000985 中证全指），不经 to_symbol。
    传入 on_date（YYYY-MM-DD）时只认该日期的收盘：盘中或次日取数时最新一根可能是当天
    未收盘的 bar，不能拿来顶替调仓日的历史收盘。
    """
    bars = fetch_index_bars(symbol, days=days)
    if not bars:
        return None
    if on_date:
        for b in bars:
            if b["date"] == on_date:
                return b["date"], float(b["close"])
        return None
    last = bars[-1]
    return str(last["date"]), float(last["close"])


def fetch_kline_details(
    codes: Sequence[str], workers: int = 6, days: int = 320
) -> dict[str, dict[str, Any]]:
    """批量 fetch_kline_detail（线程池并发；全局限速仍串起真实发包间隔）。"""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    out: dict[str, dict[str, Any]] = {}
    if not codes:
        return out
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futs: dict[Any, str] = {}
        for c in codes:
            # 线程池不会继承 ContextVar（新线程里是默认值 None）——不 copy_context 的话
            # deadline 预算在子线程里等于没设，--trend-deadline 形同虚设。
            ctx = contextvars.copy_context()
            futs[pool.submit(ctx.run, fetch_kline_detail, c, days)] = c
        for fut in as_completed(futs):
            c = futs[fut]
            try:
                out[c] = fut.result()
            except Exception:  # noqa: BLE001
                out[c] = {"ma_ratio": None, "pct_60d": None, "source": None, "closes": []}
    return out


def fetch_ma250_ratios_detailed(
    codes: Sequence[str], workers: int = 6, days: int = 320
) -> dict[str, tuple[float | None, str | None]]:
    """批量计算 收盘价/MA250，同时带上每条序列的实际来源（腾讯前复权 / 新浪不复权）。"""
    return {c: (d["ma_ratio"], d["source"]) for c, d in fetch_kline_details(codes, workers=workers, days=days).items()}


def fetch_ma250_ratios(codes: Sequence[str], workers: int = 6, days: int = 320) -> dict[str, float | None]:
    """批量计算 收盘价/MA250。

    逐只 K 线接口没有批量参数，串行 300 只需 1 分钟以上且容易被限流拖死，
    所以用线程池并发（默认 6 并发，对公开接口压力可控；全局 0.2s 限速仍会串起实际发包间隔）。
    """
    return {c: r for c, (r, _src) in fetch_ma250_ratios_detailed(codes, workers=workers, days=days).items()}
