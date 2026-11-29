# 煤炭ETF 日线 MFI 超卖+趋势突破双入场策略（`coal_etf_mfi_trend`）

单标的、日线频率。在 `coal_etf_mfi` 的 20/80 超卖体系上扩展为**两种独立入场来源、
共用一笔仓位**的策略：超卖反弹入场与趋势突破入场。所有信号只使用当日及以前的
日线数据；信号在当日收盘后生成，于**下一个交易日收盘成交（T+1）**，无未来函数。

## 一、入场规则

### 1. 超卖反弹入场（`entry_source = oversold`）

空仓时同时满足以下三条才买入：

1. **超卖阈值**：`MFI(7) ≤ mfi_oversold`（默认 **30**，由原策略的 20 上调）；
2. **下降速率过滤**：`MA5(MFI)[t] − MA5(MFI)[t−2] ≥ -20`，即最近两日 5 日均 MFI
   的下滑幅度不超过 20 点，避免在 MFI 断崖式下跌途中入场；
3. **价格位置过滤**：信号日收盘价 `close ≤ MA20 × 1.01`，避免价格已经反弹过多。

### 2. 趋势突破入场（`entry_source = trend`）

空仓时同时满足以下条件才买入：

1. `55 ≤ MFI(7) ≤ 80`；
2. 收盘价**突破此前 60 个交易日的最高收盘价**（不含当日）；
3. 收盘价 **> MA60**；
4. 追高限制：收盘价 `≤ MA20 × 1.08` 且 `≤ MA60 × 1.15`。

两种入场互斥（超卖要求 MFI≤30，趋势要求 MFI≥55），同一时点只持有一笔仓位，
**共用资金**，不是两笔独立仓位。

## 二、离场规则

### 按入场来源的基本退出

| 入场来源 | 退出条件 |
| --- | --- |
| 超卖反弹 | `MFI ≥ mfi_overbought`（默认 80） |
| 趋势突破 | 收盘跌破 MA20，**或**相对「持仓以来最高收盘价」回撤 ≥ 8% |

### 共同失效规则（两类入场都适用，任一满足即退出）

- **A. 长时间未反弹**：持仓满 `min_hold_days`（默认 **30 个交易日**）后，收盘价
  **同时**低于 MA60 与入场参考价（入场日收盘价）→ 退出，避免无限等待反弹；
- **B. 高位动量转弱**：`EMA3(MFI) ≥ 65`，且其 3 日差值 **为负**（`< 0`），同时
  收盘价跌破 MA20 → 退出。

> 说明：规则 B 的 3 日差值实现为 `EMA3(MFI)[t] − EMA3(MFI)[t−3] < mfi_ema_diff_max`
> （默认 0，即要求动量已经转弱）。

## 三、参数

| 参数 | 默认 | 含义 |
| --- | --- | --- |
| `mfi_period` | 7 | MFI 窗口 |
| `mfi_oversold` | 30 | 超卖反弹入场的 MFI 上限 |
| `mfi_overbought` | 80 | 超卖反弹单的 MFI 离场阈值 |
| `mfi_decline_ma` | 5 | MFI 下降速率的平滑窗口 |
| `mfi_decline_lookback` | 2 | MFI 下降速率的比较间隔（DAY−2） |
| `mfi_decline_floor` | -20 | MA5(MFI) 差值下限 |
| `entry_ma_period` | 20 | 超卖入场价格过滤均线 |
| `entry_ma_buffer` | 0.01 | 超卖入场 `close ≤ MA20×(1+该值)` |
| `enable_trend_entry` | true | 是否启用趋势突破入场 |
| `trend_mfi_min` / `trend_mfi_max` | 55 / 80 | 趋势入场 MFI 区间 |
| `trend_breakout_lookback` | 60 | 突破回看的最高收盘价窗口 |
| `trend_ma_period` | 60 | 趋势入场须站上的均线 |
| `trend_max_ma_entry_mult` | 1.08 | 追高上限 `close ≤ MA20×该值` |
| `trend_max_ma_trend_mult` | 1.15 | 追高上限 `close ≤ MA60×该值` |
| `trend_exit_ma_period` | 20 | 趋势单跌破即离场的均线 |
| `trend_drawdown_pct` | 0.08 | 趋势单最高收盘回撤离场阈值 |
| `min_hold_days` | 30 | 共同规则 A 的持仓天数门槛 |
| `common_exit_ma_period` | 60 | 共同规则 A 的趋势均线 |
| `mfi_ema_period` | 3 | 共同规则 B 的 MFI EMA 窗口 |
| `mfi_ema_high` | 65 | 共同规则 B 的 EMA(MFI) 高位阈值 |
| `mfi_ema_diff_lookback` | 3 | 共同规则 B 的差值间隔 |
| `mfi_ema_diff_max` | 0 | 共同规则 B 的差值上限（须小于该值，0=差值为负） |

## 四、示例

```bash
cd backend
python -m app.script backtest --strategy coal_etf_mfi_trend --symbol 515220 \
  --start-date 2021-01-01 --end-date 2026-09-18
```

请求文件：`examples/batch_test/backtest_coal_etf_mfi_trend.json`。

## 五、回测特征（如实记录）

数据为 515220 本地缓存日线，区间 2021-01-04 ~ 2026-09-18（1386 根）：

| 口径 | 总收益 | 年化 | 最大回撤 | Sharpe | 回合数 | 胜率 | PF |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `coal_etf_mfi` 基线（7/20/80, level） | +229.1% | +23.2% | 15.2% | 1.33 | 19 | 84.2% | 8.69 |
| `coal_etf_mfi_trend`（本文, T+1） | +347.9% | +30.1% | 25.2% | 1.27 | 42 | 66.7% | 2.97 |

同期买入持有 +117.3%。

结论：新规则提高了总收益与年化，但**最大回撤从 15.2% 升到 25.2%、Sharpe 从
1.33 降到 1.27**，交易回合数翻倍以上、胜率与盈亏比下降。这是单一标的、单一区间
的历史结果（且 2021 年以来煤炭整体上行），不构成未来收益保证；参数与规则口径均
按需求原文落地（T+1 成交、EMA3(MFI) 3 日差为负），未做进一步寻优。
