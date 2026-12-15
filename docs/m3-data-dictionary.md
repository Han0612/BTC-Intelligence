# BTCUSDT 线性永续数据字典

采集范围为 Binance USDⓈ-M、Bybit linear 的 BTCUSDT。接口、路径和首包字段见[预检](m3-api-preflight.md)。所有时间为 UTC Unix 毫秒，价格为 USDT/BTC，数量为 BTC，费率为十进制小数。美元估值以 1 USDT ≈ 1 USD 为假设，未做汇率修正。

## 存储约定

`events` 使用 exchange、symbol、instrument_type、channel、source、identity、event_ms、received_ms、stored_ms、payload。唯一键是交易所、频道、标识，适用于当前单合约。raw 保留交易所原字段或合并后的 ticker 状态，历史行按端点标注来源，盘口为抽样后的重建结果。使用 SQLite json_extract 查询。received_ms 为应用读取完整消息或 REST 响应的时刻，stored_ms 为写事务内开始插入该批的时刻，不含最终 fsync。接收延迟是 received_ms − event_ms；写入延迟是 stored_ms − received_ms；年龄是查询时刻减 event_ms。REST 对照用 received_ms，event_ms 留空。历史区间时间不计入实时延迟。

|channel|含义及主要字段|
|---|---|
|ticker|mark 标记价、index 指数价、last 最新成交价。Binance 拼接最新已接收聚合成交并另存 last_ms；Bybit 从快照合并 delta，changed 记录字段最近一次推送时间。premium 为 mark/index − 1，仅表示标记价偏离，不是交易所加权溢价指数。rate 为当前指示费率，next_ms 为下次结算，interval_h 来自 BTCUSDT fundingInfo 或 fundingIntervalHour，未取得时为空。|
|oi|raw_oi、unit、sides、btc、mark、mark_ms、usd_est、basis。Binance openInterest 按未平仓合约单计，使用 REST time，每约 7 秒采样。Bybit openInterest 为双边，优先取 singleOpenInterest；缺单边时折半，raw.changed_ms 是上游字段最近推送时间。每约 5 秒记录当前 WS 状态，并非每次均发生 OI 变化。估值使用时间差不超过 10 秒的标记价格。|
|oi_5m|原生 5 分钟快照。Binance sumOpenInterest 和 sumOpenInterestValue；Bybit 保留原双边和单边。无配对价格不倒推估值。实时 OI 的 1/5/15/60 分钟变化使用目标时间之前 15 秒内最近样本，单位 BTC，无基准留空。|
|settled|交易所历史 fundingRate，时间为 fundingTime 或 fundingRateTimestamp，保留可用的 markPrice。与 ticker 分开。|
|trade|identity 为 Binance a 或 Bybit i。成交时间 T，price、btc、十进制字符串 amount、side、kind。Binance m 为真表示买方挂单，主动侧 SELL，q 是聚合量；Bybit S 为主动侧，v 为逐笔量。不同 kind 不合并。|
|recovered_trade|REST 缺口补取，与在线成交分表意存储。Binance 按缺失的聚合 ID 拉取，Bybit 仅在断点时间范围内筛选最近成交。恢复行不回写在线 CVD，不能直接与 trade 相加。|
|liquidation|Binance o.S=SELL 表示多仓被平，BUY 为空仓。优先累计已成交 z × 平均成交价 ap，缺少成交值时使用委托 q × p。每 1000 ms 最多推该合约一笔最大强平快照，部分覆盖。Bybit allLiquidation 的 S=Buy 是多仓被平，Sell 为空仓，v × 破产价 p。T 为事件时间。estimated_usdt 仅为观测估计。|
|book|盘口约每接收秒最多保存一次。uid 为更新 ID，seq 为 Bybit 跨层序号。bid、ask、spread 是买一、卖一和价差；bids、asks 保存价格与数量对，分别按价格降序、升序排列。bid_btc 和 ask_btc 是保留档数内的总量，imbalance=(买量−卖量)/(买量+卖量)。bands_bp 从中间价向外计算 25/50/100 bp 的买卖 BTC 量，两侧均覆盖时才给值，extent 为计算时可见边界。只反映挂单。|
|kline|官方已收盘 1 分钟合约 K 线，按开盘时间索引，含 open、high、low、close、btc 和原始数组。|
|accounts、top_accounts、top_positions、taker_ratio|5 分钟账户、头部账户、头部持仓和主动量比，后 3 项为 Binance。Bybit 全市场账户比为 buyRatio / sellRatio。两家另可从实盘计算主动量比。|
|validation|保留接收时最新 WS 与 REST 返回的标记价、指数价和费率，Bybit 另记录单边 OI。delta_bp 为相对 REST 标记价偏差。两个渠道采样不严格同步，配对时差另报。|

## 聚合、缺口和健康

- flows 按 exchange、period、segment、bucket 存储 1 秒和 1 分钟主动买卖量和去重条数。视图 derivative_trade_aggregates 给出 delta 与分段累计 cvd，分段起点为进程启动、断线或聚合 ID 缺口的本地时间。桶按交易所成交时间对齐 UTC，允许迟到，边缘桶可能不完整。CVD 是观测累计值，断点不拼接。只有 REST 回补的记录不参加计算。
- latest 和 report 提供 5 分钟在线成交量与 1、5、15、60、1440 分钟强平观测，按事件时间统计 (开始,结束]。没有事件时 observed 为空；monitored 还要求窗口内有足够的健康采样、无异常和缺口。部分覆盖不可外推。强平无稳定订单 ID，用原始字段指纹和同帧序号去重；跨帧完全相同的真实事件可能被合并。
- health 约每 2 秒写一次。attempts/success 对 WS 表示建连尝试/握手，对 REST 表示轮询/成功轮询（含重试）。Bybit OI 依托 ticker，单列状态，连接指标以 ticker 为准。gaps 保存检测原因、起点、恢复时间；结束时间代表恢复接收，无法证明期间数据齐全。runs、resources 保存起止、启动参数、进程 CPU 秒、Mac 峰值内存字节和数据库含 WAL、SHM 的磁盘占用。
- 对持续流按最近接收时间判陈旧。成交 15 秒、深度 5 秒、ticker 7 秒、OI 30 秒、对照 150 秒、历史轮询 900 秒、费率周期元数据 7200 秒。强平按连接和订阅心跳存活判定，45 秒阈值与事件频率无关。控制端超过 6 秒没有健康写入则提示过期。停止后不返回有效现价盘口。
