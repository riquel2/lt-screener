"""巨潮资讯（cninfo）公告监控：抓观察池公告并按风险关键词归类。

数据来源（公开接口，无需登录）：
    股票列表与 orgId：http://www.cninfo.com.cn/new/data/szse_stock.json
    历史公告查询：   http://www.cninfo.com.cn/new/hisAnnouncement/query  (POST)

用途：在中长期持有/观察期里，自动把「业绩预减、减持、问询、立案、退市风险、商誉减值」
这类排雷信号拎出来，而不是逐条翻公告。
"""

from __future__ import annotations

import json
import math
import re
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

_BASE = "http://www.cninfo.com.cn"
_LIST_URL = f"{_BASE}/new/data/szse_stock.json"
_QUERY_URL = f"{_BASE}/new/hisAnnouncement/query"
_PDF_BASE = "http://static.cninfo.com.cn/"
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
    "Referer": f"{_BASE}/new/commonUrl?url=disclosure/list/notice",
    "X-Requested-With": "XMLHttpRequest",
}

# 风险关键词 → 类别；命中任意一个即进入「风险命中」清单
RISK_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("业绩变脸", ("预亏", "预减", "首亏", "续亏", "业绩预告修正", "下修")),
    ("减持/解禁", ("减持", "限售股上市流通", "解除限售")),
    ("监管问询", ("问询函", "关注函", "监管函", "警示函", "立案", "调查")),
    ("退市/ST", ("退市风险", "终止上市", "可能被实施", "其他风险警示")),
    ("质押/冻结", ("股份质押", "司法冻结", "轮候冻结")),
    ("减值计提", ("计提减值", "商誉减值", "资产减值")),
    ("诉讼/担保", ("重大诉讼", "仲裁", "违规担保", "对外担保")),
    ("再融资/摊薄", ("非公开发行", "向特定对象发行", "配股", "可转换公司债券")),
]

# 类别严重度：同类公告里「退市/立案」远比「可转债预案」重；风险分 = 1 − exp(−Σ 严重度 × 时间衰减)
CATEGORY_SEVERITY: dict[str, float] = {
    "退市/ST": 1.0,
    "监管问询": 0.8,
    "业绩变脸": 0.7,
    "减值计提": 0.5,
    "质押/冻结": 0.45,
    "诉讼/担保": 0.4,
    "减持/解禁": 0.35,
    "再融资/摊薄": 0.25,
}

DEFAULT_TAU_DAYS = 14.0
DEFAULT_RISK_THRESHOLD = 0.5


def _http_get(url: str, timeout: float = 15.0, retries: int = 2) -> str:
    last: Exception | None = None
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=_HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "ignore")
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(0.5 * (i + 1))
    raise RuntimeError(f"GET 失败: {url} ({last})")


def _http_post(url: str, data: dict[str, Any], timeout: float = 15.0, retries: int = 2) -> str:
    body = urllib.parse.urlencode(data).encode("utf-8")
    last: Exception | None = None
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(
                url, data=body, headers={**_HEADERS, "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"}
            )
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "ignore")
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(0.5 * (i + 1))
    raise RuntimeError(f"POST 失败: {url} ({last})")


def fetch_org_ids(codes: Iterable[str]) -> dict[str, str]:
    """代码 → 巨潮 orgId（一次拉全量列表后本地过滤）。"""
    want = {str(c).strip() for c in codes}
    text = _http_get(_LIST_URL)
    data = json.loads(text)
    out: dict[str, str] = {}
    for row in data.get("stockList") or []:
        code = str(row.get("code"))
        if code in want and row.get("orgId"):
            out[code] = str(row["orgId"])
    return out


_TAG_RE = re.compile(r"<[^>]+>")


def fetch_announcements(codes: Sequence[str], days: int = 7, as_of: date | None = None, page_size: int = 30) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """抓取一批股票最近 days 天的公告。

    Args:
        codes: 6 位股票代码列表。
        days: 回溯天数。
        as_of: 截止日（默认今天）。
        page_size: 每页条数（每只最多翻 2 页）。

    Returns:
        (items, meta)。item = {code, name, title, date, url}
    """
    end = as_of or date.today()
    start = end - timedelta(days=days)
    se_date = f"{start.isoformat()}~{end.isoformat()}"
    org_map = fetch_org_ids(codes)

    items: list[dict[str, Any]] = []
    missing: list[str] = []
    for code in codes:
        org = org_map.get(code)
        if not org:
            missing.append(code)
            continue
        for page in (1, 2):
            payload = {
                "pageNum": page, "pageSize": page_size, "column": "szse", "tabName": "fulltext",
                "plate": "", "stock": f"{code},{org}", "searchkey": "", "secid": "", "category": "",
                "trade": "", "seDate": se_date, "sortName": "", "sortType": "", "isHLtitle": "true",
            }
            try:
                j = json.loads(_http_post(_QUERY_URL, payload))
            except Exception:  # noqa: BLE001
                break
            rows = j.get("announcements") or []
            for a in rows:
                ts = a.get("announcementTime")
                if isinstance(ts, (int, float)):
                    d = datetime.fromtimestamp(ts / 1000).strftime("%Y-%m-%d")
                else:
                    d = str(ts)[:10]
                title = _TAG_RE.sub("", str(a.get("announcementTitle") or "")).strip()
                adj = str(a.get("adjunctUrl") or "")
                items.append(
                    {
                        "code": str(a.get("secCode") or code),
                        "name": str(a.get("secName") or ""),
                        "title": title,
                        "date": d,
                        "url": _PDF_BASE + adj if adj else "",
                    }
                )
            if len(rows) < page_size:
                break
            time.sleep(0.1)
        time.sleep(0.08)

    # 去重（同一公告可能重复出现）并按日期降序
    seen: set[tuple[str, str]] = set()
    uniq: list[dict[str, Any]] = []
    for it in items:
        key = (it["code"], it["title"] + it["date"])
        if key in seen:
            continue
        seen.add(key)
        uniq.append(it)
    uniq.sort(key=lambda x: (x["date"], x["code"]), reverse=True)
    meta = {
        "codes": len(codes),
        "days": days,
        "total": len(uniq),
        "missing_org": missing,
        "window": se_date,
    }
    return uniq, meta


def flag_risks(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """按风险关键词打标，返回带 risk_category / matched 字段的命中项。"""
    hits: list[dict[str, Any]] = []
    for it in items:
        title = it.get("title") or ""
        for label, words in RISK_RULES:
            hit = [w for w in words if w in title]
            if hit:
                hits.append({**it, "risk_category": label, "matched": hit})
                break
    return hits


def _hit_severity(h: Mapping[str, Any], severities: Mapping[str, float] | None) -> float:
    sev = severities if severities is not None else CATEGORY_SEVERITY
    return float(sev.get(str(h.get("risk_category")), 0.3))


def risk_scores(
    hits: Sequence[Mapping[str, Any]],
    as_of: date | str,
    *,
    tau_days: float = DEFAULT_TAU_DAYS,
    severities: Mapping[str, float] | None = None,
) -> dict[str, dict[str, Any]]:
    """把二值风险命中折成带时间衰减的风险分（0~1，饱和函数）。

    口径：每条命中贡献 `严重度 × exp(−距今天数 / τ)`（τ 默认 14 天，约两周衰减到 1/e）；
    同代码多条累加后用 `1 − exp(−Σ)` 压回 (0, 1)，避免堆条数把分数刷爆。
    越旧、越轻的公告贡献越小；当天命中的「退市风险」≈ 1−exp(−1.0)=0.63，当天「减持」≈0.30，
    低于默认阈值 0.5 → 只有重类别或短期内多条叠加才会触发自动清仓。

    Args:
        hits: flag_risks() 的输出（需含 code/name/date/risk_category/title/url）。
        as_of: 评估日（date 或 'YYYY-MM-DD'）。
        tau_days: 衰减时间常数（天），必须 > 0。
        severities: 可选覆盖表 {类别: 严重度}；缺省用 CATEGORY_SEVERITY。

    Returns:
        {code: {"score": float, "n_hits": int, "top_category": str, "top_severity": float,
                "last_date": str, "items": [{"date","risk_category","title","url","contribution"}]}}
        按分数降序（调用方按 dict 取用即可）。

    Raises:
        ValueError: tau_days <= 0。
    """
    if tau_days <= 0:
        raise ValueError("tau_days 必须 > 0")
    ref = as_of if isinstance(as_of, date) else date.fromisoformat(str(as_of)[:10])
    acc: dict[str, dict[str, Any]] = {}
    for h in hits:
        code = str(h.get("code") or "")
        if not code:
            continue
        d = _parse_day(h.get("date")) or ref
        age = max(0, (ref - d).days)
        sev = _hit_severity(h, severities)
        contribution = sev * math.exp(-age / tau_days)
        node = acc.setdefault(
            code,
            {
                "code": code,
                "name": h.get("name") or "",
                "sum": 0.0,
                "n_hits": 0,
                "top_category": "",
                "top_severity": 0.0,
                "last_date": "",
                "items": [],
            },
        )
        node["sum"] += contribution
        node["n_hits"] += 1
        node["items"].append(
            {
                "date": d.isoformat(),
                "risk_category": h.get("risk_category"),
                "title": h.get("title"),
                "url": h.get("url") or "",
                "contribution": round(contribution, 4),
            }
        )
        if sev > node["top_severity"]:
            node["top_severity"] = sev
            node["top_category"] = str(h.get("risk_category") or "")
        if d.isoformat() > node["last_date"]:
            node["last_date"] = d.isoformat()
    out: dict[str, dict[str, Any]] = {}
    for code, node in acc.items():
        s = 1.0 - math.exp(-node["sum"])
        node["score"] = round(s, 4)
        node.pop("sum", None)
        node["items"].sort(key=lambda x: x["date"], reverse=True)
        out[code] = node
    return dict(sorted(out.items(), key=lambda kv: (-kv[1]["score"], kv[0])))


def _parse_day(value: Any) -> date | None:
    """宽松解析公告日期（'YYYY-MM-DD' / 'YYYY-MM-DD HH:MM:SS' / 'YYYYMMDD'）。"""
    if value is None:
        return None
    s = str(value).strip()[:10].replace("/", "-")
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(s if fmt == "%Y-%m-%d" else s.replace("-", ""), fmt).date()
        except ValueError:
            continue
    return None


def high_risk_codes(
    scored: Mapping[str, Mapping[str, Any]],
    threshold: float = DEFAULT_RISK_THRESHOLD,
) -> list[str]:
    """风险分 ≥ threshold 的代码（按分数降序），供 paper rebalance 自动清仓。"""
    return [c for c, v in sorted(scored.items(), key=lambda kv: -float(kv[1].get("score", 0))) if float(v.get("score", 0)) >= threshold]


def build_alerts_payload(
    codes: Sequence[str],
    items: Sequence[Mapping[str, Any]],
    hits: Sequence[Mapping[str, Any]],
    meta: Mapping[str, Any],
    as_of: date | str,
    *,
    tau_days: float = DEFAULT_TAU_DAYS,
    threshold: float = DEFAULT_RISK_THRESHOLD,
) -> dict[str, Any]:
    """组装 alerts 的 JSON 载荷：命中明细、逐代码风险分、超阈值清仓清单。"""
    scored = risk_scores(hits, as_of, tau_days=tau_days)
    ref = as_of if isinstance(as_of, date) else date.fromisoformat(str(as_of)[:10])
    return {
        "schema": 1,
        "as_of": ref.isoformat(),
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "tau_days": float(tau_days),
        "threshold": float(threshold),
        "codes": list(codes),
        "meta": dict(meta),
        "n_announcements": len(items),
        "n_hits": len(hits),
        "scores": scored,
        "high_risk_codes": high_risk_codes(scored, threshold),
        "hits": [
            {k: h.get(k) for k in ("code", "name", "date", "risk_category", "title", "url", "matched")}
            for h in hits
        ],
    }


def render_markdown(
    items: Sequence[dict[str, Any]],
    hits: Sequence[dict[str, Any]],
    meta: dict[str, Any],
    scores: Mapping[str, Mapping[str, Any]] | None = None,
) -> str:
    """生成公告排雷 Markdown；给了 scores 时加「风险分」列与超阈值清单。"""
    lines: list[str] = []
    a = lines.append
    a(f"# 观察池公告排雷 · {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    a("")
    a(f"> 覆盖 {meta.get('codes')} 只 · 回溯 {meta.get('days')} 天（{meta.get('window')}）· 共抓到 {meta.get('total')} 条公告 · 风险命中 {len(hits)} 条")
    if scores is not None:
        thr = float(meta.get("threshold", DEFAULT_RISK_THRESHOLD))
        tau = float(meta.get("tau_days", DEFAULT_TAU_DAYS))
        high = high_risk_codes(scores, thr)
        a(f"> 风险分 = 1 − exp(−Σ 严重度 × exp(−距今天数 / {tau:g}))，阈值 {thr:g}；超阈值代码：{', '.join(high) if high else '无'}")
    a("")
    a("## 一、风险命中（优先看这里）")
    a("")
    if hits:
        if scores is not None:
            a("| 日期 | 代码 | 名称 | 风险类别 | 该代码风险分 | 公告标题 | 链接 |")
            a("| --- | --- | --- | --- | ---: | --- | --- |")
            for h in hits:
                sc = scores.get(str(h.get("code")), {}).get("score")
                a(f"| {h.get('date')} | {h.get('code')} | {h.get('name')} | {h.get('risk_category')} | "
                  f"{sc:.2f} | {h.get('title')} | {h.get('url') or '—'} |")
        else:
            a("| 日期 | 代码 | 名称 | 风险类别 | 公告标题 | 链接 |")
            a("| --- | --- | --- | --- | --- | --- |")
            for h in hits:
                a(f"| {h.get('date')} | {h.get('code')} | {h.get('name')} | {h.get('risk_category')} | {h.get('title')} | {h.get('url') or '—'} |")
    else:
        a("（窗口内未命中风险关键词）")
    a("")
    if scores:
        a("## 一之二、逐代码风险分（降序）")
        a("")
        a("| 代码 | 名称 | 风险分 | 命中条数 | 最高类别 | 最近公告 |")
        a("| --- | --- | ---: | ---: | --- | --- |")
        for code, v in scores.items():
            a(f"| {code} | {v.get('name') or '—'} | {float(v.get('score', 0)):.3f} | {v.get('n_hits', 0)} | "
              f"{v.get('top_category') or '—'} | {v.get('last_date') or '—'} |")
        a("")
    a("## 二、全部公告")
    a("")
    if items:
        a("| 日期 | 代码 | 名称 | 公告标题 |")
        a("| --- | --- | --- | --- |")
        for it in items:
            a(f"| {it.get('date')} | {it.get('code')} | {it.get('name')} | {it.get('title')} |")
    else:
        a("（窗口内无公告）")
    a("")
    a("## 三、规则说明")
    a("")
    a("风险类别由标题关键词匹配得到（业绩变脸 / 减持解禁 / 监管问询 / 退市ST / 质押冻结 / 减值计提 / 诉讼担保 / 再融资摊薄），仅作线索提示，**是否构成实质影响需人工点开原文确认**。")
    a("")
    if meta.get("missing_org"):
        a(f"注：以下代码未在巨潮列表找到 orgId，已跳过：{', '.join(meta['missing_org'])}")
        a("")
    return "\n".join(lines)


def load_alerts_json(path: str | Path, max_age_days: int = 7, as_of: date | str | None = None) -> dict[str, Any] | None:
    """读取 alerts JSON；文件不存在/损坏/过期（距 as_of 超过 max_age_days）返回 None。

    Args:
        path: JSON 路径（Path 或 str）。
        max_age_days: 允许的最大时效（天）；<= 0 表示不检查时效。
        as_of: 参照日（缺省用文件内的 as_of 与今天比较）。

    Returns:
        解析后的 payload，或 None（调用方据此决定「不自动清仓」并提示）。
    """
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("schema") != 1:
        return None
    if max_age_days > 0:
        ref = (
            as_of if isinstance(as_of, date)
            else date.fromisoformat(str(as_of)[:10]) if as_of
            else date.today()
        )
        d = _parse_day(raw.get("as_of"))
        if d is None or (ref - d).days > max_age_days:
            return None
    return raw
