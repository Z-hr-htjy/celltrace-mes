"""Exercise the ingest boundary and compare durable state across delivery orders."""

import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from itertools import permutations
from pathlib import Path
from threading import Barrier

from celltrace.store import as_of, connect, cycles, ingest, project, validate


def cycle(i=1, station="GLUE", **changes):
    return {
        "event_id": f"E-{i:06d}",
        "station": station,
        "ts": 100 * i,
        "kind": "cycle",
        "serial": "GL-0001",
        "work_order": "WO-1001",
        "duration_s": 51,
        "reading": 40 if station == "GLUE" else 1.2,
        **changes,
    }


ALARM = {
    "event_id": "E-000099",
    "station": "FIT",
    "kind": "alarm_on",
    "ts": 150,
    "code": "A101",
}


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(":memory:")
        self.addCleanup(self.db.close)

    def rows(self, sql):
        return [tuple(row) for row in self.db.execute(sql)]

    def test_invalid_json_values_are_isolated_without_rejecting_good_neighbors(self):
        bad = [
            (None, "event_id"),
            (cycle(event_id="E-０００００１"), "event_id"),
            (cycle(station="AUX"), "station"),
            (cycle(ts=True), "timestamp"),
            (cycle(ts=-1), "timestamp"),
            (cycle(ts=2**32), "timestamp"),
            (ALARM | {"code": "A1"}, "alarm"),
            (ALARM | {"serial": "GL-0001"}, "alarm"),
            (cycle(kind="stop"), "schema"),
            (cycle(good=True), "schema"),
            (cycle(serial="GL-1"), "identity"),
            (cycle(work_order=None), "identity"),
            (cycle(duration_s=True), "duration"),
            (cycle(duration_s=0), "duration"),
            (cycle(duration_s=3601), "duration"),
            (cycle(reading="40"), "reading"),
            (cycle(reading=True), "reading"),
            (cycle(reading=-0.01), "reading"),
            (cycle(reading=39.999), "reading"),
            (cycle(reading=10000.01), "reading"),
        ]
        batch = [ALARM, *(item for item, _ in bad), cycle()]
        stats = ingest(self.db, batch, source="mixed")
        self.assertEqual(stats, {"accepted": 2, "duplicate": 0, "rejected": len(bad)})
        self.assertCountEqual(
            [
                (json.loads(raw), reason)
                for raw, reason in self.rows("SELECT raw,reason FROM quarantine")
            ],
            bad,
        )
        self.assertEqual(
            self.rows("SELECT source,accepted,duplicate,rejected FROM batches"),
            [("mixed", 2, 0, len(bad))],
        )
        self.assertEqual(self.rows("SELECT status,attempts FROM products"), [("WAIT_FIT", 1)])

    def test_nonfinite_readings_leave_strict_json_in_quarantine(self):
        def reject_constant(token):
            self.fail(f"Non-JSON numeric constant {token} in quarantine")

        stats = ingest(
            self.db,
            [
                cycle(i, reading=value)
                for i, value in enumerate((float("nan"), float("inf"), -float("inf")), 1)
            ],
        )
        self.assertEqual(stats, {"accepted": 0, "duplicate": 0, "rejected": 3})
        rows = self.rows("SELECT raw,reason FROM quarantine")
        self.assertTrue(rows)
        for raw, reason in rows:
            self.assertEqual(reason, "reading")
            json.loads(raw, parse_constant=reject_constant)

    def test_transport_limits_are_distinct_from_process_limits(self):
        low = validate(cycle(ts=0, duration_s=1, reading=0))
        high = validate(cycle(ts=2**32 - 1, duration_s=3600, reading=10000))
        self.assertEqual((low["reading"], high["reading"]), (0, 10000))
        checks = [
            ("GLUE", 37.99, 0),
            ("GLUE", 38, 1),
            ("GLUE", 42, 1),
            ("GLUE", 42.01, 0),
            ("FIT", 0.0, 1),
            ("FIT", 1.5, 1),
            ("FIT", 1.51, 0),
        ]
        records = [
            cycle(i, station, reading=value) for i, (station, value, _) in enumerate(checks)
        ]
        self.assertEqual(ingest(self.db, records)["accepted"], len(checks))
        self.assertEqual(
            self.rows("SELECT station,reading,good FROM events ORDER BY ts"), checks
        )

    def test_replay_normalizes_key_order_integer_float_and_signed_zero(self):
        records = [cycle(), cycle(2, "FIT", reading=-0.0), ALARM]
        ingest(self.db, records)
        replay = [
            dict(reversed(list(cycle(reading=40.0).items()))),
            cycle(2, "FIT", reading=0),
            ALARM,
        ]
        self.assertEqual(
            ingest(self.db, replay), {"accepted": 0, "duplicate": 3, "rejected": 0}
        )
        self.assertEqual(self.rows("SELECT count(*) FROM events"), [(3,)])
        self.assertEqual(
            self.rows("SELECT status,attempts,revision FROM products"), [("PASS", 2, 1)]
        )
        self.assertEqual(self.rows("SELECT revision FROM outbox"), [(1,)])

    def test_conflicting_ids_and_work_orders_preserve_first_accepted_pair(self):
        conflict = cycle(serial="GL-0002")
        wrong_order = cycle(2, "FIT", work_order="WO-1002")
        stats = ingest(self.db, [cycle(), conflict, wrong_order, conflict, cycle(2, "FIT")])
        self.assertEqual(stats, {"accepted": 2, "duplicate": 0, "rejected": 3})
        self.assertCountEqual(
            self.rows("SELECT reason,occurrences FROM quarantine"),
            [("event_conflict", 2), ("order_conflict", 1)],
        )
        self.assertEqual(
            self.rows("SELECT serial,work_order FROM parts"), [("GL-0001", "WO-1001")]
        )
        self.assertEqual(self.rows("SELECT status,first_pass FROM products"), [("PASS", 1)])

    def test_rework_invalidates_earlier_pass_without_erasing_attempts(self):
        workflow = [
            (cycle(reading=36), "REWORK_GLUE"),
            (cycle(2), "WAIT_FIT"),
            (cycle(3, "FIT", reading=1.51), "REWORK_FIT"),
            (cycle(4, "FIT"), "PASS"),
            (cycle(5), "WAIT_FIT"),
            (cycle(6, "FIT"), "PASS"),
        ]
        for i, (record, expected) in enumerate(workflow, 1):
            ingest(self.db, [record])
            self.assertEqual(
                self.rows("SELECT status,attempts,first_pass,revision FROM genealogy"),
                [(expected, i, 0, i)],
            )
        self.assertEqual(
            [row["good"] for row in cycles(self.db, "GL-0001")], [0, 1, 0, 1, 1, 1]
        )
        self.assertEqual(
            [
                json.loads(row[0])["status"]
                for row in self.rows("SELECT payload FROM outbox ORDER BY revision")
            ],
            [status for _, status in workflow],
        )

    def test_late_arrival_repairs_gap_only_for_affected_serial(self):
        ingest(self.db, [cycle(2, "FIT"), cycle(3, serial="GL-0002"), ALARM])
        self.assertEqual(
            self.rows("SELECT status FROM products WHERE serial='GL-0001'"), [("GAP",)]
        )
        ingest(self.db, [cycle()])
        self.assertEqual(
            self.rows(
                "SELECT serial,status,first_pass,revision FROM products ORDER BY serial"
            ),
            [("GL-0001", "PASS", 1, 2), ("GL-0002", "WAIT_FIT", 0, 1)],
        )
        self.assertEqual(as_of(self.db, 100), [])
        self.assertEqual(as_of(self.db, 200)[0]["status"], "WAIT_FIT")
        self.assertEqual([p["status"] for p in as_of(self.db, 300)], ["PASS"])
        self.assertEqual([p["status"] for p in as_of(self.db, 301)], ["PASS", "WAIT_FIT"])

    def test_projection_agrees_for_all_24_arrival_orders_including_same_second_ties(self):
        records = [
            cycle(),
            cycle(2, "FIT", reading=2),
            cycle(3, "FIT", ts=200),
            cycle(4, reading=43),
        ]
        for order in permutations(records):
            with (
                self.subTest(order=[r["event_id"] for r in order]),
                closing(connect(":memory:")) as db,
            ):
                for record in order:
                    ingest(db, [record])
                self.assertEqual(as_of(db, 201)[0]["status"], "PASS")
                self.assertEqual(as_of(db, 201)[0]["first_pass"], 0)
                row = db.execute(
                    "SELECT status,attempts,first_pass,last_ts FROM products"
                ).fetchone()
                self.assertEqual(tuple(row), ("REWORK_GLUE", 4, 0, 400))

    def test_empty_projection_has_no_invented_serial(self):
        with self.assertRaises(ValueError):
            project(iter(()))

    def test_late_sql_failure_rolls_back_all_tables_and_allows_retry(self):
        ingest(self.db, [cycle()])
        self.db.execute("""CREATE TEMP TRIGGER fail_audit BEFORE INSERT ON batches
                           WHEN NEW.source='fail' BEGIN SELECT RAISE(ABORT, 'audit failed'); END""")
        records = [cycle(2, "FIT"), cycle(3, serial="GL-0002"), None]
        with self.assertRaisesRegex(sqlite3.IntegrityError, "audit failed"):
            ingest(self.db, records, source="fail")
        self.assertFalse(self.db.in_transaction)
        for table in ("parts", "events", "products", "outbox", "batches"):
            self.assertEqual(self.rows(f"SELECT count(*) FROM {table}"), [(1,)], table)
        self.assertEqual(self.rows("SELECT * FROM quarantine"), [])
        self.assertEqual(self.rows("SELECT status,revision FROM products"), [("WAIT_FIT", 1)])
        self.assertEqual(ingest(self.db, records)["accepted"], 2)
        self.assertEqual(
            self.rows("SELECT revision FROM products ORDER BY serial"), [(2,), (1,)]
        )

    def test_caller_transaction_is_neither_committed_nor_rolled_back(self):
        self.db.execute("INSERT INTO parts VALUES ('GL-0002','WO-1001')")
        with self.assertRaises(ValueError):
            ingest(self.db, [cycle()])
        self.assertTrue(self.db.in_transaction)
        self.assertEqual(self.rows("SELECT serial FROM parts"), [("GL-0002",)])
        self.db.rollback()
        self.assertEqual(self.rows("SELECT * FROM parts"), [])

    def test_sql_constraints_reject_inconsistent_links_and_mutation(self):
        ingest(self.db, [cycle(), cycle(2, serial="GL-0002", work_order="WO-1002")])
        ingest(self.db, [cycle(3, "FIT")])
        sql_cases = [
            """INSERT INTO events(event_id,station,ts,kind,serial,work_order,duration_s,reading,good,raw)
               VALUES('E-000004','FIT',400,'cycle','GL-0001','WO-1002',51,1,1,'{}')""",
            "UPDATE products SET revision=2 WHERE serial='GL-0002'",
            "DELETE FROM outbox WHERE serial='GL-0001' AND revision=2",
            "DELETE FROM parts WHERE serial='GL-0001'",
            "UPDATE events SET reading=0 WHERE event_id='E-000001'",
            "DELETE FROM events WHERE event_id='E-000001'",
            """INSERT OR REPLACE INTO events(event_id,station,ts,kind,code,raw)
               VALUES('E-000001','FIT',100,'alarm_off','A101','{}')""",
        ]
        for sql in sql_cases:
            with self.subTest(sql=sql), self.assertRaises(sqlite3.IntegrityError), self.db:
                self.db.execute(sql)
        self.assertEqual(self.rows("PRAGMA foreign_key_check"), [])


class ConcurrentStoreTests(unittest.TestCase):
    def test_cold_start_and_concurrent_writers_share_one_event_and_snapshot(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "events.db"
            start = Barrier(4, timeout=10)
            ready = Barrier(4, timeout=10)

            def worker(i):
                start.wait()
                with closing(connect(path)) as db:
                    ready.wait()
                    return ingest(db, [cycle(reading=39 + i % 2)], source=f"sender-{i}")

            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(worker, range(4)))
            totals = {key: sum(item[key] for item in results) for key in results[0]}
            self.assertEqual(totals, {"accepted": 1, "duplicate": 1, "rejected": 2})
            with closing(connect(path)) as db:
                for table, n in (
                    ("events", 1),
                    ("products", 1),
                    ("outbox", 1),
                    ("batches", 4),
                ):
                    self.assertEqual(
                        db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], n
                    )
                row = db.execute("SELECT reason,occurrences FROM quarantine").fetchone()
                self.assertEqual(tuple(row), ("event_conflict", 2))
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
