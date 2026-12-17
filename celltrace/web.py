"""Read-only workstation UI. Each response sees a single SQLite snapshot."""

import csv
import io
import sqlite3
from pathlib import Path

from flask import Flask, Response, abort, g, request

from .delivery import delivery_summary, history
from .demo import SPAN, START
from .metrics import summarize
from .store import LIMITS, as_of, cycles


def create_app(path, start=START):
    app = Flask(__name__)
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    app.config["TRUSTED_HOSTS"] = ["127.0.0.1", "localhost"]

    @app.before_request
    def begin():
        if request.path.startswith("/api/"):
            g.db = sqlite3.connect(uri, uri=True)
            g.db.row_factory = sqlite3.Row
            g.db.execute("BEGIN")

    @app.teardown_request
    def close(_):
        db = g.pop("db", None)
        if db is not None:
            db.close()

    @app.after_request
    def headers(reply):
        reply.headers["X-Content-Type-Options"] = "nosniff"
        reply.headers["Cache-Control"] = "no-store"
        reply.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'"
        )
        return reply

    @app.get("/")
    def home():
        return app.send_static_file("index.html")

    @app.get("/api/overview")
    def overview():
        try:
            seconds = int(request.args.get("seconds", SPAN))
        except ValueError:
            abort(400)
        if not 1 <= seconds <= SPAN:
            abort(400)
        end = start + seconds
        db = g.db
        states = [x for x in as_of(db, end) if x["last_ts"] >= start]
        points = [
            dict(r)
            for r in db.execute(
                """SELECT station,ts,serial,duration_s,reading,good
                            FROM events WHERE kind='cycle' AND ts>=? AND ts<? ORDER BY ts,event_id""",
                (start, end),
            )
        ]
        passed = [p for p in states if p["status"] == "PASS"]
        return {
            "start": start,
            "end": end,
            "span": SPAN,
            "stations": summarize(db, start, end),
            "parts": len(states),
            "passed": len(passed),
            "first_pass": sum(s["first_pass"] for s in passed),
            "points": points,
            "limits": LIMITS,
        }

    def products():
        return [
            dict(r)
            for r in g.db.execute("SELECT * FROM genealogy ORDER BY last_ts DESC,serial")
        ]

    @app.get("/api/products")
    def list_parts():
        return {"items": products()}

    @app.get("/api/products/<serial>")
    def trace(serial):
        db = g.db
        part = db.execute("SELECT * FROM genealogy WHERE serial=?", (serial,)).fetchone()
        if part is None:
            abort(404)
        return {
            "part": dict(part),
            "cycles": [dict(r) for r in cycles(db, serial)],
            "history": history(db, serial),
            "limits": LIMITS,
        }

    @app.get("/api/quality")
    def quality():
        db = g.db
        return {
            "delivery": delivery_summary(db),
            "batches": [dict(r) for r in db.execute("SELECT * FROM batches ORDER BY id")],
            "rejects": [
                dict(r) for r in db.execute("SELECT * FROM quarantine ORDER BY reason,raw")
            ],
        }

    @app.get("/api/products.csv")
    def export():
        output = io.StringIO()
        writer = csv.DictWriter(
            output,
            fieldnames=(
                "serial",
                "work_order",
                "status",
                "attempts",
                "first_pass",
                "last_ts",
                "revision",
            ),
        )
        writer.writeheader()
        writer.writerows(products())
        return Response(
            "\ufeff" + output.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=celltrace-products.csv"},
        )

    return app
