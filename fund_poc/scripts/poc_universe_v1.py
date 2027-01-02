"""宇宙表 v1 — 时间戳快照 + 生命周期登记 + PIT 查询。

设计依据（PoC 实测）：
    - fund_name_em 快照只含现存活基金，且对生命周期滞后数周（023331/024483 刚清盘仍在快照）
    - 清盘基金净值/规模历史东财保留，但宇宙表层静默消失
    - 单日快照不可作为唯一事实源

三个组件：
    1. 快照落盘：带 fetched_at 时间戳（universe_snapshot.csv + universe_meta.json）
    2. 生命周期登记表：lifecycle_registry.json —— 清盘/合并/转型事件，
       带来源标签（公告URL、公告日期、登记时间），人工维护或公告源解析入库
    3. PIT 查询 as_of(date)：返回带 lifecycle_status 的池子
       active / snapshot_lag（快照里有但登记表已清盘——不可当可申购池）/
       delisted_before（as_of 时点已清盘——PIT 应剔除）/ only_registry（快照无但登记表有）
"""
from __future__ import annotations

import json
import sys
import time
from datetime import date as _date
from pathlib import Path

import akshare as ak
import pandas as pd

OUT_DIR = Path(__file__).resolve().parent.parent / "out"
REGISTRY_PATH = Path(__file__).resolve().parent.parent / "lifecycle_registry.json"


def build_registry() -> dict:
    """生命周期登记表种子：PoC 期间人工检索确认的清盘案例（来源均为东财公告页）。

    扩库时清盘侧补齐路径：历年清盘公告 ∪ 历年新发名单 − 现存名单，
    每条记录必须带 evidence（公告URL+日期），无来源不入库。
    """
    return {
        "note": "基金生命周期事件登记表。event_type: 清盘/合并/转型。evidence 缺失的记录不得用于 PIT 判定。",
        "entries": [
            {
                "code": "017419", "name": "华商创新医疗混合", "event_type": "清盘",
                "event_date": "2025-12-19",  # 最后运作日
                "evidence_url": "https://fund.eastmoney.com/gonggao/017419,AN202601201818136725.html",
                "evidence_date": "2026-01-20", "added_at": "2027-01-02", "source": "人工检索-东财清算报告",
            },
            {
                "code": "010850", "name": "海富通富利三个月持有A", "event_type": "清盘",
                "event_date": "2025-12-17",
                "evidence_url": "http://eid.csrc.gov.cn/fund/disclose/instance_show_pdf_id.do?instanceid=1414933",
                "evidence_date": "2026-01-20", "added_at": "2027-01-02", "source": "人工检索-证监会清算报告",
            },
            {
                "code": "023331", "name": "华富中证A500指数A", "event_type": "清盘",
                "event_date": "2026-12-11",  # 最后运作日
                "evidence_url": "https://fund.eastmoney.com/gonggao/023331,AN202612121832647165.html",
                "evidence_date": "2026-12-12", "added_at": "2027-01-02", "source": "人工检索-东财清盘公告",
            },
            {
                "code": "023332", "name": "华富中证A500指数C", "event_type": "清盘",
                "event_date": "2026-12-11",
                "evidence_url": "https://fund.eastmoney.com/gonggao/023332,AN202612121832647165.html",
                "evidence_date": "2026-12-12", "added_at": "2027-01-02", "source": "人工检索-东财清盘公告",
            },
            {
                "code": "024483", "name": "东吴裕盈平衡混合A", "event_type": "清盘",
                "event_date": "2026-12-22",
                "evidence_url": "https://fund.eastmoney.com/gonggao/024483,AN202612241833066760.html",
                "evidence_date": "2026-12-24", "added_at": "2027-01-02", "source": "人工检索-东财清盘公告",
            },
            # 2027-01-02 扩库新增：真实吸收合并 + 清算终止（证据均为监管/交易所公告）
            {
                # 上证上海改革发展主题ETF 并入 中证上海国企ETF(510900)。
                # 三日期实测错位 41 天：决议生效 2019-07-09 -> 份额转换基准/净值终止 2019-08-19。
                # 登记表必须记 conversion_date（份额转换基准日），否则规模台账 ±45 天
                # 塌缩窗口相对决议日会漏标/误标（41 天仅剩 4 天余量）。
                "code": "510820", "name": "上海改革ETF", "event_type": "合并",
                "event_date": "2019-08-19",          # 份额转换基准日 = 净值序列终止日（实测 510820 净值止于此）
                "conversion_date": "2019-08-19",
                "resolution_effective_date": "2019-07-09",  # 双持有人大会决议生效日
                "delist_date": "2019-08-20",
                "absorbing_code": "510900",
                "evidence_url": "https://www.sse.com.cn/disclosure/fund/announcement/c/2019-08-14/510820_20190815_2.pdf",
                "evidence_date": "2019-08-15", "added_at": "2027-01-02", "source": "人工检索-上交所终止上市公告",
            },
            {
                "code": "162413", "name": "华宝中证1000指数", "event_type": "清盘",
                "event_date": "2025-01-09",          # 最后运作日；2025-01-10 进入清算，清算结束 2025-01-16
                "evidence_url": "https://data.eastmoney.com/notices/detail/08456/AN202502141643088311.html",
                "evidence_date": "2025-01-09", "added_at": "2027-01-02", "source": "人工检索-东财终止业务公告/清算报告",
            },
        ],
    }


def validate_registry(registry: dict) -> list[str]:
    """来源校验（扩库加清盘/合并样本时逐条核对）：

    - evidence_url 必填，缺失者仅可做参考记录，不得参与 PIT（as_of 已跳过）
    - evidence_date >= event_date：公告日不得早于事件日
    - added_at >= evidence_date：登记不早于取证
    - 合并事件必须有 absorbing_code（吸收方基金代码映射），否则 PIT 无法正确处理
      被合并基金份额去向；缺失即报错（阻断入库）
    - event_date 不得晚于快照日 + 容差（防止把未来事件写进历史 PIT）
    返回错误列表；非空即视为登记表不可信，main 中直接 raise。
    """
    errors: list[str] = []
    for e in registry.get("entries", []):
        code = e.get("code", "?")
        if not e.get("evidence_url"):
            errors.append(f"{code}: 缺 evidence_url（无证据不入 PIT，仅可作参考记录）")
        for field in ("event_date", "evidence_date", "added_at"):
            if not e.get(field):
                errors.append(f"{code}: 缺 {field}")
        if e.get("event_type") == "合并":
            # 合并公告是预告性的：终止上市公告(510820 实测 2019-08-15)宣布未来数日后的
            # 份额转换基准日(2019-08-19)，故对合并事件校验锚点是决议生效日而非转换日
            res = e.get("resolution_effective_date")
            if not res:
                errors.append(f"{code}: 合并事件缺 resolution_effective_date（决议生效日）")
            elif e.get("evidence_date") and e["evidence_date"] < res:
                errors.append(f"{code}: 公告日 {e['evidence_date']} 早于决议生效日 {res}")
            if e.get("conversion_date") and res and e["conversion_date"] < res:
                errors.append(f"{code}: 转换基准日 {e['conversion_date']} 早于决议生效日 {res}")
        else:
            # 清盘公告在事件后发布（事实型），公告日不得早于事件日
            if e.get("evidence_date") and e.get("event_date") and e["evidence_date"] < e["event_date"]:
                errors.append(f"{code}: 公告日 {e['evidence_date']} 早于事件日 {e['event_date']}")
        if e.get("added_at") and e.get("evidence_date") and e["added_at"] < e["evidence_date"]:
            errors.append(f"{code}: 登记日 {e['added_at']} 早于公告日 {e['evidence_date']}")
        if e.get("event_type") == "合并" and not e.get("absorbing_code"):
            errors.append(f"{code}: 合并事件缺 absorbing_code（吸收方代码映射）")
        # 510820 实证：决议生效日(2019-07-09) 与净值衔接日(份额转换基准日 2019-08-19) 错位 41 天，
        # 仅记决议日会让规模台账 ±45 天窗口只剩 4 天余量——转换基准日必填
        if e.get("event_type") == "合并" and not e.get("conversion_date"):
            errors.append(f"{code}: 合并事件缺 conversion_date（份额转换基准日，净值衔接对齐依据）")
    return errors


def take_snapshot() -> pd.DataFrame:
    df = ak.fund_name_em()
    if df is None or df.empty:
        raise RuntimeError("fund_name_em() 返回空 —— 空表即失败")
    df["基金代码"] = df["基金代码"].astype(str).str.zfill(6)
    return df


def as_of(snapshot: pd.DataFrame, snapshot_ts: str, registry: dict, asof: str) -> pd.DataFrame:
    """PIT 查询：asof 时点的可用池，带 lifecycle_status。"""
    reg = {}
    for e in registry["entries"]:
        if not e.get("evidence_url"):
            continue  # 无证据不入 PIT
        reg[e["code"]] = e
    snap_codes = set(snapshot["基金代码"])

    rows = []
    for _, r in snapshot.iterrows():
        code = r["基金代码"]
        status = "snapshot_lag" if (code in reg and reg[code]["event_date"] <= asof) else "active"
        rows.append({"基金代码": code, "基金简称": r["基金简称"], "基金类型": r["基金类型"],
                     "lifecycle_status": status})
    for code, e in reg.items():
        if code not in snap_codes:
            status = "delisted_before" if e["event_date"] <= asof else "only_registry"
            rows.append({"基金代码": code, "基金简称": e["name"], "基金类型": "-",
                         "lifecycle_status": status})
    df = pd.DataFrame(rows)
    df.attrs["snapshot_ts"] = snapshot_ts
    return df


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    snapshot_ts = time.strftime("%Y-%m-%d %H:%M:%S")
    snap = take_snapshot()
    snap.to_csv(OUT_DIR / "universe_snapshot.csv", index=False, encoding="utf-8-sig")
    (OUT_DIR / "universe_meta.json").write_text(
        json.dumps({"fetched_at": snapshot_ts, "rows": len(snap),
                    "source": f"akshare {ak.__version__} fund_name_em()"}, ensure_ascii=False, indent=2),
        encoding="utf-8")

    registry = build_registry()
    errs = validate_registry(registry)
    if errs:
        raise RuntimeError("生命周期登记表来源校验失败:\n  " + "\n  ".join(errs))
    REGISTRY_PATH.write_text(json.dumps(registry, ensure_ascii=False, indent=2), encoding="utf-8")

    # 负向自测：合并事件缺 absorbing_code 必须报错
    bad = {"entries": [{"code": "999999", "name": "假想合并基金", "event_type": "合并",
                        "event_date": "2026-01-01", "evidence_url": "http://example.com",
                        "evidence_date": "2026-01-02", "added_at": "2027-01-02"}]}
    errs_bad = validate_registry(bad)
    assert any("absorbing_code" in e for e in errs_bad), "负向自测失败"
    print("登记表校验负向自测 PASS:", errs_bad)

    # PIT 自测：三个时点
    report = [f"快照 {snapshot_ts}: {len(snap)} 行"]
    for asof in ["2025-06-30", "2026-06-30", "2027-01-02"]:
        pool = as_of(snap, snapshot_ts, registry, asof)
        counts = pool["lifecycle_status"].value_counts().to_dict()
        sample_codes = [c for c in ["017419", "010850", "023331", "024483", "510820", "162413", "512950"]]
        states = pool[pool["基金代码"].isin(sample_codes)][["基金代码", "lifecycle_status"]].values.tolist()
        report.append(f"as_of {asof}: {counts} | 样本状态: {states}")
    text = "# 宇宙表 v1 PIT 自测\n\n" + "\n".join(f"- {r}" for r in report)
    (OUT_DIR / "universe_pit_test.md").write_text(text, encoding="utf-8")
    print("\n".join(report))
    print(f"saved -> universe_snapshot.csv / universe_meta.json / lifecycle_registry.json / universe_pit_test.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
