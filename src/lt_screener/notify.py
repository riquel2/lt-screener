"""通知推送：把周报/账本/排雷结论推到飞书、企业微信、钉钉或通用 webhook。

配置只用环境变量（不落库、不进代码）：`LT_NOTIFY_WEBHOOK=<webhook url>`。
没配 webhook 或传 --dry-run 时只打印将发送的内容长度与类型，不发请求。
"""

from __future__ import annotations

import json
import os
import urllib.request
from typing import Any

WEBHOOK_ENV = "LT_NOTIFY_WEBHOOK"
MAX_CHARS = 3800  # 飞书/企微文本卡片都有上限（20KB 左右），留足余量截断


def detect_kind(url: str) -> str:
    """按 URL 认出目标平台；认不出按通用 JSON {"text": ...} 发。"""
    u = (url or "").lower()
    if "open.feishu.cn" in u or "larksuite.com" in u:
        return "feishu"
    if "qyapi.weixin.qq.com" in u:
        return "wecom"
    if "oapi.dingtalk.com" in u:
        return "dingtalk"
    if "ntfy.sh" in u or "ntfy." in u:
        return "ntfy"
    return "generic"


def truncate(text: str, limit: int = MAX_CHARS) -> str:
    """超长文本截断并标明省略了多少字符。"""
    t = str(text)
    if len(t) <= limit:
        return t
    tail = f"\n…（已截断，共 {len(t)} 字符）"
    return t[: max(0, limit - len(tail))] + tail


def build_payload(text: str, kind: str = "generic") -> dict[str, Any]:
    """按平台组装请求体。"""
    t = truncate(text)
    if kind == "feishu":
        return {"msg_type": "text", "content": {"text": t}}
    if kind in ("wecom", "dingtalk"):
        return {"msgtype": "text", "text": {"content": t}}
    return {"text": t}


def _response_ok(body: str) -> tuple[bool, str]:
    """平台常以 HTTP 200 + 业务码报错：解析 body 里的 code/errcode。"""
    try:
        j = json.loads(body)
    except ValueError:
        return True, body[:120]
    if not isinstance(j, dict):
        return True, body[:120]
    for key in ("errcode", "code", "StatusCode"):
        if key in j and isinstance(j[key], (int, float)) and int(j[key]) != 0:
            return False, f"{key}={j[key]} {j.get('errmsg') or j.get('msg') or ''}"[:160]
    return True, body[:120]


def push(
    text: str,
    webhook: str | None = None,
    *,
    dry_run: bool = False,
    kind: str | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """把一段文本推到 webhook。

    Args:
        text: 要发送的文本（超长自动截断到 MAX_CHARS）。
        webhook: webhook 地址；缺省读环境变量 LT_NOTIFY_WEBHOOK。
        dry_run: True 时不发请求，只返回将要发送的摘要（CI 预演用）。
        kind: 覆盖自动识别（feishu/wecom/dingtalk/generic）。
        timeout: HTTP 超时秒数。

    Returns:
        {"ok": bool, "kind": str, "skipped"?: bool, "dry_run"?: bool, "chars": int,
         "status"?: int, "response"?: str, "error"?: str}
        未配置 webhook 且非 dry_run 时返回 {"ok": False, "skipped": True, "reason": ...}。
    """
    url = (webhook or os.environ.get(WEBHOOK_ENV) or "").strip()
    k = kind or (detect_kind(url) if url else "generic")
    t = truncate(text)
    payload = build_payload(t, k)
    chars = len(t)
    if dry_run:
        return {"ok": True, "kind": k, "dry_run": True, "chars": chars}
    if not url:
        return {"ok": False, "kind": k, "skipped": True, "reason": f"未配置 {WEBHOOK_ENV}", "chars": chars}
    # ntfy.sh 用纯文本 body + X-Title 头，而非 JSON（否则会显示成 {"text": ...} 字面量）
    # 注意：HTTP header 值 urllib 按 latin-1 编码，标题须用 ASCII，避免中文报编码错
    if k == "ntfy":
        req = urllib.request.Request(
            url,
            data=t.encode("utf-8"),
            headers={"Content-Type": "text/plain; charset=utf-8", "X-Title": "lt-screener alert"},
            method="POST",
        )
    else:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode("utf-8", "ignore")
            status = int(getattr(r, "status", 200))
    except Exception as exc:  # noqa: BLE001 - 通知失败不应让主流程崩
        return {"ok": False, "kind": k, "error": str(exc)[:200], "chars": chars}
    ok, detail = _response_ok(body)
    return {
        "ok": ok and 200 <= status < 300,
        "kind": k,
        "status": status,
        "response": detail,
        "chars": chars,
    }


def summarize_run(result: dict[str, Any], meta: dict[str, Any], top_n: int = 5) -> str:
    """把一次 run 的 screen 结果压成一段适合推送到 IM 的短文本。"""
    as_of = result.get("as_of")
    stats = result.get("stats") or {}
    lines = [
        f"【观察池周报 {as_of}】样本 {stats.get('input', 0)} · 剔除 {stats.get('rejected', 0)} · 入选 {stats.get('picked', 0)}",
    ]
    for i, r in enumerate((result.get("picked") or [])[:top_n], 1):
        lines.append(f"{i}. {r.get('code')} {r.get('name')}（{r.get('industry') or '—'}）综合 {r.get('score')}")
    if meta.get("source"):
        lines.append(f"数据源：{meta.get('source')}")
    if meta.get("notes"):
        lines.append(str(meta.get("notes")))
    return "\n".join(lines)
