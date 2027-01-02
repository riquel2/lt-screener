"""本地快照库：SQLite 存每个交易日的规范化候选行。

设计取舍：
- 用「快照日期 + 代码」做主键，每周跑一次只追加不覆盖，天然可回溯；
- metrics 以 JSON 存整块，新增指标不用改表结构；
- 只依赖标准库 sqlite3。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Iterable, Mapping

SCHEMA = """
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
CREATE INDEX IF NOT EXISTS idx_snapshot_date ON snapshot(snap_date);
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    """打开（并初始化）快照库。"""
    p = Path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def save_snapshot(
    conn: sqlite3.Connection,
    snap_date: str,
    rows: Iterable[Mapping[str, Any]],
    updated_at: str,
) -> int:
    """写入/覆盖某交易日的快照，返回写入行数。

    整天替换（先删该日旧行再写新行，同一事务）：只用 INSERT OR REPLACE 逐代码 upsert 的话，
    上次有、这次没有的代码会留在库里，两次抓取的时间戳混成一张快照。

    Args:
        conn: 数据库连接。
        snap_date: 交易日 'YYYY-MM-DD'。
        rows: 规范化行，含 code / name / industry / listed_date / metrics。
        updated_at: 写入时间戳（ISO 字符串）。
    """
    # 写入护栏：close 存在但 ≤0 或非数值的行是抓取垃圾（节假日/停牌源偶发返回 0 或空串），
    # 直接丢弃并告警——否则 audit 会对整个快照日硬失败（2027-01-01 教训）。
    # 判据与 audit.check_snapshot 的 bad_price 完全一致，避免两边口径漂移。
    skipped_bad_close: list[str] = []
    payload = []
    for r in rows:
        metrics = r.get("metrics") or {}
        close = metrics.get("close")
        if close is not None and (not isinstance(close, (int, float)) or close <= 0):
            skipped_bad_close.append(str(r.get("code")))
            continue
        payload.append(
            (
                snap_date,
                str(r.get("code")),
                r.get("name"),
                r.get("industry"),
                r.get("listed_date"),
                json.dumps(metrics, ensure_ascii=False),
                updated_at,
            )
        )
    if skipped_bad_close:
        print(
            f"[store] 快照 {snap_date} 丢弃 {len(skipped_bad_close)} 条 close≤0/非数值的行："
            f"{','.join(skipped_bad_close[:10])}{'…' if len(skipped_bad_close) > 10 else ''}"
        )
    if not payload:
        return 0
    with conn:  # 同一事务：删旧 + 写新，中途失败整体回滚
        conn.execute("DELETE FROM snapshot WHERE snap_date = ?", (snap_date,))
        conn.executemany(
            "INSERT OR REPLACE INTO snapshot "
            "(snap_date, code, name, industry, listed_date, metrics, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            payload,
        )
    return len(payload)


def load_snapshot(conn: sqlite3.Connection, snap_date: str) -> list[dict[str, Any]]:
    """读取某交易日快照，返回规范化行列表。"""
    cur = conn.execute(
        "SELECT code, name, industry, listed_date, metrics FROM snapshot WHERE snap_date = ? ORDER BY code",
        (snap_date,),
    )
    out: list[dict[str, Any]] = []
    for row in cur.fetchall():
        out.append(
            {
                "code": row["code"],
                "name": row["name"],
                "industry": row["industry"],
                "listed_date": row["listed_date"],
                "metrics": json.loads(row["metrics"] or "{}"),
            }
        )
    return out


def list_dates(conn: sqlite3.Connection) -> list[str]:
    """返回库内所有快照日期（升序）。"""
    cur = conn.execute("SELECT DISTINCT snap_date FROM snapshot ORDER BY snap_date")
    return [r["snap_date"] for r in cur.fetchall()]


def latest_date(conn: sqlite3.Connection) -> str | None:
    """返回最新快照日期；空库返回 None。"""
    row = conn.execute("SELECT MAX(snap_date) FROM snapshot").fetchone()
    return row[0] if row and row[0] else None


def prev_date(conn: sqlite3.Connection, before: str) -> str | None:
    """返回严格早于 before 的最近快照日期（调仓时充当「信号日」）；没有则 None。"""
    row = conn.execute("SELECT MAX(snap_date) FROM snapshot WHERE snap_date < ?", (before,)).fetchone()
    return row[0] if row and row[0] else None
