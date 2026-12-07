"""Own Voice: type, tap, and hear it in your own voice.

Security model in one line: the account comes ONLY from the login cookie, every database
query is filtered by that account, no API takes a voice id or user id, and voice files are
encrypted with a key unique to the account.
"""
import hashlib
import hmac
import io
import ipaddress
import json
import math
import os
import re
import wave
import zipfile
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from . import audio, db, xlit
from .recent import Recents
from . import backup
from .config import (ALLOW_SIGNUP, CSRF_HEADER, DATA_DIR, DEFAULT_PHRASES, ENGINE,
                     FORCE_SECURE_COOKIES, INVITE_CODE, MAX_CANDIDATES, MAX_CLIPS,
                     MAX_JSON_BYTES, MAX_LIBRARY_FILES, MAX_LIBRARY_ZIP_BYTES,
                     MAX_PHRASES, MAX_REQUEST_BYTES, MAX_TEXT_CHARS, MAX_TOTAL_SECONDS,
                     MIN_CLIP_SECONDS, SESSION_COOKIE, SESSION_DAYS, WEB_DIR)
from .engines import EngineError, VoiceRef, get_engine
from .jobs import BusyError, Jobs
from .security import (DUMMY_HASH, Vault, hash_password, limiter, new_token,
                       normalize_email, password_problem, token_hash, verify_password)

db.init()
audio.check_tools()
vault = Vault()
recents = Recents(vault)
engine = get_engine(ENGINE)
if hasattr(engine, "warm_up"):
    engine.warm_up()
LAST_SPOKEN: dict = {}    # user_id -> (text, wav, time). Memory only, so "Save as quick phrase" can keep it.
TMP_DIR = DATA_DIR / "tmp"
TMP_DIR.mkdir(exist_ok=True, mode=0o700)


# ---------------------------------------------------------------- helpers
def err(msg: str, status: int = 400):
    return JSONResponse({"error": msg}, status_code=status)


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def audit(user_id, event, request):
    with db.connect() as c:
        c.execute("INSERT INTO audit(user_id, event, ip, at) VALUES (?,?,?,?)",
                  (user_id, event, client_ip(request), time.time()))


async def read_json(request: Request) -> dict:
    body = await request.body()
    if len(body) > MAX_JSON_BYTES:
        raise ValueError("too big")
    data = json.loads(body or b"{}")
    if not isinstance(data, dict):
        raise ValueError("bad json")
    return data


def get_user(request: Request):
    token = request.cookies.get(SESSION_COOKIE)
    if not token or len(token) > 100:
        return None
    with db.connect() as c:
        return c.execute(
            "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.token_hash = ? AND s.expires_at > ?",
            (token_hash(token), time.time())).fetchone()


def login_required(handler):
    async def wrapped(request: Request):
        user = await run_in_threadpool(get_user, request)
        if user is None:
            return err("Please log in.", 401)
        request.state.user = user
        return await handler(request)
    return wrapped


def is_secure(request: Request) -> bool:
    return FORCE_SECURE_COOKIES or request.url.scheme == "https"


def start_session(request: Request, user_id: str, resp: Response) -> Response:
    token = new_token()
    now = time.time()
    with db.connect() as c:
        c.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
        c.execute("INSERT INTO sessions VALUES (?,?,?,?)",
                  (token_hash(token), user_id, now, now + SESSION_DAYS * 86400))
    resp.set_cookie(SESSION_COOKIE, token, max_age=SESSION_DAYS * 86400, httponly=True,
                    secure=is_secure(request), samesite="strict", path="/")
    return resp


def voice_row(user_id):
    with db.connect() as c:
        return c.execute("SELECT * FROM voices WHERE user_id = ?", (user_id,)).fetchone()


def clear_voice_cache(user_id):
    vault.wipe_folder(user_id, "cache")


def phrase_cache_name(user_id, version, text) -> str:
    h = hashlib.sha256(f"{user_id}|{version}|{text}".encode()).hexdigest()[:40]
    return f"cache/p{h}.enc"


# ---------------------------------------------------------------- accounts
async def signup(request: Request):
    if not ALLOW_SIGNUP:
        return err("Sign-up is turned off on this server.", 403)
    if not limiter.allow(f"signup:{client_ip(request)}", 5, 3600):
        return err("Too many sign-ups from here. Try later.", 429)
    try:
        data = await read_json(request)
    except Exception:
        return err("Bad request.")
    if INVITE_CODE and not hmac.compare_digest(str(data.get("invite", "")).encode(),
                                               INVITE_CODE.encode()):
        return err("Invite code is wrong.", 403)
    email = normalize_email(data.get("email"))
    if not email:
        return err("Enter a valid email.")
    pw = data.get("password")
    problem = password_problem(pw, email)
    if problem:
        return err(problem)
    pw_hash = await run_in_threadpool(hash_password, pw)
    user_id = str(uuid.uuid4())
    try:
        with db.connect() as c:
            c.execute("INSERT INTO users(id, email, pw_hash, created_at) VALUES (?,?,?,?)",
                      (user_id, email, pw_hash, time.time()))
            c.executemany("INSERT INTO phrases(user_id, text) VALUES (?,?)",
                          [(user_id, p) for p in DEFAULT_PHRASES])
    except Exception:
        return err("Couldn't create an account with that email.")
    audit(user_id, "signup", request)
    return start_session(request, user_id, JSONResponse({"ok": True}))


async def login(request: Request):
    ip = client_ip(request)
    if not limiter.allow(f"login:{ip}", 20, 900):
        return err("Too many attempts. Wait 15 minutes.", 429)
    try:
        data = await read_json(request)
    except Exception:
        return err("Bad request.")
    email = normalize_email(data.get("email")) or ""
    pw = data.get("password") if isinstance(data.get("password"), str) else ""
    with db.connect() as c:
        user = c.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    now = time.time()
    if user and user["locked_until"] > now:
        return err("This account is locked for a few minutes after too many wrong passwords.", 429)
    ok = await run_in_threadpool(verify_password, pw[:128], user["pw_hash"] if user else DUMMY_HASH)
    if not user or not ok:
        if user:
            fails = user["failed_logins"] + 1
            with db.connect() as c:
                if fails >= 8:
                    c.execute("UPDATE users SET failed_logins = 0, locked_until = ? WHERE id = ?",
                              (now + 900, user["id"]))
                else:
                    c.execute("UPDATE users SET failed_logins = ? WHERE id = ?", (fails, user["id"]))
            audit(user["id"], "login_failed", request)
        return err("Email or password is wrong.", 401)
    with db.connect() as c:
        c.execute("UPDATE users SET failed_logins = 0, locked_until = 0 WHERE id = ?", (user["id"],))
    audit(user["id"], "login", request)
    return start_session(request, user["id"], JSONResponse({"ok": True}))


async def logout(request: Request):
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        with db.connect() as c:
            c.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash(token),))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


@login_required
async def logout_everywhere(request: Request):
    uid = request.state.user["id"]
    with db.connect() as c:
        c.execute("DELETE FROM sessions WHERE user_id = ?", (uid,))
    audit(uid, "logout_all", request)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


@login_required
async def me(request: Request):
    user = request.state.user
    v = voice_row(user["id"])
    with db.connect() as c:
        clips = c.execute("SELECT COUNT(*) n, COALESCE(SUM(seconds),0) s FROM clips WHERE user_id = ?",
                          (user["id"],)).fetchone()
        ready = c.execute("SELECT COUNT(*) FROM phrase_audio WHERE user_id = ?", (user["id"],)).fetchone()[0]
        pending = c.execute("SELECT COUNT(*) FROM phrase_candidates WHERE user_id = ?",
                            (user["id"],)).fetchone()[0]
    return JSONResponse({
        "phrase_audio_count": ready,
        "pending_count": pending,
        "email": user["email"],
        "engine": engine.name,
        "engine_slow": bool(getattr(engine, "slow", False)),
        "needs_native": bool(getattr(engine, "needs_words", False)),
        "max_chars": min(MAX_TEXT_CHARS, getattr(engine, "max_chars", MAX_TEXT_CHARS)),
        "voice_has_words": bool(v and v["ref_transcript"]),
        "consent": bool(v),
        "speaker_name": v["speaker_name"] if v else None,
        "relation": v["relation"] if v else None,
        "voice_ready": bool(v and v["ready"]),
        "clip_count": clips["n"],
        "speech_seconds": round(clips["s"]),
    })


@login_required
async def backup_export(request: Request):
    """Download this account's voice, phrases, recent sentences and corrections as one locked file."""
    user = request.state.user
    uid = user["id"]
    try:
        data = await read_json(request)
    except Exception:
        return err("Bad request.")
    pw = data.get("password") if isinstance(data.get("password"), str) else ""
    bpw = data.get("backup_password") if isinstance(data.get("backup_password"), str) else ""
    if not limiter.allow(f"backup:{uid}", 10, 3600):
        return err("Too many tries. Try again later.", 429)
    if not await run_in_threadpool(verify_password, pw[:128], user["pw_hash"]):
        return err("Your login password is wrong.", 401)
    if not 10 <= len(bpw) <= 128:
        return err("Choose a backup password of at least 10 characters.")
    try:
        blob = await run_in_threadpool(backup.build, vault, uid, bpw, phrase_cache_name)
    except backup.BackupError as e:
        return err(str(e), 409)
    audit(uid, "backup_made", request)
    name = time.strftime("own-voice-backup-%Y-%m-%d.ovbackup")
    return Response(blob, media_type="application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


@login_required
async def backup_restore(request: Request):
    """Put a backup into this account. Replaces this account's voice, phrases and recent sentences."""
    user = request.state.user
    uid = user["id"]
    if not limiter.allow(f"restore:{uid}", 10, 3600):
        return err("Too many tries. Try again later.", 429)
    try:
        form = await request.form(max_files=1, max_fields=3)
    except Exception:
        return err("Upload failed.")
    try:
        upload = form.get("file")
        pw = form.get("password") if isinstance(form.get("password"), str) else ""
        bpw = form.get("backup_password") if isinstance(form.get("backup_password"), str) else ""
        if not isinstance(upload, UploadFile):
            return err("No file received.")
        blob = await upload.read(MAX_REQUEST_BYTES + 1)
    finally:
        await form.close()
    if not await run_in_threadpool(verify_password, pw[:128], user["pw_hash"]):
        return err("Your login password is wrong.", 401)
    if jobs is not None and jobs.busy(uid):
        return err("Wait for the sentence being made to finish, or cancel it, then restore.", 409)
    try:
        counts = await run_in_threadpool(backup.restore, vault, uid, bpw[:128], blob,
                                         phrase_cache_name, MAX_PHRASES)
    except backup.BackupError as e:
        return err(str(e), 422)
    LAST_SPOKEN.pop(uid, None)
    getattr(engine, "forget", lambda _: None)(uid)
    audit(uid, "backup_restored", request)
    return JSONResponse(counts)


@login_required
async def delete_account(request: Request):
    user = request.state.user
    try:
        data = await read_json(request)
    except Exception:
        return err("Bad request.")
    pw = data.get("password") if isinstance(data.get("password"), str) else ""
    if not await run_in_threadpool(verify_password, pw[:128], user["pw_hash"]):
        return err("Password is wrong.", 401)
    vault.wipe_user(user["id"])
    LAST_SPOKEN.pop(user["id"], None)
    getattr(engine, "forget", lambda _: None)(user["id"])
    with db.connect() as c:
        c.execute("DELETE FROM users WHERE id = ?", (user["id"],))  # cascades to everything
        c.execute("DELETE FROM audit WHERE user_id = ?", (user["id"],))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


@login_required
async def activity(request: Request):
    with db.connect() as c:
        rows = c.execute("SELECT event, ip, at FROM audit WHERE user_id = ? ORDER BY id DESC LIMIT 30",
                         (request.state.user["id"],)).fetchall()
    return JSONResponse([dict(r) for r in rows])


# ---------------------------------------------------------------- voice setup
@login_required
async def consent(request: Request):
    uid = request.state.user["id"]
    try:
        data = await read_json(request)
    except Exception:
        return err("Bad request.")
    name = str(data.get("speaker_name", "")).strip()[:80]
    relation = data.get("relation")
    if not name:
        return err("Enter the name of the person whose voice this is.")
    if relation not in ("self", "family_with_permission", "guardian"):
        return err("Choose who you are.")
    if data.get("agree") is not True:
        return err("You need to confirm permission to use this voice.")
    with db.connect() as c:
        c.execute("INSERT INTO voices(user_id, speaker_name, relation, consent_at) VALUES (?,?,?,?) "
                  "ON CONFLICT(user_id) DO UPDATE SET speaker_name=excluded.speaker_name, "
                  "relation=excluded.relation, consent_at=excluded.consent_at",
                  (uid, name, relation, time.time()))
    audit(uid, "consent", request)
    return JSONResponse({"ok": True})


@login_required
async def list_clips(request: Request):
    with db.connect() as c:
        rows = c.execute("SELECT id, created_at, seconds, transcript IS NOT NULL AS has_words "
                         "FROM clips WHERE user_id = ? ORDER BY created_at",
                         (request.state.user["id"],)).fetchall()
    return JSONResponse([dict(r) for r in rows])


def _process_upload(src: Path, work: Path) -> bytes:
    audio.probe(src)
    out = work / "clean.wav"
    audio.clean_to_wav(src, out)
    return out.read_bytes()


@login_required
async def upload_clip(request: Request):
    uid = request.state.user["id"]
    if not voice_row(uid):
        return err("First confirm whose voice this is.", 409)
    if not limiter.allow(f"upload:{uid}", 30, 3600):
        return err("Too many uploads. Try again in a while.", 429)
    with db.connect() as c:
        n, total = c.execute("SELECT COUNT(*), COALESCE(SUM(seconds),0) FROM clips WHERE user_id = ?",
                             (uid,)).fetchone()
    if n >= MAX_CLIPS:
        return err(f"You can keep up to {MAX_CLIPS} clips. Delete some first.", 409)
    if total >= MAX_TOTAL_SECONDS:
        return err("You already have an hour of speech, which is plenty.", 409)
    try:
        form = await request.form(max_files=1, max_fields=2)
    except Exception:
        return err("Upload failed.")
    upload = form.get("file")
    if not isinstance(upload, UploadFile):
        return err("No file received.")
    try:
        with tempfile.TemporaryDirectory(dir=TMP_DIR) as td:
            work = Path(td)
            src = work / "input"          # the user's file name is never used on disk
            with open(src, "wb") as f:
                while chunk := await upload.read(1024 * 1024):
                    f.write(chunk)
            wav = await run_in_threadpool(_process_upload, src, work)
    except audio.AudioError as e:
        return err(str(e), 422)
    finally:
        await form.close()
    seconds = audio.wav_seconds(wav)
    if seconds < MIN_CLIP_SECONDS:
        return err("Couldn't find enough speech in that file.", 422)
    clip_id = uuid.uuid4().hex
    vault.write(uid, f"clips/c{clip_id}.enc", wav)
    with db.connect() as c:
        c.execute("INSERT INTO clips(id, user_id, created_at, seconds) VALUES (?,?,?,?)",
                  (clip_id, uid, time.time(), seconds))
    audit(uid, "clip_added", request)
    return JSONResponse({"id": clip_id, "seconds": round(seconds, 1)})


def _clip_id(request: Request) -> str | None:
    cid = request.path_params["clip_id"]
    return cid if len(cid) == 32 and all(ch in "0123456789abcdef" for ch in cid) else None


@login_required
async def clip_words(request: Request):
    uid, cid = request.state.user["id"], _clip_id(request)
    try:
        data = await read_json(request)
    except Exception:
        return err("Bad request.")
    words = str(data.get("words", "")).strip()[:1500]
    blob = vault.encrypt(uid, words.encode()) if words else None
    with db.connect() as c:
        cur = c.execute("UPDATE clips SET transcript = ? WHERE id = ? AND user_id = ?", (blob, cid, uid))
    if cur.rowcount == 0:
        return err("Clip not found.", 404)   # same answer whether it's missing or someone else's
    return JSONResponse({"ok": True})


@login_required
async def clip_audio(request: Request):
    uid, cid = request.state.user["id"], _clip_id(request)
    with db.connect() as c:
        row = c.execute("SELECT id FROM clips WHERE id = ? AND user_id = ?", (cid, uid)).fetchone()
    data = vault.read(uid, f"clips/c{cid}.enc") if row else None
    if not data:
        return err("Clip not found.", 404)
    return Response(data, media_type="audio/wav", headers={"Cache-Control": "no-store"})


@login_required
async def delete_clip(request: Request):
    uid, cid = request.state.user["id"], _clip_id(request)
    with db.connect() as c:
        cur = c.execute("DELETE FROM clips WHERE id = ? AND user_id = ?", (cid, uid))
    if cur.rowcount == 0:
        return err("Clip not found.", 404)
    vault.delete(uid, f"clips/c{cid}.enc")
    audit(uid, "clip_deleted", request)
    return JSONResponse({"ok": True})


@login_required
async def trim_clip(request: Request):
    uid, cid = request.state.user["id"], _clip_id(request)
    try:
        data = await read_json(request)
        start, end = float(data.get("start")), float(data.get("end"))
    except Exception:
        return err("Bad request.")
    if not (math.isfinite(start) and math.isfinite(end)):
        return err("Bad request.")
    with db.connect() as c:
        row = c.execute("SELECT seconds FROM clips WHERE id = ? AND user_id = ?", (cid, uid)).fetchone()
        n, total = c.execute("SELECT COUNT(*), COALESCE(SUM(seconds),0) FROM clips WHERE user_id = ?",
                             (uid,)).fetchone()
    if not row:
        return err("Clip not found.", 404)
    if n >= MAX_CLIPS:
        return err(f"You can keep up to {MAX_CLIPS} clips. Delete some first.", 409)
    if total >= MAX_TOTAL_SECONDS:
        return err("You already have an hour of speech, which is plenty.", 409)
    start, end = max(0.0, start), min(float(row["seconds"]), end)
    if end - start < MIN_CLIP_SECONDS:
        return err(f"Keep at least {MIN_CLIP_SECONDS} seconds.")
    wav = vault.read(uid, f"clips/c{cid}.enc")
    if not wav:
        return err("Clip not found.", 404)
    piece = audio.cut_wav(wav, start, end)
    new_id = uuid.uuid4().hex
    vault.write(uid, f"clips/c{new_id}.enc", piece)
    seconds = audio.wav_seconds(piece)
    with db.connect() as c:
        c.execute("INSERT INTO clips(id, user_id, created_at, seconds) VALUES (?,?,?,?)",
                  (new_id, uid, time.time(), seconds))
    audit(uid, "clip_trimmed", request)
    return JSONResponse({"id": new_id, "seconds": round(seconds, 1)})


def _build_voice(uid: str) -> int:
    with db.connect() as c:
        clips = c.execute("SELECT id, seconds, transcript FROM clips WHERE user_id = ? "
                          "ORDER BY seconds DESC", (uid,)).fetchall()
    if not clips:
        raise audio.AudioError("Add at least one clip first.")
    # Best: a 3-15 s clip where you typed the exact words (IndicF5 needs this).
    # Otherwise: ~20 s from the longest clips (only the test engine can use that).
    with_words = [r for r in clips if r["transcript"] and 3 <= r["seconds"] <= 15]
    if with_words:
        best = with_words[0]
        ref_wav = vault.read(uid, f"clips/c{best['id']}.enc")
        transcript_blob = best["transcript"]
    else:
        datas = [vault.read(uid, f"clips/c{r['id']}.enc") for r in clips[:5]]
        ref_wav = audio.build_reference([d for d in datas if d])
        transcript_blob = None
    vault.write(uid, "voice/ref.enc", ref_wav)
    clear_voice_cache(uid)
    getattr(engine, "forget", lambda _: None)(uid)
    with db.connect() as c:
        c.execute("UPDATE voices SET ready = 1, version = version + 1, ref_transcript = ? "
                  "WHERE user_id = ?", (transcript_blob, uid))
        return c.execute("SELECT version FROM voices WHERE user_id = ?", (uid,)).fetchone()[0]


@login_required
async def build_voice(request: Request):
    uid = request.state.user["id"]
    if not voice_row(uid):
        return err("First confirm whose voice this is.", 409)
    try:
        await run_in_threadpool(_build_voice, uid)
    except audio.AudioError as e:
        return err(str(e), 409)
    audit(uid, "voice_built", request)
    return JSONResponse({"ok": True})


@login_required
async def delete_voice(request: Request):
    uid = request.state.user["id"]
    LAST_SPOKEN.pop(uid, None)
    for folder in ("clips", "voice", "cache", "pending", "phraseaudio", "recent"):
        vault.wipe_folder(uid, folder)
    getattr(engine, "forget", lambda _: None)(uid)
    with db.connect() as c:
        c.execute("DELETE FROM clips WHERE user_id = ?", (uid,))
        c.execute("DELETE FROM phrase_candidates WHERE user_id = ?", (uid,))
        c.execute("DELETE FROM phrase_audio WHERE user_id = ?", (uid,))
        c.execute("DELETE FROM voices WHERE user_id = ?", (uid,))
    audit(uid, "voice_deleted", request)
    return JSONResponse({"ok": True})


# ---------------------------------------------------------------- speaking
def _load_ref(uid: str) -> VoiceRef | None:
    v = voice_row(uid)
    if not v or not v["ready"]:
        return None
    wav = vault.read(uid, "voice/ref.enc")
    if not wav:
        return None
    words = vault.decrypt(uid, v["ref_transcript"]).decode() if v["ref_transcript"] else None
    return VoiceRef(user_id=uid, version=v["version"], wav=wav, transcript=words)


LATIN = re.compile(r"[A-Za-z]")


def prepare_text(text: str) -> str | None:
    """The 'prepare the text' step every message goes through before the voice model.
    For now it only asks for Tamil letters; later an automatic Tanglish converter goes here.
    Returns a message for the patient if the text can't be spoken as it is."""
    if getattr(engine, "needs_words", False) and LATIN.search(text):
        return ("Some words are still in English letters. Tap Speak again to check the Tamil, "
                "or type them with the Tamil keyboard.")
    return None


def _cache_phrase_after_job(job):
    extra = job["extra"]
    if extra.get("cache_name"):
        vault.write(job["user_id"], extra["cache_name"], job["audio"])
    else:   # a typed sentence: keep it in Recent sentences (if the patient has that on)
        recents.add(job["user_id"], job["text"], job["audio"], extra.get("version", 0))
    LAST_SPOKEN[job["user_id"]] = (job["text"], job["audio"], time.time())


jobs = Jobs(engine, on_done=_cache_phrase_after_job) if getattr(engine, "slow", False) else None
threading.Thread(target=xlit.model_ready, daemon=True).start()   # load the Tanglish converter early


def _audio(wav: bytes):
    return Response(wav, media_type="audio/wav",
                    headers={"Cache-Control": "no-store", "X-AI-Generated": "true"})


@login_required
async def speak(request: Request):
    uid = request.state.user["id"]          # the ONLY place the voice owner comes from
    try:
        data = await read_json(request)
    except Exception:
        return err("Bad request.")
    text = " ".join(str(data.get("text", "")).split())
    if not text:
        return err("Type something first.")
    limit = min(MAX_TEXT_CHARS, getattr(engine, "max_chars", MAX_TEXT_CHARS))
    if len(text) > limit:
        return err(f"That's too long. Keep it under {limit} characters, or split it into two.")
    if not limiter.allow(f"speak:{uid}", 40, 60):
        return err("Slow down a little.", 429)
    with db.connect() as c:
        ready = c.execute("SELECT p.id FROM phrases p JOIN phrase_audio a ON a.phrase_id = p.id "
                          "WHERE p.user_id = ? AND p.text = ?", (uid, text)).fetchone()
    if ready:   # a reviewed phrase: play it instantly
        wav = vault.read(uid, f"phraseaudio/p{ready['id']}.enc")
        if wav:
            return _audio(wav)
    problem = prepare_text(text)
    if problem:
        return err(problem, 422)
    ref = await run_in_threadpool(_load_ref, uid)
    if ref is None:
        return err("Your voice isn't set up yet.", 409)
    if getattr(engine, "needs_words", False) and not ref.transcript:
        return err("To speak new sentences, add the exact words to one clean 3-15 second clip "
                   "(My voice → Add words), then tap Make my voice again.", 409)
    with db.connect() as c:
        is_phrase = c.execute("SELECT 1 FROM phrases WHERE user_id = ? AND text = ?",
                              (uid, text)).fetchone() is not None
    cache_name = phrase_cache_name(uid, ref.version, text) if is_phrase else None
    wav = vault.read(uid, cache_name) if cache_name else None
    if wav:
        return _audio(wav)
    wav = None if cache_name else await run_in_threadpool(recents.find, uid, text, ref.version)
    if wav:     # said before with this voice: play it again instantly
        LAST_SPOKEN[uid] = (text, wav, time.time())
        return _audio(wav)
    if jobs is not None:     # slow engine: work in the background, the page checks back
        try:
            job_id = jobs.submit(uid, ref, text, extra={"cache_name": cache_name, "version": ref.version})
        except BusyError as e:
            return err(str(e), 429)
        return JSONResponse({"job": job_id}, status_code=202)
    try:
        wav = await run_in_threadpool(engine.synthesize, ref, text)
    except EngineError as e:
        return err(str(e), 422)
    except Exception:
        return err("The voice engine had a problem. Check the server window.", 500)
    if cache_name:   # quick phrases go to the phrase cache, typed sentences to Recent sentences
        vault.write(uid, cache_name, wav)
    else:
        await run_in_threadpool(recents.add, uid, text, wav, ref.version)
    LAST_SPOKEN[uid] = (text, wav, time.time())
    return _audio(wav)


def _voice_version(uid: str) -> int:
    with db.connect() as c:
        row = c.execute("SELECT version FROM voices WHERE user_id = ?", (uid,)).fetchone()
    return row["version"] if row else -1


@login_required
async def recent_list(request: Request):
    uid = request.state.user["id"]
    return JSONResponse(await run_in_threadpool(recents.listing, uid, _voice_version(uid)))


@login_required
async def recent_audio(request: Request):
    uid = request.state.user["id"]
    hit = await run_in_threadpool(recents.get, uid, request.path_params["rid"])
    if not hit:
        return err("Not found.", 404)
    item, wav = hit
    LAST_SPOKEN[uid] = (item["text"], wav, time.time())
    return _audio(wav)


@login_required
async def recent_delete(request: Request):
    uid = request.state.user["id"]
    if not await run_in_threadpool(recents.remove, uid, request.path_params["rid"]):
        return err("Not found.", 404)
    return JSONResponse({"ok": True})


@login_required
async def recent_settings(request: Request):
    uid = request.state.user["id"]
    try:
        data = await read_json(request)
    except Exception:
        return err("Bad request.")
    if not isinstance(data.get("on"), bool):
        return err("Bad request.")
    await run_in_threadpool(recents.set_on, uid, data["on"])
    return JSONResponse({"on": data["on"]})


@login_required
async def recent_clear(request: Request):
    uid = request.state.user["id"]
    await run_in_threadpool(recents.clear, uid)
    return JSONResponse({"ok": True})


@login_required
async def convert_text(request: Request):
    """English letters -> Tamil/Hindi letters, word by word, with choices. Nothing is stored."""
    uid = request.state.user["id"]
    try:
        data = await read_json(request)
    except Exception:
        return err("Bad request.")
    lang = data.get("lang", "ta")
    if lang not in xlit.LANGS:
        return err("Unknown language.")
    text = " ".join(str(data.get("text", "")).split())
    if not text:
        return err("Type something first.")
    if len(text) > MAX_TEXT_CHARS:
        return err(f"That's too long. Keep it under {MAX_TEXT_CHARS} characters.")
    if not limiter.allow(f"convert:{uid}", 60, 60):
        return err("Slow down a little.", 429)
    personal = await run_in_threadpool(xlit.load_personal, vault, uid, lang)
    pieces = await run_in_threadpool(xlit.convert, text, lang, personal)
    return JSONResponse({"lang": lang, "pieces": pieces})


@login_required
async def remember_words(request: Request):
    """Saves the patient's own corrections (encrypted, this account only)."""
    uid = request.state.user["id"]
    try:
        data = await read_json(request)
    except Exception:
        return err("Bad request.")
    lang = data.get("lang", "ta")
    pairs = data.get("pairs", [])
    if lang not in xlit.LANGS or not isinstance(pairs, list) or len(pairs) > 100:
        return err("Bad request.")
    if not limiter.allow(f"remember:{uid}", 30, 60):
        return err("Slow down a little.", 429)
    good = []
    for pair in pairs:
        if isinstance(pair, list) and len(pair) == 2:
            cleaned = xlit.clean_pair(pair[0], pair[1], lang)
            if cleaned:
                good.append(cleaned)

    def save():
        words = xlit.load_personal(vault, uid, lang)
        for key, native in good:
            words.pop(key, None)
            words[key] = native
        xlit.save_personal(vault, uid, lang, words)

    if good:
        await run_in_threadpool(save)
    return JSONResponse({"saved": len(good)})


@login_required
async def forget_words(request: Request):
    uid = request.state.user["id"]
    for lang in xlit.LANGS:
        vault.delete(uid, xlit.personal_name(lang))
    return JSONResponse({"ok": True})


@login_required
async def speak_job(request: Request):
    uid = request.state.user["id"]
    job_id = request.path_params["job_id"]
    st = jobs.status(job_id, uid) if jobs and len(job_id) == 32 else None
    if st is None:
        return err("Not found.", 404)
    if st["status"] == "done":
        jobs.collect(job_id, uid)
        return _audio(st["audio"])
    if st["status"] == "failed":
        jobs.collect(job_id, uid)
        return JSONResponse({"status": "failed", "error": st["error"]})
    return JSONResponse({"status": st["status"], "position": st["position"], "waited": st["waited"]})


@login_required
async def cancel_job(request: Request):
    uid = request.state.user["id"]
    job_id = request.path_params["job_id"]
    if not jobs or len(job_id) != 32 or not jobs.cancel(job_id, uid):
        return err("Not found.", 404)
    return JSONResponse({"ok": True})


@login_required
async def keep_last(request: Request):
    """Saves the sentence the patient just heard as an instant quick phrase."""
    uid = request.state.user["id"]
    last = LAST_SPOKEN.get(uid)
    if not last or time.time() - last[2] > 30 * 60:
        return err("Nothing recent to save. Speak a sentence first.", 409)
    text, wav, _ = last
    with db.connect() as c:
        p = c.execute("SELECT id FROM phrases WHERE user_id = ? AND text = ?", (uid, text)).fetchone()
        if p:
            pid = p["id"]
        else:
            n = c.execute("SELECT COUNT(*) FROM phrases WHERE user_id = ?", (uid,)).fetchone()[0]
            if n >= MAX_PHRASES:
                return err(f"You already have {MAX_PHRASES} quick phrases. Remove one first.", 409)
            pid = c.execute("INSERT INTO phrases(user_id, text) VALUES (?,?)", (uid, text)).lastrowid
    secs = audio.wav_seconds(wav)
    vault.write(uid, f"phraseaudio/p{pid}.enc", wav)
    with db.connect() as c:
        c.execute("INSERT OR REPLACE INTO phrase_audio(phrase_id, user_id, seconds) VALUES (?,?,?)",
                  (pid, uid, secs))
    LAST_SPOKEN.pop(uid, None)
    audit(uid, "phrase_kept", request)
    return JSONResponse({"ok": True})


@login_required
async def phrases(request: Request):
    uid = request.state.user["id"]
    if request.method == "POST":
        try:
            data = await read_json(request)
        except Exception:
            return err("Bad request.")
        text = " ".join(str(data.get("text", "")).split())[:200]
        if not text:
            return err("Type the phrase.")
        with db.connect() as c:
            n = c.execute("SELECT COUNT(*) FROM phrases WHERE user_id = ?", (uid,)).fetchone()[0]
            if n >= MAX_PHRASES:
                return err(f"Up to {MAX_PHRASES} quick phrases.", 409)
            c.execute("INSERT INTO phrases(user_id, text) VALUES (?,?)", (uid, text))
    with db.connect() as c:
        rows = c.execute("SELECT p.id, p.text, p.grp, a.phrase_id IS NOT NULL AS has_audio FROM phrases p "
                         "LEFT JOIN phrase_audio a ON a.phrase_id = p.id "
                         "WHERE p.user_id = ? ORDER BY p.id", (uid,)).fetchall()
    return JSONResponse([dict(r) for r in rows])


PHRASE_GROUPS = ("", "talk", "food", "feel", "family", "out")


@login_required
async def phrase_group(request: Request):
    uid = request.state.user["id"]
    try:
        data = await read_json(request)
    except Exception:
        return err("Bad request.")
    grp = data.get("grp")
    if grp not in PHRASE_GROUPS:
        return err("Unknown group.")
    with db.connect() as c:
        cur = c.execute("UPDATE phrases SET grp = ? WHERE id = ? AND user_id = ?",
                        (grp, request.path_params["phrase_id"], uid))
    if cur.rowcount == 0:
        return err("Not found.", 404)
    return JSONResponse({"ok": True})


@login_required
async def delete_phrase(request: Request):
    uid = request.state.user["id"]
    with db.connect() as c:
        cur = c.execute("DELETE FROM phrases WHERE id = ? AND user_id = ?",
                        (request.path_params["phrase_id"], uid))
    if cur.rowcount == 0:
        return err("Not found.", 404)
    vault.delete(uid, f"phraseaudio/p{int(request.path_params['phrase_id'])}.enc")
    return JSONResponse({"ok": True})


# ---------------------------------------------------------------- phrase library (from Kaggle)
WAV_NAME_RE = re.compile(r"^[A-Za-z0-9_\-]{1,80}\.wav$")
JSON_NAME_RE = re.compile(r"^phrases[A-Za-z0-9_\-]{0,40}\.json$")


def _check_wav(data: bytes) -> float:
    with wave.open(io.BytesIO(data)) as w:
        if w.getsampwidth() != 2 or w.getnchannels() not in (1, 2) or not 8000 <= w.getframerate() <= 48000:
            raise ValueError("unsupported wav")
        seconds = w.getnframes() / w.getframerate()
    if not 0.2 <= seconds <= 20:
        raise ValueError("bad length")
    return seconds


def _read_library(blob: bytes):
    """Reads a phrase-library zip IN MEMORY (nothing is unpacked to disk).
    Only files listed in phrases*.json, with safe names, that are real WAV files, are used."""
    items, skipped = [], 0
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        infos = [i for i in z.infolist() if not i.is_dir()]
        if len(infos) > MAX_LIBRARY_FILES:
            raise ValueError("too many files")
        by_name = {i.filename.rsplit("/", 1)[-1]: i for i in infos}
        manifests = [n for n in by_name if JSON_NAME_RE.match(n)]
        if not manifests:
            raise ValueError("no phrases.json")
        for m in manifests:
            if by_name[m].file_size > 1_000_000:
                raise ValueError("manifest too big")
            entries = json.loads(z.read(by_name[m]).decode("utf-8"))
            if not isinstance(entries, list):
                raise ValueError("bad manifest")
            for e in entries[:MAX_LIBRARY_FILES]:
                if not isinstance(e, dict):
                    skipped += 1
                    continue
                fname = str(e.get("file", ""))
                text = " ".join(str(e.get("text", "")).split())[:200]
                info = by_name.get(fname)
                if not text or not WAV_NAME_RE.match(fname) or info is None or info.file_size > 5_000_000:
                    skipped += 1
                    continue
                data = z.read(info)
                try:
                    seconds = _check_wav(data)
                except Exception:
                    skipped += 1
                    continue
                items.append((text, data, seconds))
    return items, skipped


@login_required
async def import_library(request: Request):
    uid = request.state.user["id"]
    if not voice_row(uid):
        return err("First confirm whose voice this is (My voice, step 1).", 409)
    if not limiter.allow(f"import:{uid}", 10, 3600):
        return err("Too many imports. Try again later.", 429)
    try:
        form = await request.form(max_files=1, max_fields=2)
    except Exception:
        return err("Upload failed.")
    upload = form.get("file")
    if not isinstance(upload, UploadFile):
        await form.close()
        return err("No file received.")
    blob = await upload.read(MAX_LIBRARY_ZIP_BYTES + 1)
    await form.close()
    if len(blob) > MAX_LIBRARY_ZIP_BYTES:
        return err("That zip is too big (max 100 MB).", 413)
    try:
        items, skipped = await run_in_threadpool(_read_library, blob)
    except Exception:
        return err("That isn't a phrase library zip from the Kaggle notebook.", 422)
    with db.connect() as c:
        waiting = c.execute("SELECT COUNT(*) FROM phrase_candidates WHERE user_id = ?", (uid,)).fetchone()[0]
    room = max(0, MAX_CANDIDATES - waiting)
    skipped += max(0, len(items) - room)
    added = 0
    for text, data, seconds in items[:room]:
        cid = uuid.uuid4().hex
        vault.write(uid, f"pending/c{cid}.enc", data)
        with db.connect() as c:
            c.execute("INSERT INTO phrase_candidates(id, user_id, text, seconds, created_at) VALUES (?,?,?,?,?)",
                      (cid, uid, text, seconds, time.time()))
        added += 1
    audit(uid, "library_import", request)
    return JSONResponse({"added": added, "skipped": skipped})


def _cand_id(request: Request) -> str | None:
    cid = request.path_params["cand_id"]
    return cid if len(cid) == 32 and all(ch in "0123456789abcdef" for ch in cid) else None


@login_required
async def list_pending(request: Request):
    with db.connect() as c:
        rows = c.execute("SELECT id, text, seconds FROM phrase_candidates WHERE user_id = ? "
                         "ORDER BY text, created_at", (request.state.user["id"],)).fetchall()
    return JSONResponse([dict(r) for r in rows])


@login_required
async def pending_audio(request: Request):
    uid, cid = request.state.user["id"], _cand_id(request)
    with db.connect() as c:
        row = c.execute("SELECT id FROM phrase_candidates WHERE id = ? AND user_id = ?", (cid, uid)).fetchone()
    data = vault.read(uid, f"pending/c{cid}.enc") if row else None
    if not data:
        return err("Not found.", 404)
    return Response(data, media_type="audio/wav", headers={"Cache-Control": "no-store"})


@login_required
async def keep_pending(request: Request):
    """The family picked this version: it becomes the phrase's audio. Other versions are thrown away."""
    uid, cid = request.state.user["id"], _cand_id(request)
    with db.connect() as c:
        row = c.execute("SELECT text, seconds FROM phrase_candidates WHERE id = ? AND user_id = ?",
                        (cid, uid)).fetchone()
    data = vault.read(uid, f"pending/c{cid}.enc") if row else None
    if not data:
        return err("Not found.", 404)
    with db.connect() as c:
        p = c.execute("SELECT id FROM phrases WHERE user_id = ? AND text = ?", (uid, row["text"])).fetchone()
        if p:
            pid = p["id"]
        else:
            n = c.execute("SELECT COUNT(*) FROM phrases WHERE user_id = ?", (uid,)).fetchone()[0]
            if n >= MAX_PHRASES:
                return err(f"You already have {MAX_PHRASES} quick phrases. Remove one first.", 409)
            pid = c.execute("INSERT INTO phrases(user_id, text) VALUES (?,?)", (uid, row["text"])).lastrowid
    vault.write(uid, f"phraseaudio/p{pid}.enc", data)
    with db.connect() as c:
        c.execute("INSERT OR REPLACE INTO phrase_audio(phrase_id, user_id, seconds) VALUES (?,?,?)",
                  (pid, uid, row["seconds"]))
        others = [r["id"] for r in c.execute("SELECT id FROM phrase_candidates WHERE user_id = ? AND text = ?",
                                             (uid, row["text"])).fetchall()]
        c.execute("DELETE FROM phrase_candidates WHERE user_id = ? AND text = ?", (uid, row["text"]))
    for other in others:
        vault.delete(uid, f"pending/c{other}.enc")
    audit(uid, "phrase_kept", request)
    return JSONResponse({"ok": True, "phrase_id": pid})


@login_required
async def delete_pending(request: Request):
    uid, cid = request.state.user["id"], _cand_id(request)
    with db.connect() as c:
        cur = c.execute("DELETE FROM phrase_candidates WHERE id = ? AND user_id = ?", (cid, uid))
    if cur.rowcount == 0:
        return err("Not found.", 404)
    vault.delete(uid, f"pending/c{cid}.enc")
    return JSONResponse({"ok": True})


# ---------------------------------------------------------------- middleware
SECURITY_HEADERS = [
    (b"content-security-policy", b"default-src 'self'; script-src 'self'; style-src 'self'; "
     b"img-src 'self' data:; media-src 'self' blob:; connect-src 'self'; object-src 'none'; "
     b"base-uri 'none'; form-action 'self'; frame-ancestors 'none'"),
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"permissions-policy", b"camera=(), geolocation=(), microphone=()"),
    (b"cross-origin-opener-policy", b"same-origin"),
]


LAN_ONLY = os.environ.get("OWNVOICE_LAN_ONLY", "1") != "0"


def _nearby(scope) -> bool:
    """True for this computer and devices on the home network (Wi-Fi). Anything else is refused,
    so even if the router ever forwarded the port, the internet couldn't reach the app."""
    client = scope.get("client")
    if not client:
        return True
    try:
        ip = ipaddress.ip_address(client[0])
    except ValueError:
        return False
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_private or ip.is_link_local


class Guard:
    """Pure ASGI middleware: size limit, CSRF check and security headers on every response."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode().lower(): v.decode("latin-1") for k, v in scope["headers"]}
        path, method = scope["path"], scope["method"]
        if LAN_ONLY and not _nearby(scope):
            r = Response("Not available.", status_code=403)
            return await r(scope, receive, send)

        async def reply(status, msg):
            r = JSONResponse({"error": msg}, status_code=status)
            await r(scope, receive, send_with_headers)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                hdrs = list(message.get("headers", []))
                hdrs += SECURITY_HEADERS
                if scope.get("scheme") == "https":
                    hdrs.append((b"strict-transport-security", b"max-age=31536000"))
                if path.startswith("/api/"):
                    hdrs.append((b"cache-control", b"no-store"))
                elif not any(k.lower() == b"cache-control" for k, _ in hdrs):
                    hdrs.append((b"cache-control", b"no-cache"))   # browser must check for a newer page
                message["headers"] = hdrs
            await send(message)

        if path.startswith("/api/") and method not in ("GET", "HEAD", "OPTIONS"):
            # CSRF: other websites can't add custom headers without our (non-existent) CORS approval
            if headers.get(CSRF_HEADER) != "1":
                return await reply(403, "Blocked: missing app header.")
            origin = headers.get("origin")
            if origin and urlparse(origin).netloc != headers.get("host"):
                return await reply(403, "Blocked: wrong origin.")
        try:
            length = int(headers.get("content-length", "0"))
        except ValueError:
            return await reply(400, "Bad request.")
        if length > MAX_REQUEST_BYTES:
            return await reply(413, "File too big (max 300 MB).")

        received = 0

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > MAX_REQUEST_BYTES:
                    raise ValueError("request too large")
            return message

        await self.app(scope, limited_receive, send_with_headers)


routes = [
    Route("/api/signup", signup, methods=["POST"]),
    Route("/api/login", login, methods=["POST"]),
    Route("/api/logout", logout, methods=["POST"]),
    Route("/api/logout-everywhere", logout_everywhere, methods=["POST"]),
    Route("/api/me", me),
    Route("/api/activity", activity),
    Route("/api/account/delete", delete_account, methods=["POST"]),
    Route("/api/voice/consent", consent, methods=["POST"]),
    Route("/api/voice/build", build_voice, methods=["POST"]),
    Route("/api/voice", delete_voice, methods=["DELETE"]),
    Route("/api/clips", list_clips),
    Route("/api/clips", upload_clip, methods=["POST"]),
    Route("/api/clips/{clip_id}", delete_clip, methods=["DELETE"]),
    Route("/api/clips/{clip_id}/words", clip_words, methods=["POST"]),
    Route("/api/clips/{clip_id}/audio", clip_audio),
    Route("/api/clips/{clip_id}/trim", trim_clip, methods=["POST"]),
    Route("/api/speak", speak, methods=["POST"]),
    Route("/api/backup/export", backup_export, methods=["POST"]),
    Route("/api/backup/restore", backup_restore, methods=["POST"]),
    Route("/api/recent", recent_list),
    Route("/api/recent/settings", recent_settings, methods=["POST"]),
    Route("/api/recent/clear", recent_clear, methods=["POST"]),
    Route("/api/recent/{rid}/audio", recent_audio),
    Route("/api/recent/{rid}", recent_delete, methods=["DELETE"]),
    Route("/api/convert", convert_text, methods=["POST"]),
    Route("/api/convert/remember", remember_words, methods=["POST"]),
    Route("/api/convert/forget", forget_words, methods=["POST"]),
    Route("/api/speak/jobs/{job_id}", speak_job),
    Route("/api/speak/jobs/{job_id}", cancel_job, methods=["DELETE"]),
    Route("/api/phrases/keep-last", keep_last, methods=["POST"]),
    Route("/api/phrases", phrases, methods=["GET", "POST"]),
    Route("/api/phrases/{phrase_id:int}", delete_phrase, methods=["DELETE"]),
    Route("/api/phrases/{phrase_id:int}/group", phrase_group, methods=["POST"]),
    Route("/api/library/import", import_library, methods=["POST"]),
    Route("/api/library/pending", list_pending),
    Route("/api/library/pending/{cand_id}/audio", pending_audio),
    Route("/api/library/pending/{cand_id}/keep", keep_pending, methods=["POST"]),
    Route("/api/library/pending/{cand_id}", delete_pending, methods=["DELETE"]),
    Mount("/", StaticFiles(directory=WEB_DIR, html=True)),
]

app = Starlette(routes=routes, middleware=[Middleware(Guard)])
