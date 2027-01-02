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
- roe / gross_margin / revenue_yoy / profit_yoy 取 financial_statement_items 的
  indicator 表；net_margin / ocf_to_netprofit / debt_ratio 由同一报告期的
  income / cashflow / balance 科目派生（公式与每日主链路 fundamentals.py 一致）：
    net_margin        = net_profit / revenue × 100（无 revenue 时退回 operate_income）
    ocf_to_netprofit  = net_cash_operate / net_profit（仅 net_profit > 0 给值）
    debt_ratio        = total_liabilities / total_assets × 100
  湖 2027-01 实测 income/balance/cashflow 的科目齐全（2021+ 每年 ~5,600 只）。
- 财务指标按 financial_statement_items 的 **announce_date（首次披露日）** PIT 对齐：
  快照日 d 只能看到 announce_date ≤ d 的最新报告期；财务事件按 announce 升序扫描
  （公告日与报告期不单调时不得提前截断，见 _preload_financials）。同一
  (symbol, report_period) 的跨表公告日一致时合并为一个事件；若错开（某张表更晚
  公告）则按公告日累积合并——后公告的科目并入先前已公告的科目，不丢、不提前；
- 行业按 industry_members 的 **as_of_date 截面快照** PIT 对齐：每个 as_of 是一期完整
  成分截面，快照日 d 取 as_of_date ≤ d 的最近一期（不依赖 parquet 行序、不留退群股）；
- close_to_ma250 = 当日价格 / 其 250 日均线（含当日；分子分母同一复权口径序列，
  比值与复权方向无关）；不足 250 个交易日（次新）→ None，走 trend 缺失分支；
- dividend_yield = 过去 365 天内（按 ex_date ≤ 快照日，窗口 (d-365, d]）每股现金分红
  合计 / 快照日收盘价 × 100，取自 corporate_actions 的 cash_dividend（元/股，2027-01
  补 2023 分红后实测覆盖 2023-01-11..2026-12-31、18,336 条现金分红事件）。PIT 边界：
  仅当窗口起点 d-365 ≥ 覆盖起点才给值（当前 d ≥ 2024-01-11），更早的快照置 None
  （窗口不完整不造数）；窗口完整且无现金分红记 0.0（与每日主链路「无分红方案记 0」
  一致）。送转不复权到分红口径（A 股送转对每股分红的影响未调整，记 gap）。

已知边界（写进 panel_meta 的 gaps，不静默）：
- ST 历史状态需要湖的 trading_status 回填（init 不含）；面板用当前名，
  name_contains 排除规则照常工作。
- 北交所股票与主链路一致全部入库，由 screen 的排除规则决定去留。
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import date, timedelta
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
LAKE_CORP_ACTION_COLS = ("symbol", "ex_date", "action_type", "cash_dividend")

# 财务四维指标 → 湖 item 命名（真实列名落盘后以 DESCRIBE 为准）。
FIN_METRICS = ("roe", "gross_margin", "net_margin", "revenue_yoy", "profit_yoy", "ocf_to_netprofit", "debt_ratio")
# indicator 表直接给出的指标（湖 2027-01 实测只有这四个）→ item_code 别名
FIN_INDICATOR_ALIASES: dict[str, tuple[str, ...]] = {
    "roe": ("roe", "weighted_roe", "avg_roe"),
    "gross_margin": ("gross_margin", "gross_profit_margin", "xsmll"),
    "revenue_yoy": ("revenue_yoy", "total_revenue_yoy", "yyzsrGDHBZC", "totalrevenue_yoy"),
    "profit_yoy": ("profit_yoy", "net_profit_yoy", "gsjlrGDHBZC", "parent_netprofit_yoy"),
    # 湖若未来在 indicator 里直接给这三个指标，优先用直给值（缺失才派生）
    "net_margin": ("net_margin", "net_profit_margin", "xsjll"),
    "ocf_to_netprofit": ("ocf_to_netprofit", "ocf_to_np", "经营活动产生的现金流量净额/净利润"),
    "debt_ratio": ("debt_ratio", "debt_asset_ratio", "zcfzl"),
}
# 派生指标所需的报表科目：(内部键, statement_type, item_code 候选)
# 湖 2027-01 实测：income 有 revenue（2021+ 每年 ~5,600 只）与 net_profit；2026 起部分
# 公司（银行等）改用 operate_income（与 revenue 同值，作为 revenue 缺失时的后备）；
# cashflow 有 net_cash_operate；balance 有 total_assets / total_liabilities。
FIN_COMPONENT_KEYS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("revenue", "income", ("revenue",)),
    ("operate_income", "income", ("operate_income",)),
    ("net_profit", "income", ("net_profit",)),
    ("net_cash_operate", "cashflow", ("net_cash_operate",)),
    ("total_assets", "balance", ("total_assets",)),
    ("total_liabilities", "balance", ("total_liabilities",)),
)
# 派生产物 → 依赖的科目（缺任一 → 该指标置 None 并记 gap）
FIN_DERIVED_DEPS: dict[str, tuple[str, ...]] = {
    "net_margin": ("net_profit", "revenue"),        # revenue 可由 operate_income 顶替
    "ocf_to_netprofit": ("net_cash_operate", "net_profit"),
    "debt_ratio": ("total_assets", "total_liabilities"),
}
DIVIDEND_WINDOW_DAYS = 365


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


# 面板要读的湖数据集（自检范围；其余数据集的问题不阻塞面板构建）
PANEL_READ_DATASETS: tuple[str, ...] = (
    "instruments",
    "daily_bars",
    "corporate_actions",
    "trading_calendar",
    "trading_status",
    "index_bars",
    "adj_factors",
    "financial_statement_items",
    "industry_members",
    "valuation_metrics",
)


def verify_lake_consistency(
    lake_root: str | Path, datasets: Sequence[str] | None = None
) -> dict[str, Any]:
    """面板构建前的湖一致性自检（纯 stdlib、只读）。

    背景：面板按目录 glob（``lake/data/main/<dataset>/**/*.parquet``）读数，
    而 DuckLake 的真实读集由 ``lake/catalog.sqlite`` 的活跃数据文件
    （``end_snapshot IS NULL``）决定。两者失配有两种已发生过的故障：

    - **dangling**：catalog 活跃引用指向的文件不在磁盘
      （曾导致 compact/取数 ``FileNotFoundError``，2023 分红回补时出现过）；
    - **orphan**：磁盘上存在但 catalog 无活跃引用的退役残留 parquet
      （会被目录扫描重复计入 → 快照行数虚增，2023 曾混入 67 条重复）。

    两类问题均抛 :class:`PanelError` 阻断构建。``path_is_relative=1`` 的
    ``ducklake-*.parquet`` 是 DuckLake inlined data 的逻辑名（数据存在
    catalog 内部），不是磁盘文件，跳过。catalog 不存在（合成湖/测试环境）
    时返回 ``checked=False`` 并跳过。
    """
    root = Path(lake_root).resolve()
    names = list(datasets or PANEL_READ_DATASETS)
    name_set = set(names)
    cat = root / "lake" / "catalog.sqlite"
    result: dict[str, Any] = {
        "checked": False,
        "datasets": names,
        "dangling": [],
        "orphans": [],
        "active_files": 0,
    }
    if not cat.exists():
        result["reason"] = "catalog.sqlite 不存在（合成湖或未接 DuckLake），跳过一致性检查"
        return result

    def _norm(p: Path) -> str:
        return os.path.normcase(os.path.normpath(str(p)))

    conn = sqlite3.connect(f"file:{cat}?mode=ro", uri=True)
    try:
        tables = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "ducklake_data_file" not in tables:
            result["reason"] = "catalog 无 ducklake_data_file 表，跳过一致性检查"
            return result
        data_main = root / "lake" / "data" / "main"
        main_prefix = _norm(data_main) + os.sep
        active: set[str] = set()
        dangling: list[str] = []
        for path, rel in conn.execute(
            "SELECT path, path_is_relative FROM ducklake_data_file "
            "WHERE end_snapshot IS NULL"
        ):
            if rel:
                continue  # inlined data 逻辑名，非磁盘文件
            p = Path(path)
            pn = _norm(p)
            if not pn.startswith(main_prefix):
                continue  # 不在 main 数据区（_revisions 等），面板不读
            segs = p.parts
            ds_name = None
            for cand in (segs[-2] if len(segs) >= 2 else None, segs[-3] if len(segs) >= 3 else None):
                if cand in name_set:
                    ds_name = cand
                    break
            if ds_name is None:
                continue
            result["active_files"] += 1
            if p.exists():
                active.add(pn)
            else:
                dangling.append(str(p))
        orphans: list[str] = []
        for ds_name in names:
            d = data_main / ds_name
            if not d.exists():
                continue
            for f in d.rglob("*.parquet"):
                if _norm(f) not in active:
                    orphans.append(str(f))
        result["checked"] = True
        result["dangling"] = dangling
        result["orphans"] = orphans
        if dangling:
            raise PanelError(
                "panel: 湖 catalog 活跃引用指向不存在的文件（dangling，"
                "会导致湖 compact/取数 FileNotFoundError）：\n  "
                + "\n  ".join(dangling[:10])
                + ("\n  ..." if len(dangling) > 10 else "")
                + "\n→ 请先修复湖（还原文件或回补）再构建面板"
            )
        if orphans:
            raise PanelError(
                "panel: 湖数据目录存在 catalog 无活跃引用的孤儿 parquet"
                "（退役残留会被面板目录扫描重复计入、行数虚增）：\n  "
                + "\n  ".join(orphans[:10])
                + ("\n  ..." if len(orphans) > 10 else "")
                + "\n→ 请把退役文件移出湖目录（或让湖完成清理）再构建面板"
            )
        return result
    finally:
        conn.close()


def _read_lake(
    lake_root: str | Path,
    dataset: str,
    columns: Sequence[str] | None = None,
    *,
    optional: Sequence[str] = (),
) -> Any:
    """读湖数据集 parquet → polars DataFrame（只取所需列，缺列报错）。

    columns 是硬性契约列（缺 → PanelError，湖版本变化不静默）；
    optional 是可选列（有就读、没有就不读），用于「湖未来可能补上」的字段。
    """
    pl = _require_polars()
    df = pl.read_parquet(_lake_parquet_glob(lake_root, dataset))
    if columns:
        missing = [c for c in columns if c not in df.columns]
        if missing:
            raise PanelError(f"panel: {dataset} 缺少预期的列 {missing}（湖版本变化？需同步面板映射）")
        keep = list(columns) + [c for c in optional if c in df.columns]
        df = df.select(keep)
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

    # 0. 湖一致性自检：catalog 活跃引用 vs 磁盘 parquet，悬空/孤儿直接报错
    #    （孤儿退役文件曾被目录扫描重复计入，2023 分区混入 67 条重复行）
    consistency = verify_lake_consistency(lake_root)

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

    # 4. 估值/财务/行业/分红一次性预加载（表缺失或列形不符 → 记 gap、置 None）
    val_idx = _preload_valuation(lake_root, gaps)
    fin_idx = _preload_financials(lake_root, snaps, gaps)
    ind_idx = _preload_industry(lake_root, gaps)
    div_idx, div_cov_start, div_cov_end = _preload_dividends(lake_root, gaps)

    conn = connect_panel(out_db)
    try:
        set_meta(conn, "lake_root", str(lake_root))
        set_meta(conn, "freq", freq)
        set_meta(conn, "bench", bench_symbol)
        set_meta(conn, "coverage_start", trade_days[0])
        set_meta(conn, "coverage_end", trade_days[-1])
        set_meta(conn, "built_at", updated_at)
        set_meta(
            conn,
            "lake_consistency",
            json.dumps(
                {
                    "checked": consistency["checked"],
                    "active_files": consistency["active_files"],
                    "reason": consistency.get("reason"),
                },
                ensure_ascii=False,
            ),
        )
        set_meta(
            conn,
            "fin_derived",
            "net_margin=net_profit/revenue*100(缺 revenue 用 operate_income); "
            "ocf_to_netprofit=net_cash_operate/net_profit(net_profit>0); "
            "debt_ratio=total_liabilities/total_assets*100",
        )
        if div_cov_start is not None:
            set_meta(conn, "dividend_coverage", f"{div_cov_start}..{div_cov_end}")
            set_meta(conn, "dividend_window_days", str(DIVIDEND_WINDOW_DAYS))
        for i, g in enumerate(gaps):
            set_meta(conn, f"gap_{i}", g)

        # 5. 逐快照日组装行
        n_rows_total = 0
        for si, d in enumerate(snaps, 1):
            rows = _assemble_day(
                d, codes_info, daily_by_code, adj_by_code, adj_col,
                trade_days, val_idx, fin_idx, ind_idx, div_idx, div_cov_start,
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
# 纯计算：派生财务指标 / 近 12 个月股息率（不依赖 polars，便于单测）
# ---------------------------------------------------------------------------

def derive_fin_metrics(vals: Mapping[str, float | None]) -> dict[str, float | None]:
    """报表科目 → net_margin / ocf_to_netprofit / debt_ratio（与 fundamentals.py 同公式）。

    - net_margin = net_profit / revenue × 100；revenue 缺失时退回 operate_income（同值口径）；
    - ocf_to_netprofit = net_cash_operate / net_profit，仅 net_profit > 0 给值
      （亏损公司该比值无经济含义，与每日主链路 `net_profit > 0` 的条件一致）；
    - debt_ratio = total_liabilities / total_assets × 100。
    任一依赖缺失或分母为 0/负 → 对应项 None（不造数）。
    """
    rev = vals.get("revenue")
    if rev is None:
        rev = vals.get("operate_income")
    np_ = vals.get("net_profit")
    ocf = vals.get("net_cash_operate")
    ta = vals.get("total_assets")
    tl = vals.get("total_liabilities")
    return {
        "net_margin": (np_ / rev * 100.0) if (np_ is not None and rev) else None,
        "ocf_to_netprofit": (ocf / np_) if (ocf is not None and np_ is not None and np_ > 0) else None,
        "debt_ratio": (tl / ta * 100.0) if (tl is not None and ta) else None,
    }


def with_derived_metrics(vals: Mapping[str, float | None]) -> dict[str, float | None]:
    """拷贝一份并在缺失时补上派生指标（indicator 直给的值优先，不被派生覆盖）。"""
    out = dict(vals)
    for k, v in derive_fin_metrics(vals).items():
        if out.get(k) is None:
            out[k] = v
    return out


def ttm_dividend(
    dates: Sequence[str],
    prefix: Sequence[float],
    d: str,
    *,
    cov_start: str | None,
    window_days: int = DIVIDEND_WINDOW_DAYS,
) -> float | None:
    """快照日 d 的过去 12 个月（窗口 (d-window_days, d]）每股现金分红合计。

    Args:
        dates: 该股现金分红除权日（升序 'YYYY-MM-DD'）。
        prefix: 前缀和，prefix[0]=0、prefix[i]=sum(dps[:i])，长度 len(dates)+1。
        d: 快照日。
        cov_start: 湖 corporate_actions 的最早 ex_date（覆盖起点）；窗口起点
            d − window_days 早于它 → 窗口不完整 → None（不拿半截窗口充数）。
    Returns:
        合计（元/股）；窗口不完整 → None；完整窗口内无分红 → 0.0。
    """
    cutoff = (date.fromisoformat(d) - timedelta(days=window_days)).isoformat()
    if cov_start is None or cutoff < cov_start:
        return None
    # 线性下标：单只票一年内的分红记录只有 1~3 条，不必二分（也避免与 engine 的评分工具混用）
    hi = 0
    while hi < len(dates) and dates[hi] <= d:
        hi += 1
    lo = 0
    while lo < len(dates) and dates[lo] <= cutoff:
        lo += 1
    return prefix[hi] - prefix[lo]


def dividend_yield_for(
    entry: tuple[Sequence[str], Sequence[float]] | None,
    d: str,
    close: float | None,
    *,
    cov_start: str | None,
    window_days: int = DIVIDEND_WINDOW_DAYS,
) -> float | None:
    """股息率 % = 近 12 个月每股现金分红合计 / 收盘价 × 100（窗口不完整或价格缺失 → None）。"""
    if close is None or close <= 0:
        return None
    dates, prefix = entry if entry is not None else ((), (0.0,))
    ttm = ttm_dividend(dates, prefix, d, cov_start=cov_start, window_days=window_days)
    if ttm is None:
        return None
    return round(ttm / close * 100.0, 3)


def component_gaps(mapper: Mapping[str, Any]) -> list[str]:
    """派生指标依赖的科目缺失 → 逐指标给出 gap 文案（不静默丢指标）。

    mapper 已有该指标（湖直接给了或宽格式列存在）→ 不报；否则缺哪个科目列哪个。
    """
    has = set(mapper)
    out: list[str] = []
    if "net_margin" not in has:
        miss = []
        if "revenue" not in has and "operate_income" not in has:
            miss.append("revenue(income)")
        if "net_profit" not in has:
            miss.append("net_profit(income)")
        if miss:
            out.append("financial_statement_items: 缺科目 " + ",".join(miss) + " → net_margin 置 None")
    if "ocf_to_netprofit" not in has:
        miss = []
        if "net_cash_operate" not in has:
            miss.append("net_cash_operate(cashflow)")
        if "net_profit" not in has:
            miss.append("net_profit(income)")
        if miss:
            out.append("financial_statement_items: 缺科目 " + ",".join(miss) + " → ocf_to_netprofit 置 None")
    if "debt_ratio" not in has:
        miss = []
        if "total_assets" not in has:
            miss.append("total_assets(balance)")
        if "total_liabilities" not in has:
            miss.append("total_liabilities(balance)")
        if miss:
            out.append("financial_statement_items: 缺科目 " + ",".join(miss) + " → debt_ratio 置 None")
    return out


# ---------------------------------------------------------------------------
# 估值/财务/行业预加载（PIT 内存索引）
# ---------------------------------------------------------------------------

def _preload_valuation(lake_root: str | Path, gaps: list[str]) -> dict[str, dict[str, dict[str, float | None]]]:
    """valuation_metrics → {date: {symbol: {pe_ttm, pb, total_mv, turnover_rate}}}。

    湖 2027-01 无 turnover_rate 列 → 面板恒 None 并记 gap；若未来湖补上该列，
    `optional` 会把它读进来、不再误报 gap（按实测列决定，不写死）。
    """
    pl = _require_polars()
    try:
        df = _read_lake(lake_root, "valuation_metrics", LAKE_VALUATION_COLS, optional=("turnover_rate",))
    except PanelError as exc:
        gaps.append(f"valuation_metrics: {exc}")
        return {}
    if "turnover_rate" not in df.columns:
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

    - 直接指标取 indicator 表（roe / gross_margin / revenue_yoy / profit_yoy）；
    - net_margin / ocf_to_netprofit / debt_ratio 由 income / cashflow / balance 的
      同一报告期科目派生（`derive_fin_metrics`）；四张表的行先按
      (statement_type, item_code) 归属过滤，再按 (symbol, announce, report) 归一，
      同一 (symbol, report) 的多次公告按公告日累积合并（`_merge_statement_events`）；
    - 对齐规则：快照日 d 取该股 announce_date ≤ d 中 report_period 最新的一条
      报告期（同报告期多版本时取 announce_date 最新——重述以最新口径为准）。
      只对快照日求值（面板索引不需要逐日）。

    扫描顺序：facts 必须按 (symbol, announce_date, report_period) 升序——
    循环里的 `break` 只在 announce 升序时成立。湖的真实数据里 announce 与
    report_period 并不单调（同一股票更早的报告期可能更晚才公告，2027-01 实测
    5,603 只中 5,576 只非单调）；若按 report 排序，遇到晚公告的旧报告期就
    `break`，会漏掉已经公告的更新报告期（审查实测 2.55% 的 快照×股票 取到旧口径）。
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
    # 合并报表口径：湖 2027-01 实测 consolidation 全 null（该过滤曾经是 no-op 且注释与实测
    # 不符）。只有当湖确实出现非合并口径值时才过滤，并把剔除条数记 gap（不静默丢行）。
    if "consolidation" in df.columns and df["consolidation"].drop_nulls().len() > 0:
        non_cons = pl.col("consolidation").is_not_null() & (pl.col("consolidation") != "consolidated")
        n_drop = df.filter(non_cons).height
        if n_drop:
            gaps.append(
                f"financial_statement_items: 剔除非 consolidated 口径 {n_drop} 行（只保留合并报表/未标注）"
            )
            df = df.filter(~non_cons)
    # 只认归属正确的 (statement_type, item_code)：indicator 表给直接指标，income /
    # cashflow / balance 给派生科目。不同表出现同名 item（如合成数据里的 balance.roe
    # 诱饵）不会被串入。
    mapper, item_col, value_col, pairs = _fin_item_mapper(df)
    if not mapper:
        gaps.append(f"financial_statement_items: 未识别到 {FIN_METRICS} 对应的 item，财务因子置 None")
        return {}
    if pairs:
        cond = None
        for st, code in sorted(set(pairs)):
            c = (pl.col("statement_type") == st) & (pl.col(item_col) == code)
            cond = c if cond is None else (cond | c)
        df = df.filter(cond)
        if df.height == 0:
            gaps.append("financial_statement_items: 按 statement_type/item_code 过滤后无行 → 财务因子置 None")
            return {}
    miss_direct = [m for m in ("roe", "gross_margin", "revenue_yoy", "profit_yoy") if m not in mapper]
    if miss_direct:
        gaps.append(
            "financial_statement_items: indicator 表缺指标 " + ",".join(miss_direct) + " → 置 None"
        )
    gaps.extend(component_gaps(mapper))
    facts = _normalize_financials(df, mapper, item_col, value_col, gaps)
    facts = _merge_statement_events(facts)
    # symbol → announce_date → report_period：break 依赖 announce 升序（见 docstring）
    facts.sort(key=lambda t: (t[0], t[1], t[2]))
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
            for a, rep, vals in evs:  # evs 已按 (announce, report) 升序 → 遇到未公告即可 break
                if a > d:
                    break
                if best_report is None or (rep, a) >= (best_report, best_announce or ""):
                    best_report, best_announce, best_vals = rep, a, vals
            if best_vals:
                cur[sym] = best_vals
        idx[d] = cur
    return idx


def _fin_item_mapper(df: Any) -> tuple[dict[str, str], str, str, list[tuple[str, str]]]:
    """探测财务 item 的命名形态 → (键→item 码, item 列名, value 列名, 允许的 (表, item) 对)。

    宽格式（每指标一列）优先；长格式（item/value 行）次之。湖 2027-01 实测为长格式：
    - statement_type='indicator'：roe / gross_margin / revenue_yoy / net_profit_yoy；
    - statement_type='income'：revenue（2026 起部分公司为 operate_income）、net_profit；
    - statement_type='cashflow'：net_cash_operate；
    - statement_type='balance'：total_assets、total_liabilities。
    长格式下「键 → item 码」按 (表, item) 实测存在性决定（不写死版本），并返回允许的
    (表, item) 对供过滤——别的表里的同名 item（合成数据里的 balance.roe 诱饵）不会串入。
    """
    cols = set(df.columns)
    wide = {m: m for m in FIN_METRICS if m in cols}
    if wide:
        return wide, "", "", []
    item_col = next((c for c in ("item", "item_code") if c in cols), None)
    value_col = next((c for c in ("value", "item_value") if c in cols), None)
    if not (item_col and value_col):
        return {}, "", "", []
    has_st = "statement_type" in cols
    if has_st:
        present = {
            (str(st), str(it))
            for st, it in df.select(["statement_type", item_col]).unique().rows()
        }
    else:  # 无表类型列的旧格式：只能在全部 item 里找（与旧行为一致）
        present = {("", str(it)) for it in df[item_col].unique().to_list()}

    def _pick(cands: Sequence[str], stmt: str | None) -> tuple[str, str] | None:
        for a in cands:
            if stmt is None:
                hit = next((p for p in present if p[1] == a), None)
                if hit is not None:
                    return hit
            elif (stmt, a) in present:
                return stmt, a
        return None

    mapper: dict[str, str] = {}
    pairs: list[tuple[str, str]] = []
    for key, cands in FIN_INDICATOR_ALIASES.items():
        hit = _pick(cands, "indicator" if has_st else None)
        if hit is not None:
            mapper[key] = hit[1]
            pairs.append(hit)
    for key, stmt, cands in FIN_COMPONENT_KEYS:
        hit = _pick(cands, stmt if has_st else None)
        if hit is not None:
            mapper[key] = hit[1]
            pairs.append(hit)
    return mapper, item_col, value_col, pairs


def _merge_statement_events(
    facts: Sequence[tuple[str, str, str, dict[str, float | None]]],
) -> list[tuple[str, str, str, dict[str, float | None]]]:
    """同 (symbol, report_period) 的跨表公告 → 按公告日累积合并的事件，并补派生指标。

    - 各表同日公告（2027-01 实测常态）→ 一次事件即含全部科目；
    - 公告日错开（如 indicator 先出、income 后出）→ 按公告日累积：后公告的同名键
      覆盖先前值，未重提的键沿用先前已公告值——不丢已公告指标，也不提前看到后公告科目；
    - 每个事件的值补上 net_margin / ocf_to_netprofit / debt_ratio（直接给的优先）。
    """
    by_sym_report: dict[tuple[str, str], dict[str, dict[str, float | None]]] = {}
    for sym, announce, report, vals in facts:
        by_sym_report.setdefault((sym, report), {})[announce] = vals
    out: list[tuple[str, str, str, dict[str, float | None]]] = []
    for (sym, report), by_announce in by_sym_report.items():
        acc: dict[str, float | None] = {}
        for announce in sorted(by_announce):
            acc.update(by_announce[announce])
            out.append((sym, announce, report, with_derived_metrics(acc)))
    return out


def _normalize_financials(
    df: Any,
    mapper: Mapping[str, str],
    item_col: str = "",
    value_col: str = "",
    gaps: list[str] | None = None,
) -> list[tuple[str, str, str, dict[str, float | None]]]:
    """财务表 → [(symbol, announce_date, report_date, {指标: 值})]。

    宽格式（每指标一列）一行即一个 fact；长格式（item/value）同
    (symbol, announce, report) 的多行聚合成一个 fact。

    去重语义：湖的重叠回补会产出同 (symbol, announce, report, 指标) 的冗余行。
    这里不做「首次写入为准」（那取决于 parquet 扫描行序，湖重排/compact 后
    不可复现）：收集该键下所有取值——取值唯一（2027-01 实测目标指标全部如此）
    时等价于一行；出现多值冲突时计入 gap，并按数值排序确定性地取较大值
    （不静默、不依赖行序）。
    """
    cols = set(df.columns)
    report_col = next((c for c in ("report_date", "report_period", "period", "end_date") if c in cols), None)
    if item_col and value_col:
        raw: dict[tuple[str, str, str], dict[str, set[float | None]]] = {}
        for r in df.iter_rows(named=True):
            item = str(r.get(item_col))
            m = next((k for k, col in mapper.items() if col == item), None)
            if m is None:
                continue
            rep = str(r.get(report_col) if report_col else r.get("announce_date"))
            key = (str(r.get("symbol")), str(r.get("announce_date")), rep)
            raw.setdefault(key, {}).setdefault(m, set()).add(_f(r.get(value_col)))
        conflicts = 0
        out: list[tuple[str, str, str, dict[str, float | None]]] = []
        for (s, a, rep), per_metric in raw.items():
            vals: dict[str, float | None] = {}
            for m, vs in per_metric.items():
                if len(vs) > 1:
                    conflicts += 1
                    nums = [v for v in vs if v is not None]
                    vals[m] = max(nums) if nums else None
                else:
                    vals[m] = next(iter(vs))
            out.append((s, a, rep, vals))
        if conflicts and gaps is not None:
            gaps.append(
                f"financial_statement_items: 同 (symbol, announce, report) 指标值冲突 {conflicts} 组 → 按数值确定性取较大值"
            )
        return out
    out = []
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
    """industry_members → {as_of_date: {symbol: industry}}（逐期截面快照）。

    湖 2027-01 实测：industry_members 是按 as_of_date 的月度完整截面（84 期、每期
    3.7k~5.6k 只、无 exit_date 列、(symbol, as_of_date) 无重复），
    classification_system 全为 'sw'，*name 列全 null，只有代码。分组粒度选
    **SW 二级码（l2_code）**——industry_name 是三级码（组太小，百分位退化为噪声），
    一级码太粗；与主链路的腾讯行业粒度相近。无法给中文名，记 gap。

    索引直接按 as_of_date 落独立截面（同 as_of 内去重）；`_industry_at` 取
    「as_of_date ≤ d 的最近一期」。不再把 as_of 当区间入场日逐期累积——旧写法依赖
    parquet 行序碰巧升序才正确（重排/compact 后静默错位），且没有 exit 列时
    退群股票会永远留在映射里。
    """
    pl = _require_polars()
    try:
        df = _read_lake(lake_root, "industry_members")
    except PanelError as exc:
        gaps.append(f"industry_members: {exc}")
        return {}
    if "classification_system" in df.columns:
        n_before = df.height
        df = df.filter(pl.col("classification_system") == "sw")
        if df.height == 0 and n_before > 0:
            gaps.append("industry_members: 无 classification_system='sw' 行 → 行业置 None")
            return {}
    sym_col = next((c for c in ("symbol", "code", "sec_code") if c in df.columns), None)
    ind_col = next(
        (c for c in ("l2_code", "industry", "industry_name", "name") if c in df.columns), None
    )
    if sym_col is None or ind_col is None:
        gaps.append(f"industry_members: 未识别 symbol/industry 列（实际 {list(df.columns)}），行业置 None")
        return {}
    date_col = next(
        (c for c in ("as_of_date", "entry_date", "in_date", "start_date", "effective_date") if c in df.columns),
        None,
    )
    if date_col is None:
        gaps.append(f"industry_members: 未识别快照日期列（实际 {list(df.columns)}），行业置 None")
        return {}
    # 湖只有代码没有行业名（l1/l2/l3_name 全 null）→ 面板 industry 是 SW 二级码。
    gaps.append(
        "industry: 湖行业名全 null → 面板 industry 为 SW 二级码（l2_code），按 as_of_date 取最近一期截面"
    )
    exit_col = next((c for c in ("exit_date", "out_date", "end_date") if c in df.columns), None)
    idx: dict[str, dict[str, str]] = {}
    for r in df.iter_rows(named=True):
        d = r[date_col]
        if d is None:
            continue
        if exit_col is not None and r[exit_col] is not None and str(r[exit_col]) <= str(d):
            continue
        idx.setdefault(str(d), {})[str(r[sym_col])] = str(r[ind_col])
    return idx


def _preload_dividends(
    lake_root: str | Path, gaps: list[str]
) -> tuple[dict[str, tuple[list[str], list[float]]], str | None, str | None]:
    """corporate_actions 现金分红 → ({symbol: (ex_date 升序, 每股分红前缀和)}, 覆盖起, 覆盖止)。

    口径：action_type='cash_dividend' 的 cash_dividend 是**每股**现金分红（元/股，税前；
    2027-01 补 2023 分红后实测 18,336 行现金分红事件、覆盖 2023-01-11..2026-12-31）。
    同 (symbol, ex_date) 若出现多行则相加（不同方案同日除权）。
    覆盖起 = 全部公司行动行的最早 ex_date（不论类型）——早于它的窗口视为不完整。

    数据集缺失 → ({}, None, None) 并记 gap（dividend_yield 置 None）。
    """
    pl = _require_polars()
    try:
        df = _read_lake(lake_root, "corporate_actions", LAKE_CORP_ACTION_COLS)
    except PanelError as exc:
        gaps.append(f"corporate_actions: {exc} → dividend_yield 置 None")
        return {}, None, None
    all_dates = [str(x) for x in df["ex_date"].drop_nulls().to_list()]
    cov_start = min(all_dates) if all_dates else None
    cov_end = max(all_dates) if all_dates else None
    cash = df.filter(pl.col("action_type") == "cash_dividend")
    by_sym: dict[str, dict[str, float]] = {}
    for r in cash.iter_rows(named=True):
        d = r.get("ex_date")
        v = _f(r.get("cash_dividend"))
        if d is None or v is None or v <= 0:
            continue
        m = by_sym.setdefault(str(r["symbol"]), {})
        k = str(d)
        m[k] = m.get(k, 0.0) + v
    idx: dict[str, tuple[list[str], list[float]]] = {}
    for sym, m in by_sym.items():
        ds = sorted(m)
        pref = [0.0]
        for x in ds:
            pref.append(pref[-1] + m[x])
        idx[sym] = (ds, pref)
    if cov_start is not None:
        gaps.append(
            f"dividend_yield: 湖 corporate_actions 仅覆盖 {cov_start}..{cov_end} → 过去 12 个月窗口"
            f"（(d-{DIVIDEND_WINDOW_DAYS}d, d]，按 ex_date）完整落在覆盖期内的快照才给值"
            f"（d ≥ {(date.fromisoformat(cov_start) + timedelta(days=DIVIDEND_WINDOW_DAYS)).isoformat()}），"
            "更早置 None；窗口完整且无现金分红记 0.0；送转不复权到分红口径"
        )
    return idx, cov_start, cov_end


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
    div_idx: Mapping[str, tuple[Sequence[str], Sequence[float]]] | None = None,
    div_cov_start: str | None = None,
) -> list[dict[str, Any]]:
    """组装快照日 d 的 screen() 输入行（与每日快照库同构）。"""
    pl = _require_polars()
    pd = _pdate(d)
    val_by_code = val_idx.get(d) or {}
    fin_by_code = fin_idx.get(d) or {}
    ind_by_code = _industry_at(ind_idx, d)
    div_idx = div_idx if div_idx is not None else {}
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
        metrics["dividend_yield"] = dividend_yield_for(
            div_idx.get(code), d, metrics["close"], cov_start=div_cov_start
        )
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
    """取快照日 d 的行业映射：as_of_date ≤ d 的最近一期截面快照（精确命中直接返回）。"""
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
        # semi join 取窗口内的因子行（避免 Series.is_in 的 dtype 歧义/弃用告警）
        fdf = code_adj.join(window.select("trade_date"), on="trade_date", how="semi")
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
