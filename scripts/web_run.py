"""Control only the isolated B observation. No PID signals or process-name matching."""

import asyncio
import fcntl
import json
import os
import signal
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import httpx

from btc_intelligence.intelligence.config import load_intel_config, load_sources
from btc_intelligence.intelligence.service import IntelService
from btc_intelligence.intelligence.storage import IntelStore
from btc_intelligence.intelligence.web_stats import web_report
from btc_intelligence.models import now_ms

ROOT = Path(__file__).resolve().parents[2]
DB = ROOT / "acceptance.sqlite3"
M2 = ROOT.parent / "btc.sqlite3"
GAL = ROOT.parent / "m25a-20261214" / "acceptance.sqlite3"
WINDOW = ROOT / "web-window.json"
STOP = ROOT / "web.stop"


async def observe(seconds):
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)

    async def watcher():
        while not STOP.exists():
            await asyncio.sleep(1)
        stop.set()

    with closing(IntelStore(DB)) as store:
        sources = [s for s in load_sources() if s.kind == "web"]
        ids = [s.id for s in sources if s.enabled]
        if not ids:
            raise ValueError("无已启用网页源")
        async with httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            headers={"User-Agent": "BTCIntelligence/0.2 personal-research"},
        ) as client:
            service = IntelService(store, sources, load_intel_config(), client)
            task = asyncio.create_task(watcher())
            try:
                await service.run(stop, seconds, ids)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


def write_window(start, end):
    tmp = WINDOW.with_suffix(".tmp")
    tmp.write_text(json.dumps({"start": start, "end": end}))
    tmp.replace(WINDOW)


def main():
    action = sys.argv[1]
    if (
        DB.is_symlink()
        or not DB.is_file()
        or DB.samefile(M2)
        or DB.samefile(GAL)
        or Path(os.environ["BTC_DB_PATH"]).resolve() != DB
    ):
        raise ValueError("非独立验收路径")
    with (ROOT / "web.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            active = False
        except BlockingIOError:
            active = True
        if action == "stop":
            if active:
                STOP.touch()
            print("已请求停止网页采集" if active else "独立网页任务未运行")
            return
        if action == "run":
            if active:
                raise SystemExit("已在运行")
            seconds = int(sys.argv[2])
            if not 1 <= seconds <= 86400:
                raise ValueError("无效秒数")
            STOP.unlink(missing_ok=True)
            start = now_ms()
            write_window(start, None)
            try:
                asyncio.run(observe(seconds))
            finally:
                write_window(start, now_ms())
            return
        if not active:
            fcntl.flock(lock, fcntl.LOCK_UN)
        with closing(sqlite3.connect(DB.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            window = json.loads(WINDOW.read_text()) if WINDOW.exists() else {}
            if action == "report":
                start = (
                    window.get("start")
                    or db.execute("SELECT min(started_ms) FROM web_requests").fetchone()[0]
                )
                result = web_report(
                    SimpleNamespace(db=db), start or now_ms() - 86400000, window.get("end"), M2, GAL
                )
            else:
                result = {
                    "running": active,
                    "window": window,
                    "health": [
                        dict(r)
                        for r in db.execute(
                            """SELECT source_id,enabled,status,last_http_status,
                              last_check_result,last_attempt_ms,last_success_ms,last_items,last_inserted,last_error,
                              next_allowed_ms FROM source_health WHERE kind='web'"""
                        )
                    ],
                    "requests": [
                        dict(r) for r in db.execute("SELECT * FROM web_requests ORDER BY id DESC LIMIT 8")
                    ],
                }
            print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
