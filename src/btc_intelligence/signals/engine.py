"""One read snapshot per closed minute. Atomic append-only decisions."""

import sqlite3, time, json
from pathlib import Path
from ..derivatives.storage import connect, APP
from . import MIN, WAIT, WATER, VENUES, encode, digest
from .minute import minute
from .features import features
from .rules import assess

ID = 0x4D334331


def now():
    return time.time_ns() // 1000000


def check(path, app):
    path = Path(path)
    if (
        not path.is_absolute()
        or path.is_symlink()
        or path.resolve().name == "btc.sqlite3"
        or path.suffix != ".sqlite3"
    ):
        raise ValueError("use explicit absolute dedicated .sqlite3 paths")
    for suffix in ("", "-wal", "-shm", "-journal"):
        p = Path(str(path) + suffix)
        if (
            p.is_symlink()
            or p.exists()
            and (not p.is_file() or p.stat().st_nlink != 1 or not path.exists())
        ):
            raise ValueError("unsafe file or sidecar")
    if path.exists():
        with path.open("rb") as f:
            header = f.read(100)
        # New WAL may not have checkpointed the header yet. Recheck via SQLite.
        if header[:16] != b"SQLite format 3\0" or int.from_bytes(header[68:72], "big") not in (
            0,
            app,
        ):
            raise ValueError("wrong database type")
        with_read = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        try:
            if with_read.execute("pragma application_id").fetchone()[0] != app:
                raise ValueError("wrong application")
        finally:
            with_read.close()
    return path


def open_pair(inp, dest, c, create=False, mode=None):
    source = check(inp, APP)
    target = check(dest, ID)
    if source.resolve() == target.resolve() or target.name == "derivatives.sqlite3":
        raise ValueError("unsafe destination")
    db = connect(source, readonly=True)
    run = db.execute(
        "SELECT start_ms,end_ms FROM runs WHERE kind='live' ORDER BY start_ms DESC LIMIT 1"
    ).fetchone()
    if not run:
        db.close()
        raise ValueError("no live run")
    since, end = run
    if mode == "online" and end is not None:
        raise ValueError("collector stopped")
    if not target.exists():
        if not create:
            raise ValueError("run replay or live evaluation first")
        target.touch(mode=0o600, exist_ok=False)
        out = sqlite3.connect(target)
        out.executescript(
            f"""PRAGMA application_id={ID};
          PRAGMA journal_mode=WAL;
          BEGIN;
          CREATE TABLE meta(since INTEGER, settings TEXT,mode TEXT);
          CREATE TABLE minutes(b INTEGER PRIMARY KEY,body TEXT,elapsed REAL,available INTEGER);
          CREATE TABLE decisions(b INTEGER,n INTEGER,body TEXT,PRIMARY KEY(b,n));
          CREATE TABLE signals(id TEXT PRIMARY KEY,b INTEGER,n INTEGER,type TEXT,episode TEXT,lifecycle TEXT,alert INTEGER,direction INTEGER,body TEXT);
          CREATE INDEX recent ON signals(n,type,b);
          CREATE INDEX by_time ON signals(b);
          CREATE TABLE research(created INTEGER PRIMARY KEY,body TEXT);
          CREATE TABLE worker(pid INTEGER,heartbeat INTEGER,running INTEGER);
          COMMIT;"""
        )
        with out:
            out.execute("insert into meta values(?,?,?)", (since, encode(c), mode))
    else:
        out = sqlite3.connect(target)
    start, settings, origin = out.execute("select * from meta").fetchone()
    if start != since or json.loads(settings) != c or mode and origin != mode:
        out.close()
        db.close()
        raise ValueError("run, mode or config mismatch; use a new signal store")
    return db, out, since, end, origin


def lifecycle(out, since, c, b, n, decision, prior, at):
    current = decision["triggers"]
    for name in sorted(set(prior) | set(current)):
        ident = digest([since, c["hash"], b, n, name])
        old = prior.get(name)
        new = current.get(name)
        alert = False
        if new is None:
            new = dict(old, direction=0)
            life = "END"
            episode = old["episode"]
        elif (
            old
            and old["included_sources"] == new["included_sources"]
            and old["direction"] == new["direction"]
            and old.get("phase") == new.get("phase")
        ):
            life = "CONTINUE"
            episode = old["episode"]
        else:
            recent = out.execute(
                "select episode from signals where n=? and type=? and alert=1 and b>=? order by b desc limit 1",
                (n, name, b - c["cooldown_minutes"] * MIN),
            ).fetchone()
            phase = new.get("phase")
            if phase == "COOLING_CANDIDATE":
                life = "COOLING"
                episode = old["episode"]
            elif phase == "ACTIVE_CANDIDATE" and (not old or old.get("phase") != phase):
                life = "UPGRADE" if old else "START"
                episode = ident
                alert = True
            elif recent:
                life = "SUPPRESSED"
                episode = recent[0]
            else:
                life = "START"
                episode = ident
                alert = True
        new.update(signal_id=ident, episode=episode, lifecycle=life, alert=alert, detected_at=at)
        out.execute(
            "insert into signals values(?,?,?,?,?,?,?,?,?)",
            (ident, b, n, name, episode, life, int(alert), new["direction"], encode(new)),
        )


def advance(db, out, since, end, c, mode, start=None, stop=None):
    last = out.execute("select max(b) from minutes").fetchone()[0]
    first = (since // MIN + 2) * MIN
    first = max(first, ((start or 0) + MIN - 1) // MIN * MIN)
    limit = min(end or now(), now()) - WAIT
    if stop is not None:
        limit = min(limit, stop)
    if last:
        first = max(first, last + MIN) if mode == "online" else last + MIN
        if start and mode != "online" and start > first:
            raise ValueError("use a new store for a disjoint range")
    if first > limit:
        return 0
    count = 0
    history = []
    for t, payload in out.execute(
        "select b,body from minutes order by b desc limit ?", (1440 + c["history_minutes"],)
    ):
        if t != first - (len(history) + 1) * MIN:
            break
        history.append(json.loads(payload))
    history.reverse()
    prior = {
        n: json.loads(body)["triggers"]
        for n, body in out.execute("select n,body from decisions where b=?", (last,))
    }
    if not history:
        prior = {}
    for b in range(first, limit + 1, MIN):
        before = time.monotonic()
        db.execute("begin")
        try:
            row = {e: minute(db, e, b, since, c) for e in VENUES}
        finally:
            db.rollback()
        history.append(row)
        if len(history) > 1441 + c["history_minutes"]:
            del history[0]
        at = b + WAIT if mode == "point_in_time_replay" else max(now(), b + WAIT)
        with out:
            for n in c["windows"]:
                f = features(history, n, c)
                result = assess(f, row, n, c, prior.get(n, {}))
                result.update(
                    window_start=b - n * MIN,
                    window_end=b,
                    analysis_window=n,
                    source_watermark=b + WATER,
                    evaluated_at=at,
                    rule_version=c["version"],
                    config_hash=c["hash"],
                    mode=mode,
                    evidence=f,
                    data_age_ms={
                        e: at - v["trade"]["event_ms"] if v.get("trade") else None
                        for e, v in row.items()
                    },
                    quality_reasons={
                        e: {
                            ch: h["state"]
                            for ch, h in v["health"].items()
                            if not h["complete"] or h["state"] != "ok"
                        }
                        for e, v in row.items()
                    },
                )
                lifecycle(out, since, c, b, n, result, prior.get(n, {}), at)
                prior[n] = result["triggers"]
                out.execute("insert into decisions values(?,?,?)", (b, n, encode(result)))
            out.execute("insert into minutes values(?,?,NULL,NULL)", (b, encode(row)))
        with out:
            out.execute(
                "update minutes set elapsed=?,available=? where b=?",
                ((time.monotonic() - before) * 1000, now(), b),
            )
        count += 1
    return count
