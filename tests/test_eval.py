"""模拟账本评测（evaluation）单测：结算语义、gate 拒绝、CI、MDD、配对、前向收益。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from lt_screener import evaluation, paper  # noqa: E402

CFG0 = {
    "initial_capital": 1_000_000,
    "max_positions": 3,
    "max_weight": 0.5,
    "cash_buffer": 0.05,
    "enter_rank": 3,
    "exit_rank": 5,
    "lot_size": 100,
    "commission_rate": 0.0,
    "commission_min": 0.0,
    "stamp_tax_rate": 0.0,
    "transfer_fee_rate": 0.0,
    "slippage": 0.0,
    "eval": {"min_rounds": 2, "min_completed": 1, "horizons": [1, 3, 5], "max_days": 2},
}


def _bar(d: str, o: float, h: float, l: float, c: float) -> dict:
    return {"date": d, "open": o, "high": h, "low": l, "close": c}


def _row(code: str, name: str, close: float) -> dict:
    return {
        "code": code,
        "name": name,
        "metrics": {"close": close, "open": close, "prev_close": close, "pct": 0.0, "amount": 1e8},
    }


def _cand(code: str, name: str, score: float = 50.0) -> dict:
    return {"code": code, "name": name, "score": score}


class TestSettlement(unittest.TestCase):
    """结算语义：同 bar 双触发止损优先 / 跳空低开按开盘 / 一字跌停顺延次日开盘 / timeout_flat。"""

    def test_same_bar_double_trigger_counts_stop_first(self) -> None:
        entry = 10.0  # 止损 9.2、止盈 11.5
        bars = [
            _bar("2026-12-28", 10.0, 10.1, 9.9, 10.0),
            _bar("2026-12-29", 10.0, 11.6, 9.1, 11.0),  # 高 ≥ 11.5 且低 ≤ 9.2 → 同时触及
        ]
        r = evaluation.settle_position(bars, "2026-12-28", entry, code="600001", name="甲")
        self.assertEqual(r["status"], "loss")
        self.assertAlmostEqual(r["exit_price"], 9.2, places=6)  # 按止损价成交，不是止盈 11.5
        self.assertEqual(r["exit_date"], "2026-12-29")
        self.assertEqual(r["days"], 1)
        self.assertIn("止损优先", r["reason"])
        self.assertAlmostEqual(r["ret_gross"], -0.08, places=6)

    def test_gap_down_opens_below_stop_exits_at_open(self) -> None:
        bars = [
            _bar("2026-12-28", 10.0, 10.0, 9.9, 10.0),
            _bar("2026-12-29", 8.9, 9.3, 8.8, 9.0),  # 开盘 8.9 已低于止损 9.2
        ]
        r = evaluation.settle_position(bars, "2026-12-28", 10.0, code="600001", name="甲")
        self.assertEqual(r["status"], "loss")
        self.assertAlmostEqual(r["exit_price"], 8.9, places=6)  # 按开盘价，不是止损价 9.2
        self.assertIn("跳空破止损", r["reason"])
        self.assertAlmostEqual(r["ret_gross"], -0.11, places=6)

    def test_one_word_limit_down_defers_to_next_open(self) -> None:
        bars = [
            _bar("2026-12-28", 10.0, 10.1, 9.9, 10.0),
            _bar("2026-12-29", 9.00, 9.00, 9.00, 9.00),  # 前收 10.00 → 跌停价 9.00，一字封死
            _bar("2026-12-30", 8.40, 8.60, 8.30, 8.50),
        ]
        r = evaluation.settle_position(bars, "2026-12-28", 10.0, code="600001", name="甲")
        self.assertEqual(r["exit_date"], "2026-12-30")
        self.assertAlmostEqual(r["exit_price"], 8.4, places=6)  # 顺延到次日开盘价
        self.assertEqual(r["days"], 2)
        self.assertIn("一字跌停", r["reason"])
        self.assertIn("次日开盘", r["reason"])

    def test_timeout_flat_is_separate_status(self) -> None:
        bars = [
            _bar("2026-12-28", 10.0, 10.0, 10.0, 10.0),
            _bar("2026-12-29", 10.05, 10.3, 9.9, 10.05),
            _bar("2026-12-30", 10.0, 10.2, 9.85, 10.0),  # 第 2 根到期，收盘回到成本价
        ]
        r = evaluation.settle_position(
            bars, "2026-12-28", 10.0, code="600001", name="甲", max_days=2, cfg=None
        )
        self.assertEqual(r["status"], "timeout_flat")
        self.assertIn("到期", r["reason"])
        self.assertAlmostEqual(r["ret_net"], 0.0, places=9)

    def test_stop_and_target_reached_normally(self) -> None:
        bars = [_bar("2026-12-28", 10.0, 10.0, 10.0, 10.0), _bar("2026-12-29", 10.2, 11.6, 10.1, 11.5)]
        r = evaluation.settle_position(bars, "2026-12-28", 10.0, code="600001", name="甲")
        self.assertEqual(r["status"], "win")
        self.assertAlmostEqual(r["exit_price"], 11.5, places=6)
        self.assertIn("止盈", r["reason"])


class TestStats(unittest.TestCase):
    def test_mdd_uses_rolling_peak(self) -> None:
        # 滚动峰值：1.0→1.2→0.9 时回撤 −25%；若错用全局最高 1.5 会算成 −20%
        dd = evaluation.max_drawdown([1.0, 1.2, 0.9, 1.5, 1.2])
        self.assertAlmostEqual(dd["mdd"], -0.25, places=9)
        self.assertEqual((dd["peak_index"], dd["trough_index"]), (1, 2))

    def test_bootstrap_ci_deterministic_and_brackets_mean(self) -> None:
        vals = [0.05, -0.02, 0.03, 0.01, -0.04, 0.07, 0.0, 0.02]
        ci1 = evaluation.bootstrap_ci(vals, n=500, seed=42)
        ci2 = evaluation.bootstrap_ci(vals, n=500, seed=42)
        self.assertEqual(ci1, ci2)  # seed 固定 → 可复现
        mean = sum(vals) / len(vals)
        self.assertLessEqual(ci1[0], mean + 1e-9)
        self.assertGreaterEqual(ci1[1], mean - 1e-9)
        self.assertNotEqual(evaluation.bootstrap_ci(vals, n=500, seed=7), ci1)

    def test_walk_forward_segments(self) -> None:
        rounds = [
            {"exit_date": f"2026-01-{i + 1:02d}", "net_ret": 0.01 * (1 if i % 2 == 0 else -1)} for i in range(10)
        ]
        segs = evaluation.walk_forward(rounds, segments=5)
        self.assertEqual(len(segs), 5)
        self.assertEqual([s["n"] for s in segs], [2, 2, 2, 2, 2])
        self.assertEqual(segs[0]["from"], "2026-01-01")
        self.assertEqual(segs[-1]["to"], "2026-01-10")
        # 样本少于分段数 → 不分段
        self.assertEqual(evaluation.walk_forward(rounds[:3], segments=5), [])

    def test_horizon_returns_only_completed_windows(self) -> None:
        bars = [
            _bar("2026-12-28", 10.0, 10.0, 10.0, 10.0),
            _bar("2026-12-29", 10.0, 10.2, 9.9, 10.5),
            _bar("2026-12-30", 10.5, 10.8, 10.4, 11.0),
        ]
        hr = evaluation.horizon_returns(bars, "2026-12-28", 10.0, [1, 2, 3])
        self.assertAlmostEqual(hr[1], 0.05, places=6)
        self.assertAlmostEqual(hr[2], 0.10, places=6)
        self.assertIsNone(hr[3])  # 窗口没走完 → 不计（不截尾）


class TestEvaluateGate(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "paper.db"

    def _round_trip(self, code: str, name: str, buy_date: str, buy_px: float, sell_date: str, sell_px: float) -> None:
        conn = paper.connect(self.path)
        try:
            if not conn.execute("SELECT 1 FROM account WHERE id = 1").fetchone():
                paper.init_account(conn, 1_000_000, buy_date)
            rows_w = [_row(code, name, buy_px)]
            paper.rebalance(
                conn,
                {"candidates": [_cand(code, name)], "rejected": []},
                rows_w,
                buy_date,
                CFG0,
            )
            rows_s = [_row(code, name, sell_px)]
            paper.rebalance(
                conn,
                {"candidates": [], "rejected": [{"code": code, "name": name, "reasons": ["ST风险"]}]},
                rows_s,
                sell_date,
                CFG0,
                signal_date=buy_date,
            )
        finally:
            conn.close()

    def test_insufficient_sample_refuses_numbers(self) -> None:
        """已了结回合 1 个 < 门槛 30 → 拒绝输出胜率/CI，报告写明拒绝，不给看似结果的数字。"""
        self._round_trip("600001", "甲", "2026-12-25", 10.0, "2026-12-28", 10.5)
        conn = paper.connect(self.path)
        try:
            res = evaluation.evaluate(conn, {"eval": {"min_rounds": 30, "min_completed": 30}})
        finally:
            conn.close()
        self.assertEqual(res["rounds"]["n"], 1)
        self.assertFalse(res["rounds"]["gate_ok"])
        self.assertIn("refusal", res["rounds"])
        self.assertNotIn("win_rate", res["rounds"])
        self.assertNotIn("ci", res["rounds"])
        self.assertFalse(res["signals"]["settled"]["gate_ok"])
        md = evaluation.render_eval_report(res, {})
        self.assertIn("拒绝输出", md)
        self.assertIn("已了结回合", md)
        # 净值层面不设 gate，依然给出回撤（滚动峰值）
        self.assertIn("最大回撤（滚动峰值）", md)
        self.assertIsNotNone(res["nav"]["mdd"])

    def test_passing_gate_produces_ci_segments_and_excess(self) -> None:
        self._round_trip("600001", "甲", "2026-12-25", 10.0, "2026-12-28", 10.5)  # +5%
        self._round_trip("600002", "乙", "2026-12-29", 20.0, "2026-12-30", 19.0)  # -5%
        bars = {
            "600001": [
                _bar("2026-12-25", 10.0, 10.0, 10.0, 10.0),
                _bar("2026-12-28", 10.2, 10.6, 10.1, 10.5),
                _bar("2026-12-29", 10.5, 10.7, 10.4, 10.6),
                _bar("2026-12-30", 10.6, 10.9, 10.5, 10.8),
            ],
            "600002": [
                _bar("2026-12-29", 20.0, 20.0, 20.0, 20.0),
                _bar("2026-12-30", 19.8, 20.1, 18.9, 19.0),
            ],
        }
        bench = [
            _bar("2026-12-25", 100, 100, 100, 100),
            _bar("2026-12-28", 100, 101, 100, 101),
            _bar("2026-12-29", 101, 102, 101, 102),
            _bar("2026-12-30", 102, 103, 102, 103),
        ]
        conn = paper.connect(self.path)
        try:
            res = evaluation.evaluate(conn, CFG0, bars, bench_bars=bench, horizons=[1, 3, 5])
        finally:
            conn.close()
        r = res["rounds"]
        self.assertTrue(r["gate_ok"])
        self.assertEqual(r["n"], 2)
        self.assertAlmostEqual(r["win_rate"], 0.5, places=6)
        self.assertAlmostEqual(r["mean_net"], 0.0, places=6)
        self.assertLessEqual(r["ci"][0], 0.0 + 1e-9)
        self.assertGreaterEqual(r["ci"][1], 0.0 - 1e-9)
        self.assertAlmostEqual(r["cost_drag"], 0.0, places=9)

        h1 = res["signals"]["horizons"]["1"]
        self.assertTrue(h1["gate_ok"])
        self.assertEqual(h1["n"], 2)
        self.assertAlmostEqual(h1["mean"], 0.0, places=6)  # +5% 与 -5% 平均
        # 超额：600001 +5% − 基准 +1% = +4%；600002 −5% − 基准 +0.98% = −5.98%
        expect_ex = ((0.05 - 0.01) + (-0.05 - (103 / 102 - 1))) / 2
        self.assertAlmostEqual(h1["excess_mean"], expect_ex, places=6)
        self.assertIsNotNone(h1["excess_ci"])
        # 3 日窗口：只有 600001 走完（12-30 close 10.8 → +8%），600002 未走完
        h3 = res["signals"]["horizons"]["3"]
        self.assertEqual(h3["n"], 1)
        self.assertAlmostEqual(h3["mean"], 0.08, places=6)
        # 5 日窗口：两个都没走完 → 拒绝
        self.assertFalse(res["signals"]["horizons"]["5"]["gate_ok"])
        md = evaluation.render_eval_report(res, CFG0)
        self.assertIn("95% bootstrap CI", md)
        self.assertIn("相对基准超额", md)

    def test_adj_divergence_skips_signal(self) -> None:
        self._round_trip("600001", "甲", "2026-12-25", 10.0, "2026-12-28", 10.5)
        raw = {
            "600001": [
                _bar("2026-12-25", 10.0, 10.0, 10.0, 10.0),
                _bar("2026-12-28", 10.2, 10.6, 10.1, 10.5),
                _bar("2026-12-29", 5.3, 5.4, 5.25, 5.3),  # 10 送 10 除权，原始价腰斩
            ]
        }
        qfq = {
            "600001": [
                _bar("2026-12-25", 10.0, 10.0, 10.0, 10.0),
                _bar("2026-12-28", 10.2, 10.6, 10.1, 10.5),
                _bar("2026-12-29", 10.6, 10.8, 10.5, 10.6),  # 前复权连续
            ]
        }
        conn = paper.connect(self.path)
        try:
            res = evaluation.evaluate(conn, CFG0, raw, qfq_by_code=qfq, horizons=[1])
        finally:
            conn.close()
        st = res["signals"]["settled"]
        self.assertEqual(st["skipped"], 1)
        self.assertEqual(st["settled"], 0)

    def test_pair_rounds_fifo_and_net_after_fee(self) -> None:
        trades = [
            {"id": 1, "date": "2026-12-25", "code": "600001", "name": "甲", "side": "buy", "qty": 1000, "price": 10.0, "amount": 10000.0, "fee": 5.01},
            {"id": 2, "date": "2026-12-28", "code": "600001", "name": "甲", "side": "sell", "qty": 1000, "price": 11.0, "amount": 11000.0, "fee": 11.0},
        ]
        rounds, opens = evaluation.pair_rounds(trades)
        self.assertEqual(len(rounds), 1)
        self.assertEqual(opens, [])
        r = rounds[0]
        self.assertAlmostEqual(r["gross_ret"], 0.10, places=9)
        self.assertAlmostEqual(r["net_ret"], (11000 - 11.0) / (10000 + 5.01) - 1.0, places=9)


if __name__ == "__main__":
    unittest.main(verbosity=2)
