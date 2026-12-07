"""Voice engines. Pick one with OWNVOICE_ENGINE.

test     : no AI. Plays one soft beep per word, so you can test the whole app on any laptop.
testslow : the same beeps, but pretends to take a few seconds (to test the "Preparing..." screen).
indicf5  : real voice in Tamil/Hindi/Tanglish with AI4Bharat's IndicF5 (MIT licence).
           Needs `pip install -r requirements-indicf5.txt` and a Hugging Face login.
           Slow on a normal laptop (minutes per sentence), seconds on an NVIDIA GPU.
"""
import math
import os
import random
import re
import struct
import threading
import time
import wave
import io
from collections import OrderedDict
from dataclasses import dataclass

from .audio import make_wav
from .config import SAMPLE_RATE
from .log import log, mmss

AI_LABEL = "AI-generated voice (Own Voice app)"


@dataclass
class VoiceRef:
    user_id: str
    version: int
    wav: bytes                 # cleaned reference sample of this account's voice
    transcript: str | None     # exact words spoken in the sample


class EngineError(Exception):
    """A message that is safe to show to the patient."""


class TestEngine:
    name = "test"
    slow = False
    max_chars = 600
    needs_words = False

    def synthesize(self, ref: VoiceRef, text: str) -> bytes:
        words = max(1, min(len(text.split()), 40))
        rate, pcm = SAMPLE_RATE, bytearray()
        for i in range(words):
            freq = 330 + 40 * (i % 4)
            for n in range(int(rate * 0.16)):
                env = math.sin(math.pi * n / (rate * 0.16))
                pcm += struct.pack("<h", int(9000 * env * math.sin(2 * math.pi * freq * n / rate)))
            pcm += b"\x00\x00" * int(rate * 0.08)
        return make_wav(bytes(pcm), rate, AI_LABEL)


class SlowTestEngine(TestEngine):
    """Beeps, but behaves like IndicF5: slow, max 200 characters, needs the words of a clip."""
    name = "testslow"
    slow = True
    max_chars = 200
    needs_words = True

    def synthesize(self, ref, text):
        wait = float(os.environ.get("OWNVOICE_TESTSLOW_SECONDS", "4"))
        end = time.time() + wait
        while time.time() < end:
            if getattr(self, "cancelled", lambda: False)():
                raise EngineError("Cancelled.")
            time.sleep(0.1)
        log.info(f"  try 1: OK  {mmss(wait)}")
        return super().synthesize(ref, text)


# ------------------------------------------------------------------ IndicF5
# The recipe we found by testing:
#  1. end the sentence with . ? or !
#  2. add a short throwaway sentence after it, because the model clips whatever it says LAST
#  3. cut at the END of the longest pause between the two sentences
#  4. check the length makes sense; if not, try again with a different random seed
# No commas inside: a comma makes the model pause INSIDE the throwaway sentence, and the
# cutter could pick that pause and leave a throwaway word in.
TAILS = [
    " அப்புறம் பேசலாம்.",
    " போயிட்டு வரேன்.",
    " நாளைக்கு பாக்கலாம்.",
    " டாட்டா பை.",
]
# Hindi sentences get a Hindi throwaway sentence: switching language mid-way makes the model
# run the two sentences together, with no clear pause to cut at.
TAILS_HI = [
    " फिर मिलेंगे।",
    " बाद में बात करेंगे।",
    " चलो अलविदा।",
    " अच्छा चलता हूँ।",
]
DEVANAGARI = re.compile(r"[\u0900-\u097F]")
_MEM_AUDIO: dict = {}          # "mem://..." -> (numpy samples, sample rate). Voices stay in memory, never on disk.


def _words(s: str) -> set:
    return set(re.findall(r"[^\s\.\,\?\!।]+", s))


def pick_tail(text: str) -> str:
    """A throwaway sentence in the same language, sharing no words with what the patient typed."""
    used = _words(text)
    hindi = bool(DEVANAGARI.search(text))
    for tail in (TAILS_HI if hindi else TAILS):
        if not (_words(tail) & used):
            return tail
    return " हम्म।" if hindi else " ம்ம்."  # fallback: a short hum


def prepare_spoken(text: str) -> str:
    spoken = " ".join(text.split())
    if spoken and spoken[-1] not in ".?!।":
        spoken += "।" if DEVANAGARI.search(spoken) else "."
    return spoken


def find_cut(a, sr: int, expected_s: float, soft: bool = False, debug: list | None = None):
    """Cut at the END of the LONGEST pause near where the real sentence should end.
    Tiny gaps inside words (from sounds like க், ட், ஷ) are ignored.
    soft=True is a second look for voices whose pauses aren't fully silent (a little hiss or
    breath, common with phone recordings): anything 25 dB below the loudest part counts as quiet,
    and 120 ms is enough. The length checks afterwards stay just as strict."""
    import numpy as np
    frame = int(sr * 0.02)
    n = len(a) // frame
    if n < 3:
        return None
    e = np.sqrt(np.mean(a[: n * frame].reshape(n, frame) ** 2, axis=1)) + 1e-9
    db = 20 * np.log10(e / e.max())
    if soft:
        quiet = db < -25                              # breathy or hissy pauses still count
        min_frames = 6
    else:
        quiet = db < -35
        min_frames = 8
    gaps, i = [], 0
    while i < n:
        if quiet[i]:
            j = i
            while j < n and quiet[j]:
                j += 1
            if j - i >= min_frames and i > 0 and j < n:   # 160 ms+ (soft: 120 ms+) with speech on both sides
                gaps.append((i * 0.02, j * 0.02))
            i = j
        else:
            i += 1
    if debug is not None:
        debug.extend(gaps)
    lo, hi = expected_s * 0.6 - 0.2, expected_s * 1.5 + 0.7
    candidates = [g for g in gaps if lo <= g[0] <= hi]
    if not candidates:
        return None
    # A pause BETWEEN two of the patient's own words can look just like the end of the sentence
    # (short sentences especially). So prefer pauses that come late enough to be the real end;
    # only if there are none, fall back to the others (the length check then rejects them).
    late = [g for g in candidates if g[1] >= expected_s * 0.75]
    start, end = max(late or candidates, key=lambda g: g[1] - g[0])
    return a, end


def cut_at(a, sr: int, end: float):
    import numpy as np
    out = a[: int((end - 0.04) * sr)].copy()
    fade = min(len(out), int(sr * 0.02))
    out[-fade:] *= np.linspace(1, 0, fade)
    return out


DEBUG_AUDIO = os.environ.get("OWNVOICE_DEBUG_AUDIO") == "1"


def _debug_save(a, sr, attempt, total, expected, gaps, found):
    """Only with OWNVOICE_DEBUG_AUDIO=1: keeps each try as a .wav in logs/debug on THIS computer,
    and writes the timings (never the words) to the log, to see why a try was rejected."""
    import numpy as np
    from .config import LOG_DIR
    folder = LOG_DIR / "debug"
    folder.mkdir(parents=True, exist_ok=True)
    name = time.strftime("%Y%m%d-%H%M%S") + f"-try{attempt}.wav"
    pcm = (np.clip(a, -1, 1) * 32767).astype("<i2").tobytes()
    (folder / name).write_bytes(make_wav(pcm, sr, AI_LABEL))
    gap_txt = ", ".join(f"{g0:.2f}-{g1:.2f}s" for g0, g1 in gaps) or "none"
    cut = f"{found[1]:.2f}s" if found else "none"
    log.info(f"    debug {name}: total {total:.2f}s, expected end {expected:.2f}s, pauses {gap_txt}, cut {cut}")


class IndicF5Engine:
    name = "indicf5"
    slow = True
    max_chars = 200
    needs_words = True

    def __init__(self, infer=None):
        self._model = None
        self._device = None
        self._infer = infer                 # tests can pass a fake model here
        self._lock = threading.Lock()
        self._refs: OrderedDict = OrderedDict()
        self.steps = int(os.environ.get("OWNVOICE_STEPS", "0")) or None   # None = 32 on GPU, 16 on CPU
        self.tries = int(os.environ.get("OWNVOICE_TRIES", "3"))
        self.speed = float(os.environ.get("OWNVOICE_SPEED", "0.8"))
        self.load_error = None

    # ---- loading ---------------------------------------------------------
    def _load(self):
        if self._infer is not None:
            return
        if self._model is not None:
            return
        import soundfile as sf
        import torch
        import torchaudio
        from transformers import AutoModel

        def load_audio(path, *args, **kwargs):
            if isinstance(path, str) and path in _MEM_AUDIO:
                pcm, sr = _MEM_AUDIO[path]
                return torch.from_numpy(pcm.copy()).unsqueeze(0), sr
            data, sr = sf.read(path, dtype="float32", always_2d=True)
            return torch.from_numpy(data.T.copy()), sr

        torchaudio.load = load_audio          # read the voice from memory, not from a file
        model = AutoModel.from_pretrained("ai4bharat/IndicF5", trust_remote_code=True)
        for part in ("ema_model", "vocoder"):
            m = getattr(model, part)
            if hasattr(m, "_orig_mod"):       # remove the torch.compile wrapper (needs a C++ compiler)
                setattr(model, part, m._orig_mod)
        self._device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        self._model = model.eval().to(self._device)
        if self.steps is None:
            self.steps = 32 if self._device.type == "cuda" else 16

    def warm_up(self):
        """Load the model in the background when the server starts, so the first sentence is quicker."""
        def run():
            try:
                t = time.time()
                with self._lock:
                    self._load()
                log.info(f"IndicF5 ready on {self._device} ({self.steps} steps) - loaded in {mmss(time.time() - t)}")
            except Exception as e:     # shown in the server window and to the patient later
                self.load_error = f"{type(e).__name__}: {e}"
                log.info(f"IndicF5 could not load: {self.load_error}")
        threading.Thread(target=run, daemon=True).start()

    # ---- the voice sample, kept in memory only ----------------------------
    def _ref(self, ref: VoiceRef):
        key = f"mem://{ref.user_id}/{ref.version}"
        if key not in _MEM_AUDIO:
            import numpy as np
            with wave.open(io.BytesIO(ref.wav)) as w:
                sr = w.getframerate()
                pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype("float32") / 32768
            pcm = pcm[: sr * 15]                                         # the model uses at most 15 s
            pcm = np.concatenate([pcm, np.zeros(int(sr * 0.05), dtype="float32")])
            _MEM_AUDIO[key] = (pcm, sr)
            self._refs[key] = True
            while len(self._refs) > 8:
                old, _ = self._refs.popitem(last=False)
                _MEM_AUDIO.pop(old, None)
        words = ref.transcript.strip()
        words = words + " " if words.endswith(".") else words + ". "
        return key, words, len(_MEM_AUDIO[key][0]) / _MEM_AUDIO[key][1]

    def forget(self, user_id: str):
        for key in [k for k in list(_MEM_AUDIO) if k.startswith(f"mem://{user_id}/")]:
            _MEM_AUDIO.pop(key, None)
            self._refs.pop(key, None)

    # ---- one try ----------------------------------------------------------
    def _generate(self, ref_key, ref_words, text, seed):
        if self._infer is not None:
            return self._infer(ref_key, ref_words, text, seed)
        import inspect
        import torch
        from f5_tts.infer.utils_infer import infer_process
        wanted = dict(nfe_step=self.steps, speed=self.speed, mel_spec_type="vocos", device=self._device,
                      show_info=lambda *a, **k: None)
        accepted = inspect.signature(infer_process).parameters
        torch.manual_seed(seed)
        with torch.inference_mode():
            a, sr, _ = infer_process(ref_key, ref_words, text, self._model.ema_model, self._model.vocoder,
                                     **{k: v for k, v in wanted.items() if k in accepted})
        return a, int(sr)

    def synthesize(self, ref: VoiceRef, text: str) -> bytes:
        import numpy as np
        if not ref.transcript:
            raise EngineError("Add the exact words to one clean 3-15 second clip, then tap Make my voice again.")
        spoken = prepare_spoken(text)
        tail = pick_tail(spoken)
        with self._lock:                  # one sentence at a time
            if self.load_error:
                raise EngineError("The voice model couldn't start. Check the server window.")
            self._load()
            ref_key, ref_words, _ = self._ref(ref)
            started = time.time()
            for attempt in range(1, self.tries + 1):
                if getattr(self, "cancelled", lambda: False)():
                    log.info(f"  try {attempt}: skipped (cancelled)")
                    raise EngineError("Cancelled.")
                t = time.time()
                a, sr = self._generate(ref_key, ref_words, spoken + tail, random.randrange(1 << 30))
                took = mmss(time.time() - t)
                a = np.asarray(a, dtype=np.float32)
                if not np.isfinite(a).all() or np.max(np.abs(a)) == 0:
                    log.info(f"  try {attempt}: rejected (broken audio)  {took}")
                    continue
                a = a / np.max(np.abs(a)) * 0.9
                total = len(a) / sr
                share = len(spoken.encode()) / len((spoken + tail).encode())
                expected = total * share
                gaps_seen: list = []
                found = find_cut(a, sr, expected, debug=gaps_seen)
                soft = found is None
                if soft:                                   # second look, for softer pauses
                    found = find_cut(a, sr, expected, soft=True, debug=gaps_seen)
                if DEBUG_AUDIO:
                    _debug_save(a, sr, attempt, total, expected, gaps_seen, found)
                if found is None:
                    log.info(f"  try {attempt}: rejected (no clear pause)  {took}")
                    continue
                _, end = found
                kept, thrown = end, total - end
                if kept < expected * 0.75:
                    log.info(f"  try {attempt}: rejected (cut too early)  {took}")
                    continue
                if kept > expected * 1.45 + 0.5:          # + 0.5 s: short sentences vary more
                    log.info(f"  try {attempt}: rejected (cut too late)  {took}")
                    continue
                if thrown < (total - expected) * 0.6:                # part of the throwaway sentence was kept
                    log.info(f"  try {attempt}: rejected (throwaway word left in)  {took}")
                    continue
                note = "  (soft pause)" if soft else ""
                log.info(f"  try {attempt}: OK{note}  {took}   (total {mmss(time.time() - started)})")
                cut = cut_at(a, sr, end)
                pcm = (np.clip(cut, -1, 1) * 32767).astype("<i2").tobytes()
                return make_wav(pcm, sr, AI_LABEL)
        log.info(f"  gave up after {self.tries} tries (total {mmss(time.time() - started)})")
        raise EngineError("Couldn't make a clean version this time. Try again, or reword it slightly.")


def get_engine(name: str):
    if name == "indicf5":
        return IndicF5Engine()
    if name == "testslow":
        return SlowTestEngine()
    if name == "test":
        return TestEngine()
    raise RuntimeError(f"Unknown OWNVOICE_ENGINE '{name}'. Use 'test', 'testslow' or 'indicf5'.")