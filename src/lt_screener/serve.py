"""本地自动刷新看板：定时抓取 → 重生成 `out/ui/index.html` → 仅本机可访问的 HTTP 页面。

为什么需要它：`out/ui/index.html` 是静态快照，浏览器打开时不会自己抓行情、也不会重算。
`serve` 在后台线程按交易日历决定何时刷新，HTTP 服务只监听 127.0.0.1：

- **收盘刷新**：交易日 15:00 之后、且当天还没落库快照 → `run`（正式落库）→ `alerts` → `ui`；
- **盘中预演**（`--intraday` > 0 才启用）：交易时段 09:30–11:30 / 13:00–15:00 内，
  距上次尝试超过间隔 → `run --dry-run`（不写快照库，页面标注「盘中预演」）→ `ui`；
- 其余时间不动；收盘刷新失败后 `--retry` 秒冷却内不重试。

页面每次访问读磁盘上最新的 `out/ui/index.html`，所以「打开即最新」；页面里注入的一小段脚本
轮询 `/api/status`，发现看板被重新生成时自动重载（`--no-auto-reload` 可关闭，仅运行时注入，不改磁盘文件）。
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import threading
import webbrowser
from dataclasses import dataclass, field
from datetime import datetime, time as dtime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Sequence
from urllib.parse import urlparse

from . import trade_calendar as cal

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18765
TICK_SECONDS = 15.0
AUTO_RELOAD_MARK = "lt-serve-autoreload"

# 连续竞价时段（北京时间）：09:30–11:30、13:00–15:00；收盘之后走「收盘刷新」
SESSION_WINDOWS: tuple[tuple[dtime, dtime], ...] = (
    (dtime(9, 30), dtime(11, 30)),
    (dtime(13, 0), dtime(15, 0)),
)

Runner = Callable[[Sequence[str]], tuple[int, str]]
Clock = Callable[[], datetime]

_DATE_RE = re.compile(r'"date":"([^"]*)"')
_BUILT_RE = re.compile(r'"built_at":"([^"]*)"')

_MISSING_PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8" /><title>看板尚未生成</title></head>
<body style="font-family:sans-serif;padding:40px;line-height:1.7">
<h2>还没有可展示的看板</h2>
<p>请先在项目根目录执行 <code>python -m lt_screener run</code>（抓取并出报告）或 <code>demo</code> 试跑，再刷新本页。</p>
</body></html>
"""

_AUTO_RELOAD = """
<script>
/* lt-serve-autoreload: 轮询 /api/status，发现看板被重新生成时自动重载（仅 serve 运行时注入，不改磁盘文件） */
(function(){
  function stamp(){
    try{
      var el=document.getElementById('data');
      var d=JSON.parse(el.textContent);
      return (d.date||'')+'|'+(d.built_at||'');
    }catch(e){ return ''; }
  }
  var mine=stamp();
  if(!mine) return;
  setInterval(function(){
    fetch('/api/status',{cache:'no-store'}).then(function(r){return r.ok?r.json():null;}).then(function(s){
      if(s && s.built && s.built!==mine){ location.reload(); }
    }).catch(function(){});
  }, 20000);
})();
</script>
"""


def in_session(t: dtime) -> bool:
    """北京时间 t 是否在连续竞价时段内（不含午休）。"""
    return any(start <= t < end for start, end in SESSION_WINDOWS)


@dataclass
class ServeState:
    """刷新线程与 HTTP 处理线程共享的运行状态（读写都在 lock 内）。"""

    close_done_date: str | None = None  # 已完成收盘刷新的交易日（YYYY-MM-DD）
    last_close_try_ts: float | None = None  # 上次收盘刷新尝试的 epoch 秒（失败冷却用）
    last_intraday_try_ts: float | None = None  # 上次盘中预演尝试的 epoch 秒
    last_intraday_done: str | None = None  # 最近一次盘中预演成功时间
    running: bool = False
    mode: str | None = None
    last_action_at: str | None = None
    last_ok: bool | None = None
    last_error: str | None = None
    steps: list[dict[str, Any]] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)


def decide_action(
    now: datetime,
    *,
    state: ServeState,
    intraday_interval: float = 0.0,
    retry_interval: float = 600.0,
) -> str | None:
    """按当前北京时间决定要做的动作。

    Args:
        now: 当前时间（naive datetime 视为北京时间）。
        state: 运行状态（读 close_done_date / 上次尝试时间戳）。
        intraday_interval: 盘中预演最小间隔秒；<= 0 关闭盘中预演。
        retry_interval: 收盘刷新失败后的冷却秒。

    Returns:
        "close"：交易日 15:00 后、今天还没完成收盘刷新、且不在失败冷却内；
        "intraday"：交易时段内、开启盘中预演、且距上次尝试已超过间隔；
        None：本轮无需动作（非交易日 / 盘前 / 午休 / 已完成 / 冷却中）。
    """
    cur = cal.now_cn(now)
    day = cur.date()
    today = day.isoformat()
    if not cal.is_trade_day(day):
        return None
    ts = cur.timestamp()
    if cur.time() >= cal.MARKET_CLOSE:
        if state.close_done_date == today:
            return None
        if state.last_close_try_ts is not None and ts - state.last_close_try_ts < retry_interval:
            return None
        return "close"
    if intraday_interval > 0 and in_session(cur.time()):
        if state.last_intraday_try_ts is not None and ts - state.last_intraday_try_ts < intraday_interval:
            return None
        return "intraday"
    return None


@dataclass(frozen=True)
class RefreshConfig:
    """刷新时传给各子命令的路径（与 CLI 默认值一致，测试里可指向临时目录）。"""

    out: Path
    db: Path
    ledger: Path
    rules: Path

    def close_steps(self) -> list[tuple[str, list[str]]]:
        """收盘刷新：run 正式落库 → alerts → ui。"""
        return [
            ("run", ["run", "--out", str(self.out), "--db", str(self.db), "--rules", str(self.rules)]),
            (
                "alerts",
                ["alerts", "--out", str(self.out), "--rules", str(self.rules), "--ledger", str(self.ledger)],
            ),
            ("ui", ["ui", "--out", str(self.out), "--ledger", str(self.ledger), "--rules", str(self.rules)]),
        ]

    def intraday_steps(self) -> list[tuple[str, list[str]]]:
        """盘中预演：run --dry-run（不写快照库）→ ui。"""
        return [
            (
                "run",
                [
                    "run",
                    "--dry-run",
                    "--out",
                    str(self.out),
                    "--db",
                    str(self.db),
                    "--rules",
                    str(self.rules),
                ],
            ),
            ("ui", ["ui", "--out", str(self.out), "--ledger", str(self.ledger), "--rules", str(self.rules)]),
        ]


def _tail(text: str, limit: int = 400) -> str:
    """取输出末尾若干字符（错误提示用；超长时保留最后 limit 个字符）。"""
    s = (text or "").strip()
    return s if len(s) <= limit else "…" + s[-limit:]


def run_cli(argv: Sequence[str], *, cwd: Path | None = None) -> tuple[int, str]:
    """以子进程跑 `python -m lt_screener <argv>`（隔离输出/异常；PYTHONPATH 自动指向 src）。

    Args:
        argv: 传给 CLI 的参数（不含解释器与模块名），如 ["run", "--dry-run"]。
        cwd: 子进程工作目录（默认项目根目录）。

    Returns:
        (returncode, 合并后的 stdout+stderr 文本)。启动失败返回 (1, 错误说明)。
    """
    env = dict(os.environ)
    src = str(Path(__file__).resolve().parents[1])
    old = env.get("PYTHONPATH")
    env["PYTHONPATH"] = src if not old else src + os.pathsep + old
    env.setdefault("PYTHONIOENCODING", "utf-8")
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "lt_screener", *[str(a) for a in argv]],
            cwd=str(cwd or ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, subprocess.SubprocessError) as exc:  # noqa: BLE001 - 子进程起不来也要给出可读原因
        return 1, f"子进程启动失败：{exc}"
    return proc.returncode, ((proc.stdout or "") + (proc.stderr or "")).strip()


def close_done(db: Path, today: str) -> bool:
    """快照库里是否已有 today 的正式快照（有则启动时不再重复收盘刷新）。"""
    from .store import connect, latest_date

    if not Path(db).exists():
        return False
    conn = None
    try:
        conn = connect(db)
        return latest_date(conn) == today
    except Exception:  # noqa: BLE001 - 库损坏/不可读时按未完成处理，让刷新流程自己报错
        return False
    finally:
        if conn is not None:
            conn.close()


class Refresher(threading.Thread):
    """后台刷新线程：每 tick 秒判断一次，需要就同步跑一遍 CLI 步骤。"""

    def __init__(
        self,
        cfg: RefreshConfig,
        *,
        state: ServeState | None = None,
        intraday_interval: float = 0.0,
        retry_interval: float = 600.0,
        tick: float = TICK_SECONDS,
        runner: Runner = run_cli,
        clock: Clock | None = None,
        log: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(daemon=True, name="lt-serve-refresher")
        self.cfg = cfg
        self.state = state if state is not None else ServeState()
        self.intraday_interval = float(intraday_interval)
        self.retry_interval = float(retry_interval)
        self.tick = float(tick)
        self._runner = runner
        self._clock: Clock = clock or (lambda: datetime.now(cal.CN_TZ))
        self._log = log or (lambda msg: print(msg, flush=True))
        self._stop = threading.Event()

    def tick_once(self) -> str | None:
        """跑一次调度检查并同步执行需要做的动作；返回执行的动作（None 表示无事可做）。"""
        now = self._clock()
        with self.state.lock:
            if self.state.running:
                return None
            action = decide_action(
                now,
                state=self.state,
                intraday_interval=self.intraday_interval,
                retry_interval=self.retry_interval,
            )
            if action is None:
                return None
            self.state.running = True
            self.state.mode = action
            ts = cal.now_cn(now).timestamp()
            if action == "close":
                self.state.last_close_try_ts = ts
            else:
                self.state.last_intraday_try_ts = ts

        label = "收盘刷新" if action == "close" else "盘中预演刷新"
        plan = self.cfg.close_steps() if action == "close" else self.cfg.intraday_steps()
        self._log(f"[serve] {label}开始：{' → '.join(name for name, _ in plan)}")
        ok = False
        err: str | None = None
        steps: list[dict[str, Any]] = []
        try:
            for name, argv in plan:
                rc, out = self._runner(argv)
                steps.append({"name": name, "rc": int(rc), "tail": _tail(out)})
                if rc != 0:
                    err = f"{name} 失败(rc={rc})：{_tail(out, 300)}"
                    break
            ok = err is None
        except Exception as exc:  # noqa: BLE001 - 线程不能因为一次失败退出
            err = f"{type(exc).__name__}: {exc}"
        finally:
            done = cal.now_cn(self._clock())
            with self.state.lock:
                self.state.running = False
                self.state.last_action_at = done.strftime("%Y-%m-%d %H:%M:%S")
                self.state.last_ok = ok
                self.state.last_error = err
                self.state.steps = steps
                if ok and action == "close":
                    self.state.close_done_date = cal.now_cn(now).date().isoformat()
                elif ok:
                    self.state.last_intraday_done = done.strftime("%Y-%m-%d %H:%M:%S")
            if ok:
                self._log(f"[serve] {label}完成（{done.strftime('%H:%M:%S')}），刷新页面即可看到最新")
            else:
                self._log(f"[serve] {label}失败：{err}（{self.retry_interval:.0f}s 后重试）" if action == "close" else f"[serve] {label}失败：{err}")
        return action

    def run(self) -> None:  # noqa: D102 - Thread 接口
        while not self._stop.is_set():
            try:
                self.tick_once()
            except Exception as exc:  # noqa: BLE001 - 调度层兜底，避免线程静默死亡
                self._log(f"[serve] 调度异常（已忽略，下轮继续）：{exc}")
            self._stop.wait(self.tick)

    def stop(self) -> None:
        """请求线程退出（不打断正在执行的子进程）。"""
        self._stop.set()


def _read_stamp(page: Path) -> dict[str, Any]:
    """从已生成的看板 HTML 里读出 date / built_at（供 /api/status 与自动重载比对）。"""
    try:
        text = page.read_text(encoding="utf-8")
        mtime = page.stat().st_mtime
    except OSError:
        return {"date": "", "built_at": "", "stamp": "", "mtime": 0.0}
    head = ""
    idx = text.find('id="data">')
    if idx >= 0:
        # payload 的键顺序固定为 schema / date / built_at，只需看开头这一小段
        head = text[idx : idx + 400]
    dm = _DATE_RE.search(head)
    bm = _BUILT_RE.search(head)
    day = dm.group(1) if dm else ""
    built = bm.group(1) if bm else ""
    return {"date": day, "built_at": built, "stamp": f"{day}|{built}" if built else "", "mtime": mtime}


def inject_autoreload(page: str) -> str:
    """把自动重载脚本插到 `</body>` 前（找不到就追加末尾）；已有标记则原样返回（幂等）。"""
    if AUTO_RELOAD_MARK in page:
        return page
    idx = page.lower().rfind("</body>")
    if idx < 0:
        return page + _AUTO_RELOAD
    return page[:idx] + _AUTO_RELOAD + page[idx:]


class ServeContext:
    """HTTP 处理读的只读上下文：页面文件、共享状态、自动重载开关。"""

    def __init__(
        self,
        *,
        page: Path,
        state: ServeState,
        auto_reload: bool = True,
        intraday_interval: float = 0.0,
    ) -> None:
        self.page = Path(page)
        self.state = state
        self.auto_reload = bool(auto_reload)
        self.intraday_interval = float(intraday_interval)

    def page_bytes(self) -> bytes | None:
        """返回要发送的 HTML 字节；页面不存在返回 None（调用方回 503）。"""
        try:
            text = self.page.read_text(encoding="utf-8")
        except OSError:
            return None
        if self.auto_reload:
            text = inject_autoreload(text)
        return text.encode("utf-8")

    def status(self) -> dict[str, Any]:
        """`/api/status` 的 JSON：看板构建戳 + 刷新器状态。"""
        info = _read_stamp(self.page)
        with self.state.lock:
            refresh = {
                "running": self.state.running,
                "mode": self.state.mode,
                "last_action_at": self.state.last_action_at,
                "last_ok": self.state.last_ok,
                "last_error": self.state.last_error,
                "close_done_date": self.state.close_done_date,
                "last_intraday_done": self.state.last_intraday_done,
                "steps": [{"name": s.get("name"), "rc": s.get("rc")} for s in self.state.steps],
            }
        return {
            "date": info["date"],
            "built_at": info["built_at"],
            "built": info["stamp"],
            "mtime": info["mtime"],
            "auto_reload": self.auto_reload,
            "intraday_interval": self.intraday_interval,
            "refresh": refresh,
        }


def make_handler(ctx: ServeContext) -> type[BaseHTTPRequestHandler]:
    """构造只读 HTTP 处理器：GET `/`（看板）与 `/api/status`（状态 JSON），其余 404。"""

    class Handler(BaseHTTPRequestHandler):
        server_version = "lt-serve/1.0"
        protocol_version = "HTTP/1.1"

        def _send(self, code: int, ctype: str, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 - http.server 命名约定
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                body = ctx.page_bytes()
                if body is None:
                    self._send(503, "text/html; charset=utf-8", _MISSING_PAGE.encode("utf-8"))
                    return
                self._send(200, "text/html; charset=utf-8", body)
                return
            if path == "/api/status":
                body = json.dumps(ctx.status(), ensure_ascii=False).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
                return
            self._send(404, "text/plain; charset=utf-8", b"not found")

        def do_HEAD(self) -> None:  # noqa: N802 - 与 do_GET 同路径但只回头
            path = urlparse(self.path).path
            if path in ("/", "/index.html", "/api/status"):
                self._send(200, "text/plain; charset=utf-8", b"")
                return
            self._send(404, "text/plain; charset=utf-8", b"")

        def log_message(self, fmt: str, *args: Any) -> None:
            """静音访问日志（本地循环轮询 /api/status 会刷屏）。"""
            return

    return Handler


def build_server(ctx: ServeContext, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    """创建 HTTP 服务器（不启动）；测试可传 port=0 取随机端口。

    Windows 下默认的 `SO_REUSEADDR` 允许两个进程同时绑同一端口（连接被谁接到看运气），
    所以这里关掉复用并加 `SO_EXCLUSIVEADDRUSE`：端口被占用时直接报错，而不是悄悄共用。
    """
    server = _LocalHTTPServer((host, int(port)), make_handler(ctx))
    server.daemon_threads = True
    return server


class _LocalHTTPServer(ThreadingHTTPServer):
    """独占端口的本机 HTTP 服务器（POSIX 仍允许复用 TIME_WAIT 端口，Windows 则独占）。"""

    allow_reuse_address = os.name != "nt"

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        super().server_bind()


def serve(
    *,
    out: Path,
    db: Path,
    ledger: Path,
    rules: Path,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    intraday: float = 0.0,
    retry: float = 600.0,
    open_browser: bool = True,
    auto_reload: bool = True,
    tick: float = TICK_SECONDS,
    runner: Runner = run_cli,
    clock: Clock | None = None,
) -> int:
    """启动本地看板服务（阻塞运行到 Ctrl+C）。

    Args:
        out: 输出根目录（读 `<out>/<日期>/result.json`，写 `<out>/ui/index.html`）。
        db: 快照库路径（`run` 落库用）。
        ledger: 模拟账本库路径（`alerts` / `ui` 读）。
        rules: 规则文件。
        host: 监听地址（默认 127.0.0.1，仅本机可访问）。
        port: 端口（默认 18765）。
        intraday: 盘中预演间隔秒；<= 0 关闭（默认关闭：全量抓取很重，且盘中数据未完成）。
        retry: 收盘刷新失败后的冷却秒。
        open_browser: 启动后是否自动打开浏览器。
        auto_reload: 是否给页面注入自动重载脚本。
        tick: 调度检查间隔秒。
        runner: CLI 执行器（测试注入用）。
        clock: 时钟（测试注入用）。

    Returns:
        进程退出码（0 正常退出；2 还没有可展示的看板且无法生成 / 端口被占用）。
    """
    from . import ui

    out_dir = Path(out)
    page = out_dir / ui.OUT_SUBDIR / ui.INDEX_NAME
    cfg = RefreshConfig(out=out_dir, db=Path(db), ledger=Path(ledger), rules=Path(rules))

    if not page.exists():
        try:
            ui.generate(out_dir=out_dir, ledger=ledger, rules=rules)
        except ui.UIError as exc:
            print(
                f"[serve] 还没有可展示的看板：{exc}\n[serve] 请先执行 run（抓取并出报告）或 demo 试跑后再启动 serve。",
                file=sys.stderr,
            )
            return 2
        print(f"[serve] 已先生成一次看板：{page}")

    state = ServeState()
    today = cal.now_cn(clock() if clock else None).date().isoformat()
    if close_done(Path(db), today):
        state.close_done_date = today

    ctx = ServeContext(page=page, state=state, auto_reload=auto_reload, intraday_interval=intraday)
    try:
        server = build_server(ctx, host=host, port=port)
    except OSError as exc:
        print(f"[serve] 端口 {port} 无法监听（被占用？换 --port）：{exc}", file=sys.stderr)
        return 2

    refresher = Refresher(
        cfg,
        state=state,
        intraday_interval=intraday,
        retry_interval=retry,
        tick=tick,
        runner=runner,
        clock=clock,
    )
    url = f"http://{host}:{server.server_address[1]}/"
    st = ctx.status()
    print(f"[serve] 看板地址 {url}（仅本机可访问；Ctrl+C 停止）", flush=True)
    print(
        "[serve] 刷新规则：交易日 15:00 后当天首次 → run(落库)+alerts+ui"
        + (
            f"；盘中预演每 {intraday:.0f}s 一次（模拟盘不落库，页面标「盘中预演」）"
            if intraday > 0
            else "；盘中预演未启用（--intraday 900 可开启）"
        ),
        flush=True,
    )
    print(f"[serve] 当前看板：基准日 {st['date'] or '—'}，生成于 {st['built_at'] or '—'}", flush=True)

    refresher.start()
    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\n[serve] 收到中断，正在退出…")
    finally:
        refresher.stop()
        try:
            server.shutdown()
        except Exception:  # noqa: BLE001 - 退出路径尽量不抛错
            pass
        server.server_close()
    return 0
