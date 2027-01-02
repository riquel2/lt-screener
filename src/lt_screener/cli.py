"""命令行入口：`python -m lt_screener <command>`。

子命令：
    demo   —— 用内置合成样本跑通全流程，不联网；
    run    —— 抓取全市场快照（腾讯行情 + 东财基本面）→ 落库 → 两阶段打分 → 出报告；
    score  —— 直接从本地快照库读某一天的数据离线复算；
    watch  —— 盘中盯观察池（20~30 只）实时报价；
    alerts —— 抓观察池相关公告（巨潮资讯），按风险关键词过滤；
    paper  —— 模拟账本：init 建账 / rebalance 按观察池调仓 / report 出账本报告。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

if __package__ in (None, ""):  # 允许 `python src/lt_screener/cli.py`
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "lt_screener"  # type: ignore[assignment]

from . import __version__  # noqa: E402
from . import paper, trade_calendar  # noqa: E402
from .demo import build_demo_rows  # noqa: E402
from .engine import RuleError, load_rules, parse_date, screen, to_float  # noqa: E402
from . import rules as rules_mod  # noqa: E402
from .paper import PaperError  # noqa: E402
from .report import render_html, render_markdown  # noqa: E402
from .store import connect, latest_date, list_dates, load_snapshot, prev_date, save_snapshot  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RULES = ROOT / "config" / "rules.json"
DEFAULT_PAPER_CFG = ROOT / "config" / "paper.json"
DEFAULT_OUT = ROOT / "out"
DEFAULT_DB = ROOT / "data" / "screener.db"
DEFAULT_LEDGER = ROOT / "data" / "paper.db"
DEFAULT_PLAN = ROOT / "config" / "research_plan.json"


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def write_reports(
    result: Mapping[str, Any],
    rules: Mapping[str, Any],
    out_dir: Path,
    *,
    source: str,
    subdir: str | None = None,
) -> tuple[Path, Path]:
    """把 screen() 结果写成 Markdown + HTML 两份文件（result.json 做裁剪）。"""
    target = out_dir / (subdir or str(result.get("as_of")))
    target.mkdir(parents=True, exist_ok=True)
    meta = {
        "generated_at": _now(),
        "source": source,
        "version": __version__,
        "rules": rules,
    }
    md = render_markdown(result, meta)
    page = render_html(result, meta)
    md_path = target / "观察池周报.md"
    html_path = target / "dashboard.html"
    md_path.write_text(md, encoding="utf-8")
    html_path.write_text(page, encoding="utf-8")
    slim = {
        "as_of": result.get("as_of"),
        "stats": result.get("stats"),
        "exclusion_counts": result.get("exclusion_counts"),
        "missing_notes": result.get("missing_notes"),
        "picked": result.get("picked"),
    }
    (target / "result.json").write_text(
        json.dumps({"meta": {**meta, "rules": None}, "result": slim}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return md_path, html_path


def _print_summary(result: Mapping[str, Any], md_path: Path, html_path: Path) -> None:
    stats = result.get("stats", {})
    print(f"基准日 {result.get('as_of')} | 样本 {stats.get('input')} | 剔除 {stats.get('rejected')} | 入选 {stats.get('picked')}")
    dq = result.get("data_quality") or {}
    for d in dq.get("dropped") or []:
        # B2 因子守卫：坏因子被丢弃必须可见，不允许静默
        print(f"  [data-quality] ⚠ 因子 {d['field']} 已丢弃：{d['reason']}（池 {d['pool']}）", file=sys.stderr)
    top = result.get("picked", [])[:5]
    for i, r in enumerate(top, 1):
        dims = r.get("dimensions") or {}
        dim_txt = " ".join(f"{k}={v}" for k, v in dims.items())
        print(f"  {i:>2}. {r.get('code')} {r.get('name'):<8} {r.get('industry') or '-':<6} 综合={r.get('score')}  [{dim_txt}]")
    print(f"报告: {md_path}")
    print(f"看板: {html_path}")


# ---------------------------------------------------------------------------
# 子命令
# ---------------------------------------------------------------------------
def cmd_demo(args: argparse.Namespace) -> int:
    """用合成样本跑通全流程，验证引擎与报告。"""
    rules = load_rules(args.rules)
    rows = build_demo_rows()
    res = screen(rows, rules, args.date or date.today().isoformat())
    md, page = write_reports(res, rules, Path(args.out), source="内置合成样本（demo，仅演示）", subdir="demo")
    _print_summary(res, md, page)
    return 0


def cmd_score(args: argparse.Namespace) -> int:
    """读本地快照库离线复算。"""
    rules = load_rules(args.rules)
    conn = connect(args.db)
    snap_date = args.date or latest_date(conn)
    if not snap_date:
        print("快照库为空，请先执行 run（或先用 demo 试跑）。", file=sys.stderr)
        return 2
    rows = load_snapshot(conn, snap_date)
    conn.close()
    res = screen(rows, rules, snap_date, require_trend=True)
    md, page = write_reports(res, rules, Path(args.out), source=f"本地快照库 {args.db}", subdir=snap_date)
    _print_summary(res, md, page)
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    """抓取全市场实时快照 → 两阶段打分（先粗排，再对高分候选补 MA250）→ 落库 → 出报告。

    实时行情只能标注为「现在」：非预演只允许落库最近已收盘交易日，且落库前行情时间戳
    必须与基准日一致（详见 trade_calendar.resolve_snapshot_date / snapshot.quote_date_gate）。
    盘中真实选股走 `--dry-run`（盘中预演，不写快照库）。
    """
    from . import snapshot, tencent  # 延迟导入，避免 demo 也要装 akshare

    rules = load_rules(args.rules)
    as_of, note = trade_calendar.resolve_snapshot_date(args.date, preview=bool(args.dry_run))
    if as_of is None:
        print(f"[calendar] {note}", file=sys.stderr)
        return 2
    print(f"[date] 基准日 {as_of.isoformat()}（{note}）")

    try:
        with tencent.deadline_budget(float(args.deadline)):
            rows, meta = snapshot.build_snapshot(as_of, verbose=args.verbose)
    except (tencent.DeadlineExceeded, RuntimeError) as exc:
        print(f"[fetch] 抓取失败：{exc}", file=sys.stderr)
        return 2
    cov = meta.get("coverage") or {}
    boards = " ".join(
        f"{b} {e['covered']}/{e['total']}({e['ratio']:.0%})" for b, e in (cov.get("by_board") or {}).items()
    )
    print(f"[fetch] 行情 {meta['quotes']} 只（data_source=tencent_qt） | 基本面 {meta['fundamentals']} 只 "
          f"| 报告期 {meta['fundamentals_meta'].get('report_period')} | PIT {meta['fundamentals_meta'].get('pit_status', '—')}")
    print(
        f"[coverage] 整体 {cov.get('ratio', 0.0):.1%}（{cov.get('covered')}/{cov.get('total')}）| {boards} | "
        f"基本面 {meta.get('fundamentals_coverage', 0.0):.1%} | 停牌/无成交 {meta.get('no_trade', 0)} 只 | "
        f"缺行情 {meta.get('missing', 0)} 只 | 行情时间 {meta.get('quote_date') or '未知'} {meta.get('quote_time') or ''}"
    )

    # 覆盖率闸门：行情或基本面残缺的快照不落库，保留旧快照（宁缺毋滥）
    if not meta.get("coverage_ok", True) and not args.allow_low_coverage:
        print(
            "[gate] 覆盖率不达标，丢弃本次快照（旧快照原样保留）：" + "；".join(meta.get("coverage_problems") or []),
            file=sys.stderr,
        )
        return 2

    # 时效闸门：抓到的实时行情日期必须等于基准日，否则贴错日期标签写库就是数据污染
    qdate_err = snapshot.quote_date_gate(meta, as_of.isoformat())
    if qdate_err:
        if args.dry_run:
            print(f"[freshness] 警告：{qdate_err}（预演继续，报告已标注实际行情时间）", file=sys.stderr)
        else:
            print(f"[freshness] {qdate_err}", file=sys.stderr)
            return 2

    # 阶段一：先粗排，拿到高分候选（此时尚无年线字段，趋势缺失只标记不剔除）
    res0 = screen(rows, rules, as_of.isoformat())
    top_k = max(int(rules.get("output", {}).get("trend_top_k", 300)), int(rules.get("output", {}).get("top_n", 30)))
    top_codes = [c["code"] for c in res0["candidates"][:top_k]]

    # 阶段二：只对前 top_k 只补年线（逐只 K 线，避免对 5000 只全量请求）
    # 同一次请求顺带算 60 日涨跌幅、并留下近 61 根收盘给观察池做相关性聚类
    from . import constraints

    filled = 0
    kline_sources: dict[str, int] = {}
    closes_by_code: dict[str, list[float]] = {}
    if not args.no_trend and top_codes:
        with tencent.deadline_budget(float(args.trend_deadline)):
            detailed = tencent.fetch_kline_details(top_codes, workers=args.workers)
        by_code = {r["code"]: r for r in rows}
        for code, d in detailed.items():
            if code not in by_code:
                continue
            if d.get("closes"):
                closes_by_code[code] = list(d["closes"])
            if d.get("pct_60d") is not None:
                by_code[code]["metrics"]["pct_60d"] = round(float(d["pct_60d"]) * 100.0, 2)
            ratio, src = d.get("ma_ratio"), d.get("source")
            if ratio is not None:
                by_code[code]["metrics"]["close_to_ma250"] = ratio
                by_code[code]["metrics"]["kline_source"] = src or "unknown"
                if src:
                    kline_sources[src] = kline_sources.get(src, 0) + 1
                filled += 1
        src_txt = " ".join(f"{k}={v}" for k, v in sorted(kline_sources.items())) or "无"
        print(f"[trend] 年线补齐 {filled}/{len(top_codes)} 只（K 线来源：{src_txt}；趋势闸门在这批候选上生效）")
    # 阶段二：require_trend=True —— 粗排 top_k 之外、或年线抓取失败的股票没有验证过趋势，
    # 硬门禁下按「未验证」剔除，不能以「缺失=放行」混进观察池
    res = screen(rows, rules, as_of.isoformat(), require_trend=True)

    # 观察池相关性簇（同簇合计权重上限 25% 的提示；只对选出的观察池票算）
    picked = res.get("picked") or []
    rets = {
        str(r["code"]): constraints.daily_returns(closes_by_code[str(r["code"])])
        for r in picked
        if len(closes_by_code.get(str(r["code"]), [])) >= 12
    }
    if rets:
        cl = constraints.cluster_by_correlation(rets)
        for r in picked:
            if str(r["code"]) in cl:
                r["cluster_id"] = cl[str(r["code"])]
        multi = {c: sum(1 for v in cl.values() if v == c) for c in set(cl.values())}
        multi = {c: n for c, n in multi.items() if n > 1}
        if multi:
            print(f"[cluster] 观察池同簇提示（ρ≥0.7）：{ {f'簇{c}': n for c, n in sorted(multi.items())} }")

    if args.dry_run:
        print("[dry-run] 预演模式：不写快照库，报告照常生成到 out/")
    else:
        conn = connect(args.db)
        save_snapshot(conn, as_of.isoformat(), rows, _now())
        conn.close()
    source = (
        ("" if "盘中预演" not in note else "盘中预演（未收盘，数据随时间变化，不落库）｜")
        + f"腾讯行情 {meta['quotes']} 只（data_source=tencent_qt，行情时间 {meta.get('quote_date')} {meta.get('quote_time') or ''}）"
        f" + 东财基本面 {meta['fundamentals']} 只"
        f"（报告期 {meta['fundamentals_meta'].get('report_period')}，按公告日 PIT 过滤，"
        f"pit_status={meta['fundamentals_meta'].get('pit_status', '—')}）"
        f" + 腾讯前复权 MA250 与 60 日涨跌幅（前 {top_k} 候选中补齐 {filled} 只，K 线来源 {kline_sources or '无'}）"
    )
    md, page = write_reports(res, rules, Path(args.out), source=source, subdir=as_of.isoformat())
    _print_summary(res, md, page)
    if args.notify and not args.dry_run:
        from . import notify as notify_mod

        rep = notify_mod.push(notify_mod.summarize_run(res, {"source": source}))
        print(f"[notify] {'已推送' if rep.get('ok') else ('跳过：' + str(rep.get('reason') or rep.get('error')))}")
    return 0


def _load_latest_picked(out_dir: Path) -> list[str]:
    """从最新一次 result.json 的观察池里取代码。"""
    # 排除 demo 子目录：合成样本只是演示，不能当成真实观察池去抓行情/公告
    cands = sorted(
        (p for p in out_dir.glob("*/result.json") if p.parent.name != "demo"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for p in cands:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        picked = (data.get("result") or {}).get("picked") or []
        codes = [str(x["code"]) for x in picked]
        if codes:
            return codes
    return []


def cmd_watch(args: argparse.Namespace) -> int:
    """盘中盯观察池：腾讯实时行情，输出表格（可选写入文件）。

    默认只抓一次；`--interval 30` 会每 30 秒刷新一次（可配 `--count` 限定次数，0=直到 Ctrl+C）。
    每行带行情时间列（腾讯 qt 时间戳），可据此判断报价是否新鲜（午休/收盘后时间会停住）。
    """
    import time as _time

    from . import tencent

    codes = [c.strip() for c in (args.codes or "").split(",") if c.strip()]
    if not codes:
        codes = _load_latest_picked(Path(args.out))
    if not codes:
        print("没有观察池代码：用 --codes 指定，或先跑 run 生成观察池。", file=sys.stderr)
        return 2

    interval = max(0.0, float(getattr(args, "interval", 0.0) or 0.0))
    count = max(0, int(getattr(args, "count", 0) or 0))
    if interval > 0:
        print(f"[watch] 观察池 {len(codes)} 只 · 每 {interval:g}s 刷新一次 · "
              f"{'直到 Ctrl+C' if count <= 0 else f'共 {count} 轮'}")

    rounds = 0
    while True:
        rounds += 1
        quotes = tencent.fetch_quotes(codes)
        if not quotes:
            print("行情为空（网络不可用？）", file=sys.stderr)
            if rounds == 1:
                return 2
        else:
            lines = ["| 代码 | 名称 | 现价 | 涨跌% | PE_TTM | PB | 成交额(亿) | 总市值(亿) | 量比 | 时间 |",
                     "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |"]
            for code in codes:
                q = quotes.get(code)
                if not q:
                    lines.append(f"| {code} | — | — | — | — | — | — | — | — | 停牌/无数据 |")
                    continue
                amt = f"{q['amount'] / 1e8:.2f}" if q.get("amount") is not None else "—"
                mv = f"{q['market_cap'] / 1e8:.0f}" if q.get("market_cap") is not None else "—"
                lines.append(
                    f"| {code} | {q['name']} | {q['price']:.2f} | {q.get('pct') if q.get('pct') is not None else '—'} | "
                    f"{q.get('pe_ttm') if q.get('pe_ttm') is not None else '—'} | {q.get('pb') if q.get('pb') is not None else '—'} | "
                    f"{amt} | {mv} | {q.get('vol_ratio') if q.get('vol_ratio') is not None else '—'} | {q.get('ts', '')} |"
                )
            text = "\n".join(lines)
            print(text)
            if args.save:
                p = Path(args.out) / "watch"
                p.mkdir(parents=True, exist_ok=True)
                f = p / f"盯盘快照_{datetime.now().strftime('%Y%m%d_%H%M%S')}.md"
                f.write_text(f"# 观察池盯盘 · {_now()}\n\n{text}\n", encoding="utf-8")
                print(f"已写入: {f}")
        if interval <= 0 or (count > 0 and rounds >= count):
            break
        print(f"[watch] {_now()} 第 {rounds} 轮完成，{interval:g}s 后刷新…")
        _time.sleep(interval)
    return 0


def cmd_alerts(args: argparse.Namespace) -> int:
    """抓观察池（+ 账本持仓）公告并按风险关键词归类，算带衰减的风险分，落 MD + JSON。

    JSON（out/alerts/alerts_latest.json）给 paper rebalance 默认读取：风险分 ≥ 阈值的代码自动清仓。
    """
    from . import announcements

    codes = [c.strip() for c in (args.codes or "").split(",") if c.strip()]
    if not codes:
        codes = list(_load_latest_picked(Path(args.out)))
        ledger = Path(args.ledger)
        if ledger.exists():
            try:
                lconn = paper.connect(ledger)
                held = [str(r["code"]) for r in lconn.execute("SELECT code FROM positions").fetchall()]
                lconn.close()
                codes += [c for c in held if c not in codes]
            except Exception:  # noqa: BLE001 - 账本读不到不影响公告抓取
                pass
    if not codes:
        print("没有观察池代码：用 --codes 指定，或先跑 run 生成观察池。", file=sys.stderr)
        return 2

    as_of = parse_date(args.date) or date.today()
    cfg = paper.load_config(args.config)
    tau = float(args.tau_days if args.tau_days is not None else cfg.get("alerts_tau_days", announcements.DEFAULT_TAU_DAYS))
    thr = float(args.threshold if args.threshold is not None else cfg.get("alerts_threshold", announcements.DEFAULT_RISK_THRESHOLD))

    items, meta = announcements.fetch_announcements(codes, days=args.days, as_of=as_of)
    hits = announcements.flag_risks(items)
    scores = announcements.risk_scores(hits, as_of, tau_days=tau)
    meta.update({"threshold": thr, "tau_days": tau})
    md = announcements.render_markdown(items, hits, meta, scores=scores)
    p = Path(args.out) / "alerts"
    p.mkdir(parents=True, exist_ok=True)
    stamp = as_of.strftime("%Y%m%d")
    f_md = p / f"公告排雷_{stamp}.md"
    f_md.write_text(md, encoding="utf-8")
    payload = announcements.build_alerts_payload(codes, items, hits, meta, as_of, tau_days=tau, threshold=thr)
    f_json = p / f"alerts_{stamp}.json"
    text_json = json.dumps(payload, ensure_ascii=False, indent=2)
    f_json.write_text(text_json, encoding="utf-8")
    (p / "alerts_latest.json").write_text(text_json, encoding="utf-8")

    print(
        f"抓取公告 {meta.get('total')} 条（覆盖 {meta.get('codes')} 只，最近 {args.days} 天，基准日 {as_of}），"
        f"风险命中 {len(hits)} 条，风险分 τ={tau:g} 阈值={thr:g}"
    )
    for h in hits[:15]:
        sc = scores.get(str(h.get("code")), {}).get("score", 0.0)
        print(f"  [风险 {sc:.2f}] {h.get('name')}({h.get('code')}) {h.get('risk_category')} | {h.get('title')[:40]}  {h.get('date')}")
    high = payload["high_risk_codes"]
    print(f"  [超阈值] {', '.join(high) if high else '无'}")
    print(f"报告: {f_md}")
    print(f"JSON: {f_json}（同时写 alerts_latest.json，供 paper rebalance 默认读取）")
    return 0


# ---------------------------------------------------------------------------
# 模拟账本（paper）
# ---------------------------------------------------------------------------
def cmd_paper_init(args: argparse.Namespace) -> int:
    """初始化纸面交易账户。"""
    cfg = paper.load_config(args.config)
    conn = paper.connect(args.ledger)
    capital = float(args.capital if args.capital is not None else cfg["initial_capital"])
    as_of = args.date or date.today().isoformat()
    created = paper.init_account(conn, capital, as_of, reset=args.reset)
    conn.close()
    if created:
        print(f"账本已初始化：本金 {capital:,.0f}，建仓日 {as_of}，文件 {args.ledger}")
    else:
        print("账本已存在；如需清空重建请加 --reset。")
    return 0


def _paper_adjust_factors(lconn: Any, rows: Sequence[Mapping[str, Any]], as_of: str) -> dict[str, float]:
    """对每只持仓用前复权 K 线算 [上次盯市日, as_of] 的复权因子（送转/分红 → k>1）。

    取不到某只的 K 线就跳过它（宁可漏调一次除权，也不拿错因子乱改股数）。
    """
    from . import tencent

    closes: dict[str, float | None] = {}
    for r in rows:
        closes[str(r.get("code"))] = to_float((r.get("metrics") or {}).get("close"))
    out: dict[str, float] = {}
    for p in lconn.execute("SELECT code, last_price, last_price_date FROM positions").fetchall():
        code = str(p["code"])
        ldate = p["last_price_date"]
        p_last = to_float(p["last_price"])
        p_now = closes.get(code)
        if not ldate or ldate >= as_of or not p_last or not p_now:
            continue
        span = (date.fromisoformat(as_of) - date.fromisoformat(ldate)).days + 20
        try:
            kline = tencent.fetch_kline(code, days=max(30, span))
        except Exception:  # noqa: BLE001 - 网络问题不阻断调仓
            kline = []
        q = {d: c for d, c in kline}
        f = paper.corporate_action_factor(p_last, q.get(ldate, 0.0), p_now, q.get(as_of, 0.0))
        if f is not None and abs(f - 1.0) >= 0.001:
            out[code] = f
    return out


def _paper_cluster_returns(
    lconn: Any,
    candidates: Sequence[Mapping[str, Any]],
    cfg: Mapping[str, Any],
) -> dict[str, list[float]]:
    """抓「当前持仓 + 候选前 enter_rank 只」的日收益序列，供相关性簇聚类用；取不到的跳过。"""
    from . import constraints, tencent

    window = int(cfg.get("corr_window", 60))
    enter_rank = int(cfg.get("enter_rank", 20))
    codes = {str(r["code"]) for r in lconn.execute("SELECT code FROM positions").fetchall()}
    codes |= {str(c["code"]) for c in list(candidates)[:enter_rank]}
    out: dict[str, list[float]] = {}
    if not codes:
        return out
    try:
        with tencent.deadline_budget(float(max(30, len(codes) * 3))):
            for code in sorted(codes):
                bars = tencent.fetch_bars(code, days=window + 15, adjust="qfq")
                closes = [b["close"] for b in bars][-(window + 1):]
                rets = constraints.daily_returns(closes)
                if len(rets) >= 10:
                    out[code] = rets
    except tencent.DeadlineExceeded:
        print("[cluster] 抓 K 线超出时间预算，已抓到的照常聚类、其余视为独立", file=sys.stderr)
    return out


def cmd_paper_rebalance(args: argparse.Namespace) -> int:
    """按「信号日快照排名 + 调仓日行情」调仓，并落账本报告。

    入口先过交易日门禁（Asia/Shanghai）：非交易日（周末/节假日）直接退出，
    未收盘（15:00 前）的当天不能作为调仓日；缺省调仓日取最近一个已收盘交易日。
    信号日默认取库里严格早于调仓日的最近一个快照，并按调仓日开盘价成交。
    """
    from . import tencent  # 延迟导入：离线场景不需要

    rules = load_rules(args.rules)
    cfg = paper.load_config(args.config)
    sconn = connect(args.db)
    if args.date:
        ok, why = trade_calendar.validate_trade_date(args.date)
        if not ok:
            sconn.close()
            print(f"[calendar] {why}", file=sys.stderr)
            return 2
        as_of = args.date
    else:
        as_of = trade_calendar.latest_closed_trade_day().isoformat()
    rows = load_snapshot(sconn, as_of)
    if not rows:
        sconn.close()
        print(f"快照库没有 {as_of} 的数据（请先对 {as_of} 执行 run 抓快照）。", file=sys.stderr)
        return 2

    signal_date = args.signal_date or prev_date(sconn, as_of)
    if signal_date is None:
        signal_date = as_of
        print(f"[paper] 库里没有早于 {as_of} 的快照 → 降级为同收盘口径（乐观假设，报告将标注）", file=sys.stderr)
    elif signal_date >= as_of:
        print(f"[paper] 信号日 {signal_date} 不早于调仓日 {as_of} → 按同收盘口径处理", file=sys.stderr)
    sig_rows = load_snapshot(sconn, signal_date)
    if not sig_rows:
        sconn.close()
        print(f"快照库没有信号日 {signal_date} 的数据。", file=sys.stderr)
        return 2
    res = screen(sig_rows, rules, signal_date, require_trend=True)
    sconn.close()

    bench: dict[str, float] = {}
    if not args.no_bench:
        for name, symbol in (cfg.get("benchmarks") or {}).items():
            got = tencent.fetch_index_close(symbol, on_date=as_of)
            if got and got[0] == as_of:
                bench[name] = got[1]
            else:
                latest = f"{got[0]}@{got[1]:.2f}" if got else "取不到"
                print(f"[bench] {name} 无 {as_of} 收盘（{latest}），跳过该基准")

    risk = [c.strip() for c in (args.risk_codes or "").split(",") if c.strip()]
    if not args.no_alerts:
        from . import announcements

        p_json = Path(args.alerts_json) if args.alerts_json else (Path(args.out) / "alerts" / "alerts_latest.json")
        max_age = int(cfg.get("alerts_max_age_days", 7))
        payload = announcements.load_alerts_json(p_json, max_age_days=max_age, as_of=as_of)
        if payload is None:
            print(
                f"[alerts] 没有可用的 alerts JSON（{p_json}；不存在/损坏/距 {as_of} 超过 {max_age} 天），"
                "本次不自动清仓；需要时用 --risk-codes 手传或先执行 alerts",
                file=sys.stderr,
            )
        else:
            thr = float(
                args.alerts_threshold
                if args.alerts_threshold is not None
                else payload.get("threshold", cfg.get("alerts_threshold", 0.5))
            )
            high = announcements.high_risk_codes(payload.get("scores") or {}, thr)
            risk.extend(c for c in high if c not in risk)
            print(
                f"[alerts] JSON 基准日 {payload.get('as_of')} · 阈值 {thr:g} · 超阈值自动清仓："
                f"{', '.join(high) if high else '无'}"
            )
    lconn = paper.connect(args.ledger)
    factors = {} if (args.no_adjust or signal_date >= as_of) else _paper_adjust_factors(lconn, rows, as_of)
    rets = {} if (args.no_cluster or signal_date >= as_of) else _paper_cluster_returns(lconn, res.get("candidates") or [], cfg)
    sig_closes = {
        str(r["code"]): float((r.get("metrics") or {}).get("close"))
        for r in sig_rows
        if (r.get("metrics") or {}).get("close") is not None
    }
    summary = paper.rebalance(
        lconn,
        res,
        rows,
        as_of,
        cfg,
        risk_codes=risk,
        bench_closes=bench,
        signal_date=signal_date,
        adjust_factors=factors,
        returns_by_code=rets,
        signal_closes=sig_closes,
    )

    text = paper.render_report(lconn, cfg)
    quality = paper.fill_quality(lconn)
    quality_text = paper.render_fill_quality(quality)
    lconn.close()
    out_dir = Path(args.out) / "paper"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"模拟账本_{as_of}.md").write_text(text, encoding="utf-8")
    (out_dir / "模拟账本.md").write_text(text, encoding="utf-8")
    (out_dir / f"成交质量_{as_of}.md").write_text(quality_text, encoding="utf-8")
    (out_dir / "成交质量.md").write_text(quality_text, encoding="utf-8")
    (out_dir / "成交质量.json").write_text(json.dumps(quality, ensure_ascii=False, indent=2), encoding="utf-8")

    basis_txt = "开盘成交" if summary["price_basis"] == "open" else "同收盘(乐观假设)"
    print(
        f"调仓完成 {as_of} | 信号日 {summary['signal_date']} | 口径 {basis_txt} | 总资产 {summary['equity']:,.0f} | "
        f"现金 {summary['cash']:,.0f} | 净值 {summary['nav']:.4f} | 持仓 {summary['positions']} 只 | "
        f"买 {len(summary['buys'])} 卖 {len(summary['sells'])} | 未成交/事件 {len(summary['events'])}"
    )
    if summary.get("xd_codes"):
        print(f"  [除权调整] {', '.join(summary['xd_codes'])}（按复权因子调整股数与均价，净值不跳低）")
    rk = summary.get("risk") or {}
    if rk.get("hhi"):
        cl_txt = f" · 最大单簇 {rk['max_cluster_weight']:.1%}" if rk.get("max_cluster_weight") is not None else ""
        print(f"  [风险] HHI {rk['hhi']:.3f} · 有效持仓 {rk['effective_n']:.1f} 只 · 最大单只 {rk['top_weight']:.1%}{cl_txt}")
    for b in summary["buys"]:
        print(f"  [买入] {b['code']} {b['name']} {b['qty']}股 @ {b['price']:.2f} 排名{b['rank']} 费用{b['fee']:.2f}")
    for s in summary["sells"]:
        print(f"  [卖出] {s['code']} {s['name']} {s['qty']}股 @ {s['price']:.2f} 原因: {s['reason']}")
    for ev in summary["events"]:
        print(f"  [{ev['kind']}] {ev['code']} {ev['name']}: {ev['detail']}")
    print(f"报告: {out_dir / f'模拟账本_{as_of}.md'}")
    return 0


def cmd_paper_report(args: argparse.Namespace) -> int:
    """只重出账本报告，不调仓。"""
    cfg = paper.load_config(args.config)
    lconn = paper.connect(args.ledger)
    text = paper.render_report(lconn, cfg)
    lconn.close()
    out_dir = Path(args.out) / "paper"
    out_dir.mkdir(parents=True, exist_ok=True)
    f = out_dir / "模拟账本.md"
    f.write_text(text, encoding="utf-8")
    print(f"报告: {f}")
    return 0


def cmd_paper_quality(args: argparse.Namespace) -> int:
    """出成交质量小报告：滑点 / 隔夜跳空 / 费用，总览 + 按日汇总（不调仓、不联网）。"""
    lconn = paper.connect(args.ledger)
    payload = paper.fill_quality(lconn)
    lconn.close()
    text = paper.render_fill_quality(payload)
    out_dir = Path(args.out) / "paper"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "成交质量.md").write_text(text, encoding="utf-8")
    (out_dir / "成交质量.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if not payload["trades"]:
        print("[paper] 账本还没有成交记录；先执行 paper rebalance")
    else:
        print(
            f"成交质量 | 成交 {payload['trades']} 笔（买 {payload['buy_count']} / 卖 {payload['sell_count']}）"
            f" | 成交额 {payload['notional']:,.0f} | 费用 {payload['fee_bps']} bp"
            f" | 滑点 {payload['slip_bps'] if payload['slip_bps'] is not None else '—'} bp"
            f"（{payload['dated']} 笔可算） | 隔夜跳空 {payload['gap_bps'] if payload['gap_bps'] is not None else '—'} bp"
            f"（{payload['gapped']} 笔可算） | 合计摩擦 {payload['friction_total']:,.2f}"
        )
    print(f"报告: {out_dir / '成交质量.md'}")
    return 0


def cmd_paper_eval(args: argparse.Namespace) -> int:
    """评测账本：gate 判定 + 净值回撤 + 回合统计 + 信号前向收益/模型结算 + 稳健性。

    既有账本文档不设门槛（有多少期报多少期）；统计型数字（胜率/均值/CI）必须过 gate，
    样本不足时报告里明确写「拒绝输出」，不打印任何看起来像结果的百分比。
    """
    from . import evaluation, tencent  # 延迟导入：离线评测不需要网络模块

    cfg = paper.load_config(args.config)
    lconn = paper.connect(args.ledger)
    try:
        codes = [
            str(r["code"])
            for r in lconn.execute("SELECT DISTINCT code FROM trades WHERE side = 'buy' ORDER BY code").fetchall()
        ]
        bars_raw: dict[str, list[dict[str, Any]]] = {}
        bars_qfq: dict[str, list[dict[str, Any]]] = {}
        bench_bars: list[dict[str, Any]] = []
        bench_sym = args.benchmark or (cfg.get("benchmarks") or {}).get("中证全指") or "sh000985"
        if not args.no_fetch and codes:
            last_closed = trade_calendar.latest_closed_trade_day().isoformat()
            try:
                with tencent.deadline_budget(float(args.deadline)):
                    for code in codes:
                        raw = [b for b in tencent.fetch_bars(code, days=args.days, adjust="raw") if b["date"] <= last_closed]
                        qfq = [b for b in tencent.fetch_bars(code, days=args.days, adjust="qfq") if b["date"] <= last_closed]
                        if raw:
                            bars_raw[code] = raw
                        if qfq:
                            bars_qfq[code] = qfq
                    if bench_sym:
                        bench_bars = [b for b in tencent.fetch_index_bars(bench_sym, days=args.days) if b["date"] <= last_closed]
            except tencent.DeadlineExceeded:
                print("[eval] 抓 K 线超出时间预算，已抓到的照常评测（未完部分记 unresolved）", file=sys.stderr)
        res = evaluation.evaluate(
            lconn,
            cfg,
            bars_raw,
            qfq_by_code=bars_qfq,
            bench_bars=bench_bars,
            min_rounds=args.min_rounds,
            min_completed=args.min_completed,
        )
    finally:
        lconn.close()

    text = evaluation.render_eval_report(res, cfg)
    out_dir = Path(args.out) / "paper"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = res.get("as_of") or "latest"
    f_named = out_dir / f"模拟账本评测_{stamp}.md"
    f_named.write_text(text, encoding="utf-8")
    (out_dir / "模拟账本评测.md").write_text(text, encoding="utf-8")

    nav, rs, st = res["nav"], res["rounds"], res["signals"]["settled"]
    print(
        f"评测 {stamp} | 净值 {nav['points']} 期 | 累计 {nav['total_return'] * 100 if nav['total_return'] is not None else 0:+.2f}% | "
        f"最大回撤(滚动峰值) {nav['mdd'] * 100 if nav['mdd'] is not None else 0:+.2f}%"
    )
    if rs["gate_ok"]:
        print(
            f"  [回合] {rs['n']} 个 → 胜率 {rs['win_rate'] * 100:.1f}% | 平均净收益 {rs['mean_net'] * 100:+.2f}% | "
            f"CI [{rs['ci'][0] * 100:+.2f}%, {rs['ci'][1] * 100:+.2f}%]"
        )
    else:
        print(f"  [回合] ⛔ 拒绝出数：{rs.get('refusal')}")
    line = (
        f"  [信号] {res['signals']['n']} 笔买入 → 已结算 {st['settled']}（win {st['win']} / loss {st['loss']} / "
        f"timeout_flat {st['timeout_flat']} / unresolved {st['unresolved']} / skipped {st['skipped']}）"
    )
    if st["gate_ok"]:
        wr = st.get("win_rate")
        line += f" → 胜率 {wr * 100:.1f}%" if wr is not None else " → ✅ 通过"
    else:
        line += f" → ⛔ 拒绝出数：{st.get('refusal')}"
    print(line)
    for h, row in res["signals"]["horizons"].items():
        print(f"    {h}日窗口：走完 {row['n']} 个 → {'✅ 通过' if row['gate_ok'] else '⛔ 样本不足'}")
    print(f"报告: {f_named}")
    return 0


# ---------------------------------------------------------------------------
# 前视审计 / 研究检验 / 通知
# ---------------------------------------------------------------------------
def cmd_audit(args: argparse.Namespace) -> int:
    """前视检查 + 逐日对账：账本对账（+ 可选快照 PIT 检查），有 error 时退出码 1。"""
    from . import audit as audit_mod

    ledger = Path(args.ledger)
    if not ledger.exists():
        print(f"账本不存在：{ledger}", file=sys.stderr)
        return 2
    cfg = paper.load_config(args.config)
    lconn = paper.connect(ledger)
    sconn = connect(args.db) if (args.db and Path(args.db).exists()) else None
    try:
        issues = audit_mod.run_audit(sconn, lconn, cfg, today=args.today)
    finally:
        lconn.close()
        if sconn is not None:
            sconn.close()

    text = audit_mod.render_audit_report(
        issues, sconn_used=sconn is not None, ledgers={"账本": str(ledger), "快照库": str(args.db) if sconn else "（未检查）"}
    )
    out_dir = Path(args.out) / "audit"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = str(args.today or date.today().isoformat())
    f = out_dir / f"对账审计_{stamp}.md"
    f.write_text(text, encoding="utf-8")
    (out_dir / "对账审计.md").write_text(text, encoding="utf-8")

    errs = [x for x in issues if x["level"] == "error"]
    warns = [x for x in issues if x["level"] != "error"]
    print(f"审计完成：error {len(errs)} · warn {len(warns)}")
    for x in errs[:20]:
        print(f"  [ERROR] ({x['area']}) {x['code'] or '—'} {x['msg']}")
    for x in warns[:10]:
        print(f"  [warn ] ({x['area']}) {x['code'] or '—'} {x['msg']}")
    print(f"报告: {f}")
    return 1 if errs else 0


def _build_trade_index(dates: Sequence[str], extra_days: Sequence[Any] | None = None) -> dict[str, int]:
    """构建 {日期: 交易日序号}：优先用真实交易日历（含节假日），保证 Δ 是交易日间隔。

    日历枚举失败（起始日非交易日/日历异常）时退回「日期并集按自然日排」——
    相邻序列日会被当成 1 天间隔，只会高估重叠（更保守），不会低估。

    Args:
        dates: 需要建索引的日期（'YYYY-MM-DD'，通常是快照日）。
        extra_days: 额外的交易日（如抽样计划已枚举的 trade_days），并入同一序号系。

    Returns:
        {日期字符串: 交易日序号}。
    """
    from . import sampling

    ds = sorted({str(d)[:10] for d in dates})
    if not ds:
        return {}
    days: set[date] = {date.fromisoformat(d) for d in ds}
    for x in extra_days or []:
        days.add(x if isinstance(x, date) else date.fromisoformat(str(x)[:10]))
    try:
        days.update(sampling.trading_days_between(ds[0], ds[-1]))
    except Exception:  # noqa: BLE001 - 只用于算 Δ 的近似，失败就退化为日期并集
        pass
    return {d.isoformat(): i for i, d in enumerate(sorted(days))}


def _load_panel_mod() -> Any:
    """懒加载 panel 模块（读湖需要 polars，主链路不带该依赖）。"""
    try:
        from . import panel
    except ImportError as exc:
        raise SystemExit(
            "[research] --panel 需要 polars（pip install polars）；"
            "lt-screener 主链路保持纯 stdlib，读湖依赖仅研究路径需要。"
        ) from exc
    return panel


def cmd_panel_build(args: argparse.Namespace) -> int:
    """CNEquity 湖 → 历史面板库（research --panel 的数据源）。

    读湖需要 polars（cnequity 环境）；主链路不 import 此分支的依赖。
    """
    try:
        from . import panel
    except ImportError as exc:
        print("[panel] 需要 polars（pip install polars）；lt-screener 主链路保持纯 stdlib，读湖依赖仅研究路径需要。", file=sys.stderr)
        return 2
    try:
        summary = panel.build(args.lake_root, args.out, bench_symbol=args.bench)
    except panel.PanelError as exc:
        print(f"[panel] {exc}", file=sys.stderr)
        return 1
    print(
        f"[panel] 完成：{summary['snapshots']} 个快照日 · {summary['rows']} 行 · "
        f"{summary['codes']} 只（覆盖 {summary['coverage'][0]}..{summary['coverage'][1]}）"
        f" · {summary['elapsed_s']}s"
    )
    for g in summary["gaps"]:
        print(f"[panel] ⚠ gap: {g}", file=sys.stderr)
    print(f"[panel] 面板: {summary['out_db']}")
    return 0


def cmd_research(args: argparse.Namespace) -> int:
    """八项研究检验：rank IC（+Bonferroni）、随机参数基线、尾部超额、DSR/PBO、子区间稳健性、训练/持有切分、Kendall W、调仓相位敏感性。

    样本不足时直接拒绝出数（不抓数、不联网），报告里给出「还差多少天」。
    IC 的 t 检验按重叠模型的有效样本 n_eff 计算（探索集 = 全快照日需修正；预注册样本日 n_eff≈n）。
    """
    from collections import Counter

    from . import research, sampling, tencent

    if getattr(args, "panel", None):
        # 历史面板模式（C1）：面板库 snapshot 表与快照库同构 → store 读写函数直接复用；
        # 前向超额从面板 bar/bench 读，不联网。面板快照日是月度截面，抽样计划（每周
        # 网格）与它不匹配 → 显式拒绝，防混用两种样本口径。
        if args.sample_plan:
            print("[research] --panel 与 --sample-plan 不兼容（面板是月度截面，抽样计划是周网格）", file=sys.stderr)
            return 2
        panel_path = Path(args.panel)
        if not panel_path.exists():
            print(f"[research] 历史面板不存在：{panel_path}（先跑 python -m lt_screener.panel build）", file=sys.stderr)
            return 2
        panel = _load_panel_mod()
    else:
        panel = None

    rules = load_rules(args.rules)
    labels = rules_mod.labels(rules)
    weights = rules_mod.weights(rules)

    horizons = [int(x) for x in str(args.horizons).split(",") if str(x).strip()]
    holding = int(args.holding)
    need_h = sorted(set(horizons) | {holding})
    min_days = int(args.min_days)

    db_path = args.panel if panel else args.db
    conn = connect(db_path)
    all_dates = list_dates(conn)
    dates = all_dates
    dates_by_horizon: dict[int, list[str]] | None = None
    sample_info: dict[str, Any] | None = None
    cal_days: list[date] = []
    if getattr(args, "sample_plan", None):
        pp = Path(args.sample_plan)
        if not pp.exists():
            conn.close()
            print(f"抽样计划不存在：{pp}", file=sys.stderr)
            return 2
        try:
            plan = json.loads(pp.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            conn.close()
            print(f"抽样计划无法解析：{exc}", file=sys.stderr)
            return 2
        problems = sampling.validate_plan(plan)
        if problems:
            conn.close()
            print("[sample] 抽样计划非法：" + "；".join(problems), file=sys.stderr)
            return 2
        if not all_dates:
            conn.close()
            print("[sample] 快照库为空，无从抽样", file=sys.stderr)
            return 2
        last = max(all_dates)
        if last < str(plan["anchor"]):
            conn.close()
            print(f"[sample] 快照库最新日期 {last} 早于锚定日 {plan['anchor']}", file=sys.stderr)
            return 2
        try:
            trade_days = sampling.trading_days_between(plan["anchor"], last)
            sched = sampling.resolve_plan(plan, trade_days)
            cal_days = list(trade_days)
        except sampling.SamplePlanError as exc:
            conn.close()
            print(f"[sample] 抽样计划无法解析：{exc}", file=sys.stderr)
            return 2
        present = set(all_dates)
        dates_by_horizon = {h: [d for d in v if d in present] for h, v in sched.items()}
        keep: set[str] = set()
        for v in dates_by_horizon.values():
            keep.update(v)
        dates = [d for d in all_dates if d in keep]
        sample_info = {
            "anchor": plan["anchor"],
            "grid": int(plan["grid"]),
            "seed": int(plan.get("seed", 0)),
            "planned": {str(h): len(v) for h, v in sched.items()},
            "hits": {str(h): len(v) for h, v in dates_by_horizon.items()},
        }
        print(
            f"[sample] 抽样计划锚定 {plan['anchor']}（解析到 {last}）："
            + "；".join(f"S{h} 计划 {len(sched[h])} 个 / 已落库 {len(dates_by_horizon[h])} 个" for h in sorted(sched))
            + f"；本次进入评估 {len(dates)} 个快照日"
        )

    scores_by_date: dict[str, dict[str, float]] = {}
    dims_by_date: dict[str, dict[str, dict[str, float]]] = {}
    for d in dates:
        rows = load_snapshot(conn, d)
        if not rows:
            continue
        res = screen(rows, rules, d, require_trend=True)
        cands = res.get("candidates") or []
        if not cands:
            continue
        scores_by_date[d] = {str(c["code"]): float(c["score"]) for c in cands if c.get("score") is not None}
        dims_by_date[d] = {
            str(c["code"]): {k: v for k, v in (c.get("dimensions") or {}).items() if v is not None}
            for c in cands
        }
    if panel is None:
        conn.close()  # 面板模式延迟关闭：前向超额还要从 bar/bench 表读

    dates_sorted = sorted(scores_by_date)
    trade_index = _build_trade_index(dates_sorted, cal_days) if dates_sorted else {}

    fwd_by_horizon: dict[int, dict[str, dict[str, float]]] = {}
    if panel is not None and len(dates_sorted) >= min_days:
        # 面板模式：前向超额全部离线。bar 表是全市场价格序列（含退市股），
        # 不受 max-codes 限制口径——按候选代码取，窗内未走完的样本由
        # forward_excess 自行剔除（与在线口径一致）。
        codes: list[str] = sorted({c for d in dates_sorted for c in scores_by_date[d]})
        print(f"[research] 历史面板（{panel_path.name}）→ 离线读 {len(codes)} 只候选的价格序列算前向超额…")
        bars_by_code: dict[str, list[dict[str, Any]]] = panel.load_bars(conn, codes)
        bench_bars: list[dict[str, Any]] = panel.load_bench(conn)
        if not bench_bars:
            print("[research] ⚠ 面板无基准指数数据 → 前向超额为空（构建面板时 index_bars 缺失？）", file=sys.stderr)
        for h in need_h:
            fwd_by_horizon[h] = research.forward_excess(scores_by_date, bars_by_code, bench_bars, h)
    elif not args.no_fetch and len(dates_sorted) >= min_days:
        freq: Counter[str] = Counter()
        for d in dates_sorted:
            for c in scores_by_date[d]:
                freq[c] += 1
        codes = [c for c, _ in sorted(freq.items(), key=lambda kv: (-kv[1], kv[0]))[: int(args.max_codes)]]
        print(f"[research] 样本达标（{len(dates_sorted)} 个快照日）→ 抓 {len(codes)} 只 K 线算前向超额…")
        bars_by_code: dict[str, list[dict[str, Any]]] = {}
        bench_bars: list[dict[str, Any]] = []
        try:
            with tencent.deadline_budget(float(args.deadline)):
                for c in codes:
                    b = tencent.fetch_bars(c, days=int(args.days), adjust="qfq")
                    if b:
                        bars_by_code[c] = b
                bench_bars = tencent.fetch_index_bars(args.benchmark, days=int(args.days))
        except tencent.DeadlineExceeded:
            print("[research] 抓 K 线超出时间预算，按已抓到的继续", file=sys.stderr)
        # 前向超额统一走可执行口径：T+1 开盘买 → 再持有 h 个交易日开盘卖（与账本一致，
        # 不用信号日 d 的收盘价当入场价 —— 快照是收盘后才生成的，那是 same_close 前视）
        for h in need_h:
            fwd_by_horizon[h] = research.forward_excess(scores_by_date, bars_by_code, bench_bars, h)
    if panel is not None:
        conn.close()  # 面板库：数据取完后统一关闭（含样本不足提前出 gate 的分支）

    payload = research.evaluate_all(
        scores_by_date,
        dims_by_date,
        fwd_by_horizon,
        horizons=horizons,
        current_weights=weights,
        labels=labels,
        top_n=int(args.top_n),
        n_samples=int(args.samples),
        seed=int(args.seed),
        alpha=float(args.alpha),
        min_days=min_days,
        min_names=int(args.min_names),
        min_years=int(args.min_years),
        period=int(args.period),
        holding=holding,
        min_periods=int(args.min_periods),
        dates_by_horizon=dates_by_horizon,
        trade_index=trade_index,
    )
    if sample_info:
        payload["sample"] = sample_info
    payload["as_of"] = (payload.get("inventory") or {}).get("last") or date.today().isoformat()
    payload["generated_at"] = _now()
    text = research.render_research_report(payload)

    out_dir = Path(args.out) / "research"
    out_dir.mkdir(parents=True, exist_ok=True)
    f = out_dir / f"研究检验_{payload['as_of']}.md"
    f.write_text(text, encoding="utf-8")
    (out_dir / "研究检验.md").write_text(text, encoding="utf-8")

    inv = payload["inventory"]
    print(f"研究检验 {payload['as_of']} | 快照日 {inv['days']} · 门槛 {inv['min_days']} · 还需 {inv['need_days']} 个交易日")
    wts = payload.get("weights") or {}
    if wts.get("dropped_dims"):
        eff = wts.get("effective_weights") or {}
        print(
            "  [权重] 低/零覆盖维度已剔除："
            + "、".join(
                f"{labels.get(d, d)}（覆盖率 {(wts.get('dim_coverage') or {}).get(d, 0.0) * 100:.1f}%）"
                for d in wts["dropped_dims"]
            )
            + " → 生效权重 "
            + " / ".join(f"{labels.get(d, d)} {float(w):.3f}" for d, w in eff.items())
        )
    ic = payload["ic"]
    ok_rows = [r for r in ic["rows"] if r.get("gate_ok")]
    print(f"  [rank IC] {'✅ ' + str(len(ok_rows)) + ' 组结果' if ok_rows else '⛔ 拒绝出数：' + str(ic.get('refusal'))}")
    if ok_rows:
        worst = max(ok_rows, key=lambda r: float(r.get("inflation") or 1.0))
        kind_txt = "探索集（全部快照日，t 已按 n_eff 修正，不进判决）" if ic.get("sample_kind") == "exploration" else "预注册样本日（n_eff≈n）"
        extra = ""
        if float(worst.get("inflation") or 1.0) > 1.005:
            extra = (
                f"；最大方差膨胀 V={worst['inflation']:.2f}（{worst['label']} @{worst['horizon']}日："
                f"t {worst.get('t_naive', worst['t']):+.2f}→{worst['t']:+.2f}，p {worst.get('p_naive', worst['p']):.4f}→{worst['p']:.4f}）"
            )
        print(f"  [rank IC] 样本口径：{kind_txt}{extra}")
    for name, key in (("随机基线", "random_weights"), ("尾部超额", "tail_excess"), ("Kendall W", "kendall_w"), ("相位敏感性", "phase")):
        node = payload[key]
        if node.get("gate_ok") and key == "tail_excess":
            print(
                f"  [{name}] ✅ Top{node['top_n']} {node['horizon']}日平均超额 {node['top_mean'] * 100:+.2f}%"
                f" · t {node['t']:+.2f}（p {node['p']:.4f}）· 正天数 {node['positive_days']}/{node['days']}"
                f" · {'过门槛' if node.get('significant') else '未过门槛'}"
            )
        else:
            print(f"  [{name}] {'✅ 通过' if node.get('gate_ok') else '⛔ 拒绝出数：' + str(node.get('refusal'))}")
    dsr_node, pbo_node = payload["dsr"], payload["pbo"]
    print(
        f"  [DSR] ✅ DSR {dsr_node['dsr']:.3f}（门槛 {dsr_node['threshold']}）· SR {dsr_node['sr']:+.3f} vs SR* {dsr_node['sr0']:+.3f}"
        f" · 试验 {dsr_node['n_trials']} 组" if dsr_node.get("gate_ok")
        else f"  [DSR] ⛔ 拒绝出数：{dsr_node.get('refusal')}"
    )
    print(
        f"  [PBO] ✅ PBO {pbo_node['pbo']:.3f} · {pbo_node['n_combos']} 种对拼 · 训练最优 SR {pbo_node['is_sharpe_best']:+.3f} → 测试 {pbo_node['oos_sharpe_best']:+.3f}"
        if pbo_node.get("gate_ok")
        else f"  [PBO] ⛔ 拒绝出数：{pbo_node.get('refusal')}"
    )
    for name, key in (("子区间稳健性", "subperiod"), ("训练/持有切分", "train_hold")):
        node = payload[key]
        if node.get("gate_ok") and key == "subperiod":
            print(
                f"  [{name}] ✅ {node['years']} 个年度 · 最好 {node['best_year']} / 最差 {node['worst_year']}"
                f" · 极差 {node['spread'] * 100:+.2f}% · 负均值年度 {node.get('negative_years', 0)}"
            )
        elif node.get("gate_ok"):
            decay = f"{node['decay']:.2f}" if node.get("decay") is not None else "—"
            print(
                f"  [{name}] ✅ 训练 {node['train_n']} / 持有 {node['hold_n']} 期 · 样本内最优 {node['best_name']}"
                f" → 盲测 {node['best_hold_mean'] * 100:+.2f}%（衰减 {decay}）"
            )
        else:
            print(f"  [{name}] ⛔ 拒绝出数：{node.get('refusal')}")
    print(f"报告: {f}")
    return 0


def cmd_sample_plan(args: argparse.Namespace) -> int:
    """生成/读取事前截面日抽样计划，并把规则解析成日程投影（`out/research/样本日计划.*`）。"""
    from . import sampling

    plan_path = Path(args.plan)
    if plan_path.exists() and not args.rebuild:
        try:
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"[sample-plan] 既有计划无法解析：{exc}", file=sys.stderr)
            return 2
        problems = sampling.validate_plan(plan)
        if problems:
            print("[sample-plan] 既有计划非法：" + "；".join(problems), file=sys.stderr)
            return 2
        print(f"[sample-plan] 读取既有事前计划 {plan_path}（锚定日 {plan['anchor']}，seed {plan.get('seed')}）")
    else:
        anchor = args.anchor
        if not anchor:
            if args.db and Path(args.db).exists():
                conn = connect(args.db)
                anchor = latest_date(conn)
                conn.close()
            anchor = anchor or date.today().isoformat()
        horizons = [int(x) for x in str(args.horizons).split(",") if str(x).strip()]
        try:
            plan = sampling.build_plan(anchor, grid=int(args.grid), horizons=horizons, seed=int(args.seed))
        except sampling.SamplePlanError as exc:
            print(f"[sample-plan] 生成失败：{exc}", file=sys.stderr)
            return 2
        plan_path.parent.mkdir(parents=True, exist_ok=True)
        plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        offsets = " ".join(f"S{h}: step {v['step']} / offset {v['offset']}" for h, v in plan["horizons"].items())
        print(
            f"[sample-plan] 已生成事前计划 {plan_path}：锚定日 {plan['anchor']}，grid {plan['grid']}，"
            f"seed {plan['seed']}（{offsets}）"
        )

    anchor = date.fromisoformat(str(plan["anchor"]))
    end = date.fromisoformat(args.end) if args.end else date.fromisoformat(sampling.default_end(anchor, days=int(args.days)))
    try:
        trade_days = sampling.trading_days_between(anchor, end)
        resolved = sampling.resolve_plan(plan, trade_days)
    except sampling.SamplePlanError as exc:
        print(f"[sample-plan] 日程解析失败：{exc}", file=sys.stderr)
        return 2
    cinfo = sampling.calendar_confidence(trade_days)
    if cinfo["fallback"]:
        print(
            f"[sample-plan] 提示：交易日历只精确覆盖到 {cinfo['last_xshg']}；{cinfo['first_fallback']} 起为兜底近似，"
            "后续日期只是投影（评估时按当时交易日历重算，规则不变）"
        )

    snap_dates: list[str] = []
    if args.db and Path(args.db).exists():
        conn = connect(args.db)
        snap_dates = list_dates(conn)
        conn.close()

    dims = 0
    if args.rules and Path(args.rules).exists():
        try:
            dims = len(rules_mod.dimensions(load_rules(args.rules)))
        except (OSError, ValueError, RuleError):  # 只为估 m，读不到就按 0
            dims = 0
    horizon_keys = sorted(int(k) for k in plan["horizons"])
    n_trials = (dims + 1) * len(horizon_keys) if dims else None
    targets = {h: int(args.target) for h in horizon_keys} if args.target else None

    md = sampling.plan_markdown(
        plan,
        resolved=resolved,
        snapshot_dates=snap_dates,
        calendar_info=cinfo,
        n_trials=n_trials,
        alpha=float(args.alpha),
        target_by_horizon=targets,
        horizon_end=end.isoformat(),
        trade_days=trade_days,
    )
    out_dir = Path(args.out) / "research"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "样本日计划.md").write_text(md, encoding="utf-8")
    payload = {
        "plan": plan,
        "resolved": {str(h): v for h, v in sorted(resolved.items())},
        "calendar": cinfo,
        "snapshot_dates": snap_dates,
        "n_trials": n_trials,
        "generated_at": _now(),
    }
    (out_dir / "样本日计划.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    present = set(snap_dates)
    for h in sorted(resolved):
        ds = resolved[h]
        hit = [d for d in ds if d in present]
        print(f"  [S{h}] 计划 {len(ds)} 个（投影到 {end}），已落库 {len(hit)} 个，前 3 个：{', '.join(ds[:3]) or '—'}")
    print(f"报告: {out_dir / '样本日计划.md'}")
    return 0


def cmd_ui(args: argparse.Namespace) -> int:
    """生成单文件离线可视化看板 `out/ui/index.html`（只读本地产物，不联网）。"""
    from . import ui

    out_dir = Path(args.out)
    try:
        target, payload = ui.generate(
            out_dir=out_dir,
            date=args.date,
            ledger=Path(args.ledger) if args.ledger else None,
            alerts=Path(args.alerts) if args.alerts else None,
            plan=Path(args.plan) if args.plan else None,
            rules=Path(args.rules) if args.rules else None,
        )
    except ui.UIError as exc:
        print(f"[ui] 生成失败：{exc}", file=sys.stderr)
        return 2

    st = payload["stats"]
    led = payload.get("ledger")
    alerts = payload.get("alerts")
    research = payload.get("research")
    print(f"[ui] 已生成 {target}（基准日 {payload['date']}，{target.stat().st_size / 1024:.1f} KB）")
    print(
        f"[ui] 观察池 {len(payload['picked'])} 只（全市场 {st['input']} → 打分 {st['scored']} → 入选 {st['picked']}）"
        f" | 排除规则 {len(payload['exclusions'])} 条"
    )
    print(
        "[ui] 账本："
        + (f"已载入（{led['summary']['positions_count']} 只持仓 / {led['summary']['nav_days']} 期净值）" if led else "未建账（空状态）")
        + " | 公告风险："
        + (f"已载入（{alerts['n_hits']} 条命中 / 高危 {len(alerts['high_risk_codes'])}）" if alerts else "无结果（空状态）")
        + " | 研究计划："
        + ("已载入" if research else "无计划（空状态）")
    )
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    """本地自动刷新看板：后台定时抓取 → 重生成 ui → 只监听本机的 HTTP 服务。"""
    from . import serve as serve_mod

    return serve_mod.serve(
        out=Path(args.out),
        db=Path(args.db),
        ledger=Path(args.ledger),
        rules=Path(args.rules),
        host=args.host,
        port=args.port,
        intraday=args.intraday,
        retry=args.retry,
        open_browser=not args.no_open,
        auto_reload=not args.no_auto_reload,
    )


def cmd_notify(args: argparse.Namespace) -> int:
    """把一段文本（或文件内容）推送到 webhook；未配置 webhook 时只提示不报错。"""
    from . import notify as notify_mod

    text = args.text or ""
    if args.file:
        fp = Path(args.file)
        if not fp.exists():
            print(f"文件不存在：{fp}", file=sys.stderr)
            return 2
        text = fp.read_text(encoding="utf-8")
    if not text.strip():
        print("没有可发送的内容（用 --text 或 --file 提供）", file=sys.stderr)
        return 2
    rep = notify_mod.push(text, webhook=args.webhook, dry_run=args.dry_run, kind=args.kind)
    if rep.get("dry_run"):
        print(f"[notify][dry-run] 类型 {rep.get('kind')}，将发送 {rep.get('chars')} 字符（未发请求）")
        return 0
    if rep.get("skipped"):
        print(f"[notify] 跳过：{rep.get('reason')}")
        return 0
    if rep.get("ok"):
        print(f"[notify] 已推送 {rep.get('kind')}（{rep.get('chars')} 字符，HTTP {rep.get('status')}）")
        return 0
    print(f"[notify] 推送失败：{rep.get('error') or rep.get('response')}", file=sys.stderr)
    return 1


def cmd_calendar(args: argparse.Namespace) -> int:
    """交易日历：--refresh 刷新精确日历文件；打印今天判定与接下来 N 个交易日。"""
    from datetime import date as _date

    if args.refresh:
        try:
            info = trade_calendar.refresh_calendar()
        except Exception as exc:  # noqa: BLE001 - 网络/akshare 不可用时给出可读提示
            print(f"[calendar] 刷新失败：{exc}", file=sys.stderr)
            return 2
        print(
            f"[calendar] 已写入 {info['path']}：{info['count']} 个交易日 "
            f"（{info['first']} ~ {info['last']}，来源 {info['source']}）"
        )
    day = trade_calendar._as_date(args.date) if args.date else trade_calendar.now_cn().date()
    ok, src = trade_calendar.trade_day_info(day)
    print(f"[calendar] {day.isoformat()} 是否交易日：{ok}（依据={src}）")
    nxt = trade_calendar.next_trade_day(day, include_self=False)
    days: list[str] = []
    cur = nxt
    for _ in range(max(1, int(args.days))):
        days.append(cur.isoformat())
        cur = trade_calendar.next_trade_day(cur)
    print(f"[calendar] 接下来 {len(days)} 个交易日：" + "、".join(days))
    print(f"[calendar] 最近已收盘交易日：{trade_calendar.latest_closed_trade_day().isoformat()}")
    return 0


# ---------------------------------------------------------------------------
# 参数解析
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="lt-screener", description="中长期选股台：排雷 → 行业中性打分 → 趋势过滤 → 观察池")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    specs = (
        ("demo", cmd_demo, "用内置合成样本跑通全流程（不联网）"),
        ("run", cmd_run, "抓取全市场快照并出报告（腾讯行情 + 东财基本面）"),
        ("score", cmd_score, "读本地快照库离线复算"),
        ("watch", cmd_watch, "盘中盯观察池实时报价"),
        ("alerts", cmd_alerts, "抓观察池公告并做风险关键词排雷"),
    )
    for name, fn, help_txt in specs:
        sp = sub.add_parser(name, help=help_txt)
        sp.add_argument("--rules", default=str(DEFAULT_RULES), help="规则文件（默认 config/rules.json）")
        sp.add_argument("--out", default=str(DEFAULT_OUT), help="输出根目录（默认 out/）")
        sp.add_argument("--date", default=None, help="基准日 YYYY-MM-DD（demo 默认今天；score 默认库内最新）")
        sp.set_defaults(func=fn)
        if name in ("run", "score"):
            sp.add_argument("--db", default=str(DEFAULT_DB), help="快照库路径（默认 data/screener.db）")
        if name == "run":
            sp.add_argument("--no-trend", action="store_true", help="跳过 MA250 补齐（只跑粗排）")
            sp.add_argument("--workers", type=int, default=6, help="MA250 并发请求数（默认 6）")
            sp.add_argument("--verbose", action="store_true", help="打印抓取细节")
            sp.add_argument("--allow-low-coverage", action="store_true", help="覆盖率不达标也强制写库（默认拒绝写库、保留旧快照）")
            sp.add_argument("--deadline", type=float, default=600.0, help="行情抓取总时间预算秒（默认 600）")
            sp.add_argument("--trend-deadline", type=float, default=240.0, help="年线补齐阶段时间预算秒（默认 240）")
            sp.add_argument("--dry-run", action="store_true", help="预演：抓取+打分+出报告，但不写快照库（CI preview 用）")
            sp.add_argument("--notify", action="store_true", help="跑完后把摘要推到 webhook（需 LT_NOTIFY_WEBHOOK）")
        if name in ("watch", "alerts"):
            sp.add_argument("--codes", default=None, help="逗号分隔代码；缺省用最新观察池")
        if name == "watch":
            sp.add_argument("--save", action="store_true", help="把盯盘快照写入 out/watch/")
            sp.add_argument("--interval", type=float, default=0.0, help="刷新间隔秒（默认 0=只抓一次；如 30）")
            sp.add_argument("--count", type=int, default=0, help="刷新轮数（默认 0=配合 interval 一直刷到 Ctrl+C）")
        if name == "alerts":
            sp.add_argument("--days", type=int, default=7, help="回溯天数（默认 7）")
            sp.add_argument("--config", default=str(DEFAULT_PAPER_CFG), help="账本参数（风险分 τ/阈值默认取这里）")
            sp.add_argument("--ledger", default=str(DEFAULT_LEDGER), help="账本库（用来把持仓代码一并纳入公告覆盖）")
            sp.add_argument("--tau-days", type=float, default=None, help="风险分时间衰减常数（天，默认取配置）")
            sp.add_argument("--threshold", type=float, default=None, help="超阈值自动清仓的风险分门槛（默认取配置）")

    # 模拟账本：paper init / rebalance / report
    pp = sub.add_parser("paper", help="模拟账本：每周按观察池低频调仓的纸面交易")
    psub = pp.add_subparsers(dest="paper_cmd", required=True)

    pi = psub.add_parser("init", help="初始化模拟账户")
    pi.add_argument("--config", default=str(DEFAULT_PAPER_CFG), help="账本参数（默认 config/paper.json）")
    pi.add_argument("--ledger", default=str(DEFAULT_LEDGER), help="账本库路径（默认 data/paper.db）")
    pi.add_argument("--capital", type=float, default=None, help="初始本金（默认取配置）")
    pi.add_argument("--date", default=None, help="建仓日 YYYY-MM-DD（默认今天）")
    pi.add_argument("--reset", action="store_true", help="清空既有账本后重建")
    pi.set_defaults(func=cmd_paper_init)

    pr = psub.add_parser("rebalance", help="按某交易日快照调仓并出账本报告")
    pr.add_argument("--rules", default=str(DEFAULT_RULES), help="选股规则（默认 config/rules.json）")
    pr.add_argument("--config", default=str(DEFAULT_PAPER_CFG), help="账本参数（默认 config/paper.json）")
    pr.add_argument("--out", default=str(DEFAULT_OUT), help="输出根目录（默认 out/）")
    pr.add_argument("--date", default=None, help="调仓日 YYYY-MM-DD（默认快照库最新）")
    pr.add_argument("--db", default=str(DEFAULT_DB), help="选股快照库（默认 data/screener.db）")
    pr.add_argument("--ledger", default=str(DEFAULT_LEDGER), help="账本库路径（默认 data/paper.db）")
    pr.add_argument("--risk-codes", default=None, help="额外要清仓的代码，逗号分隔（如 alerts 命中的高危公告）")
    pr.add_argument("--no-bench", action="store_true", help="不抓指数基准收盘")
    pr.add_argument("--signal-date", default=None, help="信号日 YYYY-MM-DD（默认取库里早于调仓日的最近快照）")
    pr.add_argument("--no-adjust", action="store_true", help="跳过除权除息复权因子调整（离线/调试用）")
    pr.add_argument("--no-cluster", action="store_true", help="跳过相关性簇聚类（离线/调试用；不做同簇权重上限）")
    pr.add_argument("--alerts-json", default=None, help="公告风险 JSON（默认 out/alerts/alerts_latest.json；超阈值代码自动清仓）")
    pr.add_argument("--no-alerts", action="store_true", help="不读取 alerts JSON（关闭公告自动清仓）")
    pr.add_argument("--alerts-threshold", type=float, default=None, help="覆盖 alerts JSON 里的风险分阈值")
    pr.set_defaults(func=cmd_paper_rebalance)

    pd = psub.add_parser("report", help="只重出账本报告，不调仓")
    pd.add_argument("--config", default=str(DEFAULT_PAPER_CFG), help="账本参数（默认 config/paper.json）")
    pd.add_argument("--out", default=str(DEFAULT_OUT), help="输出根目录（默认 out/）")
    pd.add_argument("--ledger", default=str(DEFAULT_LEDGER), help="账本库路径（默认 data/paper.db）")
    pd.set_defaults(func=cmd_paper_report)

    pq = psub.add_parser("quality", help="成交质量小报告：滑点 / 隔夜跳空 / 费用，按日汇总（不调仓）")
    pq.add_argument("--out", default=str(DEFAULT_OUT), help="输出根目录（默认 out/）")
    pq.add_argument("--ledger", default=str(DEFAULT_LEDGER), help="账本库路径（默认 data/paper.db）")
    pq.set_defaults(func=cmd_paper_quality)

    pe = psub.add_parser("eval", help="评测账本：gate + 前向收益 + 结算语义 + bootstrap CI")
    pe.add_argument("--config", default=str(DEFAULT_PAPER_CFG), help="账本参数（默认 config/paper.json）")
    pe.add_argument("--ledger", default=str(DEFAULT_LEDGER), help="账本库路径（默认 data/paper.db）")
    pe.add_argument("--out", default=str(DEFAULT_OUT), help="输出根目录（默认 out/）")
    pe.add_argument("--days", type=int, default=180, help="抓 K 线回溯天数（默认 180）")
    pe.add_argument("--no-fetch", action="store_true", help="不抓 K 线（只评测库内可算的部分）")
    pe.add_argument("--min-rounds", type=int, default=None, help="已了结回合门槛（默认取 config eval.min_rounds）")
    pe.add_argument("--min-completed", type=int, default=None, help="走完窗口/已结算信号门槛")
    pe.add_argument("--benchmark", default=None, help="基准指数符号（默认 config 里的中证全指 sh000985）")
    pe.add_argument("--deadline", type=float, default=300.0, help="抓取时间预算秒（默认 300）")
    pe.set_defaults(func=cmd_paper_eval)

    # 前视审计 / 研究检验 / 通知
    pa = sub.add_parser("audit", help="前视检查 + 逐日对账（账本对账 + 快照 PIT）")
    pa.add_argument("--config", default=str(DEFAULT_PAPER_CFG), help="账本参数（费用口径用于重算）")
    pa.add_argument("--db", default=str(DEFAULT_DB), help="快照库（不存在则只审计账本）")
    pa.add_argument("--ledger", default=str(DEFAULT_LEDGER), help="账本库路径")
    pa.add_argument("--out", default=str(DEFAULT_OUT), help="输出根目录")
    pa.add_argument("--today", default=None, help="把哪天当作今天（默认系统日期）")
    pa.set_defaults(func=cmd_audit)

    pres = sub.add_parser("research", help="研究检验：rank IC / 随机基线 / 尾部超额 / DSR+PBO / 子区间 / 训练持有切分 / Kendall W / 相位")
    pres.add_argument("--rules", default=str(DEFAULT_RULES), help="选股规则（取维度与权重）")
    pres.add_argument("--db", default=str(DEFAULT_DB), help="快照库路径")
    pres.add_argument("--out", default=str(DEFAULT_OUT), help="输出根目录")
    pres.add_argument("--min-days", type=int, default=10, help="截面天数门槛（默认 10）")
    pres.add_argument("--min-names", type=int, default=10, help="单截面最少股票数（默认 10）")
    pres.add_argument("--min-years", type=int, default=3, help="Kendall W 最少期数（按年取最后一期，默认 3）")
    pres.add_argument("--horizons", default="20,60", help="rank IC 前向窗口，逗号分隔（默认 20,60）")
    pres.add_argument("--holding", type=int, default=20, help="相位敏感性用的持有窗口（默认 20）")
    pres.add_argument("--period", type=int, default=5, help="调仓相位周期（默认 5 个交易日）")
    pres.add_argument("--min-periods", type=int, default=4, help="每个相位最少完整周期（默认 4）")
    pres.add_argument("--top-n", type=int, default=30, help="组合取前几只（默认 30）")
    pres.add_argument("--samples", type=int, default=30, help="随机权重采样组数（默认 30）")
    pres.add_argument("--seed", type=int, default=42, help="随机种子（默认 42）")
    pres.add_argument("--alpha", type=float, default=0.05, help="显著性水平（Bonferroni 前，默认 0.05）")
    pres.add_argument("--benchmark", default="sh000985", help="基准指数（默认中证全指 sh000985）")
    pres.add_argument("--max-codes", type=int, default=600, help="抓 K 线的最大股票数（默认 600）")
    pres.add_argument("--days", type=int, default=400, help="K 线回溯天数（默认 400）")
    pres.add_argument("--deadline", type=float, default=420.0, help="抓取时间预算秒（默认 420）")
    pres.add_argument("--no-fetch", action="store_true", help="不抓 K 线（只看样本盘点与 gate）")
    pres.add_argument("--sample-plan", default=None, help="抽样计划 JSON（如 config/research_plan.json）；给出时 IC 只用各 horizon 的非重叠样本日")
    pres.add_argument("--panel", default=None, help="历史面板库路径（data/history_panel.sqlite）；给出时快照与前向超额全部离线读面板，不联网")
    pres.set_defaults(func=cmd_research)

    ppanel = sub.add_parser("panel", help="历史面板：CNEquity 湖 → data/history_panel.sqlite（研究专用，可选依赖）")
    ppanel_sub = ppanel.add_subparsers(dest="panel_cmd", required=True)
    ppanel_build = ppanel_sub.add_parser("build", help="构建/重建面板库（快照行 + 价格序列 + 基准）")
    ppanel_build.add_argument("--lake-root", required=True, help="CNEquity data_root（含 lake/data/main 的目录）")
    ppanel_build.add_argument("--out", default=str(ROOT / "data" / "history_panel.sqlite"), help="输出 sqlite 路径")
    ppanel_build.add_argument("--bench", default="000300.SH", help="基准指数（默认 000300.SH 沪深300）")
    ppanel_build.set_defaults(func=cmd_panel_build)

    psp = sub.add_parser("sample-plan", help="生成/解析事前截面日抽样计划（样本外验证用）")
    psp.add_argument("--plan", default=str(DEFAULT_PLAN), help="事前计划文件（默认 config/research_plan.json；不存在则生成）")
    psp.add_argument("--anchor", default=None, help="锚定日 YYYY-MM-DD（默认快照库最新日期；已有计划时忽略）")
    psp.add_argument("--grid", type=int, default=5, help="名义交易日/网格点（固定 5 = 每周最后一个交易日）")
    psp.add_argument("--horizons", default="20,60", help="前向窗口，逗号分隔（默认 20,60）")
    psp.add_argument("--seed", type=int, default=42, help="随机种子（决定相位偏移，默认 42）")
    psp.add_argument("--end", default=None, help="日程投影截止日 YYYY-MM-DD（默认锚定日 + --days 天）")
    psp.add_argument("--days", type=int, default=730, help="未给 --end 时的投影天数（默认 730）")
    psp.add_argument("--target", type=int, default=None, help="每个 horizon 的目标独立样本数（用于算还差几个）")
    psp.add_argument("--alpha", type=float, default=0.05, help="显著性水平（功效表用，默认 0.05）")
    psp.add_argument("--rules", default=str(DEFAULT_RULES), help="规则文件（只用来估 m=(维度数+1)×horizon 数）")
    psp.add_argument("--db", default=str(DEFAULT_DB), help="快照库（读已有日期算进度与默认锚定日）")
    psp.add_argument("--out", default=str(DEFAULT_OUT), help="输出根目录（默认 out/）")
    psp.add_argument("--rebuild", action="store_true", help="忽略既有计划，按参数重新生成并覆盖")
    psp.set_defaults(func=cmd_sample_plan)

    pu = sub.add_parser("ui", help="生成单文件离线可视化看板 out/ui/index.html（只读本地产物）")
    pu.add_argument("--out", default=str(DEFAULT_OUT), help="输出根目录（读 <日期>/result.json，写 ui/index.html）")
    pu.add_argument("--date", default=None, help="基准日 YYYY-MM-DD（默认取最新日期目录）")
    pu.add_argument("--ledger", default=str(DEFAULT_LEDGER), help="模拟账本库（默认 data/paper.db；不存在则显示空状态，传空串跳过）")
    pu.add_argument("--alerts", default=None, help="公告风险 JSON（默认 <out>/alerts/alerts_latest.json）")
    pu.add_argument("--plan", default=None, help="抽样计划 JSON（默认 <out>/research/样本日计划.json）")
    pu.add_argument("--rules", default=str(DEFAULT_RULES), help="规则文件（读维度标签与权重）")
    pu.set_defaults(func=cmd_ui)

    psv = sub.add_parser("serve", help="本地自动刷新看板：定时抓取→重生成 ui→本地 HTTP 服务（打开即最新）")
    psv.add_argument("--out", default=str(DEFAULT_OUT), help="输出根目录（默认 out/）")
    psv.add_argument("--db", default=str(DEFAULT_DB), help="快照库路径（默认 data/screener.db）")
    psv.add_argument("--ledger", default=str(DEFAULT_LEDGER), help="模拟账本库（默认 data/paper.db）")
    psv.add_argument("--rules", default=str(DEFAULT_RULES), help="规则文件（默认 config/rules.json）")
    psv.add_argument("--host", default="127.0.0.1", help="监听地址（默认仅本机 127.0.0.1）")
    psv.add_argument("--port", type=int, default=18765, help="端口（默认 18765）")
    psv.add_argument("--intraday", type=float, default=0.0, help="盘中预演刷新间隔秒（默认 0=关闭；如 900=每 15 分钟，只试算不落库）")
    psv.add_argument("--retry", type=float, default=600.0, help="收盘刷新失败后的重试冷却秒（默认 600）")
    psv.add_argument("--no-open", action="store_true", help="启动后不自动打开浏览器")
    psv.add_argument("--no-auto-reload", action="store_true", help="页面不自动重载（默认检测到新生成时自动刷新）")
    psv.set_defaults(func=cmd_serve)

    pn = sub.add_parser("notify", help="把文本/文件推到 webhook（LT_NOTIFY_WEBHOOK）")
    pn.add_argument("--text", default=None, help="要发送的文本")
    pn.add_argument("--file", default=None, help="要发送的文件（Markdown 等）")
    pn.add_argument("--webhook", default=None, help="webhook 地址（默认读环境变量 LT_NOTIFY_WEBHOOK）")
    pn.add_argument("--kind", default=None, help="覆盖平台识别：feishu/wecom/dingtalk/ntfy/generic")
    pn.add_argument("--dry-run", action="store_true", help="只打印将发送的摘要，不发请求")
    pn.set_defaults(func=cmd_notify)

    pc = sub.add_parser("calendar", help="交易日历：--refresh 从 akshare 刷新精确日历并落盘（修 2027+ 兜底盲区）")
    pc.add_argument("--refresh", action="store_true", help="拉全量交易日历并写 data/trade_calendar.json")
    pc.add_argument("--days", type=int, default=5, help="打印接下来 N 个交易日（默认 5）")
    pc.add_argument("--date", default=None, help="查看某天是否交易日（默认今天）")
    pc.set_defaults(func=cmd_calendar)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except RuleError as exc:
        print(f"规则错误: {exc}", file=sys.stderr)
        return 2
    except PaperError as exc:
        print(f"账本错误: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
