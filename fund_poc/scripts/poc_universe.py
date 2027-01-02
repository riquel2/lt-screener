"""PoC Step 1 — 宇宙表快照。

用 akshare fund_name_em() 抓全量现存活 Open 基金名单落 CSV。
该表只含存续基金：已清盘/合并的基金不在返回结果里（幸存者偏差第一来源），
清盘样本须从清盘公告侧另行补齐 —— 这正是本 PoC 要实测的缺口。
"""
from __future__ import annotations

import sys
from pathlib import Path

import akshare as ak

OUT_DIR = Path(__file__).resolve().parent.parent / "out"


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    df = ak.fund_name_em()
    if df.empty:
        print("FATAL: fund_name_em() 返回空 DataFrame —— 空表即失败，不得静默通过")
        return 1

    cols = list(df.columns)
    print(f"rows={len(df)}  cols={cols}")
    # 类别分布（兼容不同列名）
    for cand in ("基金类型", "类型"):
        if cand in cols:
            print(df[cand].value_counts().to_string())
            break

    out = OUT_DIR / "universe_snapshot.csv"
    df.to_csv(out, index=False, encoding="utf-8-sig")
    print(f"saved -> {out}")

    # 幸存者偏差边界标注
    note = OUT_DIR / "universe_snapshot_note.txt"
    note.write_text(
        f"快照时间: 2027-01-02\n"
        f"行数: {len(df)}\n"
        f"来源: akshare {ak.__version__} fund_name_em()\n"
        f"边界: 本表仅含【现存活】基金；已清盘/终止/合并基金不在其中。\n"
        f"清盘侧补齐: 需自建（历年清盘公告 ∪ 历年新发名单 − 现存名单），本 PoC 用人工检索的清盘代码实测。\n",
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
