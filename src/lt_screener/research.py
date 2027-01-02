"""研究检验：四维得分的有效性、参数稳健性、跨期一致性与调仓相位敏感性。

六项检验都吃「多期截面 + 走完窗口的前向收益」：
1. **rank IC**：每日 score 与未来 H 日相对基准超额的 Spearman 相关；对均值做 t 检验
   （标准误按重叠模型的有效样本 `n_eff = n/V` 计算，探索集自动修正、预注册样本日 n_eff≈n），
   并按「同时检验的假设个数」做 Bonferroni 修正（4 个维度 + 综合分 × 2 个 horizon 等）；
2. **随机参数基线**：对四维权重做指数分布随机采样 N 组，看当前权重选出的组合是否显著优于随机；
3. **尾部超额**：每日 Top-N 组合相对「其余股票」的前向超额均值，带 n_eff 修正 t 检验、正天数占比；
   回答「排名头部有没有实际价值」，补上 IC（全截面线性相关）之外的一层；
4. **DSR / PBO（多重检验打折）**：DSR = 以「M 次试验的期望最大 Sharpe」为基准的 PSR；
   PBO 用 CSCV（16 块对称交叉验证）估计「训练最优配置在样本外跑输中位数」的概率。
   试过的权重方案越多，「最好那组」越可能只是运气；
5. **Kendall W**：跨年（期）排名一致性系数（带并列修正）；
6. **调仓相位敏感性**：把调仓起始日整体平移 0..period−1 个交易日，看超额是否只是相位的运气。

样本不足时**全部拒绝出数**（gate），只报告还差什么（需要多少个快照日 / 多少个走完窗口的样本）。
纯标准库、不联网；编解码与取数在 CLI 层，这里全部是纯函数便于单测。
"""

from __future__ import annotations

import math
import random
import statistics
from itertools import combinations
from typing import Any, Callable, Mapping, Sequence

from .sampling import effective_n

IC_DEFAULTS: dict[str, Any] = {
    "min_days": 10,          # 至少多少个快照日（截面天数）
    "min_names": 10,         # 单个截面至少多少只票
    "alpha": 0.05,
    "horizons": [20, 60],
}

EULER_GAMMA = 0.5772156649015329   # Euler–Mascheroni，期望最大 Sharpe 的经典修正
PBO_BLOCKS = 16                    # CSCV 时间块数（López de Prado 推荐 16，偶数）


class ResearchError(ValueError):
    """研究检验参数非法。"""


# ---------------------------------------------------------------------------
# 基础统计
# ---------------------------------------------------------------------------
def average_ranks(values: Sequence[float]) -> list[float]:
    """升序平均秩（1 起，并列取平均秩），与 scipy.stats.rankdata(method='average') 一致。"""
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    n = len(order)
    while i < n:
        j = i
        while j + 1 < n and values[order[j + 1]] == values[order[i]]:
            j += 1
        avg = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def spearman(a: Sequence[float], b: Sequence[float], min_n: int = 10) -> float | None:
    """Spearman 秩相关（含并列平均秩）；样本不足或方差为 0 返回 None。"""
    if len(a) != len(b):
        raise ResearchError("spearman: 两个序列长度不一致")
    if len(a) < min_n:
        return None
    ra, rb = average_ranks(a), average_ranks(b)
    n = len(ra)
    ma, mb = sum(ra) / n, sum(rb) / n
    num = sum((x - ma) * (y - mb) for x, y in zip(ra, rb))
    den = math.sqrt(sum((x - ma) ** 2 for x in ra) * sum((y - mb) ** 2 for y in rb))
    if den <= 0:
        return None
    return max(-1.0, min(1.0, num / den))


def _norm_sf(z: float) -> float:
    """标准正态上尾概率 P(Z > z)。"""
    return 0.5 * math.erfc(z / math.sqrt(2.0))


def _chi2_sf(x: float, df: int) -> float:
    """卡方上尾概率的 Wilson–Hilferty 近似（df ≥ 1；报告里注明是近似）。"""
    if df <= 0 or x <= 0:
        return 1.0
    k = float(df)
    z = ((x / k) ** (1.0 / 3.0) - (1.0 - 2.0 / (9.0 * k))) / math.sqrt(2.0 / (9.0 * k))
    return _norm_sf(z)


def _norm_cdf(z: float) -> float:
    """标准正态分布函数 Φ(z)。"""
    return 0.5 * math.erfc(-z / math.sqrt(2.0))


def _norm_ppf(p: float) -> float:
    """标准正态分位点 Φ⁻¹(p)：对 Φ 做二分（纯 stdlib，精度 ~1e-13）。"""
    if not 0.0 < p < 1.0:
        raise ResearchError("_norm_ppf: p 必须在 (0, 1) 内")
    lo, hi = -40.0, 40.0   # Φ(-40)≈7e-350（下溢为 0），Φ(40)≈1
    for _ in range(200):
        mid = 0.5 * (lo + hi)
        if _norm_cdf(mid) < p:
            lo = mid
        else:
            hi = mid
        if hi - lo < 1e-13:
            break
    return 0.5 * (lo + hi)


def _mean_test(values: Sequence[float], n_eff: float | None = None) -> dict[str, float]:
    """样本均值的 t 检验摘要（标准误按 n_eff 修正；退化情形返回 t=0, p=1）。

    Args:
        values: 逐期观测（如每日 Top-N 超额）。
        n_eff: 有效独立样本数；缺省 None = 名义个数 n，传入值夹在 [1, n]。

    Returns:
        {"n", "n_eff", "inflation", "mean", "sd", "t", "p", "t_naive", "p_naive"}。
    """
    n = len(values)
    ne = float(n) if n_eff is None else min(float(n), max(1.0, float(n_eff)))
    mean = sum(values) / n
    var = sum((x - mean) ** 2 for x in values) / max(1, n - 1)
    sd = math.sqrt(var)
    out: dict[str, float] = {
        "n": float(n), "n_eff": ne, "inflation": (n / ne) if ne > 0 else 1.0, "mean": mean, "sd": sd,
    }
    if n < 2 or sd <= 1e-12 * max(1.0, abs(mean)):
        out.update({"t": 0.0, "p": 1.0, "t_naive": 0.0, "p_naive": 1.0})
        return out
    t_naive = mean / (sd / math.sqrt(n))
    t = mean / (sd / math.sqrt(ne))
    out.update({
        "t": t, "p": 2.0 * _norm_sf(abs(t)),
        "t_naive": t_naive, "p_naive": 2.0 * _norm_sf(abs(t_naive)),
    })
    return out


# ---------------------------------------------------------------------------
# 1) rank IC + Bonferroni
# ---------------------------------------------------------------------------
def rank_ic(
    scores: Mapping[str, float],
    forward: Mapping[str, float],
    *,
    min_names: int = 10,
) -> tuple[float | None, int]:
    """单个截面的 rank IC：score 与前瞻收益的 Spearman 相关。

    Args:
        scores: {code: 分数}。
        forward: {code: 未来 H 日超额收益}。
        min_names: 对齐后少于这么多只返回 (None, n)。

    Returns:
        (ic 或 None, 参与计算的股票数)。
    """
    common = [c for c in scores if c in forward and scores[c] is not None and forward[c] is not None]
    if len(common) < int(min_names):
        return None, len(common)
    ic = spearman([float(scores[c]) for c in common], [float(forward[c]) for c in common], min_n=int(min_names))
    return ic, len(common)


def ic_series(
    panel: Mapping[str, Mapping[str, float]],
    forward: Mapping[str, Mapping[str, float]],
    *,
    min_names: int = 10,
) -> list[dict[str, Any]]:
    """逐日 rank IC 序列（只保留能算出来的截面）。"""
    out: list[dict[str, Any]] = []
    for d in sorted(panel):
        if d not in forward:
            continue
        ic, n = rank_ic(panel[d], forward[d], min_names=min_names)
        if ic is not None:
            out.append({"date": d, "ic": ic, "n": n})
    return out


def ic_summary(
    series: Sequence[Mapping[str, Any]],
    *,
    n_trials: int = 1,
    alpha: float = 0.05,
    min_days: int = 10,
    n_eff: float | None = None,
) -> dict[str, Any]:
    """对 IC 序列做均值检验 + Bonferroni 修正；标准误用**有效样本 n_eff**。

    重叠窗口下 n 个逐日 IC 并不独立：相隔 Δ 天的两个 h 日前向窗口相关系数近似
    ρ(Δ)=max(0, 1−Δ/h)，方差膨胀 V = 1 + (2/n)·Σ_{i<j} ρ_ij、n_eff = n/V（见
    sampling.effective_n）。t = mean / (sd / √n_eff)；n_eff 缺省时退化为 n（等价旧口径）。

    Args:
        series: ic_series() 的输出（每项含 date/ic/n）。
        n_trials: 这一批里一共检验了多少个假设（如 4 维 × 2 horizon + 综合 × 2 = 10）；
            Bonferroni 把显著性门槛收紧到 alpha / n_trials。
        alpha: 原始显著性水平。
        min_days: 截面天数门槛（按名义天数 n，不按 n_eff）；不足则 gate 拒绝。
        n_eff: 有效独立样本数（来自重叠模型）；缺省 None = 名义天数 n（不修正）。
            传入时会被夹在 [1, n] 内，不会超过名义天数。

    Returns:
        {"gate_ok", "refusal", "days"（名义 n）, "n_eff", "inflation"（V=n/n_eff）, "mean_ic",
         "sd_ic", "ir", "t", "p", "t_naive", "p_naive", "alpha", "alpha_bonferroni",
         "n_trials", "significant"}；t/p 为 n_eff 修正后的值，t_naive/p_naive 为用 n 的旧口径。
    """
    ics = [float(x["ic"]) for x in series if x.get("ic") is not None]
    days = len(ics)
    base: dict[str, Any] = {
        "gate_ok": False,
        "refusal": None,
        "days": days,
        "n_trials": int(n_trials),
        "alpha": float(alpha),
        "alpha_bonferroni": float(alpha) / max(1, int(n_trials)),
        "significant": False,
    }
    if days < int(min_days):
        base["refusal"] = f"截面天数 {days} < 门槛 {int(min_days)}（至少需要 {int(min_days) - days} 个更多交易日的快照）"
        return base
    if n_eff is None:
        ne = float(days)
    else:
        ne_in = float(n_eff)
        if not math.isfinite(ne_in) or ne_in <= 0:
            raise ResearchError("n_eff 必须是正有限数")
        ne = min(float(days), max(1.0, ne_in))
    mean = sum(ics) / days
    var = sum((x - mean) ** 2 for x in ics) / max(1, days - 1)
    sd = math.sqrt(var)
    aff = {"n_eff": round(ne, 2), "inflation": round(days / ne, 2)}
    # 浮点累加会让「完全相同的 IC」留下 1e-17 量级残差 → 按相对容差判方差为 0
    if sd <= 1e-12 * max(1.0, abs(mean)):
        base.update(
            {"gate_ok": True, "mean_ic": mean, "sd_ic": 0.0, "ir": 0.0, "t": 0.0, "p": 1.0,
             "t_naive": 0.0, "p_naive": 1.0, **aff}
        )
        return base
    t_naive = mean / (sd / math.sqrt(days))
    p_naive = 2.0 * _norm_sf(abs(t_naive))
    t = mean / (sd / math.sqrt(ne))
    p = 2.0 * _norm_sf(abs(t))
    base.update(
        {
            "gate_ok": True,
            "mean_ic": round(mean, 4),
            "sd_ic": round(sd, 4),
            "ir": round(mean / sd, 3),
            "t": round(t, 3),
            "p": round(p, 5),
            "t_naive": round(t_naive, 3),
            "p_naive": round(p_naive, 5),
            "positive_days": sum(1 for x in ics if x > 0),
            "significant": bool(p < float(alpha) / max(1, int(n_trials))),
            **aff,
        }
    )
    return base


# ---------------------------------------------------------------------------
# 2) 随机参数基线
# ---------------------------------------------------------------------------
def _weighted_top_mean(
    dims: Mapping[str, Mapping[str, float]],
    weights: Mapping[str, float],
    fwd: Mapping[str, float],
    top_n: int,
) -> float | None:
    """按权重给每只票算加权分，取前 top_n 的前瞻收益均值（缺失维度的票跳过）。"""
    scored: list[tuple[str, float]] = []
    for code, dv in dims.items():
        if code not in fwd or fwd[code] is None:
            continue
        num = 0.0
        den = 0.0
        ok = True
        for dname, w in weights.items():
            v = dv.get(dname)
            if v is None:
                ok = False
                break
            num += float(w) * float(v)
            den += float(w)
        if not ok or den <= 0:
            continue
        scored.append((code, num / den))
    if len(scored) < max(1, min(int(top_n), 5)):
        return None
    scored.sort(key=lambda x: (-x[1], x[0]))
    top = scored[: int(top_n)]
    return sum(float(fwd[c]) for c, _ in top) / len(top)


def trial_matrix(
    dims_by_date: Mapping[str, Mapping[str, Mapping[str, float]]],
    fwd_by_date: Mapping[str, Mapping[str, float]],
    current_weights: Mapping[str, float],
    *,
    top_n: int = 30,
    n_samples: int = 30,
    seed: int = 42,
    min_days: int = 5,
    min_dim_coverage: float = 0.5,
) -> dict[str, Any]:
    """构造「权重方案 × 逐期 Top-N 前向超额」的试验矩阵（只保留全部方案都有效的日期）。

    方案 0 是当前权重，其余 n_samples 组来自 Exp(1) 归一化的 Dirichlet(1,…,1) 随机权重。
    这份矩阵同时喂四个检验：随机基线（比较均值）、DSR（比较每期 Sharpe 与试验间方差）、
    PBO（CSCV 切块看训练最优在样本外是否掉队）、子区间/训练持有切分。

    维度可用性门槛（min_dim_coverage）：某维度在该样本「(日期, 有分股票)」格子中
    **非空占比 ≥ 门槛** 才可用；否则记入 dropped_dims 并从试验方案中剔除，权重在
    可用维度上重归一（与 engine.score_pool 综合分「可用维度重归一」同一口径）。
    只看 cov > 0 太弱：1 只票有值也算可用，而 _weighted_top_mean 要求每只票全部
    加权维度非空，薄覆盖维度会隐性缩池/丢日期。门槛默认 0.5，可用样本实测校准。

    Returns:
        {"gate_ok", "refusal", "days", "dates", "top_n", "trials",
         "dropped_dims", "dim_coverage", "effective_weights", "min_dim_coverage"}
        —— 所有返回路径键集一致；trials 的 series 与 dates 等长且全部非空。
    """
    dim_names = list(current_weights)
    total_cells = sum(len(m) for m in dims_by_date.values())
    cov: dict[str, int] = {d: 0 for d in dim_names}
    for m in dims_by_date.values():
        for dv in m.values():
            for dname in dim_names:
                if dv.get(dname) is not None:
                    cov[dname] += 1
    ratio = {d: (cov[d] / total_cells if total_cells else 0.0) for d in dim_names}
    usable = [d for d in dim_names if cov[d] > 0 and ratio[d] >= float(min_dim_coverage)]
    dropped = [d for d in dim_names if d not in usable]
    denom = sum(float(current_weights[d]) for d in usable) or 1.0
    effective_weights = {d: float(current_weights[d]) / denom for d in usable}
    dates_all = [d for d in sorted(dims_by_date) if d in fwd_by_date and dims_by_date[d]]
    base: dict[str, Any] = {
        "gate_ok": False, "refusal": None, "days": len(dates_all), "dates": [], "top_n": int(top_n), "trials": [],
        "dropped_dims": dropped,
        "dim_coverage": {d: round(ratio[d], 4) for d in dim_names},
        "effective_weights": effective_weights,
        "min_dim_coverage": float(min_dim_coverage),
    }
    if not usable:
        base["refusal"] = (
            f"所有维度在本样本均无覆盖（覆盖率门槛 {float(min_dim_coverage):.0%}），无法构造试验矩阵"
        )
        return base
    if len(dates_all) < int(min_days):
        base["refusal"] = (
            f"截面天数 {len(dates_all)} < 门槛 {int(min_days)}，随机基线需要至少 {int(min_days)} 个快照日"
        )
        return base

    rng = random.Random(int(seed))
    plans: list[tuple[str, dict[str, float]]] = [
        ("current", dict(effective_weights))
    ]
    for i in range(int(n_samples)):
        raw = {d: rng.expovariate(1.0) for d in usable}
        total = sum(raw.values()) or 1.0
        plans.append((f"random_{i:02d}", {d: raw[d] / total for d in usable}))

    series: list[list[float | None]] = []
    for _, w in plans:
        series.append([_weighted_top_mean(dims_by_date[d], w, fwd_by_date[d], top_n) for d in dates_all])
    keep = [i for i in range(len(dates_all)) if all(s[i] is not None for s in series)]
    if len(keep) < int(min_days):
        base["refusal"] = f"有效截面 {len(keep)} < 门槛 {int(min_days)}（有效票数不足的日期被跳过）"
        return base
    base.update({
        "gate_ok": True,
        "days": len(keep),
        "dates": [dates_all[i] for i in keep],
        "trials": [
            {"name": name, "weights": w, "series": [float(series[k][i]) for i in keep]}
            for k, (name, w) in enumerate(plans)
        ],
    })
    return base


def random_weight_baseline(
    dims_by_date: Mapping[str, Mapping[str, Mapping[str, float]]],
    fwd_by_date: Mapping[str, Mapping[str, float]],
    current_weights: Mapping[str, float],
    *,
    top_n: int = 30,
    n_samples: int = 30,
    seed: int = 42,
    min_days: int = 5,
    min_dim_coverage: float = 0.5,
) -> dict[str, Any]:
    """随机参数基线：当前四维权重选的组合，是否显著优于随机权重？

    随机权重来自 Exp(1)，归一化后即 Dirichlet(1,…,1) 均匀采样（含边界附近，不刻意避开）。
    比较口径：每期 top_n 等权组合的前瞻超额均值 → 跨期平均；p 值 = 基线中 ≥ 当前值的比例。
    低/零覆盖维度由 trial_matrix 的覆盖率门槛剔除并重归一，返回里带 dropped_dims /
    effective_weights / dim_coverage（与实际运行的试验矩阵同口径）。

    Args:
        dims_by_date: {日期: {code: {维度: 0-100 分}}}。
        fwd_by_date: {日期: {code: 未来超额收益}}。
        current_weights: 当前四维权重（如 quality=30, growth=25, valuation=30, shareholder=15）。
        top_n / n_samples / seed / min_days: 组合只数、随机组数、随机种子、最少期数门槛。
        min_dim_coverage: 维度可用覆盖率门槛（默认 0.5，见 trial_matrix）。

    Returns:
        {"gate_ok", "refusal", "days", "current", "baseline_mean", "baseline_median",
         "baseline_p90", "p_value", "n_samples", "dropped_dims", "effective_weights", "dim_coverage"}
    """
    tm = trial_matrix(
        dims_by_date, fwd_by_date, current_weights,
        top_n=top_n, n_samples=n_samples, seed=seed, min_days=min_days,
        min_dim_coverage=min_dim_coverage,
    )
    base: dict[str, Any] = {
        "gate_ok": False, "refusal": tm["refusal"], "days": tm["days"],
        "n_samples": int(n_samples), "top_n": int(top_n),
        "dropped_dims": list(tm.get("dropped_dims") or []),
        "effective_weights": dict(tm.get("effective_weights") or {}),
        "dim_coverage": dict(tm.get("dim_coverage") or {}),
    }
    if not tm["gate_ok"]:
        return base

    def _mean(xs: Sequence[float]) -> float:
        return sum(xs) / len(xs)

    cur = _mean(tm["trials"][0]["series"])
    samples = [_mean(t["series"]) for t in tm["trials"][1:]]
    if not samples:
        base["refusal"] = "随机权重没有产生有效组合"
        return base
    ns = sorted(samples)
    p_value = (sum(1 for x in ns if x >= cur) + 1) / (len(ns) + 1)
    base.update(
        {
            "gate_ok": True,
            "refusal": None,
            "current": round(cur, 5),
            "baseline_mean": round(sum(ns) / len(ns), 5),
            "baseline_median": round(ns[len(ns) // 2], 5),
            "baseline_p90": round(ns[min(len(ns) - 1, int(0.9 * len(ns)))], 5),
            "p_value": round(p_value, 4),
        }
    )
    return base


# ---------------------------------------------------------------------------
# 2b) 尾部超额：Top-N 组合 vs 其余股票
# ---------------------------------------------------------------------------
def tail_excess_series(
    scores_by_date: Mapping[str, Mapping[str, float]],
    fwd_by_date: Mapping[str, Mapping[str, float]],
    *,
    top_n: int = 30,
) -> list[dict[str, Any]]:
    """逐期 Top-N 组合与「其余股票」的前向超额均值（有效票数不足 top_n 的日期跳过）。"""
    n_top = int(top_n)
    out: list[dict[str, Any]] = []
    for d in sorted(scores_by_date):
        sc = scores_by_date[d]
        fw = fwd_by_date.get(d) or {}
        common = [c for c in sc if sc[c] is not None and c in fw and fw[c] is not None]
        if len(common) < n_top:
            continue
        common.sort(key=lambda c: (-float(sc[c]), c))
        top = common[:n_top]
        rest = common[n_top:]
        top_mean = sum(float(fw[c]) for c in top) / len(top)
        rest_mean = (sum(float(fw[c]) for c in rest) / len(rest)) if rest else None
        out.append(
            {
                "date": d,
                "top": top_mean,
                "rest": rest_mean,
                "spread": (top_mean - rest_mean) if rest_mean is not None else None,
                "n": len(common),
            }
        )
    return out


def tail_excess(
    scores_by_date: Mapping[str, Mapping[str, float]],
    fwd_by_date: Mapping[str, Mapping[str, float]],
    *,
    top_n: int = 30,
    horizon: int = 20,
    n_eff: float | None = None,
    min_days: int = 10,
    alpha: float = 0.05,
    n_trials: int = 1,
) -> dict[str, Any]:
    """尾部超额检验：综合分 Top-N 组合的前向超额是否显著为正、是否跑赢其余股票。

    读法与 IC 互补：IC 看全截面单调性，尾部超额只看真的会买入的头部；排名区分度低时
    可能出现「IC 不显著但 Top-N 显著」或相反。t 检验同样按重叠模型的有效样本 n_eff 修正。

    Args:
        scores_by_date: {日期: {code: 综合分}}。
        fwd_by_date: {日期: {code: 未来 H 日超额}}（须是走完窗口的样本，forward_excess 已剔除未走完的）。
        top_n: 组合只数。
        horizon: 前向窗口（只用于报告标注）。
        n_eff: 有效样本数；缺省按名义天数 n。
        min_days: 最少有效截面数，不足拒绝出数。
        alpha / n_trials: 显著性水平与同时检验数（门槛 alpha / n_trials）。

    Returns:
        {"gate_ok", "refusal", "horizon", "top_n", "days", "n_eff", "inflation",
         "top_mean", "top_sd", "rest_mean", "spread_mean", "t", "p", "t_naive", "p_naive",
         "spread_t", "spread_p", "positive_days", "positive_ratio", "best", "worst", "median",
         "significant", "series": [{"date", "top", "spread"}]}
    """
    series = tail_excess_series(scores_by_date, fwd_by_date, top_n=top_n)
    days = len(series)
    base: dict[str, Any] = {
        "gate_ok": False, "refusal": None, "horizon": int(horizon), "top_n": int(top_n),
        "days": days, "n_trials": int(n_trials),
        "alpha": float(alpha), "alpha_bonferroni": float(alpha) / max(1, int(n_trials)),
    }
    if days < int(min_days):
        base["refusal"] = (
            f"走完 {int(horizon)} 日前向窗口的截面 {days} 个 < 门槛 {int(min_days)}"
            f"（至少还需 {int(min_days) - days} 个）"
        )
        return base
    tops = [s["top"] for s in series]
    rest_vals = [s["rest"] for s in series if s["rest"] is not None]
    spreads = [s["spread"] for s in series if s["spread"] is not None]
    ts = _mean_test(tops, n_eff)
    sp = _mean_test(spreads, n_eff) if len(spreads) >= int(min_days) else None
    base.update(
        {
            "gate_ok": True,
            "n_eff": round(ts["n_eff"], 2),
            "inflation": round(ts["inflation"], 2),
            "top_mean": round(ts["mean"], 5),
            "top_sd": round(ts["sd"], 5),
            "rest_mean": round(sum(rest_vals) / len(rest_vals), 5) if rest_vals else None,
            "spread_mean": round(sp["mean"], 5) if sp else None,
            "t": round(ts["t"], 3),
            "p": round(ts["p"], 5),
            "t_naive": round(ts["t_naive"], 3),
            "p_naive": round(ts["p_naive"], 5),
            "spread_t": round(sp["t"], 3) if sp else None,
            "spread_p": round(sp["p"], 5) if sp else None,
            "positive_days": sum(1 for x in tops if x > 0),
            "positive_ratio": round(sum(1 for x in tops if x > 0) / days, 3),
            "best": round(max(tops), 5),
            "worst": round(min(tops), 5),
            "median": round(sorted(tops)[days // 2], 5),
            "significant": bool(ts["p"] < float(alpha) / max(1, int(n_trials))),
            "series": [
                {
                    "date": s["date"],
                    "top": round(s["top"], 5),
                    "spread": None if s["spread"] is None else round(s["spread"], 5),
                }
                for s in series
            ],
        }
    )
    return base


# ---------------------------------------------------------------------------
# 2c) 多重检验：DSR（Deflated Sharpe Ratio）与 PBO（CSCV）
# ---------------------------------------------------------------------------
def _series_stats(values: Sequence[float]) -> dict[str, float]:
    """收益序列的均值 / 样本标准差 / 每期 Sharpe / 偏度 / 超额峰度（三、四阶用总体矩）。"""
    n = len(values)
    if n < 2:
        return {"n": float(n), "mean": 0.0, "sd": 0.0, "sharpe": 0.0, "skew": 0.0, "kurt": 0.0}
    mean = sum(values) / n
    m2 = sum((x - mean) ** 2 for x in values) / n
    sd = math.sqrt(sum((x - mean) ** 2 for x in values) / (n - 1))
    if sd <= 0 or m2 <= 0:
        return {"n": float(n), "mean": mean, "sd": sd, "sharpe": 0.0, "skew": 0.0, "kurt": 0.0}
    skew = (sum((x - mean) ** 3 for x in values) / n) / (m2 ** 1.5)
    kurt = (sum((x - mean) ** 4 for x in values) / n) / (m2 ** 2) - 3.0
    return {"n": float(n), "mean": mean, "sd": sd, "sharpe": mean / sd, "skew": skew, "kurt": kurt}


def expected_max_sharpe(n_trials: int, sr_var: float) -> float:
    """M 次独立试验下「最大 Sharpe」的期望（Bailey & López de Prado 2014）。

    E[max SR] ≈ sqrt(Var(SR)) · ((1−γ)·Φ⁻¹(1−1/M) + γ·Φ⁻¹(1−1/(M·e)))，γ 为 Euler–Mascheroni。
    """
    m = int(n_trials)
    if m < 2 or sr_var <= 0:
        return 0.0
    z1 = _norm_ppf(1.0 - 1.0 / m)
    z2 = _norm_ppf(1.0 - 1.0 / (m * math.e))
    return math.sqrt(float(sr_var)) * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)


def deflated_sharpe(
    returns: Sequence[float],
    trial_sharpes: Sequence[float],
    *,
    n_obs: float | None = None,
    alpha: float = 0.05,
) -> dict[str, Any]:
    """DSR：把「本次试出来的 Sharpe」放到「M 次试验的期望最大 Sharpe」基准上重算 PSR。

    DSR = Φ( (SR − SR*)·√(n_obs−1) / √(1 − γ3·SR + (γ4−1)/4·SR²) )，
    其中 γ3 为偏度、γ4 为原始峰度（= 超额峰度 + 3），所以 (γ4−1)/4 = (超额峰度 + 2)/4。
    SR / SR* 均为「每期」口径（不年化，与序列频率一致）。n_obs 可传 n_eff 做重叠修正。

    Args:
        returns: 当前方案的逐期收益（如每日 Top-N 超额）。
        trial_sharpes: 全部试验（含当前）的每期 Sharpe 列表，用于估计 SR* 与试验间方差。
        n_obs: 观测数；缺省 len(returns)。可传 n_eff（会被夹在 [3, len(returns)]）。
        alpha: 判显著的显著性水平（DSR ≥ 1−alpha）。

    Returns:
        {"gate_ok", "refusal", "dsr", "sr", "sr0", "sr_var", "n_trials", "n_obs", "skew", "kurt",
         "threshold", "significant"}
    """
    base: dict[str, Any] = {
        "gate_ok": False, "refusal": None, "n_trials": len(trial_sharpes), "threshold": round(1.0 - float(alpha), 4),
    }
    n = len(returns)
    if n < 4:
        base["refusal"] = f"收益序列只有 {n} 期，DSR 至少需要 4 期"
        return base
    srs = [float(x) for x in trial_sharpes if x is not None and math.isfinite(float(x))]
    if len(srs) < 2:
        base["refusal"] = f"试验数 {len(srs)} < 2，无法估计期望最大 Sharpe（DSR 无定义）"
        return base
    ne = float(n) if n_obs is None else min(float(n), max(3.0, float(n_obs)))
    st = _series_stats(returns)
    sr = st["sharpe"]
    m = len(srs)
    sr_var = sum((x - sum(srs) / m) ** 2 for x in srs) / (m - 1)
    sr0 = expected_max_sharpe(m, sr_var)
    denom = 1.0 - st["skew"] * sr + (st["kurt"] + 2.0) / 4.0 * sr * sr
    if denom <= 0:
        base.update({
            "dsr": None, "sr": round(sr, 4), "sr0": round(sr0, 4), "sr_var": round(sr_var, 6),
            "n_obs": round(ne, 2), "skew": round(st["skew"], 3), "kurt": round(st["kurt"], 3),
            "significant": False,
            "refusal": "方差项 1 − γ3·SR + (γ4−1)/4·SR² ≤ 0（偏度/峰度极端），DSR 无定义",
        })
        return base
    z = (sr - sr0) * math.sqrt(ne - 1.0) / math.sqrt(denom)
    dsr = _norm_cdf(z)
    base.update(
        {
            "gate_ok": True,
            "dsr": round(dsr, 4),
            "sr": round(sr, 4),
            "sr0": round(sr0, 4),
            "sr_var": round(sr_var, 6),
            "n_obs": round(ne, 2),
            "skew": round(st["skew"], 3),
            "kurt": round(st["kurt"], 3),
            "significant": bool(dsr >= 1.0 - float(alpha)),
        }
    )
    return base


def pbo_cscv(
    matrix: Sequence[Sequence[float]],
    *,
    blocks: int = PBO_BLOCKS,
    max_combos: int = 20000,
    seed: int = 0,
) -> dict[str, Any]:
    """PBO（Probability of Backtest Overfitting）的 CSCV 实现。

    矩阵行 = 期，列 = 试验（配置）。把时间轴切成 S 个等长块，枚举全部 C(S, S/2) 种
    「一半块做训练 / 另一半做测试」的对称划分：
      - 训练集每期 Sharpe 最高的配置 j*；
      - 看 j* 在测试集的 Sharpe 排名 ω = rank/(N+1)（1 最好），logit λ = ln(ω/(1−ω))；
      - λ ≤ 0 表示训练赢家在样本外掉到中位数以下 → 记为过拟合。
    PBO = 过拟合划分占比。>0.5 说明「挑最好那组」这个动作本身就是在拟合噪声。
    绩效口径为每期 Sharpe（块内均值/样本标准差），用块级 sum/sumsq 拼出精确值，避免逐次遍历原始序列。

    Args:
        matrix: T×N 收益矩阵（行对齐同一组日期，列是各试验）。
        blocks: 时间块数 S（偶数，≥2）；默认 16。
        max_combos: 组合数上限，超过时用 seed 均匀抽样（C(16,8)=12870 < 默认上限，即全枚举）。
        seed: 抽样种子（仅当组合数超上限时生效）。

    Returns:
        {"gate_ok", "refusal", "blocks", "block_len", "periods", "n_trials", "n_combos",
         "pbo", "median_logit", "is_sharpe_best", "oos_sharpe_best", "overfit", "metric"}
    """
    t_len = len(matrix)
    n_trials = len(matrix[0]) if t_len else 0
    s = int(blocks)
    base: dict[str, Any] = {
        "gate_ok": False, "refusal": None, "blocks": s, "n_trials": n_trials,
        "metric": "per-period Sharpe", "overfit": False,
    }
    if s < 2 or s % 2 != 0:
        raise ResearchError("pbo_cscv: blocks 必须是 ≥2 的偶数")
    if n_trials < 2:
        base["refusal"] = f"试验数 {n_trials} < 2，PBO 无意义"
        return base
    if any(len(row) != n_trials for row in matrix):
        raise ResearchError("pbo_cscv: 收益矩阵每行列数必须一致")
    usable = (t_len // s) * s
    if usable < 2 * s:
        base["refusal"] = f"期数 {t_len} 不足：{s} 块每块至少 2 期需要 {2 * s} 期"
        return base
    block_len = usable // s
    # 只用前 usable 期，丢弃尾部余数，保证块等长
    rows = matrix[:usable]
    # 每块的 sum / sumsq：bs[b][j] / bq[b][j]
    bs = [[0.0] * n_trials for _ in range(s)]
    bq = [[0.0] * n_trials for _ in range(s)]
    for i, row in enumerate(rows):
        b = i // block_len
        for j, v in enumerate(row):
            x = float(v)
            bs[b][j] += x
            bq[b][j] += x * x
    tot_s = [sum(bs[b][j] for b in range(s)) for j in range(n_trials)]
    tot_q = [sum(bq[b][j] for b in range(s)) for j in range(n_trials)]
    half = s // 2
    total_combos = math.comb(s, half)
    combo_iter: Any = combinations(range(s), half)
    if total_combos > int(max_combos):
        rng = random.Random(int(seed))
        picked = sorted(rng.sample(range(total_combos), int(max_combos)))
        # 第 k 个组合的惰性取法：直接重放 combinations 太慢，这里按需生成到最大下标
        want = set(picked)
        got: list[tuple[int, ...]] = []
        for idx, c in enumerate(combinations(range(s), half)):
            if idx in want:
                got.append(c)
                if len(got) == len(want):
                    break
        combo_iter = iter(got)

    n_combos = 0
    overfit = 0
    logits: list[float] = []
    is_best_sum = 0.0
    oos_best_sum = 0.0
    n_is = half * block_len
    n_oos = s * block_len - n_is

    def _sharpe(s_sum: float, s_sq: float, n: int) -> float:
        if n < 2:
            return 0.0
        var = (s_sq - s_sum * s_sum / n) / (n - 1)
        if var <= 0:
            return 0.0
        return (s_sum / n) / math.sqrt(var)

    for combo in combo_iter:
        in_set = set(combo)
        is_sr: list[float] = []
        oos_sr: list[float] = []
        for j in range(n_trials):
            si = sum(bs[b][j] for b in combo)
            qi = sum(bq[b][j] for b in combo)
            is_sr.append(_sharpe(si, qi, n_is))
            oos_sr.append(_sharpe(tot_s[j] - si, tot_q[j] - qi, n_oos))
        best = max(range(n_trials), key=lambda j: is_sr[j])
        b_oos = oos_sr[best]
        less = sum(1 for v in oos_sr if v < b_oos)
        eq = sum(1 for v in oos_sr if v == b_oos)
        rank = 1.0 + less + 0.5 * eq       # 1 = 最差，N = 最好（并列取平均）
        omega = rank / (n_trials + 1.0)
        lam = math.log(omega / (1.0 - omega))
        logits.append(lam)
        if lam <= 0:
            overfit += 1
        is_best_sum += is_sr[best]
        oos_best_sum += b_oos
        n_combos += 1

    if n_combos == 0:
        base["refusal"] = "没有可枚举的划分"
        return base
    logits.sort()
    pbo = overfit / n_combos
    base.update(
        {
            "gate_ok": True,
            "refusal": None,
            "block_len": block_len,
            "periods": usable,
            "n_combos": n_combos,
            "pbo": round(pbo, 4),
            "median_logit": round(logits[len(logits) // 2], 3),
            "is_sharpe_best": round(is_best_sum / n_combos, 4),
            "oos_sharpe_best": round(oos_best_sum / n_combos, 4),
            "overfit": bool(pbo > 0.5),
        }
    )
    return base


# ---------------------------------------------------------------------------
# 2d) 子区间稳健性 + 训练/持有切分（B3，借 stock-picker 的方法论）
# ---------------------------------------------------------------------------
def subperiod_stability(
    tm: Mapping[str, Any],
    *,
    min_days_per: int = 8,
) -> dict[str, Any]:
    """子区间稳健性：把当前权重的逐期超额按**日历年**切开，看是否靠某一年撑起来。

    一份真正有效的信号应该在多数子区间都为正；只靠单年（或单段行情）的平均值
    是过拟合最常见的样子。数据源是 trial_matrix 的第 0 个试验（当前权重），
    与随机基线 / DSR / PBO 完全同一口径。

    Args:
        tm: trial_matrix 的返回（gate_ok 时 dates/trials 有效）。
        min_days_per: 每个年度至少多少期才参与统计（不足的年份只报 n，不报均值）。

    Returns:
        {"gate_ok", "refusal", "years", "min_days_per",
         "by_year": [{year, n, mean, sharpe, positive}], "best_year", "worst_year",
         "spread"}；spread = 最好年均值 − 最差年均值（跨度越大越像单段行情运气）。
    """
    base: dict[str, Any] = {
        "gate_ok": False,
        "refusal": None,
        "min_days_per": int(min_days_per),
        "years": 0,
        "by_year": [],
    }
    if not tm.get("gate_ok"):
        base["refusal"] = tm.get("refusal") or "试验矩阵不可用"
        return base
    dates: list[str] = list(tm["dates"])
    series: list[float] = list(tm["trials"][0]["series"])

    by_year: dict[str, list[float]] = {}
    for d, x in zip(dates, series):
        by_year.setdefault(str(d)[:4], []).append(float(x))
    rows: list[dict[str, Any]] = []
    for y in sorted(by_year):
        vals = by_year[y]
        st = _series_stats(vals)
        rows.append(
            {
                "year": y,
                "n": len(vals),
                "mean": round(st["mean"], 5),
                "sharpe": round(st["sharpe"], 3),
                "positive": sum(1 for x in vals if x > 0),
                "complete": len(vals) >= int(min_days_per),
            }
        )
    full = [r for r in rows if r["complete"]]
    base["years"] = len(rows)
    base["by_year"] = rows
    if len(rows) < 2:
        base["refusal"] = f"只覆盖 {len(rows)} 个年度，子区间稳健性至少需要 2 个年度"
        return base
    if len(full) < 2:
        base["refusal"] = (
            f"完整年度 {len(full)} < 2（每年度至少 {int(min_days_per)} 期）；"
            "其余年份只列样本量不报均值"
        )
        return base
    means = [r["mean"] for r in full]
    best = max(full, key=lambda r: r["mean"])
    worst = min(full, key=lambda r: r["mean"])
    neg = [r for r in full if r["mean"] <= 0]
    base.update(
        {
            "gate_ok": True,
            "best_year": best["year"],
            "worst_year": worst["year"],
            "spread": round(best["mean"] - worst["mean"], 5),
            "negative_years": len(neg),
        }
    )
    return base


def train_hold_split(
    tm: Mapping[str, Any],
    *,
    hold_ratio: float = 0.5,
    min_train: int = 6,
    min_hold: int = 6,
) -> dict[str, Any]:
    """训练/持有切分：前半段寻优（选均值最高的权重方案），后半段盲测同一方案。

    借 stock-picker 的「训练寻优 → 持有期盲测」设计：如果「样本内最好的方案」
    到样本外掉队明显（decay 比率低、甚至为负），说明试验矩阵里的好成绩主要是
    拟合了前半段的运气。当前权重（试验 0）也给出同口径的对照。

    Args:
        tm: trial_matrix 的返回。
        hold_ratio: 持有期占比（0.5 = 对半切）。
        min_train / min_hold: 训练/持有期各至少多少期，不足拒绝出数。

    Returns:
        {"gate_ok", "refusal", "n", "train_n", "hold_n", "split_date",
         "best_name", "best_train_mean", "best_hold_mean", "decay",
         "current_train_mean", "current_hold_mean", "current_decay",
         "current_rank_hold"}；decay = hold_mean / train_mean（train_mean ≤ 0 时为 None）。
    """
    base: dict[str, Any] = {
        "gate_ok": False,
        "refusal": None,
        "hold_ratio": float(hold_ratio),
        "n": 0,
        "train_n": 0,
        "hold_n": 0,
    }
    if not tm.get("gate_ok"):
        base["refusal"] = tm.get("refusal") or "试验矩阵不可用"
        return base
    dates: list[str] = list(tm["dates"])
    n = len(dates)
    base["n"] = n
    k = int(round(n * (1.0 - float(hold_ratio))))
    k = max(1, min(n - 1, k))
    train_n, hold_n = k, n - k
    base["train_n"], base["hold_n"], base["split_date"] = train_n, hold_n, dates[k] if k < n else None
    if train_n < int(min_train) or hold_n < int(min_hold):
        base["refusal"] = (
            f"训练 {train_n} / 持有 {hold_n} 期 < 门槛（各至少 {int(min_train)}/{int(min_hold)}）"
        )
        return base

    def _mean(xs: Sequence[float]) -> float:
        return sum(xs) / len(xs)

    trials = tm["trials"]
    cur = trials[0]["series"]
    train_cur, hold_cur = _mean(cur[:k]), _mean(cur[k:])
    best_i, best_train = 0, float("-inf")
    for i, t in enumerate(trials):
        m = _mean(t["series"][:k])
        if m > best_train:
            best_i, best_train = i, m
    bt = trials[best_i]["series"]
    best_hold = _mean(bt[k:])
    rank_hold = 1 + sum(
        1 for t in trials if _mean(t["series"][k:]) > _mean(cur[k:])
    )
    base.update(
        {
            "gate_ok": True,
            "n_trials": len(trials),
            "best_name": trials[best_i]["name"],
            "best_is_current": best_i == 0,
            "best_train_mean": round(best_train, 5),
            "best_hold_mean": round(best_hold, 5),
            "decay": None if best_train <= 0 else round(best_hold / best_train, 3),
            "current_train_mean": round(train_cur, 5),
            "current_hold_mean": round(hold_cur, 5),
            "current_decay": None if train_cur <= 0 else round(hold_cur / train_cur, 3),
            "current_rank_hold": rank_hold,
        }
    )
    return base



# ---------------------------------------------------------------------------
# 3) Kendall W 跨期排名一致性
# ---------------------------------------------------------------------------
def kendall_w(
    rankings: Sequence[Mapping[str, float]],
    *,
    min_years: int = 3,
    min_objects: int = 5,
) -> dict[str, Any]:
    """Kendall's W（一致性系数，带并列修正）用于检验跨年排名是否稳定。

    口径：每期是一份 {code: 名次(1 最好)}；取各期代码并集为对象，某期没排到的对象
    取「该期未排到位的平均名次」（不当作最好也不当作最差）。名次越小越好，全部一致时 W=1。

    Args:
        rankings: [第1期 {code: rank}, 第2期 {code: rank}, ...]。
        min_years: 至少几期；不足拒绝出数。
        min_objects: 对象并集至少几个；不足拒绝出数。

    Returns:
        {"gate_ok", "refusal", "m", "n", "W", "chi2", "df", "p_approx"}
    """
    m = len(rankings)
    union = sorted({str(c) for r in rankings for c in r})
    n = len(union)
    out: dict[str, Any] = {"gate_ok": False, "refusal": None, "m": m, "n": n}
    if m < int(min_years):
        out["refusal"] = f"只有 {m} 期排名，Kendall W 至少需要 {int(min_years)} 期"
        return out
    if n < int(min_objects):
        out["refusal"] = f"对象并集只有 {n} 个，至少需要 {int(min_objects)} 个"
        return out
    R = [0.0] * n
    tie_sum = 0.0
    for r in rankings:
        vals = sorted(float(v) for v in r.values())
        # 未出现对象的补偿名次：平均在中间（等于 (n+1)/2）
        miss_rank = (n + 1) / 2.0
        counts: dict[float, int] = {}
        for v in vals:
            counts[v] = counts.get(v, 0) + 1
        for cnt in counts.values():
            if cnt > 1:
                tie_sum += cnt ** 3 - cnt
        for i, code in enumerate(union):
            R[i] += float(r[code]) if code in r else miss_rank
    mean_r = sum(R) / n
    S = sum((x - mean_r) ** 2 for x in R)
    denom = m * m * (n ** 3 - n) - m * tie_sum
    if denom <= 0:
        out["refusal"] = "名次全部并列，无法计算 W"
        return out
    W = 12.0 * S / denom
    chi2 = m * (n - 1) * W
    df = n - 1
    out.update(
        {
            "gate_ok": True,
            "W": round(W, 4),
            "chi2": round(chi2, 3),
            "df": df,
            "p_approx": round(_chi2_sf(chi2, df), 5),
        }
    )
    return out


# ---------------------------------------------------------------------------
# 4) 调仓相位敏感性
# ---------------------------------------------------------------------------
def forward_excess(
    scores_by_date: Mapping[str, Mapping[str, Any]],
    bars_by_code: Mapping[str, Sequence[Mapping[str, Any]]],
    bench_bars: Sequence[Mapping[str, Any]],
    horizon: int,
) -> dict[str, dict[str, float]]:
    """逐快照日算「T+1 开盘买 → 再持有 horizon 个交易日开盘卖」的相对基准超额。

    为什么不用信号日收盘价做入场：快照（信号）是收盘后才生成的，按 d 日收盘成交就是
    账本里早先修掉的 same_close 乐观偏差；研究检验如果再犯一次，IC 会高估。
    这里统一用可执行口径：信号日 d 之后该股第一根 K 线（T+1）的开盘价入场，
    第 i+1+horizon 根开盘价出场；基准用相同两个日期的指数开盘价。

    Args:
        scores_by_date: {信号日: {code: 分数}}（分数值这里只用键）。
        bars_by_code: {code: [bar, ...]}，bar 含 date/open，升序（前复权）。
        bench_bars: 基准指数日线（含 date/open），升序。
        horizon: 持有交易日数（≥ 1）。

    Returns:
        {信号日: {code: 超额收益}}；缺 K 线 / 未走完窗口 / 同日无基准的样本不出现。
    """
    if int(horizon) < 1:
        raise ResearchError("forward_excess: horizon 必须 ≥ 1")
    h = int(horizon)
    bench_by_date = {str(b["date"]): b for b in bench_bars}
    idx = {c: {str(b["date"]): i for i, b in enumerate(bs)} for c, bs in bars_by_code.items()}

    def _open(bar: Mapping[str, Any]) -> float | None:
        try:
            v = float(bar.get("open") or 0.0)
        except (TypeError, ValueError):
            return None
        return v if v > 0 else None

    out: dict[str, dict[str, float]] = {}
    for d in sorted(scores_by_date):
        row: dict[str, float] = {}
        for c in scores_by_date[d]:
            bs = bars_by_code.get(c)
            i = idx.get(c, {}).get(str(d))
            if not bs or i is None:
                continue
            j0, j1 = i + 1, i + 1 + h
            if j1 >= len(bs):
                continue
            b0, b1 = bs[j0], bs[j1]
            o0, o1 = _open(b0), _open(b1)
            if o0 is None or o1 is None:
                continue
            i0, i1 = bench_by_date.get(str(b0["date"])), bench_by_date.get(str(b1["date"]))
            if i0 is None or i1 is None:
                continue
            bo0, bo1 = _open(i0), _open(i1)
            if bo0 is None or bo1 is None:
                continue
            row[c] = (o1 / o0 - 1.0) - (bo1 / bo0 - 1.0)
        out[d] = row
    return out


def _replay_positive(v: Any) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x > 0 else None


def replay_performance(
    bars_by_code: Mapping[str, Sequence[Mapping[str, Any]]],
    bench_bars: Sequence[Mapping[str, Any]],
    codes: Sequence[str],
    as_of: str,
    until: str,
) -> dict[str, Any]:
    """单期买入持有回放：as_of 收盘出信号，T+1 开盘等权买入，until 收盘卖出。

    与 ``forward_excess`` 同一可执行口径（信号日之后第一根 K 线的开盘价入场），
    只是持有到固定截止日 ``until`` 而不是固定交易日数——用于「某天筛选出的高分股
    到某天表现如何」的示例/回归核对。

    规则：
    - 个股入场 = as_of 之后第一根 bar 的 open；出场 = until 及之前最后一根 bar 的 close；
    - 基准入场/出场同法（as_of 后第一根 bench open → until 前最后一根 bench close）；
    - 提前停止交易（退市/长期停牌）的标的按最后一根可得 bar 的 close 计，标 ``truncated``；
    - 区间内不足 2 根 bar（或价格非正）的代码进 ``missing``，不计入均值；
    - 等权平均、不做再平衡、不含费用/滑点/税费。

    Returns:
        dict: as_of/until/entry_date/exit_date/bench_entry_open/bench_exit_close/
        bench_return/n/missing/n_truncated/mean_return/median_return/excess/
        win_rate/per_code（{code: {entry_date, exit_date, entry_open, exit_close,
        return, excess, truncated}}）。无有效标的时均值/中位数/超额/胜率为 None。
    """
    as_of_s, until_s = str(as_of), str(until)
    if not as_of_s or not until_s:
        raise ResearchError("replay_performance: as_of / until 不能为空")
    if until_s <= as_of_s:
        raise ResearchError(f"replay_performance: until({until_s}) 必须晚于 as_of({as_of_s})")

    def _window(seq: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
        picked = [b for b in seq if as_of_s < str(b.get("date")) <= until_s]
        return sorted(picked, key=lambda b: str(b["date"]))

    bench = _window(bench_bars)
    if len(bench) < 2:
        raise ResearchError(
            f"replay_performance: 基准在 ({as_of_s}, {until_s}] 只有 {len(bench)} 个交易日，不足 2 个"
        )
    b_entry, b_exit = bench[0], bench[-1]
    bo, bc = _replay_positive(b_entry.get("open")), _replay_positive(b_exit.get("close"))
    if bo is None or bc is None:
        raise ResearchError("replay_performance: 基准入场开盘价或出场收盘价缺失/非正")
    bench_ret = bc / bo - 1.0
    exit_date = str(b_exit["date"])

    per_code: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for raw in codes:
        c = str(raw)
        if c in per_code or c in missing:
            continue
        bs = _window(bars_by_code.get(c) or [])
        if len(bs) < 2:
            missing.append(c)
            continue
        e, x = bs[0], bs[-1]
        o, cl = _replay_positive(e.get("open")), _replay_positive(x.get("close"))
        if o is None or cl is None:
            missing.append(c)
            continue
        ret = cl / o - 1.0
        per_code[c] = {
            "entry_date": str(e["date"]),
            "exit_date": str(x["date"]),
            "entry_open": o,
            "exit_close": cl,
            "return": ret,
            "excess": ret - bench_ret,
            "truncated": str(x["date"]) != exit_date,
        }

    rets = [v["return"] for v in per_code.values()]
    n = len(rets)
    out: dict[str, Any] = {
        "as_of": as_of_s,
        "until": until_s,
        "entry_date": str(b_entry["date"]),
        "exit_date": exit_date,
        "bench_entry_open": bo,
        "bench_exit_close": bc,
        "bench_return": bench_ret,
        "n": n,
        "missing": missing,
        "n_truncated": sum(1 for v in per_code.values() if v["truncated"]),
    }
    if n:
        mean = sum(rets) / n
        out.update(
            {
                "mean_return": mean,
                "median_return": float(statistics.median(rets)),
                "excess": mean - bench_ret,
                "win_rate": sum(1 for r in rets if r > bench_ret) / n,
                "per_code": per_code,
            }
        )
    else:
        out.update(
            {"mean_return": None, "median_return": None, "excess": None, "win_rate": None, "per_code": {}}
        )
    return out


def phase_sensitivity(
    dates: Sequence[str],
    period: int,
    score_fn: Callable[[str], float | None],
    *,
    min_periods: int = 4,
) -> dict[str, Any]:
    """调仓相位敏感性：把每周/每期调仓的起始点平移 0..period−1 个交易日，看结果是否只靠相位。

    Args:
        dates: 有序的「可选调仓日」列表（交易日快照日）。
        period: 调仓间隔（如每 5 个交易日一调）。
        score_fn: 给定调仓日返回该期表现（如 top30 相对基准超额）；拿不到返回 None。
        min_periods: 每个相位至少要有几个完整周期，否则拒绝出数。

    Returns:
        {"gate_ok", "refusal", "period", "phases": [{"phase","n","mean","positive"}],
         "best_phase", "worst_phase", "spread", "positive_phases"}
    """
    if period <= 0:
        raise ResearchError("period 必须 > 0")
    ordered = sorted(str(d) for d in dates)
    out: dict[str, Any] = {"gate_ok": False, "refusal": None, "period": int(period), "phases": []}
    if len(ordered) < int(period) * int(min_periods):
        out["refusal"] = (
            f"交易日 {len(ordered)} 个，不足 {int(period)} 相位 × {int(min_periods)} 周期 = "
            f"{int(period) * int(min_periods)} 个"
        )
        return out
    phases: list[dict[str, Any]] = []
    for p in range(int(period)):
        vals: list[float] = []
        for d in ordered[p::int(period)]:
            v = score_fn(d)
            if v is not None:
                vals.append(float(v))
        if len(vals) < int(min_periods):
            out["refusal"] = f"相位 {p} 只有 {len(vals)} 个有效周期 < 门槛 {int(min_periods)}"
            return out
        mean = sum(vals) / len(vals)
        phases.append(
            {"phase": p, "n": len(vals), "mean": round(mean, 5), "positive": sum(1 for x in vals if x > 0)}
        )
    means = [x["mean"] for x in phases]
    best = max(range(len(phases)), key=lambda i: means[i])
    worst = min(range(len(phases)), key=lambda i: means[i])
    out.update(
        {
            "gate_ok": True,
            "phases": phases,
            "best_phase": phases[best]["phase"],
            "worst_phase": phases[worst]["phase"],
            "spread": round(means[best] - means[worst], 5),
            "positive_phases": sum(1 for x in means if x > 0),
        }
    )
    return out


# ---------------------------------------------------------------------------
# 汇总：四项检验一起跑（纯函数，CLI 只负责取数）
# ---------------------------------------------------------------------------
def evaluate_all(
    scores_by_date: Mapping[str, Mapping[str, float]],
    dims_by_date: Mapping[str, Mapping[str, Mapping[str, float]]],
    fwd_by_horizon: Mapping[int, Mapping[str, Mapping[str, float]]],
    *,
    horizons: Sequence[int] = (20, 60),
    current_weights: Mapping[str, float],
    labels: Mapping[str, str] | None = None,
    top_n: int = 30,
    n_samples: int = 30,
    seed: int = 42,
    alpha: float = 0.05,
    min_days: int = 10,
    min_names: int = 10,
    min_years: int = 3,
    period: int = 5,
    holding: int = 20,
    min_periods: int = 4,
    dates_by_horizon: Mapping[int, Sequence[str]] | None = None,
    trade_index: Mapping[str, int] | None = None,
    min_dim_coverage: float = 0.5,
) -> dict[str, Any]:
    """一次算完六项检验；任意一项样本不足时该项 gate 拒绝（不拖累其它项）。

    Args:
        dates_by_horizon: 可选的逐 horizon 抽样日期集合（来自 sampling 方案的 S20/S60）。
            给出时 IC 只用对应 horizon 的样本日（非重叠样本），其余日期即使有快照也不进 IC 面板。
        trade_index: 可选 {日期: 交易日序号}（真实交易日历，含节假日）；IC 的 t 检验按重叠模型
            `n_eff = n / V` 修正时用它算 Δ。给出且覆盖序列日期时用真实日历；缺省或缺失时
            退化为「序列内相邻日为相邻交易日」的保守近似（只会上调重叠、不会低估）。

    Args:
        scores_by_date: {日期: {code: 综合分}}。
        dims_by_date: {日期: {code: {维度: 0-100 分}}}。
        fwd_by_horizon: {H: {日期: {code: 未来 H 日相对基准超额}}}；需要覆盖 horizons 与 holding。
        horizons: IC 用的前向窗口。
        current_weights: 当前四维权重（随机基线比较对象）。
        labels: {维度key: 中文名}；缺省用原 key。
        top_n / n_samples / seed / alpha / min_days / min_names / min_years / period / holding / min_periods:
            各检验的参数（见对应函数）。
        min_dim_coverage: 试验矩阵的维度可用覆盖率门槛（默认 0.5，见 trial_matrix）。

    Returns:
        可直接交给 render_research_report 的 payload；除原有 ic / random_weights / kendall_w / phase
        外，新增 tail_excess（尾部超额，用第一个 horizon）、dsr 与 pbo（多重检验，同 horizon）、
        weights（当前权重 / 生效权重 / 被剔除的低零覆盖维度 / 各维度覆盖率）。
    """
    lab = dict(labels or {})
    dates = sorted(scores_by_date)
    names = sorted(len(v) for v in scores_by_date.values()) or [0]
    inv = {
        "days": len(dates),
        "first": dates[0] if dates else None,
        "last": dates[-1] if dates else None,
        "median_names": names[len(names) // 2],
        "min_days": int(min_days),
        "need_days": max(0, int(min_days) - len(dates)),
    }
    dim_names = list(current_weights)
    h_list = [int(h) for h in horizons]
    n_trials = (len(dim_names) + 1) * len(h_list)
    idx_map = {str(k): int(v) for k, v in trade_index.items()} if trade_index else {}

    def _eff_n(ds: Sequence[str], h: int) -> float:
        """日期序列的有效样本数：有真实交易日历用真实间隔，否则按序列内相邻日近似。"""
        if len(ds) < 2:
            return float(len(ds))
        idx = idx_map if (idx_map and all(d in idx_map for d in ds)) else {d: i for i, d in enumerate(sorted(ds))}
        return float(effective_n(list(ds), int(h), idx)["n_eff"])

    def _effective_n_for(ser: Sequence[Mapping[str, Any]], h: int) -> float:
        """IC 序列日期的有效样本数（委托 _eff_n）。"""
        return _eff_n([str(x["date"]) for x in ser], h)

    # 1) rank IC
    allowed: dict[int, set[str]] = {}
    for hh, ds in (dates_by_horizon or {}).items():
        allowed[int(hh)] = {str(x) for x in ds}
    ic_rows: list[dict[str, Any]] = []
    any_gate = False
    ic_refusal: str | None = None
    for h in h_list:
        fwd_all = fwd_by_horizon.get(h) or {}
        keep = allowed.get(h)
        # 逐 horizon 抽样：只保留该 horizon 的样本日（非重叠），其余快照日不进 IC 面板
        fwd = ({d: v for d, v in fwd_all.items() if d in keep} if keep is not None else fwd_all)
        panels: list[tuple[str, Mapping[str, Mapping[str, float]]]] = [("综合", scores_by_date)]
        for dn in dim_names:
            panels.append(
                (
                    lab.get(dn, dn),
                    {d: {c: float(dv.get(dn)) for c, dv in m.items() if dv.get(dn) is not None} for d, m in dims_by_date.items()},
                )
            )
        for label, panel in panels:
            ser = ic_series(panel, fwd, min_names=min_names)
            ne = _effective_n_for(ser, int(h))
            summ = ic_summary(ser, n_trials=n_trials, alpha=alpha, min_days=min_days, n_eff=ne)
            row = {"label": label, "horizon": int(h), **summ}
            ic_rows.append(row)
            if summ.get("gate_ok"):
                any_gate = True
            elif ic_refusal is None:
                ic_refusal = summ.get("refusal")
    ic = {
        "rows": ic_rows,
        "n_trials": n_trials,
        "alpha_bonferroni": alpha / max(1, n_trials),
        "refusal": None if any_gate else (ic_refusal or "样本不足"),
        # 探索集 = 全部合格快照日（窗口重叠，需按 n_eff 修正）；预注册样本日 = S20/S60（非重叠，n_eff≈n）
        "sample_kind": "scheduled" if dates_by_horizon is not None else "exploration",
    }

    # 2) 随机参数基线（用第一个 horizon）
    h0 = h_list[0] if h_list else 20
    rw = random_weight_baseline(
        dims_by_date,
        fwd_by_horizon.get(h0) or {},
        current_weights,
        top_n=top_n,
        n_samples=n_samples,
        seed=seed,
        min_days=int(min_days),
        min_dim_coverage=float(min_dim_coverage),
    )
    rw["horizon"] = h0

    # 2b) 尾部超额 + 2c) 多重检验（DSR / PBO）：共用同一份「权重 × 逐期 Top-N 超额」试验矩阵
    fwd0 = fwd_by_horizon.get(h0) or {}
    tail_dates = [s["date"] for s in tail_excess_series(scores_by_date, fwd0, top_n=top_n)]
    te = tail_excess(
        scores_by_date,
        fwd0,
        top_n=top_n,
        horizon=h0,
        n_eff=_eff_n(tail_dates, h0) if tail_dates else None,
        min_days=int(min_days),
        alpha=float(alpha),
        n_trials=n_trials,
    )
    te["label"] = "综合分"
    tm = trial_matrix(
        dims_by_date, fwd0, current_weights,
        top_n=top_n, n_samples=n_samples, seed=seed, min_days=int(min_days),
        min_dim_coverage=float(min_dim_coverage),
    )
    # 维度剔除/生效权重的唯一来源是试验矩阵 tm：同步到随机基线结果与 payload，
    # 供报告各小节披露（DSR/PBO/子区间/训练持有切分都跑在同一个 tm 上）。
    dropped_dims = list(tm.get("dropped_dims") or [])
    effective_weights = dict(tm.get("effective_weights") or {})
    dim_coverage = dict(tm.get("dim_coverage") or {})
    rw["dropped_dims"] = dropped_dims
    rw["effective_weights"] = effective_weights
    rw["dim_coverage"] = dim_coverage
    weights_info = {
        "current": {str(d): float(w) for d, w in current_weights.items()},
        "effective_weights": effective_weights,
        "dropped_dims": dropped_dims,
        "dim_coverage": dim_coverage,
        "min_dim_coverage": float(min_dim_coverage),
    }
    if tm["gate_ok"]:
        day_list = tm["dates"]
        ne0 = _eff_n(day_list, h0)
        trial_srs = [_series_stats(t["series"])["sharpe"] for t in tm["trials"]]
        dsr = deflated_sharpe(tm["trials"][0]["series"], trial_srs, n_obs=ne0, alpha=float(alpha))
        mat = [[t["series"][i] for t in tm["trials"]] for i in range(len(day_list))]
        pbo = pbo_cscv(mat, blocks=PBO_BLOCKS)
        sub = subperiod_stability(tm)
        th = train_hold_split(tm)
    else:
        dsr = {"gate_ok": False, "refusal": tm.get("refusal") or "试验矩阵不可用"}
        pbo = {"gate_ok": False, "refusal": tm.get("refusal") or "试验矩阵不可用"}
        sub = {"gate_ok": False, "refusal": tm.get("refusal") or "试验矩阵不可用"}
        th = {"gate_ok": False, "refusal": tm.get("refusal") or "试验矩阵不可用"}
    dsr["horizon"] = h0
    pbo["horizon"] = h0
    sub["horizon"] = h0
    th["horizon"] = h0

    # 3) Kendall W：每年取该年最后一个快照的排名
    last_by_year: dict[str, str] = {}
    for d in dates:
        last_by_year[d[:4]] = d
    rankings: list[dict[str, float]] = []
    for y in sorted(last_by_year):
        d = last_by_year[y]
        ordered = sorted(
            (c for c, s in scores_by_date[d].items() if s is not None), key=lambda c: (-float(scores_by_date[d][c]), c)
        )
        rankings.append({c: float(i + 1) for i, c in enumerate(ordered)})
    kw = kendall_w(rankings, min_years=min_years)

    # 4) 调仓相位敏感性（用 holding 窗口的 top_n 组合超额）
    fwd_hold = fwd_by_horizon.get(int(holding)) or {}

    def _phase_score(d: str) -> float | None:
        sc = scores_by_date.get(d) or {}
        fw = fwd_hold.get(d) or {}
        common = [c for c in sc if c in fw and fw[c] is not None]
        if len(common) < max(5, min(top_n, 10)):
            return None
        common.sort(key=lambda c: (-float(sc[c]), c))
        top = common[: int(top_n)]
        return sum(float(fw[c]) for c in top) / len(top)

    ph = phase_sensitivity(dates, period, _phase_score, min_periods=min_periods)

    return {
        "inventory": inv,
        "labels": lab,
        "ic": ic,
        "random_weights": rw,
        "tail_excess": te,
        "dsr": dsr,
        "pbo": pbo,
        "subperiod": sub,
        "train_hold": th,
        "kendall_w": kw,
        "phase": ph,
        "weights": weights_info,
    }


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------
def _pct(x: float | None) -> str:
    return "—" if x is None else f"{x * 100:+.2f}%"


def render_research_report(payload: Mapping[str, Any]) -> str:
    """渲染研究检验 Markdown 报告（含 gate 拒绝与数据盘点）。"""
    lines: list[str] = []
    a = lines.append
    inv = payload.get("inventory") or {}
    lab = dict(payload.get("labels") or {})
    wts = payload.get("weights") or {}
    w_dropped = list(wts.get("dropped_dims") or [])
    w_eff = dict(wts.get("effective_weights") or {})
    w_cur = dict(wts.get("current") or w_eff)
    w_cov = dict(wts.get("dim_coverage") or {})

    def _weights_note() -> str | None:
        """被剔除的低/零覆盖维度 + 生效权重注记（没有剔除时返回 None，不打扰阅读）。"""
        if not w_dropped or not w_eff:
            return None
        drop_txt = "、".join(
            f"{lab.get(d, d)}（覆盖率 {float(w_cov.get(d, 0.0)) * 100:.1f}%）" for d in w_dropped
        )
        eff_txt = " / ".join(f"{lab.get(d, d)} {float(w):.3f}" for d, w in w_eff.items())
        cur_txt = ", ".join(f"{lab.get(d, d)} {float(w):.0f}" for d, w in w_cur.items()) or "—"
        return (
            f"> 权重口径：{drop_txt} 在该样本低/零覆盖（门槛 {float(wts.get('min_dim_coverage', 0.5)):.0%}），"
            f"已从试验矩阵剔除；下方检验实际在 {len(w_eff)} 维上运行，生效权重 {eff_txt}"
            f"（原权重 {cur_txt} 在可用维度上重归一，与 engine.score_pool 同口径）。"
        )

    a(f"# 研究检验报告 · {payload.get('as_of', '')}")
    a("")
    a(f"生成时间：{payload.get('generated_at', '')}")
    a("")
    a("## 零、样本盘点")
    a("")
    a("| 项 | 值 |")
    a("| --- | ---: |")
    a(f"| 快照日数 | {inv.get('days', 0)} |")
    a(f"| 最早 / 最新快照 | {inv.get('first') or '—'} / {inv.get('last') or '—'} |")
    a(f"| 单日候选中位数 | {inv.get('median_names', 0)} |")
    a(f"| 门槛（截面天数） | {inv.get('min_days', 0)} |")
    a(f"| 还需交易日 | {inv.get('need_days', 0)} |")
    a("")
    smp = payload.get("sample") or {}
    if smp:
        hits = smp.get("hits") or {}
        planned = smp.get("planned") or {}
        parts = "、".join(
            (f"S{k} {v}/{planned.get(k, 0)}" if planned.get(k) else f"S{k} {v}")
            for k, v in sorted(hits.items(), key=lambda kv: int(kv[0]))
        )
        a(f"- 抽样方案：锚定 {smp.get('anchor')} · 网格 {smp.get('grid')} 交易日 · seed {smp.get('seed')}；"
          f"已落库命中（{parts}）；IC 逐 horizon 只用各自样本日（非重叠）")
        a("")

    ic = payload.get("ic") or {}
    a("## 一、四维得分有效性（rank IC + Bonferroni）")
    a("")
    if not ic.get("rows"):
        a(f"> ⛔ 拒绝出数：{ic.get('refusal') or '样本不足'}")
    else:
        a(f"> 检验假设数 m={ic.get('n_trials')}，显著性门槛 alpha/m = {ic.get('alpha_bonferroni', 0):.4f}")
        kind = ic.get("sample_kind")
        if kind == "exploration":
            a("> 样本口径：**探索集**（全部合格快照日，前向窗口重叠）—— t 检验已按有效样本 `n_eff` 修正，"
              "探索集不进判决，只作监控。")
        elif kind == "scheduled":
            a("> 样本口径：**预注册样本日**（S20/S60 非重叠抽样）—— 同样按 `n_eff` 计算，非重叠时 n_eff≈n。")
        a("")
        a("| 维度 | horizon | 天数 n | n_eff | V | 均值 IC | IR | t | p | 过 Bonferroni |")
        a("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |")
        for r in ic["rows"]:
            if r.get("gate_ok"):
                a(f"| {r['label']} | {r['horizon']}日 | {r['days']} | {r.get('n_eff', r['days']):.2f} | "
                  f"{r.get('inflation', 1.0):.2f} | {r['mean_ic']:+.4f} | {r['ir']:+.3f} | "
                  f"{r['t']:+.2f} | {r['p']:.4f} | {'是' if r.get('significant') else '否'} |")
            else:
                a(f"| {r['label']} | {r['horizon']}日 | {r.get('days', 0)} | — | — | — | — | — | — | ⛔ {r.get('refusal')} |")
        okr = [r for r in ic["rows"] if r.get("gate_ok")]
        worst = max(okr, key=lambda r: float(r.get("inflation") or 1.0), default=None)
        if worst is not None and float(worst.get("inflation") or 1.0) > 1.005:
            a("")
            a(f"> 重叠修正（方差膨胀 V = n/n_eff，V>1 表示窗口重叠）：最大 V = {worst['inflation']:.2f}"
              f"（{worst['label']} @{worst['horizon']}日）—— t 从 {worst.get('t_naive', worst['t']):+.2f}"
              f"（p {worst.get('p_naive', worst['p']):.4f}）修正为 {worst['t']:+.2f}（p {worst['p']:.4f}）。")
    a("")

    rw = payload.get("random_weights") or {}
    n_used_dims = len(w_eff) if w_eff else len(w_cur)
    a(f"## 二、随机参数基线（{n_used_dims} 维权重随机采样）")
    a("")
    note = _weights_note()
    if note:
        a(note)
        a("")
    if not rw.get("gate_ok"):
        a(f"> ⛔ 拒绝出数：{rw.get('refusal') or '样本不足'}")
    else:
        a(f"- 当前权重选出的 top{rw['top_n']} 组合：平均超额 **{_pct(rw['current'])}**")
        a(f"- {rw['n_samples']} 组随机权重：均值 {_pct(rw['baseline_mean'])} · 中位 {_pct(rw['baseline_median'])} · 90 分位 {_pct(rw['baseline_p90'])}")
        a(f"- p 值（基线 ≥ 当前的比例）≈ {rw['p_value']}")
        a(f"- 判断：{'当前权重**未**显著优于随机权重（p ≥ 0.05）' if rw['p_value'] >= 0.05 else '当前权重优于随机权重（p < 0.05），但需结合样本期与多重检验解读'}")
    a("")

    te = payload.get("tail_excess") or {}
    a("## 三、尾部超额（Top-N 组合 vs 其余股票）")
    a("")
    if not te.get("gate_ok"):
        a(f"> ⛔ 拒绝出数：{te.get('refusal') or '样本不足'}")
    else:
        a(f"- 口径：{te.get('label', '综合分')} Top{te['top_n']} 等权，{te['horizon']} 日前向超额"
          f"（T+1 开盘入场，走完窗口才计入）；有效截面 {te['days']} 个，n_eff {te.get('n_eff', te['days'])}"
          f"（V {te.get('inflation', 1.0)}）；显著性门槛 alpha/m = {te.get('alpha_bonferroni', 0.05 / max(1, te.get('n_trials', 1))):.4f}")
        a(f"- Top-N 平均超额 **{_pct(te['top_mean'])}**（逐期标准差 {_pct(te.get('top_sd'))}）"
          + (f" · 其余股票 {_pct(te['rest_mean'])} · 头部−其余 {_pct(te['spread_mean'])}" if te.get("rest_mean") is not None else ""))
        a(f"- t = {te['t']:+.2f}（p = {te['p']:.4f}）；未修正 t_naive = {te.get('t_naive', te['t']):+.2f}"
          f"（p = {te.get('p_naive', te['p']):.4f}）" +
          (f"；spread t = {te['spread_t']:+.2f}（p = {te['spread_p']:.4f}）" if te.get("spread_t") is not None else ""))
        a(f"- 正超额天数 {te['positive_days']}/{te['days']}（{te['positive_ratio']:.1%}）；最好 {_pct(te['best'])}"
          f" · 中位 {_pct(te['median'])} · 最差 {_pct(te['worst'])}")
        a(f"- 判断：{'头部超额过多重检验门槛' if te.get('significant') else '头部超额**未**过门槛（不能宣称排名头部有超额）'}")
    a("")

    dsr = payload.get("dsr") or {}
    pbo = payload.get("pbo") or {}
    a("## 四、多重检验：DSR 与 PBO（CSCV）")
    a("")
    note = _weights_note()
    if note:
        a(note + " 本节 DSR / PBO 均在该生效权重的试验矩阵上计算。")
        a("")
    a("### DSR（Deflated Sharpe Ratio）")
    a("")
    if not dsr.get("gate_ok"):
        a(f"> ⛔ 拒绝出数：{dsr.get('refusal') or '样本不足'}")
    else:
        a(f"- 当前权重 Top-N 每期 Sharpe = {dsr['sr']:+.4f}；试验数 M = {dsr['n_trials']}（当前 + 随机权重），"
          f"试验间 SR 方差 {dsr['sr_var']:.6f}")
        a(f"- 多重检验下的期望最大 Sharpe 基准 SR* = {dsr['sr0']:+.4f}")
        a(f"- **DSR = {dsr['dsr']:.4f}**（门槛 {dsr['threshold']}；偏度 {dsr['skew']:+.3f} · 超额峰度 {dsr['kurt']:+.3f}；"
          f"有效观测 n_obs = {dsr['n_obs']}）")
        a(f"- 判断：{'DSR ≥ 门槛：Sharpe 在多重检验打折后仍站得住' if dsr.get('significant') else 'DSR < 门槛：该 Sharpe 无法与「试了很多组找最好」的噪声区分'}")
    a("")
    a("### PBO（Probability of Backtest Overfitting）")
    a("")
    if not pbo.get("gate_ok"):
        a(f"> ⛔ 拒绝出数：{pbo.get('refusal') or '样本不足'}")
    else:
        a(f"- 收益矩阵 {pbo['periods']} 期 × {pbo['n_trials']} 试验，CSCV 切 {pbo['blocks']} 块（每块 {pbo['block_len']} 期），"
          f"枚举/抽样 {pbo['n_combos']} 种训练/测试对拼")
        a(f"- **PBO = {pbo['pbo']:.4f}**（训练最优在测试集落到中位数以下的比例）；中位 logit = {pbo['median_logit']:+.3f}")
        a(f"- 训练最优组合的 Sharpe：训练集 {pbo['is_sharpe_best']:+.4f} → 测试集 {pbo['oos_sharpe_best']:+.4f}"
          f"（衰减 {pbo['is_sharpe_best'] - pbo['oos_sharpe_best']:+.4f}）")
        a(f"- 判断：{'PBO > 0.5：「挑最好那组权重」这个动作本身就是在拟合噪声' if pbo.get('overfit') else 'PBO ≤ 0.5：未见过拟合证据（样本仍少，只作参考）'}")
    a("")

    sub = payload.get("subperiod") or {}
    th = payload.get("train_hold") or {}
    a("## 五、子区间稳健性与训练/持有切分")
    a("")
    note = _weights_note()
    if note:
        a(note + " 本节两项同样共用该试验矩阵。")
        a("")
    a("### 按年度切分（当前权重）")
    a("")
    if not sub.get("gate_ok") and not sub.get("by_year"):
        a(f"> ⛔ 拒绝出数：{sub.get('refusal') or '样本不足'}")
    else:
        a("| 年度 | 期数 | 平均超额 | Sharpe | 正数期数 | 参与统计 |")
        a("| --- | ---: | ---: | ---: | ---: | --- |")
        for row in sub.get("by_year") or []:
            complete = row.get("complete")
            a(
                f"| {row['year']} | {row['n']} | {_pct(row['mean']) if complete else '—'} | "
                f"{row['sharpe']:+.3f} | {row['positive']} | {'是' if complete else '否（< 门槛）'} |"
            )
        a("")
        if sub.get("gate_ok"):
            a(
                f"- 覆盖 {sub['years']} 个年度；最好 {sub['best_year']}、最差 {sub['worst_year']}，"
                f"年均值极差 **{_pct(sub['spread'])}**；负均值年度 {sub.get('negative_years', 0)} 个。"
            )
            a(f"- 判断：{'多数年度为正 → 稳健性尚可' if sub.get('negative_years', 1) == 0 else '存在均值为负的年度 → 平均值被部分区间撑起来的嫌疑，谨慎对待'}")
        elif sub.get("by_year"):
            a(f"> ⛔ 统计判定不出：{sub.get('refusal')}")
    a("")
    a("### 训练/持有切分（前半寻优 → 后半盲测）")
    a("")
    if not th.get("gate_ok"):
        a(f"> ⛔ 拒绝出数：{th.get('refusal') or '样本不足'}")
    else:
        a(f"- {th['n']} 期对半切：训练 {th['train_n']} 期（→ {th['split_date']} 前）· 持有 {th['hold_n']} 期")
        a(
            f"- 样本内最好的方案 **{th['best_name']}**（训练均值 {_pct(th['best_train_mean'])}）→ "
            f"持有期 {_pct(th['best_hold_mean'])}，衰减比 {th['decay'] if th['decay'] is not None else '—'}"
            + ("（当前权重本身就是样本内最优）" if th.get("best_is_current") else "")
        )
        a(
            f"- 当前权重：训练 {_pct(th['current_train_mean'])} → 持有 {_pct(th['current_hold_mean'])}"
            f"（衰减比 {th['current_decay'] if th['current_decay'] is not None else '—'}，"
            f"持有期在全部试验中排第 {th['current_rank_hold']}/{th['n_trials']}）"
        )
        a("- 判断：衰减比明显 < 1 或持有期排名大幅下滑 → 样本内成绩主要是拟合运气；两段接近 → 信号有时间稳定性。")
    a("")

    kw = payload.get("kendall_w") or {}
    a("## 六、Kendall W 跨期排名一致性")
    a("")
    if not kw.get("gate_ok"):
        a(f"> ⛔ 拒绝出数：{kw.get('refusal') or '样本不足'}")
    else:
        a(f"- 期数 m={kw['m']}，对象数 n={kw['n']}，**W = {kw['W']:.4f}**（1 = 完全一致，0 = 与随机无异）")
        a(f"- chi² = {kw['chi2']:.2f}（df={kw['df']}），近似 p = {kw['p_approx']:.4f}")
    a("")

    ph = payload.get("phase") or {}
    a("## 七、调仓相位敏感性")
    a("")
    if not ph.get("gate_ok"):
        a(f"> ⛔ 拒绝出数：{ph.get('refusal') or '样本不足'}")
    else:
        a(f"- 周期 `period={ph['period']}`：各相位平均超额")
        a("")
        a("| 相位 | 周期数 | 平均超额 | 正数期数 |")
        a("| ---: | ---: | ---: | ---: |")
        for row in ph["phases"]:
            a(f"| {row['phase']} | {row['n']} | {_pct(row['mean'])} | {row['positive']} |")
        a("")
        a(f"- 最好相位 {ph['best_phase']} / 最差相位 {ph['worst_phase']}，极差 **{_pct(ph['spread'])}**，"
          f"正超额相位 {ph['positive_phases']}/{len(ph['phases'])}")
    a("")
    a("## 口径说明")
    a("")
    a("- rank IC 用 Spearman（并列取平均秩）；t 检验按正态近似，标准误用**有效样本 n_eff**："
      "按窗口重叠模型 ρ(Δ)=max(0, 1−Δ/h)、V = 1 + (2/n)·Σ_{i<j} ρ(Δ_ij)、n_eff = n/V（Δ 为交易日间隔，V 为方差膨胀）。"
      "预注册样本日（S20/S60）非重叠 → n_eff≈n；探索集（全部快照日）高度重叠 → t 与 p 按 n_eff 显著收缩，只作方向性监控。")
    a("- Bonferroni 把显著性门槛收紧到 alpha / m，m 为同一批检验的假设个数；修正后不显著就不能宣称有效。")
    a("- 随机权重基线按 Exp(1) 归一化成 Dirichlet(1,…,1)；p 值含 +1 平滑，样本组数少时只能看趋势。")
    a("- 尾部超额：Top-N 与其余股票的 H 日前向超额均值之差；t 同样按 n_eff 修正，显著性门槛沿用 alpha/m。")
    a("- DSR：以全部试验（当前权重 + 随机权重）的 SR 方差估计期望最大 Sharpe 基准 SR*，"
      "再按偏度/峰度修正算 PSR；SR 为每期口径、n_obs 可传 n_eff。DSR ≥ 1−alpha（0.95）才算过门槛。")
    a("- PBO：CSCV 把时间轴切成偶数块、枚举对称的训练/测试对拼；训练集最优配置在测试集落到中位数以下的"
      "比例即 PBO，>0.5 视为过拟合证据。块数固定 16，期数不足一次拒绝出数。")
    a("- 子区间稳健性 / 训练/持有切分（B3）：与随机基线/DSR/PBO 共用同一试验矩阵；"
      "年度切分看「是否靠单年撑起平均」，训练/持有切分看「样本内最优方案到样本外掉多少」。"
      "两者都只做描述性探针，不单独构成显著性判决。")
    a("- Kendall W 对未排到的对象给中间平均名次；p 用 Wilson–Hilferty 近似。")
    a("- 调仓相位敏感性：把调仓起始点平移 0..period−1 个交易日重算；相位间极差大说明结果对起始日敏感。")
    a("- 维度可用性门槛：某维度在 (日期, 有分股票) 格子中非空覆盖率 ≥ 50% 才可用；低于门槛的维度"
      "从试验矩阵剔除、权重在可用维度上重归一（与 engine.score_pool 同口径），"
      "被剔除维度 / 覆盖率 / 生效权重写入 payload.weights 并在第二、四、五节披露。")
    a("- **样本不足时一律拒绝出数**；本报告不是收益预测，不构成投资建议。")
    a("")
    return "\n".join(lines)
