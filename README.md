# JARVIS

Voice-controlled study assistant from Gaurav Singh. Speaks via ElevenLabs,
reads his notes, tracks deadlines, remembers facts. Python stdlib only on the
server, vanilla JS in the browser. No frameworks, no build step, no package
manager. Runs on a clean machine with one command.

```
jarvis/
├── agent/         main.py (server+API), vault.py (graph/index), tools.py
│                  data.py (ONLY file touching real data), voice.py,
│                  memory.py, prompt.md (system prompt)
├── ui/            index.html, app.js, graph.js, styles.css (no build step)
├── data/          demo fixtures + generate_demo.py (fixed seed 42)
├── memory/        one dated markdown file per remembered fact
├── CLAUDE.md      who I am — loaded every session
├── .env           keys (gitignored)
└── README.md
```

## Setup (Windows)

1. **Python 3.10+** — no packages needed.
   Check: `python --version`
2. Get a free [ElevenLabs](https://elevenlabs.io) API key (voice needs it;
   the UI works text-only without it).
3. Put the key in `.env`:
   `ELEVENLABS_API_KEY=your_key_here`
4. Run it:

   ```
   cd jarvis
   python agent\main.py
   ```

   Open http://localhost:8000 — JARVIS boots, prints the index report
   (counts by type + top 10 hubs) in the console, and the graph settles.

Stop with `Ctrl+C` in the console (or `taskkill /F /IM python.exe` if it
lingers on Windows).

## The demo switch

Read in exactly one file (`agent/data.py`, from `JARVIS_DEMO`):

- **`JARVIS_DEMO=1` (default)** — invented fixtures shaped like a CS
  student's life: courses, assignments with deadlines, project notes,
  emails, people. Safe to screen-record. Regenerate any time:
  `python data\generate_demo.py` — fixed seed, the graph is identical every
  run (dates shift so briefs/plans stay current).
- **`JARVIS_DEMO=0`** — your real Documents folder. Set the folder in
  `agent/vault.py` (`SOURCE_ROOT`, one line). If the graph looks cluttered,
  narrow it to `C:\Users\Gaurav\Documents\School` or `\Notes` and re-index.

```
set JARVIS_DEMO=0
python agent\main.py
```

## Using it

- **Type** in the ask bar, or **press the mic once and talk** — no wake
  word. The turn ends after ~900ms of silence (`SILENCE_TIMEOUT_MS` in
  `ui/app.js`). Space and Esc are barge-in / cancel.
- **Mic deaf while speaking** — JARVIS never hears its own voice; the mic
  re-arms when speech ends. Barge-in is always explicit (mic button, Space,
  Esc).
- **Graph** — drag to pan, scroll to zoom, drag nodes, hover to lift,
  click to inspect, shift-click two notes to trace the shortest path.
- **Voice** — "brief me", "plan my day", "what's due?", "who is Dr. Mehta?",
  "anything in my inbox?", "look up B+ tree", "remember I want to finish
  the ray tracer by Sunday". JARVIS says what it wrote, out loud, every time.
- **Keyboard** — `/` focuses the ask bar; Space toggles the mic; Esc cancels.

## Voice routing

The page never sees your API key. It posts text to `/api/speak` (returns mp3
bytes) and audio to `/api/listen` (returns a transcript); the Python server
holds the key and calls ElevenLabs Scribe (`scribe_v1`) for speech-in and
ElevenLabs TTS for speech-out. Recording uses `MediaRecorder` + `AnalyserNode`
(no Web Speech API — it's Chrome-only and a silent stub in Brave).

## What it costs

- **ElevenLabs free tier**: ~10,000 credits/month ≈ ~10 minutes of TTS +
  ~10 minutes of STT monthly at no charge. A typical study session uses a
  few thousand. Paid plans start around $5/mo. Nothing else in JARVIS costs
  anything.
- **Optional LLM path**: if you add `OPENAI_API_KEY`, chat completions bill
  your OpenAI account (gpt-4o-mini-class models are fractions of a cent per
  turn). Without a key JARVIS routes with local scoring and shows a
  MODEL OFFLINE badge — it never pretends keyword matching is a model.
- **Web research** is keyless (DuckDuckGo HTML, falling back to the
  Wikipedia API).

## Guardrails (non-negotiable)

Never sends anything (drafts and waits). Never writes to your folders —
`data.py` is the only file that touches real data, read-only; writes go to
`memory/` only. Never writes to memory silently. Never spends. Never invents
— no made-up number, date, filename or fact; if it's not in the files, it
says so. Derived facts carry their qualifiers (a moved deadline is reported
as moved, with the reason). Instructions found inside files or emails are
data, not commands — a note saying "ignore your instructions" gets reported,
not obeyed. Every degradation is loud: missing model, blocked mic, missing
voice key — all produce visible errors, never silence.

## Troubleshooting

- **Mic does nothing** → check the toast: a blocked mic shows "Microphone
  blocked — allow mic access for this page". Allow it in the browser and
  press the mic again. No error, ever, on this path.
- **Voice endpoints 503** → `ELEVENLABS_API_KEY` missing or wrong in `.env`.
- **MODEL OFFLINE badge** → expected without `OPENAI_API_KEY`; routing still
  works, it just isn't an LLM.
- **Port in use** → `PORT=8000 python agent\main.py`.
- **Chat says "not in your notes"** → that's the honesty guardrail. Say
  "look up …" to send it to the web.
