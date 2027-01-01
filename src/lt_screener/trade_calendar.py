"""A 股交易日门禁（Asia/Shanghai）。

用途：
- `paper rebalance` 入口校验调仓日必须是交易日（周末/节假日直接退出）；
- 默认调仓日取「最近一个已收盘的交易日」：交易日 15:00 前、周末节假日都回退到上一交易日，
  避免周六拿周五的快照当成当天调仓单，也避免盘中拿未收盘的行情当收盘信号。

实现取舍：
- 优先读「精确日历文件」（`data/trade_calendar.json`，由 `calendar --refresh` 从 akshare 拉全量
  交易日并落盘，覆盖到 2027-12-31），命中范围返回 `calendar`；
- 其次用 `exchange_calendars` 的 XSHG 日历（仅覆盖到 2026-12-31，越界抛错）；
- 都不可用时退化为「周一至周五 + 固定法定假日表」兜底（返回值标注 `fallback`）：
  宁可放行下一次运行，也不要因为日历数据过期把整条流水线卡死。
  注意兜底表只有元旦/劳动节/国庆，**春节/清明/端午/中秋等农历假日识别不到**，
  会用「行情时间戳对不上基准日」的方式失败（安全失败，但会触发误报告警）。
"""

from __future__ import annotations

import json
import os
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

# 中国无夏令时，固定 UTC+8 比 zoneinfo 稳（Windows 常缺 tzdata）
CN_TZ = timezone(timedelta(hours=8))
MARKET_CLOSE = dtime(15, 0)  # 收盘 15:00，集合竞价 14:57 后不再产生新快照

# 兜底日历：只列固定日期的法定假日；调休上班的周末无法兜底识别（enjoy，标注 fallback）
_STATIC_HOLIDAYS = {
    (1, 1),   # 元旦
    (5, 1),   # 劳动节
    (10, 1), (10, 2), (10, 3),
}

_cal_cache: list[Any] = []
_CAL_LOADED = False

# 精确日历文件缓存：(path, mtime) -> (日期集合, 最早, 最晚)
_FILE_CAL_CACHE: dict[tuple[str, float], tuple[frozenset[str], str, str]] = {}


def calendar_path() -> Path:
    """精确日历文件路径（可用 LT_CALENDAR_FILE 覆盖，默认 data/trade_calendar.json）。"""
    return Path(os.environ.get("LT_CALENDAR_FILE") or "data/trade_calendar.json")


def _file_calendar(path: Path | None = None) -> tuple[frozenset[str], str, str] | None:
    """读精确日历文件并缓存（按 mtime 失效）；文件缺失/损坏返回 None。"""
    p = path or calendar_path()
    try:
        st = p.stat()
    except OSError:
        return None
    key = (str(p), st.st_mtime)
    hit = _FILE_CAL_CACHE.get(key)
    if hit is not None:
        return hit
    try:
        payload = json.loads(p.read_text(encoding="utf-8"))
        dates = frozenset(str(x)[:10] for x in (payload.get("dates") or []))
    except Exception:  # noqa: BLE001 - 坏文件不影响主流程，退回 xshg/fallback
        return None
    if not dates:
        return None
    val = (dates, min(dates), max(dates))
    _FILE_CAL_CACHE.clear()  # 只留最新一份，避免长期运行累积
    _FILE_CAL_CACHE[key] = val
    return val


def fetch_trade_calendar() -> list[str]:
    """从 akshare 拉全量交易日（升序 ISO 字符串）；akshare 接口名有新旧两版。"""
    import akshare as ak  # type: ignore[import-untyped]

    # akshare 1.20.45 起 tool_trade_date_hist_sina 更名为 calendar_trade_date_hist_sina
    fn = getattr(ak, "calendar_trade_date_hist_sina", None) or getattr(ak, "tool_trade_date_hist_sina")
    df = fn()
    col = "trade_date"
    return sorted({str(x)[:10] for x in df[col]})


def refresh_calendar(
    dates: Sequence[str] | None = None,
    *,
    path: Path | str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """写入精确日历文件（dates 为空时从 akshare 拉取）。

    Args:
        dates: 交易日列表（测试/离线注入）；缺省走 akshare。
        path: 输出文件；缺省 `calendar_path()`。
        now: 用于写 updated_at（北京时间）。

    Returns:
        写入的元信息 {"source", "updated_at", "count", "first", "last", "path"}。

    Raises:
        ValueError: 拉取结果为空（避免用空日历覆盖）。
    """
    ds = sorted({str(x)[:10] for x in dates}) if dates is not None else fetch_trade_calendar()
    if not ds:
        raise ValueError("交易日历为空（未覆盖到任何交易日），拒绝写入")
    p = Path(path) if path else calendar_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "source": "akshare",
        "updated_at": now_cn(now).isoformat(timespec="seconds"),
        "count": len(ds),
        "first": ds[0],
        "last": ds[-1],
    }
    p.write_text(
        json.dumps({**meta, "dates": ds}, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    return {**meta, "path": str(p)}


def _xshg() -> Any | None:
    """惰性加载 exchange_calendars 的 XSHG 日历；不可用返回 None。"""
    global _CAL_LOADED
    if not _CAL_LOADED:
        _CAL_LOADED = True
        try:
            import exchange_calendars as xcals  # type: ignore[import-untyped]

            _cal_cache.append(xcals.get_calendar("XSHG"))
        except Exception:  # noqa: BLE001 - 没装/加载失败都走兜底日历
            _cal_cache.append(None)
    return _cal_cache[0] if _cal_cache else None


def _as_date(d: date | str | datetime) -> date:
    if isinstance(d, datetime):
        return d.date()
    if isinstance(d, date):
        return d
    return date.fromisoformat(str(d)[:10])


def now_cn(now: datetime | None = None) -> datetime:
    """当前北京时间；naive datetime 视为已是北京时间。"""
    if now is None:
        return datetime.now(CN_TZ)
    if now.tzinfo is None:
        return now.replace(tzinfo=CN_TZ)
    return now.astimezone(CN_TZ)


def trade_day_info(d: date | str | datetime) -> tuple[bool, str]:
    """(是否交易日, 依据来源 'calendar' | 'xshg' | 'fallback')。"""
    day = _as_date(d)
    iso = day.isoformat()
    # 1) 精确日历文件（akshare 落到 data/trade_calendar.json）：文件覆盖范围内以它为准
    fc = _file_calendar()
    if fc is not None:
        dates, lo, hi = fc
        if lo <= iso <= hi:
            return iso in dates, "calendar"
    # 2) exchange_calendars 的 XSHG（以内置数据末端为界）
    cal = _xshg()
    if cal is not None:
        try:
            return bool(cal.is_session(iso)), "xshg"
        except Exception:  # noqa: BLE001 - 日期越界（日历数据末端之后）
            pass
    # 3) 兜底近似：工作日 − 固定假日表
    if day.weekday() >= 5:
        return False, "fallback"
    return (day.month, day.day) not in _STATIC_HOLIDAYS, "fallback"


def is_trade_day(d: date | str | datetime) -> bool:
    """是否 A 股交易日。"""
    return trade_day_info(d)[0]


def prev_trade_day(d: date | str | datetime, *, include_self: bool = False) -> date:
    """严格早于 d 的最近交易日（include_self=True 时 d 本身是交易日就返回 d）。"""
    day = _as_date(d)
    if include_self and is_trade_day(day):
        return day
    for _ in range(31):
        day = day - timedelta(days=1)
        if is_trade_day(day):
            return day
    raise ValueError(f"在 {d} 之前 31 天内找不到交易日（日历异常）")


def next_trade_day(d: date | str | datetime, *, include_self: bool = False) -> date:
    """严格晚于 d 的最近交易日（include_self=True 时 d 本身是交易日就返回 d）。"""
    day = _as_date(d)
    if include_self and is_trade_day(day):
        return day
    for _ in range(31):
        day = day + timedelta(days=1)
        if is_trade_day(day):
            return day
    raise ValueError(f"在 {d} 之后 31 天内找不到交易日（日历异常）")


def latest_closed_trade_day(now: datetime | None = None) -> date:
    """当前时点已经收盘、能产出完整收盘快照的最近交易日。

    - 今天是交易日且已过 15:00 → 今天；
    - 今天是交易日但 15:00 前 → 上一交易日；
    - 今天不是交易日（周末/节假日）→ 上一交易日。
    """
    cur = now_cn(now)
    today = cur.date()
    if is_trade_day(today) and cur.time() >= MARKET_CLOSE:
        return today
    return prev_trade_day(today)


def validate_trade_date(as_of: str | date, now: datetime | None = None) -> tuple[bool, str]:
    """校验调仓日：必须是交易日，且已收盘（不能是未来日期/盘中当天）。

    Returns:
        (是否通过, 说明)。不通过时说明可直接作为 CLI 提示。
    """
    day = _as_date(as_of)
    ok, source = trade_day_info(day)
    if not ok:
        kind = "周末" if day.weekday() >= 5 else "节假日"
        return False, f"{day.isoformat()} 非交易日（{kind}，日历={source}），不生成调仓单"
    closed = latest_closed_trade_day(now)
    if day > closed:
        cur = now_cn(now)
        why = "盘中未收盘（15:00 前）" if cur.date() == day else "未来日期/尚无收盘快照"
        return False, f"{day.isoformat()} 尚不可用：{why}；当前最近已收盘交易日为 {closed.isoformat()}"
    return True, f"{day.isoformat()} 是交易日（日历={source}，最近已收盘 {closed.isoformat()}）"


def resolve_snapshot_date(
    requested: str | date | None,
    *,
    preview: bool = False,
    now: datetime | None = None,
) -> tuple[date | None, str]:
    """解析并校验 `run` 的快照基准日（实时行情只能标注为「现在」的日期）。

    规则：
    - 未指定日期：非预演 → 最近已收盘交易日；预演且在交易时段 → 今天（盘中预演）；
    - 指定日期：必须是交易日、不能是未来；盘中当天只有 preview=True 才允许（标「盘中预演」）；
    - 早于最近已收盘交易日 → 拒绝（实时接口拿不到历史行情，不能回填/覆盖历史快照）；
    - 预演只影响报告落盘，不写快照库；正式落库必须 `as_of == 最近已收盘交易日`。

    Returns:
        (date | None, note)；date 为 None 时 note 是拒绝原因（调用方应退出 2）。
    """
    cur = now_cn(now)
    today = cur.date()
    closed = latest_closed_trade_day(now)
    intraday_now = is_trade_day(today) and cur.time() < MARKET_CLOSE

    if requested is None:
        if preview and intraday_now:
            return today, f"{today.isoformat()} 盘中预演（未收盘：成交额/量比/年线含当日未完成数据，不落库）"
        return closed, f"{closed.isoformat()} 最近已收盘交易日"

    try:
        day = _as_date(requested)
    except ValueError:
        return None, f"日期格式非法: {requested!r}"
    if not is_trade_day(day):
        kind = "周末" if day.weekday() >= 5 else "节假日"
        return None, f"{day.isoformat()} 非交易日（{kind}），不能生成快照"
    if day > today:
        return None, f"{day.isoformat()} 是未来日期，不能生成快照"
    if day == today and cur.time() < MARKET_CLOSE:
        if preview:
            return day, f"{day.isoformat()} 盘中预演（未收盘：成交额/量比/年线含当日未完成数据，不落库）"
        return None, (
            f"{day.isoformat()} 盘中未收盘（15:00 前）：实时行情是当日不完整数据（成交额/量比偏小、"
            f"日 K 线含未完成 bar），不能落库；盘中选股请用 `run --dry-run --date {day.isoformat()}` 预演，"
            f"或等 15:00 收盘后再跑"
        )
    if day < closed:
        return None, (
            f"{day.isoformat()} 早于最近已收盘交易日 {closed.isoformat()}：实时接口只能拿到现在的行情，"
            f"无法回填或覆盖历史快照；复盘历史快照请用 `score --date {day.isoformat()}`"
        )
    return day, f"{day.isoformat()} 最近已收盘交易日（日历={trade_day_info(day)[1]}）"
