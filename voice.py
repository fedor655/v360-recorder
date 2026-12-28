"""A voice from the page to the camera's speaker, passed on at an even pace."""
import collections
import logging
import threading
import time

from camera import VOICE_PACKET, VOICE_STEP
from ppcs import PpcsError

log = logging.getLogger("voice")
AHEAD = 2  # packets to gather before starting, so that small delays on the way are not heard
LONGEST_DELAY = 20  # packets; older ones are dropped, or the voice would lag more and more
SILENCE = 1.5  # seconds without a voice that end the talk
QUIET = b"\xd5"  # silence in A-law


class Busy(Exception):
    pass


class Voice:
    """One person speaks at a time."""

    def __init__(self):
        self._lock = threading.Lock()
        self._talk = None

    def add(self, camera, who, data):
        """Returns False if the camera would not take the voice."""
        with self._lock:
            if self._talk and self._talk.is_alive():
                if self._talk.who != who:
                    raise Busy
            else:
                self._talk = _Talk(camera, who)
                self._talk.start()
            self._talk.put(data)
            return not self._talk.refused

    def end(self, who):
        with self._lock:
            if self._talk and self._talk.who == who:
                self._talk.finish()


class _Talk(threading.Thread):
    def __init__(self, camera, who):
        super().__init__(name="voice", daemon=True)
        self.who, self.refused = who, False
        self._camera = camera
        self._ready = threading.Condition()
        self._packets = collections.deque(maxlen=LONGEST_DELAY)
        self._rest = b""
        self._ending = False

    def put(self, data):
        with self._ready:
            data = self._rest + data
            whole = len(data) - len(data) % VOICE_PACKET
            self._packets.extend(data[i:i + VOICE_PACKET] for i in range(0, whole, VOICE_PACKET))
            self._rest = data[whole:]
            self._ready.notify()

    def finish(self):
        with self._ready:
            if self._rest:  # the last sound of a word must not be lost
                self._packets.append(self._rest.ljust(VOICE_PACKET, QUIET))
                self._rest = b""
            self._ending = True
            self._ready.notify()

    def _next(self, least):
        """The next packet once there are enough of them, or None when the talk is over."""
        with self._ready:
            self._ready.wait_for(lambda: len(self._packets) >= least or self._ending, SILENCE)
            return self._packets.popleft() if self._packets else None

    def run(self):
        try:
            self._camera.start_voice()
        except PpcsError as e:
            log.warning("the camera did not take the voice: %s", e)
            self.refused = True
            time.sleep(1)  # long enough for the page to hear about it
            return
        try:
            due, packet = time.monotonic(), self._next(AHEAD)
            while packet:
                self._camera.send_voice(packet)
                # After a delay catch up at twice the pace at most, never in a burst.
                due = max(due + VOICE_STEP, time.monotonic() - VOICE_STEP)
                time.sleep(max(VOICE_STEP / 2, due - time.monotonic()))
                packet = self._next(1)
        finally:
            self._camera.stop_voice()
