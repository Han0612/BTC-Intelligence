"""Public BTC linear perpetual market data. UTC milliseconds throughout."""

import logging
import time
from urllib.request import getproxies

import websockets
from websockets.asyncio.client import ClientConnection


class MarketConnection(ClientConnection):
    """TLS failure can precede connection_made on the proxy path in 16.x."""

    def connection_lost(self, exc):
        if self.connection_lost_waiter.done():
            return
        if not hasattr(self, "recv_messages"):
            logging.warning("WS closed before TLS setup completed: %s", type(exc).__name__)
            self.protocol.receive_eof()
            self.set_recv_exc(exc or ConnectionResetError("TLS setup interrupted"))
            self.connection_lost_waiter.set_result(None)
            return
        super().connection_lost(exc)


REST = {
    "binance": "https://fapi.binance.com",
    "bybit": "https://api.bybit.com",
    "okx": "https://www.okx.com",
}
ROUTES = {
    "binance": (
        "wss://fstream.binance.com/",
        {
            "trade": "market/ws/btcusdt@aggTrade",
            "ticker": "market/ws/btcusdt@markPrice@1s",
            "book": "public/ws/btcusdt@depth@100ms",
            "liquidation": "market/ws/btcusdt@forceOrder",
        },
    ),
    "bybit": (
        "wss://stream.bybit.com/v5/public/linear",
        {
            "trade": "publicTrade.BTCUSDT",
            "ticker": "tickers.BTCUSDT",
            "book": "orderbook.50.BTCUSDT",
            "liquidation": "allLiquidation.BTCUSDT",
        },
    ),
    "okx": (
        "wss://ws.okx.com:8443/ws/v5/public",
        {
            "trade": "trades",
            "ticker": "mark-price",
            "book": "books5",
            "liquidation": "liquidation-orders",
            "oi": "open-interest",
            "funding": "funding-rate",
        },
    ),
}


def now():
    return time.time_ns() // 1_000_000


def proxy():
    # Use the existing OS HTTPS transport for both REST and WS.
    return getproxies().get("https")


def socket(ex, channel):
    base, topics = ROUTES[ex]
    url = base + (topics[channel] if ex == "binance" else "")
    return websockets.connect(
        url,
        proxy=proxy(),
        create_connection=MarketConnection,
        open_timeout=15,
        close_timeout=3,
        ping_interval=15,
        ping_timeout=10,
        max_queue=128,
    )


def subscription(ex, channel):
    topic = ROUTES[ex][1][channel]
    if ex == "binance":
        return None
    if ex == "bybit":
        arg = topic
    else:
        arg = {"channel": topic}
        if channel == "liquidation":
            arg["instType"] = "SWAP"
        else:
            arg["instId"] = "BTC-USDT-SWAP"
    return {"op": "subscribe", "args": [arg]}
