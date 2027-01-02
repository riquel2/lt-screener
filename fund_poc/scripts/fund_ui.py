"""fund_poc 单文件看板生成：聚合影子 v1 基线 / 覆盖率分流 / 残差归因 / 登记表
→ fund_poc/out/fund_dashboard.html（CSS/JS/数据全内嵌，零外部请求，双击打开）。

纪律与股票端 out/ui/index.html 相同：只读本地产物，不联网、不写数据库；
每次 shadow_v1 / coverage_v2 / scale_ledger 运行后重跑本脚本刷新。
"""
from __future__ import annotations

import json
import sys
from html import escape
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
POC_DIR = HERE.parent
OUT_DIR = POC_DIR / "out"


def load_data() -> dict:
    snap = pd.read_csv(OUT_DIR / "universe_snapshot.csv", dtype={"基金代码": str})
    name_map = dict(zip(snap["基金代码"], snap["基金简称"]))
    reg = json.loads((POC_DIR / "lifecycle_registry.json").read_text(encoding="utf-8"))
    name_map.update({e["code"]: e.get("name", "") for e in reg.get("entries", [])})
    meta = json.loads((OUT_DIR / "universe_meta.json").read_text(encoding="utf-8"))

    entries = pd.read_csv(OUT_DIR / "shadow_v1_entries.csv", dtype={"fund_code": str})
    entries["name"] = entries["fund_code"].map(name_map)

    cov = pd.read_csv(OUT_DIR / "full_holdings_coverage_v2.csv", dtype={"fund_code": str})
    cov["name"] = cov["fund_code"].map(name_map)

    res = pd.read_csv(OUT_DIR / "residual_attribution.csv", dtype={"fund_code": str})
    res["name"] = res["fund_code"].map(name_map)

    led = pd.read_csv(OUT_DIR / "scale_ledger.csv", dtype={"fund_code": str})
    ledger = {"rows": len(led), "funds": led["fund_code"].nunique(),
              "review": int((led["anomaly_class"] == "review_needed").sum()),
              "collapse": int((led["anomaly_class"] == "liquidation_collapse").sum()),
              "quarters": led["quarter"].nunique()}
    return {"name_map": name_map, "meta": meta, "entries": entries, "cov": cov,
            "res": res, "reg": reg, "ledger": ledger}


def esc(v) -> str:
    return escape(str(v) if v is not None and v == v else "—")


def build_html(d: dict) -> str:
    entries, cov, res = d["entries"], d["cov"], d["res"]
    n_pool = len(entries)
    buckets = cov["bucket"].value_counts().to_dict()
    att = res["attribution"].value_counts().to_dict()

    top5_med = entries["top5_sum"].median()
    alerts = entries[entries["top5_sum"] > 0.70]
    alert_html = ("、".join(f"{r['fund_code']}（{r['top5_sum']:.0%}）" for r in alerts.to_dict('records'))
                  if len(alerts) else "无")

    entry_rows = "".join(
        f"<tr><td>{esc(r['fund_code'])}</td><td>{esc(r["name"])}</td>"
        f"<td>{1/len(entries):.3%}</td><td>{esc(r["latest_full_period"])}</td>"
        f"<td>{r["top5_sum"]:.0%}</td><td>{esc(r["hhi"])}</td>"
        f"<td>{esc(r["scale_yi"]) if r["scale_yi"]==r["scale_yi"] else '—'}</td>"
        f"<td>{f'{r["mom_pct"]:+.1f}%' if r["mom_pct"]==r["mom_pct"] else '—'}</td>"
        f"<td>{esc(r["anomaly_class"]) if r["anomaly_class"]==r["anomaly_class"] else '-'}</td></tr>"
        for r in entries.to_dict('records'))

    bucket_label = {"shadow_pool": "进影子池", "downweight": "降权",
                    "excluded_concentration": "剔除集中度池", "excluded_no_holdings": "无持仓数据剔除"}
    cov_rows = "".join(
        f"<tr><td>{esc(r['fund_code'])}</td><td>{esc(r["name"])}</td>"
        f"<td>{f'{r["coverage_rate"]:.0%}' if r["coverage_rate"]==r["coverage_rate"] else '—'}</td>"
        f"<td>{bucket_label.get(r['bucket'], esc(r['bucket']))}</td>"
        f"<td>{esc(r["max_consecutive_missing"]) if r["max_consecutive_missing"]==r["max_consecutive_missing"] else '—'}</td>"
        f"<td>{esc(r["alert"])}</td></tr>"
        for r in cov.sort_values('bucket').to_dict('records'))

    res_rows = "".join(
        f"<tr><td>{esc(r['fund_code'])}</td><td>{esc(r["name"])}</td>"
        f"<td>{esc(r["attribution"])}</td><td class='detail'>{esc(r["detail"])[:120]}</td></tr>"
        for r in res[res['attribution'] != 'clean'].to_dict('records'))
    reg_rows = "".join(
        f"<tr><td>{esc(e['code'])}</td><td>{esc(e.get('name',''))}</td>"
        f"<td>{esc(e['event_type'])}</td><td>{esc(e['event_date'])}</td>"
        f"<td>{esc(e.get('conversion_date','—'))}</td>"
        f"<td>{esc(e.get('absorbing_code','—'))}</td></tr>"
        for e in d["reg"].get("entries", []))

    known = [("000031", "2020-07-29", "1.64pp", "华夏复兴混合A，东财单日错报"),
             ("000220", "2013-11-07", "1.71pp", "富国医疗保健行业混合A，日增长率报 0")]
    known_rows = "".join(f"<tr><td>{c}</td><td>{dt}</td><td>{pp}</td><td>{note}</td></tr>"
                         for c, dt, pp, note in known)

    led = d["ledger"]
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>fund_poc 影子组合 v1 基线</title>
<style>
:root {{ --bg:#f6f7f9; --card:#fff; --line:#e3e6ea; --tx:#1c2330; --mut:#6b7686;
 --acc:#1a6fb5; --warn:#b45309; --ok:#1a7f4f; }}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:var(--bg); color:var(--tx);
 font:14px/1.6 "Microsoft YaHei",system-ui,sans-serif; }}
.wrap {{ max-width:1080px; margin:0 auto; padding:20px 16px 60px; }}
h1 {{ font-size:20px; margin:8px 0 2px; }} h2 {{ font-size:16px; margin:28px 0 10px;
 border-left:4px solid var(--acc); padding-left:10px; }}
.sub {{ color:var(--mut); font-size:12px; }}
.cards {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr));
 gap:10px; margin:16px 0; }}
.card {{ background:var(--card); border:1px solid var(--line); border-radius:8px;
 padding:12px 14px; }}
.card b {{ display:block; font-size:22px; }}
.card span {{ color:var(--mut); font-size:12px; }}
table {{ width:100%; border-collapse:collapse; background:var(--card);
 border:1px solid var(--line); border-radius:8px; overflow:hidden; font-size:13px; }}
th,td {{ padding:7px 10px; border-bottom:1px solid var(--line); text-align:left; }}
th {{ background:#eef1f5; color:var(--mut); font-weight:600; white-space:nowrap; }}
td.detail {{ color:var(--mut); font-size:12px; word-break:break-all; }}
.note {{ background:var(--card); border:1px solid var(--line); border-radius:8px;
 padding:12px 16px; font-size:13px; }}
.warn {{ color:var(--warn); }} .ok {{ color:var(--ok); }}
footer {{ margin-top:36px; color:var(--mut); font-size:12px; }}
@media(max-width:700px) {{ table {{ font-size:12px; }} th,td {{ padding:5px 6px; }} }}
</style></head><body><div class="wrap">
<p style="margin:0 0 10px"><a href="index.html" style="color:var(--acc);font-size:13px;text-decoration:none">← 返回股票观察池看板</a></p>
<h1>基金影子组合 v1 — 首期基线</h1>
<div class="sub">快照时间 {esc(d['meta']['fetched_at'])} ｜ 信号日 2026-12-31 ｜ 入场 2027-01-02（T+1）｜ 首期换手 None ｜ 离线快照，不自动更新</div>

<h2>池与掩码（三掩码缺一不可）</h2>
<div class="cards">
<div class="card"><b>31</b><span>影子池（等权 1/31）</span></div>
<div class="card"><b>48</b><span>回放池（归因掩码）</span></div>
<div class="card"><b>33</b><span>集中度池（coverage≥0.5）</span></div>
<div class="card"><b>2</b><span>PIT 剔除（017419 清盘 / 024483 滞后）</span></div>
<div class="card"><b>50</b><span>批量验证全集</span></div>
</div>
<div class="note">PIT 实例：<b>017419</b> 清盘但 coverage=100% 且归因 clean，前两掩码拦不住，只有宇宙表 PIT 剔除——回放池 ∩ 集中度池 ∩ PIT active。</div>

<h2>回放冒烟（2019-01 → 2026-12，<span class="warn">仅管线验证，非选基信号</span>）</h2>
<div class="cards">
<div class="card"><b>+82.3pp</b><span>区间超额 vs 沪深300</span></div>
<div class="card"><b>114.7% / 32.4%</b><span>组合 / 基准区间收益</span></div>
<div class="card"><b>-44.1%</b><span>组合最大回撤（基准 -45.6%）</span></div>
<div class="card"><b>62%</b><span>月度胜率（相关 0.90）</span></div>
</div>

<h2>入选名单（{n_pool} 只，集中度/规模观测）</h2>
<table><thead><tr><th>代码</th><th>名称</th><th>权重</th><th>最新全量期</th>
<th>Top5 合计</th><th>HHI</th><th>规模(亿)</th><th>份额变动</th><th>异常</th></tr></thead>
<tbody>{entry_rows}</tbody></table>
<div class="note" style="margin-top:10px">集中度：前五大合计中位数 <b>{top5_med:.0%}</b>，70% 告警线触发：{alert_html}。规模台账 {led['rows']} 行 / {led['funds']} 只（{led['quarters']} 个季度），review_needed {led['review']} / liquidation_collapse {led['collapse']}。</div>

<h2>覆盖率分流（50 只，预注册口径）</h2>
<table><thead><tr><th>代码</th><th>名称</th><th>覆盖率</th><th>分流</th><th>最大连续缺失期</th><th>告警</th></tr></thead>
<tbody>{cov_rows}</tbody></table>

<h2>复权残差归因（非 clean 共 {sum(v for k, v in att.items() if k != 'clean')} 只）</h2>
<table><thead><tr><th>代码</th><th>名称</th><th>归因桶</th><th>明细</th></tr></thead>
<tbody>{res_rows}</tbody></table>
<div class="note" style="margin-top:10px">已归档东财单日错报（known_vendor_error，不修数据不重复核查）：
<table style="margin-top:8px"><thead><tr><th>代码</th><th>归档日期</th><th>差额</th><th>说明</th></tr></thead>
<tbody>{known_rows}</tbody></table>
形态变化（hard_fail&gt;3 / 差额&gt;2pp / 日期不吻合）自动降级 residual_review 重查。</div>

<h2>生命周期登记表（PIT 证据链）</h2>
<table><thead><tr><th>代码</th><th>名称</th><th>事件</th><th>事件日</th><th>转换基准日</th><th>吸收方</th></tr></thead>
<tbody>{reg_rows}</tbody></table>

<h2>评估纪律</h2>
<div class="note">评估门槛照搬股票端：相对基准超额、最大回撤、风格漂移、红线 1–4；影子组合满 2–4 季度裁决，不因单季绝对盈亏破例。换手/集中度只走 holdings_guard 真全量入口；规模/申赎反身性惩罚项先作风控惩罚，不进选基因子。历史 PIT 以前瞻累积快照/规模台账为准（勿重跑历史）。</div>

<footer>fund_poc 单文件离线看板 ｜ 由 scripts/fund_ui.py 生成 ｜ 数据：out/shadow_v1_*.csv、full_holdings_coverage_v2.csv、residual_attribution.csv、scale_ledger.csv、lifecycle_registry.json ｜ 不联网、不写库</footer>
</div></body></html>"""


def main() -> int:
    d = load_data()
    html = build_html(d)
    out = OUT_DIR / "fund_dashboard.html"
    out.write_text(html, encoding="utf-8")
    print(f"saved -> {out} ({len(html)//1024} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
