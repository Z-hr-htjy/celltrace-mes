"""Independent hand calculations and a per-second oracle for SQL summaries."""

import random
import sqlite3
import unittest

from celltrace.metrics import summarize


class MetricTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute(
            """CREATE TABLE events (
                event_id TEXT PRIMARY KEY, station TEXT, ts INTEGER, kind TEXT,
                serial TEXT, work_order TEXT, duration_s INTEGER, reading REAL,
                good INTEGER, code TEXT
            )"""
        )

    def alarm(self, i, ts, active, code="A101", station="GLUE"):
        self.db.execute(
            "INSERT INTO events(event_id,station,ts,kind,code) VALUES(?,?,?,?,?)",
            (f"E-{i:06d}", station, ts, "alarm_on" if active else "alarm_off", code),
        )

    def cycle(self, i, ts, seconds, good=1, station="GLUE", serial="GL-0001"):
        self.db.execute(
            """INSERT INTO events(event_id,station,ts,kind,duration_s,good,serial)
               VALUES(?,?,?,'cycle',?,?,?)""",
            (f"E-{i:06d}", station, ts, seconds, good, serial),
        )

    def test_hand_calculated_shift_with_rework_and_overlapping_alarms(self):
        self.alarm(1, 950, True)
        self.alarm(2, 1020, True, "A202")
        self.alarm(3, 1030, True, "A202")
        self.alarm(4, 1040, False)
        self.alarm(5, 1070, False, "A202")
        self.alarm(6, 1080, False, "A202")
        self.alarm(7, 1570, True)
        ts = 1070
        for i, seconds in enumerate(range(42, 52)):
            ts += seconds
            # The first and sixth attempts fail and are retried immediately.
            part = i - (i >= 1) - (i >= 6) + 1
            self.cycle(10 + i, ts, seconds, i not in (0, 5), serial=f"GL-{part:04d}")
        glue, fit = summarize(self.db, 1000, 1600)
        self.assertEqual((glue["station"], fit["station"]), ("GLUE", "FIT"))
        self.assertEqual((glue["ideal_s"], fit["ideal_s"]), (42, 48))
        self.assertEqual(
            glue["alarms"],
            [
                {"code": "A101", "start": 1000, "end": 1040, "open": False},
                {"code": "A202", "start": 1020, "end": 1070, "open": False},
                {"code": "A101", "start": 1570, "end": 1600, "open": True},
            ],
        )
        self.assertEqual(glue["planned_s"], 600)
        self.assertEqual(glue["downtime_s"], 100)
        self.assertEqual(glue["run_s"], 500)
        self.assertEqual((glue["total"], glue["good"]), (10, 8))
        self.assertEqual(glue["p95_s"], 51)
        self.assertAlmostEqual(glue["availability"], 5 / 6)
        self.assertAlmostEqual(glue["performance"], 0.84)
        self.assertAlmostEqual(glue["quality"], 0.8)
        self.assertAlmostEqual(glue["oee"], 0.56)
        self.assertEqual(fit["alarms"], [])

    def test_window_is_half_open_and_does_not_leak_later_state(self):
        self.alarm(1, 50, True)
        self.alarm(2, 100, False)
        self.alarm(3, 110, True)
        self.alarm(4, 200, False)
        self.alarm(5, 220, True)
        for i, ts in enumerate((99, 100, 199, 200), 6):
            self.cycle(i, ts, 48, station="FIT")
        glue, fit = summarize(self.db, 100, 200)
        self.assertEqual(
            glue["alarms"], [{"code": "A101", "start": 110, "end": 200, "open": True}]
        )
        self.assertEqual(fit["total"], 2)
        self.assertAlmostEqual(fit["oee"], 0.96)
        following, _ = summarize(self.db, 200, 220)
        self.assertEqual(following["alarms"], [])

    def test_equal_times_break_ties_by_event_id_not_insertion_order(self):
        self.alarm(5, 70, True)
        self.alarm(4, 70, False)
        self.alarm(3, 30, False)
        self.alarm(2, 30, True)
        self.alarm(1, 10, False)
        self.alarm(6, 80, False, station="FIT")
        glue, fit = summarize(self.db, 0, 100)
        self.assertEqual(
            glue["alarms"], [{"code": "A101", "start": 70, "end": 100, "open": True}]
        )
        self.assertEqual(fit["downtime_s"], 0)

    def test_late_clear_revises_past_report(self):
        self.alarm(1, 20, True)
        before = summarize(self.db, 0, 100)
        self.alarm(2, 35, False)
        after = summarize(self.db, 0, 100)
        self.assertEqual((before[0]["downtime_s"], after[0]["downtime_s"]), (80, 15))
        self.assertFalse(after[0]["alarms"][0]["open"])
        self.assertTrue(self.db.in_transaction)
        self.assertEqual(after, summarize(self.db, 0, 100))

    def test_p95_uses_nearest_rank_with_ties(self):
        for i, seconds in enumerate([45] * 18 + [50, 99]):
            self.cycle(i, i * 100, seconds)
        self.assertEqual(summarize(self.db, 0, 3000)[0]["p95_s"], 50)
        self.cycle(21, 2100, 60)
        self.assertEqual(summarize(self.db, 0, 3000)[0]["p95_s"], 60)

    def test_full_stop_and_no_output_are_distinct(self):
        self.alarm(1, 1, True)
        glue, fit = summarize(self.db, 10, 100)
        self.assertEqual(glue["availability"], 0)
        self.assertIsNone(glue["performance"])
        self.assertEqual(fit["availability"], 1)
        self.assertEqual(fit["performance"], 0)
        for station in (glue, fit):
            self.assertIsNone(station["quality"])
            self.assertIsNone(station["oee"])
            self.assertIsNone(station["p95_s"])

    def test_short_window_preserves_excess_performance_and_actual_zero_quality(self):
        self.cycle(1, 100, 42)
        self.cycle(2, 100, 48, good=0, station="FIT")
        glue, fit = summarize(self.db, 100, 120)
        self.assertAlmostEqual(glue["performance"], 2.1)
        self.assertAlmostEqual(glue["oee"], 2.1)
        self.assertEqual(fit["quality"], 0)
        self.assertEqual(fit["oee"], 0)

    def test_invalid_window(self):
        for start, end in ((1, 1), (2, 1)):
            with self.assertRaises(ValueError):
                summarize(self.db, start, end)
        for start, end in ((True, 2), (1, 2.5)):
            with self.assertRaises(TypeError):
                summarize(self.db, start, end)

    def test_randomized_against_per_second_state_machine(self):
        rng = random.Random(1729)
        history = [
            (
                rng.randrange(300),
                i,
                rng.choice(("GLUE", "FIT")),
                f"A10{rng.randrange(4)}",
                rng.choice((False, True)),
            )
            for i in range(400)
        ]
        rng.shuffle(history)
        for ts, i, station, code, active in history:
            self.alarm(i, ts, active, code, station)

        # Independent oracle: snapshot every second, without pairing intervals.
        state = {"GLUE": set(), "FIT": set()}
        snapshots = []
        ordered = iter(sorted(history))
        edge = next(ordered)
        for t in range(300):
            while edge and edge[0] == t:
                _, _, station, code, active = edge
                if active:
                    state[station].add(code)
                else:
                    state[station].discard(code)
                edge = next(ordered, None)
            snapshots.append({k: v.copy() for k, v in state.items()})

        for _ in range(30):
            start, end = sorted(rng.sample(range(301), 2))
            for result in summarize(self.db, start, end):
                station = result["station"]
                with self.subTest(start=start, end=end, station=station):
                    expected = [row[station] for row in snapshots[start:end]]
                    self.assertEqual(result["downtime_s"], sum(map(bool, expected)))
                    actual = [set() for _ in expected]
                    for alarm in result["alarms"]:
                        self.assertTrue(start <= alarm["start"] < alarm["end"] <= end)
                        for t in range(alarm["start"], alarm["end"]):
                            self.assertNotIn(alarm["code"], actual[t - start])
                            actual[t - start].add(alarm["code"])
                    self.assertEqual(actual, expected)
                    opened = {a["code"] for a in result["alarms"] if a["open"]}
                    self.assertEqual(opened, expected[-1])
