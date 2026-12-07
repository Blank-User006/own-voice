"""Recent sentences: the last few sentences each account spoke, kept so they play again instantly.

Everything is kept inside that account's encrypted folder (recent/index.enc and one audio file
per sentence), never in the database and never in the log. The patient can turn it off, which
also deletes what was kept, or remove single sentences.
"""
from __future__ import annotations

import json
import re
import secrets
import threading
import time

from . import audio

MAX_RECENT = 30
INDEX = "recent/index.enc"
ID_RE = re.compile(r"^[a-f0-9]{16}$")


class Recents:
    def __init__(self, vault):
        self.vault = vault
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    def _lock(self, uid: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(uid, threading.Lock())

    # ---- index ----
    def _load(self, uid: str) -> dict:
        raw = self.vault.read(uid, INDEX)
        if raw:
            try:
                data = json.loads(raw.decode("utf-8"))
                if isinstance(data.get("items"), list):
                    return {"on": bool(data.get("on", True)), "items": data["items"]}
            except Exception:
                pass
        return {"on": True, "items": []}            # on by default

    def _save(self, uid: str, data: dict):
        self.vault.write(uid, INDEX, json.dumps(data, ensure_ascii=False).encode("utf-8"))

    @staticmethod
    def _audio_name(rid: str) -> str:
        return f"recent/r{rid}.enc"

    # ---- public ----
    def listing(self, uid: str, version: int) -> dict:
        data = self._load(uid)
        items = [{k: it[k] for k in ("id", "text", "seconds", "at")}
                 for it in data["items"] if it.get("version") == version]
        return {"on": data["on"], "items": items}

    def add(self, uid: str, text: str, wav: bytes, version: int):
        with self._lock(uid):
            data = self._load(uid)
            if not data["on"]:
                return
            for it in [i for i in data["items"] if i["text"] == text]:   # same sentence: replace it
                data["items"].remove(it)
                self.vault.delete(uid, self._audio_name(it["id"]))
            rid = secrets.token_hex(8)
            self.vault.write(uid, self._audio_name(rid), wav)
            data["items"].insert(0, {"id": rid, "text": text, "version": version,
                                     "seconds": round(audio.wav_seconds(wav), 1), "at": time.time()})
            for old in data["items"][MAX_RECENT:]:
                self.vault.delete(uid, self._audio_name(old["id"]))
            data["items"] = data["items"][:MAX_RECENT]
            self._save(uid, data)

    def find(self, uid: str, text: str, version: int) -> bytes | None:
        """Audio for a sentence spoken before with the current voice; moves it to the top."""
        with self._lock(uid):
            data = self._load(uid)
            for it in data["items"]:
                if it["text"] == text and it.get("version") == version:
                    wav = self.vault.read(uid, self._audio_name(it["id"]))
                    if wav:
                        data["items"].remove(it)
                        it["at"] = time.time()
                        data["items"].insert(0, it)
                        self._save(uid, data)
                    return wav
        return None

    def get(self, uid: str, rid: str) -> tuple[dict, bytes] | None:
        if not ID_RE.match(rid):
            return None
        for it in self._load(uid)["items"]:
            if it["id"] == rid:
                wav = self.vault.read(uid, self._audio_name(rid))
                return (it, wav) if wav else None
        return None

    def remove(self, uid: str, rid: str) -> bool:
        if not ID_RE.match(rid):
            return False
        with self._lock(uid):
            data = self._load(uid)
            hit = [i for i in data["items"] if i["id"] == rid]
            if not hit:
                return False
            data["items"].remove(hit[0])
            self.vault.delete(uid, self._audio_name(rid))
            self._save(uid, data)
            return True

    def set_on(self, uid: str, on: bool):
        with self._lock(uid):
            if not on:                                       # turning it off deletes what was kept
                self.vault.wipe_folder(uid, "recent")
            self._save(uid, {"on": on, "items": [] if not on else self._load(uid)["items"]})

    def clear(self, uid: str):
        with self._lock(uid):
            on = self._load(uid)["on"]
            self.vault.wipe_folder(uid, "recent")
            self._save(uid, {"on": on, "items": []})
