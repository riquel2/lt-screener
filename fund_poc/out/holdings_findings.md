# fund_poc 持仓接口实测发现

- **P1 date默认值（源码层）**: ['def fund_portfolio_hold_em(symbol: str = "000001", date: str = "2024") -> pd.DataFrame:']
- **P1 不传date实际返回**: rows=225, quarters=['2024年1季度股票投资明细', '2024年2季度股票投资明细', '2024年3季度股票投资明细', '2024年4季度股票投资明细']
- **P2 抓取结果**: top10表=180行, full表=1184行（其中截断于100行的报告期 900 个）
- **P4 全量持仓候选接口**: ['crypto_bitcoin_hold_report', 'fund_balance_position_lg', 'fund_etf_holdings_tx', 'fund_gold_etf_holding_js', 'fund_hold_structure_em', 'fund_individual_detail_hold_xq', 'fund_linghuo_position_lg', 'fund_portfolio_bond_hold_em', 'fund_portfolio_hold_em', 'fund_silver_etf_holding_js', 'fund_stock_position_lg', 'futures_cftc_commodity_commercial_holding_js', 'futures_cftc_commodity_noncommercial_holding_js', 'futures_cftc_currency_commercial_holding_js', 'futures_cftc_currency_noncommercial_holding_js', 'futures_hold_pos_sina', 'futures_position_rank_dce', 'futures_position_rank_gfex', 'futures_position_rank_other_dce', 'stock_circulate_stock_holder', 'stock_fund_stock_holder', 'stock_gdfx_free_holding_analyse_em', 'stock_gdfx_free_holding_change_em', 'stock_gdfx_free_holding_detail_em', 'stock_gdfx_free_holding_statistics_em', 'stock_gdfx_free_holding_teamwork_em', 'stock_gdfx_holding_analyse_em', 'stock_gdfx_holding_change_em', 'stock_gdfx_holding_detail_em', 'stock_gdfx_holding_statistics_em', 'stock_gdfx_holding_teamwork_em', 'stock_hold_control_cninfo', 'stock_hold_management_detail_cninfo', 'stock_hold_management_detail_em', 'stock_hold_management_person_em', 'stock_hold_num_cninfo', 'stock_institute_hold', 'stock_institute_hold_detail', 'stock_main_stock_holder', 'stock_report_fund_hold', 'stock_report_fund_hold_detail', 'stock_restricted_release_stockholder_em', 'stock_share_hold_change_bse', 'stock_share_hold_change_sse', 'stock_share_hold_change_szse', 'stock_shareholder_change_ths']

## 口径关结论
- **P1 实锤**：date 默认硬编码 "2024"，不传参静默返回 2024 年数据。
- **P2/P3 实锤**：fund_portfolio_hold_em 把 Q1/Q3 季报前十大（约10行）与 Q2/Q4 半年报/年报
  全量明细（恰好截断在100行，002001 2023Q2 占净值比例合计仅69.0%）混在同一年返回；
  必须显式逐年抓取、显式拼接、按报告类型物理分表。
- **P4**：akshare 无干净的基金全量持仓端点；全量持仓需另寻源（F10/定期报告 PDF），
  或接受 100 行截断（>100 只持仓的基金会静默丢尾部——占净值合计可实测检出）。
- 物理分表：holdings_top10.csv（季报前十大）/ holdings_full_truncated.csv（半年/年报全量+截断标记）。
  换手与集中度只允许用全量表且必须先验「占净值合计≈100%」，前十大仅用于风格与重合度监控。
  PIT 判断以公告日为准（季报滞后约15个工作日），不得用报告期末日。
