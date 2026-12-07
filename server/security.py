"""Passwords, sessions, rate limits and per-account encryption."""
import base64
import hashlib
import hmac
import os
import re
import secrets
import shutil
import threading
import time
import uuid
from collections import defaultdict, deque
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .config import DATA_DIR

# ---------- passwords (scrypt, memory-hard, from Python's standard library) ----------
_N, _R, _P = 2 ** 15, 8, 1
_MAXMEM = 64 * 1024 * 1024
COMMON_PASSWORDS = {
    "password", "password1", "password123", "1234567890", "12345678910", "qwertyuiop",
    "iloveyou12", "welcome123", "abcdefghij", "0123456789", "letmein123", "admin12345",
}
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,}$")


def hash_password(pw: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.scrypt(pw.encode(), salt=salt, n=_N, r=_R, p=_P, maxmem=_MAXMEM, dklen=32)
    return "scrypt${}${}${}${}${}".format(
        _N, _R, _P, base64.b64encode(salt).decode(), base64.b64encode(dk).decode())


def verify_password(pw: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, dk = stored.split("$")
        got = hashlib.scrypt(pw.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r),
                             p=int(p), maxmem=_MAXMEM, dklen=32)
        return hmac.compare_digest(got, base64.b64decode(dk))
    except Exception:
        return False


# Used when the email doesn't exist, so a wrong email takes as long as a wrong password
DUMMY_HASH = hash_password(secrets.token_hex(16))


def password_problem(pw: str, email: str) -> str | None:
    if not isinstance(pw, str) or len(pw) < 10:
        return "Password must be at least 10 characters."
    if len(pw) > 128:
        return "Password is too long (max 128)."
    if pw.lower() in COMMON_PASSWORDS or pw.lower() == email.lower() or len(set(pw)) < 4:
        return "That password is too easy to guess. Try a short sentence."
    return None


def normalize_email(email) -> str | None:
    if not isinstance(email, str):
        return None
    email = email.strip().lower()
    return email if len(email) <= 254 and EMAIL_RE.match(email) else None


# ---------- sessions ----------
def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    # only the hash is stored, so a leaked database can't be used to log in
    return hashlib.sha256(token.encode()).hexdigest()


# ---------- rate limiting (in memory, per process) ----------
class RateLimiter:
    def __init__(self):
        self._hits = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str, limit: int, window: float) -> bool:
        now = time.monotonic()
        with self._lock:
            q = self._hits[key]
            while q and now - q[0] > window:
                q.popleft()
            if len(q) >= limit:
                return False
            q.append(now)
            if len(self._hits) > 50000:  # don't grow forever
                self._hits.clear()
            return True


limiter = RateLimiter()


# ---------- encryption at rest, one key per account ----------
class Vault:
    """Every voice file is encrypted with a key derived from the master key AND the account id.
    A file copied into another account's folder cannot be decrypted by that account."""

    def __init__(self):
        key_path = DATA_DIR / "master.key"
        if not key_path.exists():
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(secrets.token_bytes(32))
        self._master = key_path.read_bytes()
        if len(self._master) != 32:
            raise RuntimeError("data/master.key is damaged")

    def _fernet(self, user_id: str) -> Fernet:
        k = HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
                 info=b"own-voice/user/" + user_id.encode()).derive(self._master)
        return Fernet(base64.urlsafe_b64encode(k))

    def encrypt(self, user_id: str, data: bytes) -> bytes:
        return self._fernet(user_id).encrypt(data)

    def decrypt(self, user_id: str, blob: bytes) -> bytes:
        return self._fernet(user_id).decrypt(blob)

    # files live in data/users/<account-id>/<server-made name>; nothing comes from the client
    @staticmethod
    def user_dir(user_id: str) -> Path:
        if str(uuid.UUID(user_id)) != user_id:
            raise ValueError("bad user id")
        return DATA_DIR / "users" / user_id

    @staticmethod
    def _safe_name(name: str) -> str:
        if not re.fullmatch(r"[a-z]+/[a-z0-9_]+\.enc", name):
            raise ValueError("bad file name")
        return name

    def write(self, user_id: str, name: str, data: bytes):
        path = self.user_dir(user_id) / self._safe_name(name)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(self.encrypt(user_id, data))
        os.replace(tmp, path)

    def read(self, user_id: str, name: str) -> bytes | None:
        path = self.user_dir(user_id) / self._safe_name(name)
        if not path.exists():
            return None
        try:
            return self.decrypt(user_id, path.read_bytes())
        except InvalidToken:
            return None

    def delete(self, user_id: str, name: str):
        path = self.user_dir(user_id) / self._safe_name(name)
        path.unlink(missing_ok=True)

    def wipe_folder(self, user_id: str, folder: str):
        if not re.fullmatch(r"[a-z]+", folder):
            raise ValueError("bad folder")
        shutil.rmtree(self.user_dir(user_id) / folder, ignore_errors=True)

    def wipe_user(self, user_id: str):
        shutil.rmtree(self.user_dir(user_id), ignore_errors=True)