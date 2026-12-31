"""研究检验的单元测试（纯合成数据，验证统计口径与 gate 行为）。"""

from __future__ import annotations

import random
import sys
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from lt_screener import research  # noqa: E402


def _make_panel(n_days: int = 12, n_codes: int = 30, seed: int = 7):
    """合成面板：score 与未来收益正相关（quality 维度带噪声），dims 含四个维度。"""
    rng = random.Random(seed)
    codes = [f"60{i:04d}" for i in range(n_codes)]
    dims_out: dict[str, dict[str, dict[str, float]]] = {}
    scores_out: dict[str, dict[str, float]] = {}
    fwd20: dict[str, dict[str, float]] = {}
    fwd60: dict[str, dict[str, float]] = {}
    for day in range(n_days):
        d = f"2026-{1 + day // 28:02d}-{1 + day % 28:02d}"
        dims_d: dict[str, dict[str, float]] = {}
        scores_d: dict[str, float] = {}
        f20: dict[str, float] = {}
        f60: dict[str, float] = {}
        for c in codes:
            q = rng.uniform(0, 100)
            g = rng.uniform(0, 100)
            v = rng.uniform(0, 100)
            s = rng.uniform(0, 100)
            dims_d[c] = {"quality": q, "growth": g, "valuation": v, "shareholder": s}
            comp = 0.3 * q + 0.25 * g + 0.3 * v + 0.15 * s
            scores_d[c] = comp
            f20[c] = 0.0003 * (q - 50) + rng.gauss(0, 0.05)
            f60[c] = 0.0004 * (q - 50) + rng.gauss(0, 0.09)
        dims_out[d] = dims_d
        scores_out[d] = scores_d
        fwd20[d] = f20
        fwd60[d] = f60
    return scores_out, dims_out, {20: fwd20, 60: fwd60}


class TestBasics(unittest.TestCase):
    def test_average_ranks_with_ties(self) -> None:
        self.assertEqual(research.average_ranks([10, 20, 20, 30]), [1.0, 2.5, 2.5, 4.0])
        self.assertEqual(research.average_ranks([5, 1, 3]), [3.0, 1.0, 2.0])

    def test_spearman_perfect_and_insufficient(self) -> None:
        self.assertAlmostEqual(research.spearman([1, 2, 3, 4, 5], [10, 20, 30, 40, 50], min_n=5), 1.0, places=9)
        self.assertAlmostEqual(research.spearman([1, 2, 3, 4, 5], [5, 4, 3, 2, 1], min_n=5), -1.0, places=9)
        self.assertIsNone(research.spearman([1, 2], [1, 2], min_n=5))
        # 方差为 0
        self.assertIsNone(research.spearman([1, 1, 1, 1, 1], [1, 2, 3, 4, 5], min_n=5))

    def test_rank_ic_aligns_and_skips_missing(self) -> None:
        scores = {f"S{i}": float(i) for i in range(12)}
        fwd = {f"S{i}": float(i) * 0.01 for i in range(10)}
        ic, n = research.rank_ic(scores, fwd, min_names=10)
        self.assertEqual(n, 10)
        self.assertAlmostEqual(ic, 1.0, places=9)
        ic2, n2 = research.rank_ic(scores, {f"S{i}": 0.0 for i in range(3)}, min_names=10)
        self.assertIsNone(ic2)
        self.assertEqual(n2, 3)


class TestIcSummary(unittest.TestCase):
    def test_gate_refuses_insufficient_days(self) -> None:
        series = [{"date": f"d{i}", "ic": 0.1, "n": 50} for i in range(5)]
        s = research.ic_summary(series, n_trials=4, min_days=10)
        self.assertFalse(s["gate_ok"])
        self.assertIn("5 < 门槛 10", s["refusal"])
        self.assertNotIn("mean_ic", s)

    def test_bonferroni_tightens_threshold(self) -> None:
        # 12 天 IC 均值 0.025、标准差 0.02 → t≈4.3、p≈1.6e-5：单看显著，Bonferroni(10) 后 0.005 仍显著
        strong = [{"date": f"d{i}", "ic": 0.025 + (0.02 if i % 2 else -0.02) / 2, "n": 50} for i in range(12)]
        s_strong = research.ic_summary(strong, n_trials=10, min_days=10)
        self.assertTrue(s_strong["gate_ok"])
        self.assertTrue(s_strong["significant"])
        self.assertAlmostEqual(s_strong["alpha_bonferroni"], 0.005, places=9)

        # 构造 t≈2.6（p≈0.01）：单看 p<0.05 但 >0.005 → 过不了 Bonferroni
        vals = [0.021, 0.021, 0.021, 0.021, 0.021, 0.021, 0.021, 0.021, -0.012, -0.012, -0.012, -0.012]
        weak = [{"date": f"d{i}", "ic": v, "n": 50} for i, v in enumerate(vals)]
        s_weak = research.ic_summary(weak, n_trials=10, min_days=10)
        self.assertTrue(s_weak["gate_ok"])
        self.assertLess(s_weak["p"], 0.05)
        self.assertFalse(s_weak["significant"])
        s_raw = research.ic_summary(weak, n_trials=1, min_days=10)
        self.assertTrue(s_raw["significant"])

    def test_zero_variance_is_not_significant(self) -> None:
        series = [{"date": f"d{i}", "ic": 0.05, "n": 50} for i in range(12)]
        s = research.ic_summary(series, n_trials=1, min_days=10)
        self.assertTrue(s["gate_ok"])
        self.assertEqual(s["p"], 1.0)
        self.assertFalse(s["significant"])

    def test_n_eff_correction_shrinks_t(self) -> None:
        # 12 天：8 个 0.02、4 个 −0.01 → 均值 0.01、sd≈0.0148、t_naive≈2.35 → p≈0.019（m=1 显著）
        vals = [0.02] * 8 + [-0.01] * 4
        series = [{"date": f"d{i}", "ic": v, "n": 50} for i, v in enumerate(vals)]
        raw = research.ic_summary(series, n_trials=1, min_days=10)
        self.assertAlmostEqual(raw["t"], raw["t_naive"], places=3)
        self.assertAlmostEqual(raw["p"], raw["p_naive"], places=5)
        self.assertEqual(raw["n_eff"], 12.0)
        self.assertEqual(raw["inflation"], 1.0)
        self.assertTrue(raw["significant"])
        # 有效样本只有 4（V=3）→ t 缩小 sqrt(4/12)=0.577 倍到 ≈1.36，p≈0.17 >0.05，不再显著
        s = research.ic_summary(series, n_trials=1, min_days=10, n_eff=4)
        self.assertTrue(s["gate_ok"])
        self.assertEqual(s["n_eff"], 4.0)
        self.assertEqual(s["inflation"], 3.0)
        self.assertAlmostEqual(s["t"], s["t_naive"] * (4 / 12) ** 0.5, places=1)
        self.assertAlmostEqual(s["t_naive"], raw["t_naive"], places=3)
        self.assertGreater(s["p"], 0.05)
        self.assertFalse(s["significant"])
        # n_eff 夹在 [1, n]：传入 > n 不会让 t 比 n 天更大；非正数报错
        cap = research.ic_summary(series, min_days=10, n_eff=99)
        self.assertEqual(cap["n_eff"], 12.0)
        self.assertAlmostEqual(cap["t"], raw["t"], places=3)
        with self.assertRaises(research.ResearchError):
            research.ic_summary(series, min_days=10, n_eff=0)


class TestRandomBaseline(unittest.TestCase):
    def test_current_weights_beat_random_when_signal_is_real(self) -> None:
        # 未来收益直接由「按当前权重的综合分」驱动（弱噪声）：当前权重应接近最优 → p 值小
        scores, dims, _ = _make_panel(n_days=10, n_codes=40, seed=11)
        rng = random.Random(3)
        fwd20 = {
            d: {c: 0.004 * (scores[d][c] - 50.0) / 100.0 * 10 + rng.gauss(0, 0.002) for c in scores[d]}
            for d in scores
        }
        rw = research.random_weight_baseline(
            dims, fwd20, {"quality": 30, "growth": 25, "valuation": 30, "shareholder": 15},
            top_n=10, n_samples=25, seed=42, min_days=5,
        )
        self.assertTrue(rw["gate_ok"])
        self.assertIn("current", rw)
        self.assertLess(rw["p_value"], 0.2)

    def test_gate_refusal_and_determinism(self) -> None:
        scores, dims, fwd = _make_panel(n_days=3, n_codes=20)
        rw = research.random_weight_baseline(
            dims, fwd[20], {"quality": 30, "growth": 25, "valuation": 30, "shareholder": 15}, min_days=5
        )
        self.assertFalse(rw["gate_ok"])
        self.assertIn("3 < 门槛 5", rw["refusal"])

        scores, dims, fwd = _make_panel(n_days=6, n_codes=25, seed=3)
        w = {"quality": 30, "growth": 25, "valuation": 30, "shareholder": 15}
        a = research.random_weight_baseline(dims, fwd[20], w, top_n=10, n_samples=10, seed=1, min_days=5)
        b = research.random_weight_baseline(dims, fwd[20], w, top_n=10, n_samples=10, seed=1, min_days=5)
        self.assertEqual(a, b)  # 同 seed 可复现


class TestKendallW(unittest.TestCase):
    def test_perfect_agreement(self) -> None:
        r1 = {"A": 1, "B": 2, "C": 3, "D": 4, "E": 5}
        res = research.kendall_w([dict(r1), dict(r1), dict(r1)], min_years=3)
        self.assertTrue(res["gate_ok"])
        self.assertAlmostEqual(res["W"], 1.0, places=9)
        self.assertEqual(res["m"], 3)
        self.assertEqual(res["n"], 5)
        self.assertLess(res["p_approx"], 0.05)  # chi2=12, df=4 → p≈0.017

    def test_disagreement_lower_and_gate(self) -> None:
        r1 = {"A": 1, "B": 2, "C": 3, "D": 4, "E": 5}
        r2 = {"A": 5, "B": 4, "C": 3, "D": 2, "E": 1}
        r3 = {"A": 2, "B": 5, "C": 1, "D": 4, "E": 3}
        res = research.kendall_w([r1, r2, r3], min_years=3)
        self.assertTrue(res["gate_ok"])
        self.assertLess(res["W"], 0.5)
        ref = research.kendall_w([r1, r2], min_years=3)
        self.assertFalse(ref["gate_ok"])
        self.assertIn("2 期", ref["refusal"])

    def test_missing_object_gets_middle_rank(self) -> None:
        r1 = {"A": 1, "B": 2, "C": 3, "D": 4, "E": 5}
        r2 = {"A": 1, "B": 2, "C": 3, "D": 4}  # E 缺 → 平均名次 3
        r3 = {"A": 1, "B": 2, "C": 3, "D": 4, "E": 5}
        res = research.kendall_w([r1, r2, r3], min_years=3)
        self.assertTrue(res["gate_ok"])
        self.assertEqual(res["n"], 5)
        self.assertGreater(res["W"], 0.7)  # E 缺一期拿中间名次，W 从 1 降到 0.769


class TestPhaseSensitivity(unittest.TestCase):
    def test_phase_dependence_is_detected(self) -> None:
        dates = [f"2026-01-{i + 1:02d}" for i in range(30)]
        # 只有索引 % 5 == 0 的日期有正超额，其余为负 → 相位 0 明显最好
        out = research.phase_sensitivity(dates, 5, lambda d: 0.03 if dates.index(d) % 5 == 0 else -0.01, min_periods=4)
        self.assertTrue(out["gate_ok"])
        self.assertEqual(out["best_phase"], 0)
        self.assertAlmostEqual(out["spread"], 0.04, places=6)
        self.assertEqual(len(out["phases"]), 5)
        self.assertEqual(out["positive_phases"], 1)

    def test_gate_refuses_short_history(self) -> None:
        dates = [f"2026-01-{i + 1:02d}" for i in range(12)]
        out = research.phase_sensitivity(dates, 5, lambda d: 0.01, min_periods=4)
        self.assertFalse(out["gate_ok"])
        self.assertIn("12 个", out["refusal"])
        with self.assertRaises(research.ResearchError):
            research.phase_sensitivity(dates, 0, lambda d: 0.0)


class TestEvaluateAll(unittest.TestCase):
    def test_all_refuse_when_sample_too_small(self) -> None:
        scores, dims, fwd = _make_panel(n_days=2, n_codes=15)
        payload = research.evaluate_all(
            scores, dims, {}, current_weights={"quality": 30, "growth": 25, "valuation": 30, "shareholder": 15},
            horizons=[20, 60], min_days=10, min_years=3, period=5, min_periods=4,
        )
        self.assertTrue(payload["ic"]["rows"])  # 每一行都带了拒绝理由
        self.assertTrue(all(not r.get("gate_ok") for r in payload["ic"]["rows"]))
        self.assertIsNotNone(payload["ic"]["refusal"])
        self.assertFalse(payload["random_weights"]["gate_ok"])
        self.assertFalse(payload["kendall_w"]["gate_ok"])
        self.assertFalse(payload["phase"]["gate_ok"])
        inv = payload["inventory"]
        self.assertEqual(inv["days"], 2)
        self.assertEqual(inv["need_days"], 8)
        md = research.render_research_report({**payload, "as_of": "2026-01-02", "generated_at": "t"})
        self.assertIn("拒绝出数", md)
        self.assertIn("还需交易日", md)

    def test_ic_rows_refuse_but_phase_can_pass_on_enough_dates(self) -> None:
        """够多天但只有 10 只票：IC 因 min_names 仍拒绝；相位/基线按各自门槛判定。"""
        scores, dims, fwd = _make_panel(n_days=24, n_codes=12, seed=5)
        payload = research.evaluate_all(
            scores, dims, fwd,
            current_weights={"quality": 30, "growth": 25, "valuation": 30, "shareholder": 15},
            horizons=[20, 60], min_days=10, min_names=50, top_n=10, n_samples=10,
            min_years=3, period=5, min_periods=4,
        )
        # min_names=50 → 所有 IC 行拒绝
        self.assertTrue(all(not r.get("gate_ok") for r in payload["ic"]["rows"]))
        self.assertIsNotNone(payload["ic"]["refusal"])
        # 相位敏感性：24 天 / 5 相位 → 每相位 4~5 个周期，走完（fwd 由合成数据直接给定）
        self.assertTrue(payload["phase"]["gate_ok"])
        # Kendall W：24 天跨 1 个年份 → 期数 1 < 3 拒绝
        self.assertFalse(payload["kendall_w"]["gate_ok"])
        md = research.render_research_report({**payload, "as_of": "2026-01-24", "generated_at": "t"})
        self.assertIn("调仓相位敏感性", md)
        self.assertIn("最好相位", md)

    def test_exploration_pair_overlap_corrected_vs_scheduled(self) -> None:
        """探索集（逐日）t 按 n_eff 修正；预注册样本日（间隔=h）n_eff==n、V==1。"""
        scores, dims, fwd = _make_panel(n_days=25, n_codes=12, seed=9)
        dates = sorted(scores)
        idx = {d: i for i, d in enumerate(dates)}
        common = dict(current_weights={"quality": 1.0}, horizons=(20,), min_names=5, min_years=3,
                      period=5, holding=20, min_periods=4)
        exp = research.evaluate_all(scores, dims, {20: fwd[20]}, min_days=10, trade_index=idx, **common)
        self.assertEqual(exp["ic"]["sample_kind"], "exploration")
        rows = [r for r in exp["ic"]["rows"] if r.get("gate_ok")]
        self.assertTrue(rows)
        for r in rows:
            self.assertEqual(r["days"], 25)
            self.assertLess(r["n_eff"], r["days"])          # 重叠 → 有效样本变小
            self.assertGreater(r["inflation"], 5.0)          # n=25/h=20 → V≈14.7
            self.assertGreaterEqual(abs(r["t_naive"]), abs(r["t"]))  # 修正后 |t| 不增
        md = research.render_research_report({**exp, "as_of": "2026-01-25", "generated_at": "t"})
        self.assertIn("**探索集**", md)
        self.assertIn("| 天数 n | n_eff | V |", md)
        self.assertIn("重叠修正（方差膨胀", md)

        # 预注册样本日：dates[0] 与 dates[20] 相隔 20 个交易日 = h → 零重叠
        sch = research.evaluate_all(
            scores, dims, {20: fwd[20]}, min_days=2, dates_by_horizon={20: [dates[0], dates[20]]},
            trade_index=idx, **{**common, "min_periods": 1},
        )
        self.assertEqual(sch["ic"]["sample_kind"], "scheduled")
        ok2 = [r for r in sch["ic"]["rows"] if r.get("gate_ok")]
        self.assertTrue(ok2)
        for r in ok2:
            self.assertEqual(r["n_eff"], 2.0)
            self.assertEqual(r["inflation"], 1.0)
            self.assertEqual(r["t"], r["t_naive"])
        md2 = research.render_research_report({**sch, "as_of": "2026-01-25", "generated_at": "t"})
        self.assertIn("**预注册样本日**", md2)


class TestForwardExcess(unittest.TestCase):
    """前向超额必须用可执行口径（T+1 开盘入场），不能用信号日收盘价（same_close 前视）。"""

    @staticmethod
    def _bars(opens: list[float], dates: list[str]) -> list[dict]:
        return [{"date": d, "open": o, "close": o} for d, o in zip(dates, opens)]

    def test_entry_is_next_open_not_signal_close(self) -> None:
        dates = ["2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31", "2027-01-04", "2027-01-05"]
        # 信号日 12-30 收 10；12-31 跳空高开 11（隔夜 +10% 不可捕获）→ 01-04 开 12.1
        stock = self._bars([10, 10, 10, 11, 12.1, 13.0], dates)
        bench = self._bars([100, 100, 100, 100, 100, 100], dates)
        out = research.forward_excess({"2026-12-30": {"000001": 80.0}}, {"000001": stock}, bench, 1)
        # h=1：12-31 开盘 11 入场，01-04 开盘 12.1 出场 → +10.0%（若错用 12-30 收盘 10 会算成 +21%）
        self.assertAlmostEqual(out["2026-12-30"]["000001"], 12.1 / 11 - 1.0, places=9)
        self.assertNotAlmostEqual(out["2026-12-30"]["000001"], 12.1 / 10 - 1.0, places=3)
        # h=2：入场 12-31 开 11，出场 01-05 开 13
        out2 = research.forward_excess({"2026-12-30": {"000001": 80.0}}, {"000001": stock}, bench, 2)
        self.assertAlmostEqual(out2["2026-12-30"]["000001"], 13.0 / 11 - 1.0, places=9)

    def test_relative_to_benchmark_same_open_dates(self) -> None:
        dates = ["2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31", "2027-01-04"]
        stock = self._bars([10, 10, 10, 11, 11.55], dates)   # 11 → 11.55 = +5%
        bench = self._bars([100, 100, 100, 100, 101], dates)  # 100 → 101 = +1%
        out = research.forward_excess({"2026-12-30": {"000001": 80.0}}, {"000001": stock}, bench, 1)
        self.assertAlmostEqual(out["2026-12-30"]["000001"], 0.05 - 0.01, places=9)

    def test_missing_window_or_benchmark_is_skipped(self) -> None:
        dates = ["2026-12-29", "2026-12-30", "2026-12-31"]
        stock = self._bars([10, 10, 11], dates)
        bench = self._bars([100, 100, 101], dates)
        # 12-30 之后只剩 1 根（12-31），h=1 需要 i+2 → 不足窗口，跳过
        out = research.forward_excess({"2026-12-30": {"000001": 80.0}}, {"000001": stock}, bench, 1)
        self.assertEqual(out["2026-12-30"], {})
        # 没有该股 K 线 / 该日无 bar → 跳过
        out = research.forward_excess({"2026-12-30": {"999999": 80.0}}, {}, bench, 1)
        self.assertEqual(out["2026-12-30"], {})
        with self.assertRaises(research.ResearchError):
            research.forward_excess({}, {}, [], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
