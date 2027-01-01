"""模拟账本：按观察池低频调仓的纸面交易记录。

定位：验证规则稳定性，不是回测引擎。只用「真实快照」向前记账，不做历史重放。
执行口径（每一条都会写进报告，避免口径藏在代码里）：
- 信号日与成交日分离：用上一交易日（signal_date）收盘快照的排名做决策，用调仓日（as_of）
  开盘价成交（买入 ×(1+滑点)、卖出 ×(1−滑点)），持仓按当日收盘价盯市；若库里没有更早的快照，
  退化为「同收盘」口径（信号日收盘价成交）并在报告显式标注为乐观假设；
- 费用：佣金（万 2.5，最低 5 元，双边）、过户费（十万分之一，双边）、印花税（万 5，仅卖出）；
- 涨跌停：前收 × (1±限幅) 用 Decimal 四舍五入到分（主板 10%、创业板/科创板 20%、
  北交所 30%、主板 ST 5%）；成交价 ≥ 涨停价不能买、≤ 跌停价不能卖；
- 停牌（无行情 / 成交额 0）不能交易，未成交写入事件表，下次调仓再判断；
- T+1：买入批次记入 `lots` 表（含买入日），卖出只扣 `buy_date < 调仓日` 的批次；
  可卖不足时只卖可卖部分并记「部分卖出（T+1）」事件，当日买入的批次当日不可卖；
- 100 股整数倍、单票权重上限、现金缓冲、最大持仓数；
- 组合约束：60 日收益 ρ ≥ 0.7 单链聚类，同簇合计权重上限 25%（config 可调）；
  买入时若该簇权重已触顶就顺延下一候选（只约束新开仓，不强制平仓），报告给 HHI/有效持仓；
- 缓冲带：新开仓只买排名 ≤ enter_rank，持仓跌出 exit_rank 才卖，避免边界反复换手；
- 排雷剔除（ST、亏损、跌破年线等）视为基本面/趋势恶化，触发清仓；
- 除权除息：用复权因子（前复权收益 ÷ 原始价收益）同比例放大股数、下调均价，净值不因除权
  跳低（现金分红视同按除权价再投资，是近似口径）；调整写入事件表与 nav.xd_codes；
- 不补仓已有持仓（只在新开仓时等权买入），减少无意义换手。
"""

from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import constraints
from .engine import to_float

SCHEMA = """
CREATE TABLE IF NOT EXISTS account (
    id              INTEGER PRIMARY KEY CHECK (id = 1),
    initial_capital REAL NOT NULL,
    cash            REAL NOT NULL,
    opened_date     TEXT NOT NULL,
    created_at      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS positions (
    code            TEXT PRIMARY KEY,
    name            TEXT,
    qty             INTEGER NOT NULL,
    avg_cost        REAL NOT NULL,
    last_price      REAL,
    last_price_date TEXT,
    opened_date     TEXT,
    cluster_id      INTEGER
);
CREATE TABLE IF NOT EXISTS trades (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    date   TEXT NOT NULL,
    code   TEXT NOT NULL,
    name   TEXT,
    side   TEXT NOT NULL,
    qty    INTEGER NOT NULL,
    price  REAL NOT NULL,
    amount REAL NOT NULL,
    fee    REAL NOT NULL,
    reason TEXT,
    ref_price    REAL,   -- 滑点前的执行参考价（开盘口径=开盘价，同收盘口径=收盘价）
    signal_close REAL,   -- 信号日收盘价（衡量「信号日收盘 → 成交」的隔夜跳空成本）
    basis        TEXT    -- open / same_close / close_same_day
);
CREATE TABLE IF NOT EXISTS nav (
    date            TEXT PRIMARY KEY,
    equity          REAL NOT NULL,
    cash            REAL NOT NULL,
    market_value    REAL NOT NULL,
    nav             REAL NOT NULL,
    positions_count INTEGER NOT NULL,
    benchmark       TEXT,
    signal_date     TEXT,
    price_basis     TEXT,
    xd_codes        TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    date   TEXT NOT NULL,
    code   TEXT,
    name   TEXT,
    kind   TEXT NOT NULL,
    detail TEXT
);
CREATE TABLE IF NOT EXISTS lots (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    code        TEXT NOT NULL,
    buy_date    TEXT NOT NULL,
    qty         INTEGER NOT NULL,
    remaining   INTEGER NOT NULL,
    cost_price  REAL NOT NULL,
    trade_id    INTEGER,
    synthetic   INTEGER NOT NULL DEFAULT 0
);
"""

DEFAULTS: dict[str, Any] = {
    "initial_capital": 1_000_000,
    "max_positions": 15,
    "max_weight": 0.10,
    "cash_buffer": 0.05,
    "max_cluster_weight": 0.25,
    "corr_threshold": 0.7,
    "corr_window": 60,
    "enter_rank": 20,
    "exit_rank": 50,
    "lot_size": 100,
    "commission_rate": 0.00025,
    "commission_min": 5.0,
    "stamp_tax_rate": 0.0005,
    "transfer_fee_rate": 0.00001,
    "slippage": 0.001,
    "benchmarks": {"沪深300": "sh000300", "中证全指": "sh000985"},
    "alerts_threshold": 0.5,     # 公告风险分 ≥ 此值自动清仓
    "alerts_tau_days": 14.0,     # 风险分时间衰减常数（天）
    "alerts_max_age_days": 7,    # alerts JSON 超过此天数视为过期，不自动清仓
}

_BASIS_LABEL = {
    "open": "开盘成交（信号日收盘 → 调仓日开盘）",
    "same_close": "同收盘（乐观假设：信号日收盘价成交）",
    "close_same_day": "同收盘（旧口径）",
}


class PaperError(ValueError):
    """账本操作错误（未初始化、重复调仓等）。"""


# ---------------------------------------------------------------------------
# 配置与连接
# ---------------------------------------------------------------------------
def load_config(path: str | Path | None = None) -> dict[str, Any]:
    """读取账本参数，缺省字段用 DEFAULTS 补齐。"""
    cfg = dict(DEFAULTS)
    p = Path(path) if path else Path(__file__).resolve().parents[2] / "config" / "paper.json"
    if p.exists():
        raw = json.loads(p.read_text(encoding="utf-8"))
        cfg.update({k: v for k, v in raw.items() if not k.startswith("_")})
    cfg["benchmarks"] = dict(cfg.get("benchmarks") or {})
    return cfg


def _migrate(conn: sqlite3.Connection) -> None:
    """给旧账本库补列：CREATE TABLE IF NOT EXISTS 不会改动已存在的表。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(nav)")}
    added = False
    for col in ("signal_date", "price_basis", "xd_codes"):
        if col not in cols:
            conn.execute(f"ALTER TABLE nav ADD COLUMN {col} TEXT")
            added = True
    if added:
        # 旧记录都是「同收盘」口径建的账（信号日 = 成交日）
        conn.execute("UPDATE nav SET price_basis = 'close_same_day', signal_date = date WHERE price_basis IS NULL")
    pcols = {r["name"] for r in conn.execute("PRAGMA table_info(positions)")}
    if "cluster_id" not in pcols:
        conn.execute("ALTER TABLE positions ADD COLUMN cluster_id INTEGER")
    # 成交质量三列：老账本的成交没有记录滑点前价格/信号日收盘/口径 → 保持 NULL，报告里按缺失处理
    tcols = {r["name"] for r in conn.execute("PRAGMA table_info(trades)")}
    for col, typ in (("ref_price", "REAL"), ("signal_close", "REAL"), ("basis", "TEXT")):
        if col not in tcols:
            conn.execute(f"ALTER TABLE trades ADD COLUMN {col} {typ}")
    ensure_lots(conn)
    conn.commit()


# ---------------------------------------------------------------------------
# 持仓批次（T+1：当日买入的批次当日不可卖）
# ---------------------------------------------------------------------------
def ensure_lots(conn: sqlite3.Connection) -> int:
    """给没有批次记录的既有持仓补一条「合成批次」（buy_date = 建仓日），返回补的条数。

    旧账本（及其单测）直接往 positions 插行、没有 lots 记录；不补的话 T+1 判断会认为
    整只持仓都不可卖。合成批次用 opened_date 作为买入日，等价于"这些持仓是之前买的"。
    """
    marked = {r["code"] for r in conn.execute("SELECT DISTINCT code FROM lots").fetchall()}
    added = 0
    for p in conn.execute("SELECT code, qty, avg_cost, opened_date FROM positions").fetchall():
        if p["code"] in marked or int(p["qty"] or 0) <= 0:
            continue
        conn.execute(
            "INSERT INTO lots (code, buy_date, qty, remaining, cost_price, trade_id, synthetic) "
            "VALUES (?, ?, ?, ?, ?, NULL, 1)",
            (p["code"], str(p["opened_date"] or "1970-01-01"), int(p["qty"]), int(p["qty"]), float(p["avg_cost"] or 0.0)),
        )
        added += 1
    if added:
        conn.commit()
    return added


def sellable_qty(conn: sqlite3.Connection, code: str, as_of: str) -> int:
    """截至 as_of 可卖数量：只算 buy_date < as_of 的批次（A 股 T+1）。"""
    row = conn.execute(
        "SELECT COALESCE(SUM(remaining), 0) FROM lots WHERE code = ? AND remaining > 0 AND buy_date < ?",
        (str(code), str(as_of)),
    ).fetchone()
    return int(row[0] or 0) if row else 0


def _deduct_lots(conn: sqlite3.Connection, code: str, as_of: str, qty: int) -> int:
    """按 FIFO 从可卖批次扣减 qty，返回实际扣掉的股数（可能不足）。"""
    left = int(qty)
    for lot in conn.execute(
        "SELECT id, remaining FROM lots WHERE code = ? AND remaining > 0 AND buy_date < ? ORDER BY buy_date, id",
        (str(code), str(as_of)),
    ).fetchall():
        if left <= 0:
            break
        take = min(int(lot["remaining"]), left)
        conn.execute("UPDATE lots SET remaining = remaining - ? WHERE id = ?", (take, lot["id"]))
        left -= take
    conn.execute("DELETE FROM lots WHERE code = ? AND remaining <= 0", (str(code),))
    return int(qty) - left


def _scale_lots(conn: sqlite3.Connection, code: str, k: float, new_qty: int) -> None:
    """除权送转：把该代码所有批次按因子 k 放大，尾差补到最大批次，保持合计 == new_qty。"""
    lots = conn.execute("SELECT id, remaining FROM lots WHERE code = ? ORDER BY id", (str(code),)).fetchall()
    if not lots:
        return
    old_total = sum(int(x["remaining"]) for x in lots)
    if old_total <= 0:
        return
    scaled = [max(0, int(round(int(x["remaining"]) * float(k)))) for x in lots]
    diff = int(new_qty) - sum(scaled)
    if diff != 0:
        biggest = max(range(len(scaled)), key=lambda i: (int(lots[i]["remaining"]), -i))
        scaled[biggest] = max(0, scaled[biggest] + diff)
    for lot, new_rem in zip(lots, scaled):
        conn.execute("UPDATE lots SET remaining = ? WHERE id = ?", (new_rem, lot["id"]))
    conn.execute("DELETE FROM lots WHERE code = ? AND remaining <= 0", (str(code),))


def connect(db_path: str | Path) -> sqlite3.Connection:
    """打开（并初始化/迁移）账本库。"""
    p = Path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def init_account(
    conn: sqlite3.Connection,
    capital: float,
    as_of: str,
    *,
    reset: bool = False,
) -> bool:
    """初始化账户。已存在且未 reset 时返回 False；reset 会清空全部账本数据。"""
    exists = conn.execute("SELECT 1 FROM account WHERE id = 1").fetchone()
    if exists and not reset:
        return False
    if reset:
        for tbl in ("positions", "trades", "nav", "events", "account"):
            conn.execute(f"DELETE FROM {tbl}")
    conn.execute(
        "INSERT INTO account (id, initial_capital, cash, opened_date, created_at) VALUES (1, ?, ?, ?, ?)",
        (float(capital), float(capital), as_of, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
    )
    conn.commit()
    return True


# ---------------------------------------------------------------------------
# 交易约束与成本（纯函数）
# ---------------------------------------------------------------------------
def limit_pct(code: str, name: str | None = None) -> float:
    """当日涨跌停幅度（A 股各板块规则；主板 ST 为 5%）。"""
    c = str(code)
    nm = (name or "").upper()
    if "ST" in nm:
        return 0.05
    if c.startswith(("300", "301", "688", "689")):
        return 0.20
    if c.startswith(("4", "8", "9")):
        return 0.30
    return 0.10


def limit_price(prev_close: float, code: str, name: str | None, direction: str = "up") -> float:
    """交易所口径涨/跌停价：前收 × (1 ± 限幅)，Decimal 四舍五入到分。

    用 Decimal 是因为二进制浮点会算错边界：1.15 × 1.1 = 1.2649999…，
    四舍五入成 1.26，而交易所口径是 1.27。

    Args:
        prev_close: 交易所口径昨收（除权日已调整）。
        code / name: 用来判板块与 ST。
        direction: 'up' 涨停价 / 'down' 跌停价。

    Returns:
        精确到分的涨/跌停价。
    """
    pct = Decimal(str(limit_pct(code, name)))
    base = Decimal(str(prev_close))
    raw = base * (Decimal(1) + pct) if direction == "up" else base * (Decimal(1) - pct)
    return float(raw.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _recover_prev_close(close: float | None, pct: float | None) -> float | None:
    """旧快照没有 prev_close 时，用（收盘价, 涨跌幅）反推交易所口径昨收。

    涨跌幅是交易所拿「昨收（除权日已调整）」算的，枚举分位候选里取能复现 pct 的那一个；
    复现不了（差异 > 0.6 个百分点）返回 None —— 宁可不判涨跌停，也不拿错的前收去误杀。
    """
    if close is None or close <= 0 or pct is None or pct <= -100:
        return None
    approx = close / (1.0 + pct / 100.0)
    cents = round(approx, 2)
    best: tuple[float, float] | None = None
    for cand in (cents - 0.01, cents, cents + 0.01):
        if cand <= 0:
            continue
        diff = abs((close / cand - 1.0) * 100.0 - pct)
        if best is None or diff < best[0]:
            best = (diff, cand)
    return best[1] if best and best[0] <= 0.006 else None


def trade_fee(amount: float, side: str, cfg: Mapping[str, Any]) -> float:
    """单笔费用：佣金（有最低值）+ 过户费 + 卖出印花税。"""
    commission = max(amount * float(cfg.get("commission_rate", 0)), float(cfg.get("commission_min", 0)))
    transfer = amount * float(cfg.get("transfer_fee_rate", 0))
    stamp = amount * float(cfg.get("stamp_tax_rate", 0)) if side == "sell" else 0.0
    return round(commission + transfer + stamp, 2)


def _tradable(
    side: str,
    code: str,
    name: str | None,
    metrics: Mapping[str, Any] | None,
    price: float | None,
) -> tuple[bool, str]:
    """判断能否按成交价 price 成交：涨跌停用精确到分的限价比较。

    Args:
        side: 'buy' / 'sell'。
        code / name: 判板块与 ST。
        metrics: 当日快照 metrics（取 amount / prev_close / close / pct）。
        price: 计划成交价（开盘口径传 open，同收盘口径传 close）。

    Returns:
        (是否可成交, 不可成交原因)。
    """
    if not metrics:
        return False, "停牌/无行情"
    px = to_float(price)
    if px is None or px <= 0:
        return False, "停牌/无行情"
    amount = to_float(metrics.get("amount"))
    if amount is not None and amount <= 0:
        return False, "停牌/无成交"
    prev = to_float(metrics.get("prev_close"))
    if prev is None or prev <= 0:
        prev = _recover_prev_close(to_float(metrics.get("close")), to_float(metrics.get("pct")))
    if prev is None:
        return True, ""  # 无昨收（新股首日等）不适用涨跌停约束
    up = limit_price(prev, code, name, "up")
    down = limit_price(prev, code, name, "down")
    if side == "buy" and px >= up:
        return False, f"涨停(成交价 {px:.2f} ≥ 涨停价 {up:.2f})无法买入"
    if side == "sell" and px <= down:
        return False, f"跌停(成交价 {px:.2f} ≤ 跌停价 {down:.2f})无法卖出"
    return True, ""


def corporate_action_factor(
    p_last: float | None,
    q_last: float | None,
    p_now: float | None,
    q_now: float | None,
) -> float | None:
    """[上次盯市, 现在] 区间的复权因子 k = (P_L / P_D) × (Q_D / Q_L)。

    P 是不复权收盘价、Q 是前复权收盘价：没有除权时两序列收益一致 → k≈1；
    送转/分红使原始价收益低于复权收益 → k>1，用来同比例放大股数与下调均价，
    这样除权日净值不会凭空跳低。
    """
    if not (p_last and q_last and p_now and q_now):
        return None
    if min(p_last, q_last, p_now, q_now) <= 0:
        return None
    return (float(p_last) * float(q_now)) / (float(q_last) * float(p_now))


def _exit_reason(
    code: str,
    rank: Mapping[str, int],
    rejected: Mapping[str, Sequence[str]],
    risk_codes: set[str],
    cfg: Mapping[str, Any],
) -> str | None:
    """持仓卖出条件；返回 None 表示继续持有（缓冲带内）。"""
    if code in risk_codes:
        return "风险公告"
    if code in rejected:
        return "排雷剔除: " + "; ".join(rejected[code])[:48]
    r = rank.get(code)
    if r is None:
        return "不在候选池"
    if r > int(cfg.get("exit_rank", 50)):
        return f"排名跌至 {r}（>退出线 {cfg.get('exit_rank', 50)}）"
    return None


def _round_price(x: float) -> float:
    return round(float(x) + 1e-9, 2)


# ---------------------------------------------------------------------------
# 调仓
# ---------------------------------------------------------------------------
def rebalance(
    conn: sqlite3.Connection,
    screen_result: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    as_of: str,
    cfg: Mapping[str, Any],
    *,
    risk_codes: Sequence[str] = (),
    bench_closes: Mapping[str, float] | None = None,
    signal_date: str | None = None,
    prev_trade_date: str | None = None,
    adjust_factors: Mapping[str, float] | None = None,
    returns_by_code: Mapping[str, Sequence[float]] | None = None,
    signal_closes: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    """按「信号日排名 + 调仓日行情」执行一次低频调仓，并记一笔 NAV。

    成交口径：
    - signal_date 早于 as_of：信号来自 signal_date 收盘快照的排名，成交价取 as_of 的开盘价
      （决策时点该信息已公开，不构成未来函数），持仓按 as_of 收盘价盯市；
    - signal_date 缺省或等于 as_of：降级为「同收盘」口径（信号日收盘价成交），
      报告会显式标注为乐观假设；用 price_basis 字段记下本次是哪一种。

    Args:
        conn: 账本库连接。
        screen_result: engine.screen() 的返回（对应 signal_date 快照的 candidates / rejected）。
        rows: 调仓日快照规范化行（open 成交、close 盯市、prev_close 判涨跌停与除权）。
        as_of: 调仓日 'YYYY-MM-DD'。
        cfg: config/paper.json 内容。
        risk_codes: 额外需要清仓的代码（如 alerts 命中的高危公告）。
        bench_closes: {基准名: 当日收盘}，取不到可传 None。
        signal_date: 信号快照日期；早于 as_of 才按开盘价成交。
        prev_trade_date: as_of 的「上一交易日」；仅当持仓 last_price_date 与之相等时，
            才允许用 prev_close 与持仓前收之差做单日除权判断（不确定就别传）。
        adjust_factors: {code: 复权因子}，调用方用前复权/不复权 K 线算好传入（跨多日除权也成立）。
        returns_by_code: {code: 近 60 日收益率序列}，用于相关性簇聚类（ρ ≥ corr_threshold 同簇，
            同簇权重上限 max_cluster_weight）；不传则不做簇约束。
        signal_closes: {code: 信号日收盘价}；仅用于成交质量报告（隔夜跳空成本），不参与成交与估值。

    Returns:
        本次调仓摘要（成交、事件、口径、除权调整、簇与风险摘要、最新净值）。

    Raises:
        PaperError: 账户未初始化，或该日期已经调过仓。
    """
    acct = conn.execute("SELECT * FROM account WHERE id = 1").fetchone()
    if not acct:
        raise PaperError("账本尚未初始化，请先执行 paper init")
    if conn.execute("SELECT 1 FROM nav WHERE date = ?", (as_of,)).fetchone():
        raise PaperError(f"{as_of} 已完成过调仓；如需重算请用 paper init --reset")

    sig = str(signal_date) if signal_date else str(as_of)
    exec_at_open = sig < str(as_of)
    price_basis = "open" if exec_at_open else "same_close"

    cash = float(acct["cash"])
    initial = float(acct["initial_capital"])
    risk = {str(c).strip() for c in risk_codes if str(c).strip()}
    sig_close = {
        str(k): float(v) for k, v in (signal_closes or {}).items() if v is not None and float(v) > 0
    }

    market: dict[str, dict[str, Any]] = {}
    for r in rows:
        code = str(r.get("code"))
        m = r.get("metrics") or {}
        market[code] = {
            "name": r.get("name"),
            "close": to_float(m.get("close")),
            "open": to_float(m.get("open")),
            "prev_close": to_float(m.get("prev_close")),
            "pct": to_float(m.get("pct")),
            "amount": to_float(m.get("amount")),
            "metrics": m,
        }

    def _exec_price(q: Mapping[str, Any] | None) -> float | None:
        """本次成交用的价格：开盘口径取 open，同收盘口径取 close；缺失返回 None。"""
        if not q:
            return None
        px = q.get("open") if exec_at_open else q.get("close")
        return px if (px is not None and px > 0) else None

    candidates = list(screen_result.get("candidates") or [])
    rank = {str(c["code"]): i for i, c in enumerate(candidates, 1)}
    rejected: dict[str, Sequence[str]] = {
        str(r["code"]): r.get("reasons") or [] for r in (screen_result.get("rejected") or [])
    }

    ensure_lots(conn)  # 旧库/测试直接插的持仓没有批次记录时补合成批次
    positions = {
        row["code"]: dict(row)
        for row in conn.execute("SELECT * FROM positions ORDER BY code").fetchall()
    }

    sells: list[dict[str, Any]] = []
    buys: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    xd_codes: list[str] = []

    # 0) 除权除息调整：必须在按收盘价重新盯市之前做（要用持仓前收作基准）
    factors = {str(k): float(v) for k, v in (adjust_factors or {}).items()}
    for code, pos in list(positions.items()):
        c_prev = to_float(pos.get("last_price"))
        q = market.get(code)
        close_now = q["close"] if q else None
        k = factors.get(code)
        how = "复权因子"
        if k is None and q and prev_trade_date and pos.get("last_price_date") == prev_trade_date:
            e = q.get("prev_close")
            if e is not None and e > 0 and c_prev and c_prev > 0 and abs(e - c_prev) >= 0.01:
                k = c_prev / e
                how = "昨收差额"
        if k is None or k <= 0 or close_now is None or not c_prev:
            continue
        qty = int(pos["qty"])
        qty_new = int(round(qty * float(k)))
        if qty_new <= 0 or qty_new == qty or abs(float(k) - 1.0) < 0.001:
            continue
        orig_avg = float(pos["avg_cost"])
        avg_new = qty * orig_avg / qty_new
        conn.execute("UPDATE positions SET qty = ?, avg_cost = ? WHERE code = ?", (qty_new, avg_new, code))
        _scale_lots(conn, code, float(k), qty_new)
        pos["qty"] = qty_new
        pos["avg_cost"] = avg_new
        xd_codes.append(code)
        events.append(
            {
                "code": code,
                "name": pos.get("name"),
                "kind": "除权除息调整",
                "detail": (
                    f"{how} k={float(k):.4f}：前收 {c_prev:.2f} → 今收 {close_now:.2f}；"
                    f"股数 {qty}→{qty_new}，均价 {orig_avg:.3f}→{avg_new:.3f}"
                ),
            }
        )

    # 1) 盯市：按当日收盘价更新最新价（停牌则沿用上次价格）
    for code, pos in positions.items():
        q = market.get(code)
        if q and q["close"] is not None and q["close"] > 0:
            pos["last_price"] = q["close"]
            pos["last_price_date"] = as_of
            conn.execute(
                "UPDATE positions SET last_price = ?, last_price_date = ? WHERE code = ?",
                (q["close"], as_of, code),
            )
        elif pos.get("last_price") is None:
            pos["last_price"] = pos["avg_cost"]

    def _equity_at_exec() -> float:
        """按下单时的价格口径估值：开盘口径用开盘价（缺失回退收盘价），同收盘口径即收盘价。"""
        total = cash
        for code, p in positions.items():
            px = _exec_price(market.get(code))
            if px is None:
                px = float(p["last_price"] or p["avg_cost"])
            total += float(p["qty"]) * px
        return total

    # 2) 卖出：排雷/风险/跌出缓冲带
    for code in list(positions):
        pos = positions[code]
        reason = _exit_reason(code, rank, rejected, risk, cfg)
        if reason is None:
            continue
        q = market.get(code)
        px = _exec_price(q)
        ok, why = _tradable("sell", code, pos.get("name"), q["metrics"] if q else None, px)
        if not ok:
            events.append({"code": code, "name": pos.get("name"), "kind": "卖出未成交", "detail": f"{reason}；{why}"})
            continue
        price = _round_price(float(px) * (1 - float(cfg.get("slippage", 0))))
        held = int(pos["qty"])
        # T+1：只卖 buy_date < 调仓日 的批次；当日买入的批次不可卖
        sellable = sellable_qty(conn, code, as_of)
        qty = min(held, sellable)
        if qty <= 0:
            events.append(
                {
                    "code": code,
                    "name": pos.get("name"),
                    "kind": "卖出未成交",
                    "detail": f"{reason}；T+1 当日买入批次不可卖（持有 {held}，可卖 0）",
                }
            )
            continue
        amount = round(price * qty, 2)
        fee = trade_fee(amount, "sell", cfg)
        cash += amount - fee
        conn.execute(
            "INSERT INTO trades (date, code, name, side, qty, price, amount, fee, reason, ref_price, signal_close, basis) "
            "VALUES (?, ?, ?, 'sell', ?, ?, ?, ?, ?, ?, ?, ?)",
            (as_of, code, pos.get("name"), qty, price, amount, fee, reason,
             round(float(px), 4), sig_close.get(code), price_basis),
        )
        _deduct_lots(conn, code, as_of, qty)
        if qty >= held:
            conn.execute("DELETE FROM positions WHERE code = ?", (code,))
            del positions[code]
        else:
            conn.execute("UPDATE positions SET qty = ? WHERE code = ?", (held - qty, code))
            pos["qty"] = held - qty
            events.append(
                {
                    "code": code,
                    "name": pos.get("name"),
                    "kind": "部分卖出（T+1）",
                    "detail": f"{reason}；可卖仅 {qty}/{held} 股（当日买入批次受 T+1 限制），剩余 {held - qty} 股下期再卖",
                }
            )
        sells.append(
            {"code": code, "name": pos.get("name"), "qty": qty, "price": price, "amount": amount, "fee": fee, "reason": reason}
        )

    equity = _equity_at_exec()

    # 3) 买入：缓冲带上沿以内、未持有、未命中风险公告、未触及簇上限
    clusters: dict[str, int] = {}
    if returns_by_code:
        clusters = constraints.cluster_by_correlation(
            returns_by_code, float(cfg.get("corr_threshold", 0.7))
        )
    max_positions = int(cfg.get("max_positions", 15))
    enter_rank = int(cfg.get("enter_rank", 20))
    target_weight = min(float(cfg.get("max_weight", 0.1)), (1.0 - float(cfg.get("cash_buffer", 0))) / max(1, max_positions))
    budget = max(0.0, cash - equity * float(cfg.get("cash_buffer", 0)))
    lot = int(cfg.get("lot_size", 100))
    slippage = float(cfg.get("slippage", 0))
    max_cluster_weight = float(cfg.get("max_cluster_weight", 0.25))
    slots = max_positions - len(positions)

    # 既有持仓按执行价计权重（簇上限判断用），并把簇号落库供报告展示
    weights_now: dict[str, float] = {}
    for c2, p2 in positions.items():
        px2 = _exec_price(market.get(c2))
        if px2 is None:
            px2 = float(p2["last_price"] or p2["avg_cost"])
        weights_now[c2] = (float(p2["qty"]) * px2 / equity) if equity > 0 else 0.0
        if c2 in clusters:
            conn.execute("UPDATE positions SET cluster_id = ? WHERE code = ?", (clusters[c2], c2))
            p2["cluster_id"] = clusters[c2]

    for cand in candidates:
        if slots <= 0:
            break
        code = str(cand["code"])
        if rank.get(code, 10**9) > enter_rank:
            break
        if code in positions or code in risk:
            continue
        q = market.get(code)
        px = _exec_price(q)
        ok, why = _tradable("buy", code, cand.get("name"), q["metrics"] if q else None, px)
        if not ok:
            events.append({"code": code, "name": cand.get("name"), "kind": "买入未成交", "detail": why})
            continue
        price = _round_price(float(px) * (1 + slippage))
        target_val = min(equity * target_weight, budget)
        cid = clusters.get(code)
        if cid is not None and max_cluster_weight > 0 and equity > 0:
            cluster_w = sum(w for c2, w in weights_now.items() if clusters.get(c2) == cid)
            room_val = max(0.0, (max_cluster_weight - cluster_w) * equity)
            if room_val < price * lot:
                events.append(
                    {
                        "code": code,
                        "name": cand.get("name"),
                        "kind": "簇上限跳过",
                        "detail": f"相关性簇 {cid} 权重 {cluster_w:.1%} 已达上限 {max_cluster_weight:.0%}，顺延下一候选",
                    }
                )
                continue
            target_val = min(target_val, room_val)
        qty = int(target_val // (price * lot)) * lot if price > 0 else 0
        while qty >= lot:
            amount = round(price * qty, 2)
            fee = trade_fee(amount, "buy", cfg)
            if amount + fee <= budget + 1e-6:
                break
            qty -= lot
        if qty < lot:
            events.append({"code": code, "name": cand.get("name"), "kind": "买入跳过", "detail": "可用资金不足一手"})
            continue
        amount = round(price * qty, 2)
        fee = trade_fee(amount, "buy", cfg)
        total = round(amount + fee, 2)
        avg_cost = total / qty
        mark = q["close"] if (q["close"] is not None and q["close"] > 0) else float(px)
        cash -= total
        budget -= total
        slots -= 1
        conn.execute(
            "INSERT INTO positions (code, name, qty, avg_cost, last_price, last_price_date, opened_date, cluster_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (code, cand.get("name"), qty, avg_cost, mark, as_of, as_of, clusters.get(code)),
        )
        conn.execute(
            "INSERT INTO trades (date, code, name, side, qty, price, amount, fee, reason, ref_price, signal_close, basis) "
            "VALUES (?, ?, ?, 'buy', ?, ?, ?, ?, ?, ?, ?, ?)",
            (as_of, code, cand.get("name"), qty, price, amount, fee,
             f"入选排名 {rank.get(code)}，得分 {cand.get('score')}",
             round(float(px), 4), sig_close.get(code), price_basis),
        )
        conn.execute(
            "INSERT INTO lots (code, buy_date, qty, remaining, cost_price, trade_id, synthetic) VALUES (?, ?, ?, ?, ?, ?, 0)",
            (code, as_of, qty, qty, avg_cost, conn.execute("SELECT last_insert_rowid()").fetchone()[0]),
        )
        positions[code] = {
            "code": code,
            "name": cand.get("name"),
            "qty": qty,
            "avg_cost": avg_cost,
            "last_price": mark,
            "last_price_date": as_of,
            "cluster_id": clusters.get(code),
        }
        weights_now[code] = (amount / equity) if equity > 0 else 0.0
        buys.append({"code": code, "name": cand.get("name"), "qty": qty, "price": price, "amount": amount, "fee": fee, "rank": rank.get(code)})

    # 4) 记 NAV 与事件
    for ev in events:
        conn.execute(
            "INSERT INTO events (date, code, name, kind, detail) VALUES (?, ?, ?, ?, ?)",
            (as_of, ev["code"], ev["name"], ev["kind"], ev["detail"]),
        )
    market_value = sum(p["qty"] * float(p["last_price"]) for p in positions.values())
    cash = round(cash, 2)
    equity = round(cash + market_value, 2)
    nav = equity / initial if initial > 0 else 1.0
    pos_weights = (
        {c: (float(p["qty"]) * float(p["last_price"] or p["avg_cost"]) / equity) for c, p in positions.items()}
        if equity > 0
        else {}
    )
    risk = constraints.risk_summary(pos_weights, clusters)
    conn.execute("UPDATE account SET cash = ? WHERE id = 1", (cash,))
    conn.execute(
        "INSERT INTO nav (date, equity, cash, market_value, nav, positions_count, benchmark, signal_date, price_basis, xd_codes) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            as_of,
            round(equity, 2),
            round(cash, 2),
            round(market_value, 2),
            round(nav, 6),
            len(positions),
            json.dumps(dict(bench_closes or {}), ensure_ascii=False),
            sig,
            price_basis,
            json.dumps(xd_codes, ensure_ascii=False),
        ),
    )
    conn.commit()
    return {
        "date": as_of,
        "signal_date": sig,
        "price_basis": price_basis,
        "equity": round(equity, 2),
        "cash": round(cash, 2),
        "market_value": round(market_value, 2),
        "nav": round(nav, 6),
        "positions": len(positions),
        "buys": buys,
        "sells": sells,
        "events": events,
        "xd_codes": xd_codes,
        "clusters": clusters,
        "risk": risk,
    }


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------
def _pct(x: float | None) -> str:
    return "—" if x is None else f"{x * 100:+.2f}%"


def _basis_text(pb: str | None) -> str:
    return _BASIS_LABEL.get(str(pb) if pb else "close_same_day", str(pb))


def _basis_short(pb: str | None) -> str:
    return {"open": "开盘", "same_close": "同收盘(乐观)", "close_same_day": "同收盘(旧)"}.get(str(pb or ""), "—")


def render_report(conn: sqlite3.Connection, cfg: Mapping[str, Any]) -> str:
    """生成 Markdown 账本报告（账户概览、净值、持仓、调仓、事件、口径）。"""
    acct = conn.execute("SELECT * FROM account WHERE id = 1").fetchone()
    if not acct:
        raise PaperError("账本尚未初始化，请先执行 paper init")
    navs = conn.execute("SELECT * FROM nav ORDER BY date").fetchall()
    if not navs:
        raise PaperError("账本还没有净值记录，请先执行 paper rebalance --date YYYY-MM-DD")
    first, last = navs[0], navs[-1]
    initial = float(acct["initial_capital"])
    total_ret = float(last["nav"]) - 1.0
    basis = last["price_basis"] or "close_same_day"
    last_sig = last["signal_date"] or last["date"]
    try:
        xd_now = json.loads(last["xd_codes"] or "[]")
    except (TypeError, ValueError):
        xd_now = []

    # 基准区间收益
    bench_first = json.loads(first["benchmark"] or "{}")
    bench_last = json.loads(last["benchmark"] or "{}")
    bench_lines = []
    for name in bench_first:
        c0, c1 = bench_first.get(name), bench_last.get(name)
        if c0 and c1:
            bench_lines.append((name, c1 / c0 - 1.0, total_ret - (c1 / c0 - 1.0)))

    # 当前持仓（风险摘要与「簇号 / 簇内权重」列要用）
    pos = conn.execute("SELECT * FROM positions ORDER BY code").fetchall()
    equity_now = float(last["equity"]) or 1.0
    clusters_now = {str(p["code"]): p["cluster_id"] for p in pos if p["cluster_id"] is not None}
    pos_weights = {
        str(p["code"]): float(p["qty"]) * float(p["last_price"] or p["avg_cost"]) / equity_now for p in pos
    }
    risk = constraints.risk_summary(pos_weights, clusters_now) if pos else None
    cluster_totals: dict[Any, float] = {}
    for code, w in pos_weights.items():
        cid = clusters_now.get(code)
        if cid is not None:
            cluster_totals[cid] = cluster_totals.get(cid, 0.0) + w

    lines: list[str] = []
    a = lines.append
    a(f"# 模拟账本 · {last['date']}")
    a("")
    a(f"生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}　|　建仓日：{acct['opened_date']}　|　调仓次数：{len(navs)}")
    a("")
    if basis == "same_close":
        a(f"> **口径提示（乐观假设）**：本期信号取自 {last_sig} 收盘快照，并假设按同日收盘价成交；"
          "但快照在收盘后才可算，实盘只能次日开盘成交。该口径仅用于库里没有更早快照时的降级，"
          "下期起应改用「上一交易日快照 → 调仓日开盘」口径。")
        a("")
    a("## 一、账户概览")
    a("")
    a("| 指标 | 数值 |")
    a("| --- | ---: |")
    a(f"| 初始资金 | {initial:,.0f} |")
    a(f"| 总资产 | {float(last['equity']):,.0f} |")
    a(f"| 现金 | {float(last['cash']):,.0f} |")
    a(f"| 持仓市值 | {float(last['market_value']):,.0f} |")
    a(f"| 累计收益率 | {_pct(total_ret)} |")
    for name, bret, excess in bench_lines:
        a(f"| {name} 区间 | {_pct(bret)}（超额 {_pct(excess)}） |")
    a(f"| 持仓数 | {int(last['positions_count'])} / {int(cfg.get('max_positions', 15))} |")
    a(f"| 成交口径 | {_basis_text(basis)}（信号日 {last_sig}） |")
    if risk and risk.get("hhi"):
        cl_txt = (
            f" · 最大单簇 {risk['max_cluster_weight']:.1%}" if risk.get("max_cluster_weight") is not None else ""
        )
        a(
            f"| 风险摘要 | HHI {risk['hhi']:.3f} · 有效持仓 {risk['effective_n']:.1f} 只 · "
            f"最大单只 {risk['top_weight']:.1%}{cl_txt} |"
        )
    if xd_now:
        a(f"| 本期除权调整 | {', '.join(xd_now)} |")
    a("")

    # 净值曲线简表（全部调仓日）
    a("## 二、净值序列")
    a("")
    a("| 日期 | 总资产 | 净值 | 持仓数 | 口径 | 除权调整 |")
    a("| --- | ---: | ---: | ---: | --- | --- |")
    for n in navs:
        try:
            xds = json.loads(n["xd_codes"] or "[]")
        except (TypeError, ValueError):
            xds = []
        a(f"| {n['date']} | {float(n['equity']):,.0f} | {float(n['nav']):.4f} | {n['positions_count']} | "
          f"{_basis_short(n['price_basis'])} | {', '.join(xds) or '—'} |")
    a("")

    a("## 三、当前持仓")
    a("")
    if not pos:
        a("（空仓）")
    else:
        a("| 代码 | 名称 | 数量 | 成本价 | 最新价 | 市值 | 权重 | 簇号 | 簇内权重 | 浮动盈亏 | 建仓日 |")
        a("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |")
        mv_total = float(last["market_value"]) or 1.0
        for p in sorted(pos, key=lambda r: -float(r["qty"]) * float(r["last_price"] or r["avg_cost"])):
            mv = float(p["qty"]) * float(p["last_price"] or p["avg_cost"])
            pnl = (float(p["last_price"] or p["avg_cost"]) / float(p["avg_cost"]) - 1.0)
            cid = p["cluster_id"]
            cl_w = f"{cluster_totals[cid] * 100:.1f}%" if cid in cluster_totals else "—"
            a(
                f"| {p['code']} | {p['name']} | {p['qty']} | {float(p['avg_cost']):.3f} | "
                f"{float(p['last_price'] or p['avg_cost']):.2f} | {mv:,.0f} | {mv / mv_total * 100:.1f}% | "
                f"{cid if cid is not None else '—'} | {cl_w} | {pnl * 100:+.2f}% | {p['opened_date'] or '—'} |"
            )
    a("")

    a(f"## 四、最近一期调仓（{last['date']}，信号日 {last_sig}）")
    a("")
    tr = conn.execute("SELECT * FROM trades WHERE date = ? ORDER BY id", (last["date"],)).fetchall()
    if not tr:
        a("（本期无成交）")
    else:
        a("| 方向 | 代码 | 名称 | 数量 | 成交价 | 金额 | 费用 | 原因 |")
        a("| --- | --- | --- | ---: | ---: | ---: | ---: | --- |")
        for t in tr:
            side = "买入" if t["side"] == "buy" else "卖出"
            a(f"| {side} | {t['code']} | {t['name']} | {t['qty']} | {t['price']:.2f} | {t['amount']:,.0f} | {t['fee']:.2f} | {t['reason']} |")
    a("")

    ev = conn.execute("SELECT * FROM events WHERE date = ? ORDER BY id", (last["date"],)).fetchall()
    if ev:
        a("## 五、未成交、除权与风控事件")
        a("")
        a("| 类型 | 代码 | 名称 | 说明 |")
        a("| --- | --- | --- | --- |")
        for e in ev:
            a(f"| {e['kind']} | {e['code']} | {e['name']} | {e['detail']} |")
        a("")

    a("## 口径说明")
    a("")
    if basis == "open":
        a(f"- 成交口径：信号取自上一交易日 {last_sig} 的收盘快照排名，按调仓日 {last['date']} 的**开盘价**成交"
          "（买入 × (1 + 滑点)，卖出 × (1 − 滑点)），持仓按当日收盘价盯市。")
    elif basis == "same_close":
        a(f"- 成交口径：**同收盘（乐观假设）**——信号取自 {last_sig} 收盘快照并假设按同日收盘价成交；"
          "实盘要等次日开盘才能执行，该口径系统性偏乐观，仅用于没有更早快照的首期。")
    else:
        a("- 成交口径：同收盘（旧口径）——信号日收盘价成交，属乐观假设。")
    a("- 费用：佣金万 2.5（最低 5 元，双边）+ 过户费十万分之一（双边）+ 印花税万 5（仅卖出）。")
    a(f"- 缓冲带：新开仓只看排名 ≤ {int(cfg.get('enter_rank', 20))}，持仓跌出 {int(cfg.get('exit_rank', 50))} 才卖；排雷剔除或命中风险公告直接清仓。")
    a("- 涨跌停：前收 × (1 ± 限幅) 按 Decimal 四舍五入到分（主板 10%、创业板/科创板 20%、北交所 30%、主板 ST 5%）；"
      "成交价 ≥ 涨停价不能买、≤ 跌停价不能卖；停牌（无行情/成交额 0）不能交易。")
    a("- T+1：买入记入 lots 批次表（含买入日），卖出只扣 `buy_date < 调仓日` 的批次；"
      "可卖不足时只卖可卖部分并记「部分卖出（T+1）」事件，当日买入批次当日不可卖。")
    a("- 除权除息：按复权因子（前复权收益 ÷ 原始价收益）同比例放大股数并下调均价，净值不因除权跳低；"
      "现金分红视同按除权价再投资（近似口径），明细见事件表与净值表「除权调整」列。")
    a("- 单票权重上限与最大持仓数见 config/paper.json；新开仓按等权目标下单，已有持仓不主动加仓。")
    a(
        f"- 组合约束：近 {int(cfg.get('corr_window', 60))} 日收益 ρ ≥ {float(cfg.get('corr_threshold', 0.7)):.1f} 单链聚类，"
        f"同簇合计权重上限 {float(cfg.get('max_cluster_weight', 0.25)):.0%}；买入超限时顺延簇外候选（不强制平仓），"
        "风险摘要的 HHI = Σw²、有效持仓 = 1/HHI（按持仓市值占总资产计）。"
    )
    a("- **本账本仅用于验证规则稳定性，不是回测引擎，不构成投资建议。**")
    a("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 成交质量（A3）：滑点 / 隔夜跳空 / 费用，按日汇总
# ---------------------------------------------------------------------------
def _weighted(values: Sequence[tuple[float, float]]) -> float | None:
    """按权重加权平均：[(值, 权重)]，权重全 0/空返回 None。"""
    tw = sum(w for _, w in values if w > 0)
    if tw <= 0:
        return None
    return sum(v * w for v, w in values if w > 0) / tw


def fill_quality(conn: sqlite3.Connection) -> dict[str, Any]:
    """成交质量汇总：滑点（成交价 vs 滑点前参考价）、隔夜跳空（信号日收盘 → 参考价）与费用。

    三个成本口径（都按「成本为正」归一，方向已按买/卖翻转）：
    - 滑点 bps = (成交价 / 参考价 − 1) × 方向 × 10000：买入价更高为正、卖出价更低为正；
    - 隔夜跳空 bps = (参考价 / 信号日收盘 − 1) × 方向 × 10000：衡量「信号日收盘后才拿到信号、
      次日开盘才能成交」这段跳空是成本还是收益（同一收盘口径下无意义，会跳过）；
    - 费用 bps = 费用 / 成交额 × 10000。
    老账本的成交没有 ref_price / signal_close（列为 NULL）→ 只计入费用，滑点/跳空统计里跳过。

    Returns:
        {"as_of", "trades", "dated", "gapped", "buy_count", "sell_count", "notional", "fees",
         "fee_bps", "slip_bps", "slip_cost", "gap_bps", "gap_cost", "friction_total",
         "by_date": [{date, trades, buys, sells, notional, fees, fee_bps, slip_bps, slip_cost,
                      gap_bps, gap_cost}]}
    """
    rows = conn.execute("SELECT * FROM trades ORDER BY date, id").fetchall()
    by_date: dict[str, list[Any]] = {}

    tot_notional = 0.0
    tot_fees = 0.0
    tot_slip_cost = 0.0
    tot_gap_cost = 0.0
    slip_pairs: list[tuple[float, float]] = []
    gap_pairs: list[tuple[float, float]] = []
    n_dated = 0
    n_gapped = 0
    n_buy = 0
    n_sell = 0

    def _f(v: Any) -> float | None:
        try:
            x = float(v)
        except (TypeError, ValueError):
            return None
        return x if math.isfinite(x) else None

    for r in rows:
        side = str(r["side"] or "")
        sign = 1.0 if side == "buy" else -1.0
        qty = _f(r["qty"]) or 0.0
        price = _f(r["price"])
        amount = _f(r["amount"]) or 0.0
        fee = _f(r["fee"]) or 0.0
        ref = _f(r["ref_price"]) if "ref_price" in r.keys() else None
        sig = _f(r["signal_close"]) if "signal_close" in r.keys() else None
        basis = str(r["basis"] or "") if "basis" in r.keys() else ""
        d = str(r["date"])

        tot_notional += amount
        tot_fees += fee
        if side == "buy":
            n_buy += 1
        else:
            n_sell += 1
        g = by_date.setdefault(d, [0, 0, 0, 0.0, 0.0, [], [], 0.0, 0.0, 0, 0])
        # [trades, buys, sells, notional, fees, slip_pairs, gap_pairs, slip_cost, gap_cost, dated, gapped]
        g[0] += 1
        if side == "buy":
            g[1] += 1
        else:
            g[2] += 1
        g[3] += amount
        g[4] += fee

        if price and ref and ref > 0 and price > 0:
            slip = (price / ref - 1.0) * sign * 10000.0
            cost = (price - ref) * qty * sign
            slip_pairs.append((slip, amount))
            g[5].append((slip, amount))
            tot_slip_cost += cost
            g[7] += cost
            n_dated += 1
            g[9] += 1
        if price and ref and ref > 0 and sig and sig > 0 and basis == "open":
            gap = (ref / sig - 1.0) * sign * 10000.0
            cost = (ref - sig) * qty * sign
            gap_pairs.append((gap, amount))
            g[6].append((gap, amount))
            tot_gap_cost += cost
            g[8] += cost
            n_gapped += 1
            g[10] += 1

    dates_out: list[dict[str, Any]] = []
    for d in sorted(by_date):
        g = by_date[d]
        d_slip = _weighted(g[5])
        d_gap = _weighted(g[6])
        dates_out.append(
            {
                "date": d,
                "trades": g[0],
                "buys": g[1],
                "sells": g[2],
                "notional": round(g[3], 2),
                "fees": round(g[4], 2),
                "fee_bps": round(g[4] / g[3] * 10000.0, 2) if g[3] > 0 else None,
                "slip_bps": None if d_slip is None else round(d_slip, 2),
                "slip_cost": round(g[7], 2),
                "gap_bps": None if d_gap is None else round(d_gap, 2),
                "gap_cost": round(g[8], 2),
                "dated": g[9],
                "gapped": g[10],
            }
        )
    slip_all = _weighted(slip_pairs)
    gap_all = _weighted(gap_pairs)
    return {
        "as_of": dates_out[-1]["date"] if dates_out else None,
        "trades": len(rows),
        "dated": n_dated,
        "gapped": n_gapped,
        "buy_count": n_buy,
        "sell_count": n_sell,
        "notional": round(tot_notional, 2),
        "fees": round(tot_fees, 2),
        "fee_bps": round(tot_fees / tot_notional * 10000.0, 2) if tot_notional > 0 else None,
        "slip_bps": None if slip_all is None else round(slip_all, 2),
        "slip_cost": round(tot_slip_cost, 2),
        "gap_bps": None if gap_all is None else round(gap_all, 2),
        "gap_cost": round(tot_gap_cost, 2),
        "friction_total": round(tot_fees + tot_slip_cost + tot_gap_cost, 2),
        "by_date": dates_out,
    }


def _bps(x: float | None) -> str:
    return "—" if x is None else f"{x:+.2f} bp"


def render_fill_quality(payload: Mapping[str, Any], generated_at: str | None = None) -> str:
    """渲染成交质量 Markdown 小报告（总览 + 按日汇总 + 口径/缺口）。"""
    lines: list[str] = []
    a = lines.append
    a(f"# 成交质量 · {payload.get('as_of') or '（暂无成交）'}")
    a("")
    a(f"生成时间：{generated_at or datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    a("")
    if not payload.get("trades"):
        a("> 账本里还没有成交记录；先执行 `paper rebalance`。")
        a("")
        return "\n".join(lines)
    n = int(payload["trades"])
    a("## 一、总览")
    a("")
    a("| 指标 | 数值 |")
    a("| --- | ---: |")
    a(f"| 成交笔数 | {n}（买 {payload.get('buy_count', 0)} / 卖 {payload.get('sell_count', 0)}） |")
    a(f"| 成交额 | {float(payload.get('notional') or 0):,.0f} |")
    a(f"| 交易费用 | {float(payload.get('fees') or 0):,.2f}（{_bps(payload.get('fee_bps'))}） |")
    a(f"| 滑点成本（成交价 vs 参考价） | {_bps(payload.get('slip_bps'))} · {float(payload.get('slip_cost') or 0):,.2f}（{payload.get('dated', 0)}/{n} 笔可算） |")
    a(f"| 隔夜跳空成本（信号日收盘 → 参考价） | {_bps(payload.get('gap_bps'))} · {float(payload.get('gap_cost') or 0):,.2f}（{payload.get('gapped', 0)}/{n} 笔可算） |")
    a(f"| 合计摩擦（费用 + 滑点 + 跳空） | {float(payload.get('friction_total') or 0):,.2f} |")
    a("")
    a("## 二、按日汇总")
    a("")
    a("| 日期 | 笔数（买/卖） | 成交额 | 费用 bps | 滑点 bps | 滑点成本 | 跳空 bps | 跳空成本 |")
    a("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for row in payload.get("by_date") or []:
        fee_bps = "—" if row.get("fee_bps") is None else f"{row['fee_bps']:.2f}"
        a(
            f"| {row['date']} | {row['trades']}（{row['buys']}/{row['sells']}） | {row['notional']:,.0f} | "
            f"{fee_bps} | {_bps(row.get('slip_bps'))} | {row.get('slip_cost', 0.0):,.2f} | "
            f"{_bps(row.get('gap_bps'))} | {row.get('gap_cost', 0.0):,.2f} |"
        )
    a("")
    a("## 三、口径说明")
    a("")
    a("- 滑点 bps =（成交价 / 参考价 − 1）× 方向 × 10000，方向：买入 +1、卖出 −1，成本为正；"
      "参考价是滑点前的执行价（开盘口径 = 开盘价，同收盘口径 = 收盘价）。")
    a("- 隔夜跳空 bps =（参考价 / 信号日收盘 − 1）× 方向 × 10000：信号在信号日收盘后才有、"
      "次日开盘才能成交，这段跳空若正数则是成本。只在开盘口径且记录到信号日收盘价时统计；"
      "同收盘口径天然没有这段成本。")
    a("- 费用 bps = 费用 / 成交额 × 10000；合计摩擦 = 费用 + 滑点成本 + 隔夜跳空成本（元）。")
    missing = int(payload.get("trades", 0)) - int(payload.get("dated", 0))
    if missing > 0:
        a(f"- 数据缺口：{missing} 笔早期成交早于「成交质量」三列落库，只计入成交额与费用，未计入滑点/跳空统计。")
    a("- 本报告只看执行质量，不评价选股；**不构成投资建议**。")
    a("")
    return "\n".join(lines)
