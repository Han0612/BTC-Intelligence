"""Isolated GAL observation and read-only, time-aligned M2 comparison (macOS)."""
import argparse
import asyncio
import fcntl
import json
import signal
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from btc_intelligence.intelligence.config import load_intel_config, load_sources
from btc_intelligence.intelligence.gdelt import normalize_hits
from btc_intelligence.intelligence.gdelt_stats import coverage_report
from btc_intelligence.intelligence.service import IntelService
from btc_intelligence.intelligence.storage import IntelStore
from btc_intelligence.models import now_ms, utc_iso


def readonly(path):
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    return db


def compare(production, acceptance, start, end):
    # The initial snapshot never receives later RSS rows. Reconcile on a disposable
    # copy of M2, using the actual first-seen times and the existing event linker.
    with TemporaryDirectory(dir=acceptance.parent) as temp:
        copy = Path(temp) / "review.sqlite3"
        with closing(readonly(production)) as live, closing(sqlite3.connect(copy)) as dest:
            live.backup(dest, pages=256)
        with closing(IntelStore(copy)) as store, closing(readonly(acceptance)) as src:
            sources = {s.id: s for s in load_sources(ROOT / "config/sources.toml") if s.kind == "discovery"}
            store.register(sources.values())
            src.execute("BEGIN")
            for row in src.execute("""SELECT * FROM gdelt_discoveries WHERE first_seen_ms<?
                                      ORDER BY first_seen_ms,rowid""", (end,)):
                t = row["first_seen_ms"]
                hits, invalid, _ = normalize_hits([dict(row, seendate=row["indexed_raw"])], t,
                                                  gal=row["source_id"] == "gdelt-gal")
                if invalid:
                    raise ValueError("无法重建发现记录")
                store.save_gdelt(sources[row["source_id"]], hits, row["profile"], row["query"],
                                 row["discovery_kind"], None, t)
            with store.db:
                for run in src.execute("""SELECT * FROM collection_runs WHERE source_id IN ('gdelt','gdelt-gal')
                                          AND started_at_ms>=? AND started_at_ms<?""", (start, end)):
                    store.db.execute("""INSERT INTO collection_runs
                        (source_id,started_at_ms,finished_at_ms,status,fetched,inserted,latency_ms,http_status,run_mode)
                        VALUES(:source_id,:started_at_ms,:finished_at_ms,:status,:fetched,:inserted,
                               :latency_ms,:http_status,:run_mode)""", dict(run))
            report = coverage_report(store, at=end, since=start)
            for entry in store.db.execute("SELECT source_id FROM source_health WHERE kind='social'"):
                report["network"].pop(entry[0], None)
            report["network_basis"] = "新闻采集轮次，OK 含 304，M2 内部重试无逐次 HTTP 日志"
            report["gal_feed"] = feed_stats(src, start, end)
            return report


def feed_stats(db, start, end):
    rows = [json.loads(r[0]) for r in db.execute("""SELECT filter_stats FROM collection_runs
        WHERE source_id='gdelt-gal' AND started_at_ms>=? AND started_at_ms<? ORDER BY id""", (start, end))]
    audited = [r for r in rows if "link_set_sha256" in r]
    return dict(attempts=len(rows), audited=len(audited),
                unique_link_sets=len({r["link_set_sha256"] for r in audited}),
                raw_priority_occurrences=dict(sum((Counter(r["raw_priority"]) for r in audited), Counter())),
                matched_priority_occurrences=dict(sum((Counter(r["matched_priority"]) for r in audited), Counter())),
                last=audited[-1] if audited else None)


async def observe(path, seconds, stopfile):
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    async def watch():
        while not stop.is_set():
            if stopfile.exists():
                stop.set()
                return
            await asyncio.sleep(1)

    with closing(IntelStore(path)) as store:
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                     headers={"User-Agent": "BTCIntelligence/0.2 personal-research RSS reader"}) as client:
            service = IntelService(store, load_sources(ROOT / "config/sources.toml"), load_intel_config(), client)
            watcher = asyncio.create_task(watch())
            try:
                await service.run(stop, seconds, ["gdelt-gal"])
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["run", "status", "stop", "report"])
    parser.add_argument("--seconds", type=int, default=86400)
    args = parser.parse_args()
    folder = ROOT.parent
    path = folder / "acceptance.sqlite3"
    production = folder.parent / "btc.sqlite3"
    if not 1 <= args.seconds <= 86400 or path.is_symlink() or path.samefile(production):
        parser.error("验收路径或时长无效")
    with closing(readonly(path)) as db:
        if db.execute("PRAGMA user_version").fetchone()[0] != 4:
            parser.error("需要已迁移的 v4 验收副本")
        first = db.execute("SELECT min(started_at_ms) FROM collection_runs WHERE source_id IN ('gdelt','gdelt-gal')").fetchone()[0]
    marker = folder / "gal.stop"
    window = folder / "gal-window.json"
    with (folder / "gal.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            running = False
        except BlockingIOError:
            running = True
        if args.action == "stop":
            if running:
                marker.touch()
            print("已请求停止独立 GAL" if running else "独立 GAL 未运行")
            return
        if args.action == "run":
            if running:
                parser.error("已有独立 GAL 在运行")
            marker.unlink(missing_ok=True)
            span = {"start": now_ms(), "end": None}
            def save():
                tmp = window.with_suffix(".tmp")
                tmp.write_text(json.dumps(span))
                tmp.replace(window)
            save()
            try:
                asyncio.run(observe(path, args.seconds, marker))
            finally:
                span["end"] = now_ms()
                save()
            return
        if not running:
            fcntl.flock(lock, fcntl.LOCK_UN)
        span = json.loads(window.read_text()) if window.exists() else {"start": first, "end": None}
        start, end = span["start"], span["end"] or now_ms()
        if start is None:
            parser.error("尚无观测记录")
        if args.action == "report":
            result = compare(production, path, start, end)
        else:
            with closing(readonly(path)) as db:
                result = dict(running=running, start=utc_iso(start), end=utc_iso(end),
                              feed=feed_stats(db, start, end),
                              last_runs=[dict(r) for r in db.execute("""SELECT source_id,started_at_ms,status,
                              http_status,error,fetched,inserted FROM collection_runs
                              WHERE source_id IN ('gdelt','gdelt-gal') ORDER BY id DESC LIMIT 5""")])
        print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
