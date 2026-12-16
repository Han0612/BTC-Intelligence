"""Timing evidence. Offset sign is server minus local; never adjust the OS clock."""

from dataclasses import dataclass, field
import time


def mono():
    return time.monotonic_ns() // 1_000_000


def server_ms(ex, j):
    if ex == "binance":
        t = int(j["serverTime"])
    elif ex == "okx":
        t = int(j[0]["ts"])
    else:
        # Bybit result also has seconds, but they lack millisecond resolution.
        t = int(j["timeNano"]) // 1_000_000
    if not 10**12 <= t < 10**13:
        raise ValueError("server time unit")
    return t


@dataclass
class Clock:
    samples: list = field(default_factory=list)
    anchor: tuple | None = None
    state: str = "uncalibrated"
    calibration: int | None = None

    def reset(self, reason):
        self.samples.clear()
        self.state = reason
        self.calibration = None

    def observe(self, wall, steady):
        previous = self.anchor
        self.anchor = (wall, steady)
        if previous:
            wall_gap, elapsed = wall - previous[0], steady - previous[1]
            if abs(wall_gap - elapsed) > 100 or elapsed > 10000:
                self.reset("jump_or_pause")
                return True
        return False

    def estimate(self, steady):
        self.samples = [s for s in self.samples if 0 <= steady - s[0] <= 120000]
        usable = sorted(self.samples, key=lambda s: s[1])[:5]
        if len(usable) < 3:
            if self.state == "trusted":
                self.reset("expired")
            return None
        # Intersection of server-time bounds. Allow 1 ms quantization plus
        # 100 ppm oscillator drift since each measurement.
        low = max(o - r / 2 - 1 - (steady - t) * 0.0001 for t, r, o in usable)
        high = min(o + r / 2 + 1 + (steady - t) * 0.0001 for t, r, o in usable)
        if low > high:
            self.reset("inconsistent")
            return None
        self.state = "trusted"
        return (low + high) / 2, (high - low) / 2

    def add(self, start, finish, before, after, server):
        rtt = after - before
        if rtt < 0 or abs(finish - start - rtt) > 100:
            self.reset("jump_during_request")
            return None
        offset = server - (start + finish) / 2
        if rtt <= 500:
            if self.samples:
                _, old_rtt, old = min(self.samples, key=lambda s: s[1])
                if abs(offset - old) > (rtt + old_rtt) / 2 + 20:
                    self.reset("offset_shift")
            self.samples.append((after, rtt, offset))
        return self.estimate(after)

    def stamp(self, steady):
        if not self.calibration or not self.estimate(steady):
            return None
        return self.calibration

    def measure(self, db, ex, start, finish, before, after, server):
        est = self.add(start, finish, before, after, server)
        offset, error = est if est else (None, None)
        with db:
            row = db.execute(
                """INSERT INTO clocks VALUES(NULL,?,?,?,?,?,?,?,?,?)""",
                (
                    ex,
                    start,
                    finish,
                    server,
                    after - before,
                    server - (start + finish) / 2,
                    offset,
                    error,
                    self.state,
                ),
            )
        self.calibration = row.lastrowid if est else None
