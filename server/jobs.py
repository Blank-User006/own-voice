"""Background queue for slow voice engines.

A sentence can take minutes on a laptop CPU, so /api/speak hands it to this queue and the page
checks back. Results live in memory only (typed sentences are never written to disk) and are
removed once collected or after 15 minutes.
"""
import queue
import threading
import time
import uuid

from .engines import EngineError
from .log import log, mmss

RESULT_TTL = 15 * 60
MAX_WAITING = 20


class Jobs:
    def __init__(self, engine, on_done=None):
        self.engine = engine
        self.on_done = on_done            # called with (job) after success, e.g. to cache quick phrases
        self._q = queue.Queue()
        self._jobs: dict = {}
        self._lock = threading.Lock()
        threading.Thread(target=self._worker, daemon=True).start()

    def submit(self, user_id: str, ref, text: str, extra=None) -> str:
        with self._lock:
            self._expire()
            mine = [j for j in self._jobs.values()
                    if j["user_id"] == user_id and j["status"] in ("waiting", "working")]
            if mine:
                raise BusyError("Still preparing your last sentence. Please wait for it to finish.")
            if sum(j["status"] == "waiting" for j in self._jobs.values()) >= MAX_WAITING:
                raise BusyError("The voice is busy right now. Please try again in a few minutes.")
            job_id = uuid.uuid4().hex
            self._jobs[job_id] = dict(id=job_id, user_id=user_id, text=text, status="waiting",
                                      created=time.time(), started=None, audio=None, error=None,
                                      extra=extra or {}, _ref=ref)
        self._q.put(job_id)
        return job_id

    def busy(self, user_id: str) -> bool:
        """True while one of this account's sentences is waiting or being made."""
        with self._lock:
            return any(j["user_id"] == user_id and j["status"] in ("waiting", "working")
                       for j in self._jobs.values())

    def status(self, job_id: str, user_id: str):
        """Returns the job only to its owner (anyone else gets None, same as 'not found')."""
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job["user_id"] != user_id:
                return None
            ahead = sum(1 for j in self._jobs.values()
                        if j["status"] == "waiting" and j["created"] < job["created"])
            return dict(status=job["status"], audio=job["audio"], error=job["error"], text=job["text"],
                        position=ahead, waited=round(time.time() - job["created"]))

    def cancel(self, job_id: str, user_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job["user_id"] != user_id:
                return False
            if job["status"] in ("waiting", "working"):
                job["cancel"] = True
                if job["status"] == "waiting":
                    job["status"], job["error"] = "failed", "Cancelled."
            return True

    def collect(self, job_id: str, user_id: str):
        with self._lock:
            job = self._jobs.get(job_id)
            if job and job["user_id"] == user_id and job["status"] in ("done", "failed"):
                del self._jobs[job_id]

    def _expire(self):
        now = time.time()
        for jid in [k for k, j in self._jobs.items()
                    if j["status"] in ("done", "failed") and now - j["created"] > RESULT_TTL]:
            del self._jobs[jid]

    def _worker(self):
        while True:
            job_id = self._q.get()
            with self._lock:
                job = self._jobs.get(job_id)
                if not job or job.get("cancel"):
                    continue
                job["status"], job["started"] = "working", time.time()
                ref, text = job.pop("_ref"), job["text"]
            log.info(f"sentence started ({len(text)} characters, waited {mmss(job['started'] - job['created'])})")
            self.engine.cancelled = lambda j=job: bool(j.get("cancel"))
            try:
                audio = self.engine.synthesize(ref, text)
                if job.get("cancel"):
                    raise EngineError("Cancelled.")
                with self._lock:
                    job["audio"], job["status"] = audio, "done"
                if self.on_done:
                    try:
                        self.on_done(job)
                    except Exception as e:
                        print("after-job step failed:", e)
            except EngineError as e:
                with self._lock:
                    job["error"], job["status"] = str(e), "failed"
            except Exception as e:
                log.info(f"voice engine error: {type(e).__name__}: {e}")
                with self._lock:
                    job["error"], job["status"] = "The voice engine had a problem. Check the server window.", "failed"


class BusyError(Exception):
    pass
