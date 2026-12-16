# M3-B 公开接口实测

2026-12-16，macOS，三所 BTC USDT 线性永续。REST 和 WS 域名均解析成功。仅使用公开市场接口和本机已有网络设置，未提交身份凭据。预检参数为 605 秒，从各自首次握手起计。以下统计为指定标的业务记录数，可能一帧多条。首条等待从开始连接算起。无业务记录时保留空值。

## WebSocket

使用 [OKX v5](https://www.okx.com/docs-v5/en/) 和[变更日志](https://www.okx.com/docs-v5/log_en/)、[Bybit K 线](https://bybit-exchange.github.io/docs/v5/websocket/public/kline)、[Bybit ticker](https://bybit-exchange.github.io/docs/v5/websocket/public/ticker)、[Binance 合约流](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/ws-streams/market) 和[本地深度规则](https://developers.binance.com/docs/derivatives/usds-margined-futures/websocket-market-streams/How-to-manage-a-local-order-book-correctly)。

|所|路径或主题|握手/尝试|订阅确认|有效条数|确认收盘|首条 ms|历时 s|无效条数|
|---|---|---:|---|---:|---:|---:|---:|---:|
|binance|market/ws/btcusdt@kline_1m|1/1|URL|1475|10|800|608.0|0|
|binance|market/ws/btcusdt@aggTrade|1/1|URL|11600|—|578|608.0|0|
|binance|market/ws/btcusdt@markPrice@1s|1/1|URL|605|—|1061|608.0|0|
|binance|public/ws/btcusdt@depth@100ms|1/1|URL|5931|—|772|608.0|0|
|binance|market/ws/btcusdt@forceOrder|1/1|URL|6|—|283911|608.0|0|
|bybit|kline.1.BTCUSDT|1/1|True|555|10|623|605.1|0|
|bybit|publicTrade.BTCUSDT|1/1|True|21626|—|573|605.1|0|
|bybit|tickers.BTCUSDT|1/1|True|5666|—|584|605.1|0|
|bybit|orderbook.50.BTCUSDT|1/1|True|26281|—|558|605.1|0|
|bybit|allLiquidation.BTCUSDT|1/1|True|1|—|451457|605.1|0|
|okx|trades|1/1|True|22312|—|695|605.1|0|
|okx|tickers|1/1|True|3848|—|570|605.1|0|
|okx|mark-price|1/1|True|3008|—|543|605.1|0|
|okx|index-tickers|1/1|True|2574|—|622|605.1|0|
|okx|funding-rate|1/1|True|12|—|531|605.1|0|
|okx|candle1m|1/1|True|930|10|551|605.1|0|
|okx|instruments|1/1|True|0|—|—|605.1|0|
|okx|books|1/1|True|6047|—|730|605.1|0|
|okx|liquidation-orders|1/1|True|8|—|451532|605.1|0|
|okx|open-interest|1/1|True|59|—|1601|605.5|0|

Binance 路径接在 wss://fstream.binance.com/ 后，URL 表示直接订阅。Bybit 使用 wss://stream.bybit.com/v5/public/linear。OKX 默认 wss://ws.okx.com/ws/v5/public，candle1m 走 /ws/v5/business。trades 为聚合成交，未叠加 business 下的 trades-all。instruments、liquidation-orders 订阅 SWAP，按 instId 过滤。前者本次没有变更推送，初始面值由 REST 确认。books 首帧两侧各 400 档，后续未发现序列断裂。强平条数按命中目标合约的数据对象计，正式入库拆分 details。

首次指数误订 BTC-USDT-SWAP，握手成功但返回 60018。表中指数来自改订 BTC-USDT 后另跑的 605 秒。初探沿用旧端口 8443，试运行收到 64010 迁移通知，正式服务改用官方默认 TLS 443。第二次试运行发现业务 K 线可能早于确认到达，现按订阅参数校验，最多暂存 32 帧，确认后处理。两次诊断窗口单独保留，正式冒烟使用修正后的路径。

接收时间减事件时间有负值。K 线时间是开盘时间，资金费率及强平也可能携带较早时间，不将这些差值用作网络时延。见[数据字典](m3b-data-dictionary.md)和[验收记录](m3b-acceptance.md)。

## HTTPS GET

|所|路径和实测参数|HTTP|业务码|
|---|---|---:|---:|
|binance|`/fapi/v1/openInterest?symbol=BTCUSDT`|200|—|
|binance|`/fapi/v1/premiumIndex?symbol=BTCUSDT`|200|—|
|binance|`/fapi/v1/depth?symbol=BTCUSDT&limit=100`|200|—|
|binance|`/fapi/v1/fundingRate?symbol=BTCUSDT&limit=3`|200|—|
|binance|`/fapi/v1/fundingInfo`|200|—|
|binance|`/fapi/v1/aggTrades?symbol=BTCUSDT&limit=3`|200|—|
|binance|`/fapi/v1/klines?symbol=BTCUSDT&interval=1m&limit=3`|200|—|
|binance|`/futures/data/openInterestHist?symbol=BTCUSDT&period=5m&limit=3`|200|—|
|binance|`/futures/data/globalLongShortAccountRatio?symbol=BTCUSDT&period=5m&limit=3`|200|—|
|binance|`/futures/data/topLongShortAccountRatio?symbol=BTCUSDT&period=5m&limit=3`|200|—|
|binance|`/futures/data/topLongShortPositionRatio?symbol=BTCUSDT&period=5m&limit=3`|200|—|
|binance|`/futures/data/takerlongshortRatio?symbol=BTCUSDT&period=5m&limit=3`|200|—|
|bybit|`/v5/market/tickers?category=linear&symbol=BTCUSDT`|200|0|
|bybit|`/v5/market/instruments-info?category=linear&symbol=BTCUSDT`|200|0|
|bybit|`/v5/market/orderbook?category=linear&symbol=BTCUSDT&limit=50`|200|0|
|bybit|`/v5/market/recent-trade?category=linear&symbol=BTCUSDT&limit=3`|200|0|
|bybit|`/v5/market/open-interest?category=linear&symbol=BTCUSDT&intervalTime=5min&limit=3`|200|0|
|bybit|`/v5/market/funding/history?category=linear&symbol=BTCUSDT&limit=3`|200|0|
|bybit|`/v5/market/account-ratio?category=linear&symbol=BTCUSDT&period=5min&limit=3`|200|0|
|bybit|`/v5/market/kline?category=linear&symbol=BTCUSDT&interval=1&limit=3`|200|0|
|okx|`/api/v5/public/instruments?instType=SWAP&instId=BTC-USDT-SWAP`|200|0|
|okx|`/api/v5/public/time?`|200|0|
|okx|`/api/v5/market/ticker?instId=BTC-USDT-SWAP`|200|0|
|okx|`/api/v5/market/history-candles?instId=BTC-USDT-SWAP&bar=1m&limit=3`|200|0|
|okx|`/api/v5/public/funding-rate-history?instId=BTC-USDT-SWAP&limit=3`|200|0|
|okx|`/api/v5/rubik/stat/contracts/open-interest-volume?ccy=BTC&period=5m`|200|0|
|okx|`/api/v5/public/open-interest?instType=SWAP&instId=BTC-USDT-SWAP`|200|0|
|okx|`/api/v5/public/mark-price?instType=SWAP&instId=BTC-USDT-SWAP`|200|0|
|okx|`/api/v5/public/funding-rate?instId=BTC-USDT-SWAP`|200|0|
|okx|`/api/v5/market/books?instId=BTC-USDT-SWAP&sz=5`|200|0|
|okx|`/api/v5/market/trades?instId=BTC-USDT-SWAP&limit=3`|200|0|
|okx|`/api/v5/rubik/stat/contracts/long-short-account-ratio?ccy=BTC&period=5m`|200|0|

域名分别为 https://fapi.binance.com、https://api.bybit.com、https://www.okx.com。Binance 成功响应无统一业务码。Rubik 按币种的统计只验证可达性，不作为单一永续合约数据。历史曾发生 451 和 403，本窗口结果仅代表当时网络。遇到拒绝访问保留受限状态。
