"""Tanglish / Hinglish converter: English letters -> Tamil or Hindi letters.

Each English-letter word is looked up in three places, in this order:
  1. the account's own corrections (kept encrypted in that account's folder),
  2. a built-in list of common words (server/xlit_words.py),
  3. a small transliteration model (Indic-Transliterate, Apache 2.0, ONNX, runs on the CPU).
Words already in Tamil/Hindi letters, numbers and punctuation are left exactly as they are.
Nothing here is logged; the patient's text is never written anywhere by this module.
"""
from __future__ import annotations

import json
import os
import re
import threading
from functools import lru_cache
from pathlib import Path

from .config import BASE_DIR
from .log import log
from .xlit_words import WORDS

MODEL_DIR = Path(os.environ.get("OWNVOICE_XLIT_DIR", BASE_DIR / "models" / "xlit" / "onnx_model"))
LANGS = {"ta": 3, "hi": 5}          # direction ids from the model's config.json (en-ta, en-hi)
BOS, EOS = 0, 1
MAX_WORD = 30                       # longer "words" are left alone
MAX_PERSONAL = 3000                 # corrections kept per account
WORD_RE = re.compile(r"[A-Za-z]+(?:'[A-Za-z]+)?")
NATIVE_OK = {
    "ta": re.compile(r"^[஀-௿‌‍]+$"),
    "hi": re.compile(r"^[ऀ-ॿ‌‍]+$"),
}


class _Model:
    """Loads the ONNX model on first use. If it isn't installed, `ok` stays False and
    only the word lists are used."""

    def __init__(self):
        self.lock = threading.Lock()
        self.loaded = False
        self.ok = False
        self.enc = self.dec = self.tok = None

    def load(self):
        with self.lock:
            if self.loaded:
                return self.ok
            self.loaded = True
            if os.environ.get("OWNVOICE_XLIT") == "fake":      # for tests without the model
                self.ok = True
                return True
            try:
                import onnxruntime as ort
                from tokenizers import Tokenizer
                opts = ort.SessionOptions()
                opts.intra_op_num_threads = 1
                self.enc = ort.InferenceSession(str(MODEL_DIR / "encoder.onnx"), opts,
                                                providers=["CPUExecutionProvider"])
                self.dec = ort.InferenceSession(str(MODEL_DIR / "decoder.onnx"), opts,
                                                providers=["CPUExecutionProvider"])
                self.tok = Tokenizer.from_file(str(MODEL_DIR / "tokenizer.json"))
                self.ok = True
                log.info("Tanglish converter ready.")
            except Exception as e:      # missing files or packages: fall back to word lists
                log.warning("Tanglish converter model not available (%s). Using the word list only.",
                            type(e).__name__)
            return self.ok

    def guesses(self, word: str, lang: str, beams: int = 4, keep: int = 3) -> list[str]:
        if not self.load():
            return []
        if os.environ.get("OWNVOICE_XLIT") == "fake":
            return _fake(word, lang)
        import numpy as np
        ids = self.tok.encode(word).ids
        src = np.array([[LANGS[lang]] + ids + [EOS]], dtype=np.int64)
        mask = np.ones(src.shape, dtype=bool)
        memory = self.enc.run(None, {"src_ids": src, "src_mask": mask})[0]
        live, done = [([BOS], 0.0)], []
        for _ in range(len(ids) * 4 + 10):
            n = len(live)
            logits = self.dec.run(None, {
                "tgt_ids": np.array([s for s, _ in live], dtype=np.int64),
                "memory": np.repeat(memory, n, axis=0),
                "src_mask": np.repeat(mask, n, axis=0)})[0][:, -1, :].astype(np.float64)
            options = []
            for (seq, score), row in zip(live, logits):
                row = row - row.max()
                lp = row - np.log(np.exp(row).sum())
                for t in np.argsort(lp)[-beams:]:
                    options.append((seq + [int(t)], score + float(lp[t])))
            options.sort(key=lambda o: o[1], reverse=True)
            live = []
            for seq, score in options[:beams]:       # only the best few may continue or finish
                if seq[-1] == EOS:
                    done.append((seq[1:-1], score / len(seq)))
                else:
                    live.append((seq, score))
            if not live or len(done) >= beams:
                break
        done.sort(key=lambda d: d[1], reverse=True)
        out = []
        for seq, _ in done:
            text = self.tok.decode(seq, skip_special_tokens=True).strip()
            # drop guesses that stop half-way through a letter or contain other scripts
            if text and "�" not in text and NATIVE_OK[lang].match(text) and text not in out:
                out.append(text)
        return out[:keep]


MODEL = _Model()


@lru_cache(maxsize=4096)
def model_guesses(word: str, lang: str) -> tuple[str, ...]:
    try:
        return tuple(MODEL.guesses(word, lang))
    except Exception as e:
        log.warning("Tanglish converter failed on a word (%s).", type(e).__name__)
        return ()


def model_ready() -> bool:
    return MODEL.load()


def convert(text: str, lang: str, personal: dict[str, str]) -> list[dict]:
    """Split text into pieces. English-letter words get options; everything else is kept.
    Returns [{"keep": "..."} | {"src": "word", "options": [...], "from": "mine|list|model|none"}]."""
    pieces, pos = [], 0
    for m in WORD_RE.finditer(text):
        if m.start() > pos:
            pieces.append({"keep": text[pos:m.start()]})
        word = m.group(0)
        key = word.lower().replace("'", "")
        if len(key) > MAX_WORD:
            pieces.append({"keep": word})
        else:
            options, source = [], "none"
            mine = personal.get(key)
            if mine:
                options.append(mine); source = "mine"
            listed = WORDS.get(lang, {}).get(key, [])
            if listed and source == "none":
                source = "list"
            options += [o for o in listed if o not in options]
            guesses = model_guesses(key, lang)
            if guesses and source == "none":
                source = "model"
            options += [g for g in guesses if g not in options]
            pieces.append({"src": word, "options": options[:5], "from": source})
        pos = m.end()
    if pos < len(text):
        pieces.append({"keep": text[pos:]})
    return pieces


def clean_pair(latin: str, native: str, lang: str) -> tuple[str, str] | None:
    """Checks one correction before it is saved."""
    key = str(latin).lower().replace("'", "")
    native = " ".join(str(native).split())
    if not re.fullmatch(r"[a-z]{1,30}", key):
        return None
    if not native or len(native) > 40:
        return None
    if not all(NATIVE_OK[lang].match(part) for part in native.split(" ")):
        return None
    return key, native


# ---- personal corrections, encrypted per account ----

def personal_name(lang: str) -> str:
    return f"words/{lang}.enc"


def load_personal(vault, user_id: str, lang: str) -> dict[str, str]:
    raw = vault.read(user_id, personal_name(lang))
    if not raw:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
        return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}
    except Exception:
        return {}


def save_personal(vault, user_id: str, lang: str, words: dict[str, str]):
    if len(words) > MAX_PERSONAL:       # keep the most recent ones (dicts keep insertion order)
        words = dict(list(words.items())[-MAX_PERSONAL:])
    vault.write(user_id, personal_name(lang), json.dumps(words, ensure_ascii=False).encode("utf-8"))


# ---- a crude stand-in used only by the automatic tests (OWNVOICE_XLIT=fake) ----

_FAKE_TA = [("th", "த"), ("sh", "ஷ"), ("ch", "ச"), ("ng", "ங்க"), ("k", "க"), ("g", "க"), ("s", "ச"),
            ("t", "ட"), ("d", "ட"), ("n", "ன"), ("p", "ப"), ("b", "ப"), ("m", "ம"), ("y", "ய"),
            ("r", "ர"), ("l", "ல"), ("v", "வ"), ("w", "வ"), ("j", "ஜ"), ("h", "ஹ"), ("f", "ஃப"),
            ("z", "ஸ"), ("c", "க"), ("q", "க"), ("x", "க்ஸ")]
_FAKE_V = [("aa", "ா", "ஆ"), ("ee", "ீ", "ஈ"), ("oo", "ூ", "ஊ"), ("ai", "ை", "ஐ"), ("a", "", "அ"),
           ("i", "ி", "இ"), ("u", "ு", "உ"), ("e", "ெ", "எ"), ("o", "ொ", "ஒ")]


def _fake(word: str, lang: str) -> list[str]:
    if lang != "ta":
        return ["क" * min(3, len(word))]
    out, i, w = "", 0, word.lower()
    while i < len(w):
        for lat, ta in _FAKE_TA:
            if w.startswith(lat, i):
                i += len(lat)
                for vl, sign, _ in _FAKE_V:
                    if w.startswith(vl, i):
                        out += ta + sign; i += len(vl); break
                else:
                    out += ta + "்"
                break
        else:
            for vl, _, letter in _FAKE_V:
                if w.startswith(vl, i):
                    out += letter; i += len(vl); break
            else:
                i += 1
    return [out] if out else []
