"""历史面板（panel.py）测试。

- 纯 stdlib 部分（面板库读写/快照日选择）任何环境都跑；
- build（读湖）需要 polars：importorskip——CI 主链路无该依赖时跳过，
  本地 cnequity 环境（.cne-venv）跑全量。
"""

from __future__ import annotations

import json
import sqlite3
import unittest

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


class _TempRootCase(unittest.TestCase):
    """Windows 上 sqlite close 后文件锁偶有延迟释放，rmtree 容忍失败的临时目录基类。"""

    def setUp(self):
        import shutil
        import tempfile

        self._tmp = tempfile.mkdtemp(prefix="panel-test-")
        self.addCleanup(shutil.rmtree, self._tmp, True)


class TestBuildFromSyntheticLake(_TempRootCase):
    """合成湖端到端：schema 校验 / PIT 对齐 / bar 写入 / screen 可跑。"""

    # 读湖依赖 polars（cnequity 环境）；CI 主链路纯 stdlib 时整类跳过
    _HAS_POLARS = True
    try:
        import polars  # noqa: F401
    except ImportError:
        _HAS_POLARS = False

    @unittest.skipUnless(_HAS_POLARS, "读湖需要 polars（cnequity 环境）")
    def _write_lake(self, root):
        """构造 3 个月 × 3 只股的最小湖（财务/估值/行业/指数齐备）。"""
        import polars as pl

        main = root / "lake" / "data" / "main"
        # instruments：含一只 2024-04 退市的股（面板仍应包含其历史）
        inst = pl.DataFrame(
            {
                "symbol": ["AAA.SZ", "BBB.SH", "DEL.SZ"],
                "name": ["甲公司", "乙公司", "退市公司"],
                "exchange": ["SZ", "SH", "SZ"],
                "asset_type": ["stock", "stock", "stock"],
                "list_date": ["2018-01-01", "2018-01-01", "2015-01-01"],
                "delist_date": [None, None, "2024-04-10"],
            }
        )
        # daily_bars：330 个工作日（≥250 使 MA250 可算），价格递增；DEL 尾部停发（退市）
        from datetime import date, timedelta

        days = []
        d = date(2023, 10, 2)
        while len(days) < 330:
            if d.weekday() < 5:
                days.append(d.isoformat())
            d += timedelta(days=1)  # 日历日单调推进，周末跳过但不重算
        rows = []
        for sym, base in (("AAA.SZ", 10.0), ("BBB.SH", 20.0), ("DEL.SZ", 5.0)):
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
            {"symbol": r["symbol"], "trade_date": r["trade_date"], "factor": 1.0}
            for r in rows
        ).head(0)
        adj = pl.DataFrame(
            {
                "symbol": [r["symbol"] for r in rows],
                "trade_date": [r["trade_date"] for r in rows],
                "factor": [1.0] * len(rows),
            }
        ).with_columns(pl.col("trade_date").str.to_date())
        # valuation_metrics：AAA 3 月起 PE 才可读（前两月 pe=0 占位 → None）
        val = pl.DataFrame(
            {
                "symbol": [r["symbol"] for r in rows],
                "trade_date": [r["trade_date"] for r in rows],
                "pe_ttm": [0.0 if r["trade_date"] < "2024-02-01" and r["symbol"] == "AAA.SZ" else 15.0 for r in rows],
                "pb": [2.0] * len(rows),
                "total_mv": [5_000_000_000.0] * len(rows),
                "turnover_rate": [1.5] * len(rows),
            }
        ).with_columns(pl.col("trade_date").str.to_date())
        # financial_statement_items：宽格式 + announce_date PIT
        # AAA 的 2023Q4 财报 2024-02-20 披露 → 1 月快照不可见、2/3 月可见
        fin = pl.DataFrame(
            {
                "symbol": ["AAA.SZ", "AAA.SZ", "BBB.SH"],
                "announce_date": ["2024-02-20", "2024-03-25", "2024-01-10"],
                "report_date": ["2023-12-31", "2024-02-29", "2023-12-31"],
                "roe": [12.0, 13.0, 9.0],
                "gross_margin": [30.0, 31.0, 25.0],
                "net_margin": [10.0, 11.0, 8.0],
                "revenue_yoy": [5.0, 6.0, 3.0],
                "profit_yoy": [7.0, 8.0, 4.0],
                "ocf_to_netprofit": [1.2, 1.1, 0.9],
                "debt_ratio": [40.0, 41.0, 55.0],
            }
        ).with_columns(pl.col("announce_date").str.to_date(), pl.col("report_date").str.to_date())
        # industry_members：AAA 2 月起改行业（检验区间状态）
        ind = pl.DataFrame(
            {
                "symbol": ["AAA.SZ", "AAA.SZ", "BBB.SH"],
                "industry": ["电子", "医药", "银行"],
                "entry_date": ["2018-01-01", "2024-02-01", "2018-01-01"],
                "exit_date": ["2024-02-01", None, None],
            }
        ).with_columns(pl.col("entry_date").str.to_date(), pl.col("exit_date").str.to_date())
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
            ("industry_members", ind),
            ("index_bars", bench),
        ):
            (main / name).mkdir(parents=True, exist_ok=True)
            df.write_parquet(main / name / "part-0.parquet")
        return root, days

    @unittest.skipUnless(_HAS_POLARS, "读湖需要 polars（cnequity 环境）")
    def test_build_end_to_end(self):
        from pathlib import Path

        tmp = self._tmp
        root = Path(tmp) / "lake_root"
        root.mkdir(parents=True)
        _, days = self._write_lake(root)
        out_db = Path(tmp) / "panel.sqlite"
        summary = panel.build(root, out_db, bench_symbol="000300.SH")
        self.assertEqual(len(summary["gaps"]), 0)
        self.assertEqual(summary["snapshots"], 16)  # 2023-10 起 330 个工作日 ≈ 16 个完整月
        self.assertEqual(summary["coverage"][0], days[0])

        # 快照行：与 store.load_snapshot 同构读回
        conn = store.connect(out_db)
        all_dates = store.list_dates(conn)
        self.assertEqual(all_dates, sorted(all_dates))  # 升序
        first, last = all_dates[0], all_dates[-1]
        self.assertEqual(first, "2023-10-31")
        mid = next(d for d in all_dates if d.startswith("2024-02"))  # 2024 闰年 → 02-29
        jan = store.load_snapshot(conn, first)
        codes = {r["code"] for r in jan}
        self.assertIn("AAA.SZ", codes)
        self.assertIn("DEL.SZ", codes)  # 退市股保留（防幸存者偏差）
        aaa = next(r for r in jan if r["code"] == "AAA.SZ")
        m = aaa["metrics"]
        self.assertEqual(m["data_source"], "cnequity_panel")
        self.assertIsNone(m["pe_ttm"])  # 2024-02 前 pe_ttm=0 占位 → None
        self.assertIsNone(m["roe"])  # 财报 2024-02-20 披露 → 首期不可见（PIT）
        self.assertIsNone(m["close_to_ma250"])  # 首期只有 ~22 日历史 < 250 → 次新走 trend 缺失分支
        self.assertEqual(aaa["industry"], "电子")  # 行业变更前（行顶层，与主链路 assemble_rows 一致）
        self.assertEqual(m["market_cap"], 5_000_000_000.0)

        feb = store.load_snapshot(conn, mid)
        aaa_f = next(r for r in feb if r["code"] == "AAA.SZ")
        self.assertEqual(aaa_f["metrics"]["pe_ttm"], 15.0)
        self.assertEqual(aaa_f["metrics"]["roe"], 12.0)  # 2024-02-20 披露的 2023Q4
        self.assertEqual(aaa_f["industry"], "医药")  # 2024-02-01 起改行业
        mar = store.load_snapshot(conn, last)
        aaa_m = next(r for r in mar if r["code"] == "AAA.SZ")
        self.assertEqual(aaa_m["metrics"]["roe"], 13.0)  # 2024-03-25 披露的 2024Q1
        self.assertIsNotNone(aaa_m["metrics"]["close_to_ma250"])  # 尾期 ≥250 日 → 年线可算
        self.assertNotIn("DEL.SZ", {r["code"] for r in mar})  # 退市后不进快照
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


class TestResearchPanelReplay(TestBuildFromSyntheticLake):
    """research --panel 离线重放：面板库 → screen → forward_excess → evaluate_all。

    合成湖 3 期样本不够出数——这里验证的是管线本身能跑通（gate 拒绝也是正确行为），
    真实出数等正式湖面板（C4）。
    """

    _HAS_POLARS = TestBuildFromSyntheticLake._HAS_POLARS

    @unittest.skipUnless(_HAS_POLARS, "读湖需要 polars（cnequity 环境）")
    def test_cli_research_with_panel(self):
        import argparse
        import tempfile
        from pathlib import Path

        tmp = Path(self._tmp)
        root = tmp / "lake_root"
        root.mkdir(parents=True)
        self._write_lake(root)
        out_db = tmp / "panel.sqlite"
        panel.build(root, out_db, bench_symbol="000300.SH")

        from lt_screener import cli, rules as rules_mod
        from lt_screener.engine import load_rules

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
