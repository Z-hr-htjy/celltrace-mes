"""Run a repeatable, local batch benchmark with python -m scripts.benchmark [--tcp]."""

import argparse
import json
import math
import platform
import random
import sqlite3
from contextlib import closing
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from celltrace.edge import poll_simulated
from celltrace.metrics import summarize
from celltrace.store import connect, ingest

START = 1_735_000_000
PARTS = 9_000
END = START + PARTS * 70 + 55
SEED = 1729
ROUNDS = 3


def make_batch() -> list[dict]:
    """An alarm-heavy stress fixture. All processing and stop windows are disjoint
    within a station except for deliberately overlapping pairs of alarm codes.
    """
    records = []
    for i in range(1, PARTS + 1):
        slot = START + (i - 1) * 70
        for station, offset, duration, value in (
            ("GLUE", 0, 44 + i % 6, (3800 + i % 401) / 100),
            ("FIT", 55, 49 + i % 6, (i % 151) / 100),
        ):
            finish = slot + offset + duration
            records.append(
                {
                    "station": station,
                    "ts": finish,
                    "kind": "cycle",
                    "serial": f"GL-{i:04d}",
                    "work_order": f"WO-{1001 + (i - 1) // 100:04d}",
                    "duration_s": duration,
                    "reading": value,
                }
            )
            # Skip every ninth part and alternate stations: 4,000 pairs per station.
            if i % 9 and station == ("GLUE" if i % 2 else "FIT"):
                for code, delay in (("A101", 1), ("A202", 5)):
                    for kind, delta in (("alarm_on", 0), ("alarm_off", 7)):
                        records.append(
                            {
                                "station": station,
                                "code": code,
                                "kind": kind,
                                "ts": finish + delay + delta,
                            }
                        )
    records.sort(key=lambda row: row["ts"])
    for index, row in enumerate(records, 1):
        row["event_id"] = f"E-{index:06d}"
    return records


def measure(path, records, replay):
    """Time just the single committed batch and full report, without verification."""
    with closing(connect(str(path))) as db:
        start = perf_counter()
        result = ingest(db, records)
        committed = perf_counter()
        summary = summarize(db, START, END)
        finished = perf_counter()
        counts = tuple(result[k] for k in ("accepted", "duplicate", "rejected"))
        expected = (0, 50_000, 0) if replay else (50_000, 0, 0)
        if counts != expected or db.in_transaction:
            raise RuntimeError(f"Unexpected counts or uncommitted batch: {counts}")
        events = [row[0] for row in db.execute("SELECT raw FROM events ORDER BY event_id")]
        versions = [
            tuple(row)
            for row in db.execute(
                "SELECT serial, revision FROM outbox ORDER BY serial, revision"
            )
        ]
        if len(events) != 50_000 or versions != [
            (f"GL-{i:04d}", 1) for i in range(1, PARTS + 1)
        ]:
            raise RuntimeError("Unexpected event count or outbox revisions")
        if [row["station"] for row in summary] != ["GLUE", "FIT"]:
            raise RuntimeError("Incomplete station summary")
        for row in summary:
            # Each pair covers 7 + 7 - 3 = 11 seconds. All attempts should pass.
            ideal = {"GLUE": 42, "FIT": 48}[row["station"]]
            if (
                row["total"] != PARTS
                or row["good"] != PARTS
                or row["downtime_s"] != 44_000
                or not math.isclose(row["oee"], PARTS * ideal / (END - START))
            ):
                raise RuntimeError(f"Unexpected metrics at {row['station']}")
    return (committed - start, finished - committed), (events, versions, summary)


def run_round(original, shuffled):
    with TemporaryDirectory() as folder:
        path = Path(folder) / "line.sqlite"
        first, before = measure(path, original, replay=False)
        # Reopen the on-disk database to exercise persistence across connections.
        second, after = measure(path, shuffled, replay=True)
        if before != after:
            raise RuntimeError("Replay changed event data, outbox keys or station metrics")
    events, versions, summary = before
    timings = {
        "ingest": first[0],
        "summarize": first[1],
        "shuffled_replay": second[0],
        "recompute": second[1],
    }
    verified = {
        "accepted": len(events),
        "replay_duplicates": len(shuffled),
        "events_after_replay": len(events),
        "raw_events_unchanged": True,
        "outbox_rows_before_and_after": len(versions),
        "metrics_unchanged": True,
        "stations": {
            row["station"]: {k: row[k] for k in ("good", "total", "downtime_s", "oee")}
            for row in summary
        },
    }
    return timings, verified


def tcp_round_trip():
    """Transport-only experiment from docs/modbus.md, separate from SQLite."""
    events = [
        {
            "event_id": f"E-{i:06d}",
            "station": "FIT" if i % 2 else "GLUE",
            "ts": START + i,
            "kind": "cycle",
            "serial": f"GL-{i % 10000:04d}",
            "work_order": f"WO-{i // 10000:04d}",
            "duration_s": 47,
            "reading": (i % 4000) / 100,
        }
        for i in range(65_537)
    ]
    start = perf_counter()
    if poll_simulated(events, disconnect_at=65_536) != events:
        raise RuntimeError("Modbus replay mismatch")
    return {
        "rows_matched_in_order": len(events),
        "disconnect_index": 65_536,
        "seconds": round(perf_counter() - start, 6),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tcp", action="store_true", help="also test Modbus wraparound")
    args = parser.parse_args()
    original = make_batch()
    shuffled = original.copy()
    random.Random(SEED).shuffle(shuffled)
    rounds = []
    verified = None
    for _ in range(ROUNDS):
        times, checks = run_round(original, shuffled)
        if verified is not None and checks != verified:
            raise RuntimeError("Results changed between rounds")
        verified = checks
        rounds.append({name: round(value, 6) for name, value in times.items()})
    result = {
        "environment": {
            "os": platform.system(),
            "arch": platform.machine(),
            "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version,
        },
        "fixture": {
            "parts": PARTS,
            "cycle_events": 2 * PARTS,
            "alarm_edges": len(original) - 2 * PARTS,
            "shuffle_seed": SEED,
            "storage": "fresh temporary SQLite file per round",
        },
        "verified_each_round": verified,
        "rounds_s": rounds,
        "median_s": {k: median(row[k] for row in rounds) for k in rounds[0]},
    }
    if args.tcp:
        result["modbus_loopback"] = tcp_round_trip()
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
