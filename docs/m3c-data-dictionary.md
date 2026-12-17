# M3-C 数据字典

## 库边界与时间

显式指定 M3 行情库（application_id 0x4D334131，user_version 1）和派生库（0x4D334331）。时间均为 UTC Unix 毫秒。源库仅只读使用 runs、health、events、gaps、clocks。原始行情通过交易所、频道、事件时间和原始标识追溯。

|派生表|键和用途|
|---|---|
|meta|单行 since、settings、mode。记录原始运行、完整参数及配置 SHA-256。|
|minutes|b 为分钟右边界。body 按交易所保存冻结输入。elapsed 为六周期整轮计算及提交毫秒数，available 为可查询的本机时间，回放的 available 不代表当年实时可用时间。|
|decisions|主键 b、n 分钟。body 包含每条规则状态、触发条件、阈值、质量、特征与负面证据。|
|signals|id 为运行起点、配置哈希、分钟、周期和类型的确定性摘要。b、n 连接 decisions。type、episode、lifecycle、alert、direction、body 描述转移。END 行仅表示先前条件不再连续。|
|research|created 为研究生成时间。body 含每个事件的后续结果、按组统计及基准。相同结果重复计算不再新增副本。|
|worker|信号 PID、heartbeat 和运行标记。异常退出后以心跳时效为准。|

## 每分钟输入

- trade 保留最后一笔 event_ms、received_ms、stored_ms、source、clock_id、价格、age_ms、笔数、分侧 BTC 和 USDT、bins 与 largest。Binance aggTrade 与 OKX 聚合消息不作为逐笔笔数比较。只接纳正量、正常方向且名义金额符合价乘量的成交。
- candle 为该分钟已收盘记录，缺失不补。mark、index 和 trade 的 price 分开。oi.btc 读取 M3-B 规范的单边 BTC，保留原始口径和换算信息。缺少换算标记价时名义分解可为空。
- funding 保存指示 rate、interval_h、next_ms、equivalent。简单等效费率为 rate × 8 / interval_h，单位为小数。settled 单列最近可见的实际结算值。ratios 分 accounts、top_accounts、top_positions，各所独立保留。
- liquidation 分 LONG 和 SHORT，统计 events、btc、estimated_usdt。Binance 快照采用平均成交或委托价，Bybit allLiquidation 为破产价观测，OKX 为部分覆盖的强平标记价观测。OKX 只接纳实时候选，原标签异常或接收减事件时间超出 [−3000,60000] 毫秒均拒绝。无有效监控时为空。
- book 包含 bid、ask、mid、levels、samples、imbalance、bands 和 zones。bands 的键为基点，覆盖不足为空。zones 中 observed_seconds 是秒级样本命中次数，非连续驻留秒数。
- health 逐频道给出 observed_ms、gaps、complete、ratio、state。witness 证明写入端越过水位，clock 为该所时钟状态。保留源时间，不做跨所时钟替代。

## 决策和生命周期

window_start、window_end 定义左闭右开窗口。source_watermark 是冻结接收和写入的时限，evaluated_at 是判断时刻，detected_at 为该次信号记录时刻。analysis_window 单位为分钟。rule_version、config_hash、market_state、crowding、votes、evidence_count、thresholds、checks、negative_evidence、data_age_ms 和 quality_reasons 共同说明判断。

evidence.sources 逐指标列出入选所，实际排除集合为三所减该列表。coverage 是受监控时间比例，valid_fraction 是可用分钟比例，freshness_ms 给出当前输入时效。point 为独立时点信息，oi 为价格与 OI 同源样本，oi_only 保留仅按 OI 可比来源计算的变动。flow.cvd_btc 以本窗口为共同起点，by_exchange 为原所贡献，agreement 为同方向来源占比。baseline 保存样本数、中位数与 MAD。单所可在 evidence 展示，方向候选必须达到来源门槛。

rule_status 提供各规则状态。VALID 表示具备完整来源的触发，DEGRADED 表示来源有限，INSUFFICIENT_DATA 表示样本或监控不足，STALE 表示陈旧，NOT_COMPARABLE 表示集合或起点不可比，NO_SIGNAL 表示条件未触发。单个规则的可计算性优先于整窗摘要。查询层 current 表示当时是否仍有运行中的新鲜采集与信号任务，停机后所有结果均按历史理解。

triggers 记录 included_sources、excluded_sources、conditions、rule_strength、direction、phase、signal_id 和 episode。方向 +1、−1、0 分别代表向上、向下、无方向的研究假设。同类型同周期连续有效且来源与方向未变时 CONTINUE。START 或升级到活跃阶段 UPGRADE 才发事件，缓和为 COOLING。结束后五分钟内再次触发默认 SUPPRESSED，并引用已有事件。
