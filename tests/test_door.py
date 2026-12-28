import json
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
from door import ALTOGETHER, PER_ADDRESS, Door  # noqa: E402


class DoorTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = pathlib.Path(folder.name) / "auth.json"
        self.door = Door(self.path, {"owner": "the-owner-link"})

    def test_nobody_enters_before_a_password_is_set(self):
        self.assertIsNone(self.door.enter("", "1.1.1.1", ""))
        self.assertFalse(self.door.knows(""))
        self.assertTrue(self.door.knows("the-owner-link"))

    def test_a_device_is_remembered_and_the_password_is_not_stored(self):
        self.assertIsNone(self.door.set_password("ёлка-2027"))
        token = self.door.enter("ёлка-2027", "1.1.1.1", "phone")
        again = Door(self.path, {})
        self.assertTrue(again.knows(token))
        self.assertFalse(again.knows(token + "x"))
        self.assertFalse(again.is_owner(token))
        kept = self.path.read_text(encoding="utf-8")
        self.assertNotIn("ёлка", kept)
        self.assertNotIn(token, kept)
        self.assertEqual(len(json.loads(kept)["devices"]), 1)

    def test_weak_passwords_are_refused_and_a_new_one_signs_everyone_out(self):
        for weak in ("12345", "123456", "Qwerty", "aaaaaaaa", ""):
            self.assertIsNotNone(self.door.set_password(weak), weak)
        self.door.set_password("ёлка-2027")
        token = self.door.enter("ёлка-2027", "1.1.1.1", "phone")
        self.door.set_password("ёлка-2028")
        self.assertFalse(self.door.knows(token))
        self.assertIsNone(self.door.enter("ёлка-2027", "1.1.1.1", "phone"))

    def test_guessing_is_stopped(self):
        self.door.set_password("ёлка-2027")
        for _ in range(PER_ADDRESS[0]):
            self.assertFalse(self.door.must_wait("2.2.2.2"))
            self.assertIsNone(self.door.enter("wrong", "2.2.2.2", ""))
        self.assertTrue(self.door.must_wait("2.2.2.2"))
        self.assertFalse(self.door.must_wait("3.3.3.3"))
        self.door._wrong.extend((self.door._wrong[-1][0], str(i)) for i in range(ALTOGETHER[0]))
        self.assertTrue(self.door.must_wait("3.3.3.3"))


if __name__ == "__main__":
    unittest.main()
