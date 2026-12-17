"""Transactional outbox and a loopback-only, revision-aware MES simulator."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread


def init_delivery(conn: sqlite3.Connection) -> None:
    # Avoid executescript, which can commit the caller's transaction.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS outbox (
               id INTEGER PRIMARY KEY,
               serial TEXT NOT NULL,
               revision INTEGER NOT NULL CHECK (revision > 0),
               payload TEXT NOT NULL,
               attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
               sent INTEGER NOT NULL DEFAULT 0 CHECK (sent IN (0, 1)),
               UNIQUE (serial, revision)
           )"""
    )
    conn.execute("CREATE INDEX IF NOT EXISTS outbox_pending ON outbox(id) WHERE sent=0")


def _canonical(payload: dict) -> str:
    if not isinstance(payload, dict) or "status" not in payload:
        raise ValueError("Expected a snapshot with status")
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)


def enqueue(conn: sqlite3.Connection, serial: str, payload: dict) -> int:
    """Return the current revision. The caller commits this with the business rows."""
    if not isinstance(serial, str) or not serial.strip():
        raise ValueError("Expected a serial number")
    body = _canonical(payload)
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    latest = conn.execute(
        """SELECT revision, payload FROM outbox
           WHERE serial=? ORDER BY revision DESC LIMIT 1""",
        (serial,),
    ).fetchone()
    if latest and latest[1] == body:
        return latest[0]
    revision = latest[0] + 1 if latest else 1
    conn.execute(
        "INSERT INTO outbox(serial,revision,payload) VALUES (?,?,?)",
        (serial, revision, body),
    )
    return revision


def delivery_summary(conn: sqlite3.Connection) -> dict:
    total, sent, retried = conn.execute(
        """SELECT count(*), coalesce(sum(sent),0), coalesce(sum(attempts>1),0)
           FROM outbox"""
    ).fetchone()
    return {"pending": total - sent, "sent": sent, "retried": retried}


def history(conn: sqlite3.Connection, serial: str) -> list[dict]:
    rows = conn.execute(
        "SELECT revision,payload,attempts,sent FROM outbox WHERE serial=? ORDER BY revision",
        (serial,),
    )
    return [
        {
            "revision": revision,
            "status": json.loads(body)["status"],
            "attempts": attempts,
            "sent": bool(sent),
        }
        for revision, body, attempts, sent in rows
    ]


def _init_mes(db: sqlite3.Connection) -> None:
    db.execute(
        """CREATE TABLE IF NOT EXISTS mes_receipts (
               serial TEXT NOT NULL, revision INTEGER NOT NULL, payload TEXT NOT NULL,
               PRIMARY KEY (serial, revision)
           )"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS mes_latest (
               serial TEXT PRIMARY KEY, revision INTEGER NOT NULL, payload TEXT NOT NULL
           )"""
    )


def _receive(db: sqlite3.Connection, serial: str, revision: int, body: str) -> bool:
    """Record every unique receipt. Reject conflicting reuse of a revision."""
    with db:
        added = db.execute(
            """INSERT INTO mes_receipts VALUES (?,?,?)
               ON CONFLICT(serial,revision) DO NOTHING""",
            (serial, revision, body),
        )
        if not added.rowcount:
            existing = db.execute(
                "SELECT payload FROM mes_receipts WHERE serial=? AND revision=?",
                (serial, revision),
            ).fetchone()
            return existing[0] == body
        db.execute(
            """INSERT INTO mes_latest VALUES (?,?,?)
               ON CONFLICT(serial) DO UPDATE
               SET revision=excluded.revision, payload=excluded.payload
               WHERE excluded.revision > mes_latest.revision""",
            (serial, revision, body),
        )
    return True


def _handler(db: sqlite3.Connection, lose_ack: bool):
    class Receiver(BaseHTTPRequestHandler):
        timeout = 3

        def log_message(self, fmt, *args):
            pass

        def do_POST(self):
            nonlocal lose_ack
            if self.path != "/results":
                return self.send_error(404)
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 1_048_576:
                    return self.send_error(413)
                message = json.loads(self.rfile.read(size))
                serial, revision = message["serial"], message["revision"]
                if not isinstance(serial, str) or not serial.strip():
                    raise ValueError
                if type(revision) is not int or not 0 < revision < 2**63:
                    raise ValueError
                body = _canonical(message["payload"])
            except (ValueError, KeyError, TypeError):
                return self.send_error(400)
            if not _receive(db, serial, revision, body):
                return self.send_error(409)
            if lose_ack:
                lose_ack = False
                # Already committed. Drop the HTTP response.
                self.close_connection = True
                return
            self.send_response(204)
            self.end_headers()

    return Receiver


def _post(port: int, serial: str, revision: int, body: str) -> bool:
    data = json.dumps({"serial": serial, "revision": revision, "payload": json.loads(body)})
    try:
        with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as client:
            client.request("POST", "/results", data, {"Content-Type": "application/json"})
            with client.getresponse() as response:
                return response.status == 204
    except (OSError, HTTPException):
        return False


def deliver_local(
    conn: sqlite3.Connection, receiver_path: str, *, lose_ack: bool = False
) -> dict:
    """Try each pending message once. Only dispatch after committing business writes."""
    if conn.in_transaction:
        raise ValueError("Commit the producer transaction before delivery")
    pending = conn.execute(
        "SELECT id,serial,revision,payload FROM outbox WHERE sent=0 ORDER BY id"
    ).fetchall()
    # A single HTTP server thread owns the receiver connection until shutdown.
    with closing(sqlite3.connect(receiver_path, check_same_thread=False)) as db:
        _init_mes(db)
        if not pending:
            return delivery_summary(conn)
        with HTTPServer(("127.0.0.1", 0), _handler(db, lose_ack)) as server:
            thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
            thread.start()
            try:
                for key, serial, revision, body in pending:
                    with conn:
                        changed = conn.execute(
                            "UPDATE outbox SET attempts=attempts+1 WHERE id=? AND sent=0",
                            (key,),
                        )
                    if changed.rowcount and _post(server.server_port, serial, revision, body):
                        with conn:
                            conn.execute("UPDATE outbox SET sent=1 WHERE id=?", (key,))
            finally:
                server.shutdown()
                thread.join()
    return delivery_summary(conn)
