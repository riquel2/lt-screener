"""离线可视化看板：把本地输出聚合成**单文件** HTML（`out/ui/index.html`）。

设计约束：
- **单文件、零外部请求**：CSS / JS / 数据全部内嵌，双击即可打开（file:// 可用，断网可用）；
- **只读**：不写数据库，只读 `out/` 与 `data/` 下已有产物（结果 JSON、账本库、公告 JSON、抽样计划）；
- **保真**：展示口径与 `report.py` / `paper.py` / `announcements.py` 一致，不另造指标；
- **无数据不伪造**：账本 / 公告 / 研究产物缺失时给出空状态与生成命令，不编占位数字。

数据来源（全部可选，除 result.json 必需）：
    out/<日期>/result.json          观察池结果（run / score 产出）
    data/paper.db                   模拟账本（account / positions / trades / nav / events / lots）
    out/alerts/alerts_latest.json   公告风险分（alerts 产出）
    out/research/样本日计划.json     事前抽样计划与进度（sample-plan 产出）
"""

from __future__ import annotations

import html
import json
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

UI_SCHEMA = 1
OUT_SUBDIR = "ui"
INDEX_NAME = "index.html"


class UIError(RuntimeError):
    """看板生成失败（缺结果文件、日期不存在、JSON 损坏等）。"""


# 规则文件读不到时的兜底维度（与 config/rules.json v3 对齐）
_DIM_FALLBACK: tuple[tuple[str, str, float], ...] = (
    ("quality", "质量/护城河", 30.0),
    ("growth", "成长性", 25.0),
    ("valuation", "估值水位", 30.0),
    ("shareholder", "股东回报", 15.0),
)

_MISSING_LABELS: dict[str, str] = {
    "cash_divergence": "现金流数据缺失",
    "neg_roe": "ROE 缺失",
    "listed": "上市日期缺失",
    "debt": "资产负债率缺失",
    "trend": "年线未补齐（粗排候选之外）",
}


# ---------------------------------------------------------------------------
# 读取各个产物
# ---------------------------------------------------------------------------
def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def find_result(out_dir: str | Path, on_date: str | None = None) -> Path:
    """定位观察池 result.json；未指定日期时取最新一个日期目录。

    Args:
        out_dir: 输出根目录（其下是 `<YYYY-MM-DD>/result.json`）。
        on_date: 指定基准日；缺省取目录名字典序最大的合法日期目录。

    Returns:
        result.json 的路径。

    Raises:
        UIError: 指定日期没有结果，或目录下没有任何结果文件。
    """
    root = Path(out_dir)
    if on_date:
        p = root / str(on_date) / "result.json"
        if not p.exists():
            raise UIError(f"没有 {on_date} 的结果文件：{p}")
        return p
    cands = [
        p
        for p in root.glob("*/result.json")
        if len(p.parent.name) == 10 and p.parent.name[4] == "-" and p.parent.name[:4].isdigit()
    ]
    if not cands:
        raise UIError(f"{root} 下没有 <YYYY-MM-DD>/result.json；请先运行 run 或 score 产出观察池结果")
    return sorted(cands, key=lambda p: p.parent.name)[-1]


def _load_dims(rules_path: str | Path | None, picked: list[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """读规则的维度标签/权重；规则缺失时按数据里出现过的维度兜底。"""
    rules: Mapping[str, Any] | None = None
    if rules_path:
        try:
            raw = json.loads(Path(rules_path).read_text(encoding="utf-8"))
            rules = raw if isinstance(raw, Mapping) else None
        except (OSError, ValueError):
            rules = None
    dims: list[dict[str, Any]] = []
    seen: set[str] = set()
    if rules:
        cfg = (rules.get("scoring") or {}).get("dimensions") or {}
        for key, spec in cfg.items():
            spec = spec if isinstance(spec, Mapping) else {}
            dims.append({"key": str(key), "label": str(spec.get("label") or key), "weight": float(spec.get("weight") or 0)})
            seen.add(str(key))
    for key, label, weight in _DIM_FALLBACK:
        if key in seen:
            continue
        has = any(key in (p.get("dimensions") or {}) for p in picked)
        if has or not dims:
            dims.append({"key": key, "label": label, "weight": weight})
            seen.add(key)
    for p in picked:
        for key in (p.get("dimensions") or {}):
            if key not in seen:
                dims.append({"key": key, "label": key, "weight": 0.0})
                seen.add(key)
    meta = rules.get("meta") if isinstance(rules, Mapping) else None
    rules_meta = dict(meta) if isinstance(meta, Mapping) else {}
    return dims, rules_meta


def _load_ledger(path: str | Path | None) -> dict[str, Any] | None:
    """读模拟账本；文件不存在、无账户或读取失败返回 None（界面展示空状态）。"""
    if not path:
        return None
    p = Path(path)
    if not p.exists():
        return None
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(p))
        conn.row_factory = sqlite3.Row
        acct = conn.execute("SELECT * FROM account WHERE id = 1").fetchone()
        if acct is None:
            return None
        positions = [dict(r) for r in conn.execute("SELECT * FROM positions").fetchall()]
        trades = [dict(r) for r in conn.execute("SELECT * FROM trades ORDER BY date DESC, id DESC LIMIT 60").fetchall()]
        nav = [dict(r) for r in conn.execute("SELECT * FROM nav ORDER BY date").fetchall()]
        events = [dict(r) for r in conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT 30").fetchall()]
        n_trades = int(conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0])
        n_lots = int(conn.execute("SELECT COUNT(*) FROM lots").fetchone()[0])
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            conn.close()

    cash = float(acct["cash"] or 0.0)
    initial = float(acct["initial_capital"] or 0.0)
    pos_out: list[dict[str, Any]] = []
    market_value = 0.0
    for row in positions:
        qty = int(row["qty"] or 0)
        cost = float(row["avg_cost"] or 0.0)
        last = float(row["last_price"] or 0.0)
        mv = qty * last
        market_value += mv
        pnl = (last - cost) * qty
        pos_out.append(
            {
                "code": str(row["code"]),
                "name": str(row.get("name") or ""),
                "qty": qty,
                "avg_cost": round(cost, 4),
                "last_price": round(last, 2) if row.get("last_price") is not None else None,
                "last_price_date": row.get("last_price_date"),
                "opened_date": row.get("opened_date"),
                "market_value": round(mv, 2),
                "pnl": round(pnl, 2),
                "pnl_pct": round((last / cost - 1.0) * 100.0, 2) if cost > 0 else None,
            }
        )
    equity = cash + market_value
    for item in pos_out:
        item["weight"] = round(item["market_value"] / equity * 100.0, 2) if equity > 0 else None
    pos_out.sort(key=lambda x: x["market_value"], reverse=True)

    nav_out: list[dict[str, Any]] = []
    for r in nav:
        bench_raw = r.get("benchmark")
        bench: Any = None
        if isinstance(bench_raw, str) and bench_raw:
            try:
                bench = json.loads(bench_raw)
            except ValueError:
                bench = None
        nav_out.append(
            {
                "date": str(r["date"]),
                "equity": round(float(r["equity"] or 0.0), 2),
                "cash": round(float(r["cash"] or 0.0), 2),
                "market_value": round(float(r["market_value"] or 0.0), 2),
                "nav": round(float(r["nav"] or 0.0), 6),
                "positions_count": int(r["positions_count"] or 0),
                "benchmark": bench,
                "price_basis": r.get("price_basis"),
                "signal_date": r.get("signal_date"),
            }
        )

    return {
        "summary": {
            "initial": round(initial, 2),
            "cash": round(cash, 2),
            "market_value": round(market_value, 2),
            "equity": round(equity, 2),
            "pnl": round(equity - initial, 2),
            "pnl_pct": round((equity / initial - 1.0) * 100.0, 2) if initial > 0 else None,
            "nav": nav_out[-1]["nav"] if nav_out else (round(equity / initial, 6) if initial > 0 else None),
            "nav_days": len(nav_out),
            "last_nav_date": nav_out[-1]["date"] if nav_out else None,
            "positions_count": len(pos_out),
            "trades_count": n_trades,
            "lots_count": n_lots,
            "opened_date": acct["opened_date"],
        },
        "positions": pos_out,
        "trades": trades,
        "nav": nav_out,
        "events": events,
    }


def _load_alerts(path: str | Path | None) -> dict[str, Any] | None:
    """读 alerts_latest.json；缺失 / 损坏 / schema 不符返回 None。"""
    if not path:
        return None
    p = Path(path)
    if not p.exists():
        return None
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, Mapping) or int(raw.get("schema") or 0) != 1:
        return None
    scores: list[dict[str, Any]] = []
    for code, spec in (raw.get("scores") or {}).items():
        if not isinstance(spec, Mapping):
            continue
        items = [dict(it) for it in (spec.get("items") or []) if isinstance(it, Mapping)][:5]
        scores.append(
            {
                "code": str(code),
                "name": str(spec.get("name") or ""),
                "score": float(spec.get("score") or 0.0),
                "n_hits": int(spec.get("n_hits") or 0),
                "top_category": str(spec.get("top_category") or ""),
                "top_severity": float(spec.get("top_severity") or 0.0),
                "last_date": str(spec.get("last_date") or ""),
                "items": items,
            }
        )
    scores.sort(key=lambda x: x["score"], reverse=True)
    hits: list[dict[str, Any]] = []
    for h in raw.get("hits") or []:
        if not isinstance(h, Mapping):
            continue
        hits.append(
            {
                "code": str(h.get("code") or ""),
                "name": str(h.get("name") or ""),
                "date": str(h.get("date") or ""),
                "risk_category": str(h.get("risk_category") or ""),
                "title": str(h.get("title") or ""),
                "url": str(h.get("url") or ""),
                "matched": [str(x) for x in (h.get("matched") or [])],
            }
        )
    hits.sort(key=lambda x: (x["date"], x["code"]), reverse=True)
    meta = raw.get("meta") if isinstance(raw.get("meta"), Mapping) else {}
    codes_raw = raw.get("codes")
    return {
        "as_of": raw.get("as_of"),
        "generated_at": raw.get("generated_at"),
        "tau_days": float(raw.get("tau_days") or 14.0),
        "threshold": float(raw.get("threshold") or 0.5),
        "n_announcements": int(raw.get("n_announcements") or 0),
        "n_hits": int(raw.get("n_hits") or 0),
        "n_codes": int(meta.get("codes") or (len(codes_raw) if isinstance(codes_raw, list) else 0)),
        "window": str(meta.get("window") or ""),
        "high_risk_codes": [str(c) for c in (raw.get("high_risk_codes") or [])],
        "scores": scores,
        "hits": hits,
    }


def _load_research(plan_path: str | Path | None, dims: list[dict[str, Any]]) -> dict[str, Any] | None:
    """读 `out/research/样本日计划.json`，并算出八项检验当前的样本门槛状态。"""
    if not plan_path:
        return None
    p = Path(plan_path)
    if not p.exists():
        return None
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, Mapping) or not isinstance(raw.get("plan"), Mapping):
        return None
    plan = raw["plan"]
    resolved = raw.get("resolved") if isinstance(raw.get("resolved"), Mapping) else {}
    horizons_cfg = plan.get("horizons") if isinstance(plan.get("horizons"), Mapping) else {}
    if not horizons_cfg:
        return None
    snap = [str(d) for d in (raw.get("snapshot_dates") or [])]
    snap_set = set(snap)

    n_trials = raw.get("n_trials")
    if not n_trials:
        n_trials = (len(dims) + 1) * len(horizons_cfg)
    n_trials = int(n_trials) if n_trials else None

    goal: int | None = None
    if n_trials:
        try:
            from . import sampling

            goal = int(sampling.required_n(0.05, 0.08, m=n_trials))
        except Exception:  # 估不出目标不影响其余渲染
            goal = None

    h_keys = sorted(horizons_cfg, key=lambda x: int(x))
    horizons: list[dict[str, Any]] = []
    for idx, h in enumerate(h_keys):
        spec = horizons_cfg.get(h) if isinstance(horizons_cfg.get(h), Mapping) else {}
        ds = [str(d) for d in (resolved.get(h) or resolved.get(str(h)) or [])]
        stored = sum(1 for d in ds if d in snap_set)
        horizons.append(
            {
                "h": str(h),
                "label": f"S{h}",
                "step": spec.get("step"),
                "offset": spec.get("offset"),
                "planned": len(ds),
                "stored": stored,
                "first": ds[0] if ds else None,
                "last": ds[-1] if ds else None,
                "role": "主终点" if idx == 0 else "次要终点",
            }
        )

    n = len(snap)
    gap10 = max(0, 10 - n)
    year_cnt = len({d[:4] for d in snap})
    gap_phase = max(0, 20 - n)
    gates: list[dict[str, Any]] = []

    def gate(key: str, name: str, need: str, ready: bool, detail: str) -> None:
        gates.append({"key": key, "name": name, "need": need, "ready": bool(ready), "detail": detail})

    gate(
        "ic",
        "rank IC（综合 + 四维 × horizon）",
        "≥ 10 个截面日",
        gap10 == 0,
        f"已有 {n} 个快照日，还需 {gap10} 个交易日" if gap10 else f"已有 {n} 个快照日，可运行 research 出数",
    )
    gate(
        "random",
        "随机参数基线（30 组权重）",
        "≥ 10 个截面日",
        gap10 == 0,
        f"已有 {n} 个快照日，还需 {gap10} 个交易日" if gap10 else "样本门槛已满足，可运行 research 出数",
    )
    gate(
        "tail",
        "尾部超额（Top-N vs 其余股票）",
        "≥ 10 个走完窗口的截面日",
        gap10 == 0,
        f"已有 {n} 个快照日，还需 {gap10} 个交易日" if gap10 else "样本门槛已满足，可运行 research 出数",
    )
    gate(
        "dsr",
        "DSR（Deflated Sharpe，多重检验打折）",
        "≥ 10 个快照日（M = 1 + 随机权重）",
        gap10 == 0,
        f"已有 {n} 个快照日，还需 {gap10} 个交易日" if gap10 else "样本门槛已满足，可运行 research 出数",
    )
    gate(
        "pbo",
        "PBO（CSCV 16 块对称交叉验证）",
        "≥ 32 个走完窗口的截面日（16 块 × 每块 ≥ 2 期）",
        n >= 32,
        f"已有 {n} 个快照日，还需 {32 - n} 个交易日" if n < 32 else "样本门槛已满足，可运行 research 出数",
    )
    gate(
        "subperiod",
        "子区间稳健性（按年度切分）",
        "≥ 2 个完整年度（每年度 ≥ 8 期）",
        year_cnt >= 2 and n >= 16,
        f"已有 {n} 个快照日 / {year_cnt} 个年度，还需 ≥2 个年度各 ≥8 期" if not (year_cnt >= 2 and n >= 16)
        else "样本门槛已满足，可运行 research 出数",
    )
    gate(
        "train_hold",
        "训练/持有切分（前半寻优 → 后半盲测）",
        "≥ 12 期（训练/持有各 ≥ 6 期）",
        n >= 12,
        f"已有 {n} 个快照日，还需 {12 - n} 期" if n < 12 else "样本门槛已满足，可运行 research 出数",
    )
    gate(
        "kendall",
        "Kendall W 跨期排名一致性",
        "≥ 3 年期（每期 ≥ 5 只）",
        year_cnt >= 3,
        f"已有 {year_cnt} 个年度截面，至少需要 3 期" if year_cnt < 3 else f"已有 {year_cnt} 个年度截面",
    )
    gate(
        "phase",
        "调仓相位敏感性",
        "≥ 20 个交易日（4 个 5 日周期）",
        gap_phase == 0,
        f"已有 {n} 个快照日，还需 {gap_phase} 个交易日" if gap_phase else "样本门槛已满足，可运行 research 出数",
    )

    return {
        "anchor": plan.get("anchor"),
        "grid": plan.get("grid"),
        "seed": plan.get("seed"),
        "n_trials": n_trials,
        "goal": goal,
        "goal_note": "独立截面目标 = sampling.required_n(IC=0.05, sd=0.08, m=n_trials)（功效 80%，双侧 Bonferroni）；"
        "目标只能靠拉长时间累积，不能靠加密运行。",
        "generated_at": raw.get("generated_at"),
        "calendar": raw.get("calendar") if isinstance(raw.get("calendar"), Mapping) else {},
        "snapshots": {"n": n, "dates": sorted(snap)[:12]},
        "horizons": horizons,
        "gates": gates,
    }


# ---------------------------------------------------------------------------
# 聚合
# ---------------------------------------------------------------------------
def collect(
    *,
    out_dir: str | Path,
    date: str | None = None,
    ledger: str | Path | None = None,
    alerts: str | Path | None = None,
    plan: str | Path | None = None,
    rules: str | Path | None = None,
) -> dict[str, Any]:
    """把看板需要的全部数据聚合成一个可 JSON 序列化的 payload。

    Args:
        out_dir: 输出根目录（读 `<date>/result.json` 与默认的 alerts/plan 产物）。
        date: 基准日；缺省取最新。
        ledger: 账本库路径（默认 `<项目>/data/paper.db`）；不存在则为 None。
        alerts: alerts JSON 路径（默认 `<out>/alerts/alerts_latest.json`）。
        plan: 抽样计划 JSON 路径（默认 `<out>/research/样本日计划.json`）。
        rules: 规则文件（读维度标签与权重；缺失时兜底）。

    Returns:
        看板 payload（schema=UI_SCHEMA）。

    Raises:
        UIError: 缺结果文件或结果 JSON 无法解析。
    """
    out_root = Path(out_dir)
    result_path = find_result(out_root, date)
    try:
        raw = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UIError(f"结果文件无法解析：{result_path}（{exc}）") from exc
    if not isinstance(raw, Mapping) or not isinstance(raw.get("result"), Mapping):
        raise UIError(f"结果文件缺少 result 字段：{result_path}")
    res = raw["result"]
    meta = raw.get("meta") if isinstance(raw.get("meta"), Mapping) else {}
    as_of = str(res.get("as_of") or result_path.parent.name)

    picked_raw = [p for p in (res.get("picked") or []) if isinstance(p, Mapping)]
    picked_sorted = sorted(picked_raw, key=lambda x: float(x.get("score") or 0.0), reverse=True)
    dims, rules_meta = _load_dims(rules, picked_sorted)

    picked: list[dict[str, Any]] = []
    for i, p in enumerate(picked_sorted, start=1):
        dim_vals = p.get("dimensions") if isinstance(p.get("dimensions"), Mapping) else {}
        picked.append(
            {
                "rank": i,
                "code": str(p.get("code") or ""),
                "name": str(p.get("name") or ""),
                "industry": str(p.get("industry") or ""),
                "score": round(float(p.get("score") or 0.0), 2),
                "coverage": p.get("coverage"),
                "dimensions": {d["key"]: dim_vals.get(d["key"]) for d in dims if d["key"] in dim_vals},
                "metrics": dict(p.get("metrics") or {}),
                "flags": [str(x) for x in (p.get("flags") or [])],
                "missing_metrics": [str(x) for x in (p.get("missing_metrics") or [])],
            }
        )

    stats_raw = res.get("stats") if isinstance(res.get("stats"), Mapping) else {}
    input_n = int(stats_raw.get("input") or 0)
    picked_n = int(stats_raw.get("picked") or len(picked))
    scored_n = int(stats_raw.get("scored") or 0)
    rejected_n = int(stats_raw.get("rejected") or max(0, input_n - scored_n))
    scores = [p["score"] for p in picked]
    avg_score = round(sum(scores) / len(scores), 2) if scores else None
    industries = {p["industry"] for p in picked if p["industry"]}

    exclusions: list[dict[str, Any]] = []
    excl_raw = res.get("exclusion_counts") if isinstance(res.get("exclusion_counts"), Mapping) else {}
    for reason, count in excl_raw.items():
        try:
            c = int(count)
        except (TypeError, ValueError):
            continue
        exclusions.append(
            {"reason": str(reason), "count": c, "share": round(c / input_n * 100.0, 2) if input_n else None}
        )
    exclusions.sort(key=lambda x: x["count"], reverse=True)

    missing: list[dict[str, Any]] = []
    notes_raw = res.get("missing_notes") if isinstance(res.get("missing_notes"), Mapping) else {}
    for key, count in sorted(notes_raw.items(), key=lambda kv: -int(kv[1] or 0)):
        try:
            c = int(count)
        except (TypeError, ValueError):
            continue
        missing.append({"key": str(key), "label": _MISSING_LABELS.get(str(key), str(key)), "count": c})

    alerts_path = Path(alerts) if alerts else out_root / "alerts" / "alerts_latest.json"
    plan_path = Path(plan) if plan else out_root / "research" / "样本日计划.json"

    return {
        "schema": UI_SCHEMA,
        "date": as_of,
        "built_at": _now(),
        "meta": {
            # 不嵌入 meta.source 的绝对路径：产物可能在 CI 里被提交到仓库
            "version": meta.get("version"),
            "generated_at": meta.get("generated_at"),
            # 盘中预演的报告（`run --dry-run`）source 以「盘中预演」开头：页面要给显著提示
            "preview": "盘中预演" in str(meta.get("source") or ""),
        },
        "rules_meta": rules_meta,
        "dims": dims,
        "stats": {
            "input": input_n,
            "rejected": rejected_n,
            "scored": scored_n,
            "picked": picked_n,
            "avg_score": avg_score,
            "industries": len(industries),
        },
        "picked": picked,
        "exclusions": exclusions,
        "missing_notes": missing,
        "ledger": _load_ledger(ledger),
        "alerts": _load_alerts(alerts_path),
        "research": _load_research(plan_path, dims),
    }


# ---------------------------------------------------------------------------
# 渲染
# ---------------------------------------------------------------------------
def _embed_json(obj: Any) -> str:
    """安全嵌入 <script>：把 `<` 转成 \\u003c，避免 `</script>` 提前闭合脚本块。"""
    text = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return text.replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def build_html(payload: Mapping[str, Any]) -> str:
    """把 payload 渲染成单文件 HTML 文本（不落盘，便于测试）。"""
    as_of = str(payload.get("date") or "")
    built = str(payload.get("built_at") or "")
    preview = bool((payload.get("meta") or {}).get("preview"))
    title = f"中长期选股台 · 观察池看板 · {as_of}"
    return (
        _TEMPLATE.replace("%%TITLE%%", html.escape(title))
        .replace("%%DATE%%", html.escape(as_of))
        .replace("%%BUILT%%", html.escape(built))
        .replace("%%PREVIEW%%", '<span class="pill warn">盘中预演 · 未收盘</span>' if preview else "")
        .replace("%%DATA%%", _embed_json(payload))
    )


def generate(
    *,
    out_dir: str | Path,
    date: str | None = None,
    ledger: str | Path | None = None,
    alerts: str | Path | None = None,
    plan: str | Path | None = None,
    rules: str | Path | None = None,
) -> tuple[Path, dict[str, Any]]:
    """聚合数据并写出 `<out_dir>/ui/index.html`。

    Returns:
        (写入的文件路径, payload)。

    Raises:
        UIError: 同 collect()。
    """
    payload = collect(out_dir=out_dir, date=date, ledger=ledger, alerts=alerts, plan=plan, rules=rules)
    page = build_html(payload)
    target = Path(out_dir) / OUT_SUBDIR / INDEX_NAME
    target.parent.mkdir(parents=True, exist_ok=True)
    # 基金看板同步到同目录：顶部「基金看板」页签用相对路径跳转，file:// 与 Pages 均可点开。
    fund_src = Path(out_dir).resolve().parent / "fund_poc" / "out" / "fund_dashboard.html"
    if fund_src.is_file():
        fund_dst = target.parent / "fund_dashboard.html"
        if not fund_dst.is_file() or fund_dst.stat().st_size != fund_src.stat().st_size:
            shutil.copy2(fund_src, fund_dst)
    target.write_text(page, encoding="utf-8")
    return target, payload


# ---------------------------------------------------------------------------
# 页面模板（占位符用 str.replace 填充，避免 f-string 与 CSS/JS 花括号冲突）
# ---------------------------------------------------------------------------
_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>%%TITLE%%</title>
<style>
  :root{
    --bg:#f4f5f8; --surface:#ffffff; --surface-2:#fafbfc; --ink:#101828; --sub:#5f6b7d; --muted:#98a2b3;
    --line:#e4e7ec; --line-2:#eef0f4; --accent:#2d4fdb; --accent-soft:#edf1ff;
    --up:#d92d20; --down:#0f9d70; --warn:#b54708; --warn-soft:#fff4e5;
    --radius:16px; --shadow:0 1px 2px rgba(16,24,40,.04), 0 4px 12px rgba(16,24,40,.04);
  }
  *{box-sizing:border-box}
  html{-webkit-text-size-adjust:100%}
  body{margin:0;background:var(--bg);color:var(--ink);font-size:14px;line-height:1.55;
    font-family:"PingFang SC","Microsoft YaHei","Noto Sans SC",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;}
  button,input,select{font:inherit}
  code{font-family:ui-monospace,SFMono-Regular,Consolas,"Liberation Mono",monospace;font-size:12.5px;
    background:#f1f3f7;border-radius:5px;padding:1px 5px;color:#344054}
  a{color:var(--accent);text-decoration:none}
  a:hover{text-decoration:underline}
  .sr-only{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap;border:0}
  .wrap{max-width:1280px;margin:0 auto;padding:22px 22px 56px}
  .top{display:flex;flex-wrap:wrap;gap:14px;align-items:center;justify-content:space-between}
  .brand{display:flex;align-items:center;gap:12px;min-width:0}
  .logo{width:42px;height:42px;border-radius:12px;flex:none;display:grid;place-items:center;
    background:linear-gradient(135deg,#3f63f0,#1f3fc4);color:#fff;font-weight:700;font-size:19px;
    box-shadow:0 4px 10px rgba(45,79,219,.28)}
  h1{font-size:19px;margin:0;letter-spacing:.2px}
  .sub{margin:2px 0 0;color:var(--sub);font-size:12.5px}
  .top-meta{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
  .pill{background:var(--accent-soft);color:var(--accent);font-weight:600;font-size:12.5px;padding:5px 12px;border-radius:999px;white-space:nowrap}
  .pill.warn{background:var(--warn-soft);color:var(--warn)}
  .built{color:var(--sub);font-size:12px}
  .tabs{display:flex;gap:4px;margin:18px 0 16px;border-bottom:1px solid var(--line);overflow-x:auto;scrollbar-width:none}
  .tabs::-webkit-scrollbar{display:none}
  .tab{appearance:none;border:0;background:transparent;padding:10px 14px 11px;color:var(--sub);font-size:14px;font-weight:500;
    cursor:pointer;border-bottom:2px solid transparent;margin-bottom:-1px;white-space:nowrap;border-radius:8px 8px 0 0}
  .tab:hover{color:var(--ink);background:#eef1f6}
  .tab[aria-selected="true"]{color:var(--accent);border-bottom-color:var(--accent);font-weight:600}
  /* 跨看板链接：样式与页签一致，但不带 role="tab"，不进入面板切换脚本 */
  a.tab-link{margin-left:auto;text-decoration:none;color:var(--accent);white-space:nowrap}
  .tab:focus-visible,tbody tr:focus-visible,a:focus-visible,input:focus-visible,select:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
  .panel[hidden]{display:none}
  .stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin-bottom:14px}
  .stat{background:var(--surface);border:1px solid var(--line);border-radius:14px;padding:14px 16px;box-shadow:var(--shadow);min-width:0}
  .stat .k{font-size:12px;color:var(--sub)}
  .stat .v{font-size:24px;font-weight:700;letter-spacing:-.3px;margin-top:2px;font-variant-numeric:tabular-nums;white-space:nowrap}
  .stat .d{font-size:12px;color:var(--muted);margin-top:2px;white-space:normal;overflow-wrap:anywhere;line-height:1.5}
  .up{color:var(--up)!important}
  .down{color:var(--down)!important}
  .card{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius);box-shadow:var(--shadow);padding:16px 18px;margin-bottom:14px;min-width:0}
  .card-head{display:flex;justify-content:space-between;align-items:baseline;gap:10px;margin-bottom:10px;flex-wrap:wrap}
  .card-title{font-size:14.5px;font-weight:650;margin:0}
  .card-sub{font-size:12px;color:var(--muted)}
  .watch-grid{display:grid;grid-template-columns:minmax(0,1.2fr) minmax(0,.9fr);gap:14px;align-items:start}
  .table-card{padding:14px 14px 6px}
  .toolbar{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px}
  .search{flex:1 1 170px;min-width:0;border:1px solid var(--line);border-radius:10px;padding:8px 11px;background:var(--surface-2);color:var(--ink)}
  .search::placeholder{color:var(--muted)}
  .select{border:1px solid var(--line);border-radius:10px;padding:8px 10px;background:var(--surface-2);color:var(--ink);max-width:100%}
  .table-wrap{overflow:auto;max-height:740px;border:1px solid var(--line-2);border-radius:12px}
  table{width:100%;border-collapse:collapse}
  th{position:sticky;top:0;background:#f8f9fb;z-index:1;text-align:left;font-size:12px;color:var(--sub);font-weight:600;
    padding:9px 10px;border-bottom:1px solid var(--line);white-space:nowrap}
  td{padding:9px 10px;border-bottom:1px solid var(--line-2);vertical-align:middle}
  tbody tr{cursor:pointer}
  tbody tr:hover{background:#f7f9ff}
  tbody tr.sel{background:#eef2ff;box-shadow:inset 3px 0 0 var(--accent)}
  tbody tr:last-child td{border-bottom:0}
  .num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
  th.num{text-align:right}
  .muted{color:var(--muted)}
  .td-empty{text-align:center;color:var(--sub);padding:26px 10px;cursor:default}
  .stk{display:flex;align-items:center;gap:2px;flex-wrap:wrap}
  .stk-name{font-weight:600}
  .stk-code{font-size:11.5px;color:var(--muted);font-variant-numeric:tabular-nums}
  .ind{color:var(--sub);font-size:12.5px}
  .score-cell{display:flex;align-items:center;gap:8px}
  .score-num{font-weight:650;font-variant-numeric:tabular-nums;min-width:44px}
  .score-bar{flex:1;height:7px;background:#eef0f5;border-radius:99px;overflow:hidden;min-width:40px}
  .score-bar i{display:block;height:100%;border-radius:99px;background:linear-gradient(90deg,#8fb0ff,#2d4fdb)}
  .detail{position:sticky;top:16px;padding:18px}
  .detail-head{display:flex;justify-content:space-between;gap:12px;align-items:flex-start;margin-bottom:4px}
  .detail-name{font-size:20px;font-weight:700;line-height:1.35}
  .code-tag{font-size:12px;color:var(--sub);font-weight:500;background:#f1f3f7;border-radius:6px;padding:1px 7px;margin-left:6px;
    vertical-align:middle;font-variant-numeric:tabular-nums}
  .detail-sub{font-size:12.5px;color:var(--sub);margin-top:3px}
  .ring{flex:none}
  .ring-v{font-size:22px;font-weight:700;fill:var(--ink)}
  .ring-k{font-size:10px;fill:var(--sub)}
  .dims{margin:12px 0 4px;display:grid;gap:9px}
  .dim-row{display:grid;grid-template-columns:112px 1fr 46px;gap:10px;align-items:center}
  .dim-label{font-size:12.5px;color:var(--sub);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .dim-label b{color:var(--ink);font-weight:500}
  .dim-weight{color:var(--muted);font-size:11px;margin-left:4px}
  .dim-track{height:8px;background:#eef0f5;border-radius:99px;overflow:hidden}
  .dim-track i{display:block;height:100%;border-radius:99px}
  .dim-val{text-align:right;font-size:12.5px;font-variant-numeric:tabular-nums;font-weight:600}
  .detail h3{font-size:12px;color:var(--sub);font-weight:600;margin:16px 0 8px;letter-spacing:.3px}
  .metrics{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:1px;background:var(--line-2);
    border:1px solid var(--line-2);border-radius:12px;overflow:hidden}
  .m{background:var(--surface);padding:8px 10px;min-width:0}
  .mk{font-size:11.5px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .mv{font-size:14px;font-weight:600;font-variant-numeric:tabular-nums;white-space:nowrap}
  .chips{display:flex;flex-wrap:wrap;gap:6px;margin-top:10px}
  .chip{font-size:12px;background:var(--warn-soft);color:var(--warn);padding:3px 9px;border-radius:999px}
  .tag{display:inline-block;font-size:10.5px;font-weight:600;padding:1px 6px;border-radius:5px;white-space:nowrap;line-height:1.6}
  .tag-warn{background:var(--warn-soft);color:var(--warn)}
  .tag-danger{background:#fee4e2;color:#b42318}
  .tag-ok{background:#e7f6ef;color:#067647}
  .stk .tag{margin-left:4px}
  .risk-box{margin-top:10px;border:1px solid #f5d9b8;background:#fffaf3;border-radius:12px;padding:10px 12px;font-size:12.5px;color:#7a4a12}
  .two{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px;align-items:start}
  .bar-row{display:grid;grid-template-columns:minmax(120px,215px) 1fr 96px;gap:10px;align-items:center;margin:9px 0;font-size:13px}
  .bar-label{color:var(--sub);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .bar-track{height:9px;background:#eef0f5;border-radius:99px;overflow:hidden}
  .bar-track i{display:block;height:100%;background:linear-gradient(90deg,#8fb0ff,#3f63f0);border-radius:99px}
  .bar-val{text-align:right;font-variant-numeric:tabular-nums;display:flex;justify-content:flex-end;gap:6px;align-items:baseline}
  .bar-val b{font-weight:650}
  .bar-val span{color:var(--muted);font-size:11.5px;min-width:42px;text-align:right}
  .note{font-size:12px;color:var(--muted);line-height:1.75;margin:10px 0 0}
  .note-list{margin:8px 0 0;padding-left:18px;color:var(--sub);font-size:12.5px;line-height:1.8}
  .empty{padding:28px 12px;text-align:center;color:var(--sub);line-height:1.8}
  .empty b{display:block;color:var(--ink);font-size:15px;margin-bottom:4px}
  .empty-chart{border:1px dashed var(--line);border-radius:12px;padding:26px 14px;text-align:center;color:var(--sub);background:var(--surface-2);line-height:1.8}
  .hz{margin:12px 0}
  .hz-head{display:flex;justify-content:space-between;gap:10px;align-items:baseline;flex-wrap:wrap;margin-bottom:6px}
  .hz-name{font-weight:650;font-size:14px}
  .hz-num{font-size:12.5px;color:var(--sub);font-variant-numeric:tabular-nums}
  .hz-foot{font-size:12px;color:var(--muted);margin-top:6px}
  .hits{list-style:none;margin:0;padding:0}
  .hit{padding:10px 0;border-bottom:1px solid var(--line-2)}
  .hit:last-child{border-bottom:0;padding-bottom:0}
  .hit-meta{display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-size:12px;margin-bottom:3px}
  .hit-date{color:var(--sub);font-variant-numeric:tabular-nums}
  .hit-stk{color:var(--sub)}
  .hit-title{font-size:13.5px;line-height:1.55;font-weight:500}
  .hit-words{font-size:11.5px;color:var(--muted);margin-top:2px}
  .alert-strip{border:1px solid #f5d9b8;background:#fffaf3;color:#7a4a12;border-radius:12px;padding:10px 12px;font-size:12.5px;margin-bottom:12px}
  footer{margin-top:22px;color:var(--muted);font-size:12px;line-height:1.85;border-top:1px solid var(--line);padding-top:14px}
  @media (max-width:960px){
    .watch-grid,.two{grid-template-columns:minmax(0,1fr)}
    .detail{position:static}
    .table-wrap{max-height:460px}
  }
  @media (max-width:600px){
    .wrap{padding:16px 12px 40px}
    .metrics{grid-template-columns:repeat(2,minmax(0,1fr))}
    .bar-row{grid-template-columns:minmax(96px,140px) 1fr 86px;font-size:12px}
    h1{font-size:17px}
    .stat .v{font-size:21px}
    .toolbar .search{flex-basis:100%}
    .toolbar .select{flex:1 1 calc(50% - 4px);min-width:0}
  }
  @media (prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important}}
</style>
</head>
<body>
<div class="wrap">
  <header class="top">
    <div class="brand">
      <div class="logo" aria-hidden="true">选</div>
      <div>
        <h1>中长期选股台 · 观察池看板</h1>
        <p class="sub">规则驱动 · 行业内中性化 · 本地离线生成</p>
      </div>
    </div>
    <div class="top-meta">
      <span class="pill">基准日 %%DATE%%</span>
      %%PREVIEW%%
      <span class="built">生成于 %%BUILT%%</span>
    </div>
  </header>

  <nav class="tabs" role="tablist" aria-label="看板分区">
    <button class="tab" id="tab-watch" role="tab" type="button" data-tab="watch" aria-controls="panel-watch" aria-selected="true">观察池</button>
    <button class="tab" id="tab-funnel" role="tab" type="button" data-tab="funnel" aria-controls="panel-funnel" aria-selected="false" tabindex="-1">排除漏斗</button>
    <button class="tab" id="tab-paper" role="tab" type="button" data-tab="paper" aria-controls="panel-paper" aria-selected="false" tabindex="-1">模拟账本</button>
    <button class="tab" id="tab-alerts" role="tab" type="button" data-tab="alerts" aria-controls="panel-alerts" aria-selected="false" tabindex="-1">公告风险</button>
    <button class="tab" id="tab-research" role="tab" type="button" data-tab="research" aria-controls="panel-research" aria-selected="false" tabindex="-1">研究检验</button>
    <a class="tab tab-link" href="fund_dashboard.html" title="基金 PoC 影子组合 v1 基线">基金看板 ↗</a>
  </nav>

  <main>
    <noscript><div class="card"><div class="empty"><b>需要启用 JavaScript</b>本看板的数据以 JSON 内嵌在页面里，由页面脚本渲染；请启用 JavaScript 后刷新。</div></div></noscript>

    <section id="panel-watch" class="panel" role="tabpanel" aria-labelledby="tab-watch">
      <div id="watch-stats" class="stats"></div>
      <div class="watch-grid">
        <div class="card table-card">
          <div class="toolbar">
            <label class="sr-only" for="q">搜索股票</label>
            <input id="q" class="search" type="search" placeholder="搜索代码 / 名称 / 行业" autocomplete="off" />
            <label class="sr-only" for="sort">排序</label>
            <select id="sort" class="select" aria-label="排序方式"></select>
            <label class="sr-only" for="ind">行业筛选</label>
            <select id="ind" class="select" aria-label="行业筛选"></select>
          </div>
          <div class="table-wrap">
            <table>
              <thead>
                <tr><th class="num" style="width:44px">#</th><th>股票</th><th>行业</th><th style="width:150px">综合分</th></tr>
              </thead>
              <tbody id="watch-body"></tbody>
            </table>
          </div>
          <div class="card-head" style="margin:10px 2px 4px">
            <span class="card-sub" id="watch-count"></span>
            <span class="card-sub">点击 / 回车选行查看分项</span>
          </div>
        </div>
        <aside class="card detail" id="stock-detail" aria-live="polite"></aside>
      </div>
    </section>

    <section id="panel-funnel" class="panel" role="tabpanel" aria-labelledby="tab-funnel" hidden>
      <div id="funnel-root"></div>
    </section>

    <section id="panel-paper" class="panel" role="tabpanel" aria-labelledby="tab-paper" hidden>
      <div id="paper-root"></div>
    </section>

    <section id="panel-alerts" class="panel" role="tabpanel" aria-labelledby="tab-alerts" hidden>
      <div id="alerts-root"></div>
    </section>

    <section id="panel-research" class="panel" role="tabpanel" aria-labelledby="tab-research" hidden>
      <div id="research-root"></div>
    </section>
  </main>

  <footer>
    数据来源：<code>out/&lt;日期&gt;/result.json</code>（观察池） · <code>data/paper.db</code>（模拟账本） ·
    <code>out/alerts/alerts_latest.json</code>（公告风险） · <code>out/research/样本日计划.json</code>（抽样计划）。
    <br />单文件离线看板：CSS / JS / 数据全部内嵌，无外部请求；由 <code>python -m lt_screener ui</code> 生成，只读本地产物。
    仅作研究记录，不构成投资建议。
  </footer>
</div>

<script type="application/json" id="data">%%DATA%%</script>
<script>
(function () {
  'use strict';
  var DATA = JSON.parse(document.getElementById('data').textContent);
  var TAB_NAMES = ['watch', 'funnel', 'paper', 'alerts', 'research'];

  function $(sel, root) { return (root || document).querySelector(sel); }
  function $$(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }
  function esc(v) {
    return String(v == null ? '' : v).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function isNum(v) { return typeof v === 'number' && isFinite(v); }
  function nf(v, d) {
    d = d == null ? 2 : d;
    if (!isNum(v)) return '—';
    return v.toLocaleString('zh-CN', { minimumFractionDigits: d, maximumFractionDigits: d });
  }
  function yi(v, d) { return isNum(v) ? nf(v / 1e8, d == null ? 2 : d) : '—'; }
  function signed(v, d, suffix) {
    d = d == null ? 2 : d; suffix = suffix || '';
    if (!isNum(v)) return '—';
    return (v > 0 ? '+' : '') + nf(v, d) + suffix;
  }
  function signCls(v) { return !isNum(v) || v === 0 ? '' : (v > 0 ? 'up' : 'down'); }
  function pct(v) { return Math.max(0, Math.min(100, isNum(v) ? v : 0)).toFixed(1) + '%'; }
  function safeUrl(u) {
    if (typeof u !== 'string') return '';
    var s = u.trim();
    return /^https?:\/\//i.test(s) ? s : '';
  }
  function statCard(k, v, d, tone) {
    return '<div class="stat"><div class="k">' + esc(k) + '</div><div class="v ' + (tone || '') + '">' + v +
      '</div><div class="d" title="' + esc(d || '') + '">' + esc(d || '') + '</div></div>';
  }
  function emptyState(title, hint) {
    return '<div class="card"><div class="empty"><b>' + esc(title) + '</b>' + (hint || '') + '</div></div>';
  }
  function emptyLine(text) { return '<div class="empty"><b>' + esc(text) + '</b></div>'; }

  // ---- 公告风险索引（观察池行内打标 / 账本高危提示用）----
  var RISK = {};
  var HIGH = {};
  if (DATA.alerts) {
    (DATA.alerts.scores || []).forEach(function (s) { RISK[s.code] = s; });
    (DATA.alerts.high_risk_codes || []).forEach(function (c) { HIGH[c] = true; });
  }

  // ---- 标签页 ----
  var tabs = $$('[role="tab"]');
  function activate(name, focus) {
    if (TAB_NAMES.indexOf(name) < 0) name = 'watch';
    tabs.forEach(function (b) {
      var on = b.getAttribute('data-tab') === name;
      b.setAttribute('aria-selected', on ? 'true' : 'false');
      b.tabIndex = on ? 0 : -1;
      var panel = document.getElementById('panel-' + b.getAttribute('data-tab'));
      if (panel) panel.hidden = !on;
      if (on && focus) b.focus();
    });
    try { history.replaceState(null, '', '#' + name); } catch (e) { /* file:// 下个别环境禁止 */ }
  }
  tabs.forEach(function (b, i) {
    b.addEventListener('click', function () { activate(b.getAttribute('data-tab')); });
    b.addEventListener('keydown', function (e) {
      var idx = null;
      if (e.key === 'ArrowRight') idx = (i + 1) % tabs.length;
      else if (e.key === 'ArrowLeft') idx = (i - 1 + tabs.length) % tabs.length;
      else if (e.key === 'Home') idx = 0;
      else if (e.key === 'End') idx = tabs.length - 1;
      if (idx != null) { e.preventDefault(); activate(tabs[idx].getAttribute('data-tab'), true); }
    });
  });

  // ---- 观察池 ----
  var state = { query: '', sort: 'score', industry: '', code: DATA.picked.length ? DATA.picked[0].code : null };
  var DIM_COLORS = { quality: '#3b5bdb', growth: '#0e9384', valuation: '#d97706', shareholder: '#7c3aed' };
  var FALLBACK_COLORS = ['#3b5bdb', '#0e9384', '#d97706', '#7c3aed', '#be185d', '#0e7490'];
  function dimColor(key, idx) { return DIM_COLORS[key] || FALLBACK_COLORS[idx % FALLBACK_COLORS.length]; }
  var METRICS = [
    ['close', '现价', 'num', 2], ['pct', '今日涨跌', 'signed', 2], ['pe_ttm', 'PE (TTM)', 'num', 2],
    ['pb', 'PB', 'num', 2], ['roe', 'ROE', 'plainpct', 2], ['gross_margin', '毛利率', 'plainpct', 2],
    ['net_margin', '净利率', 'plainpct', 2], ['revenue_yoy', '营收同比', 'signed', 2],
    ['profit_yoy', '净利同比', 'signed', 2], ['ocf_to_netprofit', '经营现金流/净利润', 'num', 2],
    ['debt_ratio', '资产负债率', 'plainpct', 1], ['dividend_yield', '股息率', 'plainpct', 2],
    ['market_cap', '总市值', 'yi', 1], ['amount', '成交额', 'yi', 2], ['turnover_rate', '换手率', 'plainpct', 1],
    ['vol_ratio', '量比', 'num', 2], ['close_to_ma250', '距年线', 'ma', 1], ['pct_60d', '60 日涨幅', 'signed', 2]
  ];
  function metricText(kind, d, v) {
    if (!isNum(v)) return { t: '—', c: '' };
    if (kind === 'signed') return { t: signed(v, d, '%'), c: signCls(v) };
    if (kind === 'plainpct') return { t: nf(v, d) + '%', c: '' };
    if (kind === 'yi') return { t: yi(v, d) + ' 亿', c: '' };
    if (kind === 'ma') { var x = (v - 1) * 100; return { t: signed(x, d, '%'), c: signCls(x) }; }
    return { t: nf(v, d), c: '' };
  }
  function ring(score) {
    var r = 42, c = 2 * Math.PI * r;
    var v = Math.max(0, Math.min(100, isNum(score) ? score : 0));
    var off = c * (1 - v / 100);
    return '<svg class="ring" viewBox="0 0 104 104" width="104" height="104" role="img" aria-label="综合分 ' + nf(score, 1) + '">' +
      '<circle cx="52" cy="52" r="' + r + '" fill="none" stroke="#e9ecf5" stroke-width="9"/>' +
      '<circle cx="52" cy="52" r="' + r + '" fill="none" stroke="#2d4fdb" stroke-width="9" stroke-linecap="round" ' +
      'stroke-dasharray="' + c.toFixed(1) + '" stroke-dashoffset="' + off.toFixed(1) + '" transform="rotate(-90 52 52)"/>' +
      '<text x="52" y="51" text-anchor="middle" class="ring-v">' + nf(score, 1) + '</text>' +
      '<text x="52" y="67" text-anchor="middle" class="ring-k">综合分</text></svg>';
  }

  function renderWatchStats() {
    var s = DATA.stats || {};
    var cards = [
      statCard('全市场股票', nf(s.input, 0), '快照输入（含停牌/无成交）'),
      statCard('通过排雷', nf(Math.max(0, (s.input || 0) - (s.rejected || 0)), 0), '已剔除 ' + nf(s.rejected, 0) + ' 条命中'),
      statCard('进入打分', nf(s.scored, 0), '基本面 / 年线 / 覆盖率齐备'),
      statCard('观察池', nf(s.picked, 0), (s.industries || 0) + ' 个行业'),
      statCard('观察池均分', nf(s.avg_score, 2), '综合分（0–100）')
    ];
    $('#watch-stats').innerHTML = cards.join('');
  }

  function buildToolbar() {
    var sortSel = $('#sort');
    var opts = ['<option value="score">按综合分</option>'];
    (DATA.dims || []).forEach(function (d) {
      opts.push('<option value="' + esc(d.key) + '">按' + esc(d.label) + '</option>');
    });
    opts.push('<option value="pct">按今日涨跌</option>');
    sortSel.innerHTML = opts.join('');

    var seen = {};
    (DATA.picked || []).forEach(function (p) { if (p.industry) seen[p.industry] = true; });
    var inds = Object.keys(seen).sort(function (a, b) { return a.localeCompare(b, 'zh-CN'); });
    var iopts = ['<option value="">全部行业</option>'];
    inds.forEach(function (x) { iopts.push('<option value="' + esc(x) + '">' + esc(x) + '</option>'); });
    $('#ind').innerHTML = iopts.join('');

    $('#q').addEventListener('input', function (e) { state.query = e.target.value || ''; renderTable(); });
    sortSel.addEventListener('change', function (e) { state.sort = e.target.value; renderTable(); });
    $('#ind').addEventListener('change', function (e) { state.industry = e.target.value; renderTable(); });
  }

  function sortValue(p) {
    if (state.sort === 'score') return p.score;
    if (state.sort === 'pct') return isNum(p.metrics && p.metrics.pct) ? p.metrics.pct : -Infinity;
    return isNum(p.dimensions && p.dimensions[state.sort]) ? p.dimensions[state.sort] : -Infinity;
  }
  function visibleRows() {
    var q = state.query.trim().toLowerCase();
    var rows = (DATA.picked || []).filter(function (p) {
      if (state.industry && (p.industry || '') !== state.industry) return false;
      if (!q) return true;
      return (p.code + ' ' + p.name + ' ' + (p.industry || '')).toLowerCase().indexOf(q) >= 0;
    });
    return rows.slice().sort(function (a, b) { return sortValue(b) - sortValue(a) || a.rank - b.rank; });
  }

  function renderTable() {
    var rows = visibleRows();
    var body = $('#watch-body');
    $('#watch-count').textContent = '显示 ' + rows.length + ' / ' + (DATA.picked || []).length + ' 只';
    if (!rows.length) {
      body.innerHTML = '<tr><td colspan="4" class="td-empty">没有匹配的股票，换个关键词或筛选条件试试。</td></tr>';
      renderDetail(null);
      return;
    }
    var exists = rows.some(function (r) { return r.code === state.code; });
    if (!exists) state.code = rows[0].code;
    body.innerHTML = rows.map(function (p) {
      var risk = RISK[p.code];
      var tag = risk ? '<span class="tag ' + (HIGH[p.code] ? 'tag-danger' : 'tag-warn') + '" title="公告风险分">风险 ' + nf(risk.score, 2) + '</span>' : '';
      return '<tr tabindex="0" data-code="' + esc(p.code) + '" aria-selected="' + (p.code === state.code ? 'true' : 'false') + '" class="' + (p.code === state.code ? 'sel' : '') + '">' +
        '<td class="num muted">' + p.rank + '</td>' +
        '<td><div class="stk"><span class="stk-name">' + esc(p.name) + '</span>' + tag + '</div><span class="stk-code">' + esc(p.code) + '</span></td>' +
        '<td class="ind">' + esc(p.industry || '—') + '</td>' +
        '<td><div class="score-cell"><span class="score-num">' + nf(p.score, 2) + '</span><span class="score-bar"><i style="width:' + pct(p.score) + '"></i></span></div></td>' +
        '</tr>';
    }).join('');
    renderDetail(rows.filter(function (r) { return r.code === state.code; })[0] || null);
  }

  function selectStock(code) {
    state.code = code;
    $$('#watch-body tr[data-code]').forEach(function (tr) {
      var on = tr.getAttribute('data-code') === code;
      tr.classList.toggle('sel', on);
      tr.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    var p = (DATA.picked || []).filter(function (x) { return x.code === code; })[0] || null;
    renderDetail(p);
  }

  function renderDetail(p) {
    var box = $('#stock-detail');
    if (!p) {
      box.innerHTML = '<div class="empty"><b>没有可显示的股票</b>调整搜索或筛选条件后再看。</div>';
      return;
    }
    var dims = (DATA.dims || []).map(function (d, i) {
      var v = p.dimensions ? p.dimensions[d.key] : null;
      var w = isNum(d.weight) && d.weight > 0 ? '<span class="dim-weight">' + Math.round(d.weight) + '%</span>' : '';
      return '<div class="dim-row">' +
        '<div class="dim-label"><b>' + esc(d.label) + '</b>' + w + '</div>' +
        '<div class="dim-track"><i style="width:' + pct(v) + ';background:' + dimColor(d.key, i) + '"></i></div>' +
        '<div class="dim-val">' + nf(v, 2) + '</div></div>';
    }).join('');
    var metrics = METRICS.map(function (m) {
      var r = metricText(m[2], m[3], p.metrics ? p.metrics[m[0]] : null);
      return '<div class="m"><div class="mk">' + esc(m[1]) + '</div><div class="mv ' + r.c + '">' + r.t + '</div></div>';
    }).join('');
    var risk = RISK[p.code];
    var riskBox = risk
      ? '<div class="risk-box"><b>公告风险分 ' + nf(risk.score, 2) + '</b>（阈值 ' + nf(DATA.alerts.threshold, 2) + '，' +
        (HIGH[p.code] ? '已超阈值 → 调仓时自动清仓' : '未超阈值') + '）<br />主要类别：' + esc(risk.top_category || '—') +
        ' · 命中 ' + risk.n_hits + ' 条 · 最近 ' + esc(risk.last_date || '—') + '</div>'
      : '';
    var flags = (p.flags && p.flags.length)
      ? '<div class="chips">' + p.flags.map(function (f) { return '<span class="chip">' + esc(f) + '</span>'; }).join('') + '</div>'
      : '';
    var cov = isNum(p.coverage) ? ' · 覆盖率 ' + nf(p.coverage * 100, 0) + '%' : '';
    box.innerHTML =
      '<div class="detail-head"><div>' +
        '<div class="detail-name">' + esc(p.name) + '<span class="code-tag">' + esc(p.code) + '</span></div>' +
        '<div class="detail-sub">' + esc(p.industry || '行业未知') + ' · 排名 #' + p.rank + cov + '</div>' +
      '</div>' + ring(p.score) + '</div>' +
      '<div class="dims">' + (dims || '<div class="note">无分项得分</div>') + '</div>' +
      riskBox + flags +
      '<h3>核心指标</h3><div class="metrics">' + metrics + '</div>' +
      '<p class="note">分项为行业内百分位（0–100）；综合分 = 各维度按权重加权。距年线 = 收盘 / MA250 − 1；' +
      '今日涨跌为快照日当日涨跌幅；60 日涨幅来自前复权日线（旧快照可能缺失，显示为 —）。</p>';
  }

  function renderWatch() {
    renderWatchStats();
    buildToolbar();
    $('#watch-body').addEventListener('click', function (e) {
      var tr = e.target.closest ? e.target.closest('tr[data-code]') : null;
      if (tr) selectStock(tr.getAttribute('data-code'));
    });
    $('#watch-body').addEventListener('keydown', function (e) {
      if (e.key !== 'Enter' && e.key !== ' ') return;
      var tr = e.target.closest ? e.target.closest('tr[data-code]') : null;
      if (tr) { e.preventDefault(); selectStock(tr.getAttribute('data-code')); }
    });
    renderTable();
  }

  // ---- 排除漏斗 ----
  function renderFunnel() {
    var root = $('#funnel-root');
    var s = DATA.stats || {};
    var total = s.input || 1;
    var ex = DATA.exclusions || [];
    var max = ex.reduce(function (m, x) { return Math.max(m, x.count); }, 1);
    var bars = ex.map(function (x) {
      return '<div class="bar-row"><div class="bar-label" title="' + esc(x.reason) + '">' + esc(x.reason) + '</div>' +
        '<div class="bar-track"><i style="width:' + (x.count / max * 100).toFixed(1) + '%"></i></div>' +
        '<div class="bar-val"><b>' + nf(x.count, 0) + '</b><span>' + nf(x.share, 1) + '%</span></div></div>';
    }).join('');
    var notes = (DATA.missing_notes || []).map(function (m) {
      return '<span class="chip">' + esc(m.label) + ' <b>' + nf(m.count, 0) + '</b></span>';
    }).join('');
    var rm = DATA.rules_meta || {};
    var dataNote = rm.data_note ? '<p class="note">口径：' + esc(rm.data_note) + '</p>' : '';
    root.innerHTML =
      '<div class="stats">' +
        statCard('全市场股票', nf(s.input, 0), '快照输入') +
        statCard('排除命中', nf(s.rejected, 0), '剔除后进入打分 ' + nf(s.scored, 0) + ' 只') +
        statCard('排除规则数', nf(ex.length, 0), '同一只股票可能命中多条') +
      '</div>' +
      '<div class="two">' +
        '<div class="card"><div class="card-head"><h2 class="card-title">各规则命中数</h2><span class="card-sub">占全市场比例</span></div>' +
          (bars || '<div class="empty"><b>没有排除记录</b></div>') +
          '<p class="note">同一只股票可能命中多条规则，因此各行之和会大于「排除命中」；百分比分母为全市场 ' + nf(s.input, 0) + ' 只。</p>' +
        '</div>' +
        '<div class="card"><div class="card-head"><h2 class="card-title">缺失指标提示</h2><span class="card-sub">缺失按规则跳过，不按 0 计</span></div>' +
          (notes ? '<div class="chips">' + notes + '</div>' : '<div class="empty"><b>没有缺失记录</b></div>') +
          '<p class="note">覆盖率不足（默认 &lt; 70%）的股票不会进入打分；趋势闸门为硬门禁：第二阶段只对粗排前 ' +
          'trend_top_k=300 名拉年线，其余股票因缺年线按「趋势未验证」剔除。</p>' + dataNote +
        '</div>' +
      '</div>';
  }

  // ---- 模拟账本 ----
  function navChart(nav) {
    if (!nav || nav.length < 2) {
      var one = nav && nav[0];
      if (!one) return '<div class="empty-chart">还没有净值记录。</div>';
      return '<div class="empty-chart">账本目前只有 <b>' + nav.length + '</b> 期净值（' + esc(one.date) + '，净值 <b>' +
        nf(one.nav, 4) + '</b>，总资产 ' + nf(one.equity, 0) + ' 元）。至少 2 期才能画出净值曲线。</div>';
    }
    var W = 720, H = 190, L = 54, R = 16, T = 16, B = 26;
    var vals = nav.map(function (x) { return x.nav; });
    var lo = Math.min.apply(null, vals), hi = Math.max.apply(null, vals);
    var pad = (hi - lo) || Math.max(0.01, Math.abs(hi) * 0.02);
    var y0 = lo - pad * 0.2, y1 = hi + pad * 0.2;
    function X(i) { return L + (W - L - R) * i / (nav.length - 1); }
    function Y(v) { return T + (H - T - B) * (1 - (v - y0) / (y1 - y0)); }
    var pts = nav.map(function (d, i) { return X(i).toFixed(1) + ',' + Y(d.nav).toFixed(1); }).join(' ');
    var ticks = [y1, (y0 + y1) / 2, y0];
    var grid = ticks.map(function (v) {
      return '<line x1="' + L + '" x2="' + (W - R) + '" y1="' + Y(v).toFixed(1) + '" y2="' + Y(v).toFixed(1) + '" stroke="#eef0f5" stroke-width="1"/>' +
        '<text x="' + (L - 8) + '" y="' + (Y(v) + 4).toFixed(1) + '" text-anchor="end" font-size="11" fill="#98a2b3">' + nf(v, 3) + '</text>';
    }).join('');
    var dots = nav.map(function (d, i) {
      return '<circle cx="' + X(i).toFixed(1) + '" cy="' + Y(d.nav).toFixed(1) + '" r="3" fill="#2d4fdb"/>';
    }).join('');
    return '<svg viewBox="0 0 ' + W + ' ' + H + '" width="100%" role="img" aria-label="账本净值曲线" style="display:block;max-width:100%;height:auto">' +
      grid +
      '<polyline points="' + pts + '" fill="none" stroke="#2d4fdb" stroke-width="2.2" stroke-linejoin="round" stroke-linecap="round"/>' +
      dots +
      '<text x="' + L + '" y="' + (H - 8) + '" font-size="11" fill="#667085">' + esc(nav[0].date) + '</text>' +
      '<text x="' + (W - R) + '" y="' + (H - 8) + '" text-anchor="end" font-size="12" font-weight="600" fill="#2d4fdb">净值 ' +
      nf(nav[nav.length - 1].nav, 4) + '</text></svg>';
  }

  function renderPaper() {
    var root = $('#paper-root');
    var L = DATA.ledger;
    if (!L) {
      root.innerHTML = emptyState('尚未建账', '先运行 <code>python -m lt_screener paper init --date &lt;日期&gt;</code>，再 <code>paper rebalance</code>，然后重新执行 <code>ui</code>。');
      return;
    }
    var s = L.summary;
    var A = DATA.alerts;
    var strip = '';
    if (A && A.high_risk_codes && A.high_risk_codes.length) {
      strip = '<div class="alert-strip"><b>公告高危清仓名单</b>（阈值 ' + nf(A.threshold, 2) + '，基准日 ' + esc(A.as_of || '—') + '）：' +
        esc(A.high_risk_codes.join('、')) + ' —— 下次调仓会自动清仓。</div>';
    } else if (A) {
      strip = '<div class="alert-strip" style="border-color:var(--line);background:var(--surface-2);color:var(--sub)">公告风险：本期无超阈值代码（阈值 ' +
        nf(A.threshold, 2) + '，基准日 ' + esc(A.as_of || '—') + '，共 ' + nf(A.n_announcements, 0) + ' 条公告 / ' + nf(A.n_hits, 0) + ' 条命中）。</div>';
    }
    var cards = [
      statCard('初始资金', nf(s.initial, 0), '元'),
      statCard('总资产', nf(s.equity, 0), '元'),
      statCard('现金', nf(s.cash, 0), '占总资产 ' + (s.equity ? nf(s.cash / s.equity * 100, 1) : '—') + '%'),
      statCard('持仓市值', nf(s.market_value, 0), s.positions_count + ' 只 · ' + s.lots_count + ' 个批次'),
      statCard('浮动盈亏', signed(s.pnl, 0) + ' 元', signed(s.pnl_pct, 2, '%'), signCls(s.pnl)),
      statCard('净值', nf(s.nav, 4), s.nav_days + ' 期 · 最新 ' + (s.last_nav_date || '—'))
    ].join('');

    var posRows = (L.positions || []).map(function (p) {
      return '<tr><td><div class="stk"><span class="stk-name">' + esc(p.name || '—') + '</span></div><span class="stk-code">' + esc(p.code) + '</span></td>' +
        '<td class="num">' + nf(p.qty, 0) + '</td>' +
        '<td class="num">' + nf(p.avg_cost, 3) + '</td>' +
        '<td class="num">' + nf(p.last_price, 2) + '</td>' +
        '<td class="num">' + nf(p.market_value, 0) + '</td>' +
        '<td class="num ' + signCls(p.pnl) + '">' + signed(p.pnl, 0) + '<br /><span class="card-sub">' + signed(p.pnl_pct, 2, '%') + '</span></td>' +
        '<td class="num">' + nf(p.weight, 1) + '%</td></tr>';
    }).join('');
    var posTable = posRows
      ? '<div class="table-wrap"><table><thead><tr><th>股票</th><th class="num">持仓(股)</th><th class="num">成本价</th><th class="num">现价</th>' +
        '<th class="num">市值(元)</th><th class="num">浮动盈亏</th><th class="num">占比</th></tr></thead><tbody>' + posRows + '</tbody></table></div>'
      : '<div class="empty"><b>当前空仓</b>等待下次调仓买入。</div>';

    var tradeRows = (L.trades || []).map(function (t) {
      var buy = t.side === 'buy';
      return '<tr><td class="num">' + esc(t.date) + '</td>' +
        '<td><div class="stk"><span class="stk-name">' + esc(t.name || '—') + '</span></div><span class="stk-code">' + esc(t.code) + '</span></td>' +
        '<td><span class="tag ' + (buy ? 'tag-danger' : 'tag-ok') + '">' + (buy ? '买入' : '卖出') + '</span></td>' +
        '<td class="num">' + nf(t.qty, 0) + '</td><td class="num">' + nf(t.price, 2) + '</td>' +
        '<td class="num">' + nf(t.amount, 0) + '</td><td class="num">' + nf(t.fee, 2) + '</td>' +
        '<td class="ind">' + esc(t.reason || '') + '</td></tr>';
    }).join('');
    var tradeTable = tradeRows
      ? '<div class="table-wrap" style="max-height:340px"><table><thead><tr><th class="num">日期</th><th>股票</th><th>方向</th><th class="num">数量</th>' +
        '<th class="num">成交价</th><th class="num">金额</th><th class="num">费用</th><th>理由</th></tr></thead><tbody>' + tradeRows + '</tbody></table></div>' +
        '<p class="note">共 ' + nf(s.trades_count, 0) + ' 笔成交，此处显示最近 ' + (L.trades || []).length + ' 笔（倒序）。</p>'
      : '<div class="empty"><b>暂无成交记录</b></div>';

    var ev = L.events || [];
    var evHtml = ev.length
      ? '<div class="card"><div class="card-head"><h2 class="card-title">账本事件</h2><span class="card-sub">最近 ' + ev.length + ' 条</span></div>' +
        '<ul class="note-list">' + ev.map(function (e) {
          return '<li>' + esc(e.date || '') + ' · ' + esc(e.code || '') + ' ' + esc(e.name || '') + ' · <b>' + esc(e.kind || '') + '</b>：' + esc(e.detail || '') + '</li>';
        }).join('') + '</ul></div>'
      : '';

    root.innerHTML = strip + '<div class="stats">' + cards + '</div>' +
      '<div class="card"><div class="card-head"><h2 class="card-title">持仓明细</h2><span class="card-sub">按市值降序 · 成本含交易费用</span></div>' + posTable + '</div>' +
      '<div class="card"><div class="card-head"><h2 class="card-title">净值曲线</h2><span class="card-sub">' +
      esc(s.opened_date || '') + ' 建账 · 最新净值日 ' + esc(s.last_nav_date || '—') + '</span></div>' + navChart(L.nav) + '</div>' +
      '<div class="card"><div class="card-head"><h2 class="card-title">成交记录</h2><span class="card-sub">费用按配置重算，含印花税/过户费</span></div>' + tradeTable + '</div>' +
      evHtml +
      '<p class="note">T+1：按 lots 批次可卖，当日买入批次不可卖；旧库持仓以合成批次（synthetic）兼容。' +
      '公告风险：<code>paper rebalance</code> 默认读取 alerts JSON，把超阈值代码并入清仓名单（过期 JSON 不自动清仓）。</p>';
  }

  // ---- 公告风险 ----
  function renderAlerts() {
    var root = $('#alerts-root');
    var A = DATA.alerts;
    if (!A) {
      root.innerHTML = emptyState('还没有公告排雷结果', '运行 <code>python -m lt_screener alerts --date &lt;日期&gt;</code> 生成 <code>out/alerts/alerts_latest.json</code> 后重新执行 <code>ui</code>。');
      return;
    }
    var stats = [
      statCard('公告总数', nf(A.n_announcements, 0), '覆盖 ' + A.n_codes + ' 只 · 窗口 ' + (A.window || '—')),
      statCard('命中关键词', nf(A.n_hits, 0), A.scores.length + ' 只股票有风险分'),
      statCard('衰减常数 τ', nf(A.tau_days, 0) + ' 天', '贡献 = 严重度 × exp(−age/τ)'),
      statCard('风险阈值', nf(A.threshold, 2), '1 − exp(−Σ) 超阈值 → 调仓清仓'),
      statCard('高危代码', nf(A.high_risk_codes.length, 0), A.high_risk_codes.length ? A.high_risk_codes.join('、') : '本期无')
    ].join('');
    var scoreRows = (A.scores || []).map(function (s) {
      var high = !!HIGH[s.code];
      return '<tr><td><div class="stk"><span class="stk-name">' + esc(s.name || '—') + '</span></div><span class="stk-code">' + esc(s.code) + '</span></td>' +
        '<td><div class="score-cell"><span class="score-num">' + nf(s.score, 3) + '</span><span class="score-bar"><i style="width:' + pct(s.score * 100) + '"></i></span></div></td>' +
        '<td class="num">' + s.n_hits + '</td><td>' + esc(s.top_category || '—') + '</td>' +
        '<td class="num">' + esc(s.last_date || '—') + '</td>' +
        '<td><span class="tag ' + (high ? 'tag-danger' : 'tag-ok') + '">' + (high ? '超阈值' : '未超阈值') + '</span></td></tr>';
    }).join('');
    var hitsRows = (A.hits || []).map(function (h) {
      var url = safeUrl(h.url);
      var title = url
        ? '<a href="' + esc(url) + '" target="_blank" rel="noopener noreferrer">' + esc(h.title) + '</a>'
        : esc(h.title);
      var words = (h.matched && h.matched.length) ? '<div class="hit-words">关键词：' + h.matched.map(esc).join('、') + '</div>' : '';
      return '<li class="hit"><div class="hit-meta"><span class="tag tag-warn">' + esc(h.risk_category || '公告') + '</span>' +
        '<span class="hit-date">' + esc(h.date) + '</span><span class="hit-stk">' + esc(h.name || '') + ' ' + esc(h.code) + '</span></div>' +
        '<div class="hit-title">' + title + '</div>' + words + '</li>';
    }).join('');
    root.innerHTML = '<div class="stats">' + stats + '</div><div class="two">' +
      '<div class="card"><div class="card-head"><h2 class="card-title">逐代码风险分</h2><span class="card-sub">基准日 ' + esc(A.as_of || '—') +
        ' · 生成 ' + esc(A.generated_at || '—') + '</span></div>' +
        (scoreRows
          ? '<div class="table-wrap"><table><thead><tr><th>股票</th><th>风险分 (0–1)</th><th class="num">命中</th><th>主要类别</th>' +
            '<th class="num">最近</th><th>判定</th></tr></thead><tbody>' + scoreRows + '</tbody></table></div>'
          : '<div class="empty"><b>本期没有命中风险关键词的公告</b></div>') +
        '<p class="note">风险分 = 1 − exp(−Σ 严重度 × exp(−(基准日 − 公告日)/τ))；同一代码多条命中累加后饱和到 (0, 1)。' +
        '严重度：退市/ST 1.0、监管问询 0.8、业绩变脸 0.7、减值计提 0.5、质押/冻结 0.45、诉讼/担保 0.4、减持/解禁 0.35、再融资/摊薄 0.25。</p></div>' +
      '<div class="card"><div class="card-head"><h2 class="card-title">命中公告</h2><span class="card-sub">' + (A.hits || []).length + ' 条</span></div>' +
        (hitsRows ? '<ul class="hits">' + hitsRows + '</ul>' : '<div class="empty"><b>没有命中记录</b></div>') +
      '</div></div>';
  }

  // ---- 研究检验 ----
  function renderResearch() {
    var root = $('#research-root');
    var R = DATA.research;
    if (!R) {
      root.innerHTML = emptyState('还没有抽样计划', '先运行 <code>python -m lt_screener sample-plan --out out --target 35</code> 生成 <code>out/research/样本日计划.json</code>。');
      return;
    }
    var dates = (R.snapshots && R.snapshots.dates) || [];
    var stats = [
      statCard('锚定日（参数冻结）', esc(R.anchor || '—'), 'grid ' + R.grid + ' · seed ' + R.seed),
      statCard('已落库快照日', nf(R.snapshots ? R.snapshots.n : 0, 0), dates.slice(0, 3).join('、') + (dates.length > 3 ? ' …' : '')),
      statCard('检验假设数 m', nf(R.n_trials, 0), 'Bonferroni 门槛 = α / m'),
      statCard('独立截面目标', nf(R.goal, 0), '每个 horizon（主终点）')
    ].join('');
    var hz = (R.horizons || []).map(function (h) {
      var p = R.goal ? Math.min(100, h.stored / R.goal * 100) : 0;
      return '<div class="hz"><div class="hz-head"><span class="hz-name">' + esc(h.label) + ' <span class="card-sub">' + esc(h.h) +
        ' 日 · ' + esc(h.role) + '</span></span><span class="hz-num">已落库 <b>' + h.stored + '</b> / 目标 ' + nf(R.goal, 0) + '</span></div>' +
        '<div class="bar-track"><i style="width:' + p.toFixed(1) + '%"></i></div>' +
        '<div class="hz-foot">每 ' + esc(h.step) + ' 周 1 个 · 相位偏移第 ' + esc(h.offset) + ' 格 · 投影 ' + h.planned +
        ' 个（' + esc(h.first || '—') + ' → ' + esc(h.last || '—') + '）</div></div>';
    }).join('');
    var gates = (R.gates || []).map(function (g) {
      return '<tr><td>' + esc(g.name) + '</td><td>' + esc(g.need) + '</td>' +
        '<td><span class="tag ' + (g.ready ? 'tag-ok' : 'tag-warn') + '">' + (g.ready ? '可运行' : '待样本') + '</span></td>' +
        '<td>' + esc(g.detail) + '</td></tr>';
    }).join('');
    var cal = R.calendar || {};
    var calNote = cal.fallback
      ? '<li>交易日历精确覆盖到 ' + esc(cal.last_xshg || '—') + '；' + esc(cal.first_fallback || '—') +
        ' 起为兜底近似（工作日 − 固定假日），后续日期只是投影，评估时按当时日历按同一规则重算。</li>'
      : '';
    root.innerHTML = '<div class="stats">' + stats + '</div>' +
      '<div class="card"><div class="card-head"><h2 class="card-title">抽样进度</h2><span class="card-sub">计划生成于 ' +
      esc(R.generated_at || '—') + '</span></div>' + (hz || '<div class="empty"><b>计划里没有 horizon</b></div>') + '</div>' +
      '<div class="card"><div class="card-head"><h2 class="card-title">八项检验的样本门槛</h2>' +
      '<span class="card-sub">样本不足时拒绝出数，不输出伪数字</span></div>' +
      '<div class="table-wrap"><table><thead><tr><th>检验项</th><th>样本门槛</th><th>状态</th><th>说明</th></tr></thead><tbody>' +
      gates + '</tbody></table></div>' +
      '<ul class="note-list">' +
        '<li>抽样计划冻结（anchor / grid / seed / offset），缺样本日不补、不顺延，不按结果好坏剔除样本日；改 rules 参数须换锚定日重来。</li>' +
        '<li>rank IC 的 t 检验按有效样本 n_eff 修正；正式判决只看预注册样本日（非重叠），中间快照日仅作探索集监控。</li>' +
        '<li>' + esc(R.goal_note || '') + '</li>' + calNote +
      '</ul></div>';
  }

  // ---- 启动 ----
  function boot() {
    [renderWatch, renderFunnel, renderPaper, renderAlerts, renderResearch].forEach(function (fn) {
      try { fn(); } catch (e) {
        if (window.console && console.error) console.error('[ui] 渲染失败', fn.name, e);
      }
    });
    var initial = (location.hash || '').replace('#', '');
    activate(TAB_NAMES.indexOf(initial) >= 0 ? initial : 'watch');
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
</script>
</body>
</html>
"""
