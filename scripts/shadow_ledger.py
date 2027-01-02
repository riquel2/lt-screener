#!/usr/bin/env python
"""SH1/SH2 前瞻影子台账逐期记录脚本（scripts/shadow_ledger.py）。

对台账月份 M（信号快照 = M 上一个月的最后一个有候选的快照）记录：
- 候选池只数、V0/SH1/SH2/SH3 Top30（代码+名称+行业，写入 JSON 供后续换手/收益补录）
- 相邻快照 Top30 换手（按代码交集：1 − 交集/30）
- Top30 最大行业占比（面板 industry 为 SW 二级码）
- Top30−候选池 120d 超额：仅当 bar 覆盖 T+1 开盘 → +120 交易日时计算，否则标「待填」；
  待 bars 到期后重跑同一命令即可补录（幂等，重跑覆盖当期记录）

口径与 docs/评分改动评审条款.md / SH1_SH2_前瞻影子台账.md 一致：
T+1 开盘等权买入 Top30，持有 120 交易日开盘卖；超额 = Top30 等权 − 候选池等权（同窗）。
不联网、不改 src/ 与 config/rules.json。

用法（项目根目录）：
  PYTHONPATH=src python scripts/shadow_ledger.py \
      --panel data/history_panel.sqlite \
      --ledger out/research/SH1_SH2_前瞻影子台账.md \
      --records out/research/shadow_ledger_records.json
可选：--snap 2026-12-31 指定信号快照（默认最近一期）、--top 30、--horizon 120。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import score_refit as sr  # noqa: E402  (同目录脚本，复用特征构建)
from lt_screener import engine, panel, rules as rules_mod, store  # noqa: E402
import annual_year_start as aus  # noqa: E402  (复用影子打分与评估工具)


def _next_month_label(d: str) -> str:
    """信号快照所在月的下一个月 = 台账月份（2026-12-31 → 2027-01）。"""
    y, m = int(d[:4]), int(d[5:7])
    if m == 12:
        return f"{y + 1}-01"
    return f"{y}-{m + 1:02d}"


def _load_snapshots(conn, dates: list[str], rules) -> dict[str, list[dict]]:
    """与 score_refit.load_dataset 同口径：screen → 候选（score 非空）。"""
    data: dict[str, list[dict]] = {}
    for d in dates:
        rows = store.load_snapshot(conn, d)
        if not rows:
            continue
        res = engine.screen(rows, rules, d, require_trend=True)
        cands = []
        for c in res.get("candidates") or []:
            if c.get("score") is None:
                continue
            m = c.get("metrics") or {}
            cands.append(
                {
                    "code": str(c["code"]),
                    "name": c.get("name"),
                    "industry": c.get("industry") or "",
                    "score": float(c["score"]),
                    "dims": {k: c["dimensions"].get(k) for k in sr.DIMS},
                    "metrics": {k: m.get(k) for k in sr.RAW_METRICS},
                }
            )
        data[d] = cands
    return data


def _topn(scores: dict[str, float], n: int) -> list[str]:
    return sorted(scores, key=lambda c: (-scores[c], c))[:n]


def _fmt_pct(x: float | None) -> str:
    return "—" if x is None else f"{x * 100:+.2f}%"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--panel", default=str(ROOT / "data" / "history_panel.sqlite"))
    ap.add_argument("--rules", default=str(ROOT / "config" / "rules.json"))
    ap.add_argument("--ledger", default=str(ROOT / "out" / "research" / "SH1_SH2_前瞻影子台账.md"))
    ap.add_argument("--records", default=str(ROOT / "out" / "research" / "shadow_ledger_records.json"))
    ap.add_argument("--snap", default=None, help="信号快照日（默认面板最近一期）")
    ap.add_argument("--top", type=int, default=30)
    ap.add_argument("--horizon", type=int, default=120)
    args = ap.parse_args()

    panel_path = Path(args.panel)
    conn = panel.connect_panel(panel_path)
    try:
        dates = [d for d in store.list_dates(conn)]
        snap = args.snap or dates[-1]
        if snap not in dates:
            raise SystemExit(f"panel: 面板里没有快照 {snap}（可选最后几期：{dates[-3:]}）")
        prev_dates = [d for d in dates if d < snap]
        prev = prev_dates[-1] if prev_dates else None
        rules = rules_mod.load_rules(Path(args.rules))

        need = [d for d in ([prev, snap] if prev else [snap]) if d]
        data = _load_snapshots(conn, need, rules)
        if not data.get(snap):
            raise SystemExit(f"panel: 快照 {snap} 无候选池，无法建账")
        codes = sorted({c["code"] for d in need for c in data.get(d, [])})
        bars = panel.load_bars(conn, codes)
        bench = panel.load_bench(conn)
        built_at = panel.get_meta(conn, "built_at") or ""
    finally:
        conn.close()

    ds = {"data": data, "rules": rules}
    feats = sr.build_features(ds)
    shadows = aus._shadow_scores(ds, feats)  # name -> {date: {code: score}}
    ctx = aus._build_ctx({"bench": bench, "bars": bars})

    bdates = ctx["bdates"]
    i_d = ctx["bidx"].get(snap)
    entry = bdates[i_d + 1] if i_d is not None and i_d + 1 < len(bdates) else None
    i_exit = (i_d + 1 + args.horizon) if i_d is not None else None
    d_exit = bdates[i_exit] if i_exit is not None and i_exit < len(bdates) else None

    rec: dict = {
        "label": _next_month_label(snap),
        "snap_date": snap,
        "prev_snap_date": prev,
        "entry_date": entry,
        "horizon_days": args.horizon,
        "exit_date": d_exit,
        "panel_built_at": built_at,
        "generated_at": aus.datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "pool": len(data[snap]),
        "top30": {},
        "turnover": {},
        "returns": {},
        "top30_n": {},
        "industry_conc_max": {},
    }
    for name, by_date in shadows.items():
        scores = by_date.get(snap) or {}
        if not scores:
            continue
        top = _topn(scores, args.top)
        rec["top30"][name] = top
        # 收益：exit 可得才算，否则待补；top30_n 记录有效个股数（缺 bar/停牌会被
        # _eval_signal 静默剔出等权均值，必须显式落台账，防止「未到期」与「缺票」混淆）
        if d_exit is not None:
            ev = aus._eval_signal(ctx, scores, snap, d_exit)
            rec["returns"][name] = None if ev is None else ev.get("spread")
            rec["top30_n"][name] = None if ev is None else ev.get("top30_n")
        else:
            rec["returns"][name] = None
            rec["top30_n"][name] = None
        # 换手（对上一期 Top30 按代码交集）；入选 0 只时不计（空仓换手 100% 是误导值）
        if top and prev and (by_date.get(prev) or {}):
            prev_top = set(_topn(by_date[prev], args.top))
            # 换手分母用当期实际入选数：池子 <30 时 top 不足 30 只，除以 30 会虚增换手
            rec["turnover"][name] = 1.0 - len(set(top) & prev_top) / max(1, len(top))
        # 行业集中度（Top30 内最大 SW 二级码占比）
        ind = Counter(c["industry"] for c in data[snap] if c["code"] in set(top))
        rec["industry_conc_max"][name] = (max(ind.values()) / len(top)) if ind and top else None

    # ---- 写 JSON（按 label 合并，重跑覆盖） ----
    rec_path = Path(args.records)
    recs: dict = {}
    if rec_path.exists():
        recs = json.loads(rec_path.read_text(encoding="utf-8"))
    recs[rec["label"]] = rec
    rec_path.parent.mkdir(parents=True, exist_ok=True)
    rec_path.write_text(json.dumps(recs, ensure_ascii=False, indent=1), encoding="utf-8")

    # ---- 更新台账 md ----
    ledger = Path(args.ledger)
    text = ledger.read_text(encoding="utf-8") if ledger.exists() else ""
    # 生效底座行的 built_at 同步为当前面板
    text = re.sub(
        r"(> 生效底座：.*?built_at `)[^`]+(`)",
        lambda m: m.group(1) + built_at + m.group(2),
        text,
        count=1,
    )
    pend = f"待填（{args.horizon}d 未到期）"
    entry_txt = entry or "待定（快照后首个交易日，bars 未覆盖）"

    def _denom(name: str) -> int:
        # 分母用当期实际入选数（池子 <30 时 top30 不足 30 只），不用硬编码 args.top
        return max(1, len(rec.get("top30", {}).get(name) or []))

    def _n_min(name: str) -> int:
        return max(1, round(_denom(name) * 0.9))  # 有效个股数低于 90% 视为缺票告警

    def _ret(name: str) -> str:
        if rec["returns"].get(name) is None:
            return pend
        n = rec.get("top30_n", {}).get(name)
        s = _fmt_pct(rec["returns"][name])
        if n is not None and n < _denom(name):
            return f"{s} ({n}/{_denom(name)})"
        return s

    v0t = rec["turnover"].get("V0 现行")
    sh1t = rec["turnover"].get("SH1 成长不做行业中性")
    sh2t = rec["turnover"].get("SH2 估值只罚极端贵(>85分位)")
    conc = rec["industry_conc_max"].get("V0 现行")
    note = f"信号快照 {snap}，{entry_txt} 开盘入场"
    if rec["pool"] < 300:
        note += "；⚠️ 候选池 <300 触发降仓/减持仓告警"
    short_n = [
        f"{nm.split()[0]} {nn}/{_denom(nm)}"
        for nm, nn in rec.get("top30_n", {}).items()
        if nn is not None and nn < _n_min(nm)
    ]
    if short_n:
        note += "；⚠️ 到期缺票（停牌/缺 bar，等权按有效只数）： " + "、".join(short_n)
    row = (
        f"| {rec['label']} | {rec['pool']} | {_ret('V0 现行')} | {_ret('SH1 成长不做行业中性')} | "
        f"{_ret('SH2 估值只罚极端贵(>85分位)')} | — | — | "
        f"{'—' if v0t is None else f'{v0t * 100:.1f}%'} | "
        f"{'—' if sh1t is None or sh2t is None else f'{sh1t * 100:.1f}% / {sh2t * 100:.1f}%'} | "
        f"{'—' if conc is None else f'{conc * 100:.1f}%'} | {note} |"
    )
    row_re = re.compile(rf"^\| {re.escape(rec['label'])} \|.*$", re.M)
    if row_re.search(text):
        text = row_re.sub(row.replace("\\", "\\\\"), text, count=1)
    else:
        text = text.rstrip("\n") + "\n" + row + "\n"

    # 明细节（幂等：替换同 label 的既有块）
    marker = f"### {rec['label']}（信号快照 {snap}"
    detail_re = re.compile(rf"{re.escape(marker)}[^#]*?(?=\n### |\Z)", re.S)
    lines = [
        f"### {rec['label']}（信号快照 {snap}，前快照 {prev or '—'}，入场 {entry_txt}，"
        f"出场 {'待定' if d_exit is None else d_exit}）",
        "",
        f"- 候选池 {rec['pool']} 只；面板 built_at {built_at}；记录生成 {rec['generated_at']}",
        f"- 收益列：{'未到期待补' if d_exit is None else '已出数'}（120d 出场日 {d_exit or '—'}）",
        "",
    ]
    for name in ("V0 现行", "SH1 成长不做行业中性", "SH2 估值只罚极端贵(>85分位)", "SH3 SH1+SH2"):
        top = rec["top30"].get(name) or []
        if not top:
            continue
        meta = {c["code"]: c for c in data[snap]}
        items = [f"{c}({meta[c]['industry']})" for c in top if c in meta]
        lines.append(f"- **{name}** Top{len(top)}：" + "、".join(items))
        n = rec.get("top30_n", {}).get(name)
        if rec["returns"].get(name) is not None:
            tag = "" if n is None or n >= _denom(name) else f"（⚠️ 缺票，有效 {n}/{_denom(name)}）"
            lines.append(f"  - 120d 超额：{_fmt_pct(rec['returns'][name])}{tag}")
    lines.append("")
    block = "\n".join(lines)
    if detail_re.search(text):
        text = detail_re.sub(lambda _: block, text, count=1)
    else:
        text = text.rstrip("\n") + "\n\n## 六、逐期 Top30 明细\n\n" + block + "\n"

    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(text, encoding="utf-8")

    print(f"recorded {rec['label']} <- snap {snap} (pool {rec['pool']}, returns {'pending' if d_exit is None else 'computed'})")
    print(f"records -> {rec_path}")
    print(f"ledger  -> {ledger}")


if __name__ == "__main__":
    main()
