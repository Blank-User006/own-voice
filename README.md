# Own Voice 🗣️

**Type it. Tap it. Hear it in your own voice.**

Own Voice is a free app for people who have lost their voice, for example after throat-cancer surgery. Family members upload old recordings — WhatsApp voice notes, videos, call recordings — and the app learns that person's voice. The person then types what they want to say and hears it spoken **in their own voice**, in **Tamil, Hindi and Tanglish** (Tamil mixed with English).

It runs on an ordinary laptop with no graphics card and no paid services, and opens in any browser, including on a phone.

> Built by **Anuradha S** as a personal project.

---

## Current features

- **Your own voice** — a 10–15 second clean clip is enough for the voice model to copy the voice (AI4Bharat's IndicF5).
- **Tanglish typing** — type `naan office ku poren` in English letters; a "Check the Tamil" card turns it into நான் ஆஃபீஸ் க்கு போறேன் word by word. Tap a word to pick another spelling; corrections are remembered for that account.
- **Instant quick phrases** — everyday phrases in pastel tiles with icons, sorted into groups (Talk, Food, Feelings, Family, Out). Phrases made ahead of time play instantly.
- **Recent sentences** — anything already said plays again instantly.
- **Help button** — one tap fills the screen with "எனக்கு உதவி வேணும் / I need help" and plays it loudly.
- **Phrase packs** — make many phrases at once on a free GPU (Kaggle), then listen and keep the best version of each.
- **Hindi too** — type `mujhe paani chahiye`, switch the check card to हिन्दी, and it becomes मुझे पानी चाहिए, spoken in the same voice.
- **Bigger text** mode, dark mode, and works on a phone over home Wi-Fi.
- **Locked backups** — download everything as one password-protected file and restore it on another computer.

## Limitations

- **New sentences are slow on a laptop** — about 3–4 minutes each on a normal CPU (seconds on an NVIDIA GPU). Quick phrases, recent sentences and phrase packs are instant.
- **The laptop has to be on.** The app runs on the person's own computer; a phone can use it only on the same home Wi-Fi, and only as a shortcut (installing as a full app needs https).
- **Voice likeness depends on the recording.** A clean clip gives about 90% similarity in our tests; noisy or very short recordings sound less like the person.
- **One clean 3–15 second clip with its exact words** must be typed in once before new sentences work.
- **Tamil and Hindi only** for now. Hindi spoken with a Tamil voice sample may carry a slight Tamil accent, and English words are spoken through Tamil spelling (Tanglish).
- **The converter can guess wrong**, especially for English words whose spelling isn't phonetic (e.g. "night"). Wrong words can be fixed once and are remembered.
- **Up to 200 characters per sentence**, one sentence made at a time.
- **Other voices in family videos** have to be trimmed out by hand.
- **No control over emotion or tone** yet.
- **Not a medical device** — it's a personal project and hasn't been clinically tested.

## Privacy and security

Each voice belongs to exactly one account. The app has **no way to choose a voice** — the server always uses the voice of whoever is logged in.

- Voices, recordings, phrases and recent sentences are **encrypted with a key unique to each account**.
- Passwords are hashed with scrypt; login cookies are HttpOnly and SameSite=Strict; repeated wrong passwords lock the account.
- Protection against CSRF, script injection (strict Content-Security-Policy), clickjacking and malicious uploads.
- The private log records timings only — **never what the patient types**.
- Typed sentences are kept only in the account's own encrypted *Recent sentences* (last 30, can be switched off, which deletes them).
- Before uploading, the user must say whose voice it is and confirm they have permission. This is recorded.
- Generated audio is labelled "AI-generated" inside the file.
- By default the server only accepts this computer and devices on the home network.

There are 130 automatic checks for security, privacy, the job queue, the converter and backups:

```
python tests/security_test.py
python tests/slow_engine_test.py
python tests/xlit_test.py
python tests/backup_test.py
```

## How it works

| Part | What it does |
|---|---|
| **IndicF5** (AI4Bharat, MIT) | Copies the voice from a short clip and speaks new Tamil and Hindi sentences (it also supports other Indian languages). |
| **Clean endings** | The model tends to clip its last word, so the app adds a short throwaway sentence, finds the pause before it, cuts there, checks the length, and retries if anything looks wrong. |
| **Indic-Transliterate** (Apache 2.0, ONNX) | Turns English-letter words into Tamil or Hindi letters, together with a built-in list of about 300 common Tanglish words and each account's own corrections. |
| **Background queue** | New sentences take a few minutes on a laptop CPU, so they are made in the background while quick phrases keep working. |
| **Starlette + SQLite** | A small Python server; the screens are plain HTML, CSS and JavaScript (no frameworks, no outside scripts). |

---

## Future scope

- **Seconds instead of minutes** — train a small, fast personal voice (e.g. Piper) from speech made by IndicF5, or run on a GPU server.
- **Proper online version** with https, so it works anywhere and installs as a full app on phones.
- **Bigger ready-made phrase packs** for everyday Tanglish conversation.
- **Automatic speaker separation** (diarization) to pick out the patient's voice from family videos.
- **More languages** — Telugu, Malayalam and Kannada (the voice model and the converter already support them).
- **Emotion and tone** choices (happy, calm, urgent), and **word prediction** for faster typing.
- **An inaudible watermark** in generated audio (e.g. AudioSeal), on top of the current AI label.
- **Caregiver accounts** that can help set up and manage phrases without access to the voice itself.

---

## Run it yourself

You need **Python 3.12** and **ffmpeg** (Windows: `winget install Gyan.FFmpeg`).

### 1. Try it in test mode (no AI, any laptop)

```powershell
python -m venv .venv
.venv\Scripts\activate
python -m pip install -r requirements.txt
python run.py
```

Open **http://localhost:8000**, create an account and set up a voice. In test mode you hear **beeps** instead of a voice — this lets you try every screen quickly.

### 2. Turn on the real voice

1. Make a free account at huggingface.co, open **huggingface.co/ai4bharat/IndicF5** and accept its terms.
2. Create a **Read** token and log in on this computer:
   ```powershell
   $env:HF_TOKEN = (Get-Clipboard -Raw).Trim()      # after copying the token
   python -c "import os; from huggingface_hub import login; login(token=os.environ['HF_TOKEN'])"
   Remove-Item Env:HF_TOKEN
   ```
3. Install, download the Tanglish converter (about 13 MB), and start:
   ```powershell
   python -m pip install -r requirements-indicf5.txt
   python tools\get_xlit_model.py
   $env:OWNVOICE_ENGINE="indicf5"
   python run.py
   ```
   The first start downloads the voice model (about 1.4 GB).

Then in **My voice**: pick one clean 3–15 second clip, tap **Add words**, type exactly what is said (in Tamil letters), and tap **Make my voice**.

**Speed:** on a laptop CPU a new sentence takes about 3–4 minutes; on an NVIDIA GPU it takes seconds. Quick phrases and recent sentences are instant.

### 3. Use it from a phone on home Wi-Fi

```powershell
$env:OWNVOICE_HOST="0.0.0.0"
python run.py
```

The window prints an address like `http://192.168.0.8:8000` — open it on a phone connected to the same Wi-Fi. When Windows asks, allow Python on **Private** networks only. Only start it this way at home.

---

## Settings (environment variables)

| Variable | Default | What it does |
|---|---|---|
| `OWNVOICE_ENGINE` | `test` | `test` (beeps), `testslow`, or `indicf5` (real voice) |
| `OWNVOICE_HOST` / `OWNVOICE_PORT` | `127.0.0.1` / `8000` | Where the server listens (`0.0.0.0` for home Wi-Fi) |
| `OWNVOICE_LAN_ONLY` | `1` | Accept only this computer and the home network. Set `0` only behind a proper https server or tunnel |
| `OWNVOICE_INVITE_CODE` | empty | If set, signing up needs this code |
| `OWNVOICE_ALLOW_SIGNUP` | `1` | `0` turns off new accounts |
| `OWNVOICE_SECURE_COOKIES` | `0` | `1` when the app is served over https |
| `OWNVOICE_DATA_DIR` | `./data` | Where accounts and encrypted voices are kept |
| `OWNVOICE_STEPS` / `OWNVOICE_TRIES` / `OWNVOICE_SPEED` | 16 (CPU) / 3 / 0.8 | Voice quality steps, retries, speaking speed |
| `OWNVOICE_DEBUG_AUDIO` | off | `1` saves each try to `logs/debug` to diagnose cut endings (keep off normally) |

**Keep `data/` private and back up `data/master.key`.** Without the key the saved voices can't be read; with the key and the folder, anyone could. `.gitignore` keeps both out of GitHub.

## Project layout

```
server/app.py         routes: login, uploads, speak, phrases, recent, backup, account
server/security.py    passwords, sessions, rate limits, per-account encryption
server/engines.py     voice engines and the clean-ending recipe
server/xlit.py        Tanglish / Hindi converter (+ xlit_words.py word list)
server/recent.py      encrypted recent sentences
server/backup.py      locked backup files
server/jobs.py        background queue for slow sentences
server/audio.py       safe ffmpeg cleaning of uploaded audio and video
web/                  the app screens
tests/                automatic checks
tools/                model download
```

## Responsible use

A cloned voice can be misused. Own Voice is meant **only** for a person to speak in their own voice, with their permission (or their family's or guardian's, when they can't give it). Please don't use it to copy anyone else's voice. The app asks for this confirmation before any recording is uploaded, keeps each voice locked to one account, and labels everything it generates as AI-made.

## Credits

- [IndicF5](https://huggingface.co/ai4bharat/IndicF5) by AI4Bharat, IIT Madras — MIT licence
- [Indic-Transliterate](https://huggingface.co/harshitv804/Indic-Transliterate), trained on AI4Bharat's Aksharantar — Apache 2.0
- [F5-TTS](https://github.com/SWivid/F5-TTS), [Starlette](https://www.starlette.io), [ONNX Runtime](https://onnxruntime.ai), [ffmpeg](https://ffmpeg.org)

## Licence

The code in this repository is released under the [MIT licence](LICENSE). The voice and transliteration models are downloaded separately and keep their own licences.