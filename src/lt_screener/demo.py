"""离线演示数据：没有网络/授权时也能跑通「排雷 → 打分 → 趋势过滤 → 出报告」。

数据是确定性的合成样本（固定随机种子），仅用于验证流水线与展示报告样式，
不代表任何真实公司。真实运行请用 `run` 走腾讯行情 + 东财基本面。
"""

from __future__ import annotations

import random
from typing import Any

# 行业模板：(行业, 只数, 典型ROE, 毛利率, 净利率, PE中枢, PB中枢, 股息率中枢, 营收增速, 净利增速)
_INDUSTRIES: list[tuple[str, int, float, float, float, float, float, float, float, float]] = [
    ("银行", 6, 11.0, 0.0, 38.0, 6.0, 0.7, 5.5, 3.0, 4.0),
    ("白酒Ⅱ", 6, 22.0, 65.0, 28.0, 28.0, 7.0, 2.6, 10.0, 14.0),
    ("半导体", 10, 12.0, 40.0, 16.0, 55.0, 5.0, 0.6, 22.0, 30.0),
    ("医疗器械", 8, 14.0, 60.0, 20.0, 32.0, 4.0, 1.4, 12.0, 15.0),
    ("通用设备", 6, 10.0, 28.0, 10.0, 22.0, 2.2, 2.0, 8.0, 8.0),
    ("电池", 6, 15.0, 26.0, 11.0, 24.0, 3.0, 1.5, 18.0, 20.0),
]


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def build_demo_rows(seed: int = 42) -> list[dict[str, Any]]:
    """生成约 42 只覆盖多行业的合成候选行（已归一化为规范字段）。"""
    rng = random.Random(seed)
    rows: list[dict[str, Any]] = []
    seq = 0
    for ind, n, roe, gm, nm, pe, pb, dy, rg, pg in _INDUSTRIES:
        for i in range(n):
            seq += 1
            code = f"{600000 + seq:06d}"
            quality = rng.uniform(0.55, 1.45)  # 个体质量扰动
            rows.append(
                {
                    "code": code,
                    "name": f"样本{ind[:2]}{i + 1:02d}",
                    "industry": ind,
                    "listed_date": f"{rng.randint(2004, 2018)}-06-30",
                    "metrics": {
                        "close": round(rng.uniform(6, 120), 2),
                        "pct": round(rng.uniform(-6, 7), 2),
                        "market_cap": round(rng.uniform(4e10, 6e11), 0),
                        "amount": round(rng.uniform(0.8e8, 30e8), 0),
                        "turnover_rate": round(rng.uniform(0.3, 6), 2),
                        "vol_ratio": round(rng.uniform(0.5, 2.5), 2),
                        "pe_ttm": round(max(3.0, pe * rng.uniform(0.5, 1.9) * quality), 1),
                        "pb": round(max(0.4, pb * rng.uniform(0.6, 1.4)), 2),
                        "roe": round(_clamp(roe * quality * rng.uniform(0.75, 1.2), -8, 40), 1),
                        "gross_margin": round(_clamp(gm * rng.uniform(0.85, 1.12), 5, 92), 1),
                        "net_margin": round(_clamp(nm * quality * rng.uniform(0.7, 1.15), -10, 55), 1),
                        "debt_ratio": round(_clamp(45 * rng.uniform(0.35, 1.6), 8, 88), 1),
                        "ocf_to_netprofit": round(_clamp(rng.gauss(1.05, 0.35), -0.6, 2.6), 2),
                        "revenue_yoy": round(rg * rng.uniform(0.3, 1.8) * quality, 1),
                        "profit_yoy": round(pg * rng.uniform(0.2, 2.0) * quality, 1),
                        "dividend_yield": round(max(0.0, dy * rng.uniform(0.3, 1.7)), 2),
                        "close_to_ma250": round(rng.gauss(1.03, 0.09), 2),
                    },
                }
            )
    # 人为埋入几个必被排雷的样本，保证演示能看到各种剔除原因
    rows[0]["name"] = "*ST样本"
    rows[1]["metrics"]["pe_ttm"] = -8.0
    rows[2]["metrics"]["amount"] = 2_000_000.0
    rows[3]["metrics"]["roe"] = -3.0
    rows[4]["metrics"]["debt_ratio"] = 91.0
    rows[6]["listed_date"] = "2025-09-01"
    rows[7]["metrics"]["close_to_ma250"] = 0.82
    rows[8]["metrics"]["ocf_to_netprofit"] = -0.3
    rows[9]["metrics"]["pe_ttm"] = 260.0
    return rows
