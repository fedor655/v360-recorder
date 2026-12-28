"""Keeps the camera connected and turns its stream into the archive and the live view."""
import logging
import queue
import struct
import threading
import time

import mp4
from archive import day_and_ms
from camera import Camera
from ppcs import PpcsError

log = logging.getLogger("recorder")
H264 = 3
FRAME = 80  # ms, used only when the real length of a frame is not known yet
GAP = 1_000  # ms, a longer jump between the counter and the clock is a real break


class Clock:
    """Turns the camera's millisecond counter into wall time.

    Frames come late by a varying amount but never early, so the least delayed
    ones show the true offset.
    """

    def __init__(self):
        self.offset = self.least = None
        self.until = 0

    def wall(self, counter, now):
        if self.offset is None or abs(now - counter - self.offset) > 10_000:
            self.offset, self.least, self.until = now - counter, None, now + 60_000
        late = now - counter - self.offset
        if late < 0:
            self.offset += late
            late = 0
        self.least = late if self.least is None else min(self.least, late)
        if now > self.until:
            self.offset += self.least
            self.least, self.until = None, now + 60_000
        return counter + self.offset


class Live:
    """Hands fresh video to everyone who is watching."""

    def __init__(self):
        self._lock = threading.Lock()
        self._listeners = set()
        self._recent = []  # the header and everything since the last key frame

    def publish(self, header, data, key):
        with self._lock:
            if key:
                self._recent = [header]
            self._recent.append(data)
            for listener in list(self._listeners):
                try:
                    listener.put_nowait(data)
                except queue.Full:  # too slow to keep up: it will reconnect
                    self._drop(listener)

    def end(self):
        """Send everyone away, for example when the timeline restarts at midnight."""
        with self._lock:
            self._recent = []
            for listener in list(self._listeners):
                self._drop(listener)

    def _drop(self, listener):
        self._listeners.discard(listener)
        while True:
            try:
                listener.put_nowait(None)
                return
            except queue.Full:
                listener.get_nowait()

    def watch(self):
        """Yield the header, then pieces as they are recorded."""
        listener = queue.Queue(maxsize=250)
        with self._lock:
            recent = list(self._recent)
            self._listeners.add(listener)
        try:
            if recent:
                yield b"".join(recent)
            while True:
                try:
                    data = listener.get(timeout=20)
                except queue.Empty:
                    return
                if data is None:
                    return
                if recent:
                    yield data
                else:  # joined before the first key frame: start over with the header
                    return
        finally:
            with self._lock:
                self._listeners.discard(listener)

    @property
    def viewers(self):
        return len(self._listeners)


class Recorder(threading.Thread):
    def __init__(self, config, archive, live, motion):
        super().__init__(name="recorder", daemon=True)
        self.config, self.archive, self.live, self.motion = config, archive, live, motion
        self.camera = None
        self.codec = None
        self.online = False
        self.since = time.time()
        self.problem = "подключаюсь"

    def run(self):
        pause = 2
        while True:
            started = time.monotonic()
            try:
                self._record()
            except PermissionError:
                self._offline("камера не приняла ключ")
                pause = 600
            except (PpcsError, OSError, struct.error) as e:
                self._offline(str(e))
            except Exception:
                log.exception("unexpected error")
                self._offline("внутренняя ошибка")
            if time.monotonic() - started > 60:
                pause = 2
            time.sleep(pause)
            pause = min(pause * 2, 60) if pause < 600 else pause

    def _offline(self, problem):
        if self.online:
            self.since = time.time()
        self.online, self.problem, self.camera = False, problem, None
        self.live.end()
        self.motion.stop()
        log.warning("not recording: %s", problem)

    def _record(self):
        camera = Camera(self.config)
        try:
            width, height = camera.start_live(self.config.get("quality", "high"))
            self.camera = camera
            log.info("connected, %dx%d", width, height)
            self._read(camera, width, height)
        finally:
            camera.close()

    def _read(self, camera, width, height):
        clock = Clock()
        sps = pps = header = day = None
        first = start = 0  # the group's first frame: camera counter and time of day
        group = []  # [data, counter, is_key]
        sequence = 0
        while True:
            frame = camera.read_frame()
            now = time.time() * 1000
            if frame.codec != H264:
                continue
            nals = mp4.split_nals(frame.data)
            for nal in nals:
                kind = nal[0] & 31
                sps, pps = (nal if kind == mp4.SPS else sps), (nal if kind == mp4.PPS else pps)
            key = any(nal[0] & 31 == mp4.IDR for nal in nals)
            data = mp4.sample(nals)
            if not data or not (key or group):
                continue
            wall = clock.wall(frame.pts, now)
            if key:
                new_day, target = day_and_ms(wall)
                natural = start + frame.pts - first
                if group and new_day == day and -GAP < target - natural < GAP:
                    # Follow the clock in steps too small to notice, without a gap.
                    new_start = natural + max(-20, min(20, target - natural))
                    self._save(day, start, new_start, header, group, sequence)
                else:
                    if group:
                        self._save(day, start, None, header, group, sequence)
                    if day not in (None, new_day):
                        self.live.end()
                    new_start = max(target, start + self._length(group)) if day == new_day else target
                day, first, start, group = new_day, frame.pts, new_start, []
                header = mp4.init_segment(sps, pps, width, height)
                self.codec = mp4.codec_string(sps)
                if not self.online:
                    self.online, self.since, self.problem = True, time.time(), None
            group.append((data, frame.pts, key))
            sequence += 1
            self.live.publish(header, mp4.fragment(sequence, start + frame.pts - first, [(data, FRAME, key)]), key)
            self.motion.feed(wall, frame.data, key)

    @staticmethod
    def _length(group):
        return group[-1][1] - group[0][1] + FRAME if group else 0

    def _save(self, day, start, end, header, group, sequence):
        """Write a finished group. end is where the next one begins, if it follows directly."""
        length = max(end - start, len(group)) if end else self._length(group)
        counters = [counter - group[0][1] for _, counter, _ in group] + [length]
        samples = [
            (data, max(1, counters[i + 1] - counters[i]), key) for i, (data, _, key) in enumerate(group)
        ]
        self.archive.add(day, start, length, header, mp4.fragment(sequence, start, samples))
