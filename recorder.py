"""Keeps the camera connected and turns its streams into archives and live views, one per lens."""
import collections
import itertools
import logging
import queue
import struct
import threading
import time

import mp4
from archive import Archive, day_and_ms
from camera import ALAW, H264, Camera
from motion import Motion
from ppcs import PpcsError
from sound import Sound

log = logging.getLogger("recorder")
FRAME = 80  # ms, used only when the real length of a frame is not known yet
GAP = 1_000  # ms, a longer jump between the counter and the clock is a real break
PICTURE_DELAY = 270  # ms the camera spends on a picture before sending it; sound comes at once
RESTART = 10_000  # ms, a counter that steps back this far has started anew
DRIFT = 100  # ms a minute, more than any camera's clock is off by


class Clock:
    """Turns the camera's millisecond counter into wall time.

    Frames come late by a varying amount but never early, so the least delayed
    ones show the true offset. Both lenses and the sound share one counter.
    After a stall everything may be late by many seconds. It was still taken when
    the counter says, so the offset stays.
    """

    def __init__(self):
        self.offset = self.least = None
        self.until = 0
        self._last = {}  # the newest counter of each stream
        self._lock = threading.Lock()

    def wall(self, counter, now, stream, delay=0):
        with self._lock:
            restarted = self._last.get(stream, counter) - counter > RESTART
            self._last[stream] = counter
            if self.offset is None or restarted:
                self.offset, self.least, self.until = now - counter - delay, None, now + 60_000
            late = now - counter - self.offset
            if late < 0:
                self.offset += late
                late = 0
            self.least = late if self.least is None else min(self.least, late)
            if now > self.until:
                self.offset += min(self.least, DRIFT)
                self.least, self.until = None, now + 60_000
            return counter + self.offset


class Live:
    """Hands fresh video to everyone who is watching."""

    def __init__(self):
        self._lock = threading.Lock()
        self._listeners = set()
        self._recent = []  # the header and everything since the last key frame

    def publish(self, data, start_with=None):
        """start_with is what a newcomer needs before this piece; it comes with key frames."""
        with self._lock:
            if start_with:
                self._recent = [start_with]
            if not self._recent:
                return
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


class Lens:
    """One lens of the camera with its own archive, live view and movement search."""

    def __init__(self, name, root):
        self.name = name
        self.archive = Archive(root)
        self.live = Live()
        self.motion = Motion(self.archive)
        self.codecs = None
        self.online = False
        self._sound = collections.deque(maxlen=1000)  # finished frames waiting for their piece: (wall, frame)
        self._sound_from = 0  # time of day of the first sound frame that is not recorded yet
        self._midnight = None
        self._lock = threading.Lock()
        self._numbers = itertools.count(1)

    def stop(self):
        self.online = False
        self.live.end()
        self.motion.stop()
        with self._lock:
            self._sound.clear()
            self._midnight = None

    def hear(self, wall, frame):
        """Take a finished sound frame: show it live at once, record it with its pictures."""
        with self._lock:
            self._sound.append((wall, frame))
            moment = None if self._midnight is None else int(wall - self._midnight)
        if moment is not None and moment >= 0:
            self.live.publish(mp4.sound_fragment(next(self._numbers), moment, [frame]))

    def _sound_until(self, end, take):
        """The sound frames not recorded yet, up to a time of day, as one fragment or nothing.

        A frame that came too late for its own pictures goes with the next ones.
        """
        with self._lock:
            chosen = [(int(wall - self._midnight), frame) for wall, frame in self._sound
                      if max(0, self._sound_from) <= wall - self._midnight < end]
            if take and chosen:
                self._sound_from = chosen[-1][0] + mp4.SOUND_FRAME - 1
            while take and self._sound and self._sound[0][0] - self._midnight < self._sound_from:
                self._sound.popleft()
        if not chosen:
            return b""
        return mp4.sound_fragment(next(self._numbers), chosen[0][0], [frame for _, frame in chosen])

    def record(self, frames, clock, sound, width, height):
        """Record until the connection breaks. frames() returns the next frame of this lens."""
        sps = pps = header = day = None
        first = start = 0  # the group's first frame: camera counter and time of day
        group = []  # [data, counter, is_key]
        while True:
            frame = frames()
            now = time.time() * 1000
            if frame.codec == ALAW and sound:
                sound.add(clock.wall(frame.pts, now, "sound"), frame.data)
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
            wall = clock.wall(frame.pts, now, self, PICTURE_DELAY)
            if sound:
                sound.keep_up(wall)
            newcomer = None
            if key:
                new_day, target = day_and_ms(wall)
                natural = start + frame.pts - first
                ahead = natural - target
                if group and new_day == day and natural > start and ahead > -GAP:
                    # Follow the clock in steps too small to notice, without a gap. Pictures that came in a
                    # rush can be ahead of it by more: then a group lasts up to a fifth less until it is caught.
                    step = max(-20, min(20, -ahead)) if ahead < 200 else -min(ahead, (natural - start) // 5)
                    new_start = natural + step
                    self._save(day, start, new_start, header, group)
                    follows = True
                else:
                    if group:
                        self._save(day, start, None, header, group)
                    if day not in (None, new_day):
                        self.live.end()
                    new_start = max(target, start + self._length(group)) if day == new_day else target
                    follows = False
                with self._lock:
                    self._midnight = wall - target
                    if not follows:
                        self._sound_from = new_start - mp4.SOUND_FRAME + 1
                day, first, start, group = new_day, frame.pts, new_start, []
                header = mp4.init_segment(sps, pps, width, height)
                self.codecs = mp4.codecs(header)
                self.online = True
                newcomer = header + self._sound_until(start + 5_000, take=False)
            group.append((data, frame.pts, key))
            piece = mp4.fragment(next(self._numbers), start + frame.pts - first, [(data, FRAME, key)])
            self.live.publish(piece, newcomer)
            self.motion.feed(wall, frame.data, key)

    @staticmethod
    def _length(group):
        return group[-1][1] - group[0][1] + FRAME if group else 0

    def _save(self, day, start, end, header, group):
        """Write a finished group. end is where the next one begins, if it follows directly."""
        length = max(end - start, len(group)) if end else self._length(group)
        natural = self._length(group)
        shorter = length / natural if natural - length > FRAME // 2 else 1
        counters = [int((counter - group[0][1]) * shorter) for _, counter, _ in group] + [length]
        samples = [
            (data, max(1, counters[i + 1] - counters[i]), key) for i, (data, _, key) in enumerate(group)
        ]
        pictures = mp4.fragment(next(self._numbers), start, samples)
        self.archive.add(day, start, length, header, pictures + self._sound_until(start + length, take=True))


class Recorder(threading.Thread):
    """Holds the connection and gives every lens its frames."""

    def __init__(self, config, lenses):
        super().__init__(name="recorder", daemon=True)
        self.config, self.lenses = config, lenses
        self.camera = None
        self.online = False
        self.since = time.time()
        self.problem = "connecting"

    def run(self):
        pause = 2
        while True:
            started = time.monotonic()
            try:
                self._record()
            except PermissionError:
                self._offline("the camera refused the key")
                pause = 600
            except (PpcsError, OSError, struct.error) as e:
                self._offline(str(e))
            except Exception:
                log.exception("unexpected error")
                self._offline("internal error")
            if time.monotonic() - started > 60:
                pause = 2
            time.sleep(pause)
            pause = min(pause * 2, 60) if pause < 600 else pause

    def _offline(self, problem):
        if self.online:
            self.since = time.time()
        self.online, self.problem, self.camera = False, problem, None
        for lens in self.lenses:
            lens.stop()
        log.warning("not recording: %s", problem)

    def _record(self):
        camera, sound, others = Camera(self.config), None, []
        try:
            width, height = camera.start_live(self.config.get("quality", "high"))
            log.info("connected, %dx%d", width, height)
            clock = Clock()
            sound = Sound(time.time() * 1000 - 1_000, self._hear)
            for number, lens in enumerate(self.lenses[1:], 1):
                others.append(threading.Thread(target=self._follow, args=(camera, number, lens, clock, width, height),
                                               name=f"lens-{number}", daemon=True))
                others[-1].start()

            def frames():
                frame = camera.read_frame(0)
                if not self.online:
                    self.camera, self.online, self.since, self.problem = camera, True, time.time(), None
                return frame

            self.lenses[0].record(frames, clock, sound, width, height)
        finally:
            camera.close()
            if sound:
                sound.close()
            for thread in others:
                thread.join(5)

    def _hear(self, wall, frame):
        for lens in self.lenses:
            lens.hear(wall, frame)

    def _follow(self, camera, number, lens, clock, width, height):
        """Record another lens next to the first one."""
        try:
            lens.record(lambda: camera.read_frame(number), clock, None, width, height)
        except PpcsError as e:
            if lens.online and not camera.session.error:  # it worked and fell silent: connect anew
                log.warning("%s: %s", lens.name, e)
                camera.close()
        except Exception:
            log.exception("%s: unexpected error", lens.name)
            camera.close()
