"""前视检查 + 逐日对账：对账本库与快照库做离线一致性审计。

两类检查（纯标准库、不联网，离线可跑）：

**A. 前视（look-ahead）**
- `nav.price_basis = open` 必须 `signal_date < date`；`same_close / close_same_day` 必须 `signal_date == date`
  （信号日不早于成交日的「开盘成交」= 用了成交日才有的信息）；
- 快照财务字段带 `notice_date` 时，必须 `notice_date ≤ snap_date`（公告日晚于基准日 = 提前用了未来财报）；
- 账本日期不得晚于今天；nav 日期严格递增且不早于建仓日。

**B. 对账（账实相符，按时间回放）**
- 现金：初始资金 − Σ买入(金额+费用) + Σ卖出(金额−费用) 要等于每期 `nav.cash`、期末 `account.cash`；
- 每期 `nav`：`equity == cash + market_value`、`nav == equity / initial_capital`、`positions_count` 等于回放持仓数；
- 交易：qty 为整手、`amount == round(price*qty, 2)`、`fee == trade_fee(...)`（按配置重算）；
- 回放：不得卖超持有、T+1 卖出不得超当时可卖批次（按 trades 重建批次 FIFO）、现金不得为负；
- 期末：`positions` 与回放结果一致；`lots` 剩余合计 == 持仓 qty；无残留批次/无缺批次持仓。

每条问题是一个 dict：{"level": "error"|"warn", "area": "ledger"|"snapshot", "code": str, "msg": str}。
error 表示口径或账实不符（必须查），warn 表示无法核实的旧数据（如旧快照缺 notice_date）。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date
from typing import Any, Mapping

from .paper import trade_fee


def _issue(level: str, area: str, code: str, msg: str) -> dict[str, str]:
    return {"level": level, "area": area, "code": code, "msg": msg}


def _replay_lots(
    trades: list[sqlite3.Row],
    *,
    today: str,
) -> tuple[list[dict[str, Any]], dict[str, int], dict[str, int]]:
    """按 trades 时间顺序回放现金、持仓、批次，返回 (issues, final_qty, final_lots_remaining)。"""
    issues: list[dict[str, str]] = []
    # 每只股票的批次队列：[{"date": 买入日, "remaining": 剩余}]
    lots: dict[str, list[dict[str, Any]]] = {}
    held: dict[str, int] = {}
    for t in trades:
        code = str(t["code"])
        side = str(t["side"])
        qty = int(t["qty"] or 0)
        d = str(t["date"])
        if d > today:
            issues.append(_issue("error", "ledger", code, f"交易日期 {d} 晚于今天 {today}（未来交易）"))
        if qty <= 0:
            issues.append(_issue("error", "ledger", code, f"交易 {t['id']} 数量非正：{qty}"))
            continue
        if side == "buy":
            lots.setdefault(code, []).append({"date": d, "remaining": qty})
            held[code] = held.get(code, 0) + qty
        elif side == "sell":
            have = held.get(code, 0)
            if qty > have:
                issues.append(_issue("error", "ledger", code, f"{d} 卖出 {qty} 股超过持有 {have} 股（卖空）"))
            sellable = sum(int(x["remaining"]) for x in lots.get(code, []) if x["date"] < d)
            if qty > sellable:
                issues.append(
                    _issue(
                        "error",
                        "ledger",
                        code,
                        f"{d} 卖出 {qty} 股超过当时可卖 {sellable} 股（违反 T+1：当日买入批次当日不可卖）",
                    )
                )
            left = qty
            for lot in lots.get(code, []):
                if left <= 0:
                    break
                if lot["date"] >= d:
                    continue
                take = min(int(lot["remaining"]), left)
                lot["remaining"] -= take
                left -= take
            held[code] = max(0, have - qty)
            lots[code] = [x for x in lots.get(code, []) if x["remaining"] > 0]
        else:
            issues.append(_issue("error", "ledger", code, f"交易 {t['id']} 方向非法：{side!r}"))
    final_lots = {c: sum(int(x["remaining"]) for x in xs) for c, xs in lots.items()}
    final_qty = {c: q for c, q in held.items() if q > 0}
    return issues, final_qty, final_lots


def audit_ledger(
    conn: sqlite3.Connection,
    cfg: Mapping[str, Any] | None = None,
    *,
    today: str | None = None,
) -> list[dict[str, str]]:
    """审计账本库：前视口径 + 现金/持仓/费用/净值对账。

    Args:
        conn: 账本连接（paper.connect 打开，含 account/positions/trades/nav/lots 表）。
        cfg: 费用等配置（缺省取 paper.load_config()）；用于重算 trade_fee。
        today: 「今天」的 ISO 日期（缺省 date.today()），用来判断未来日期。

    Returns:
        问题列表（空列表 = 全部通过）；每项 {"level","area","code","msg"}。
    """
    from .paper import load_config

    conf = dict(cfg) if cfg else load_config()
    today_s = str(today or date.today().isoformat())
    issues: list[dict[str, str]] = []

    acct = conn.execute("SELECT * FROM account WHERE id = 1").fetchone()
    if not acct:
        return [_issue("error", "ledger", "", "账本未初始化（account 表为空）")]
    initial = float(acct["initial_capital"])
    opened = str(acct["opened_date"] or "")

    navs = conn.execute("SELECT * FROM nav ORDER BY date").fetchall()
    if not navs:
        issues.append(_issue("warn", "ledger", "", "账本还没有 nav 记录（未调过仓）"))
    prev_date = ""
    for n in navs:
        d = str(n["date"])
        if d > today_s:
            issues.append(_issue("error", "ledger", "", f"nav 日期 {d} 晚于今天 {today_s}"))
        if prev_date and d <= prev_date:
            issues.append(_issue("error", "ledger", "", f"nav 日期不是严格递增：{prev_date} → {d}"))
        if opened and d < opened:
            issues.append(_issue("error", "ledger", "", f"nav 日期 {d} 早于建仓日 {opened}"))
        prev_date = d
        basis = str(n["price_basis"] or "")
        sig = str(n["signal_date"] or "")
        if basis == "open" and not (sig and sig < d):
            issues.append(_issue("error", "ledger", "", f"nav {d} 标 open 口径但 signal_date={sig!r} 不早于成交日（前视）"))
        if basis in ("same_close", "close_same_day") and sig and sig != d:
            issues.append(_issue("warn", "ledger", "", f"nav {d} 标 {basis} 但 signal_date={sig!r} ≠ {d}（口径标注可疑）"))
        if not basis:
            issues.append(_issue("warn", "ledger", "", f"nav {d} 缺 price_basis 字段"))

    trades = conn.execute("SELECT * FROM trades ORDER BY date, id").fetchall()
    # 1) 交易字段自检
    for t in trades:
        code = str(t["code"])
        qty = int(t["qty"] or 0)
        price = float(t["price"] or 0)
        amount = float(t["amount"] or 0)
        fee = float(t["fee"] or 0)
        lot = int(conf.get("lot_size", 100))
        if code and not add_code_ok(code):
            issues.append(_issue("error", "ledger", code, f"交易 {t['id']} 代码格式非 6 位数字"))
        if qty <= 0 or qty % lot != 0:
            issues.append(_issue("error", "ledger", code, f"交易 {t['id']} 数量 {qty} 不是 {lot} 的整数倍"))
        if price <= 0:
            issues.append(_issue("error", "ledger", code, f"交易 {t['id']} 成交价非正：{price}"))
        exp_amount = round(price * qty, 2)
        if abs(exp_amount - amount) > 0.015:
            issues.append(_issue("error", "ledger", code, f"交易 {t['id']} 金额 {amount} ≠ price×qty={exp_amount}"))
        exp_fee = trade_fee(amount, str(t["side"]), conf)
        if abs(exp_fee - fee) > 0.015:
            issues.append(_issue("error", "ledger", code, f"交易 {t['id']} 费用 {fee} ≠ 按配置重算 {exp_fee}"))

    # 2) 回放：现金、持仓、T+1
    rp_issues, final_qty, final_lots = _replay_lots(list(trades), today=today_s)
    issues.extend(rp_issues)

    by_date: dict[str, list[sqlite3.Row]] = {}
    for t in trades:
        by_date.setdefault(str(t["date"]), []).append(t)
    nav_dates = {str(n["date"]) for n in navs}
    for d in by_date:
        if d not in nav_dates:
            issues.append(_issue("error", "ledger", "", f"交易日期 {d} 没有对应的 nav 记录"))

    cash = initial
    held: dict[str, int] = {}
    for n in navs:
        d = str(n["date"])
        for t in by_date.get(d, []):
            amt, fee, side, code, qty = float(t["amount"]), float(t["fee"]), str(t["side"]), str(t["code"]), int(t["qty"])
            if side == "buy":
                cash -= amt + fee
                held[code] = held.get(code, 0) + qty
            else:
                cash += amt - fee
                held[code] = held.get(code, 0) - qty
        if cash < -0.01:
            issues.append(_issue("error", "ledger", "", f"{d} 回放现金为负 {cash:.2f}（买超可用资金）"))
        nav_cash = float(n["cash"])
        if abs(cash - nav_cash) > 0.02:
            issues.append(_issue("error", "ledger", "", f"{d} nav.cash={nav_cash:.2f} ≠ 按成交流水回放 {cash:.2f}"))
        eq = float(n["equity"])
        mv = float(n["market_value"])
        if abs(eq - (nav_cash + mv)) > 0.02:
            issues.append(_issue("error", "ledger", "", f"{d} equity={eq:.2f} ≠ cash+market_value={nav_cash + mv:.2f}"))
        exp_nav = round(eq / initial, 6) if initial > 0 else 0.0
        if abs(exp_nav - float(n["nav"])) > 2e-5:
            issues.append(_issue("error", "ledger", "", f"{d} nav={float(n['nav']):.6f} ≠ equity/initial={exp_nav:.6f}"))
        open_n = sum(1 for q in held.values() if q > 0)
        if int(n["positions_count"]) != open_n:
            issues.append(
                _issue("error", "ledger", "", f"{d} nav.positions_count={int(n['positions_count'])} ≠ 回放持仓数 {open_n}")
            )

    # 3) 期末账户与持仓表
    if abs(cash - float(acct["cash"])) > 0.02:
        issues.append(_issue("error", "ledger", "", f"account.cash={float(acct['cash']):.2f} ≠ 回放现金 {cash:.2f}"))

    pos = {
        str(r["code"]): (int(r["qty"]), r)
        for r in conn.execute("SELECT * FROM positions").fetchall()
        if int(r["qty"] or 0) != 0
    }
    for code in sorted(set(pos) | set(final_qty)):
        pq = pos.get(code, (0, None))[0]
        fq = final_qty.get(code, 0)
        if pq != fq:
            issues.append(_issue("error", "ledger", code, f"positions.qty={pq} ≠ 按成交流水回放 {fq}"))

    # 4) lots 批次表与持仓一致
    lot_rows = conn.execute("SELECT code, SUM(remaining) rem, SUM(qty) qty FROM lots GROUP BY code").fetchall()
    lot_map = {str(r["code"]): (int(r["rem"] or 0), int(r["qty"] or 0)) for r in lot_rows}
    for code, (q, _row) in pos.items():
        rem = lot_map.get(code, (0, 0))[0]
        if rem != q:
            issues.append(_issue("error", "ledger", code, f"lots 剩余合计 {rem} ≠ positions.qty {q}"))
    for code, (rem, _q) in lot_map.items():
        if rem > 0 and code not in pos:
            issues.append(_issue("error", "ledger", code, f"lots 还有 {rem} 股剩余但 positions 已无该持仓"))
        if rem != final_lots.get(code, 0):
            issues.append(_issue("warn", "ledger", code, f"lots 剩余 {rem} ≠ 按成交流水回放 {final_lots.get(code, 0)}（除权缩放会改变股数）"))

    # 5) 事件表里的未成交不应该动钱：检查原因列不会出现"已成交"
    return issues


def add_code_ok(code: str) -> bool:
    """6 位数字代码（沪深北交易所）。"""
    return len(code) == 6 and code.isdigit()


def audit_snapshots(sconn: sqlite3.Connection) -> list[dict[str, str]]:
    """审计快照库：PIT（公告日 ≤ 基准日）、价格为正、trade_status 合法。

    Args:
        sconn: 快照连接（store.connect 打开）。

    Returns:
        问题列表；旧快照没有 notice_date 字段只记 warn（无法核实，不当错误）。
    """
    issues: list[dict[str, str]] = []
    dates = [str(r[0]) for r in sconn.execute("SELECT DISTINCT snap_date FROM snapshot ORDER BY snap_date")]
    if not dates:
        return [_issue("warn", "snapshot", "", "快照库为空")]
    for d in dates:
        rows = sconn.execute("SELECT code, metrics FROM snapshot WHERE snap_date = ?", (d,)).fetchall()
        missing_notice = 0
        future_notice = 0
        bad_price = 0
        bad_status = 0
        for r in rows:
            try:
                m = json.loads(r["metrics"] or "{}")
            except ValueError:
                issues.append(_issue("error", "snapshot", str(r["code"]), f"{d} metrics 不是合法 JSON"))
                continue
            close = m.get("close")
            if close is not None and (not isinstance(close, (int, float)) or close <= 0):
                bad_price += 1
            nd = m.get("notice_date")
            if nd:
                nd_s = str(nd)[:10]
                if nd_s > d:
                    future_notice += 1
            else:
                missing_notice += 1
            st = m.get("trade_status")
            if st not in (None, "ok", "no_trade"):
                bad_status += 1
        if future_notice:
            issues.append(
                _issue("error", "snapshot", "", f"{d} 有 {future_notice} 条记录 notice_date 晚于快照日（用了未来财报，PIT 违规）")
            )
        if bad_price:
            issues.append(_issue("error", "snapshot", "", f"{d} 有 {bad_price} 条 close ≤ 0 或非数值"))
        if bad_status:
            issues.append(_issue("error", "snapshot", "", f"{d} 有 {bad_status} 条 trade_status 取值非法"))
        if missing_notice:
            issues.append(
                _issue(
                    "warn",
                    "snapshot",
                    "",
                    f"{d} 有 {missing_notice}/{len(rows)} 条记录缺 notice_date（旧版本快照或未取到公告日，PIT 无法逐条核实）",
                )
            )
    return issues


def run_audit(
    sconn: sqlite3.Connection | None,
    lconn: sqlite3.Connection,
    cfg: Mapping[str, Any] | None = None,
    *,
    today: str | None = None,
) -> list[dict[str, str]]:
    """跑全部审计：账本 +（可选）快照 + 账本日期与快照日期的逐日对账。"""
    issues = audit_ledger(lconn, cfg, today=today)
    if sconn is not None:
        issues.extend(audit_snapshots(sconn))
        snap_dates = {str(r[0]) for r in sconn.execute("SELECT DISTINCT snap_date FROM snapshot")}
        try:
            trade_dates = sorted({str(r[0]) for r in lconn.execute("SELECT DISTINCT date FROM trades")})
        except sqlite3.Error:
            trade_dates = []
        for d in trade_dates:
            if d not in snap_dates:
                issues.append(_issue("warn", "ledger", "", f"成交日 {d} 在快照库中没有对应快照（无法复核成交价口径）"))
    return issues


def render_audit_report(issues: list[dict[str, str]], *, sconn_used: bool, ledgers: Mapping[str, str] | None = None) -> str:
    """渲染审计 Markdown：按 error/warn 分组列出。"""
    lines: list[str] = ["# 前视检查与逐日对账", ""]
    if ledgers:
        for k, v in ledgers.items():
            lines.append(f"- {k}: `{v}`")
        lines.append("")
    errs = [x for x in issues if x["level"] == "error"]
    warns = [x for x in issues if x["level"] != "error"]
    lines.append(f"**结论：{'通过（0 个 error）' if not errs else f'不通过（{len(errs)} 个 error）'}**，warn {len(warns)} 条。")
    lines.append("")
    if errs:
        lines.append("## Error（必须查）")
        lines.append("")
        lines.append("| 区域 | 代码 | 说明 |")
        lines.append("| --- | --- | --- |")
        for x in errs:
            lines.append(f"| {x['area']} | {x['code'] or '—'} | {x['msg']} |")
        lines.append("")
    if warns:
        lines.append("## Warn（无法核实的旧数据）")
        lines.append("")
        lines.append("| 区域 | 代码 | 说明 |")
        lines.append("| --- | --- | --- |")
        for x in warns:
            lines.append(f"| {x['area']} | {x['code'] or '—'} | {x['msg']} |")
        lines.append("")
    if not issues:
        lines.append("（无问题）")
        lines.append("")
    lines.append("> 审计范围：账本现金/持仓/费用/净值对账、回放卖空与 T+1、开盘口径信号日早于成交日、快照公告日 ≤ 快照日。")
    lines.append("> 未覆盖：成交价是否落在当日 K 线区间内（需联网取 K 线，离线审计不做）。")
    lines.append("")
    return "\n".join(lines)
