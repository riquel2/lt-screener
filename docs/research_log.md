# 研究台账 / 证伪记录（research log）

借 `fkchaos/a-share-quant-sim` 的证伪文化：**把「什么被否掉了、凭什么」记下来**，避免半年后
换个说法又踩同一条。本文件不是成果展示，是排错与弃用清单。

记录规则：

- 每条只写四件事：**假设 → 怎么验 → 结论 → 证据**；状态只用 `证实` / `证伪` / `尚无证据` / `待验证` / `不适用`。
- 被否掉的方案同样入账（为什么弃用比为什么采用更重要）；推翻旧条目时**新增一条并写「推翻 #编号」**，不删旧记录。
- 「证据」尽量给可复现的路径（文件、函数、测试名、数字口径）；拿不出证据的写「尚无证据」，不写「感觉不错」。
- 编号 `R-xx` 是已定案的口径/规则/判断；`T-xx` 是已配好工具、等样本的待验问题。
- 新增条目追加到对应表末尾，按日期递增。

---

## 一、已定案（R）

| 编号 | 日期 | 假设 / 改动 | 怎么验 | 结论 | 状态 | 证据 |
|---|---|---|---|---|---|---|
| R-01 | 2026-12-30 | 综合分（四维行业百分位加权）能区分未来 20/60 日超额收益 | 逐快照日 rank IC + n_eff 修正 t + Bonferroni；预注册周网格抽样 | 目前只有 1 个快照日，`research` 全部 gate 拒绝；按 `config/research_plan.json` 的 S20 周网格要 35 个独立截面（≈2.9 年）才有 80% 功效检出 IC=0.05 | 尚无证据 | `src/lt_screener/research.py`、`docs/样本外验证_截面日抽取方案.md` |
| R-02 | 2026-12-31 | 观察池「排名」约等于长期持有价值 | 拆综合分构成（四维权重 30/25/30/15、行业百分位、排雷与趋势闸门）+ 看 30 只的分数分布 | 证伪：排名只表达**当日行业内相对位置**，不含绝对估值、不回测、不承诺跨日可比；30 只分数跨度 10.25、相邻名次均差 0.35，区分度很弱 | 证伪 | 2026-12-31 `run --date 2026-12-30` 的 `result.json`；`docs/BACKLOG.md` |
| R-03 | 2026-12-31 | t 检验用名义天数 n 做显著性判断就够了 | 推导重叠窗口下逐日 IC 的相关系数 ρ(Δ)=max(0,1−Δ/h)，算方差膨胀 V = 1 + (2/n)·Σ_{i<j} ρ_ij，n_eff = n/V | 证伪：高度重叠时 V 可 >5（25 天 / h=20 时 V≈14.7），t 被高估 √V 倍；改为 `t = mean/(sd/√n_eff)`，同时保留 `t_naive` 对照；预注册样本日（间隔 = h）V≈1 | 证伪 | `research.ic_summary`、`sampling.effective_n`、`tests/test_sampling.py` |
| R-04 | 2026-12-31 | 固定假日兜底（1/1、5/1、10/1–3）足以覆盖 2027 年交易日历 | 用 akshare `calendar_trade_date_hist_sina` 拉全量交易日，与 fallback 逐日比对 | 证伪：2027 年有 **18 个工作日休市日**（春节 02-05~02-12、清明、劳动节、端午、中秋、国庆）会被误判为交易日 → 节假日 18:40 触发 `run` 失败并推假失败告警；改为精确日历文件 `data/trade_calendar.json`（9040 个交易日，1990-12-19~2027-12-31）+ CI 幂等 `SKIP` 守卫 | 证伪 | `trade_calendar.py`、`tests/test_calendar.py`、CI Resolve 步骤 |
| R-05 | 2026-12-31 | `exchange_calendars` 的 XSHG 日历足够当唯一来源 | 查 2027 年边界 | 证伪：XSHG 只到 2026-12-31，越界后静默退回 fallback（即 R-04 的盲区）；改为三级优先级 `calendar`（精确文件）+ CI 每日刷新 > `xshg` > `fallback` | 证伪 | `trade_calendar.trade_day_info` 返回值第二项 `calendar/xshg/fallback` |
| R-06 | 2026-12-31 | `serve` 直接绑默认端口即可；不用 `SO_EXCLUSIVEADDRUSE` | 实测绑定 8765/8799/18765 与 HTTP 访问 | 证伪（两处）：8765/8799 被本机其他 Python 进程占用，且 Windows 默认 `SO_REUSEADDR` 允许重复绑定 → 请求被别的进程抢答返回 404；改为默认端口 18765 + `SO_EXCLUSIVEADDRUSE` 并关闭 `SO_REUSEADDR` | 证伪 | `serve._LocalHTTPServer`、`tests/test_serve.py` |
| R-07 | 2027-01-01 | 自定义域 `screener.app-auth.top` SSL 握手失败 = 部署没生效 | DoH 查真实 A 记录 + `curl --resolve` 直连 + 看 Cloudflare 自定义域错误信息 | 证伪：部署早已 HTTP 200（81393B）；根因 1 是 API token 无 DNS 写权限导致 CNAME 未自动创建（`CNAME record not set`，后手动补齐）；根因 2 是本机代理把域名解析到占位段 `198.18.3.x` 且新域名 TLS 隧道未建立 | 证伪 | Cloudflare Pages 自定义域状态（active）；`curl --resolve` 200 |
| R-08 | 2027-01-01 | ntfy 用 JSON `{"text": ...}` 作为请求体 | 真机推送到 `https://ntfy.sh/lt-alert` | 证伪：客户端显示 `{"text": ...}` 字面量；改**纯文本 body** + `X-Title` 头；另中文 `X-Title` 触发 `'latin-1' codec can't encode` → 标题用 ASCII `lt-screener alert` | 证伪 | `notify.push` ntfy 分支、`tests/test_notify.py::test_push_ntfy_uses_plain_text` |
| R-09 | 2027-01-01 | 参考仓库公开的漂亮数字可以直接迁移 | 读代码核口径 + 找数据是否随仓库可复现 | 证伪：`stock-picker` 的 `+1.845%/日（t=21.4）` 是 **T 日收盘买 → T+1 收盘卖、每日换仓**的隔夜热点效应（`hot_theme` 权重 0.55，作者自测 100% 体现在隔夜跳空）；依赖的 `hot_stocks` 历史表**不在仓库** → 数字不可独立复现；`t` 未做自相关修正；README 的 58% 胜率 / T+5 +5.87% 被作者在 SKILL.md 自标不可复现；**无 LICENSE** → 代码不能抄，只能重写方法 | 证伪 | `docs/参考仓库评估_第二轮_2027-01-01.md` §1.1 |
| R-10 | 2027-01-01 | `StockPicks` / `bigApush` 的回测能代表它们的选股策略 | 读回测入口与调用方 | 证伪：`StockPicks` 的 Backtrader 回测跑的是通用技术信号（SMA/MACD/RSI/放量），与 `selector` 的 4 套选股策略无关；`bigApush` 有 2508 行回测引擎且接入策略，但**无公开结果、全仓无测试**，且印花税硬编码 0.1%（现行为 0.05%） | 证伪 | 评估报告 §2.1–2.2 |
| R-11 | 2027-01-01 | `CTBZStock` 回测与实盘「同一策略无缝切换」 | diff `strategy/backtrade/small_cap_demo.py` 与 `strategy/online/small_cap_demo.py` | 证伪：文档说法，实际两份策略代码各写一遍，README 自认需要手动「同步」；依赖掘金 SDK → 现阶段不接；可借的是执行约束理念（T+1、涨跌停/停牌、最低佣金 5 元、滑点 0.2%） | 证伪 | 评估报告 §1.3 |
| R-12 | 2027-01-01 | `a-share-quant-sim` 的方法与工程可以复制 | 读 `strategy_adapter`/`wf_runner`/`account_runner` + 实跑 `tests/standard` | 证实：MIT；回测与模拟盘共用同一个 `strategy_adapter`；WF `train=252/test=126/step=63`；有 26 个证伪策略入账（含 `amount=0` 让因子变噪声：+26% → −0.3%）；`tests/standard` 69 passed / 0.22s；**注意**根目录 `cmd.py` 遮蔽标准库 `cmd`，在仓库根直接跑 pytest 会 INTERNALERROR | 证实 | 评估报告 §1.2；`_refs/round2/a-share-quant-sim` |
| R-13 | 2027-01-01 | `myhhub/stock` 可直接引入；Qlib / vnpy 应接入 | 上轮安全结论 + 范式/定位判断 | 不适用：`myhhub` 维持安全红线不引入；日频规则选股不需要事件驱动（vnpy）或 ML 因子框架（Qlib）；`baostock`/`tushare` 只列备选数据源 | 不适用 | `docs/BACKLOG.md`、评估报告 §2.3/§3.2–3.3 |
| R-14 | 2027-01-01 | 缺字段静默变噪声（`amount=0` 教训）在本仓库已防住 | 检查 `snapshot.assemble_rows` 与 `engine` 的缺失处理 | 部分证实：成交额 0 显式标 `trade_status=no_trade`、缺失字段记 None 不编造、基本面覆盖率闸门 80%；但「百分位后零方差 / 有效样本过低」尚无守卫（B2 未做，`docs/research_log.md` T-05 跟踪） | 证实（部分） | `snapshot.py`、`engine.py` |
| R-15 | 2027-01-01 | 综合分排名足够细到可以按名次选 15 只 | 看 30 只观察池的分数分布与相邻名次差 | 证伪：跨度 10.25、相邻名次均差 0.35 → 名次边际信息量小；账本用缓冲带（`enter_rank=20`、`exit_rank=50`）降低换手，看板按 ≥74 / 70–74 / <70 分档展示 | 证伪 | `config/paper.json`、`out/<日期>/result.json` |
| R-16 | 2027-01-02 | 综合分有可交易的选股能力（首次真实历史面板检验，48 快照日 2024-01~2026-12） | CNEquity 湖面板离线重放：rank IC（n_eff 修正 t + Bonferroni m=10）、随机权重基线、DSR、PBO、年度切分、Kendall W | 尚无证据：综合 IC +0.051@20d（t=2.50, p=0.0125）**未过 Bonferroni 0.005**；@60d 修正后 t=1.79（p=0.073）；随机基线 p=0.58 当前权重未显著优于随机；DSR 0.414 << 0.95；年度切分 2026 年为负（-1.12%）；Kendall W 0.177 跨年排名一致性低。**唯一方向一致偏正的是估值水位维度（IC +0.064@20d / +0.087@60d）** | 尚无证据 | `out/research/研究检验_2026-12-31.md`、`data/history_panel.sqlite`（48 快照 · 257,510 行 · 8,288 只） |
| R-17 | 2027-01-02 | Top30 头部组合有超额（T-01 结案） | `research.tail_excess`：Top30 vs 其余，20 日前向超额 T+1 开盘入场，35 个有效截面 | 证伪（就现有样本）：Top30 +0.24%/期 vs 其余 +0.11%，spread t=0.25（p=0.80），正天数 21/35=60% 刚过 60% 线但 t 远不显著 → 不能宣称头部有超额 | 证伪（样本内） | 同 R-16 报告 §三 |
| R-18 | 2027-01-02 | 当前四维权重的 Sharpe 打完多重检验折扣还站得住（T-02 结案） | `research.deflated_sharpe`：31 组试验，SR* 期望最大 Sharpe 基准 | 证伪：DSR=0.4138 < 0.95；当前 SR +0.082 < SR* +0.121——观察到的每期 Sharpe 无法与「试了 31 组挑最好」的噪声区分 | 证伪 | 同 R-16 报告 §四 |
| R-19 | 2027-01-02 | 「挑最好权重」是在拟合噪声（T-03 结案） | `research.pbo_cscv`：16 块 CSCV，12,870 种训练/测试对拼 | 证伪（弱证据方向）：PBO=0.4735 ≤ 0.5 未见过拟合证据；但训练最优 SR +0.388 → 测试 +0.103（衰减 73%），样本内最优 random_13 盲测衰减比 0.356——样本内成绩大半是拟合运气 | 尚无证据（倾向过拟合） | 同 R-16 报告 §四/§五 |
| R-20 | 2027-01-02 | CNEquity 能补上本地 PIT 历史面板（T-06 结案） | 湖实跑：daily_bars/adj_factors 2023-2026 + 财务（2001-）+ 估值（东财按日分页 ≤45 天窗口绕开 baostock 14h 全扫）+ 行业（SW 二级码 as_of PIT） | 证实：面板 48 快照日 · 257,510 行 · 8,288 只（含 111 只已退市，退市股保留到退市前最后快照）；茅台/平安/宁德抽样量级与公开常识一致。湖固有限制：无 turnover_rate、无 net_margin/ocf_to_netprofit/debt_ratio（indicator 只有 4 个码）、行业只有代码、无股息 → 股东回报维度零覆盖（trial_matrix 已剔除零覆盖维度，权重重归一） | 证实 | `src/lt_screener/panel.py`（LAKE_*_COLS 映射 2027-01 对齐）、`check_panel_sample.py` |

---

## 二、待验证（T）— 工具已就位，等样本 / 等成交

| 编号 | 起始 | 问题 | 工具 / 判据 | 现状 |
|---|---|---|---|---|
| T-01 | 2027-01-01 | 综合分 Top30 的 20 日前向超额是否显著为正？（IC 之外的另一层：只买头部） | `research.tail_excess`（A1）：每日 Top-N 前向超额 vs 其余股票，n_eff 修正 t，过 `p < alpha/m` 且 `positive_days/days > 60%` 才算 | **已结案 → R-17**：t=0.47（p=0.64）未过门槛 |
| T-02 | 2027-01-01 | 当前四维权重的 Sharpe 在多重检验打折后还站得住吗？ | `research.deflated_sharpe`（A2）：M = 1（当前）+ 随机权重组数，`DSR ≥ 0.95` 才算；`n_obs` 用 n_eff 防重叠膨胀 | **已结案 → R-18**：DSR 0.414 < 0.95，证伪 |
| T-03 | 2027-01-01 | 「挑最好那组权重」是不是在拟合噪声？ | `research.pbo_cscv`（A2）：CSCV 16 块对称交叉验证，`PBO ≤ 0.5` 且测试集 Sharpe > 0 才不算过拟合 | **已结案 → R-19**：PBO 0.473 未见过拟合证据，但训练最优 SR 衰减 73%，倾向过拟合 |
| T-04 | 2027-01-01 | 账本实际摩擦有多大？滑点是否等于配置的 0.1%、隔夜跳空是否吃掉超额？ | `paper quality` / `paper.fill_quality`（A3）：滑点 bps、隔夜跳空 bps、费用 bps、合计摩擦，按日汇总 → `out/paper/成交质量.md` | 账本尚无成交；首期调仓后自动出报告 |
| T-05 | 2027-01-01 | 因子层是否需要「百分位后零方差 / 有效样本过低」守卫？（B2） | 百分位后标准差为 0 或有效票数 < 门槛时应报错降级，而不是把常数当分数排序 | 部分进展：research 层已加「零覆盖维度剔除 + 权重重归一」（`trial_matrix` 2027-01-02）；engine 百分位零方差守卫仍未做 |
| T-06 | 2027-01-01 | CNEquity 能否补上本地 PIT 历史面板（让 R-01/T-01~T-03 提前出数）？ | `cne init --profile demo` 独立环境试跑，确认 PIT 财报 + 含退市股股票池 + 复权因子可用 | **已结案 → R-20**：正式湖建成，面板 48 快照日出数 |

---

## 三、引用但未在本仓库复现的外部结论（只作线索，不作证据）

- `stock-picker` 的 DSR/PBO 公式与 `_weighted_top_mean` 思路 → 本仓库用纯标准库重写（`research.deflated_sharpe` / `research.pbo_cscv`），**不复用其代码**（无 LICENSE），公式按 Bailey & López de Prado (2014) / (2015) 原文口径实现，差异点见 `tests/test_research.py` 的合成数据检验。
- `CTBZStock` 的成交质量理念（滑点单独统计）→ 本仓库落成 `paper.fill_quality`，以「成交价 vs 滑点前参考价」为滑点、以「参考价 vs 信号日收盘」为隔夜跳空，两者分开计。

## 四、怎么新增一条

1. 定案类：在 §一 表尾追加一行，编号顺延 `R-xx`，状态只能填 `证实/证伪/尚无证据/待验证/不适用`，并在「证据」列写下可复现的文件/函数/测试名。
2. 待验类：在 §二 表尾追加 `T-xx`，必须同时写清**判据**（多少样本、什么阈值才算过）；样本到了跑 `research` / `paper quality` 后，把结论转成 §一 的 `R-xx` 并在 T 行标注「已结案 → R-xx」。
3. 推翻旧结论：不删旧行，新增 `R-xx` 并在「假设/改动」列写 `推翻 R-yy：…`。
