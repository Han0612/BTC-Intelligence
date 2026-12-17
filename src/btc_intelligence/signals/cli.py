import json, time, signal, os, fcntl
from pathlib import Path
from . import DEFAULT, config, encode, MIN, WAIT
from .engine import open_pair, advance, now


def register(commands, positive):
    for op in ("run", "replay", "latest", "history", "report", "evaluate", "status"):
        p = commands.add_parser("signals-" + op)
        p.add_argument("--input", type=Path, required=True)
        p.add_argument("--store", type=Path, required=True)
        p.add_argument("--config", type=Path, default=DEFAULT)
        p.add_argument("--json", action="store_true")
        if op in ("report", "evaluate"):
            p.add_argument("--output", type=Path)
        if op == "run":
            p.add_argument("--seconds", type=positive)
        if op in ("history", "replay"):
            p.add_argument("--start-ms", type=int)
            p.add_argument("--end-ms", type=int)
        if op == "history":
            p.add_argument("--type")
            p.add_argument("--evidence", action="store_true")


def live(db, out, since, end, c, mode, seconds):
    if end:
        raise ValueError("collector stopped")
    deadline = time.time() + (seconds or float("inf"))
    stop = False

    def interrupt(*args):
        nonlocal stop
        stop = True

    previous = signal.signal(signal.SIGTERM, interrupt)
    try:
        with out:
            out.execute("delete from worker")
            out.execute("insert into worker values(?,?,1)", (os.getpid(), now()))
        total = 0
        due = 0
        while not stop and time.time() < deadline:
            ended = db.execute("select end_ms from runs where start_ms=?", (since,)).fetchone()[0]
            if ended:
                break
            if now() >= due:
                total += advance(db, out, since, None, c, mode, start=(now() - WAIT) // MIN * MIN)
                due = ((now() - WAIT) // MIN + 1) * MIN + WAIT
            with out:
                out.execute("update worker set heartbeat=?", (now(),))
            time.sleep(max(0, min(2, deadline - time.time(), (due - now()) / 1000)))
        return dict(minutes=total, stopped=True)
    finally:
        with out:
            out.execute("update worker set running=0,heartbeat=?", (now(),))
        signal.signal(signal.SIGTERM, previous)


def dispatch(args):
    op = args.command[8:]
    if (
        op in ("replay", "history")
        and args.start_ms is not None
        and args.end_ms is not None
        and args.end_ms < args.start_ms
    ):
        raise ValueError("reversed range")
    c = config(args.config)
    mode = {"replay": "point_in_time_replay", "run": "online"}.get(op)
    db, out, since, end, origin = open_pair(args.input, args.store, c, bool(mode), mode)
    try:
        if mode:
            with os.fdopen(
                os.open(str(args.store) + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600),
                "r+",
            ) as guard:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if op == "run":
                    result = live(db, out, since, end, c, mode, args.seconds)
                else:
                    result = dict(
                        minutes=advance(db, out, since, end, c, mode, args.start_ms, args.end_ms),
                        mode=mode,
                    )
        else:
            from .report import query

            result = query(op, args, db, out, end, origin, c)
        output = (
            result
            if isinstance(result, str)
            else encode(result) if args.json else json.dumps(result, ensure_ascii=False, indent=2)
        )
        if getattr(args, "output", None):
            with args.output.open("x") as file:
                file.write(output + "\n")
        else:
            print(output)
        return 0
    finally:
        db.close()
        out.close()
