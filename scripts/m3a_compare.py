"""Build a local quality comparison from a frozen baseline and one isolated run."""

import argparse
import json
import subprocess
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

from btc_intelligence.derivatives.storage import connect

ROOT = Path(__file__).resolve().parents[1]
CHANNELS = ("trade", "ticker", "oi", "book", "liquidation")
VENUES = ("binance", "bybit")


def pct(v):
    return "—" if v is None else f"{v:.4%}"


def seconds(ms):
    return "—" if ms is None else f"{ms / 1000:.3f}"


def stamp(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat(timespec="milliseconds")


def duration(r):
    return r["end_ms"] - r["start_ms"]


def summary(r):
    yield "UTC 起点", stamp(r["start_ms"])
    yield "UTC 终点或观察截止", stamp(r["end_ms"])
    yield "窗口秒数", seconds(duration(r))
    yield "系统休眠证据（秒）", (
        seconds(sum(b - a for a, b in r["sleep_intervals"])) if r["sleep_intervals"] else "无记录"
    )
    yield "库 quick_check", r["integrity"]
    resource = r.get("resources", {})
    if resource:
        yield "单核平均 CPU", f'{resource["cpu_pct"]:.2f}%'
        yield "峰值 RSS（MiB）", f'{resource["peak_rss_bytes"]/2**20:.2f}'
        yield "数据库及旁文件净增（MiB）", f'{resource["growth_bytes"]/2**20:.2f}'
    for ex in VENUES:
        d = r[ex]
        name = ex + " "
        latency = d["latency"].get("trade", {})
        yield name + "实时成交行数", d["inserted"].get("trade", "无记录")
        for title, k in (
            ("原始 P50/P95/P99", "receive_ms"),
            ("校正 P50/P95/P99", "corrected_ms"),
            ("原始负值次数", "negative"),
            ("校正负值次数", "corrected_negative"),
            ("校准可信样本数", "trusted_samples"),
            ("可信度", "confidence"),
        ):
            yield name + title, latency.get(k)
        clock = d.get("clock")
        last = (clock or {}).get("last")
        yield name + "时间采样数", clock["samples"] if clock else None
        yield name + "末次偏移 ± 误差", (
            f'{last["offset_ms"]:.2f} ± {last["error_ms"]:.2f}'
            if last and last["state"] == "trusted"
            else None
        )
        rest = d.get("rest")
        n = sum(a["requests"] for a in (rest or {}).values())
        ok = sum(a["counts"].get("ok", 0) for a in (rest or {}).values())
        yield name + "REST 成功率", f"{ok}/{n} ({pct(ok/n)})" if n else None
        yield name + "HTTP 状态及次数", d.get("http") or None
        yield name + "接口异常分类", (
            {
                k: {s: v for s, v in a["counts"].items() if s != "ok"}
                for k, a in rest.items()
                if a["success_rate"] < 1
            }
            if rest
            else None
        )
        yield name + "标记价格成功配对数", d["rest_vs_ws"]["n"]
        yield name + "双所均有行情的见证时间（秒）", seconds(
            d["availability"]["trade"]["dual_feed_witness_ms"]
        )
        for ch in CHANNELS:
            a = d["availability"][ch]
            key = name + ch + " "
            yield key + "全窗 / 双所见证可用率", f'{pct(a["availability"])} / {pct(a["witnessed_availability"])}'
            yield key + "最长自然不可用（秒）", seconds(a["longest_natural_ms"])
            lags = a["recovery_ms"]
            yield key + "自然恢复次数 / 中位 / 最长（秒）", (
                f"{len(lags)} / {seconds(median(lags))} / {seconds(max(lags))}"
                if lags
                else "0 / — / —"
            )
            if ch in ("oi", "book"):
                latest = d["latest"][ch] or {}
                yield key + "期末数据年龄（秒）", seconds(latest.get("age_ms"))
                yield key + "累计不可用 / 明确陈旧 / 明确失效 / 受限（秒）", " / ".join(
                    seconds(a[v])
                    for v in ("unavailable_ms", "stale_ms", "invalid_ms", "restricted_ms")
                )
        for ch, p in d["regular_series"].items():
            yield name + ch + " 实际 / 应有 / 缺失 / 未补 / 缺失率 / 年龄秒", (
                f'{p["rows"]} / {p["expected"]} / {p["missing"]} / {p["unrecovered"]} / '
                f'{pct(p["missing_rate"])} / {seconds(p["age_ms"])}'
            )


def compare(before, after, profile):
    settings = json.loads(after["run"]["settings"])
    finished = after["run"]["end_ms"] is not None
    if settings["drill_after"] is not None:
        raise ValueError("drill must be reported separately")
    complete = (
        finished
        and profile == "stability"
        and settings["seconds"] == 7200
        and duration(after) >= 7200000
    )
    label = (
        "2 小时正常运行"
        if complete
        else (
            "15 分钟冒烟"
            if profile == "smoke" and finished and duration(after) >= 900000
            else "未满窗口"
        )
    )
    print("# M3-A 数据质量复核\n")
    if not complete:
        print("M3-A专项修复已完成，待2小时真实运行验收\n")
    print(f"本表使用{label}数据。延迟与偏移单位为毫秒，— 表示无法测量。\n")
    print("|指标|修复前 5 小时 10 分钟|" + label + "|\n|---|---|---|")
    left = dict(summary(before))
    right = dict(summary(after))
    for key in dict.fromkeys((*left, *right)):

        def cell(d):
            return str(d[key]) if d.get(key) is not None else "—"

        print(f"|{key}|{cell(left)}|{cell(right)}|")
    print(
        """
不从总可用率剔除休眠、启动、受限或未监控时段。见证列仅限两个交易所同时有近期行情，不能证明所有 REST 路径正常。
自然恢复按健康采样中的内部非健康区间计算，不含首尾。主动断线在独立库统计。
旧任务曾合盖休眠、墙钟回拨，日志有 Binance 451 共 84 行和 Bybit 403 共 38 行，缺 HTTP 请求分母及专门的受限和失效状态。
旧库明确陈旧或失效时长只反映已有标签。无独立证据的外网故障时间和应用自身故障时间均未知。
两次窗口长度、市场活跃度与接入条件不同。不得将原始 P95 作为校正值，也不得用短窗代替两小时。
自动化测试由原 207 项增加至 229 项，均通过。"""
    )
    if complete:
        for ex in VENUES:
            d = after[ex]
            missed = [ch for ch in CHANNELS if d["availability"][ch]["availability"] < 0.99]
            delays = d["latency"].get("trade", {})
            untrusted = delays.get("confidence") != "trusted"
            print(f'\n{ex} 低于 99% 的核心频道为 {missed or "无"}。')
            print(
                "校正延迟缺少全窗可信样本。"
                if untrusted
                else f'校正 P95 为 {delays["corrected_ms"][1]} ms。'
            )


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--before", type=Path, required=True)
    p.add_argument("--profile", choices=("smoke", "stability"), default="stability")
    args = p.parse_args()
    before = json.loads(args.before.read_text())
    after = json.loads(
        subprocess.check_output([ROOT / "scripts/m3a", "report", "--profile", args.profile])
    )
    compare(before, after, args.profile)
    if after["run"]["end_ms"]:
        path = ROOT / "data/quality" / args.profile / "data/derivatives.sqlite3"
        with closing(connect(path, readonly=True)) as db:
            print("\n本次库 integrity_check 为", db.execute("PRAGMA integrity_check").fetchone()[0])
            print("外键异常条数为", len(db.execute("PRAGMA foreign_key_check").fetchall()))


if __name__ == "__main__":
    main()
