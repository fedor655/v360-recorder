"""The connection on a bad line: a made-up camera loses, repeats and shuffles packets."""
import pathlib
import random
import socket
import struct
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
import ppcs  # noqa: E402

DID = "TEST-000001-ABCDE"


class BadLineCamera(threading.Thread):
    """Plays both the camera network and the camera on one local port."""

    def __init__(self, data):
        super().__init__(daemon=True)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(0.02)
        self.port = self.sock.getsockname()[1]
        chunks = [data[i:i + 1000] for i in range(0, len(data), 1000)]
        # Start just below the counter's limit, so that it wraps around in the middle.
        self.waiting = {i & 0xFFFF: ppcs._packet(ppcs.DATA, struct.pack(">BBH", 0xD1, 2, i & 0xFFFF) + c)
                        for i, c in enumerate(chunks)}
        self.got = {}
        self.stop = False

    def run(self):
        chance = random.Random(7)
        while not self.stop:
            try:
                data, source = self.sock.recvfrom(2048)
            except socket.timeout:
                data = None
            if data:
                kind, body = data[1], data[4:]
                if kind == ppcs.P2P_REQ:
                    self.sock.sendto(ppcs._packet(ppcs.P2P_REQ_ACK, bytes(4)), source)
                    self.sock.sendto(ppcs._packet(ppcs.PUNCH_TO, ppcs._address("127.0.0.1", self.port)), source)
                elif kind == ppcs.PUNCH:
                    self.sock.sendto(ppcs._packet(ppcs.READY, body), source)
                    self.peer = source
                elif kind == ppcs.DATA and chance.random() > 0.3:
                    self.got[struct.unpack(">H", body[2:4])[0]] = body[4:]
                    self.sock.sendto(ppcs._packet(ppcs.DATA_ACK, struct.pack(">BBHH", 0xD1, body[1], 1, *struct.unpack(">H", body[2:4]))), source)
                elif kind == ppcs.DATA_ACK:
                    for index in struct.unpack(f">{len(body[4:]) // 2}H", body[4:]):
                        self.waiting.pop(index, None)
            elif getattr(self, "peer", None) and self.waiting:
                burst = list(self.waiting.values())[:40]
                chance.shuffle(burst)
                for packet in burst:
                    if chance.random() > 0.25:
                        self.sock.sendto(packet, self.peer)


class BadLineTest(unittest.TestCase):
    def test_everything_arrives_in_order(self):
        data = random.Random(1).randbytes(400_000)
        camera = BadLineCamera(data)
        camera.start()
        with mock.patch.object(ppcs, "SERVER_PORT", camera.port), \
                mock.patch.object(ppcs, "decode_servers", lambda text: ["127.0.0.1"]):
            session = ppcs.Session(DID, "", connect_timeout=5)
        try:
            self.assertEqual(session.read(2, len(data), timeout=25), data)
            session.write(0, b"x" * 2500)
            deadline = time.monotonic() + 15
            while len(camera.got) < 3 and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(b"".join(camera.got[i] for i in range(3)), b"x" * 2500)
        finally:
            session.close()
            camera.stop = True

    def test_silence_is_reported(self):
        with mock.patch.object(ppcs, "decode_servers", lambda text: ["127.0.0.1"]), \
                mock.patch.object(ppcs, "SERVER_PORT", 9):
            with self.assertRaises(ppcs.PpcsError):
                ppcs.Session(DID, "", connect_timeout=1)


if __name__ == "__main__":
    unittest.main()
