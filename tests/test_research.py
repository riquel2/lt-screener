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


class TestTailExcess(unittest.TestCase):
    """A1 尾部超额：Top-N 与其余股票的 H 日前向超额差、n_eff 修正、走完窗口门槛。"""

    @staticmethod
    def _panel(days: int = 12, n_codes: int = 40, gap: float = 0.05, seed: int = 5):
        rng = random.Random(seed)
        scores: dict[str, dict[str, float]] = {}
        fwd: dict[str, dict[str, float]] = {}
        for i in range(days):
            d = f"2026-03-{i + 1:02d}"
            scores[d] = {f"S{j:02d}": float(j) for j in range(n_codes)}
            base = gap + rng.gauss(0, 0.004)
            fwd[d] = {
                f"S{j:02d}": (base + rng.gauss(0, 0.002) if j >= n_codes - 10 else rng.gauss(0, 0.002))
                for j in range(n_codes)
            }
        return scores, fwd

    def test_strong_tail_is_detected(self) -> None:
        scores, fwd = self._panel()
        te = research.tail_excess(scores, fwd, top_n=10, horizon=20, min_days=10)
        self.assertTrue(te["gate_ok"])
        self.assertEqual(te["days"], 12)
        self.assertEqual(te["n_trials"], 1)
        self.assertEqual(te["positive_days"], 12)
        self.assertAlmostEqual(te["top_mean"], 0.05, delta=0.01)
        self.assertAlmostEqual(te["rest_mean"], 0.0, delta=0.01)
        self.assertAlmostEqual(te["spread_mean"], te["top_mean"] - te["rest_mean"], places=4)
        self.assertGreater(te["t"], 5.0)
        self.assertTrue(te["significant"])
        self.assertEqual(len(te["series"]), 12)
        self.assertEqual(te["best"], max(s["top"] for s in te["series"]))
        # Bonferroni 家族放大 → 门槛收紧：m=10 时 alpha/m=0.005，若 t 只到 2.5 左右就可能翻成不显著
        te_strict = research.tail_excess(scores, fwd, top_n=10, horizon=20, min_days=10, n_trials=10)
        self.assertAlmostEqual(te_strict["alpha_bonferroni"], 0.005, places=9)
        self.assertTrue(te_strict["significant"])

    def test_n_eff_shrinks_t(self) -> None:
        # 信号调到 t_naive≈3：名义天数显著，n_eff=2 后不再显著
        scores, fwd = self._panel(days=12, gap=0.004, seed=5)
        raw = research.tail_excess(scores, fwd, top_n=10, horizon=20, min_days=10)
        eff = research.tail_excess(scores, fwd, top_n=10, horizon=20, min_days=10, n_eff=2.0)
        self.assertEqual(eff["n_eff"], 2.0)
        self.assertAlmostEqual(eff["inflation"], 6.0, places=2)
        self.assertAlmostEqual(eff["t"], raw["t_naive"] * (2.0 / 12) ** 0.5, delta=0.05)
        self.assertLess(abs(eff["t"]), abs(raw["t_naive"]))
        self.assertGreater(eff["p"], raw["p"])
        self.assertLess(raw["p"], 0.05)
        self.assertGreater(eff["p"], 0.05)
        self.assertTrue(raw["significant"])
        self.assertFalse(eff["significant"])

    def test_gate_refuses_short_history_or_too_few_names(self) -> None:
        scores, fwd = self._panel(days=5)
        te = research.tail_excess(scores, fwd, top_n=10, horizon=20, min_days=10)
        self.assertFalse(te["gate_ok"])
        self.assertIn("5 个 < 门槛 10", te["refusal"])
        self.assertIn("至少还需 5", te["refusal"])
        self.assertNotIn("top_mean", te)
        scores2, fwd2 = self._panel(days=12, n_codes=8)
        te2 = research.tail_excess(scores2, fwd2, top_n=10, min_days=10)
        self.assertFalse(te2["gate_ok"])
        self.assertEqual(te2["days"], 0)
        self.assertIn("0 个 < 门槛 10", te2["refusal"])


class TestMultipleTesting(unittest.TestCase):
    """A2 多重检验：DSR（期望最大 Sharpe 打折）与 PBO（CSCV 16 块）。"""

    def test_norm_ppf_matches_known_quantiles(self) -> None:
        self.assertAlmostEqual(research._norm_ppf(0.975), 1.9599639845, places=6)
        self.assertAlmostEqual(research._norm_ppf(0.95), 1.6448536269, places=6)
        self.assertAlmostEqual(research._norm_ppf(0.5), 0.0, places=9)
        for p in (0.001, 0.01, 0.3, 0.8, 0.999):
            self.assertAlmostEqual(research._norm_cdf(research._norm_ppf(p)), p, places=9)
        with self.assertRaises(research.ResearchError):
            research._norm_ppf(0.0)

    def test_expected_max_sharpe_grows_with_trials_and_variance(self) -> None:
        s2 = research.expected_max_sharpe(2, 0.01)
        s30 = research.expected_max_sharpe(30, 0.01)
        s300 = research.expected_max_sharpe(300, 0.01)
        self.assertGreater(s30, s2)
        self.assertGreater(s300, s30)
        self.assertGreater(research.expected_max_sharpe(30, 0.04), s30)
        self.assertEqual(research.expected_max_sharpe(30, 0.0), 0.0)
        self.assertEqual(research.expected_max_sharpe(1, 0.01), 0.0)

    def test_dsr_penalizes_more_trials_and_smaller_n_obs(self) -> None:
        rng = random.Random(21)
        series = [0.012 + rng.gauss(0, 0.02) for _ in range(40)]
        sr = research._series_stats(series)["sharpe"]
        self.assertGreater(sr, 0.4)
        # 试验间没有差异（全部同 SR）→ SR*=0 → DSR = PSR(SR>0) ≈ 0.999
        flat = research.deflated_sharpe(series, [sr] * 30)
        self.assertTrue(flat["gate_ok"])
        self.assertEqual(flat["sr0"], 0.0)
        self.assertGreater(flat["dsr"], 0.99)
        self.assertTrue(flat["significant"])
        # 试验间 SR 分散 → SR* 抬高 → DSR 下降；试验数越多 SR* 越高、DSR 越低
        wide5 = [sr + (i - 2) * 0.1 for i in range(5)]
        wide25 = [sr + (i - 12) * 0.1 for i in range(25)]
        d5 = research.deflated_sharpe(series, wide5)
        d25 = research.deflated_sharpe(series, wide25)
        self.assertGreater(d5["sr0"], 0.0)
        self.assertGreater(d25["sr0"], d5["sr0"])
        self.assertLess(d25["dsr"], d5["dsr"])
        self.assertFalse(d25["significant"])
        # n_obs 收缩（重叠修正）→ 正的 SR−SR* 被平方根压小 → DSR 下降
        flat_shrunk = research.deflated_sharpe(series, [sr] * 30, n_obs=6.0)
        self.assertEqual(flat_shrunk["n_obs"], 6.0)
        self.assertLess(flat_shrunk["dsr"], flat["dsr"])
        # n_obs 被夹在 [3, n]
        self.assertEqual(research.deflated_sharpe(series, wide25, n_obs=1.0)["n_obs"], 3.0)
        self.assertEqual(research.deflated_sharpe(series, wide25, n_obs=999.0)["n_obs"], 40.0)

    def test_dsr_gate_refusals(self) -> None:
        short = research.deflated_sharpe([0.01, 0.02, -0.01], [1.0, 0.5, 0.2])
        self.assertFalse(short["gate_ok"])
        self.assertIn("至少需要 4 期", short["refusal"])
        one = research.deflated_sharpe([0.01, 0.02, 0.03, 0.0], [1.0])
        self.assertFalse(one["gate_ok"])
        self.assertIn("试验数 1 < 2", one["refusal"])

    def test_pbo_low_when_one_trial_really_better(self) -> None:
        rng = random.Random(3)
        t_len, n = 60, 5
        mat = [
            [0.01 + rng.gauss(0, 0.005)] + [rng.gauss(0, 0.02) for _ in range(n - 1)]
            for _ in range(t_len)
        ]
        res = research.pbo_cscv(mat, blocks=6)
        self.assertTrue(res["gate_ok"])
        self.assertEqual(res["n_combos"], 20)       # C(6,3)
        self.assertEqual(res["block_len"], 10)
        self.assertLessEqual(res["pbo"], 0.2)
        self.assertFalse(res["overfit"])
        self.assertGreater(res["oos_sharpe_best"], 1.5)     # 真信号在样本外依然强
        self.assertGreater(res["is_sharpe_best"], 1.5)

    def test_pbo_high_for_pure_noise(self) -> None:
        rng = random.Random(4)
        t_len, n = 96, 8
        mat = [[rng.gauss(0, 0.02) for _ in range(n)] for _ in range(t_len)]
        res = research.pbo_cscv(mat, blocks=12)
        self.assertTrue(res["gate_ok"])
        self.assertEqual(res["periods"], 96)
        self.assertGreater(res["pbo"], 0.4)
        self.assertLess(res["pbo"], 0.7)
        self.assertTrue(res["overfit"])

    def test_pbo_gate_errors_and_subsampling(self) -> None:
        rng = random.Random(5)
        short = [[rng.gauss(0, 0.01) for _ in range(3)] for _ in range(10)]
        g = research.pbo_cscv(short, blocks=16)
        self.assertFalse(g["gate_ok"])
        self.assertIn("期数 10 不足", g["refusal"])
        single = [[rng.gauss(0, 0.01)] for _ in range(40)]
        self.assertIn("试验数 1 < 2", research.pbo_cscv(single, blocks=4)["refusal"])
        with self.assertRaises(research.ResearchError):
            research.pbo_cscv(short, blocks=3)
        with self.assertRaises(research.ResearchError):
            research.pbo_cscv([[0.1, 0.2], [0.3]], blocks=4)
        # 组合数超过上限 → 按 seed 抽样子集，且可复现
        mat = [[rng.gauss(0, 0.01) for _ in range(4)] for _ in range(60)]
        a = research.pbo_cscv(mat, blocks=6, max_combos=5, seed=2)
        b = research.pbo_cscv(mat, blocks=6, max_combos=5, seed=2)
        self.assertEqual(a["n_combos"], 5)
        self.assertEqual(a, b)

    def test_trial_matrix_alignment_and_consistency(self) -> None:
        _, dims, fwd = _make_panel(n_days=8, n_codes=20, seed=7)
        w = {"quality": 30, "growth": 25, "valuation": 30, "shareholder": 15}
        tm = research.trial_matrix(dims, fwd[20], w, top_n=5, n_samples=6, seed=1, min_days=5)
        self.assertTrue(tm["gate_ok"])
        self.assertEqual(len(tm["trials"]), 7)
        self.assertEqual([t["name"] for t in tm["trials"]], ["current"] + [f"random_{i:02d}" for i in range(6)])
        self.assertEqual(tm["days"], len(tm["dates"]))
        for t in tm["trials"]:
            self.assertEqual(len(t["series"]), tm["days"])
            self.assertTrue(all(isinstance(x, float) for x in t["series"]))
        for t in tm["trials"][1:]:
            self.assertAlmostEqual(sum(t["weights"].values()), 1.0, places=9)
        # 与 random_weight_baseline 的 current 完全一致（同一套采样）
        rw = research.random_weight_baseline(dims, fwd[20], w, top_n=5, n_samples=6, seed=1, min_days=5)
        cur_series = tm["trials"][0]["series"]
        self.assertAlmostEqual(rw["current"], round(sum(cur_series) / len(cur_series), 5), places=9)
        tm2 = research.trial_matrix(dims, fwd[20], w, top_n=5, n_samples=6, seed=1, min_days=5)
        self.assertEqual(tm["trials"][0]["series"], tm2["trials"][0]["series"])
        self.assertEqual(tm["trials"][3]["series"], tm2["trials"][3]["series"])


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

    def test_tail_dsr_pbo_wired_into_evaluate_all(self) -> None:
        """A1/A2 接入 evaluate_all：尾部超额与 DSR 出数、PBO 期数不足拒绝；报告含三节。"""
        scores, dims, fwd = _make_panel(n_days=24, n_codes=40, seed=13)
        payload = research.evaluate_all(
            scores, dims, {20: fwd[20]},
            current_weights={"quality": 30, "growth": 25, "valuation": 30, "shareholder": 15},
            horizons=[20], min_days=10, min_names=10, top_n=10, n_samples=8, seed=42,
            min_years=3, period=5, holding=20, min_periods=1,
        )
        te = payload["tail_excess"]
        self.assertTrue(te["gate_ok"])
        self.assertEqual(te["horizon"], 20)
        self.assertEqual(te["top_n"], 10)
        self.assertEqual(te["days"], 24)
        self.assertEqual(te["n_trials"], 5)                 # (4 维 + 综合) × 1 horizon
        self.assertAlmostEqual(te["alpha_bonferroni"], 0.01, places=9)
        self.assertEqual(te["label"], "综合分")
        self.assertEqual(len(te["series"]), 24)

        dsr = payload["dsr"]
        self.assertTrue(dsr["gate_ok"])
        self.assertEqual(dsr["horizon"], 20)
        self.assertEqual(dsr["n_trials"], 9)                # 当前 + 8 组随机权重
        self.assertGreaterEqual(dsr["dsr"], 0.0)
        self.assertLessEqual(dsr["dsr"], 1.0)
        self.assertEqual(dsr["threshold"], 0.95)

        pbo = payload["pbo"]
        self.assertFalse(pbo["gate_ok"])                    # 24 期 < 16 块 × 2 期
        self.assertIn("期数 24 不足", pbo["refusal"])

        md = research.render_research_report({**payload, "as_of": "2026-01-24", "generated_at": "t"})
        self.assertIn("## 三、尾部超额", md)
        self.assertIn("## 四、多重检验", md)
        self.assertIn("DSR", md)
        self.assertIn("PBO", md)
        self.assertIn("## 六、Kendall W", md)
        self.assertIn("## 七、调仓相位敏感性", md)
        self.assertIn("PBO ≤ 0.5" if pbo.get("gate_ok") else "期数 24 不足", md)

    def test_pbo_outputs_when_enough_periods(self) -> None:
        """48 期 × 6 试验：CSCV 16 块（每块 3 期）可通过并给出 PBO 数值。"""
        scores, dims, fwd = _make_panel(n_days=48, n_codes=20, seed=17)
        payload = research.evaluate_all(
            scores, dims, {20: fwd[20]},
            current_weights={"quality": 30, "growth": 25, "valuation": 30, "shareholder": 15},
            horizons=[20], min_days=10, min_names=5, top_n=5, n_samples=5, seed=7,
            min_years=3, period=5, holding=20, min_periods=1,
        )
        pbo = payload["pbo"]
        self.assertTrue(pbo["gate_ok"])
        self.assertEqual(pbo["blocks"], 16)
        self.assertEqual(pbo["periods"], 48)
        self.assertEqual(pbo["block_len"], 3)
        self.assertEqual(pbo["n_combos"], 12870)
        self.assertGreaterEqual(pbo["pbo"], 0.0)
        self.assertLessEqual(pbo["pbo"], 1.0)
        md = research.render_research_report({**payload, "as_of": "2026-01-48", "generated_at": "t"})
        self.assertIn("CSCV 切 16 块", md)
        self.assertIn("**PBO = ", md)
        self.assertIn("训练最优组合的 Sharpe", md)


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


class TestSubperiodAndTrainHold(unittest.TestCase):
    """B3：子区间稳健性 + 训练/持有切分（与试验矩阵同口径）。"""

    def _tm(self, seed: int = 3, n: int = 60, trials: int = 5, two_years: bool = True) -> dict:
        """构造 gate_ok 的 trial_matrix 结果；试验 0 稳定为正，其余随机。"""
        rng = random.Random(seed)
        dates = [f"2025-{1 + i // 28:02d}-{1 + i % 28:02d}" for i in range(n // 2)] if two_years else []
        dates += [f"2026-{1 + i // 28:02d}-{1 + i % 28:02d}" for i in range(n - n // 2)] if two_years else                  [f"2026-{1 + i // 28:02d}-{1 + i % 28:02d}" for i in range(n)]
        cur = [0.01 + rng.gauss(0, 0.004) for _ in range(n)]
        trials_list = [{"name": "current", "weights": {"q": 1.0}, "series": cur}]
        for i in range(trials - 1):
            trials_list.append({"name": f"random_{i:02d}", "weights": {"q": 1.0},
                                "series": [rng.gauss(0, 0.02) for _ in range(n)]})
        return {"gate_ok": True, "refusal": None, "days": n, "dates": dates, "top_n": 10,
                "trials": trials_list}

    def test_subperiod_by_year(self) -> None:
        tm = self._tm()
        res = research.subperiod_stability(tm, min_days_per=8)
        self.assertTrue(res["gate_ok"])
        self.assertEqual(res["years"], 2)
        ys = {r["year"]: r for r in res["by_year"]}
        self.assertIn("2025", ys)
        self.assertIn("2026", ys)
        self.assertGreaterEqual(ys["2025"]["n"], 8)
        # 试验 0 是稳定正信号：两年都应为正
        self.assertGreater(ys["2025"]["mean"], 0)
        self.assertGreater(ys["2026"]["mean"], 0)
        self.assertEqual(res.get("negative_years"), 0)

    def test_subperiod_refuses_single_year(self) -> None:
        tm = self._tm(two_years=False)
        res = research.subperiod_stability(tm)
        self.assertFalse(res["gate_ok"])
        self.assertIn("年度", res["refusal"])

    def test_subperiod_refuses_bad_tm(self) -> None:
        res = research.subperiod_stability({"gate_ok": False, "refusal": "没数据"})
        self.assertFalse(res["gate_ok"])
        self.assertEqual(res["refusal"], "没数据")

    def test_train_hold_best_train_trial_blind_tested(self) -> None:
        tm = self._tm()
        res = research.train_hold_split(tm, min_train=6, min_hold=6)
        self.assertTrue(res["gate_ok"])
        self.assertEqual(res["n"], 60)
        self.assertEqual(res["train_n"], res["hold_n"])
        self.assertIsNotNone(res["split_date"])
        self.assertEqual(res["n_trials"], 5)
        # 样本内最优方案是某个具体名字；当前权重是候选之一
        self.assertIn(res["best_name"], {"current", "random_00", "random_01", "random_02", "random_03"})
        self.assertIn(res["current_rank_hold"], range(1, 6))
        # 试验 0 训练均值应接近 0.01（稳定正信号），盲测也接近
        self.assertGreater(res["current_train_mean"], 0.005)
        self.assertGreater(res["current_hold_mean"], 0.0)

    def test_train_hold_refuses_short_series(self) -> None:
        tm = self._tm(n=10)
        res = research.train_hold_split(tm, min_train=6, min_hold=6)
        self.assertFalse(res["gate_ok"])
        self.assertIn("训练", res["refusal"])

    def test_train_hold_refuses_bad_tm(self) -> None:
        res = research.train_hold_split({"gate_ok": False, "refusal": "没数据"})
        self.assertFalse(res["gate_ok"])

    def test_evaluate_all_includes_b3_and_render(self) -> None:
        scores, dims, fwd = _make_panel(n_days=24, n_codes=40)
        payload = research.evaluate_all(
            scores, dims, {20: fwd},
            current_weights={"quality": 30, "growth": 25, "valuation": 30, "shareholder": 15},
            horizons=(20,), top_n=10, n_samples=8, min_days=10, min_periods=1,
        )
        self.assertIn("subperiod", payload)
        self.assertIn("train_hold", payload)
        md = research.render_research_report({**payload, "as_of": "2026-01-24", "generated_at": "t"})
        self.assertIn("## 五、子区间稳健性与训练/持有切分", md)
        self.assertIn("训练/持有切分", md)
        self.assertIn("## 六、Kendall W", md)
        self.assertIn("## 七、调仓相位敏感性", md)


class TestDroppedDimDisclosure(unittest.TestCase):
    """审查意见 3/4：维度覆盖门槛、返回契约键集一致、dropped_dims/生效权重透传与报告披露。"""

    W = {"quality": 30, "growth": 25, "valuation": 30, "shareholder": 15}
    LABELS = {"quality": "质量/护城河", "growth": "成长性", "valuation": "估值水位", "shareholder": "股东回报"}

    @staticmethod
    def _panel(n_days: int = 24, seed: int = 4):
        scores, dims, fwd = _make_panel(n_days=n_days, n_codes=20, seed=seed)
        for d in dims:
            for c in dims[d]:
                dims[d][c]["shareholder"] = None  # 湖无股息数据 → 股东回报零覆盖
        return scores, dims, fwd

    def test_zero_coverage_dropped_and_reweighted(self) -> None:
        _, dims, fwd = self._panel(n_days=10)
        tm = research.trial_matrix(dims, fwd[20], self.W, top_n=5, n_samples=4, seed=1, min_days=5)
        self.assertTrue(tm["gate_ok"])
        self.assertEqual(tm["dropped_dims"], ["shareholder"])
        self.assertEqual(set(tm["effective_weights"]), {"quality", "growth", "valuation"})
        self.assertAlmostEqual(tm["effective_weights"]["quality"], 30 / 85, places=9)
        self.assertAlmostEqual(tm["effective_weights"]["growth"], 25 / 85, places=9)
        self.assertAlmostEqual(sum(tm["effective_weights"].values()), 1.0, places=9)
        self.assertEqual(tm["dim_coverage"]["shareholder"], 0.0)
        self.assertAlmostEqual(tm["dim_coverage"]["quality"], 1.0, places=3)
        # 当前方案在生效维度上重归一（与 engine.score_pool 同口径）
        self.assertAlmostEqual(sum(tm["trials"][0]["weights"].values()), 1.0, places=9)

    def test_thin_coverage_gate_and_consistent_keys(self) -> None:
        _, dims, fwd = self._panel(n_days=10)
        # growth 仅前 2 天、每天 10/20 只有值 → 覆盖率 10%（旧 cov>0 判可用，现应剔除）
        for i, d in enumerate(sorted(dims)):
            for j, c in enumerate(sorted(dims[d])):
                if i >= 2 or j >= 10:
                    dims[d][c]["growth"] = None
        tm = research.trial_matrix(dims, fwd[20], self.W, top_n=5, n_samples=3, seed=1, min_days=5)
        self.assertTrue(tm["gate_ok"])
        self.assertEqual(set(tm["dropped_dims"]), {"shareholder", "growth"})
        self.assertAlmostEqual(tm["dim_coverage"]["growth"], 0.10, places=2)
        self.assertEqual(set(tm["effective_weights"]), {"quality", "valuation"})
        ok_keys = set(tm)
        # 门槛可调：调到 0.05 后 growth 不再被剔除；但薄覆盖会隐性缩池——只有前 2 天
        # 有票全维非空 → 有效截面 2 < 门槛 5，反而整份矩阵拒绝出数（覆盖门槛要挡的正是这个）
        tm_low = research.trial_matrix(
            dims, fwd[20], self.W, top_n=5, n_samples=3, seed=1, min_days=5, min_dim_coverage=0.05
        )
        self.assertFalse(tm_low["gate_ok"])
        self.assertNotIn("growth", tm_low["dropped_dims"])
        self.assertIn("有效截面", tm_low["refusal"])
        # 返回契约：早退/拒绝路径与成功路径键集一致（旧实现早退分支缺 dropped_dims → KeyError）
        tm_days = research.trial_matrix(dims, fwd[20], self.W, top_n=5, n_samples=3, seed=1, min_days=999)
        self.assertFalse(tm_days["gate_ok"])
        self.assertEqual(set(tm_days), ok_keys)
        self.assertEqual(set(tm_days["dropped_dims"]), {"shareholder", "growth"})
        tm_none = research.trial_matrix(
            dims, fwd[20], self.W, top_n=5, n_samples=3, seed=1, min_days=5, min_dim_coverage=2.0
        )
        self.assertFalse(tm_none["gate_ok"])
        self.assertEqual(set(tm_none), ok_keys)
        self.assertIn("覆盖率门槛", tm_none["refusal"])
        self.assertEqual(set(tm_none["dropped_dims"]), set(self.W))
        # 基线包装层同样透出（拒绝路径也不丢键）
        rw = research.random_weight_baseline(dims, fwd[20], self.W, top_n=5, n_samples=3, seed=1, min_days=999)
        self.assertFalse(rw["gate_ok"])
        self.assertEqual(set(rw["dropped_dims"]), {"shareholder", "growth"})
        self.assertEqual(set(rw["effective_weights"]), {"quality", "valuation"})

    def test_evaluate_all_exposes_weights_and_report_discloses(self) -> None:
        scores, dims, fwd = self._panel(n_days=24)
        payload = research.evaluate_all(
            scores, dims, {20: fwd[20]}, current_weights=self.W, labels=self.LABELS,
            horizons=[20], min_days=10, min_names=5, top_n=5, n_samples=5, seed=1,
            min_years=3, period=5, holding=20, min_periods=1,
        )
        wts = payload["weights"]
        self.assertEqual(wts["dropped_dims"], ["shareholder"])
        self.assertAlmostEqual(wts["effective_weights"]["quality"], 30 / 85, places=9)
        self.assertEqual(wts["current"]["shareholder"], 15.0)
        self.assertEqual(payload["random_weights"]["dropped_dims"], ["shareholder"])
        self.assertAlmostEqual(payload["random_weights"]["effective_weights"]["quality"], 30 / 85, places=9)
        md = research.render_research_report({**payload, "as_of": "2026-01-24", "generated_at": "t"})
        self.assertIn("随机参数基线（3 维权重随机采样）", md)
        self.assertIn("权重口径", md)
        self.assertIn("股东回报（覆盖率 0.0%）", md)
        self.assertIn("质量/护城河 0.353", md)
        # 第二、四、五节各披露一次
        self.assertEqual(md.count("> 权重口径："), 3)
        self.assertNotIn("四维权重随机采样", md)
        # 无维度被剔除时不出现口径注记（正常报告不被打扰）
        scores2, dims2, fwd2 = _make_panel(n_days=24, n_codes=40, seed=13)
        payload2 = research.evaluate_all(
            scores2, dims2, {20: fwd2[20]}, current_weights=self.W, labels=self.LABELS,
            horizons=[20], min_days=10, min_names=10, top_n=10, n_samples=8, seed=42,
            min_years=3, period=5, holding=20, min_periods=1,
        )
        self.assertEqual(payload2["weights"]["dropped_dims"], [])
        md2 = research.render_research_report({**payload2, "as_of": "2026-01-24", "generated_at": "t"})
        self.assertNotIn("权重口径", md2)
        self.assertIn("随机参数基线（4 维权重随机采样）", md2)


class TestReplayPerformance(unittest.TestCase):
    """单期回放（replay_performance）：T+1 开盘买 → until 收盘卖，等权、含提前停牌/缺失。"""

    BENCH = [
        {"date": "2024-12-31", "open": 90.0, "close": 91.0},
        {"date": "2025-01-02", "open": 100.0, "close": 99.0},
        {"date": "2026-12-31", "open": 110.0, "close": 121.0},
    ]
    BARS = {
        "A": [
            {"date": "2024-12-31", "open": 1.0, "close": 1.0},        # as_of 当日及之前不参与入场
            {"date": "2025-01-02", "open": 10.0, "close": 10.5},
            {"date": "2025-06-30", "open": 11.0, "close": 12.0},
            {"date": "2026-12-31", "open": 20.0, "close": 22.0},        # 22/10-1 = +120%
        ],
        "B": [
            {"date": "2025-01-02", "open": 20.0, "close": 19.0},
            {"date": "2026-12-31", "open": 18.0, "close": 18.0},        # 18/20-1 = -10%
        ],
        "C": [
            {"date": "2025-01-02", "open": 5.0, "close": 5.0},
            {"date": "2025-06-30", "open": 4.0, "close": 4.0},          # 4/5-1 = -20%，2025-06-30 后停牌
        ],
        "ONEBAR": [{"date": "2025-01-02", "open": 8.0, "close": 8.0}],  # 不足 2 根 → missing
    }

    def test_window_returns_excess_and_truncation(self) -> None:
        r = research.replay_performance(self.BARS, self.BENCH, ["A", "B", "C", "ONEBAR", "NODATA", "A"], "2025-01-01", "2026-12-31")
        self.assertEqual(r["entry_date"], "2025-01-02")
        self.assertEqual(r["exit_date"], "2026-12-31")
        self.assertAlmostEqual(r["bench_return"], 121.0 / 100.0 - 1.0, places=12)
        self.assertEqual(r["n"], 3)
        self.assertEqual(r["missing"], ["ONEBAR", "NODATA"])
        # 重复代码只计一次
        self.assertEqual(sorted(r["per_code"]), ["A", "B", "C"])
        a, b, c = r["per_code"]["A"], r["per_code"]["B"], r["per_code"]["C"]
        self.assertAlmostEqual(a["return"], 1.2, places=12)
        self.assertAlmostEqual(a["excess"], 1.2 - 0.21, places=12)
        self.assertFalse(a["truncated"])
        self.assertEqual(a["entry_date"], "2025-01-02")
        self.assertAlmostEqual(b["return"], -0.10, places=12)
        self.assertAlmostEqual(c["return"], -0.20, places=12)
        self.assertTrue(c["truncated"])
        self.assertEqual(c["exit_date"], "2025-06-30")
        self.assertEqual(r["n_truncated"], 1)
        self.assertAlmostEqual(r["mean_return"], (1.2 - 0.10 - 0.20) / 3, places=12)
        self.assertAlmostEqual(r["median_return"], -0.10, places=12)
        self.assertAlmostEqual(r["excess"], (1.2 - 0.10 - 0.20) / 3 - 0.21, places=12)
        # 只有 A 跑赢基准（+120% > +21%）
        self.assertAlmostEqual(r["win_rate"], 1 / 3, places=12)

    def test_unsorted_bars_and_all_missing(self) -> None:
        unsorted = {"A": list(reversed(self.BARS["A"]))}
        r = research.replay_performance(unsorted, list(reversed(self.BENCH)), ["A"], "2025-01-01", "2026-12-31")
        self.assertAlmostEqual(r["per_code"]["A"]["return"], 1.2, places=12)
        empty = research.replay_performance(self.BARS, self.BENCH, [], "2025-01-01", "2026-12-31")
        self.assertEqual(empty["n"], 0)
        self.assertIsNone(empty["mean_return"])
        self.assertIsNone(empty["excess"])
        self.assertIsNone(empty["win_rate"])
        self.assertEqual(empty["per_code"], {})

    def test_invalid_range_or_short_bench_raises(self) -> None:
        with self.assertRaises(research.ResearchError):
            research.replay_performance(self.BARS, self.BENCH, ["A"], "2026-12-31", "2025-01-01")
        with self.assertRaises(research.ResearchError):
            research.replay_performance(self.BARS, self.BENCH, ["A"], "2025-01-01", "2025-01-01")
        one_bench = [b for b in self.BENCH if b["date"] == "2025-01-02"]
        with self.assertRaises(research.ResearchError):
            research.replay_performance(self.BARS, one_bench, ["A"], "2025-01-01", "2026-12-31")


if __name__ == "__main__":
    unittest.main(verbosity=2)
