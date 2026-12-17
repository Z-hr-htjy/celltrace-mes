"""Synthetic morning shift. All durations, tolerances and IDs are fictional."""

import random
from datetime import datetime

from .delivery import deliver_local
from .edge import poll_simulated
from .store import ingest

START = int(datetime.fromisoformat("2026-12-01T08:00:00+08:00").timestamp())
SPAN = 7200
STOPS = {
    "GLUE": [
        (810, 1020, "A101"),
        (930, 1140, "A102"),
        (4050, 4230, "A101"),
        (7080, None, "A103"),
    ],
    "FIT": [(2190, 2400, "A201"), (5220, 5340, "A202")],
}


def _end(station, ready, duration):
    for begin, finish, _ in STOPS[station]:
        if ready < (finish or SPAN) and ready + duration >= begin:
            ready = finish or SPAN
    return ready + duration


def scenario():
    rng = random.Random(42)
    events = []
    for station, alarms in STOPS.items():
        for begin, finish, code in alarms:
            events.append(
                {"station": station, "ts": START + begin, "kind": "alarm_on", "code": code}
            )
            if finish is not None:
                events.append(
                    {
                        "station": station,
                        "ts": START + finish,
                        "kind": "alarm_off",
                        "code": code,
                    }
                )
    clock = {"GLUE": 0, "FIT": 0}

    def cycle(station, reading, ready=0):
        duration = rng.randint(44, 55) if station == "GLUE" else rng.randint(49, 60)
        clock[station] = _end(station, max(ready, clock[station]), duration)
        events.append(
            {
                "station": station,
                "ts": START + clock[station],
                "kind": "cycle",
                "serial": f"GL-{i:04d}",
                "work_order": f"WO-{1001 + (i - 1) // 36}",
                "duration_s": duration,
                "reading": reading,
            }
        )

    for i in range(1, 109):
        if i in (12, 42, 77, 107):
            cycle("GLUE", 36.80)
        if i == 107:
            continue
        cycle("GLUE", rng.randint(3850, 4160) / 100)
        if i == 108:
            continue
        ready = clock["GLUE"] + 5
        if i in (25, 61, 105):
            cycle("FIT", 1.82, ready)
        if i != 105:
            cycle("FIT", rng.randint(15, 135) / 100, ready)
    events.sort(key=lambda x: x["ts"])
    assert events[-1]["ts"] < START + SPAN
    for index, item in enumerate(events, 1):
        item["event_id"] = f"E-{index:06d}"

    # One absent upstream record and one upstream record arriving in batch two.
    def upstream(item, serial):
        return item.get("serial") == serial and item["station"] == "GLUE"

    normal = [e for e in events if not upstream(e, "GL-0106") and not upstream(e, "GL-0068")]
    late = [e for e in events if upstream(e, "GL-0068")]
    normal.extend([normal[3], normal[10], normal[33]])
    return normal, late


def load_demo(db, receiver):
    """Run the demo once. Reopening an existing demo never resets local changes."""
    if db.execute("SELECT 1 FROM batches LIMIT 1").fetchone():
        return
    normal, late = scenario()
    wire = poll_simulated(normal + late, disconnect_at=40)
    if wire != normal + late:
        raise RuntimeError("Modbus snapshot mismatch")
    ingest(db, wire[:-1], "Modbus TCP")
    ingest(db, wire[-1:], "late")
    first = next(e for e in normal if e["kind"] == "cycle")
    ingest(
        db,
        [
            dict(first, reading=32.2),
            dict(first, event_id="E-800001", work_order="WO-9999"),
            dict(first, event_id="E-800002", duration_s=-5),
            dict(first, event_id="E-800003", station="X"),
        ],
        "validation",
    )
    deliver_local(db, str(receiver), lose_ack=True)
    summary = deliver_local(db, str(receiver))
    if summary["pending"]:
        raise RuntimeError("MES delivery pending. Run the deliver command to retry.")
