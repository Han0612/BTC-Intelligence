# M3-B 数据字典

仅包含 Binance、Bybit 的 BTCUSDT 与 OKX 的 BTC-USDT-SWAP，均为 USDT 结算线性永续。快照 instruments 给出交易所、合约 ID、类型和结算资产。接口与实测参数见[预检](m3b-api-preflight.md)。

|记录|单位与时间|处理|
|---|---|---|
|events|UTC 毫秒，event_ms 来自交易所，received_ms 为本机收包，stored_ms 为写入批次时间|按 exchange、channel、identity 唯一。source 区分 WS 与 REST。payload 保存标准化结果和可回查原始字段。元数据没有事件时间时留空。|
|trade|price 为 USDT/BTC，btc 为 BTC，amount 为 USDT 十进制字符串|Binance aggTrade 的 m=false 为主动买，Bybit publicTrade 的 S=Buy 与 OKX trades 的 side=buy 为主动买。T 或 ts 是成交时间。OKX tradeId 为聚合末笔，sz 已为总张数，不再乘 count。消息数不能跨所比较。|
|ticker、mark、index|USDT/BTC|成交取最新有效 trade，标记和指数分别取独立字段。OKX 用 markPx、idxPx，ticker.last 单独保留。premium = mark / index − 1。|
|oi|原始量 raw_oi，单边 BTC 为 btc|按下文转换。mark 与 mark_ms 最多相距 10 秒。缺价只保留数量。旧字段 usd_est 为 USDT 报价估值，OKX reported_usd 独立保存。|
|oi_samples、oi_5m|UTC 桶起点，原始事件时间及粒度|locally_sampled 为 1、5、15、60 分钟桶内最后一条有效实时观测，当前桶会更新，空桶不填。REST 历史 5 分钟 OI 标记 exchange_reported，禁止当作秒级实时数据。|
|funding、ticker.rate、settled|小数费率，interval_h 为小时|指示值与已结算记录分开。OKX fundingTime 为即将结算点，周期取 nextFundingTime 与它的差，历史取 realizedRate。Bybit 取 fundingIntervalHour，Binance 使用资金费周期查询。未知周期不折算。|
|book|bid、ask、spread 为 USDT，档位数量为 BTC|本地簿约每秒保存一次有效快照和更新 ID。bands_bp 按本所中间价计算。|
|liquidation|事件数、btc、estimated_usdt|LONG/SHORT 表示被强平方向。价格类型和流覆盖见下。|
|kline|开盘 UTC 分钟，OHLC 为 USDT，量为 BTC|Binance k.x 与 Bybit confirm 为 true 或 OKX confirm 为 1 才确认。OKX 取 volCcy。按交易所及开盘分钟去重，先到的有效官方来源保留。|
|flows、turnover|按事件时间对齐|分段保存每秒、每分钟主动买卖 BTC 和消息数。turnover 保留分钟 USDT 与越过水位的迟到数。recovered_trade 不混入实时 CVD。|
|health、gaps、clocks、rest_audit|UTC 毫秒|连接状态、故障区间、分所时钟估计和 HTTP 请求结果。未监控、受限、停止和健康零事件分别表示。|

## OI 与强平口径

按[Binance 未平仓合约定义](https://www.binance.com/en/academy/articles/what-is-open-interest)和 [OKX 持仓定义](https://www.okx.com/learn/what-is-open-interest)对每份未平仓合约计一次。Binance BTCUSDT openInterest 按 BTC 读取。[Bybit 公开 ticker](https://bybit-exchange.github.io/docs/v5/websocket/public/ticker) 优先用 singleOpenInterest 并检查与双边值的两倍关系，缺少单边值时双边除二。OKX 要求合约为 live、linear、面值币 BTC，张数 × ctVal × ctMult 转 BTC。实测面值 0.01 BTC、乘数 1，逐条对照 oiCcy，不一致拒收。此校验验证单位，无法独立审计交易所内部记账方式。

Binance forceOrder 的卖单对应多仓，按可得的成交均价或订单价估算。Bybit allLiquidation 按仓位方向和破产价记录。OKX 按 sell 对多仓、buy 对空仓并校对 posSide，依 [OKX 当前字段说明](https://www.okx.com/docs-v5/en/) 记录 bkPx 强平标记价。后者和 Binance 都是部分覆盖。数量乘价仅为估算金额，各所数据均为公开观测。

## 收口后的 OKX 时效判定

liquidation-orders 逐项使用 details.ts。原始接收时间减事件时间在 −3,000 至 60,000 毫秒内记为 realtime_candidate，更早记为 future_or_clock_skew，超过上限记为 delayed_or_historical。3 秒沿用快照时钟容差，60 秒取最短分析窗口，均为本地筛选规则，不代表交易所承诺。迟到和真实历史回送无法仅凭时间差区分。pre_run 标明事件时间是否早于该次启动，独立于时效判断。

所有明细照常去重入库。最新事件、观测窗口和实时延迟排除后两类。旧库按同一时间差规则只读重算。delivery_counts 保留分组条数，all_receive_ms 保留全量原始分位数。receive_ms 仅统计候选，corrected_ms 进一步要求时钟可信。预检也逐条分类，messages 对 OKX 强平仅计实时候选。

OKX 标记价配对要求合约匹配，两端事件时间相差不超过 3 秒，且距离 REST 收包均不超过 5 秒。event_skew_ms 统计两端事件时间差，pair_age_ms 为 WS 事件时间与本次 REST 收包的绝对差。
