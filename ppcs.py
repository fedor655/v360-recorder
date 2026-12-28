"""Minimal PPCS (CS2 peer-to-peer) client: reach a camera behind NAT and exchange
reliable byte streams with it, without the vendor's app or library.
"""
import socket
import struct
import threading
import time

SERVER_PORT = 32100
HELLO, HELLO_ACK = 0x00, 0x01
P2P_REQ, P2P_REQ_ACK = 0x20, 0x21
PUNCH_TO, PUNCH, READY = 0x40, 0x41, 0x42
DATA, DATA_ACK = 0xD0, 0xD1
ALIVE, ALIVE_ACK, CLOSE = 0xE0, 0xE1, 0xF0
MAX_PAYLOAD = 1024
MAX_UNREAD = 16 << 20  # bytes in one channel that nobody reads

_KEY = bytes.fromhex(
    "4959433DB5BF6DA347534F6165E371E9677F02030BADB3892B2F35C16B8B959711E5A70DEFF10507"
    "83FB9D3BC5C713171D1F2529D3DF"
)


class PpcsError(Exception):
    pass


def decode_servers(text):
    """Decode the vendor's letters-only server list into host names."""
    out = bytearray()
    for i in range(len(text) // 2):
        value = 0x39 ^ _KEY[i % len(_KEY)]
        for byte in out:
            value ^= byte
        pair = (ord(text[2 * i]) - 65) << 4 | (ord(text[2 * i + 1]) - 65)
        out.append((pair ^ value) & 0xFF)
    return [host for host in out.decode("ascii").strip("\0,").split(",") if host]


def _packet(kind, body=b""):
    return struct.pack(">BBH", 0xF1, kind, len(body)) + body


def _address(ip, port):
    return struct.pack("<HH", 2, port) + socket.inet_aton(ip)[::-1] + bytes(8)


def _parse_address(body):
    return socket.inet_ntoa(body[4:8][::-1]), struct.unpack("<H", body[2:4])[0]


def _did_bytes(did):
    prefix, serial, check = did.split("-")
    return prefix.encode().ljust(8, b"\0") + struct.pack(">I", int(serial)) + check.encode().ljust(8, b"\0")


class _Channel:
    def __init__(self):
        self.stream = bytearray()  # in-order bytes waiting for read()
        self.early = {}  # packets that arrived ahead of a missing one
        self.next_in = 0
        self.next_out = 0
        self.unacked = {}  # index -> [packet, last sent]


class Session:
    """One connection to a camera. Channels are independent byte streams."""

    def __init__(self, did, servers, connect_timeout=20):
        self.did = _did_bytes(did)
        self.error = None
        self.received = 0
        self._channels = {}
        self._lock = threading.Condition()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
        self._sock.bind(("", 0))
        try:
            self.peer = self._punch(decode_servers(servers), connect_timeout)
        except BaseException:
            self._sock.close()
            raise
        self._heard = time.monotonic()
        self._thread = threading.Thread(target=self._run, name="ppcs", daemon=True)
        self._thread.start()

    def _punch(self, hosts, timeout):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect((hosts[0], SERVER_PORT))
            local = _address(probe.getsockname()[0], self._sock.getsockname()[1])
        candidates, online = set(), None
        deadline, next_try = time.monotonic() + timeout, 0
        self._sock.settimeout(0.2)
        while time.monotonic() < deadline:
            if time.monotonic() >= next_try:
                next_try = time.monotonic() + 0.7
                for host in hosts:
                    self._sock.sendto(_packet(HELLO), (host, SERVER_PORT))
                    self._sock.sendto(_packet(P2P_REQ, self.did + local), (host, SERVER_PORT))
                for address in candidates:
                    self._sock.sendto(_packet(PUNCH, self.did), address)
            try:
                data, source = self._sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                continue  # an ICMP error from one candidate must not stop the others
            if len(data) < 4 or data[0] != 0xF1:
                continue
            kind, body = data[1], data[4:]
            if kind == P2P_REQ_ACK and len(body) >= 4:
                online = online or body[0] == 0
            elif kind == PUNCH_TO and len(body) >= 8:
                address = _parse_address(body)
                if address not in candidates:
                    candidates.add(address)
                    self._sock.sendto(_packet(PUNCH, self.did), address)
            elif kind == PUNCH:
                candidates.add(source)
                self._sock.sendto(_packet(READY, self.did), source)
            elif kind == READY:
                self._sock.sendto(_packet(READY, self.did), source)
                return source
        if online is False:
            raise PpcsError("camera is offline")
        raise PpcsError("no direct connection to the camera" if candidates else "camera servers did not answer")

    # --- streams -----------------------------------------------------------

    def _channel(self, number):
        return self._channels.setdefault(number, _Channel())

    def write(self, number, data):
        with self._lock:
            channel = self._channel(number)
            for start in range(0, len(data), MAX_PAYLOAD):
                index = channel.next_out
                channel.next_out = (index + 1) & 0xFFFF
                body = struct.pack(">BBH", 0xD1, number, index) + data[start:start + MAX_PAYLOAD]
                packet = _packet(DATA, body)
                channel.unacked[index] = [packet, time.monotonic()]
                self._send(packet)

    def read(self, number, size, timeout=10):
        """Return exactly size bytes, or raise PpcsError."""
        deadline = time.monotonic() + timeout
        with self._lock:
            channel = self._channel(number)
            while len(channel.stream) < size:
                if self.error:
                    raise PpcsError(self.error)
                left = deadline - time.monotonic()
                if left <= 0:
                    raise PpcsError("timed out waiting for data")
                self._lock.wait(left)
            data = bytes(channel.stream[:size])
            del channel.stream[:size]
            return data

    def close(self):
        if not self.error:
            self.error = "closed"
            for _ in range(3):
                self._send(_packet(CLOSE))
        self._thread.join(2)
        self._sock.close()

    # --- network thread ----------------------------------------------------

    def _send(self, packet):
        try:
            self._sock.sendto(packet, self.peer)
        except OSError:
            pass  # a lost datagram is resent, a dead link times out

    def _run(self):
        self._sock.settimeout(0.1)
        next_alive = 0
        while not self.error:
            now = time.monotonic()
            if now >= next_alive:
                next_alive = now + 1
                self._send(_packet(ALIVE))
                self._resend(now)
            if now - self._heard > 15:
                self._fail("camera stopped answering")
                break
            acks = {}
            try:
                data, source = self._sock.recvfrom(65535)
                self._sock.setblocking(False)
                for _ in range(64):  # drain the queue, then acknowledge at once
                    if source == self.peer:
                        self._handle(data, acks)
                    data, source = self._sock.recvfrom(65535)
            except (BlockingIOError, socket.timeout):
                pass
            except OSError:
                pass
            finally:
                self._sock.settimeout(0.1)
            for number, indexes in acks.items():
                body = struct.pack(">BBH", 0xD1, number, len(indexes))
                self._send(_packet(DATA_ACK, body + b"".join(struct.pack(">H", i) for i in indexes)))
        with self._lock:
            self._lock.notify_all()

    def _fail(self, reason):
        with self._lock:
            self.error = self.error or reason
            self._lock.notify_all()

    def _resend(self, now):
        with self._lock:
            for channel in self._channels.values():
                for entry in channel.unacked.values():
                    if now - entry[1] > 0.5:
                        entry[1] = now
                        self._send(entry[0])

    def _handle(self, data, acks):
        if len(data) < 4 or data[0] != 0xF1:
            return
        self._heard = time.monotonic()
        kind, body = data[1], data[4:]
        if kind == DATA and len(body) >= 4:
            number, index = body[1], struct.unpack(">H", body[2:4])[0]
            acks.setdefault(number, []).append(index)
            self.received += len(body)
            with self._lock:
                channel = self._channel(number)
                if (index - channel.next_in) & 0xFFFF < 0x8000:  # not a repeat
                    channel.early[index] = body[4:]
                    while channel.next_in in channel.early:
                        channel.stream += channel.early.pop(channel.next_in)
                        channel.next_in = (channel.next_in + 1) & 0xFFFF
                    if len(channel.stream) > MAX_UNREAD:
                        self.error = self.error or f"channel {number} is not being read"
                    self._lock.notify_all()
        elif kind == DATA_ACK and len(body) >= 4:
            number, count = body[1], struct.unpack(">H", body[2:4])[0]
            with self._lock:
                for index in struct.unpack(f">{count}H", body[4:4 + 2 * count]):
                    self._channel(number).unacked.pop(index, None)
        elif kind == ALIVE:
            self._send(_packet(ALIVE_ACK))
        elif kind == READY:
            self._send(_packet(READY, self.did))
        elif kind == CLOSE:
            self._fail("camera closed the connection")
