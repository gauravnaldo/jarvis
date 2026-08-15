/* app.js � JARVIS UI orchestration.
 *
 * Turn-taking: one mic press, then talk until ~900ms of silence. The level
 * loop runs on setInterval (NOT requestAnimationFrame � RAF dies in a
 * backgrounded tab and the mic goes silently deaf). Speech output is
 * channelled through Audio elements and the mic is muted while speaking;
 * barge-in is explicit (mic button, Space, or Esc).
 */

"use strict";

const SILENCE_TIMEOUT_MS = 900;   // quiet this long = end of turn (tune me)
const SILENCE_LEVEL = 0.03;       // rms below this counts as silence
const SPEECH_LEVEL = 0.07;        // rms above this counts as speech heard
const LEVEL_INTERVAL_MS = 100;    // audio-level loop period
const MIN_RECORD_MS = 350;        // ignore sub-350ms accidental taps
const MAX_LISTEN_MS = 15000;      // never listen forever: auto-send at 15s
const MIN_UPLOAD_BYTES = 600;    // only drop near-silent recordings
const MAX_SPOKEN_CHARS = 3000;    // don't try to speak a wall of text

const EXAMPLES = [
  "Explain why the sky is blue.",
  "What's due this week?",
  "Tell me a joke.",
  "Plan my day.",
  "Remind me to review hash tables on Friday.",
  "Who was Ada Lovelace?",
  "Recommend a book about machine learning.",
  "What's the capital of Bhutan?",
];

const wake = {
  enabled: false,
  rec: null,
  engine: null, // "local" (offline openWakeWord) | "sr" (Chrome SpeechRecognition)
  armed: false, // session actually running
};

/* wake word � browser SpeechRecognition (Chrome/Edge). Lives only in idle;
   continuous mode, interim results, greps for "jarvis". Audio goes through
   the browser's own recognizer (Chrome/Edge transcription service), never
   through our server. */
const WAKE_RE = /\b(?:ja+r+vis|jarvis|jar vis|jer vis|jervis|jarvice|jurvis|jarves?|guarvis|charvis|jarviss)\b/i;

const state = {
  status: null,
  graph: null,
  mic: { stream: null, recorder: null, ctx: null, analyser: null, level: 0, silenceSince: 0, startedAt: 0, recoding: false, heardSpeech: false },
  mode: "idle",               // idle | listening | thinking | speaking
  muted: false,
  speakingAudio: null,
  history: [],
  anchor: null,
  allData: null,
  autoReArm: false,           // one mic press = continuous conversation
};

const pretty = (s) => String(s || "").replace(/[-_]+/g, " ").replace(/\s+/g, " ").trim();

// every external call gets a deadline � the UI must never sit frozen
const withTimeout = (promise, ms, label) =>
  Promise.race([
    promise,
    new Promise((_, rej) => setTimeout(() => rej(new Error(`timeout: ${label}`)), ms)),
  ]);

// degrade loudly: surface uncaught JS errors instead of dying silently
window.addEventListener("error", (e) => {
  toast(`Something broke: ${e.message || "uncaught error"} (see console)`);
});

const $ = (id) => document.getElementById(id);

/* ---------------------------------------------------------------- reactor */
function drawReactor() {
  const cv = $("reactor");
  const ctx = cv.getContext("2d");
  const W = cv.width, H = cv.height, cx = W / 2, cy = H / 2;
  const R = 52;
  ctx.clearRect(0, 0, W, H);

  const t = Date.now() / 1000;
  let ringR = R, color = "#4a5c74", alpha = 0.5, rot = 0, dashes = null;

  if (state.mode === "idle") {
    ringR = R + Math.sin(t * 1.2) * 3;
    alpha = 0.45;
  } else if (state.mode === "listening") {
    color = "#4da3ff";
    ringR = R + state.mic.level * 60 + Math.sin(t * 3) * 4;
    alpha = 0.75;
  } else if (state.mode === "thinking") {
    color = "#ffd166";
    rot = t * 1.6;
    dashes = [10, 8];
    ringR = R;
  } else if (state.mode === "speaking") {
    color = "#35d07f";
    ringR = R + Math.sin(t * 6) * 6;
    alpha = 0.85;
  }

  // outer glow ring
  ctx.beginPath();
  ctx.arc(cx, cy, ringR, 0, Math.PI * 2);
  ctx.strokeStyle = color;
  ctx.globalAlpha = alpha * 0.35;
  ctx.lineWidth = 2;
  ctx.stroke();

  // inner fill glow
  const g = ctx.createRadialGradient(cx, cy, 2, cx, cy, R);
  g.addColorStop(0, color + "22");
  g.addColorStop(1, "rgba(0,0,0,0)");
  ctx.globalAlpha = 1;
  ctx.fillStyle = g;
  ctx.beginPath();
  ctx.arc(cx, cy, R, 0, Math.PI * 2);
  ctx.fill();

  // spinner ring
  ctx.beginPath();
  if (dashes) ctx.setLineDash(dashes);
  ctx.arc(cx, cy, R + 8, rot, rot + Math.PI * 1.35);
  ctx.strokeStyle = color;
  ctx.globalAlpha = 0.85;
  ctx.lineWidth = 3;
  ctx.stroke();
  ctx.setLineDash([]);

  // centre dot
  ctx.beginPath();
  ctx.arc(cx, cy, 6 + (state.mode === "listening" ? state.mic.level * 14 : 0), 0, Math.PI * 2);
  ctx.fillStyle = color;
  ctx.globalAlpha = 0.9;
  ctx.fill();

$("reactor-label").textContent =
    state.mode === "idle" && wake.enabled ? (wake.armed ? "say JARVIS" : "tap to arm") : state.mode;
  requestAnimationFrame(drawReactor);
}

function setMode(m) {
  state.mode = m;
  const b = $("btn-mic");
  if (m === "listening") b.classList.add("active");
  else b.classList.remove("active");
  if (state.graph) state.graph.setReactorMode(m);
}

/* ------------------------------------------------------------- sound design
   Every alert is synthesized WebAudio � no audio files. The context is
   created lazily on the first user gesture (autoplay policy), so the boot
   hum plays on first click anywhere. */
const sfx = (() => {
  let ctx = null;
  const ensure = () => {
    if (!ctx) {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) return null;
      ctx = new AC();
    }
    if (ctx.state === "suspended") ctx.resume().catch(() => {});
    return ctx;
  };
  const tone = (freq, dur, type, gain, when = 0) => {
    if (!ensure()) return;
    const o = ctx.createOscillator(), g = ctx.createGain();
    o.type = type;
    o.frequency.value = freq;
    const t0 = ctx.currentTime + when;
    g.gain.setValueAtTime(0.0001, t0);
    g.gain.exponentialRampToValueAtTime(gain, t0 + 0.012);
    g.gain.exponentialRampToValueAtTime(0.0001, t0 + dur);
    o.connect(g).connect(ctx.destination);
    o.start(t0);
    o.stop(t0 + dur + 0.05);
  };
  const sweep = (f0, f1, dur, type, gain, when = 0) => {
    if (!ensure()) return;
    const o = ctx.createOscillator(), g = ctx.createGain();
    o.type = type;
    const t0 = ctx.currentTime + when;
    o.frequency.setValueAtTime(f0, t0);
    o.frequency.exponentialRampToValueAtTime(Math.max(f1, 1), t0 + dur);
    g.gain.setValueAtTime(0.0001, t0);
    g.gain.exponentialRampToValueAtTime(gain, t0 + 0.02);
    g.gain.exponentialRampToValueAtTime(0.0001, t0 + dur);
    o.connect(g).connect(ctx.destination);
    o.start(t0);
    o.stop(t0 + dur + 0.05);
  };
  const bootSynth = () => {
    tone(55, 0.6, "sine", 0.09);
    sweep(70, 420, 1.1, "sawtooth", 0.045);
    sweep(300, 1600, 0.9, "sine", 0.03, 0.15);
    tone(1318, 0.5, "sine", 0.05, 1.05);
    tone(1760, 0.07, "sine", 0.04, 1.5);
  };
  return {
    wake() { tone(880, 0.08, "sine", 0.11); tone(1175, 0.14, "sine", 0.09, 0.085); },
    click() { tone(1500, 0.035, "square", 0.035); },
    boot() {
      if (ensure()) {
        const a = new Audio("assets/boot.mp3");
        a.volume = 0.72;
        const p = a.play();
        if (p && typeof p.catch === "function") p.catch(() => bootSynth());
        return;
      }
      bootSynth();
    },
  };
})();

function timeGreeting() {
  const h = new Date().getHours();
  if (h < 5) return "Up at this hour, sir? Good night.";
  if (h < 12) return "Good morning, sir.";
  if (h < 17) return "Good afternoon, sir.";
  if (h < 22) return "Good evening, sir.";
  return "Good evening, sir. Careful not to work too late.";
}

/* ---------------------------------------------------------------- status */
async function boot() {
  try {
    const r = await fetch("/api/status");
    state.status = await r.json();
  } catch (e) {
    toast("Server unreachable � is `python agent/main.py` running?");
    return;
  }
if (state.status.demo) $("demo-badge").classList.remove("hidden");
  if (state.status.model === false) $("model-offline-badge").classList.remove("hidden");
  else if (state.status.provider) { $("model-badge").textContent = "MODEL \u2013 " + state.status.provider.toUpperCase(); $("model-badge").classList.remove("hidden"); }
try {
    const g = await (await fetch("/api/graph")).json();
    state.allData = g;
    buildGraph(g);
} catch (e) {
    toast("Could not load the graph index.");
  }
rotatePlaceholder();
  requestAnimationFrame(drawReactor);
  caption(timeGreeting());
  // autoplay policy: the boot sound needs the first real gesture � it
  // plays on the first click anywhere
  window.addEventListener("pointerdown", () => {
    if (sfx._boom) return;
    sfx._boom = true;
    sfx.boot();
    if (state.graph) state.graph.startReactorBoot();
  });
  wake.enabled = WAKE_SUPPORTED || localWakeLoaded;
  syncWakeBtn();
  armWakeOnFirstClick();
  bootLocalWake().then(() => {
    if (localWakeLoaded && !wake.enabled) { wake.enabled = true; syncWakeBtn(); }
    if (!localWakeLoaded && !WAKE_SUPPORTED) { wake.enabled = false; syncWakeBtn(); }
    if (!localWakeLoaded && WAKE_SUPPORTED) {
      toast("Local wake engine failed � using Chrome's speech service.");
    }
  });
  if (wake.enabled) setTimeout(() => caption(`Wake word on � say �JARVIS�, or use the mic button.`), 2200);
}

/* ----------------------------------------------------------------- graph */
async function buildGraph(g) {
  state.graph = new JARVISGraph($("graph"), {
    onFocus: focusNode,
    onShiftClick: shiftClick,
    onGameOpen: async (n) => {
      if (n.type === "game") {
        window.open("steam://nav/games/details/" + n.id.replace("steam-", ""), "_self");
        return;
      }
      try {
        await fetch("/api/launch", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ id: n.id.replace("app-", "") }),
        });
      } catch (e) { toast("Could not launch " + n.name); }
    },
  });
  let games = [];
  try { games = (await (await fetch("/api/games")).json()).games || []; } catch (e) { /* no Steam scan */ }
  games = games.filter((gm) => gm.appid !== "4214820");
  let apps = [];
  try { apps = (await (await fetch("/api/apps")).json()).apps || []; } catch (e) { /* no app scan */ }
  const gameNodes = games.map((gm, i) => {
    const a = (i / Math.max(1, games.length)) * Math.PI * 2 - Math.PI / 2;
    return {
      id: "steam-" + gm.appid, name: gm.name, type: "game", conns: 2,
      x: Math.cos(a) * 300, y: Math.sin(a) * 230,
    };
  });
  const appNodes = apps.map((ap, i) => {
    const a = (i / Math.max(1, apps.length)) * Math.PI * 2 - Math.PI / 2;
    return {
      id: "app-" + ap.id, name: ap.name, type: "app", conns: 2,
      x: Math.cos(a) * 420, y: Math.sin(a) * 320,
    };
  });
state.graph.setData({ nodes: g.nodes.concat(gameNodes).concat(appNodes), links: g.links });
  state.graph.centerOnReactor();
  renderHubs(g.nodes);
  renderFilters(g.counts);
  $("btn-fit").addEventListener("click", () => state.graph.fit());
  $("btn-labels").addEventListener("click", (e) => {
    state.graph.setLabels(!state.graph.labelOn);
    e.currentTarget.classList.toggle("on");
  });
}

function filterGraph() {
  const types = new Set();
  document.querySelectorAll(".filter-row input:checked").forEach((c) => types.add(c.value));
  const nodes = state.allData.nodes.filter((n) => types.has(n.type));
  const ids = new Set(nodes.map((n) => n.id));
  const links = state.allData.links.filter((l) => ids.has(l.source) && ids.has(l.target));
  state.graph.setData({ nodes, links });
  const counts = {};
  nodes.forEach((n) => { counts[n.type] = (counts[n.type] || 0) + 1; });
  document.querySelectorAll(".filter-row").forEach((row) => {
    const t = row.dataset.type;
    const c = row.querySelector(".filter-count");
    if (c) c.textContent = counts[t] || 0;
  });
}

function renderFilters(counts) {
  const list = $("filter-list");
  list.innerHTML = "";
  for (const [type, n] of Object.entries(counts)) {
    const row = document.createElement("label");
    row.className = "filter-row";
    row.dataset.type = type;
    row.innerHTML =
      `<span class="filter-dot" style="background:${window.TYPE_COLORS[type] || "#c9d1d9"}"></span>` +
      `<input type="checkbox" value="${type}" checked>` +
      `<span>${type}</span>` +
      `<span class="filter-count">${n}</span>`;
    row.querySelector("input").addEventListener("change", filterGraph);
    list.appendChild(row);
  }
}

function renderHubs(nodes) {
  const hubs = nodes.slice().sort((a, b) => b.conns - a.conns).slice(0, 10);
  const list = $("hubs-list");
  list.innerHTML = "";
  for (const h of hubs) {
    const li = document.createElement("li");
    li.innerHTML =
      `<span class="hubdot" style="background:${window.TYPE_COLORS[h.type] || "#c9d1d9"}"></span>` +
      `<span>${h.name.replace(/[-_]+/g, " ")}</span>` +
      `<span class="hubs-count">${h.conns}</span>`;
    li.title = h.file;
    li.addEventListener("click", () => focusNode(h.id));
    list.appendChild(li);
  }
}

/* ------------------------------------------------------------- inspector */
async function focusNode(id) {
  state.graph.setFocus(id);
  if (id.startsWith("f:")) return folderCard(id);
  try {
    const n = await (await fetch(`/api/node?id=${encodeURIComponent(id)}`)).json();
    $("inspector-empty").classList.add("hidden");
    $("inspector-body").classList.remove("hidden");
    $("insp-title").textContent = n.name.replace(/[-_]+/g, " ");
    const meta =
      `<span class="typechip" style="color:${window.TYPE_COLORS[n.type] || "#c9d1d9"}">? ${n.type}</span> ` +
      `� ${n.file} � ${n.conns} links`;
    $("insp-meta").textContent = meta.replace(/<[^>]*>/g, "").replace("?", "").trim();
    $("insp-meta").style.color = window.TYPE_COLORS[n.type] || "#c9d1d9";
    $("insp-links").innerHTML =
      n.neighbours.length ? `Linked: ${n.neighbours.map((x) => x.replace(/[-_]+/g, " ")).join(" � ")}` : "No links.";
    $("insp-text").textContent = n.text || "(empty note)";
  } catch (e) {
    toast("Failed to open note.");
  }
}

/* ------------------------------------------------------- folder card */
async function folderCard(id) {
  try {
    const d = await (await fetch(`/api/folder?path=${encodeURIComponent(id.slice(2))}`)).json();
    if (!d || d.error) throw new Error("bad path");
    $("inspector-empty").classList.add("hidden");
    $("inspector-body").classList.remove("hidden");
    $("insp-title").textContent = d.path.replace(/\\/g, " / ");
    $("insp-meta").textContent = "C-drive folder � read-only scan � names only, nothing opened";
    $("insp-meta").style.color = "#4da3ff";
    $("insp-links").textContent =
      d.entries.length >= 300 ? "first 300 entries shown" : `${d.entries.length} entries`;
    $("insp-text").textContent = d.entries
      .slice(0, 60)
      .map((e) => (e.dir ? `[dir]  ${e.name}${e.items ? ` (${e.items})` : ""}` : `       ${e.name}`))
      .join("\n");
  } catch (e) {
    toast("Could not scan that folder.");
  }
}

/* ---------------------------------------------------------- shift-click */
async function shiftClick(id) {
  if (!state.anchor) {
    state.anchor = id;
    state.graph.setPath([id]);
    caption("Anchor set � shift-click a second node to trace the path.");
    return;
  }
  const a = state.anchor;
  state.anchor = null;
  try {
    const r = await (await fetch(`/api/path?a=${encodeURIComponent(a)}&b=${encodeURIComponent(id)}`)).json();
    if (r.path) {
      state.graph.setPath(r.path);
      showCard({
        title: "Path between two notes",
        rows: [{ k: "Steps", v: r.path.map((p) => (p.n || p).replace(/[-_]+/g, " ")).join(" ? ") }],
        note: r.path.length === 1 ? "Same note � that's an instant connection." : undefined,
      });
    } else {
      toast("No path connects those two notes.");
      state.graph.setPath(null);
    }
  } catch (e) {
    toast("Could not trace path.");
  }
}

/* ----------------------------------------------------------------- chat */
async function sendText(text) {
  text = text.trim();
  if (!text || state.mode === "thinking") return;
  $("ask-input").value = "";
  caption(`You: ${text}`);
  setMode("thinking");
  // honest captions: poll the server for what JARVIS is actually doing
  const actPoll = setInterval(async () => {
    try {
      const r = await (await fetch("/api/activity")).json();
      if (r.activity && r.activity !== "idle") caption(r.activity);
    } catch (e) { /* non-fatal */ }
  }, 700);
  try {
    const r = await withTimeout(fetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text }),
    }), 90000, "chat");
    clearInterval(actPoll);
    const res = await r.json();
    state.history.push({ role: "user", content: text });
    if (res.spoken) {
      state.history.push({ role: "assistant", content: res.spoken });
      state.history = state.history.slice(-20);
    }
    if (res.card && Object.keys(res.card).length) showCard(res.card);
    if (res.spoken) caption(res.spoken);
    if (res.spoken && !state.muted) {
      await speak(res.spoken);
    } else {
      setMode("idle");
      maybeReArm();
    }
    if (res.error) toast(res.error);
  } catch (e) {
    clearInterval(actPoll);
    setMode("idle");
    toast("Chat request failed � check the server log.");
  }
}

async function speak(text) {
  if (!text || text.length > MAX_SPOKEN_CHARS) { setMode("idle"); maybeReArm(); return; }
  stopAudio();
  setMode("speaking");
  // movie barge-in: the wake listener keeps running over his own speech, so
  // another "JARVIS" mid-answer cuts him off (fireWake stops the audio)
  if (wake.enabled && !state.muted) wakeStart();
  try {
    const r = await withTimeout(fetch("/api/speak", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text }),
    }), 35000, "speech");
    if (!r.ok) throw new Error("tts failed");
    const blob = await r.blob();
    const url = URL.createObjectURL(blob);
    const audio = new Audio(url);
    state.speakingAudio = audio;
    audio.play()
      .then(() => new Promise((res) => { audio.onended = res; audio.onerror = res; }))
      .catch(() => {
        toast("Sound blocked by the browser � click anywhere, then ask again.");
      })
      .finally(() => {
        URL.revokeObjectURL(url);
        if (state.mode === "speaking") setMode("idle");
        state.speakingAudio = null;
        maybeReArm();
      });
  } catch (e) {
    setMode("idle");
    toast("Speech synthesis unavailable.");
    maybeReArm();
  }
}

// one mic press arms a continuous loop: listen -> answer -> listen again.
// the mic stays deaf while speaking; barge-in is explicit (mic/Space/Esc).
function maybeReArm() {
  if (state.mode !== "idle") return;
  if (state.autoReArm && !state.muted) { state.autoReArm = false; startListening(); return; }
  if (wake.enabled && !state.muted) wakeStart();
}

function stopAudio() {
  if (state.speakingAudio) {
    try { state.speakingAudio.pause(); } catch (e) { /* noop */ }
    state.speakingAudio = null;
  }
}

/* ------------------------------------------------------------- wake word */
const WAKE_SUPPORTED = !!(window.SpeechRecognition || window.webkitSpeechRecognition);
const WAKE_SR = window.SpeechRecognition || window.webkitSpeechRecognition;
const localWake = window.JARVISLocalWake || null;
let localWakeLoaded = false;

async function bootLocalWake() {
  if (!localWake) { console.warn("oww.js missing � using Chrome wake only"); return; }
  try {
    await withTimeout(localWake.load(), 45000, "wake engine models");
    localWakeLoaded = true;
    console.log("local wake engine ready (offline)");
  } catch (e) {
    console.warn("local wake engine unavailable:", e.message || e);
  }
}

async function ensureMicStream() {
  if (state.mic.stream) return state.mic.stream;
  try {
    state.mic.stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    return state.mic.stream;
  } catch (e) {
    return null;
  }
}

function wakeStart() {
  if (!wake.enabled || state.muted) return;
  if (state.mode !== "idle" && state.mode !== "speaking") return; // barge-in allowed over speech
  if (wake.rec) return;
  if (wake.engine === "local" && wake.rec) return;

  // offline engine first; Chrome SR is the fallback
  if (localWakeLoaded) {
    wake.engine = "local";
    (async () => {
      const stream = await ensureMicStream();
      if (!stream) {
        wake.engine = null;
        caption("Microphone denied � wake word off.");
        wake.enabled = false;
        syncWakeBtn();
        return;
      }
      try {
        await localWake.start(stream, () => fireWake());
        wake.rec = localWake;
        wake.armed = true;
        syncWakeBtn();
      } catch (x) {
        console.warn("local wake start failed:", x.message || x);
        wake.rec = null;
        wake.engine = null;
        caption("Wake engine would not start � try clicking JARVIS again.");
      }
    })();
    return;
  }

  if (!WAKE_SR) { toast("No wake engine available in this browser."); wake.enabled = false; syncWakeBtn(); return; }
  let rec;
  try {
    rec = new WAKE_SR();
  } catch (x) {
    toast("Wake engine unavailable in this browser.");
    wake.enabled = false;
    syncWakeBtn();
    return;
  }
  rec.lang = "en-US";
  rec.continuous = true;
  rec.interimResults = true;
  rec.onstart = () => {
    wake.rec = rec;
    wake.engine = "sr";
    wake.armed = true;
    syncWakeBtn();
  };
  rec.onresult = (e) => {
    let t = "";
    for (let i = e.resultIndex; i < e.results.length; i++) t += e.results[i][0].transcript;
    if (WAKE_RE.test(t)) fireWake();
  };
  rec.onend = () => {
    if (wake.rec !== rec) return; // aborted by pause
    wake.rec = null;
    wake.armed = false;
    syncWakeBtn();
    if (wake.enabled && !state.muted && state.mode === "idle") {
      // Chrome kills continuous sessions ~60s: relaunch a fresh instance
      try { rec.start(); } catch (x) { /* transient */ }
    }
  };
  rec.onerror = (e) => {
    if (e.error === "not-allowed" || e.error === "service-not-allowed") {
      wake.enabled = false;
      syncWakeBtn();
      caption("Wake word blocked � microphone access was denied.");
    } else if (e.error === "network") {
      caption("Chrome's speech service unreachable � wake word paused. Click JARVIS to retry.");
      wake.enabled = false;
      syncWakeBtn();
    }
  };
  // never swallow a start failure: surface it, keep the arm-pending flag
  try {
    rec.start();
    if (!wake.rec) wake.armed = false; // start is async � armed via onstart
  } catch (x) {
    caption(x.name === "InvalidStateError"
      ? "Wake needs a click first � click anywhere, then say JARVIS."
      : `Wake wouldn't start: ${x.name || x.message}`);
    wake.armed = false;
  }
}

function wakePause() {
  wake.armed = false;
  wake.engine = null;
  const rec = wake.rec;
  wake.rec = null;
  if (rec && rec !== localWake) { try { rec.onend = null; rec.abort(); } catch (x) { /* noop */ } }
  if (localWake) { try { localWake.stop(); } catch (x) { /* noop */ } }
}

function fireWake() {
  wakePause();
  state.autoReArm = true; // once woken, keep the conversation looping
  sfx.wake();
  caption("JARVIS � at your service");
  // barge-in: cut his own speech mid-sentence if he was talking
  if (state.mode === "speaking") { stopAudio(); setMode("idle"); }
  // give Chromium a beat to release the recognizer's mic input before the
  // recorder grabs it � avoids the "listening but deaf" stall
  setTimeout(() => {
    if (state.mode === "idle") startListening();
  }, 250);
}

function syncWakeBtn() {
  const b = $("btn-wake");
  b.classList.toggle("on", wake.enabled);
  b.classList.toggle("armed", wake.armed);
  b.textContent = wake.enabled ? "JARVIS" : "JARVIS off";
  b.title = wake.enabled
    ? "Wake word: say �JARVIS� to start (" + (localWakeLoaded ? "offline engine" : "Chrome speech") + ")"
    : "Wake word off";
}

// Chromium needs a user gesture before recognition may start � keep trying
// on every click until the session is actually armed.
function armWakeOnFirstClick() {
  window.addEventListener("pointerdown", () => {
    if (wake.enabled && !wake.armed && state.mode === "idle" && !state.muted) wakeStart();
  });
}

/* ------------------------------------------------------------------- mic */
async function startListening() {
  if (state.mode === "listening") return;
  wakePause();
  if (state.mode === "speaking") { stopAudio(); setMode("idle"); }
  if (!state.mic.stream) {
    try {
      state.mic.stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch (e) {
      setMode("idle");
      if (e.name === "NotAllowedError") {
        toast("Microphone blocked � allow mic access for this page.");
      } else {
        toast("No microphone found.");
      }
      return; // loud, not silent
    }
    const AC = window.AudioContext || window.webkitAudioContext;
    state.mic.ctx = new AC();
    state.mic.analyser = state.mic.ctx.createAnalyser();
    state.mic.analyser.fftSize = 512;
    state.mic.analyser.smoothingTimeConstant = 0.3;
    state.mic.ctx.createMediaStreamSource(state.mic.stream).connect(state.mic.analyser);
  }
  if (state.mic.ctx.state === "suspended") state.mic.ctx.resume().catch(() => {});
  try {
    state.mic.recorder = new MediaRecorder(state.mic.stream);
  } catch (e) {
    setMode("idle");
    toast(`Recording not supported here: ${e.message || e.name}`);
    return;
  }
  state.mic.chunks = [];
  state.mic.recorder.ondataavailable = (e) => { if (e.data.size) state.mic.chunks.push(e.data); };
  try {
    state.mic.recorder.start();
  } catch (e) {
    setMode("idle");
    toast(`Mic failed to start: ${e.message || e.name}`);
    return;
  }
  state.mic.silenceSince = Date.now();
  state.mic.startedAt = Date.now();
  state.mic.maxEndAt = Date.now() + MAX_LISTEN_MS;
  state.mic.heardSpeech = false;
  state.mic.recoding = true;
  setMode("listening");
  sfx.click();
  caption("Listening�");
  startLevelLoop();
}

async function stopListening(send) {
  if (!state.mic.recoding) return;
  state.mic.recoding = false;
  stopLevelLoop();
  const rec = state.mic.recorder;
  state.mic.recorder = null;
  const started = state.mic.startedAt;
  await withTimeout(new Promise((res) => { rec.onstop = res; rec.stop(); }), 3000, "recorder stop");
  const blob = new Blob(state.mic.chunks, { type: rec.mimeType || "audio/webm" });
  state.mic.chunks = [];
  if (Date.now() - started < MIN_RECORD_MS) { setMode("idle"); caption(""); return; }
  if (!send) { setMode("idle"); caption(""); return; }
  // a mostly-silent recording (no speech flagged AND tiny bytes) is noise;
  // anything with real audio goes to Scribe � quiet mics deserve a try
  if (!state.mic.heardSpeech && blob.size < MIN_UPLOAD_BYTES) { setMode("idle"); caption("Didn't catch that � try again."); return; }
  setMode("thinking");
  caption("Transcribing�");
  try {
    const fd = new FormData();
    fd.append("audio", blob, "turn.webm");
    const res = await withTimeout(fetch("/api/listen", { method: "POST", body: fd }), 30000, "transcribe");
    const r = await res.json();
    if (r.error) { toast(r.error); setMode("idle"); maybeReArm(); return; }
    let text = (r.text || "").trim();
    if (!text) {
      // Scribe occasionally returns empty on the first pass of quiet
      // audio � one honest retry on the same recording before giving up
      const fd2 = new FormData();
      fd2.append("audio", blob, "turn.webm");
      const res2 = await withTimeout(fetch("/api/listen", { method: "POST", body: fd2 }), 30000, "transcribe retry");
      const r2 = await res2.json();
      text = (r2.text || "").trim();
    }
    if (!text) { caption("Didn't catch that � try again."); setMode("idle"); maybeReArm(); return; }
    await sendText(text);
  } catch (e) {
    setMode("idle");
    toast("Transcription timed out or failed � try again.");
    maybeReArm();
  }
}

/* level loop � setInterval on purpose, see header comment */
function startLevelLoop() {
  stopLevelLoop();
  $("bars").classList.add("show");
  state.mic.levelTimer = setInterval(() => {
    if (!state.mic.recoding || !state.mic.analyser) return;
    if (Date.now() > state.mic.maxEndAt) { stopListening(true); return; }
    const buf = new Uint8Array(state.mic.analyser.frequencyBinCount);
    state.mic.analyser.getByteTimeDomainData(buf);
    let sum = 0;
    for (let i = 0; i < buf.length; i++) {
      const v = (buf[i] - 128) / 128;
      sum += v * v;
    }
    state.mic.level = Math.sqrt(sum / buf.length);
    const bars = document.querySelectorAll("#bars i");
    const n = Math.round(state.mic.level * 60);
    bars.forEach((b, i) => { b.style.height = Math.min(16, i < n ? 6 + (i / bars.length) * 10 : 3) + "px"; });
    if (state.mic.level < SILENCE_LEVEL) {
      if (state.mic.heardSpeech && Date.now() - state.mic.silenceSince > SILENCE_TIMEOUT_MS) {
        stopListening(true);
      }
    } else {
      state.mic.silenceSince = Date.now();
      if (state.mic.level > SPEECH_LEVEL) state.mic.heardSpeech = true;
    }
  }, LEVEL_INTERVAL_MS);
}

function stopLevelLoop() {
  if (state.mic.levelTimer) { clearInterval(state.mic.levelTimer); state.mic.levelTimer = null; }
  $("bars").classList.remove("show");
  document.querySelectorAll("#bars i").forEach((b) => { b.style.height = "3px"; });
}

/* ----------------------------------------------------------------- card */
function showCard(card) {
  const el = $("card");
  let rows = "";
  for (const row of card.rows || []) {
    rows += `<div class="card-row"><span class="card-k">${row.k}</span><span class="card-v">${row.v}</span></div>`;
  }
  el.innerHTML =
    `<div class="card-title">${card.title || "JARVIS"}<span class="card-tag">${card.tag || "card"}</span></div>` +
    rows +
    (card.note ? `<div class="card-note">${card.note}</div>` : "") +
    (card.src ? `<div class="card-src">${card.src}</div>` : "");
  el.classList.add("show");
}

function caption(text) {
  const c = $("caption");
  if (!text) { c.classList.remove("show"); return; }
  c.textContent = text;
  c.classList.add("show");
}

function toast(text) {
  const t = $("toast");
  if (!t) return;
  t.textContent = text;
  t.classList.add("show");
  clearTimeout(t._timer);
  t._timer = setTimeout(() => t.classList.remove("show"), 6000);
}

/* ----------------------------------------------------------- widgets */
function rotatePlaceholder() {
  let i = 0;
  setInterval(() => {
    i = (i + 1) % EXAMPLES.length;
    $("ask-input").placeholder = EXAMPLES[i];
  }, 6000);
}

async function openMemory() {
  const panel = $("memory-panel");
  const list = $("memory-list");
  if (!panel.classList.contains("hidden")) { panel.classList.add("hidden"); return; }
  panel.classList.remove("hidden");
  list.innerHTML = '<div class="muted">Loading�</div>';
  try {
    const r = await (await fetch("/api/memory")).json();
    list.innerHTML = "";
    if (!r.files || !r.files.length) { list.innerHTML = '<div class="muted">No memories yet.</div>'; return; }
    for (const f of r.files) {
      const d = document.createElement("div");
      d.innerHTML = `<div>${f.name}</div><div class="m-date">${f.date}</div>`;
      d.addEventListener("click", async () => {
        const c = await (await fetch(`/api/memory?name=${encodeURIComponent(f.name)}`)).json();
        showCard({ title: "Memory", rows: [{ k: "File", v: f.name }, { k: "Content", v: c.content || "" }] });
      });
      list.appendChild(d);
    }
  } catch (e) {
    list.innerHTML = '<div class="muted">Memory unavailable.</div>';
  }
}

/* ------------------------------------------------------------ events */
function wireEvents() {
  $("askbar").addEventListener("submit", (e) => { e.preventDefault(); sendText($("ask-input").value); });
$("btn-mic").addEventListener("click", () => {
    if (state.mode === "listening") stopListening(true);
    else if (state.mode === "speaking") { stopAudio(); setMode("idle"); startListening(); }
    else { state.autoReArm = true; startListening(); }
  });
  $("btn-wake").addEventListener("click", () => {
    if (!WAKE_SUPPORTED && !localWakeLoaded) { toast("No wake engine available in this browser."); return; }
    wake.enabled = !wake.enabled;
    wake.armed = false;
    syncWakeBtn();
    if (wake.enabled) { caption("Wake word armed � say �JARVIS�."); wakeStart(); }
    else { wakePause(); caption("Wake word off."); }
  });
  $("btn-voice").addEventListener("click", () => $("voice-file").click());
  $("voice-file").addEventListener("change", async (e) => {
    const f = e.target.files[0];
    if (!f) return;
    if (f.size > 8 * 1024 * 1024) { toast("Clip too large � keep it under 8 MB."); e.target.value = ""; return; }
    const fd = new FormData();
    fd.append("name", "JARVIS custom");
    fd.append("files", f, "clone.mp3");
    caption("Cloning the voice�");
    try {
      const r = await withTimeout(fetch("/api/voice-clone", { method: "POST", body: fd }), 90000, "voice clone");
      const res = await r.json();
      if (res.error) { toast(`Clone failed: ${res.error}`); setMode("idle"); return; }
      caption(`New voice active � ${res.name}.`);
      speak("This is my new voice. How do we sound, sir?");
    } catch (err) {
      toast("Voice clone timed out or failed � check the server log.");
    }
    e.target.value = "";
  });
  $("btn-mute").addEventListener("click", (e) => {
    state.muted = !state.muted;
    e.currentTarget.classList.toggle("off", state.muted);
    e.currentTarget.classList.toggle("on", !state.muted);
    e.currentTarget.textContent = state.muted ? "??" : "??";
    if (state.muted) { stopAudio(); wakePause(); }
    else if (state.mode === "idle") wakeStart();
  });
  $("btn-brief").addEventListener("click", () => sendText("brief me"));
  $("btn-plan").addEventListener("click", () => sendText("plan my day"));
  $("btn-memory").addEventListener("click", openMemory);
  $("memory-close").addEventListener("click", () => $("memory-panel").classList.add("hidden"));
  $("btn-theme").addEventListener("click", () => {
    const cur = document.body.dataset.theme || "dark";
    const next = cur === "dark" ? "light" : "dark";
    document.body.dataset.theme = next;
    try { localStorage.setItem("jarvis-theme", next); } catch (e) { /* noop */ }
  });
  const saved = (() => { try { return localStorage.getItem("jarvis-theme"); } catch (e) { return null; } })();
  if (saved) document.body.dataset.theme = saved;

  // barge-in / cancel via keyboard
  window.addEventListener("keydown", (e) => {
    if (e.key === "/" && document.activeElement !== $("ask-input") && state.mode !== "listening") {
      e.preventDefault();
      $("ask-input").focus();
      return;
    }
    if (e.key === " " && document.activeElement !== $("ask-input")) {
      e.preventDefault();
      if (state.mode === "listening") stopListening(true);
      else if (state.mode === "speaking") { stopAudio(); setMode("idle"); startListening(); }
      else { state.autoReArm = true; startListening(); }
    } else if (e.key === "Escape") {
      state.autoReArm = false;
      if (state.mode === "listening") stopListening(false);
      stopAudio();
      setMode("idle");
      if (wake.enabled && !state.muted) wakeStart();
    }
  });
}

for (let i = 0; i < 26; i++) {
  const b = document.createElement("i");
  $("bars").appendChild(b);
}

wireEvents();
boot();

