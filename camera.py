"""V360 Pro camera commands on top of a PPCS session: sign in, live video, rotation, voice."""
import collections
import struct
import threading
import time

from ppcs import PpcsError, Session

MAGIC = 0x76768888
COMMANDS, VOICE = 0, 1  # channel numbers
LENSES = (2, 5)  # each lens sends its own video, the first one also the sound

LOGIN, LIVE_START, LIVE_STARTED, LIVE_STOP = 16, 1, 2, 3
SPEAKER_ON, SPEAKER_OFF = 6, 7
DEVICE_INFO, DEVICE_INFO_REPLY = 816, 817
PTZ = 4097

H264, ALAW = 3, 82
QUALITY = {"ultra": 0, "high": 1, "middle": 2, "low": 3}
VIDEO, VIDEO_AND_AUDIO = 0, 2
DIRECTIONS = {"stop": 0, "up": 1, "down": 2, "left": 3, "right": 6}  # it ignores the diagonal ones
SPEED, UNTIL_STOPPED = 8, 3
SOUND_MARK = 428_216_306
VOICE_PACKET, VOICE_STEP = 960, 0.12  # bytes of A-law, seconds; the same as the vendor's app

Frame = collections.namedtuple("Frame", "kind pts count viewers codec data")


class Camera:
    def __init__(self, config):
        self.session = Session(config["did"], config["servers"])
        self._replies = {}
        self._reply_ready = threading.Condition()
        self._reader = threading.Thread(target=self._read_replies, name="camera-replies", daemon=True)
        self._reader.start()
        try:
            self._sign_in(config["key"])
        except BaseException:
            self.close()
            raise

    def close(self):
        self.session.close()

    # --- commands ----------------------------------------------------------

    def send(self, command, payload=b""):
        self.session.write(COMMANDS, struct.pack("<6I", MAGIC, len(payload), command, 0, 0, 0) + payload)

    def ask(self, command, payload, reply, timeout=10):
        with self._reply_ready:
            self._replies.pop(reply, None)
        self.send(command, payload)
        deadline = time.monotonic() + timeout
        with self._reply_ready:
            while reply not in self._replies:
                left = deadline - time.monotonic()
                if left <= 0 or self.session.error:
                    raise PpcsError(self.session.error or f"no reply to command {command}")
                self._reply_ready.wait(min(left, 1))
            return self._replies[reply]

    def _read_replies(self):
        try:
            while True:
                head = self.session.read(COMMANDS, 24, timeout=3600)
                magic, size, command = struct.unpack("<3I", head[:12])
                if magic != MAGIC or size > 1 << 20:
                    raise PpcsError("unexpected reply from the camera")
                payload = self.session.read(COMMANDS, size, timeout=30) if size else b""
                with self._reply_ready:
                    self._replies[command] = payload
                    self._reply_ready.notify_all()
        except PpcsError:
            with self._reply_ready:
                self._reply_ready.notify_all()

    def _sign_in(self, key):
        reply = self.ask(LOGIN, key.encode().ljust(64, b"\0") + bytes(8), LOGIN)
        if not reply or reply[0] != 0:
            raise PermissionError("the camera refused the key")

    # --- video -------------------------------------------------------------

    def start_live(self, quality="high", audio=True):
        """Start the stream of both lenses and return (width, height)."""
        payload = struct.pack("<5I", QUALITY[quality], VIDEO_AND_AUDIO if audio else VIDEO, 0, 0, 0)
        reply = self.ask(LIVE_START, payload, LIVE_STARTED)
        _, width, height, _, result = struct.unpack("<5I", reply[:20])
        if result:
            raise PpcsError(f"the camera did not start video (code {result})")
        return width, height

    def stop_live(self):
        self.send(LIVE_STOP, bytes(4))

    def read_frame(self, lens=0, timeout=15):
        channel = LENSES[lens]
        head = self.session.read(channel, 32, timeout)
        _, size, pts, kind, count, viewers, codec = struct.unpack("<7I", head[:28])
        if not 0 < size < 10 << 20:
            raise PpcsError("lost track of the video stream")
        return Frame(kind, pts, count, viewers, codec, self.session.read(channel, size, timeout))

    # --- rotation ----------------------------------------------------------

    def move(self, direction):
        """Turn until told to stop. Without the UNTIL_STOPPED mark the camera halts after 2-3 seconds."""
        self.send(PTZ, bytes([DIRECTIONS[direction], SPEED, 0, 0, 0, 0, UNTIL_STOPPED, 0]))

    # --- voice -------------------------------------------------------------

    def start_voice(self):
        reply = self.ask(SPEAKER_ON, struct.pack("<4I", 0, ALAW, 320, 0), SPEAKER_ON, timeout=5)
        if any(reply[:4]):
            raise PpcsError(f"the speaker did not start (code {struct.unpack('<I', reply[:4])[0]})")

    def send_voice(self, packet):
        """One packet of A-law sound, 8 kHz. The camera mutes its microphone while the speaker is on."""
        self.session.write(VOICE, struct.pack("<4I", SOUND_MARK, len(packet), 0, ALAW) + packet)

    def stop_voice(self):
        self.send(SPEAKER_OFF, bytes(4))
