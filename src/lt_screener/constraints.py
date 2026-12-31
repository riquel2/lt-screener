"""组合约束层（纯标准库）：相关性簇 + 单票/单簇权重上限 + 风险摘要。

来源（方法，独立重写）：
- Vibe-Research `backtest/constraints.py`：`MaxWeight` / `GroupExposure` 迭代至全满足、
  不收敛 raise、只重塑权重不开平仓；`risk_xray.py`：HHI / effective_n。
- watchlist-galaxy 独立提出同一需求：60 日收益 ρ ≥ 0.7 单链聚类、同簇 ≤ 25%、
  只作提示不作门槛。

口径：
- 相关性用日收益的 Pearson 系数（至少 10 个样本才计算，缺样本视为不相关）；
- 单链聚类：ρ ≥ threshold 的任意一对归同簇（Union-Find），传递闭包；
- `weight_with_caps` 只重塑权重（把超限部分按剩余空间比例分给簇外/未触顶的标的），
  总权重保持不变；容量不足或迭代不收敛都 raise，绝不悄悄返回一个"差不多"的解。
"""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence


def daily_returns(closes: Sequence[float]) -> list[float]:
    """收盘价序列 → 日收益率序列（跳过非正价格）。"""
    out: list[float] = []
    for a, b in zip(closes, closes[1:]):
        if a is None or b is None:
            continue
        a, b = float(a), float(b)
        if a > 0 and b > 0:
            out.append(b / a - 1.0)
    return out


def pearson(a: Sequence[float], b: Sequence[float], min_n: int = 10) -> float | None:
    """两条收益序列对齐末尾后的 Pearson 相关系数；样本不足或方差为 0 返回 None。"""
    n = min(len(a), len(b))
    if n < min_n:
        return None
    x = [float(v) for v in a[-n:]]
    y = [float(v) for v in b[-n:]]
    mx = sum(x) / n
    my = sum(y) / n
    num = sum((i - mx) * (j - my) for i, j in zip(x, y))
    dx = sum((i - mx) ** 2 for i in x)
    dy = sum((j - my) ** 2 for j in y)
    if dx <= 0 or dy <= 0:
        return None
    return max(-1.0, min(1.0, num / math.sqrt(dx * dy)))


def cluster_by_correlation(
    returns_by_code: Mapping[str, Sequence[float]],
    threshold: float = 0.7,
) -> dict[str, int]:
    """单链聚类：两两 ρ ≥ threshold 归同簇（传递闭包）。

    Args:
        returns_by_code: {code: 日收益序列}；没提供序列的代码不进入结果（调用方视为独立）。
        threshold: 聚簇阈值（默认 0.7）。

    Returns:
        {code: cluster_id}；cluster_id 从 0 起按代码排序后首次出现顺序稳定编号。
    """
    codes = sorted(str(c) for c in returns_by_code)
    parent = {c: c for c in codes}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    for i, a in enumerate(codes):
        ra = returns_by_code.get(a) or []
        for b in codes[i + 1 :]:
            r = pearson(ra, returns_by_code.get(b) or [])
            if r is not None and r >= threshold:
                union(a, b)

    root_to_id: dict[str, int] = {}
    out: dict[str, int] = {}
    for c in codes:
        r = find(c)
        if r not in root_to_id:
            root_to_id[r] = len(root_to_id)
        out[c] = root_to_id[r]
    return out


def weight_with_caps(
    weights: Mapping[str, float],
    clusters: Mapping[str, Any] | None = None,
    *,
    max_weight: float = 0.10,
    max_cluster_weight: float = 0.25,
    tol: float = 1e-9,
    max_iter: int = 100,
) -> dict[str, float]:
    """把目标权重迭代重塑到同时满足单票上限与单簇上限，总权重不变。

    只重塑权重，不代表开平仓（真实调仓仍是「不开新仓/不强制平仓」）。
    做法：超限部分按「还剩余量的比例」分给其他标的（水填充），循环直到不再变化。

    Args:
        weights: {code: 目标权重}（非负）。
        clusters: {code: cluster_id}；缺省时每只独立成簇，只有单票上限生效。
        max_weight: 单票上限（如 0.10）。
        max_cluster_weight: 单簇合计上限（如 0.25）。
        tol / max_iter: 收敛容差与迭代上限。

    Returns:
        {code: 调整后权重}，`sum` 与入参一致（容差内）。

    Raises:
        ValueError: 目标总权重超过容量（不可行），或迭代不收敛。
    """
    if not weights:
        return {}
    total = sum(max(0.0, float(v)) for v in weights.values())
    if total <= 0:
        return {str(c): 0.0 for c in weights}
    codes = [str(c) for c in weights]
    cl: dict[str, str] = {}
    for i, c in enumerate(codes):
        cid = (clusters or {}).get(c)
        cl[c] = f"c{cid}" if cid is not None else f"_solo_{i}"
    w = {str(c): max(0.0, float(weights[c])) for c in codes}

    # 各簇容量：min(簇上限, 簇内单票上限之和)；总容量不足直接判不可行
    members: dict[str, list[str]] = {}
    for c in codes:
        members.setdefault(cl[c], []).append(c)
    cluster_cap = {cid: min(max_cluster_weight, max_weight * len(ms)) for cid, ms in members.items()}
    capacity = sum(cluster_cap.values())
    if total > capacity + 1e-6:
        raise ValueError(f"权重约束不可行：目标总权重 {total:.2%} 超过容量 {capacity:.2%}")

    for _ in range(max_iter):
        prev = dict(w)
        # 1) 单票上限
        for c in codes:
            if w[c] > max_weight:
                w[c] = max_weight
        # 2) 单簇上限（簇内等比缩放）
        for cid, ms in members.items():
            s = sum(w[c] for c in ms)
            if s > max_cluster_weight + tol:
                k = max_cluster_weight / s
                for c in ms:
                    w[c] *= k
        # 3) 被削掉的额度按剩余空间比例分给还有余量的标的
        deficit = total - sum(w.values())
        if deficit > tol:
            room: dict[str, float] = {}
            for cid, ms in members.items():
                used = sum(w[c] for c in ms)
                left_cluster = max(0.0, cluster_cap[cid] - used)
                for c in ms:
                    room[c] = max(0.0, min(max_weight - w[c], left_cluster))
            total_room = sum(room.values())
            if total_room > tol:
                give = min(deficit, total_room)
                for c in codes:
                    if room[c] > 0:
                        w[c] += give * room[c] / total_room
        # 收敛判定：本轮相对起始的总变化（按两轮之和避免削了又补回时看不出收敛）
        delta = sum(abs(w[c] - prev[c]) for c in codes)
        if delta <= tol * max(1, len(codes)):
            break
    else:  # pragma: no cover - 理论上不会走到
        raise ValueError("权重约束迭代不收敛（max_iter 用尽）")

    # 再验一遍约束，绝不返回违反约束的结果
    for c in codes:
        if w[c] > max_weight + 1e-6:
            raise ValueError(f"权重约束不收敛：{c} 权重 {w[c]:.4f} 仍高于单票上限 {max_weight}")
    for cid, ms in members.items():
        s = sum(w[c] for c in ms)
        if s > max_cluster_weight + 1e-6:
            raise ValueError(f"权重约束不收敛：簇 {cid} 权重 {s:.4f} 仍高于上限 {max_cluster_weight}")
    if abs(sum(w.values()) - total) > 1e-4:
        raise ValueError(
            f"权重约束不收敛：总权重 {sum(w.values()):.4f} 与目标 {total:.4f} 不一致"
        )
    return w


def risk_summary(
    weights: Mapping[str, float],
    clusters: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """组合风险摘要：HHI、有效持仓数、最大单只/单簇权重。

    HHI = Σ w_i²（权重归一化到 1）；effective_n = 1 / HHI（等权 n 只时等于 n）。
    权重传入的是「占总资产」也可，函数内部会按合计归一化 —— 现金仓位不参与。
    """
    vals = {str(c): max(0.0, float(v)) for c, v in weights.items()}
    total = sum(vals.values())
    if total <= 0:
        return {"n": 0, "hhi": None, "effective_n": None, "top_weight": None, "max_cluster_weight": None}
    norm = {c: v / total for c, v in vals.items()}
    hhi = sum(v * v for v in norm.values())
    out: dict[str, Any] = {
        "n": len(norm),
        "hhi": hhi,
        "effective_n": (1.0 / hhi) if hhi > 0 else None,
        "top_weight": max(norm.values()),
        "max_cluster_weight": None,
    }
    if clusters:
        by: dict[Any, float] = {}
        for c, v in norm.items():
            cid = clusters.get(c)
            if cid is None:
                continue
            by[cid] = by.get(cid, 0.0) + v
        if by:
            out["max_cluster_weight"] = max(by.values())
    return out
