"""模拟账本单元测试（纯标准库，离线，用合成行情）。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from lt_screener import constraints, paper, store  # noqa: E402
from lt_screener.paper import PaperError  # noqa: E402

CFG = {
    "initial_capital": 1_000_000,
    "max_positions": 3,
    "max_weight": 0.5,
    "cash_buffer": 0.05,
    "enter_rank": 3,
    "exit_rank": 5,
    "lot_size": 100,
    "commission_rate": 0.00025,
    "commission_min": 5.0,
    "stamp_tax_rate": 0.0005,
    "transfer_fee_rate": 0.00001,
    "slippage": 0.0,
    "limit_tolerance": 0.3,
}


def _row(code: str, name: str, close: float, pct: float = 0.0, amount: float = 1e8, **extra) -> dict:
    m = {"close": close, "pct": pct, "amount": amount}
    m.update(extra)
    return {"code": code, "name": name, "metrics": m}


def _cand(code: str, name: str, score: float = 50.0) -> dict:
    return {"code": code, "name": name, "score": score}


def _result(cands: list[dict], rejected: list[dict] | None = None) -> dict:
    return {"candidates": cands, "rejected": rejected or []}


class TestConstraints(unittest.TestCase):
    def test_limit_pct_by_board(self) -> None:
        self.assertEqual(paper.limit_pct("600519", "贵州茅台"), 0.10)
        self.assertEqual(paper.limit_pct("000001", "平安银行"), 0.10)
        self.assertEqual(paper.limit_pct("300750", "宁德时代"), 0.20)
        self.assertEqual(paper.limit_pct("688981", "中芯国际"), 0.20)
        self.assertEqual(paper.limit_pct("920000", "北交所股"), 0.30)
        self.assertEqual(paper.limit_pct("600001", "*ST海航"), 0.05)

    def test_trade_fee(self) -> None:
        # 10 万买入：佣金 25 + 过户费 1 = 26；卖出另加印花税 50 = 76
        self.assertAlmostEqual(paper.trade_fee(100_000, "buy", CFG), 26.0, places=2)
        self.assertAlmostEqual(paper.trade_fee(100_000, "sell", CFG), 76.0, places=2)
        # 小额触发最低佣金 5 元
        self.assertAlmostEqual(paper.trade_fee(1_000, "buy", CFG), 5.01, places=2)

    def test_limit_price_decimal_exact(self) -> None:
        """精确到分的限价：浮点 1.15×1.1=1.2649999… 会错订成 1.26，交易所口径是 1.27。"""
        self.assertEqual(paper.limit_price(1.15, "600000", "浦发银行", "up"), 1.27)
        self.assertEqual(paper.limit_price(10.00, "600000", "浦发银行", "up"), 11.00)
        self.assertEqual(paper.limit_price(10.00, "600000", "浦发银行", "down"), 9.00)
        self.assertEqual(paper.limit_price(100.00, "300750", "宁德时代", "up"), 120.00)
        self.assertEqual(paper.limit_price(100.00, "688981", "中芯国际", "down"), 80.00)
        self.assertEqual(paper.limit_price(2.01, "600001", "*ST海航", "up"), 2.11)    # 2.1105 → 2.11
        self.assertEqual(paper.limit_price(2.01, "600001", "*ST海航", "down"), 1.91)  # 1.9095 → 1.91
        self.assertEqual(paper.limit_price(10.00, "920000", "北交所股", "up"), 13.00)

    def test_corporate_action_factor(self) -> None:
        # 10 送 10：原始价 10→5，前复权价 10→10（复权序列不因送转跳变）→ k=2
        self.assertAlmostEqual(paper.corporate_action_factor(10.0, 10.0, 5.0, 10.0), 2.0, places=6)
        # 无除权、纯涨跌：两序列同比例 → k=1
        self.assertAlmostEqual(paper.corporate_action_factor(10.0, 10.0, 12.0, 12.0), 1.0, places=6)
        # 缺数据不硬算
        self.assertIsNone(paper.corporate_action_factor(10.0, 0.0, 10.0, 10.0))
        self.assertIsNone(paper.corporate_action_factor(None, 10.0, 10.0, 10.0))


class TestLedger(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn = paper.connect(Path(self.tmp.name) / "paper.db")
        paper.init_account(self.conn, 1_000_000, "2026-12-25")

    def tearDown(self) -> None:
        # Windows 下未关闭的 sqlite 连接会占用文件，导致临时目录清理失败
        self.conn.close()

    def _rebalance(self, date: str, result: dict, rows: list[dict], **kw) -> dict:
        return paper.rebalance(self.conn, result, rows, date, CFG, **kw)

    def test_first_rebalance_buys_top_slots(self) -> None:
        rows = [_row(c, f"股{c}", 10.0 * i) for i, c in enumerate(["600001", "600002", "600003", "600004", "600005"], 1)]
        cands = [_cand(r["code"], r["name"]) for r in rows]
        s = self._rebalance("2026-12-25", _result(cands), rows)
        self.assertEqual(s["positions"], 3)
        self.assertEqual([b["code"] for b in s["buys"]], ["600001", "600002", "600003"])
        self.assertEqual(s["sells"], [])
        self.assertEqual(len(s["events"]), 0)
        # 记录的交易与持仓一致，且现金 + 市值 = 总资产
        codes = {r["code"] for r in self.conn.execute("SELECT code FROM positions").fetchall()}
        self.assertEqual(codes, {"600001", "600002", "600003"})
        self.assertAlmostEqual(s["cash"] + s["market_value"], s["equity"], places=3)
        self.assertLess(s["nav"], 1.0)  # 只扣了费用，尚未有行情变动
        self.assertGreater(s["cash"], 0)
        # 现金缓冲：剩余现金 >= 总资产 * 5%
        self.assertGreaterEqual(s["cash"], s["equity"] * 0.05 - 1)
        # 账户表里的现金必须同步落库，否则下次调仓会拿旧现金重复买入
        acct_cash = self.conn.execute("SELECT cash FROM account WHERE id = 1").fetchone()["cash"]
        self.assertAlmostEqual(acct_cash, s["cash"], places=2)
        # 每笔买入都是 100 股整数倍
        for b in s["buys"]:
            self.assertEqual(b["qty"] % 100, 0)
            self.assertGreaterEqual(b["fee"], 5.0)

    def test_buffer_band_sell_and_buy(self) -> None:
        codes = [f"60000{i}" for i in range(1, 7)]
        rows = [_row(c, f"股{i}", 10.0 * i) for i, c in enumerate(codes, 1)]
        self._rebalance("2026-12-25", _result([_cand(r["code"], r["name"]) for r in rows]), rows)

        # 次日：A 跌到第 6（>退出线5）应卖；C 在第 4 名（缓冲带内）应留；D 第 2 名应买
        order = ["600002", "600004", "600006", "600003", "600005", "600001"]
        by = {r["code"]: r for r in rows}
        cands = [_cand(c, by[c]["name"]) for c in order]
        s = self._rebalance("2026-12-28", _result(cands), rows)
        self.assertEqual([x["code"] for x in s["sells"]], ["600001"])
        self.assertIn("排名跌至 6", s["sells"][0]["reason"])
        self.assertEqual([b["code"] for b in s["buys"]], ["600004"])  # 只剩 1 个空位
        held = {r["code"] for r in self.conn.execute("SELECT code FROM positions").fetchall()}
        self.assertEqual(held, {"600002", "600003", "600004"})
        self.assertEqual(len(self.conn.execute("SELECT * FROM nav").fetchall()), 2)
        # 第二次调仓后账户现金与记账一致，且不会因为旧现金被重复使用而变成负数
        acct_cash = self.conn.execute("SELECT cash FROM account WHERE id = 1").fetchone()["cash"]
        self.assertAlmostEqual(acct_cash, s["cash"], places=2)
        self.assertGreater(s["cash"], 0)

    def test_rejected_holding_is_cleared(self) -> None:
        rows = [_row("600001", "甲", 10.0), _row("600002", "乙", 20.0)]
        self._rebalance("2026-12-25", _result([_cand("600001", "甲"), _cand("600002", "乙")]), rows)
        s = self._rebalance(
            "2026-12-28",
            _result([_cand("600002", "乙")], rejected=[{"code": "600001", "name": "甲", "reasons": ["ST风险"]}]),
            rows,
        )
        self.assertEqual([x["code"] for x in s["sells"]], ["600001"])
        self.assertIn("排雷剔除", s["sells"][0]["reason"])
        self.assertIn("ST风险", s["sells"][0]["reason"])

    def test_risk_codes_force_exit_and_block_entry(self) -> None:
        rows = [_row("600001", "甲", 10.0), _row("600002", "乙", 20.0), _row("600003", "丙", 30.0)]
        self._rebalance("2026-12-25", _result([_cand("600001", "甲")]), rows,
                        risk_codes=["600002"])
        held = {r["code"] for r in self.conn.execute("SELECT code FROM positions").fetchall()}
        self.assertNotIn("600002", held)  # 风险公告标的不能被买入

        s = self._rebalance("2026-12-28", _result([_cand("600001", "甲")]), rows, risk_codes=["600001"])
        self.assertEqual([x["code"] for x in s["sells"]], ["600001"])
        self.assertEqual(s["sells"][0]["reason"], "风险公告")

    def test_limit_up_blocks_buy_and_limit_down_blocks_sell(self) -> None:
        rows = [
            _row("600001", "甲", 11.0, pct=10.0, prev_close=10.0),  # 主板涨停（11.00 = 10.00×1.10）：不能买
            _row("600002", "乙", 20.0),
            _row("600003", "丙", 30.0),
        ]
        # enter_rank=3 但只有 2 个非涨停可买
        s = self._rebalance("2026-12-25", _result([_cand(r["code"], r["name"]) for r in rows]), rows)
        self.assertEqual([b["code"] for b in s["buys"]], ["600002", "600003"])
        self.assertTrue(any(e["code"] == "600001" and e["kind"] == "买入未成交" and "涨停" in e["detail"] for e in s["events"]))

        # 次日把 600002 打到跌停并让它跌出缓冲带：应卖不出、保留持仓并记事件
        rows2 = [
            _row("600001", "甲", 11.0),
            _row("600002", "乙", 18.0, pct=-10.0),
            _row("600003", "丙", 30.0),
        ]
        cands2 = [_cand("600001", "甲"), _cand("600003", "丙"), _cand("600004", "丁")]
        rows2.append(_row("600004", "丁", 40.0))
        s2 = self._rebalance("2026-12-28", _result(cands2), rows2)
        self.assertEqual(s2["sells"], [])
        self.assertTrue(any(e["code"] == "600002" and e["kind"] == "卖出未成交" and "跌停" in e["detail"] for e in s2["events"]))
        held = {r["code"] for r in self.conn.execute("SELECT code FROM positions").fetchall()}
        self.assertIn("600002", held)

    def test_suspended_holding_cannot_sell(self) -> None:
        rows = [_row("600001", "甲", 10.0), _row("600002", "乙", 20.0)]
        self._rebalance("2026-12-25", _result([_cand("600001", "甲"), _cand("600002", "乙")]), rows)
        # 次日 600001 停牌（成交额 0），且被排雷剔除
        rows2 = [_row("600001", "甲", 10.0, amount=0.0), _row("600002", "乙", 20.0)]
        s = self._rebalance(
            "2026-12-28",
            _result([_cand("600002", "乙")], rejected=[{"code": "600001", "name": "甲", "reasons": ["ST风险"]}]),
            rows2,
        )
        self.assertEqual(s["sells"], [])
        self.assertTrue(any(e["code"] == "600001" and e["kind"] == "卖出未成交" for e in s["events"]))
        held = {r["code"] for r in self.conn.execute("SELECT code FROM positions").fetchall()}
        self.assertIn("600001", held)

    def test_duplicate_rebalance_and_uninitialized(self) -> None:
        rows = [_row("600001", "甲", 10.0)]
        self._rebalance("2026-12-25", _result([_cand("600001", "甲")]), rows)
        with self.assertRaises(PaperError):
            self._rebalance("2026-12-25", _result([_cand("600001", "甲")]), rows)
        conn2 = paper.connect(Path(self.tmp.name) / "empty.db")
        try:
            with self.assertRaises(PaperError):
                paper.rebalance(conn2, _result([]), rows, "2026-12-25", CFG)
        finally:
            conn2.close()

    def test_limit_boundary_exact_cent(self) -> None:
        """10.00 → 10.98（+9.8%）未涨停可买；10.00 → 11.00 涨停不可买（旧 tol=0.3 会把前者误杀）。"""
        rows = [
            _row("600001", "甲", 10.98, pct=9.8),
            _row("600002", "乙", 11.00, pct=10.0),
            _row("600003", "丙", 30.0),
        ]
        s = self._rebalance("2026-12-25", _result([_cand(r["code"], r["name"]) for r in rows]), rows)
        self.assertEqual([b["code"] for b in s["buys"]], ["600001", "600003"])
        ev = {e["code"]: e["detail"] for e in s["events"]}
        self.assertIn("涨停", ev["600002"])
        self.assertIn("11.00", ev["600002"])

    def test_st_and_chinext_limits(self) -> None:
        rows = [
            _row("600001", "*ST甲", 2.11, pct=4.98, prev_close=2.01),  # ST 5%：2.01×1.05=2.1105→2.11 涨停
            _row("300001", "创乙", 96.00, pct=20.0, prev_close=80.00),  # 创业板 20%：80×1.2=96.00 涨停
            _row("600003", "丙", 30.0),
        ]
        s = self._rebalance("2026-12-25", _result([_cand(r["code"], r["name"]) for r in rows]), rows)
        self.assertEqual([b["code"] for b in s["buys"]], ["600003"])
        ev = {e["code"]: e["detail"] for e in s["events"]}
        self.assertIn("涨停", ev["600001"])
        self.assertIn("涨停", ev["300001"])

    def test_open_exec_when_signal_day_is_earlier(self) -> None:
        rows = [
            _row("600001", "甲", 10.5, pct=5.0, open=10.1, prev_close=10.0),
            _row("600002", "乙", 21.0, pct=5.0, open=20.2, prev_close=20.0),
            _row("600003", "丙", 30.3, pct=1.0, open=30.1, prev_close=30.0),
        ]
        s = self._rebalance(
            "2026-12-28",
            _result([_cand(r["code"], r["name"]) for r in rows]),
            rows,
            signal_date="2026-12-25",
        )
        self.assertEqual(s["price_basis"], "open")
        self.assertEqual(s["signal_date"], "2026-12-25")
        px = {b["code"]: b["price"] for b in s["buys"]}
        self.assertAlmostEqual(px["600001"], 10.1, places=2)  # 用开盘价成交，不是收盘价 10.5
        self.assertAlmostEqual(px["600002"], 20.2, places=2)
        closes = {"600001": 10.5, "600002": 21.0, "600003": 30.3}
        expect_mv = sum(b["qty"] * closes[b["code"]] for b in s["buys"])
        self.assertAlmostEqual(s["market_value"], round(expect_mv, 2), places=2)  # 持仓按收盘价盯市
        pos = self.conn.execute("SELECT last_price, avg_cost FROM positions WHERE code='600001'").fetchone()
        self.assertAlmostEqual(pos["last_price"], 10.5, places=2)
        self.assertLess(pos["avg_cost"], 10.5)
        md = paper.render_report(self.conn, CFG)
        self.assertIn("开盘价", md)
        self.assertNotIn("乐观假设", md)

    def test_same_close_fallback_is_labelled(self) -> None:
        rows = [_row("600001", "甲", 10.0, open=9.8, prev_close=10.0)]
        s = self._rebalance("2026-12-25", _result([_cand("600001", "甲")]), rows)
        self.assertEqual(s["price_basis"], "same_close")
        self.assertEqual(s["signal_date"], "2026-12-25")
        self.assertAlmostEqual(s["buys"][0]["price"], 10.0, places=2)  # 同收盘口径仍按收盘价
        md = paper.render_report(self.conn, CFG)
        self.assertIn("乐观假设", md)
        self.assertIn("同收盘", md)

    def test_ex_rights_keeps_equity_continuous(self) -> None:
        rows1 = [_row("600001", "甲", 10.0, prev_close=10.0)]
        self._rebalance("2026-12-25", _result([_cand("600001", "甲")]), rows1)
        nav1 = float(self.conn.execute("SELECT nav FROM nav WHERE date='2026-12-25'").fetchone()["nav"])
        p0 = self.conn.execute("SELECT qty, avg_cost FROM positions WHERE code='600001'").fetchone()
        # 10 送 10：前收 10.00 → 除权后昨收 5.00，当日平盘收 5.00
        rows2 = [_row("600001", "甲", 5.0, pct=0.0, prev_close=5.0, open=5.0)]
        s = self._rebalance(
            "2026-12-28", _result([_cand("600001", "甲")]), rows2, prev_trade_date="2026-12-25"
        )
        self.assertEqual(s["xd_codes"], ["600001"])
        p1 = self.conn.execute("SELECT qty, avg_cost, last_price FROM positions WHERE code='600001'").fetchone()
        self.assertEqual(p1["qty"], p0["qty"] * 2)  # 股数翻倍
        self.assertAlmostEqual(p1["avg_cost"], p0["avg_cost"] / 2, places=4)  # 均价减半，成本总额不变
        self.assertAlmostEqual(p1["last_price"], 5.0, places=2)
        self.assertAlmostEqual(s["nav"], nav1, places=5)  # 净值不因除权跳低
        self.assertTrue(any(e["code"] == "600001" and e["kind"] == "除权除息调整" for e in s["events"]))
        md = paper.render_report(self.conn, CFG)
        self.assertIn("除权", md)
        self.assertIn("600001", md)

    def test_ex_rights_via_adjust_factors(self) -> None:
        """跨周才调仓、除权发生在中途：靠调用方传入的复权因子识别。"""
        rows1 = [_row("600001", "甲", 10.0)]
        self._rebalance("2026-12-25", _result([_cand("600001", "甲")]), rows1)
        q0 = self.conn.execute("SELECT qty, avg_cost FROM positions WHERE code='600001'").fetchone()
        rows2 = [_row("600001", "甲", 5.2, pct=4.0, prev_close=5.0)]
        s = self._rebalance(
            "2027-01-04",
            _result([_cand("600001", "甲")]),
            rows2,
            signal_date="2026-12-25",
            adjust_factors={"600001": 2.0},
        )
        self.assertEqual(s["xd_codes"], ["600001"])
        p = self.conn.execute("SELECT qty, avg_cost, last_price FROM positions WHERE code='600001'").fetchone()
        self.assertEqual(p["qty"], q0["qty"] * 2)
        self.assertAlmostEqual(p["avg_cost"], q0["avg_cost"] / 2, places=4)
        self.assertAlmostEqual(p["last_price"], 5.2, places=2)

    def test_migrate_legacy_nav_table(self) -> None:
        """旧账本库（nav 没有口径列）打开时自动补列，旧记录按同收盘口径回填。"""
        import sqlite3

        db = Path(self.tmp.name) / "legacy.db"
        raw = sqlite3.connect(str(db))
        raw.executescript(
            "CREATE TABLE account (id INTEGER PRIMARY KEY, initial_capital REAL, cash REAL, opened_date TEXT, created_at TEXT);"
            "CREATE TABLE positions (code TEXT PRIMARY KEY, name TEXT, qty INTEGER, avg_cost REAL, last_price REAL, last_price_date TEXT, opened_date TEXT);"
            "CREATE TABLE trades (id INTEGER PRIMARY KEY, date TEXT, code TEXT, name TEXT, side TEXT, qty INTEGER, price REAL, amount REAL, fee REAL, reason TEXT);"
            "CREATE TABLE nav (date TEXT PRIMARY KEY, equity REAL, cash REAL, market_value REAL, nav REAL, positions_count INTEGER, benchmark TEXT);"
            "CREATE TABLE events (id INTEGER PRIMARY KEY, date TEXT, code TEXT, name TEXT, kind TEXT, detail TEXT);"
            "INSERT INTO nav VALUES ('2026-12-30', 998760.96, 61176.96, 937584.0, 0.998761, 15, '{}');"
        )
        raw.commit()
        raw.close()
        c = paper.connect(db)
        try:
            cols = {r["name"] for r in c.execute("PRAGMA table_info(nav)")}
            self.assertTrue({"signal_date", "price_basis", "xd_codes"} <= cols)
            r = c.execute("SELECT * FROM nav WHERE date='2026-12-30'").fetchone()
            self.assertEqual(r["price_basis"], "close_same_day")
            self.assertEqual(r["signal_date"], "2026-12-30")
        finally:
            c.close()

    def test_report_sections(self) -> None:
        rows = [_row("600001", "甲", 10.0), _row("600002", "乙", 20.0)]
        self._rebalance("2026-12-25", _result([_cand("600001", "甲"), _cand("600002", "乙")]), rows,
                        bench_closes={"沪深300": 4000.0})
        md = paper.render_report(self.conn, CFG)
        for title in ("一、账户概览", "二、净值序列", "三、当前持仓", "四、最近一期调仓", "口径说明"):
            self.assertIn(title, md)
        self.assertIn("600001", md)
        self.assertIn("沪深300", md)


class TestPortfolioConstraints(unittest.TestCase):
    """组合约束层：相关性簇、单票/单簇上限（只重塑权重，总权重不变）、风险摘要。"""

    SERIES = [0.01, -0.012, 0.008, -0.006, 0.015, -0.01, 0.004, -0.009, 0.011, -0.007] * 3

    def test_cluster_by_correlation_single_linkage(self) -> None:
        s = self.SERIES
        neg = [-x for x in s]
        clusters = constraints.cluster_by_correlation(
            {"600001": s, "600002": s, "600003": neg, "600004": neg}, threshold=0.7
        )
        self.assertEqual(clusters["600001"], clusters["600002"])  # ρ=+1 同簇
        self.assertEqual(clusters["600003"], clusters["600004"])  # ρ=+1 同簇
        self.assertNotEqual(clusters["600001"], clusters["600003"])  # ρ=−1 不同簇
        # 样本不足（<10）不聚簇
        self.assertEqual(len(set(constraints.cluster_by_correlation({"a": [0.1, 0.2], "b": [0.1, 0.2]}).values())), 2)

    def test_weight_with_caps_clips_cluster_and_preserves_total(self) -> None:
        weights = {"A": 0.15, "B": 0.15, "C": 0.10}  # 总 0.40，A/B 同簇各 15% → 簇合计 30% 超 25%
        out = constraints.weight_with_caps(
            weights, {"A": 0, "B": 0}, max_weight=0.5, max_cluster_weight=0.25
        )
        self.assertLessEqual(out["A"] + out["B"], 0.25 + 1e-6)
        self.assertAlmostEqual(sum(out.values()), 0.40, places=6)  # 总权重不变
        self.assertGreater(out["C"], 0.10)  # 被削减的额度分给了簇外标的
        self.assertAlmostEqual(out["A"], out["B"], places=6)  # 簇内等比缩放

    def test_weight_with_caps_infeasible_raises(self) -> None:
        with self.assertRaises(ValueError):
            constraints.weight_with_caps(
                {"A": 0.3, "B": 0.3}, {"A": 0, "B": 0}, max_weight=0.5, max_cluster_weight=0.25
            )
        # 单票上限单独也生效：A 15% 被压到 10%，多出的 5% 分给 B
        out = constraints.weight_with_caps({"A": 0.15, "B": 0.05}, None, max_weight=0.1, max_cluster_weight=0.25)
        self.assertLessEqual(out["A"], 0.1 + 1e-6)
        self.assertAlmostEqual(sum(out.values()), 0.2, places=6)
        self.assertAlmostEqual(out["B"], 0.1, places=6)

    def test_risk_summary(self) -> None:
        w = {f"S{i}": 0.05 for i in range(10)}
        rs = constraints.risk_summary(w, {f"S{i}": i % 2 for i in range(10)})
        self.assertAlmostEqual(rs["hhi"], 0.1, places=9)
        self.assertAlmostEqual(rs["effective_n"], 10.0, places=6)
        self.assertAlmostEqual(rs["top_weight"], 0.1, places=9)
        self.assertAlmostEqual(rs["max_cluster_weight"], 0.5, places=6)


class TestClusterCapInRebalance(unittest.TestCase):
    """买入时同簇权重到顶 → 顺延下一候选；簇号落库，报告含簇号/簇内权重/风险摘要。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn = paper.connect(Path(self.tmp.name) / "paper.db")
        paper.init_account(self.conn, 1_000_000, "2026-12-25")

    def tearDown(self) -> None:
        self.conn.close()

    def test_cluster_cap_skips_candidate_and_reports(self) -> None:
        cfg = dict(CFG)
        cfg.update(
            {
                "max_positions": 5,
                "max_weight": 0.5,
                "cash_buffer": 0.05,
                "max_cluster_weight": 0.19,  # 与等权目标 19% 相同 → 第二只同簇必被拒
                "corr_threshold": 0.7,
            }
        )
        codes = ["600001", "600002", "600003", "600004"]
        rows = [_row(c, f"股{i}", 10.0 + i) for i, c in enumerate(codes, 1)]
        res = _result([_cand(r["code"], r["name"]) for r in rows])
        s = paper.rebalance(
            self.conn,
            res,
            rows,
            "2026-12-25",
            cfg,
            returns_by_code={
                "600001": TestPortfolioConstraints.SERIES,
                "600002": TestPortfolioConstraints.SERIES,  # 与 600001 ρ=1 → 同簇 0
            },
        )
        bought = [b["code"] for b in s["buys"]]
        self.assertIn("600001", bought)
        self.assertNotIn("600002", bought)  # 同簇权重已满 19% → 顺延
        self.assertIn("600003", bought)
        self.assertTrue(any(e["code"] == "600002" and e["kind"] == "簇上限跳过" for e in s["events"]))
        # 簇号落库：同簇的是 600001（cluster 0），无收益序列的 600003/600004 为 NULL
        cl = {r["code"]: r["cluster_id"] for r in self.conn.execute("SELECT code, cluster_id FROM positions")}
        self.assertEqual(cl["600001"], 0)
        self.assertIsNone(cl["600003"])
        # 风险摘要出在 summary 与报告里
        self.assertIsNotNone(s["risk"]["hhi"])
        md = paper.render_report(self.conn, cfg)
        for token in ("簇号", "簇内权重", "风险摘要", "HHI", "有效持仓", "同簇合计权重上限"):
            self.assertIn(token, md)


class TestLotsAndTPlusOne(unittest.TestCase):
    """T+1 批次：买入记 lots、当日买入当日不可卖、部分卖出、除权缩放、旧库合成批次。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn = paper.connect(Path(self.tmp.name) / "paper.db")
        paper.init_account(self.conn, 1_000_000, "2026-12-25")

    def tearDown(self) -> None:
        self.conn.close()

    def _buy(self, code: str, close: float, date: str = "2026-12-25") -> dict:
        rows = [_row(code, "甲", close)]
        return paper.rebalance(self.conn, _result([_cand(code, "甲")]), rows, date, CFG)

    def test_buy_creates_lot_and_t1_sellable(self) -> None:
        s = self._buy("600001", 10.0)
        qty = s["buys"][0]["qty"]
        lots = self.conn.execute("SELECT * FROM lots WHERE code = '600001'").fetchall()
        self.assertEqual(len(lots), 1)
        self.assertEqual(lots[0]["remaining"], qty)
        self.assertEqual(lots[0]["buy_date"], "2026-12-25")
        self.assertEqual(int(lots[0]["synthetic"]), 0)
        # T+1：买入当日可卖 0，下一交易日起可卖全部
        self.assertEqual(paper.sellable_qty(self.conn, "600001", "2026-12-25"), 0)
        self.assertEqual(paper.sellable_qty(self.conn, "600001", "2026-12-26"), qty)

    def test_same_day_lot_cannot_be_sold(self) -> None:
        self._buy("600001", 10.0)
        # 模拟：这只票的批次是「调仓当日 2026-12-28 才买入的」→ 当日不可卖
        self.conn.execute("UPDATE lots SET buy_date = '2026-12-28' WHERE code = '600001'")
        self.conn.commit()
        rows = [_row("600001", "甲", 10.0)]
        s = paper.rebalance(
            self.conn,
            _result([], rejected=[{"code": "600001", "name": "甲", "reasons": ["ST风险"]}]),
            rows,
            "2026-12-28",
            CFG,
        )
        self.assertEqual(s["sells"], [])
        self.assertTrue(any(e["kind"] == "卖出未成交" and "T+1" in e["detail"] for e in s["events"]))
        self.assertIsNotNone(self.conn.execute("SELECT 1 FROM positions WHERE code='600001'").fetchone())

    def test_partial_sell_when_only_part_is_sellable(self) -> None:
        s = self._buy("600001", 10.0)
        held = s["buys"][0]["qty"]
        # 再追加一笔「调仓当日买入」的批次 100 股（T+1 不可卖）
        self.conn.execute(
            "INSERT INTO lots (code, buy_date, qty, remaining, cost_price, trade_id, synthetic) "
            "VALUES ('600001', '2026-12-28', 100, 100, 10.0, NULL, 0)"
        )
        self.conn.execute("UPDATE positions SET qty = ? WHERE code = '600001'", (held + 100,))
        self.conn.commit()
        rows = [_row("600001", "甲", 10.0)]
        s = paper.rebalance(
            self.conn,
            _result([], rejected=[{"code": "600001", "name": "甲", "reasons": ["ST风险"]}]),
            rows,
            "2026-12-28",
            CFG,
        )
        self.assertEqual(len(s["sells"]), 1)
        self.assertEqual(s["sells"][0]["qty"], held)  # 只卖掉可卖的旧批次
        self.assertTrue(any(e["kind"] == "部分卖出（T+1）" for e in s["events"]))
        left = self.conn.execute("SELECT qty FROM positions WHERE code='600001'").fetchone()
        self.assertEqual(int(left["qty"]), 100)
        lot_left = self.conn.execute("SELECT COALESCE(SUM(remaining),0) r FROM lots WHERE code='600001'").fetchone()["r"]
        self.assertEqual(int(lot_left), 100)

    def test_ex_rights_scales_lots_consistently(self) -> None:
        s = self._buy("600001", 10.0)
        qty0 = s["buys"][0]["qty"]
        rows2 = [_row("600001", "甲", 5.2, pct=4.0, prev_close=5.0)]
        s2 = paper.rebalance(
            self.conn,
            _result([_cand("600001", "甲")]),
            rows2,
            "2027-01-04",
            CFG,
            signal_date="2026-12-25",
            adjust_factors={"600001": 2.0},
        )
        self.assertEqual(s2["xd_codes"], ["600001"])
        pos_qty = int(self.conn.execute("SELECT qty FROM positions WHERE code='600001'").fetchone()["qty"])
        self.assertEqual(pos_qty, qty0 * 2)
        lot_sum = int(self.conn.execute("SELECT COALESCE(SUM(remaining),0) r FROM lots WHERE code='600001'").fetchone()["r"])
        self.assertEqual(lot_sum, pos_qty)

    def test_legacy_position_gets_synthetic_lot(self) -> None:
        db2 = Path(self.tmp.name) / "legacy_lots.db"
        c = paper.connect(db2)
        paper.init_account(c, 100_000, "2026-12-20")
        c.execute(
            "INSERT INTO positions (code, name, qty, avg_cost, last_price, last_price_date, opened_date) "
            "VALUES ('600009', '旧持仓', 1000, 10.0, 10.0, '2026-12-20', '2026-12-20')"
        )
        c.commit()
        c.close()
        c2 = paper.connect(db2)
        try:
            lot = c2.execute("SELECT * FROM lots WHERE code='600009'").fetchone()
            self.assertIsNotNone(lot)
            self.assertEqual(int(lot["remaining"]), 1000)
            self.assertEqual(lot["buy_date"], "2026-12-20")
            self.assertEqual(int(lot["synthetic"]), 1)
            # 旧持仓在之后任意交易日都可卖
            self.assertEqual(paper.sellable_qty(c2, "600009", "2026-12-21"), 1000)
        finally:
            c2.close()


class TestCliRebalance(unittest.TestCase):
    """CLI 接线：有更早快照 → 信号日=前一快照、开盘口径；没有 → 降级同收盘并标注。"""

    def test_signal_date_and_basis(self) -> None:
        import contextlib
        import io

        from lt_screener import cli
        from lt_screener.demo import build_demo_rows

        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            db, ledger, out = t / "screener.db", t / "paper.db", t / "out"
            rows = build_demo_rows()
            for r in rows:
                m = r["metrics"]
                m["open"] = round(m["close"] * 0.99, 2)
                m["prev_close"] = round(m["close"] / (1 + m["pct"] / 100.0), 2)
            sconn = store.connect(db)
            store.save_snapshot(sconn, "2026-12-25", rows, "t1")
            store.save_snapshot(sconn, "2026-12-30", rows, "t2")
            sconn.close()

            buf = io.StringIO()
            rc = cli.main(["paper", "init", "--ledger", str(ledger), "--date", "2026-12-25", "--capital", "1000000"])
            self.assertEqual(rc, 0)
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                rc = cli.main(
                    [
                        "paper", "rebalance", "--ledger", str(ledger), "--db", str(db), "--out", str(out),
                        "--date", "2026-12-30", "--no-bench", "--no-adjust", "--no-cluster",
                    ]
                )
            self.assertEqual(rc, 0, buf.getvalue())
            conn = paper.connect(ledger)
            try:
                n = conn.execute("SELECT * FROM nav WHERE date='2026-12-30'").fetchone()
                self.assertEqual(n["signal_date"], "2026-12-25")
                self.assertEqual(n["price_basis"], "open")
                self.assertGreater(n["positions_count"], 0)
            finally:
                conn.close()

            # 最早一天再调仓：没有更早快照 → 降级同收盘
            ledger2 = t / "paper2.db"
            cli.main(["paper", "init", "--ledger", str(ledger2), "--date", "2026-12-25"])
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                rc2 = cli.main(
                    [
                        "paper", "rebalance", "--ledger", str(ledger2), "--db", str(db), "--out", str(out),
                        "--date", "2026-12-25", "--no-bench", "--no-adjust", "--no-cluster",
                    ]
                )
            self.assertEqual(rc2, 0, buf.getvalue())
            c2 = paper.connect(ledger2)
            try:
                n2 = c2.execute("SELECT * FROM nav WHERE date='2026-12-25'").fetchone()
                self.assertEqual(n2["price_basis"], "same_close")
            finally:
                c2.close()

    def test_weekend_rebalance_is_rejected(self) -> None:
        """交易日门禁：周六（2026-12-26）调仓直接被拒，不连网也不生成调仓单。"""
        import contextlib
        import io

        from lt_screener import cli

        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                rc = cli.main(
                    [
                        "paper", "rebalance", "--ledger", str(t / "paper.db"), "--db", str(t / "screener.db"),
                        "--out", str(t / "out"), "--date", "2026-12-26", "--no-bench", "--no-adjust", "--no-cluster",
                    ]
                )
            self.assertEqual(rc, 2)
            self.assertIn("非交易日", buf.getvalue())
            self.assertFalse((t / "paper.db").exists())  # 门禁在打开账本之前就拦下了


class TestFillQuality(unittest.TestCase):
    """A3 成交质量：滑点（成交价 vs 参考价）、隔夜跳空（信号日收盘 → 参考价）、费用与按日汇总。"""

    CFG_SLIP = {**CFG, "slippage": 0.001}

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn = paper.connect(Path(self.tmp.name) / "paper.db")
        paper.init_account(self.conn, 1_000_000, "2026-12-25")

    def tearDown(self) -> None:
        self.conn.close()

    def test_slippage_gap_and_fee_by_side_and_date(self) -> None:
        # 第 1 天：信号日 12-25 收盘 9.8，调仓日 12-28 开盘 10.0（跳空 +2.04%）→ 买入滑点 +10bp
        rows1 = [_row("600001", "甲", 10.5, pct=5.0, open=10.0, prev_close=10.0)]
        s1 = paper.rebalance(
            self.conn, _result([_cand("600001", "甲")]), rows1, "2026-12-28", self.CFG_SLIP,
            signal_date="2026-12-25", signal_closes={"600001": 9.8},
        )
        t1 = self.conn.execute("SELECT * FROM trades WHERE date='2026-12-28'").fetchone()
        self.assertAlmostEqual(t1["ref_price"], 10.0, places=4)      # 滑点前参考价 = 开盘价
        self.assertAlmostEqual(t1["price"], 10.01, places=2)         # 10.0 × 1.001
        self.assertAlmostEqual(t1["signal_close"], 9.8, places=4)
        self.assertEqual(t1["basis"], "open")

        q1 = paper.fill_quality(self.conn)
        self.assertEqual(q1["trades"], 1)
        self.assertEqual(q1["dated"], 1)
        self.assertEqual(q1["gapped"], 1)
        self.assertEqual(q1["buy_count"], 1)
        self.assertEqual(q1["sell_count"], 0)
        self.assertAlmostEqual(q1["slip_bps"], 10.0, places=1)
        self.assertAlmostEqual(q1["gap_bps"], (10.0 / 9.8 - 1.0) * 10000, places=1)
        self.assertAlmostEqual(q1["slip_cost"], t1["qty"] * (10.01 - 10.0), places=2)
        self.assertGreater(q1["gap_cost"], 0.0)                       # 高开买入 = 成本
        self.assertAlmostEqual(q1["fee_bps"], t1["fee"] / t1["amount"] * 10000, places=2)
        self.assertAlmostEqual(
            q1["friction_total"], round(q1["fees"] + q1["slip_cost"] + q1["gap_cost"], 2), places=2
        )

        # 第 2 天：高开卖出（信号日收 10.5 → 开盘 11.0），卖出滑点是 0.1% 成本、跳空高开是收益（负成本）
        rows2 = [_row("600001", "甲", 11.0, pct=4.0, open=11.0, prev_close=10.5)]
        paper.rebalance(
            self.conn, _result([]), rows2, "2026-12-29", self.CFG_SLIP,
            risk_codes=["600001"], signal_date="2026-12-28", signal_closes={"600001": 10.5},
        )
        t2 = self.conn.execute("SELECT * FROM trades WHERE date='2026-12-29'").fetchone()
        self.assertEqual(t2["side"], "sell")
        self.assertAlmostEqual(t2["price"], 10.99, places=2)          # 11.0 × 0.999
        self.assertAlmostEqual(t2["ref_price"], 11.0, places=4)

        q2 = paper.fill_quality(self.conn)
        self.assertEqual(q2["trades"], 2)
        self.assertEqual(q2["dated"], 2)
        self.assertEqual(q2["gapped"], 2)
        self.assertEqual([r["date"] for r in q2["by_date"]], ["2026-12-28", "2026-12-29"])
        self.assertEqual(q2["by_date"][0]["trades"], 1)
        self.assertEqual(q2["by_date"][1]["sells"], 1)
        self.assertAlmostEqual(q2["by_date"][1]["slip_bps"], (10.99 / 11.0 - 1.0) * -1 * 10000, places=2)
        self.assertAlmostEqual(q2["by_date"][1]["gap_bps"], (11.0 / 10.5 - 1.0) * -1 * 10000, places=1)
        self.assertLess(q2["by_date"][1]["gap_cost"], 0.0)            # 卖在高开 = 收益
        # 跨日加权（按成交额）：两笔滑点都在 9~10.5bp 之间
        self.assertGreater(q2["slip_bps"], 9.0)
        self.assertLess(q2["slip_bps"], 10.5)
        md = paper.render_fill_quality(q2)
        self.assertIn("# 成交质量", md)
        self.assertIn("按日汇总", md)
        self.assertIn("滑点成本", md)
        self.assertIn("隔夜跳空成本", md)
        self.assertIn("2026-12-29", md)
        self.assertNotIn("数据缺口", md)

    def test_same_close_basis_has_no_gap(self) -> None:
        rows = [_row("600002", "乙", 20.2, open=20.0, prev_close=20.0)]
        paper.rebalance(
            self.conn, _result([_cand("600002", "乙")]), rows, "2026-12-30", self.CFG_SLIP,
            signal_date="2026-12-30", signal_closes={"600002": 20.2},
        )
        t = self.conn.execute("SELECT * FROM trades").fetchone()
        self.assertEqual(t["basis"], "same_close")
        self.assertAlmostEqual(t["ref_price"], 20.2, places=4)       # 同收盘口径参考价 = 收盘价
        q = paper.fill_quality(self.conn)
        self.assertEqual(q["dated"], 1)
        self.assertEqual(q["gapped"], 0)                             # 同收盘口径没有隔夜跳空
        self.assertIsNone(q["gap_bps"])
        # 20.2 × 1.001 = 20.2202 → 四舍五入到分 20.22 → 实际滑点 9.9bp
        self.assertAlmostEqual(q["slip_bps"], (t["price"] / t["ref_price"] - 1.0) * 10000, places=2)
        self.assertAlmostEqual(q["slip_bps"], 9.9, places=1)

    def test_legacy_trades_without_ref_price_are_counted_only_for_fees(self) -> None:
        """老账本的成交没有 ref_price / signal_close：只计费用，不算滑点/跳空，并提示缺口。"""
        self.conn.execute(
            "INSERT INTO trades (date, code, name, side, qty, price, amount, fee, reason) "
            "VALUES ('2026-12-20', '600001', '甲', 'buy', 1000, 10.0, 10000.0, 5.1, '旧记录')"
        )
        self.conn.commit()
        q = paper.fill_quality(self.conn)
        self.assertEqual(q["trades"], 1)
        self.assertEqual(q["dated"], 0)
        self.assertEqual(q["gapped"], 0)
        self.assertIsNone(q["slip_bps"])
        self.assertIsNone(q["gap_bps"])
        self.assertAlmostEqual(q["fee_bps"], 5.1, places=1)
        self.assertAlmostEqual(q["friction_total"], 5.1, places=2)
        md = paper.render_fill_quality(q)
        self.assertIn("数据缺口", md)
        self.assertIn("1 笔早期成交", md)

    def test_empty_ledger_and_legacy_schema_migration(self) -> None:
        q = paper.fill_quality(self.conn)
        self.assertEqual(q["trades"], 0)
        self.assertIsNone(q["as_of"])
        md = paper.render_fill_quality(q)
        self.assertIn("还没有成交记录", md)

        import sqlite3

        db = Path(self.tmp.name) / "legacy_trades.db"
        raw = sqlite3.connect(str(db))
        raw.executescript(
            "CREATE TABLE account (id INTEGER PRIMARY KEY, initial_capital REAL, cash REAL, opened_date TEXT, created_at TEXT);"
            "CREATE TABLE positions (code TEXT PRIMARY KEY, name TEXT, qty INTEGER, avg_cost REAL, last_price REAL, last_price_date TEXT, opened_date TEXT);"
            "CREATE TABLE trades (id INTEGER PRIMARY KEY, date TEXT, code TEXT, name TEXT, side TEXT, qty INTEGER, price REAL, amount REAL, fee REAL, reason TEXT);"
            "CREATE TABLE nav (date TEXT PRIMARY KEY, equity REAL, cash REAL, market_value REAL, nav REAL, positions_count INTEGER, benchmark TEXT);"
            "CREATE TABLE events (id INTEGER PRIMARY KEY, date TEXT, code TEXT, name TEXT, kind TEXT, detail TEXT);"
            "INSERT INTO trades VALUES (1, '2026-12-30', '600001', '甲', 'buy', 100, 10.0, 1000.0, 5.0, '旧');"
        )
        raw.commit()
        raw.close()
        c = paper.connect(db)
        try:
            cols = {r["name"] for r in c.execute("PRAGMA table_info(trades)")}
            self.assertTrue({"ref_price", "signal_close", "basis"} <= cols)
            row = c.execute("SELECT * FROM trades WHERE id=1").fetchone()
            self.assertEqual(row["price"], 10.0)
            self.assertIsNone(row["ref_price"])
            legacy_q = paper.fill_quality(c)
            self.assertEqual(legacy_q["trades"], 1)
            self.assertEqual(legacy_q["dated"], 0)
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
