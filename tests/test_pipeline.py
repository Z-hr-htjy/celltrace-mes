"""End-to-end acceptance checks using real loopback traffic and temporary databases."""

import csv
import io
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from celltrace.demo import SPAN, START, scenario
from celltrace.web import create_app

ROOT = Path(__file__).resolve().parents[1]


def cli(folder, *args):
    """Start a fresh process for every command, including delivery retries."""
    subprocess.run(
        [sys.executable, "-m", "celltrace", "--data", folder, *args],
        cwd=ROOT,
        timeout=60,
        check=True,
    )


@pytest.fixture(scope="module")
def demo(tmp_path_factory):
    folder = tmp_path_factory.mktemp("shift")
    cli(folder, "demo", "--no-serve")
    return folder


@pytest.fixture
def client(demo):
    return create_app(demo / "line.db").test_client()


def check_receiver(folder, expected_versions):
    """Reconcile every version and independently compare latest MES status with the line."""
    with (
        closing(sqlite3.connect(folder / "line.db")) as line,
        closing(sqlite3.connect(folder / "mes.db")) as mes,
    ):
        versions = line.execute(
            "SELECT serial,revision,payload FROM outbox ORDER BY serial,revision"
        ).fetchall()
        assert len(versions) == expected_versions
        assert (
            mes.execute(
                "SELECT serial,revision,payload FROM mes_receipts ORDER BY serial,revision"
            ).fetchall()
            == versions
        )
        line.row_factory = sqlite3.Row
        results = {
            sn: dict(serial=sn, revision=rev, **json.loads(body))
            for sn, rev, body in mes.execute("SELECT serial,revision,payload FROM mes_latest")
        }
        assert results == {
            row["serial"]: dict(row) for row in line.execute("SELECT * FROM genealogy")
        }
        assert len(results) == 108


def test_modbus_and_mes_preserve_all_distinct_records(demo, client):
    normal, late = scenario()
    with closing(sqlite3.connect(demo / "line.db")) as db:
        events = {
            key: json.loads(body)
            for key, body in db.execute("SELECT event_id,raw FROM events")
        }
    assert events == {event["event_id"]: event for event in normal + late}
    assert len(events) == 229
    quality = client.get("/api/quality").json
    assert [
        (b["source"], b["accepted"], b["duplicate"], b["rejected"]) for b in quality["batches"]
    ] == [("Modbus TCP", 228, 3, 0), ("late", 1, 0, 0), ("validation", 0, 0, 4)]
    assert {r["reason"]: r["occurrences"] for r in quality["rejects"]} == {
        "station": 1,
        "duration": 1,
        "event_conflict": 1,
        "order_conflict": 1,
    }
    assert quality["delivery"] == {"sent": 109, "pending": 0, "retried": 1}
    check_receiver(demo, 109)


def test_shift_distinguishes_station_attempts_from_finished_parts(client):
    shift = client.get("/api/overview").json
    assert (shift["start"], shift["end"]) == (START, START + SPAN)
    assert (shift["parts"], shift["passed"], shift["first_pass"]) == (108, 104, 99)
    assert len(shift["points"]) == 218
    glue, fit = shift["stations"]
    # The first two glue alarms overlap for 90 s. The last remains open for 120 s.
    assert sum(a["end"] - a["start"] for a in glue["alarms"]) == 720
    assert glue["alarms"][-1]["open"] is True
    assert (glue["total"], glue["good"], glue["downtime_s"]) == (110, 106, 630)
    assert (fit["total"], fit["good"], fit["downtime_s"]) == (108, 105, 330)
    assert glue["oee"] == pytest.approx(106 * 42 / 7200)
    assert fit["oee"] == pytest.approx(105 * 48 / 7200)


def test_replay_excludes_right_boundary_and_future_completion(client):
    def overview(seconds):
        return client.get("/api/overview", query_string={"seconds": seconds}).json

    first, finish = client.get("/api/products/GL-0001").json["cycles"]
    empty = overview(first["ts"] - START)
    assert empty["parts"] == 0 and empty["points"] == []
    assert all(station["oee"] is None for station in empty["stations"])
    prior = overview(finish["ts"] - START)
    assert prior["passed"] == prior["first_pass"] == 0
    assert all(point["ts"] < prior["end"] for point in prior["points"])
    after = overview(finish["ts"] - START + 1)
    assert after["passed"] == after["first_pass"] == 1
    assert overview(810)["stations"][0]["alarms"] == []
    alarms = overview(1000)["stations"][0]
    assert alarms["downtime_s"] == 190
    assert len(alarms["alarms"]) == 2
    assert all(a["open"] and a["end"] == START + 1000 for a in alarms["alarms"])
    assert overview(SPAN) == client.get("/api/overview").json


def test_read_only_api_rejects_invalid_windows_unsafe_methods_and_foreign_host(client):
    for value in ("", "0", "-1", "1.5", "bad", str(SPAN + 1)):
        assert client.get("/api/overview", query_string={"seconds": value}).status_code == 400
    assert client.get("/api/overview?seconds=1").status_code == 200
    assert client.get("/api/products/GL-9999").status_code == 404
    assert client.get("/api/products", base_url="http://example.test").status_code == 400
    assert client.post("/api/products").status_code == 405
    assert client.delete("/api/products/GL-0001").status_code == 405
    response = client.get("/api/products/GL-0001")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize(
    "serial,attempts",
    [
        ("GL-0012", [("GLUE", 0), ("GLUE", 1), ("FIT", 1)]),
        ("GL-0025", [("GLUE", 1), ("FIT", 0), ("FIT", 1)]),
    ],
)
def test_rework_retains_failed_attempts_and_excludes_first_pass(client, serial, attempts):
    trace = client.get(f"/api/products/{serial}").json
    assert [(r["station"], r["good"]) for r in trace["cycles"]] == attempts
    part = trace["part"]
    assert (part["status"], part["attempts"], part["first_pass"]) == ("PASS", 3, 0)


def test_late_arrival_changes_receipt_history_but_preserves_process_order(client):
    trace = client.get("/api/products/GL-0068").json
    assert [(h["revision"], h["status"], h["sent"]) for h in trace["history"]] == [
        (1, "GAP", True),
        (2, "PASS", True),
    ]
    assert [c["station"] for c in trace["cycles"]] == ["GLUE", "FIT"]
    assert trace["cycles"][0]["ts"] < trace["cycles"][1]["ts"]
    assert trace["part"]["first_pass"] == 1


def test_csv_matches_the_api_for_all_current_parts(client):
    response = client.get("/api/products.csv")
    assert response.mimetype == "text/csv"
    assert "attachment" in response.headers["Content-Disposition"]
    assert response.data.startswith(b"\xef\xbb\xbf")
    exported = list(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))))
    parts = client.get("/api/products").json["items"]
    assert len(exported) == len({p["serial"] for p in parts}) == 108
    assert exported == [{key: str(value) for key, value in part.items()} for part in parts]


def test_jsonl_backfill_twice_then_restart_after_lost_ack(tmp_path):
    cli(tmp_path, "demo", "--no-serve")
    client = create_app(tmp_path / "line.db").test_client()
    url = "/api/products/GL-0106"
    assert client.get(url).json["part"]["status"] == "GAP"
    for _ in range(2):
        cli(tmp_path, "ingest", ROOT / "examples" / "backfill.jsonl")
    repair = client.get(url).json
    assert [(h["status"], h["sent"]) for h in repair["history"]] == [
        ("GAP", True),
        ("PASS", False),
    ]
    assert len(repair["cycles"]) == 2 and repair["cycles"][0]["event_id"] == "E-900106"
    batches = client.get("/api/quality").json["batches"][-2:]
    assert [(b["accepted"], b["duplicate"], b["rejected"]) for b in batches] == [
        (1, 0, 0),
        (0, 1, 0),
    ]
    shift = client.get("/api/overview").json
    assert (shift["parts"], shift["passed"], shift["first_pass"]) == (108, 105, 100)
    cli(tmp_path, "deliver", "--lose-ack")
    assert client.get("/api/quality").json["delivery"] == {
        "sent": 109,
        "pending": 1,
        "retried": 1,
    }
    check_receiver(tmp_path, 110)  # MES has committed the version despite the lost response.
    cli(tmp_path, "demo", "--no-serve")
    assert client.get(url).json["history"][-1]["sent"] is False
    cli(tmp_path, "deliver")
    assert client.get("/api/quality").json["delivery"] == {
        "sent": 110,
        "pending": 0,
        "retried": 2,
    }
    assert client.get(url).json["history"][-1] == {
        "revision": 2,
        "status": "PASS",
        "attempts": 2,
        "sent": True,
    }
    assert client.get("/api/overview").json == shift
    check_receiver(tmp_path, 110)
