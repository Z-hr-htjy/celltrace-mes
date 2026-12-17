"""Station OEE and alarm timelines for a half-open event-time window."""

import sqlite3
from itertools import groupby
from operator import itemgetter

# Read cycles and alarm edges in a single SQLite snapshot. Run LAG before
# filtering out old edges so a stop in the previous shift carries forward.
_SUMMARY = """
WITH stations(station, ideal_s, position) AS (
    VALUES ('GLUE', 42, 1), ('FIT', 48, 2)
),
cycles AS (
    SELECT station, good, duration_s,
           CUME_DIST() OVER (PARTITION BY station ORDER BY duration_s) AS cdf
      FROM events
     WHERE kind = 'cycle' AND ts >= :start AND ts < :end
),
production AS (
    SELECT station, COUNT(*) AS total, SUM(good) AS good,
           MIN(CASE WHEN cdf >= 0.95 THEN duration_s END) AS p95_s
      FROM cycles
     GROUP BY station
),
edges AS (
    SELECT station, code, ts, event_id, kind,
           LAG(kind, 1, 'alarm_off') OVER (
               PARTITION BY station, code ORDER BY ts, event_id
           ) AS previous_kind
      FROM events
     WHERE kind IN ('alarm_on', 'alarm_off') AND ts < :end
),
changes AS (
    SELECT station, code, ts, kind,
           LEAD(ts) OVER (
               PARTITION BY station, code ORDER BY ts, event_id
           ) AS cleared
      FROM edges
     WHERE kind <> previous_kind
),
stops AS (
    SELECT station, code, MAX(ts, :start) AS begin_s,
           COALESCE(cleared, :end) AS finish_s, cleared IS NULL AS still_open
      FROM changes
     WHERE kind = 'alarm_on' AND COALESCE(cleared, :end) > MAX(ts, :start)
)
SELECT s.station, s.ideal_s, COALESCE(p.total, 0) AS total,
       COALESCE(p.good, 0) AS good, p.p95_s,
       a.code, a.begin_s, a.finish_s, a.still_open
  FROM stations AS s
  LEFT JOIN production AS p ON p.station = s.station
  LEFT JOIN stops AS a ON a.station = s.station
 ORDER BY s.position, a.begin_s, a.finish_s, a.code
"""


def _union_seconds(alarms: list[dict], start: int) -> int:
    """Count only new coverage in intervals ordered by their start time."""
    covered_until = start
    seconds = 0
    for alarm in alarms:
        seconds += max(0, alarm["end"] - max(covered_until, alarm["start"]))
        covered_until = max(covered_until, alarm["end"])
    return seconds


def summarize(conn: sqlite3.Connection, start: int, end: int) -> list[dict]:
    """Report GLUE then FIT over [start, end), in integer Unix seconds.

    All attempts count, including rework. Undefined rates are None. An open
    alarm is still active just before the report cutoff, even on replay.
    """
    if type(start) is not int or type(end) is not int:
        raise TypeError("window bounds must be integer Unix seconds")
    if start >= end:
        raise ValueError("start must be earlier than end")

    planned = end - start
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    cursor.execute(_SUMMARY, {"start": start, "end": end})
    report = []
    for station, group in groupby(cursor, itemgetter("station")):
        rows = list(group)
        production = rows[0]
        alarms = [
            {
                "code": row["code"],
                "start": row["begin_s"],
                "end": row["finish_s"],
                "open": bool(row["still_open"]),
            }
            for row in rows
            if row["code"] is not None
        ]
        downtime = _union_seconds(alarms, start)
        run = planned - downtime
        total, good = production["total"], production["good"]
        ideal = production["ideal_s"]
        availability = run / planned
        performance = ideal * total / run if run else None
        quality = good / total if total else None
        oee = None
        if performance is not None and quality is not None:
            oee = availability * performance * quality

        report.append(
            {
                "station": station,
                "planned_s": planned,
                "downtime_s": downtime,
                "run_s": run,
                "total": total,
                "good": good,
                "ideal_s": ideal,
                "availability": availability,
                "performance": performance,
                "quality": quality,
                "oee": oee,
                "p95_s": production["p95_s"],
                "alarms": alarms,
            }
        )
    return report
