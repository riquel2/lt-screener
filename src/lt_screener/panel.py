"""历史面板导入器（C1）：CNEquity 湖 → data/history_panel.sqlite。

定位与边界：
- **只服务研究检验**（`research --panel`），不进每日主链路。主链路保持纯 stdlib；
  本模块依赖 polars（读湖），仅在 cli 的 `panel` 子命令与 `research --panel`
  分支里 import——没有装 cnequity 环境时其余功能不受影响。
- 面板库的 `snapshot` 表与 store.py **完全同构**（snap_date/code/name/industry/
  listed_date/metrics JSON）→ research 重放直接复用 store.load_snapshot / list_dates，
  screen() 看到的行与每日主链路一模一样，规则单一路径（B1）不受破坏。
- `bar` / `bench` 存价格序列 → `research.forward_excess` 直接吃，
  历史前向超额不再依赖腾讯在线抓 K 线。

口径对齐（与每日快照库逐字段一致，防同字段双口径）：
- amount / market_cap 单位为**元**（湖 valuation_metrics 的 total_mv 本身是 CNY）；
- pe_ttm / pb / total_mv 用 valuation_metrics（逐日 PIT），亏损公司 0 值按缺失
  处理（湖的 value_rules 把 0 当占位）；
- 财务指标按 financial_statement_items 的 **announce_date（首次披露日）** PIT 对齐：
  快照日 d 只能看到 announce_date ≤ d 的最新报告期；
- close_to_ma250 = 当日价格 / 其 250 日均线（含当日；分子分母同一复权口径序列，
  比值与复权方向无关）；不足 250 个交易日（次新）→ None，走 trend 缺失分支；
- dividend_yield：湖无逐日 dps → 置 None；engine 的因子数据质量守卫（B2）会
  显式丢弃该因子并记录，不静默。

已知边界（写进 panel_meta 的 gaps，不静默）：
- ST 历史状态需要湖的 trading_status 回填（init 不含）；面板用当前名，
  name_contains 排除规则照常工作。
- 北交所股票与主链路一致全部入库，由 screen 的排除规则决定去留。
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

PANEL_SCHEMA = """
CREATE TABLE IF NOT EXISTS panel_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS snapshot (
    snap_date   TEXT NOT NULL,
    code        TEXT NOT NULL,
    name        TEXT,
    industry    TEXT,
    listed_date TEXT,
    metrics     TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (snap_date, code)
);
CREATE INDEX IF NOT EXISTS idx_panel_snapshot_date ON snapshot(snap_date);
CREATE TABLE IF NOT EXISTS bar (
    code  TEXT NOT NULL,
    date  TEXT NOT NULL,
    open  REAL,
    close REAL,
    PRIMARY KEY (code, date)
);
CREATE TABLE IF NOT EXISTS bench (
    date  TEXT NOT NULL,
    open  REAL,
    close REAL,
    PRIMARY KEY (date)
);
"""

DEFAULT_BENCH = "000300.SH"   # 沪深 300
DEFAULT_SNAP_FREQ = "month"   # 每月最后一个交易日（36 期够 DSR/PBO ≥32 与 ≥2 年门槛）

# 与每日快照库 metrics 同名的字段清单（assemble_rows 口径）。湖没有对应数据的
# 字段置 None（下游守卫/排除规则显式处理，不造数）。
METRIC_FIELDS = (
    "close", "prev_close", "open", "pct", "amount", "trade_status",
    "market_cap", "turnover_rate", "vol_ratio", "pe_ttm", "pb",
    "roe", "gross_margin", "net_margin", "revenue_yoy", "profit_yoy",
    "ocf_to_netprofit", "debt_ratio", "dividend_yield",
    "data_source", "close_to_ma250",
)

# 湖数据集 → 面板所需列（build 时校验；湖版本变化 → 明确报错而非静默错数）。
# 注：湖的 valuation_metrics 没有 turnover_rate 列（2027-01 实测 DESCRIBE），
# 面板 turnover_rate 恒为 None，由 engine 的因子守卫显式处理。
LAKE_DAILY_COLS = ("symbol", "trade_date", "open", "close", "amount")
LAKE_INSTRUMENT_COLS = ("symbol", "name", "exchange", "asset_type", "list_date", "delist_date")
LAKE_VALUATION_COLS = ("symbol", "trade_date", "pe_ttm", "pb", "total_mv")
LAKE_FINANCIAL_COLS = (
    "symbol", "report_period", "statement_type", "item_code", "item_value",
    "announce_date", "consolidation", "vintage_kind",
)

# 财务四维指标 → 湖 item 命名的候选映射（真实列名落盘后以 DESCRIBE 为准）。
FIN_METRICS = ("roe", "gross_margin", "net_margin", "revenue_yoy", "profit_yoy", "ocf_to_netprofit", "debt_ratio")


class PanelError(Exception):
    """面板构建错误。"""


# ---------------------------------------------------------------------------
# 面板库（纯 stdlib 读写，与 store.py 同构）
# ---------------------------------------------------------------------------

def connect_panel(db_path: str | Path) -> sqlite3.Connection:
    """打开（并初始化）历史面板库。"""
    p = Path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row
    conn.executescript(PANEL_SCHEMA)
    return conn


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO panel_meta (key, value) VALUES (?, ?)", (key, value)
    )


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM panel_meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row["value"])


def load_bars(conn: sqlite3.Connection, codes: Sequence[str] | None = None) -> dict[str, list[dict[str, Any]]]:
    """读面板 bar 表 → research.forward_excess 的 bars_by_code 结构（升序）。

    Args:
        codes: 只取这些代码；None 取全部（面板可能百万行，传 codes 更省内存）。
    """
    want = {str(c) for c in codes} if codes else None
    out: dict[str, list[dict[str, Any]]] = {}
    cur = conn.execute("SELECT code, date, open, close FROM bar ORDER BY code, date")
    for row in cur.fetchall():
        code = str(row["code"])
        if want is not None and code not in want:
            continue
        out.setdefault(code, []).append(
            {"date": str(row["date"]), "open": row["open"], "close": row["close"]}
        )
    return out


def load_bench(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """读面板基准表（升序）。"""
    cur = conn.execute("SELECT date, open, close FROM bench ORDER BY date")
    return [
        {"date": str(r["date"]), "open": r["open"], "close": r["close"]}
        for r in cur.fetchall()
    ]


def pick_snapshot_dates(trade_days: Sequence[str], freq: str = DEFAULT_SNAP_FREQ) -> list[str]:
    """从升序交易日列表挑快照日：每月最后一个交易日。

    Args:
        trade_days: 'YYYY-MM-DD' 升序。
        freq: 仅支持 'month'（月度截面 36 期刚好过 DSR≥32、子区间≥2 年门槛；
              且相距 20+ 交易日，horizon≤20 时 n_eff≈n 不需重叠修正）。
    """
    if freq != "month":
        raise PanelError(f"panel: 不支持的快照频率 {freq!r}（当前只支持 month）")
    by_month: dict[str, str] = {}
    for d in trade_days:
        by_month[d[:7]] = d  # 字典序 → 同月最后一个自动覆盖
    return [by_month[k] for k in sorted(by_month)]


# ---------------------------------------------------------------------------
# 湖读取（需要 polars；主链路不 import 本模块）
# ---------------------------------------------------------------------------

def _require_polars() -> Any:
    try:
        import polars  # noqa: F401
    except ImportError as exc:
        raise PanelError(
            "读历史湖需要 cnequity 环境（pip install cnequity）；"
            "lt-screener 主链路保持纯 stdlib，不携带该依赖。"
        ) from exc
    import polars as pl
    return pl


def _lake_parquet_glob(lake_root: str | Path, dataset: str) -> str:
    base = Path(lake_root) / "lake" / "data" / "main" / dataset
    if not base.exists():
        raise PanelError(f"panel: 湖里还没有 {dataset}（data_root={lake_root}）")
    return str(base / "**" / "*.parquet")


def _read_lake(lake_root: str | Path, dataset: str, columns: Sequence[str] | None = None) -> Any:
    """读湖数据集 parquet → polars DataFrame（只取所需列，缺列报错）。"""
    pl = _require_polars()
    df = pl.read_parquet(_lake_parquet_glob(lake_root, dataset))
    if columns:
        missing = [c for c in columns if c not in df.columns]
        if missing:
            raise PanelError(f"panel: {dataset} 缺少预期的列 {missing}（湖版本变化？需同步面板映射）")
        df = df.select(list(columns))
    return df


def build(
    lake_root: str | Path,
    out_db: str | Path,
    freq: str = DEFAULT_SNAP_FREQ,
    bench_symbol: str = DEFAULT_BENCH,
) -> dict[str, Any]:
    """把 CNEquity 湖构建成研究面板库。

    流程：instruments（全市场含退市）→ daily_bars + adj_factors →
    逐快照日组装 screen() 输入行（估值/财务 PIT/行业/年线比率）→
    写 snapshot + bar + bench。

    Returns:
        构建摘要（快照日数、行数、覆盖窗口、gap 清单）。
    """
    pl = _require_polars()
    t0 = time.time()
    updated_at = time.strftime("%Y-%m-%dT%H:%M:%S")
    gaps: list[str] = []

    # 1. 全市场代码（含窗口内退市股——防幸存者偏差的核心）
    inst = _read_lake(lake_root, "instruments", LAKE_INSTRUMENT_COLS)
    codes_info: dict[str, dict[str, Any]] = {}
    for row in inst.iter_rows(named=True):
        codes_info[str(row["symbol"])] = {
            "name": row["name"],
            "list_date": None if row["list_date"] is None else str(row["list_date"]),
            "delist_date": None if row["delist_date"] is None else str(row["delist_date"]),
        }
    codes = sorted(codes_info)

    # 2. 日线 + 复权因子（按 symbol 预分区，避免逐快照日全表扫）
    daily = _read_lake(lake_root, "daily_bars", LAKE_DAILY_COLS)
    daily = daily.filter(pl.col("symbol").is_in(codes)).sort(["symbol", "trade_date"])
    adj = _read_lake(lake_root, "adj_factors")
    adj_col = _adj_columns(adj)
    daily_by_code = _partition_by_symbol(daily)
    adj_by_code = _partition_by_symbol(adj)
    trade_days = [str(d) for d in daily["trade_date"].unique().sort().to_list()]

    # 3. 快照日（每月最后一个交易日）
    snaps = pick_snapshot_dates(trade_days, freq)
    if not snaps:
        raise PanelError("panel: 湖里没有可用交易日")

    # 4. 估值/财务/行业一次性预加载（表缺失或列形不符 → 记 gap、置 None）
    val_idx = _preload_valuation(lake_root, gaps)
    fin_idx = _preload_financials(lake_root, snaps, gaps)
    ind_idx = _preload_industry(lake_root, gaps)

    conn = connect_panel(out_db)
    try:
        set_meta(conn, "lake_root", str(lake_root))
        set_meta(conn, "freq", freq)
        set_meta(conn, "bench", bench_symbol)
        set_meta(conn, "coverage_start", trade_days[0])
        set_meta(conn, "coverage_end", trade_days[-1])
        set_meta(conn, "built_at", updated_at)
        for i, g in enumerate(gaps):
            set_meta(conn, f"gap_{i}", g)

        # 5. 逐快照日组装行
        n_rows_total = 0
        for si, d in enumerate(snaps, 1):
            rows = _assemble_day(
                d, codes_info, daily_by_code, adj_by_code, adj_col,
                trade_days, val_idx, fin_idx, ind_idx,
            )
            payload = [
                (
                    d,
                    str(r["code"]),
                    r.get("name"),
                    r.get("industry"),
                    r.get("listed_date"),
                    json.dumps(r.get("metrics") or {}, ensure_ascii=False),
                    updated_at,
                )
                for r in rows
            ]
            with conn:
                conn.execute("DELETE FROM snapshot WHERE snap_date = ?", (d,))
                conn.executemany(
                    "INSERT OR REPLACE INTO snapshot "
                    "(snap_date, code, name, industry, listed_date, metrics, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    payload,
                )
            n_rows_total += len(payload)
            print(f"[panel] {si}/{len(snaps)} {d}: {len(payload)} 行 · 累计 {n_rows_total}", flush=True)

        # 6. 价格序列（bar/bench）——research.forward_excess 的输入
        _write_bars(conn, daily_by_code, adj_by_code, adj_col)
        _write_bench(conn, lake_root, bench_symbol, gaps)
        conn.commit()
    finally:
        conn.close()

    return {
        "out_db": str(out_db),
        "snapshots": len(snaps),
        "rows": n_rows_total,
        "codes": len(codes),
        "trade_days": len(trade_days),
        "coverage": [trade_days[0], trade_days[-1]],
        "gaps": gaps,
        "elapsed_s": round(time.time() - t0, 1),
    }


def _adj_columns(adj: Any) -> str:
    """探测 adj_factors 的因子列名（不同版本可能是 factor/adj_factor/...）。"""
    for cand in ("factor", "adj_factor", "adjust_factor", "cum_factor", "adjfactor"):
        if cand in adj.columns:
            return cand
    raise PanelError(f"panel: adj_factors 无可识别的因子列（实际列 {list(adj.columns)}）")


def _partition_by_symbol(df: Any) -> dict[str, Any]:
    """按 symbol 切成 {symbol: sub_df}（子帧已按 trade_date 升序）。

    polars 的 partition_by(as_dict=True) 键可能是标量或单元素元组（版本相关），
    统一归一成 str。
    """
    parts = df.partition_by("symbol", as_dict=True)
    out: dict[str, Any] = {}
    for k, v in parts.items():
        key = k[0] if isinstance(k, tuple) else k
        out[str(key)] = v.sort("trade_date")
    return out


def _pdate(d: str) -> Any:
    """'YYYY-MM-DD' → polars literal Date（过滤用）。"""
    pl = _require_polars()
    return pl.lit(d).str.to_date()


def _f(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None


def _zero_to_none(v: Any) -> float | None:
    """湖的 value_rules：亏损/缺失用 0 占位 → 面板统一转 None（防排除规则误伤）。"""
    f = _f(v)
    return None if (f is None or f == 0) else f


# ---------------------------------------------------------------------------
# 估值/财务/行业预加载（PIT 内存索引）
# ---------------------------------------------------------------------------

def _preload_valuation(lake_root: str | Path, gaps: list[str]) -> dict[str, dict[str, dict[str, float | None]]]:
    """valuation_metrics → {date: {symbol: {pe_ttm, pb, total_mv, turnover_rate}}}。

    湖无 turnover_rate 列 → 面板恒 None（显式 gap，不静默）。
    """
    pl = _require_polars()
    try:
        df = _read_lake(lake_root, "valuation_metrics", LAKE_VALUATION_COLS)
    except PanelError as exc:
        gaps.append(f"valuation_metrics: {exc}")
        return {}
    gaps.append("turnover_rate: 湖 valuation_metrics 无该列 → 面板恒 None（因子守卫处理）")
    idx: dict[str, dict[str, dict[str, float | None]]] = {}
    for r in df.iter_rows(named=True):
        d = str(r["trade_date"])
        sym = str(r["symbol"])
        idx.setdefault(d, {})[sym] = {
            "pe_ttm": _zero_to_none(r.get("pe_ttm")),
            "pb": _zero_to_none(r.get("pb")),
            "total_mv": _zero_to_none(r.get("total_mv")),
            "turnover_rate": _zero_to_none(r.get("turnover_rate")),
        }
    return idx


def _preload_financials(
    lake_root: str | Path, snaps: Sequence[str], gaps: list[str]
) -> dict[str, dict[str, dict[str, float | None]]]:
    """financial_statement_items → {快照日: {symbol: {指标: 值}}}（announce_date PIT）。

    对齐规则：快照日 d 取该股 announce_date ≤ d 中 report_date 最新的一条
    报告期（同报告期多版本时取 announce_date 最新——重述以最新口径为准）。
    只对快照日求值（面板索引不需要逐日）。
    """
    pl = _require_polars()
    try:
        df = _read_lake(lake_root, "financial_statement_items", LAKE_FINANCIAL_COLS)
    except PanelError as exc:
        gaps.append(f"financial_statement_items: {exc}")
        return {}
    if "announce_date" not in df.columns:
        gaps.append(f"financial_statement_items: 无 announce_date 列（实际 {list(df.columns)}），财务因子置 None")
        return {}
    mapper, item_col, value_col = _fin_item_mapper(df)
    if not mapper:
        gaps.append(f"financial_statement_items: 未识别到 {FIN_METRICS} 对应的 item，财务因子置 None")
        return {}
    missing_items = [m for m in FIN_METRICS if m not in mapper]
    if missing_items:
        gaps.append(
            "financial_statement_items: 湖缺指标 "
            + ",".join(missing_items)
            + " → 置 None（2027-01 实测 indicator 只有 roe/gross_margin/revenue_yoy/net_profit_yoy）"
        )
    # 只保留合并报表口径（湖 consolidation ∈ {consolidated, None}），减少重复行。
    if "consolidation" in df.columns:
        df = df.filter(pl.col("consolidation").is_null() | (pl.col("consolidation") == "consolidated"))
    if item_col:
        df = df.filter(pl.col(item_col).is_in(list(mapper.values())))
    facts = _normalize_financials(df, mapper, item_col, value_col)
    facts.sort(key=lambda t: (t[0], t[2], t[1]))  # symbol → report_date → announce_date
    per_symbol: dict[str, list[tuple[str, str, dict[str, float | None]]]] = {}
    for sym, announce, report, vals in facts:
        per_symbol.setdefault(sym, []).append((announce, report, vals))
    idx: dict[str, dict[str, dict[str, float | None]]] = {}
    for d in snaps:
        cur: dict[str, dict[str, float | None]] = {}
        for sym, evs in per_symbol.items():
            best_report: str | None = None
            best_announce: str | None = None
            best_vals: dict[str, float | None] | None = None
            for a, rep, vals in evs:  # evs 已按 (announce, report) 升序
                if a > d:
                    break
                if best_report is None or (rep, a) >= (best_report, best_announce or ""):
                    best_report, best_announce, best_vals = rep, a, vals
            if best_vals:
                cur[sym] = best_vals
        idx[d] = cur
    return idx


def _fin_item_mapper(df: Any) -> tuple[dict[str, str], str, str]:
    """探测财务 item 的命名形态 → ({面板指标名: item 码}, item 列名, value 列名)。

    宽格式（每指标一列）优先；长格式（item/value 行）次之。湖 2027-01 实测为
    长格式：statement_type='indicator' 的 item_code 有
    roe / gross_margin / revenue_yoy / net_profit_yoy（net_margin、
    ocf_to_netprofit、debt_ratio 湖里没有 → 对应面板指标置 None）。
    """
    cols = set(df.columns)
    wide = {m: m for m in FIN_METRICS if m in cols}
    if wide:
        return wide, "", ""
    item_col = next((c for c in ("item", "item_code") if c in cols), None)
    value_col = next((c for c in ("value", "item_value") if c in cols), None)
    if item_col and value_col:
        # 长格式：item 值里找指标名（含常见别名）
        aliases = {
            "roe": ("roe", "weighted_roe", "avg_roe"),
            "gross_margin": ("gross_margin", "gross_profit_margin", "xsmll"),
            "net_margin": ("net_margin", "net_profit_margin", "xsjll"),
            "revenue_yoy": ("revenue_yoy", "total_revenue_yoy", "yyzsrGDHBZC", "totalrevenue_yoy"),
            "profit_yoy": ("profit_yoy", "net_profit_yoy", "gsjlrGDHBZC", "parent_netprofit_yoy"),
            "ocf_to_netprofit": ("ocf_to_netprofit", "ocf_to_np", "经营活动产生的现金流量净额/净利润"),
            "debt_ratio": ("debt_ratio", "debt_asset_ratio", "zcfzl"),
        }
        items = set(str(x) for x in df[item_col].unique().to_list())
        mapper = {m: next((a for a in cands if a in items), None) for m, cands in aliases.items()}
        return {m: v for m, v in mapper.items() if v}, item_col, value_col
    return {}, "", ""


def _normalize_financials(df: Any, mapper: Mapping[str, str], item_col: str = "", value_col: str = "") -> list[tuple[str, str, str, dict[str, float | None]]]:
    """财务表 → [(symbol, announce_date, report_date, {指标: 值})]。

    宽格式（每指标一列）一行即一个 fact；长格式（item/value）同
    (symbol, announce, report) 的多行聚合成一个 fact。同 fact 重复行（湖的
    重叠回补产生同 revision 冗余行）首次写入为准，不覆盖。
    """
    cols = set(df.columns)
    report_col = next((c for c in ("report_date", "report_period", "period", "end_date") if c in cols), None)
    if item_col and value_col:
        agg: dict[tuple[str, str, str], dict[str, float | None]] = {}
        for r in df.iter_rows(named=True):
            item = str(r.get(item_col))
            m = next((k for k, col in mapper.items() if col == item), None)
            if m is None:
                continue
            key = (str(r.get("symbol")), str(r.get("announce_date")), str(r.get(report_col) if report_col else r.get("announce_date")))
            vals = agg.setdefault(key, {})
            if m not in vals or vals[m] is None:  # 首次为准（同值冗余行无害）
                vals[m] = _f(r.get(value_col))
        return [(s, a, rep, vals) for (s, a, rep), vals in agg.items()]
    out: list[tuple[str, str, str, dict[str, float | None]]] = []
    for r in df.iter_rows(named=True):
        vals = {m: _f(r.get(col)) for m, col in mapper.items()}
        out.append(
            (
                str(r.get("symbol")),
                str(r.get("announce_date")),
                str(r.get(report_col) if report_col else r.get("announce_date")),
                vals,
            )
        )
    return out


def _preload_industry(lake_root: str | Path, gaps: list[str]) -> dict[str, dict[str, str]]:
    """industry_members → {date: {symbol: industry}}（按 as_of_date 的月度 PIT 索引）。

    湖 2027-01 实测：classification_system 全为 'sw'，*name 列全为 null，只有代码。
    分组粒度选 **SW 二级码（l2_code）**——industry_name 是三级码（组太小，百分位
    退化为噪声），一级码太粗；与主链路的腾讯行业粒度相近。无法给中文名，记 gap。
    """
    pl = _require_polars()
    try:
        df = _read_lake(lake_root, "industry_members")
    except PanelError as exc:
        gaps.append(f"industry_members: {exc}")
        return {}
    sym_col = next((c for c in ("symbol", "code", "sec_code") if c in df.columns), None)
    ind_col = next(
        (c for c in ("industry", "l2_code", "industry_name", "name") if c in df.columns), None
    )
    if sym_col is None or ind_col is None:
        gaps.append(f"industry_members: 未识别 symbol/industry 列（实际 {list(df.columns)}），行业置 None")
        return {}
    # 湖只有代码没有行业名（l1/l2/l3_name 全 null）→ 面板 industry 是 SW 二级码。
    gaps.append(
        "industry: 湖行业名全 null → 面板 industry 为 SW 二级码（l2_code），按 as_of_date PIT"
    )
    date_col = next((c for c in ("as_of_date", "entry_date", "in_date", "start_date", "effective_date") if c in df.columns), None)
    exit_col = next((c for c in ("exit_date", "out_date", "end_date") if c in df.columns), None)
    members: list[tuple[str, str, str | None, str | None]] = []
    for r in df.iter_rows(named=True):
        members.append(
            (
                str(r[sym_col]),
                str(r[ind_col]),
                None if date_col is None or r[date_col] is None else str(r[date_col]),
                None if exit_col is None or r[exit_col] is None else str(r[exit_col]),
            )
        )
    dates = sorted({e for _, _, e, _ in members if e} | {x for _, _, _, x in members if x})
    idx: dict[str, dict[str, str]] = {}
    for d in dates:
        cur: dict[str, str] = {}
        for sym, ind, e, x in members:
            if (e is None or e <= d) and (x is None or x > d):
                cur[sym] = ind
        idx[d] = cur
    return idx


# ---------------------------------------------------------------------------
# 快照日组装
# ---------------------------------------------------------------------------

def _assemble_day(
    d: str,
    codes_info: Mapping[str, Mapping[str, Any]],
    daily_by_code: Mapping[str, Any],
    adj_by_code: Mapping[str, Any],
    adj_col: str,
    trade_days: Sequence[str],
    val_idx: Mapping[str, Mapping[str, Mapping[str, float | None]]],
    fin_idx: Mapping[str, Mapping[str, Mapping[str, float | None]]],
    ind_idx: Mapping[str, Mapping[str, str]],
) -> list[dict[str, Any]]:
    """组装快照日 d 的 screen() 输入行（与每日快照库同构）。"""
    pl = _require_polars()
    pd = _pdate(d)
    val_by_code = val_idx.get(d) or {}
    fin_by_code = fin_idx.get(d) or {}
    ind_by_code = _industry_at(ind_idx, d)
    rows: list[dict[str, Any]] = []
    for code, sub in daily_by_code.items():
        day_rows = sub.filter(pl.col("trade_date") == pd)
        if day_rows.height == 0:
            continue  # 当日无行情（停牌/未上市/已退市）→ 不进快照，与主链路一致
        bar = day_rows.row(0, named=True)
        info = codes_info[code]
        amount = _f(bar.get("amount"))
        ma_ratio = _ma250_ratio(sub, adj_by_code.get(code), adj_col, d)
        metrics: dict[str, Any] = {
            "data_source": "cnequity_panel",
            "close": _f(bar.get("close")),
            "prev_close": None,
            "open": _f(bar.get("open")),
            "pct": None,
            "amount": amount,
            "trade_status": "no_trade" if (amount is not None and amount <= 0) else "ok",
            "market_cap": None,
            "turnover_rate": None,
            "vol_ratio": None,
            "pe_ttm": None,
            "pb": None,
            "roe": None,
            "gross_margin": None,
            "net_margin": None,
            "revenue_yoy": None,
            "profit_yoy": None,
            "ocf_to_netprofit": None,
            "debt_ratio": None,
            "dividend_yield": None,
            "close_to_ma250": ma_ratio,
        }
        val = val_by_code.get(code) or {}
        metrics["pe_ttm"] = _zero_to_none(val.get("pe_ttm"))
        metrics["pb"] = _zero_to_none(val.get("pb"))
        metrics["market_cap"] = _zero_to_none(val.get("total_mv"))
        metrics["turnover_rate"] = _zero_to_none(val.get("turnover_rate"))
        fin = fin_by_code.get(code) or {}
        for k in FIN_METRICS:
            metrics[k] = fin.get(k)
        industry = ind_by_code.get(code)
        rows.append(
            {
                "code": code,
                "name": info.get("name"),
                "industry": industry,
                "listed_date": info.get("list_date"),
                "metrics": metrics,
            }
        )
    return rows


def _industry_at(ind_idx: Mapping[str, Mapping[str, str]], d: str) -> Mapping[str, str]:
    """取快照日 d 的行业映射：取「状态变更日 ≤ d 的最近一条」。"""
    if d in ind_idx:
        return ind_idx[d]
    best: Mapping[str, str] | None = None
    for k in sorted(ind_idx):
        if k <= d:
            best = ind_idx[k]
        else:
            break
    return best or {}


def _ma250_ratio(code_daily: Any, code_adj: Any | None, adj_col: str, d: str) -> float | None:
    """close_to_ma250 = 当日价格 / 其 250 日均线（含当日）。

    取该股 d 之前（含 d）250 个交易日，逐日 close × 该日复权因子得同一复权口径
    序列（分子分母同序列 → 比值与复权方向无关）。因子覆盖不全 → None（不造数）；
    不足 250 个交易日（次新）→ None（走 trend 缺失分支，与主链路「没取到 K 线」
    同一处理）。
    """
    if code_daily is None:
        return None
    pl = _require_polars()
    hist = code_daily.filter(pl.col("trade_date") <= _pdate(d))
    if hist.height < 250:
        return None
    window = hist.tail(250)
    dates = [str(x) for x in window["trade_date"].to_list()]
    f_by_date: dict[str, float] = {}
    if code_adj is not None:
        fdf = code_adj.filter(pl.col("trade_date").is_in(window["trade_date"]))
        f_by_date = {str(r["trade_date"]): _f(r[adj_col]) or 0.0 for r in fdf.iter_rows(named=True)}
    vals: list[float] = []
    for dt, r in zip(dates, window.iter_rows(named=True)):
        c = _f(r.get("close"))
        fa = f_by_date.get(dt)
        if c is None or not fa:
            return None
        vals.append(c * fa)
    ma = sum(vals) / len(vals)
    return None if not ma else vals[-1] / ma


# ---------------------------------------------------------------------------
# bar / bench 写入
# ---------------------------------------------------------------------------

def _write_bars(conn: sqlite3.Connection, daily_by_code: Mapping[str, Any], adj_by_code: Mapping[str, Any], adj_col: str) -> int:
    """写 bar 表：每只股票的全历史价格序列（open/close）。

    用同一复权口径序列（close × 因子 / open × 因子）——forward_excess 只用比值，
    口径内部一致即可；MA250 同口径。因子缺失的日不写（避免跳变污染窗口）。
    """
    pl = _require_polars()
    n = 0
    conn.execute("DELETE FROM bar")
    for code, sub in daily_by_code.items():
        fsub = adj_by_code.get(code)
        f_by_date: dict[str, float] = {}
        if fsub is not None:
            f_by_date = {str(r["trade_date"]): _f(r[adj_col]) or 0.0 for r in fsub.iter_rows(named=True)}
        payload = []
        for r in sub.iter_rows(named=True):
            dt = str(r["trade_date"])
            fa = f_by_date.get(dt)
            o = _f(r.get("open"))
            c = _f(r.get("close"))
            if not fa or o is None or c is None:
                continue
            payload.append((code, dt, o * fa, c * fa))
        if payload:
            conn.executemany(
                "INSERT OR REPLACE INTO bar (code, date, open, close) VALUES (?, ?, ?, ?)",
                payload,
            )
            n += len(payload)
    return n


def _write_bench(conn: sqlite3.Connection, lake_root: str | Path, bench_symbol: str, gaps: list[str]) -> int:
    """写基准表（index_bars）。指数缺数据时记 gap（基准缺失 → forward_excess 空）。"""
    pl = _require_polars()
    try:
        df = _read_lake(lake_root, "index_bars")
    except PanelError as exc:
        gaps.append(f"index_bars: {exc}")
        return 0
    sym_col = next((c for c in ("symbol", "index_code", "code") if c in df.columns), None)
    if sym_col is None:
        gaps.append(f"index_bars: 未识别指数代码列（实际 {list(df.columns)}）")
        return 0
    b = df.filter(pl.col(sym_col) == bench_symbol).sort("trade_date") if "trade_date" in df.columns else df
    date_col = next((c for c in ("trade_date", "date") if c in b.columns), None)
    if date_col is None:
        gaps.append(f"index_bars: 未识别日期列（实际 {list(b.columns)}）")
        return 0
    payload = [
        (str(r[date_col]), _f(r.get("open")), _f(r.get("close")))
        for r in b.iter_rows(named=True)
        if _f(r.get("open")) and _f(r.get("close"))
    ]
    conn.execute("DELETE FROM bench")
    if payload:
        conn.executemany("INSERT OR REPLACE INTO bench (date, open, close) VALUES (?, ?, ?)", payload)
    return len(payload)


# ---------------------------------------------------------------------------
# CLI 入口
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    """`python -m lt_screener.panel build --lake-root ... --out ...`。"""
    import argparse

    p = argparse.ArgumentParser(prog="panel", description="CNEquity 湖 → 研究面板库")
    sub = p.add_subparsers(dest="cmd", required=True)
    pb = sub.add_parser("build", help="构建/重建面板库")
    pb.add_argument("--lake-root", required=True, help="CNEquity data_root（含 lake/data/main 的目录）")
    pb.add_argument("--out", required=True, help="输出 sqlite 路径（如 data/history_panel.sqlite）")
    pb.add_argument("--bench", default=DEFAULT_BENCH, help=f"基准指数（默认 {DEFAULT_BENCH}）")
    args = p.parse_args(argv)

    if args.cmd == "build":
        summary = build(args.lake_root, args.out, bench_symbol=args.bench)
        print(
            f"[panel] 完成：{summary['snapshots']} 个快照日 · {summary['rows']} 行 · "
            f"{summary['codes']} 只（覆盖 {summary['coverage'][0]}..{summary['coverage'][1]}）"
            f" · {summary['elapsed_s']}s"
        )
        for g in summary["gaps"]:
            print(f"[panel] ⚠ gap: {g}", file=__import__("sys").stderr)
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
