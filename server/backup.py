"""Backup and restore of one account's voice, phrases, recent sentences and word corrections.

The backup is ONE file, locked with a password the patient chooses:
    b"OWNVOICE-BACKUP-1\\n" + salt(16) + nonce(12) + AES-256-GCM( zip )
The key comes from the password through scrypt, so the file is useless without it, and any
change to the file makes it fail to open. Login details (email, password) are never included.
Restoring puts everything into the account that is logged in, replacing what it had.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import time
import uuid
import zipfile

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import db

MAGIC = b"OWNVOICE-BACKUP-1\n"
MAX_FILES = 3000
MAX_TOTAL = 400 * 1024 * 1024          # uncompressed bytes inside one backup
NAME_RE = re.compile(r"^[a-z]+/[a-z0-9_]+\.enc$")
KEEP_FOLDERS = ("voice", "recent", "words")      # copied as they are (clips/phrases are renumbered)


class BackupError(Exception):
    pass


def _key(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2 ** 15, r=8, p=1,
                          maxmem=64 * 1024 * 1024, dklen=32)


def _lock(password: str, plain: bytes) -> bytes:
    salt, nonce = os.urandom(16), os.urandom(12)
    return MAGIC + salt + nonce + AESGCM(_key(password, salt)).encrypt(nonce, plain, MAGIC)


def _unlock(password: str, blob: bytes) -> bytes:
    if not blob.startswith(MAGIC) or len(blob) < len(MAGIC) + 28 + 16:
        raise BackupError("That isn't an Own Voice backup file.")
    salt = blob[len(MAGIC):len(MAGIC) + 16]
    nonce = blob[len(MAGIC) + 16:len(MAGIC) + 28]
    try:
        return AESGCM(_key(password, salt)).decrypt(nonce, blob[len(MAGIC) + 28:], MAGIC)
    except InvalidTag:
        raise BackupError("Wrong backup password, or the file is damaged.")


# ------------------------------------------------------------------ export
def build(vault, uid: str, password: str, phrase_cache_name) -> bytes:
    with db.connect() as c:
        v = c.execute("SELECT * FROM voices WHERE user_id = ?", (uid,)).fetchone()
        clips = c.execute("SELECT id, created_at, seconds, transcript FROM clips WHERE user_id = ?",
                          (uid,)).fetchall()
        phrases = c.execute("SELECT p.id, p.text, p.grp, a.seconds FROM phrases p LEFT JOIN phrase_audio a "
                            "ON a.phrase_id = p.id WHERE p.user_id = ? ORDER BY p.id", (uid,)).fetchall()
    if not v:
        raise BackupError("There's nothing to back up yet.")
    manifest = {
        "format": 1, "made": time.time(),
        "voice": {"speaker_name": v["speaker_name"], "relation": v["relation"], "consent_at": v["consent_at"],
                  "ready": v["ready"], "version": v["version"],
                  "words": vault.decrypt(uid, v["ref_transcript"]).decode() if v["ref_transcript"] else None},
        "clips": [], "phrases": [],
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        for i, cl in enumerate(clips):
            wav = vault.read(uid, f"clips/c{cl['id']}.enc")
            if not wav:
                continue
            z.writestr(f"clips/{i}.wav", wav)
            manifest["clips"].append({"n": i, "created_at": cl["created_at"], "seconds": cl["seconds"],
                                      "words": vault.decrypt(uid, cl["transcript"]).decode() if cl["transcript"] else None})
        for i, p in enumerate(phrases):
            item = {"n": i, "text": p["text"], "grp": p["grp"], "reviewed": None, "cached": False}
            if p["seconds"] is not None:
                wav = vault.read(uid, f"phraseaudio/p{p['id']}.enc")
                if wav:
                    z.writestr(f"phrases/{i}.wav", wav)
                    item["reviewed"] = p["seconds"]
            cached = vault.read(uid, phrase_cache_name(uid, v["version"], p["text"]))
            if cached:
                z.writestr(f"phrasecache/{i}.wav", cached)
                item["cached"] = True
            manifest["phrases"].append(item)
        root = vault.user_dir(uid)
        for folder in KEEP_FOLDERS:
            d = root / folder
            if d.is_dir():
                for f in sorted(d.glob("*.enc")):
                    data = vault.read(uid, f"{folder}/{f.name}")
                    if data is not None:
                        z.writestr(f"files/{folder}/{f.name}", data)
        z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
    return _lock(password, buf.getvalue())


# ------------------------------------------------------------------ import
def _read_zip(plain: bytes) -> tuple[dict, dict[str, bytes]]:
    try:
        z = zipfile.ZipFile(io.BytesIO(plain))
    except zipfile.BadZipFile:
        raise BackupError("The backup file is damaged.")
    infos = z.infolist()
    if len(infos) > MAX_FILES or sum(i.file_size for i in infos) > MAX_TOTAL:
        raise BackupError("The backup file is too big.")
    files = {}
    for info in infos:
        name = info.filename
        if not (name == "manifest.json" or re.fullmatch(r"(clips|phrases|phrasecache)/\d{1,5}\.wav", name)
                or (name.startswith("files/") and NAME_RE.match(name[6:])
                    and name[6:].split("/")[0] in KEEP_FOLDERS)):
            continue                                   # anything unexpected is ignored
        files[name] = z.read(info)
    try:
        manifest = json.loads(files.pop("manifest.json").decode("utf-8"))
        assert manifest.get("format") == 1 and isinstance(manifest.get("voice"), dict)
    except Exception:
        raise BackupError("The backup file is damaged.")
    return manifest, files


def restore(vault, uid: str, password: str, blob: bytes, phrase_cache_name, max_phrases: int) -> dict:
    manifest, files = _read_zip(_unlock(password, blob))
    voice = manifest["voice"]
    if not isinstance(voice.get("speaker_name"), str) or voice.get("relation") not in (
            "self", "family_with_permission", "guardian"):
        raise BackupError("The backup file is damaged.")
    version = int(voice.get("version") or 0)

    # 1. clear what this account had
    for folder in ("clips", "voice", "cache", "pending", "phraseaudio", "recent", "words"):
        vault.wipe_folder(uid, folder)
    with db.connect() as c:
        for table in ("clips", "phrase_candidates", "phrase_audio", "phrases", "voices"):
            c.execute(f"DELETE FROM {table} WHERE user_id = ?", (uid,))

    def seal(text):
        return vault.encrypt(uid, str(text)[:2000].encode()) if text else None

    # 2. put the backup in, renumbering clips and phrases for this account
    counts = {"clips": 0, "phrases": 0, "ready_phrases": 0}
    with db.connect() as c:
        c.execute("INSERT INTO voices(user_id, speaker_name, relation, consent_at, ready, version, ref_transcript) "
                  "VALUES (?,?,?,?,?,?,?)",
                  (uid, voice["speaker_name"][:80], voice["relation"], float(voice.get("consent_at") or time.time()),
                   1 if voice.get("ready") else 0, version, seal(voice.get("words"))))
        for cl in manifest.get("clips", [])[:200]:
            wav = files.get(f"clips/{int(cl['n'])}.wav")
            if not wav or wav[:4] != b"RIFF":
                continue
            cid = uuid.uuid4().hex
            vault.write(uid, f"clips/c{cid}.enc", wav)
            c.execute("INSERT INTO clips(id, user_id, created_at, seconds, transcript) VALUES (?,?,?,?,?)",
                      (cid, uid, float(cl.get("created_at") or time.time()), float(cl["seconds"]), seal(cl.get("words"))))
            counts["clips"] += 1
        for p in manifest.get("phrases", [])[:max_phrases]:
            text = " ".join(str(p.get("text", "")).split())[:200]
            if not text:
                continue
            grp = p.get("grp") if p.get("grp") in ("", "talk", "food", "feel", "family", "out") else ""
            pid = c.execute("INSERT INTO phrases(user_id, text, grp) VALUES (?,?,?)", (uid, text, grp)).lastrowid
            counts["phrases"] += 1
            wav = files.get(f"phrases/{int(p['n'])}.wav")
            if p.get("reviewed") is not None and wav and wav[:4] == b"RIFF":
                vault.write(uid, f"phraseaudio/p{pid}.enc", wav)
                c.execute("INSERT INTO phrase_audio(phrase_id, user_id, seconds) VALUES (?,?,?)",
                          (pid, uid, float(p["reviewed"])))
                counts["ready_phrases"] += 1
            cached = files.get(f"phrasecache/{int(p['n'])}.wav")
            if p.get("cached") and cached and cached[:4] == b"RIFF":
                vault.write(uid, phrase_cache_name(uid, version, text), cached)
    for name, data in files.items():
        if name.startswith("files/"):
            vault.write(uid, name[6:], data)
    return counts
