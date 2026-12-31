"""截面日抽样方案（sampling.py）的单元测试：offset 嵌套、解析间隔、有效样本、功效、regime、CLI。"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from lt_screener import cli, research, sampling  # noqa: E402


def _weekdays(start: str = "2027-01-04", n: int = 260) -> list[str]:
    """合成交易日序列：周一至周五（测试不依赖真实日历）。"""
    d = date.fromisoformat(start)
    out: list[str] = []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


class TestOffsets(unittest.TestCase):
    def test_offsets_nested_and_deterministic(self) -> None:
        off = sampling.derive_offsets(42, 5, [20, 60])
        self.assertEqual(set(off), {20, 60})
        self.assertEqual(off[20]["step"], 4)
        self.assertEqual(off[60]["step"], 12)
        self.assertTrue(1 <= off[20]["offset"] <= 4)
        self.assertTrue(1 <= off[60]["offset"] <= 12)
        # 嵌套：长窗口 offset = 短窗口 offset + step_short 的整数倍 → S60 ⊂ S20
        self.assertEqual((off[60]["offset"] - off[20]["offset"]) % 4, 0)
        self.assertEqual(off, sampling.derive_offsets(42, 5, [20, 60]))
        # 不同种子至少有一个 offset 不同（相位由种子决定，不是固定 1）
        differs = any(
            sampling.derive_offsets(s, 5, [20, 60]) != off for s in range(1, 12)
        )
        self.assertTrue(differs)

    def test_bad_inputs_raise(self) -> None:
        with self.assertRaises(sampling.SamplePlanError):
            sampling.derive_offsets(42, 5, [22])          # 不是 grid 整数倍
        with self.assertRaises(sampling.SamplePlanError):
            sampling.derive_offsets(42, 5, [20, 30])      # step 4 / 6 不能嵌套
        with self.assertRaises(sampling.SamplePlanError):
            sampling.build_plan("2027-01-04", grid=0)
        with self.assertRaises(sampling.SamplePlanError):
            sampling.build_plan("2027-01-04", grid=10)  # 网格固定为每周最后交易日（5）
        with self.assertRaises(sampling.SamplePlanError):
            sampling.build_plan("2027-01-04", horizons=[])

    def test_build_plan_fields(self) -> None:
        plan = sampling.build_plan("2027-01-04", grid=5, horizons=(20, 60), seed=42)
        self.assertEqual(plan["schema"], 1)
        self.assertEqual(plan["anchor"], "2027-01-04")
        self.assertEqual(plan["grid"], 5)
        self.assertEqual(plan["seed"], 42)
        self.assertEqual(set(plan["horizons"]), {"20", "60"})
        self.assertEqual(sampling.validate_plan(plan), [])


class TestResolveAndValidate(unittest.TestCase):
    def setUp(self) -> None:
        self.days = _weekdays()
        self.plan = sampling.build_plan(self.days[0], grid=5, horizons=(20, 60), seed=42)
        self.resolved = sampling.resolve_plan(self.plan, self.days)
        self.index = {d: i for i, d in enumerate(self.days)}

    def test_spacing_is_exact_horizon(self) -> None:
        s20 = self.resolved[20]
        s60 = self.resolved[60]
        self.assertTrue(len(s20) >= 10 and len(s60) >= 3)
        for h, ds in ((20, s20), (60, s60)):
            gaps = [self.index[b] - self.index[a] for a, b in zip(ds, ds[1:])]
            self.assertTrue(all(g == h for g in gaps), gaps[:3])
            self.assertTrue(all(d > self.plan["anchor"] for d in ds))
        # 网格点 = 每周最后一个交易日（合成日历里是周五）；第 j 个网格点下标 = 5j - 1
        for d in s20 + s60:
            self.assertEqual(date.fromisoformat(d).weekday(), 4, d)
            self.assertEqual(self.index[d] % 5, 4, d)
        # 第 j 个网格点（j 从 1 起）= 锚定周之后第 j 周的周五；锚定周本身被排除
        r20 = self.plan["horizons"]["20"]["offset"]
        self.assertEqual(self.index[s20[0]], 5 * (r20 + 1) - 1)
        r60 = self.plan["horizons"]["60"]["offset"]
        self.assertEqual(self.index[s60[0]], 5 * (r60 + 1) - 1)

    def test_s60_is_subset_of_s20(self) -> None:
        self.assertTrue(set(self.resolved[60]) <= set(self.resolved[20]))

    def test_week_grid_excludes_anchor_week_and_takes_week_last(self) -> None:
        grid = sampling.week_grid(self.days, self.days[0])
        self.assertEqual(grid[0], "2027-01-15")           # 锚定日所在周（W01）整周被排除
        self.assertTrue(all(date.fromisoformat(d).weekday() == 4 for d in grid))

    def test_holiday_week_gap_is_short_but_still_valid(self) -> None:
        # 挖掉某周周三（模拟节假日），该周最后交易日变为周四，4 周间隔变成 19 个交易日
        hol = "2027-02-03"  # 周三（2027-02-01 是周一）
        days = [d for d in self.days if d != hol]
        plan = sampling.build_plan(days[0], grid=5, horizons=(20, 60), seed=42)
        res = sampling.resolve_plan(plan, days)
        idx = {d: i for i, d in enumerate(days)}
        gaps = [idx[b] - idx[a] for a, b in zip(res[20], res[20][1:])]
        self.assertLess(min(gaps), 20)                     # 节假日周造成 19 天
        self.assertLessEqual(max(gaps), 20)                # 不会超过 20（非重叠的下界保证）
        self.assertEqual(sampling.validate_plan(plan, days), [])

    def test_week_with_no_trading_day_contributes_no_grid_point(self) -> None:
        days = [d for d in self.days if not d.startswith("2027-01-18") and not d.startswith("2027-01-19")
                and not d.startswith("2027-01-20") and not d.startswith("2027-01-21")
                and not d.startswith("2027-01-22")]
        grid = sampling.week_grid(days, days[0])
        self.assertNotIn("2027-01-22", grid)
        self.assertEqual(len(grid), len(sampling.week_grid(self.days, self.days[0])) - 1)

    def test_validate_plan_passes_and_catches_tamper(self) -> None:
        self.assertEqual(sampling.validate_plan(self.plan, self.days), [])
        bad = json.loads(json.dumps(self.plan))
        bad["horizons"]["60"]["offset"] = bad["horizons"]["20"]["offset"] + 1  # 破坏嵌套
        self.assertTrue(sampling.validate_plan(bad, self.days))
        bad2 = json.loads(json.dumps(self.plan))
        bad2["horizons"]["20"]["step"] = 5  # 与 h/grid 不符 + 间隔不再是 20
        self.assertTrue(sampling.validate_plan(bad2, self.days))

    def test_resolve_requires_anchor_first(self) -> None:
        with self.assertRaises(sampling.SamplePlanError):
            sampling.resolve_plan(self.plan, self.days[1:])


class TestEffectiveN(unittest.TestCase):
    def test_daily_overlapping_inflates(self) -> None:
        dates = [f"d{i:03d}" for i in range(60)]
        idx = {d: i for i, d in enumerate(dates)}
        eff = sampling.effective_n(dates, 20, idx)
        self.assertEqual(eff["n"], 60)
        # 精确重叠模型：V = 1 + (2/60)·Σ_{d=1..19}(60−d)(1−d/20) = 17.783 → n_eff = 60/17.783 = 3.374
        # （旧版 span/h 粗算 = 79/20 = 3.95 会高估 n_eff 约 17%，已弃用）
        self.assertEqual(eff["span"], 79)
        self.assertAlmostEqual(eff["inflation"], 17.78, places=2)
        self.assertAlmostEqual(eff["n_eff"], 3.37, places=2)

    def test_partial_overlap_two_samples(self) -> None:
        # 两个样本日差 1 天、h=20：重叠 19/20 → V = 1 + 2·0.95/2 = 1.95，n_eff = 2/1.95 = 1.03
        eff = sampling.effective_n(["d0", "d1"], 20, {"d0": 0, "d1": 1})
        self.assertAlmostEqual(eff["inflation"], 1.95, places=2)
        self.assertAlmostEqual(eff["n_eff"], 1.03, places=2)

    def test_boundary_gap_h_plus_minus_one(self) -> None:
        # 间隔 = h 零重叠 → V=1、n_eff=n；间隔 19 重叠 1 天 → V = 1 + 2·(1/20)/2 = 1.05
        up = sampling.effective_n(["a", "b"], 20, {"a": 0, "b": 20})
        self.assertEqual(up["n_eff"], 2.0)
        self.assertAlmostEqual(up["inflation"], 1.0, places=2)
        down = sampling.effective_n(["a", "b"], 20, {"a": 0, "b": 19})
        self.assertAlmostEqual(down["inflation"], 1.05, places=2)
        self.assertAlmostEqual(down["n_eff"], 1.9, places=2)

    def test_non_overlapping_inflation_is_one(self) -> None:
        dates = [f"d{i:03d}" for i in range(0, 240, 20)]  # 12 个，交易日序号间隔 20
        idx = {f"d{i:03d}": i for i in range(0, 240, 20)}
        eff = sampling.effective_n(dates, 20, idx)
        self.assertEqual(eff["n"], 12)
        self.assertAlmostEqual(eff["n_eff"], 12.0, places=2)
        self.assertAlmostEqual(eff["inflation"], 1.0, places=2)

    def test_empty_and_single(self) -> None:
        self.assertEqual(sampling.effective_n([], 20, {})["n"], 0)
        eff = sampling.effective_n(["a"], 20, {"a": 0})
        self.assertEqual(eff["n_eff"], 1.0)
        with self.assertRaises(sampling.SamplePlanError):
            sampling.effective_n(["a"], 0, {"a": 0})


class TestPower(unittest.TestCase):
    def test_known_values(self) -> None:
        # m=1: ((1.95996+0.84162)*0.08/0.05)^2 ≈ 20.09 → 21
        self.assertEqual(sampling.required_n(0.05, 0.08, m=1), 21)
        # m=10: ((2.80703+0.84162)*0.08/0.05)^2 ≈ 34.08 → 35
        self.assertEqual(sampling.required_n(0.05, 0.08, m=10), 35)

    def test_monotonic(self) -> None:
        self.assertLess(sampling.required_n(0.10, 0.08, m=10), sampling.required_n(0.05, 0.08, m=10))
        self.assertGreater(sampling.required_n(0.05, 0.12, m=10), sampling.required_n(0.05, 0.08, m=10))
        self.assertGreater(sampling.required_n(0.05, 0.08, m=10), sampling.required_n(0.05, 0.08, m=1))

    def test_bad_inputs(self) -> None:
        for kwargs in ({"ic": 0.0, "sd": 0.08}, {"ic": 0.05, "sd": 0.0}, {"ic": 0.05, "sd": 0.08, "m": 0}):
            with self.assertRaises(sampling.SamplePlanError):
                sampling.required_n(**kwargs)
        with self.assertRaises(sampling.SamplePlanError):
            sampling.required_n(0.05, 0.08, alpha=1.5)

    def test_power_rows(self) -> None:
        rows = sampling.power_rows(m=10)
        self.assertEqual(len(rows), len(sampling.POWER_SDS) * len(sampling.POWER_ICS))
        self.assertTrue(all({"sd", "ic", "n"} <= set(r) for r in rows))


class TestRegime(unittest.TestCase):
    def test_labels(self) -> None:
        flat = [100.0] * 300
        self.assertEqual(sampling.regime_label(flat), "震荡")
        self.assertEqual(sampling.regime_label(flat[:-1] + [120.0]), "牛")
        self.assertEqual(sampling.regime_label(flat[:-1] + [88.0]), "熊")
        self.assertEqual(sampling.regime_label([100.0] * 50), "未知")
        self.assertEqual(sampling.regime_label([]), "未知")


class TestPlanMarkdown(unittest.TestCase):
    def test_render_contains_progress_and_power(self) -> None:
        days = _weekdays()
        plan = sampling.build_plan(days[0], grid=5, horizons=(20, 60), seed=42)
        resolved = sampling.resolve_plan(plan, days)
        s20 = resolved[20]
        md = sampling.plan_markdown(
            plan,
            resolved=resolved,
            snapshot_dates=[s20[0]],
            n_trials=10,
            target_by_horizon={20: 10},
            horizon_end=days[-1],
            trade_days=days,
        )
        self.assertIn("# 样本外验证 · 截面日抽样计划", md)
        self.assertIn(f"**{days[0]}**", md)
        self.assertIn("已落库 **1** 个", md)
        self.assertIn("还差 **9** 个", md)
        self.assertIn("sd=0.08", md)
        self.assertIn("重叠修正：n_eff =", md)
        # m=10、IC=0.05：sd=0.08 → 35，sd=0.12 → 77（与 required_n 一致）
        self.assertEqual(sampling.required_n(0.05, 0.08, m=10), 35)
        self.assertEqual(sampling.required_n(0.05, 0.12, m=10), 77)
        self.assertIn("| IC=0.05 | 35 | 77 |", md)

    def test_calendar_fallback_notice(self) -> None:
        days = _weekdays()
        plan = sampling.build_plan(days[0], grid=5, horizons=(20, 60), seed=42)
        md = sampling.plan_markdown(
            plan,
            resolved=sampling.resolve_plan(plan, days),
            calendar_info={"xshg": 3, "fallback": 257, "first_fallback": days[3], "last_xshg": days[2]},
        )
        self.assertIn("兜底日历近似", md)
        self.assertIn(days[3], md)


class TestResearchHorizonFilter(unittest.TestCase):
    def test_dates_by_horizon_limits_ic_panel(self) -> None:
        """dates_by_horizon 只让该 horizon 的样本日进入 IC 面板（其余日期不算天数）。"""
        rng_dates = ["2027-01-04", "2027-01-05", "2027-01-06", "2027-01-07", "2027-01-08"]
        codes = [f"60{i:04d}" for i in range(20)]
        scores: dict[str, dict[str, float]] = {}
        dims: dict[str, dict[str, dict[str, float]]] = {}
        fwd: dict[str, dict[str, float]] = {}
        for di, d in enumerate(rng_dates):
            scores[d] = {c: float(i + di) for i, c in enumerate(codes)}
            dims[d] = {c: {"quality": float(i)} for i, c in enumerate(codes)}
            fwd[d] = {c: float(i) * 0.01 for i, c in enumerate(codes)}
        payload = research.evaluate_all(
            scores,
            dims,
            {20: fwd},
            horizons=(20,),
            current_weights={"quality": 1.0},
            min_days=3,
            min_names=5,
            min_years=1,
            period=1,
            holding=20,
            min_periods=1,
            dates_by_horizon={20: [rng_dates[0], rng_dates[2], rng_dates[4]]},
        )
        ok = [r for r in payload["ic"]["rows"] if r.get("gate_ok")]
        self.assertTrue(ok)
        self.assertTrue(all(r["days"] == 3 for r in ok), [r["days"] for r in ok])
        md = research.render_research_report({**payload, "sample": {"anchor": "2026-12-30", "grid": 5, "seed": 42,
                                                                     "planned": {"20": 12}, "hits": {"20": 3}}})
        self.assertIn("抽样方案：锚定 2026-12-30", md)
        self.assertIn("S20 3/12", md)


class TestCliSamplePlan(unittest.TestCase):
    def test_create_plan_and_write_reports(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            plan_path = tdp / "plan.json"
            out_dir = tdp / "out"
            db = tdp / "none.db"
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli.main(
                    [
                        "sample-plan",
                        "--plan", str(plan_path),
                        "--anchor", "2026-12-01",
                        "--grid", "5",
                        "--horizons", "20,60",
                        "--seed", "42",
                        "--end", "2026-12-31",
                        "--db", str(db),
                        "--out", str(out_dir),
                    ]
                )
            self.assertEqual(rc, 0, buf.getvalue())
            self.assertTrue(plan_path.exists())
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            self.assertEqual(plan["anchor"], "2026-12-01")
            self.assertEqual(sampling.validate_plan(plan), [])
            md = (out_dir / "research" / "样本日计划.md").read_text(encoding="utf-8")
            self.assertIn("样本外验证 · 截面日抽样计划", md)
            payload = json.loads((out_dir / "research" / "样本日计划.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["plan"], plan)
            self.assertIn("20", payload["resolved"])
            # 重复运行：读取既有计划（不覆盖）
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = cli.main(["sample-plan", "--plan", str(plan_path), "--db", str(db), "--out", str(out_dir)])
            self.assertEqual(rc2, 0)
            self.assertIn("读取既有事前计划", buf2.getvalue())
            self.assertEqual(json.loads(plan_path.read_text(encoding="utf-8")), plan)

    def test_research_with_plan_on_empty_db(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            plan_path = tdp / "plan.json"
            plan_path.write_text(
                json.dumps(sampling.build_plan("2026-12-01", grid=5, horizons=(20, 60), seed=42)),
                encoding="utf-8",
            )
            db = tdp / "s.db"
            from lt_screener import store

            store.connect(str(db)).close()  # 建空库
            err = io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                rc = cli.main(
                    [
                        "research",
                        "--no-fetch",
                        "--sample-plan", str(plan_path),
                        "--db", str(db),
                        "--out", str(tdp / "out"),
                    ]
                )
            self.assertEqual(rc, 2)
            self.assertIn("快照库为空", err.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
