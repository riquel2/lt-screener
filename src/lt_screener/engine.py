"""中长期选股的规则引擎。

三层流水线（与 config/rules.json 一一对应）：

1. 硬性排雷（exclude）：一票否决，命中任意一条即出局；
2. 行业内百分位打分（scoring）：每个指标在自己的「申万一级行业」内算百分位，
   消除银行/白酒/半导体之间的量纲差异；缺失维度按权重覆盖度降级；
3. 趋势过滤（trend）：收盘价相对年线（MA250）的位置作为门禁。

本模块不依赖任何第三方库，也不联网；输入是规范化的候选行，输出是可复算的打分结果。
"""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Callable, Iterable, Mapping, Sequence

from .rules import DEFAULT_RULES_PATH, RuleError, data_quality_cfg, load_rules  # noqa: F401  (re-export)

# ---------------------------------------------------------------------------
# 类型别名
# ---------------------------------------------------------------------------
Row = Mapping[str, Any]
MetricMap = Mapping[str, Any]


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------
_OPS: dict[str, Callable[[float, float], bool]] = {
    ">": lambda a, b: a > b,
    ">=": lambda a, b: a >= b,
    "<": lambda a, b: a < b,
    "<=": lambda a, b: a <= b,
    "==": lambda a, b: a == b,
    "!=": lambda a, b: a != b,
}


def to_float(value: Any) -> float | None:
    """把指标值转成有限浮点数；None / NaN / 空串 / 非数字 返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return f if math.isfinite(f) else None
    if isinstance(value, str):
        s = value.strip().replace("%", "").replace(",", "")
        if s in ("", "-", "--", "—", "None", "null", "N/A", "nan"):
            return None
        try:
            f = float(s)
        except ValueError:
            return None
        return f if math.isfinite(f) else None
    return None


def parse_date(value: Any) -> date | None:
    """解析 'YYYY-MM-DD' / 'YYYYMMDD' / 'YYYY-MM-DD HH:MM:SS' 为 date。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    s = str(value).strip()
    if not s:
        return None
    s = s[:10].replace("/", "-")
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(s if fmt == "%Y-%m-%d" else s.replace("-", ""), fmt).date()
        except ValueError:
            continue
    return None


def _industry_exempt(
    industry: str | None,
    exempt: Sequence[str] | None,
    prefixes: Sequence[str] | None = None,
) -> bool:
    """行业豁免判定：中文名包含任一关键词（如「银行」豁免高负债），或行业代码以任一前缀开头
    （面板库的行业是 SW 二级码、没有中文名，如 `480*` 银行 / `490*` 非银金融）。"""
    if not industry:
        return False
    if exempt and any(tok in industry for tok in exempt):
        return True
    if prefixes and any(str(industry).startswith(str(p)) for p in prefixes):
        return True
    return False


def _years_between(start: date, end: date) -> float:
    return (end - start).days / 365.25


# ---------------------------------------------------------------------------
# 第一层：硬性排雷
# ---------------------------------------------------------------------------
def check_exclusions(
    row: Row,
    rules: Sequence[Mapping[str, Any]],
    as_of: date,
) -> tuple[list[str], list[str]]:
    """跑一遍硬性排雷规则。

    Args:
        row: 规范化候选行，至少含 code/name/metrics；可选 industry/listed_date。
        rules: rules.json 的 exclude 列表。
        as_of: 评估基准日，用于计算上市年限。

    Returns:
        (violations, missing)：
        - violations: 命中的规则原因（空列表表示通过）；
        - missing: 因数据缺失而无法判定的规则 id（不当作命中，但需要如实记录）。
    """
    metrics: MetricMap = row.get("metrics") or {}
    name = str(row.get("name") or "")
    industry = row.get("industry")
    violations: list[str] = []
    missing: list[str] = []

    for rule in rules:
        rid = str(rule.get("id") or rule.get("type"))
        rtype = rule.get("type")
        reason = str(rule.get("reason") or rid)

        if rtype == "name_contains":
            values = [str(v) for v in rule.get("values", [])]
            if any(v in name for v in values):
                violations.append(f"{reason}")
            continue

        if rtype == "min_listed_years":
            listed = parse_date(row.get("listed_date"))
            if listed is None:
                missing.append(rid)
                continue
            if _years_between(listed, as_of) < float(rule.get("value", 0)):
                violations.append(reason)
            continue

        if rtype == "metric":
            field_name = str(rule.get("field"))
            op = str(rule.get("op"))
            if op not in _OPS:
                raise RuleError(f"规则 {rid} 使用了未知比较符: {op}")
            if _industry_exempt(
                industry,
                rule.get("exempt_industries"),
                rule.get("exempt_industry_prefixes"),
            ):
                continue
            v = to_float(metrics.get(field_name))
            if v is None:
                missing.append(rid)
                continue
            threshold = to_float(rule.get("value"))
            if threshold is None:
                raise RuleError(f"规则 {rid} 缺少数值阈值")
            if _OPS[op](v, threshold):
                violations.append(reason)
            continue

        raise RuleError(f"未知的排雷规则类型: {rtype}")

    return violations, missing


# ---------------------------------------------------------------------------
# 第二层：行业内百分位打分
# ---------------------------------------------------------------------------
def _midrank_percentile(sorted_vals: Sequence[float], x: float) -> float:
    """升序序列中 x 的中位秩百分位（0-100，含并列取平均秩）。

    用二分定位「小于 x」与「等于 x」的个数，复杂度 O(log n)；
    全市场逐指标打分从 O(n²) 降到 O(n log n)。
    """
    n = len(sorted_vals)
    if n == 0:
        return 50.0
    less = bisect_left(sorted_vals, x)
    equal = bisect_right(sorted_vals, x) - less
    return 100.0 * (less + 0.5 * equal) / n


def _score_pool(
    rows: Sequence[Row],
    dim_cfg: Mapping[str, Any],
    metric: Mapping[str, Any],
    industry_neutral: bool,
    min_group_size: int,
) -> dict[str, float]:
    """给指标在给定池子里算每个 code 的 0-100 得分（缺失不出现）。"""
    field_name = str(metric["field"])
    direction = "low" if metric.get("direction") == "low" else "high"
    raw: dict[str, float] = {}
    for r in rows:
        v = to_float((r.get("metrics") or {}).get(field_name))
        if v is not None:
            raw[str(r.get("code"))] = v

    if not raw:
        return {}

    by_code: dict[str, float] = {}

    if industry_neutral:
        groups: dict[str, list[tuple[str, float]]] = {}
        for r in rows:
            code = str(r.get("code"))
            if code not in raw:
                continue
            ind = str(r.get("industry") or "未分类")
            groups.setdefault(ind, []).append((code, raw[code]))
        # 行业人数不足的并回全市场池，避免小组里 1 个人就永远 50 分
        leftover: list[tuple[str, float]] = []
        for ind, members in groups.items():
            if len(members) >= min_group_size:
                vals = sorted(v for _, v in members)
                for code, v in members:
                    by_code[code] = _midrank_percentile(vals, v)
            else:
                leftover.extend(members)
        if leftover:
            vals = sorted(v for _, v in leftover)
            for code, v in leftover:
                by_code[code] = _midrank_percentile(vals, v)
    else:
        vals = sorted(raw.values())
        for code, v in raw.items():
            by_code[code] = _midrank_percentile(vals, v)

    if direction == "low":
        return {c: 100.0 - p for c, p in by_code.items()}
    return by_code


def factor_quality(
    rows: Sequence[Row],
    scoring_cfg: Mapping[str, Any],
) -> dict[str, Any]:
    """因子层数据质量守卫（B2）：挑出「打了也白打」的坏因子，显式列出，绝不静默。

    两类判据（借 a-share-quant-sim 的 `amount=0` 教训——因子全体同值时，
    行业百分位会把它变成 50 分噪声，悄悄污染维度分）：
    - **方差趋零**：distinct / 非缺失 < `min_distinct_ratio`（默认 0.02，即 5000 只
      票里不到 100 个不同值——比如上游接口给全 0 的 amount）。按比率判断，
      小池子天然通过（2 只票里 1 个不同值 ratio=0.5，够不成「趋零」证据）。
    - **有效样本过少**：非缺失样本数 < 门槛。只在「真实池子」（≥ 50 只）上生效，
      门槛 = min(`min_factor_samples`（默认 30）, max(5, ceil(池子 × 5%)))；
      小池子（demo/单测）本身就没有统计意义，只查方差趋零。

    Args:
        rows: 候选行（与 score_pool 同一池子）。
        scoring_cfg: rules.json 的 scoring 节点。

    Returns:
        {"enabled", "min_factor_samples", "min_distinct_ratio", "pool",
         "dropped": [{field, reason, non_null, distinct, pool}], "fields": 全部参与判定的字段}
        `min_factor_samples` 为 None 表示池子太小、样本量守卫未启用。
    """
    dq = data_quality_cfg(scoring_cfg)
    pool_size = len(rows)
    eff_min: int | None = None
    if pool_size >= 50:
        eff_min = min(dq["min_factor_samples"], max(5, math.ceil(pool_size * 0.05)))
    fields: list[str] = []
    for dim in (scoring_cfg.get("dimensions") or {}).values():
        for metric in dim.get("metrics", []):
            f = str(metric["field"])
            if f not in fields:
                fields.append(f)

    dropped: list[dict[str, Any]] = []
    if dq["enabled"]:
        for fname in fields:
            vals: list[float] = []
            for r in rows:
                v = to_float((r.get("metrics") or {}).get(fname))
                if v is not None:
                    vals.append(v)
            if not vals:
                continue  # 全缺失由覆盖度/missing 逻辑处理，不算守卫的活
            reasons: list[str] = []
            if eff_min is not None and len(vals) < eff_min:
                reasons.append(f"有效样本 {len(vals)} < 门槛 {eff_min}")
            distinct = len(set(vals))
            ratio = distinct / len(vals)
            if ratio < dq["min_distinct_ratio"]:
                reasons.append(f"方差趋零（{distinct} 个不同取值 / {len(vals)} 个样本）")
            if reasons:
                dropped.append(
                    {
                        "field": fname,
                        "reason": "；".join(reasons),
                        "non_null": len(vals),
                        "distinct": distinct,
                        "pool": pool_size,
                    }
                )
    return {
        "enabled": dq["enabled"],
        "min_factor_samples": eff_min,
        "min_distinct_ratio": dq["min_distinct_ratio"],
        "pool": pool_size,
        "dropped": dropped,
        "fields": fields,
    }


def score_pool(
    rows: Sequence[Row],
    scoring_cfg: Mapping[str, Any],
    *,
    skip: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """对已通过排雷的候选池打分。

    Args:
        rows: 通过排雷的候选行列表（至少含 code）。
        scoring_cfg: rules.json 的 scoring 节点。
        skip: 被数据质量守卫判坏的指标字段（这些字段一律视为缺失）。

    Returns:
        每行一个 dict：code / score / coverage / dimensions / missing_metrics。
        维度分或综合分为 None 表示该维度无可用数据。
    """
    industry_neutral = bool(scoring_cfg.get("industry_neutral", True))
    min_group_size = int(scoring_cfg.get("min_group_size", 8))
    dims_cfg: Mapping[str, Mapping[str, Any]] = scoring_cfg.get("dimensions") or {}
    if not dims_cfg:
        raise RuleError("scoring.dimensions 为空")

    # 预计算每个指标的得分表：metric -> {code: score}
    metric_scores: dict[str, dict[str, float]] = {}
    for dim_name, dim in dims_cfg.items():
        for metric in dim.get("metrics", []):
            fname = str(metric["field"])
            if fname in metric_scores:
                # 同一指标出现在多个维度时复用，避免重复计算
                continue
            if fname in skip:
                metric_scores[fname] = {}
                continue
            metric_scores[fname] = _score_pool(
                rows, dim, metric, industry_neutral, min_group_size
            )

    total_weight = sum(float(d.get("weight", 1)) for d in dims_cfg.values()) or 1.0
    results: list[dict[str, Any]] = []

    for r in rows:
        code = str(r.get("code"))
        dim_scores: dict[str, float | None] = {}
        dim_weights: dict[str, float] = {}
        detail: dict[str, float | None] = {}
        missing_metrics: list[str] = []

        for dim_name, dim in dims_cfg.items():
            num = 0.0
            den = 0.0
            for metric in dim.get("metrics", []):
                fname = str(metric["field"])
                w = float(metric.get("weight", 1))
                sc = metric_scores.get(fname, {}).get(code)
                detail[fname] = round(sc, 2) if sc is not None else None
                if sc is None:
                    missing_metrics.append(fname)
                    continue
                num += w * sc
                den += w
            dim_scores[dim_name] = round(num / den, 2) if den > 0 else None
            dim_weights[dim_name] = float(dim.get("weight", 1))

        avail_weight = sum(
            dim_weights[d] for d, v in dim_scores.items() if v is not None
        )
        coverage = avail_weight / total_weight
        if avail_weight > 0:
            composite = sum(
                dim_weights[d] * v for d, v in dim_scores.items() if v is not None
            ) / avail_weight
        else:
            composite = None

        results.append(
            {
                "code": code,
                "score": round(composite, 2) if composite is not None else None,
                "coverage": round(coverage, 4),
                "dimensions": dim_scores,
                "metric_scores": detail,
                "missing_metrics": missing_metrics,
            }
        )
    return results


# ---------------------------------------------------------------------------
# 第三层：趋势过滤 + 汇总
# ---------------------------------------------------------------------------
def screen(
    rows: Sequence[Row],
    rules: Mapping[str, Any],
    as_of: date | str,
    *,
    require_trend: bool = False,
) -> dict[str, Any]:
    """跑完整三层流水线。

    Args:
        rows: 规范化候选行（每行必须有 code/name/metrics）。
        rules: rules.json 内容。
        as_of: 评估基准日（date 或 'YYYY-MM-DD'）。
        require_trend: 硬门禁模式下，年线字段缺失（没取到 K 线 / 不在粗排 top_k 内）
            是否按「不通过」剔除。默认 False（保留并打 `年线数据缺失` 标记，供只拿到
            粗排候选的阶段一使用）；正式出观察池/调仓/研究时必须传 True，否则没验证过
            趋势的股票会以「缺失=放行」混进候选池。

    Returns:
        含统计、剔除明细、入选清单（已按得分降序、截断 top_n）的结果字典。
    """
    as_of_date = parse_date(as_of)
    if as_of_date is None:
        raise RuleError(f"无法解析基准日: {as_of!r}")

    exclude_rules = list(rules.get("exclude", []))
    scoring_cfg: Mapping[str, Any] = rules.get("scoring", {})
    trend_cfg: Mapping[str, Any] = rules.get("trend", {})
    out_cfg: Mapping[str, Any] = rules.get("output", {})

    # --- 第一层：排雷 ---
    survivors: list[Row] = []
    rejected: list[dict[str, Any]] = []
    exclusion_counts: dict[str, int] = {}
    missing_notes: dict[str, int] = {}

    for r in rows:
        violations, missing = check_exclusions(r, exclude_rules, as_of_date)
        for m in missing:
            missing_notes[m] = missing_notes.get(m, 0) + 1
        if violations:
            rejected.append(
                {"code": str(r.get("code")), "name": r.get("name"), "reasons": violations}
            )
            for v in violations:
                exclusion_counts[v] = exclusion_counts.get(v, 0) + 1
        else:
            survivors.append(r)

    # --- 第二层：打分（先过 B2 因子数据质量守卫，坏因子显式丢弃） ---
    data_quality = factor_quality(survivors, scoring_cfg)
    skip_fields = frozenset(d["field"] for d in data_quality["dropped"])
    scored = score_pool(survivors, scoring_cfg, skip=skip_fields)
    score_by_code = {s["code"]: s for s in scored}
    row_by_code = {str(r.get("code")): r for r in survivors}

    min_coverage = float(scoring_cfg.get("min_coverage", 0.7))
    trend_mode = str(trend_cfg.get("mode", "hard"))
    trend_field = str(trend_cfg.get("field", "close_to_ma250"))
    trend_min_ratio = float(trend_cfg.get("min_ratio", 0.97))
    trend_penalty = float(trend_cfg.get("penalty", 10.0))

    candidates: list[dict[str, Any]] = []
    for s in scored:
        code = s["code"]
        row = row_by_code[code]
        metrics = row.get("metrics") or {}
        flags: list[str] = []
        final = s["score"]

        if final is None:
            rejected.append({"code": code, "name": row.get("name"), "reasons": ["全部维度无数据"]})
            exclusion_counts["全部维度无数据"] = exclusion_counts.get("全部维度无数据", 0) + 1
            continue
        if s["coverage"] < min_coverage:
            rejected.append(
                {
                    "code": code,
                    "name": row.get("name"),
                    "reasons": [f"数据覆盖不足({s['coverage']:.0%}<{min_coverage:.0%})"],
                }
            )
            key = "数据覆盖不足"
            exclusion_counts[key] = exclusion_counts.get(key, 0) + 1
            continue

        ratio = to_float(metrics.get(trend_field))
        if ratio is None:
            if require_trend and trend_mode == "hard":
                # 硬门禁缺数据 = 无法证明「站上年线」：不能当作放行（否则粗排 top_k 之外、
                # 或 K 线抓取失败的股票会绕过趋势闸门进入观察池）
                rejected.append(
                    {
                        "code": code,
                        "name": row.get("name"),
                        "reasons": ["趋势未验证(无年线数据)"],
                    }
                )
                key = "趋势未验证(无年线数据)"
                exclusion_counts[key] = exclusion_counts.get(key, 0) + 1
                continue
            flags.append("年线数据缺失")
            missing_notes["trend"] = missing_notes.get("trend", 0) + 1
        elif ratio < trend_min_ratio:
            if trend_mode == "hard":
                rejected.append(
                    {
                        "code": code,
                        "name": row.get("name"),
                        "reasons": [
                            f"趋势过滤(收盘/年线={ratio:.2f}<{trend_min_ratio:.2f})"
                        ],
                    }
                )
                key = "趋势过滤(跌破年线)"
                exclusion_counts[key] = exclusion_counts.get(key, 0) + 1
                continue
            final = max(0.0, final - trend_penalty)
            flags.append("跌破年线(扣分)")

        candidates.append(
            {
                "code": code,
                "name": row.get("name"),
                "industry": row.get("industry"),
                "score": round(float(final), 2),
                "coverage": s["coverage"],
                "dimensions": s["dimensions"],
                "missing_metrics": s["missing_metrics"],
                "flags": flags,
                "metrics": dict(metrics),
                "listed_date": row.get("listed_date"),
                "as_of": as_of_date.isoformat(),
            }
        )

    candidates.sort(key=lambda x: (-x["score"], x["code"]))
    top_n = int(out_cfg.get("top_n", 30))
    min_score = float(out_cfg.get("min_score", 0))
    picked = [c for c in candidates if c["score"] >= min_score][:top_n]

    return {
        "as_of": as_of_date.isoformat(),
        "stats": {
            "input": len(rows),
            "rejected": len(rejected),
            "scored": len(candidates),
            "picked": len(picked),
        },
        "exclusion_counts": dict(
            sorted(exclusion_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        ),
        "missing_notes": missing_notes,
        "data_quality": data_quality,
        "picked": picked,
        "candidates": candidates,
        "rejected": rejected,
    }
