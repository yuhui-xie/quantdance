# ETF 全市场动态轮动策略说明

`etf_rotation_dynamic` 是横截面共享资金策略：**每个决策日从全市场 ETF 自动发现
候选池，而不是使用固定的行业清单**，再在池内按动量斜率排序做月度轮动。

实现代码：

- 策略：`backend/app/strategies/cross_section/etf_rotation_dynamic.py`
- 选池：`backend/app/strategies/cross_section/etf_dynamic_pool.py`

与现有 `etf_rotation` 的区别：

| | `etf_rotation` | `etf_rotation_dynamic` |
| --- | --- | --- |
| 默认池 | `config/etf_core_pool.json` 静态精选池 | `universe="etf_market"` 全市场 ETF |
| 池成员发现 | 可选 `pool_discovery`（9 大类，每方向 ≤2） | 流动性 → 资产分类 → 跟踪指数去重 → 相关性暴露组 |
| 去重口径 | 按行业方向 | 按**跟踪指数身份**（未知用清洗名称） |
| 组内上限 | 每方向 2 只 | 每个相关性暴露组 2 只 |
| 池规模上限 | ≤90 | ≤80（按近 120 日成交均额） |

## 1. 选池流程

每个决策日 `asof`，只读取 `date <= asof` 的 K 线，窗口按交易日截断，无前视。

```
全市场 ETF 面板（universe=etf_market，一次载入全历史）
        │
        ▼
1. 存在性     上市满 pool_min_listing_days（默认 182 自然日）
2. 流动性     近 120 个交易日中，正成交额日 ≥60 天
              且该窗口正成交额日均值 ≥500 万元
3. 资产分类   排除跨境 / 固收 / 期货商品 / REITs
              保留境内权益（宽基/行业/主题）、黄金、纳指100、标普500
4. 身份去重   每个跟踪指数身份只留 1 只（近 120 日成交均额最高）
              未知指数 → 清洗后的名称；增强型 → 增强|代码
5. 暴露组     近 120 日日收益两两相关（共同观测 ≥60 才计算）
              以 0.9 为阈值的完整连接聚类
6. 组内限额   每个暴露组最多 2 只，按近 120 日成交均额取代表
7. 池规模上限 最终代表池按近 120 日成交均额取前 80（eligible_scope 不截断）
        │
        ▼
动态代表池（≤80）→ 全池标准化综合分 → top_n
```

### 1.1 流动性

- `pool_min_listing_days`（默认 182）：首根 K 线距 `asof` 的自然日数。用自然日而非
  交易日，与"上市满 6 个月"的业务口径一致。
- `pool_amount_window_days`（120）：流动性窗口的交易日数。
- `pool_min_positive_days`（60）：窗口内**正成交额**的交易日数下限，用来剔除长期
  停牌 / 上市不足额 / 几乎无成交的僵尸 ETF。
- `pool_min_avg_amount`（5,000,000）：窗口内正成交额的日均值下限（单位：元）。
  成交额只认 `amount` 列，不拿 `volume` 换算或顶替——成交量与成交额单位不同，
  混用会让门槛变成不可解释的数字。缺 `amount` 的标的自然被剔除。

### 1.2 资产分类

判定优先级：

1. 登记表（见 §3）的显式 `asset_class`；
2. **交易所官方目录**（上交所 `subClass` / 深交所 `投资类别`，见 §1.6）；
3. 名称关键词兜底。

SSE 官方子类码映射：

| `subClass` | 官方含义 | 本策略归类 |
| --- | --- | --- |
| `01` | 单市场股票（沪） | 境内权益 |
| `03` | 跨市场股票（沪深京） | 境内权益 |
| `09` | 科创板股票 | 境内权益 |
| `31` | 跨市场股票（含科创板/创业板） | 境内权益 |
| `02` / `32` / `37` | 国债/科创债/可转债 | 固收，排除 |
| `05` | 交易型货币基金 | 固收，排除 |
| `06` | 黄金 | 黄金，保留 |
| `08` | 跨市场股票（沪港深京） | 跨境，排除 |
| `33` | 跨境 | 跨境，排除；**纳指100/标普500 除外** |

SZSE `投资类别`：`债券基金` / `货币市场基金` 排除；`商品基金` 中黄金保留、其余
按期货商品排除；`股票基金` 保留，跨境由 ETF 名称或跟踪指数名称补判。
**`其它基金` 不直接排除**：官方 `1000_LF` 会把深市 6 只黄金 ETF 归入该类，
先用跟踪指数（`AU9999` / `SHAU` / 含"黄金""上海金""金9999"）把黄金捞回来，
再识别商品期货，最后才按其它排除；`混合基金` / `ABS` 仍直接排除。

**明确放行两只美股宽基**：跟踪指数代码 `NDX` / `NDX100`（纳指100）与
`SPX` / `SP500`（标普500）的 ETF 保留为 `us_nasdaq100` / `us_sp500`。
有官方代码时只认代码，因此"纳指科技(NDXTMC)""标普500消费(SP5CSSUP)"等子行业
仍按跨境排除；无代码时才退回名称（"纳斯达克100""纳指100""标普500"）。跨交易所
的 `NDX`/`NDX100`、`SPX`/`SP500` 会归一成同一身份，便于去重。

名称规则的兜底顺序为：

1. **跨境**：`QDII`、`纳斯达克/纳指`、`标普`、`恒生/港股/中概`、`日经/德国/法国/
   欧洲/越南/印度/韩国/沙特…`、`海外/全球/亚太/亚洲`、`沪港深/沪深港/深港`、
   `新兴亚洲` 等。**深市同时检查跟踪指数名称**（`official.tracking_index_name`）：
   "中证沪港深互联网""中证沪港深黄金产业"等短名不带跨境词的产品会被识别并排除。
   **若文本是 A 股口径（含 `A股` / `A50互联互通` / `MSCI CHINA A`），先剔除
   标普/恒生/MSCI 再判**："标普中国A股红利""MSCI中国A股国际通""MSCI中国A50
   互联互通""恒生A股" 都是境内 A 股标的，不应因指数系列名被判跨境；
   `港股/沪深港/亚洲` 等其余跨境词仍然生效。裸"国际"不作为跨境词
   （避免误杀"MSCI中国A股国际通"）；
2. **固收 / 现金管理**：`债/国债/可转债/转债/政金/信用债/城投`、`货币/存单/短融/
   理财/逆回购`，以及场内货基常见短名 `快线/快钱/天利/天天金/天添金/日日金/
   日利/添益/添利/财富宝/活期宝/现金宝/收益宝/现金增利` 等。刻意不把裸"现金"
   当固收，避免误伤"自由现金流"权益 ETF。**固收判定先于黄金**，
   避免"华泰天天金ETF"这类名称含"金ETF"被误判为黄金（511670）；
3. **黄金**：名称含 `黄金/上海金` 的现货/商品类保留为黄金资产；`黄金股/黄金产业`
   归权益（仍保留）；
4. **期货商品**：`期货/商品期货/豆粕/能源化工/原油/白银/天然气` 等。只认
   "商品期货"，不认裸"商品"——"大宗商品ETF"是境内商品股权益；
5. **REITs**：`REIT`；
6. 其余归**境内权益**。

`跨境支付` 是 A 股支付产业链主题，不是跨境品种，已做例外放行。

### 1.3 跟踪指数身份去重

去重键优先级：

1. 登记表 `tracking_index[symbol]`（人工/历史档案的指数身份）；
2. **交易所官方目录**的跟踪指数代码（SSE `INDEX_CODE` / SZSE `拟合指数` 代码）；
3. 否则用**清洗后的名称**代理。

名称清洗会去掉括号内容、`ETF` 及其后份额/联接后缀、常见基金公司前缀（华夏、
易方达、华泰柏瑞…）、尾部份额类别字母，并归一常见指数写法
（如 `中证A500 → A500`、`创业板指 → 创业板`）。

因此"华夏沪深300ETF""易方达沪深300ETF"会合并为 `指数|沪深300`；增强型 ETF
默认使用 `增强|<symbol>` 作为身份，**每只增强 ETF 各自独立**——既不与普通 ETF
合并，也不再把跟踪同一指数的多只增强 ETF 合并（例如"华夏沪深300增强"与
"易方达沪深300增强"会分别保留）。`pool_enhanced_separate=false` 可关闭该行为。

同一身份下保留**近 120 个交易日成交均额**最高的一只；同额时取代码更小者，
保证可复现。该均额与流动性门槛使用同一个 120 日窗口、同一套计算口径
（窗口内正成交额的日均值），只读 `date <= asof` 的数据，不使用未来成交额。

### 1.4 相关性暴露组

- 用去重后候选近 `pool_corr_window_days`（120）个交易日的日收益；
- 两两 Pearson 相关，**共同观测不足 `pool_min_common_obs`（60）的配对不参与计算**
  （留作缺失，不猜测）；
- 以 `pool_corr_threshold`（0.9）做**完整连接（complete-linkage）聚类**：两个簇
  只有在**所有交叉配对**都 ≥ 阈值时才合并。不能用"有一条边就连通"的单连接代替，
  否则一条相关链的两端会被错误并进同一组；
- 每个暴露组最多保留 `pool_max_per_group`（2）只，按近 120 个交易日成交均额
  取代表（同样只读 `date <= asof` 的数据）；
- **最终代表池按流动性封顶**：所有组代表合并后，按近 120 日成交均额取前
  `pool_max_size`（默认 80）只。`eligible_scope` 不截断，仍作为标准化全域和
  月度检查的合格范围。

这一步把"名字不同但涨跌几乎同步"的品种（例如不同指数公司编制的同风格宽基、同一
产业的不同主题 ETF）收敛成一组，避免组内重复押注；同时不预设行业，能自然纳入
新上市的主题 ETF。

### 1.5 两个返回口径与月度锁定

选池接口 `discover_dynamic_etf_pool(...)` 返回 `EtfPoolSelection`（可元组解包）：

| 字段 | 含义 |
| --- | --- |
| `eligible_scope` | 通过存在性、流动性、资产分类的**合格范围**，尚未做身份去重与聚类 |
| `representative_pool` | 完成身份去重、暴露组聚类、组内限额后的最终代表池 |

策略侧通过 `monthly_pool_selection(asof, ctx, params)` 取池：**每个自然月第一次
被调用时，以该月第一个交易日为 `asof` 计算一次**，结果写入
`ctx.cache["etf_rotation_dynamic_monthly_pool"]`（含 `month` / `asof` /
`selection`），整月锁定复用。因此：

- 同一月内的决策日、月度检查日拿到的是同一份 `(eligible_scope, representative_pool)`，
  池成员不会随月内日期漂移；
- 池的计算窗口只读 `date <= 月初交易日`，后续检查日复用不引入前视；
- 进入下一个月才会重算。`screen` / `pick` 单点调用同样按该月月初计算。

### 1.6 交易所官方目录（可选增强）

实现：`backend/app/data_sources/exchange_etf_metadata.py`

- **上交所**：`https://query.sse.com.cn/commonSoaQuery.do?sqlId=FUND_LIST&fundType=00`
  一次返回全部 ETF 的 `subClass`、`INDEX_CODE`、`INDEX_NAME`、`listingDate`、
  `secNameFull` 等字段；
- **深交所**：优先取官方 xlsx 目录
  `https://www.szse.cn/api/report/ShowReport?SHOWTYPE=xlsx&CATALOGID=fund_etf`
  （含 `拟合指数`）与 `CATALOGID=1000_lf`（含 `投资类别` / `上市日期`）；
  xlsx 不可用时退回同一官方站点的 JSON 分页接口
  `https://fund.szse.cn/api/report/ShowReport/data?CATALOGID=1945` / `1000_lf`；
- **缓存**：快照随项目提交在 `backend/config/exchange_etf_metadata.json`，按交易所
  分别记录 `fetched_at`；**官方目录 30 天内直接读本地快照、不发请求**，超过一个月才
  在运行时做一次**增量更新**——新快照覆盖同代码记录，保留新快照中没有的旧成员（已
  退市/更名的历史 ETF）。某所抓取失败时保留该所旧缓存，另一所不受影响，并在
  gitignore 的 `backend/data/exchange_etf_metadata/state.json` 记录失败时间、
  进入 1 小时冷却（避免每次回测都卡在重试上，也不污染提交的快照）；
  两所都失败且无缓存时告警并退回名称规则。
- **深交所兜底**：深交所官方接口对高频抓取会直接断连。此时用项目已有的新浪 ETF
  名单确定深市代码，再逐只取东方财富基础信息（`FTYPE`/`FUNDTYPE`/`INDEXCODE`/
  `INDEXNAME`），记录标 `source=eastmoney`。兜底同样按月缓存；官方恢复后的下次
  月度刷新（或 `pool_official_refresh=true`）会优先重试并覆盖回 `source=official`。
  兜底不静默，会在 stderr 明确提示。
- **参数**：`pool_use_official_metadata`（默认 true）、`pool_official_refresh`、
  `pool_official_cache_dir`。

官方目录是**当前快照**，回溯历史时资产类别与跟踪指数身份的漂移很小；上市日直接
用于 182 天门槛，缺失时回退首根 K 线。若官方目录长期不可用，可考虑的替代接入：

- 项目已接入的 quantdb `etf_pcf`（含 `trackzs_etf_info` 跟踪指数信息）；
- Tushare `etf_basic`（`ts_code` / `index_code` / `index_name` / `fund_type`，需 token）；
- 东方财富基金 F10（逐只页面的“基金类型 / 跟踪标的”，适合增量补全）；
- 中国证监会/基金业协会的基金名录（更新慢，适合做交叉校验）。

深交所对高频抓取会直接断连，因此代码默认走缓存 + 低并发；手动刷新建议间隔使用。

## 2. 打分、过滤与轮动

### 2.1 因子与综合分

- **M40**：近 `slope_days`（40）根收盘价按首值归一化后的回归斜率 × R²；
- **M20**：近 `short_term_slope_days`（20）日同口径斜率；
- **量能比**：`LOG(近 5 日成交均额 / 紧邻其前 10 日成交均额)`。

综合分：

```
score = Z(M40) − 0.1 × Z(M20) − 0.1 × Z(LOG(5日均额/10日均额))
```

标准化域是 **`eligible_scope` 中当天可交易、且通过 3 道绝对过滤的部分**：先剔除
停牌/涨跌停、因子不可算、以及不满足 40 日斜率>0 / 20 日年化波动≤40% / 10 日涨幅
≤10% 的标的，再算均值/标准差（ddof=0），代表池成员用同一组参数换算 z；不可交易
或明显不合格的标的不会稀释 z。该均值/标准差写入
`ctx.cache["etf_rotation_dynamic_pool_stats"]`，并用于给旧仓（不在本月候选集内）
计算**公平分**（写入 `ctx.cache["etf_rotation_dynamic_fair_scores"]`），供
`rotate_threshold<1` 的惰性轮动比较。**旧仓公平分不做买入过滤**：即使当天不可
交易或不过 40 日斜率/波动/涨幅门槛，只要因子可算，仍用同一组均值/标准差算分，
避免因无法成交或临时不达标而被误判轮出。

### 2.2 买入门槛

候选（`representative_pool` 成员）除可交易、因子可算外，还须全部满足：

- 近 `raw_trend_days`（40）日**原始**回归斜率 > 0；
- 近 `vol_lookback`（20）日对数收益年化波动率 ≤ `max_annualized_vol`（40%）；
- 近 `recent_gain_days`（10）日简单涨幅 ≤ `max_recent_gain_pct`（10%）；
- 综合分 > `min_score`（默认 0）。

任一不满足即不进入候选；全部候选都不满足则空仓。

### 2.3 选出与 RSRS 门控

按综合分降序取 `top_n`（默认 1）。选出后对每只逐票计算
`RSRS = z(beta) × R² × beta`（18 日 high~low 回归、120 个 beta 的时序标准分），
要求 `RSRS > -0.5` 才允许持有；不达标者**不顺位递补**，该仓位留现金
（`top_n=1` 时即整月空仓）。**RSRS 数据不足（无法计算）时按放行处理**，
不因 K 线不够把新上市 ETF 挡在池外。

- `rotate_threshold`（默认 1.0）：1.0 为纯按得分轮动；调小可增加惰性、减少换手。
- 决策日由 `decision_frequency`（默认 `monthly`）统一控制，锚定自然月；本策略
  `decision_anchor` 默认 `start`（月初首个交易日），与月初锁池一致。

### 2.4 月初保持旧仓（高相关不换名）

月初新目标**非现金**且与旧仓**不同跟踪指数**时，若以下条件全部满足，则保持旧仓、
不轮动到新目标：

1. 旧仓**当日有报价且可成交**（停牌/涨跌停/无当日行时不保持），且 M40/M20 可算；
2. 旧仓 `M40 > 0` 且 `M20 > 0`；
3. 旧仓收盘价 ≥ `MA40`（近 40 日均价）；
4. 旧仓**未过滤公平分** ≥ 第一名综合分 − 0.5；
5. 新旧近 120 日收益相关性 ≥ 0.9，且重叠观测 ≥ 60 日。

满足时把第一名替换为旧仓（`top_n=1` 即本月继续持有旧仓），诊断行标
`role=keep_old`、`replaced=<新目标>`、`corr_new`、`overlap_days`、`ma40`。
旧仓不受 RSRS 门控约束（该规则的条件独立于 RSRS）。

### 2.5 空仓兜底：持有国债 ETF

所有买入路径都为空时（动态池为空、无候选、候选全被过滤、RSRS 全否决），
目标持仓改为国债 ETF（默认 `511010`），而不是留现金：

- `hold_bond_when_flat=true`（默认）启用；
- `flat_bond_symbol` 默认 `511010`；
- 诊断行标 `role=bond_fallback`、`reason`、`weight=1.0`；
- 若该 ETF 不在面板中会报错；当日停牌/涨跌停则告警并留现金；
- 买入后写入当前持仓缓存，下个月若仍空仓会继续持有它。

**闲置资金也买国债**：`use_bond_for_idle_cash=true`（默认）时，若选中标的的
权重之和 <1，把差额（闲置资金）全部配置到同一只国债 ETF，诊断行标
`role=bond_idle_cash`、`reason=idle_cash`、`weight=<残差>`。这样目标权重合计
≈1，剩余现金只剩整手/费用零头。关闭该开关则闲置资金留现金。

### 2.6 目标仓位权重

设选中数量 N、综合分 `score`、近 `vol_lookback`（20）日年化波动率 `VOL_20`：

```
target_vol = clip(0.18 + 0.06 × MAX(0, score − 1.5), 0.18, 0.40)
weight     = MIN(1/N, (1/N) × target_vol / MAX(VOL_20, 0.05))
```

- 权重以等权 `1/N` 为上限；波动率高于目标波动时按比例降权，差额默认买入国债
  ETF（`use_bond_for_idle_cash=true`），关闭时才留现金；
- 多标的总权重可小于 1，引擎按“再平衡开始时总现金 × 权重”分配；
- 权重变化本身也会触发再平衡（引擎比较 `(symbol, weight)` 签名）；
- 加权目标按**交易到目标股数**执行：只交易差异，权重不变的国债不会被卖出再买回，
  避免月度交接时的无谓换手；
- 空仓国债兜底权重为 1.0；旧仓保持时同样按公式算权重；
- 共享引擎已支持 `targets_by_date` 传 `{symbol: weight}`，原等权列表语义不变；
- 自定义权重与 `position_management` 不兼容（同时设置会报错）。

## 3. 可选登记表（历史档案）

默认读取 `backend/config/etf_asset_registry.json`；文件不存在时仅用名称规则。
也可以通过 `strategy_params.pool_registry_path` 指定其他路径（显式指定但不
存在会报错，不静默忽略）。

格式（字段均可选）：

```json
{
  "tracking_index": {
    "510300": "沪深300",
    "159915": "创业板"
  },
  "asset_class": {
    "513100": "excluded_cross_border",
    "159985": "excluded_futures"
  },
  "symbols": {
    "510300": {"tracking_index": "沪深300", "asset_class": "equity"}
  }
}
```

`asset_class` 可用值：`equity`、`gold`、`us_nasdaq100`、`us_sp500`、
`excluded_cross_border`、`excluded_fixed_income`、`excluded_futures`、
`excluded_reit`、`excluded_other`。
参考模板：`backend/config/etf_asset_registry.example.json`。

## 4. 参数

继承 `DecisionFrequencyParams`（`decision_frequency` / `decision_every_n` /
`decision_anchor` / `decision_month_nth` / `decision_warmup`）。

| 参数 | 默认 | 含义 |
| --- | --- | --- |
| `top_n` | 1 | 等权持有数量 |
| `slope_days` | 40 | M40 长窗回归窗口 |
| `short_term_slope_days` | 20 | M20 短窗回归窗口 |
| `short_term_damp_coef` | 0.1 | 综合分中 Z(M20) 的扣减系数 |
| `amount_recent_days` / `amount_baseline_days` | 5 / 10 | 量能比的近期/基线窗口 |
| `amount_surge_damp_coef` | 0.1 | 综合分中量能比 z 的扣减系数 |
| `rotate_threshold` | 1.0 | 轮动惰性阈值 |
| `require_raw_trend` / `raw_trend_days` | true / 40 | 原始斜率>0 门槛 |
| `max_annualized_vol` / `vol_lookback` | 0.40 / 20 | 年化波动率上限与窗口 |
| `max_recent_gain_pct` / `recent_gain_days` | 10.0 / 10 | 近期涨幅上限与窗口 |
| `require_positive_score` / `min_score` | true / 0.0 | 综合分下限 |
| `rsrs_gate` | true | 选出后 RSRS 门控 |
| `rsrs_regression_days` / `rsrs_zscore_days` | 18 / 120 | RSRS 回归窗与标准分窗 |
| `rsrs_threshold` | -0.5 | RSRS 必须严格大于该值（数据不足放行） |
| `keep_old_enabled` | true | 月初高相关时保持旧仓 |
| `keep_old_corr_window` / `keep_old_min_overlap` | 120 / 60 | 新旧相关性窗口与最少重叠 |
| `keep_old_corr_threshold` | 0.9 | 新旧收益相关性阈值 |
| `keep_old_score_gap` | 0.5 | 旧仓公平分允许落后第一名的分差 |
| `keep_old_ma_days` | 40 | 旧仓收盘价比较的均线窗口 |
| `hold_bond_when_flat` | true | 空仓时持有国债 ETF |
| `flat_bond_symbol` | 511010 | 空仓兜底/闲置资金国债 ETF 代码 |
| `use_bond_for_idle_cash` | true | 权重残差买入国债 ETF |
| `pool_min_listing_days` | 182 | 上市时长门槛（自然日） |
| `pool_amount_window_days` | 120 | 流动性窗口（交易日） |
| `pool_min_positive_days` | 60 | 窗口内最少正成交额日数 |
| `pool_min_avg_amount` | 5,000,000 | 窗口内正成交额日均值下限（元） |
| `pool_corr_window_days` | 120 | 相关性窗口（交易日） |
| `pool_min_common_obs` | 60 | 配对相关的最少共同观测 |
| `pool_corr_threshold` | 0.9 | 完整连接聚类阈值 |
| `pool_max_per_group` | 2 | 每个暴露组最多保留数 |
| `pool_max_size` | 80 | 最终代表池按流动性上限 |
| `pool_enhanced_separate` | true | 增强型是否按 `增强\|<symbol>` 独立去重 |
| `pool_registry_path` | null | 可选登记表路径 |
| `pool_use_official_metadata` | true | 是否使用上交所/深交所官方目录 |
| `pool_official_refresh` | false | 强制刷新官方目录缓存 |
| `pool_official_cache_dir` | null | 官方目录缓存目录 |
| `exclude_limit` / `exclude_suspended` / `limit_pct_threshold` | true / true / 9.5 | 池内可交易过滤 |

## 5. 运行

全市场选池需要足够大的 `max_universe`，否则 ETF 面板会先被请求层截断，
选池只在截断后的子集内进行（策略会在面板 <300 只时向 stderr 提示）。

```bash
cd backend
python -m app.script backtest --request examples/cross_section/backtest_shared_etf_rotation_dynamic_v2.json

# 或直接命令行（建议给足 max-universe）
python -m app.script backtest --strategy etf_rotation_dynamic --mode universe \
  --universe etf_market --start-date 2020-01-01 --end-date 2026-09-30 \
  --max-universe 3000 --report out/etf_dynamic.html
```

## 6. 注意

- ETF 日线来自 `a_stock_data`（mootdx，前复权）；`data_source=quantdb` 时 ETF 只有
  不复权日线，折算日会出现成倍跳空，跨折算日的收益/回撤不可用。
- 面板一次性载入全市场全历史，首次运行较慢；之后走本地 K 线缓存。
- 选池结果默认随回测落盘到 `out/pool_etf_rotation_dynamic_*.json`
  （`source=dynamic_pool`），可逐月核对成员与规模。
