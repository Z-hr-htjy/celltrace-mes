"""Validate, quarantine, and project an immutable event log into per-part states."""

import json
import re
import sqlite3
import time
from itertools import groupby
from pathlib import Path

from .delivery import enqueue, init_delivery

LIMITS = {"GLUE": (38.0, 42.0, "g"), "FIT": (0.0, 1.5, "mm")}
COMMON = {"event_id", "station", "kind", "ts"}
CYCLE = COMMON | {"duration_s", "serial", "work_order", "reading"}


def connect(path: str | Path) -> sqlite3.Connection:
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA recursive_triggers=ON")
        # A concurrent first open can race the journal mode change even with busy_timeout.
        for attempt in range(6):
            try:
                db.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError as error:
                if "locked" not in str(error).lower() or attempt == 5:
                    raise
                time.sleep(0.01 * 2**attempt)
        init_delivery(db)
        db.executescript(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8"))
        return db
    except Exception:
        db.close()
        raise


def _matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value, flags=re.ASCII)


def validate(item):
    """Validate the transport schema separately from process tolerances."""
    if not isinstance(item, dict) or not _matches(r"E-\d{6}", item.get("event_id")):
        raise ValueError("event_id")
    if item.get("station") not in ("GLUE", "FIT"):
        raise ValueError("station")
    if type(item.get("ts")) is not int or not 0 <= item["ts"] < 2**32:
        raise ValueError("timestamp")
    if item.get("kind") in ("alarm_on", "alarm_off"):
        if item.keys() != COMMON | {"code"} or not _matches(r"A\d{3}", item.get("code")):
            raise ValueError("alarm")
        return dict(item)
    if item.get("kind") != "cycle" or item.keys() != CYCLE:
        raise ValueError("schema")
    if not _matches(r"GL-\d{4}", item["serial"]) or not _matches(
        r"WO-\d{4}", item["work_order"]
    ):
        raise ValueError("identity")
    if type(item["duration_s"]) is not int or not 1 <= item["duration_s"] <= 3600:
        raise ValueError("duration")
    value = item["reading"]
    if type(value) not in (int, float) or not 0 <= value <= 10000 or round(value, 2) != value:
        raise ValueError("reading")
    return dict(item, reading=float(value) or 0.0)


def project(rows):
    """Fold one serial sorted by (ts,event_id), retaining all failed attempts."""
    state = "WAIT_GLUE"
    attempts = 0
    for attempts, row in enumerate(rows, 1):
        if row["station"] == "GLUE":
            # Any new glue attempt invalidates an earlier assembly result.
            state = "WAIT_FIT" if row["good"] else "REWORK_GLUE"
        elif state in ("WAIT_FIT", "REWORK_FIT", "PASS"):
            state = "PASS" if row["good"] else "REWORK_FIT"
        else:
            state = "GAP"
    if not attempts:
        raise ValueError("expected at least one cycle")
    return {
        "work_order": row["work_order"],
        "status": state,
        "attempts": attempts,
        "first_pass": int(state == "PASS" and attempts == 2),
        "last_ts": row["ts"],
    }


def cycles(db, serial):
    return db.execute(
        """SELECT event_id,station,ts,work_order,duration_s,reading,good
                      FROM events WHERE kind='cycle' AND serial=? ORDER BY ts,event_id""",
        (serial,),
    ).fetchall()


def as_of(db, end):
    """Reconstruct historical state without leaking later results into replay."""
    ordered = db.execute(
        """SELECT serial, station, ts, work_order, good FROM events
                           WHERE kind='cycle' AND ts<? ORDER BY serial,ts,event_id""",
        (end,),
    )
    return [
        dict(serial=sn, **project(group))
        for sn, group in groupby(ordered, lambda r: r["serial"])
    ]


def canonical(item):
    try:
        return json.dumps(item, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except ValueError:
        # Preserve non-JSON numeric constants for review as text, never bare NaN.
        return json.dumps({"invalid_json": json.dumps(item, sort_keys=True)})


def _insert(db, item):
    event = validate(item)
    raw = canonical(event)
    existing = db.execute(
        "SELECT raw FROM events WHERE event_id=?", (event["event_id"],)
    ).fetchone()
    if existing:
        if existing[0] != raw:
            raise ValueError("event_conflict")
        return False
    good = None
    if event["kind"] == "cycle":
        sn, wo = event["serial"], event["work_order"]
        db.execute("INSERT OR IGNORE INTO parts VALUES (?,?)", (sn, wo))
        if (
            db.execute("SELECT work_order FROM parts WHERE serial=?", (sn,)).fetchone()[0]
            != wo
        ):
            raise ValueError("order_conflict")
        low, high, _ = LIMITS[event["station"]]
        good = int(low <= event["reading"] <= high)
    values = {k: event.get(k) for k in CYCLE | {"code"}}
    db.execute(
        """INSERT INTO events(event_id,station,ts,kind,serial,work_order,duration_s,reading,good,code,raw)
                  VALUES (:event_id,:station,:ts,:kind,:serial,:work_order,:duration_s,:reading,:good,:code,:raw)""",
        dict(values, good=good, raw=raw),
    )
    return True


def ingest(db, records, source="batch"):
    """One atomic batch. Duplicate messages count in the audit, never as cycles."""
    stats = {"accepted": 0, "duplicate": 0, "rejected": 0}
    changed = set()
    if db.in_transaction:
        raise ValueError("ingest owns the write transaction")
    with db:
        db.execute("BEGIN IMMEDIATE")
        for record in records:
            try:
                added = _insert(db, record)
            except ValueError as exc:
                db.execute(
                    """INSERT INTO quarantine(reason,raw) VALUES (?,?)
                              ON CONFLICT(reason,raw) DO UPDATE SET occurrences=occurrences+1""",
                    (str(exc), canonical(record)),
                )
                stats["rejected"] += 1
                continue
            stats["accepted" if added else "duplicate"] += 1
            if added and record["kind"] == "cycle":
                changed.add(record["serial"])
        for sn in sorted(changed):
            payload = project(cycles(db, sn))
            rev = enqueue(db, sn, payload)
            db.execute(
                """INSERT INTO products VALUES (:sn,:status,:attempts,:first_pass,:last_ts,:rev)
                          ON CONFLICT(serial) DO UPDATE SET status=excluded.status,
                          attempts=excluded.attempts, first_pass=excluded.first_pass,
                          last_ts=excluded.last_ts, revision=excluded.revision""",
                dict(payload, sn=sn, rev=rev),
            )
        db.execute(
            """INSERT INTO batches(source,accepted,duplicate,rejected)
                      VALUES(:source,:accepted,:duplicate,:rejected)""",
            dict(stats, source=source),
        )
    return stats
