"""The whole path from camera frames to archive, sound, events and stills, on made-up video.

Needs ffmpeg with x264. Run: python3 -m unittest discover tests
"""
import pathlib
import subprocess
import sys
import tempfile
import time
import types
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
import recorder  # noqa: E402
from archive import Archive  # noqa: E402
from camera import ALAW, H264, Frame  # noqa: E402
from motion import make_still  # noqa: E402
from ppcs import PpcsError  # noqa: E402
from sound import Sound  # noqa: E402

STEP = 80  # ms between frames
DAY = "2026-01-15"
NOON = time.mktime((2026, 1, 15, 12, 0, 0, 0, 0, -1)) * 1000


def make_video(extra, seconds):
    """Frames of a noisy grey yard with something drawn over it."""
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color=gray:s=1280x720:r=25/2:d={seconds}",
         "-f", "lavfi", "-i", f"color=black:s=60x150:r=25/2:d={seconds}",
         "-filter_complex", f"[0]noise=alls=8:allf=t[y];{extra}", "-c:v", "libx264", "-preset", "ultrafast",
         "-bf", "0", "-g", "50", "-x264-params", "aud=1:repeat-headers=1", "-pix_fmt", "yuv420p", "-f", "h264", "-"],
        capture_output=True, check=True,
    ).stdout
    marker = b"\0\0\0\1\x09"
    return [marker + part for part in raw.split(marker)[1:]]


def make_sound(seconds):
    """A beep from the 10th to the 11th second, as the camera would send it."""
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"sine=1000:r=8000:d={seconds}",
         "-af", "volume=0:enable='not(between(t,10,11))'", "-f", "alaw", "-"], capture_output=True, check=True).stdout


class FakeCamera:
    """Hands out pictures 270 ms late and sound at once, as the real camera does."""

    def __init__(self, video, sound, clock, silent=(), stall=()):
        self.clock = clock
        events = [(i * STEP + 270, H264, i * STEP, data) for i, data in enumerate(video)]
        events += [(t, ALAW, t, sound[t * 8:t * 8 + 320]) for t in range(0, len(sound) // 8, 40)
                   if not (silent and silent[0] <= t < silent[1])]
        if stall:  # nothing comes for a while, then everything in a rush, five times as fast as it was taken
            events = [(max(e[0], stall[1] + (e[0] - stall[0]) / 5) if e[0] >= stall[0] else e[0], *e[1:]) for e in events]
        self.events = iter(sorted(events, key=lambda e: e[0]))

    def __call__(self):
        try:
            at, codec, counter, data = next(self.events)
        except StopIteration:
            raise PpcsError("the end")
        if codec == H264 and counter % 1_000 == 0:
            time.sleep(0.04)  # let the decoder and the sound encoder keep up
        self.clock.now = NOON + at
        return Frame(1, 5_000_000 + counter, 0, 1, codec, data)


class RecordingTest(unittest.TestCase):
    def record(self, video, silent=(), stall=()):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        lens = recorder.Lens("test", pathlib.Path(folder.name))
        clock = types.SimpleNamespace(now=NOON)
        real, recorder.time = recorder.time, types.SimpleNamespace(time=lambda: clock.now / 1000)
        sound = Sound(NOON - 1_000, lens.hear)
        frames = FakeCamera(video, make_sound(len(video) * STEP // 1000), clock, silent, stall)
        try:
            with self.assertRaises(PpcsError):
                lens.record(frames, recorder.Clock(), sound, 1280, 720)
        finally:
            recorder.time = real
            sound.close()
        decoder = lens.motion._run._decoder
        lens.stop()
        decoder.wait(20)
        time.sleep(1)  # the still is made after the decoder ends
        return lens.archive

    def test_passer_by_is_noticed_once(self):
        archive = self.record(make_video("[y][1]overlay=x=(t-10)*110:y=300:enable='between(t,10,20)'", 40))
        day = DAY
        noon = 12 * 3_600_000
        ranges = archive.ranges(day)
        self.assertEqual(len(ranges), 1, "the recording has holes")
        self.assertAlmostEqual(ranges[0][0], noon, delta=100)
        events = archive.events(day)
        self.assertEqual(len(events), 1, events)
        self.assertAlmostEqual(events[0]["start"], noon + 7_000, delta=1_500)
        self.assertAlmostEqual(events[0]["end"], noon + 22_000, delta=2_500)
        self.assertTrue((archive.root / day / "thumbs" / f"{events[0]['start']}.jpg").stat().st_size > 1000)
        self.assertGreater(len(make_still(archive, day, noon + 15_000)), 1000)
        self.assertIsNone(make_still(archive, day, noon + 60_000))

    def test_quiet_yard_and_a_lamp_are_not_movement(self):
        archive = self.record(make_video("[y]eq=brightness=0.35:enable='gte(t,12)'[z];[1]nullsink;[z]null", 26))
        self.assertEqual(archive.events(DAY), [])

    def test_sound_matches_the_picture(self):
        archive = self.record(make_video("[1]nullsink;[y]null", 30), silent=(16_000, 22_000))
        pieces = archive.select(DAY, 0, 86_400_000)
        with tempfile.NamedTemporaryFile(suffix=".mp4") as file:
            file.write(b"".join(archive.read(DAY, pieces)))
            file.flush()
            streams = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,start_time,duration_ts",
                                      "-of", "csv=p=0", file.name], capture_output=True, check=True, text=True)
            self.assertIn("aac", streams.stdout)
            self.assertEqual(streams.stderr, "")
            gaps = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "packet=pts",
                                   "-of", "csv=p=0", file.name], capture_output=True, check=True, text=True).stdout.split()
            times = [int(t.strip(",")) for t in gaps]
            self.assertEqual({b - a for a, b in zip(times, times[1:])}, {64}, "the sound has holes")
            start, end = pieces[0].start, pieces[-1].start + pieces[-1].length
            self.assertLessEqual(times[0], start)
            self.assertGreaterEqual(times[-1] + 64, end - 64)
            loud = subprocess.run(["ffmpeg", "-v", "error", "-copyts", "-i", file.name, "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le", "-"],
                                  capture_output=True, check=True).stdout
        samples = memoryview(loud).cast("h")
        heard = [i for i in range(0, len(samples) - 80, 80) if max(samples[i:i + 80]) > 1500]
        self.assertAlmostEqual(times[0] + heard[0] / 8, 12 * 3_600_000 + 10_000, delta=60)
        self.assertAlmostEqual(times[0] + heard[-1] / 8, 12 * 3_600_000 + 11_000, delta=80)

    def test_a_stall_moves_neither_the_time_nor_the_sound(self):
        archive = self.record(make_video("[1]nullsink;[y]null", 60), stall=(12_000, 27_000))
        noon = 12 * 3_600_000
        self.assertEqual(len(archive.ranges(DAY)), 1, "the recording has holes")
        pieces = archive.select(DAY, 0, 86_400_000)
        self.assertAlmostEqual(pieces[-1].start + pieces[-1].length, noon + 56_000, delta=300)
        with open(archive.root / DAY / pieces[0].file, "rb") as f:
            header, data = f.read(pieces[0].header), f.read()
        self.assertIn(b"mp4a", header)
        self.assertEqual(data.count(b"moof"), 2 * len(pieces), "a piece has no sound")
        times = self.sound_times(b"".join(archive.read(DAY, pieces)))
        self.assertEqual({b - a for a, b in zip(times, times[1:])}, {64}, "the sound has holes")

    def test_a_piece_without_sound_gets_silence(self):
        archive = self.record(make_video("[1]nullsink;[y]null", 14))
        first = archive.select(DAY, 0, 86_400_000)[0]
        with open(archive.root / DAY / first.file, "rb") as f:
            header = f.read(first.header)
            f.seek(first.offset)
            piece = f.read(first.size)
        self.assertEqual(recorder.mp4.with_sound(header, piece, first.start, first.length), piece)
        mute = piece[:piece.index(b"moof", 8) - 4]
        whole = header + recorder.mp4.with_sound(header, mute, first.start, first.length)
        times = self.sound_times(whole)
        self.assertEqual(times[0], first.start)
        self.assertGreaterEqual(times[-1] + 64, first.start + first.length)
        heard = subprocess.run(["ffmpeg", "-v", "error", "-i", "-", "-vn", "-f", "s16le", "-"], input=whole, capture_output=True, check=True)
        self.assertEqual(heard.stderr, b"")
        self.assertEqual(max(memoryview(heard.stdout).cast("h")), 0)

    def sound_times(self, video):
        shown = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "packet=pts", "-of", "csv=p=0", "-"],
                               input=video, capture_output=True, check=True)
        self.assertEqual(shown.stderr, b"")
        return [int(t.strip(b",")) for t in shown.stdout.split()]

    def test_archive_survives_a_restart(self):
        archive = self.record(make_video("[1]nullsink;[y]null", 14))
        day = archive.days()[0]
        again = Archive(archive.root)
        self.assertEqual(again.ranges(day), archive.ranges(day))
        pieces = again.select(day, 43_205_000, 43_209_000)
        video = b"".join(again.read(day, pieces))
        shown = subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v", "-show_entries", "stream=nb_read_frames",
                                "-of", "csv=p=0", "-"], input=video, capture_output=True, check=True)
        self.assertEqual(int(shown.stdout), 50 * len(pieces))
        self.assertEqual(shown.stderr, b"")


if __name__ == "__main__":
    unittest.main()
