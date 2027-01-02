"""快照库与报告渲染的单元测试。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from lt_screener.demo import build_demo_rows  # noqa: E402
from lt_screener.engine import load_rules, screen  # noqa: E402
from lt_screener.report import render_html, render_markdown  # noqa: E402
from lt_screener.store import connect, latest_date, list_dates, load_snapshot, prev_date, save_snapshot  # noqa: E402

RULES = load_rules(Path(__file__).resolve().parents[1] / "config" / "rules.json")


class TestStore(unittest.TestCase):
    def test_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            conn = connect(Path(td) / "t.db")
            rows = build_demo_rows()[:5]
            n = save_snapshot(conn, "2026-12-25", rows, "2026-12-25 20:00:00")
            self.assertEqual(n, 5)
            self.assertEqual(list_dates(conn), ["2026-12-25"])
            self.assertEqual(latest_date(conn), "2026-12-25")
            back = load_snapshot(conn, "2026-12-25")
            self.assertEqual([r["code"] for r in back], sorted(r["code"] for r in rows))
            self.assertEqual(back[0]["metrics"]["roe"], rows[0]["metrics"]["roe"])
            # 同一天重复写入应整天覆盖（旧代码里这次没有的代码不能残留成混合时间戳快照）
            save_snapshot(conn, "2026-12-25", rows[:2], "2026-12-25 21:00:00")
            self.assertEqual(len(list_dates(conn)), 1)
            self.assertEqual(len(load_snapshot(conn, "2026-12-25")), 2)
            conn.close()

    def test_bad_close_guard(self) -> None:
        """close≤0/非数值的行是抓取垃圾，写入时必须丢弃（2027-01-01 audit 硬失败教训）。"""
        with tempfile.TemporaryDirectory() as td:
            conn = connect(Path(td) / "t.db")
            rows = build_demo_rows()[:3]
            poisoned = [
                dict(rows[0]),
                dict(rows[1], metrics={**rows[1]["metrics"], "close": 0}),
                dict(rows[2], metrics={**rows[2]["metrics"], "close": "12.34"}),
            ]
            n = save_snapshot(conn, "2026-12-25", poisoned, "2026-12-25 20:00:00")
            self.assertEqual(n, 1)
            back = load_snapshot(conn, "2026-12-25")
            self.assertEqual([r["code"] for r in back], [rows[0]["code"]])
            # close 缺失（None）不算垃圾：正常落库
            n2 = save_snapshot(conn, "2026-12-25", [dict(rows[0], metrics={k: v for k, v in rows[0]["metrics"].items() if k != "close"})], "2026-12-25 21:00:00")
            self.assertEqual(n2, 1)
            conn.close()

    def test_empty_db(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            conn = connect(Path(td) / "t.db")
            self.assertIsNone(latest_date(conn))
            conn.close()

    def test_prev_date(self) -> None:
        """信号日 = 严格早于调仓日的最近快照；最早一天没有更早快照。"""
        with tempfile.TemporaryDirectory() as td:
            conn = connect(Path(td) / "t.db")
            self.assertIsNone(prev_date(conn, "2026-12-25"))
            rows = build_demo_rows()[:2]
            save_snapshot(conn, "2026-12-25", rows, "t1")
            save_snapshot(conn, "2026-12-30", rows, "t2")
            self.assertEqual(prev_date(conn, "2026-12-30"), "2026-12-25")
            self.assertIsNone(prev_date(conn, "2026-12-25"))
            self.assertEqual(prev_date(conn, "2027-01-05"), "2026-12-30")
            conn.close()


class TestReport(unittest.TestCase):
    def setUp(self) -> None:
        rows = build_demo_rows()
        self.res = screen(rows, RULES, "2026-12-30")
        self.meta = {"generated_at": "2026-12-30 22:30:00", "source": "unit-test", "version": "0.1.0", "rules": RULES}

    def test_markdown_contains_sections(self) -> None:
        md = render_markdown(self.res, self.meta)
        for title in ("一、本期概览", "二、观察池", "四、剔除原因分布", "五、口径与边界"):
            self.assertIn(title, md)
        top = self.res["picked"][0]
        self.assertIn(top["code"], md)

    def test_html_escapes_names(self) -> None:
        res = dict(self.res)
        res["picked"] = [dict(self.res["picked"][0], name="<script>alert(1)</script>")]
        page = render_html(res, self.meta)
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("&lt;script&gt;", page)

    def test_html_has_no_unresolved_braces(self) -> None:
        page = render_html(self.res, self.meta)
        self.assertNotIn("{{", page)
        self.assertIn("<!DOCTYPE html>", page)

    def test_60d_pct_and_cluster_columns(self) -> None:
        """观察池表：60 日涨跌幅列常驻；有 cluster_id 时加「簇」列与同簇提示（无则不出空列）。"""
        res = {
            **self.res,
            "picked": [dict(p) for p in self.res["picked"][:3]],
        }
        res["picked"][0]["metrics"] = {**res["picked"][0]["metrics"], "pct_60d": 12.34}
        # 没有 cluster_id 时不出现簇列
        md_plain = render_markdown(res, self.meta)
        self.assertIn("60日涨幅%", md_plain)
        self.assertNotIn("| 簇 |", md_plain)
        # 两个同簇 → 出现簇列 + 同簇提示（Markdown 与 HTML）
        res["picked"][0]["cluster_id"] = 0
        res["picked"][1]["cluster_id"] = 0
        md = render_markdown(res, self.meta)
        self.assertIn("行业 | 簇 | 综合分", md)
        self.assertIn("同簇（近 60 日收益 ρ ≥ 0.7", md)
        self.assertIn("12.3", md)  # pct_60d 按 pct 格式一位小数
        page = render_html(res, self.meta)
        self.assertIn("<th class=\"num\">簇</th>", page)


class TestLatestPicked(unittest.TestCase):
    def test_ignores_demo_subdir(self) -> None:
        """demo 的合成样本比真实结果更新时，也不能被 watch/alerts 当作观察池。"""
        import json
        import os

        from lt_screener.cli import _load_latest_picked

        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            for sub, code, mtime in (("demo", "999999", 2_000_000_000), ("2026-12-30", "002648", 1_900_000_000)):
                d = out / sub
                d.mkdir()
                (d / "result.json").write_text(
                    json.dumps({"result": {"picked": [{"code": code}]}}), encoding="utf-8"
                )
                os.utime(d / "result.json", (mtime, mtime))
            self.assertEqual(_load_latest_picked(out), ["002648"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
