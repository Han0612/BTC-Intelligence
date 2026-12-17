"""Deterministic research only. No network client or trading credentials."""

from pathlib import Path
import hashlib, json, tomllib, math
from ..derivatives.market import MIN, VENUES

WATER = 3000
WAIT = 6000
DEFAULT = Path(__file__).resolve().parents[3] / "config/signals.toml"


def encode(x):
    return json.dumps(x, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def digest(x):
    return hashlib.sha256(encode(x).encode()).hexdigest()


def config(file=DEFAULT):
    c = tomllib.loads(Path(file).read_text())
    if not c.get("version") or not isinstance(c["version"], str):
        raise ValueError("missing rule version")
    expected = (
        set(tomllib.loads(DEFAULT.read_text()))
        if Path(file) != DEFAULT and DEFAULT.is_file()
        else set(c)
    )
    if set(c) != expected:
        raise ValueError("invalid signal settings")
    if (
        c["windows"] != [1, 5, 15, 60, 240, 1440]
        or c["sources"] not in (2, 3)
        or not 0.95 <= c["coverage"] <= 1
        or c["bucket"] not in (25, 50)
    ):
        raise ValueError("invalid windows, coverage, source count or bucket")
    for k in ("price", "interest", "baseline_n"):
        if len(c[k]) != 6:
            raise ValueError(k)
    for k, v in c.items():
        if k != "version" and not all(
            type(x) in (int, float) and math.isfinite(x) and x > 0
            for x in (v if isinstance(v, list) else [v])
        ):
            raise ValueError(k)
    if (
        any(type(x) != int for x in [c["history_minutes"], *c["baseline_n"], *c["horizons"]])
        or not c["horizons"]
    ):
        raise ValueError("integer sample windows required")
    if any(c[k] > 1 for k in ("pressure", "wall_share", "wall_frequency", "book_imbalance")):
        raise ValueError("fraction exceeds one")
    c["hash"] = digest(c)
    return c
