"""模拟账本评测：把账本成交/信号做成可检验的统计（gate + 前向收益 + 稳健性）。

口径（每条都会写进评测报告，避免口径藏在代码里）：
- **gate**：样本不足时拒绝输出统计数字（给 refusal，而不是一个"看起来像结果"的数）；
- **净值回撤**用滚动峰值（cummax），不是全局最高点；
- **回合** = 一次买入到清仓卖出；胜率按回合、分子分母同向（net_ret > 0 记为盈利回合）；
  到期收益恰为 0 的 `timeout_flat` 单列，不进入胜/负分母；
- **前向收益**只用严格晚于信号日的 K 线，窗口没走完的信号不计（不截尾）；
- **结算语义**（照 stock-analysis-plugin `signal_tracker._evaluate_bars`）：
  开盘跳空先触止损按开盘价成交；同一根 K 线同时触及止损与止盈时**按止损成交**；
  一字跌停封板无法卖出则顺延到次日开盘；窗口内发生除权（原始价与前复权价背离）→
  `skipped`，绝不拿错复权口径硬算；
- **稳健性**：bootstrap CI（seed 固定）+ 5 段 walk-forward 看分段一致性 +
  cost drag（毛收益 − 净收益）。

单位约定：所有 `*_ret` 都是小数（0.05 = +5%），报告里再乘 100 显示。
"""

from __future__ import annotations

import json
import random
from collections import Counter, deque
from datetime import datetime
from typing import Any, Iterable, Mapping, Sequence

from .paper import limit_price, trade_fee

EVAL_DEFAULTS: dict[str, Any] = {
    "stop_pct": 0.08,          # 模型止损：较买入价 −8%
    "target_pct": 0.15,        # 模型止盈：较买入价 +15%
    "max_days": 20,            # 最长持有交易日
    "min_rounds": 30,          # 已了结回合门槛（低于此拒绝出统计）
    "min_completed": 30,       # 走完窗口的信号数门槛
    "horizons": [3, 5, 10, 20, 60],
    "bootstrap_n": 2000,
    "bootstrap_seed": 42,
    "alpha": 0.05,
    "walk_forward_segments": 5,
    "flat_eps": 0.0,
}

_LIMITATIONS = [
    "前向收益基于原始价日 K（与成交价同一价格基准）；窗口内发生除权/除息（原始价与前复权价背离）的信号直接 skipped，不做复权猜测。",
    "信号收益未计滑点与冲击成本；模型结算用买卖双边佣金（最低 5 元）、过户费与卖出印花税。",
    "窗口重叠会导致 t 值偏乐观，本报告只给 bootstrap 均值区间，不据此宣称统计显著。",
    "账本是向前记账、不重放历史；样本随时间累积，gate 门槛未达标前任何百分比都不可作为结论。",
]


# ---------------------------------------------------------------------------
# 基础统计
# ---------------------------------------------------------------------------
def max_drawdown(values: Sequence[float]) -> dict[str, Any]:
    """最大回撤（滚动峰值 cummax），返回回撤幅度与峰值/谷底下标。

    Args:
        values: 净值序列（等间隔，至少 1 个）。

    Returns:
        {"mdd": ≤0 的小数, "peak_index": int|None, "trough_index": int|None}。
    """
    if not values:
        return {"mdd": 0.0, "peak_index": None, "trough_index": None}
    peak: float | None = None
    peak_i = 0
    best = (0.0, 0, 0)
    for i, v in enumerate(values):
        v = float(v)
        if peak is None or v > peak:
            peak, peak_i = v, i
        dd = (v / peak - 1.0) if peak else 0.0
        if dd < best[0]:
            best = (dd, peak_i, i)
    return {"mdd": best[0], "peak_index": best[1], "trough_index": best[2]}


def bootstrap_ci(
    values: Sequence[float],
    n: int = 2000,
    seed: int = 42,
    alpha: float = 0.05,
) -> tuple[float, float] | None:
    """均值的 bootstrap 置信区间（有放回重采样，seed 固定保证可复现）。"""
    vals = [float(v) for v in values if v is not None]
    if not vals:
        return None
    k = len(vals)
    rng = random.Random(int(seed))
    means = sorted(sum(vals[rng.randrange(k)] for _ in range(k)) / k for _ in range(int(n)))
    lo_i = max(0, int(alpha / 2 * n))
    hi_i = min(len(means) - 1, int((1 - alpha / 2) * n) - 1)
    return means[lo_i], means[hi_i]


def walk_forward(
    items: Sequence[Mapping[str, Any]],
    segments: int = 5,
    key: str = "net_ret",
    date_key: str = "exit_date",
) -> list[dict[str, Any]]:
    """按时间切 N 段的一致性检查（每段独立算均值与胜率）。"""
    if segments <= 1 or len(items) < segments:
        return []
    ordered = sorted(items, key=lambda r: str(r.get(date_key) or r.get("entry_date") or ""))
    size = len(ordered) // segments
    out: list[dict[str, Any]] = []
    for s in range(segments):
        chunk = ordered[s * size : (s + 1) * size] if s < segments - 1 else ordered[s * size :]
        vals = [float(r[key]) for r in chunk if r.get(key) is not None]
        if not vals:
            continue
        out.append(
            {
                "segment": s + 1,
                "n": len(vals),
                "mean": sum(vals) / len(vals),
                "win_rate": sum(1 for v in vals if v > 0) / len(vals),
                "from": str(chunk[0].get(date_key) or chunk[0].get("entry_date") or ""),
                "to": str(chunk[-1].get(date_key) or chunk[-1].get("entry_date") or ""),
            }
        )
    return out


# ---------------------------------------------------------------------------
# 成交配对
# ---------------------------------------------------------------------------
def pair_rounds(
    trades: Iterable[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """按 FIFO 把买入/卖出配成回合；未平仓的买入作为 open lots 返回。

    Args:
        trades: 账本 trades 行（id/date/code/name/side/qty/price/amount/fee）。

    Returns:
        (rounds, open_lots)。round 含 entry/exit 日期、净收益 `net_ret`、毛收益 `gross_ret`。
    """
    rows = sorted(
        (dict(t) for t in trades),
        key=lambda r: (str(r.get("date") or ""), int(r.get("id") or 0)),
    )
    lots: dict[str, deque[dict[str, Any]]] = {}
    rounds: list[dict[str, Any]] = []
    for t in rows:
        code = str(t["code"])
        side = str(t.get("side") or "")
        if side == "buy":
            lots.setdefault(code, deque()).append(
                {
                    "date": str(t["date"]),
                    "qty": int(t["qty"]),
                    "price": float(t["price"]),
                    "amount": float(t["amount"]),
                    "fee": float(t.get("fee") or 0.0),
                    "name": t.get("name"),
                }
            )
        elif side == "sell":
            q = lots.get(code)
            if not q:
                continue
            sell_qty = int(t["qty"])
            remaining = sell_qty
            cost_amt = 0.0
            buy_fee = 0.0
            entry_qty = 0
            entry_px_acc = 0.0
            entry_date = None
            while remaining > 0 and q:
                lot = q[0]
                take = min(remaining, int(lot["qty"]))
                if take <= 0:
                    q.popleft()
                    continue
                frac = take / lot["qty"]
                cost_amt += lot["amount"] * frac
                buy_fee += lot["fee"] * frac
                entry_px_acc += lot["price"] * take
                entry_qty += take
                entry_date = entry_date or lot["date"]
                lot["qty"] -= take
                lot["amount"] -= lot["amount"] * frac
                lot["fee"] -= lot["fee"] * frac
                if lot["qty"] <= 0:
                    q.popleft()
                remaining -= take
            if entry_qty <= 0:
                continue
            frac_sell = entry_qty / sell_qty if sell_qty else 1.0
            proceeds = float(t["amount"]) * frac_sell
            sell_fee = float(t.get("fee") or 0.0) * frac_sell
            cost_total = cost_amt + buy_fee
            rounds.append(
                {
                    "code": code,
                    "name": t.get("name"),
                    "entry_date": entry_date,
                    "exit_date": str(t["date"]),
                    "qty": entry_qty,
                    "entry_price": entry_px_acc / entry_qty,
                    "exit_price": float(t["price"]),
                    "cost": cost_total,
                    "proceeds": proceeds - sell_fee,
                    "net_ret": ((proceeds - sell_fee) / cost_total - 1.0) if cost_total > 0 else 0.0,
                    "gross_ret": (proceeds / cost_amt - 1.0) if cost_amt > 0 else 0.0,
                }
            )
    open_lots: list[dict[str, Any]] = []
    for code, q in lots.items():
        for lot in q:
            if lot["qty"] > 0:
                open_lots.append(
                    {
                        "code": code,
                        "name": lot.get("name"),
                        "entry_date": lot["date"],
                        "entry_price": lot["price"],
                        "qty": int(lot["qty"]),
                    }
                )
    return rounds, open_lots


# ---------------------------------------------------------------------------
# 模型结算（止损/止盈/到期，A 股 T+1 与涨跌停约束）
# ---------------------------------------------------------------------------
def net_return(entry_price: float, exit_price: float, cfg: Mapping[str, Any] | None) -> float:
    """按一手（lot_size）算含双边费用的净收益率；cfg 为 None 时退化为毛收益。"""
    if not entry_price or entry_price <= 0:
        return 0.0
    if cfg is None:
        return exit_price / entry_price - 1.0
    lot = int(cfg.get("lot_size", 100) or 100)
    buy_amt = entry_price * lot
    sell_amt = exit_price * lot
    buy_fee = trade_fee(buy_amt, "buy", cfg)
    sell_fee = trade_fee(sell_amt, "sell", cfg)
    cost = buy_amt + buy_fee
    return ((sell_amt - sell_fee) / cost - 1.0) if cost > 0 else 0.0


def _sealed_limit_down(bar: Mapping[str, Any], prev_close: float | None, code: str, name: str | None) -> bool:
    """是否一字跌停（开盘=最高=最低=收盘=精确跌停价，封板无法卖出）。"""
    if not prev_close or prev_close <= 0:
        return False
    try:
        o, h, l, c = float(bar["open"]), float(bar["high"]), float(bar["low"]), float(bar["close"])
    except (KeyError, TypeError, ValueError):
        return False
    if (h - l) > 0.005:
        return False
    down = limit_price(float(prev_close), code, name, "down")
    return abs(o - down) <= 0.005 and abs(c - down) <= 0.005


def _settled(
    entry_price: float,
    exit_price: float,
    exit_date: str,
    reason: str,
    days: int,
    cfg: Mapping[str, Any] | None,
    *,
    timeout: bool = False,
    flat_eps: float = 0.0,
) -> dict[str, Any]:
    gross = exit_price / entry_price - 1.0 if entry_price > 0 else 0.0
    net = net_return(entry_price, exit_price, cfg)
    base = net if cfg is not None else gross
    if base > 0:
        status = "win"
    elif base < 0:
        status = "loss"
    else:
        status = "timeout_flat" if (timeout and abs(base) <= max(flat_eps, 1e-12)) else ("win" if base > 0 else "loss")
    return {
        "status": status,
        "reason": reason,
        "exit_date": str(exit_date),
        "exit_price": float(exit_price),
        "days": int(days),
        "ret_gross": gross,
        "ret_net": net,
    }


def settle_position(
    bars: Sequence[Mapping[str, Any]],
    entry_date: str,
    entry_price: float,
    *,
    code: str,
    name: str | None = None,
    stop_pct: float = 0.08,
    target_pct: float = 0.15,
    max_days: int = 20,
    cfg: Mapping[str, Any] | None = None,
    flat_eps: float = 0.0,
) -> dict[str, Any]:
    """按日线结算一个买入信号（T+1 起才能卖，止损/止盈/到期）。

    规则顺序（每根 K 线）：
    1. 昨日封跌停未成交的挂单 → 今日开盘价成交（顺延）；
    2. 开盘跳空破止损 → 按开盘价成交；开盘跳空破目标 → 按开盘价成交；
    3. 盘中触止损 → 按止损价；同根 K 线也触止盈时 **止损优先**（保守）；
    4. 盘中触止盈 → 按止盈价；
    5. 第 max_days 根仍未触发 → 按收盘价到期平仓。

    Args:
        bars: 升序日线 [{date, open, high, low, close}]（价格基准与 entry_price 一致）。
        entry_date / entry_price: 买入日与成交价；严格晚于 entry_date 的 bar 才参与。
        code / name: 用于精确涨跌停价（板块/ST）。
        stop_pct / target_pct / max_days: 模型止损/止盈/最长持有交易日。
        cfg: 费用参数（trade_fee）；None 时 net = gross。
        flat_eps: 到期净收益绝对值 ≤ 该值视为 timeout_flat。

    Returns:
        {status, reason, exit_date, exit_price, days, ret_gross, ret_net}；
        status ∈ {'win','loss','timeout_flat','unresolved'}。
    """
    idxs = [i for i, b in enumerate(bars) if str(b["date"]) > str(entry_date)]
    if not idxs:
        return {"status": "unresolved", "reason": "窗口未走完（无更晚 K 线）", "days": 0}
    stop = float(entry_price) * (1.0 - float(stop_pct))
    target = float(entry_price) * (1.0 + float(target_pct))
    pending: str | None = None
    for step, i in enumerate(idxs[: max(1, int(max_days))], start=1):
        b = bars[i]
        prev_close = float(bars[i - 1]["close"]) if i > 0 else None
        try:
            o, h, l, c = float(b["open"]), float(b["high"]), float(b["low"]), float(b["close"])
        except (KeyError, TypeError, ValueError):
            continue
        sealed = _sealed_limit_down(b, prev_close, code, name)
        date_s = str(b["date"])
        if pending is not None:
            return _settled(entry_price, o, date_s, f"{pending} → 次日开盘成交", step, cfg)
        if o <= stop:
            if sealed:
                pending = f"跳空破止损但当日一字跌停无法卖出（{c:.2f}）"
                continue
            return _settled(entry_price, o, date_s, "跳空破止损（按开盘价成交）", step, cfg)
        if o >= target:
            return _settled(entry_price, o, date_s, "跳空破目标（按开盘价成交）", step, cfg)
        if l <= stop:
            if sealed:
                pending = f"触发止损但当日一字跌停无法卖出（{c:.2f}）"
                continue
            reason = "同根 K 线同时触及止损与止盈：止损优先（保守）" if h >= target else "止损"
            return _settled(entry_price, stop, date_s, reason, step, cfg)
        if h >= target:
            return _settled(entry_price, target, date_s, "止盈", step, cfg)
        if step == int(max_days):
            return _settled(entry_price, c, date_s, "到期平仓", step, cfg, timeout=True, flat_eps=flat_eps)
    if pending is not None:
        return {"status": "unresolved", "reason": f"{pending}；后续无 K 线", "days": len(idxs)}
    return {"status": "unresolved", "reason": "窗口未走完", "days": len(idxs)}


# ---------------------------------------------------------------------------
# 前向收益
# ---------------------------------------------------------------------------
def _base_index(bars: Sequence[Mapping[str, Any]], entry_date: str) -> int | None:
    """entry_date 当天（或之前最近一根）K 线的下标；找不到返回 None。"""
    base: int | None = None
    for i, b in enumerate(bars):
        if str(b["date"]) <= str(entry_date):
            base = i
        else:
            break
    return base


def horizon_returns(
    bars: Sequence[Mapping[str, Any]],
    entry_date: str,
    entry_price: float,
    horizons: Sequence[int],
) -> dict[int, float | None]:
    """entry 之后第 h 个交易日收盘相对 entry_price 的收益；窗口没走完返回 None。"""
    out: dict[int, float | None] = {int(h): None for h in horizons}
    if not entry_price or entry_price <= 0:
        return out
    base = _base_index(bars, entry_date)
    if base is None:
        return out
    for h in horizons:
        j = base + int(h)
        if 0 <= j < len(bars):
            out[int(h)] = float(bars[j]["close"]) / float(entry_price) - 1.0
    return out


def _bench_excess(
    bars: Sequence[Mapping[str, Any]],
    entry_date: str,
    horizon: int,
    stock_ret: float | None,
    bench_close: Mapping[str, float],
    bench_dates: Sequence[str],
) -> float | None:
    """相对基准的超额：同一时间窗口（entry_date → 第 h 根 bar 的日期）基准收益之差。"""
    if stock_ret is None or not bench_close:
        return None
    base = _base_index(bars, entry_date)
    if base is None:
        return None
    j = base + int(horizon)
    if not (0 <= j < len(bars)):
        return None
    target_date = str(bars[j]["date"])
    # entry 日当天或之前最近的基准收盘
    b0_date = None
    for d in bench_dates:
        if d <= str(entry_date):
            b0_date = d
        else:
            break
    b1 = bench_close.get(target_date)
    b0 = bench_close.get(b0_date) if b0_date else None
    if not b0 or not b1:
        return None
    return float(stock_ret) - (b1 / b0 - 1.0)


def _adj_divergence(
    bars: Sequence[Mapping[str, Any]],
    qfq_bars: Sequence[Mapping[str, Any]] | None,
) -> str | None:
    """原始价与前复权价在窗口内背离 → 期间发生除权，复权因子不可核实，返回跳过原因。"""
    if not qfq_bars:
        return None
    qmap = {str(b["date"]): float(b["close"]) for b in qfq_bars if b.get("close")}
    if not qmap:
        return None
    ratios: list[float] = []
    for b in bars:
        qc = qmap.get(str(b["date"]))
        rc = b.get("close")
        if qc and rc:
            ratios.append(float(rc) / qc)
    if len(ratios) < 2 or ratios[-1] <= 0:
        return None
    base = ratios[-1]  # 以最新一日为基准：窗口内无除权则整段比值恒定
    for r in ratios[:-1]:
        if abs(r / base - 1.0) > 0.005:
            return "复权因子不可核实（窗口内原始价与前复权价背离，发生除权）→ skipped 不猜"
    return None


# ---------------------------------------------------------------------------
# 总评测
# ---------------------------------------------------------------------------
def evaluate(
    conn: Any,
    cfg: Mapping[str, Any] | None,
    bars_by_code: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    *,
    qfq_by_code: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    bench_bars: Sequence[Mapping[str, Any]] | None = None,
    min_rounds: int | None = None,
    min_completed: int | None = None,
    horizons: Sequence[int] | None = None,
) -> dict[str, Any]:
    """对账本做一次完整评测（净值 + 回合 + 信号前向收益 + 稳健性）。

    Args:
        conn: 账本库连接（paper.connect 打开）。
        cfg: config/paper.json 内容；其中 `eval` 段覆盖 EVAL_DEFAULTS。
        bars_by_code: {code: 原始价日 K 列表}（与账本成交价同基准，用于前向收益与模型结算）。
        qfq_by_code: {code: 前复权日 K 列表}（仅用于识别窗口内除权；缺省跳过检查）。
        bench_bars: 基准指数日 K（缺省时超额一栏为 None）。
        min_rounds / min_completed / horizons: 覆盖配置里的门槛与 horizon。

    Returns:
        评测结果字典（含 gate 判定、各统计区与 limitations）。
    """
    cfg_d = dict(cfg or {})
    ecfg = dict(EVAL_DEFAULTS)
    ecfg.update({k: v for k, v in ((cfg_d.get("eval") or {}).items())})
    if min_rounds is not None:
        ecfg["min_rounds"] = int(min_rounds)
    if min_completed is not None:
        ecfg["min_completed"] = int(min_completed)
    if horizons is not None:
        ecfg["horizons"] = [int(h) for h in horizons]
    hl = [int(h) for h in ecfg["horizons"]]
    b_n = int(ecfg["bootstrap_n"])
    b_seed = int(ecfg["bootstrap_seed"])
    b_alpha = float(ecfg["alpha"])

    # ---- 净值层面（样本只有 1 期也能算，不设 gate）----
    nav_rows = [dict(r) for r in conn.execute("SELECT * FROM nav ORDER BY date").fetchall()]
    nav_sec: dict[str, Any] = {
        "points": len(nav_rows),
        "total_return": None,
        "mdd": None,
        "mdd_peak_date": None,
        "mdd_trough_date": None,
        "benchmarks": {},
    }
    if nav_rows:
        navs = [float(n["nav"]) for n in nav_rows]
        dd = max_drawdown(navs)
        total_ret = navs[-1] - 1.0
        nav_sec.update(
            {
                "total_return": total_ret,
                "mdd": dd["mdd"],
                "mdd_peak_date": nav_rows[dd["peak_index"]]["date"] if dd["peak_index"] is not None else None,
                "mdd_trough_date": nav_rows[dd["trough_index"]]["date"] if dd["trough_index"] is not None else None,
            }
        )
        by_name: dict[str, list[tuple[str, float]]] = {}
        for n in nav_rows:
            try:
                bm = json.loads(n.get("benchmark") or "{}")
            except (TypeError, ValueError):
                bm = {}
            for k, v in bm.items():
                if v:
                    by_name.setdefault(k, []).append((str(n["date"]), float(v)))
        for name, pts in by_name.items():
            if len(pts) >= 2 and pts[0][1] > 0:
                bret = pts[-1][1] / pts[0][1] - 1.0
                nav_sec["benchmarks"][name] = {
                    "from": pts[0][0],
                    "to": pts[-1][0],
                    "ret": bret,
                    "excess": total_ret - bret,
                }

    # ---- 回合层面（gate: min_rounds）----
    trades = [dict(r) for r in conn.execute("SELECT * FROM trades ORDER BY date, id").fetchall()]
    rounds, open_lots = pair_rounds(trades)
    min_r = int(ecfg["min_rounds"])
    rounds_ok = len(rounds) >= min_r
    rounds_sec: dict[str, Any] = {"n": len(rounds), "min_required": min_r, "gate_ok": rounds_ok}
    if rounds_ok:
        nets = [float(r["net_ret"]) for r in rounds]
        gross = [float(r["gross_ret"]) for r in rounds]
        wins = sum(1 for v in nets if v > 0)
        rounds_sec.update(
            {
                "wins": wins,
                "losses": len(nets) - wins,
                "win_rate": wins / len(nets),
                "mean_net": sum(nets) / len(nets),
                "mean_gross": sum(gross) / len(gross),
                "cost_drag": sum(gross) / len(gross) - sum(nets) / len(nets),
                "ci": bootstrap_ci(nets, n=b_n, seed=b_seed, alpha=b_alpha),
                "segments": walk_forward(rounds, int(ecfg["walk_forward_segments"])),
            }
        )
    else:
        rounds_sec["refusal"] = (
            f"已了结回合 {len(rounds)} 个 < 门槛 {min_r} 个，拒绝输出胜率/均值/置信区间（样本不足的百分比不可信）"
        )

    # ---- 信号层面（前向收益 + 模型结算，gate: min_completed）----
    bench_close: dict[str, float] = {}
    if bench_bars:
        bench_close = {str(b["date"]): float(b["close"]) for b in (bench_bars or []) if b.get("close")}
    bench_dates = sorted(bench_close)
    buys = [t for t in trades if str(t.get("side")) == "buy"]
    min_c = int(ecfg["min_completed"])
    signals: list[dict[str, Any]] = []
    for b in buys:
        code = str(b["code"])
        entry_date = str(b["date"])
        entry_price = float(b["price"])
        rec: dict[str, Any] = {
            "code": code,
            "name": b.get("name"),
            "entry_date": entry_date,
            "entry_price": entry_price,
            "qty": int(b["qty"]),
        }
        bars = (bars_by_code or {}).get(code) or []
        if not bars:
            rec.update({"status": "skipped", "reason": "无 K 线数据（无法结算）"})
            signals.append(rec)
            continue
        # 只看 entry_date 之后的窗口：之前发生的除权不影响本次结算
        win_bars = [x for x in bars if str(x["date"]) >= entry_date]
        qfq = qfq_by_code.get(code) if qfq_by_code else None
        qfq_win = [x for x in qfq if str(x["date"]) >= entry_date] if qfq else None
        why = _adj_divergence(win_bars, qfq_win)
        if why:
            rec.update({"status": "skipped", "reason": why})
            signals.append(rec)
            continue
        hr = horizon_returns(bars, entry_date, entry_price, hl)
        rec["horizons"] = hr
        rec["excess"] = {
            int(h): _bench_excess(bars, entry_date, int(h), hr.get(int(h)), bench_close, bench_dates)
            for h in hl
        }
        st = settle_position(
            bars,
            entry_date,
            entry_price,
            code=code,
            name=b.get("name"),
            stop_pct=float(ecfg["stop_pct"]),
            target_pct=float(ecfg["target_pct"]),
            max_days=int(ecfg["max_days"]),
            cfg=cfg_d,
            flat_eps=float(ecfg["flat_eps"]),
        )
        rec.update(st)
        signals.append(rec)

    horizons_sec: dict[str, Any] = {}
    for h in hl:
        vals = [r["horizons"][h] for r in signals if r.get("horizons") and r["horizons"].get(h) is not None]
        exs = [r["excess"][h] for r in signals if r.get("excess") and r["excess"].get(h) is not None]
        ok = len(vals) >= min_c
        row: dict[str, Any] = {"n": len(vals), "min_required": min_c, "gate_ok": ok}
        if ok:
            row["mean"] = sum(vals) / len(vals)
            row["median"] = sorted(vals)[len(vals) // 2]
            row["ci"] = bootstrap_ci(vals, n=b_n, seed=b_seed, alpha=b_alpha)
            if len(exs) >= min_c:
                row["excess_n"] = len(exs)
                row["excess_mean"] = sum(exs) / len(exs)
                row["excess_ci"] = bootstrap_ci(exs, n=b_n, seed=b_seed, alpha=b_alpha)
        else:
            row["refusal"] = f"走完 {h} 日窗口的信号 {len(vals)} 个 < 门槛 {min_c} 个，拒绝出数字"
        horizons_sec[str(h)] = row

    counts = Counter(str(r.get("status")) for r in signals)
    settled_n = counts.get("win", 0) + counts.get("loss", 0) + counts.get("timeout_flat", 0)
    sgate = settled_n >= min_c
    settled_sec: dict[str, Any] = {
        "n": len(signals),
        "win": counts.get("win", 0),
        "loss": counts.get("loss", 0),
        "timeout_flat": counts.get("timeout_flat", 0),
        "unresolved": counts.get("unresolved", 0),
        "skipped": counts.get("skipped", 0),
        "settled": settled_n,
        "min_required": min_c,
        "gate_ok": sgate,
    }
    if sgate:
        w, l = counts.get("win", 0), counts.get("loss", 0)
        settled_sec["win_rate"] = (w / (w + l)) if (w + l) else None
        nets = [float(r["ret_net"]) for r in signals if r.get("status") in ("win", "loss", "timeout_flat") and r.get("ret_net") is not None]
        gross = [float(r["ret_gross"]) for r in signals if r.get("status") in ("win", "loss", "timeout_flat") and r.get("ret_gross") is not None]
        if nets:
            settled_sec["mean_net"] = sum(nets) / len(nets)
            settled_sec["ci"] = bootstrap_ci(nets, n=b_n, seed=b_seed, alpha=b_alpha)
        if nets and gross:
            settled_sec["cost_drag"] = sum(gross) / len(gross) - sum(nets) / len(nets)
        settled_sec["segments"] = walk_forward([r for r in signals if r.get("status") != "skipped" and r.get("exit_date")], int(ecfg["walk_forward_segments"]))
    else:
        settled_sec["refusal"] = f"已结算信号 {settled_n} 个 < 门槛 {min_c} 个，拒绝输出胜率"

    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "as_of": nav_rows[-1]["date"] if nav_rows else None,
        "params": ecfg,
        "nav": nav_sec,
        "rounds": rounds_sec,
        "open_lots": len(open_lots),
        "signals": {"n": len(buys), "horizons": horizons_sec, "settled": settled_sec},
        "limitations": list(_LIMITATIONS),
    }


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------
def _pct(x: float | None, digits: int = 2) -> str:
    return "—" if x is None else f"{x * 100:+.{digits}f}%"


def _ci_txt(ci: Any) -> str:
    if not ci:
        return "—"
    return f"[{ci[0] * 100:+.2f}%, {ci[1] * 100:+.2f}%]"


def render_eval_report(res: Mapping[str, Any], cfg: Mapping[str, Any] | None = None) -> str:
    """把 evaluate() 结果渲染为 Markdown 评测报告（含 gate 拒绝与口径说明）。"""
    nav = res.get("nav") or {}
    rounds = res.get("rounds") or {}
    sig = res.get("signals") or {}
    settled = sig.get("settled") or {}
    horizons = sig.get("horizons") or {}
    params = res.get("params") or {}
    lines: list[str] = []
    a = lines.append
    a(f"# 模拟账本评测 · {res.get('as_of') or '—'}")
    a("")
    a(f"生成时间：{res.get('generated_at')}　|　账本最后净值日：{res.get('as_of')}　|　未平仓买单：{res.get('open_lots', 0)} 笔")
    a("")

    a("## 一、Gate 判定")
    a("")
    a("| 统计块 | 样本数 | 门槛 | 判定 |")
    a("| --- | ---: | ---: | --- |")
    a(f"| 已了结回合（买卖配对） | {rounds.get('n', 0)} | {rounds.get('min_required')} | {'✅ 通过' if rounds.get('gate_ok') else '⛔ 拒绝出数'} |")
    a(f"| 已结算信号（模型止损/止盈/到期） | {settled.get('settled', 0)} | {settled.get('min_required')} | {'✅ 通过' if settled.get('gate_ok') else '⛔ 拒绝出数'} |")
    for h in horizons:
        row = horizons[h]
        a(f"| 走完 {h} 日窗口的信号 | {row.get('n', 0)} | {row.get('min_required')} | {'✅ 通过' if row.get('gate_ok') else '⛔ 拒绝出数'} |")
    a("")
    if not rounds.get("gate_ok"):
        a(f"> ⛔ **拒绝输出**：{rounds.get('refusal')}")
        a("")
    if not settled.get("gate_ok"):
        a(f"> ⛔ **拒绝输出**：{settled.get('refusal')}")
        a("")

    a("## 二、净值层面（不设 gate：有多少期就报多少期）")
    a("")
    if not nav.get("points"):
        a("（账本还没有净值记录）")
    else:
        a("| 指标 | 数值 |")
        a("| --- | ---: |")
        a(f"| 净值期数 | {nav.get('points')} |")
        a(f"| 累计收益率 | {_pct(nav.get('total_return'))} |")
        a(f"| 最大回撤（滚动峰值） | {_pct(nav.get('mdd'))} |")
        if nav.get("mdd") and nav["mdd"] < 0:
            a(f"| 回撤区间 | {nav.get('mdd_peak_date')} → {nav.get('mdd_trough_date')} |")
        for name, b in (nav.get("benchmarks") or {}).items():
            a(f"| {name} 区间 | {_pct(b.get('ret'))}（超额 {_pct(b.get('excess'))}） |")
    a("")

    a("## 三、回合统计（买入 → 清仓，胜率按回合）")
    a("")
    if not rounds.get("gate_ok"):
        a(f"⛔ {rounds.get('refusal')}")
    else:
        a("| 指标 | 数值 |")
        a("| --- | ---: |")
        a(f"| 回合数 | {rounds.get('n')} |")
        a(f"| 盈利 / 亏损回合 | {rounds.get('wins')} / {rounds.get('losses')} |")
        a(f"| 胜率（net_ret > 0） | {_pct(rounds.get('win_rate'))} |")
        a(f"| 平均净收益 | {_pct(rounds.get('mean_net'))} |")
        a(f"| 平均净收益 95% bootstrap CI | {_ci_txt(rounds.get('ci'))} |")
        a(f"| 平均毛收益 | {_pct(rounds.get('mean_gross'))} |")
        a(f"| 成本拖累（毛 − 净） | {_pct(rounds.get('cost_drag'))} |")
        segs = rounds.get("segments") or []
        if segs:
            a("")
            a("| 分段（walk-forward） | 区间 | 笔数 | 平均净收益 | 胜率 |")
            a("| --- | --- | ---: | ---: | ---: |")
            for s in segs:
                a(f"| 第 {s['segment']} 段 | {s['from']} → {s['to']} | {s['n']} | {_pct(s['mean'])} | {_pct(s['win_rate'])} |")
    a("")

    a("## 四、信号前向收益（严格晚于信号日的 K 线，只计走完窗口）")
    a("")
    if not sig.get("n"):
        a("（账本还没有买入信号）")
    else:
        a("| Horizon | 走完窗口 | 平均收益 | 95% CI | 相对基准超额 | 超额 95% CI | 判定 |")
        a("| --- | ---: | ---: | --- | ---: | --- | --- |")
        for h in horizons:
            row = horizons[h]
            if not row.get("gate_ok"):
                a(f"| {h} 日 | {row.get('n', 0)} | — | — | — | — | ⛔ 样本不足 |")
            else:
                a(
                    f"| {h} 日 | {row.get('n')} | {_pct(row.get('mean'))} | {_ci_txt(row.get('ci'))} | "
                    f"{_pct(row.get('excess_mean'))} | {_ci_txt(row.get('excess_ci'))} | ✅ |"
                )
        a("")
        a("### 模型结算（T+1 起可卖；止损 −8% / 止盈 +15% / 最长 20 日）")
        a("")
        a("| 状态 | 笔数 |")
        a("| --- | ---: |")
        a(f"| 盈利（win） | {settled.get('win', 0)} |")
        a(f"| 亏损（loss） | {settled.get('loss', 0)} |")
        a(f"| 到期恰好打平（timeout_flat，单列） | {settled.get('timeout_flat', 0)} |")
        a(f"| 窗口未走完（unresolved） | {settled.get('unresolved', 0)} |")
        a(f"| 跳过（无 K 线 / 复权不可核实，skipped） | {settled.get('skipped', 0)} |")
        if settled.get("gate_ok"):
            a("")
            a(f"- 已结算胜率（不含 timeout_flat 分母）：{_pct(settled.get('win_rate'))}")
            a(f"- 平均净收益：{_pct(settled.get('mean_net'))}，95% CI {_ci_txt(settled.get('ci'))}")
            a(f"- 成本拖累（毛 − 净）：{_pct(settled.get('cost_drag'))}")
            segs = settled.get("segments") or []
            if segs:
                a("")
                a("| 分段（按退出日） | 区间 | 笔数 | 平均净收益 | 胜率 |")
                a("| --- | --- | ---: | ---: | ---: |")
                for s in segs:
                    a(f"| 第 {s['segment']} 段 | {s['from']} → {s['to']} | {s['n']} | {_pct(s['mean'])} | {_pct(s['win_rate'])} |")
        else:
            a("")
            a(f"⛔ {settled.get('refusal')}")
    a("")

    a("## 五、口径与限制")
    a("")
    a(
        f"- 模型结算参数：止损 −{float(params.get('stop_pct', 0)) * 100:.0f}% / 止盈 +{float(params.get('target_pct', 0)) * 100:.0f}% / "
        f"最长 {params.get('max_days')} 个交易日；同根 K 线双触发按止损成交；跳空破止损按开盘价；一字跌停顺延次日开盘。"
    )
    a(f"- bootstrap：n={params.get('bootstrap_n')}，seed={params.get('bootstrap_seed')}，置信水平 {1 - float(params.get('alpha', 0.05)):.0%}。")
    a(f"- 门槛：已了结回合 ≥ {params.get('min_rounds')}、走完窗口/已结算信号 ≥ {params.get('min_completed')}；不达标拒绝输出统计数字。")
    for lim in res.get("limitations") or []:
        a(f"- {lim}")
    a("- **本评测仅用于检验规则稳定性，不构成投资建议。**")
    a("")
    return "\n".join(lines)
