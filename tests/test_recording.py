"""The whole path from camera frames to archive, events and stills, on made-up video.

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
from camera import Frame  # noqa: E402
from motion import Motion, make_still  # noqa: E402
from ppcs import PpcsError  # noqa: E402

STEP = 80  # ms between frames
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


class FakeCamera:
    def __init__(self, video, clock):
        self.video, self.clock, self.sent = video, clock, 0

    def read_frame(self):
        if self.sent == len(self.video):
            raise PpcsError("the end")
        if self.sent % 100 == 99:
            time.sleep(0.15)  # let the motion decoder keep up
        self.clock.now = NOON + self.sent * STEP
        frame = Frame(1, 5_000_000 + self.sent * STEP, self.sent, 1, recorder.H264, self.video[self.sent])
        self.sent += 1
        return frame


class RecordingTest(unittest.TestCase):
    def record(self, video):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        archive = Archive(pathlib.Path(folder.name))
        motion = Motion(archive)
        clock = types.SimpleNamespace(now=NOON)
        real, recorder.time = recorder.time, types.SimpleNamespace(time=lambda: clock.now / 1000)
        try:
            with self.assertRaises(PpcsError):
                recorder.Recorder({}, archive, recorder.Live(), motion)._read(FakeCamera(video, clock), 1280, 720)
        finally:
            recorder.time = real
        run = motion._run
        motion.stop()
        run._decoder.wait(20)
        time.sleep(1)  # the still is made after the decoder ends
        return archive

    def test_passer_by_is_noticed_once(self):
        archive = self.record(make_video("[y][1]overlay=x=(t-10)*110:y=300:enable='between(t,10,20)'", 40))
        day = "2026-01-15"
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
        self.assertEqual(archive.events("2026-01-15"), [])

    def test_archive_survives_a_restart(self):
        archive = self.record(make_video("[1]nullsink;[y]null", 14))
        day = archive.days()[0]
        again = Archive(archive.root)
        self.assertEqual(again.ranges(day), archive.ranges(day))
        pieces = again.select(day, 43_205_000, 43_209_000)
        video = b"".join(again.read(day, pieces))
        shown = subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-show_entries", "stream=nb_read_frames",
                                "-of", "csv=p=0", "-"], input=video, capture_output=True, check=True)
        self.assertEqual(int(shown.stdout), 50 * len(pieces))
        self.assertEqual(shown.stderr, b"")


if __name__ == "__main__":
    unittest.main()
