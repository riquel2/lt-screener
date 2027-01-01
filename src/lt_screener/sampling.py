"""样本外验证的截面日抽样方案（纯标准库，不联网）。

设计要点（完整说明见 docs/样本外验证_截面日抽取方案.md）：

- **截面日**：一个已收盘交易日的一张完整快照（全市场 metrics），抽样单位是「日」不是「股」；
- **锚定日 anchor**：参数冻结日，锚定日及之前是样本内，之后才是样本外；
- **网格**：**每周最后一个交易日**为 1 个网格点（与周五 18:40 的 CI 节拍对齐：周五休市时
  `latest_closed_trade_day` 自动回退到该周前一交易日；整周休市则该周没有网格点）。
  相邻网格点名义 5 个交易日（`grid=5`）；
- **主样本 S(h)**：在网格点上等距 `step = h / grid` 取点，相位偏移 `offset` 由 `seed` 决定
  （不是手挑的）→ 相邻样本日名义相差 h 个交易日（每 step 周）；节假日周会短 1~2 天，
  因此保证的是**间隔 ≤ h**（边界最多重叠几天，报告需按 `effective_n` 如实扣减）；
- **嵌套**：长窗口的 offset 取成短窗口 offset + step_short 的整数倍 → S(60) ⊂ S(20)，
  同一批日期可用不同持有期检验，口径统一；
- **有效样本**：若用重叠的「探索集」（全部合格快照日）监控，n 是伪重复。在日收益独立同方差模型下，
  相隔 Δ 个交易日的两个 h 日前向窗口相关系数 ρ(Δ) = max(0, 1 − Δ/h)，于是
  `V = 1 + (2/n) Σ_{i<j} max(0, 1 − Δ_ij/h)`，有效样本 `n_eff = n / V`（V 为方差膨胀倍数）；
  报告必须同时给出 n、n_eff 与 V；
- **功效**：`required_n(ic, sd, m, alpha, power)` 给出「要多少个独立截面才检得出」，
  用来解释为什么 10 个截面只能看方向、不能下结论。

本模块只做「规则 → 日期集合」的确定性计算，不读库、不抓数；
评估时由 CLI 用当时的交易日历把规则解析成日期。
"""

from __future__ import annotations

import math
import random
from collections import Counter
from datetime import date, timedelta
from statistics import NormalDist
from typing import Any, Mapping, Sequence

DEFAULT_GRID = 5
GRID_DAYS = 5  # 网格点 = 每周最后一个交易日，名义 5 个交易日/格
DEFAULT_HORIZONS: tuple[int, ...] = (20, 60)
DEFAULT_SEED = 42
POWER_SDS: tuple[float, ...] = (0.08, 0.12)
POWER_ICS: tuple[float, ...] = (0.03, 0.05, 0.08, 0.10)


class SamplePlanError(ValueError):
    """抽样方案参数非法。"""


def _iso(d: date | str) -> str:
    """把 date / 'YYYY-MM-DD…' 统一成 'YYYY-MM-DD' 字符串。"""
    if isinstance(d, date):
        return d.isoformat()
    return str(d)[:10]


def _date(d: date | str) -> date:
    if isinstance(d, date):
        return d
    return date.fromisoformat(str(d)[:10])


# ---------------------------------------------------------------------------
# 规则：offset 由 seed 决定（可复现，不看结果）
# ---------------------------------------------------------------------------
def derive_offsets(seed: int, grid: int, horizons: Sequence[int]) -> dict[int, dict[str, int]]:
    """由 seed 推导各 horizon 的步长与相位偏移（1-based，嵌套）。

    Args:
        seed: 随机种子（写进计划文件，冻结后不再改）。
        grid: 网格步长（交易日）。
        horizons: 持有期（交易日）列表，须为 grid 的整数倍且按倍数嵌套（20, 60 → step 4, 12）。

    Returns:
        {horizon: {"step": 网格步数, "offset": 1..step 的相位偏移}}；相邻 horizon 满足
        `step_cur % step_prev == 0` 且 `(offset_cur - offset_prev) % step_prev == 0`。

    Raises:
        SamplePlanError: horizon ≤ 0、不是 grid 的整数倍、或不能嵌套。
    """
    grid = int(grid)
    if grid < 1:
        raise SamplePlanError("grid 必须 ≥ 1")
    hs = sorted({int(h) for h in horizons})
    if not hs:
        raise SamplePlanError("horizons 不能为空")
    for h in hs:
        if h < 1 or h % grid:
            raise SamplePlanError(f"horizon {h} 必须是 grid={grid} 的整数倍")
    rng = random.Random(int(seed))
    out: dict[int, dict[str, int]] = {}
    prev_k = 0
    prev_r = 0
    for h in hs:
        k = h // grid
        if prev_k == 0:
            r = rng.randrange(1, k + 1)
        else:
            if k % prev_k:
                raise SamplePlanError(f"horizon {h} 的 step={k} 不是较短 horizon 的倍数，无法嵌套抽样")
            r = prev_r + prev_k * rng.randrange(0, k // prev_k)
        out[h] = {"step": k, "offset": r}
        prev_k, prev_r = k, r
    return out


def build_plan(
    anchor: date | str,
    *,
    grid: int = DEFAULT_GRID,
    horizons: Sequence[int] = DEFAULT_HORIZONS,
    seed: int = DEFAULT_SEED,
) -> dict[str, Any]:
    """生成事前计划（只含规则，不含解析后的日期）。

    Args:
        anchor: 锚定日（参数冻结日，也是样本外的起点；锚定日当天不算样本外）。
        grid: 网格步长（交易日，默认 5）。
        horizons: 前向窗口（交易日，默认 (20, 60)）。
        seed: 随机种子（默认 42）。

    Returns:
        可 JSON 序列化的计划字典（schema=1）。
    """
    grid = int(grid)
    if grid != GRID_DAYS:
        raise SamplePlanError(f"网格固定为每周最后一个交易日（grid={GRID_DAYS}），不支持 grid={grid}")
    hs = sorted({int(h) for h in horizons})
    if not hs:
        raise SamplePlanError("horizons 不能为空")
    for h in hs:
        if h < 1 or h % grid:
            raise SamplePlanError(f"horizon {h} 必须是 grid={grid} 的整数倍")
    offsets = derive_offsets(int(seed), grid, hs)
    return {
        "schema": 1,
        "anchor": _iso(anchor),
        "grid": grid,
        "seed": int(seed),
        "horizons": {str(h): offsets[h] for h in hs},
    }


def validate_plan(plan: Mapping[str, Any], trade_days: Sequence[date | str] | None = None) -> list[str]:
    """检查计划的结构与（可选）按日历解析后的间隔是否自洽。

    Args:
        plan: 计划字典。
        trade_days: 含锚定日的完整交易日序列；给出时额外校验：样本日都在网格（每周最后交易日）上、
            间隔 ≤ horizon（非重叠保证）、无重复、S60 ⊂ S20。

    Returns:
        问题列表；空列表表示通过。
    """
    problems: list[str] = []
    if not isinstance(plan, Mapping):
        return ["计划必须是 JSON 对象"]
    if int(plan.get("schema", 0) or 0) != 1:
        problems.append("schema 必须为 1")
    anchor_s = str(plan.get("anchor") or "")
    try:
        anchor = date.fromisoformat(anchor_s)
    except ValueError:
        problems.append(f"anchor 不是合法日期：{anchor_s!r}")
        anchor = None
    try:
        grid = int(plan.get("grid", 0))
    except (TypeError, ValueError):
        grid = 0
    if grid != GRID_DAYS:
        problems.append(f"grid 必须为 {GRID_DAYS}（网格 = 每周最后一个交易日）")
    horizons = plan.get("horizons")
    if not isinstance(horizons, Mapping) or not horizons:
        problems.append("horizons 必须是非空对象")
        return problems
    specs: dict[int, tuple[int, int]] = {}
    for key, spec in horizons.items():
        try:
            h = int(key)
            step = int(spec["step"])
            off = int(spec["offset"])
        except (TypeError, ValueError, KeyError):
            problems.append(f"horizons[{key!r}] 缺 step/offset 或不是整数")
            continue
        if h < 1 or grid < 1 or h % grid:
            problems.append(f"horizon {h} 不是 grid={grid} 的整数倍")
        elif step != h // grid:
            problems.append(f"horizon {h} 的 step 应为 {h // grid}（实际 {step}）")
        if not 1 <= off <= max(1, step):
            problems.append(f"horizon {h} 的 offset={off} 超出 1..{step}")
        specs[h] = (step, off)
    hs = sorted(specs)
    for h_prev, h_cur in zip(hs, hs[1:]):
        k_prev, r_prev = specs[h_prev]
        k_cur, r_cur = specs[h_cur]
        if k_prev and k_cur % k_prev:
            problems.append(f"S{h_cur} 的 step={k_cur} 不是 S{h_prev} step={k_prev} 的倍数，不能嵌套")
        elif k_prev and (r_cur - r_prev) % k_prev:
            problems.append(f"S{h_cur} 的 offset={r_cur} 与 S{h_prev} offset={r_prev} 不满足嵌套（差不是 {k_prev} 的倍数）")
    if trade_days is not None and not problems and anchor is not None:
        days = [_iso(d) for d in trade_days]
        try:
            sched = resolve_plan(plan, days)
        except SamplePlanError as exc:
            problems.append(str(exc))
            return problems
        index = {d: i for i, d in enumerate(days)}
        grid_set = set(week_grid(days, anchor_s))
        for h, ds in sched.items():
            if any(d <= anchor_s for d in ds):
                problems.append(f"S{h} 含锚定日或更早的日期")
            if len(ds) != len(set(ds)):
                problems.append(f"S{h} 有重复日期")
            if any(d not in grid_set for d in ds):
                problems.append(f"S{h} 含非网格点（不是某周最后交易日）")
            for a, b in zip(ds, ds[1:]):
                gap = index[b] - index[a]
                # 网格间距 ≤ 20 个交易日（4 周最多 20 天），所以间隔 > h 说明规则被改坏了
                if gap > h:
                    problems.append(f"S{h} 的 {a}→{b} 间隔 {gap} 交易日超过 {h}（破坏非重叠保证）")
                    break
        if set(sched) >= {20, 60} and not set(map(str, sched[60])) <= set(map(str, sched[20])):
            problems.append("S60 不是 S20 的子集")
    return problems


# ---------------------------------------------------------------------------
# 解析：规则 + 交易日序列 → 日期集合
# ---------------------------------------------------------------------------
def week_grid(trade_days: Sequence[date | str], anchor: date | str) -> list[str]:
    """把交易日按 ISO 周分组，取每周最后一个交易日（严格晚于锚定日所在周）。

    这样网格与「周五 18:40 收盘后 CI 跑一次」的生产节拍对齐：周五休市时
    `latest_closed_trade_day` 回退到该周前一交易日（仍是该周最后一个交易日）；
    整周休市则没有网格点。锚定日所在那一周被排除（锚定日是样本内）。

    Args:
        trade_days: 交易日序列（只要覆盖锚定日及之后）。
        anchor: 锚定日（'YYYY-MM-DD'）。

    Returns:
        每周最后一个交易日列表（升序），长度 ≈ 周数 − 1。
    """
    a_key = _date(anchor).isocalendar()[:2]
    last_by_week: dict[tuple[int, int], date] = {}
    for d in trade_days:
        dd = _date(d)
        key = dd.isocalendar()[:2]
        if key > a_key and (key not in last_by_week or dd > last_by_week[key]):
            last_by_week[key] = dd
    return [_iso(last_by_week[k]) for k in sorted(last_by_week)]


def resolve_plan(plan: Mapping[str, Any], trade_days: Sequence[date | str]) -> dict[int, list[str]]:
    """把计划解析成各 horizon 的样本日列表。

    Args:
        plan: build_plan() 的产物。
        trade_days: 含锚定日的完整、严格递增交易日序列。

    Returns:
        {horizon: [日期 'YYYY-MM-DD', ...]}（按时间升序；不含锚定日所在周）。
    """
    days = [_iso(d) for d in trade_days]
    anchor = str(plan["anchor"])
    if not days:
        raise SamplePlanError("trade_days 为空")
    if any(b <= a for a, b in zip(days, days[1:])):
        raise SamplePlanError("trade_days 必须严格递增")
    if anchor not in set(days):
        raise SamplePlanError(f"trade_days 必须包含锚定日 {anchor}")
    grid_points = week_grid(days, anchor)
    out: dict[int, list[str]] = {}
    for key, spec in (plan.get("horizons") or {}).items():
        step = int(spec["step"])
        off = int(spec["offset"])
        out[int(key)] = [d for j, d in enumerate(grid_points, start=1) if (j - off) % step == 0]
    return out


def trading_days_between(start: date | str, end: date | str) -> list[date]:
    """枚举 [start, end] 内的全部交易日（含两端；依赖 trade_calendar 的 XSHG/兜底日历）。

    Args:
        start: 起始日（必须是交易日，通常为锚定日）。
        end: 结束日（可非交易日，只取 ≤ end 的交易日）。

    Returns:
        升序交易日列表，[0] == start。

    Raises:
        SamplePlanError: end < start、start 不是交易日。
    """
    from . import trade_calendar

    a, b = _date(start), _date(end)
    if b < a:
        raise SamplePlanError(f"end {b} 早于 start {a}")
    if not trade_calendar.is_trade_day(a):
        raise SamplePlanError(f"start {a} 不是交易日，不能作为锚定日")
    days: list[date] = [a]
    cur = a
    while True:
        nxt = trade_calendar.next_trade_day(cur)
        if nxt > b:
            break
        days.append(nxt)
        cur = nxt
    return days


def calendar_confidence(trade_days: Sequence[date | str]) -> dict[str, Any]:
    """统计交易日序列里有多少天来自精确日历（xshg/精确日历文件）、多少天来自兜底近似。

    exchange_calendars 的 XSHG 只覆盖到内置数据末端；越界后若没有 `data/trade_calendar.json`
    精确日历文件（`calendar --refresh` 生成），trade_calendar 退化为「工作日 - 固定假日」，
    所以越界的日期只能当**投影**，评估时需用当时日历重算。

    Returns:
        {"days", "xshg", "fallback", "first_fallback", "last_xshg"}
    """
    from . import trade_calendar

    n_x = n_f = 0
    first_fb: str | None = None
    last_x: str | None = None
    for d in trade_days:
        _, src = trade_calendar.trade_day_info(d)
        if src in ("xshg", "calendar"):
            n_x += 1
            last_x = _iso(d)
        else:
            n_f += 1
            if first_fb is None:
                first_fb = _iso(d)
    return {
        "days": len(trade_days),
        "xshg": n_x,
        "fallback": n_f,
        "first_fallback": first_fb,
        "last_xshg": last_x,
    }


# ---------------------------------------------------------------------------
# 重叠修正 / 功效 / regime
# ---------------------------------------------------------------------------
def effective_n(dates: Sequence[str], horizon: int, trade_index: Mapping[str, int]) -> dict[str, float]:
    """重叠窗口下 IC 序列的有效独立样本数与方差膨胀倍数。

    模型：日收益独立同方差时，相隔 Δ 个交易日的两个前向 h 日窗口的相关系数为
    ρ(Δ) = max(0, 1 − Δ/h)（即重叠天数占比）。样本均值的方差膨胀为
        V = 1 + (2/n) · Σ_{i<j} max(0, 1 − Δ_ij / h)
    有效样本 n_eff = n / V（与 n 个独立同分布观测等方差）。相邻间隔 ≥ h 时无重叠，V = 1、n_eff = n。

    注意：早期版本用粗算 `n_eff = (首尾跨度 + h) / h`，对 60 个逐日样本 / h=20 会给出
    3.95（V=15.2），而按上述重叠模型应为 3.37（V=17.78）——粗算低估方差膨胀约 17%，已弃用。

    Args:
        dates: 样本日（升序或无序都可）。
        horizon: 前向窗口（交易日，≥ 1）。
        trade_index: {日期: 交易日序号}（序号差 == 相隔交易日数）。

    Returns:
        {"n", "span", "n_eff", "inflation"}（n_eff、inflation 保留 2 位；span 仅作信息展示）。
    """
    h = int(horizon)
    if h < 1:
        raise SamplePlanError("horizon 必须 ≥ 1")
    ids = sorted(int(trade_index[str(d)]) for d in dates)
    n = len(ids)
    if n == 0:
        return {"n": 0, "span": 0, "n_eff": 0.0, "inflation": 1.0}
    span = ids[-1] - ids[0] + h
    if n == 1:
        return {"n": 1, "span": span, "n_eff": 1.0, "inflation": 1.0}
    overlap = 0.0
    for i in range(n):
        a = ids[i]
        for j in range(i + 1, n):
            d = ids[j] - a
            if d >= h:
                break  # ids 升序，后面的只会更远
            overlap += 1.0 - d / h
    v = 1.0 + 2.0 * overlap / n
    n_eff = n / v
    return {
        "n": n,
        "span": span,
        "n_eff": round(n_eff, 2),
        "inflation": round(v, 2),
    }


def required_n(
    ic: float,
    sd: float,
    *,
    m: int = 1,
    alpha: float = 0.05,
    power: float = 0.8,
) -> int:
    """检出给定 IC 所需的独立截面数（均值 t 检验的正态近似）。

    n ≈ ((z_{1-α/(2m)} + z_power) · sd / |ic|)^2，m 为同时检验的假设个数（Bonferroni）。

    Args:
        ic: 想检出的平均 IC（绝对值，> 0）。
        sd: 单截面 IC 的标准差（> 0）。
        m: 多重检验个数（默认 1）。
        alpha: 显著性水平（双侧）。
        power: 检验功效。

    Returns:
        所需独立截面数（向上取整）。

    Raises:
        SamplePlanError: 参数非正或越界。
    """
    ic = abs(float(ic))
    sd = float(sd)
    m = int(m)
    if ic <= 0:
        raise SamplePlanError("ic 必须 > 0")
    if sd <= 0:
        raise SamplePlanError("sd 必须 > 0")
    if m < 1:
        raise SamplePlanError("m 必须 ≥ 1")
    if not 0.0 < alpha < 1.0:
        raise SamplePlanError("alpha 必须在 (0, 1)")
    if not 0.0 < power < 1.0:
        raise SamplePlanError("power 必须在 (0, 1)")
    nd = NormalDist()
    z_a = nd.inv_cdf(1.0 - alpha / (2.0 * m))
    z_p = nd.inv_cdf(power)
    return int(math.ceil(((z_a + z_p) * sd / ic) ** 2))


def power_rows(
    *,
    m: int = 1,
    sds: Sequence[float] = POWER_SDS,
    ics: Sequence[float] = POWER_ICS,
    alpha: float = 0.05,
    power: float = 0.8,
) -> list[dict[str, Any]]:
    """功效表：每个 (sd, ic) 需要的独立截面数。"""
    rows: list[dict[str, Any]] = []
    for sd in sds:
        for ic in ics:
            rows.append({"sd": float(sd), "ic": float(ic), "n": required_n(ic, sd, m=m, alpha=alpha, power=power)})
    return rows


def regime_label(closes: Sequence[float], *, window: int = 250, band: float = 0.05) -> str:
    """按基准指数收盘价相对 250 日均线的偏离给市场状态打标签（事后分层用）。

    Args:
        closes: 基准指数收盘价序列（升序，至少 window 个点，最好截至信号日）。
        window: 均线窗口（默认 250）。
        band: 偏离阈值（默认 ±5%）。

    Returns:
        "牛"（ratio ≥ band）/ "熊"（ratio ≤ −band）/ "震荡" / "未知"（数据不足）。
    """
    vals = [float(x) for x in closes if x is not None]
    if window < 2 or len(vals) < window:
        return "未知"
    ma = sum(vals[-window:]) / window
    if ma <= 0:
        return "未知"
    ratio = vals[-1] / ma - 1.0
    if ratio >= band:
        return "牛"
    if ratio <= -band:
        return "熊"
    return "震荡"


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------
def _pct(x: float) -> str:
    return f"{x * 100:g}%"


def plan_markdown(
    plan: Mapping[str, Any],
    *,
    resolved: Mapping[int, Sequence[str]] | None = None,
    snapshot_dates: Sequence[str] | None = None,
    calendar_info: Mapping[str, Any] | None = None,
    n_trials: int | None = None,
    alpha: float = 0.05,
    target_by_horizon: Mapping[int, int] | None = None,
    horizon_end: str | None = None,
    trade_days: Sequence[date | str] | None = None,
) -> str:
    """渲染抽样计划 Markdown（规则表 + 日程 + 进度 + 功效表 + 纪律）。

    Args:
        plan: build_plan() 的产物。
        resolved: resolve_plan() 的结果（可选）。
        snapshot_dates: 库里已有的快照日（用于算「已落库」进度）。
        calendar_info: calendar_confidence() 的结果（提示哪些日期只是投影）。
        n_trials: 同时检验个数 m（默认取 1 并注明）。
        alpha: 显著性水平。
        target_by_horizon: {horizon: 目标样本数}，用于估算还差多少。
        horizon_end: 投影截止日期（展示用）。
        trade_days: 交易日序列（用于计算样本日的实际交易日间隔分布）。

    Returns:
        Markdown 文本。
    """
    lines: list[str] = []
    a = lines.append
    anchor = str(plan["anchor"])
    grid = int(plan["grid"])
    seed = int(plan.get("seed", 0))
    horizons = {int(k): v for k, v in (plan.get("horizons") or {}).items()}
    snap = {str(d) for d in (snapshot_dates or [])}
    m = int(n_trials) if n_trials else 1

    a("# 样本外验证 · 截面日抽样计划")
    a("")
    a(f"- 锚定日（参数冻结日，之后为样本外）：**{anchor}**")
    a(f"- 网格：**每周最后一个交易日**为 1 个网格点（名义 {grid} 交易日/格；对齐周五 18:40 的 CI 节拍——"
      "周五休市时快照日自动回退到该周前一交易日，整周休市则该周无网格点）")
    a(f"- 随机种子：**{seed}**（相位偏移由种子决定，不看结果）")
    a("- 规则：从锚定日后第 j 个网格点（j ≥ 1）中取 `j ≡ offset (mod step)`；长窗口 offset 是短窗口的嵌套，故 S60 ⊂ S20")
    if horizon_end:
        a(f"- 日程投影到：{horizon_end}")
    a("")

    a("## 一、各 horizon 的规则")
    a("")
    a("| horizon | 网格步长 step | 相位偏移 offset | 相邻样本间隔（名义交易日） | 年样本量（估） |")
    a("| ---: | ---: | ---: | ---: | ---: |")
    for h in sorted(horizons):
        spec = horizons[h]
        step = max(1, int(spec["step"]))
        a(f"| {h} 日 | {step} 格（≈{step} 周） | 第 {spec['offset']} 格 | {h}（每 {step} 周） | ≈ {50 / step:.1f} |")
    a("")

    if resolved is not None:
        a("## 二、日程（投影 / 已落库进度）")
        a("")
        if calendar_info and calendar_info.get("fallback"):
            a(f"> ⚠️ 交易日历只精确覆盖到 {calendar_info.get('last_xshg')}；"
              f"{calendar_info.get('first_fallback')} 起为兜底日历近似（工作日 − 固定假日），"
              "这部分日期只是**投影**，评估时用当时日历重算，规则（step/offset）不变。")
            a("")
        for h in sorted(resolved):
            ds = list(resolved[h])
            hit = [d for d in ds if d in snap]
            by_year = Counter(d[:4] for d in ds)
            years = "，".join(f"{y}: {n}" for y, n in sorted(by_year.items())) or "—"
            tgt = (target_by_horizon or {}).get(h)
            a(f"### S{h}（间隔 {h} 交易日）")
            a("")
            a(f"- 计划样本日 **{len(ds)}** 个（{years}）；已落库 **{len(hit)}** 个")
            a(f"- 前 5 个计划日：{', '.join(ds[:5]) or '—'}")
            if hit:
                a(f"- 已落库样本日：{', '.join(hit[:12])}{' …' if len(hit) > 12 else ''}")
            if tgt:
                a(f"- 目标 **{tgt}** 个独立截面：已落库 {len(hit)}，还差 **{max(0, tgt - len(hit))}** 个（每个样本日的前向窗口走完后才计入）")
            if trade_days is not None and len(ds) >= 2:
                idx = {_iso(d): i for i, d in enumerate(trade_days)}
                gaps = [idx[b] - idx[a] for a, b in zip(ds, ds[1:]) if a in idx and b in idx]
                if gaps:
                    gs = sorted(gaps)
                    a(f"- 实际间隔（交易日）：最小 {gs[0]} / 中位 {gs[len(gs) // 2]} / 最大 {gs[-1]}（≤ {h}；"
                      f"节假日周会短 1~2 天，重叠部分按 `effective_n` 扣减）")
                    eff = effective_n(ds, h, idx)
                    a(f"- 重叠修正：n_eff = {eff['n_eff']:.2f}（n={eff['n']}，方差膨胀 V = {eff['inflation']:.2f}×；"
                      "模型：ρ(Δ)=max(0, 1−Δ/h)）")
            a("")

    a("## 三、功效：多少独立截面才检得出")
    a("")
    a(f"α={alpha} 双侧，power=80%，m={m}（Bonferroni 假设个数）；表为所需独立截面数 n：")
    a("")
    ics = list(POWER_ICS)
    sds = list(POWER_SDS)
    a("| IC \\ sd | " + " | ".join(f"sd={sd:g}" for sd in sds) + " |")
    a("| --- | " + " | ".join("---:" for _ in sds) + " |")
    for ic in ics:
        cells = [str(required_n(ic, sd, m=m, alpha=alpha)) for sd in sds]
        a(f"| IC={ic:.2f} | " + " | ".join(cells) + " |")
    a("")
    a("> S20 每年约 12 个独立截面（每 4 周 1 个），S60 约 4 个（每 12 周 1 个）。"
      "读法：IC=0.05、sd=0.08、m=%d 需要 %d 个独立截面 ≈ %.1f 年（20 日间隔）。"
      % (m, required_n(0.05, 0.08, m=m, alpha=alpha), required_n(0.05, 0.08, m=m, alpha=alpha) / (242 / 20)))
    a("")

    a("## 四、纪律（事前写死，不许看结果改）")
    a("")
    a("1. 锚定日之后才算样本外；改 `rules.json` 的权重/阈值 → 换新锚定日重启，旧样本降级为样本内；")
    a("2. 计划文件 `config/research_plan.json` 冻结；样本日缺失不补、不顺延，缺口如实计入；")
    a("3. 合格性（有快照、行情/基本面覆盖闸门通过、audit 无 error、可打分候选 ≥ 10）自动判定，不按 IC 好坏剔除；")
    a("4. 重叠的「探索集」（全部合格快照日）只做监控，p 值需按 `n_eff` 修正，不进判决；")
    a("5. 判决只看预注册终点（默认：综合分 @ S20），其余维度/窗口/regime 分层都是探索性结论；")
    a("6. 报告必须同时给出 n、n_eff、IC、p、是否过 Bonferroni——不允许只报「显著的那一列」。")
    a("")
    return "\n".join(lines)


def default_end(anchor: date | str, *, days: int = 730) -> str:
    """锚定日 + days 天（默认 2 年），用于日程投影的默认截止日。"""
    return (_date(anchor) + timedelta(days=int(days))).isoformat()
