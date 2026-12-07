"""Checks backup and restore: locked file, passwords, moving everything to another account.

Run from the project folder:   python tests/backup_test.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import security_test  # noqa: E402
from security_test import Client, check, results, make_audio  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
security_test.PORT = 8768
security_test.BASE = BASE = "http://127.0.0.1:8768"
PW = "mango tea at five"
BPW = "blue kite on sunday"


def main():
    data_dir = Path(tempfile.mkdtemp(prefix="ownvoice-backup-"))
    env = dict(os.environ, OWNVOICE_DATA_DIR=str(data_dir), OWNVOICE_ENGINE="testslow",
               OWNVOICE_TESTSLOW_SECONDS="1", OWNVOICE_XLIT="fake")
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "server.app:app", "--port", "8768",
                               "--log-level", "warning"], cwd=ROOT, env=env)
    try:
        for _ in range(50):
            try:
                urllib.request.urlopen(BASE + "/", timeout=1)
                break
            except Exception:
                time.sleep(0.2)
        run()
    finally:
        server.terminate()
        server.wait()
        shutil.rmtree(data_dir, ignore_errors=True)
    failed = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    sys.exit(1 if failed else 0)


def restore(client, blob, bpw=BPW, pw=PW):
    boundary = uuid.uuid4().hex
    parts = b""
    for name, value in (("backup_password", bpw), ("password", pw)):
        parts += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n").encode()
    parts += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"b.ovbackup\"\r\n"
              f"Content-Type: application/octet-stream\r\n\r\n").encode() + blob + f"\r\n--{boundary}--\r\n".encode()
    return client.req("POST", "/api/backup/restore", raw=parts, ctype=f"multipart/form-data; boundary={boundary}")


def say(client, text):
    s, h, body = client.req("POST", "/api/speak", {"text": text})
    if s == 202:
        job = json.loads(body)["job"]
        for _ in range(60):
            s, h, body = client.req("GET", f"/api/speak/jobs/{job}")
            if h.get("Content-Type", "").startswith("audio"):
                return body
            time.sleep(0.2)
    return body


def run():
    a, b, anon = Client(), Client(), Client()
    a.req("POST", "/api/signup", {"email": "a@x.com", "password": PW})
    b.req("POST", "/api/signup", {"email": "b@x.com", "password": PW})
    check("nothing to back up before a voice exists",
          a.req("POST", "/api/backup/export", {"password": PW, "backup_password": BPW})[0] == 409)
    a.req("POST", "/api/voice/consent", {"speaker_name": "Amma", "relation": "self", "agree": True})
    clip = json.loads(a.upload("/api/clips", "v.m4a", make_audio(8))[2])["id"]
    a.req("POST", f"/api/clips/{clip}/words", {"words": "இன்னிக்கு காலைல நா கோவில் போனேன்"})
    a.req("POST", "/api/voice/build", {})
    say(a, "நான் நல்லா இருக்கேன்")
    a.req("POST", "/api/phrases/keep-last", {})              # a reviewed, instant phrase
    say(a, "மழை வருது")                                         # stays in Recent sentences
    a.req("POST", "/api/convert/remember", {"lang": "ta", "pairs": [["night", "நைட்டு"]]})
    first = json.loads(a.req("GET", "/api/phrases")[2])[0]["id"]
    a.req("POST", f"/api/phrases/{first}/group", {"grp": "family"})

    check("backup needs a login", anon.req("POST", "/api/backup/export", {})[0] == 401)
    check("backup needs the app header (CSRF)",
          a.req("POST", "/api/backup/export", {"password": PW, "backup_password": BPW}, app_header=False)[0] == 403)
    check("wrong login password refused",
          a.req("POST", "/api/backup/export", {"password": "wrong password!", "backup_password": BPW})[0] == 401)
    check("short backup password refused",
          a.req("POST", "/api/backup/export", {"password": PW, "backup_password": "short"})[0] == 400)
    s, h, blob = a.req("POST", "/api/backup/export", {"password": PW, "backup_password": BPW})
    check("backup downloads as a file", s == 200 and "attachment" in h.get("Content-Disposition", "")
          and blob.startswith(b"OWNVOICE-BACKUP-1\n"))
    check("backup file is locked (no readable text or audio inside)",
          "நல்லா".encode() not in blob and "மழை".encode() not in blob and b"RIFF" not in blob
          and b"Amma" not in blob and b"a@x.com" not in blob)

    check("restore needs the login password", restore(b, blob, pw="wrong password!")[0] == 401)
    s, _, body = restore(b, blob, bpw="wrong backup pw")
    check("wrong backup password refused", s == 422 and b"Wrong backup password" in body)
    bad = bytearray(blob); bad[-40] ^= 1
    check("a changed (tampered) file is refused", restore(b, bytes(bad))[0] == 422)
    check("a random file is refused", restore(b, b"PK\x03\x04 not a backup")[0] == 422)
    check("nothing changed after failed restores", json.loads(b.req("GET", "/api/me")[2])["voice_ready"] is False)

    s, _, body = restore(b, blob)
    counts = json.loads(body) if s == 200 else {}
    check("restore works", s == 200 and counts.get("clips") == 1 and counts.get("ready_phrases") == 1)
    me = json.loads(b.req("GET", "/api/me")[2])
    check("voice is ready in the new account", me["voice_ready"] and me["voice_has_words"]
          and me["speaker_name"] == "Amma")
    t = time.time()
    s, h, body = b.req("POST", "/api/speak", {"text": "நான் நல்லா இருக்கேன்"})
    check("restored quick phrase plays instantly", s == 200 and body[:4] == b"RIFF" and time.time() - t < 1)
    rec = json.loads(b.req("GET", "/api/recent")[2])
    check("recent sentences came across", any(i["text"] == "மழை வருது" for i in rec["items"]))
    t = time.time()
    s, _, body = b.req("POST", "/api/speak", {"text": "மழை வருது"})
    check("a restored recent sentence plays instantly", s == 200 and body[:4] == b"RIFF" and time.time() - t < 1)
    w = [x for x in json.loads(b.req("POST", "/api/convert", {"text": "night"})[2])["pieces"] if "src" in x]
    check("word corrections came across", w[0]["options"][0] == "நைட்டு")
    check("phrase groups came across", json.loads(b.req("GET", "/api/phrases")[2])[0]["grp"] == "family")
    clips = json.loads(b.req("GET", "/api/clips")[2])
    s, _, body = b.req("GET", f"/api/clips/{clips[0]['id']}/audio") if clips else (0, None, b"")
    check("restored recording plays", s == 200 and body[:4] == b"RIFF")
    check("original account still has everything",
          json.loads(a.req("GET", "/api/me")[2])["voice_ready"] and
          a.req("POST", "/api/speak", {"text": "நான் நல்லா இருக்கேன்"})[0] == 200)
    s, _, body = restore(b, blob)
    check("restoring twice doesn't double anything",
          s == 200 and len(json.loads(b.req("GET", "/api/phrases")[2])) ==
          len(json.loads(a.req("GET", "/api/phrases")[2])))


if __name__ == "__main__":
    main()
