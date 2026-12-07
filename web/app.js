"use strict";
// All text from the server is shown with textContent, never innerHTML (no script injection).

const $ = (id) => document.getElementById(id);
let me = null;
let signupMode = false;
let lastAudioUrl = null;
let currentAudio = null;
let currentBtn = null;
let phraseReady = new Set();   // texts that already have instant audio
let jobTimer = null;
let currentJob = null;

// ---------- server calls ----------
async function api(path, { method = "GET", json, form } = {}) {
  const opts = { method, headers: { "X-OwnVoice": "1" }, credentials: "same-origin" };
  if (json !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(json);
  }
  if (form) opts.body = form;
  const res = await fetch(path, opts);
  if (res.status === 401 && path !== "/api/login") { show("auth"); throw new Error("Please log in."); }
  const type = res.headers.get("Content-Type") || "";
  if (!res.ok) {
    const data = type.includes("json") ? await res.json() : {};
    throw new Error(data.error || "Something went wrong.");
  }
  if (type.includes("audio")) return res.blob();
  return res.json();
}

function toast(msg, isError = false) {
  const t = $("toast");
  t.textContent = msg;
  t.classList.toggle("error", isError);
  t.classList.remove("hidden");
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => t.classList.add("hidden"), 5000);
}

const savedLabels = new WeakMap();   // keeps a button's own content (icons too) while it shows "Please wait"
function busy(btn, on, label) {
  if (on) {
    if (!savedLabels.has(btn)) savedLabels.set(btn, [...btn.childNodes]);
    btn.textContent = label || "Please wait…"; btn.disabled = true;
  } else {
    if (savedLabels.has(btn)) { btn.replaceChildren(...savedLabels.get(btn)); savedLabels.delete(btn); }
    btn.disabled = false;
  }
}

// a small line icon (drawn by the stylesheet)
function icon(name, extra = "") {
  const i = document.createElement("span");
  i.className = `ico i-${name} ${extra}`.trim();
  i.setAttribute("aria-hidden", "true");
  return i;
}

// pick a friendly icon for a phrase from its words (Tamil, Tanglish in Tamil letters, or English)
const PHRASE_ICONS = [
  [/நன்றி|தேங்க்ஸ்|thank|லவ் யூ|love/i, "heart"],
  [/வலி|வலிக்|pain|hurt/i, "pulse"],
  [/உதவி|ஹெல்ப்|help/i, "help"],
  [/தண்ணி|தண்ணீர்|water|ட்ரிங்க்/i, "drop"],
  [/பசி|சாப்|சோறு|food|hungry|\beat\b|டிஃபன்|டிபன்/i, "bowl"],
  [/காபி|(^|\s)டீ(\s|$)|coffee|\btea\b/i, "cup"],
  [/வெயிட்|wait|நிமிஷ|நிமிட|கொஞ்சம் நேரம்/i, "clock"],
  [/குட் நைட்|good night|தூங்க|தூக்க|sleep/i, "moon"],
  [/குட் மார்னிங்|morning|காலை/i, "sun"],
  [/ரெஸ்ட்|படு|tired|rest/i, "bed"],
  [/போன்|கால் பண்ணு|call|phone/i, "phone"],
  [/வெளியே|வாக்|நடக்க|walk|போலாம்/i, "walk"],
  [/பாட்டு|பாடல்|song|music/i, "music"],
  [/^இல்ல|^வேண்டாம்|^no\b|முடியாது/i, "no"],
  [/^ஆமா|^ஆம்|^சரி|^ஓகே|^ok|^yes/i, "thumb"],
  [/வணக்கம்|எப்படி இருக்க|hello|^hi\b|ஹாய்|ஹலோ/i, "smile"],
];
function phraseIcon(text) {
  for (const [re, name] of PHRASE_ICONS) if (re.test(text)) return name;
  return "chat";
}

// tap twice to confirm dangerous actions
function confirmTap(btn, action) {
  btn.addEventListener("click", async () => {
    if (btn.dataset.armed !== "1") {
      btn.dataset.armed = "1";
      btn.dataset.orig = btn.textContent;
      btn.textContent = "Tap again to confirm";
      setTimeout(() => { btn.dataset.armed = ""; btn.textContent = btn.dataset.orig; }, 4000);
      return;
    }
    btn.dataset.armed = "";
    btn.textContent = btn.dataset.orig;
    await action();
  });
}

// ---------- views ----------
function show(view) {
  stopAudio();
  for (const v of document.querySelectorAll(".view")) v.classList.add("hidden");
  $("view-" + view).classList.remove("hidden");
  $("topbar").classList.toggle("hidden", view === "auth");
  for (const b of document.querySelectorAll("[data-go]")) b.classList.toggle("active", b.dataset.go === view);
  const names = { speak: "Speak", library: "Phrases", setup: "My voice", account: "Account" };
  $("menu-label").textContent = names[view] || "Menu";
  closeMenu();
  window.scrollTo(0, 0);
  if (view === "speak") $("say").focus();
  // remember the page in the address (#account, #setup…) so refreshing stays on it
  if (view === "auth") { if (location.hash) history.replaceState(null, "", location.pathname); }
  else if (location.hash !== "#" + view) history.replaceState(null, "", "#" + view);
}

const PAGES = ["speak", "library", "setup", "account"];
function openPage(view) {
  show(view);
  if (view === "setup") loadSetup();
  if (view === "speak") loadPhrases();
  if (view === "account") loadActivity();
  if (view === "library") loadLibrary();
}

async function refresh() {
  try { me = await api("/api/me"); } catch { me = null; show("auth"); return; }
  $("acct-email").textContent = me.email;
  const name = (me.speaker_name || me.email.split("@")[0] || "friend").trim();
  $("greet-name").textContent = name;
  $("avatar").textContent = name.charAt(0).toUpperCase();
  const note = $("engine-note");
  note.textContent = "Quick phrases play instantly. New sentences take a few minutes.";
  note.classList.toggle("hidden", !me.engine_slow);
  $("say").maxLength = me.max_chars || 600;
  const wanted = location.hash.slice(1);
  if (PAGES.includes(wanted)) { openPage(wanted); return; }       // refreshed: stay on the same page
  if (me.voice_ready || me.phrase_audio_count > 0) { show("speak"); loadPhrases(); }
  else if (me.pending_count > 0) { show("library"); loadLibrary(); }
  else { show("setup"); loadSetup(); }
}

// ---------- login ----------
function setAuthMode(signup) {
  signupMode = signup;
  $("auth-title").textContent = signup ? "Create account" : "Log in";
  $("auth-submit").textContent = signup ? "Create account" : "Log in";
  $("auth-switch").textContent = signup ? "Already have an account? Log in" : "New here? Create an account";
  $("invite-wrap").classList.toggle("hidden", !signup);
  $("pw-hint").classList.toggle("hidden", !signup);
  $("auth-password").autocomplete = signup ? "new-password" : "current-password";
}

$("auth-switch").addEventListener("click", () => setAuthMode(!signupMode));
$("auth-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = $("auth-submit");
  busy(btn, true);
  try {
    const body = { email: $("auth-email").value, password: $("auth-password").value };
    if (signupMode) body.invite = $("auth-invite").value;
    await api(signupMode ? "/api/signup" : "/api/login", { method: "POST", json: body });
    $("auth-password").value = "";
    await refresh();
  } catch (err) { toast(err.message, true); }
  busy(btn, false);
});

// ---------- setup ----------
async function loadSetup(arrange = true) {
  if (me.consent) {
    $("speaker-name").value = me.speaker_name || "";
    const rel = document.querySelector(`input[name="relation"][value="${me.relation}"]`);
    if (rel) rel.checked = true;
    $("agree").checked = true;          // it can only be saved with the box ticked
    $("consent-done").textContent = "✓ Saved. You can add recordings now.";
  }
  const vs = $("voice-status");
  if (me.voice_ready && me.voice_has_words) {
    vs.textContent = "✓ Your voice is ready for new sentences.";
  } else if (me.voice_ready) {
    vs.textContent = "⚠ To type new sentences, add the exact words to one clean 3-15 second clip, then tap Make my voice again.";
  } else {
    vs.textContent = "";
  }
  $("step-clips").classList.toggle("disabled", !me.consent);
  $("file-input").disabled = !me.consent;
  await loadClips();
  // status beside each closed step, and open only the first step still to do
  const hasClips = me.clip_count > 0;
  const ready = me.voice_ready && me.voice_has_words;
  $("consent-status").textContent = me.consent ? "✓ " + (me.speaker_name || "Saved") : "To do";
  $("clips-status").textContent = hasClips ? `✓ ${me.clip_count} clip(s)` : (me.consent ? "To do" : "");
  $("build-status").textContent = ready ? "✓ Ready" : (me.voice_ready ? "⚠ Add words" : "");
  if (!arrange) {            // just saved step 1: move on to step 2
    $("step-consent").open = false; $("step-clips").open = true; return;
  }
  $("step-consent").open = !me.consent;
  $("step-clips").open = me.consent && !hasClips;
  $("step-build").open = me.consent && hasClips && !ready;
}

$("save-consent").addEventListener("click", async () => {
  const rel = document.querySelector('input[name="relation"]:checked');
  try {
    await api("/api/voice/consent", { method: "POST", json: {
      speaker_name: $("speaker-name").value, relation: rel ? rel.value : null, agree: $("agree").checked } });
    me.consent = true;
    me.speaker_name = $("speaker-name").value.trim();
    toast("Saved.");
    loadSetup(false);
  } catch (err) { toast(err.message, true); }
});

async function loadClips() {
  const list = $("clip-list");
  list.replaceChildren();
  if (!me.consent) return;
  const clips = await api("/api/clips");
  me.clip_count = clips.length;
  if ($("clips-status")) $("clips-status").textContent = clips.length ? `✓ ${clips.length} clip(s)` : "To do";
  let total = 0;
  for (const c of clips) {
    total += c.seconds;
    const li = document.createElement("li");
    const label = document.createElement("span");
    label.textContent = `Clip, ${Math.round(c.seconds)} s of speech` + (c.has_words ? " · words added" : "");
    const play = document.createElement("button");
    play.className = "small ic i-play"; play.textContent = "Play";
    play.onclick = async () => {
      if (currentBtn === play) { stopAudio(); return; }
      playBlob(await api(`/api/clips/${c.id}/audio`), play);
    };
    const trim = document.createElement("button");
    trim.className = "small ic i-scissors"; trim.textContent = "Trim";
    trim.onclick = () => openTrim(li, c);
    const words = document.createElement("button");
    words.className = "small ic i-pencil"; words.textContent = c.has_words ? "Edit words" : "Add words";
    words.onclick = () => editWords(li, c);
    const del = document.createElement("button");
    del.className = "small danger ic i-trash"; del.textContent = "Delete";
    confirmTap(del, async () => { await api(`/api/clips/${c.id}`, { method: "DELETE" }); loadClips(); });
    li.append(label, play, trim, words, del);
    list.append(li);
  }
  $("upload-status").textContent = clips.length
    ? `${clips.length} clip(s), about ${total < 60 ? Math.round(total) + " s" : Math.round(total / 60) + " min"} of speech.`
    : "No recordings yet.";
}

// ---------- trim tool: keep only the part where this person talks ----------
function fmtTime(t) {
  const m = Math.floor(t / 60);
  return `${m}:${(t - m * 60).toFixed(1).padStart(4, "0")}`;
}

async function openTrim(li, clip) {
  if (li.querySelector(".trim")) return;
  stopAudio();
  let url;
  try { url = URL.createObjectURL(await api(`/api/clips/${clip.id}/audio`)); }
  catch (err) { toast(err.message, true); return; }
  const dur = clip.seconds;

  const box = document.createElement("div");
  box.className = "trim stack";
  const help = document.createElement("p");
  help.className = "hint";
  help.textContent = "Play the clip. Move Start and End around a part where ONLY this person talks, then tap “Keep this part”. You can keep several parts from one clip.";

  const player = document.createElement("audio");
  player.controls = true; player.preload = "auto"; player.src = url;

  const slider = (value) => {
    const label = document.createElement("label");
    const text = document.createElement("span");
    const input = document.createElement("input");
    input.type = "range"; input.min = 0; input.max = dur; input.step = 0.1; input.value = value;
    label.append(text, input);
    return { label, text, input };
  };
  const start = slider(0), end = slider(dur);
  const info = document.createElement("p");
  info.className = "hint";
  const update = () => {
    const s = +start.input.value, e = +end.input.value;
    start.text.textContent = `Start: ${fmtTime(s)}`;
    end.text.textContent = `End: ${fmtTime(e)}`;
    info.textContent = `Keeping ${(e - s).toFixed(1)} seconds`;
  };
  start.input.oninput = () => {
    if (+start.input.value > +end.input.value - 2) start.input.value = Math.max(0, +end.input.value - 2);
    update();
  };
  end.input.oninput = () => {
    if (+end.input.value < +start.input.value + 2) end.input.value = Math.min(dur, +start.input.value + 2);
    update();
  };

  const btn = (text, cls, fn) => {
    const b = document.createElement("button");
    b.className = cls; b.textContent = text; b.onclick = fn;
    return b;
  };
  let stopAt = null;
  player.addEventListener("timeupdate", () => {
    if (stopAt !== null && player.currentTime >= stopAt) { player.pause(); stopAt = null; }
  });
  player.addEventListener("pause", () => { stopAt = null; });
  const startHere = btn("Start here", "small", () => { start.input.value = player.currentTime.toFixed(1); start.input.oninput(); });
  const endHere = btn("End here", "small", () => { end.input.value = player.currentTime.toFixed(1); end.input.oninput(); });
  const playPart = btn("▶ Play this part", "small", () => {
    stopAudio();
    player.currentTime = +start.input.value;
    stopAt = +end.input.value;
    player.play();
  });
  const close = () => { player.pause(); URL.revokeObjectURL(url); box.remove(); };
  const keep = btn("Keep this part", "small primary", async () => {
    try {
      const r = await api(`/api/clips/${clip.id}/trim`, { method: "POST",
        json: { start: +start.input.value, end: +end.input.value } });
      toast(`Saved a new ${Math.round(r.seconds)} s clip. When you're done, delete the original if it has other voices.`);
    } catch (err) { toast(err.message, true); }
  });
  const done = btn("Done", "small", async () => { close(); await loadClips(); });

  const row1 = document.createElement("div"); row1.className = "row";
  row1.append(startHere, endHere, playPart);
  const row2 = document.createElement("div"); row2.className = "row";
  row2.append(keep, done);
  box.append(help, player, start.label, end.label, info, row1, row2);
  li.append(box);
  update();
}

function editWords(li, clip) {
  if (li.querySelector("textarea")) return;
  const box = document.createElement("div");
  box.className = "stack";
  const ta = document.createElement("textarea");
  ta.rows = 3; ta.maxLength = 1500;
  ta.placeholder = "Type exactly what is said in this clip";
  const save = document.createElement("button");
  save.className = "small primary ic i-check"; save.textContent = "Save words";
  save.onclick = async () => {
    try {
      await api(`/api/clips/${clip.id}/words`, { method: "POST", json: { words: ta.value } });
      toast("Words saved. Tap “Make my voice” again to use them.");
      loadClips();
    } catch (err) { toast(err.message, true); }
  };
  box.append(ta, save);
  li.append(box);
  ta.focus();
}

$("file-input").addEventListener("change", async (e) => {
  const files = [...e.target.files];
  e.target.value = "";
  let i = 0;
  for (const f of files) {
    i++;
    $("upload-status").textContent = `Uploading and cleaning ${i} of ${files.length}: ${f.name}… (videos can take a minute)`;
    const form = new FormData();
    form.append("file", f);
    try { await api("/api/clips", { method: "POST", form }); }
    catch (err) { toast(`${f.name}: ${err.message}`, true); }
  }
  await loadClips();
});

$("build-voice").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  busy(btn, true, "Making the voice…");
  try {
    await api("/api/voice/build", { method: "POST", json: {} });
    await refresh();
    if (me.engine !== "test" && !me.voice_has_words) {
      show("setup"); loadSetup();
      toast("Voice made, but to type new sentences add the words to one 3-15 second clip.", true);
    } else {
      toast("The voice is ready. Try typing something!");
      show("speak");
    }
  } catch (err) { toast(err.message, true); }
  busy(btn, false);
});

// ---------- speaking ----------
function setWave(mode) {
  const w = $("wave");
  if (!w) return;
  w.classList.toggle("play", mode === "play");
  w.classList.toggle("think", mode === "think");
}

function stopAudio() {
  if (currentAudio) { currentAudio.pause(); currentAudio = null; }
  if (currentBtn) { currentBtn.textContent = "Play"; currentBtn.classList.replace("i-stop", "i-play"); currentBtn = null; }
  setWave(currentJob ? "think" : "");
}

function playUrl(url, btn = null) {
  stopAudio();
  const audio = new Audio(url);
  currentAudio = audio;
  if (btn) { currentBtn = btn; btn.textContent = "Stop"; btn.classList.replace("i-play", "i-stop"); }
  audio.onended = () => { if (currentAudio === audio) stopAudio(); };
  audio.play().then(() => { if (currentAudio === audio) setWave("play"); })
    .catch(() => toast("Tap Again to play.", true));
}

function playBlob(blob, btn = null) {
  stopAudio();
  if (lastAudioUrl) URL.revokeObjectURL(lastAudioUrl);
  lastAudioUrl = URL.createObjectURL(blob);
  playUrl(lastAudioUrl, btn);
  $("again-btn").disabled = false;
}

function showProgress(msg) {
  $("progress").textContent = msg || "";
  $("progress-box").classList.toggle("hidden", !msg);
}

function endJob() {
  clearTimeout(jobTimer);
  currentJob = null;
  setWave("");
  showProgress("");
  busy($("speak-btn"), false);
}

function fmtWait(s) {
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

function spoken(text, blob) {
  playBlob(blob);
  loadRecent();
  // offer to keep a newly made sentence as an instant phrase
  $("save-phrase-btn").classList.toggle("hidden", phraseReady.has(text));
}

async function waitForJob(jobId, text) {
  const speakBtn = $("speak-btn");
  busy(speakBtn, true, "Preparing…");
  currentJob = jobId;
  setWave("think");
  const started = Date.now();
  const tick = async () => {
    if (currentJob !== jobId) return;
    try {
      const r = await api(`/api/speak/jobs/${jobId}`);
      if (currentJob !== jobId) return;
      if (r instanceof Blob) {
        endJob();
        spoken(text, r);
        return;
      }
      if (r.status === "failed") {
        endJob();
        if (r.error !== "Cancelled.") toast(r.error || "Couldn't make it this time.", true);
        return;
      }
      const secs = Math.round((Date.now() - started) / 1000);
      showProgress(r.status === "waiting" && r.position > 0
        ? `Waiting for ${r.position} other sentence(s)… ${fmtWait(secs)}`
        : `Preparing your voice… ${fmtWait(secs)}  (quick phrases still work)`);
      jobTimer = setTimeout(tick, 3000);
    } catch (err) {
      endJob();
      toast(err.message, true);
    }
  };
  tick();
}

$("cancel-btn").addEventListener("click", async () => {
  const jobId = currentJob;
  if (!jobId) return;
  endJob();
  try { await api(`/api/speak/jobs/${jobId}`, { method: "DELETE" }); } catch {}
  toast("Cancelled.");
});

// ---------- Tanglish check: English letters -> Tamil/Hindi letters, word by word ----------
const LATIN = /[A-Za-z]/;
let check = null;          // { text, lang, pieces, picks, typed, open, btn }
function xlitLang() { try { return localStorage.getItem("xlit-lang") || "ta"; } catch (e) { return "ta"; } }

async function startCheck(text, btn, lang = xlitLang()) {
  busy(btn, true, "…");
  try {
    const r = await api("/api/convert", { method: "POST", json: { text, lang } });
    check = { text, lang: r.lang, pieces: r.pieces, btn,
              picks: r.pieces.map((p) => (p.options ? (p.options[0] || null) : null)),
              typed: new Set(), open: -1 };
    $("convert-title").textContent = r.lang === "hi" ? "Check the Hindi" : "Check the Tamil";
    for (const b of document.querySelectorAll(".lang-switch button")) b.classList.toggle("active", b.dataset.lang === r.lang);
    $("compose").classList.add("checking");
    $("convert-box").classList.remove("hidden");
    $("word-picker").classList.add("hidden");
    renderCheck();
    $("convert-box").scrollIntoView({ behavior: "smooth", block: "nearest" });
  } catch (err) { toast(err.message, true); }
  busy(btn, false);
}

function renderCheck() {
  const box = $("convert-words");
  box.replaceChildren();
  check.pieces.forEach((p, i) => {
    if (p.keep !== undefined) {
      const span = document.createElement("span"); span.className = "keep"; span.textContent = p.keep;
      box.append(span); return;
    }
    const chip = document.createElement("button");
    const pick = check.picks[i];
    let kind = pick ? (p.from === "model" ? " guess" : "") : " missing";
    if (pick && (check.typed.has(i) || pick !== p.options[0])) kind = " changed";
    chip.className = "wchip" + kind + (check.open === i ? " open" : "");
    chip.append(pick || "?");
    const small = document.createElement("small"); small.textContent = p.src;
    chip.append(small);
    chip.onclick = () => openPicker(i);
    box.append(chip);
  });
}

function openPicker(i) {
  check.open = i;
  const p = check.pieces[i];
  $("picker-title").textContent = `“${p.src}” — pick the right spelling:`;
  const opts = $("picker-opts");
  opts.replaceChildren();
  for (const o of p.options) {
    const b = document.createElement("button");
    b.textContent = o;
    if (o === check.picks[i]) b.className = "chosen";
    b.onclick = () => { check.picks[i] = o; check.typed.delete(i); closePicker(); };
    opts.append(b);
  }
  if (!p.options.length) {
    const none = document.createElement("p"); none.className = "hint";
    none.textContent = "No guess for this word. Please type it below.";
    opts.append(none);
  }
  $("picker-input").value = check.typed.has(i) ? check.picks[i] : "";
  $("picker-input").placeholder = check.lang === "hi" ? "Or type it in Hindi letters" : "Or type it in Tamil letters";
  $("word-picker").classList.remove("hidden");
  renderCheck();
}

function closePicker() {
  check.open = -1;
  $("word-picker").classList.add("hidden");
  renderCheck();
}

$("picker-use").addEventListener("click", () => {
  const v = $("picker-input").value.trim();
  if (!v) { closePicker(); return; }
  if (LATIN.test(v)) { toast(check.lang === "hi" ? "Please use Hindi letters here." : "Please use Tamil letters here.", true); return; }
  check.picks[check.open] = v; check.typed.add(check.open); closePicker();
});
$("picker-input").addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); $("picker-use").click(); } });

function endCheck() {
  check = null;
  $("convert-box").classList.add("hidden");
  $("compose").classList.remove("checking");
}
$("convert-back").addEventListener("click", () => { endCheck(); $("say").focus(); });
for (const b of document.querySelectorAll(".lang-switch button")) {
  b.addEventListener("click", () => {
    if (!check || b.dataset.lang === check.lang) return;
    try { localStorage.setItem("xlit-lang", b.dataset.lang); } catch (e) { /* ignore */ }
    startCheck(check.text, check.btn, b.dataset.lang);
  });
}
$("convert-speak").addEventListener("click", async (e) => {
  const missing = check.picks.some((pick, i) => check.pieces[i].src && !pick);
  if (missing) { toast("Tap the red words and type them first.", true); return; }
  const final = check.pieces.map((p, i) => (p.keep !== undefined ? p.keep : check.picks[i])).join("").trim();
  // remember the words the patient changed, so they come out right next time (this account only)
  const pairs = [];
  check.pieces.forEach((p, i) => {
    if (p.src && (check.typed.has(i) || check.picks[i] !== p.options[0])) pairs.push([p.src, check.picks[i]]);
  });
  const lang = check.lang, btn = $("speak-btn");
  if (pairs.length) api("/api/convert/remember", { method: "POST", json: { lang, pairs } }).catch(() => {});
  endCheck();
  $("say").value = final;
  await speakNow(final, btn);
});

async function say(text, btn) {
  text = text.trim();
  if (!text) { toast("Type something first.", true); return; }
  if (me && me.needs_native && LATIN.test(text) && !phraseReady.has(text)) { await startCheck(text, btn); return; }
  await speakNow(text, btn);
}

async function speakNow(text, btn) {
  $("save-phrase-btn").classList.add("hidden");
  busy(btn, true, "…");
  try {
    const r = await api("/api/speak", { method: "POST", json: { text } });
    busy(btn, false);
    if (r instanceof Blob) { spoken(text, r); return; }
    if (r.job) { waitForJob(r.job, text); return; }
  } catch (err) { toast(err.message, true); }
  busy(btn, false);
}

$("save-phrase-btn").addEventListener("click", async () => {
  try {
    await api("/api/phrases/keep-last", { method: "POST", json: {} });
    $("save-phrase-btn").classList.add("hidden");
    toast("Saved. It's now an instant phrase below.");
    loadPhrases();
  } catch (err) { toast(err.message, true); }
});

$("speak-btn").addEventListener("click", (e) => say($("say").value, e.currentTarget));
$("say").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); $("speak-btn").click(); }
});
$("again-btn").addEventListener("click", () => lastAudioUrl && playUrl(lastAudioUrl));
$("clear-btn").addEventListener("click", () => { $("say").value = ""; $("say").focus(); });

// ---------- recent sentences ----------
function ago(t) {
  const s = Date.now() / 1000 - t;
  if (s < 90) return "just now";
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  if (s < 172800) return "yesterday";
  return new Date(t * 1000).toLocaleDateString();
}

let recentPlaying = null;
async function loadRecent() {
  let r;
  try { r = await api("/api/recent"); } catch (err) { return; }
  $("recent-on").checked = r.on;
  $("recent-clear").disabled = !r.items.length;
  $("recent-status").textContent = r.on ? `${r.items.length}` : "off";
  const list = $("recent-list");
  list.replaceChildren();
  if (!r.items.length) {
    const li = document.createElement("li"); li.className = "hint";
    li.textContent = r.on ? "Nothing yet. New sentences you speak will appear here." : "Turned off. Nothing is kept.";
    list.append(li);
    return;
  }
  for (const it of r.items) {
    const li = document.createElement("li");
    const play = document.createElement("button"); play.className = "recent-play";
    const bub = document.createElement("span"); bub.className = "ico-bubble"; bub.append(icon("play"));
    const tx = document.createElement("span"); tx.className = "rp-text"; tx.textContent = it.text;
    const when = document.createElement("small"); when.textContent = `${ago(it.at)} · ${it.seconds} s`;
    tx.append(when); play.append(bub, tx);
    play.onclick = () => {
      if (recentPlaying === play && currentAudio) { stopAudio(); return; }
      playUrl(`/api/recent/${it.id}/audio`);
      recentPlaying = play;
      for (const b of list.querySelectorAll(".recent-play")) b.classList.toggle("playing", b === play);
      const a = currentAudio;
      if (a) a.addEventListener("ended", () => play.classList.remove("playing"));
      $("save-phrase-btn").classList.toggle("hidden", phraseReady.has(it.text));
    };
    const rm = document.createElement("button"); rm.className = "rm ic i-x"; rm.setAttribute("aria-label", "Remove");
    rm.onclick = async () => { await api(`/api/recent/${it.id}`, { method: "DELETE" }).catch(() => {}); loadRecent(); };
    li.append(play, rm);
    list.append(li);
  }
}
$("recent-on").addEventListener("change", async (e) => {
  const on = e.currentTarget.checked;
  if (!on && !confirm("Turn off and delete your recent sentences?")) { e.currentTarget.checked = true; return; }
  try { await api("/api/recent/settings", { method: "POST", json: { on } }); } catch (err) { toast(err.message, true); }
  loadRecent();
});
confirmTap($("recent-clear"), async () => {
  try { await api("/api/recent/clear", { method: "POST", json: {} }); toast("Recent sentences cleared."); }
  catch (err) { toast(err.message, true); }
  loadRecent();
});

// ---------- quick phrases, in groups ----------
const GROUPS = [
  ["", "All", "star"], ["talk", "Talk", "chat"], ["food", "Food", "bowl"],
  ["feel", "Feelings", "heart"], ["family", "Family", "user"], ["out", "Out", "walk"],
];
const ICON_GROUP = { bowl: "food", drop: "food", cup: "food", pulse: "feel", bed: "feel", heart: "feel",
                     walk: "out", phone: "out", music: "out" };
function guessGroup(text) {
  if (/அம்மா|அப்பா|அண்ணா|அக்கா|தம்பி|தங்கச்சி|பாட்டி|தாத்தா|பையன்|பொண்ணு|மாமா|அத்தை|amma|appa/i.test(text)) return "family";
  return ICON_GROUP[phraseIcon(text)] || "talk";
}
function groupOf(p) { return p.grp || guessGroup(p.text); }
let phraseItems = [];
let phraseFilter = (() => { try { return localStorage.getItem("phrase-group") || ""; } catch (e) { return ""; } })();

function renderGroupChips() {
  const bar = $("group-chips");
  bar.replaceChildren();
  for (const [key, label, ic] of GROUPS) {
    const n = key ? phraseItems.filter((p) => groupOf(p) === key).length : phraseItems.length;
    if (key && !n) continue;
    const b = document.createElement("button");
    b.className = "gchip" + (phraseFilter === key ? " active" : "");
    b.append(icon(ic), `${label}`);
    b.onclick = () => {
      phraseFilter = key;
      try { localStorage.setItem("phrase-group", key); } catch (e) { /* ignore */ }
      renderPhrases();
    };
    bar.append(b);
  }
}

function renderPhrases() {
  if (phraseFilter && !phraseItems.some((p) => groupOf(p) === phraseFilter)) phraseFilter = "";
  renderGroupChips();
  const grid = $("phrase-grid");
  grid.replaceChildren();
  const shown = phraseItems.filter((p) => !phraseFilter || groupOf(p) === phraseFilter)
    .sort((x, y) => (y.has_audio ? 1 : 0) - (x.has_audio ? 1 : 0));
  shown.forEach((p, i) => {
    const b = document.createElement("button");
    b.className = `phrase tile-${i % 6}` + (p.has_audio ? " ready" : "");
    const ic = document.createElement("span"); ic.className = "ph-icon"; ic.append(icon(phraseIcon(p.text)));
    const tx = document.createElement("span"); tx.className = "ph-text"; tx.textContent = p.text;
    b.append(ic, tx);
    if (p.has_audio) { const r = document.createElement("span"); r.className = "ph-ready"; r.append(icon("speaker")); b.append(r); b.title = "Ready in your voice"; }
    b.onclick = () => say(p.text, b);
    grid.append(b);
  });
}

async function loadPhrases() {
  loadRecent();
  phraseItems = await api("/api/phrases");
  phraseReady = new Set(phraseItems.filter((p) => p.has_audio).map((p) => p.text));
  $("phrases-status").textContent = `${phraseItems.length} phrases`;
  renderPhrases();
  const edit = $("phrase-edit");
  edit.replaceChildren();
  for (const p of phraseItems) {
    const li = document.createElement("li");
    const span = document.createElement("span"); span.textContent = p.text;
    const sel = document.createElement("select");
    sel.className = "grp-select"; sel.setAttribute("aria-label", "Group");
    for (const [key, label] of GROUPS.slice(1)) {
      const o = document.createElement("option"); o.value = key; o.textContent = label;
      sel.append(o);
    }
    sel.value = groupOf(p);
    sel.onchange = async () => {
      try { await api(`/api/phrases/${p.id}/group`, { method: "POST", json: { grp: sel.value } }); p.grp = sel.value; renderPhrases(); }
      catch (err) { toast(err.message, true); }
    };
    const del = document.createElement("button");
    del.className = "small danger ic i-trash"; del.textContent = "Remove";
    del.onclick = async () => { await api(`/api/phrases/${p.id}`, { method: "DELETE" }); loadPhrases(); };
    li.append(span, sel, del);
    edit.append(li);
  }
}

// ---------- "I need help" button ----------
let helpAudio = null, helpCtx = null, helpTimer = null;
function helpPhrase() {
  return phraseItems.find((p) => p.has_audio && /உதவி|ஹெல்ப்|help|मदद/i.test(p.text));
}
function chime() {            // a loud, clear three-note call when no help phrase is ready
  try {
    helpCtx = helpCtx || new AudioContext();
    const t0 = helpCtx.currentTime;
    [880, 1175, 1568].forEach((f, i) => {
      const o = helpCtx.createOscillator(), g = helpCtx.createGain();
      o.type = "triangle"; o.frequency.value = f;
      g.gain.setValueAtTime(0.0001, t0 + i * 0.28);
      g.gain.exponentialRampToValueAtTime(0.9, t0 + i * 0.28 + 0.03);
      g.gain.exponentialRampToValueAtTime(0.0001, t0 + i * 0.28 + 0.26);
      o.connect(g).connect(helpCtx.destination); o.start(t0 + i * 0.28); o.stop(t0 + i * 0.28 + 0.3);
    });
  } catch (e) { /* no sound available */ }
}
async function startHelp() {
  stopAudio();
  const p = helpPhrase();
  $("help-text").textContent = p ? p.text : "எனக்கு உதவி வேணும்";
  $("help-overlay").classList.remove("hidden");
  let round = 0;
  const again = async () => {
    if ($("help-overlay").classList.contains("hidden") || round++ >= 4) return;
    if (p) {
      try {
        if (!helpAudio) helpAudio = new Audio(URL.createObjectURL(await api("/api/speak", { method: "POST", json: { text: p.text } })));
        helpAudio.volume = 1; helpAudio.currentTime = 0;
        helpAudio.onended = () => { helpTimer = setTimeout(again, 1200); };
        await helpAudio.play();
        return;
      } catch (e) { /* fall back to the chime */ }
    }
    chime();
    helpTimer = setTimeout(again, 2000);
  };
  again();
}
function stopHelp() {
  clearTimeout(helpTimer);
  if (helpAudio) { helpAudio.pause(); helpAudio = null; }
  $("help-overlay").classList.add("hidden");
}
$("help-btn").addEventListener("click", startHelp);
$("help-stop").addEventListener("click", stopHelp);

// ---------- bigger text ----------
function applyBigText(on) {
  document.documentElement.classList.toggle("big-text", on);
  $("big-text").checked = on;
}
try { applyBigText(localStorage.getItem("big-text") === "1"); } catch (e) { /* ignore */ }
$("big-text").addEventListener("change", (e) => {
  applyBigText(e.currentTarget.checked);
  try { localStorage.setItem("big-text", e.currentTarget.checked ? "1" : "0"); } catch (err) { /* ignore */ }
});

$("add-phrase").addEventListener("click", async () => {
  try {
    await api("/api/phrases", { method: "POST", json: { text: $("new-phrase").value } });
    $("new-phrase").value = "";
    loadPhrases();
  } catch (err) { toast(err.message, true); }
});

// ---------- phrase library ----------
async function loadLibrary() {
  const list = $("pending-list");
  list.replaceChildren();
  const items = await api("/api/library/pending");
  $("review-status").textContent = items.length ? `${items.length} waiting` : "Nothing waiting";
  $("fold-review").open = items.length > 0;
  if (!items.length) {
    const p = document.createElement("p");
    p.className = "hint empty";
    p.textContent = "Nothing waiting. Add a phrase pack in step 1.";
    list.append(p);
    return;
  }
  const groups = new Map();
  for (const it of items) {
    if (!groups.has(it.text)) groups.set(it.text, []);
    groups.get(it.text).push(it);
  }
  for (const [text, versions] of groups) {
    const box = document.createElement("div");
    box.className = "review";
    const h = document.createElement("h3");
    h.textContent = text;
    box.append(h);
    versions.forEach((v, i) => {
      const row = document.createElement("div");
      row.className = "row";
      const label = document.createElement("span");
      label.textContent = `Version ${i + 1} (${v.seconds.toFixed(1)} s)`;
      const play = document.createElement("button");
      play.className = "small ic i-play"; play.textContent = "Play";
      play.onclick = async () => {
        if (currentBtn === play) { stopAudio(); return; }
        playBlob(await api(`/api/library/pending/${v.id}/audio`), play);
      };
      const keep = document.createElement("button");
      keep.className = "small primary ic i-check"; keep.textContent = "Keep";
      keep.onclick = async () => {
        try {
          await api(`/api/library/pending/${v.id}/keep`, { method: "POST", json: {} });
          toast(`Kept: ${text}`);
          stopAudio();
          loadLibrary();
        } catch (err) { toast(err.message, true); }
      };
      const del = document.createElement("button");
      del.className = "small danger ic i-x"; del.setAttribute("aria-label", "Throw away");
      del.setAttribute("aria-label", "Throw this version away");
      del.onclick = async () => {
        stopAudio();
        await api(`/api/library/pending/${v.id}`, { method: "DELETE" });
        loadLibrary();
      };
      row.append(label, play, keep, del);
      box.append(row);
    });
    list.append(box);
  }
}

$("library-input").addEventListener("change", async (e) => {
  const f = e.target.files[0];
  e.target.value = "";
  if (!f) return;
  $("library-status").textContent = `Importing ${f.name}…`;
  const form = new FormData();
  form.append("file", f);
  try {
    const r = await api("/api/library/import", { method: "POST", form });
    $("library-status").textContent = `Added ${r.added} version(s)` + (r.skipped ? `, skipped ${r.skipped}.` : ".");
  } catch (err) {
    $("library-status").textContent = "";
    toast(err.message, true);
  }
  loadLibrary();
});

// ---------- backup ----------
$("backup-btn").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  const password = $("backup-login-pw").value, backup_password = $("backup-pw").value;
  if (backup_password.length < 10) { toast("Choose a backup password of at least 10 characters.", true); return; }
  busy(btn, true, "Making the backup…");
  try {
    const res = await fetch("/api/backup/export", {
      method: "POST", credentials: "same-origin",
      headers: { "X-OwnVoice": "1", "Content-Type": "application/json" },
      body: JSON.stringify({ password, backup_password }),
    });
    if (!res.ok) {
      const data = (res.headers.get("Content-Type") || "").includes("json") ? await res.json() : {};
      throw new Error(data.error || "Something went wrong.");
    }
    const blob = await res.blob();
    const name = (res.headers.get("Content-Disposition") || "").match(/filename="([^"]+)"/);
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url; a.download = name ? name[1] : "own-voice-backup.ovbackup";
    document.body.append(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
    $("backup-login-pw").value = ""; $("backup-pw").value = "";
    $("backup-status").textContent = `Backup downloaded (${(blob.size / 1048576).toFixed(1)} MB). Keep the file and its password safe.`;
  } catch (err) { toast(err.message, true); }
  busy(btn, false);
});

$("restore-file").addEventListener("change", (e) => {
  const f = e.target.files[0];
  $("restore-file-name").textContent = f ? f.name : "Choose backup file";
});
confirmTap($("restore-btn"), async () => {
  const f = $("restore-file").files[0];
  if (!f) { toast("Choose the backup file first.", true); return; }
  const btn = $("restore-btn");
  const form = new FormData();
  form.append("file", f);
  form.append("backup_password", $("restore-pw").value);
  form.append("password", $("restore-login-pw").value);
  busy(btn, true, "Restoring…");
  try {
    const r = await api("/api/backup/restore", { method: "POST", form });
    $("restore-pw").value = ""; $("restore-login-pw").value = "";
    $("restore-file").value = ""; $("restore-file-name").textContent = "Choose backup file";
    $("backup-status").textContent = `Restored: ${r.clips} recording(s), ${r.phrases} quick phrase(s), ${r.ready_phrases} ready in your voice.`;
    toast("Backup restored.");
    me = await api("/api/me");
  } catch (err) { toast(err.message, true); }
  busy(btn, false);
});

// ---------- account ----------
async function loadActivity() {
  const names = { login: "Logged in", login_failed: "Wrong password attempt", signup: "Account created",
    consent: "Permission saved", clip_added: "Recording added", clip_deleted: "Recording deleted", clip_trimmed: "Recording trimmed",
    library_import: "Phrase library imported", phrase_kept: "Phrase kept",
    voice_built: "Voice made", voice_deleted: "Voice deleted", logout_all: "Logged out everywhere",
    backup_made: "Backup downloaded", backup_restored: "Backup restored" };
  const rows = await api("/api/activity");
  const ul = $("activity");
  ul.replaceChildren();
  for (const r of rows) {
    const li = document.createElement("li");
    li.textContent = `${new Date(r.at * 1000).toLocaleString()} · ${names[r.event] || r.event} · ${r.ip}`;
    ul.append(li);
  }
}

$("logout-btn").addEventListener("click", async () => {
  await api("/api/logout", { method: "POST", json: {} }); show("auth");
});
confirmTap($("logout-all-btn"), async () => {
  await api("/api/logout-everywhere", { method: "POST", json: {} }); show("auth");
});
confirmTap($("forget-words-btn"), async () => {
  try {
    await api("/api/convert/forget", { method: "POST", json: {} });
    toast("Your word corrections are forgotten.");
  } catch (err) { toast(err.message, true); }
});

confirmTap($("delete-voice-btn"), async () => {
  await api("/api/voice", { method: "DELETE" });
  toast("The voice and all recordings were deleted.");
  refresh();
});
confirmTap($("delete-account-btn"), async () => {
  try {
    await api("/api/account/delete", { method: "POST", json: { password: $("delete-pw").value } });
    toast("Account deleted.");
    show("auth");
  } catch (err) { toast(err.message, true); }
});

function rememberFold(id) {
  const d = $(id);
  try { d.open = localStorage.getItem("fold:" + id) === "open"; } catch (e) { /* storage blocked */ }
  d.addEventListener("toggle", () => {
    try { localStorage.setItem("fold:" + id, d.open ? "open" : "closed"); } catch (e) { /* ignore */ }
  });
}
rememberFold("fold-phrases");
rememberFold("fold-recent");

function closeMenu() {
  $("menu-list").classList.add("hidden");
  $("menu-btn").setAttribute("aria-expanded", "false");
}
$("menu-btn").addEventListener("click", (e) => {
  e.stopPropagation();
  const open = $("menu-list").classList.contains("hidden");
  $("menu-list").classList.toggle("hidden", !open);
  $("menu-btn").setAttribute("aria-expanded", String(open));
});
document.addEventListener("click", (e) => { if (!$("nav").contains(e.target)) closeMenu(); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeMenu(); });

for (const b of document.querySelectorAll("[data-go]")) {
  b.addEventListener("click", () => openPage(b.dataset.go));
}

if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
setAuthMode(false);
refresh();