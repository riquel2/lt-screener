"""观察池报告渲染：Markdown 周报 + 自包含 HTML 看板。

输入统一为 engine.screen() 的返回结构 + meta 字典，不依赖任何第三方库。
"""

from __future__ import annotations

import html
import json
from datetime import datetime
from typing import Any, Iterable, Mapping, Sequence

DISPLAY_COLS: list[tuple[str, str, str]] = [
    # (metrics key, 表头, 格式)  格式: num / pct / x / yi
    ("pe_ttm", "PE(TTM)", "num"),
    ("pb", "PB", "num"),
    ("roe", "ROE%", "pct"),
    ("revenue_yoy", "营收增速%", "pct"),
    ("profit_yoy", "净利增速%", "pct"),
    ("dividend_yield", "股息率%", "pct"),
    ("close_to_ma250", "距年线", "x"),
    ("pct_60d", "60日涨幅%", "pct"),
]


def _fmt(value: Any, kind: str = "num") -> str:
    """把指标格式化成人类可读字符串；None → '—'。"""
    if value is None or isinstance(value, bool):
        return "—"
    try:
        f = float(value)
    except (TypeError, ValueError):
        return str(value)
    if kind == "pct":
        return f"{f:.1f}"
    if kind == "x":
        return f"{f:.2f}"
    if kind == "yi":
        return f"{f / 1e8:.1f}亿"
    if abs(f) >= 1000:
        return f"{f:,.0f}"
    return f"{f:.2f}"


def _dim_label(rules: Mapping[str, Any]) -> dict[str, str]:
    dims = (rules.get("scoring") or {}).get("dimensions") or {}
    return {k: str(v.get("label") or k) for k, v in dims.items()}


def _dim_order(rules: Mapping[str, Any]) -> list[str]:
    dims = (rules.get("scoring") or {}).get("dimensions") or {}
    return list(dims.keys())


# ---------------------------------------------------------------------------
# Markdown 周报
# ---------------------------------------------------------------------------
def render_markdown(result: Mapping[str, Any], meta: Mapping[str, Any]) -> str:
    """渲染 Markdown 周报。"""
    rules = meta.get("rules") or {}
    labels = _dim_label(rules)
    order = _dim_order(rules)
    picked: Sequence[Mapping[str, Any]] = result.get("picked", [])
    stats = result.get("stats", {})
    lines: list[str] = []
    a = lines.append

    a(f"# 中长期选股周报 · {result.get('as_of')}")
    a("")
    a(f"> 生成时间：{meta.get('generated_at', '')} ｜ 数据源：{meta.get('source', '')} ｜ 引擎版本：{meta.get('version', '')}")
    a("")
    a("## 一、本期概览")
    a("")
    a("| 样本池 | 硬性排雷剔除 | 进入打分 | 入选观察池 |")
    a("| ---: | ---: | ---: | ---: |")
    a(f"| {stats.get('input', 0)} | {stats.get('rejected', 0)} | {stats.get('scored', 0)} | {stats.get('picked', 0)} |")
    a("")
    a("> 口径：样本池为本次抓取的 A 股快照；排雷剔除含趋势过滤与覆盖度不足；入选数受 `output.top_n` 截断。")
    a("")

    a("## 二、观察池（按综合分降序）")
    a("")
    if not picked:
        a("本期无标的通过全部规则（见第四节剔除原因分布）。")
        a("")
    else:
        # 相关性簇号：只有 run 阶段算出了收益序列并聚类时才显示该列（避免空列）
        has_cluster = any(r.get("cluster_id") is not None for r in picked)
        cl_sep = " ---: |" if has_cluster else ""
        head = "| 排名 | 代码 | 名称 | 行业 | " + ("簇 | " if has_cluster else "") + "综合分 | " + " | ".join(labels.get(d, d) for d in order) + " |"
        sep = "| ---: | --- | --- | --- | " + cl_sep + " ---: | " + " | ".join("---:" for _ in order) + " |"
        a(head)
        a(sep)
        for i, r in enumerate(picked, 1):
            dims = r.get("dimensions") or {}
            dim_cells = " | ".join(_fmt(dims.get(d)) for d in order)
            cid = r.get("cluster_id")
            cl_cell = f"{cid} | " if has_cluster else ""
            a(
                f"| {i} | {r.get('code')} | {r.get('name')} | {r.get('industry') or '—'} | "
                f"{cl_cell}{_fmt(r.get('score'))} | {dim_cells} |"
            )
        if has_cluster:
            groups: dict[int, list[str]] = {}
            for r in picked:
                if r.get("cluster_id") is not None:
                    groups.setdefault(int(r["cluster_id"]), []).append(str(r.get("name") or r.get("code")))
            multi = {k: v for k, v in groups.items() if len(v) > 1}
            if multi:
                a("")
                a("> 同簇（近 60 日收益 ρ ≥ 0.7 单链聚类，同簇合计权重上限 25%）："
                  + "；".join(f"簇 {k}: {'、'.join(v)}" for k, v in sorted(multi.items())))
        a("")
        a("### 关键指标")
        a("")
        a("| 代码 | 名称 | " + " | ".join(h for _, h, _ in DISPLAY_COLS) + " |")
        a("| --- | --- | " + " | ".join("---:" for _ in DISPLAY_COLS) + " |")
        for r in picked:
            m = r.get("metrics") or {}
            a(
                f"| {r.get('code')} | {r.get('name')} | "
                + " | ".join(_fmt(m.get(k), kind) for k, _, kind in DISPLAY_COLS)
                + " |"
            )
        a("")

        a("## 三、重点标的理由（前 5 名）")
        a("")
        for i, r in enumerate(picked[:5], 1):
            dims = r.get("dimensions") or {}
            m = r.get("metrics") or {}
            a(f"### {i}. {r.get('name')}（{r.get('code')}）· {r.get('industry') or '—'} · 综合 {_fmt(r.get('score'))}")
            a("")
            a(
                "维度分："
                + "；".join(
                    f"{labels.get(d, d)} {_fmt(dims.get(d))}" for d in order
                )
                + f"；覆盖度 {r.get('coverage', 0):.0%}"
            )
            a("")
            a(
                "关键数据："
                + "；".join(
                    f"{h} {_fmt(m.get(k), kind)}" for k, h, kind in DISPLAY_COLS[:7]
                )
            )
            if r.get("flags"):
                a("")
                a("提示：" + "；".join(r["flags"]))
            if r.get("missing_metrics"):
                a("")
                a("缺失指标（已按中性降权处理）：" + "、".join(r["missing_metrics"]))
            a("")

    a("## 四、剔除原因分布")
    a("")
    excl = result.get("exclusion_counts") or {}
    if excl:
        a("| 原因 | 只数 |")
        a("| --- | ---: |")
        for k, v in excl.items():
            a(f"| {k} | {v} |")
    else:
        a("（无）")
    a("")
    missing = result.get("missing_notes") or {}
    if missing:
        a("> 数据缺口记录（因字段缺失而无法判定的规则，不误判为命中）：" + "；".join(f"{k} × {v}" for k, v in missing.items()))
        a("")
    dq = result.get("data_quality") or {}
    if dq.get("dropped"):
        a("**因子层数据质量守卫**（B2，坏因子已丢弃、不计入维度分）：")
        a("")
        a("| 因子 | 原因 | 有效样本 | 不同取值 | 池子 |")
        a("| --- | --- | ---: | ---: | ---: |")
        for d in dq["dropped"]:
            a(f"| {d['field']} | {d['reason']} | {d['non_null']} | {d['distinct']} | {d['pool']} |")
        a("")
        a("> 口径：因子全体同值（方差趋零）或有效样本过少时，行业内百分位只会产出噪声分；"
          "守卫把它从打分中剔除并在此显式记录，而不是静默污染维度分。")
        a("")

    a("## 五、口径与边界")
    a("")
    a("- 硬性排雷：ST/退市风险、上市不足 2 年、TTM 亏损、ROE 为负、资产负债率过高（金融行业豁免）、流动性不足、市值过小、现金流背离、估值极端。")
    a("- 打分：每个指标先在所属行业内按中位秩百分位（0–100）换算，再按维度内权重加权；行业不足 8 只时并回全市场池。缺失维度不补 0，而是按权重覆盖度降级，覆盖度 < 70% 直接剔除。")
    a("- 财务口径：取最新报告期（如三季报为 1–9 月累计，**未年化**），并按公告日做 Point-in-Time 过滤（公告日晚于基准日的记录不采纳）。")
    a("- 趋势过滤：收盘价 / MA250 ≥ 0.97 才放行（硬门禁）；年线缺失（未取到 K 线 / 在粗排 top_k 之外）按未通过处理，不进入观察池。")
    a("- 本报告是**规则化筛选结果**，不预测涨跌、不构成投资建议；财报口径以数据源为准，实盘前请自行复核。")
    a("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# HTML 看板
# ---------------------------------------------------------------------------
def _esc(v: Any) -> str:
    return html.escape("" if v is None else str(v))


def _metric_chips(m: Mapping[str, Any], limit: int = 6) -> str:
    chips = []
    for k, h, kind in DISPLAY_COLS[:limit]:
        v = m.get(k)
        chips.append(
            f'<span class="chip"><span class="chip-k">{_esc(h)}</span>'
            f'<span class="chip-v">{_esc(_fmt(v, kind))}</span></span>'
        )
    return "".join(chips)


def render_html(result: Mapping[str, Any], meta: Mapping[str, Any]) -> str:
    """渲染自包含 HTML 看板（内联 CSS，无外部依赖）。"""
    rules = meta.get("rules") or {}
    labels = _dim_label(rules)
    order = _dim_order(rules)
    picked: Sequence[Mapping[str, Any]] = result.get("picked", [])
    stats = result.get("stats", {})
    excl = result.get("exclusion_counts") or {}
    max_excl = max(excl.values()) if excl else 1

    # 剔除原因条形
    excl_bars = "".join(
        f'<div class="bar-row"><span class="bar-label">{_esc(k)}</span>'
        f'<span class="bar-track"><span class="bar-fill" style="width:{v / max_excl * 100:.1f}%"></span></span>'
        f'<span class="bar-num">{v}</span></div>'
        for k, v in excl.items()
    ) or '<p class="muted">本期无剔除记录。</p>'

    # 入选均值雷达（用水平条表达四维均分）
    dim_avg = {}
    for d in order:
        vals = [r["dimensions"].get(d) for r in picked if (r.get("dimensions") or {}).get(d) is not None]
        dim_avg[d] = sum(vals) / len(vals) if vals else 0.0
    dim_rows = "".join(
        f'<div class="bar-row"><span class="bar-label">{_esc(labels.get(d, d))}</span>'
        f'<span class="bar-track"><span class="bar-fill alt" style="width:{dim_avg[d]:.1f}%"></span></span>'
        f'<span class="bar-num">{dim_avg[d]:.1f}</span></div>'
        for d in order
    )

    # 表格行
    has_cluster_html = any(r.get("cluster_id") is not None for r in picked)
    rows_html = []
    for i, r in enumerate(picked, 1):
        dims = r.get("dimensions") or {}
        dim_cells = "".join(
            f'<td class="num">{_esc(_fmt(dims.get(d)))}</td>' for d in order
        )
        flags = "".join(f'<span class="flag">{_esc(f)}</span>' for f in (r.get("flags") or []))
        cl_cell = (
            f"<td class='num'>{_esc(r.get('cluster_id') if r.get('cluster_id') is not None else '—')}</td>"
            if has_cluster_html else ""
        )
        rows_html.append(
            f"<tr><td class='num'>{i}</td><td><span class='code'>{_esc(r.get('code'))}</span></td>"
            f"<td class='name'>{_esc(r.get('name'))}</td><td>{_esc(r.get('industry') or '—')}</td>{cl_cell}"
            f"<td class='num strong'>{_esc(_fmt(r.get('score')))}</td>{dim_cells}"
            f"<td class='metrics'>{_metric_chips(r.get('metrics') or {})}</td>"
            f"<td>{flags}</td></tr>"
        )
    table_rows = "\n".join(rows_html) or (
        f"<tr><td colspan='{7 + len(order) + (1 if has_cluster_html else 0)}' class='muted' style='padding:24px'>"
        "本期无标的通过全部规则，请查看右侧剔除原因。</td></tr>"
    )

    # 重点卡片
    cards = []
    for i, r in enumerate(picked[:5], 1):
        dims = r.get("dimensions") or {}
        bars = "".join(
            f'<div class="mini-row"><span>{_esc(labels.get(d, d))}</span>'
            f'<span class="mini-track"><span class="mini-fill" style="width:{float(dims.get(d) or 0):.1f}%"></span></span>'
            f'<span class="mini-num">{_esc(_fmt(dims.get(d)))}</span></div>'
            for d in order
        )
        cards.append(
            f"<article class='card'>"
            f"<header><span class='rank'>#{i}</span>"
            f"<div><h3>{_esc(r.get('name'))} <span class='code'>{_esc(r.get('code'))}</span></h3>"
            f"<p class='sub'>{_esc(r.get('industry') or '—')} · 综合分 <b>{_esc(_fmt(r.get('score')))}</b> · 覆盖度 {r.get('coverage', 0):.0%}</p></div></header>"
            f"<div class='mini-bars'>{bars}</div>"
            f"<div class='chips'>{_metric_chips(r.get('metrics') or {}, 7)}</div>"
            f"</article>"
        )
    cards_html = "\n".join(cards) or '<p class="muted">暂无入选标的。</p>'

    missing = result.get("missing_notes") or {}
    missing_html = (
        "<span class='muted'>本次无字段缺失告警。</span>"
        if not missing
        else "".join(f'<span class="flag">{_esc(k)} × {v}</span>' for k, v in missing.items())
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>中长期选股台 · {_esc(result.get('as_of'))}</title>
<style>
  :root {{
    --bg:#f4f6fb; --card:#ffffff; --ink:#121826; --sub:#5b6577; --line:#e3e8f0;
    --accent:#2557d6; --accent-2:#0e9f8a; --warn:#b45309; --chip:#f1f4fa;
  }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:var(--bg); color:var(--ink); font-family:"PingFang SC","Microsoft YaHei",-apple-system,"Segoe UI",Roboto,sans-serif; line-height:1.55; }}
  .wrap {{ max-width:1240px; margin:0 auto; padding:28px 24px 60px; }}
  header.top {{ display:flex; flex-wrap:wrap; gap:14px; align-items:flex-end; justify-content:space-between; margin-bottom:22px; }}
  h1 {{ font-size:26px; margin:0 0 4px; letter-spacing:.5px; }}
  .meta {{ color:var(--sub); font-size:13px; }}
  .badge {{ display:inline-block; background:#e8efff; color:var(--accent); font-size:12px; padding:2px 10px; border-radius:999px; margin-right:6px; }}
  .grid {{ display:grid; grid-template-columns:repeat(4,1fr); gap:14px; margin-bottom:18px; }}
  .stat {{ background:var(--card); border:1px solid var(--line); border-radius:14px; padding:16px 18px; }}
  .stat .k {{ font-size:12px; color:var(--sub); }}
  .stat .v {{ font-size:30px; font-weight:700; letter-spacing:-.5px; }}
  .stat .d {{ font-size:12px; color:var(--sub); }}
  .two {{ display:grid; grid-template-columns:1.15fr .85fr; gap:14px; margin-bottom:18px; }}
  .panel {{ background:var(--card); border:1px solid var(--line); border-radius:14px; padding:18px; }}
  .panel h2 {{ font-size:15px; margin:0 0 14px; }}
  .bar-row {{ display:grid; grid-template-columns:minmax(140px, 46%) 1fr 44px; align-items:center; gap:10px; margin:8px 0; font-size:13px; }}
  .bar-label {{ color:var(--sub); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }}
  .bar-track {{ background:#eef1f7; height:9px; border-radius:99px; overflow:hidden; }}
  .bar-fill {{ display:block; height:100%; background:linear-gradient(90deg,#7aa2ff,#2557d6); border-radius:99px; }}
  .bar-fill.alt {{ background:linear-gradient(90deg,#67d6c4,#0e9f8a); }}
  .bar-num {{ text-align:right; font-variant-numeric:tabular-nums; font-weight:600; }}
  .tablewrap {{ background:var(--card); border:1px solid var(--line); border-radius:14px; overflow:auto; margin-bottom:18px; }}
  table {{ width:100%; border-collapse:collapse; min-width:1020px; font-size:13px; }}
  thead th {{ position:sticky; top:0; background:#f8fafc; color:var(--sub); font-weight:600; text-align:left; padding:11px 10px; border-bottom:1px solid var(--line); white-space:nowrap; }}
  tbody td {{ padding:10px; border-bottom:1px solid #eef1f6; vertical-align:middle; }}
  tbody tr:hover {{ background:#fafcff; }}
  td.num, th.num {{ text-align:right; font-variant-numeric:tabular-nums; }}
  td.strong {{ font-weight:700; color:var(--accent); }}
  .code {{ font-family:ui-monospace,SFMono-Regular,Consolas,monospace; font-size:12px; color:#4b5565; background:var(--chip); padding:1px 6px; border-radius:5px; }}
  .name {{ font-weight:600; }}
  .chips {{ display:flex; flex-wrap:wrap; gap:6px; }}
  .chip {{ background:var(--chip); border-radius:7px; padding:2px 7px; font-size:11px; display:inline-flex; gap:5px; }}
  .chip-k {{ color:var(--sub); }}
  .chip-v {{ font-weight:600; }}
  .flag {{ display:inline-block; background:#fff5e6; color:var(--warn); border-radius:6px; padding:1px 7px; font-size:11px; margin:1px 2px; }}
  .cards {{ display:grid; grid-template-columns:repeat(auto-fill,minmax(300px,1fr)); gap:14px; }}
  .card {{ background:var(--card); border:1px solid var(--line); border-radius:14px; padding:16px; }}
  .card header {{ display:flex; gap:10px; align-items:flex-start; }}
  .rank {{ font-weight:700; color:var(--accent); font-size:15px; padding-top:2px; }}
  .card h3 {{ margin:0; font-size:16px; }}
  .sub {{ margin:3px 0 12px; font-size:12px; color:var(--sub); }}
  .mini-bars {{ margin-bottom:10px; }}
  .mini-row {{ display:grid; grid-template-columns:72px 1fr 36px; gap:8px; align-items:center; font-size:12px; margin:4px 0; color:var(--sub); }}
  .mini-track {{ height:7px; background:#eef1f7; border-radius:99px; overflow:hidden; }}
  .mini-fill {{ display:block; height:100%; background:linear-gradient(90deg,#7aa2ff,#2557d6); border-radius:99px; }}
  .mini-num {{ text-align:right; font-variant-numeric:tabular-nums; }}
  .muted {{ color:var(--sub); font-size:13px; }}
  footer {{ margin-top:26px; color:var(--sub); font-size:12px; line-height:1.8; }}
  @media (max-width:900px) {{ .grid {{ grid-template-columns:repeat(2,1fr); }} .two {{ grid-template-columns:1fr; }} }}
</style>
</head>
<body>
<div class="wrap">
  <header class="top">
    <div>
      <h1>中长期选股台 · 观察池</h1>
      <div class="meta">基准日 {_esc(result.get('as_of'))} ｜ 生成 {_esc(meta.get('generated_at', ''))} ｜ 数据源 {_esc(meta.get('source', ''))}</div>
    </div>
    <div>
      <span class="badge">规则驱动</span><span class="badge">行业内中性化</span><span class="badge">规则可复算</span>
    </div>
  </header>

  <section class="grid">
    <div class="stat"><div class="k">样本池</div><div class="v">{stats.get('input', 0)}</div><div class="d">本次抓取的 A 股快照</div></div>
    <div class="stat"><div class="k">硬性排雷剔除</div><div class="v">{stats.get('rejected', 0)}</div><div class="d">含趋势过滤 / 覆盖不足</div></div>
    <div class="stat"><div class="k">进入打分</div><div class="v">{stats.get('scored', 0)}</div><div class="d">通过排雷与趋势闸门</div></div>
    <div class="stat"><div class="k">入选观察池</div><div class="v">{stats.get('picked', 0)}</div><div class="d">上限 {rules.get('output', {}).get('top_n', 30)} 只</div></div>
  </section>

  <section class="two">
    <div class="panel"><h2>一、硬性排雷：剔除原因分布</h2>{excl_bars}</div>
    <div class="panel"><h2>二、入选标的维度均分（0–100）</h2>{dim_rows}
      <h2 style="margin-top:18px">数据缺口记录</h2><div class="chips">{missing_html}</div>
    </div>
  </section>

  <section class="tablewrap">
    <table>
      <thead><tr>
        <th class="num">#</th><th>代码</th><th>名称</th><th>行业</th>
        {('<th class="num">簇</th>' if has_cluster_html else '')}
        <th class="num">综合分</th>
        {''.join(f'<th class="num">{_esc(labels.get(d, d))}</th>' for d in order)}
        <th>关键指标</th><th>提示</th>
      </tr></thead>
      <tbody>{table_rows}</tbody>
    </table>
  </section>

  <h2 style="font-size:16px;margin:0 0 12px">三、重点标的（前 5 名）</h2>
  <section class="cards">{cards_html}</section>

  <footer>
    <p><b>口径说明</b>：硬性排雷（ST/退市、上市不足 2 年、TTM 亏损、ROE 为负、高负债（金融豁免）、流动性不足、市值过小、现金流背离、估值极端）→ 行业内中位秩百分位打分（质量 / 成长 / 估值 / 股东回报，缺失维度按覆盖度降级，覆盖度 &lt; 70% 剔除）→ 趋势闸门（收盘 / MA250 ≥ 0.97）。财务指标取最新报告期（未年化），按公告日做 Point-in-Time 过滤。</p>
    <p><b>边界</b>：本看板是规则化筛选结果，不预测涨跌、不构成投资建议。财报口径与数据延迟以数据源为准；实盘前请自行复核，并注意样本内打分不代表未来收益。</p>
  </footer>
</div>
</body>
</html>
"""
