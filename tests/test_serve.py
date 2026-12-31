"""本地自动刷新看板服务（serve.py）的离线单元测试：调度规则、刷新步骤、自动重载注入与 HTTP 服务。"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from lt_screener import cli, serve, store, trade_calendar as cal, ui  # noqa: E402
from lt_screener.demo import build_demo_rows  # noqa: E402
from lt_screener.engine import load_rules, screen  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
RULES = ROOT / "config" / "rules.json"
DAY = "2026-12-30"  # 周三，交易日


def _write_result(out_dir: Path, day: str = DAY) -> None:
    """用内置 demo 样本落一份 out/<day>/result.json（不联网）。"""
    res = screen(build_demo_rows(), load_rules(RULES), day)
    payload = {
        "meta": {"generated_at": "2026-12-30 15:20:00", "source": "腾讯行情", "version": "test"},
        "result": res,
    }
    d = out_dir / day
    d.mkdir(parents=True, exist_ok=True)
    (d / "result.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _ts(dt: datetime) -> float:
    """把 naive 北京时间转成 epoch 秒（与 decide_action 内部口径一致）。"""
    return cal.now_cn(dt).timestamp()


class DecideActionTest(unittest.TestCase):
    def test_intraday_only_when_enabled_and_in_session(self) -> None:
        s = serve.ServeState()
        self.assertIsNone(serve.decide_action(datetime(2026, 12, 30, 10, 0), state=s))
        self.assertEqual(serve.decide_action(datetime(2026, 12, 30, 10, 0), state=s, intraday_interval=900), "intraday")
        self.assertIsNone(serve.decide_action(datetime(2026, 12, 30, 9, 0), state=s, intraday_interval=900))
        self.assertIsNone(serve.decide_action(datetime(2026, 12, 30, 12, 0), state=s, intraday_interval=900))

    def test_intraday_interval_throttles(self) -> None:
        t0 = datetime(2026, 12, 30, 10, 0)
        s = serve.ServeState(last_intraday_try_ts=_ts(t0))
        self.assertIsNone(serve.decide_action(datetime(2026, 12, 30, 10, 10), state=s, intraday_interval=900))
        self.assertEqual(
            serve.decide_action(datetime(2026, 12, 30, 10, 16), state=s, intraday_interval=900), "intraday"
        )

    def test_close_once_per_day_and_retry_cooldown(self) -> None:
        s = serve.ServeState()
        self.assertEqual(serve.decide_action(datetime(2026, 12, 30, 15, 1), state=s), "close")
        s.close_done_date = DAY
        self.assertIsNone(serve.decide_action(datetime(2026, 12, 30, 15, 30), state=s))

        s2 = serve.ServeState(last_close_try_ts=_ts(datetime(2026, 12, 30, 15, 1)))
        self.assertIsNone(serve.decide_action(datetime(2026, 12, 30, 15, 5), state=s2, retry_interval=600))
        self.assertEqual(
            serve.decide_action(datetime(2026, 12, 30, 15, 12), state=s2, retry_interval=600), "close"
        )

    def test_non_trade_day_never_acts(self) -> None:
        s = serve.ServeState()
        self.assertIsNone(serve.decide_action(datetime(2026, 12, 27, 10, 0), state=s, intraday_interval=900))
        self.assertIsNone(serve.decide_action(datetime(2026, 12, 27, 16, 0), state=s))


class RefresherTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.cfg = serve.RefreshConfig(out=root / "out", db=root / "s.db", ledger=root / "p.db", rules=RULES)

    def test_close_steps_run_formal_and_alerts_and_ui(self) -> None:
        calls: list[list[str]] = []

        def runner(argv):
            calls.append([str(a) for a in argv])
            return 0, "ok"

        state = serve.ServeState()
        r = serve.Refresher(
            self.cfg,
            state=state,
            runner=runner,
            clock=lambda: datetime(2026, 12, 30, 15, 30),
            log=lambda m: None,
        )
        self.assertEqual(r.tick_once(), "close")
        self.assertEqual([c[0] for c in calls], ["run", "alerts", "ui"])
        self.assertNotIn("--dry-run", calls[0])
        self.assertEqual(state.close_done_date, DAY)
        self.assertTrue(state.last_ok)
        self.assertFalse(state.running)
        # 同一天不再重复执行
        self.assertIsNone(r.tick_once())
        self.assertEqual(len(calls), 3)

    def test_intraday_steps_use_dry_run_and_do_not_commit(self) -> None:
        calls: list[list[str]] = []

        def runner(argv):
            calls.append([str(a) for a in argv])
            return 0, "ok"

        state = serve.ServeState()
        r = serve.Refresher(
            self.cfg,
            state=state,
            intraday_interval=900,
            runner=runner,
            clock=lambda: datetime(2026, 12, 30, 10, 5),
            log=lambda m: None,
        )
        self.assertEqual(r.tick_once(), "intraday")
        self.assertEqual([c[0] for c in calls], ["run", "ui"])
        self.assertIn("--dry-run", calls[0])
        self.assertIsNone(state.close_done_date)
        self.assertIsNotNone(state.last_intraday_done)
        # 间隔内不重复
        self.assertIsNone(r.tick_once())

    def test_failure_stops_pipeline_and_records_error(self) -> None:
        calls: list[str] = []

        def runner(argv):
            calls.append(str(argv[0]))
            return 2, "boom: coverage gate"

        state = serve.ServeState()
        r = serve.Refresher(
            self.cfg,
            state=state,
            runner=runner,
            clock=lambda: datetime(2026, 12, 30, 15, 30),
            log=lambda m: None,
        )
        self.assertEqual(r.tick_once(), "close")
        self.assertEqual(calls, ["run"])
        self.assertFalse(state.last_ok)
        self.assertIsNone(state.close_done_date)
        self.assertIn("run", state.last_error or "")
        self.assertIn("boom", state.last_error or "")

    def test_runner_exception_is_contained(self) -> None:
        def runner(argv):
            raise RuntimeError("kaboom")

        state = serve.ServeState()
        r = serve.Refresher(
            self.cfg,
            state=state,
            runner=runner,
            clock=lambda: datetime(2026, 12, 30, 15, 30),
            log=lambda m: None,
        )
        self.assertEqual(r.tick_once(), "close")
        self.assertFalse(state.running)
        self.assertFalse(state.last_ok)
        self.assertIn("kaboom", state.last_error or "")

    def test_close_done_reads_latest_snapshot(self) -> None:
        db = Path(self.tmp.name) / "s.db"
        self.assertFalse(serve.close_done(db, DAY))
        conn = store.connect(db)
        try:
            store.save_snapshot(conn, DAY, [{"code": "600001", "name": "甲", "metrics": {"close": 10.0}}], "t")
        finally:
            conn.close()
        self.assertTrue(serve.close_done(db, DAY))
        self.assertFalse(serve.close_done(db, "2026-12-31"))


class AutoreloadInjectTest(unittest.TestCase):
    def test_inject_before_body_end_and_idempotent(self) -> None:
        page = "<html><body><p>x</p></body></html>"
        once = serve.inject_autoreload(page)
        self.assertIn(serve.AUTO_RELOAD_MARK, once)
        self.assertLess(once.index(serve.AUTO_RELOAD_MARK), once.index("</body>"))
        self.assertEqual(serve.inject_autoreload(once), once)

    def test_inject_appends_when_no_body_tag(self) -> None:
        out = serve.inject_autoreload("<p>fragment</p>")
        self.assertTrue(out.startswith("<p>fragment</p>"))
        self.assertIn(serve.AUTO_RELOAD_MARK, out)


class ServeHttpTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.out = self.root / "out"
        _write_result(self.out)
        self.page, self.payload = ui.generate(
            out_dir=self.out, ledger=self.root / "none.db", rules=RULES, plan=self.root / "none.json"
        )

    def _start(self, *, state: serve.ServeState | None = None, auto_reload: bool = True) -> tuple[str, serve.ServeState]:
        state = state or serve.ServeState()
        ctx = serve.ServeContext(page=self.page, state=state, auto_reload=auto_reload)
        server = serve.build_server(ctx, "127.0.0.1", 0)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(2)))
        return f"http://127.0.0.1:{server.server_address[1]}", state

    def test_index_has_injected_autoreload_and_no_store(self) -> None:
        base, _ = self._start()
        with urllib.request.urlopen(base + "/", timeout=5) as r:
            body = r.read().decode("utf-8")
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers.get("Cache-Control"), "no-store")
        self.assertIn(serve.AUTO_RELOAD_MARK, body)
        self.assertIn("/api/status", body)
        # 注入只在运行时发生，磁盘上的看板文件保持原样
        self.assertNotIn(serve.AUTO_RELOAD_MARK, self.page.read_text(encoding="utf-8"))

    def test_no_auto_reload_disables_injection(self) -> None:
        base, _ = self._start(auto_reload=False)
        with urllib.request.urlopen(base + "/", timeout=5) as r:
            body = r.read().decode("utf-8")
        self.assertNotIn(serve.AUTO_RELOAD_MARK, body)

    def test_api_status_shape(self) -> None:
        base, state = self._start()
        with urllib.request.urlopen(base + "/api/status", timeout=5) as r:
            data = json.loads(r.read().decode("utf-8"))
            self.assertEqual(r.headers.get("Cache-Control"), "no-store")
        self.assertEqual(data["date"], DAY)
        self.assertEqual(data["built_at"], self.payload["built_at"])
        self.assertEqual(data["built"], f"{DAY}|{self.payload['built_at']}")
        self.assertFalse(data["refresh"]["running"])
        self.assertIn("close_done_date", data["refresh"])
        self.assertTrue(data["auto_reload"])

    def test_unknown_path_returns_404(self) -> None:
        base, _ = self._start()
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(base + "/nope", timeout=5)
        self.assertEqual(cm.exception.code, 404)

    def test_port_conflict_raises_instead_of_sharing(self) -> None:
        ctx = serve.ServeContext(page=self.page, state=serve.ServeState())
        first = serve.build_server(ctx, "127.0.0.1", 0)
        try:
            port = first.server_address[1]
            with self.assertRaises(OSError):
                serve.build_server(ctx, "127.0.0.1", port)
        finally:
            first.server_close()

    def test_missing_page_returns_503(self) -> None:
        ctx = serve.ServeContext(page=self.root / "missing.html", state=serve.ServeState())
        server = serve.build_server(ctx, "127.0.0.1", 0)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(2)))
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}/", timeout=5)
        self.assertEqual(cm.exception.code, 503)


class ServeCliTest(unittest.TestCase):
    def test_parser_has_serve_subcommand(self) -> None:
        args = cli.build_parser().parse_args(["serve", "--port", "9001", "--intraday", "900", "--no-open"])
        self.assertIs(args.func, cli.cmd_serve)
        self.assertEqual(args.port, 9001)
        self.assertEqual(args.intraday, 900.0)
        self.assertTrue(args.no_open)

    def test_serve_without_any_result_returns_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rc = cli.main(
                [
                    "serve",
                    "--out",
                    str(root / "out"),
                    "--db",
                    str(root / "s.db"),
                    "--ledger",
                    str(root / "p.db"),
                    "--rules",
                    str(RULES),
                    "--no-open",
                ]
            )
        self.assertEqual(rc, 2)

    def test_status_falls_back_when_page_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = serve.ServeContext(page=Path(tmp) / "nope.html", state=serve.ServeState())
            data = ctx.status()
            self.assertEqual(data["built"], "")
            self.assertEqual(data["date"], "")
            self.assertIsNone(ctx.page_bytes())


if __name__ == "__main__":
    unittest.main()
