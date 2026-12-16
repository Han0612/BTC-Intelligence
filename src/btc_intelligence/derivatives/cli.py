import json


def register(commands, positive_seconds):
    probe = commands.add_parser("derivatives-preflight", help="公开 REST 与 WebSocket 连通性实测")
    probe.add_argument("--seconds", type=positive_seconds, default=600)
    probe.add_argument("--exchange", choices=("binance", "bybit", "okx"))
    probe.add_argument("--json", action="store_true", help="默认输出 JSON")

    for name in ("run", "backfill", "sources", "status", "stats", "latest", "report", "market"):
        sub = commands.add_parser("derivatives-" + name)
        sub.add_argument("--exchange", choices=("binance", "bybit", "okx"))
        sub.add_argument("--json", action="store_true")
        if name == "run":
            sub.add_argument("--seconds", type=positive_seconds)
            sub.add_argument(
                "--drill-after", type=positive_seconds, help="主动关闭成交连接，验证恢复"
            )
            sub.add_argument("--drill-exchange", choices=("binance", "bybit", "okx"))
            sub.add_argument("--retain-days", type=int, default=3)
            sub.add_argument(
                "--archive", action="store_true", default=True, help="兼容原命令，清理前默认归档"
            )
        elif name == "backfill":
            sub.add_argument("--days", type=int, choices=range(1, 31), default=7)
        else:
            sub.add_argument("--hours", type=positive_seconds, default=24)
            sub.add_argument("--run-start", type=int)


async def dispatch(args):
    if args.command == "derivatives-preflight":
        from .preflight import run, REST

        result = await run(args.seconds, [args.exchange] if args.exchange else tuple(REST))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    import asyncio
    import logging
    from contextlib import closing
    from pathlib import Path
    from ..config import Settings
    from ..logging_setup import setup_logging
    from .storage import Writer, exclusive, connect
    from .rest import API, backfill
    from .service import run

    exchanges = [args.exchange] if args.exchange else ["binance", "bybit", "okx"]
    op = args.command.removeprefix("derivatives-")
    if op in ("run", "backfill"):
        setup_logging(Settings(log_dir=Path("logs/derivatives")))
        from logging.handlers import TimedRotatingFileHandler

        for handler in logging.root.handlers[:]:
            if isinstance(handler, logging.FileHandler):
                daily = TimedRotatingFileHandler(
                    handler.baseFilename, when="midnight", utc=True, backupCount=7, encoding="utf-8"
                )
                daily.setFormatter(handler.formatter)
                logging.root.removeHandler(handler)
                handler.close()
                logging.root.addHandler(daily)
        if op == "run":
            if args.retain_days < 1:
                raise ValueError("retain-days must be positive")
            try:
                return await run(args, exchanges)
            except Exception:
                logging.exception("derivatives stopped with failure")
                raise
        with exclusive(), closing(connect()) as db:

            async def fill(ex):
                api = API(ex, db)
                try:
                    return await backfill(api, Writer(db), args.days)
                finally:
                    await api.client.aclose()

            results = await asyncio.gather(*(fill(ex) for ex in exchanges))
            print(json.dumps(dict(zip(exchanges, results))))
            return int(any(results))
    from .report import report

    with closing(connect(readonly=True)) as db:
        if op == "market":
            from .market import market

            result = market(db, exchanges, args.hours)
        else:
            result = report(db, op, exchanges, args.hours, args.run_start)
    print(json.dumps(result, ensure_ascii=False, indent=None if args.json else 2))
    return 0
