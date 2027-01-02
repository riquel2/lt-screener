"""规则引擎单元测试（仅标准库 unittest）。"""

from __future__ import annotations

import sys
import unittest
from datetime import date
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from lt_screener.engine import (  # noqa: E402
    check_exclusions,
    factor_quality,
    load_rules,
    score_pool,
    screen,
    to_float,
)

RULES_PATH = Path(__file__).resolve().parents[1] / "config" / "rules.json"


def _row(code: str, name: str, industry: str, **metrics) -> dict:
    return {
        "code": code,
        "name": name,
        "industry": industry,
        "metrics": metrics,
    }


class TestParsing(unittest.TestCase):
    def test_to_float_variants(self) -> None:
        self.assertEqual(to_float("12.5%"), 12.5)
        self.assertEqual(to_float("1,234.5"), 1234.5)
        self.assertIsNone(to_float("--"))
        self.assertIsNone(to_float(None))
        self.assertIsNone(to_float(float("nan")))
        self.assertIsNone(to_float(True))

    def test_load_rules_ok(self) -> None:
        cfg = load_rules(RULES_PATH)
        self.assertIn("quality", cfg["scoring"]["dimensions"])

    def test_load_rules_missing_node(self) -> None:
        with self.assertRaises(Exception):
            load_rules(Path(__file__).resolve().parent / "no_such_file.json")


class TestExclusions(unittest.TestCase):
    RULES = [
        {"id": "st", "type": "name_contains", "values": ["ST", "退市"], "reason": "ST风险"},
        {"id": "listed", "type": "min_listed_years", "value": 2, "reason": "上市不足2年"},
        {
            "id": "debt",
            "type": "metric",
            "field": "debt_ratio",
            "op": ">",
            "value": 80,
            "reason": "高负债",
            "exempt_industries": ["银行"],
        },
        {"id": "loss", "type": "metric", "field": "pe_ttm", "op": "<=", "value": 0, "reason": "亏损"},
    ]

    def test_st_name(self) -> None:
        v, m = check_exclusions(_row("1", "*ST海航", "航空"), self.RULES, date(2026, 12, 30))
        self.assertIn("ST风险", v)
        # 该行未提供负债/市盈率/上市日期，缺失的规则只记录不误判
        self.assertIn("listed", m)
        self.assertNotIn("高负债", v)

    def test_listed_too_short(self) -> None:
        row = _row("2", "新股", "半导体")
        row["listed_date"] = "2025-03-01"
        v, _ = check_exclusions(row, self.RULES, date(2026, 12, 30))
        self.assertIn("上市不足2年", v)

    def test_listed_long_enough(self) -> None:
        row = _row("3", "老股", "半导体")
        row["listed_date"] = "2010-01-01"
        v, _ = check_exclusions(row, self.RULES, date(2026, 12, 30))
        self.assertEqual(v, [])

    def test_missing_listed_date_is_note_not_violation(self) -> None:
        row = _row("4", "无日期", "半导体")
        v, m = check_exclusions(row, self.RULES, date(2026, 12, 30))
        self.assertEqual(v, [])
        self.assertIn("listed", m)

    def test_bank_debt_exempt(self) -> None:
        v, _ = check_exclusions(_row("5", "某银行", "银行", debt_ratio=92.0), self.RULES, date(2026, 12, 30))
        self.assertEqual(v, [])

    def test_sw_code_prefix_debt_exempt(self) -> None:
        """面板行业是 SW 二级码（无中文名）：480*=银行、490*=非银金融按前缀豁免高负债。"""
        rules = [dict(r) for r in self.RULES]
        rules[2] = {**rules[2], "exempt_industry_prefixes": ["480", "490"]}
        v, _ = check_exclusions(_row("9", "某银行", "480300", debt_ratio=92.0), rules, date(2026, 12, 30))
        self.assertEqual(v, [])
        v2, _ = check_exclusions(_row("10", "某券商", "490100", debt_ratio=85.0), rules, date(2026, 12, 30))
        self.assertEqual(v2, [])
        v3, _ = check_exclusions(_row("11", "某制造", "270100", debt_ratio=92.0), rules, date(2026, 12, 30))
        self.assertIn("高负债", v3)
        # 无前缀配置时 SW 码不豁免（保持原行为）
        v4, _ = check_exclusions(_row("12", "某银行", "480300", debt_ratio=92.0), self.RULES, date(2026, 12, 30))
        self.assertIn("高负债", v4)

    def test_non_bank_high_debt_violates(self) -> None:
        v, _ = check_exclusions(_row("6", "某制造", "机械设备", debt_ratio=92.0), self.RULES, date(2026, 12, 30))
        self.assertIn("高负债", v)

    def test_loss_and_missing_metric(self) -> None:
        v, _ = check_exclusions(_row("7", "亏损", "半导体", pe_ttm=-5), self.RULES, date(2026, 12, 30))
        self.assertIn("亏损", v)
        v2, m2 = check_exclusions(_row("8", "缺数据", "半导体"), self.RULES, date(2026, 12, 30))
        self.assertEqual(v2, [])
        self.assertIn("loss", m2)


class TestScoring(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = {
            "industries": True,
            "industry_neutral": True,
            "min_group_size": 3,
            "min_coverage": 0.7,
            "dimensions": {
                "quality": {
                    "label": "质量",
                    "weight": 50,
                    "metrics": [{"field": "roe", "direction": "high", "weight": 1}],
                },
                "valuation": {
                    "label": "估值",
                    "weight": 50,
                    "metrics": [{"field": "pe", "direction": "low", "weight": 1}],
                },
            },
        }
        self.rows = [
            _row("A1", "一", "行业A", roe=20, pe=10),
            _row("A2", "二", "行业A", roe=10, pe=20),
            _row("A3", "三", "行业A", roe=5, pe=40),
            # 行业B 的量纲完全不同，但其中位股票应拿到与 A2 相同的分数（行业中性化）
            _row("B1", "四", "行业B", roe=200, pe=100),
            _row("B2", "五", "行业B", roe=100, pe=200),
            _row("B3", "六", "行业B", roe=50, pe=400),
        ]

    def test_industry_neutral_percentile(self) -> None:
        out = {r["code"]: r for r in score_pool(self.rows, self.cfg)}
        # 行业内 3 只，中间那只两个维度都得 50 分
        self.assertAlmostEqual(out["A2"]["dimensions"]["quality"], 50.0)
        self.assertAlmostEqual(out["A2"]["dimensions"]["valuation"], 50.0)
        self.assertAlmostEqual(out["B2"]["dimensions"]["quality"], 50.0)
        self.assertAlmostEqual(out["B2"]["dimensions"]["valuation"], 50.0)
        # 行业内最优：中位秩百分位 = 100*(2+0.5)/3 = 83.33；估值为反向 16.67→83.33
        self.assertAlmostEqual(out["A1"]["dimensions"]["quality"], 83.33, places=2)
        self.assertAlmostEqual(out["A1"]["dimensions"]["valuation"], 83.33, places=2)
        self.assertAlmostEqual(out["A1"]["score"], 83.33, places=2)
        self.assertAlmostEqual(out["A3"]["score"], 16.67, places=2)

    def test_low_is_better_inverted(self) -> None:
        out = {r["code"]: r for r in score_pool(self.rows, self.cfg)}
        self.assertGreater(out["A1"]["metric_scores"]["pe"], out["A3"]["metric_scores"]["pe"])

    def test_missing_dimension_coverage(self) -> None:
        rows = [dict(r) for r in self.rows]
        # A1 的 roe 缺失 → 质量维度为 None，覆盖度 0.5 < 0.7
        rows[0]["metrics"] = {"pe": 10}
        out = {r["code"]: r for r in score_pool(rows, self.cfg)}
        self.assertIsNone(out["A1"]["dimensions"]["quality"])
        self.assertAlmostEqual(out["A1"]["coverage"], 0.5)
        self.assertAlmostEqual(out["A1"]["score"], 83.33, places=2)

    def test_small_industry_merged_to_market(self) -> None:
        cfg = dict(self.cfg)
        cfg["min_group_size"] = 5  # 两个行业都只有 3 只 → 全部并回全市场
        out = {r["code"]: r for r in score_pool(self.rows, cfg)}
        # 全市场 6 只里 roe 最低的 A3(5) 得分应远低于行业中位 50
        self.assertLess(out["A3"]["dimensions"]["quality"], 20)


class TestScreenPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self.rules = load_rules(RULES_PATH)

    def _base_row(self, code: str, **over) -> dict:
        row = {
            "code": code,
            "name": f"测试{code}",
            "industry": "半导体",
            "listed_date": "2012-01-01",
            "metrics": {
                "pe_ttm": 25.0,
                "pb": 3.0,
                "roe": 15.0,
                "gross_margin": 40.0,
                "net_margin": 20.0,
                "debt_ratio": 40.0,
                "ocf_to_netprofit": 1.1,
                "amount": 5e8,
                "market_cap": 5e10,
                "revenue_yoy": 12.0,
                "profit_yoy": 18.0,
                "dividend_yield": 2.0,
                "close_to_ma250": 1.05,
            },
        }
        row.update({k: v for k, v in over.items() if k not in ("metrics",)})
        if "metrics" in over:
            row["metrics"] = {**row["metrics"], **over["metrics"]}
        return row

    def test_full_pipeline_filters_and_sorts(self) -> None:
        rows = [
            self._base_row("000001"),
            self._base_row("000002", name="*ST样本"),
            self._base_row("000003", metrics={"close_to_ma250": 0.80}),  # 跌破年线
            self._base_row("000004", metrics={"pe_ttm": -3.0}),  # 亏损
            self._base_row("000005", metrics={"amount": 1e6}),  # 流动性不足
            self._base_row("000006", metrics={"debt_ratio": 95.0}),  # 高负债
            self._base_row("000007", listed_date="2025-06-01"),  # 上市不足 2 年
            self._base_row("000008", industry="银行", metrics={"debt_ratio": 93.0}),  # 银行豁免
            self._base_row("000009", metrics={"ocf_to_netprofit": 0.1}),  # 现金流背离
        ]
        res = screen(rows, self.rules, "2026-12-30")
        picked_codes = {p["code"] for p in res["picked"]}
        self.assertEqual(picked_codes, {"000001", "000008"})
        self.assertEqual(res["stats"]["input"], 9)
        reasons = [r for row in res["rejected"] for r in row["reasons"]]
        self.assertTrue(any("ST" in x for x in reasons))
        self.assertTrue(any("趋势过滤" in x for x in reasons))
        self.assertTrue(any("流动性" in x for x in reasons))
        # picked 按得分降序
        scores = [p["score"] for p in res["picked"]]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_trend_missing_is_flagged_not_dropped(self) -> None:
        row = self._base_row("000010", metrics={"close_to_ma250": None})
        res = screen([row], self.rules, "2026-12-30")
        self.assertEqual(len(res["picked"]), 1)
        self.assertIn("年线数据缺失", res["picked"][0]["flags"])
        self.assertGreaterEqual(res["missing_notes"].get("trend", 0), 1)

    def test_require_trend_rejects_missing_in_hard_mode(self) -> None:
        """正式出观察池时 require_trend=True：没验证过年线（粗排 top_k 之外/K 线抓取失败）不许放行。"""
        row = self._base_row("000010", metrics={"close_to_ma250": None})
        res = screen([row], self.rules, "2026-12-30", require_trend=True)
        self.assertEqual(len(res["picked"]), 0)
        reasons = [r for row in res["rejected"] for r in row["reasons"]]
        self.assertTrue(any("趋势未验证" in x for x in reasons))
        self.assertEqual(res["exclusion_counts"].get("趋势未验证(无年线数据)"), 1)
        self.assertEqual(res["missing_notes"].get("trend", 0), 0)

    def test_require_trend_soft_mode_still_keeps_and_flags(self) -> None:
        rules = {**self.rules, "trend": {**self.rules["trend"], "mode": "soft"}}
        row = self._base_row("000010", metrics={"close_to_ma250": None})
        res = screen([row], rules, "2026-12-30", require_trend=True)
        self.assertEqual(len(res["picked"]), 1)
        self.assertIn("年线数据缺失", res["picked"][0]["flags"])

    def test_top_n_and_min_score(self) -> None:
        rules = load_rules(RULES_PATH)
        rules["output"] = {"top_n": 1, "min_score": 99}
        rows = [self._base_row(f"00010{i}") for i in range(3)]
        res = screen(rows, rules, "2026-12-30")
        self.assertEqual(len(res["picked"]), 0)


class TestMidrankPercentile(unittest.TestCase):
    """验证二分实现与原始线性扫描在并列值、极值下完全等价。"""

    @staticmethod
    def _brute(vals: list[float], x: float) -> float:
        less = sum(1 for v in vals if v < x)
        equal = sum(1 for v in vals if v == x)
        return 100.0 * (less + 0.5 * equal) / len(vals)

    def test_matches_bruteforce_with_ties(self) -> None:
        import random

        from lt_screener.engine import _midrank_percentile

        rng = random.Random(20261230)
        for _ in range(50):
            vals = sorted(rng.choice([1.0, 2.0, 2.0, 3.0, 5.5, 8.0]) for _ in range(rng.randint(1, 30)))
            for x in {vals[0], vals[-1], rng.choice(vals), 0.0, 99.0}:
                self.assertAlmostEqual(
                    _midrank_percentile(vals, x), self._brute(vals, x), places=9
                )

    def test_empty_returns_neutral(self) -> None:
        from lt_screener.engine import _midrank_percentile

        self.assertEqual(_midrank_percentile([], 1.0), 50.0)


class TestDataQualityGuard(unittest.TestCase):
    """B2 因子层数据质量守卫：坏因子显式丢弃，不做静默噪声打分。"""

    def setUp(self) -> None:
        self.rules = load_rules(RULES_PATH)
        scoring = self.rules["scoring"]
        # 只留一个维度一个指标，便于断言
        self.rules["scoring"] = {
            **scoring,
            "dimensions": {
                "quality": {
                    "label": "质量",
                    "weight": 100,
                    "metrics": [
                        {"field": "roe", "direction": "high", "weight": 1},
                        {"field": "dead_factor", "direction": "high", "weight": 2},
                    ],
                }
            },
        }

    def _rows(self, n: int, roe_by: int = 1, dead: float | None = 1.0) -> list[dict]:
        rows = []
        for i in range(n):
            m = {"roe": float((i % 7) * roe_by + 1), "close_to_ma250": 1.10,
                 "pe_ttm": 20.0, "pb": 2.0, "gross_margin": 30.0, "net_margin": 10.0,
                 "debt_ratio": 40.0, "ocf_to_netprofit": 1.0, "revenue_yoy": 10.0,
                 "profit_yoy": 10.0, "dividend_yield": 2.0}
            if dead is not None:
                m["dead_factor"] = dead
            rows.append({
                "code": f"{i:06d}", "name": f"股票{i}", "industry": "半导体",
                "listed_date": "2012-01-01", "metrics": m,
            })
        return rows

    def test_zero_variance_factor_dropped_and_recorded(self) -> None:
        """60 只票里 dead_factor 全是同一个值（模拟 amount=0）：守卫丢弃并记录，roe 正常打分。"""
        res = screen(self._rows(60), self.rules, "2026-12-30")
        dq = res["data_quality"]
        dropped = {d["field"]: d for d in dq["dropped"]}
        self.assertIn("dead_factor", dropped)
        self.assertIn("方差趋零", dropped["dead_factor"]["reason"])
        self.assertEqual(dropped["dead_factor"]["distinct"], 1)
        # 丢弃后所有候选的 missing_metrics 都包含 dead_factor，roe 得分不受影响
        self.assertTrue(all("dead_factor" in p["missing_metrics"] for p in res["picked"]))
        self.assertTrue(all((p["dimensions"] or {}).get("quality") is not None for p in res["picked"]))

    def test_low_sample_factor_dropped_in_real_pool(self) -> None:
        """≥50 只的真实池子里，只有 3 只票有值的因子按「有效样本过少」丢弃。"""
        rows = self._rows(60, dead=None)
        for i in range(3):
            rows[i]["metrics"]["dead_factor"] = float(i)
        res = screen(rows, self.rules, "2026-12-30")
        dropped = {d["field"]: d for d in res["data_quality"]["dropped"]}
        self.assertIn("dead_factor", dropped)
        self.assertIn("有效样本", dropped["dead_factor"]["reason"])

    def test_small_pool_only_zero_variance_guard(self) -> None:
        """小池子（<50 只，demo/单测）不启用样本量守卫，只有方差趋零生效。"""
        rows = self._rows(6, dead=None)
        for i in range(2):
            rows[i]["metrics"]["dead_factor"] = float(i)
        res = screen(rows, self.rules, "2026-12-30")
        self.assertEqual([d["field"] for d in res["data_quality"]["dropped"]], [])
        self.assertIsNone(res["data_quality"]["min_factor_samples"])

    def test_disabled_guard_keeps_everything(self) -> None:
        cfg = dict(self.rules)
        cfg["scoring"] = {**self.rules["scoring"], "data_quality": {"enabled": False}}
        res = screen(self._rows(60), cfg, "2026-12-30")
        self.assertFalse(res["data_quality"]["enabled"])
        self.assertEqual(res["data_quality"]["dropped"], [])

    def test_factor_quality_pure_function(self) -> None:
        rows = self._rows(60)
        fq = factor_quality(rows, self.rules["scoring"])
        self.assertEqual({d["field"] for d in fq["dropped"]}, {"dead_factor"})
        self.assertEqual(fq["pool"], 60)
        self.assertIn("roe", fq["fields"])

    def test_report_renders_data_quality_section(self) -> None:
        from lt_screener.report import render_markdown

        res = screen(self._rows(60), self.rules, "2026-12-30")
        md = render_markdown(res, {"source": "t"})
        self.assertIn("因子层数据质量守卫", md)
        self.assertIn("dead_factor", md)
        self.assertIn("方差趋零", md)


if __name__ == "__main__":
    unittest.main(verbosity=2)
