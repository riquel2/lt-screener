"""数据源适配层的离线单测：腾讯行情解析、MA250、巨潮关键词、快照装配、报告期推算。"""

from __future__ import annotations

import sys
import unittest
from datetime import date, datetime
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from lt_screener import announcements, fundamentals, snapshot, tencent, trade_calendar  # noqa: E402


class TestTencentParse(unittest.TestCase):
    def test_to_symbol(self) -> None:
        self.assertEqual(tencent.to_symbol("600519"), "sh600519")
        self.assertEqual(tencent.to_symbol("000001"), "sz000001")
        self.assertEqual(tencent.to_symbol("300750"), "sz300750")
        self.assertEqual(tencent.to_symbol("920000"), "bj920000")
        self.assertEqual(tencent.to_symbol("830799"), "bj830799")

    def _parts(self) -> list[str]:
        parts = [""] * 60
        parts[1] = "贵州茅台"
        parts[2] = "600519"
        parts[3] = "1568.00"
        parts[4] = "1532.00"
        parts[5] = "1540.00"
        parts[32] = "2.35"
        parts[33] = "1575.00"
        parts[34] = "1529.00"
        parts[37] = "648969"      # 万元
        parts[38] = "0.33"
        parts[45] = "19601.28"    # 亿元
        parts[46] = "8.19"
        parts[49] = "1.70"
        parts[53] = "23.81"       # PE_TTM
        return parts

    def test_parse_quote_line(self) -> None:
        q = tencent.parse_quote_line("sh600519", "~".join(self._parts()))
        assert q is not None
        self.assertEqual(q["code"], "600519")
        self.assertEqual(q["name"], "贵州茅台")
        self.assertAlmostEqual(q["price"], 1568.0)
        self.assertAlmostEqual(q["prev_close"], 1532.0)
        self.assertAlmostEqual(q["open"], 1540.0)
        self.assertAlmostEqual(q["pct"], 2.35)
        self.assertAlmostEqual(q["amount"], 648969 * 1e4)
        self.assertAlmostEqual(q["market_cap"], 19601.28 * 1e8)
        self.assertAlmostEqual(q["pe_ttm"], 23.81)
        self.assertAlmostEqual(q["pb"], 8.19)

    def test_parse_short_line_returns_none(self) -> None:
        self.assertIsNone(tencent.parse_quote_line("sh600519", "1~2~3"))

    def test_ma_ratio(self) -> None:
        self.assertAlmostEqual(tencent.ma_ratio([10.0] * 250, 250), 1.0)
        self.assertIsNone(tencent.ma_ratio([10.0] * 100, 250))
        # 前面 250 天都是 10，最后一天 12 → 需要 251 天才改变最后窗口
        self.assertAlmostEqual(tencent.ma_ratio([10.0] * 250 + [12.0], 250), 12.0 / ((249 * 10 + 12) / 250))


class TestAnnouncements(unittest.TestCase):
    def test_flag_risks(self) -> None:
        items = [
            {"code": "1", "title": "关于控股股东减持股份计划的公告"},
            {"code": "2", "title": "关于收到深圳证券交易所关注函的公告"},
            {"code": "3", "title": "2025年度权益分派实施公告"},
            {"code": "4", "title": "关于公司股票可能被实施退市风险警示的提示性公告"},
        ]
        hits = announcements.flag_risks(items)
        cats = {h["code"]: h["risk_category"] for h in hits}
        self.assertEqual(cats.get("1"), "减持/解禁")
        self.assertEqual(cats.get("2"), "监管问询")
        self.assertEqual(cats.get("4"), "退市/ST")
        self.assertNotIn("3", cats)

    def test_render_markdown_smoke(self) -> None:
        items = [{"code": "1", "name": "样本", "date": "2026-12-29", "title": "减持公告", "url": ""}]
        hits = announcements.flag_risks(items)
        md = announcements.render_markdown(items, hits, {"codes": 1, "days": 7, "total": 1, "window": "x"})
        self.assertIn("风险命中", md)
        self.assertIn("样本", md)


class TestSnapshotAssembly(unittest.TestCase):
    def test_assemble_dividend_yield_and_skip_missing(self) -> None:
        codes = [("600519", "贵州茅台"), ("000001", "平安银行"), ("999999", "无行情")]
        quotes = {
            "600519": {"code": "600519", "name": "贵州茅台", "price": 100.0, "pct": 1.0, "amount": 1e9,
                       "market_cap": 2e12, "turnover_rate": 0.3, "vol_ratio": 1.1, "pe_ttm": 20.0, "pb": 6.0},
            "000001": {"code": "000001", "name": "平安银行", "price": 10.0, "pct": -0.5, "amount": 5e8,
                       "market_cap": 2e11, "turnover_rate": 0.6, "vol_ratio": 0.9, "pe_ttm": 5.0, "pb": 0.5},
        }
        fund = {
            "600519": {"roe": 25.0, "gross_margin": 90.0, "net_margin": 50.0, "revenue_yoy": 10.0,
                       "profit_yoy": 12.0, "ocf_to_netprofit": 1.1, "debt_ratio": 20.0,
                       "dividend_per_share": 2.5, "industry": "白酒Ⅱ", "listed_date": "2001-08-27"},
        }
        rows = snapshot.assemble_rows(codes, quotes, fund)
        self.assertEqual([r["code"] for r in rows], ["600519", "000001"])  # 保持入参顺序，排序在 build_snapshot 做
        r = next(x for x in rows if x["code"] == "600519")
        self.assertAlmostEqual(r["metrics"]["dividend_yield"], 2.5)  # 2.5 元 / 100 元 × 100
        self.assertEqual(r["industry"], "白酒Ⅱ")
        self.assertEqual(r["listed_date"], "2001-08-27")
        r2 = next(x for x in rows if x["code"] == "000001")
        self.assertIsNone(r2["industry"])  # 无基本面 → None，不编造

        rows = snapshot.assemble_rows(codes, quotes, {}, source="tencent_qt")
        m = {r["code"]: r["metrics"] for r in rows}
        self.assertEqual(m["600519"]["data_source"], "tencent_qt")  # 行情来源标记随快照落库
        self.assertEqual(m["000001"]["trade_status"], "ok")

    def test_assemble_open_prev_close_and_no_trade(self) -> None:
        """快照要带 open / prev_close（账本开盘成交与涨跌停判断用），成交额 0 显式标 no_trade。"""
        codes = [("600001", "甲"), ("600002", "乙")]
        quotes = {
            "600001": {"code": "600001", "name": "甲", "price": 10.0, "prev_close": 9.5, "open": 9.6,
                       "pct": 5.26, "amount": 1e8},
            "600002": {"code": "600002", "name": "乙", "price": 8.0, "prev_close": 8.0, "open": 8.0,
                       "pct": 0.0, "amount": 0.0},
        }
        rows = snapshot.assemble_rows(codes, quotes, {})
        m = {r["code"]: r["metrics"] for r in rows}
        self.assertEqual(m["600001"]["trade_status"], "ok")
        self.assertEqual(m["600001"]["open"], 9.6)
        self.assertEqual(m["600001"]["prev_close"], 9.5)
        self.assertEqual(m["600002"]["trade_status"], "no_trade")


class TestCoverageGate(unittest.TestCase):
    def test_board_classification(self) -> None:
        self.assertEqual(snapshot.board_of("600519"), "沪市主板")
        self.assertEqual(snapshot.board_of("688981"), "科创板")
        self.assertEqual(snapshot.board_of("300750"), "创业板")
        self.assertEqual(snapshot.board_of("920000"), "北交所")
        self.assertEqual(snapshot.board_of("000001"), "深市主板")

    def test_coverage_by_board(self) -> None:
        codes = [("600001", "甲"), ("600002", "乙"), ("688001", "丙"), ("300001", "丁"), ("830001", "戊")]
        quotes = {"600001": {}, "600002": {}, "688001": {}}
        cov = snapshot.coverage_report(codes, quotes)
        self.assertEqual((cov["covered"], cov["total"]), (3, 5))
        self.assertEqual(cov["by_board"]["科创板"]["ratio"], 1.0)
        self.assertEqual(cov["by_board"]["创业板"]["covered"], 0)
        self.assertEqual(cov["by_board"]["北交所"]["total"], 1)

    def test_gate_rejects_partial_snapshot(self) -> None:
        # 整体 60% 不达标；且创业板/北交所整块缺失
        codes = [("600001", "甲"), ("600002", "乙"), ("600003", "丙"), ("300001", "丁"), ("830001", "戊")]
        quotes = {"600001": {}, "600002": {}, "600003": {}}
        ok, problems = snapshot.coverage_gate(snapshot.coverage_report(codes, quotes))
        self.assertFalse(ok)
        self.assertTrue(any("整体" in p for p in problems))
        # 全部命中 → 通过
        ok2, problems2 = snapshot.coverage_gate(snapshot.coverage_report(codes, {c: {} for c, _ in codes}))
        self.assertTrue(ok2)
        self.assertEqual(problems2, [])
        # 单个小板块（< BOARD_MIN_SIZE）缺失不触发闸门，避免新股板块误杀
        big = [(f"60{i:04d}", f"股{i}") for i in range(100)]
        cov = snapshot.coverage_report(big + [("830001", "戊")], {c: {} for c, _ in big})
        ok3, _ = snapshot.coverage_gate(cov)
        self.assertTrue(ok3)


class TestReportPeriod(unittest.TestCase):
    def test_latest_report_period(self) -> None:
        self.assertEqual(fundamentals.latest_report_period(date(2026, 12, 30)), "20260930")
        self.assertEqual(fundamentals.latest_report_period(date(2026, 11, 5)), "20260930")
        self.assertEqual(fundamentals.latest_report_period(date(2026, 9, 10)), "20260630")
        self.assertEqual(fundamentals.latest_report_period(date(2026, 5, 10)), "20260331")
        self.assertEqual(fundamentals.latest_report_period(date(2026, 1, 15)), "20250930")
        self.assertEqual(fundamentals.latest_report_period(date(2026, 4, 29)), "20250930")


class TestTencentFallback(unittest.TestCase):
    """数据源降级：腾讯失败 → 新浪日 K；401/403 不重试；deadline 预算；新浪解析。"""

    SINA_PAYLOAD = (
        '[{"day":"2026-12-29","open":"10.0","high":"10.5","low":"9.9","close":"10.2","volume":"1000"},'
        '{"day":"2026-12-30","open":"10.2","high":"10.6","low":"10.1","close":"10.5","volume":"1200"}]'
    )

    def setUp(self) -> None:
        self._old_interval = tencent.MIN_INTERVAL
        tencent.MIN_INTERVAL = 0.0
        self._old_stats = dict(tencent.SOURCE_STATS)

    def tearDown(self) -> None:
        tencent.MIN_INTERVAL = self._old_interval
        tencent.SOURCE_STATS.clear()
        tencent.SOURCE_STATS.update(self._old_stats)

    def test_sina_fallback_when_tencent_fails(self) -> None:
        from unittest import mock

        def fake_get(url: str, **kw):
            if "sina.com.cn" in url:
                return self.SINA_PAYLOAD
            raise RuntimeError("tencent 501")

        with mock.patch.object(tencent, "_get", side_effect=fake_get):
            bars = tencent.fetch_bars("600519", days=5, adjust="qfq")
        self.assertEqual([b["date"] for b in bars], ["2026-12-29", "2026-12-30"])
        self.assertEqual(bars[0]["source"], "sina_raw")  # 新浪回退源只有不复权价
        self.assertAlmostEqual(bars[-1]["close"], 10.5)
        self.assertEqual(tencent.SOURCE_STATS["sina"], 1)

    def test_provider_access_denied_skips_remaining_tencent_urls(self) -> None:
        from unittest import mock

        calls: list[str] = []

        def fake_get(url: str, **kw):
            calls.append(url)
            if "sina.com.cn" in url:
                return self.SINA_PAYLOAD
            raise tencent.ProviderAccessDenied("HTTP 403")

        with mock.patch.object(tencent, "_get", side_effect=fake_get):
            bars = tencent.fetch_bars("600519", days=5, adjust="qfq")
        tencent_urls = [u for u in calls if "gtimg.cn" in u]
        self.assertEqual(len(tencent_urls), 1)  # 明确被拒 → 不再试第二个腾讯入口
        self.assertTrue(bars and bars[0]["source"] == "sina_raw")

    def test_tencent_bars_parse(self) -> None:
        import json
        from unittest import mock

        payload = json.dumps(
            {"data": {"sh600519": {"qfqday": [["2026-12-30", "10.0", "10.5", "10.6", "9.9", "1234"]]}}}
        )

        def fake_get(url: str, **kw):
            if "gtimg.cn" in url:
                return payload
            raise AssertionError("不应走到新浪回退")

        with mock.patch.object(tencent, "_get", side_effect=fake_get):
            bars = tencent.fetch_bars("600519", days=5, adjust="qfq")
        self.assertEqual(bars[0]["date"], "2026-12-30")
        self.assertEqual(bars[0]["source"], "tencent_qfq")
        self.assertEqual(bars[0]["open"], 10.0)
        self.assertEqual(bars[0]["close"], 10.5)
        self.assertEqual(bars[0]["high"], 10.6)
        self.assertEqual(bars[0]["low"], 9.9)
        self.assertEqual(bars[0]["volume"], 1234.0)

    def test_deadline_budget_raises_before_request(self) -> None:
        with tencent.deadline_budget(0):
            with self.assertRaises(tencent.DeadlineExceeded):
                tencent._get("http://example.invalid", retries=0)
            self.assertEqual(tencent.fetch_bars("600519", days=5), [])
        # 退出上下文后预算清空
        self.assertIsNone(tencent.remaining_budget())
        with tencent.deadline_budget(30):
            self.assertGreater(tencent.remaining_budget() or 0, 0)


class TestPitFilter(unittest.TestCase):
    """PIT 收紧：公告日缺失不得回退报告期，必须剔除并标 pit_status。"""

    def test_pit_filter_branches(self) -> None:
        self.assertEqual(fundamentals.pit_filter(None, "2026-12-31"), (False, fundamentals.PIT_MISSING))
        self.assertEqual(fundamentals.pit_filter("", "2026-12-31"), (False, fundamentals.PIT_MISSING))
        self.assertEqual(fundamentals.pit_filter("2027-01-05", "2026-12-31"), (False, fundamentals.PIT_FUTURE))
        ok, st = fundamentals.pit_filter("2026-10-25", "2026-12-31")
        self.assertTrue(ok)
        self.assertEqual(st, fundamentals.PIT_FILTERED)

    def _patch_fundamentals(self, rows: list[dict]):
        import pandas as pd
        from unittest import mock

        class _StubAk:
            def stock_yjbb_em(self, date):
                return pd.DataFrame(rows)

            def stock_zcfz_em(self, date):
                return pd.DataFrame({"股票代码": [], "资产负债率": []})

            def stock_xjll_em(self, date):
                return pd.DataFrame({"股票代码": [], "经营性现金流量净额": []})

            def stock_fhps_em(self, date):
                return pd.DataFrame({"代码": [], "现金分红-现金分红比例": []})

            def stock_info_sh_name_code(self, symbol):
                return pd.DataFrame({"证券代码": [], "上市日期": []})

            def stock_info_sz_name_code(self, symbol):
                return pd.DataFrame({"A股代码": [], "A股上市日期": []})

            def stock_info_bj_name_code(self):
                return pd.DataFrame({"证券代码": [], "上市日期": []})

        return mock.patch.object(fundamentals, "ak", _StubAk())

    def test_fetch_fundamentals_drops_missing_notice_and_marks_status(self) -> None:
        rows = [
            {"股票代码": "600001", "净资产收益率": 10.0, "销售毛利率": 30.0, "营业总收入-营业总收入": 100.0,
             "净利润-净利润": 10.0, "营业总收入-同比增长": 5.0, "净利润-同比增长": 6.0, "所处行业": "银行",
             "最新公告日期": "2026-10-25"},
            {"股票代码": "600002", "净资产收益率": 12.0, "销售毛利率": 31.0, "营业总收入-营业总收入": 100.0,
             "净利润-净利润": 12.0, "营业总收入-同比增长": 5.0, "净利润-同比增长": 6.0, "所处行业": "银行",
             "最新公告日期": None},  # 缺公告日 → 必须剔除，不得回退到报告期
            {"股票代码": "600003", "净资产收益率": 9.0, "销售毛利率": 29.0, "营业总收入-营业总收入": 100.0,
             "净利润-净利润": 9.0, "营业总收入-同比增长": 5.0, "净利润-同比增长": 6.0, "所处行业": "银行",
             "最新公告日期": "2027-01-05"},  # 公告日晚于基准日 → 未来信息
        ]
        with self._patch_fundamentals(rows):
            fund, meta = fundamentals.fetch_fundamentals(date(2026, 12, 31))
        self.assertEqual(set(fund), {"600001"})
        self.assertEqual(fund["600001"]["pit_status"], fundamentals.PIT_FILTERED)
        self.assertEqual(meta["skipped_missing_notice"], 1)
        self.assertEqual(meta["skipped_future_notice"], 1)
        self.assertEqual(meta["pit_status"], fundamentals.PIT_PARTIAL)

    def test_fetch_fundamentals_refuses_when_all_notice_missing(self) -> None:
        rows = [
            {"股票代码": "600001", "净资产收益率": 10.0, "销售毛利率": 30.0, "营业总收入-营业总收入": 100.0,
             "净利润-净利润": 10.0, "营业总收入-同比增长": 5.0, "净利润-同比增长": 6.0, "所处行业": "银行",
             "最新公告日期": ""},
        ]
        with self._patch_fundamentals(rows):
            with self.assertRaises(RuntimeError) as ctx:
                fundamentals.fetch_fundamentals(date(2026, 12, 31))
        self.assertIn("缺少公告日", str(ctx.exception))


class TestTradeCalendar(unittest.TestCase):
    def test_weekend_and_holiday(self) -> None:
        from datetime import datetime

        now = datetime(2026, 12, 31, 16, 0, tzinfo=trade_calendar.CN_TZ)
        self.assertTrue(trade_calendar.is_trade_day("2026-12-31"))
        self.assertFalse(trade_calendar.is_trade_day("2026-12-26"))  # 周六
        self.assertFalse(trade_calendar.is_trade_day("2026-10-01"))  # 国庆
        ok, why = trade_calendar.validate_trade_date("2026-12-26", now=now)
        self.assertFalse(ok)
        self.assertIn("非交易日", why)
        ok2, _ = trade_calendar.validate_trade_date("2026-12-31", now=now)
        self.assertTrue(ok2)  # 已收盘
        ok3, why3 = trade_calendar.validate_trade_date("2027-01-05", now=now)
        self.assertFalse(ok3)
        self.assertIn("尚不可用", why3)

    def test_latest_closed_trade_day(self) -> None:
        from datetime import date, datetime

        # 12-31 是周四交易日：10:00 盘中 → 只能拿到 12-30 的收盘；16:00 后 → 12-31
        self.assertEqual(
            trade_calendar.latest_closed_trade_day(datetime(2026, 12, 31, 10, 0, tzinfo=trade_calendar.CN_TZ)),
            date(2026, 12, 30),
        )
        self.assertEqual(
            trade_calendar.latest_closed_trade_day(datetime(2026, 12, 31, 16, 0, tzinfo=trade_calendar.CN_TZ)),
            date(2026, 12, 31),
        )
        # 周六中午 → 回退到周五 12-25（2026-12-25 是周五交易日）
        self.assertEqual(
            trade_calendar.latest_closed_trade_day(datetime(2026, 12, 26, 12, 0, tzinfo=trade_calendar.CN_TZ)),
            date(2026, 12, 25),
        )
        self.assertEqual(trade_calendar.prev_trade_day("2026-12-28"), date(2026, 12, 25))

    def test_validate_rejects_intraday_today(self) -> None:
        from datetime import datetime

        ok, why = trade_calendar.validate_trade_date(
            "2026-12-31", now=datetime(2026, 12, 31, 10, 30, tzinfo=trade_calendar.CN_TZ)
        )
        self.assertFalse(ok)
        self.assertIn("15:00", why)


class TestKlineDetail(unittest.TestCase):
    """一次 K 线请求同时给出 MA250 比率、60 日涨跌幅与近 61 根收盘（不额外发请求）。"""

    def test_pct_60d_and_closes(self) -> None:
        from unittest import mock

        bars = [{"date": f"2026-01-{i + 1:02d}", "close": float(i + 1), "source": "tencent_qfq"} for i in range(70)]
        with mock.patch.object(tencent, "fetch_bars", return_value=bars):
            d = tencent.fetch_kline_detail("600001")
        self.assertAlmostEqual(d["pct_60d"], 70.0 / 10.0 - 1.0, places=9)  # closes[-1]=70, closes[-61]=10
        self.assertEqual(len(d["closes"]), 61)
        self.assertAlmostEqual(d["closes"][-1], 70.0)
        self.assertEqual(d["source"], "tencent_qfq")
        self.assertIsNone(d["ma_ratio"])  # 只有 70 根，不足 250

    def test_short_history_returns_none(self) -> None:
        from unittest import mock

        bars = [{"date": f"2026-01-{i + 1:02d}", "close": 10.0 + i, "source": "sina_raw"} for i in range(30)]
        with mock.patch.object(tencent, "fetch_bars", return_value=bars):
            d = tencent.fetch_kline_detail("600001")
        self.assertIsNone(d["pct_60d"])
        self.assertEqual(len(d["closes"]), 30)
        self.assertEqual(d["source"], "sina_raw")

    def test_empty_bars(self) -> None:
        from unittest import mock

        with mock.patch.object(tencent, "fetch_bars", return_value=[]):
            d = tencent.fetch_kline_detail("600001")
        self.assertEqual(d, {"ma_ratio": None, "pct_60d": None, "source": None, "closes": []})


class TestQuoteTimeAndGates(unittest.TestCase):
    """实时行情日期核验 + 基本面覆盖字段 + run 基准日解析（本次需求复核新增）。"""

    def test_assemble_keeps_quote_ts(self) -> None:
        quotes = {
            "600001": {"code": "600001", "name": "甲", "price": 10.0, "prev_close": 9.5, "open": 9.6,
                       "pct": 5.26, "amount": 1e8, "ts": "20261230150001"},
        }
        rows = snapshot.assemble_rows([("600001", "甲")], quotes, {})
        self.assertEqual(rows[0]["metrics"]["quote_ts"], "20261230150001")

    def test_summarize_quote_times_and_gate(self) -> None:
        quotes = {
            "600001": {"ts": "20261230150001"},
            "600002": {"ts": "20261230150002"},
            "600003": {"ts": "20261229150000"},  # 停牌股停在旧时间戳
            "600004": {"ts": ""},
        }
        qt = snapshot.summarize_quote_times(quotes)
        self.assertEqual(qt["quote_date"], "2026-12-30")
        self.assertEqual(qt["quote_time"], "15:00:02")
        self.assertEqual(qt["quote_dates"], {"2026-12-30": 2, "2026-12-29": 1})
        # 行情日期与基准日一致 → 放行
        self.assertEqual(snapshot.quote_date_gate({"quote_date": "2026-12-30"}, "2026-12-30"), "")
        # 不一致 → 拒绝并带分布
        msg = snapshot.quote_date_gate({"quote_date": "2026-12-31", "quote_dates": {"2026-12-31": 3}}, "2026-12-30")
        self.assertIn("不一致", msg)
        self.assertIn("2026-12-30", msg)
        # 完全没有时间戳 → 拒绝（无法证明是基准日行情）
        self.assertIn("无法确认", snapshot.quote_date_gate({}, "2026-12-30"))
        self.assertIn("无法确认", snapshot.quote_date_gate({"quote_dates": {}}, "2026-12-30"))

    def test_resolve_snapshot_date_intraday_weekend_history(self) -> None:
        # 2026-12-31 周四盘中 10:30；最近已收盘交易日 = 2026-12-30
        intraday = datetime(2026, 12, 31, 10, 30)
        d, note = trade_calendar.resolve_snapshot_date(None, now=intraday)
        self.assertEqual(d.isoformat(), "2026-12-30")
        # 预演可直接用今天（盘中预演）
        d, note = trade_calendar.resolve_snapshot_date(None, preview=True, now=intraday)
        self.assertEqual(d.isoformat(), "2026-12-31")
        self.assertIn("盘中预演", note)
        # 显式传盘中当天：非预演拒绝，预演放行
        d, note = trade_calendar.resolve_snapshot_date("2026-12-31", now=intraday)
        self.assertIsNone(d)
        self.assertIn("盘中未收盘", note)
        d, _ = trade_calendar.resolve_snapshot_date("2026-12-31", preview=True, now=intraday)
        self.assertEqual(d.isoformat(), "2026-12-31")
        # 已收盘交易日 → 放行
        d, _ = trade_calendar.resolve_snapshot_date("2026-12-30", now=intraday)
        self.assertEqual(d.isoformat(), "2026-12-30")
        # 更早的历史日期 → 拒绝（实时接口拿不到过去行情，不能回填/覆盖）
        d, note = trade_calendar.resolve_snapshot_date("2026-12-29", now=intraday)
        self.assertIsNone(d)
        self.assertIn("早于最近已收盘交易日", note)
        # 周末 / 未来日期 → 拒绝
        d, note = trade_calendar.resolve_snapshot_date("2026-12-26", now=intraday)
        self.assertIsNone(d)
        self.assertIn("非交易日", note)
        d, note = trade_calendar.resolve_snapshot_date("2027-01-04", now=intraday)
        self.assertIsNone(d)
        self.assertIn("未来日期", note)
        # 收盘后（16:00）今天就是最近已收盘交易日，可直接落库
        d, note = trade_calendar.resolve_snapshot_date(None, now=datetime(2026, 12, 31, 16, 0))
        self.assertEqual(d.isoformat(), "2026-12-31")
        # 周末不带日期 → 取周五（最近已收盘交易日），不会贴成周六
        d, _ = trade_calendar.resolve_snapshot_date(None, now=datetime(2026, 12, 26, 10, 0))
        self.assertEqual(d.isoformat(), "2026-12-25")


class TestDeadlineInThreadPool(unittest.TestCase):
    def test_worker_sees_deadline_budget(self) -> None:
        """ContextVar 不自动传入线程池：不 copy_context 时子线程 remaining_budget() 是 None，--trend-deadline 失效。"""
        from unittest import mock

        seen: list[float | None] = []

        def fake_bars(code: str, days: int = 320, adjust: str = "qfq", **_: object) -> list[dict]:
            seen.append(tencent.remaining_budget())
            return []

        with mock.patch.object(tencent, "fetch_bars", side_effect=fake_bars):
            with tencent.deadline_budget(30.0):
                tencent.fetch_kline_details(["600519", "000001", "300750"], workers=3)
        self.assertEqual(len(seen), 3)
        self.assertTrue(all(x is not None and 0 < x <= 30.0 for x in seen), seen)


if __name__ == "__main__":
    unittest.main(verbosity=2)
