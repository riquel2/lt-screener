"""akshare 接口守卫：锁定版本 + 关键接口存在性检查。

akshare 是数据层的事实标准，但接口名会被上游改（例：1.20.45 起
`tool_trade_date_hist_sina` → `calendar_trade_date_hist_sina`；也有接口被整块下架）。
本模块做两件事：

1. 登记代码里用到的全部 `ak.<name>` 接口（`INTERFACES`）与验证过的版本（`PINNED_VERSION`）；
2. 提供 `missing_interfaces()` / `check()` 供 CI 在装完固定版本后立即校验，
   接口一旦改名/消失就**在抓数之前**失败并给出接口名，而不是在流水线里静默返回空表。

用法::

    python -m lt_screener.akguard          # 打印版本与缺失接口；不通过则非零退出
    python -m lt_screener.akguard --json   # 机器可读

升版本流程：改 `PINNED_VERSION`（同步 `.github/workflows/weekly.yml` 的 `pip install akshare==…`）
→ 跑 `python -m lt_screener.akguard` 与 `tests/test_akshare_compat.py` → 有接口改名就更新 `INTERFACES`。
"""

from __future__ import annotations

import json
import sys
from typing import Any, Sequence

# 与 .github/workflows/weekly.yml 的 pip install 保持一致；本机验证版本
PINNED_VERSION = "1.21.3"

# (用途标签, 可接受的接口名元组)。元组里任一 Callable 存在即视为可用；改名时新名放前面、旧名保留给旧版本。
INTERFACES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("全 A 代码表（snapshot）", ("stock_info_a_code_name",)),
    ("沪市代码表·主板（fundamentals）", ("stock_info_sh_name_code",)),
    ("沪市代码表·科创板（fundamentals）", ("stock_info_sh_name_code",)),
    ("深市代码表（fundamentals）", ("stock_info_sz_name_code",)),
    ("北交所代码表（fundamentals）", ("stock_info_bj_name_code",)),
    ("分红送配（fundamentals）", ("stock_fhps_em",)),
    ("业绩报表（fundamentals）", ("stock_yjbb_em",)),
    ("资产负债表（fundamentals）", ("stock_zcfz_em",)),
    ("现金流量表（fundamentals）", ("stock_xjll_em",)),
    ("交易日历（新旧名兼容）", ("calendar_trade_date_hist_sina", "tool_trade_date_hist_sina")),
)


class AkGuardError(RuntimeError):
    """akshare 不可导入或接口清单不可用。"""


def manifest_names() -> set[str]:
    """清单里登记的全部接口名（含别名）。"""
    return {name for _, aliases in INTERFACES for name in aliases}


def imported_akshare() -> Any:
    """导入 akshare；失败抛 AkGuardError。"""
    try:
        import akshare as ak  # type: ignore[import-untyped]
    except Exception as exc:  # noqa: BLE001 - 缺依赖/导入期报错都要转成可读错误
        raise AkGuardError(f"无法导入 akshare：{exc}") from exc
    return ak


def missing_interfaces(ak_module: Any) -> list[str]:
    """返回在给定 akshare 模块里找不到任何可用接口名的用途标签列表。

    Args:
        ak_module: 类似 akshare 的模块对象（测试可传假模块）。

    Returns:
        缺失接口的用途标签列表；全部存在返回 []。
    """
    missing: list[str] = []
    for label, aliases in INTERFACES:
        if not any(callable(getattr(ak_module, name, None)) for name in aliases):
            missing.append(label)
    return missing


def installed_version(ak_module: Any = None) -> str | None:
    """已安装 akshare 的版本号（取 `__version__`，缺失返回 None）。"""
    ak = ak_module if ak_module is not None else imported_akshare()
    ver = getattr(ak, "__version__", None)
    return str(ver) if ver is not None else None


def check(ak_module: Any = None) -> dict[str, Any]:
    """版本 + 接口一次校验。

    Returns:
        {"ok", "pinned", "installed", "version_ok", "missing", "interfaces"}；
        ok = 版本一致且没有缺失接口。
    """
    ak = ak_module if ak_module is not None else imported_akshare()
    ver = installed_version(ak)
    missing = missing_interfaces(ak)
    version_ok = ver == PINNED_VERSION
    return {
        "ok": bool(version_ok and not missing),
        "pinned": PINNED_VERSION,
        "installed": ver,
        "version_ok": version_ok,
        "missing": missing,
        "interfaces": len(INTERFACES),
    }


def format_report(result: dict[str, Any]) -> str:
    """把 check() 结果格式化成一行可读文本。"""
    lines = [
        f"akshare 锁定 {result['pinned']}，已装 {result['installed'] or '（无版本号）'}"
        f" {'✓' if result['version_ok'] else '✗ 版本不一致（请同步 workflow 的 pip install 与 akguard.PINNED_VERSION）'}"
    ]
    if result["missing"]:
        lines.append(f"缺失接口 {len(result['missing'])}/{result['interfaces']}：")
        lines.extend(f"  - {label}" for label in result["missing"])
    else:
        lines.append(f"关键接口 {result['interfaces']}/{result['interfaces']} 均可用")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """`python -m lt_screener.akguard [--json]`：不通过返回 1，缺 akshare 返回 2。"""
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        result = check()
    except AkGuardError as exc:
        print(f"[akguard] {exc}", file=sys.stderr)
        return 2
    if "--json" in args:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(format_report(result))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
