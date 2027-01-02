# 中长期选股台（lt-screener）

把「中长期选股」拆成可复算的三层流水线：**硬性排雷 → 行业内中性打分 → 趋势闸门**，
每周跑一次产出 TOP N 观察池（Markdown 周报 + 自包含 HTML 看板），并提供盘中盯盘、公告排雷与模拟账本三个配套命令。

## 数据通道（按你给的梯队落地）

| 梯队 | 来源 | 在本工具里的角色 | 实现 |
| --- | --- | --- | --- |
| 盘后更新 | **AKShare（东财数据中心）** | 业绩报表（ROE/毛利率/增速/行业/公告日）、资产负债表（负债率）、现金流量表（经营现金流）、股息率 | `fundamentals.py` |
| 盘后更新 | 交易所列表（AKShare 封装） | 上市日期（沪主板/科创/深/北） | `fundamentals.py` |
| 实时/快照 | **腾讯行情 `qt.gtimg.cn`** | 全市场快照（现价/涨跌/PE_TTM/PB/成交额/市值/换手/量比）+ 前复权日线算 MA250 与 60 日涨幅（兼做相关性簇）+ 盘中盯盘 | `tencent.py` |
| 公告排雷 | **巨潮资讯 `cninfo.com.cn`** | 观察池近 N 天公告，按风险关键词归类（业绩变脸/减持/问询/退市/质押/减值…） | `announcements.py` |

> 说明：没有用 Level-2 或付费高频接口——中长期选股用不上毫秒级数据。
> 免费公开接口不承诺 SLA，代码里对每类请求都做了重试与降级（缺失字段如实记为 None，不编造）。

## 快速开始

```bash
pip install akshare==1.21.3   # 仅基本面/交易日历需要；版本锁定见 src/lt_screener/akguard.py；行情/公告/K线是纯标准库

# 1) 离线演示（合成样本，不联网）
python -m lt_screener demo

# 2) 真实运行：抓全市场快照 → 两阶段打分 → 落库 → 出报告
python -m lt_screener run --date 2026-12-30 --verbose

# 3) 用本地快照库离线复算（改完规则不用重抓）
python -m lt_screener score --date 2026-12-30

# 4) 盘中盯观察池（默认读最新观察池，可 --codes 覆盖；--interval 30 --count 5 每 30 秒刷 5 轮）
python -m lt_screener watch --codes 600519,000001 --save
python -m lt_screener watch --interval 30 --count 5

# 4b) 盘中实时选股预演：用当前实时行情跑全流程，只出报告不写库（15:00 后正式跑才落库）
python -m lt_screener run --dry-run --date 2026-12-31

# 5) 观察池公告排雷（巨潮，默认最近 7 天）
python -m lt_screener alerts --days 7

# 6) 模拟账本：建账 → 每周调仓 → 出报告 → 评测（gate 不达标会拒绝出数）
python -m lt_screener paper init --date 2026-12-30
python -m lt_screener paper rebalance --date 2026-12-30     # 默认读 out/alerts/alerts_latest.json 自动清仓高危
python -m lt_screener paper report
python -m lt_screener paper quality         # 成交质量：滑点 / 隔夜跳空 / 费用，按日汇总 → out/paper/成交质量.md
python -m lt_screener paper eval            # 门禁 + 净值回撤 + 回合/前向收益 + bootstrap CI

# 7) 公告风险分 JSON + 研究检验 + 前视/对账自检 + 推送
python -m lt_screener alerts --date 2026-12-30 --tau-days 14 --threshold 0.5
python -m lt_screener sample-plan --out out --days 730 --target 35   # 生成/读取事前截面日抽样计划（config/research_plan.json）
python -m lt_screener research --no-fetch   # IC/随机基线/尾部超额/DSR+PBO/Kendall W/相位敏感性（样本不足会拒绝出数）
python -m lt_screener research --sample-plan config/research_plan.json --no-fetch   # 只用事前抽样日（非重叠）算 IC
python -m lt_screener audit --today 2026-12-30
python -m lt_screener notify --dry-run --text "测试"
python -m lt_screener run --date 2026-12-30 --dry-run --notify   # 预演不落库 + 推摘要

# 8) 单文件离线可视化看板（观察池 / 排除漏斗 / 模拟账本 / 公告风险 / 研究检验）
python -m lt_screener ui                    # 写 out/ui/index.html，浏览器直接打开即可
python -m lt_screener ui --ledger ""        # 不读账本库（该页显示空状态）

# 9) 本地自动刷新看板：打开 http://127.0.0.1:18765/ 即最新（后台按交易日历刷新；Ctrl+C 停止）
python -m lt_screener serve                 # 交易日 15:00 后当天首次自动跑 run(落库)+alerts+ui
python -m lt_screener serve --intraday 900  # 可选：盘中每 15 分钟 run --dry-run + ui，页面标「盘中预演」

# 10) 交易日历（精确日历文件优先，2027+ 不再只看兜底）
python -m lt_screener calendar --refresh   # akshare 拉全量交易日 → data/trade_calendar.json（覆盖到 2027-12-31）
python -m lt_screener calendar             # 查看今天是否交易日 + 接下来 5 个交易日

# 单测
python -m unittest discover -s tests
# 带 polars 的完整单测（含 panel 读湖/建面板）：把 cnequity 环境的 site-packages 挂到 PYTHONPATH
PYTHONPATH="src;../.cne-venv/Lib/site-packages" python -m pytest tests/ -q
```

Windows 下若提示找不到模块，先在项目根设置 `PYTHONPATH=src`，或 `pip install -e .`。
产物：`out/<日期>/观察池周报.md`、`dashboard.html`、`result.json`；交互看板在 `out/ui/index.html`；盯盘在 `out/watch/`；公告排雷在 `out/alerts/`（含 `alerts_latest.json`）；账本在 `out/paper/`（含 `成交质量.md`）；审计在 `out/audit/`；研究检验在 `out/research/`。

## 目录结构

```
lt-screener/
├── config/rules.json          # 排雷规则 / 维度权重 / 趋势闸门 / 输出设置
├── config/paper.json          # 模拟账本参数（仓位/费用/缓冲带/滑点/基准/相关性簇/评测门槛）
├── config/research_plan.json  # 样本外截面日抽样计划（锚定日/grid/seed/offset，冻结，不随结果改）
├── src/lt_screener/
│   ├── rules.py               # 规则单一路径（B1）：load_rules+schema 校验、权重/维度/进出参数唯一访问器
│   ├── engine.py              # 核心：排雷 → 行业百分位打分 → 趋势过滤（纯函数）；含 B2 因子数据质量守卫
│   ├── tencent.py             # 腾讯行情 + 新浪日K回退：限速/时间预算/明确拒绝不重试
│   ├── fundamentals.py        # AKShare/东财：业绩报表+资产负债表+现金流量表+股息率+上市日期（PIT 公告日）
│   ├── snapshot.py            # 装配规范化候选行 + 覆盖率闸门
│   ├── announcements.py       # 巨潮公告抓取 + 风险关键词归类
│   ├── store.py               # SQLite 快照库（按交易日追加）
│   ├── paper.py               # 模拟账本：调仓约束/费用/NAV/报告
│   ├── constraints.py         # 组合约束：相关性簇、单票/单簇上限、HHI/有效持仓
│   ├── evaluation.py          # 账本评测：gate、前向收益、结算语义、bootstrap CI、walk-forward
│   ├── research.py            # 研究检验：rank IC+Bonferroni / 随机基线 / 尾部超额 / DSR+PBO / 子区间稳健性 / 训练持有切分 / Kendall W / 相位敏感性
│   ├── panel.py               # 历史面板（C1，可选依赖）：CNEquity 湖 → data/history_panel.sqlite；research --panel 离线重放，不进每日主链路
│   ├── sampling.py            # 样本外截面日抽样：周网格、S20/S60、有效样本 n_eff、功效 required_n、regime 标签
│   ├── audit.py               # 前视检查 + 逐日对账（账本回放、PIT 公告日、lots 漂移）
│   ├── notify.py              # 推送：飞书/企微/钉钉/generic webhook + dry-run
│   ├── ui.py                  # 单文件离线看板生成：聚合 result.json / paper.db / alerts / 抽样计划 → out/ui/index.html
│   ├── serve.py               # 本地自动刷新看板：按交易日历定时跑 run/alerts/ui + 仅本机 HTTP 服务（自动重载）
│   ├── trade_calendar.py      # 交易日门禁（精确日历文件 + XSHG + 兜底，15:00 收盘线）
│   ├── akguard.py             # akshare 接口守卫：锁定版本 1.21.3 + 关键接口清单存在性检查（CI 每跑必查）
│   ├── report.py              # Markdown 周报 + HTML 看板（60日涨幅% / 簇列）
│   ├── demo.py                # 合成样本（仅演示/自检）
│   └── cli.py                 # demo / run / score / watch / alerts / research / panel / sample-plan / audit / notify / ui / serve / calendar / paper(init|rebalance|report|quality|eval)
├── .github/
│   ├── workflows/weekly.yml   # 周跑：workflow_dispatch（preview/notify 输入）+ schedule 兜底
│   └── scripts/check_state.py # CI 状态断言：报告存在、观察池非空、快照库行数 ≥ 门槛
├── ops/                       # cron_dispatch.mjs + wrangler.toml（Cloudflare Worker 准点触发 workflow_dispatch）
├── scripts/check_panel_sample.py  # 面板抽样核对（按快照日出数，默认可传 YYYY-MM-DD）
├── scripts/replay_pick.py     # 单期回放：某信号日 Top 高分股 → 截止日收益（含基准/候选池对照）
├── scripts/replay_horizons.py # 多期回放：6 个月/1 年/2 年持有期的评分可靠性（Top10/30、五分位、IC、n_eff 修正）
├── scripts/score_refit.py     # 评分归因与重构：覆盖率/有效权重、IC/十分位/FM 回归、备选口径对比、90 组权重网格 + 净化切分 + 滚动前向拟合
├── scripts/panel_metric_fill.py # 补指标核验：新旧面板覆盖率、有效权重、排雷命中、候选/Top30 换血与三档回放对照
├── scripts/annual_year_start.py # 年度正收益检验：年初高分股当年绝对收益、90 组网格、β 分解与三项影子口径
├── scripts/dsr_dedup_audit.py # DSR/PBO 与去重后试验数 M：逐股打分去重、按独立方案数重算多重检验
├── scripts/verify_ca_backfill.py # 2023 分红回补三道关只读核验：分区完整性 / PIT 与送转边界 / 基线零漂移
├── scripts/shadow_ledger.py   # SH1/SH2 前瞻影子台账逐期记录：候选池、Top30 名单、换手、行业集中度与超额补录
├── tests/                     # 295 个 unittest（panel 读湖测试在无 polars 环境自动跳过；带 polars 全量 305 条）
├── data/                      # screener.db、paper.db（运行时生成，不进 git，CI 用 actions/cache）
└── out/                       # 报告输出
```

## 三层流水线与两阶段打分

| 层 | 做什么 | 关键设计 |
| --- | --- | --- |
| 1. 硬性排雷 | ST/退市、上市不足 2 年、TTM 亏损、ROE 为负、负债率 >80%（金融豁免）、成交额 <5000 万、市值 <30 亿、现金流背离、PE>150 | 一票否决；字段缺失只记 `missing_notes`，**不误判为命中** |
| 2. 打分 | 质量 30（ROE/毛利率/净利率/现金流质量/负债率）、成长 25（营收/净利增速）、估值 30（PE_TTM/PB）、股东回报 15（股息率） | 每个指标先在**东财行业内**做中位秩百分位（0–100）再加权；行业不足 8 只并回全市场；缺失维度按权重覆盖度降级，覆盖度 <70% 剔除 |
| 3. 趋势闸门 | 收盘 / MA250 ≥ 0.97 | 先粗排取前 `trend_top_k=300` 只，**只对这一批**逐只拉前复权日线算 MA250，再复算一次得到最终观察池；**硬门禁下 `require_trend=True`：粗排 top_k 之外或年线抓取失败的股票按「趋势未验证」剔除**（不会因数据缺失而放行） |

运行日期与实时口径（`trade_calendar.resolve_snapshot_date` + `snapshot.quote_date_gate`）：
- `run` 不带 `--date` → 基准日 = 最近已收盘交易日（不是 `date.today()`）；
- 非预演只能写**最近已收盘交易日**，且落库前核验腾讯行情时间戳的众数日期 == 基准日（不符就退出 2，不写库）——周末/盘前抓到的上一交易日行情、盘中抓到的当日未收盘行情都不会被贴错日期写进快照库；
- 盘中想按实时行情选股：`run --dry-run --date <今天>`（盘中预演：出报告不落库，报告头标注「盘中预演（未收盘，数据随时间变化，不落库）」与「行情时间 HH:MM:SS」）；历史日期不能用实时接口回填，复盘用 `score --date`；
- 每行 `metrics.quote_ts` 保存腾讯行情时间戳，报告头显示「行情时间 YYYY-MM-DD HH:MM:SS」。

财务口径：取最新报告期（三季报为 1–9 月累计，**未年化**），并按**公告日**做 Point-in-Time 过滤：
`最新公告日期 > 基准日` 的记录不采纳；**公告日缺失的记录直接剔除**（不回退到报告期推断，标 `missing_disclosure_date`）；
整张表都缺公告日时拒绝出数。结果里的 `meta.fundamentals_meta.pit_status` 标出本次 PIT 口径
（`disclosure_date_filtered_no_revision_history` / `disclosure_date_filtered_partial`）。

## 修改规则

`config/rules.json`：
- `exclude`：`name_contains` / `min_listed_years` / `metric`（`> >= < <= == !=`），可带 `exempt_industries`；
- `scoring.dimensions`：维度 `weight` + 指标（`field` / `direction: high|low` / `weight`）；
- `trend`：`mode: hard|soft`、`field`、`min_ratio`、`penalty`；
- `output`：`top_n`、`min_score`、`trend_top_k`。

## 模拟账本（paper）

定位：**每周低频调仓的纸面交易记录**，用来验证规则稳定性，**不是回测引擎**（只向前记账，不重放历史）。

- 信号日与成交日分离：用**上一交易日收盘快照**（`signal_date`）的排名做决策，按调仓日（`as_of`）**开盘价**成交（买 ×(1+滑点)、卖 ×(1−滑点)），持仓按当日收盘价盯市；库里没有更早快照时降级为「同收盘」口径并在报告显式标注为乐观假设（`nav.price_basis` 记明每期用的是哪种）；
- 仓位：`max_positions=15`、`max_weight=10%`、`cash_buffer=5%`，新开仓按等权目标买 100 股整数倍，已有持仓不主动补仓；
- 缓冲带：新开仓只看排名 ≤ `enter_rank=20`，持仓跌出 `exit_rank=50` 才卖；排雷剔除（ST/亏损/跌破年线等）或 `--risk-codes` 命中高危公告直接清仓；`alerts` 产出的 JSON（`out/alerts/alerts_latest.json`）默认被读取，`high_risk_codes`（风险分 ≥ 0.5）自动并入清仓名单（`--no-alerts` 关闭，JSON 过期 > `alerts_max_age_days` 天或缺失则忽略并打印提示）；
- T+1 按批次（`lots` 表）：每次买入记一批（买入日/数量/剩余/成本），卖出只扣 `buy_date < as_of` 的批次；当日买入批次不可卖，可卖不足时部分卖出并记事件「部分卖出（T+1）」，可卖为 0 记「卖出未成交」；除权按 k 同比例缩放并补尾差；旧库无批次持仓自动补 `synthetic=1` 的合成批次；
- 交易约束：涨跌停按 `前收 × (1±限幅)` 用 Decimal 四舍五入到分精确比较（主板 10%/创业板科创板 20%/北交所 30%/主板 ST 5%），成交价触及涨停不能买、跌停不能卖；停牌（无行情/成交额 0）不能交易，未成交写入事件表下次再判断；
- 除权除息：按复权因子（前复权收益 ÷ 原始价收益，来自前复权 K 线）同比例放大股数、下调均价，净值不因除权跳低；调整写入事件表与 `nav.xd_codes`；
- 成本：佣金万 2.5（最低 5 元，双边）、过户费十万分之一（双边）、印花税万 5（仅卖出）、滑点 0.1%；
- 基准：每个调仓日抓沪深300（sh000300）与中证全指（sh000985）**该日**收盘（盘中/次日取数只认 `as_of` 那根 bar），报告里给区间收益与超额；
- 组合约束（相关性簇）：调仓时抓持仓 + 候选前 `enter_rank` 只的近 60 日收益，ρ ≥ 0.7 单链聚类，同簇合计权重上限 25%（`max_cluster_weight`）；买入超限则顺延下一候选（**不强制平仓**），簇号落库、报告给「簇号 / 簇内权重」与风险摘要（HHI、有效持仓 = 1/HHI）；
- 交易日门禁：`paper rebalance` 在 `Asia/Shanghai` 下校验调仓日必须是交易日且已收盘（15:00 线，日历优先 `exchange_calendars` XSHG、越界走兜底）；周末/节假日直接退出 2，缺省调仓日取最近一个已收盘交易日；
- 账本：`data/paper.db`（account / positions / trades / nav / events / lots 六张表，旧库打开时自动补列/补表迁移），报告在 `out/paper/模拟账本_<日期>.md`。

### 公告风险分（`alerts`）

`python -m lt_screener alerts` 在原有二值命中之外给每只票算一个 0–1 的风险分：
每条命中贡献 `类别严重度 × exp(−距基准日天数 / τ)`（τ 默认 14 天，退市/ST 1.0、监管问询 0.8、业绩变脸 0.7、减值 0.5、质押 0.45、诉讼 0.4、减持 0.35、再融资 0.25），同代码累加后取 `1 − exp(−Σ)` 饱和；阈值默认 0.5。
输出 Markdown（含逐代码风险分表）与 `alerts_<stamp>.json`、`alerts_latest.json`（schema=1：`as_of / tau_days / threshold / scores / high_risk_codes / hits`），供 `paper rebalance` 读取清仓。

### 评测（`paper eval`）

`python -m lt_screener paper eval` 产出 `out/paper/模拟账本评测_<日期>.md`：

- **gate**：已了结回合 < 30 或走完窗口的信号 < 30 → 明确「拒绝输出」胜率/均值/CI，只报净值层面（有多少期报多少期）；
- **净值**：累计收益、**滚动峰值（cummax）最大回撤**、基准区间与超额；
- **回合**：买入→清仓配对，胜率按回合（`net_ret > 0`），`timeout_flat`（到期恰好打平）单列；
- **信号**：3/5/10/20/60 日前向收益（严格晚于信号日的 K 线，只计走完窗口）+ 相对基准超额 + 模型结算（T+1 起可卖；止损 −8%/止盈 +15%/最长 20 日；**同 bar 双触发按止损**；跳空破止损按开盘价；一字跌停顺延次日开盘；窗口内除权→`skipped`）；
- **稳健性**：bootstrap CI（seed 42）、5 段 walk-forward、成本拖累（毛 − 净）。

数据层的覆盖率闸门：`run` 落库前检查行情覆盖率（整体与每个板块 ≥ 90%，板块样本 < 20 只不设闸）**和基本面覆盖率（有行情的股票里 ≥ 80% 拿到基本面记录）**，任一不达标**丢弃本次快照、保留旧快照**并返回非零（`--allow-low-coverage` 可强制写入）；停牌/成交额 0 的标的在快照里记 `trade_status=no_trade`，不当缺失丢弃。行情来源写入 `metrics.data_source`（当前 `tencent_qt`），行情时间戳写入 `metrics.quote_ts`。同一天重跑 `run` 为整天替换（先删该日旧行再写新行，同一事务），不会残留上一次的旧代码行。

数据层健壮性：`tencent.py` 全局限速 0.2 秒、`ContextVar` 传递时间预算（`run --deadline 600 --trend-deadline 240`，`eval --deadline 300`）、
上游 401/403/407 直接抛 `ProviderAccessDenied` 不重试、日 K 腾讯失败回退新浪（不复权，命中记 `metrics.kline_source` 与 `SOURCE_STATS`）。

## 研究检验（`research`）

`python -m lt_screener research` 在**本地快照库**上做八项统计检验，输出 `out/research/研究检验_<最后日期>.md`。六项全部 gate 化：样本不够就打印「⛔ 拒绝出数：…」并告诉你还差多少，不给伪数字。被否掉的口径与待验问题记在 `docs/research_log.md`（证伪台账，借 a-share-quant-sim 的写法）。

| 检验 | 门槛 | 输出 |
| --- | --- | --- |
| rank IC（综合分 + 四维 × 20/60 日超额） | ≥ 10 个截面日 | mean IC / IR / t（按 n_eff）/ p / `alpha/m`（Bonferroni，m=(维度数+1)×horizon 数）/ 是否显著；报告表含 天数 n · n_eff · V |
| 随机权重基线 | ≥ 10 个截面日 | Dirichlet(1) 采 30 组权重（seed 42）top_n 前向超额分布、当前权重分位与 p 值 |
| 尾部超额（A1） | ≥ 10 个走完窗口的截面日 | 综合分 Top-N 的 H 日前向超额均值 vs 其余股票：n_eff 修正 t/p、正超额天数占比、最好/中位/最差；门槛沿用 `alpha/m`；读法与 IC 互补（IC 看全截面单调性，尾部只看真会买的头部） |
| DSR / PBO（A2） | 同试验矩阵；PBO 需 ≥ 32 期（16 块 × 每块 ≥ 2 期） | DSR：M 次试验（当前 + 随机权重）的期望最大 Sharpe 基准 SR* 下重算 PSR，`DSR ≥ 0.95` 才算；PBO：CSCV 16 块对称交叉验证，训练最优在测试集掉到中位数以下的比例，`PBO > 0.5` = 选择过程本身在拟合噪声 |
| 子区间稳健性 / 训练/持有切分（B3） | 试验矩阵 gate（≥ 10 截面日）；年度切分需 ≥2 个完整年度各 ≥8 期；切分需 ≥12 期（各半 ≥6） | 按日历年切开看「是否靠单年撑起平均」；前半寻优（含随机权重）→ 后半盲测同一方案，报衰减比与持有期排名。描述性探针，不单独构成显著性判决 |
| Kendall W 跨年排名一致性 | ≥ 3 年期、每期 ≥ 5 只 | 带并列修正的 W、chi²、近似 p |
| 调仓相位敏感性 | ≥ 4 个周期（默认 period=5、holding=20） | 各相位均值/正数、best/worst/spread |

尾部超额与 DSR/PBO 共用同一份「权重方案 × 逐期 Top-N 前向超额」试验矩阵（`research.trial_matrix`），一次算完，口径完全一致；DSR 的 `n_obs` 传 `n_eff`（防重叠窗口把显著性放大），PBO 固定 16 块、期数不足直接拒绝。公式与实现均为纯标准库重写（参考仓库 `stock-picker` 无 LICENSE，只借方法不复制代码）。

前向超额统一用**可执行口径**（与账本一致）：信号日 d 的排名 → **T+1 开盘价入场 → 再持有 h 个交易日开盘价出场**，基准用相同两个日期的指数开盘价；不用 d 日收盘价当入场价（快照收盘后才生成，那是 same_close 前视）。参与检验的股票池是 `screen(..., require_trend=True)` 的候选（年线已验证），不把没验证趋势的股票混进横截面。

快照库只有 1~2 个交易日时：IC/随机基线/尾部超额均报「截面天数 < 10」，DSR/PBO 同样拒绝，Kendall W「至少需要 3 期」，相位「不足 20 个交易日」——全部拒绝，符合设计。

### 历史面板离线重放（`panel` + `research --panel`，C1）

在线快照库每周累积 1 天，IC=0.05 功效要 35 个截面 ≈2.9 年——为了**现在**就让八项检验有真实答案，`panel.py` 把 [CNEquity](https://github.com/rootSunc/CNEquity)（Apache-2.0）本地数据湖构建成历史面板，供 `research --panel` 一次性离线重放：

- `python -m lt_screener panel build --lake-root <cnequity data_root>` → `data/history_panel.sqlite`：
  - `snapshot` 表与每日快照库**完全同构**（含窗口内退市股——防幸存者偏差；CNEquity 自动恢复退市股日线），`screen()` 看到的行与主链路一模一样，规则单一路径不受破坏；
  - 财务指标按 **announce_date（首次披露日）PIT 对齐并按 announce_date 排序**（公告日与报告期非单调，只有按公告日排序后「遇到未公告即停」才成立）：快照日 d 只能看到 d 之前已披露的最新报告期；限定 `statement_type='indicator'`，`consolidation` 仅在确有非空值时按合并口径过滤；同一 (股票, 公告日, 报告期, 指标) 多值冲突时取最大值并记 gap（确定性，不依赖 parquet 行序）；估值（pe_ttm/pb/total_mv）用湖的逐日 valuation_metrics，亏损公司 0 占位转 None；
  - 行业按湖的 `industry_members` **as_of_date 截面快照直取**（`classification_system='sw'`、二级码，取 ≤ 快照日的最近一期，不依赖 parquet 行序，退群股之后自然为 None）；
  - `close_to_ma250` 从湖内日线 + 复权因子现算（分子分母同一复权序列，比值与复权方向无关）；不足 250 个交易日 → None（次新走 trend 缺失分支）；
  - `bar`/`bench` 存价格序列，`research.forward_excess` 直接消费——历史前向超额**不联网**；
  - 湖没有的数据（如逐日股息率）置 None 并写进 `panel_meta` 的 gap 清单，交给因子数据质量守卫（B2）显式处理，不静默造数。
- `python -m lt_screener research --panel data/history_panel.sqlite`：快照与前向超额全部离线读面板；面板快照日是**月度截面**，与 `--sample-plan`（周网格）互斥。回补 2023 分红后 `dividend_yield` 覆盖 `2023-01-11..2026-12-31`，4 维试验矩阵共同有效日 **35 期**（可正常出 PBO：0.6414，DSR 0.3131）；剔除股东回报的同口径三维同为 35 期，可复现旧 R-19 的 PBO 对照（0.7653）。
- **维度覆盖门槛与披露**：试验矩阵（`trial_matrix` / `random_weight_baseline` / `evaluate_all`）对每个维度算「(日期, 有分股票) 格子里的非空覆盖率」，低于 `min_dim_coverage=0.5`（或零覆盖）的维度直接剔除，剩余维度权重按 `engine.score_pool` 同口径重归一；`dropped_dims / effective_weights / dim_coverage / min_dim_coverage` 在 `evaluate_all(...)["weights"]` 与 CLI `[权重]` 行输出，报告第二、四、五节各插一条「权重口径」注明实际生效维度与权重（统一四维护下 2024–2026 全 36 期均为 30/25/30/15）。
- **单期回放示例（回归核对）**：`PYTHONPATH=src python scripts/replay_pick.py --as-of 2025-01-01 --until 2026-12-31 --top 10,20,30`。取面板里 ≤ `--as-of` 的最近快照（示例为 2024-12-31），用同一 `screen(..., require_trend=True)` 打分，按 `research.replay_performance` 的 T+1 开盘等权买入 → `--until` 收盘卖出，同时给基准（`bench` 表，000300.SH）与候选池/全市场等权对照，写 `out/research/回归示例_<日期>建仓.md`。单期 n=1 只作描述性核对，系统性结论仍看八项检验。
- **多期分层回放（评分可靠性）**：`PYTHONPATH=src python scripts/replay_horizons.py --horizons 120,250,500 --top 10,30` → `out/research/多期回放_评分可靠性_YYYYMMDD.md`。对面板每个快照日打分，按 T+1 开盘买 → 120/250/500 交易日开盘卖（基准 000300 同区间），逐信号日算 Top10/Top30、候选全体等权、末位 30、得分五分位、rank IC，跨信号日做均值检验并同时给 naive t 与重叠修正 n_eff t。**当前结论（2027-01-02，R-22）**：Top30 相对候选池等权在三个持有期一致为负（−2.7% / −5.8% / −12.7%），五分位不单调、IC≈0，评分排序无可靠证据；候选池（排雷+趋势）相对沪深 300 有正超额但样本短（2 年 n_eff≈1.2）。
- **2023 分红回补三道关核验（R-27）**：`PYTHONPATH=src python scripts/verify_ca_backfill.py --lake ../cne-lake/data/cnequity --panel data/history_panel.sqlite --baseline <10:45:30 基线> --out "out/research/2023分红回补核验_YYYYMMDD.md"`。只读核验 2023 分区完整性（4,269 行、0 重复）、PIT 与送转边界（分红覆盖 `2023-01-11..2026-12-31`、18,336 条事件与前缀索引一致、2024-01 快照 5,342 行零不一致）与旧字段 20 项逐行零漂移。回补后 `dividend_yield` 总体覆盖 75.8%（2024–2026 各 100%），36 个有候选快照全期四维 30/25/30/15，**跨年分段标签撤下**。
- **湖一致性自检（面板构建前置闸门，R-28）**：`panel.build()` 现在先跑 `panel.verify_lake_consistency(lake_root)`——对照 DuckLake catalog 活跃数据文件（`end_snapshot IS NULL`）与磁盘 parquet：**悬空引用**（catalog 指向不存在的文件，曾致 compact/取数 FileNotFoundError）与**孤儿 parquet**（退役残留被面板目录扫描重复计入）均直接 `PanelError` 阻断构建；`ducklake-*.parquet`（`path_is_relative=1`）是 inlined data 逻辑名，自动跳过；无 catalog 的合成湖跳过。结果写入 `panel_meta.lake_consistency`。2027-01-02 实测清出 99 个退役孤儿（instruments 1 / trading_status 2 / adj_factors 81 / financial_statement_items 15，备份于湖外），其中 instruments 孤儿曾把 106 只票的 `listed_date` 覆盖成数据接入日、82 只 `delist_date` 被提前；adj 孤儿影响 4,335 格 `close_to_ma250`。**面板构建前若做过 compact/回补清理，自检会先拦住这类污染。**
- **SH1/SH2 前瞻影子台账逐期记录（R-28）**：`PYTHONPATH=src python scripts/shadow_ledger.py`（`--panel data/history_panel.sqlite`）。对台账月份（信号快照=上月末最后有候选快照）记录候选池只数、V0/SH1/SH2/SH3 Top30 名单（含行业）、相邻快照换手（1−交集/30）、Top30 最大 SW 二级行业占比；120d 超额在 bars 覆盖出场日前标「待填」，bars 到期后重跑同一命令幂等补录。名单存 `out/research/shadow_ledger_records.json`，台账 `out/research/SH1_SH2_前瞻影子台账.md` 第三节按月填行。候选池 <300 自动触发告警备注。
- **补指标核验（4 个 0 覆盖指标接上数据源）**：`PYTHONPATH=src python scripts/panel_metric_fill.py --panel data/history_panel.sqlite --baseline <补指标前面板> --out "out/research/补指标核验_YYYYMMDD.md"`。`src/lt_screener/panel.py` 由财报三表派生 net_margin / ocf_to_netprofit / debt_ratio（announce_date PIT），由 corporate_actions 现金分红按 365 天窗口算 dividend_yield。**当前结论（2027-01-02，R-24/R-27 统一四维护）**：四指标覆盖率 99.0% / 76.9% / 99.4% / 75.8%，激活资产负债率排雷 10,037 次、现金流背离排雷 85,436 次，候选池 50,406→31,071（R-28 孤儿清理后）；回放 Top30−候选池 +0.55%/−0.96%/−6.58%、相对基准 +2.64%/+6.43%/+5.21%，t_eff 仍不显著；2024–2026 全期有效权重统一 30/25/30/15。
- **归因重跑与年度正收益验收**：`PYTHONPATH=src python scripts/score_refit.py --horizons 120,250,500 --top 30 --out "out/research/评分归因与重构_补指标后_YYYYMMDD.md"` 与 `PYTHONPATH=src python scripts/annual_year_start.py --out "out/research/年度正收益检验与验收口径_YYYYMMDD.md"`。**当前结论（2027-01-02，R-25/R-27/R-28 统一四维护 + 湖孤儿清理后）**：综合分是避雷器不是选股器（Top30−候选池 +0.55%/−0.96%/−6.58%，t_eff 不显著）；G2 的 2026Q2 回撤 −9.5%/−12.3%/−7.6%、90 组网格 7/90（去重后 3 个独立方案）、滚动前向 +2.37%（衰减 ~65%）；「每年初高分股当年绝对正收益」**0/90 组能做到**——2025 Top30 +30.08%（超额 +11.65%）、2026 Top30 −10.94%（超额 +4.45%），年度绝对收益由大盘 β 主导（2025 β 0.96、2026 β 0.71）。验收改为分层护栏：年度绝对收益只作监控项，主看相对基准/候选池超额、尾部区分度、样本外稳健与池子 <300 只运维阈值；默认 `rules.json` 不动，成长行业中性开关与估值只罚极端贵先进影子组合。
- **评分改动评审条款（反过拟合红线）**：见 `docs/评分改动评审条款.md`。四条红线：① 样本外方向不反转 + 不得量级坍塌（样本外 ≥ 静态 ×50%）+ 优于同池 V0；② 逐年打勾且不得单年深度回撤（统一四维护不再分段，历史分段底盘的引用边界见条款）；③ 试验数 M 按逐股打分去重计，DSR ≥ 0.95 且 PBO ≤ 0.5；④ 改动须有结构理由、禁为凑年度正收益加补丁，先跑 2–4 季度影子组合。去重核验 `PYTHONPATH=src python scripts/dsr_dedup_audit.py` → `out/research/去重试验数与DSR_PBO核验_20270102.md`：统一四维护官方 `research --panel`（M=31，35 期）**DSR 0.3131、PBO 0.6414**；同口径三维 **PBO 0.7653**；90 组网格去重后 80 个独立方案、「7/90 通过」去重后 3 个、全部人工方案去重后 87 个，按 M=87 重算 V0 DSR 0.1680、最优 0.4982、PBO 0.4604（旁证）→ 默认 `rules.json` 不动，SH1/SH2 继续影子跟踪（第一期 2027-01 已建账，见 `out/research/SH1_SH2_前瞻影子台账.md` 与 `scripts/shadow_ledger.py`）。
- **评分归因与重构（旧基线 09:04:32，R-23 历史记录）**：`PYTHONPATH=src python scripts/score_refit.py --horizons 120,250,500 --top 30` → `out/research/评分归因与重构_YYYYMMDD.md`。先算指标覆盖率与**有效权重**（当前湖里净利率/现金流/负债率/股息率 0 覆盖 → 实际只由 ROE 21.2% · PE 21.2% · 营收增速 14.7% · 净利增速 14.7% · 毛利率 14.1% · PB 14.1% 决定），再做单指标/维度/综合分 IC、十分位、截面 FM 回归（数据权重），随后比较 8 种重设口径、90 组权重网格（G/Q/V/S 全市场百分位）、净化训练/测试切分与滚动前向拟合。**当前结论（2027-01-02，R-23）**：数据不支持「调权重即可变好」——成长全市场百分位（营收3:净利1）全样本把 Top30−候选池从现行 −2.70%/−5.76%/−12.71% 改到 +7.28%/+32.15%/+80.46%，但 2026 年 4–6 月为 −16.6%/−20.7%/−24.3%，90 组网格 0 组跨年为正，滚动拟合仅 +1.83%（t_eff 0.36）；故默认 `rules.json` 不动，综合分定位为「避开底部 D10」的排雷排序，估值/质量的方向与 0 覆盖指标属口径问题，单列改进建议。
- **依赖边界**：读湖需要 `polars`（`pip install cnequity` 的环境里跑 `panel build`）；主链路保持纯 stdlib，`research --panel` 只在无 polars 时才报错。湖版本变化导致列名不符 → `PanelError` 明确报错，不静默错数。
- 已知边界：ST 历史状态需湖的 `trading_status` 回填（`cne backfill trading_status`）；面板用当前名，name_contains 排除照常工作。

### 样本外截面日抽样（`sample-plan`）

样本外检验要的不是「每天」，而是**事前固定、等距非重叠**的截面日（每天算会让重叠窗口把 `se` 低估、t 值放大：60 个逐日截面 / h=20 时方差膨胀 V ≈ 17.8、t 放大 √V ≈ 4.2 倍，`n_eff = n/V ≈ 3.37`）。详见 `docs/样本外验证_截面日抽取方案.md`，落地在 `sampling.py`：

- 锚定日 `2026-12-30`（rules v3 冻结）之后，**每周最后一个交易日** = 1 个网格点（对齐周五 18:40 CI；周五休市回退到该周前一交易日，整周休市无网格点）；
- **S20**（主终点）：每 4 周 1 个（≈20 交易日，~12 个/年）；**S60**：每 12 周 1 个（≈60 交易日，~4 个/年，S60 ⊂ S20）；相位由 `seed=42` 决定；
- `research --sample-plan config/research_plan.json` 时 IC **逐 horizon 只用各自样本日**（`dates_by_horizon`），其余快照日不进 IC 面板；报告头显示命中进度；S20/S60 非重叠 → n_eff≈n、V≈1.01~1.02；
- 不传 `--sample-plan` 时是**探索集**（全部合格快照日，窗口高度重叠）：`evaluate_all` 用交易日历自动算 `V = 1 + (2/n)·Σ_{i<j} max(0,1−Δ_ij/h)`、`n_eff = n/V`，`ic_summary` 的 t/p **按 n_eff 计算**（保留 `t_naive/p_naive` 对照），报告标「探索集，不进判决」并在表格列出 `n_eff / V`；缺失交易日历时退化为序列内相邻日近似（只会高估重叠，更保守）；
- 功效：`required_n(ic, sd, m)`。m=10、sd=0.08 时 IC=0.08 要 14 个截面、IC=0.05 要 35 个（≈2.9 年）；**10 个截面只能排除「完全没信号」，不能证明「有信号」**；
- 合格性（有快照、覆盖闸门通过、audit 无 error、候选 ≥ 10）自动判定，**不按 IC 好坏剔除**；缺样本日不补、不顺延；改 `rules.json` 参数 → 换锚定日重来。

## 成交质量（`paper quality`）

`python -m lt_screener paper quality` 读 `data/paper.db` 的成交记录，出 `out/paper/成交质量.md`（+ `成交质量.json`）；`paper rebalance` 调仓后也会自动重写。

- **滑点** =（成交价 / 参考价 − 1）× 方向 × 10000（买入 +1、卖出 −1，成本为正）；参考价是滑点前的执行价（开盘口径 = 开盘价，同收盘口径 = 收盘价）——正常应等于 `config/paper.json` 的 `slippage`（0.1% = 10bp），偏差可反查四舍五入到分或口径混用；
- **隔夜跳空** =（参考价 / 信号日收盘 − 1）× 方向 × 10000：信号在信号日收盘后才有、次日开盘才能成交，这段跳空是正数就是成本；只在开盘口径且记到信号日收盘价时统计（同收盘口径没有这段）；
- **费用** = 费用 / 成交额 × 10000；**合计摩擦** = 费用 + 滑点成本 + 隔夜跳空成本（元）；总览之外按调仓日汇总；
- 成交记录新增三列 `ref_price` / `signal_close` / `basis`（老库自动 `ALTER TABLE` 补列）；**早于这次改动的成交没有参考价**，只计成交额与费用，报告里会显式写「数据缺口 N 笔」而不是当 0 滑点。

## 前视检查与对账（`audit`）

`python -m lt_screener audit` 纯本地、离线：对 `data/paper.db` 逐日重放（现金 ±0.02、`equity=cash+mv`、`nav=equity/initial`、持仓数），逐笔回放 `lots`（卖空/T+1 违规/未来交易），重算每笔费用，校验 nav 口径（`open` 必须 `signal_date < date`、`same_close` 必须相等）；对 `data/screener.db` 校验 PIT（`notice_date ≤ snap_date`）、`close > 0`、`trade_status` 合法、缺 `notice_date` 记 warn。有 error → 退出 1，报告写 `out/audit/对账审计_<日期>.md`。

## 自动周跑（GitHub Actions + 外部 cron）

- `.github/workflows/weekly.yml`：`workflow_dispatch`（`trade_date` / `preview` / `notify` 三个输入）为主入口，`schedule`（周五 10:40 UTC = 北京 18:40）仅兜底——原生 schedule 实测会延迟数小时，准点靠 `ops/cron_dispatch.mjs`（Cloudflare Worker，`wrangler.toml` 配 `crons = ["40 10 * * 5"]`，调 `workflow_dispatch`，`fetch` 支持 `?preview=1&notify=1&trade_date=`）。
- `preview=true`：`run --dry-run`（不落库，报告写到 `out/<date>/`）+ `check_state.py --preview`（断言 `result.json` 存在且观察池非空）；正式：`run` → `check_state.py`（断言快照库该日行数 ≥ 1000）→ `paper init`（无库时）→ `alerts` → `paper rebalance` → `paper eval` → `audit` → `ui`（刷新 `out/ui/index.html`）。
- 依赖版本：`pip install akshare==1.21.3 pandas exchange-calendars`（akshare 接口名常改，锁版本），装着后 CI 立刻跑 `python -m lt_screener.akguard` 校验版本与 10 个关键接口；升版本要同步改 workflow 与 `akguard.PINNED_VERSION`；
- 数据库用 `actions/cache`（`data/*.db` 不进 git）；报告用 `git add -f out/` + `git diff --cached --quiet` 幂等提交（无变化不发空提交，提交信息带 `[skip ci]`）；推送 `notify=true` + secret `LT_NOTIFY_WEBHOOK`（飞书/企微/钉钉/generic 自动识别，未配置则跳过不报错）。

## 可视化看板（`ui`）

`python -m lt_screener ui` 生成**单文件** `out/ui/index.html`（约 74 KB，CSS / JS / 数据全部内嵌，**零外部请求**，双击或 `file://` 打开即可）。只读本地产物，不联网、不写数据库：

| 页签 | 数据来源 | 内容 |
| --- | --- | --- |
| 观察池 | `out/<日期>/result.json` | 汇总卡（全市场 → 排雷 → 打分 → 观察池 → 均分）；30 只表（搜索 / 按维度或涨跌排序 / 行业筛选）；右侧详情：综合分环、四维权重条、18 项核心指标、公告风险标注；点击行或回车切换 |
| 排除漏斗 | `result.json` | 11 条排除规则命中数条形图（占全市场比例）+ 缺失指标提示 + 口径说明 |
| 模拟账本 | `data/paper.db` | 初始资金 / 总资产 / 现金 / 持仓市值 / 浮动盈亏 / 净值；持仓明细（成本、现价、盈亏、占比）；净值曲线（≥2 期时画 SVG，1 期给提示）；成交记录、账本事件；公告高危清仓提示 |
| 公告风险 | `out/alerts/alerts_latest.json` | 公告数 / 命中 / τ / 阈值 / 高危代码；逐代码风险分（0–1 条 + 是否超阈值）；命中公告列表（仅 `http(s)` 链接生成可点击链接） |
| 研究检验 | `out/research/样本日计划.json` | 锚定日 / 快照日 / m / 独立截面目标（`required_n(0.05, 0.08, m)` = 35）；S20 / S60 计划点数与已落库进度；八项检验的样本门槛状态（IC / 随机基线 / 尾部超额 / DSR / PBO / 子区间 / 训练持有切分 / Kendall W / 相位敏感性，待样本 / 可运行） |

保真与安全：所有文案、数字口径与原 `report.py` 看板、`paper.py` / `announcements.py` / `sampling.py` 一致；原 `out/<日期>/dashboard.html` 保留不动；数据以 `<script type="application/json">` 内嵌，`<` 转义为 `\u003c`（股票名含 `</script>` 不会提前闭合脚本块）；不嵌入 `meta.source` 的绝对路径；风险公告 URL 仅 `http/https` 可点击；空状态（未建账 / 无 alerts / 无抽样计划）给出对应生成命令，不伪造占位数据。窄屏（≤960px 单列、≤600px 指标两列）自适应；键盘可操作（Tab 切页签、←/→ 切页签、表行回车选择）。

### 本地自动刷新（`serve`）

`out/ui/index.html` 是静态快照，浏览器打开时不会自己抓行情。`serve` 把「抓取 → 重生成 → 打开即最新」做成一条常驻命令：

```bash
python -m lt_screener serve                 # http://127.0.0.1:18765/ ，启动后自动打开浏览器
python -m lt_screener serve --intraday 900  # 可选：盘中每 15 分钟预演（run --dry-run + ui，不落库）
```

- **调度规则**（北京时间，走 `trade_calendar`）：交易日 15:00 后、当天还没落库快照 → `run`（正式落库）→ `alerts` → `ui`，每天一次；交易时段 09:30–11:30 / 13:00–15:00 且 `--intraday > 0` → 距上次尝试超过间隔就 `run --dry-run`（不写快照库，页面加「盘中预演 · 未收盘」徽章）→ `ui`；盘前/午休/非交易日/当天已完成 → 不动。收盘刷新失败按 `--retry`（默认 600s）冷却重试。
- **只监听 127.0.0.1**：只有 `GET /`（最新看板，`Cache-Control: no-store`）与 `GET /api/status`（构建戳 + 刷新状态 JSON），没有写接口、没有外部请求。
- **自动重载**：仅在 serve 运行时往响应里注入一小段脚本（磁盘文件不改）：每 20 秒轮询 `/api/status`，发现 `built`（`date|built_at`）变化就 `location.reload()`；`--no-auto-reload` 关闭。
- **首次启动**：还没有任何结果时返回 2 并提示先跑 `run`；已有 `out/ui/index.html` 则立刻可看，后台刷新完成后页面自动更新。
- 说明：`--intraday` 默认关闭——盘中全量重算每次要拉 5585 只行情 + 5900 只基本面 + 300 只 K 线（分钟级、几百次请求），且成交额/量比/年线含未完成数据，只适合当预演看，不能落库也不该据此下结论。

## 已知边界（诚实清单）

- 财务指标来自东财「业绩报表」汇总口径，与原始财报可能因追溯调整有细微差异；
- 缺 `商誉/净资产`、`PE/PB 五年分位`、`三年复合增速` 三个维度（免费接口里拿不到整洁的全市场口径，故未纳入配置，避免用估算值凑数）；
- `股息率` 取东财「最新股息率」，与「近 12 个月实际分红」可能有差异；
- 打分是样本内相对排名，不是收益预测；规则参数从 `rules.py` 单一路径取（load_rules 带 schema 校验，run/research/paper/eval 共用 `engine.screen()` 一条评分路径，静态测试守卫防绕开）；因子层有数据质量守卫（方差趋零 / 真实池有效样本过少 → 丢弃并显式记录，绝不静默噪声打分）；`research` 已把 IC / 随机基线 / 尾部超额 / DSR+PBO / 子区间稳健性 / 训练持有切分 / Kendall W / 相位敏感性做成可复算的检验，但本地快照库目前只有 1~2 个交易日，六项全部被 gate 拒绝；DSR/PBO 的「试过多少组权重」目前只算了随机权重那一批（M = 1 + n_samples），历史人工试过的权重方案还没入账，DSR 的惩罚是**低估**的；按 `docs/样本外验证_截面日抽取方案.md` 的周度抽样，S20 才 ~12 个截面/年，要 35 个独立截面（≈2.9 年）才够 80% 功效检出 IC=0.05——**「规则是否长期有效」现在没有答案，只能按计划等样本**；
- 公告风险分的严重度系数与 τ=14 天是人工设定，未经过历史校准；alerts JSON 超过 `alerts_max_age_days`（默认 7 天）视为过期不自动清仓；
- 模拟账本只有向前记录：目前从 2026-12-30 建仓 1 期，样本极少，前几周盈亏更多反映市场风格而非规则有效性；`paper eval` 在样本不足时会明确拒绝出数（当前 0 回合、0 个走完窗口）；
- 相关性簇按 60 日收益单链聚类，只在调仓时对新开仓做上限约束，存量持仓随行情漂移可能临时超过 25%（不强制平仓，下期报告如实展示）；观察池（周报 TOP30）本身**不按行业/簇限制**，只给同簇提示；
- 「实时」的边界：行情是腾讯 qt 实时快照（秒级），但选股流水线是**按需/周频**跑（CI 周五盘后），不是盘中连续自动调仓；`serve` 解决的是「本地打开即最新」（收盘后自动更新当日榜、可选盘中预演），不等于实时推荐；盘中实时选股用 `run --dry-run --date <今天>`（预演，不落库），盯盘用 `watch --interval N`（终端轮询，无自动推送阈值告警）；
- 看板（`out/ui/index.html`）是**只读快照**：直接双击打开不会自动更新；要「打开即最新」用 `serve`（本地常驻：交易日收盘后自动跑 `run`+`alerts`+`ui`，可选 `--intraday` 盘中预演），或每次 `run` / `alerts` / `paper rebalance` 后重跑 `ui`（CI 正式流程已自动追加 `ui` 步骤）；看板不提供下单/编辑/写库入口；
- 公告风险（减持/问询/业绩变脸等）由 `alerts` 单独产出，**没有并入观察池筛选**：`run` 的 TOP30 可能包含刚发风险公告的股票，需要对照 `out/alerts/公告排雷_*.md`；自动清仓只作用于模拟账本；
- 趋势/60 日涨幅用前复权 K 线；腾讯失败回退新浪时是**不复权**序列（`metrics.kline_source=sina_raw`），除权股的年线比值会失真——目前只标记来源、未做修正，看到 `sina_raw` 应视为趋势未验证；
- 估值只有行业横截面 PE/PB，无 PE/PB 自身历史分位、无波动率/回撤/贝塔等风险刻画；股息率是「上一年度方案 ÷ 现价」而非严格近 12 个月；
- 免费接口有偶发限流（东财 push2 实测请求过大即断连，故行情改用腾讯）；代码表主路径（AKShare，约 5587 只）失败时降级巨潮列表（约 6199 只，含更多北交所/长期停牌代码），两套口径的股票池不完全一致；不构成投资建议。
