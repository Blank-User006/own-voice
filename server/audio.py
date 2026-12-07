"""Turns uploaded videos / voice notes into clean speech using ffmpeg.

Uploaded files are untrusted, so ffmpeg is locked down:
- only real audio/video formats are allowed (no playlists, which can be abused to read other files)
- only local file access, no network
- arguments passed as a list (no shell), with time limits
"""
import io
import json
import shutil
import struct
import subprocess
import wave

from .config import MAX_CLIP_SECONDS, MAX_INPUT_SECONDS, SAMPLE_RATE

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
ALLOWED_FORMATS = "mov,mp4,m4a,3gp,matroska,webm,wav,mp3,ogg,flac,aac,amr"
SAFE_INPUT = ["-protocol_whitelist", "file", "-format_whitelist", ALLOWED_FORMATS]

# remove rumble, reduce background noise, even out loudness, cut long pauses
CLEAN_FILTER = (
    "highpass=f=70,afftdn=nf=-25,"
    "silenceremove=start_periods=1:start_threshold=-45dB:"
    "stop_periods=-1:stop_duration=0.6:stop_threshold=-45dB,"
    "loudnorm=I=-20:TP=-2"
)


class AudioError(Exception):
    pass


def check_tools():
    if not FFMPEG or not FFPROBE:
        raise RuntimeError("ffmpeg is not installed or not on PATH. See README.")


def probe(path) -> float:
    try:
        out = subprocess.run(
            [FFPROBE, "-v", "error", *SAFE_INPUT, "-show_entries",
             "format=duration:stream=codec_type", "-of", "json", str(path)],
            capture_output=True, timeout=60, check=True, stdin=subprocess.DEVNULL).stdout
        info = json.loads(out)
    except Exception:
        raise AudioError("That file isn't a supported audio or video file.")
    if not any(s.get("codec_type") == "audio" for s in info.get("streams", [])):
        raise AudioError("That file has no sound in it.")
    try:
        dur = float(info["format"]["duration"])
    except Exception:
        dur = 0.0
    if dur > MAX_INPUT_SECONDS:
        raise AudioError("That file is too long (max 3 hours).")
    return dur


def clean_to_wav(src, dst):
    try:
        subprocess.run(
            [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", *SAFE_INPUT,
             "-i", str(src), "-map", "0:a:0", "-vn", "-sn", "-dn",
             "-ac", "1", "-ar", str(SAMPLE_RATE), "-af", CLEAN_FILTER,
             "-t", str(MAX_CLIP_SECONDS), "-c:a", "pcm_s16le", "-f", "wav", "-y", str(dst)],
            capture_output=True, timeout=900, check=True, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise AudioError("Processing took too long. Try a shorter clip.")
    except subprocess.CalledProcessError:
        raise AudioError("Couldn't read the sound from that file.")


def wav_seconds(data: bytes) -> float:
    with wave.open(io.BytesIO(data)) as w:
        return w.getnframes() / float(w.getframerate())


def wav_frames(data: bytes) -> tuple[bytes, int]:
    with wave.open(io.BytesIO(data)) as w:
        return w.readframes(w.getnframes()), w.getframerate()


def build_reference(clips: list[bytes], max_seconds: float = 20.0) -> bytes:
    """Joins pieces of the longest clips into one ~20 s sample of the voice."""
    out, rate, need = bytearray(), SAMPLE_RATE, int(max_seconds * SAMPLE_RATE) * 2
    for data in clips:
        frames, rate = wav_frames(data)
        # skip the first second of each clip (often a cough, a click or someone else)
        start = min(rate * 2, max(0, len(frames) - rate * 2 * 3))
        start -= start % 2
        out += frames[start:start + (need - len(out))]
        if len(out) >= need:
            break
    return make_wav(bytes(out), rate)


def make_wav(pcm16: bytes, rate: int, comment: str | None = None) -> bytes:
    """Mono 16-bit WAV. Generated speech is labelled as AI-made inside the file."""
    chunks = b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
    if comment:
        text = comment.encode() + b"\x00"
        if len(text) % 2:
            text += b"\x00"
        info = b"INFO" + b"ICMT" + struct.pack("<I", len(text)) + text
        chunks += b"LIST" + struct.pack("<I", len(info)) + info
    if len(pcm16) % 2:
        pcm16 = pcm16[:-1]
    chunks += b"data" + struct.pack("<I", len(pcm16)) + pcm16
    return b"RIFF" + struct.pack("<I", 4 + len(chunks)) + b"WAVE" + chunks


def cut_wav(data: bytes, start: float, end: float) -> bytes:
    """Keeps only the part between start and end (in seconds)."""
    frames, rate = wav_frames(data)
    a = int(start * rate) * 2
    b = int(end * rate) * 2
    return make_wav(frames[a:b], rate)