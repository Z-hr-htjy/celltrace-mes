"""Exercise the actual loopback exchange and inspect both durable databases."""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from celltrace.delivery import (
    deliver_local,
    delivery_summary,
    enqueue,
    history,
    init_delivery,
)


def snapshot(status, attempts=1):
    return {
        "work_order": "WO-1001",
        "status": status,
        "attempts": attempts,
        "last_ts": 100 + attempts,
    }


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.sender = Path(temp.name) / "sender.db"
        self.receiver = str(Path(temp.name) / "mes.db")
        self.db = sqlite3.connect(self.sender)
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        init_delivery(self.db)

    def test_rollback_removes_the_business_write_and_message_together(self):
        self.db.execute("CREATE TABLE parts(serial TEXT PRIMARY KEY)")
        self.db.execute("INSERT INTO parts VALUES ('GL-0001')")
        init_delivery(self.db)
        enqueue(self.db, "GL-0001", snapshot("HOLD"))
        with self.assertRaises(ValueError):
            deliver_local(self.db, self.receiver)
        self.db.rollback()
        self.assertEqual(self.db.execute("SELECT * FROM parts").fetchall(), [])
        self.assertEqual(history(self.db, "GL-0001"), [])
        self.assertFalse(Path(self.receiver).exists())

    def test_snapshot_revision_is_per_serial_and_compares_only_with_last(self):
        first = snapshot("HOLD")
        same_keys_reversed = dict(reversed(list(first.items())))
        with self.db:
            self.assertEqual(enqueue(self.db, "GL-0001", first), 1)
            self.assertEqual(enqueue(self.db, "GL-0001", same_keys_reversed), 1)
            self.assertEqual(enqueue(self.db, "GL-0001", snapshot("PASS", 2)), 2)
            self.assertEqual(enqueue(self.db, "GL-0001", first), 3)
            self.assertEqual(enqueue(self.db, "GL-0002", first), 1)
        self.assertEqual(delivery_summary(self.db), {"pending": 4, "sent": 0, "retried": 0})
        self.assertEqual(history(self.db, "GL-0001")[-1]["attempts"], 0)

    def test_reject_invalid_snapshot_before_persisting_it(self):
        for serial, payload in [
            ("", snapshot("OK")),
            ("x", {}),
            ("x", snapshot(float("nan"))),
        ]:
            with self.subTest(serial=serial, payload=payload), self.assertRaises(ValueError):
                enqueue(self.db, serial, payload)
        self.assertEqual(delivery_summary(self.db)["pending"], 0)

    def test_ack_loss_retry_after_restart_is_idempotent(self):
        with self.db:
            enqueue(self.db, "GL-0001", snapshot("待返工"))
            enqueue(self.db, "GL-0001", snapshot("合格", 3))
            enqueue(self.db, "GL-0002", snapshot("合格"))
        first = deliver_local(self.db, self.receiver, lose_ack=True)
        self.assertEqual(first, {"pending": 1, "sent": 2, "retried": 0})
        self.assertEqual(history(self.db, "GL-0001")[0]["attempts"], 1)
        with closing(sqlite3.connect(self.receiver)) as mes:
            self.assertEqual(mes.execute("SELECT count(*) FROM mes_receipts").fetchone()[0], 3)
        self.db.close()
        with closing(sqlite3.connect(self.sender)) as fresh:
            expected = {"pending": 0, "sent": 3, "retried": 1}
            self.assertEqual(deliver_local(fresh, self.receiver), expected)
            self.assertEqual(deliver_local(fresh, self.receiver), expected)
            self.assertEqual(
                history(fresh, "GL-0001"),
                [
                    {"revision": 1, "status": "待返工", "attempts": 2, "sent": True},
                    {"revision": 2, "status": "合格", "attempts": 1, "sent": True},
                ],
            )
        with closing(sqlite3.connect(self.receiver)) as mes:
            self.assertEqual(mes.execute("SELECT count(*) FROM mes_receipts").fetchone()[0], 3)
            self.assertEqual(mes.execute("SELECT count(*) FROM mes_latest").fetchone()[0], 2)
            rev, body = mes.execute(
                "SELECT revision,payload FROM mes_latest WHERE serial='GL-0001'"
            ).fetchone()
            self.assertEqual((rev, json.loads(body)), (2, snapshot("合格", 3)))

    def test_unseen_older_revision_cannot_overwrite_newer_result(self):
        with self.db:
            enqueue(self.db, "GL-0001", snapshot("HOLD"))
            enqueue(self.db, "GL-0001", snapshot("PASS", 2))
            # Inject a delayed first version to exercise the projection's SQL guard.
            self.db.execute("UPDATE outbox SET sent=1 WHERE revision=1")
        deliver_local(self.db, self.receiver)
        with self.db:
            self.db.execute("UPDATE outbox SET sent=0 WHERE revision=1")
        self.assertEqual(deliver_local(self.db, self.receiver)["sent"], 2)
        with closing(sqlite3.connect(self.receiver)) as mes:
            self.assertEqual(mes.execute("SELECT count(*) FROM mes_receipts").fetchone()[0], 2)
            self.assertEqual(mes.execute("SELECT revision FROM mes_latest").fetchone()[0], 2)

    def test_conflicting_reuse_of_message_key_is_never_acknowledged(self):
        with self.db:
            enqueue(self.db, "GL-0001", snapshot("HOLD"))
        deliver_local(self.db, self.receiver)
        # A second producer reuses a version with a different body.
        with closing(sqlite3.connect(":memory:")) as second:
            init_delivery(second)
            with second:
                enqueue(second, "GL-0001", snapshot("PASS"))
            for _ in range(3):
                result = deliver_local(second, self.receiver)
            self.assertEqual(result, {"pending": 1, "sent": 0, "retried": 1})
            self.assertEqual(history(second, "GL-0001")[0]["attempts"], 3)
        with closing(sqlite3.connect(self.receiver)) as mes:
            body = mes.execute("SELECT payload FROM mes_latest").fetchone()[0]
            self.assertEqual(json.loads(body), snapshot("HOLD"))
