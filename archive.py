"""Recordings on disk.

One archive holds one lens:

root/2026-12-29/03.mp4      one hour: a header, then pieces of a few seconds
root/2026-12-29/index.txt   one line per piece: start length file header offset size format
root/2026-12-29/events.txt  one JSON line per movement
root/2026-12-29/thumbs/     a still for each movement

Times inside a day are milliseconds since local midnight, both in the index and
in the video itself, so any run of pieces plays on one timeline.
"""
import bisect
import collections
import datetime
import json
import logging
import re
import shutil
import threading
import zlib

import mp4

log = logging.getLogger("archive")
DAY = re.compile(r"\d{4}-\d\d-\d\d")
DAY_MS = 86_400_000
JOIN = 1_500  # a shorter pause does not split a recording on the timeline

# header is its length in the file, format tells different headers apart
Piece = collections.namedtuple("Piece", "start length file header offset size format")


def day_and_ms(epoch_ms):
    moment = datetime.datetime.fromtimestamp(epoch_ms / 1000)
    midnight = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    return moment.strftime("%Y-%m-%d"), int(epoch_ms - midnight.timestamp() * 1000)


class Archive:
    def __init__(self, root):
        self.root = root
        self._lock = threading.Lock()
        self._days = collections.OrderedDict()  # day -> pieces, most recently used last
        root.mkdir(parents=True, exist_ok=True)

    # --- writing -----------------------------------------------------------

    def add(self, day, start, length, header, data):
        """Append one piece. The index line goes last, so a crash loses one piece at most."""
        folder = self.root / day
        folder.mkdir(exist_ok=True)
        pieces = self._pieces(day)
        name = f"{start // 3_600_000:02d}"
        with self._lock:
            path = folder / f"{name}.mp4"
            part = 1
            while path.exists() and not self._same_header(path, header):  # the picture format changed
                part += 1
                path = folder / f"{name}-{part}.mp4"
            with open(path, "ab") as f:
                if f.tell() == 0:
                    f.write(header)
                offset = f.tell()
                f.write(data)
            piece = Piece(start, length, path.name, len(header), offset, len(data), zlib.crc32(header))
            with open(folder / "index.txt", "a", encoding="ascii") as f:
                f.write(" ".join(map(str, piece)) + "\n")
            pieces.append(piece)

    @staticmethod
    def _same_header(path, header):
        with open(path, "rb") as f:
            return f.read(len(header)) == header

    def add_event(self, day, event):
        with self._lock, open(self.root / day / "events.txt", "a", encoding="utf-8") as f:
            f.write(json.dumps(event) + "\n")

    # --- reading -----------------------------------------------------------

    def days(self):
        return sorted(p.name for p in self.root.iterdir() if p.is_dir() and DAY.fullmatch(p.name))

    def _pieces(self, day):
        with self._lock:
            if day not in self._days:
                self._days[day] = self._load(day)
                while len(self._days) > 6:
                    self._days.popitem(last=False)
            self._days.move_to_end(day)
            return self._days[day]

    def _load(self, day):
        pieces = []
        try:
            with open(self.root / day / "index.txt", encoding="ascii") as f:
                for line in f:
                    v = line.split()
                    if len(v) == 7 and line.endswith("\n"):
                        pieces.append(Piece(int(v[0]), int(v[1]), v[2], *map(int, v[3:])))
        except FileNotFoundError:
            pass
        return pieces

    def ranges(self, day):
        """Recorded stretches of a day as [start, end] pairs."""
        out = []
        for p in list(self._pieces(day)):
            if out and p.start - out[-1][1] <= JOIN:
                out[-1][1] = max(out[-1][1], p.start + p.length)
            else:
                out.append([p.start, p.start + p.length])
        return out

    def events(self, day):
        try:
            with open(self.root / day / "events.txt", encoding="utf-8") as f:
                return [json.loads(line) for line in f if line.endswith("\n")]
        except FileNotFoundError:
            return []

    def select(self, day, start, end):
        """Pieces that cover [start, end), all with one header; later ones if nothing is there."""
        pieces = self._pieces(day)
        first = max(0, bisect.bisect_right(pieces, start, key=lambda p: p.start) - 1)
        while first < len(pieces) and pieces[first].start + pieces[first].length <= start:
            first += 1
        chosen = []
        for piece in pieces[first:]:
            if chosen and (piece.start >= end or piece.format != chosen[0].format):
                break
            chosen.append(piece)
        return chosen

    def read(self, day, pieces, header=True):
        """Yield the header, if asked for, and the bytes of the pieces."""
        source = name = promised = None
        try:
            for piece in pieces:
                if piece.file != name:
                    if source:
                        source.close()
                    source, name = open(self.root / day / piece.file, "rb"), piece.file
                    promised = source.read(piece.header)
                    if header:
                        yield promised
                        header = False
                source.seek(piece.offset)
                yield mp4.with_sound(promised, source.read(piece.size), piece.start, piece.length)
        finally:
            if source:
                source.close()

    def forget(self, day):
        with self._lock:
            self._days.pop(day, None)
        shutil.rmtree(self.root / day)


def clean(archives, keep_days, keep_free_gb):
    """Delete days beyond the limit, and the oldest ones while the disk is short of space."""
    today = datetime.date.today()
    for day in sorted({day for archive in archives for day in archive.days()}):
        age = (today - datetime.date.fromisoformat(day)).days
        short = shutil.disk_usage(archives[0].root).free < keep_free_gb << 30
        if age <= 0 or (age <= keep_days and not short):
            break
        for archive in archives:
            if day in archive.days():
                archive.forget(day)
        log.info("deleted %s: %s", day, "disk space is short" if short else "older than the limit")
