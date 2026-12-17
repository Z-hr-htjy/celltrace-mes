"""Read-only Modbus TCP replay on loopback. Register layout: docs/modbus.md."""

from __future__ import annotations

import re
import socket
import socketserver
import time
from decimal import Decimal
from struct import Struct
from threading import Thread

_HEADER = Struct(">HHHB")  # transaction, protocol, length (unit + PDU), unit
_READ = Struct(">BHH")  # FC03, register address, register count
_ROW = Struct(">HHHHIIIHHII")  # fixed-width, 32-byte snapshot
_REGISTERS = _ROW.size // 2
_PER_UNIT = 65536 // _REGISTERS
_STATIONS = {"GLUE": 1, "FIT": 2}
_KINDS = {"cycle": 1, "alarm_on": 2, "alarm_off": 3}
_STATION_NAMES = {v: k for k, v in _STATIONS.items()}
_KIND_NAMES = {v: k for k, v in _KINDS.items()}
_COMMON = {"event_id", "station", "ts", "kind"}
_TIMEOUT = 2.0


class ProtocolError(ValueError):
    """A response cannot be trusted. A transport retry would mask the fault."""


def _number(value: str, prefix: str, width: int) -> int:
    if not isinstance(value, str) or not re.fullmatch(prefix + "[0-9]" * width, value):
        raise ValueError(f"expected {prefix} followed by {width} digits")
    return int(value[len(prefix) :])


def _uint32(value: int, *, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value <= 0xFFFFFFFF:
        raise ValueError("value outside allowed uint32 range")
    return value


def _encode(index: int, event: dict) -> bytes:
    if not _COMMON <= event.keys():
        raise ValueError("missing common fields")
    kind = _KINDS.get(event["kind"])
    station = _STATIONS.get(event["station"])
    if not kind or not station:
        raise ValueError("invalid event kind or station")
    serial = order = duration = scaled = code = 0
    if kind == 1:
        if event.keys() != _COMMON | {"serial", "work_order", "duration_s", "reading"}:
            raise ValueError("invalid cycle fields")
        serial = _number(event["serial"], "GL-", 4)
        order = _number(event["work_order"], "WO-", 4)
        duration = _uint32(event["duration_s"], minimum=1)
        value = event["reading"]
        if type(value) not in (float, int) or not 0 <= value <= 42949672.95:
            raise ValueError("reading outside scaled uint32 range")
        hundredths = Decimal(str(value)) * 100
        if hundredths != int(hundredths):
            raise ValueError("reading must be representable in hundredths")
        scaled = int(hundredths)
    else:
        if event.keys() != _COMMON | {"code"}:
            raise ValueError("invalid alarm fields")
        code = _number(event["code"], "A", 3)
    return _ROW.pack(
        1,
        station,
        kind,
        code,
        index,
        _number(event["event_id"], "E-", 6),
        _uint32(event["ts"]),
        serial,
        order,
        duration,
        scaled,
    )


def _decode(index: int, data: bytes) -> dict:
    if len(data) != _ROW.size:
        raise ProtocolError("wrong snapshot size")
    version, station, kind, code, seq, eid, ts, serial, order, duration, scaled = _ROW.unpack(
        data
    )
    if version != 1 or seq != index:
        raise ProtocolError("unsupported schema or stale snapshot")
    if station not in _STATION_NAMES or kind not in _KIND_NAMES or eid > 999999:
        raise ProtocolError("invalid common fields")
    event = {
        "event_id": f"E-{eid:06d}",
        "ts": ts,
        "station": _STATION_NAMES[station],
        "kind": _KIND_NAMES[kind],
    }
    if kind == 1:
        if code or not duration or serial > 9999 or order > 9999:
            raise ProtocolError("invalid cycle snapshot")
        event.update(
            serial=f"GL-{serial:04d}",
            work_order=f"WO-{order:04d}",
            duration_s=duration,
            reading=scaled / 100,
        )
    else:
        if code > 999 or any((serial, order, duration, scaled)):
            raise ProtocolError("invalid alarm snapshot")
        event["code"] = f"A{code:03d}"
    return event


def _frame(transaction: int, unit: int, pdu: bytes) -> bytes:
    return _HEADER.pack(transaction, 0, len(pdu) + 1, unit) + pdu


def _exact(stream: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = stream.recv(size - len(data))
        if not chunk:
            raise ConnectionError("EOF in Modbus stream")
        data.extend(chunk)
    return bytes(data)


def _receive(stream: socket.socket) -> tuple[int, int, bytes]:
    tx, protocol, length, unit = _HEADER.unpack(_exact(stream, _HEADER.size))
    if protocol != 0 or not 2 <= length <= 254:
        raise ProtocolError("invalid MBAP protocol or length")
    return tx, unit, _exact(stream, length - 1)


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(_TIMEOUT)
        try:
            while True:
                tx, unit, request = _receive(self.request)
                reply, interrupt = self.server.respond(unit, request)
                frame = _frame(tx, unit, reply)
                if interrupt:
                    # Close after the header and just three bytes of the PDU.
                    self.request.sendall(frame[:10])
                    return
                self.request.sendall(frame)
        except (OSError, ProtocolError):
            # Close only this connection. The replay address remains stable.
            return


class _Replay(socketserver.TCPServer):
    def __init__(self, rows: list[bytes], disconnect_at: int | None):
        self.rows = rows
        self.disconnect_at = disconnect_at
        super().__init__(("127.0.0.1", 0), _Handler)

    def respond(self, unit: int, pdu: bytes) -> tuple[bytes, bool]:
        if pdu[0] != 3:
            return bytes((pdu[0] | 0x80, 1)), False
        if len(pdu) != _READ.size:
            return b"\x83\x03", False
        _, start, count = _READ.unpack(pdu)
        if not 1 <= count <= 125:
            return b"\x83\x03", False
        offset, sub = divmod(start, _REGISTERS)
        index = (unit - 1) * _PER_UNIT + offset
        if sub or count != _REGISTERS or not 0 <= index < len(self.rows):
            return b"\x83\x02", False
        reply = bytes((3, _ROW.size)) + self.rows[index]
        if self.disconnect_at == index:
            self.disconnect_at = None
            return reply, True
        return reply, False


def _read_one(stream: socket.socket, index: int) -> dict:
    page, offset = divmod(index, _PER_UNIT)
    tx, unit = index % 65536, page + 1
    request = _READ.pack(3, offset * _REGISTERS, _REGISTERS)
    stream.sendall(_frame(tx, unit, request))
    response_tx, response_unit, pdu = _receive(stream)
    if (response_tx, response_unit) != (tx, unit):
        raise ProtocolError("transaction or unit mismatch")
    if pdu[0] == 0x83 and len(pdu) == 2:
        raise ProtocolError(f"FC03 exception 0x{pdu[1]:02x}")
    if pdu[:2] != bytes((3, _ROW.size)):
        raise ProtocolError("unexpected FC03 function or byte count")
    return _decode(index, pdu[2:])


def _poll(port: int, count: int) -> list[dict]:
    events = []
    stream = None
    try:
        for index in range(count):
            for attempt in range(3):
                try:
                    if stream is None:
                        stream = socket.create_connection(("127.0.0.1", port), _TIMEOUT)
                    events.append(_read_one(stream, index))
                    break
                except OSError:
                    if stream is not None:
                        stream.close()
                        stream = None
                    if attempt == 2:
                        raise
                    time.sleep(0.01 * (2**attempt))
        return events
    finally:
        if stream is not None:
            stream.close()


def poll_simulated(events: list[dict], *, disconnect_at: int | None = None) -> list[dict]:
    """Round-trip a batch over local TCP. Optionally interrupt a zero-based row once."""
    if len(events) > 247 * _PER_UNIT:
        raise ValueError("batch exceeds available Modbus units")
    if disconnect_at is not None and (
        type(disconnect_at) is not int or not 0 <= disconnect_at < len(events)
    ):
        raise ValueError("disconnect_at must reference a row in this batch")
    if not events:
        return []
    rows = [_encode(i, event) for i, event in enumerate(events)]
    with _Replay(rows, disconnect_at) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        try:
            return _poll(server.server_address[1], len(rows))
        finally:
            server.shutdown()
            worker.join()
