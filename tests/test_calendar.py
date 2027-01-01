"""交易日历：精确日历文件（akshare 落盘）优先于 xshg / 兜底 的单元测试。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from lt_screener import trade_calendar as tc  # noqa: E402


class CalendarFileTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "trade_calendar.json"
        self._old_env = os.environ.get("LT_CALENDAR_FILE")
        os.environ["LT_CALENDAR_FILE"] = str(self.path)

    def tearDown(self) -> None:
        if self._old_env is None:
            os.environ.pop("LT_CALENDAR_FILE", None)
        else:
            os.environ["LT_CALENDAR_FILE"] = self._old_env

    def _write(self, dates: list[str]) -> None:
        self.path.write_text(json.dumps({"dates": dates}), encoding="utf-8")

    def test_file_calendar_is_authoritative_in_range(self) -> None:
        # 只有三天是交易日；2027-02-08（周一）不在其中 → 判为休市，依据 calendar（不是兜底）
        self._write(["2027-02-04", "2027-02-05", "2027-02-15"])
        self.assertEqual(tc.trade_day_info("2027-02-05"), (True, "calendar"))
        self.assertEqual(tc.trade_day_info("2027-02-08"), (False, "calendar"))

    def test_outside_range_falls_through(self) -> None:
        # 文件覆盖 [2027-02-04, 2027-02-15]；2030 年越界 → 走 xshg/兜底（不再标 calendar）
        self._write(["2027-02-04", "2027-02-05", "2027-02-15"])
        ok, src = tc.trade_day_info("2030-01-02")
        self.assertNotEqual(src, "calendar")

    def test_missing_or_corrupt_file_falls_back(self) -> None:
        self.assertNotEqual(tc.trade_day_info("2027-01-01")[1], "calendar")
        self.path.write_text("{not json", encoding="utf-8")
        self.assertNotEqual(tc.trade_day_info("2027-01-01")[1], "calendar")

    def test_refresh_writes_dates_and_metadata(self) -> None:
        info = tc.refresh_calendar(["2027-01-05", "2027-01-04", "2027-01-04"])
        self.assertEqual(info["count"], 2)
        self.assertEqual(info["first"], "2027-01-04")
        self.assertEqual(info["last"], "2027-01-05")
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(data["dates"], ["2027-01-04", "2027-01-05"])
        self.assertEqual(data["source"], "akshare")

    def test_refresh_rejects_empty(self) -> None:
        with self.assertRaises(ValueError):
            tc.refresh_calendar([])

    def test_confidence_counts_calendar_as_exact(self) -> None:
        from lt_screener import sampling

        self._write(["2027-01-04", "2027-01-05"])
        conf = sampling.calendar_confidence(["2027-01-04", "2027-01-05"])
        self.assertEqual(conf["xshg"], 2)
        self.assertEqual(conf["fallback"], 0)


class CalendarCliTest(unittest.TestCase):
    def test_cli_prints_judgement(self) -> None:
        from lt_screener import cli

        rc = cli.main(["calendar", "--date", "2027-01-01", "--days", "3"])
        self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
