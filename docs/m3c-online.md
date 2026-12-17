# BTC USDT 线性永续合约研究报告

2026-12-17T05:57:00+00:00 · 历史快照，禁止视为实时行情

## 可复算事实

末笔成交中位数 45074.40000 USDT，来源 binance、bybit、okx。标记价和指数价中位数分别为 45074.45000 和 45092.50000。

等效 8 小时指示费率按同期 OI 加权为 0.00868%，参与 bybit、okx。
- binance 成交 45075.40000，单边 OI 未知 BTC，等效费率 未知%，时钟 未知。
- bybit 成交 45074.40000，单边 OI 33723.63500 BTC，等效费率 0.01000%，时钟 未知。
- okx 成交 45073.30000，单边 OI 31776.13880 BTC，等效费率 0.00729%，时钟 expired。

|窗口|价格变化 %|同源 OI 变化 BTC|OI 来源|买入 / 卖出 BTC|Delta BTC|成交来源|观测多 / 空强平 BTC|强平来源|
|---|---:|---:|---|---:|---:|---|---:|---|
|1m|0.03040|5.50210|bybit、okx|48.57110 / 44.94280|3.62830|binance、bybit、okx|0.00000 / 0.00000|binance、bybit、okx|
|5m|未知|未知|无|507.33490 / 467.18260|40.15230|binance、bybit、okx|0.00000 / 0.00300|binance、bybit、okx|
|15m|未知|未知|无|未知 / 未知|未知|无|未知 / 未知|无|
|60m|未知|未知|无|未知 / 未知|未知|无|未知 / 未知|无|
|240m|未知|未知|无|未知 / 未知|未知|无|未知 / 未知|无|
|1440m|未知|未知|无|未知 / 未知|未知|无|未知 / 未知|无|

## 结构假设和触发证据

价格变化使用窗口内连续价格源。结构判断将价格和 OI 限制在共同来源。规则强度只计通过的条件。

- 1m 横盘，未见一致拥挤。VALID，样本覆盖 1 分钟。
  - 主动成交失衡 0.03880，门槛 ±0.15。成交量 93.51390 BTC，前序同口径窗口 12 个，中位数 未知 BTC。
  - 同源价格 0.03307%，OI 0.00840%，对应门槛 ±0.10% 和 ±0.10%。
  - CROSS_EXCHANGE_FLOW_DIVERGENCE ，binance、bybit、okx，符合 opposing，规则强度 1，START。
  - 覆盖降级、证据冲突或不足的项目包括 oi、structure、squeeze、book、funding。
  - 多头和空头挤压分别缺少 comparable、flow、history、liquidation、oi_drop、price / comparable、flow、history、liquidation、oi_drop、price。
- 5m 数据不足，无法判断，数据不足，无法判断。DEGRADED，样本覆盖 5 分钟。
  - 主动成交失衡 0.04120，门槛 ±0.15。成交量 974.51750 BTC，前序同口径窗口 0 个，中位数 未知 BTC。
  - binance 最大单条 aggTrade 记录 629148.06320 USDT，无法据此确认参与者身份。
  - okx 最大单条 aggregated 记录 750669.38016 USDT，无法据此确认参与者身份。
  - CROSS_EXCHANGE_FLOW_DIVERGENCE ，binance、bybit、okx，符合 opposing，规则强度 1，START。
  - LARGE_TRADE ，binance、okx，符合 notional，规则强度 1，START。
  - 覆盖降级、证据冲突或不足的项目包括 price、oi、structure、squeeze、book、funding。
  - 多头和空头挤压分别缺少 comparable、flow、history、liquidation、oi_drop、price / comparable、flow、history、liquidation、oi_drop、price。
- 15m 数据不足，无法判断，数据不足，无法判断。INSUFFICIENT_DATA，样本覆盖 14 分钟。
  - 覆盖降级、证据冲突或不足的项目包括 price、oi、structure、flow、liquidation、squeeze、book、funding。
  - 多头和空头挤压分别缺少 comparable、flow、history、liquidation、oi_drop、price / comparable、flow、history、liquidation、oi_drop、price。
- 60m 数据不足，无法判断，数据不足，无法判断。INSUFFICIENT_DATA，样本覆盖 14 分钟。
  - 覆盖降级、证据冲突或不足的项目包括 price、oi、structure、flow、liquidation、squeeze、book、funding。
  - 多头和空头挤压分别缺少 comparable、flow、history、liquidation、oi_drop、price / comparable、flow、history、liquidation、oi_drop、price。
- 240m 数据不足，无法判断，数据不足，无法判断。INSUFFICIENT_DATA，样本覆盖 14 分钟。
  - 覆盖降级、证据冲突或不足的项目包括 price、oi、structure、flow、liquidation、squeeze、book、funding。
  - 多头和空头挤压分别缺少 comparable、flow、history、liquidation、oi_drop、price / comparable、flow、history、liquidation、oi_drop、price。
- 1440m 数据不足，无法判断，数据不足，无法判断。INSUFFICIENT_DATA，样本覆盖 14 分钟。
  - 覆盖降级、证据冲突或不足的项目包括 price、oi、structure、flow、liquidation、squeeze、book、funding。
  - 多头和空头挤压分别缺少 comparable、flow、history、liquidation、oi_drop、price / comparable、flow、history、liquidation、oi_drop、price。

## 成交与未成交挂单

- 5m binance、bybit、okx 每桶 25 USDT。最大成交桶下界 45050，下方及上方高成交候选桶下界 45025.00000、未知。
- bybit 各侧至少 50 档。最近一分钟集中挂单桶下界 bids 45050（-2.6 bp，60 个样本），asks 45050（-2.6 bp，49 个样本）。
- okx 各侧至少 400 档。最近一分钟集中挂单桶下界 bids 45025（-7.9 bp，61 个样本），asks 45075（3.2 bp，59 个样本），bids 45050（-2.4 bp，33 个样本），asks 45100（8.7 bp，31 个样本）。

## 历史验证

已统计到 2026-12-17T05:57:00+00:00。未出现的信号没有可验证样本。
- BUY_ABSORPTION_CANDIDATE 共 1 个事件，5 分钟非重叠样本 0，INSUFFICIENT_EVIDENCE。
- BUY_PRESSURE 共 2 个事件，5 分钟非重叠样本 0，INSUFFICIENT_EVIDENCE。
- CROSS_EXCHANGE_FLOW_DIVERGENCE 共 4 个事件，5 分钟非重叠样本 1，INSUFFICIENT_EVIDENCE。
- LARGE_TRADE 共 4 个事件，5 分钟非重叠样本 0，INSUFFICIENT_EVIDENCE。
- RAPID_PRICE_MOVE 共 2 个事件，5 分钟非重叠样本 0，INSUFFICIENT_EVIDENCE。
- SELL_ABSORPTION_CANDIDATE 共 3 个事件，5 分钟非重叠样本 0，INSUFFICIENT_EVIDENCE。
- SELL_PRESSURE 共 3 个事件，5 分钟非重叠样本 0，INSUFFICIENT_EVIDENCE。

## 不确定性及后续观察

仅覆盖已接入合约，强平为公开观测。Binance、OKX 均只覆盖部分事件。缺口、监控不足、无可比来源时不能推断零值。时钟状态不能证明真实延迟达标。
关注同来源 OI、主动成交与强平是否持续同向，以及盘口集中区是否撤走。无法由此确认开仓方、持仓成本、吸收行为或未来收益。
