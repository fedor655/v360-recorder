"""Who may come in: one simple password for the family, remembered on every device.

Personal secret links from config.json are the owner's spare key: they work without
the password and are the only way to set a new one.
"""
import collections
import hashlib
import hmac
import json
import os
import secrets
import threading
import time

SHORTEST = 6
TOO_SIMPLE = {"123456", "1234567", "12345678", "123456789", "qwerty", "йцукен", "password", "пароль", "111111", "000000"}
PER_ADDRESS = 5, 600  # wrong tries from one address, and the seconds they count
ALTOGETHER = 40, 3600


def _digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _slow_hash(password, salt):
    return hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1).hex()


class Door:
    def __init__(self, path, people):
        self._path = path
        self._people = [token for token in people.values() if token]
        self._lock = threading.Lock()
        self._wrong = collections.deque(maxlen=1000)  # (time, address)
        self._data = {"password": None, "devices": {}}
        if path.exists():
            self._data.update(json.loads(path.read_text(encoding="utf-8")))

    @property
    def has_password(self):
        return self._data["password"] is not None

    def is_owner(self, token):
        return any(hmac.compare_digest(token.encode(), own.encode()) for own in self._people)

    def knows(self, token):
        return bool(token) and (self.is_owner(token) or _digest(token) in self._data["devices"])

    def must_wait(self, address):
        now = time.time()
        with self._lock:
            here = sum(a == address and now - t < PER_ADDRESS[1] for t, a in self._wrong)
            all_ = sum(now - t < ALTOGETHER[1] for t, _ in self._wrong)
        return here >= PER_ADDRESS[0] or all_ >= ALTOGETHER[0]

    def enter(self, password, address, device):
        """Return a token for this device, or None if the password is wrong."""
        kept = self._data["password"]
        if not kept or not hmac.compare_digest(_slow_hash(password, kept["salt"]), kept["hash"]):
            with self._lock:
                self._wrong.append((time.time(), address))
            return None
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._data["devices"][_digest(token)] = {"since": int(time.time()), "device": device[:120]}
            self._save()
        return token

    def set_password(self, password):
        """Returns what is wrong with the password, or None when it is set. Everyone has to enter it anew."""
        if len(password) < SHORTEST:
            return f"Нужно хотя бы {SHORTEST} знаков"
        if password.lower() in TOO_SIMPLE or len(set(password)) < 3:
            return "Этот пароль угадают первым, придумай другой"
        salt = secrets.token_hex(16)
        with self._lock:
            self._data = {"password": {"salt": salt, "hash": _slow_hash(password, salt)}, "devices": {}}
            self._wrong.clear()
            self._save()
        return None

    def _save(self):
        new = self._path.with_suffix(".new")
        with os.fdopen(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
            json.dump(self._data, f, ensure_ascii=False, indent=2)
        os.replace(new, self._path)
