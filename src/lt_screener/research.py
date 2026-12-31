"""研究检验：四维得分的有效性、参数稳健性、跨期一致性与调仓相位敏感性。

四个检验都吃「多期截面 + 走完窗口的前向收益」：
1. **rank IC**：每日 score 与未来 H 日相对基准超额的 Spearman 相关；对均值做 t 检验
   （标准误按重叠模型的有效样本 `n_eff = n/V` 计算，探索集自动修正、预注册样本日 n_eff≈n），
   并按「同时检验的假设个数」做 Bonferroni 修正（4 个维度 + 综合分 × 2 个 horizon 等）；
2. **随机参数基线**：对四维权重做指数分布随机采样 N 组，看当前权重选出的组合是否显著优于随机；
3. **Kendall W**：跨年（期）排名一致性系数（带并列修正）；
4. **调仓相位敏感性**：把调仓起始日整体平移 0..period−1 个交易日，看超额是否只是相位的运气。

样本不足时**全部拒绝出数**（gate），只报告还差什么（需要多少个快照日 / 多少个走完窗口的样本）。
纯标准库、不联网；编解码与取数在 CLI 层，这里全部是纯函数便于单测。
"""

from __future__ import annotations

import math
import random
from typing import Any, Callable, Mapping, Sequence

from .sampling import effective_n

IC_DEFAULTS: dict[str, Any] = {
    "min_days": 10,          # 至少多少个快照日（截面天数）
    "min_names": 10,         # 单个截面至少多少只票
    "alpha": 0.05,
    "horizons": [20, 60],
}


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


def random_weight_baseline(
    dims_by_date: Mapping[str, Mapping[str, Mapping[str, float]]],
    fwd_by_date: Mapping[str, Mapping[str, float]],
    current_weights: Mapping[str, float],
    *,
    top_n: int = 30,
    n_samples: int = 30,
    seed: int = 42,
    min_days: int = 5,
) -> dict[str, Any]:
    """随机参数基线：当前四维权重选的组合，是否显著优于随机权重？

    随机权重来自 Exp(1)，归一化后即 Dirichlet(1,…,1) 均匀采样（含边界附近，不刻意避开）。
    比较口径：每期 top_n 等权组合的前瞻超额均值 → 跨期平均；p 值 = 基线中 ≥ 当前值的比例。

    Args:
        dims_by_date: {日期: {code: {维度: 0-100 分}}}。
        fwd_by_date: {日期: {code: 未来超额收益}}。
        current_weights: 当前四维权重（如 quality=30, growth=25, valuation=30, shareholder=15）。
        top_n / n_samples / seed / min_days: 组合只数、随机组数、随机种子、最少期数门槛。

    Returns:
        {"gate_ok", "refusal", "days", "current", "baseline_mean", "baseline_median",
         "baseline_p90", "p_value", "n_samples"}
    """
    dates = [d for d in sorted(dims_by_date) if d in fwd_by_date and dims_by_date[d]]
    dim_names = list(current_weights)
    base: dict[str, Any] = {
        "gate_ok": False,
        "refusal": None,
        "days": len(dates),
        "n_samples": int(n_samples),
        "top_n": int(top_n),
    }
    if len(dates) < int(min_days):
        base["refusal"] = f"截面天数 {len(dates)} < 门槛 {int(min_days)}，随机基线需要至少 {int(min_days)} 个快照日"
        return base

    def _series(weights: Mapping[str, float]) -> list[float]:
        vals: list[float] = []
        for d in dates:
            m = _weighted_top_mean(dims_by_date[d], weights, fwd_by_date[d], top_n)
            if m is not None:
                vals.append(m)
        return vals

    cur_vals = _series(current_weights)
    if len(cur_vals) < int(min_days):
        base["refusal"] = f"有效截面 {len(cur_vals)} < 门槛 {int(min_days)}（有效票数不足的日期被跳过）"
        return base
    cur = sum(cur_vals) / len(cur_vals)

    rng = random.Random(int(seed))
    samples: list[float] = []
    for _ in range(int(n_samples)):
        raw = {d: rng.expovariate(1.0) for d in dim_names}
        s = sum(raw.values()) or 1.0
        w = {d: v / s for d, v in raw.items()}
        vals = _series(w)
        if vals:
            samples.append(sum(vals) / len(vals))
    if not samples:
        base["refusal"] = "随机权重没有产生有效组合"
        return base
    ns = sorted(samples)
    p_value = (sum(1 for x in ns if x >= cur) + 1) / (len(ns) + 1)
    base.update(
        {
            "gate_ok": True,
            "current": round(cur, 5),
            "baseline_mean": round(sum(ns) / len(ns), 5),
            "baseline_median": round(ns[len(ns) // 2], 5),
            "baseline_p90": round(ns[min(len(ns) - 1, int(0.9 * len(ns)))], 5),
            "p_value": round(p_value, 4),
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
) -> dict[str, Any]:
    """一次算完四项检验；任意一项样本不足时该项 gate 拒绝（不拖累其它项）。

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

    Returns:
        可直接交给 render_research_report 的 payload。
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

    def _effective_n_for(ser: Sequence[Mapping[str, Any]], h: int) -> float:
        """序列日期的有效样本数：有真实交易日历用真实间隔，否则按序列内相邻日近似。"""
        ds = [str(x["date"]) for x in ser]
        if len(ds) < 2:
            return float(len(ds))
        idx = idx_map if (idx_map and all(d in idx_map for d in ds)) else {d: i for i, d in enumerate(sorted(ds))}
        return float(effective_n(ds, h, idx)["n_eff"])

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
    )
    rw["horizon"] = h0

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
        "ic": ic,
        "random_weights": rw,
        "kendall_w": kw,
        "phase": ph,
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
    a("## 二、随机参数基线（四维权重随机采样）")
    a("")
    if not rw.get("gate_ok"):
        a(f"> ⛔ 拒绝出数：{rw.get('refusal') or '样本不足'}")
    else:
        a(f"- 当前权重选出的 top{rw['top_n']} 组合：平均超额 **{_pct(rw['current'])}**")
        a(f"- {rw['n_samples']} 组随机权重：均值 {_pct(rw['baseline_mean'])} · 中位 {_pct(rw['baseline_median'])} · 90 分位 {_pct(rw['baseline_p90'])}")
        a(f"- p 值（基线 ≥ 当前的比例）≈ {rw['p_value']}")
        a(f"- 判断：{'当前权重**未**显著优于随机权重（p ≥ 0.05）' if rw['p_value'] >= 0.05 else '当前权重优于随机权重（p < 0.05），但需结合样本期与多重检验解读'}")
    a("")

    kw = payload.get("kendall_w") or {}
    a("## 三、Kendall W 跨期排名一致性")
    a("")
    if not kw.get("gate_ok"):
        a(f"> ⛔ 拒绝出数：{kw.get('refusal') or '样本不足'}")
    else:
        a(f"- 期数 m={kw['m']}，对象数 n={kw['n']}，**W = {kw['W']:.4f}**（1 = 完全一致，0 = 与随机无异）")
        a(f"- chi² = {kw['chi2']:.2f}（df={kw['df']}），近似 p = {kw['p_approx']:.4f}")
    a("")

    ph = payload.get("phase") or {}
    a("## 四、调仓相位敏感性")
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
    a("- Kendall W 对未排到的对象给中间平均名次；p 用 Wilson–Hilferty 近似。")
    a("- 调仓相位敏感性：把调仓起始点平移 0..period−1 个交易日重算；相位间极差大说明结果对起始日敏感。")
    a("- **样本不足时一律拒绝出数**；本报告不是收益预测，不构成投资建议。")
    a("")
    return "\n".join(lines)
