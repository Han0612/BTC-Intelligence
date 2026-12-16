"""macOS controller for one detached validation process; no process-name kills."""

import argparse
import fcntl
import json
import os
import signal
import subprocess
import time
from pathlib import Path

from btc_intelligence.derivatives.storage import DB, connect, exclusive

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / ".venv/bin/btc-intelligence"
STATE = Path("data/derivatives-task.json")


def own(state):
    pid = state["pid"]
    args = subprocess.run(
        ["ps", "-p", str(pid), "-o", "lstart=,args="], capture_output=True, text=True
    ).stdout.strip()
    return args and args == state["identity"] and str(CLI) + " derivatives-run --seconds " in args


def state_for(pid):
    identity = subprocess.check_output(
        ["ps", "-p", str(pid), "-o", "lstart=,args="], text=True
    ).strip()
    return dict(pid=pid, identity=identity)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("op", choices=("start", "status", "stop", "report", "log"))
    p.add_argument("seconds", nargs="?", type=int, default=86400)
    p.add_argument("--profile", choices=("smoke", "stability", "drill"))
    a = p.parse_args()
    work = ROOT / "data" / "quality" / a.profile if a.profile else ROOT
    if a.op == "start":
        work.mkdir(exist_ok=True, parents=True)
    os.chdir(work)
    (work / "logs").mkdir(exist_ok=True)
    DB.parent.mkdir(exist_ok=True)
    log = work / "logs/derivatives-task.log"
    if a.op == "log":
        os.execlp("tail", "tail", "-n", "40", str(log))
    with open("data/m3a-control.lock", "a") as control:
        fcntl.flock(control, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = json.loads(STATE.read_text()) if STATE.exists() else None
        alive = bool(state and own(state))
        if a.op == "start":
            if a.profile and DB.exists():
                p.error("profile already contains evidence")
            if a.seconds < 1:
                p.error("seconds must be positive")
            if alive:
                p.error("task already running")
            try:
                with exclusive():
                    pass
            except BlockingIOError:
                p.error("collector or backfill already running")
            args = [str(CLI), "derivatives-run", "--seconds", str(a.seconds)]
            if a.profile:
                args.append("--archive")
            if a.profile == "drill":
                args.extend(["--drill-after", "35", "--drill-exchange", "okx"])
            with log.open("ab") as f:
                task = subprocess.Popen(
                    args,
                    stdin=subprocess.DEVNULL,
                    stdout=f,
                    stderr=f,
                    start_new_session=True,
                )
            time.sleep(0.3)
            if task.poll() is not None:
                p.error("start failed; check log")
            state = state_for(task.pid)
            if not own(state):
                p.error("cannot verify detached task identity")
            if a.profile:
                guard = subprocess.Popen(
                    ["/usr/bin/caffeinate", "-i", "-w", str(task.pid)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                state["idle_guard_pid"] = guard.pid
            STATE.write_text(json.dumps(state))
            for _ in range(100):
                if task.poll() is not None:
                    p.error("task exited; check log")
                if DB.exists():
                    db = connect(readonly=True)
                    try:
                        r = db.execute(
                            "SELECT start_ms FROM runs WHERE end_ms IS NULL ORDER BY start_ms DESC LIMIT 1"
                        ).fetchone()
                        if r:
                            state["start_ms"] = r[0]
                            STATE.write_text(json.dumps(state))
                            break
                    finally:
                        db.close()
                time.sleep(0.1)
            print(json.dumps({"running": own(state), "start_ms": state.get("start_ms")}))
            return
        if a.op == "stop":
            if not alive:
                print("No matching background task")
                return
            os.kill(state["pid"], signal.SIGTERM)
            for _ in range(150):
                if not own(state):
                    print("Stopped")
                    return
                time.sleep(0.1)
            p.error("shutdown pending; check log")
        if a.op == "report":
            args = (
                ["--run-start", str(state["start_ms"])]
                if state and state.get("start_ms")
                else ["--hours", "24"]
            )
            os.execv(CLI, [str(CLI), "derivatives-report", *args])
        print(json.dumps({"background_task": alive}), flush=True)
        os.execv(CLI, [str(CLI), "derivatives-status"])


if __name__ == "__main__":
    main()
