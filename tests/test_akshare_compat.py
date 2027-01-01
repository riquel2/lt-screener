"""A4 akshare 接口守卫测试：静态清单 ⊆ 源码引用、假模块缺接口可检出、已装 akshare 实测。

不联网：真实 akshare 的检查只做 `callable(getattr(ak, name))`，不调用任何接口。
"""

from __future__ import annotations

import re
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

from lt_screener import akguard  # noqa: E402

PKG_DIR = SRC / "lt_screener"
AK_CALL = re.compile(r"\bak\.([A-Za-z_][A-Za-z0-9_]*)")
# 兼容 `getattr(ak, "xxx", None)` 这种按名字动态取接口的写法（新旧名兜底）
AK_GETATTR = re.compile(r"""getattr\(\s*ak\s*,\s*["']([A-Za-z_][A-Za-z0-9_]*)["']""")


def _used_names() -> dict[str, set[str]]:
    """扫描源码里所有 `ak.<name>` 与 `getattr(ak, "name")` 引用（含注释里的示例）。"""
    out: dict[str, set[str]] = {}
    for f in sorted(PKG_DIR.glob("*.py")):
        text = f.read_text(encoding="utf-8")
        names = {n for n in (set(AK_CALL.findall(text)) | set(AK_GETATTR.findall(text))) if not n.startswith("__")}
        if names:
            out[f.name] = names
    return out


class TestManifest(unittest.TestCase):
    def test_every_ak_usage_is_declared(self) -> None:
        used = _used_names()
        flat = {n for names in used.values() for n in names}
        self.assertGreaterEqual(len(flat), 9, f"源码里只发现 {len(flat)} 个 ak.* 引用：{sorted(flat)}")
        unknown = flat - akguard.manifest_names()
        self.assertFalse(unknown, f"源码用了清单外的 akshare 接口：{sorted(unknown)}（请登记到 akguard.INTERFACES）")
        # 反向核对：清单里每个接口名都真的在源码里被引用（避免清单腐烂成死名单）
        stale = akguard.manifest_names() - flat
        self.assertFalse(stale, f"akguard.INTERFACES 里有源码未使用的接口：{sorted(stale)}")
        # 关键文件确实在清单覆盖内
        for fname in ("snapshot.py", "fundamentals.py", "trade_calendar.py"):
            self.assertIn(fname, used)
            self.assertTrue(used[fname] <= akguard.manifest_names())

    def test_pinned_version_is_pinned_in_ci_workflow(self) -> None:
        wf = (ROOT / ".github" / "workflows" / "weekly.yml").read_text(encoding="utf-8")
        self.assertIn(f"akshare=={akguard.PINNED_VERSION}", wf)
        self.assertIn("python -m lt_screener.akguard", wf)


class TestGuardLogic(unittest.TestCase):
    @staticmethod
    def _fake(**present: bool) -> types.ModuleType:
        mod = types.ModuleType("fake_akshare")
        mod.__version__ = akguard.PINNED_VERSION  # type: ignore[attr-defined]
        for name in akguard.manifest_names():
            if present.get(name, True):
                setattr(mod, name, lambda *a, **k: None)
        return mod

    def test_all_present_passes(self) -> None:
        res = akguard.check(self._fake())
        self.assertTrue(res["ok"])
        self.assertEqual(res["missing"], [])
        self.assertTrue(res["version_ok"])
        self.assertEqual(res["pinned"], akguard.PINNED_VERSION)
        self.assertIn("均可用", akguard.format_report(res))

    def test_missing_interface_is_reported_by_purpose(self) -> None:
        mod = self._fake(stock_xjll_em=False)
        res = akguard.check(mod)
        self.assertFalse(res["ok"])
        self.assertTrue(res["version_ok"])
        self.assertEqual(res["missing"], ["现金流量表（fundamentals）"])
        self.assertIn("现金流量表", akguard.format_report(res))

    def test_alias_interface_survives_old_or_new_name(self) -> None:
        # 日历接口：新名在 → 可用；只有旧名 → 也可用；两者都没有 → 缺失
        mod = self._fake(calendar_trade_date_hist_sina=False)
        self.assertEqual(akguard.missing_interfaces(mod), [])
        mod2 = self._fake(tool_trade_date_hist_sina=False)
        self.assertEqual(akguard.missing_interfaces(mod2), [])
        mod3 = self._fake(calendar_trade_date_hist_sina=False, tool_trade_date_hist_sina=False)
        self.assertEqual(akguard.missing_interfaces(mod3), ["交易日历（新旧名兼容）"])

    def test_version_mismatch_fails_check(self) -> None:
        mod = self._fake()
        mod.__version__ = "9.9.9"  # type: ignore[attr-defined]
        res = akguard.check(mod)
        self.assertFalse(res["ok"])
        self.assertFalse(res["version_ok"])
        self.assertEqual(res["installed"], "9.9.9")
        self.assertIn("版本不一致", akguard.format_report(res))

    def test_main_exit_codes(self) -> None:
        import contextlib
        import io

        orig = akguard.check
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                akguard.check = lambda: {  # type: ignore[assignment]
                    "ok": True, "pinned": "1", "installed": "1", "version_ok": True, "missing": [], "interfaces": 1,
                }
                self.assertEqual(akguard.main([]), 0)
                akguard.check = lambda: {  # type: ignore[assignment]
                    "ok": False, "pinned": "1", "installed": "2", "version_ok": False, "missing": ["x"], "interfaces": 1,
                }
                self.assertEqual(akguard.main([]), 1)
                self.assertEqual(akguard.main(["--json"]), 1)

                def _boom() -> dict:
                    raise akguard.AkGuardError("no akshare")

                akguard.check = _boom  # type: ignore[assignment]
                self.assertEqual(akguard.main([]), 2)
        finally:
            akguard.check = orig  # type: ignore[assignment]


class TestInstalledAkshare(unittest.TestCase):
    def test_installed_akshare_exposes_manifest(self) -> None:
        try:
            ak = akguard.imported_akshare()
        except akguard.AkGuardError as exc:
            self.skipTest(str(exc))
        missing = akguard.missing_interfaces(ak)
        self.assertEqual(missing, [], f"已安装的 akshare 缺少接口：{missing}")
        res = akguard.check(ak)
        if not res["version_ok"]:
            self.skipTest(
                f"本机 akshare {res['installed']} ≠ 锁定 {res['pinned']}（接口都在，仅版本提示；CI 会装锁定版本）"
            )
        self.assertTrue(res["ok"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
