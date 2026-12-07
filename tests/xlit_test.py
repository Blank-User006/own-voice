"""Checks the Tanglish converter: word choices, corrections kept per account, encryption, limits.
Uses a stand-in for the model (OWNVOICE_XLIT=fake), so it runs without the model files.

Run from the project folder:   python tests/xlit_test.py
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
import security_test  # noqa: E402
from security_test import Client, check, results  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
security_test.PORT = 8767
security_test.BASE = BASE = "http://127.0.0.1:8767"


def main():
    data_dir = Path(tempfile.mkdtemp(prefix="ownvoice-xlit-"))
    env = dict(os.environ, OWNVOICE_DATA_DIR=str(data_dir), OWNVOICE_ENGINE="testslow",
               OWNVOICE_TESTSLOW_SECONDS="2", OWNVOICE_XLIT="fake")
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "server.app:app", "--port", "8767",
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


def pieces(client, text, lang="ta"):
    s, _, body = client.req("POST", "/api/convert", {"text": text, "lang": lang})
    return s, (json.loads(body)["pieces"] if s == 200 else None)


def words(client, text, lang="ta"):
    return [x for x in pieces(client, text, lang)[1] if "src" in x]


def run(data_dir):
    anon, a, b = Client(), Client(), Client()
    pw = "mango tea at five"
    a.req("POST", "/api/signup", {"email": "a@x.com", "password": pw})
    b.req("POST", "/api/signup", {"email": "b@x.com", "password": pw})

    check("converter needs a login", anon.req("POST", "/api/convert", {"text": "naan"})[0] == 401)
    check("converter needs the app's own header (CSRF)",
          a.req("POST", "/api/convert", {"text": "naan"}, app_header=False)[0] == 403)
    me = json.loads(a.req("GET", "/api/me")[2])
    check("page is told this voice needs Tamil letters", me.get("needs_native") is True)

    s, p = pieces(a, "naan office poren, good night! 123 வணக்கம்")
    w = [x for x in p if "src" in x]
    check("English-letter words get options", s == 200 and len(w) == 5)
    check("built-in list wins for common words",
          w[0]["options"][0] == "நான்" and w[1]["options"][0] == "ஆஃபீஸ்"
          and w[3]["options"][0] == "குட்" and w[4]["options"][0] == "நைட்")
    joined = "".join(x.get("keep", "") for x in p)
    check("Tamil letters, numbers and punctuation are kept as they are",
          "123 வணக்கம்" in joined and ", " in joined)
    check("unknown words get a model guess", words(a, "zorbix")[0]["from"] == "model")
    check("bad language refused", a.req("POST", "/api/convert", {"text": "naan", "lang": "xx"})[0] == 400)
    check("too-long text refused", a.req("POST", "/api/convert", {"text": "a" * 601})[0] == 400)

    s, _, body = a.req("POST", "/api/convert/remember",
                       {"lang": "ta", "pairs": [["poren", "போறேன்"], ["night", "நைட்டு"],
                                                ["bad1", "x"], ["x", "<b>hi</b>"], ["ok", "okay"]]})
    check("only clean corrections are saved", s == 200 and json.loads(body)["saved"] == 2)
    w = words(a, "poren night")
    check("own corrections come first next time",
          w[0]["options"][0] == "போறேன்" and w[0]["from"] == "mine" and w[1]["options"][0] == "நைட்டு")
    w = words(b, "poren night")
    check("another account doesn't get those corrections",
          w[1]["options"][0] == "நைட்" and w[0]["from"] != "mine")

    files = list(data_dir.rglob("ta.enc"))
    raw = files[0].read_bytes() if files else b""
    check("corrections are stored encrypted",
          len(files) == 1 and "நைட்டு".encode() not in raw and b"poren" not in raw)
    check("too many pairs refused",
          a.req("POST", "/api/convert/remember", {"lang": "ta", "pairs": [["a", "அ"]] * 101})[0] == 400)

    a.req("POST", "/api/convert/forget", {})
    check("forget removes the corrections",
          words(a, "night")[0]["options"][0] == "நைட்" and not list(data_dir.rglob("ta.enc")))
    hi = words(a, "paani chahiye", "hi")
    check("Hindi works too", hi[0]["options"][0] == "पानी" and hi[1]["options"][0] == "चाहिए")
    s, _, body = a.req("POST", "/api/speak", {"text": "naan office poren"})
    check("speak still refuses English letters (they go through the check first)", s == 422)


if __name__ == "__main__":
    main()
