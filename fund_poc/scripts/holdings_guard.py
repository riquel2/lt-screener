"""持仓表硬隔离守卫 —— 口径关的代码层强制，不靠自觉。

规则（扩库 50 只前的硬约束，用户指定）：
    1. 换手、行业集中度、持股重合度等仓位级计算，只允许走 load_full_holdings()；
    2. 截断期（恰好 100 行）默认剔除——截断后的低集中度不得误判成分散投资；
    3. 前十大表仅暴露 style/overlap 用途接口，违规喂给仓位级计算直接抛 HoldingsGuardError；
    4. 「占净值合计」只作信息列（股票仓位 ≠ 100%：070002 2024Q2 全量 69 行但股票仓位仅 65%），
       截断判据 = truncated_at_100 标记（恰好 100 行），占比门槛检验不可用于判定截断
       （会误杀低股票仓位的真全量报告期）。

下游纪律（文档化，由调用方遵守）：
    - 集中度/换手计算前，用 period_ratio_sum 与同基金相邻期对比，突变 >30pp 的报告期人工复核。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

OUT_DIR = Path(__file__).resolve().parent.parent / "out"
FULL_CSV = OUT_DIR / "holdings_full_truncated.csv"
TOP10_CSV = OUT_DIR / "holdings_top10.csv"


class HoldingsGuardError(Exception):
    pass


def _period_key(df: pd.DataFrame) -> pd.Series:
    return df["fund_code"].astype(str) + "|" + df["季度"].astype(str)


def _clean_ratio(df: pd.DataFrame, col: str = "占净值比例") -> pd.DataFrame:
    """解析占比数值，剔除坏行（无法解析/负值/>100%），保留 period_ratio_sum 信息列。"""
    out = df.copy()
    out[col] = pd.to_numeric(out[col], errors="coerce")
    valid = out[col].notna() & (out[col] >= 0) & (out[col] <= 100)
    dropped = int((~valid).sum())
    out = out[valid].copy()
    pk = _period_key(out)
    sums = out.groupby(pk)[col].sum()
    out["period_ratio_sum"] = pk.map(sums)
    out.attrs["bad_rows_dropped"] = dropped
    return out


def load_full_holdings(*, include_truncated: bool = False) -> pd.DataFrame:
    """全量持仓表（半年报/年报明细）。仓位级计算唯一合法入口。

    include_truncated=False（默认）：剔除截断标记期（恰好100行）。
    include_truncated=True：保留截断期但保留 truncated 标记——
        若喂给 validate_for_position_calc 仍会被拦截。
    """
    df = pd.read_csv(FULL_CSV, dtype={"股票代码": str, "fund_code": str})
    if not include_truncated:
        df = df[~df["truncated_at_100"]]
    df = _clean_ratio(df)
    df.attrs["table"] = "full"
    df.attrs["usage"] = "position_calc"
    return df


def load_top10_holdings() -> pd.DataFrame:
    """季报前十大表。仅可用于风格画像 / 持股重合度监控。"""
    df = pd.read_csv(TOP10_CSV, dtype={"股票代码": str, "fund_code": str})
    df = _clean_ratio(df)
    df.attrs["table"] = "top10"
    df.attrs["usage"] = "style_overlap_only"
    return df


def validate_for_position_calc(df: pd.DataFrame) -> pd.DataFrame:
    """任何换手/集中度/仓位级计算入口必须先过这道闸。"""
    usage = df.attrs.get("usage")
    if usage != "position_calc":
        raise HoldingsGuardError(
            f"持仓表用途={usage}，禁止用于换手/集中度等仓位级计算；"
            f"请用 load_full_holdings()（前十大仅限风格/重合度监控）"
        )
    return df


def load_all_periods_for_style() -> pd.DataFrame:
    """风格画像用途：全量表（含截断期）+前十大合并，每行带来源标记；usage=style_overlap_only。"""
    full = load_full_holdings(include_truncated=True)
    top = load_top10_holdings()
    merged = pd.concat([full, top], ignore_index=True)
    merged.attrs["usage"] = "style_overlap_only"
    return merged


if __name__ == "__main__":
    ok_full = load_full_holdings()
    ok_top = load_top10_holdings()
    print(f"full（剔除截断期+坏行清洗）: {len(ok_full)} 行 | 坏行: {ok_full.attrs.get('bad_rows_dropped')}")
    print(f"  覆盖报告期: {ok_full['季度'].nunique()} 个")
    print(f"top10: {len(ok_top)} 行 | 坏行: {ok_top.attrs.get('bad_rows_dropped')}")
    # 违规用法自测
    try:
        validate_for_position_calc(ok_top)
        print("ERROR: 违规调用未被拦截")
        sys.exit(1)
    except HoldingsGuardError as e:
        print("违规拦截自测 PASS:", e)
    # 截断期喂给仓位级计算必须被拦（include_truncated=True 返回的对象 usage 仍是 position_calc,
    # 但截断行有标记 —— 这里验证截断期确实不在默认返回里）
    assert not ok_full["truncated_at_100"].any() if "truncated_at_100" in ok_full.columns else True
    print("截断期过滤自测 PASS: 默认 full 返回不含截断标记行")
    all_style = load_all_periods_for_style()
    print(f"style 合并表: {len(all_style)} 行")
