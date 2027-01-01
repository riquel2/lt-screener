"""规则配置单一路径（B1）。

`config/rules.json` 是评分与进出规则的**唯一来源**；本模块负责：
1. 加载与 **schema 校验**——缺节点、维度/指标非法、权重非正、方向未知、
   趋势模式未知、输出参数非法，一律在加载时大声失败（RuleError），
   不允许「配置错了但跑出一份看似正常的结果」；
2. 规则参数的**唯一访问器**（weights / labels / trend / output / data_quality）——
   run / research / paper / eval / ui 全部从这里取参数，避免各自
   `rules.get(...)` 式的私有解析造成研究/账本规则漂移。

评分与筛选本身只有一条代码路径：`engine.screen()`（排雷 → 打分 → 趋势门禁），
paper 调仓、research 重算、eval 评测都吃它的输出；
`tests/test_rules.py` 里有静态守卫，谁绕开它就会被测试抓出来。

纯标准库、不联网。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

DEFAULT_RULES_PATH = Path(__file__).resolve().parent.parent.parent / "config" / "rules.json"

_TREND_MODES = {"hard", "soft"}
_DIRECTIONS = {"high", "low"}


class RuleError(ValueError):
    """配置文件非法（缺字段、未知比较符/方向、权重非正等）。"""


def _validate(cfg: Mapping[str, Any], source: str) -> None:
    """rules.json 的结构校验；发现任何一处非法即抛 RuleError（收集全部问题再抛）。"""
    problems: list[str] = []

    for key in ("exclude", "scoring", "trend", "output"):
        if key not in cfg:
            problems.append(f"缺少节点 {key}")
    if problems:
        raise RuleError(f"规则文件非法（{source}）： " + "；".join(problems))

    scoring = cfg["scoring"]
    if not isinstance(scoring, Mapping):
        raise RuleError(f"规则文件非法（{source}）： scoring 不是对象")
    dims = scoring.get("dimensions") or {}
    if not dims:
        problems.append("scoring.dimensions 为空")
    for dim_name, dim in dims.items():
        if not isinstance(dim, Mapping):
            problems.append(f"维度 {dim_name} 不是对象")
            continue
        w = dim.get("weight", 1)
        if not isinstance(w, (int, float)) or isinstance(w, bool) or float(w) <= 0:
            problems.append(f"维度 {dim_name} 的 weight 必须为正数（当前 {w!r}）")
        metrics = dim.get("metrics") or []
        if not metrics:
            problems.append(f"维度 {dim_name} 没有任何指标")
        for i, m in enumerate(metrics):
            if not isinstance(m, Mapping) or not str(m.get("field") or "").strip():
                problems.append(f"维度 {dim_name} 第 {i} 个指标缺少 field")
            mw = m.get("weight", 1)
            if not isinstance(mw, (int, float)) or isinstance(mw, bool) or float(mw) <= 0:
                problems.append(f"维度 {dim_name} 第 {i} 个指标的 weight 必须为正数（当前 {mw!r}）")
            d = str(m.get("direction") or "high")
            if d not in _DIRECTIONS:
                problems.append(f"维度 {dim_name} 第 {i} 个指标 direction 非法（{d!r}，只允许 high/low）")

    trend = cfg["trend"]
    if not isinstance(trend, Mapping):
        problems.append("trend 不是对象")
    else:
        mode = str(trend.get("mode") or "hard")
        if mode not in _TREND_MODES:
            problems.append(f"trend.mode 非法（{mode!r}，只允许 hard/soft）")
        if not str(trend.get("field") or "close_to_ma250").strip():
            problems.append("trend.field 为空")

    out = cfg["output"]
    if not isinstance(out, Mapping):
        problems.append("output 不是对象")
    else:
        top_n = out.get("top_n", 30)
        if not isinstance(top_n, int) or isinstance(top_n, bool) or top_n < 1:
            problems.append(f"output.top_n 必须是正整数（当前 {top_n!r}）")
        min_score = out.get("min_score", 0)
        if not isinstance(min_score, (int, float)) or isinstance(min_score, bool) or float(min_score) < 0:
            problems.append(f"output.min_score 不能为负（当前 {min_score!r}）")

    if problems:
        raise RuleError(f"规则文件非法（{source}）： " + "；".join(problems))


def load_rules(path: str | Path = DEFAULT_RULES_PATH) -> dict[str, Any]:
    """读取并校验 rules.json（唯一入口；engine 与各消费方都从这里拿规则）。

    Args:
        path: rules.json 路径，缺省 `config/rules.json`。

    Returns:
        解析后的配置字典。

    Raises:
        RuleError: 不是合法 JSON，或 schema 校验失败（问题会一次性列全）。
    """
    p = Path(path)
    try:
        cfg = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RuleError(f"规则文件不是合法 JSON: {p}: {exc}") from exc
    if not isinstance(cfg, dict):
        raise RuleError(f"规则文件顶层必须是对象: {p}")
    _validate(cfg, str(p))
    return cfg


# ---------------------------------------------------------------------------
# 唯一访问器：所有消费方从这里取参数，不自己 dig rules dict
# ---------------------------------------------------------------------------
def scoring_cfg(rules: Mapping[str, Any]) -> Mapping[str, Any]:
    """scoring 节点（保证返回 Mapping）。"""
    node = rules.get("scoring")
    return node if isinstance(node, Mapping) else {}


def dimensions(rules: Mapping[str, Any]) -> Mapping[str, Mapping[str, Any]]:
    """四维配置 {维度key: {label, weight, metrics}}。"""
    dims = scoring_cfg(rules).get("dimensions")
    return dims if isinstance(dims, Mapping) else {}


def weights(rules: Mapping[str, Any]) -> dict[str, float]:
    """维度权重 {维度key: weight}（research 的随机基线 / DSR / PBO 与 run 用同一份）。"""
    return {k: float(v.get("weight", 1)) for k, v in dimensions(rules).items()}


def labels(rules: Mapping[str, Any]) -> dict[str, str]:
    """维度中文名 {维度key: label}（缺省回退维度 key）。"""
    return {k: str(v.get("label") or k) for k, v in dimensions(rules).items()}


def min_coverage(rules: Mapping[str, Any]) -> float:
    """维度权重覆盖度门槛（低于即剔除该票）。"""
    return float(scoring_cfg(rules).get("min_coverage", 0.7))


def trend_cfg(rules: Mapping[str, Any]) -> dict[str, Any]:
    """趋势门禁参数 {mode, field, min_ratio, penalty}（缺省与 rules.json v3 对齐）。"""
    node = rules.get("trend")
    node = node if isinstance(node, Mapping) else {}
    return {
        "mode": str(node.get("mode") or "hard"),
        "field": str(node.get("field") or "close_to_ma250"),
        "min_ratio": float(node.get("min_ratio", 0.97)),
        "penalty": float(node.get("penalty", 10.0)),
    }


def output_cfg(rules: Mapping[str, Any]) -> dict[str, Any]:
    """输出参数 {top_n, min_score}（观察池截断与最低分，进池规则单一路径）。"""
    node = rules.get("output")
    node = node if isinstance(node, Mapping) else {}
    return {
        "top_n": int(node.get("top_n", 30)),
        "min_score": float(node.get("min_score", 0)),
    }


def data_quality_cfg(scoring: Mapping[str, Any]) -> dict[str, Any]:
    """因子层数据质量守卫参数（B2）；入参是 rules.json 的 scoring 节点。

    - ``enabled``：守卫开关（默认开）；
    - ``min_factor_samples``：单个指标的最少有效样本；只在 ≥50 只的真实池子上生效
      （门槛 = min(该值, max(5, 池子×5%))），小池子（demo/单测）只查方差趋零；
    - ``min_distinct_ratio``：不同取值数 / 有效样本数 低于它视为「方差趋零」
      （a-share-quant-sim 的教训：amount=0 让因子全体同值 → 百分位变成静默噪声）；
      按比率判断，小池子天然通过。

    Returns:
        {"enabled", "min_factor_samples", "min_distinct_ratio"}。
    """
    node = scoring.get("data_quality")
    node = node if isinstance(node, Mapping) else {}
    return {
        "enabled": bool(node.get("enabled", True)),
        "min_factor_samples": int(node.get("min_factor_samples", 30)),
        "min_distinct_ratio": float(node.get("min_distinct_ratio", 0.02)),
    }
