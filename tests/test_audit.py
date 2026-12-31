"""前视检查 / 逐日对账审计的单元测试（合成账本与快照，离线）。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from lt_screener import audit, paper, store  # noqa: E402

CFG = {
    "initial_capital": 1_000_000,
    "max_positions": 3,
    "max_weight": 0.5,
    "cash_buffer": 0.05,
    "enter_rank": 3,
    "exit_rank": 5,
    "lot_size": 100,
    "commission_rate": 0.00025,
    "commission_min": 5.0,
    "stamp_tax_rate": 0.0005,
    "transfer_fee_rate": 0.00001,
    "slippage": 0.0,
}


def _row(code: str, name: str, close: float) -> dict:
    return {"code": code, "name": name, "metrics": {"close": close, "pct": 0.0, "amount": 1e8}}


def _result(cands: list[dict]) -> dict:
    return {"candidates": cands, "rejected": []}


def _clean_ledger(path: Path):
    conn = paper.connect(path)
    paper.init_account(conn, 1_000_000, "2026-12-25")
    rows = [_row("600001", "甲", 10.0), _row("600002", "乙", 20.0), _row("600003", "丙", 30.0)]
    res = _result([{"code": r["code"], "name": r["name"], "score": 50.0} for r in rows])
    paper.rebalance(conn, res, rows, "2026-12-25", CFG)
    return conn


class TestAuditLedger(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "paper.db"

    def test_clean_ledger_passes(self) -> None:
        conn = _clean_ledger(self.path)
        try:
            issues = audit.audit_ledger(conn, CFG, today="2026-12-31")
            self.assertEqual([x for x in issues if x["level"] == "error"], [])
            self.assertEqual(issues, [])
        finally:
            conn.close()

    def test_detects_cash_mismatch(self) -> None:
        conn = _clean_ledger(self.path)
        try:
            conn.execute("UPDATE account SET cash = cash + 100")
            conn.commit()
            issues = audit.audit_ledger(conn, CFG, today="2026-12-31")
            msgs = " | ".join(x["msg"] for x in issues)
            self.assertIn("account.cash", msgs)
        finally:
            conn.close()

    def test_detects_fee_tamper(self) -> None:
        conn = _clean_ledger(self.path)
        try:
            conn.execute("UPDATE trades SET fee = fee + 1 WHERE id = 1")
            conn.commit()
            issues = audit.audit_ledger(conn, CFG, today="2026-12-31")
            self.assertTrue(any("费用" in x["msg"] and "重算" in x["msg"] for x in issues))
        finally:
            conn.close()

    def test_detects_open_basis_with_same_day_signal(self) -> None:
        conn = _clean_ledger(self.path)
        try:
            conn.execute("UPDATE nav SET price_basis = 'open'")
            conn.commit()
            issues = audit.audit_ledger(conn, CFG, today="2026-12-31")
            self.assertTrue(any("前视" in x["msg"] for x in issues))
        finally:
            conn.close()

    def test_detects_lots_drift(self) -> None:
        conn = _clean_ledger(self.path)
        try:
            conn.execute("UPDATE lots SET remaining = remaining + 100 WHERE id = 1")
            conn.commit()
            issues = audit.audit_ledger(conn, CFG, today="2026-12-31")
            self.assertTrue(any("lots 剩余合计" in x["msg"] for x in issues))
        finally:
            conn.close()


class TestAuditReplay(unittest.TestCase):
    def test_detects_same_day_sell_t_plus_one_and_oversell(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            conn = paper.connect(Path(td) / "t.db")
            paper.init_account(conn, 1_000_000, "2026-12-25")
            # 手工构造：同日买入 100 股并卖出 100 股（违反 T+1）；再卖超持有
            conn.execute(
                "INSERT INTO trades (date, code, name, side, qty, price, amount, fee, reason) VALUES "
                "('2026-12-25','600001','甲','buy',100,10.0,1000.0,5.0,'t')"
            )
            conn.execute(
                "INSERT INTO trades (date, code, name, side, qty, price, amount, fee, reason) VALUES "
                "('2026-12-25','600001','甲','sell',100,10.0,1000.0,5.5,'t')"
            )
            conn.execute(
                "INSERT INTO trades (date, code, name, side, qty, price, amount, fee, reason) VALUES "
                "('2026-12-26','600001','甲','sell',200,10.0,2000.0,6.0,'t')"
            )
            conn.commit()
            issues = audit.audit_ledger(conn, CFG, today="2026-12-31")
            conn.close()
            msgs = " | ".join(x["msg"] for x in issues)
            self.assertIn("T+1", msgs)
            self.assertIn("卖空", msgs)
            self.assertTrue(any("卖出 200 股超过持有" in x["msg"] for x in issues))

    def test_detects_future_trade_date(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            conn = paper.connect(Path(td) / "t.db")
            paper.init_account(conn, 1_000_000, "2026-12-25")
            conn.execute(
                "INSERT INTO trades (date, code, name, side, qty, price, amount, fee, reason) VALUES "
                "('2027-01-05','600001','甲','buy',100,10.0,1000.0,5.0,'t')"
            )
            conn.commit()
            issues = audit.audit_ledger(conn, CFG, today="2026-12-31")
            conn.close()
            self.assertTrue(any("晚于今天" in x["msg"] for x in issues))


class TestAuditSnapshots(unittest.TestCase):
    def test_pit_future_notice_and_missing_notice(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            conn = store.connect(Path(td) / "s.db")
            rows = [
                {"code": "600001", "name": "甲", "metrics": {"close": 10.0, "notice_date": "2026-12-30", "trade_status": "ok"}},
                {"code": "600002", "name": "乙", "metrics": {"close": 20.0, "notice_date": "2027-01-05", "trade_status": "ok"}},
                {"code": "600003", "name": "丙", "metrics": {"close": -1.0, "trade_status": "weird"}},
            ]
            store.save_snapshot(conn, "2026-12-30", rows, "t")
            issues = audit.audit_snapshots(conn)
            conn.close()
            errs = " | ".join(x["msg"] for x in issues if x["level"] == "error")
            warns = " | ".join(x["msg"] for x in issues if x["level"] == "warn")
            self.assertIn("PIT 违规", errs)
            self.assertIn("close ≤ 0", errs)
            self.assertIn("trade_status 取值非法", errs)
            self.assertIn("缺 notice_date", warns)

    def test_clean_snapshot_no_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            conn = store.connect(Path(td) / "s.db")
            rows = [
                {"code": "600001", "name": "甲", "metrics": {"close": 10.0, "notice_date": "2026-12-30", "trade_status": "ok"}},
                {"code": "600002", "name": "乙", "metrics": {"close": 20.0, "notice_date": "2026-12-28", "trade_status": "no_trade"}},
            ]
            store.save_snapshot(conn, "2026-12-30", rows, "t")
            issues = audit.audit_snapshots(conn)
            conn.close()
            self.assertEqual(issues, [])


class TestCliAudit(unittest.TestCase):
    def test_cli_exit_codes(self) -> None:
        import contextlib
        import io

        from lt_screener import cli

        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            ledger = t / "paper.db"
            conn = _clean_ledger(ledger)
            conn.close()
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                rc = cli.main(["audit", "--ledger", str(ledger), "--db", str(t / "no_such.db"), "--out", str(t / "out"), "--today", "2026-12-31"])
            self.assertEqual(rc, 0, buf.getvalue())
            self.assertTrue((t / "out" / "audit" / "对账审计.md").exists())

            conn = paper.connect(ledger)
            conn.execute("UPDATE account SET cash = cash + 50")
            conn.commit()
            conn.close()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                rc2 = cli.main(["audit", "--ledger", str(ledger), "--db", str(t / "no_such.db"), "--out", str(t / "out"), "--today", "2026-12-31"])
            self.assertEqual(rc2, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
