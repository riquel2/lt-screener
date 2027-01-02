"""面板质量抽样检查（一次性验证脚本，不属于主链路）。

用法（仓库根）：python scripts/check_panel_sample.py [快照日 YYYY-MM-DD]
面板库路径按脚本位置解析（<repo>/data/history_panel.sqlite），不依赖 cwd。
"""
import json
import sqlite3
import sys
from pathlib import Path

DB = Path(__file__).resolve().parents[1] / "data" / "history_panel.sqlite"
conn = sqlite3.connect(str(DB))
conn.row_factory = sqlite3.Row
d = sys.argv[1] if len(sys.argv) > 1 else "2025-12-31"
print(f"== 快照 {d} 抽样 ==")
for code in ("600519.SH", "000001.SZ", "300750.SZ"):
    r = conn.execute(
        "SELECT name, industry, metrics FROM snapshot WHERE snap_date=? AND code=?",
        (d, code),
    ).fetchone()
    if r:
        m = json.loads(r["metrics"])
        mv = m["market_cap"]
        print(
            f"{code} {r['name']} ind={r['industry']}: close={m['close']} "
            f"pe_ttm={m['pe_ttm']} pb={m['pb']} roe={m['roe']} "
            f"gross_margin={m['gross_margin']} net_margin={m.get('net_margin')} "
            f"ocf_to_netprofit={m.get('ocf_to_netprofit')} debt_ratio={m.get('debt_ratio')} "
            f"dividend_yield={m.get('dividend_yield')} "
            f"revenue_yoy={m['revenue_yoy']} profit_yoy={m['profit_yoy']} "
            f"mv={mv and round(mv / 1e8, 1)}亿 ma250={m['close_to_ma250']}"
        )
    else:
        print(code, "不在该快照")

n_delisted = conn.execute(
    "SELECT COUNT(DISTINCT code) AS n FROM snapshot WHERE code NOT IN "
    "(SELECT code FROM snapshot WHERE snap_date='2026-12-31')"
).fetchone()["n"]
print("出现在历史但不在 2026-12-31 快照的股票数(含退市):", n_delisted)
for code in ("600180.SH", "000656.SZ"):
    rows = conn.execute(
        "SELECT snap_date, name FROM snapshot WHERE code=? ORDER BY snap_date DESC LIMIT 2",
        (code,),
    ).fetchall()
    print("退市股样例", code, [dict(r) for r in rows])

n = conn.execute(
    "SELECT COUNT(*) c FROM snapshot WHERE snap_date='2025-12-31'"
).fetchone()["c"]
for f in ("pe_ttm", "pb", "roe", "gross_margin", "net_margin", "revenue_yoy", "profit_yoy",
          "ocf_to_netprofit", "debt_ratio", "dividend_yield", "close_to_ma250", "amount"):
    q = conn.execute(
        "SELECT SUM(json_extract(metrics,'$." + f + "') IS NOT NULL) c "
        "FROM snapshot WHERE snap_date='2025-12-31'"
    ).fetchone()["c"]
    print(f"覆盖率 {f}: {q}/{n} = {q / n:.1%}")

# 基准与 bar 规模
print("bench 行数:", conn.execute("SELECT COUNT(*) c FROM bench").fetchone()["c"])
print("bar 行数:", conn.execute("SELECT COUNT(*) c FROM bar").fetchone()["c"])
print("bar 日期范围:", conn.execute("SELECT MIN(date), MAX(date) FROM bar").fetchone()[:2])
