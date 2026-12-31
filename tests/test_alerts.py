"""公告风险分（时间衰减）与 alerts JSON 自动清仓的单元测试。"""

from __future__ import annotations

import json
import math
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from lt_screener import announcements, paper, store  # noqa: E402

AS_OF = date(2026, 12, 30)


def _hit(code: str, cat: str, d: str = "2026-12-30", title: str = "公告") -> dict:
    return {"code": code, "name": f"股{code[-1]}", "date": d, "risk_category": cat, "title": title, "url": "u"}


class TestRiskScores(unittest.TestCase):
    def test_fresh_hit_formula_and_severity(self) -> None:
        """当天命中：风险分 = 1 − exp(−严重度)（τ 只在时间衰减里）。"""
        scores = announcements.risk_scores(
            [_hit("600001", "退市/ST"), _hit("600002", "减持/解禁")], AS_OF, tau_days=14.0
        )
        self.assertAlmostEqual(scores["600001"]["score"], 1 - math.exp(-1.0), places=4)
        self.assertAlmostEqual(scores["600002"]["score"], 1 - math.exp(-0.35), places=4)
        self.assertEqual(scores["600001"]["top_category"], "退市/ST")
        self.assertEqual(announcements.high_risk_codes(scores, 0.5), ["600001"])
        self.assertEqual(announcements.high_risk_codes(scores, 0.2), ["600001", "600002"])

    def test_decay_over_time(self) -> None:
        """距今天数 d 的贡献 = 严重度 × exp(−d/τ)；τ=14 时 14 天前衰减到 1/e。"""
        today = announcements.risk_scores([_hit("600001", "退市/ST", "2026-12-30")], AS_OF, tau_days=14.0)
        old = announcements.risk_scores([_hit("600001", "退市/ST", "2026-12-16")], AS_OF, tau_days=14.0)
        self.assertAlmostEqual(old["600001"]["score"], 1 - math.exp(-(1.0 * math.exp(-1.0))), places=4)
        self.assertLess(old["600001"]["score"], today["600001"]["score"])
        far = announcements.risk_scores([_hit("600001", "退市/ST", "2026-09-01")], AS_OF, tau_days=14.0)
        self.assertLess(far["600001"]["score"], 0.05)
        self.assertEqual(announcements.high_risk_codes(far, 0.5), [])

    def test_multiple_hits_saturate(self) -> None:
        one = announcements.risk_scores([_hit("600001", "监管问询")], AS_OF)
        three = announcements.risk_scores([_hit("600001", "监管问询")] * 3, AS_OF)
        self.assertGreater(three["600001"]["score"], one["600001"]["score"])
        self.assertLess(three["600001"]["score"], 1.0)
        self.assertEqual(three["600001"]["n_hits"], 3)
        self.assertAlmostEqual(three["600001"]["score"], 1 - math.exp(-3 * 0.8), places=4)

    def test_bad_tau_raises(self) -> None:
        with self.assertRaises(ValueError):
            announcements.risk_scores([], AS_OF, tau_days=0)


class TestAlertsPayload(unittest.TestCase):
    def test_build_and_markdown(self) -> None:
        hits = [_hit("600001", "退市/ST"), _hit("600002", "减持/解禁", "2026-12-20")]
        items = [{k: h.get(k) for k in ("code", "name", "title", "date", "url")} for h in hits]
        meta = {"codes": 2, "days": 7, "window": "2026-12-23~2026-12-30", "total": 2}
        payload = announcements.build_alerts_payload(["600001", "600002"], items, hits, meta, AS_OF, threshold=0.5)
        self.assertEqual(payload["schema"], 1)
        self.assertEqual(payload["as_of"], "2026-12-30")
        self.assertEqual(payload["high_risk_codes"], ["600001"])
        self.assertIn("600002", payload["scores"])
        self.assertEqual(payload["n_hits"], 2)
        md = announcements.render_markdown(items, hits, {**meta, "threshold": 0.5, "tau_days": 14.0}, scores=payload["scores"])
        self.assertIn("风险分", md)
        self.assertIn("逐代码风险分", md)
        self.assertIn("超阈值代码：600001", md)

    def test_load_alerts_json_freshness(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "alerts_latest.json"
            payload = {
                "schema": 1, "as_of": "2026-12-30", "threshold": 0.5, "tau_days": 14.0,
                "scores": {"600001": {"score": 0.9}}, "high_risk_codes": ["600001"],
            }
            p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            self.assertIsNotNone(announcements.load_alerts_json(p, max_age_days=7, as_of="2026-12-30"))
            self.assertIsNotNone(announcements.load_alerts_json(p, max_age_days=7, as_of="2027-01-06"))
            # 超过 7 天 → 过期
            self.assertIsNone(announcements.load_alerts_json(p, max_age_days=7, as_of="2027-01-07"))
            # 缺文件 / 非 JSON / schema 不对 → None
            self.assertIsNone(announcements.load_alerts_json(Path(td) / "nope.json", as_of="2026-12-30"))
            bad = Path(td) / "bad.json"
            bad.write_text("{not json", encoding="utf-8")
            self.assertIsNone(announcements.load_alerts_json(bad, as_of="2026-12-30"))
            bad.write_text(json.dumps({"schema": 2, "as_of": "2026-12-30"}), encoding="utf-8")
            self.assertIsNone(announcements.load_alerts_json(bad, as_of="2026-12-30"))


class TestAutoRiskInRebalance(unittest.TestCase):
    """alerts JSON 存在且未过期 → paper rebalance 自动把超阈值代码当风险清仓（代替 --risk-codes 手传）。"""

    CFG = {
        "initial_capital": 1_000_000, "max_positions": 3, "max_weight": 0.5, "cash_buffer": 0.05,
        "enter_rank": 3, "exit_rank": 5, "lot_size": 100, "commission_rate": 0.00025,
        "commission_min": 5.0, "stamp_tax_rate": 0.0005, "transfer_fee_rate": 0.00001, "slippage": 0.0,
    }

    def _run_cli(self, argv: list[str]) -> tuple[int, str]:
        import contextlib
        import io

        from lt_screener import cli

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            rc = cli.main(argv)
        return rc, buf.getvalue()

    def _setup(self, t: Path) -> tuple[Path, Path, Path, Path]:
        from lt_screener.demo import build_demo_rows

        db, ledger, out, cfg_path = t / "screener.db", t / "paper.db", t / "out", t / "paper.json"
        rows = build_demo_rows()
        for r in rows:
            m = r["metrics"]
            m["open"] = round(m["close"] * 0.99, 2)
            m["prev_close"] = round(m["close"] / (1 + m["pct"] / 100.0), 2)
        sconn = store.connect(db)
        store.save_snapshot(sconn, "2026-12-25", rows, "t1")
        store.save_snapshot(sconn, "2026-12-30", rows, "t2")
        sconn.close()
        cfg_path.write_text(json.dumps(self.CFG, ensure_ascii=False), encoding="utf-8")
        rc, msg = self._run_cli(["paper", "init", "--ledger", str(ledger), "--date", "2026-12-25", "--capital", "1000000"])
        self.assertEqual(rc, 0, msg)
        rc, msg = self._run_cli([
            "paper", "rebalance", "--ledger", str(ledger), "--db", str(db), "--out", str(out), "--config", str(cfg_path),
            "--date", "2026-12-25", "--no-bench", "--no-adjust", "--no-cluster",
        ])
        self.assertEqual(rc, 0, msg)
        return db, ledger, out, cfg_path

    def test_alerts_json_triggers_forced_exit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            db, ledger, out, cfg_path = self._setup(t)
            conn = paper.connect(ledger)
            held = [r["code"] for r in conn.execute("SELECT code FROM positions ORDER BY code")]
            conn.close()
            self.assertTrue(held)
            target = held[0]

            ap = out / "alerts"
            ap.mkdir(parents=True, exist_ok=True)
            (ap / "alerts_latest.json").write_text(
                json.dumps(
                    {
                        "schema": 1, "as_of": "2026-12-30", "threshold": 0.5, "tau_days": 14.0,
                        "scores": {target: {"score": 0.9, "name": "高风险"}}, "high_risk_codes": [target],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            rc, msg = self._run_cli([
                "paper", "rebalance", "--ledger", str(ledger), "--db", str(db), "--out", str(out), "--config", str(cfg_path),
                "--date", "2026-12-30", "--no-bench", "--no-adjust", "--no-cluster",
            ])
            self.assertEqual(rc, 0, msg)
            self.assertIn("[alerts]", msg)
            self.assertIn(target, msg)
            conn = paper.connect(ledger)
            try:
                held2 = {r["code"] for r in conn.execute("SELECT code FROM positions")}
                self.assertNotIn(target, held2)  # 被自动清仓
                self.assertIn(held[1], held2)
                t2 = conn.execute("SELECT reason FROM trades WHERE code=? AND side='sell'", (target,)).fetchone()
                self.assertEqual(t2["reason"], "风险公告")
            finally:
                conn.close()

    def test_stale_alerts_json_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            db, ledger, out, cfg_path = self._setup(t)
            conn = paper.connect(ledger)
            held = [r["code"] for r in conn.execute("SELECT code FROM positions ORDER BY code")]
            conn.close()
            target = held[0]
            ap = out / "alerts"
            ap.mkdir(parents=True, exist_ok=True)
            (ap / "alerts_latest.json").write_text(
                json.dumps({"schema": 1, "as_of": "2026-12-01", "threshold": 0.5, "scores": {target: {"score": 0.99}}}),
                encoding="utf-8",
            )
            rc, msg = self._run_cli([
                "paper", "rebalance", "--ledger", str(ledger), "--db", str(db), "--out", str(out), "--config", str(cfg_path),
                "--date", "2026-12-30", "--no-bench", "--no-adjust", "--no-cluster",
            ])
            self.assertEqual(rc, 0, msg)
            self.assertIn("没有可用的 alerts JSON", msg)
            conn = paper.connect(ledger)
            try:
                held2 = {r["code"] for r in conn.execute("SELECT code FROM positions")}
                self.assertIn(target, held2)  # 过期 JSON 不触发清仓
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
