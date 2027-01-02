"""PoC Step 4 — 规模/申赎反身性字段探查（基金版红线前置验证）。

数据源实测结论（2027-01-02）：
    - fund_scale_change_em(): 全市场季度加总（115 行，2005 起），无单基金粒度
    - fund_individual_basic_info_xq / fund_scale_open_sina: 仅当前快照，无历史
    - 东财 F10 规模变动页与 JJGM API：全线 404（已迁移）
    - pingzhongdata JS: Data_fluctuationScale（规模, ~5 季）+ Data_buySedemption（申赎, ~4 期）
      —— 当前唯一免费的单基金规模历史来源，但深度不足

探查内容（对 10 只样本）：
    S1 清盘基金规模数据可得性（静默消失风险点）
    S2 规模历史深度实测（跨基金分布）
    S3 缺失率（mom 缺失/份额缺失）
    S4 异常值（单季份额变动 >50% 的爆发/塌缩事件 —— 申赎拥挤信号）
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pandas as pd
import requests

OUT_DIR = Path(__file__).resolve().parent.parent / "out"
FUNDS = {
    "002001": "华夏回报混合A", "070002": "嘉实增长混合A", "161005": "富国天惠成长混合(LOF)A",
    "163402": "兴全趋势投资混合(LOF)A", "160505": "博时主题行业混合(LOF)", "110022": "易方达消费行业股票A",
    "260108": "景顺长城新兴成长混合A", "519069": "汇添富价值精选混合A",
    "017419": "华商创新医疗混合(已清盘)", "010850": "海富通富利三个月持有A(已清盘)",
}
ANOMALY_Q = 0.50  # 单季份额变动 50% 阈值


def fetch_pingzhong(code: str) -> dict:
    r = requests.get(f"https://fund.eastmoney.com/pingzhongdata/{code}.js", timeout=20,
                     headers={"User-Agent": "Mozilla/5.0", "Referer": "https://fund.eastmoney.com/"})
    r.raise_for_status()
    txt = r.text
    out = {}
    for name in ["Data_fluctuationScale", "Data_buySedemption"]:
        out[name] = _extract_json_object(txt, name)
    return out


def _extract_json_object(txt: str, name: str) -> dict | None:
    """var NAME = {...}; 用括号配对提取（正则边界不稳，改确定性配对）。"""
    i = txt.find("var " + name)
    if i < 0:
        return None
    start = txt.find("{", i)
    if start < 0:
        return None
    depth, in_str, esc = 0, False, False
    for j in range(start, len(txt)):
        c = txt[j]
        if esc:
            esc = False
        elif c == "\\":
            esc = True
        elif c == '"':
            in_str = not in_str
        elif not in_str:
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(txt[start:j + 1])
                    except json.JSONDecodeError:
                        return None
    return None


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    rows, findings = [], []

    for code, name in FUNDS.items():
        try:
            data = fetch_pingzhong(code)
        except Exception as e:  # noqa: BLE001
            rows.append({"fund_code": code, "name": name, "reachable": False,
                         "note": f"{type(e).__name__}: {str(e)[:80]}"})
            print(f"{code} {name}: FETCH FAIL {e}")
            continue

        scale, buys = data.get("Data_fluctuationScale"), data.get("Data_buySedemption")
        rec = {"fund_code": code, "name": name, "reachable": True}
        if scale and scale.get("categories"):
            cats = scale["categories"]
            ys = [s.get("y") for s in scale["series"]]
            moms = [s.get("mom") for s in scale["series"]]
            rec.update(scale_quarters=len(cats), scale_first=min(cats), scale_last=max(cats),
                       scale_mom_missing=sum(1 for m in moms if m in (None, "", "--")),
                       scale_y_missing=sum(1 for y in ys if y is None),
                       latest_scale_yi=ys[-1])
            # 异常值：mom 文本 -> 单季变动率
            for c, y, m in zip(cats, ys, moms):
                if isinstance(m, str) and m.endswith("%") and y:
                    try:
                        v = float(m.rstrip("%"))
                        if abs(v) >= ANOMALY_Q * 100:
                            rec.setdefault("anomalies", []).append(f"{c}: mom={m}")
                    except ValueError:
                        pass
        if buys and buys.get("series"):
            rec["redemption_periods"] = len(buys["series"][0].get("data", []))
        rows.append(rec)
        print(f"{code} {name}: scale_q={rec.get('scale_quarters')} "
              f"({rec.get('scale_first')}→{rec.get('scale_last')}) "
              f"mom_missing={rec.get('scale_mom_missing')} y_missing={rec.get('scale_y_missing')} "
              f"redem_p={rec.get('redemption_periods')} anomalies={rec.get('anomalies', '-')}")

    df = pd.DataFrame(rows)
    df.to_csv(OUT_DIR / "scale_probe.csv", index=False, encoding="utf-8-sig")

    ok = df[df.get("reachable") == True]  # noqa: E712
    deep = ok.get("scale_quarters")
    findings.append(f"pingzhongdata 可达: {len(ok)}/{len(df)}（含清盘基金）")
    if deep is not None and len(deep):
        findings.append(f"规模历史深度: min={deep.min()} max={deep.max()} 季度（中位 {deep.median():.0f}）")
        findings.append(f"申赎期数: {ok.get('redemption_periods').dropna().unique().tolist()}")
        findings.append(f"mom 缺失合计: {int(ok.get('scale_mom_missing').fillna(0).sum())} 格")
        findings.append(f"单季≥{ANOMALY_Q:.0%} 份额变动事件: "
                        f"{sum(len(r) for r in ok.get('anomalies', pd.Series([[]]*len(ok))).dropna() if r)} 起")

    lines = ["# 规模/申赎反身性字段探查\n"]
    for f in findings:
        lines.append(f"- **{f.split(':')[0]}**: {':'.join(f.split(':')[1:])}")
    lines.append(
        "\n## 结论与设计含义\n"
        "1. **免费端点单基金规模历史仅 4–5 个季度**（pingzhongdata），东财 F10 规模页/JJGM API 已全线 404。\n"
        "2. 深历史回补成本高（季报 PDF/巨潮侧），按止损关纪律**不做深回补**：\n"
        "   - 近端监控（12 个月规模变化、单季申赎爆发）用 pingzhongdata 滚动快照；\n"
        "   - 长历史采用**前瞻累积台账**（每季度落一次快照，面板化），与股票端影子台账同纪律。\n"
        "3. 反身性惩罚项 v1 画像：用「近 4 季规模变动率 + 期间申购/赎回」构建申赎拥挤度指标，\n"
        "   打分前先作为风控惩罚项，不进选基因子。\n"
        "4. 清盘基金 pingzhongdata 是否可达见 scale_probe.csv（S1 结论在报告）。\n"
    )
    (OUT_DIR / "scale_findings.md").write_text("\n".join(lines), encoding="utf-8")
    print(f"saved -> {OUT_DIR / 'scale_probe.csv'}, {OUT_DIR / 'scale_findings.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
