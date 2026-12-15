# M3-A 原始运行诊断

2026-12-15 北京时间 14:50:28.876 至 20:00:47.286，原提交 6b4c062，实际 18618.410 秒。SQLite backup 副本经 integrity_check 和 foreign_key_check 后复算，原始 JSON、日志和校验值只保存在本机。

## 已确认

- **共同断流**。pmset 显示合盖后睡眠及维护睡眠。16:02:58–16:18:59、16:19:01–16:27:25、17:13:37–17:29:29、17:30:14–17:39:17 分别跨越 961、504、952、543 秒。进程资源采样在相同四段分别间隔 959.644、500.167、949.955、542.061 秒。configd 在唤醒时有网络变化记录。除此之外无超过 5 秒的资源采样间隔，无法从旧数据精确恢复事件循环延迟、写队列或区分每次网络异常归属。不能把唤醒后的所有故障归因于睡眠。
- **接收时间回拨**。timed 于 18:10:36.439 记录 settimeofday 成功，adjust = −2.107589602 s。按插入 ID 顺序，Binance ticker 的事件时间 18:10:38.001 → 39.000，接收时间 38.166 → 37.056，延迟 +165 → −1944 ms；Bybit 同步由 +113 → −1949 ms。两家负成交延迟分别 205820/640381、297660/943463，18:10:36 前均为零。写入差值也低至 −2040 ms。交易所 T 是成交时刻，E/ts 是消息生成时间，均为毫秒；应用在 recv 返回后、JSON 解析前读本地墙钟。单位和解包顺序不能解释这个阶跃。没有旧的时钟往返样本，禁止对旧记录套用固定 2 秒偏移。
- **REST 拒绝**。旧任务日志中 Binance 451 共 84 次，Bybit 403 共 38 次（失败行，非请求总量），首见 16:27:51、16:27:58。未见能证明当时为 429 的记录。专项首轮 20:16:07 使用相同系统 HTTPS 路径访问官方时间，Binance 451、code 0、明确 restricted location，RTT 911 ms；Bybit 403、无可用业务码，RTT 696 ms。均未收到限流头。DNS/TLS 已能取得响应。Bybit [官方错误码](https://bybit-exchange.github.io/docs/v5/error)列出多个可能原因，本次不能唯一归因。按限制冷却，不轮换出口。
- **耦合放大故障**。旧 API 在锁内等待共享冷却，一次拒绝会拖住同所 OI、校验、快照及历史。补数串行，首项失败后遇长冷却直接退出，后续比率得不到执行。Binance 的深度恢复必须先取 REST 快照，Bybit 可从 WS 重新取得，故二者故障不同。补数窗口随停机拉长是次生风险，首个 451 已发生在普通 OI 请求，不能推定为参数错误。
- **统计盲区**。两家完整分钟桶 309 个，实际各 69 个，缺 240 个；5 分钟 OI、账户比各 14/62，缺 48 个。只在已有记录首尾计数会把这一整段尾缺误报为 0。CPU 约单核 5.22%，峰值 RSS 76.75 MiB，净增长 841.61 MiB。写入 P95 各 249 ms，无持续资源饱和证据，停机时 WAL 已清空，不能据此还原峰值。

## 连接清理

本机 Python 3.15.0、websockets 16.1.1（包元数据要求 Python ≥3.10）。代理 TLS 路径在 start_tls 后才调用 connection_made 创建 recv_messages；若提前断开，connection_lost 无条件访问该成员可触发旧日志中的 AttributeError。此顺序可复现，不能断定每次上游重置的起因。[上游版本说明](https://websockets.readthedocs.io/en/stable/project/changelog.html)在 17.0 明列 3.15 验证，未说明该 asyncio 路径已修复。本次保留已有锁定版本，针对未完成握手的生命周期处理并测试。

## 服务器时间复查

下表时间为 Mac UTC。起止为发起和收到 HTTP 响应的本地时刻，RTT 用单调计时。服务端 UTC、偏移与误差各轮均缺失。拒绝页的 HTTP Date 不能代替交易所业务时间。

|接口|请求前|响应后|RTT 毫秒|HTTP / 业务码|
|---|---|---|---:|---|
|[Binance 官方时间](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Check-Server-Time)|12:16:07.077|12:16:07.988|911|451 / 0|
|[Bybit 官方时间](https://bybit-exchange.github.io/docs/v5/market/time)|12:16:07.107|12:16:07.803|696|403 / 无|
|Binance|12:26:10.048|12:26:10.743|694|451 / 0|
|Bybit|12:26:10.002|12:26:10.751|749|403 / 无|

20:34:36.443 北京时间，系统 timed 又成功前调约 2.103650 秒，早于冒烟启动。专项没有调整系统时间、电源设置或网络。新窗口若无系统性负值，不能据此认为交易所时钟校准成功。

冒烟又测两轮。Binance UTC 12:36:34.687–35.440（753 ms）和 12:46:35.617–36.320（703 ms）均 451。Bybit UTC 12:36:34.704–35.437（733 ms）和 12:47:05.705–05.875（170 ms）均 403。低 RTT 的拒绝响应也不能用于偏移估计。

北京时间 20:50:36.426，timed 再次 settimeofday 成功，adjust = −0.122224092 s。两家采集器均在该秒内主动识别到跳变。冒烟两所共 3105 条负成交延迟均在这个时间点之后，详见[验收记录](m3a-acceptance.md)。系统时间变动可解释负值出现的时刻和量级，不能据此精确反推单条事件的网络延迟。

## 业务接口复查

冒烟首轮收到以下拒绝响应。Binance 的 HTTP 状态优先于 JSON code 0。Bybit 未能解析到公开错误体。两组均未返回可用的限流头或 Retry-After。各端点第一次请求就拒绝，首轮每个端点只发送一次，下一次由冷却策略调度。

|交易所|请求路径|首次 RTT 毫秒，按路径顺序|结果|
|---|---|---|---|
|Binance|/fapi/v1/time、openInterest、fundingInfo、klines、fundingRate、depth、premiumIndex|753、171、662、167、179、168、673|451|
|Binance|/futures/data/openInterestHist、globalLongShortAccountRatio、topLongShortAccountRatio、topLongShortPositionRatio、takerlongshortRatio|169、166、169、169、169|451|
|Bybit|/v5/market/time、open-interest、kline、funding/history、account-ratio、tickers|733、168、664、167、168、676|403|

逐请求参数、失败序号、业务码和脱敏摘要保存在独立库 rest_audit.detail。成交补取仅在出现缺口时调用。连接重置、旧盘口和心跳超时都能造成重连，旧库缺乏逐次对端信息，无法从异常名判断责任方。
