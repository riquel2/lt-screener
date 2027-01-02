"""离线看板（ui.py）的单元测试：数据聚合、HTML 转义、空状态、账本/公告/研究载荷与 CLI 接线。"""

from __future__ import annotations

import contextlib
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from lt_screener import cli, paper, ui  # noqa: E402
from lt_screener.demo import build_demo_rows  # noqa: E402
from lt_screener.engine import load_rules, screen  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
RULES = ROOT / "config" / "rules.json"
_DATA_RE = re.compile(r'<script type="application/json" id="data">(.*?)</script>', re.S)


def _write_result(out_dir: Path, day: str = "2026-12-30", mutate=None) -> dict:
    """用内置 demo 样本跑一次 screen，落成 out/<day>/result.json。"""
    res = screen(build_demo_rows(), load_rules(RULES), day)
    if mutate is not None:
        mutate(res)
    payload = {
        "meta": {"generated_at": "2026-12-30 23:00:00", "source": "C:/Users/someone/private/screener.db", "version": "test"},
        "result": res,
    }
    d = out_dir / day
    d.mkdir(parents=True, exist_ok=True)
    (d / "result.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return payload


def _sample_plan(n_dates: int = 1) -> dict:
    dates = ["2026-12-30"]
    extra = ["2026-01-05", "2026-02-02", "2026-03-02", "2026-04-01", "2026-05-06",
             "2026-06-01", "2026-07-01", "2026-08-03", "2026-09-01"]
    dates = (dates + extra)[:n_dates] if n_dates > 1 else dates
    if n_dates >= 10:
        dates = ["2024-12-31", "2025-12-31"] + [d for d in dates if d.startswith("2026")][:8]
    return {
        "plan": {
            "schema": 1,
            "anchor": "2026-12-30",
            "grid": 5,
            "seed": 42,
            "horizons": {"20": {"step": 4, "offset": 1}, "60": {"step": 12, "offset": 1}},
        },
        "resolved": {
            "20": ["2027-01-08", "2027-02-05", "2027-03-05"],
            "60": ["2027-04-02", "2027-06-25"],
        },
        "snapshot_dates": dates,
        "n_trials": 10,
        "generated_at": "2026-12-31 13:10:40",
        "calendar": {"days": 10, "xshg": 10, "fallback": 0, "first_fallback": None, "last_xshg": "2026-12-31"},
    }


def _sample_alerts() -> dict:
    return {
        "schema": 1,
        "as_of": "2026-12-30",
        "generated_at": "2026-12-31 12:00:00",
        "tau_days": 14.0,
        "threshold": 0.5,
        "codes": ["002648", "002322"],
        "meta": {"codes": 2, "window": "2026-12-23~2026-12-30"},
        "n_announcements": 12,
        "n_hits": 2,
        "high_risk_codes": ["002648"],
        "scores": {
            "002322": {"code": "002322", "name": "理工能科", "score": 0.4, "n_hits": 1,
                       "top_category": "监管问询", "last_date": "2026-12-26", "items": []},
            "002648": {"code": "002648", "name": "卫星化学", "score": 0.9, "n_hits": 2,
                       "top_category": "退市/ST", "last_date": "2026-12-28", "items": []},
        },
        "hits": [
            {"code": "002322", "name": "理工能科", "date": "2026-12-26", "risk_category": "监管问询",
             "title": "警示函", "url": "javascript:alert(1)", "matched": ["警示函"]},
            {"code": "002648", "name": "卫星化学", "date": "2026-12-28", "risk_category": "退市/ST",
             "title": "风险提示", "url": "https://example.com/a.pdf", "matched": []},
        ],
    }


def _make_ledger(path: Path) -> None:
    conn = paper.connect(path)
    try:
        paper.init_account(conn, 1_000_000.0, "2026-12-30")
        conn.execute(
            "INSERT INTO positions (code, name, qty, avg_cost, last_price, last_price_date, opened_date, cluster_id) "
            "VALUES ('002648','卫星化学',1000,20.0,22.0,'2026-12-30','2026-12-30',NULL)"
        )
        conn.execute(
            "INSERT INTO positions (code, name, qty, avg_cost, last_price, last_price_date, opened_date, cluster_id) "
            "VALUES ('600000','浦发银行',2000,10.0,9.0,'2026-12-30','2026-12-30',NULL)"
        )
        conn.execute(
            "INSERT INTO trades (date, code, name, side, qty, price, amount, fee, reason) "
            "VALUES ('2026-12-30','002648','卫星化学','buy',1000,20.0,20000.0,5.2,'入选')"
        )
        conn.execute(
            "INSERT INTO nav (date, equity, cash, market_value, nav, positions_count, benchmark, signal_date, price_basis, xd_codes) "
            "VALUES ('2026-12-29',999000.0,960000.0,39000.0,0.999,'2','{\"沪深300\": 3900.0}','2026-12-29','open','[]')"
        )
        conn.execute(
            "INSERT INTO nav (date, equity, cash, market_value, nav, positions_count, benchmark, signal_date, price_basis, xd_codes) "
            "VALUES ('2026-12-30',1000000.0,960000.0,40000.0,1.0,'2','{\"沪深300\": 3950.52}','2026-12-30','open','[]')"
        )
        conn.execute("INSERT INTO events (date, code, name, kind, detail) VALUES ('2026-12-30','600000','浦发银行','部分卖出（T+1）','可卖不足')")
        conn.execute(
            "INSERT INTO lots (code, buy_date, qty, remaining, cost_price, trade_id, synthetic) "
            "VALUES ('002648','2026-12-30',1000,1000,20.0,1,0)"
        )
        conn.execute("UPDATE account SET cash = 960000.0 WHERE id = 1")
        conn.commit()
    finally:
        conn.close()


class TestCollect(unittest.TestCase):

    def test_latest_result_and_embedded_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            _write_result(out, "2026-12-29")
            _write_result(out, "2026-12-30")
            self.assertEqual(ui.find_result(out).parent.name, "2026-12-30")
            self.assertEqual(ui.find_result(out, "2026-12-29").parent.name, "2026-12-29")

            payload = ui.collect(out_dir=out, ledger=Path(td) / "none.db", rules=RULES)
            self.assertEqual(payload["schema"], ui.UI_SCHEMA)
            self.assertEqual(payload["date"], "2026-12-30")
            self.assertIsNone(payload["ledger"])
            self.assertIsNone(payload["alerts"])
            self.assertIsNone(payload["research"])
            self.assertEqual(len(payload["picked"]), payload["stats"]["picked"])
            self.assertEqual(payload["stats"]["input"], len(build_demo_rows()))
            self.assertEqual([d["key"] for d in payload["dims"]], ["quality", "growth", "valuation", "shareholder"])
            self.assertEqual([d["label"] for d in payload["dims"]][0], "质量/护城河")
            self.assertEqual(payload["dims"][0]["weight"], 30.0)
            self.assertEqual(payload["picked"][0]["rank"], 1)
            self.assertGreaterEqual(payload["picked"][0]["score"], payload["picked"][-1]["score"])
            counts = [x["count"] for x in payload["exclusions"]]
            self.assertEqual(counts, sorted(counts, reverse=True))

            page = ui.build_html(payload)
            self.assertTrue(page.startswith("<!DOCTYPE html>"))
            self.assertIn("<title>中长期选股台 · 观察池看板 · 2026-12-30</title>", page)
            self.assertIn('id="panel-watch"', page)
            for tab in ("funnel", "paper", "alerts", "research"):
                self.assertIn(f'id="panel-{tab}"', page)
            self.assertNotIn("<script src", page)
            self.assertNotIn("<link", page)
            self.assertNotIn("C:/Users/someone", page)   # 不嵌入本机绝对路径
            m = _DATA_RE.search(page)
            self.assertIsNotNone(m)
            embedded = json.loads(m.group(1))
            self.assertEqual(embedded["date"], payload["date"])
            self.assertEqual(len(embedded["picked"]), len(payload["picked"]))

    def test_preview_badge_only_for_intraday_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            _write_result(out)
            path = out / "2026-12-30" / "result.json"
            raw = json.loads(path.read_text(encoding="utf-8"))
            raw["meta"]["source"] = "盘中预演（未收盘，数据随时间变化，不落库）｜腾讯行情"
            path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
            payload = ui.collect(out_dir=out, ledger=Path(td) / "none.db", rules=RULES)
            self.assertTrue(payload["meta"]["preview"])
            self.assertIn("盘中预演 · 未收盘", ui.build_html(payload))

            _write_result(out)  # 正式收盘快照：不显示预演徽章
            payload2 = ui.collect(out_dir=out, ledger=Path(td) / "none.db", rules=RULES)
            self.assertFalse(payload2["meta"]["preview"])
            self.assertNotIn("盘中预演", ui.build_html(payload2))

    def test_script_close_in_data_is_escaped(self) -> None:
        evil = "恶意</script><script>alert(1)</script>"

        def mutate(res: dict) -> None:
            res["picked"][0]["name"] = evil

        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            _write_result(out, mutate=mutate)
            payload = ui.collect(out_dir=out, ledger=Path(td) / "none.db", rules=RULES)
            page = ui.build_html(payload)
            self.assertNotIn("</script><script>alert(1)", page)
            self.assertIn("\\u003c/script>", page)      # `<` 被转义，`</script>` 不会提前闭合脚本块
            embedded = json.loads(_DATA_RE.search(page).group(1))
            self.assertEqual(embedded["picked"][0]["name"], evil)

    def test_missing_or_broken_result_raises(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            out.mkdir()
            with self.assertRaises(ui.UIError):
                ui.collect(out_dir=out, rules=RULES)
            _write_result(out)
            with self.assertRaises(ui.UIError):
                ui.collect(out_dir=out, date="2020-01-01", rules=RULES)
            (out / "2026-12-30" / "result.json").write_text("{bad json", encoding="utf-8")
            with self.assertRaises(ui.UIError):
                ui.collect(out_dir=out, rules=RULES)

    def test_rules_missing_falls_back_to_default_dims(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            _write_result(out)
            payload = ui.collect(out_dir=out, ledger=Path(td) / "none.db", rules=Path(td) / "nope.json")
            self.assertEqual([d["key"] for d in payload["dims"]], ["quality", "growth", "valuation", "shareholder"])
            self.assertEqual(payload["rules_meta"], {})


class TestPayloads(unittest.TestCase):

    def test_ledger_summary_positions_and_nav(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            _write_result(out)
            ledger_path = Path(td) / "paper.db"
            _make_ledger(ledger_path)
            payload = ui.collect(out_dir=out, ledger=ledger_path, rules=RULES)
            L = payload["ledger"]
            self.assertIsNotNone(L)
            s = L["summary"]
            self.assertEqual(s["initial"], 1_000_000.0)
            self.assertEqual(s["cash"], 960_000.0)
            self.assertEqual(s["market_value"], 40_000.0)
            self.assertEqual(s["equity"], 1_000_000.0)
            self.assertEqual(s["pnl"], 0.0)
            self.assertEqual(s["pnl_pct"], 0.0)
            self.assertEqual(s["nav"], 1.0)
            self.assertEqual(s["nav_days"], 2)
            self.assertEqual(s["positions_count"], 2)
            self.assertEqual(s["trades_count"], 1)
            self.assertEqual(s["lots_count"], 1)
            # 按市值降序：002648(22000) 在前
            first, second = L["positions"]
            self.assertEqual(first["code"], "002648")
            self.assertEqual(first["market_value"], 22_000.0)
            self.assertEqual(first["pnl"], 2_000.0)
            self.assertEqual(first["pnl_pct"], 10.0)
            self.assertEqual(first["weight"], 2.2)
            self.assertEqual(second["pnl_pct"], -10.0)
            self.assertEqual(len(L["nav"]), 2)
            self.assertEqual(L["nav"][-1]["benchmark"], {"沪深300": 3950.52})
            self.assertEqual(L["events"][0]["kind"], "部分卖出（T+1）")

    def test_broken_ledger_is_none(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            _write_result(out)
            bad = Path(td) / "paper.db"
            bad.write_text("not a sqlite db", encoding="utf-8")
            payload = ui.collect(out_dir=out, ledger=bad, rules=RULES)
            self.assertIsNone(payload["ledger"])
            # 文件存在但没有 account 表
            import sqlite3

            empty = Path(td) / "empty.db"
            conn = sqlite3.connect(str(empty))
            conn.execute("CREATE TABLE foo (x INT)")
            conn.commit()
            conn.close()
            self.assertIsNone(ui.collect(out_dir=out, ledger=empty, rules=RULES)["ledger"])

    def test_alerts_sorted_and_bad_schema_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            _write_result(out)
            alerts_path = out / "alerts" / "alerts_latest.json"
            alerts_path.parent.mkdir(parents=True, exist_ok=True)
            alerts_path.write_text(json.dumps(_sample_alerts(), ensure_ascii=False), encoding="utf-8")
            payload = ui.collect(out_dir=out, ledger=Path(td) / "none.db", rules=RULES)
            A = payload["alerts"]
            self.assertIsNotNone(A)
            self.assertEqual([s["code"] for s in A["scores"]], ["002648", "002322"])
            self.assertEqual(A["high_risk_codes"], ["002648"])
            self.assertEqual(A["n_codes"], 2)
            self.assertEqual(A["window"], "2026-12-23~2026-12-30")
            self.assertEqual([h["date"] for h in A["hits"]], ["2026-12-28", "2026-12-26"])
            self.assertEqual(A["hits"][1]["url"], "javascript:alert(1)")

            alerts_path.write_text(json.dumps({"schema": 2}), encoding="utf-8")
            self.assertIsNone(ui.collect(out_dir=out, ledger=Path(td) / "none.db", rules=RULES)["alerts"])
            alerts_path.write_text("{broken", encoding="utf-8")
            self.assertIsNone(ui.collect(out_dir=out, ledger=Path(td) / "none.db", rules=RULES)["alerts"])

    def test_research_gates_pending_and_ready(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            _write_result(out)
            plan_path = out / "research" / "样本日计划.json"
            plan_path.parent.mkdir(parents=True, exist_ok=True)
            plan_path.write_text(json.dumps(_sample_plan(1), ensure_ascii=False), encoding="utf-8")
            R = ui.collect(out_dir=out, ledger=Path(td) / "none.db", rules=RULES)["research"]
            self.assertIsNotNone(R)
            self.assertEqual(R["goal"], 35)                 # IC=0.05, sd=0.08, m=10 → 35
            self.assertEqual(R["n_trials"], 10)
            self.assertEqual([h["label"] for h in R["horizons"]], ["S20", "S60"])
            self.assertEqual(R["horizons"][0]["planned"], 3)
            self.assertEqual(R["horizons"][0]["stored"], 0)
            self.assertEqual(R["horizons"][0]["role"], "主终点")
            self.assertEqual(R["horizons"][1]["role"], "次要终点")
            gates = {g["key"]: g for g in R["gates"]}
            self.assertEqual(set(gates), {"ic", "random", "tail", "dsr", "pbo", "subperiod", "train_hold", "kendall", "phase"})
            self.assertFalse(any(g["ready"] for g in gates.values()))
            self.assertIn("还需 9 个交易日", gates["ic"]["detail"])
            self.assertIn("还需 19 个交易日", gates["phase"]["detail"])
            self.assertIn("至少需要 3 期", gates["kendall"]["detail"])
            self.assertIn("还需 9 个交易日", gates["tail"]["detail"])
            self.assertIn("还需 9 个交易日", gates["dsr"]["detail"])
            self.assertIn("还需 31 个交易日", gates["pbo"]["detail"])   # 1 - 32 < 0
            self.assertFalse(gates["subperiod"]["ready"])   # 1 个快照日 < 2 年度
            self.assertFalse(gates["train_hold"]["ready"])  # 1 < 12
            self.assertIn("还需 11 期", gates["train_hold"]["detail"])

            plan_path.write_text(json.dumps(_sample_plan(10), ensure_ascii=False), encoding="utf-8")
            R2 = ui.collect(out_dir=out, ledger=Path(td) / "none.db", rules=RULES)["research"]
            g2 = {g["key"]: g for g in R2["gates"]}
            self.assertTrue(g2["ic"]["ready"])
            self.assertTrue(g2["random"]["ready"])
            self.assertTrue(g2["kendall"]["ready"])           # 2024/2025/2026 三个年度
            self.assertFalse(g2["phase"]["ready"])           # 10 < 20
            self.assertTrue(g2["tail"]["ready"])
            self.assertTrue(g2["dsr"]["ready"])
            self.assertFalse(g2["pbo"]["ready"])              # 10 < 32
            self.assertFalse(g2["subperiod"]["ready"])        # 10 < 16（2 年度 × 8 期）
            self.assertFalse(g2["train_hold"]["ready"])       # 10 < 12
            self.assertIn("可运行 research", g2["ic"]["detail"])

            plan_path.write_text("{}", encoding="utf-8")
            self.assertIsNone(ui.collect(out_dir=out, ledger=Path(td) / "none.db", rules=RULES)["research"])


class TestCli(unittest.TestCase):

    def test_cli_ui_writes_file_and_reports(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            _write_result(out)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli.main(["ui", "--out", str(out), "--ledger", "", "--rules", str(RULES)])
            self.assertEqual(rc, 0)
            target = out / "ui" / "index.html"
            self.assertTrue(target.exists())
            text = target.read_text(encoding="utf-8")
            self.assertIn("id=\"data\"", text)
            self.assertIn("未建账（空状态）", buf.getvalue())
            self.assertIn("无结果（空状态）", buf.getvalue())
            self.assertIn("无计划（空状态）", buf.getvalue())

    def test_fund_nav_link_and_sibling_sync(self) -> None:
        """顶部「基金看板」链接存在且不参与 tab 面板脚本；生成时同步基金页到同目录。"""
        text = ui.build_html({"date": "2026-12-31", "built_at": "2027-01-02", "picked": [], "meta": {}})
        self.assertIn('<a class="tab tab-link" href="fund_dashboard.html"', text)
        # 必须是唯一的跨页链接，不能带 role="tab"（否则会被 activate() 当成缺面板的页签）
        self.assertEqual(text.count('role="tab"'), 5)
        self.assertNotIn('role="tab" href="fund_dashboard.html"', text)

        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            _write_result(out)
            fund = Path(td) / "fund_poc" / "out" / "fund_dashboard.html"
            fund.parent.mkdir(parents=True)
            fund.write_text("<h1>fund</h1>", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                cli.main(["ui", "--out", str(out), "--ledger", "", "--rules", str(RULES)])
            self.assertEqual((out / "ui" / "fund_dashboard.html").read_text(encoding="utf-8"), "<h1>fund</h1>")

    def test_cli_ui_bad_date_returns_2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            _write_result(out)
            err = io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                rc = cli.main(["ui", "--out", str(out), "--date", "2020-01-01", "--ledger", ""])
            self.assertEqual(rc, 2)
            self.assertIn("[ui] 生成失败", err.getvalue())
            self.assertFalse((out / "ui" / "index.html").exists())

    def test_parser_has_ui_subcommand(self) -> None:
        args = cli.build_parser().parse_args(["ui"])
        self.assertEqual(args.cmd, "ui")
        self.assertEqual(args.func.__name__, "cmd_ui")
        self.assertTrue(args.ledger.endswith("paper.db"))
        self.assertIsNone(args.date)


if __name__ == "__main__":
    unittest.main(verbosity=2)
