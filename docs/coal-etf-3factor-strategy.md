# 煤炭ETF 日线三因子策略（`coal_etf_3factor`）

单标的、日线频率：把账户均分为三份独立子仓位，分别由 **Wilder RSI(9)**、
**BIAS(40)**、**MFI(7)** 三路因子全仓进出各自那份，各占 **1/3 仓位**，互不共享、
互不递补。任一天总仓位 = 当前处于多头状态的因子路数 × 1/3（0 / 1/3 / 2/3 / 1）。
信号收盘生成、**T+1 开盘成交**。

## 一、指标定义

1. **Wilder RSI(9)**：涨幅/跌幅取前 9 个变化的简单均值作初值，之后
   `avg = (avg×8 + 当日值) / 9` 递推，`RSI = 100 − 100/(1 + avg_gain/avg_loss)`。
   实现见 `app/factors/trend.py` 的 `wilder_rsi`。
2. **BIAS(40)**：`BIAS = (close / MA40 − 1) × 100`（百分比）。MA40 为 40 日收盘
   简单均线。暖机期（不足 40 根 K 线）为 NaN。
3. **MFI(7)**：典型价 `TP = (high+low+close)/3`，资金流 `TP×volume`，按 TP 升降
   计入正/负资金流，`MFI = 100 − 100/(1 + Σ正/Σ负)`。实现见
   `app/factors/money_flow.py`。

## 二、信号规则（状态型）

每一路因子维护自己的「是否持有 1/3 仓位」状态；进入阈值与退出阈值之间保持原状态
不变；指标为 NaN（暖机期）时不触发、维持原状态：

| 因子路 | 建仓（买入该路 1/3 仓位） | 清仓（卖出该路 1/3 仓位） |
| --- | --- | --- |
| Wilder RSI(9) | `RSI ≤ 35` | `RSI ≥ 70` |
| BIAS(40) | `BIAS < -3%` | `BIAS ≥ +8%` |
| MFI(7) | `MFI ≤ 30` | `MFI ≥ 80` |

执行口径：每路 sleeve 各自管理 `initial_cash / 3` 的资金，触发建仓时以次日
**开盘价**把该 sleeve 全部买入（扣 `commission`），触发清仓时把该 sleeve 全部卖出。
当日收盘后更新三路目标状态，在下一交易日开盘执行；权益按当日收盘价估值。不存在
未来函数。

## 三、参数

| 参数 | 默认 | 含义 |
| --- | --- | --- |
| `rsi_period` | 9 | Wilder RSI 窗口（交易日） |
| `rsi_buy` | 35 | RSI ≤ 该值建仓 |
| `rsi_sell` | 70 | RSI ≥ 该值清仓 |
| `bias_period` | 40 | BIAS 均线窗口（交易日） |
| `bias_buy` | -3.0 | BIAS < 该值（%）建仓 |
| `bias_sell` | 8.0 | BIAS ≥ 该值（%）清仓 |
| `mfi_period` | 7 | MFI 窗口（交易日） |
| `mfi_buy` | 30 | MFI ≤ 该值建仓 |
| `mfi_sell` | 80 | MFI ≥ 该值清仓 |

## 四、示例

```bash
cd backend
python -m app.script backtest --strategy coal_etf_3factor --symbol 515220 \
  --start-date 2021-01-01 --end-date 2026-09-18
```

请求文件：`examples/batch_test/backtest_coal_etf_3factor.json`。请求级字段与其它单票
策略一致：`data_source`（`a_stock_data`）、`strategy_id`（`coal_etf_3factor`）、
`symbol`（`515220`）、`start_date`/`end_date`、`initial_cash`、`commission`、
`strategy_params`（上表参数）、`output_options.json` / `output_options.report`。

## 五、回测验证（如实记录）

数据为 515220 本地缓存日线，区间 2021-01-04 ~ 2026-09-17（1385 根）：

| 口径 | 总收益 | 年化 | 最大回撤 | Sharpe | 成交笔数 | 回合数 | 胜率 | PF |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `coal_etf_3factor`（默认参数, T+1 开盘） | +362.7% | +30.8% | 16.3% | 1.58 | 131 | 65 | 83.1% | 9.09 |

同期买入持有 +118.8%。

说明：本次运行环境中 TDX 行情节点均不可用，回测通过本地已缓存的 515220 日线完成
（`out/backtest_coal_etf_3factor.json` / `.html`），未做参数寻优。

这是单一标的、单一区间的历史结果（且 2021 年以来煤炭整体上行），不构成未来
收益保证。
