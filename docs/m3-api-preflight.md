# BTC 永续合约公开接口预检

2026-12-15，macOS，Python 3.15。仅访问公开行情，无签名、用户流或账户读取。目标为 Binance、Bybit 的 BTCUSDT 线性永续，OKX 的 BTC-USDT-SWAP 仅做探测。命令见 README。完整首包、错误、首个交易所及接收时间戳保留在本地 JSON。

## 接入条件

- [Binance 通则](https://developers.binance.com/docs/derivatives/usds-margined-futures/general-info) 和 [REST 市场数据](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/market-data)。fapi.binance.com 的 exchangeInfo 实测 BTC/USDT、PERPETUAL，IP 请求权重预算 2400/min。资金费率与数据统计另有限额，遵循 429/418 和 Retry-After。全市场、大户账户、大户持仓、主动量比均无需密钥。
- [连接约束](https://developers.binance.com/docs/derivatives/usds-margined-futures/websocket-market-streams/Connect)、[Public](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/ws-streams/public)、[Market](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/ws-streams/market)。fstream.binance.com 使用 public/ws/btcusdt@depth@100ms 和 market/ws 下的 btcusdt@aggTrade、btcusdt@markPrice@1s、btcusdt@forceOrder。每连接 24h，客户端发往服务器上限 10 条/s，最多 1024 订阅，服务器 3min ping。深度遵循[快照桥接与 pu 校验](https://developers.binance.com/docs/derivatives/usds-margined-futures/websocket-market-streams/How-to-manage-a-local-order-book-correctly)。
- [Bybit V5](https://bybit-exchange.github.io/docs/v5/intro) 的 api.bybit.com 和 [stream.bybit.com/v5/public/linear](https://bybit-exchange.github.io/docs/v5/ws/connect)。[频控](https://bybit-exchange.github.io/docs/v5/rate-limit)为默认单 IP 600 请求/5s、500 次建连/5min。使用 [publicTrade](https://bybit-exchange.github.io/docs/v5/websocket/public/trade)、[tickers](https://bybit-exchange.github.io/docs/v5/websocket/public/ticker)、[orderbook.50](https://bybit-exchange.github.io/docs/v5/websocket/public/orderbook)、[allLiquidation](https://bybit-exchange.github.io/docs/v5/websocket/public/all-liquidation)。[历史 OI](https://bybit-exchange.github.io/docs/v5/market/open-interest) 和实时回包都有单边字段。账户比为 [account-ratio](https://bybit-exchange.github.io/docs/v5/market/long-short-ratio)，未推定其为大户持仓比。
- [OKX V5](https://www.okx.com/docs-v5/en/)，www.okx.com；公共 WebSocket 预检用 ws.okx.com:8443/ws/v5/public。连接按 IP 3 次/s，订阅等控制操作 480 次/h/连接；REST 按接口限流。SWAP 强平按产品类型订阅，筛选目标合约。oi 为张，oiCcy 为币，oiUsd 为美元；成交 sz 和深度数量以张计。未接入正式存储。
- [Binance 官方公开归档](https://github.com/binance/binance-public-data)提供 UM 日/月聚合成交，日文件次日才可能可用，不作在线重连保证。Bybit [K 线](https://bybit-exchange.github.io/docs/v5/market/kline)每页最多 1000，[历史费率](https://bybit-exchange.github.io/docs/v5/market/history-fund-rate)和 OI 最多 200，[近期成交](https://bybit-exchange.github.io/docs/v5/market/recent-trade)不保证任意历史跨度。

## 网络与计量

六个域名 DNS 均成功。初始 curl 直连在 10 秒内未建立连接（错误 28），默认 WS 自动选择 SOCKS 时缺少 python-socks。使用 Mac 已有 HTTPS 系统配置后 TLS 和握手成功，未修改网络配置或轮换代理。时间接口各抽 4 次，Binance/Bybit 最低 RTT 均为 129 ms，对应服务端时间减本地往返中点约 +79/+82 ms。延迟未按推测时钟偏差校正，负值保留。

交易所及接收时间为 UTC 毫秒。成交按 T 或 ts，其他预检按消息 E/ts，OKX 强平用首条 details.ts。计数按数据对象，批量帧拆分，强平嵌套 details 不展开。首条等待含建连，握手成功率用成功数/尝试数；空事件频道单列。预检只校验时间、对象和成交价量，字段列为首包实测，不能保证后续每帧全字段。Bybit ticker 增量允许省略未变字段。

七天前的区间抽查取得两家真实 1m K 线、5m OI、资金费率和账户比。Binance 另有大户账户、大户仓位和主动买卖量比。Bybit 历史 OI 首次 ConnectError，复查 HTTP 200。Bybit 单边值与双边值的一半有最小单位舍入差，保留原字段，不二次折半。Binance 资金周期从 fundingInfo 的 BTCUSDT 记录读取，Bybit 从 ticker 读取，实测均为 8 小时。

## 实测 WebSocket

每频道首次握手后监听 600 秒，含断线与重连。总墙钟 605.6 秒。延迟均为 ms。

|交易所|频道|握手|帧|对象|首条 ms|P50/P95/P99|异常/无效|首个事件/接收 ms|首包字段|
|---|---|---|---|---|---|---|---|---|---|
|binance|trade|2/2|20414|20414|1432|91/1079/2530|1/0|1797314053239/1797314053279|e,E,a,s,p,q,nq,f,l,T,m,st|
|binance|ticker|2/2|591|591|1600|48/734/3110|1/0|1797314054000/1797314054047|e,E,s,p,ap,P,i,r,T,st|
|binance|book|2/2|5792|5792|1143|26/1359/3862|1/0|1797314054211/1797314054191|e,E,T,s,ps,U,u,pu,b,a,st|
|binance|liquidation|2/2|17|17|389487|-18/701/701|1/0|1797314443154/1797314443135|e,E,o|
|bybit|trade|2/2|8378|29693|3062|17/1296/3242|1/0|1797314054899/1797314054887|T,s,S,v,p,L,i,BT,RPI,seq|
|bybit|ticker|2/2|5867|5867|696|3/1202/8272|1/0|1797314051459/1797314053123|symbol,tickDirection,price24hPcnt,lastPrice,prevPrice24h,highPrice24h,lowPrice24h,prevPrice1h,markPrice,indexPrice,openInterest,openInterestValue,turnover24h,volume24h,fundingIntervalHour,fundingCap,singleOpenInterest,singleOpenInterestValue,nextFundingTime,fundingRate,bid1Price,bid1Size,ask1Price,ask1Size,preOpenPrice,preQty,curPreListingPhase|
|bybit|book|4/4|25429|25429|753|20/2316/8941|3/0|1797314053394/1797314053778|s,b,a,u,seq|
|bybit|liquidation|2/2|12|30|319120|-14/236/236|1/0|1797314372757/1797314372745|T,s,S,v,p|
|okx|trade|2/2|51525|51525|1612|114/1663/3562|1/0|1797314053705/1797314053686|instId,tradeId,px,sz,side,ts,count,source,seqId|
|okx|ticker|2/2|2944|2944|656|13/742/3869|1/0|1797314053155/1797314053331|instId,instType,markPx,ts|
|okx|book|2/2|5776|5776|816|7/1242/3574|1/0|1797314054109/1797314054093|asks,bids,instId,ts,seqId|
|okx|liquidation|2/2|118|13|32325|5444/26237390/26237390|1/0|1797306428958/1797314086200|details,instFamily,instId,instType,uly|
|okx|oi|2/2|69|69|756|-2/574/3327|1/0|1797314054251/1797314055231|instId,instType,oi,oiCcy,oiUsd,ts|
|okx|funding|2/2|12|12|725|7/49183/49183|1/0|1797314006617/1797314055800|formulaType,fundingRate,fundingTime,impactValue,instId,instType,interestRate,maxFundingRate,method,minFundingRate,nextFundingRate,nextFundingTime,premium,prevFundingTime,settFundingRate,settState,ts|

## 实测 REST

HTTP 之外同时检查业务码。字段为首个记录，数组列给出长度。

|交易所|请求|HTTP|业务码|耗时 ms|字段|
|---|---|---|---|---|---|
|binance|/fapi/v1/openInterest?symbol=BTCUSDT|200|0|617|symbol,openInterest,time|
|binance|/fapi/v1/premiumIndex?symbol=BTCUSDT|200|0|127|symbol,markPrice,indexPrice,estimatedSettlePrice,lastFundingRate,interestRate,nextFundingTime,time|
|binance|/fapi/v1/depth?symbol=BTCUSDT&limit=100|200|0|227|lastUpdateId,E,T,bids,asks|
|binance|/fapi/v1/fundingRate?symbol=BTCUSDT&limit=3|200|—|113|symbol,fundingTime,fundingRate,markPrice,rateType|
|binance|/fapi/v1/fundingInfo|200|—|274|symbol,adjustedFundingRateCap,adjustedFundingRateFloor,fundingIntervalHours,disclaimer,updateTime|
|binance|/fapi/v1/aggTrades?symbol=BTCUSDT&limit=3|200|—|180|a,p,q,nq,f,l,T,m|
|binance|/fapi/v1/klines?symbol=BTCUSDT&interval=1m&limit=3|200|—|156|12|
|binance|/futures/data/openInterestHist?symbol=BTCUSDT&period=5m&limit=3|200|—|216|symbol,sumOpenInterest,sumOpenInterestValue,CMCCirculatingSupply,timestamp|
|binance|/futures/data/globalLongShortAccountRatio?symbol=BTCUSDT&period=5m&limit=3|200|—|138|symbol,longAccount,longShortRatio,shortAccount,timestamp|
|binance|/futures/data/topLongShortAccountRatio?symbol=BTCUSDT&period=5m&limit=3|200|—|132|symbol,longAccount,longShortRatio,shortAccount,timestamp|
|binance|/futures/data/topLongShortPositionRatio?symbol=BTCUSDT&period=5m&limit=3|200|—|125|symbol,longAccount,longShortRatio,shortAccount,timestamp|
|binance|/futures/data/takerlongshortRatio?symbol=BTCUSDT&period=5m&limit=3|200|—|118|buySellRatio,sellVol,buyVol,timestamp|
|bybit|/v5/market/tickers?category=linear&symbol=BTCUSDT|200|0|1996|symbol,lastPrice,indexPrice,markPrice,prevPrice24h,price24hPcnt,highPrice24h,lowPrice24h,prevPrice1h,openInterest,openInterestValue,singleOpenInterest,singleOpenInterestValue,turnover24h,volume24h,fundingRate,nextFundingTime,predictedDeliveryPrice,basisRate,deliveryFeeRate,deliveryTime,ask1Size,bid1Price,ask1Price,bid1Size,basis,preOpenPrice,preQty,curPreListingPhase,fundingIntervalHour,basisRateYear,fundingCap|
|bybit|/v5/market/instruments-info?category=linear&symbol=BTCUSDT|200|0|96|symbol,contractType,status,baseCoin,quoteCoin,launchTime,deliveryTime,deliveryFeeRate,priceScale,leverageFilter,priceFilter,lotSizeFilter,unifiedMarginTrade,fundingInterval,settleCoin,copyTrading,upperFundingRate,lowerFundingRate,isPreListing,preListingInfo,riskParameters,displayName,symbolType,forbidUplWithdrawal,symbolId,fullName,marketRegion,underlyingTicker,tags|
|bybit|/v5/market/orderbook?category=linear&symbol=BTCUSDT&limit=50|200|0|426|s,a,b,ts,u,seq,cts|
|bybit|/v5/market/recent-trade?category=linear&symbol=BTCUSDT&limit=3|200|0|354|execId,symbol,price,size,side,time,isBlockTrade,isRPITrade,seq|
|bybit|/v5/market/open-interest?category=linear&symbol=BTCUSDT&intervalTime=5min&limit=3|200|0|120|openInterest,singleOpenInterest,timestamp|
|bybit|/v5/market/funding/history?category=linear&symbol=BTCUSDT&limit=3|200|0|270|symbol,fundingRate,fundingRateTimestamp|
|bybit|/v5/market/account-ratio?category=linear&symbol=BTCUSDT&period=5min&limit=3|200|0|388|symbol,buyRatio,sellRatio,timestamp|
|bybit|/v5/market/kline?category=linear&symbol=BTCUSDT&interval=1&limit=3|200|0|119|7|
|okx|/api/v5/public/open-interest?instType=SWAP&instId=BTC-USDT-SWAP|200|0|700|instId,instType,oi,oiCcy,oiUsd,ts|
|okx|/api/v5/public/mark-price?instType=SWAP&instId=BTC-USDT-SWAP|200|0|157|instId,instType,markPx,ts|
|okx|/api/v5/public/funding-rate?instId=BTC-USDT-SWAP|200|0|136|formulaType,fundingRate,fundingTime,impactValue,instId,instType,interestRate,maxFundingRate,method,minFundingRate,nextFundingRate,nextFundingTime,premium,prevFundingTime,settFundingRate,settState,ts|
|okx|/api/v5/market/books?instId=BTC-USDT-SWAP&sz=5|200|0|504|asks,bids,ts,seqId|
|okx|/api/v5/market/trades?instId=BTC-USDT-SWAP&limit=3|200|0|144|instId,tradeId,px,sz,side,ts,source|
|okx|/api/v5/rubik/stat/contracts/long-short-account-ratio?ccy=BTC&period=5m|200|0|798|2|

双交易所核心接口可用，进入工程验收。异常均为 1011 keepalive ping timeout，重连成功。握手率不代表持续可用率。OKX 强平含早于连接的事件，费率时间可能早于推送，不能将其年龄解释为网络耗时。
