# BTC USDT 线性永续合约研究报告

2026-12-16T08:11:00+00:00 · 历史快照，禁止视为实时行情

## 可复算事实

末笔成交中位数 44424.40000 USDT，来源 binance、bybit、okx。标记价和指数价中位数分别为 44430.38527 和 44450.56000。

等效 8 小时指示费率按同期 OI 加权为 -0.00278%，参与 bybit、okx。
- binance 成交 44424.40000，单边 OI 未知 BTC，等效费率 0.00105%，时钟 trusted。
- bybit 成交 44420.20000，单边 OI 35360.55900 BTC，等效费率 -0.00446%，时钟 trusted。
- okx 成交 44425.50000，单边 OI 31402.15660 BTC，等效费率 -0.00088%，时钟 trusted。

|窗口|价格变化 %|同源 OI 变化 BTC|OI 来源|买入 / 卖出 BTC|Delta BTC|成交来源|观测多 / 空强平 BTC|强平来源|
|---|---:|---:|---|---:|---:|---|---:|---|
|1m|-0.01823|12.22580|bybit、okx|93.32380 / 111.06610|-17.74230|binance、bybit、okx|0.00000 / 0.00000|binance、bybit、okx|
|5m|0.00034|49.57610|bybit、okx|249.08850 / 341.97040|-92.88190|bybit、okx|0.62600 / 0.00000|binance、bybit、okx|
|15m|-0.24331|-4.35520|bybit、okx|960.54750 / 1284.66080|-324.11330|bybit、okx|0.63200 / 3.19100|binance、bybit、okx|
|60m|0.96251|333.99050|bybit、okx|9934.46320 / 8501.85470|1432.60850|bybit、okx|3.49940 / 50.03250|binance、bybit、okx|
|240m|未知|未知|无|未知 / 未知|未知|无|未知 / 未知|无|
|1440m|未知|未知|无|未知 / 未知|未知|无|未知 / 未知|无|

## 结构假设和触发证据

价格变化使用窗口内连续价格源。结构判断将价格和 OI 限制在共同来源。规则强度只计通过的条件。

- 1m 横盘，证据分歧。NO_SIGNAL，样本覆盖 1 分钟。
  - 主动成交失衡 -0.08681，门槛 ±0.15。成交量 204.38990 BTC，前序同口径窗口 117 个，中位数 431.75510 BTC。
  - 同源价格 -0.02059%，OI 0.01832%，对应门槛 ±0.10% 和 ±0.10%。
  - 覆盖降级、证据冲突或不足的项目包括 oi、structure、squeeze、crowding_conflict。
  - 多头和空头挤压分别缺少 comparable、flow、liquidation、oi_drop、price / comparable、flow、liquidation、oi_drop、price。
- 5m 横盘，证据分歧。DEGRADED，样本覆盖 5 分钟。
  - 主动成交失衡 -0.15714，门槛 ±0.15。成交量 591.05890 BTC，前序同口径窗口 22 个，中位数 1247.76415 BTC。
  - okx 最大单条 aggregated 记录 589136.40441 USDT，无法据此确认参与者身份。
  - 同源价格 0.00034%，OI 0.07431%，对应门槛 ±0.20% 和 ±0.20%。
  - LARGE_TRADE ，okx，符合 notional，规则强度 1，CONTINUE。
  - SELL_ABSORPTION_CANDIDATE ，bybit、okx，符合 flat、pressure，规则强度 2，CONTINUE。
  - SELL_PRESSURE ，bybit、okx，符合 pressure，规则强度 1，CONTINUE。
  - 覆盖降级、证据冲突或不足的项目包括 price、oi、structure、flow、squeeze、crowding_conflict。
  - 多头和空头挤压分别缺少 comparable、liquidation、oi_drop、price / comparable、flow、liquidation、oi_drop、price。
- 15m 横盘，证据分歧。DEGRADED，样本覆盖 15 分钟。
  - 主动成交失衡 -0.14436，门槛 ±0.15。成交量 2245.20830 BTC，前序同口径窗口 6 个，中位数 5337.25030 BTC。
  - okx 最大单条 aggregated 记录 589136.40441 USDT，无法据此确认参与者身份。
  - 同源价格 -0.24331%，OI -0.00652%，对应门槛 ±0.35% 和 ±0.35%。
  - LARGE_TRADE ，okx，符合 notional，规则强度 1，CONTINUE。
  - 覆盖降级、证据冲突或不足的项目包括 price、oi、structure、flow、squeeze、crowding_conflict。
  - 多头和空头挤压分别缺少 comparable、flow、liquidation、oi_drop、price / comparable、flow、liquidation、oi_drop、price。
- 60m 持仓变化小，证据分歧。DEGRADED，样本覆盖 60 分钟。
  - 主动成交失衡 0.07771，门槛 ±0.15。成交量 18436.31790 BTC，前序同口径窗口 0 个，中位数 未知 BTC。
  - bybit 最大单条 publicTrade 记录 3574321.40000 USDT，无法据此确认参与者身份。
  - okx 最大单条 aggregated 记录 2437202.23056 USDT，无法据此确认参与者身份。
  - 同源价格 0.96251%，OI 0.50278%，对应门槛 ±0.70% 和 ±0.70%。
  - LARGE_TRADE ，bybit、okx，符合 notional，规则强度 1，CONTINUE。
  - RAPID_PRICE_MOVE ，bybit、okx，符合 price，规则强度 1，CONTINUE。
  - 覆盖降级、证据冲突或不足的项目包括 price、oi、structure、flow、squeeze、book、crowding_conflict。
  - 多头和空头挤压分别缺少 comparable、flow、history、liquidation、oi_drop、price / comparable、flow、history、liquidation、oi_drop。
- 240m 数据不足，无法判断，数据不足，无法判断。INSUFFICIENT_DATA，样本覆盖 119 分钟。
  - 覆盖降级、证据冲突或不足的项目包括 price、oi、structure、flow、liquidation、squeeze、book。
  - 多头和空头挤压分别缺少 comparable、flow、history、liquidation、oi_drop、price / comparable、flow、history、liquidation、oi_drop、price。
- 1440m 数据不足，无法判断，数据不足，无法判断。INSUFFICIENT_DATA，样本覆盖 119 分钟。
  - 覆盖降级、证据冲突或不足的项目包括 price、oi、structure、flow、liquidation、squeeze、book。
  - 多头和空头挤压分别缺少 comparable、flow、history、liquidation、oi_drop、price / comparable、flow、history、liquidation、oi_drop、price。

## 成交与未成交挂单

- 5m bybit、okx 每桶 25 USDT。最大成交桶下界 44425，下方及上方高成交候选桶下界 未知、44425.00000。
- 15m bybit、okx 每桶 25 USDT。最大成交桶下界 44425，下方及上方高成交候选桶下界 未知、44425.00000。
- 60m bybit、okx 每桶 25 USDT。最大成交桶下界 44500，下方及上方高成交候选桶下界 44375.00000、44425.00000。
- binance 各侧至少 20 档。最近一分钟集中挂单桶下界 bids 44425（1.7 bp，59 个样本），asks 44425（1.7 bp，60 个样本）。
- bybit 各侧至少 50 档。最近一分钟集中挂单桶下界 bids 44425（2.2 bp，45 个样本），asks 44425（2.2 bp，60 个样本）。
- okx 各侧至少 400 档。最近一分钟集中挂单桶下界 bids 44400（-4.0 bp，60 个样本），bids 44375（-9.6 bp，39 个样本），asks 44450（7.2 bp，60 个样本），asks 44475（12.9 bp，30 个样本）。

## 历史验证

已统计到 2026-12-16T08:11:00+00:00。未出现的信号没有可验证样本。
- BUY_ABSORPTION_CANDIDATE 共 20 个事件，5 分钟非重叠样本 15，INSUFFICIENT_EVIDENCE。
- BUY_PRESSURE 共 24 个事件，5 分钟非重叠样本 14，INSUFFICIENT_EVIDENCE。
- CROSS_EXCHANGE_FLOW_DIVERGENCE 共 11 个事件，5 分钟非重叠样本 7，INSUFFICIENT_EVIDENCE。
- LARGE_TRADE 共 39 个事件，5 分钟非重叠样本 17，INSUFFICIENT_EVIDENCE。
- LONG_LIQUIDATION_CLUSTER 共 5 个事件，5 分钟非重叠样本 4，INSUFFICIENT_EVIDENCE。
- PRICE_DOWN_OI_DOWN 共 4 个事件，5 分钟非重叠样本 3，INSUFFICIENT_EVIDENCE。
- PRICE_DOWN_OI_UP 共 13 个事件，5 分钟非重叠样本 7，INSUFFICIENT_EVIDENCE。
- PRICE_UP_OI_DOWN 共 5 个事件，5 分钟非重叠样本 2，INSUFFICIENT_EVIDENCE。
- PRICE_UP_OI_UP 共 6 个事件，5 分钟非重叠样本 4，INSUFFICIENT_EVIDENCE。
- RAPID_OI_DOWN 共 12 个事件，5 分钟非重叠样本 6，INSUFFICIENT_EVIDENCE。
- RAPID_OI_UP 共 16 个事件，5 分钟非重叠样本 7，INSUFFICIENT_EVIDENCE。
- RAPID_PRICE_MOVE 共 31 个事件，5 分钟非重叠样本 12，INSUFFICIENT_EVIDENCE。
- SELL_ABSORPTION_CANDIDATE 共 15 个事件，5 分钟非重叠样本 9，INSUFFICIENT_EVIDENCE。
- SELL_PRESSURE 共 21 个事件，5 分钟非重叠样本 12，INSUFFICIENT_EVIDENCE。
- SHORT_LIQUIDATION_CLUSTER 共 8 个事件，5 分钟非重叠样本 4，INSUFFICIENT_EVIDENCE。
- VOLUME_SPIKE 共 9 个事件，5 分钟非重叠样本 6，INSUFFICIENT_EVIDENCE。

## 不确定性及后续观察

仅覆盖已接入合约，强平为公开观测。Binance、OKX 均只覆盖部分事件。缺口、监控不足、无可比来源时不能推断零值。时钟状态不能证明真实延迟达标。
关注同来源 OI、主动成交与强平是否持续同向，以及盘口集中区是否撤走。无法由此确认开仓方、持仓成本、吸收行为或未来收益。
