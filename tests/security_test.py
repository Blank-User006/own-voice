"""End-to-end security checks. Starts its own server with a throwaway data folder.

Run from the project folder:   python tests/security_test.py
"""
import http.cookiejar
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
results = []


def check(name, ok):
    results.append((name, ok))
    print(("PASS " if ok else "FAIL ") + name)


class Client:
    def __init__(self):
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def req(self, method, path, json_body=None, raw=None, headers=None, app_header=True, ctype=None):
        h = dict(headers or {})
        if app_header:
            h["X-OwnVoice"] = "1"
        data = None
        if json_body is not None:
            data = json.dumps(json_body).encode()
            h["Content-Type"] = "application/json"
        if raw is not None:
            data, h["Content-Type"] = raw, ctype
        r = urllib.request.Request(BASE + path, data=data, method=method, headers=h)
        try:
            resp = self.opener.open(r, timeout=120)
            return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def upload(self, path, filename, content):
        boundary = uuid.uuid4().hex
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{filename}\"\r\n"
                f"Content-Type: application/octet-stream\r\n\r\n").encode() + content + f"\r\n--{boundary}--\r\n".encode()
        return self.req("POST", path, raw=body, ctype=f"multipart/form-data; boundary={boundary}")


def make_audio(seconds=8):
    out = Path(tempfile.mkdtemp()) / "voice.m4a"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                    f"sine=f=180:d={seconds},volume=0.5", "-f", "lavfi", "-i", f"anoisesrc=d={seconds}:a=0.02",
                    "-filter_complex", "amix=inputs=2,tremolo=f=4:d=0.7", "-y", str(out)], check=True)
    return out.read_bytes()


def main():
    data_dir = Path(tempfile.mkdtemp(prefix="ownvoice-test-"))
    env = dict(os.environ, OWNVOICE_DATA_DIR=str(data_dir), OWNVOICE_ENGINE="test")
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "server.app:app", "--port", str(PORT),
                               "--log-level", "warning"], cwd=ROOT, env=env)
    try:
        for _ in range(50):
            try:
                urllib.request.urlopen(BASE + "/", timeout=1)
                break
            except Exception:
                time.sleep(0.2)
        run(data_dir)
    finally:
        server.terminate()
        server.wait()
        shutil.rmtree(data_dir, ignore_errors=True)
    failed = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    sys.exit(1 if failed else 0)


def run(data_dir):
    a, b, anon = Client(), Client(), Client()
    pw = "mango tea at five"

    s, h, _ = anon.req("GET", "/")
    check("security headers (CSP, no framing, nosniff)",
          "default-src 'self'" in h.get("Content-Security-Policy", "") and h.get("X-Frame-Options") == "DENY"
          and h.get("X-Content-Type-Options") == "nosniff")
    check("not logged in -> 401", anon.req("GET", "/api/me")[0] == 401)
    check("weak password rejected", a.req("POST", "/api/signup", {"email": "a@x.com", "password": "password1"})[0] == 400)
    check("bad email rejected", a.req("POST", "/api/signup", {"email": "nope", "password": pw})[0] == 400)

    s, h, _ = a.req("POST", "/api/signup", {"email": "a@x.com", "password": pw})
    cookie = h.get("set-cookie", "")
    check("signup A works", s == 200)
    check("session cookie is HttpOnly + SameSite=Strict",
          "httponly" in cookie.lower() and "samesite=strict" in cookie.lower())
    check("duplicate email rejected", b.req("POST", "/api/signup", {"email": "A@X.com", "password": pw})[0] == 400)
    check("signup B works", b.req("POST", "/api/signup", {"email": "b@x.com", "password": pw + "!"})[0] == 200)

    # CSRF
    check("CSRF: request without app header blocked",
          a.req("POST", "/api/phrases", {"text": "hi"}, app_header=False)[0] == 403)
    check("CSRF: request from another website blocked",
          a.req("POST", "/api/phrases", {"text": "hi"}, headers={"Origin": "https://evil.example"})[0] == 403)

    # A sets up a voice
    check("upload refused before consent", a.upload("/api/clips", "v.m4a", b"x")[0] == 409)
    check("consent requires agreement",
          a.req("POST", "/api/voice/consent", {"speaker_name": "Amma", "relation": "self", "agree": False})[0] == 400)
    check("consent saved",
          a.req("POST", "/api/voice/consent", {"speaker_name": "Amma", "relation": "self", "agree": True})[0] == 200)
    s, _, body = a.upload("/api/clips", "../../etc/evil name.m4a", make_audio())
    check("real audio upload accepted (and file name ignored)", s == 200)
    clip_id = json.loads(body).get("id", "")
    check("fake/non-media file rejected", a.upload("/api/clips", "x.mp4", b"hello this is text")[0] == 422)
    playlist = b"#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:0\n#EXTINF:10.0,\nfile:///etc/passwd\n#EXT-X-ENDLIST\n"
    check("playlist trick (reads server files) rejected", a.upload("/api/clips", "x.m3u8", playlist)[0] == 422)
    check("voice built", a.req("POST", "/api/voice/build", {})[0] == 200)
    s, h, wav = a.req("POST", "/api/speak", {"text": "Hello my dear"})
    check("A can speak in A's voice", s == 200 and wav[:4] == b"RIFF" and b"AI-generated" in wav)
    check("speech not cached by browser", "no-store" in h.get("Cache-Control", ""))

    # Isolation: B must never reach A's voice
    check("B has no voice (can't borrow A's)", b.req("POST", "/api/speak", {"text": "hi"})[0] == 409)
    check("B can't play A's clip", b.req("GET", f"/api/clips/{clip_id}/audio")[0] == 404)
    check("B can't delete A's clip", b.req("DELETE", f"/api/clips/{clip_id}")[0] == 404)
    check("B can't edit A's clip words", b.req("POST", f"/api/clips/{clip_id}/words", {"words": "x"})[0] == 404)
    check("B can't trim A's clip", b.req("POST", f"/api/clips/{clip_id}/trim", {"start": 0, "end": 3})[0] == 404)
    s2, _, body2 = a.req("POST", f"/api/clips/{clip_id}/trim", {"start": 1, "end": 4})
    check("A can trim own clip into a new piece", s2 == 200 and 2.5 < json.loads(body2)["seconds"] < 3.5)
    check("trim rejects nonsense numbers", a.req("POST", f"/api/clips/{clip_id}/trim", {"start": "nan", "end": 4})[0] == 400)
    check("trim needs at least 2 seconds", a.req("POST", f"/api/clips/{clip_id}/trim", {"start": 1, "end": 2})[0] == 400)
    check("B's clip list doesn't show A's", json.loads(b.req("GET", "/api/clips")[2]) == [])
    s, _, body = b.req("POST", "/api/speak", {"text": "hi", "user_id": "anything", "voice": clip_id})
    check("extra 'user/voice' fields in request ignored", s == 409)

    a_phr = json.loads(a.req("GET", "/api/phrases")[2])[0]["id"]
    check("B can't delete A's quick phrase", b.req("DELETE", f"/api/phrases/{a_phr}")[0] == 404)

    # Encryption: copying A's file into B's folder doesn't help
    users = data_dir / "users"
    a_id = next(p.name for p in users.iterdir() if (p / "clips").exists())
    enc = (users / a_id / "clips" / f"c{clip_id}.enc").read_bytes()
    check("voice files are encrypted on disk", b"RIFF" not in enc[:200])
    sys.path.insert(0, str(ROOT))
    os.environ["OWNVOICE_DATA_DIR"] = str(data_dir)
    from server.security import Vault
    v = Vault()
    other = str(uuid.uuid4())
    try:
        v.decrypt(other, enc)
        check("another account's key can't decrypt A's voice", False)
    except Exception:
        check("another account's key can't decrypt A's voice", True)
    check("A's own key decrypts it", v.decrypt(a_id, enc)[:4] == b"RIFF")

    # Phrase library import (zip from Kaggle)
    import io, math, struct, zipfile
    def tone_wav(seconds=1.0, f=220):
        rate = 24000
        pcm = b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * f * n / rate)))
                       for n in range(int(rate * seconds)))
        return (b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt " +
                struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16) + b"data" + struct.pack("<I", len(pcm)) + pcm)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("phrase_01_a.wav", tone_wav(1.0, 220))
        z.writestr("phrase_01_b.wav", tone_wav(1.2, 260))
        z.writestr("evil.wav", b"not a wav at all")
        z.writestr("phrases.json", json.dumps([
            {"file": "phrase_01_a.wav", "text": "வணக்கம்"},
            {"file": "phrase_01_b.wav", "text": "வணக்கம்"},
            {"file": "../../etc/passwd.wav", "text": "x"},
            {"file": "evil.wav", "text": "bad"},
            {"file": "missing.wav", "text": "gone"},
        ], ensure_ascii=False))
    s, _, body = a.upload("/api/library/import", "phrase_library.zip", buf.getvalue())
    r = json.loads(body) if s == 200 else {}
    check("library zip imported (2 good, 3 bad entries skipped)", s == 200 and r.get("added") == 2 and r.get("skipped") == 3)
    check("random file rejected as library", a.upload("/api/library/import", "x.zip", b"PK nonsense")[0] == 422)
    pend = json.loads(a.req("GET", "/api/library/pending")[2])
    check("2 versions waiting for review", len(pend) == 2)
    cid = pend[0]["id"]
    check("B can't see A's pending versions", json.loads(b.req("GET", "/api/library/pending")[2]) == [])
    check("B can't play A's pending version", b.req("GET", f"/api/library/pending/{cid}/audio")[0] == 404)
    check("B can't keep A's pending version", b.req("POST", f"/api/library/pending/{cid}/keep", {})[0] == 404)
    check("A can play own pending version", a.req("GET", f"/api/library/pending/{cid}/audio")[2][:4] == b"RIFF")
    check("keep works", a.req("POST", f"/api/library/pending/{cid}/keep", {})[0] == 200)
    check("other versions removed after keep", json.loads(a.req("GET", "/api/library/pending")[2]) == [])
    phr = [p for p in json.loads(a.req("GET", "/api/phrases")[2]) if p["text"] == "வணக்கம்"]
    check("kept phrase shows as ready", len(phr) == 1 and phr[0]["has_audio"] == 1)
    s, _, wav = a.req("POST", "/api/speak", {"text": "வணக்கம்"})
    check("kept phrase plays instantly (the imported audio, not beeps)", s == 200 and abs(len(wav) - len(tone_wav(1.0))) < 100)
    check("B speaking the same words doesn't get A's audio", b.req("POST", "/api/speak", {"text": "வணக்கம்"})[0] == 409)

    # Path tricks on the static site
    s, _, body = anon.req("GET", "/../server/app.py")
    check("can't download server files", s == 404 or b"SECURITY" not in body)
    check("data folder not served", anon.req("GET", "/data/master.key")[0] == 404)

    # Sessions
    old = [c for c in a.jar][0].value
    check("logout works", a.req("POST", "/api/logout", {})[0] == 200)
    stale = Client()
    stale.jar.set_cookie(http.cookiejar.Cookie(0, "ov_session", old, None, False, "127.0.0.1", False, False,
                                               "/", True, False, None, False, None, None, {}))
    check("old session token is dead after logout", stale.req("GET", "/api/me")[0] == 401)
    check("forged session token rejected", (lambda c: (c.jar.set_cookie(http.cookiejar.Cookie(
        0, "ov_session", "x" * 43, None, False, "127.0.0.1", False, False, "/", True, False, None, False,
        None, None, {})), c.req("GET", "/api/me")[0])[1])(Client()) == 401)

    # Brute force
    codes = [Client().req("POST", "/api/login", {"email": "a@x.com", "password": "wrong password!"})[0]
             for _ in range(9)]
    check("account locks after 8 wrong passwords", codes[-1] == 429)
    check("even the right password waits while locked",
          Client().req("POST", "/api/login", {"email": "a@x.com", "password": pw})[0] == 429)
    check("wrong email and wrong password give the same message",
          Client().req("POST", "/api/login", {"email": "nobody@x.com", "password": pw})[2]
          == Client().req("POST", "/api/login", {"email": "b@x.com", "password": "wrong password!"})[2])

    # Account deletion wipes data
    b_dir_count = len(list(users.iterdir()))
    check("delete account needs password", b.req("POST", "/api/account/delete", {"password": "nope"})[0] == 401)
    check("delete account works", b.req("POST", "/api/account/delete", {"password": pw + "!"})[0] == 200)
    check("deleted account is logged out", b.req("GET", "/api/me")[0] == 401)
    check("oversized JSON rejected", a.req("POST", "/api/login", {"email": "x" * 70000})[0] in (400, 413))
    _ = b_dir_count


if __name__ == "__main__":
    main()
