"""Turns the camera's telephone-quality sound into AAC, which browsers can play.

The result is one unbroken run of 64 ms frames. Silence fills whatever the camera
did not send, because a player stops when either picture or sound is missing.
"""
import logging
import subprocess
import threading

import mp4

log = logging.getLogger("sound")
RATE = 8  # samples, and bytes, per millisecond of the camera's A-law sound
QUIET = b"\xd5"  # silence in A-law
APART = 120  # ms the sound may drift from the clock before it is corrected
LATE = 600  # ms without sound after which silence is put in


class Sound:
    """deliver(wall, frame) gets every finished AAC frame with the time it starts at."""

    def __init__(self, start, deliver):
        self._deliver = deliver
        self._next = start  # wall time of the next sample to encode
        self._start = start
        self._lock = threading.Lock()
        self._encoder = subprocess.Popen(
            ["ffmpeg", "-v", "error", "-fflags", "nobuffer", "-probesize", "32", "-analyzeduration", "0",
             "-f", "alaw", "-ar", "8000", "-ac", "1", "-i", "pipe:0", "-c:a", "aac", "-b:a", "32k",
             "-ar", str(mp4.SOUND_RATE), "-flush_packets", "1", "-f", "adts", "pipe:1"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
        )
        threading.Thread(target=self._read, name="sound", daemon=True).start()

    def add(self, wall, data):
        """A packet from the camera that starts at the given time."""
        with self._lock:
            apart = wall - self._next
            if apart < -APART:
                return  # already covered, for example by the silence put in while it was late
            if apart > APART:
                self._silence(apart)
            self._write(data)

    def keep_up(self, wall):
        """Called with the time of every picture, to notice that the sound has stopped coming."""
        with self._lock:
            if wall - self._next > LATE:
                self._silence(wall - self._next - LATE // 2)

    def close(self):
        try:
            self._encoder.stdin.close()
        except OSError:
            pass

    def _silence(self, length):
        self._write(QUIET * (int(length) * RATE))

    def _write(self, data):
        try:
            self._encoder.stdin.write(data)
            self._next += len(data) / RATE
        except (OSError, ValueError):
            pass  # the encoder is gone, and so will be this connection

    def _read(self):
        out = self._encoder.stdout
        wall = self._start - mp4.SOUND_FRAME  # the encoder begins with one frame of its own
        try:
            while len(head := _exactly(out, 7)) == 7:
                size = (head[3] & 3) << 11 | head[4] << 3 | head[5] >> 5
                frame = _exactly(out, size - 7)
                self._deliver(wall, frame)
                wall += mp4.SOUND_FRAME
        except Exception:
            log.exception("sound stopped")
        finally:
            out.close()
            self._encoder.wait()


def _exactly(source, size):
    data = b""
    while len(data) < size and (part := source.read(size - len(data))):
        data += part
    return data
