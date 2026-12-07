"""Checks the background 'Preparing...' flow, using the testslow engine (beeps that take 2 s).

Run from the project folder:   python tests/slow_engine_test.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from security_test import Client, check, make_audio, results  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
import security_test  # noqa: E402
security_test.PORT = 8766
security_test.BASE = BASE = "http://127.0.0.1:8766"


def main():
    global DATA
    data_dir = DATA = Path(tempfile.mkdtemp(prefix="ownvoice-slow-"))
    env = dict(os.environ, OWNVOICE_DATA_DIR=str(data_dir), OWNVOICE_ENGINE="testslow",
               OWNVOICE_TESTSLOW_SECONDS="2")
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "server.app:app", "--port", "8766",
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


def run():
    a, b = Client(), Client()
    pw = "mango tea at five"
    a.req("POST", "/api/signup", {"email": "a@x.com", "password": pw})
    b.req("POST", "/api/signup", {"email": "b@x.com", "password": pw})
    a.req("POST", "/api/voice/consent", {"speaker_name": "Amma", "relation": "self", "agree": True})
    clip = json.loads(a.upload("/api/clips", "v.m4a", make_audio(8))[2])["id"]
    a.req("POST", "/api/voice/build", {})
    me = json.loads(a.req("GET", "/api/me")[2])
    check("engine reports slow + 200 char limit", me["engine_slow"] and me["max_chars"] == 200)
    s, _, body = a.req("POST", "/api/speak", {"text": "நான் நல்லா இருக்கேன்"})
    check("new sentences need the words of a clip first", s == 409 and b"Add words" in body)
    a.req("POST", f"/api/clips/{clip}/words", {"words": "இன்னிக்கு காலைல நா கோவில் போனேன்"})
    a.req("POST", "/api/voice/build", {})
    s, _, body = a.req("POST", "/api/speak", {"text": "naan office ku poren"})
    check("English letters are refused by speak (they go through the check first)", s == 422 and b"English letters" in body)
    check("too-long text refused", a.req("POST", "/api/speak", {"text": "அ" * 201})[0] == 400)
    s, _, body = a.req("POST", "/api/speak", {"text": "நான் நல்லா இருக்கேன்"})
    job = json.loads(body).get("job", "") if s == 202 else ""
    check("slow engine answers 'working on it' (202 + job id)", s == 202 and len(job) == 32)
    check("only one sentence at a time per person", a.req("POST", "/api/speak", {"text": "இன்னொன்னு"})[0] == 429)
    check("another account can't see the job", b.req("GET", f"/api/speak/jobs/{job}")[0] == 404)
    st = json.loads(a.req("GET", f"/api/speak/jobs/{job}")[2])
    check("job reports progress while working", st.get("status") in ("waiting", "working"))
    wav = None
    for _ in range(20):
        s, h, body = a.req("GET", f"/api/speak/jobs/{job}")
        if h.get("Content-Type", "").startswith("audio"):
            wav = body
            break
        time.sleep(0.5)
    check("finished audio arrives", wav is not None and wav[:4] == b"RIFF")
    check("result is collected once (not kept)", a.req("GET", f"/api/speak/jobs/{job}")[0] == 404)
    check("B can't save A's last sentence", b.req("POST", "/api/phrases/keep-last", {})[0] == 409)
    check("A saves it as a quick phrase", a.req("POST", "/api/phrases/keep-last", {})[0] == 200)
    phr = [p for p in json.loads(a.req("GET", "/api/phrases")[2]) if p["text"] == "நான் நல்லா இருக்கேன்"]
    check("saved phrase is ready", len(phr) == 1 and phr[0]["has_audio"] == 1)
    t = time.time()
    s, h, body = a.req("POST", "/api/speak", {"text": "நான் நல்லா இருக்கேன்"})
    check("saved phrase now plays instantly", s == 200 and body[:4] == b"RIFF" and time.time() - t < 1)

    # Cancel
    s, _, body = a.req("POST", "/api/speak", {"text": "மழை பெய்யுது"})
    job2 = json.loads(body).get("job", "")
    check("B can't cancel A's sentence", b.req("DELETE", f"/api/speak/jobs/{job2}")[0] == 404)
    check("A can cancel", a.req("DELETE", f"/api/speak/jobs/{job2}")[0] == 200)
    st = None
    for _ in range(20):
        st = json.loads(a.req("GET", f"/api/speak/jobs/{job2}")[2])
        if st.get("status") == "failed":
            break
        time.sleep(0.3)
    check("cancelled sentence stops", st and st.get("status") == "failed" and st.get("error") == "Cancelled.")
    s, _, _ = a.req("POST", "/api/speak", {"text": "குடை எடுத்துட்டு போங்க"})
    check("can start a new sentence after cancelling", s == 202)

    # Phrase groups
    pid = json.loads(a.req("GET", "/api/phrases")[2])[0]["id"]
    check("a phrase can be put in a group",
          a.req("POST", f"/api/phrases/{pid}/group", {"grp": "food"})[0] == 200
          and json.loads(a.req("GET", "/api/phrases")[2])[0]["grp"] == "food")
    check("unknown group refused", a.req("POST", f"/api/phrases/{pid}/group", {"grp": "<b>"})[0] == 400)
    check("another account can't change it", b.req("POST", f"/api/phrases/{pid}/group", {"grp": "out"})[0] == 404)

    # Recent sentences
    def wait_audio(client, job_id):
        for _ in range(40):
            s, h, body = client.req("GET", f"/api/speak/jobs/{job_id}")
            if h.get("Content-Type", "").startswith("audio"):
                return body
            time.sleep(0.3)
        return None

    for _ in range(60):     # let the sentence started after cancelling finish (it lands in Recent)
        items = json.loads(a.req("GET", "/api/recent")[2])["items"]
        if any(i["text"] == "குடை எடுத்துட்டு போங்க" for i in items):
            break
        time.sleep(0.3)
    rec = json.loads(a.req("GET", "/api/recent")[2])
    texts = [i["text"] for i in rec["items"]]
    check("recent sentences are on by default and keep what was said",
          rec["on"] is True and "நான் நல்லா இருக்கேன்" in texts)
    check("another account sees none of them", json.loads(b.req("GET", "/api/recent")[2])["items"] == [])
    rid = rec["items"][0]["id"]
    check("another account can't play them", b.req("GET", f"/api/recent/{rid}/audio")[0] == 404)
    s, h, body = a.req("GET", f"/api/recent/{rid}/audio")
    check("owner can play a recent sentence", s == 200 and body[:4] == b"RIFF")
    check("odd ids are refused", a.req("GET", "/api/recent/..%2fvoice/audio")[0] == 404)
    job3 = json.loads(a.req("POST", "/api/speak", {"text": "நாளைக்கு கோவில் போலாம்"})[2]).get("job", "")
    if job3:
        wait_audio(a, job3)
    t = time.time()
    s, h, body = a.req("POST", "/api/speak", {"text": "நாளைக்கு கோவில் போலாம்"})
    check("saying it again is instant", s == 200 and body[:4] == b"RIFF" and time.time() - t < 1)
    enc = [f for f in DATA.rglob("*.enc") if "recent" in f.parts]
    check("recent sentences are stored encrypted",
          enc and all("கோவில்".encode() not in f.read_bytes() for f in enc))
    rid = json.loads(a.req("GET", "/api/recent")[2])["items"][0]["id"]
    check("one sentence can be removed", a.req("DELETE", f"/api/recent/{rid}")[0] == 200
          and all(i["id"] != rid for i in json.loads(a.req("GET", "/api/recent")[2])["items"]))
    check("bad setting refused", a.req("POST", "/api/recent/settings", {"on": "yes"})[0] == 400)
    a.req("POST", "/api/recent/settings", {"on": False})
    rec = json.loads(a.req("GET", "/api/recent")[2])
    left = [f for f in DATA.rglob("r*.enc") if "recent" in f.parts]
    check("turning it off deletes everything kept", rec == {"on": False, "items": []} and not left)
    job4 = json.loads(a.req("POST", "/api/speak", {"text": "மழை வருது"})[2]).get("job", "")
    if job4:
        wait_audio(a, job4)
    check("nothing is kept while it's off", json.loads(a.req("GET", "/api/recent")[2])["items"] == [])
    a.req("POST", "/api/recent/settings", {"on": True})

    # Private log: timings yes, patient words no
    logf = ROOT / "logs" / "voice.log"
    text = logf.read_text(encoding="utf-8") if logf.exists() else ""
    check("log file records tries", "try 1: OK" in text)
    check("log never contains what the patient typed",
          all(w not in text for w in ("நல்லா", "மழை", "குடை", "இருக்கேன்", "கோவில்")))


if __name__ == "__main__":
    main()
