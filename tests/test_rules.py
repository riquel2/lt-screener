"""rules.py（B1 规则单一路径）单元测试：schema 校验、访问器、单一路径静态守卫。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "src" / "lt_screener"

from lt_screener import rules  # noqa: E402
from lt_screener.engine import RuleError  # noqa: E402


def _write(cfg: dict, tmp: Path, name: str = "rules.json") -> Path:
    p = tmp / name
    p.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    return p


def _valid_cfg() -> dict:
    return {
        "meta": {"name": "t", "version": 3},
        "exclude": [{"id": "st", "type": "name_contains", "values": ["ST"], "reason": "ST"}],
        "scoring": {
            "industry_neutral": True,
            "min_group_size": 8,
            "min_coverage": 0.7,
            "dimensions": {
                "quality": {
                    "label": "质量",
                    "weight": 60,
                    "metrics": [{"field": "roe", "direction": "high", "weight": 2}],
                },
                "valuation": {
                    "label": "估值",
                    "weight": 40,
                    "metrics": [{"field": "pe_ttm", "direction": "low", "weight": 1}],
                },
            },
        },
        "trend": {"mode": "hard", "field": "close_to_ma250", "min_ratio": 0.97, "penalty": 10},
        "output": {"top_n": 30, "min_score": 0},
    }


class TestLoadRules(unittest.TestCase):
    """load_rules 的 schema 校验：坏配置在加载时大声失败。"""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())

    def test_valid_config_passes(self) -> None:
        cfg = rules.load_rules(_write(_valid_cfg(), self.tmp))
        self.assertIn("quality", cfg["scoring"]["dimensions"])

    def test_not_json(self) -> None:
        p = self.tmp / "bad.json"
        p.write_text("{not json", encoding="utf-8")
        with self.assertRaises(RuleError):
            rules.load_rules(p)

    def test_top_level_must_be_object(self) -> None:
        p = self.tmp / "arr.json"
        p.write_text("[1, 2]", encoding="utf-8")
        with self.assertRaises(RuleError):
            rules.load_rules(p)

    def test_missing_nodes_listed_all_at_once(self) -> None:
        cfg = _valid_cfg()
        del cfg["exclude"], cfg["trend"], cfg["output"]
        with self.assertRaises(RuleError) as ctx:
            rules.load_rules(_write(cfg, self.tmp))
        msg = str(ctx.exception)
        for key in ("exclude", "trend", "output"):
            self.assertIn(key, msg)

    def test_empty_dimensions_rejected(self) -> None:
        cfg = _valid_cfg()
        cfg["scoring"]["dimensions"] = {}
        with self.assertRaises(RuleError) as ctx:
            rules.load_rules(_write(cfg, self.tmp))
        self.assertIn("dimensions", str(ctx.exception))

    def test_non_positive_weight_rejected(self) -> None:
        for bad in (0, -1.5, "30"):
            cfg = _valid_cfg()
            cfg["scoring"]["dimensions"]["quality"]["weight"] = bad
            with self.assertRaises(RuleError) as ctx:
                rules.load_rules(_write(cfg, self.tmp))
            self.assertIn("weight", str(ctx.exception))

    def test_metric_without_field_rejected(self) -> None:
        cfg = _valid_cfg()
        cfg["scoring"]["dimensions"]["quality"]["metrics"] = [{"direction": "high", "weight": 1}]
        with self.assertRaises(RuleError) as ctx:
            rules.load_rules(_write(cfg, self.tmp))
        self.assertIn("field", str(ctx.exception))

    def test_bad_direction_rejected(self) -> None:
        cfg = _valid_cfg()
        cfg["scoring"]["dimensions"]["quality"]["metrics"][0]["direction"] = "up"
        with self.assertRaises(RuleError) as ctx:
            rules.load_rules(_write(cfg, self.tmp))
        self.assertIn("direction", str(ctx.exception))

    def test_bad_trend_mode_rejected(self) -> None:
        cfg = _valid_cfg()
        cfg["trend"]["mode"] = "medium"
        with self.assertRaises(RuleError) as ctx:
            rules.load_rules(_write(cfg, self.tmp))
        self.assertIn("trend.mode", str(ctx.exception))

    def test_bad_output_rejected(self) -> None:
        cfg = _valid_cfg()
        cfg["output"]["top_n"] = 0
        with self.assertRaises(RuleError):
            rules.load_rules(_write(cfg, self.tmp))
        cfg2 = _valid_cfg()
        cfg2["output"]["min_score"] = -5
        with self.assertRaises(RuleError):
            rules.load_rules(_write(cfg2, self.tmp))

    def test_real_rules_file_passes(self) -> None:
        cfg = rules.load_rules(ROOT / "config" / "rules.json")
        self.assertGreaterEqual(len(cfg["scoring"]["dimensions"]), 4)


class TestAccessors(unittest.TestCase):
    """唯一访问器：所有消费方从这里取参数，不自己 dig。"""

    def setUp(self) -> None:
        self.cfg = rules.load_rules(ROOT / "config" / "rules.json")

    def test_weights_and_labels(self) -> None:
        w = rules.weights(self.cfg)
        lab = rules.labels(self.cfg)
        self.assertEqual(set(w), set(rules.dimensions(self.cfg)))
        self.assertGreater(w.get("quality", 0), 0)
        self.assertEqual(lab["quality"], "质量/护城河")

    def test_trend_and_output(self) -> None:
        t = rules.trend_cfg(self.cfg)
        self.assertEqual(t["mode"], "hard")
        self.assertEqual(t["field"], "close_to_ma250")
        self.assertAlmostEqual(t["min_ratio"], 0.97)
        o = rules.output_cfg(self.cfg)
        self.assertGreaterEqual(o["top_n"], 1)
        self.assertGreaterEqual(o["min_score"], 0.0)

    def test_data_quality_defaults(self) -> None:
        dq = rules.data_quality_cfg(self.cfg["scoring"])
        self.assertTrue(dq["enabled"])
        self.assertGreater(dq["min_factor_samples"], 0)
        self.assertGreater(dq["min_distinct_ratio"], 0)
        # 覆盖自定义值
        scoring = {**self.cfg["scoring"], "data_quality": {"enabled": False, "min_factor_samples": 9}}
        dq2 = rules.data_quality_cfg(scoring)
        self.assertFalse(dq2["enabled"])
        self.assertEqual(dq2["min_factor_samples"], 9)


class TestEngineCompat(unittest.TestCase):
    """engine 从 rules 导入并 re-export：旧调用方 `from .engine import load_rules` 不破。"""

    def test_same_class_and_function(self) -> None:
        from lt_screener import engine

        self.assertIs(engine.RuleError, rules.RuleError)
        self.assertIs(engine.load_rules, rules.load_rules)
        self.assertIs(engine.DEFAULT_RULES_PATH, rules.DEFAULT_RULES_PATH)


class TestSinglePathGuard(unittest.TestCase):
    """单一路径静态守卫（B1 的防漂移绊线）：

    1) engine.screen 是唯一的「排雷→打分→趋势门禁」实现——别的模块不许
       自己算百分位 / 排雷；
    2) paper / research / eval 都吃 screen 的输出，不许绕开。
    """

    SCORING_ONLY_IN_ENGINE = {"_midrank_percentile", "_score_pool", "check_exclusions", "bisect_left", "bisect_right"}
    SCREEN_CALLERS = ("cli.py",)

    def _src(self, name: str) -> str:
        return (PKG / name).read_text(encoding="utf-8")

    def test_scoring_helpers_only_in_engine(self) -> None:
        for f in sorted(PKG.glob("*.py")):
            if f.name == "engine.py":
                continue
            src = f.read_text(encoding="utf-8")
            for token in self.SCORING_ONLY_IN_ENGINE:
                self.assertNotIn(token, src, f"{f.name} 不应包含 {token}（评分只允许在 engine.py）")

    def test_paper_and_research_go_through_screen(self) -> None:
        cli = self._src("cli.py")
        # paper rebalance 用信号日快照重跑 screen；research 逐日重跑 screen
        self.assertIn("res = screen(sig_rows, rules, signal_date, require_trend=True)", cli)
        self.assertIn("res = screen(rows, rules, d, require_trend=True)", cli)

    def test_rules_accessors_used_by_consumers(self) -> None:
        cli = self._src("cli.py")
        self.assertIn("rules_mod.weights(rules)", cli)
        self.assertIn("rules_mod.labels(rules)", cli)

    def test_engine_no_longer_loads_rules_itself(self) -> None:
        src = self._src("engine.py")
        self.assertNotIn("json.loads", src)
        self.assertIn("from .rules import", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
