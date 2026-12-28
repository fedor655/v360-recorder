"""Finds movement: decodes the stream to small grey pictures and compares them with the usual view."""
import collections
import logging
import queue
import subprocess
import threading

import numpy as np

from archive import DAY_MS, day_and_ms

log = logging.getLogger("motion")
WIDTH, HEIGHT, CELL = 320, 180, 10
EVERY = 3  # look at every third frame, about four a second
CHANGED = 22  # brightness steps out of 255
CELL_SHARE = 0.3  # changed part of a cell that makes it active
WHOLE_VIEW = 0.5  # more active cells than this is a turn of the camera or a lamp, not movement
MIN_CELLS = 2
QUIET = 6_000  # ms without movement that ends an event
LONGEST = 300_000
CAPTION = (slice(3, 16), slice(4, 104))  # the clock the camera draws on the picture


class Motion:
    def __init__(self, archive):
        self.archive = archive
        self._run = None
        self._ignore_until = 0

    def feed(self, wall, data, key):
        if self._run is None:
            if not key:
                return
            self._run = _Run(self)
        if not self._run.put(wall, data):
            log.warning("fell behind, starting over")
            self.stop()

    def stop(self):
        if self._run:
            self._run.stop()
            self._run = None

    def ignore(self, wall):
        """Do not report anything before this moment: the camera itself is turning."""
        self._ignore_until = wall

    @property
    def active(self):
        return bool(self._run and self._run.event)

    def finished(self, event):
        day, start = day_and_ms(event["start"])
        shift = start - event["start"]
        record = {
            "start": int(start),
            "end": int(min(event["end"] + shift, DAY_MS)),
            "peak": int(min(event["peak"] + shift, DAY_MS - 1)),
            "score": event["score"],
        }
        self.archive.add_event(day, record)
        make_still(self.archive, day, record["peak"], self.archive.root / day / "thumbs" / f"{record['start']}.jpg")


class _Run:
    """One uninterrupted stretch of video with its own decoder."""

    def __init__(self, owner):
        self.owner = owner
        self.event = None
        self._queue = queue.Queue(maxsize=400)
        self._times = collections.deque()
        self._usual = None
        self._hits = collections.deque(maxlen=4)
        self._last = 0
        self._decoder = subprocess.Popen(
            ["ffmpeg", "-v", "error", "-threads", "1", "-flags", "low_delay", "-f", "h264", "-i", "pipe:0",
             "-vf", f"select=not(mod(n\\,{EVERY})),scale={WIDTH}:{HEIGHT}:flags=area,format=gray",
             "-fps_mode", "passthrough", "-f", "rawvideo", "pipe:1"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        threading.Thread(target=self._write, name="motion-in", daemon=True).start()
        threading.Thread(target=self._look, name="motion", daemon=True).start()

    def put(self, wall, data):
        try:
            self._queue.put_nowait((wall, data))
            return True
        except queue.Full:
            return False

    def stop(self):
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            self._decoder.kill()

    def _write(self):
        try:
            while (item := self._queue.get()) is not None:
                self._times.append(item[0])
                self._decoder.stdin.write(item[1])
                self._decoder.stdin.flush()
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                self._decoder.stdin.close()
            except OSError:
                pass

    def _look(self):
        size, skipped = WIDTH * HEIGHT, 0  # frames the decoder left out before this one
        try:
            while len(raw := self._decoder.stdout.read(size)) == size:
                for _ in range(skipped):
                    self._times.popleft()
                skipped = EVERY - 1
                wall = self._times.popleft()
                self._compare(wall, np.frombuffer(raw, np.uint8).reshape(HEIGHT, WIDTH).astype(np.float32))
        except Exception:
            log.exception("motion search stopped")
        finally:
            self._finish()
            self._decoder.stdout.close()
            self._decoder.wait()

    def _compare(self, wall, picture):
        if self._usual is None or wall < self.owner._ignore_until:
            self._usual = picture
            self._hits.clear()
            return
        changed = np.abs(picture - self._usual) > CHANGED
        changed[CAPTION] = False
        cells = changed.reshape(HEIGHT // CELL, CELL, WIDTH // CELL, CELL).mean((1, 3)) > CELL_SHARE
        count = int(cells.sum())
        if count > WHOLE_VIEW * cells.size:
            self._usual = picture
            self._hits.clear()
            return
        self._usual += (picture - self._usual) * 0.02
        together = (cells[1:] & cells[:-1]).any() or (cells[:, 1:] & cells[:, :-1]).any()
        self._hits.append(count >= MIN_CELLS and bool(together))
        if sum(self._hits) >= 3:
            if self.event is None:
                self.event = {"start": wall - 3_000, "end": 0, "peak": wall, "score": 0}
            self._last = wall
            if count > self.event["score"]:
                self.event.update(peak=wall, score=count)
        if self.event and (wall - self._last > QUIET or wall - self.event["start"] > LONGEST):
            self._finish()

    def _finish(self):
        event, self.event = self.event, None
        if event:
            event["end"] = self._last + 2_000
            try:
                self.owner.finished(event)
            except Exception:
                log.exception("could not save an event")


def make_still(archive, day, moment, path=None, width=480):
    """A JPEG of the given moment, or None if nothing was recorded then."""
    pieces = archive.select(day, moment, moment + 1)
    if not pieces or pieces[0].start > moment + 2_000:
        return None
    offset = max(0, moment - pieces[0].start) / 1000
    result = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", "pipe:0", "-an", "-vf", f"select=gte(t\\,{offset:.3f}),scale={width}:-2",
         "-frames:v", "1", "-q:v", "5", "-f", "mjpeg", "pipe:1"],
        input=b"".join(archive.read(day, pieces[:1])), capture_output=True, timeout=30,
    ).stdout
    if path and result:
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(result)
    return result or None
