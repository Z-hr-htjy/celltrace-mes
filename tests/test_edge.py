"""Wire fixtures intentionally do not use edge._frame or edge._encode."""

import socket
import unittest
from threading import Thread
from unittest.mock import Mock, patch

from celltrace import edge

CYCLE = {
    "event_id": "E-066051",
    "station": "GLUE",
    "kind": "cycle",
    "ts": 0x65432101,
    "serial": "GL-0033",
    "work_order": "WO-1001",
    "duration_s": 65,
    "reading": 39.96,
}
ALARM = {
    "event_id": "E-000002",
    "station": "FIT",
    "kind": "alarm_on",
    "ts": 1728000000,
    "code": "A101",
}
# Second row, offset 16. Header length = unit + function + byte count + 32 bytes.
REQUEST = bytes.fromhex("0001 0000 0006 01 03 0010 0010")
ROW = bytes.fromhex(
    "0001 0001 0001 0000 00000001 00010203 65432101 0021 03e9 00000041 00000f9c"
)
RESPONSE = bytes.fromhex("0001 0000 0023 01 03 20") + ROW


def _stream(data: bytes, chunk: int = 1024):
    """Return up to chunk bytes from the very same TCP byte stream per recv."""
    buf = bytearray(data)
    stream = Mock(spec=socket.socket)

    def recv(size):
        size = min(size, chunk)
        out = bytes(buf[:size])
        del buf[:size]
        return out

    stream.recv.side_effect = recv
    return stream


class RegisterTests(unittest.TestCase):
    def test_known_wire_bytes_in_both_directions(self):
        self.assertEqual(edge._encode(1, CYCLE), ROW)
        stream = _stream(RESPONSE, chunk=1)
        self.assertEqual(edge._read_one(stream, 1), CYCLE)
        stream.sendall.assert_called_once_with(REQUEST)

    def test_no_lossy_rounding_or_identifier_truncation(self):
        for update in (
            {"serial": "GL-00001"},
            {"work_order": "WO-01"},
            {"event_id": "E-1000000"},
            {"reading": -0.01},
            {"reading": 0.009},
            {"reading": float("nan")},
            {"reading": float("inf")},
            {"duration_s": 0},
            {"duration_s": True},
            {"ts": 1 << 32},
            {"station": "OTHER"},
            {"code": "A101"},
        ):
            with self.subTest(update=update), self.assertRaises(ValueError):
                edge._encode(0, CYCLE | update)

    def test_maximum_fields_and_leading_zeroes(self):
        event = CYCLE | {
            "event_id": "E-999999",
            "ts": 0xFFFFFFFF,
            "reading": 42949672.95,
            "work_order": "WO-0000",
            "serial": "GL-9999",
        }
        self.assertEqual(edge._decode(16, edge._encode(16, event)), event)

    def test_stale_row_or_bad_schema(self):
        for i, data in ((2, ROW), (1, b"\x00\x02" + ROW[2:]), (1, ROW[:-1])):
            with self.subTest(i=i, data=data), self.assertRaises(edge.ProtocolError):
                edge._decode(i, data)

    def test_first_slot_on_second_unit(self):
        data = bytes.fromhex("1000 0000 0023 02 03 20") + edge._encode(4096, CYCLE)
        stream = _stream(data)
        self.assertEqual(edge._read_one(stream, 4096), CYCLE)
        stream.sendall.assert_called_once_with(bytes.fromhex("1000 0000 0006 02 03 0000 0010"))


class FramingTests(unittest.TestCase):
    def test_coalesced_frames(self):
        stream = _stream(REQUEST + RESPONSE)
        self.assertEqual(edge._receive(stream), (1, 1, REQUEST[7:]))
        self.assertEqual(edge._receive(stream), (1, 1, RESPONSE[7:]))

    def test_bad_header_or_pdu_rejected(self):
        for pos, replacement in (
            (1, 4),  # transaction
            (3, 1),  # protocol
            (5, 255),  # length overflow
            (5, 1),  # no function
            (6, 2),  # unit
            (7, 4),  # function
            (8, 16),  # byte count
        ):
            bad = bytearray(RESPONSE)
            bad[pos] = replacement
            with self.subTest(position=pos), self.assertRaises(edge.ProtocolError):
                edge._read_one(_stream(bad), 1)

    def test_exception_response_is_not_retried(self):
        response = bytes.fromhex("0000 0000 0003 01 83 02")
        with patch.object(
            socket, "create_connection", return_value=_stream(response)
        ) as connect:
            with self.assertRaisesRegex(edge.ProtocolError, "exception 0x02"):
                edge._poll(1234, 1)
            connect.assert_called_once()

    def test_timeouts_stop_after_three_attempts(self):
        stream = Mock(spec=socket.socket)
        stream.recv.side_effect = TimeoutError
        with (
            patch.object(socket, "create_connection", return_value=stream) as connect,
            self.assertRaises(TimeoutError),
        ):
            edge._poll(1234, 1)
        self.assertEqual(connect.call_count, 3)
        self.assertEqual(stream.close.call_count, 3)


class LoopbackTests(unittest.TestCase):
    def test_disconnect_in_middle_of_frame_retries_same_row(self):
        rows = [ALARM, CYCLE, ALARM | {"kind": "alarm_off", "code": "A202"}, CYCLE]
        with patch.object(
            socket, "create_connection", wraps=socket.create_connection
        ) as connect:
            received = edge.poll_simulated(rows, disconnect_at=1)
        self.assertEqual(connect.call_count, 2)
        self.assertEqual(received, rows)
        self.assertIsNot(received[0], ALARM)

    def test_write_function_illegal_range_and_bad_count(self):
        with edge._Replay([ROW, ROW], None) as server:
            worker = Thread(target=server.handle_request)
            worker.start()
            try:
                with socket.create_connection(server.server_address, 2) as stream:
                    for pdu, expected in (
                        ("06 0010 0000", "86 01"),
                        ("03 0020 0010", "83 02"),
                        ("03 0001 0010", "83 02"),
                        ("03 0000 007e", "83 03"),
                        ("03 0000 0000", "83 03"),
                    ):
                        stream.sendall(REQUEST[:7] + bytes.fromhex(pdu))
                        self.assertEqual(
                            edge._receive(stream), (1, 1, bytes.fromhex(expected))
                        )
                    stream.sendall(REQUEST)
                    self.assertEqual(edge._receive(stream), (1, 1, RESPONSE[7:]))
            finally:
                worker.join(3)
            self.assertFalse(worker.is_alive())

    def test_empty_batch_and_bad_disconnect_index(self):
        self.assertEqual(edge.poll_simulated([]), [])
        for invalid in (-1, 1, False):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                edge.poll_simulated([CYCLE], disconnect_at=invalid)
