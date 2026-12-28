import pathlib
import sys
import threading
import time
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
from camera import VOICE_PACKET, VOICE_STEP  # noqa: E402
from ppcs import PpcsError  # noqa: E402
from voice import Busy, Voice  # noqa: E402


class FakeCamera:
    def __init__(self, takes=True):
        self.takes, self.heard, self.times, self.log = takes, b"", [], []

    def start_voice(self):
        self.log.append("start")
        if not self.takes:
            raise PpcsError("no")

    def send_voice(self, packet):
        self.heard += packet
        self.times.append(time.monotonic())

    def stop_voice(self):
        self.log.append("stop")


def wait_for_end():
    for thread in threading.enumerate():
        if thread.name == "voice":
            thread.join(5)


class VoiceTest(unittest.TestCase):
    def test_uneven_pieces_come_out_whole_and_evenly(self):
        camera, voice = FakeCamera(), Voice()
        speech = bytes(i * 7 % 251 for i in range(VOICE_PACKET * 20 + 100))
        for start in range(0, len(speech), 1600):  # 200 ms pieces, some of them late
            voice.add(camera, "a", speech[start:start + 1600])
            time.sleep(0.2 if start % 3200 else 0.26)
        voice.end("a")
        wait_for_end()
        self.assertEqual(camera.heard, speech.ljust(VOICE_PACKET * 21, b"\xd5"))
        self.assertEqual(camera.log, ["start", "stop"])
        steps = [b - a for a, b in zip(camera.times, camera.times[1:])]
        self.assertGreater(min(steps), VOICE_STEP * 0.45, "packets came in a burst")
        self.assertAlmostEqual(sum(steps) / len(steps), VOICE_STEP, delta=0.03)

    def test_forgotten_talk_ends_by_itself(self):
        camera, voice = FakeCamera(), Voice()
        voice.add(camera, "a", bytes(VOICE_PACKET * 5))
        wait_for_end()
        self.assertEqual(camera.log, ["start", "stop"])

    def test_one_at_a_time_and_refusal_is_reported(self):
        camera, voice = FakeCamera(), Voice()
        voice.add(camera, "a", bytes(VOICE_PACKET * 5))
        with self.assertRaises(Busy):
            voice.add(camera, "b", bytes(VOICE_PACKET))
        voice.end("a")
        wait_for_end()
        deaf = FakeCamera(takes=False)
        voice.add(deaf, "b", bytes(VOICE_PACKET))
        time.sleep(0.2)
        self.assertFalse(voice.add(deaf, "b", bytes(VOICE_PACKET)))
        wait_for_end()
        self.assertEqual(deaf.heard, b"")


if __name__ == "__main__":
    unittest.main()
