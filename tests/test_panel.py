"""历史面板（panel.py）测试。

- 纯 stdlib 部分（面板库读写/快照日选择/派生指标与股息率纯函数）任何环境都跑；
- build（读湖）需要 polars：importorskip——CI 主链路无该依赖时跳过，
  本地用 default python + cne-venv 的 site-packages 跑全量：
  `PYTHONPATH="src;../.cne-venv/Lib/site-packages" python -m pytest tests/test_panel.py -q`
  （两支 Python 均为 3.13，ABI 一致；cne-venv 自身没装 pytest）。

合成湖 schema 对齐 2027-01 实测的 CNEquity 湖：
- financial_statement_items 为长表（statement_type/item_code/item_value/announce_date/
  consolidation/vintage_kind）：indicator 表给 roe/gross_margin/revenue_yoy/net_profit_yoy，
  income/cashflow/balance 表给 revenue/net_profit/net_cash_operate/total_assets/total_liabilities
  科目（派生 net_margin/ocf_to_netprofit/debt_ratio）；
- corporate_actions 给现金分红（action_type='cash_dividend'，cash_dividend 元/股，ex_date）；
- industry_members 为 as_of_date 月度完整截面（classification_system/l2_code，无 exit 列）。
"""

from __future__ import annotations

import json
import sqlite3
import unittest
from pathlib import Path

from lt_screener import panel
from lt_screener import store


class TestPanelStdlib(unittest.TestCase):
    """面板库本身是纯 stdlib，与读湖依赖无关。"""

    def test_pick_snapshot_dates_month_end(self):
        days = ["2024-01-02", "2024-01-31", "2024-02-01", "2024-02-28", "2024-03-15"]
        self.assertEqual(panel.pick_snapshot_dates(days), ["2024-01-31", "2024-02-28", "2024-03-15"])

    def test_pick_snapshot_dates_rejects_other_freq(self):
        with self.assertRaises(panel.PanelError):
            panel.pick_snapshot_dates(["2024-01-31"], freq="week")

    def test_pick_snapshot_dates_empty(self):
        self.assertEqual(panel.pick_snapshot_dates([]), [])

    def test_connect_panel_and_meta(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "panel.sqlite"
            conn = panel.connect_panel(db)
            panel.set_meta(conn, "freq", "month")
            conn.commit()
            self.assertEqual(panel.get_meta(conn, "freq"), "month")
            self.assertIsNone(panel.get_meta(conn, "nope"))
            conn.close()

    def test_load_bars_and_bench_roundtrip(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            conn = panel.connect_panel(Path(tmp) / "p.sqlite")
            conn.executemany(
                "INSERT INTO bar (code, date, open, close) VALUES (?, ?, ?, ?)",
                [
                    ("000001.SZ", "2024-01-02", 10.0, 10.5),
                    ("000001.SZ", "2024-01-03", 10.5, 11.0),
                    ("600000.SH", "2024-01-02", 8.0, 8.2),
                ],
            )
            conn.execute("INSERT INTO bench (date, open, close) VALUES (?, ?, ?)", ("2024-01-02", 3000.0, 3010.0))
            bars = panel.load_bars(conn, ["000001.SZ"])
            self.assertEqual([b["date"] for b in bars["000001.SZ"]], ["2024-01-02", "2024-01-03"])
            self.assertNotIn("600000.SH", bars)  # codes 过滤生效
            self.assertEqual(panel.load_bars(conn)["000001.SZ"][0]["open"], 10.0)
            bench = panel.load_bench(conn)
            self.assertEqual(bench, [{"date": "2024-01-02", "open": 3000.0, "close": 3010.0}])
            conn.close()

    # ---- 派生财务指标 / 近 12 月股息率：纯函数（无 polars 也能跑） ----

    def test_derive_fin_metrics_basic(self):
        d = panel.derive_fin_metrics(
            {
                "revenue": 1000.0, "net_profit": 120.0, "net_cash_operate": 60.0,
                "total_assets": 5000.0, "total_liabilities": 2000.0,
            }
        )
        self.assertAlmostEqual(d["net_margin"], 12.0)
        self.assertAlmostEqual(d["ocf_to_netprofit"], 0.5)
        self.assertAlmostEqual(d["debt_ratio"], 40.0)

    def test_derive_fin_metrics_guards(self):
        # 亏损公司 ocf/net_profit 无经济含义 → None；缺科目/零分母 → None；operate_income 兜底
        d = panel.derive_fin_metrics({"revenue": 500.0, "net_profit": -10.0, "net_cash_operate": 5.0})
        self.assertAlmostEqual(d["net_margin"], -2.0)
        self.assertIsNone(d["ocf_to_netprofit"])
        self.assertIsNone(d["debt_ratio"])
        d2 = panel.derive_fin_metrics({"operate_income": 400.0, "net_profit": 40.0})
        self.assertAlmostEqual(d2["net_margin"], 10.0)
        self.assertIsNone(panel.derive_fin_metrics({})["net_margin"])
        self.assertIsNone(panel.derive_fin_metrics({"revenue": 0.0, "net_profit": 5.0})["net_margin"])
        self.assertIsNone(panel.derive_fin_metrics({"total_assets": 0.0, "total_liabilities": 5.0})["debt_ratio"])

    def test_with_derived_metrics_prefers_direct_and_does_not_mutate(self):
        vals = {"revenue": 1000.0, "net_profit": 100.0, "net_margin": 99.0}
        out = panel.with_derived_metrics(vals)
        self.assertEqual(out["net_margin"], 99.0)  # 直给优先，不被派生覆盖
        self.assertIsNone(out["debt_ratio"])
        self.assertNotIn("ocf_to_netprofit", vals)  # 浅拷贝语义：派生结果不写回入参

    def test_ttm_dividend_window_and_coverage(self):
        dates = ["2024-01-05", "2024-06-14", "2024-12-20"]
        pref = [0.0, 0.3, 0.8, 1.05]
        cov = "2023-12-15"
        # 窗口 (2024-01-01, 2024-12-31]（2024 闰年，回溯 365 天 = 2024-01-01）→ 三笔全含
        self.assertAlmostEqual(panel.ttm_dividend(dates, pref, "2024-12-31", cov_start=cov), 1.05)
        # 起点恰为分红除权日 → 左开，不含该笔
        self.assertAlmostEqual(panel.ttm_dividend(dates, pref, "2025-01-05", cov_start=cov), 0.75)
        # 窗口起点早于覆盖起点 → 不完整 → None（不拿半截窗口充数）
        self.assertIsNone(panel.ttm_dividend(dates, pref, "2024-11-29", cov_start=cov))
        self.assertIsNone(panel.ttm_dividend(dates, pref, "2024-12-31", cov_start=None))
        # 完整窗口内无分红 → 0.0
        self.assertEqual(panel.ttm_dividend((), (0.0,), "2024-12-31", cov_start=cov), 0.0)

    def test_dividend_yield_for(self):
        entry = (["2024-06-14", "2024-12-20"], [0.0, 0.5, 0.75])
        self.assertAlmostEqual(
            panel.dividend_yield_for(entry, "2024-12-31", 10.0, cov_start="2023-12-15"), 7.5
        )
        self.assertEqual(panel.dividend_yield_for(None, "2024-12-31", 10.0, cov_start="2023-12-15"), 0.0)
        self.assertIsNone(panel.dividend_yield_for(entry, "2024-12-31", None, cov_start="2023-12-15"))
        self.assertIsNone(panel.dividend_yield_for(entry, "2024-11-29", 10.0, cov_start="2023-12-15"))

    def test_component_gaps_reports_only_missing(self):
        full = {
            "roe": "roe", "gross_margin": "gross_margin", "revenue_yoy": "revenue_yoy",
            "profit_yoy": "net_profit_yoy", "revenue": "revenue", "net_profit": "net_profit",
            "net_cash_operate": "net_cash_operate", "total_assets": "total_assets",
            "total_liabilities": "total_liabilities",
        }
        self.assertEqual(panel.component_gaps(full), [])
        g = panel.component_gaps({"roe": "roe", "revenue": "revenue", "net_profit": "net_profit"})
        self.assertEqual(len(g), 2, g)
        self.assertTrue(any("net_cash_operate" in x and "ocf_to_netprofit" in x for x in g))
        self.assertTrue(any("total_assets" in x and "debt_ratio" in x for x in g))
        # 直给指标存在 → 不再报 net_margin 的缺口
        self.assertEqual(
            panel.component_gaps({"net_margin": "net_margin"}),
            [
                "financial_statement_items: 缺科目 net_cash_operate(cashflow),net_profit(income) → ocf_to_netprofit 置 None",
                "financial_statement_items: 缺科目 total_assets(balance),total_liabilities(balance) → debt_ratio 置 None",
            ],
        )


class _TempRootCase(unittest.TestCase):
    """Windows 上 sqlite close 后文件锁偶有延迟释放，rmtree 容忍失败的临时目录基类。"""

    def setUp(self):
        import shutil
        import tempfile

        self._tmp = tempfile.mkdtemp(prefix="panel-test-")
        self.addCleanup(shutil.rmtree, self._tmp, True)


class TestLakeConsistency(_TempRootCase):
    """verify_lake_consistency：catalog 活跃引用 vs 磁盘 parquet 的失配检测。"""

    def _make_catalog(self, root, rows):
        cat = root / "lake" / "catalog.sqlite"
        cat.parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(cat)
        c.execute(
            "CREATE TABLE ducklake_data_file "
            "(path TEXT, path_is_relative INTEGER, end_snapshot INTEGER)"
        )
        for p, rel in rows:
            c.execute("INSERT INTO ducklake_data_file VALUES (?, ?, NULL)", (p, rel))
        c.commit()
        c.close()

    def test_skip_when_no_catalog(self):
        root = Path(self._tmp)
        res = panel.verify_lake_consistency(root)
        self.assertFalse(res["checked"])
        self.assertIn("catalog", res["reason"])

    def test_ok_when_disk_matches_catalog(self):
        root = Path(self._tmp)
        f1 = root / "lake" / "data" / "main" / "daily_bars" / "2024-01" / "part-a.parquet"
        f1.parent.mkdir(parents=True, exist_ok=True)
        f1.write_bytes(b"x")
        self._make_catalog(root, [(str(f1).replace("\\", "/"), 0)])
        res = panel.verify_lake_consistency(root, datasets=["daily_bars"])
        self.assertTrue(res["checked"])
        self.assertEqual(res["dangling"], [])
        self.assertEqual(res["orphans"], [])
        self.assertEqual(res["active_files"], 1)

    def test_dangling_active_ref_raises(self):
        root = Path(self._tmp)
        gone = root / "lake" / "data" / "main" / "corporate_actions" / "2023" / "part-gone.parquet"
        self._make_catalog(root, [(str(gone).replace("\\", "/"), 0)])
        with self.assertRaises(panel.PanelError) as cm:
            panel.verify_lake_consistency(root, datasets=["corporate_actions"])
        self.assertIn("dangling", str(cm.exception))

    def test_orphan_retired_file_raises(self):
        root = Path(self._tmp)
        keep = root / "lake" / "data" / "main" / "daily_bars" / "2024-01" / "part-a.parquet"
        keep.parent.mkdir(parents=True, exist_ok=True)
        keep.write_bytes(b"x")
        orphan = root / "lake" / "data" / "main" / "daily_bars" / "2024-01" / "part-retired.parquet"
        orphan.write_bytes(b"y")
        self._make_catalog(root, [(str(keep).replace("\\", "/"), 0)])
        with self.assertRaises(panel.PanelError) as cm:
            panel.verify_lake_consistency(root, datasets=["daily_bars"])
        self.assertIn("孤儿", str(cm.exception))
        self.assertIn("part-retired.parquet", str(cm.exception))

    def test_inlined_relative_entries_are_ignored(self):
        # ducklake-*.parquet（path_is_relative=1）是 inlined data 逻辑名，不是磁盘文件
        root = Path(self._tmp)
        keep = root / "lake" / "data" / "main" / "instruments" / "part-a.parquet"
        keep.parent.mkdir(parents=True, exist_ok=True)
        keep.write_bytes(b"x")
        self._make_catalog(
            root,
            [
                (str(keep).replace("\\", "/"), 0),
                ("ducklake-01a2d064-f69e-7b7c-a11e-892ea361b47f.parquet", 1),
            ],
        )
        res = panel.verify_lake_consistency(root, datasets=["instruments"])
        self.assertTrue(res["checked"])
        self.assertEqual(res["dangling"], [])
        self.assertEqual(res["orphans"], [])


class TestBuildFromSyntheticLake(_TempRootCase):
    """合成湖端到端：schema 校验 / 财务 PIT / 行业快照 PIT / bar 写入 / screen 可跑。"""

    # 读湖依赖 polars（cnequity 环境）；CI 主链路纯 stdlib 时整类跳过
    _HAS_POLARS = True
    try:
        import polars  # noqa: F401
    except ImportError:
        _HAS_POLARS = False

    @staticmethod
    def _weekdays(n: int = 330) -> list[str]:
        from datetime import date, timedelta

        days: list[str] = []
        d = date(2023, 10, 2)
        while len(days) < n:
            if d.weekday() < 5:
                days.append(d.isoformat())
            d += timedelta(days=1)  # 日历日单调推进，周末跳过但不重算
        return days

    @classmethod
    def _write_lake(cls, root):
        """构造 16 个月 × 5 只股的合成湖（财务长表 / 行业 as_of 截面 / 估值 / 指数齐备）。"""
        import polars as pl

        main = root / "lake" / "data" / "main"
        days = cls._weekdays()
        # instruments：DEL 2024-04 退市；OUT 行业首期后在、但之后退出成分；PIT 用于非单调公告回归
        symbols = ["AAA.SZ", "BBB.SH", "DEL.SZ", "PIT.SZ", "OUT.SZ"]
        names = {"AAA.SZ": "甲公司", "BBB.SH": "乙公司", "DEL.SZ": "退市公司", "PIT.SZ": "晚公告公司", "OUT.SZ": "退群公司"}
        inst = pl.DataFrame(
            {
                "symbol": symbols,
                "name": [names[s] for s in symbols],
                "exchange": ["SZ" if s.endswith(".SZ") else "SH" for s in symbols],
                "asset_type": ["stock"] * len(symbols),
                "list_date": ["2018-01-01"] * len(symbols),
                "delist_date": [None, None, "2024-04-10", None, None],
            }
        )
        # daily_bars：330 个工作日（≥250 使 MA250 可算），价格递增；DEL 尾部停发（退市）
        rows = []
        for sym, base in (("AAA.SZ", 10.0), ("BBB.SH", 20.0), ("DEL.SZ", 5.0), ("PIT.SZ", 30.0), ("OUT.SZ", 40.0)):
            for i, d in enumerate(days):
                if sym == "DEL.SZ" and d > days[-60]:  # 尾部 60 个工作日停发（退市）
                    continue
                rows.append(
                    {
                        "symbol": sym,
                        "trade_date": d,
                        "open": base + i * 0.01,
                        "close": base + i * 0.01 + 0.02,
                        "amount": 100_000_000.0,
                    }
                )
        daily = pl.DataFrame(rows).with_columns(pl.col("trade_date").str.to_date())
        # adj_factors：恒为 1（口径比值不受影响），列名用 factor（探测目标）
        adj = pl.DataFrame(
            {
                "symbol": [r["symbol"] for r in rows],
                "trade_date": [r["trade_date"] for r in rows],
                "factor": [1.0] * len(rows),
            }
        ).with_columns(pl.col("trade_date").str.to_date())
        # valuation_metrics：对齐真实湖——没有 turnover_rate 列；AAA 2024-02 前 pe=0 占位 → None
        val = pl.DataFrame(
            {
                "symbol": [r["symbol"] for r in rows],
                "trade_date": [r["trade_date"] for r in rows],
                "pe_ttm": [0.0 if r["trade_date"] < "2024-02-01" and r["symbol"] == "AAA.SZ" else 15.0 for r in rows],
                "pb": [2.0] * len(rows),
                "total_mv": [5_000_000_000.0] * len(rows),
            }
        ).with_columns(pl.col("trade_date").str.to_date())
        # financial_statement_items：长表 + statement_type + announce_date PIT
        fin_rows = [
            # (symbol, report_period, statement_type, item_code, item_value, announce_date, consolidation)
            # AAA：2023Q4 2024-02-20 披露 → 1 月快照不可见、2/3 月可见
            ("AAA.SZ", "2023Q4", "indicator", "roe", 12.0, "2024-02-20", None),
            ("AAA.SZ", "2023Q4", "indicator", "roe", 12.0, "2024-02-20", None),  # 同值冗余行（湖重叠回补）
            ("AAA.SZ", "2023Q4", "indicator", "gross_margin", 30.0, "2024-02-20", None),
            ("AAA.SZ", "2023Q4", "indicator", "revenue_yoy", 5.0, "2024-02-20", None),
            ("AAA.SZ", "2023Q4", "indicator", "profit_yoy", 7.0, "2024-02-20", None),
            # AAA 2023Q4 报表科目（同公告日）→ 派生 net_margin 10.0 / ocf 0.6 / debt 40.0
            ("AAA.SZ", "2023Q4", "income", "revenue", 1000.0, "2024-02-20", None),
            ("AAA.SZ", "2023Q4", "income", "net_profit", 100.0, "2024-02-20", None),
            ("AAA.SZ", "2023Q4", "cashflow", "net_cash_operate", 60.0, "2024-02-20", None),
            ("AAA.SZ", "2023Q4", "balance", "total_assets", 5000.0, "2024-02-20", None),
            ("AAA.SZ", "2023Q4", "balance", "total_liabilities", 2000.0, "2024-02-20", None),
            ("AAA.SZ", "2024Q1", "indicator", "roe", 13.0, "2024-03-25", None),
            ("AAA.SZ", "2024Q1", "indicator", "gross_margin", 31.0, "2024-03-25", None),
            ("AAA.SZ", "2024Q1", "indicator", "revenue_yoy", 6.0, "2024-03-25", None),
            ("AAA.SZ", "2024Q1", "indicator", "profit_yoy", 8.0, "2024-03-25", None),
            # AAA 2024Q1 科目 → net_margin 12.0（132/1100）/ ocf 0.5（66/132）/ debt 40.0（2040/5100）
            ("AAA.SZ", "2024Q1", "income", "revenue", 1100.0, "2024-03-25", None),
            ("AAA.SZ", "2024Q1", "income", "net_profit", 132.0, "2024-03-25", None),
            ("AAA.SZ", "2024Q1", "cashflow", "net_cash_operate", 66.0, "2024-03-25", None),
            ("AAA.SZ", "2024Q1", "balance", "total_assets", 5100.0, "2024-03-25", None),
            ("AAA.SZ", "2024Q1", "balance", "total_liabilities", 2040.0, "2024-03-25", None),
            # 诱饵 1：非 indicator 表的同名 item（应被 statement_type 归属过滤——含 roe）
            ("AAA.SZ", "2024Q1", "balance", "roe", 999.0, "2024-03-25", None),
            ("AAA.SZ", "2024Q1", "income", "roe", 777.0, "2024-03-25", None),
            # 诱饵 2：非合并口径（应被 consolidation 过滤并记 gap，不得覆盖 13.0）
            ("AAA.SZ", "2024Q1", "indicator", "roe", 88.0, "2024-03-25", "parent_only"),
            ("BBB.SH", "2023Q4", "indicator", "roe", 9.0, "2024-01-10", None),
            ("BBB.SH", "2023Q4", "indicator", "revenue_yoy", 3.0, "2024-01-10", None),
            # BBB：跨表公告日错开——indicator 2024-01-10 先出、income 2024-02-15 后出。
            # 2024-01 快照只能看到 roe（net_margin 尚不可得）；2024-02 起合并（roe 不丢 + net_margin 10.0）
            ("BBB.SH", "2023Q4", "income", "revenue", 500.0, "2024-02-15", None),
            ("BBB.SH", "2023Q4", "income", "net_profit", 50.0, "2024-02-15", None),
            # PIT.SZ：公告日与报告期非单调 —— 2024Q3 在 2024-10-30 已公告，
            # 更旧的 2024Q1 却晚到 2024-12-20 才公告（湖实测 5,576/5,603 只股票非单调）
            ("PIT.SZ", "2023Q4", "indicator", "roe", 44.0, "2024-04-25", None),
            ("PIT.SZ", "2023Q4", "indicator", "revenue_yoy", 1.0, "2024-04-25", None),
            # PIT.SZ 2024Q3：只有 operate_income 没有 revenue → net_margin 走 operate_income 兜底 = 40/400
            ("PIT.SZ", "2024Q3", "indicator", "roe", 33.0, "2024-10-30", None),
            ("PIT.SZ", "2024Q3", "indicator", "revenue_yoy", 3.0, "2024-10-30", None),
            ("PIT.SZ", "2024Q3", "income", "operate_income", 400.0, "2024-10-30", None),
            ("PIT.SZ", "2024Q3", "income", "net_profit", 40.0, "2024-10-30", None),
            ("PIT.SZ", "2024Q3", "cashflow", "net_cash_operate", 20.0, "2024-10-30", None),
            ("PIT.SZ", "2024Q3", "balance", "total_assets", 800.0, "2024-10-30", None),
            ("PIT.SZ", "2024Q3", "balance", "total_liabilities", 320.0, "2024-10-30", None),
            ("PIT.SZ", "2024Q1", "indicator", "roe", 11.0, "2024-12-20", None),
            ("PIT.SZ", "2024Q1", "indicator", "revenue_yoy", 2.0, "2024-12-20", None),
        ]
        fin = pl.DataFrame(
            [
                {
                    "symbol": s,
                    "report_period": rp,
                    "statement_type": st,
                    "item_code": code,
                    "item_value": v,
                    "announce_date": a,
                    "consolidation": c,
                    "vintage_kind": None,
                }
                for (s, rp, st, code, v, a, c) in fin_rows
            ],
            schema_overrides={"vintage_kind": pl.Utf8},
        ).with_columns(pl.col("announce_date").str.to_date())
        # industry_members：真实 schema（as_of_date 月度截面 + classification_system/l2_code）。
        # 故意按 as_of_date 倒序写入并混入非 sw 诱饵行——旧实现依赖 parquet 行序 last-wins，
        # 会被打乱；快照直取实现只认每个 as_of 自己的行。
        ind_rows = [
            # (symbol, classification_system, l2_code, as_of_date)
            ("AAA.SZ", "sw", "801080", "2024-06-30"),   # 2024-06-30 起回电子
            ("BBB.SH", "sw", "801780", "2024-06-30"),
            ("PIT.SZ", "sw", "801080", "2024-06-30"),
            ("DEL.SZ", "sw", "801080", "2024-06-30"),
            ("AAA.SZ", "sw", "801150", "2024-02-29"),   # 2024-02-29 起医药
            ("BBB.SH", "sw", "801780", "2024-02-29"),
            ("PIT.SZ", "sw", "801080", "2024-02-29"),
            ("DEL.SZ", "sw", "801080", "2024-02-29"),
            # OUT.SZ 只在 2023-12-31 截面里 → 之后应无行业映射（退群不留映射）
            ("OUT.SZ", "sw", "801080", "2023-12-31"),
            ("AAA.SZ", "sw", "801080", "2023-12-31"),
            ("BBB.SH", "sw", "801780", "2023-12-31"),
            ("PIT.SZ", "sw", "801080", "2023-12-31"),
            ("DEL.SZ", "sw", "801080", "2023-12-31"),
            ("AAA.SZ", "citic", "CI999", "2024-02-29"),  # 非 sw 诱饵：应被 classification_system 过滤
        ]
        ind = pl.DataFrame(
            [
                {
                    "symbol": s,
                    "classification_system": cs,
                    "l1_name": None,
                    "l2_name": None,
                    "l2_code": code,
                    "as_of_date": d,
                }
                for (s, cs, code, d) in ind_rows
            ],
            schema_overrides={"l1_name": pl.Utf8, "l2_name": pl.Utf8},
        ).with_columns(pl.col("as_of_date").str.to_date())
        # corporate_actions：现金分红（cash_dividend 元/股，ex_date 除权日）+ 送转诱饵行
        ca = pl.DataFrame(
            [
                {"symbol": s, "ex_date": d, "action_type": at, "cash_dividend": v}
                for s, d, at, v in [
                    ("AAA.SZ", "2023-12-15", "cash_dividend", 0.2),   # 覆盖起点（窗口完整起点由此定）
                    ("AAA.SZ", "2024-06-14", "cash_dividend", 0.5),
                    ("AAA.SZ", "2024-06-14", "bonus", 0.0),           # 送转行：不计入股息
                    ("AAA.SZ", "2024-12-20", "cash_dividend", 0.25),
                    ("BBB.SH", "2024-01-05", "cash_dividend", 0.3),
                ]
            ]
        ).with_columns(pl.col("ex_date").str.to_date())
        # index_bars：基准（同交易日）
        bench = pl.DataFrame(
            {
                "symbol": ["000300.SH"] * len(days),
                "trade_date": days,
                "open": [3000.0 + i for i in range(len(days))],
                "close": [3010.0 + i for i in range(len(days))],
            }
        ).with_columns(pl.col("trade_date").str.to_date())

        for name, df in (
            ("instruments", inst),
            ("daily_bars", daily),
            ("adj_factors", adj),
            ("valuation_metrics", val),
            ("financial_statement_items", fin),
            ("corporate_actions", ca),
            ("industry_members", ind),
            ("index_bars", bench),
        ):
            (main / name).mkdir(parents=True, exist_ok=True)
            df.write_parquet(main / name / "part-0.parquet")
        return root, days

    def _build(self):
        from pathlib import Path

        tmp = Path(self._tmp)
        root = tmp / "lake_root"
        root.mkdir(parents=True, exist_ok=True)
        _, days = self._write_lake(root)
        out_db = tmp / "panel.sqlite"
        summary = panel.build(root, out_db, bench_symbol="000300.SH")
        return out_db, summary, days

    @unittest.skipUnless(_HAS_POLARS, "读湖需要 polars（cnequity 环境）")
    def test_build_end_to_end(self):
        out_db, summary, days = self._build()
        self.assertEqual(summary["snapshots"], 16)  # 2023-10 起 330 个工作日 ≈ 16 个完整月
        self.assertEqual(summary["coverage"][0], days[0])
        # gap 显式记录湖固有限制：turnover_rate 缺列 / 剔除 1 条非合并口径 / 行业无中文名 /
        # 分红只覆盖合成数据 2023-12-15 起（12 个月窗口完整性约束）；四个财务指标已接上 → 不再报缺指标
        gaps = summary["gaps"]
        self.assertEqual(len(gaps), 4, gaps)
        self.assertTrue(any("turnover_rate" in g for g in gaps))
        self.assertTrue(any("dividend_yield" in g and "corporate_actions" in g for g in gaps))
        self.assertTrue(any("consolidated" in g for g in gaps))
        self.assertTrue(any("industry" in g and "l2_code" in g for g in gaps))
        self.assertFalse(any("置 None" in g and "net_margin" in g for g in gaps))

        # 快照行：与 store.load_snapshot 同构读回
        conn = store.connect(out_db)
        all_dates = store.list_dates(conn)
        self.assertEqual(all_dates, sorted(all_dates))  # 升序
        self.assertEqual(all_dates[0], "2023-10-31")
        self.assertEqual(len(all_dates), 16)
        mid = next(d for d in all_dates if d.startswith("2024-02"))  # 2024 闰年 → 02-29

        def rows_at(d):
            return {r["code"]: r for r in store.load_snapshot(conn, d)}

        # 2024-01-31：AAA 财报 2024-02-20 才披露 → roe 不可见（PIT）；pe=0 占位 → None
        jan = rows_at("2024-01-31")
        self.assertIn("AAA.SZ", jan)
        self.assertIn("DEL.SZ", jan)  # 退市股保留（防幸存者偏差）
        aaa = jan["AAA.SZ"]
        self.assertEqual(aaa["metrics"]["data_source"], "cnequity_panel")
        self.assertIsNone(aaa["metrics"]["pe_ttm"])
        self.assertIsNone(aaa["metrics"]["roe"])  # 首期尚未披露 / 更早报告期未构造
        self.assertIsNone(aaa["metrics"]["net_margin"])  # 派生指标同样 PIT：未公告 → None
        self.assertIsNone(aaa["metrics"]["dividend_yield"])  # 12 个月窗口早于分红覆盖起点 → None
        self.assertIsNone(aaa["metrics"]["close_to_ma250"])  # 首期 ~22 日 < 250 → 次新走 trend 缺失分支
        self.assertEqual(aaa["industry"], "801080")  # 2023-12-31 截面（电子）
        self.assertEqual(aaa["metrics"]["market_cap"], 5_000_000_000.0)

        # 2024-02-29：AAA 可见 2023Q4（roe 12.0）；行业切到 2024-02-29 截面的医药
        feb = rows_at(mid)
        m_feb = feb["AAA.SZ"]["metrics"]
        self.assertEqual(m_feb["pe_ttm"], 15.0)
        self.assertEqual(m_feb["roe"], 12.0)
        self.assertEqual(m_feb["gross_margin"], 30.0)
        self.assertEqual(m_feb["revenue_yoy"], 5.0)
        self.assertEqual(m_feb["profit_yoy"], 7.0)
        # 同日公告的 income/cashflow/balance 科目 → 派生三指标
        self.assertAlmostEqual(m_feb["net_margin"], 10.0)          # 100 / 1000 × 100
        self.assertAlmostEqual(m_feb["ocf_to_netprofit"], 0.6)     # 60 / 100
        self.assertAlmostEqual(m_feb["debt_ratio"], 40.0)          # 2000 / 5000 × 100
        self.assertIsNone(m_feb["dividend_yield"])                 # 窗口不完整
        self.assertEqual(feb["AAA.SZ"]["industry"], "801150")
        # 2024Q1 尚未公告（2024-03-25）→ 不得到 13.0
        self.assertEqual(feb["AAA.SZ"]["metrics"]["roe"], 12.0)
        # BBB：indicator 2024-01-10 先出、income 2024-02-15 后出 → 1 月只有 roe，2 月合并（roe 不丢 + net_margin）
        self.assertEqual(jan["BBB.SH"]["metrics"]["roe"], 9.0)
        self.assertIsNone(jan["BBB.SH"]["metrics"]["net_margin"])
        self.assertEqual(feb["BBB.SH"]["metrics"]["roe"], 9.0)
        self.assertAlmostEqual(feb["BBB.SH"]["metrics"]["net_margin"], 10.0)  # 50 / 500 × 100
        self.assertIsNone(feb["BBB.SH"]["metrics"]["ocf_to_netprofit"])       # 无 cashflow 科目

        # 2024-03-29：AAA 取 2024Q1 roe 13.0 —— 不是 balance/income 的 roe 诱饵 999/777、也不是 parent_only 88
        mar = rows_at(next(d for d in all_dates if d.startswith("2024-03")))
        self.assertEqual(mar["AAA.SZ"]["metrics"]["roe"], 13.0)
        self.assertEqual(mar["AAA.SZ"]["metrics"]["gross_margin"], 31.0)
        self.assertAlmostEqual(mar["AAA.SZ"]["metrics"]["net_margin"], 12.0)      # 132 / 1100 × 100
        self.assertAlmostEqual(mar["AAA.SZ"]["metrics"]["ocf_to_netprofit"], 0.5)  # 66 / 132
        self.assertAlmostEqual(mar["AAA.SZ"]["metrics"]["debt_ratio"], 40.0)      # 2040 / 5100 × 100
        self.assertEqual(mar["AAA.SZ"]["industry"], "801150")

        # 2024-07-31：AAA 行业切回 2024-06-30 截面的电子（验证多期截面对齐）
        jul = rows_at(next(d for d in all_dates if d.startswith("2024-07")))
        self.assertEqual(jul["AAA.SZ"]["industry"], "801080")
        # OUT.SZ 只在 2023-12-31 截面出现 → 后续快照行业应为 None（退群不残留）
        self.assertEqual(jan["OUT.SZ"]["industry"], "801080")
        self.assertIsNone(feb["OUT.SZ"]["industry"])

        # 末尾快照：AAA MA250 可算；DEL 退市后不进快照
        last = rows_at(all_dates[-1])
        self.assertEqual(last["AAA.SZ"]["metrics"]["roe"], 13.0)
        self.assertIsNotNone(last["AAA.SZ"]["metrics"]["close_to_ma250"])  # 尾期 ≥250 日 → 年线可算
        self.assertNotIn("DEL.SZ", last)  # 退市后不进快照

        # ---- 审查意见 1 回归：非单调公告序不得提前 break ----
        # PIT.SZ：2024-10-30 已公告 2024Q3（roe 33），2024-12-20 才补公告更旧的 2024Q1（roe 11）
        sep = rows_at(next(d for d in all_dates if d.startswith("2024-09")))
        oct_ = rows_at(next(d for d in all_dates if d.startswith("2024-10")))
        dec = rows_at(next(d for d in all_dates if d.startswith("2024-12")))
        nov = rows_at(next(d for d in all_dates if d.startswith("2024-11")))
        self.assertEqual(sep["PIT.SZ"]["metrics"]["roe"], 44.0)   # 2024Q3 公告前 → 2023Q4
        self.assertEqual(oct_["PIT.SZ"]["metrics"]["roe"], 33.0)   # 已公告的 2024Q3 必须取到
        self.assertEqual(oct_["PIT.SZ"]["metrics"]["revenue_yoy"], 3.0)
        self.assertEqual(dec["PIT.SZ"]["metrics"]["roe"], 33.0)    # 晚公告旧报告期不覆盖更新报告期
        # PIT.SZ 2024Q3 只有 operate_income：net_margin 走 operate_income 兜底（40/400），ocf 0.5，debt 40
        self.assertAlmostEqual(oct_["PIT.SZ"]["metrics"]["net_margin"], 10.0)
        self.assertAlmostEqual(oct_["PIT.SZ"]["metrics"]["ocf_to_netprofit"], 0.5)
        self.assertAlmostEqual(oct_["PIT.SZ"]["metrics"]["debt_ratio"], 40.0)

        # ---- 股息率：窗口完整性 + TTM 口径 ----
        # corporate_actions 覆盖起点 2023-12-15；快照 d 的窗口起点 d-365 必须 ≥ 覆盖起点
        self.assertIsNone(nov["AAA.SZ"]["metrics"]["dividend_yield"])   # 2024-11-29 窗口起点 2023-11-30 → 不完整
        self.assertIsNone(oct_["AAA.SZ"]["metrics"]["dividend_yield"])
        # 2024-12-31：窗口 (2024-01-01, 2024-12-31]
        c_aaa = dec["AAA.SZ"]["metrics"]["close"]
        self.assertAlmostEqual(
            dec["AAA.SZ"]["metrics"]["dividend_yield"], round((0.5 + 0.25) / c_aaa * 100, 3)
        )  # 2023-12-15 的 0.2 在窗口外；bonus 行不计
        c_bbb = dec["BBB.SH"]["metrics"]["close"]
        self.assertAlmostEqual(
            dec["BBB.SH"]["metrics"]["dividend_yield"], round(0.3 / c_bbb * 100, 3)
        )
        self.assertEqual(dec["PIT.SZ"]["metrics"]["dividend_yield"], 0.0)  # 窗口完整、无分红 → 0.0
        # 末尾快照 2025-01-03：窗口 (2024-01-03, 2025-01-03] → AAA 仍是 0.75
        c_last = last["AAA.SZ"]["metrics"]["close"]
        self.assertAlmostEqual(
            last["AAA.SZ"]["metrics"]["dividend_yield"], round(0.75 / c_last * 100, 3)
        )
        # 面板 48 快照下该函数的全局一致性另由真实湖复核脚本核对（见 BACKLOG）
        conn.close()

        # bar/bench
        pconn = panel.connect_panel(out_db)
        bars = panel.load_bars(pconn, ["AAA.SZ"])
        self.assertGreater(len(bars["AAA.SZ"]), 0)
        self.assertGreater(len(panel.load_bench(pconn)), 0)
        pconn.close()

    @unittest.skipUnless(_HAS_POLARS, "读湖需要 polars（cnequity 环境）")
    def test_build_rejects_missing_column(self):
        import tempfile
        from pathlib import Path

        import polars as pl

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "lake_root"
            (root / "lake" / "data" / "main" / "instruments").mkdir(parents=True)
            pl.DataFrame({"symbol": ["A.SZ"], "name": ["a"]}).write_parquet(
                root / "lake" / "data" / "main" / "instruments" / "p.parquet"
            )
            with self.assertRaises(panel.PanelError):
                panel.build(root, Path(tmp) / "p.sqlite")

    @unittest.skipUnless(_HAS_POLARS, "读湖需要 polars（cnequity 环境）")
    def test_normalize_financials_conflict_is_deterministic_and_logged(self):
        """同 (symbol, announce, report) 指标值冲突：不依赖行序，取确定较大值并记 gap。"""
        import polars as pl

        df = pl.DataFrame(
            [
                {"symbol": "X.SZ", "report_period": "2024Q1", "announce_date": "2024-04-20", "item_code": "roe", "item_value": 9.0},
                {"symbol": "X.SZ", "report_period": "2024Q1", "announce_date": "2024-04-20", "item_code": "roe", "item_value": 5.0},
                {"symbol": "X.SZ", "report_period": "2024Q1", "announce_date": "2024-04-20", "item_code": "gross_margin", "item_value": 20.0},
            ]
        )
        gaps: list[str] = []
        facts = panel._normalize_financials(df, {"roe": "roe", "gross_margin": "gross_margin"}, "item_code", "item_value", gaps)
        self.assertEqual(len(facts), 1)
        self.assertEqual(facts[0][3]["roe"], 9.0)  # 与行序无关的确定性取值
        self.assertEqual(facts[0][3]["gross_margin"], 20.0)
        self.assertEqual(len(gaps), 1)
        self.assertIn("冲突 1 组", gaps[0])
        # 同值冗余不记 gap
        gaps2: list[str] = []
        df2 = df.filter((pl.col("item_value") == 9.0) | (pl.col("item_code") == "gross_margin"))
        facts2 = panel._normalize_financials(df2, {"roe": "roe", "gross_margin": "gross_margin"}, "item_code", "item_value", gaps2)
        self.assertEqual(facts2[0][3]["roe"], 9.0)
        self.assertEqual(gaps2, [])

    @unittest.skipUnless(_HAS_POLARS, "读湖需要 polars（cnequity 环境）")
    def test_valuation_turnover_gap_only_when_column_missing(self):
        """valuation_metrics 有 turnover_rate 就不再误报 gap，且值进入索引。"""
        import tempfile
        from pathlib import Path

        import polars as pl

        def make(root: Path, with_turnover: bool) -> Path:
            d = root / "lake" / "data" / "main" / "valuation_metrics"
            d.mkdir(parents=True, exist_ok=True)
            data = {
                "symbol": ["A.SZ"],
                "trade_date": pl.Series(["2024-01-02"]).str.to_date(),
                "pe_ttm": [10.0],
                "pb": [1.5],
                "total_mv": [1e9],
            }
            if with_turnover:
                data["turnover_rate"] = [2.5]
            pl.DataFrame(data).write_parquet(d / "p.parquet")
            return root

        with tempfile.TemporaryDirectory() as tmp:
            r1 = make(Path(tmp) / "a", True)
            g1: list[str] = []
            idx1 = panel._preload_valuation(r1, g1)
            self.assertEqual(g1, [])
            self.assertEqual(idx1["2024-01-02"]["A.SZ"]["turnover_rate"], 2.5)

            r2 = make(Path(tmp) / "b", False)
            g2: list[str] = []
            idx2 = panel._preload_valuation(r2, g2)
            self.assertEqual(len(g2), 1)
            self.assertIn("turnover_rate", g2[0])
            self.assertIsNone(idx2["2024-01-02"]["A.SZ"]["turnover_rate"])


class TestResearchPanelReplay(TestBuildFromSyntheticLake):
    """research --panel 离线重放：面板库 → screen → forward_excess → evaluate_all。

    合成湖 16 期样本不够出数——这里验证的是管线本身能跑通（gate 拒绝也是正确行为），
    真实出数等正式湖面板（C4）。
    """

    _HAS_POLARS = TestBuildFromSyntheticLake._HAS_POLARS

    @unittest.skipUnless(_HAS_POLARS, "读湖需要 polars（cnequity 环境）")
    def test_cli_research_with_panel(self):
        import argparse
        from pathlib import Path

        tmp = Path(self._tmp)
        root = tmp / "lake_root"
        root.mkdir(parents=True)
        self._write_lake(root)
        out_db = tmp / "panel.sqlite"
        panel.build(root, out_db, bench_symbol="000300.SH")

        from lt_screener import cli

        args = argparse.Namespace(
            rules=str(Path(__file__).resolve().parents[1] / "config" / "rules.json"),
            db=None,
            out=str(tmp / "out"),
            min_days=2,
            min_names=2,
            min_years=2,
            horizons="2,5",
            holding=2,
            period=5,
            min_periods=2,
            top_n=2,
            samples=3,
            seed=42,
            alpha=0.05,
            benchmark="sh000985",
            max_codes=50,
            days=400,
            deadline=30.0,
            no_fetch=False,
            sample_plan=None,
            panel=str(out_db),
        )
        rc = cli.cmd_research(args)
        self.assertEqual(rc, 0)
        report = (tmp / "out" / "research" / "研究检验.md").read_text(encoding="utf-8")
        self.assertIn("研究检验", report)
        # 合成湖无股息数据 → 股东回报零覆盖：报告须披露剔除与生效权重（审查意见 3/4）
        self.assertIn("权重口径", report)
        self.assertIn("股东回报", report)
        self.assertIn("随机参数基线（3 维权重随机采样）", report)

    @unittest.skipUnless(_HAS_POLARS, "读湖需要 polars（cnequity 环境）")
    def test_cli_research_rejects_sample_plan_with_panel(self):
        import argparse
        from pathlib import Path

        tmp = Path(self._tmp)
        out_db = tmp / "panel.sqlite"
        out_db.write_text("placeholder")  # 只验参数校验，不真正 build

        from lt_screener import cli

        args = argparse.Namespace(
            rules=str(Path(__file__).resolve().parents[1] / "config" / "rules.json"),
            db=None,
            out=str(tmp / "out"),
            min_days=2,
            min_names=2,
            min_years=2,
            horizons="2,5",
            holding=2,
            period=5,
            min_periods=2,
            top_n=2,
            samples=3,
            seed=42,
            alpha=0.05,
            benchmark="sh000985",
            max_codes=50,
            days=400,
            deadline=30.0,
            no_fetch=False,
            sample_plan=str(tmp / "plan.json"),
            panel=str(out_db),
        )
        (tmp / "plan.json").write_text("{}", encoding="utf-8")
        rc = cli.cmd_research(args)
        self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
