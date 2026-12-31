"""通知推送（webhook）与 run 预演相关参数的单元测试。"""

from __future__ import annotations

import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from lt_screener import notify  # noqa: E402

_RECEIVED: list[dict] = []
_RESP: dict = {"code": 0}


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n).decode("utf-8")
        try:
            _RECEIVED.append(json.loads(body))
        except ValueError:
            _RECEIVED.append({"raw": body})
        data = json.dumps(_RESP).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args) -> None:  # 静默
        return


class TestNotify(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.port}/hook"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self) -> None:
        _RECEIVED.clear()
        _RESP.clear()
        _RESP.update({"code": 0})

    def test_detect_kind(self) -> None:
        self.assertEqual(notify.detect_kind("https://open.feishu.cn/open-apis/bot/v2/hook/xxx"), "feishu")
        self.assertEqual(notify.detect_kind("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=x"), "wecom")
        self.assertEqual(notify.detect_kind("https://oapi.dingtalk.com/robot/send?access_token=x"), "dingtalk")
        self.assertEqual(notify.detect_kind("https://ntfy.sh/lt-alert"), "ntfy")
        self.assertEqual(notify.detect_kind("https://ntfy.example.com/foo"), "ntfy")
        self.assertEqual(notify.detect_kind(self.url), "generic")

    def test_build_payload_by_kind(self) -> None:
        self.assertEqual(notify.build_payload("hi", "feishu"), {"msg_type": "text", "content": {"text": "hi"}})
        self.assertEqual(notify.build_payload("hi", "wecom"), {"msgtype": "text", "text": {"content": "hi"}})
        self.assertEqual(notify.build_payload("hi", "generic"), {"text": "hi"})

    def test_truncate(self) -> None:
        t = notify.truncate("a" * 10, limit=5)
        self.assertLessEqual(len(t), 40)
        self.assertIn("已截断", t)
        self.assertEqual(notify.truncate("short", limit=100), "short")

    def test_push_success_and_payload_body(self) -> None:
        rep = notify.push("周报摘要", webhook=self.url)
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["kind"], "generic")
        self.assertEqual(rep["status"], 200)
        self.assertEqual(_RECEIVED[0], {"text": "周报摘要"})

    def test_push_ntfy_uses_plain_text(self) -> None:
        # ntfy 应发纯文本 body（不是 JSON），否则客户端会显示 {"text": ...} 字面量
        rep = notify.push("告警内容", webhook=self.url, kind="ntfy")
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["kind"], "ntfy")
        self.assertEqual(_RECEIVED[0], {"raw": "告警内容"})

    def test_push_business_error_is_failure(self) -> None:
        _RESP.clear()
        _RESP.update({"code": 19001, "msg": "param invalid"})
        rep = notify.push("x", webhook=self.url)
        self.assertFalse(rep["ok"])
        self.assertIn("code=19001", rep["response"])

    def test_dry_run_sends_nothing(self) -> None:
        rep = notify.push("hello", webhook=self.url, dry_run=True)
        self.assertTrue(rep["ok"])
        self.assertTrue(rep["dry_run"])
        self.assertEqual(rep["chars"], 5)
        self.assertEqual(_RECEIVED, [])

    def test_no_webhook_is_skipped_not_error(self) -> None:
        import os

        old = os.environ.pop(notify.WEBHOOK_ENV, None)
        try:
            rep = notify.push("hello")
            self.assertFalse(rep["ok"])
            self.assertTrue(rep["skipped"])
            self.assertIn(notify.WEBHOOK_ENV, rep["reason"])
        finally:
            if old is not None:
                os.environ[notify.WEBHOOK_ENV] = old

    def test_summarize_run(self) -> None:
        res = {
            "as_of": "2026-12-30",
            "stats": {"input": 5585, "rejected": 4530, "picked": 30},
            "picked": [{"code": "002648", "name": "卫星化学", "industry": "化工", "score": 76.03}],
        }
        txt = notify.summarize_run(res, {"source": "腾讯行情"})
        self.assertIn("观察池周报 2026-12-30", txt)
        self.assertIn("002648 卫星化学", txt)
        self.assertIn("数据源：腾讯行情", txt)

    def test_cli_notify_dry_run_and_skip(self) -> None:
        import contextlib
        import io
        import os

        from lt_screener import cli

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            rc = cli.main(["notify", "--text", "hello", "--dry-run"])
        self.assertEqual(rc, 0)
        self.assertIn("dry-run", buf.getvalue())
        old = os.environ.pop(notify.WEBHOOK_ENV, None)
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                rc2 = cli.main(["notify", "--text", "hello"])
            self.assertEqual(rc2, 0)
            self.assertIn("跳过", buf.getvalue())
        finally:
            if old is not None:
                os.environ[notify.WEBHOOK_ENV] = old

    def test_parser_exposes_p2_commands(self) -> None:
        from lt_screener import cli

        p = cli.build_parser()
        for argv in (
            ["audit", "--ledger", "x.db"],
            ["research", "--no-fetch"],
            ["notify", "--dry-run"],
            ["run", "--dry-run", "--notify"],
            ["alerts", "--tau-days", "7", "--threshold", "0.6"],
            ["paper", "rebalance", "--no-alerts", "--alerts-threshold", "0.6"],
        ):
            args = p.parse_args(argv)
            self.assertTrue(callable(getattr(args, "func", None)), f"未接线: {argv}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
