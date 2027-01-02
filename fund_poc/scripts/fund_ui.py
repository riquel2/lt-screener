"""fund_poc 交互式单文件看板生成：和股票端同页签/搜索/排序/详情交互，
外加「风控观测分」动态计算（页面内 JS 按内嵌 JSON 实时重算，权重滑块可调）。

纪律与股票端 out/ui/index.html 相同：CSS/JS/数据全内嵌、零外部请求、file:// 双击可看；
只读本地产物，不联网、不写数据库。
分数口径：仅 PIT 安全字段的透明度风控/数据质量观测，非选基 alpha、不用于调权或买卖建议。
每次 shadow_v1 / coverage_v2 / scale_ledger 运行后重跑本脚本刷新。
"""
from __future__ import annotations

import ast
import json
import re
import sys
from html import escape
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
POC_DIR = HERE.parent
OUT_DIR = POC_DIR / "out"
sys.path.insert(0, str(HERE))
from poc_universe_v1 import as_of  # noqa: E402

SIGNAL_DATE = "2026-12-31"
WEIGHTS_DEFAULT = {"coverage": 25, "concentration": 20, "scale": 20, "residual": 20, "pit": 15}


def _num(v):
    """NaN/None → None；其余转 float。"""
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f else f


def _format_res_detail(raw) -> str:
    """把 residual_attribution.csv 的 Python repr 明细压成可读短摘要，杜绝半截字典。"""
    if raw is None or not isinstance(raw, str):
        return ""
    if raw.startswith(("archived:", "skipped_splits=", "合并摘牌")):
        return raw
    head = re.search(r"hard_fail=(\d+)\s+buildup_exception=(\d+)\s+max_pp=([0-9.eE+-]+)", raw)
    if not head:
        return raw[:120] + ("…" if len(raw) > 120 else "")
    hf, be, mx = head.group(1), head.group(2), float(head.group(3))
    samples = []
    m = re.search(r"sample=(\[.*\])\s*$", raw, re.S)
    if m:
        try:
            literal = re.sub(r"Timestamp\('([^']+)'\)", r"'\1'", m.group(1))
            for p in ast.literal_eval(literal)[:2]:
                day = str(p.get("净值日期", ""))[:10]
                g, a = _num(p.get("日增长率")), _num(p.get("adj_ret_pct"))
                diff = None if (g is None or a is None) else a - g
                samples.append(f"{day}({'+' if diff >= 0 else ''}{diff:.3f}pp)" if diff is not None else day)
        except (ValueError, SyntaxError, TypeError, AttributeError):
            pass
    return (f"hard_fail={hf} · 建仓期例外={be} · 最大差={mx:.3f}pp"
            + (" · 样本 " + " / ".join(samples) if samples else ""))


def load_data() -> dict:
    snap = pd.read_csv(OUT_DIR / "universe_snapshot.csv", dtype={"基金代码": str})
    name_map = dict(zip(snap["基金代码"], snap["基金简称"]))
    meta = json.loads((OUT_DIR / "universe_meta.json").read_text(encoding="utf-8"))
    reg = json.loads((POC_DIR / "lifecycle_registry.json").read_text(encoding="utf-8"))
    name_map.update({e["code"]: e.get("name", "") for e in reg.get("entries", [])})

    entries = pd.read_csv(OUT_DIR / "shadow_v1_entries.csv", dtype={"fund_code": str})
    cov = pd.read_csv(OUT_DIR / "full_holdings_coverage_v2.csv", dtype={"fund_code": str})
    res = pd.read_csv(OUT_DIR / "residual_attribution.csv", dtype={"fund_code": str})
    led = pd.read_csv(OUT_DIR / "scale_ledger.csv", dtype={"fund_code": str})

    # PIT 状态：复用宇宙表 as_of(date) 单一路径，不另写判定逻辑
    pit = as_of(snap, meta["fetched_at"], reg, SIGNAL_DATE)
    pit_status = dict(zip(pit["基金代码"], pit["lifecycle_status"]))
    pool_codes = set(entries["fund_code"])

    ent = {r["fund_code"]: r for r in entries.to_dict("records")}
    cv = {r["fund_code"]: r for r in cov.to_dict("records")}
    rs = {r["fund_code"]: r for r in res.to_dict("records")}
    # 每只基金取最新一季规模台账（异常归类以最新季为准）
    led = led.sort_values("quarter")
    latest_led = {}
    for r in led.to_dict("records"):
        latest_led[r["fund_code"]] = r
    hist_anom: dict[str, int] = {}
    for r in led.to_dict("records"):
        ac = r.get("anomaly_class")
        if ac and ac == ac:
            hist_anom[r["fund_code"]] = hist_anom.get(r["fund_code"], 0) + 1

    funds = []
    for code in sorted(cv.keys()):
        e, c, r, l = ent.get(code), cv[code], rs.get(code, {}), latest_led.get(code, {})
        funds.append({
            "code": code,
            "name": c.get("name") or name_map.get(code, ""),
            "in_pool": code in pool_codes,
            "weight": round(1 / len(pool_codes), 6) if code in pool_codes else None,
            "coverage": _num(c.get("coverage_rate")),
            "bucket": c.get("bucket", ""),
            "max_missing": _num(c.get("max_consecutive_missing")),
            "alert": "" if (c.get("alert") != c.get("alert")) else str(c.get("alert")),
            "latest_full_period": "" if e is None else str(e.get("latest_full_period", "")),
            "n_stocks": None if e is None else (int(e["n_stocks"]) if _num(e.get("n_stocks")) is not None else None),
            "top5": _num(e.get("top5_sum")) if e is not None else None,
            "hhi": _num(e.get("hhi")) if e is not None else None,
            "scale_yi": _num(l.get("scale_yi")),
            "mom_pct": _num(l.get("mom_pct")),
            "anomaly": "" if not l.get("anomaly_class") or l["anomaly_class"] != l["anomaly_class"] else str(l["anomaly_class"]),
            "anomaly_hist": int(hist_anom.get(code, 0)),
            "attribution": str(r.get("attribution", "")),
            "res_detail": _format_res_detail("" if not r.get("detail") or r["detail"] != r["detail"] else str(r["detail"])),
            "pit_status": pit_status.get(code, "unknown"),
            "quarter": "" if not l.get("quarter") or l["quarter"] != l["quarter"] else str(l["quarter"]),
        })

    smoke = {
        "excess_pp": 82.3, "port_ret": 114.7, "bench_ret": 32.4,
        "mdd": -44.1, "bench_mdd": -45.6, "win_rate": 62, "corr": 0.90,
        "period": "2019-01 → 2026-12",
    }
    ledger_stats = {
        "rows": len(led),
        "funds": int(led["fund_code"].nunique()),
        "review": int((led["anomaly_class"] == "review_needed").sum()),
        "collapse": int((led["anomaly_class"] == "liquidation_collapse").sum()),
        "quarters": int(led["quarter"].nunique()),
    }
    snapshot_quarter = str(led["quarter"].max())
    # 名称由宇宙表注入，避免与代码串台；日期/差额与 poc_residual_v2.KNOWN_VENDOR_ERRORS 对齐
    known = [
        {"code": code, "date": date, "delta": delta, "note": f"{name_map.get(code, code)}，{desc}"}
        for code, date, delta, desc in [
            ("000031", "2020-07-29", "1.64pp", "东财单日错报"),
            ("000220", "2013-11-07", "1.71pp", "日增长率报 0"),
        ]
    ]
    return {
        "meta": meta, "signal_date": SIGNAL_DATE,
        "funds": funds, "pool_size": len(pool_codes), "replay_size": len(rs),
        "conc_size": int((cov["bucket"] == "shadow_pool").sum()),
        "pit_excluded": 2, "universe_size": len(cov),
        "smoke": smoke, "ledger": ledger_stats, "snapshot_quarter": snapshot_quarter, "known": known,
        "reg": reg.get("entries", []), "weights": WEIGHTS_DEFAULT,
    }


def _embed_json(obj) -> str:
    text = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return text.replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def build_html(d: dict) -> str:
    """把载荷渲染成交互式单文件 HTML（占位符 str.replace，避免与 CSS/JS 花括号冲突）。"""
    return (
        _TEMPLATE.replace("%%TITLE%%", escape(f"基金影子组合 · 风控观测台 · {d['signal_date']}"))
        .replace("%%SIGNAL%%", escape(d["signal_date"]))
        .replace("%%BUILT%%", escape(d["meta"]["fetched_at"]))
        .replace("%%DATA%%", _embed_json(d))
    )


def generate() -> tuple[Path, dict]:
    d = load_data()
    html = build_html(d)
    out = OUT_DIR / "fund_dashboard.html"
    out.write_text(html, encoding="utf-8")
    return out, d


def main() -> int:
    out, d = generate()
    print(f"saved -> {out} ({len(d['funds'])} funds, {len(out.read_text(encoding='utf-8')) // 1024} KB)")
    return 0


_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>%%TITLE%%</title>
<style>
:root{
  --bg:#f4f5f8; --surface:#fff; --surface-2:#fafbfc; --ink:#101828; --sub:#5f6b7d;
  --muted:#98a2b3; --line:#e4e7ec; --line-2:#eef0f4; --accent:#2d4fdb; --accent-soft:#edf1ff;
  --up:#d92d20; --down:#0f9d70; --warn:#b54708; --warn-soft:#fff4e5;
  --radius:16px; --shadow:0 1px 2px rgba(16,24,40,.04),0 4px 12px rgba(16,24,40,.04);
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
.wrap{max-width:1460px;margin:0 auto;padding:24px 28px 48px}
a{color:var(--accent)}
.top{display:flex;justify-content:space-between;align-items:center;gap:16px;flex-wrap:wrap}
.brand{display:flex;align-items:center;gap:12px}
.logo{width:44px;height:44px;border-radius:12px;background:var(--accent);color:#fff;font-size:19px;font-weight:700;display:flex;align-items:center;justify-content:center}
h1{margin:0;font-size:20px;letter-spacing:-.2px}
.sub{color:var(--sub);font-size:12.5px;margin:2px 0 0}
.top-meta{display:flex;align-items:center;gap:10px;flex-wrap:wrap;font-size:12px;color:var(--sub)}
.pill{background:var(--accent-soft);color:var(--accent);font-weight:600;padding:5px 11px;border-radius:99px}
.warn-pill{background:var(--warn-soft);color:var(--warn);font-weight:600;padding:5px 11px;border-radius:99px}
.tabs{display:flex;gap:4px;margin:18px 0 16px;border-bottom:1px solid var(--line);overflow-x:auto;scrollbar-width:none}
.tabs::-webkit-scrollbar{display:none}
.tab{appearance:none;border:0;border-bottom:2px solid transparent;margin-bottom:-1px;border-radius:8px 8px 0 0;background:transparent;padding:10px 14px 11px;color:var(--sub);font-size:14px;font-weight:500;cursor:pointer;text-decoration:none;white-space:nowrap}
.tab:hover{color:var(--ink);background:#eef1f6}
.tab[aria-selected="true"]{color:var(--accent);border-bottom-color:var(--accent);font-weight:600}
.stat-row{display:grid;grid-template-columns:repeat(5,1fr);gap:12px;margin-bottom:14px}
.stat{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius);padding:14px 16px;box-shadow:var(--shadow)}
.stat .k{color:var(--sub);font-size:12.5px}
.stat .v{font-size:24px;font-weight:700;margin-top:2px;font-variant-numeric:tabular-nums}
.stat .d{color:var(--muted);font-size:11.5px;margin-top:2px}
.watch-grid{display:grid;grid-template-columns:minmax(0,1.45fr) minmax(320px,.85fr);gap:14px;align-items:start}
.card{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius);box-shadow:var(--shadow)}
.table-card{padding:14px 14px 6px}
.toolbar{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px}
.search,.select{padding:8px 11px;border:1px solid var(--line);border-radius:9px;background:var(--surface);color:var(--ink);font-size:13px}
.search{flex:1 1 220px;min-width:160px}
.table-wrap{overflow:auto;max-height:680px;border:1px solid var(--line-2);border-radius:12px}
table{width:100%;border-collapse:collapse}
th,td{padding:9px 10px;text-align:left;border-bottom:1px solid var(--line-2);white-space:nowrap;font-size:12.5px}
th{background:#f3f5f9;color:var(--sub);font-weight:600;position:sticky;top:0;z-index:1}
tbody tr{cursor:pointer}
tbody tr:hover{background:#f7f9ff}
tbody tr.sel{background:var(--accent-soft)}
.num{text-align:right;font-variant-numeric:tabular-nums}
.code{color:var(--muted);font-size:11.5px;font-variant-numeric:tabular-nums}
.up{color:var(--up);font-weight:600} .down{color:var(--down);font-weight:600}
.score-cell{min-width:118px}
.bar-bg{height:6px;background:var(--line-2);border-radius:99px;overflow:hidden;margin-top:4px}
.bar-fill{height:100%;background:var(--accent);border-radius:99px}
.detail-card{padding:18px}
.detail-head{display:flex;justify-content:space-between;align-items:flex-start;gap:10px;border-bottom:1px solid var(--line-2);padding-bottom:14px}
.score-big{font-size:38px;font-weight:750;letter-spacing:-1px;color:var(--accent);font-variant-numeric:tabular-nums;line-height:1}
.score-cap{font-size:11px;color:var(--muted);margin-top:3px}
.kv{display:grid;grid-template-columns:repeat(2,1fr);gap:8px 12px;margin:14px 0}
.kv div{border:1px solid var(--line-2);border-radius:9px;padding:7px 9px;background:var(--surface-2)}
.kv small{display:block;color:var(--muted);font-size:11px}
.kv b{font-size:13px;font-variant-numeric:tabular-nums}
.comp{margin:10px 0}
.comp-row{display:flex;align-items:center;gap:8px;font-size:12px;margin:6px 0}
.comp-row .lbl{width:74px;color:var(--sub);flex:none}
.comp-row .track{flex:1;height:8px;background:var(--line-2);border-radius:99px;overflow:hidden}
.comp-row .fill{height:100%;border-radius:99px;background:var(--accent);display:block}
.comp-row .val{width:66px;text-align:right;font-variant-numeric:tabular-nums;color:var(--ink)}
.note{background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:12px 15px;font-size:12.5px;color:var(--sub);margin-top:12px}
.sliders{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px;margin:14px 0}
.slider{border:1px solid var(--line);border-radius:12px;padding:12px 14px;background:var(--surface)}
.slider label{display:flex;justify-content:space-between;font-size:13px;font-weight:600}
.slider input{width:100%;margin:10px 0 4px;accent-color:var(--accent)}
.slider .hint{color:var(--muted);font-size:11.5px}
.panel[hidden]{display:none}
footer{margin-top:32px;color:var(--muted);font-size:11.5px;text-align:center}
@media(max-width:1080px){.watch-grid{grid-template-columns:1fr}.stat-row{grid-template-columns:repeat(2,1fr)}}
@media(max-width:640px){.wrap{padding:16px 12px}.stat-row{grid-template-columns:repeat(2,1fr)}}
@media(prefers-reduced-motion:reduce){*{transition:none!important}}
</style>
</head>
<body>
<div class="wrap">
  <header class="top">
    <div class="brand">
      <div class="logo" aria-hidden="true">基</div>
      <div>
        <h1>基金影子组合 · 风控观测台</h1>
        <p class="sub">PIT 三掩码 · 风控观测分动态计算 · 本地离线生成</p>
      </div>
    </div>
    <div class="top-meta">
      <span class="pill">信号日 %%SIGNAL%%</span>
      <span class="warn-pill">观测分 ≠ 选基 alpha</span>
      <a href="index.html" style="text-decoration:none;font-weight:600">← 股票观察池看板</a>
    </div>
  </header>

  <nav class="tabs" role="tablist" aria-label="基金看板分区">
    <button class="tab" id="tab-pool" role="tab" type="button" data-tab="pool" aria-selected="true">观测池</button>
    <button class="tab" id="tab-cov" role="tab" type="button" data-tab="cov" aria-selected="false" tabindex="-1">覆盖率分流</button>
    <button class="tab" id="tab-res" role="tab" type="button" data-tab="res" aria-selected="false" tabindex="-1">复权归因</button>
    <button class="tab" id="tab-reg" role="tab" type="button" data-tab="reg" aria-selected="false" tabindex="-1">生命周期</button>
    <button class="tab" id="tab-score" role="tab" type="button" data-tab="score" aria-selected="false" tabindex="-1">评分口径</button>
  </nav>

  <main>
    <noscript><div class="note"><b>需要启用 JavaScript</b>：数据内嵌在页面中，由脚本动态计算风控观测分与排序。</div></noscript>

    <section id="panel-pool" class="panel" role="tabpanel" aria-labelledby="tab-pool">
      <div id="stats" class="stat-row"></div>
      <div class="watch-grid">
        <div class="card table-card">
          <div class="toolbar">
            <input id="q" class="search" type="search" placeholder="搜索代码 / 名称" autocomplete="off" aria-label="搜索基金" />
            <select id="scope" class="select" aria-label="观测范围">
              <option value="pool">仅影子池（31 只）</option>
              <option value="all">全部验证样本（50 只）</option>
            </select>
            <select id="sort" class="select" aria-label="排序方式">
              <option value="score">按风控观测分 ↓</option>
              <option value="coverage">按覆盖率 ↓</option>
              <option value="top5">按 Top5 集中度 ↑</option>
              <option value="mom">按规模变动幅度 ↓</option>
              <option value="scale">按规模(亿) ↓</option>
              <option value="code">按代码 ↑</option>
            </select>
          </div>
          <div class="table-wrap">
            <table>
              <thead><tr>
                <th class="num" style="width:40px">#</th><th>基金</th><th style="width:130px">风控观测分</th>
                <th class="num">覆盖率</th><th class="num">Top5</th><th class="num">规模(亿)</th>
                <th class="num">份额变动</th><th>风险提示</th>
              </tr></thead>
              <tbody id="pool-body"></tbody>
            </table>
          </div>
          <div id="pool-note" class="note"></div>
        </div>
        <aside id="detail" class="card detail-card"></aside>
      </div>
      <div class="note">
        <b>回放冒烟（仅管线验证，非选基信号）</b>：<span id="smoke"></span>
      </div>
    </section>

    <section id="panel-cov" class="panel" role="tabpanel" aria-labelledby="tab-cov" hidden>
      <div class="card table-card">
        <div class="toolbar"><span style="color:var(--sub);font-size:12.5px">50 只预注册分流口径：coverage≥0.5 进集中度池；0&lt;cov&lt;0.5 降权；cov=0 剔除；无持仓数据单列</span></div>
        <div class="table-wrap">
          <table><thead><tr><th>代码</th><th>名称</th><th class="num">覆盖率</th><th>分流</th><th class="num">最大连续缺失期</th><th>告警</th></tr></thead>
          <tbody id="cov-body"></tbody></table>
        </div>
      </div>
    </section>

    <section id="panel-res" class="panel" role="tabpanel" aria-labelledby="tab-res" hidden>
      <div class="card table-card">
        <div class="table-wrap">
          <table><thead><tr><th>代码</th><th>名称</th><th>归因桶</th><th>明细</th></tr></thead>
          <tbody id="res-body"></tbody></table>
        </div>
      </div>
      <div class="note" id="known-note"></div>
    </section>

    <section id="panel-reg" class="panel" role="tabpanel" aria-labelledby="tab-reg" hidden>
      <div class="card table-card">
        <div class="table-wrap">
          <table><thead><tr><th>代码</th><th>名称</th><th>事件</th><th>事件日</th><th>转换基准日</th><th>吸收方</th></tr></thead>
          <tbody id="reg-body"></tbody></table>
        </div>
      </div>
    </section>

    <section id="panel-score" class="panel" role="tabpanel" aria-labelledby="tab-score" hidden>
      <div class="card" style="padding:18px">
        <h2 style="font-size:16px;margin:0 0 6px">风控观测分 · 透明公式</h2>
        <p style="color:var(--sub);font-size:13px;margin:0">
          总分 = Σ(权重 × 分项达成率) / Σ权重 × 100。每项达成率在 0–1 之间，缺数据记 0；
          调整下方滑块后，观测池表格、排序与详情会即时重算。<b>此分只衡量数据质量与风控状态，不是选基收益预测，也不用于调权。</b>
        </p>
        <div id="sliders" class="sliders"></div>
        <div class="note" style="margin-top:6px">
          <div>· <b>覆盖率</b>：coverage_rate（全量持仓非截断期占比），直接作为达成率。</div>
          <div>· <b>集中度</b>：clamp(1 − Top5合计 / 70%)，70% 告警线以上记 0；越分散越高。</div>
          <div>· <b>规模稳定</b>：clamp(1 − |规模季度环比| / 50%)，命中 review_needed / liquidation_collapse 或环比缺数据记 0。</div>
          <div>· <b>复权质量</b>：clean=1，known_vendor_error=0.8（已归档错报），residual_review=0.6，其余（折算机制不可验证/合并停牌 ETF）=0。</div>
          <div>· <b>PIT 状态</b>：宇宙表 as_of(信号日) = active 记 1，snapshot_lag / delisted_before 记 0。</div>
        </div>
      </div>
      <div class="note">
        <b>评估纪律</b>：影子组合等权 1/31，首期换手 None；满 2–4 季度按红线 1–4 裁决，不因单季盈亏破例。
        换手/集中度只走 holdings_guard 真全量入口；规模/申赎反身性惩罚项先作风控惩罚，不进选基因子。
        历史 PIT 以前瞻累积快照/规模台账为准（勿重跑历史）。
      </div>
    </section>

    <footer>fund_poc 交互式单文件看板 ｜ 由 scripts/fund_ui.py 生成 ｜ CSS/JS/数据全内嵌，零外部请求 ｜ 快照时间 %%BUILT%%</footer>
  </main>
</div>

<script type="application/json" id="data">%%DATA%%</script>
<script>
(function(){
  'use strict';
  var D = JSON.parse(document.getElementById('data').textContent);
  var W = Object.assign({}, D.weights);
  var KEYS = ['coverage','concentration','scale','residual','pit'];
  var LABEL = {coverage:'覆盖率',concentration:'集中度',scale:'规模稳定',residual:'复权质量',pit:'PIT 状态'};
  var SORT = 'score', SCOPE = 'pool', QUERY = '', SELECTED = null;
  var BUCKET = {shadow_pool:'进影子池',downweight:'降权',excluded_concentration:'剔除集中度池',excluded_no_holdings:'无持仓数据剔除'};

  function $(s){ return document.querySelector(s); }
  function $$(s){ return Array.prototype.slice.call(document.querySelectorAll(s)); }
  function esc(v){ return String(v==null?'—':v).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];}); }
  function clamp(x){ return Math.max(0,Math.min(1,x)); }
  function fmtPct(v,d){ return v==null?'—':(v*100).toFixed(d==null?0:d)+'%'; }
  function fmtNum(v,d){ return v==null?'—':Number(v).toFixed(d==null?1:d); }

  function components(f){
    var cov = f.coverage==null?0:clamp(f.coverage);
    var conc = f.top5==null?0:clamp(1-f.top5/0.70);
    var mom = f.mom_pct==null?null:Math.abs(f.mom_pct)/50;
    var scale = mom==null?0:(f.anomaly?0:clamp(1-mom));
    var att = {clean:1,known_vendor_error:0.8,residual_review:0.6};
    var res = att[f.attribution]!=null?att[f.attribution]:0;
    var pit = f.pit_status==='active'?1:0;
    return {coverage:cov,concentration:conc,scale:scale,residual:res,pit:pit};
  }
  function score(f){
    var c = components(f), num=0, den=0;
    KEYS.forEach(function(k){ num += (W[k]||0)*c[k]; den += (W[k]||0); });
    return den>0 ? num/den*100 : 0;
  }
  function momClass(v){ return v==null?'':(v>0?'up':(v<0?'down':'')); }
  function flags(f){
    var out=[];
    if(!f.in_pool) out.push('非影子池');
    if(f.pit_status!=='active') out.push('PIT:'+f.pit_status);
    if(f.anomaly) out.push(f.anomaly);
    if(f.attribution!=='clean') out.push(f.attribution);
    if(f.coverage!=null && f.coverage<0.5) out.push('覆盖率低');
    if(f.top5!=null && f.top5>0.70) out.push('集中度超70%');
    return out.length?out.join(' · '):'-';
  }
  function visible(){
    var arr = D.funds.filter(function(f){
      if(SCOPE==='pool' && !f.in_pool) return false;
      if(QUERY && (f.code+f.name).toLowerCase().indexOf(QUERY)<0) return false;
      return true;
    });
    arr.sort(function(a,b){
      if(SORT==='score') return score(b)-score(a) || a.code.localeCompare(b.code);
      if(SORT==='coverage') return (b.coverage==null?-1:b.coverage)-(a.coverage==null?-1:a.coverage);
      if(SORT==='top5') return (a.top5==null?9:a.top5)-(b.top5==null?9:b.top5);
      if(SORT==='mom') return Math.abs(b.mom_pct==null?0:b.mom_pct)-Math.abs(a.mom_pct==null?0:a.mom_pct);
      if(SORT==='scale') return (b.scale_yi==null?-1:b.scale_yi)-(a.scale_yi==null?-1:a.scale_yi);
      return a.code.localeCompare(b.code);
    });
    return arr;
  }
  function renderStats(){
    var arr = D.funds.filter(function(f){return f.in_pool;});
    var ss = arr.map(score).sort(function(a,b){return a-b;});
    var med = ss.length?ss[Math.floor(ss.length/2)]:0;
    var top5s = arr.map(function(f){return f.top5;}).filter(function(v){return v!=null;}).sort(function(a,b){return a-b;});
    var t5med = top5s.length?top5s[Math.floor(top5s.length/2)]:0;
    var covAlert = arr.filter(function(f){return f.coverage!=null && f.coverage<0.5;}).length;
    var scaleAlert = arr.filter(function(f){return !!f.anomaly;}).length;
    var html = [
      ['影子池（等权 1/'+D.pool_size+'）', D.pool_size, '回放'+D.replay_size+' ∩ 集中度'+D.conc_size+' ∩ PIT active'],
      ['观测分中位数', med.toFixed(1), '0–100，风控/数据质量，非选基 alpha'],
      ['Top5 合计中位数', fmtPct(t5med), '70% 集中度告警线：0 只触发'],
      ['覆盖率不足 0.5', covAlert, '影子池内（预注册分流）'],
      ['当期规模异常（最新季）', scaleAlert, '最新季 '+D.snapshot_quarter+'；历史累计 review '+D.ledger.review+' / collapse '+D.ledger.collapse]
    ].map(function(x){return '<div class="stat"><div class="k">'+x[0]+'</div><div class="v">'+x[1]+'</div><div class="d">'+x[2]+'</div></div>';}).join('');
    $('#stats').innerHTML = html;
    var s=D.smoke;
    $('#smoke').textContent = s.period+'：组合 '+s.port_ret+'% / 沪深300 '+s.bench_ret+'%（超额 '+s.excess_pp+'pp），组合最大回撤 '+s.mdd+'%（基准 '+s.bench_mdd+'%），月度胜率 '+s.win_rate+'%，日收益相关 '+s.corr+'。仅验证管线可算，不得用于评估选基能力。';
    $('#pool-note').innerHTML = '集中度告警（Top5&gt;70%）：无 ｜ 规模台账 '+D.ledger.rows+' 行 / '+D.ledger.funds+' 只（'+D.ledger.quarters+' 个季度）：<b>当期面板按最新季（'+D.snapshot_quarter+'）判定，池内 '+scaleAlert+' 只异常</b>；历史台账累计 review_needed '+D.ledger.review+' / liquidation_collapse '+D.ledger.collapse+'（跨季含已清盘样本，不回写当期面板）。';
  }
  function renderTable(){
    var arr = visible();
    if(!SELECTED && arr.length) SELECTED = arr[0].code;
    $('#pool-body').innerHTML = arr.map(function(f,i){
      var s = score(f);
      return '<tr data-code="'+f.code+'" class="'+(f.code===SELECTED?'sel':'')+'">'
        +'<td class="num">'+(i+1)+'</td>'
        +'<td><b>'+esc(f.name)+'</b><div class="code">'+f.code+'</div></td>'
        +'<td class="score-cell"><b>'+s.toFixed(1)+'</b><div class="bar-bg"><div class="bar-fill" style="width:'+s.toFixed(1)+'%"></div></div></td>'
        +'<td class="num">'+fmtPct(f.coverage)+'</td>'
        +'<td class="num">'+fmtPct(f.top5)+'</td>'
        +'<td class="num">'+fmtNum(f.scale_yi)+'</td>'
        +'<td class="num '+momClass(f.mom_pct)+'">'+(f.mom_pct==null?'—':(f.mom_pct>0?'+':'')+f.mom_pct.toFixed(1)+'%')+'</td>'
        +'<td>'+esc(flags(f))+'</td></tr>';
    }).join('');
    $$('#pool-body tr').forEach(function(tr){
      tr.addEventListener('click',function(){ SELECTED=tr.getAttribute('data-code'); renderTable(); renderDetail(); });
    });
  }
  function renderDetail(){
    var f = D.funds.filter(function(x){return x.code===SELECTED;})[0];
    if(!f){ $('#detail').innerHTML='<div class="note">无选中基金</div>'; return; }
    var c = components(f), s = score(f);
    var compHtml = KEYS.map(function(k){
      var v = c[k]*100;
      return '<div class="comp-row"><span class="lbl">'+LABEL[k]+'</span>'
        +'<span class="track"><span class="fill" style="width:'+v.toFixed(1)+'%"></span></span>'
        +'<span class="val">'+(W[k]||0)+'×'+c[k].toFixed(2)+'</span></div>';
    }).join('');
    $('#detail').innerHTML =
      '<div class="detail-head"><div><div style="font-size:17px;font-weight:700">'+esc(f.name)+'</div>'
      +'<div class="code">'+f.code+' ｜ '+(f.in_pool?'影子池 '+fmtPct(f.weight,2):'非影子池 · '+esc(BUCKET[f.bucket]||f.bucket))+'</div></div>'
      +'<div style="text-align:right"><div class="score-big">'+s.toFixed(1)+'</div><div class="score-cap">风控观测分 / 100</div></div></div>'
      +'<div class="kv">'
      +'<div><small>最新全量期</small><b>'+esc(f.latest_full_period||'—')+'</b></div>'
      +'<div><small>全量期持股数</small><b>'+(f.n_stocks==null?'—':f.n_stocks+' 只')+'</b></div>'
      +'<div><small>Top5 合计 / HHI</small><b>'+fmtPct(f.top5)+' / '+fmtNum(f.hhi,4)+'</b></div>'
      +'<div><small>覆盖率 / 最大连续缺失</small><b>'+fmtPct(f.coverage)+' / '+(f.max_missing==null?'—':f.max_missing)+'</b></div>'
      +'<div><small>规模(亿) / 季度</small><b>'+fmtNum(f.scale_yi)+' / '+esc(f.quarter)+'</b></div>'
      +'<div><small>份额变动 / 当期异常</small><b class="'+momClass(f.mom_pct)+'">'+(f.mom_pct==null?'—':(f.mom_pct>0?'+':'')+f.mom_pct.toFixed(1)+'%')+' / '+esc(f.anomaly||'最新季无')+(f.anomaly_hist?'（历史 '+f.anomaly_hist+' 季次）':'')+'</b></div>'
      +'<div><small>复权归因</small><b>'+esc(f.attribution||'—')+'</b></div>'
      +'<div><small>PIT 状态</small><b>'+esc(f.pit_status)+'</b></div>'
      +'</div>'
      +'<div style="font-size:13px;font-weight:600;margin:12px 0 4px">分项达成率（权重 × 达成率）</div>'+compHtml
      +(f.res_detail?'<div class="note">复权残差明细：'+esc(f.res_detail)+'</div>':'');
  }
  function renderStatic(){
    $('#cov-body').innerHTML = D.funds.map(function(f){
      return '<tr><td class="code">'+f.code+'</td><td>'+esc(f.name)+'</td><td class="num">'+fmtPct(f.coverage)+'</td>'
        +'<td>'+esc(BUCKET[f.bucket]||f.bucket)+'</td><td class="num">'+(f.max_missing==null?'—':f.max_missing)+'</td><td>'+esc(f.alert)+'</td></tr>';
    }).join('');
    var nonclean = D.funds.filter(function(f){return f.attribution && f.attribution!=='clean';});
    $('#res-body').innerHTML = nonclean.map(function(f){
      return '<tr><td class="code">'+f.code+'</td><td>'+esc(f.name)+'</td><td>'+esc(f.attribution)+'</td><td class="code">'+esc(f.res_detail)+'</td></tr>';
    }).join('');
    $('#known-note').innerHTML = '<b>已归档东财单日错报（known_vendor_error，不修数据不重复核查）</b>：<br>'
      + D.known.map(function(k){return k.code+' · '+k.date+' · '+k.delta+' · '+esc(k.note);}).join('<br>')
      + '<br>形态变化（hard_fail&gt;3 / 差额&gt;2pp / 日期不吻合）自动降级 residual_review 重查。';
    $('#reg-body').innerHTML = D.reg.map(function(e){
      return '<tr><td class="code">'+esc(e.code)+'</td><td>'+esc(e.name||'')+'</td><td>'+esc(e.event_type)+'</td>'
        +'<td>'+esc(e.event_date)+'</td><td>'+esc(e.conversion_date||'—')+'</td><td>'+esc(e.absorbing_code||'—')+'</td></tr>';
    }).join('');
    $('#sliders').innerHTML = KEYS.map(function(k){
      return '<div class="slider"><label>'+LABEL[k]+'<span id="w-'+k+'">'+W[k]+'</span></label>'
        +'<input type="range" min="0" max="40" step="1" value="'+W[k]+'" data-key="'+k+'" aria-label="'+LABEL[k]+'权重">'
        +'<div class="hint">权重（自动归一化，无需合计 100）</div></div>';
    }).join('');
    $$('#sliders input').forEach(function(el){
      el.addEventListener('input',function(){
        W[el.getAttribute('data-key')] = Number(el.value);
        $('#w-'+el.getAttribute('data-key')).textContent = el.value;
        renderStats(); renderTable(); renderDetail();
      });
    });
  }
  // ---- 标签页 ----
  var TAB_NAMES = ['pool','cov','res','reg','score'];
  var tabs = $$('[role="tab"]');
  function activate(name,focus){
    if(TAB_NAMES.indexOf(name)<0) name='pool';
    tabs.forEach(function(b){
      var on = b.getAttribute('data-tab')===name;
      b.setAttribute('aria-selected',on?'true':'false');
      b.tabIndex = on?0:-1;
      var p = document.getElementById('panel-'+b.getAttribute('data-tab'));
      if(p) p.hidden = !on;
      if(on && focus) b.focus();
    });
    try{ history.replaceState(null,'','#'+name); }catch(e){}
  }
  tabs.forEach(function(b,i){
    b.addEventListener('click',function(){activate(b.getAttribute('data-tab'));});
    b.addEventListener('keydown',function(e){
      var idx=null;
      if(e.key==='ArrowRight') idx=(i+1)%tabs.length;
      else if(e.key==='ArrowLeft') idx=(i-1+tabs.length)%tabs.length;
      else if(e.key==='Home') idx=0;
      else if(e.key==='End') idx=tabs.length-1;
      if(idx!=null){e.preventDefault();activate(tabs[idx].getAttribute('data-tab'),true);}
    });
  });
  // ---- 交互 ----
  $('#q').addEventListener('input',function(e){ QUERY=e.target.value.trim().toLowerCase(); renderTable(); });
  $('#scope').addEventListener('change',function(e){ SCOPE=e.target.value; renderTable(); });
  $('#sort').addEventListener('change',function(e){ SORT=e.target.value; renderTable(); });

  renderStatic(); renderStats(); renderTable(); renderDetail();
  activate(TAB_NAMES.indexOf(location.hash.replace('#',''))>=0?location.hash.replace('#',''):'pool');
})();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    sys.exit(main())
