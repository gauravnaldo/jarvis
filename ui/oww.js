/* oww.js — fully-local "hey jarvis" wake engine.
 *
 * Replicates the openWakeWord v0.5.1 preprocessing chain exactly, entirely
 * in the browser, using onnxruntime-web (WASM):
 *
 *   16k PCM -> melspectrogram.onnx -> /10+2 log-mel (32 bins)
 *   -> 76-row sliding windows -> embedding_model.onnx (resnet) -> 96-dim
 *   -> last 16 embeddings -> hey_jarvis.onnx -> sigmoid score -> >0.5 fires
 *
 * Models and runtime live in ui/vendor/, loaded from the local server —
 * no network calls, works in any browser. The resolution matches the
 * Python streaming loop chunk for chunk (1280 samples = 80 ms per step:
 * MEL_CTX samples of lookback, 76-mel window per new chunk, one embedding
 * per chunk, one score per embedding with a 5-frame warm-up).
 *
 * The inference core is DOM-free so it can be unit-tested in Node against
 * the Python reference chain.
 */

(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory();
  else root.JARVISLocalWake = factory();
})(typeof self !== "undefined" ? self : this, function () {
  "use strict";

  const SR = 16000;
  const CHUNK = 1280;   // 80 ms of 16k audio per step
  const MEL_CTX = 480;   // lookback fed to the mel model with each chunk
  const MEL_ROWS = 76;   // window size for the embedding model
  const FEAT = 96;       // embedding dim (model-fixed)
  const NF = 16;         // feature frames per classification
  const WARMUP = 5;      // first 5 scores are zeroed (mirrors pyopenwakeword)
  const THRESH = 0.5;
  const DEBOUNCE_MS = 800;
  const MEL_MAX = 970;   // ~10 s of mel history
  const FEAT_MAX = 120;  // ~10 s of embedding history

  const ort = () => (typeof window !== "undefined" ? window.ort : global.ort);

// ort-web returns [Tensor], ort-node returns {name: Tensor} — normalise
const unpack = (r) => (Array.isArray(r) ? r : Object.keys(r).map((k) => r[k]));

  function tail(arr, max) {
    if (arr.length > max) return arr.slice(arr.length - max);
    return arr;
  }

  const engine = {
    ready: false,
    sessions: null,
    label: "offline",

    /* ------------------------------------------------ lifecycle */
    async load(optLoader) {
      const O = ort();
      if (!O) throw new Error("onnxruntime-web not loaded");
      this.O = O;
      O.env.wasm.numThreads = 1;
      O.env.wasm.wasmPaths = "vendor/onnxruntime/";
      const loader =
        optLoader ||
        (async (url) => {
          const r = await fetch(url);
          if (!r.ok) throw new Error(`wake model ${url} -> ${r.status}`);
          return r.arrayBuffer();
        });
      this.sessions = {
        mel: await O.InferenceSession.create(await loader("vendor/oww/melspectrogram.onnx")),
        emb: await O.InferenceSession.create(await loader("vendor/oww/embedding_model.onnx")),
        kws: await O.InferenceSession.create(await loader("vendor/oww/hey_jarvis_v0.1.onnx")),
      };
      this.ready = true;
      this.label = "local";
      return true;
    },

    /* ------------------------------------------------ streaming state */
    raw: new Float32Array(0),   // 16k int16-scaled samples, 10 s ring (py-faithful)
    _carry: new Float32Array(0),
    melRows: [],                // Float32Array(32) rows, newest at the end
    feat: [],                   // Float32Array(96) rows, newest at the end
    firedAt: 0,
    onFire: null,
    _q: [],
    _busy: false,
    wakeCount: 0,

    reset() {
      this.raw = new Float32Array(0);
      this._carry = new Float32Array(0);
      this.melRows = [];
      this.feat = [];
      this._q = [];
      this._busy = false;
    },

    /* feed a block of 16k samples (int16-scaled floats). The stream is
       stepped in exact CHUNK (1280-sample) boundaries with sub-chunk blocks
       carried over — the same cadence as pyopenwakeword's predict() — and
       each step windows over the last CHUNK+MEL_CTX samples. Single-flight:
       the audio thread never waits on inference. */
    push(samples) {
      if (!this.ready) return;
      let data = this._carry.length ? concat(this._carry, samples) : samples;
      while (data.length >= CHUNK) {
        const chunk = data.subarray(0, CHUNK);
        data = data.subarray(CHUNK);
        this.raw = tail(concat(this.raw, chunk), 160000); // 10 s ring
        const win = new Float32Array(
          this.raw.subarray(Math.max(0, this.raw.length - (CHUNK + MEL_CTX)))
        );
        this._q.push(win);
      }
      this._carry = data;
      if (!this._busy) this._pump();
    },

    async _pump() {
      this._busy = true;
      while (this._q.length) await this._tick(this._q.shift());
      this._busy = false;
    },

    async _tick(win) {
      const s = this.sessions, O = this.O;
      const [specOut] = unpack(await s.mel.run({ input: new O.Tensor("float32", win, [1, win.length]) }));
      const spec = specOut.data;
      const frames = spec.length / 32;
      for (let f = 0; f < frames; f++) {
        const row = new Float32Array(32);
        for (let j = 0; j < 32; j++) row[j] = spec[f * 32 + j] / 10 + 2;
        this.melRows.push(row);
      }
      if (this.melRows.length > MEL_MAX) this.melRows = this.melRows.slice(-MEL_MAX);

      if (this.melRows.length >= MEL_ROWS) {
        const win76 = new Float32Array(76 * 32);
        for (let i = 0; i < MEL_ROWS; i++) {
          win76.set(this.melRows[this.melRows.length - MEL_ROWS + i], i * 32);
        }
        const [embOut] = unpack(await s.emb.run({ input_1: new O.Tensor("float32", win76, [1, 76, 32, 1]) }));
        const emb = embOut.data;
        this.feat.push(new Float32Array(emb.subarray(0, FEAT)));
        if (this.feat.length > FEAT_MAX) this.feat = this.feat.slice(-FEAT_MAX);

        if (this.feat.length >= NF + WARMUP) {
          const x = new Float32Array(NF * FEAT);
          for (let i = 0; i < NF; i++) x.set(this.feat[this.feat.length - NF + i], i * FEAT);
          const [kwsOut] = unpack(await s.kws.run({ "x.1": new O.Tensor("float32", x, [1, NF, FEAT]) }));
          const score = kwsOut.data[0];
          if (this.hookScore) this.hookScore(score);
          if (score > THRESH && Date.now() - this.firedAt > DEBOUNCE_MS) {
            this.firedAt = Date.now();
            this.wakeCount++;
            if (this.onFire) this.onFire(score);
          }
        }
      }
    },

    /* ------------------------------------------------ browser capture */
    _ctx: null,
    _proc: null,
    _src: null,

    start(stream, onFire) {
      if (!this.ready) return Promise.reject(new Error("wake engine not loaded"));
      this.onFire = onFire;
      this.reset();
      const AC = window.AudioContext || window.webkitAudioContext;
      this._ctx = new AC();
      const ratio = this._ctx.sampleRate / SR;
      const ring = this;
      this._src = this._ctx.createMediaStreamSource(stream);
      this._proc = this._ctx.createScriptProcessor(4096, 1, 1);
      this._proc.onaudioprocess = (e) => {
        const data = e.inputBuffer.getChannelData(0);
        const n = Math.floor(data.length / ratio);
        const out = new Float32Array(n);
        let pos = 0;
        for (let i = 0; i < n; i++) {
          const si = pos | 0;
          const frac = pos - si;
          const a = data[si];
          const b = data[si + 1 < data.length ? si + 1 : si];
          out[i] = (a + (b - a) * frac) * 32767;
          pos += ratio;
        }
        ring.push(out);
      };
      this._src.connect(this._proc);
      // sink at zero gain: keeps the processor alive without ever looping
      // the microphone back through the speakers
      this._gain = this._ctx.createGain();
      this._gain.gain.value = 0;
      this._proc.connect(this._gain);
      this._gain.connect(this._ctx.destination);
      return Promise.resolve();
    },

    stop() {
      if (this._proc) { try { this._proc.disconnect(); } catch (e) { /* noop */ } }
      if (this._src) { try { this._src.disconnect(); } catch (e) { /* noop */ } }
      if (this._gain) { try { this._gain.disconnect(); } catch (e) { /* noop */ } }
      if (this._ctx) { try { this._ctx.close(); } catch (e) { /* noop */ } }
      this._proc = null;
      this._src = null;
      this._gain = null;
      this._ctx = null;
      this._q = [];
      this._busy = false;
    },
  };

  function concat(a, b) {
    const out = new Float32Array(a.length + b.length);
    out.set(a);
    out.set(b, a.length);
    return out;
  }

  return engine;
});